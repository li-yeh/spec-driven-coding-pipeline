from __future__ import annotations

import argparse
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
import shutil
import time
from pathlib import Path
from typing import Any

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from pipeline import agy_runner, prep, prompts, status_tracker
from pipeline.config import (
    CONTROL_FILES,
    DEFAULT_STAGE_EFFORTS,
    SPEC_PAGE_PREFIX,
    TEMP_DIRS,
    PipelineConfig,
    StageModelRoute,
    load_config,
    normalize_prompt_language,
    resolve_config_path,
)

# Per-stage execution timeouts to prevent a stalled stage from consuming the full default window
STAGE_TIMEOUTS: dict[str, str] = {
    "stage1": "10m",
    "stage2": "8m",
    "stage4_skeleton": "10m",
    "stage4_batch": "12m",
    "stage4_single": "20m",
    "stage5_r1": "15m",
    "stage5_r2": "20m",
    "stage6": "15m",
}


class _StageFailed(Exception):
    """Internal control signal indicating a stage error was already checkpointed by _stage_scope."""


@dataclass
class _StageMeta:
    model: str = ""
    elapsed: float = 0.0
    note: str = ""

    def record(self, res: agy_runner.AgyRunResult) -> None:
        self.model = res.model_used
        self.elapsed += res.elapsed_sec


def _unique_dest(parent: Path, name: str) -> Path:
    parent.mkdir(parents=True, exist_ok=True)
    dest = parent / name
    return parent / f"{name}_{time.strftime('%Y%m%d_%H%M%S')}" if dest.exists() else dest


def _pick_model(models_cfg: dict, key: str, default_effort: str) -> tuple[str | None, str]:
    entry = models_cfg.get(key) or {}
    return entry.get("model"), entry.get("effort", default_effort)


def _cleanup_sandbox_artifacts(sandbox_root: Path) -> None:
    """Remove temporary pipeline control files, rendered visual pages, and _ai_tmp without touching user files."""
    for fname in CONTROL_FILES:
        (sandbox_root / fname).unlink(missing_ok=True)
        (sandbox_root / f"{fname}.tmp").unlink(missing_ok=True)
    for img in sandbox_root.glob(f"*{SPEC_PAGE_PREFIX}_*.png"):
        if img.is_file():
            img.unlink()
    for dname in TEMP_DIRS:
        dp = sandbox_root / dname
        if dp.is_dir():
            shutil.rmtree(dp, ignore_errors=True)


def _clear_other_sandbox_items(sandbox_dir: Path, keep_name: str | None = None) -> None:
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    for item in sandbox_dir.iterdir():
        if keep_name and item.name == keep_name:
            continue
        shutil.rmtree(item) if item.is_dir() else item.unlink()


def _discover_spec_files(outer_drop_dir: Path) -> tuple[str, list[Path]]:
    """Prefer PDF specifications; fall back to Markdown specs (e.g., spec.md) if no PDF is present."""
    pdfs = sorted(outer_drop_dir.glob("*.pdf")) or sorted(outer_drop_dir.rglob("*.pdf"))
    if pdfs:
        return "pdf", pdfs

    md_candidates = (
        sorted(
            p for p in outer_drop_dir.glob("*.md")
            if p.name.lower() in {"spec.md", "specification.md"}
        )
        or sorted(outer_drop_dir.glob("*.md"))
        or sorted(outer_drop_dir.rglob("spec.md"))
    )
    if md_candidates:
        return "md", md_candidates

    return "none", []


@contextmanager
def _stage_scope(
    state: dict[str, Any],
    sandbox_root: Path,
    stage_id: str,
    label: str,
) -> Iterator[_StageMeta]:
    """Handle stage in_progress / done / interrupted / failed checkpointing and elapsed tracking."""
    prev = state["stages"].get(stage_id, {})
    meta = _StageMeta(model=prev.get("model", ""), elapsed=float(prev.get("elapsed_sec") or 0.0))
    status_tracker.mark_stage(state, stage_id, "in_progress")
    status_tracker.save_status(sandbox_root, state)
    try:
        yield meta
    except KeyboardInterrupt:
        status_tracker.mark_stage(
            state, stage_id, "interrupted", model=meta.model, elapsed_sec=meta.elapsed, note="Manual interrupt"
        )
        state["overall_status"] = "INTERRUPTED"
        state["last_error"] = "Interrupted by user (Ctrl+C)"
        status_tracker.append_timeline(state, f"{label} interrupted by user; checkpoint preserved")
        if sandbox_root.exists():
            status_tracker.save_status(sandbox_root, state)
        print(
            f"\n[INTERRUPTED] Checkpoint and sandbox preserved at: {sandbox_root}\n"
            "              Re-run the pipeline to resume automatically (pass --fresh to restart).",
            flush=True,
        )
        raise
    except Exception as e:
        status_tracker.mark_stage(
            state, stage_id, "failed", model=meta.model, elapsed_sec=meta.elapsed, note=str(e)[:120]
        )
        state["overall_status"] = "FAILED"
        state["last_error"] = str(e)[:400]
        status_tracker.append_timeline(state, f"{label} failed: {str(e)[:120]}")
        if sandbox_root.exists():
            status_tracker.save_status(sandbox_root, state)
        print(f"\n[ERROR] Pipeline execution aborted: {e}", flush=True)
        print(
            f"[CHECKPOINT] Workspace and status files (_STATE.json / _STATUS.md) preserved at: {sandbox_root}\n"
            "             Re-run to resume from the failed stage (pass --fresh to restart cleanly).",
            flush=True,
        )
        raise _StageFailed() from e
    else:
        status_tracker.mark_stage(
            state, stage_id, "done", model=meta.model, elapsed_sec=meta.elapsed, note=meta.note
        )
        detail = f" ({meta.model}, {meta.elapsed:.1f}s)" if meta.model else f" ({meta.elapsed:.1f}s)"
        status_tracker.append_timeline(state, f"{label} completed{detail}")
        status_tracker.save_status(sandbox_root, state)


def _load_live_models_from_sandbox(sandbox_root: Path) -> list[str]:
    models_path = sandbox_root / "_AVAILABLE_MODELS.txt"
    if not models_path.is_file():
        return []
    return agy_runner.parse_live_model_ids(models_path.read_text(encoding="utf-8"))


def _role_runner_kwargs(
    role: str,
    cfg: PipelineConfig,
    live_models: Sequence[str],
) -> dict[str, Any]:
    """Build deterministic model_candidates / effort / policy kwargs for a pipeline role."""
    route = cfg.model_routing.get(role) or StageModelRoute(
        models=("auto",), effort=DEFAULT_STAGE_EFFORTS.get(role, "medium")
    )
    explicit_candidates, effort = agy_runner.resolve_stage_candidates(
        role, route, live_models, cfg.model_policy
    )
    kwargs: dict[str, Any] = {
        "effort": effort,
        "prefer_google_models": cfg.model_policy.prefer_google_models,
        "extra_tool_dirs": cfg.extra_tool_dirs,
        "model_policy": cfg.model_policy,
    }
    if explicit_candidates:
        kwargs["model_candidates"] = explicit_candidates
    return kwargs


def _runner_opts(cfg: PipelineConfig) -> dict[str, Any]:
    return {
        "prefer_google_models": cfg.model_policy.prefer_google_models,
        "extra_tool_dirs": cfg.extra_tool_dirs,
        "model_policy": cfg.model_policy,
    }


def _init_or_resume_sandbox(
    outer_drop_dir: Path,
    sandbox_root: Path,
    spec_kind: str,
    spec_files: list[Path],
    cfg: PipelineConfig,
    *,
    fresh: bool,
) -> tuple[dict[str, Any], list[Path]]:
    """Stage 0: Resume from a matching checkpoint if valid, otherwise initialize a fresh sandbox."""
    fingerprint = status_tracker.compute_source_fingerprint(outer_drop_dir)
    resumed = None
    if not fresh:
        candidate = status_tracker.can_resume(sandbox_root, outer_drop_dir.name, fingerprint)
        if candidate and status_tracker.reconcile_resume_state(sandbox_root, candidate):
            resumed = candidate

    if resumed is not None:
        _clear_other_sandbox_items(cfg.sandbox_dir, keep_name=sandbox_root.name)
        if not (sandbox_root / "_FILE_TREE.txt").is_file():
            (sandbox_root / "_FILE_TREE.txt").write_text(
                prep.build_file_tree(sandbox_root), encoding="utf-8"
            )
        if not (sandbox_root / "_AVAILABLE_TOOLS.txt").is_file():
            (sandbox_root / "_AVAILABLE_TOOLS.txt").write_text(
                prep.detect_local_tools(cfg.extra_tool_dirs), encoding="utf-8"
            )
        models_path = sandbox_root / "_AVAILABLE_MODELS.txt"
        if not models_path.is_file() or not models_path.read_text(encoding="utf-8").strip():
            models_path.write_text(
                agy_runner.fetch_live_models(prefer_google_models=cfg.prefer_google_models),
                encoding="utf-8",
            )

        done_ids = status_tracker.completed_stage_ids(resumed)
        resumed["overall_status"] = "RUNNING"
        resumed["last_error"] = ""
        status_tracker.append_timeline(
            resumed, f"Resumed from unfinished checkpoint (skipping: {', '.join(done_ids) or 'none'})"
        )
        status_tracker.save_status(sandbox_root, resumed)
        print(
            f"[RESUME] Preserving sandbox checkpoint and skipping completed stages: "
            f"{', '.join(done_ids) or 'none'}",
            flush=True,
        )
        return resumed, [Path(p) for p in resumed.get("excluded_pdfs", [])]

    if fresh and sandbox_root.exists():
        print("[i] --fresh specified; clearing existing checkpoint and restarting from Stage 0.", flush=True)

    t0 = time.monotonic()
    _clear_other_sandbox_items(cfg.sandbox_dir, keep_name=None)
    excluded_pdfs = prep.copy_project_preserving_structure(outer_drop_dir, sandbox_root)

    if spec_kind == "pdf":
        if len(spec_files) == 1:
            clean_spec = prep.extract_and_simplify_pdf(
                spec_files[0],
                output_dir=sandbox_root,
                render_dpi=cfg.pdf_render_dpi,
                max_visual_pages=cfg.max_visual_pages,
            )
        else:
            clean_spec = "\n\n".join(
                f"=== {p.relative_to(outer_drop_dir).as_posix()} ===\n"
                f"{prep.extract_and_simplify_pdf(p, output_dir=sandbox_root, page_prefix=f'{SPEC_PAGE_PREFIX}_doc{idx}', render_dpi=cfg.pdf_render_dpi, max_visual_pages=cfg.max_visual_pages)}"
                for idx, p in enumerate(spec_files, 1)
            )
    else:
        if len(spec_files) == 1:
            clean_spec = spec_files[0].read_text(encoding="utf-8")
        else:
            clean_spec = "\n\n".join(
                f"=== {p.relative_to(outer_drop_dir).as_posix()} ===\n{p.read_text(encoding='utf-8')}"
                for p in spec_files
            )

    rendered = list(sandbox_root.glob(f"*{SPEC_PAGE_PREFIX}_*.png"))
    (sandbox_root / "_CLEAN_SPEC.md").write_text(clean_spec, encoding="utf-8")
    (sandbox_root / "_FILE_TREE.txt").write_text(prep.build_file_tree(sandbox_root), encoding="utf-8")
    (sandbox_root / "_AVAILABLE_TOOLS.txt").write_text(
        prep.detect_local_tools(cfg.extra_tool_dirs), encoding="utf-8"
    )
    (sandbox_root / "_AVAILABLE_MODELS.txt").write_text(
        agy_runner.fetch_live_models(
            prefer_google_models=cfg.model_policy.prefer_google_models,
            policy=cfg.model_policy,
        ),
        encoding="utf-8",
    )

    elapsed0 = time.monotonic() - t0
    state = status_tracker.create_initial_state(
        task_name=outer_drop_dir.name,
        fingerprint=fingerprint,
        excluded_pdfs=excluded_pdfs,
        spec_chars=len(clean_spec),
        rendered_pages=len(rendered),
        stage0_elapsed_sec=elapsed0,
    )
    status_tracker.save_status(sandbox_root, state)
    print(
        f"[OK] [Stage 0] Structure copied, spec prepared ({len(clean_spec)} chars, "
        f"{len(rendered)} visual pages, {elapsed0:.1f}s), "
        f"live models & local tools indexed (prompt_language={cfg.prompt_language}).",
        flush=True,
    )
    return state, excluded_pdfs


def _run_plan_stage(
    state: dict[str, Any],
    sandbox_root: Path,
    cfg: PipelineConfig,
    stage_id: str,
    label: str,
    step_title: str,
    prompt_text: str,
    effort: str,
) -> None:
    if status_tracker.is_stage_done(state, stage_id):
        print(f"[SKIP] [{label}] Already completed in previous run.", flush=True)
        return
    with _stage_scope(state, sandbox_root, stage_id, label) as meta:
        res = agy_runner.run_agy_detailed(
            sandbox_root,
            step_title,
            prompt_text,
            effort=effort,
            timeout=STAGE_TIMEOUTS[stage_id],
            **_runner_opts(cfg),
        )
        meta.record(res)
        plan_obj = prep.load_plan_json(sandbox_root / "_PLAN.json")
        status_tracker.sync_plan_into_state(state, plan_obj, label)


def _run_stage4(
    state: dict[str, Any],
    sandbox_root: Path,
    plan: dict[str, Any],
    cfg: PipelineConfig,
) -> None:
    if status_tracker.is_stage_done(state, "stage4"):
        print("[SKIP] [Stage 4] Already completed in previous run.", flush=True)
        return
    models_cfg = plan.get("models") or {}
    lang = cfg.prompt_language
    opts = _runner_opts(cfg)

    with _stage_scope(state, sandbox_root, "stage4", "Stage 4") as meta:
        if plan.get("execution_mode") == "BATCH_FAST" and plan.get("sub_tasks"):
            m_imp, e_imp = _pick_model(models_cfg, "implement", "high")
            if plan.get("skeleton_prompt"):
                if state.get("stage4_skeleton_done"):
                    print("[SKIP] [Stage 4a] Interface skeleton already locked.", flush=True)
                else:
                    res4a = agy_runner.run_agy_detailed(
                        sandbox_root,
                        "Stage 4a: Lock Multi-File Interface Skeleton",
                        prompts.stage4_skeleton_prompt(plan["skeleton_prompt"], lang=lang),
                        model=m_imp,
                        effort=e_imp,
                        timeout=STAGE_TIMEOUTS["stage4_skeleton"],
                        **opts,
                    )
                    meta.record(res4a)
                    state["stage4_skeleton_done"] = True
                    status_tracker.mark_stage(
                        state, "stage4", "in_progress", model=meta.model, elapsed_sec=meta.elapsed
                    )
                    status_tracker.append_timeline(
                        state, f"Stage 4a skeleton lock completed ({res4a.elapsed_sec:.1f}s)"
                    )
                    status_tracker.save_status(sandbox_root, state)

            m_w, e_w = _pick_model(models_cfg, "batch_worker", "medium")
            tasks = plan["sub_tasks"]
            if len(state.get("batch_tasks") or []) != len(tasks):
                status_tracker.sync_plan_into_state(state, plan, "Stage 4")

            for i, task in enumerate(tasks, 1):
                bt = state["batch_tasks"][i - 1]
                if bt.get("status") == "done":
                    print(f"[SKIP] [Stage 4b ({i}/{len(tasks)})] Already completed in previous run.", flush=True)
                    continue
                bt["status"] = "in_progress"
                status_tracker.save_status(sandbox_root, state)
                res4b = agy_runner.run_agy_detailed(
                    sandbox_root,
                    f"Stage 4b: Batch Worker ({i}/{len(tasks)})",
                    prompts.stage4_batch_worker_prompt(task, i, len(tasks), lang=lang),
                    model=m_w,
                    effort=e_w,
                    timeout=STAGE_TIMEOUTS["stage4_batch"],
                    **opts,
                )
                meta.record(res4b)
                bt["status"] = "done"
                status_tracker.absorb_agent_milestone_edits(sandbox_root, state)
                status_tracker.mark_stage(
                    state, "stage4", "in_progress", model=meta.model, elapsed_sec=meta.elapsed
                )
                status_tracker.append_timeline(
                    state, f"Stage 4b ({i}/{len(tasks)}) completed ({res4b.elapsed_sec:.1f}s)"
                )
                status_tracker.save_status(sandbox_root, state)
        else:
            m_imp, e_imp = _pick_model(models_cfg, "implement", "high")
            res4 = agy_runner.run_agy_detailed(
                sandbox_root,
                "Stage 4: Single-Shot Core Implementation",
                prompts.stage4_single_impl_prompt(
                    plan.get("spec_summary", ""),
                    plan.get("implementation_prompt", ""),
                    lang=lang,
                ),
                model=m_imp,
                effort=e_imp,
                timeout=STAGE_TIMEOUTS["stage4_single"],
                **opts,
            )
            meta.record(res4)
            status_tracker.absorb_agent_milestone_edits(sandbox_root, state)


def _run_stage5(
    state: dict[str, Any],
    sandbox_root: Path,
    plan: dict[str, Any],
    cfg: PipelineConfig,
) -> None:
    if status_tracker.is_stage_done(state, "stage5"):
        print("[SKIP] [Stage 5] Already completed in previous run.", flush=True)
        return
    models_cfg = plan.get("models") or {}
    test_cmd = plan.get("test_command", "")
    lang = cfg.prompt_language
    opts = _runner_opts(cfg)

    with _stage_scope(state, sandbox_root, "stage5", "Stage 5") as meta:
        if state.get("stage5_r1_done"):
            debug_out = state.get("stage5_r1_output", "")
            r1_passed = bool(state.get("stage5_r1_passed"))
            print("[SKIP] [Stage 5 Round 1] Already completed in previous run.", flush=True)
        else:
            m_dbg, e_dbg = _pick_model(models_cfg, "debug", "medium")
            res_r1 = agy_runner.run_agy_detailed(
                sandbox_root,
                "Stage 5 (Round 1): Local Build & Verification",
                prompts.stage5_debug_prompt(test_cmd, round_idx=1, lang=lang),
                model=m_dbg,
                effort=e_dbg,
                timeout=STAGE_TIMEOUTS["stage5_r1"],
                **opts,
            )
            debug_out = res_r1.output
            r1_passed = "[TESTS: PASSED]" in debug_out
            meta.record(res_r1)
            state["stage5_r1_done"] = True
            state["stage5_r1_passed"] = r1_passed
            state["stage5_r1_output"] = debug_out[-4000:]
            status_tracker.mark_stage(
                state,
                "stage5",
                "in_progress",
                model=meta.model,
                elapsed_sec=meta.elapsed,
                note="Round 1 passed" if r1_passed else "Round 1 failed; escalating to Round 2",
            )
            status_tracker.append_timeline(
                state,
                f"Stage 5 Round 1 {'passed' if r1_passed else 'failed'} "
                f"({meta.model}, {res_r1.elapsed_sec:.1f}s)",
            )
            status_tracker.save_status(sandbox_root, state)

        meta.note = "Passed on Round 1"
        if not r1_passed:
            m_esc, e_esc = _pick_model(models_cfg, "debug_escalation", "high")
            res_r2 = agy_runner.run_agy_detailed(
                sandbox_root,
                "Stage 5 (Round 2 Escalation): Deep Debug & Remediation",
                prompts.stage5_debug_prompt(test_cmd, round_idx=2, prev_log=debug_out, lang=lang),
                model=m_esc,
                effort=e_esc,
                timeout=STAGE_TIMEOUTS["stage5_r2"],
                **opts,
            )
            meta.record(res_r2)
            meta.note = (
                "Passed on Round 2"
                if "[TESTS: PASSED]" in res_r2.output
                else "Round 2 finished (tests still failing)"
            )
            status_tracker.append_timeline(
                state, f"Stage 5 Round 2 finished ({meta.model}, {res_r2.elapsed_sec:.1f}s)"
            )
        status_tracker.absorb_agent_milestone_edits(sandbox_root, state)


def _run_stage6(
    state: dict[str, Any],
    sandbox_root: Path,
    plan: dict[str, Any],
    cfg: PipelineConfig,
) -> str:
    if status_tracker.is_stage_done(state, "stage6") and (state.get("stage6_output") or "").strip():
        print("[SKIP] [Stage 6] Already completed in previous run.", flush=True)
        return state["stage6_output"]
    m_gf, e_gf = _pick_model(plan.get("models") or {}, "goldfish", "high")
    with _stage_scope(state, sandbox_root, "stage6", "Stage 6") as meta:
        res6 = agy_runner.run_agy_detailed(
            sandbox_root,
            "Stage 6: Goldfish Stateless Red-Team Review",
            prompts.stage6_goldfish_prompt(plan.get("test_command", ""), lang=cfg.prompt_language),
            model=m_gf,
            effort=e_gf,
            timeout=STAGE_TIMEOUTS["stage6"],
            **_runner_opts(cfg),
        )
        meta.record(res6)
        state["stage6_output"] = res6.output
        verified = "[STATUS: VERIFIED]" in res6.output
        meta.note = "VERIFIED" if verified else "NEEDS_REVIEW"
        if verified:
            status_tracker.mark_all_milestones(state, "done", note="Final review verified")
    return state["stage6_output"]


def run_pipeline(outer_drop_dir: Path, cfg: PipelineConfig, *, fresh: bool = False) -> None:
    print(f"\n{'=' * 66}\n[*] New task package detected: {outer_drop_dir.name}", flush=True)
    if not prep.wait_until_stable(outer_drop_dir):
        print("[!] Drop folder is empty or timed out while stabilizing; skipping.", flush=True)
        return

    spec_kind, spec_files = _discover_spec_files(outer_drop_dir)
    if not spec_files:
        print(
            f"[!] Invalid package (must contain at least one .pdf or spec.md): {outer_drop_dir.name}",
            flush=True,
        )
        return

    sandbox_root = cfg.sandbox_dir / outer_drop_dir.name
    state, excluded_pdfs = _init_or_resume_sandbox(
        outer_drop_dir, sandbox_root, spec_kind, spec_files, cfg, fresh=fresh
    )

    try:
        _run_plan_stage(
            state,
            sandbox_root,
            cfg,
            "stage1",
            "Stage 1",
            "Stage 1: Planning & Dynamic Model Selection",
            prompts.stage1_plan_prompt(cfg.archive_routes.keys(), lang=cfg.prompt_language),
            "high",
        )
        _run_plan_stage(
            state,
            sandbox_root,
            cfg,
            "stage2",
            "Stage 2",
            "Stage 2: Stateless Plan & Structure Audit",
            prompts.stage2_audit_plan_prompt(lang=cfg.prompt_language),
            "medium",
        )

        plan = prep.load_plan_json(sandbox_root / "_PLAN.json")
        _run_stage4(state, sandbox_root, plan, cfg)
        _run_stage5(state, sandbox_root, plan, cfg)
        review_out = _run_stage6(state, sandbox_root, plan, cfg)
    except _StageFailed:
        return

    timing_summary = status_tracker.format_timing_summary(state)
    verified = "[STATUS: VERIFIED]" in review_out
    state["overall_status"] = "VERIFIED" if verified else "NEEDS_REVIEW"
    status_tracker.save_status(sandbox_root, state)

    review_dir = sandbox_root / spec_files[0].relative_to(outer_drop_dir).parent
    review_dir.mkdir(parents=True, exist_ok=True)
    (review_dir / "AI_FINAL_REVIEW.md").write_text(review_out, encoding="utf-8")
    _cleanup_sandbox_artifacts(sandbox_root)
    prep.restore_excluded_files(outer_drop_dir, sandbox_root, excluded_pdfs)

    if verified:
        domain = plan.get("domain", cfg.default_domain)
        dest_root = cfg.resolve_archive_dir(domain)
        final_dest = _unique_dest(dest_root, outer_drop_dir.name)
        shutil.move(str(sandbox_root), str(final_dest))
        shutil.move(str(outer_drop_dir), str(_unique_dest(cfg.processed_dir, outer_drop_dir.name)))
        print(
            f"[VERIFIED] Domain: {domain} | {timing_summary}\n"
            f"           Archived deliverable to: {final_dest}",
            flush=True,
        )
    else:
        review_dest = _unique_dest(cfg.needs_review_dir, outer_drop_dir.name)
        shutil.move(str(sandbox_root), str(review_dest))
        print(
            f"[NEEDS REVIEW] {timing_summary}\n"
            f"               Preserved full workspace at: {review_dest}",
            flush=True,
        )


class DropHandler(FileSystemEventHandler):
    def __init__(self, cfg: PipelineConfig, *, fresh: bool = False) -> None:
        self.cfg = cfg
        self.fresh = fresh
        self.active: set[Path] = set()

    def on_created(self, event) -> None:
        src = Path(event.src_path)
        if src == self.cfg.watch_dir:
            return
        try:
            top = self.cfg.watch_dir / src.relative_to(self.cfg.watch_dir).parts[0]
        except Exception:
            return
        if not top.is_dir() or top in self.active:
            return
        self.active.add(top)
        try:
            run_pipeline(top, self.cfg, fresh=self.fresh)
        finally:
            self.active.discard(top)


def _apply_lang_override(cfg: PipelineConfig, lang_override: str | None) -> PipelineConfig:
    if not lang_override:
        return cfg
    return replace(cfg, prompt_language=normalize_prompt_language(lang_override))


def run_doctor(config_path: Path | None = None, lang_override: str | None = None) -> int:
    """Run environment diagnostics without starting the Watchdog observer."""
    print("=" * 64)
    print("Spec-Driven Autonomous Coding Pipeline — Environment Doctor")
    print("=" * 64)

    cfg: PipelineConfig | None = None

    # 1. Check config.yaml presence and YAML/schema validity
    target_cfg = resolve_config_path(config_path)
    if not target_cfg.is_file():
        print(f"[MISSING] config.yaml: Not found ({target_cfg})")
        print("          -> Copy template: cp config.example.yaml config.yaml")
        cfg = _apply_lang_override(load_config(target_cfg, warn_missing=False), lang_override)
        if lang_override:
            print(
                f"          CLI language override: prompt_language={cfg.prompt_language}"
            )
    else:
        try:
            cfg = _apply_lang_override(load_config(target_cfg, warn_missing=False), lang_override)
            print(f"[OK]      config.yaml: Valid ({cfg.config_path})")
            print(
                f"          watch_dir={cfg.watch_dir} | sandbox_dir={cfg.sandbox_dir} | "
                f"prompt_language={cfg.prompt_language}"
            )
        except ValueError as exc:
            print(f"[MISSING] config.yaml: Invalid format ({exc})")

    # 2. Check agy CLI availability in PATH
    agy_path = agy_runner.find_agy_binary()
    if agy_path:
        print(f"[OK]      agy CLI: {agy_path}")
    else:
        print("[MISSING] agy CLI: 'agy' executable not found in PATH")
        print("          -> Install and authenticate Antigravity CLI (agy), then ensure it is on PATH.")

    # 3. Check ~/.gemini/skills/goldfish-review/SKILL.md
    skill_path = Path.home() / ".gemini" / "skills" / "goldfish-review" / "SKILL.md"
    if skill_path.is_file():
        print(f"[OK]      goldfish-review skill: {skill_path}")
    else:
        print(f"[MISSING] goldfish-review skill: Not found at {skill_path}")
        print("          -> Copy template from: skills/goldfish-review/SKILL.md")

    # 4. Probe locally installed build/test tools
    extra_tool_dirs = cfg.extra_tool_dirs if cfg is not None else []
    tools_output = prep.detect_local_tools(extra_tool_dirs)
    if tools_output.startswith("("):
        print(f"[MISSING] Local build/test tools: {tools_output}")
    else:
        tools_inline = ", ".join(tools_output.splitlines())
        print(f"[OK]      Local tools detected: {tools_inline}")

    # 5. Preview effective per-stage model routing when agy and config are available
    if cfg is not None:
        policy = cfg.model_policy
        print(
            f"[INFO]    model_policy: prefer_google={policy.prefer_google_models} | "
            f"strict_google={policy.strict_google_models} | "
            f"deny={list(policy.deny_patterns) or 'none'}"
        )
        if agy_path:
            raw_models = agy_runner.fetch_live_models(
                prefer_google_models=policy.prefer_google_models,
                policy=policy,
            )
            live_models = agy_runner.parse_live_model_ids(raw_models)
            if live_models:
                print(f"[OK]      Eligible live models ({len(live_models)}): {', '.join(live_models[:6])}")
                for role in DEFAULT_STAGE_EFFORTS:
                    route = cfg.model_routing.get(role) or StageModelRoute()
                    cands, eff = agy_runner.resolve_stage_candidates(role, route, live_models, policy)
                    fallback = "abort (strict)" if policy.strict_google_models else f"auto (effort={eff})"
                    chain = " -> ".join(cands + [fallback]) if cands else fallback
                    print(f"          route[{role}]: {chain}")
            else:
                print("[WARN]    No eligible live models returned by `agy models`.")

    print("=" * 64)
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pipeline",
        description="Spec-Driven Autonomous Coding Pipeline",
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="Check config.yaml, agy CLI, Goldfish skill, and local build/test tools then exit.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to a custom config.yaml file (overrides PIPELINE_CONFIG).",
    )
    parser.add_argument(
        "--lang",
        type=str,
        default=None,
        help="Override prompt and review language for this run ('en' or 'zh-TW').",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Ignore any existing _STATE.json checkpoint and restart from Stage 0.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process existing packages in watch_dir and exit without starting the file watcher.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.lang:
        try:
            args.lang = normalize_prompt_language(args.lang)
        except ValueError as exc:
            parser.error(str(exc))

    if args.doctor:
        return run_doctor(args.config, args.lang)

    cfg = _apply_lang_override(load_config(args.config, warn_missing=True), args.lang)
    cfg.watch_dir.mkdir(parents=True, exist_ok=True)
    cfg.sandbox_dir.mkdir(parents=True, exist_ok=True)
    mode_label = "single-run (--once)" if args.once else "watch"
    resume_label = "fresh (--fresh)" if args.fresh else "checkpoint-resume"
    print(
        f"[READY] Spec-Driven Coding Pipeline started ({mode_label} | {resume_label}) | "
        f"watch_dir: {cfg.watch_dir} | sandbox_dir: {cfg.sandbox_dir} | "
        f"prompt_language: {cfg.prompt_language}",
        flush=True,
    )

    try:
        for existing in sorted(p for p in cfg.watch_dir.iterdir() if p.is_dir()):
            run_pipeline(existing, cfg, fresh=args.fresh)
    except KeyboardInterrupt:
        return 130

    if args.once:
        return 0

    observer = Observer()
    observer.schedule(DropHandler(cfg, fresh=args.fresh), str(cfg.watch_dir), recursive=True)
    observer.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        observer.stop()
    observer.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
