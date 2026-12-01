from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

STATUS_FILENAME = "_STATUS.md"
STATE_FILENAME = "_STATE.json"

PIPELINE_STAGES: list[tuple[str, str]] = [
    ("stage0", "Stage 0: Environment Snapshot & Spec Extraction"),
    ("stage1", "Stage 1: Planning & Dynamic Model Selection"),
    ("stage2", "Stage 2: Stateless Plan & Structure Audit"),
    ("stage4", "Stage 4: Core Implementation"),
    ("stage5", "Stage 5: Local Build, Test & Debugging"),
    ("stage6", "Stage 6: Goldfish Stateless Red-Team Review"),
]

_ICON = {
    "done": "[x]",
    "in_progress": "[~]",
    "failed": "[!]",
    "interrupted": "[!]",
    "pending": "[ ]",
    "skipped": "[-]",
}


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def compute_source_fingerprint(src_dir: Path) -> str:
    """Compute a deterministic fingerprint over all files (relative path, size, mtime) in a drop folder."""
    h = hashlib.sha256()
    root = src_dir.resolve()
    entries = sorted(p for p in root.rglob("*") if p.is_file())
    for p in entries:
        try:
            st = p.stat()
        except OSError:
            continue
        rel = p.relative_to(root).as_posix()
        h.update(f"{rel}|{st.st_size}|{int(st.st_mtime)}\n".encode("utf-8"))
    return h.hexdigest()[:16]


def load_state(sandbox_root: Path) -> dict[str, Any] | None:
    state_path = sandbox_root / STATE_FILENAME
    if not state_path.is_file():
        return None
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def can_resume(sandbox_root: Path, task_name: str, fingerprint: str) -> dict[str, Any] | None:
    """Return resumable state if sandbox contains an unfinished checkpoint for the same task fingerprint."""
    state = load_state(sandbox_root)
    if not state:
        return None
    if state.get("task_name") != task_name or state.get("source_fingerprint") != fingerprint:
        return None
    if state.get("overall_status") == "VERIFIED":
        return None
    return state


def create_initial_state(
    task_name: str,
    fingerprint: str,
    excluded_pdfs: list[Path],
    spec_chars: int,
    rendered_pages: int,
    stage0_elapsed_sec: float = 0.0,
) -> dict[str, Any]:
    now = _now_str()
    return {
        "task_name": task_name,
        "source_fingerprint": fingerprint,
        "created_at": now,
        "updated_at": now,
        "overall_status": "RUNNING",
        "domain": "PENDING",
        "execution_mode": "PENDING",
        "excluded_pdfs": [p.as_posix() for p in excluded_pdfs],
        "spec_chars": spec_chars,
        "rendered_pages": rendered_pages,
        "stages": {
            sid: {
                "status": "done" if sid == "stage0" else "pending",
                "model": "local" if sid == "stage0" else "",
                "elapsed_sec": round(stage0_elapsed_sec, 1) if sid == "stage0" else 0.0,
                "note": f"{rendered_pages} visual pages" if sid == "stage0" else "",
            }
            for sid, _ in PIPELINE_STAGES
        },
        "milestones": [],
        "batch_tasks": [],
        "stage4_skeleton_done": False,
        "stage5_r1_done": False,
        "stage5_r1_output": "",
        "stage5_r1_passed": False,
        "stage6_output": "",
        "last_error": "",
        "timeline": [
            f"{now} | Stage 0 completed (spec {spec_chars} chars, "
            f"{rendered_pages} visual pages, {_format_duration(stage0_elapsed_sec)})"
        ],
    }


def reconcile_resume_state(sandbox_root: Path, state: dict[str, Any]) -> bool:
    """
    Validate checkpoint consistency against actual files in the sandbox:
    - Return False to rebuild Stage 0 if `_CLEAN_SPEC.md` is missing.
    - Reset stage1..stage6 to pending if `_PLAN.json` is missing.
    - Convert any stale `in_progress` stage back to `interrupted` so it re-runs.
    """
    if not (sandbox_root / "_CLEAN_SPEC.md").is_file():
        return False

    stages = state.setdefault("stages", {})
    for sid, _ in PIPELINE_STAGES:
        entry = stages.setdefault(
            sid, {"status": "pending", "model": "", "elapsed_sec": 0.0, "note": ""}
        )
        if entry.get("status") == "in_progress":
            entry["status"] = "interrupted"

    if not (sandbox_root / "_PLAN.json").is_file():
        for sid in ("stage1", "stage2", "stage4", "stage5", "stage6"):
            if stages.get(sid, {}).get("status") == "done":
                stages[sid]["status"] = "pending"
        state["stage4_skeleton_done"] = False
        state["stage5_r1_done"] = False
        state["stage5_r1_passed"] = False
        state["stage5_r1_output"] = ""
        state["stage6_output"] = ""

    if stages.get("stage6", {}).get("status") == "done" and not (state.get("stage6_output") or "").strip():
        stages["stage6"]["status"] = "pending"

    state.setdefault(
        "stage5_r1_done",
        bool(state.get("stage5_r1_passed") or state.get("stage5_r1_output")),
    )
    state.setdefault("stage6_output", "")
    return True


def is_stage_done(state: dict[str, Any], stage_id: str) -> bool:
    return state.get("stages", {}).get(stage_id, {}).get("status") == "done"


def completed_stage_ids(state: dict[str, Any]) -> list[str]:
    return [sid for sid, _ in PIPELINE_STAGES if is_stage_done(state, sid)]


def format_timing_summary(state: dict[str, Any]) -> str:
    """Format per-stage and total elapsed duration summary."""
    stages = state.get("stages", {})
    parts: list[str] = []
    total = 0.0
    for sid, _ in PIPELINE_STAGES:
        sec = float(stages.get(sid, {}).get("elapsed_sec") or 0.0)
        if sec > 0:
            total += sec
            parts.append(f"{sid}={_format_duration(sec)}")
    detail = f" ({', '.join(parts)})" if parts else ""
    return f"total {_format_duration(total)}{detail}"


def sync_plan_into_state(state: dict[str, Any], plan: dict[str, Any], source_stage: str) -> None:
    """Populate or update milestones and BATCH_FAST subtasks from `_PLAN.json`."""
    state["domain"] = plan.get("domain", state.get("domain", "GENERAL"))
    state["execution_mode"] = plan.get("execution_mode", "SINGLE_STRONG")

    existing_ms = {
        m["title"]: m for m in state.get("milestones", []) if isinstance(m, dict) and m.get("title")
    }
    raw_milestones = plan.get("milestones") or []

    new_milestones: list[dict[str, Any]] = []
    for item in raw_milestones:
        title = str(item).strip()
        if not title:
            continue
        prev = existing_ms.get(title)
        new_milestones.append(prev if prev else {"title": title, "status": "pending", "note": ""})

    if not new_milestones:
        if state["execution_mode"] == "BATCH_FAST" and plan.get("sub_tasks"):
            for i, t in enumerate(plan["sub_tasks"], 1):
                short = str(t).strip().splitlines()[0][:80]
                title = f"Sub-task {i}: {short}"
                prev = existing_ms.get(title)
                new_milestones.append(
                    prev if prev else {"title": title, "status": "pending", "note": ""}
                )
        else:
            fallback_titles = [
                "Core functionality and interface implementation",
                "Local build and automated test verification",
                "Goldfish stateless specification and red-team review",
            ]
            for title in fallback_titles:
                prev = existing_ms.get(title)
                new_milestones.append(
                    prev if prev else {"title": title, "status": "pending", "note": ""}
                )

    state["milestones"] = new_milestones

    sub_tasks = plan.get("sub_tasks") or []
    prev_batches = state.get("batch_tasks") or []
    if state["execution_mode"] == "BATCH_FAST" and sub_tasks:
        new_batches = []
        for idx, task_text in enumerate(sub_tasks):
            summary = str(task_text).strip().splitlines()[0][:90]
            prev_status = (
                prev_batches[idx].get("status", "pending")
                if idx < len(prev_batches) and isinstance(prev_batches[idx], dict)
                else "pending"
            )
            new_batches.append({"index": idx + 1, "summary": summary, "status": prev_status})
        state["batch_tasks"] = new_batches
    else:
        state["batch_tasks"] = []

    append_timeline(
        state,
        f"{source_stage} synced plan to {STATUS_FILENAME} "
        f"(mode: {state['execution_mode']}, milestones: {len(new_milestones)})",
    )


def mark_stage(
    state: dict[str, Any],
    stage_id: str,
    status: str,
    model: str = "",
    elapsed_sec: float | None = None,
    note: str = "",
) -> None:
    entry = state["stages"].setdefault(
        stage_id, {"status": "pending", "model": "", "elapsed_sec": 0.0, "note": ""}
    )
    entry["status"] = status
    if model:
        entry["model"] = model
    if elapsed_sec is not None:
        entry["elapsed_sec"] = round(elapsed_sec, 1)
    if note:
        entry["note"] = note
    state["updated_at"] = _now_str()


def mark_all_milestones(state: dict[str, Any], status: str, note: str = "") -> None:
    for m in state.get("milestones", []):
        if m.get("status") != "done":
            m["status"] = status
            if note and not m.get("note"):
                m["note"] = note


def absorb_agent_milestone_edits(sandbox_root: Path, state: dict[str, Any]) -> None:
    """Sync checkbox updates made by an agent inside `_STATUS.md` back into state."""
    status_path = sandbox_root / STATUS_FILENAME
    if not status_path.is_file() or not state.get("milestones"):
        return
    try:
        lines = status_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    ms_by_title = {m["title"]: m for m in state["milestones"] if m.get("title")}
    for ln in lines:
        stripped = ln.strip()
        for prefix, st in (
            ("- [x] ", "done"),
            ("- [X] ", "done"),
            ("- [~] ", "in_progress"),
            ("- [!] ", "failed"),
        ):
            if stripped.startswith(prefix):
                rest = stripped[len(prefix) :]
                title = rest.split(" — ", 1)[0].strip()
                if title in ms_by_title:
                    ms_by_title[title]["status"] = st
                    if " — " in rest:
                        ms_by_title[title]["note"] = rest.split(" — ", 1)[1].strip()
                break


def append_timeline(state: dict[str, Any], message: str) -> None:
    now = _now_str()
    state["updated_at"] = now
    timeline = state.setdefault("timeline", [])
    timeline.append(f"{now} | {message}")
    if len(timeline) > 40:
        state["timeline"] = timeline[-40:]


def _calc_progress_pct(state: dict[str, Any]) -> int:
    stages = state.get("stages", {})
    total = len(PIPELINE_STAGES)
    if total == 0:
        return 0
    done = sum(1 for sid, _ in PIPELINE_STAGES if stages.get(sid, {}).get("status") == "done")
    in_prog = sum(1 for sid, _ in PIPELINE_STAGES if stages.get(sid, {}).get("status") == "in_progress")
    pct = int(((done + 0.4 * in_prog) / total) * 100)
    return min(100, max(0, pct))


def _format_duration(seconds: float) -> str:
    if seconds <= 0:
        return "-"
    sec = int(seconds)
    m, s = divmod(sec, 60)
    return f"{m}m{s:02d}s" if m else f"{s}s"


def render_status_markdown(state: dict[str, Any]) -> str:
    pct = _calc_progress_pct(state)
    lines = [
        f"# Task Progress: {state.get('task_name', '')}",
        "",
        f"- **Status**: `{state.get('overall_status', 'RUNNING')}` (Pipeline completion: **{pct}%**)",
        f"- **Domain**: `{state.get('domain', 'PENDING')}` | **Execution Mode**: `{state.get('execution_mode', 'PENDING')}`",
        f"- **Created**: {state.get('created_at', '-')} | **Updated**: {state.get('updated_at', '-')}",
        f"- **Spec Summary**: {state.get('spec_chars', 0)} chars, {state.get('rendered_pages', 0)} rendered visual pages",
    ]
    if state.get("last_error"):
        lines.append(f"- **Last Error / Interruption**: {state['last_error']}")

    lines += ["", "## Pipeline Stages", ""]
    stages = state.get("stages", {})
    for sid, label in PIPELINE_STAGES:
        info = stages.get(sid, {})
        st = info.get("status", "pending")
        icon = _ICON.get(st, "[ ]")
        meta = []
        if info.get("model"):
            meta.append(f"model=`{info['model']}`")
        if info.get("elapsed_sec"):
            meta.append(_format_duration(float(info["elapsed_sec"])))
        if info.get("note"):
            meta.append(info["note"])
        suffix = f" ({' / '.join(meta)})" if meta else ""
        lines.append(f"- {icon} {label}{suffix}")

    lines += ["", "## Implementation Milestones (from `_PLAN.json`)", ""]
    milestones = state.get("milestones") or []
    if not milestones:
        lines.append("- [ ] (Populated automatically after Stage 1 planning)")
    else:
        for m in milestones:
            icon = _ICON.get(m.get("status", "pending"), "[ ]")
            note_str = f" — {m['note']}" if m.get("note") else ""
            lines.append(f"- {icon} {m['title']}{note_str}")

    batch_tasks = state.get("batch_tasks") or []
    if batch_tasks:
        lines += ["", "## Batch Implementation Sub-tasks (`BATCH_FAST`)", ""]
        skel_icon = "[x]" if state.get("stage4_skeleton_done") else "[ ]"
        lines.append(f"- {skel_icon} 4a. Interface skeleton lock")
        for bt in batch_tasks:
            icon = _ICON.get(bt.get("status", "pending"), "[ ]")
            lines.append(f"- {icon} 4b-{bt['index']}. {bt['summary']}")

    lines += ["", "## Timeline", ""]
    for item in state.get("timeline", []):
        lines.append(f"- {item}")

    return "\n".join(lines) + "\n"


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write text via a temp file + os.replace to prevent corrupted checkpoints."""
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def save_status(sandbox_root: Path, state: dict[str, Any]) -> None:
    """Atomically persist both `_STATE.json` (machine checkpoint) and `_STATUS.md` (human/agent status)."""
    state["updated_at"] = _now_str()
    _atomic_write_text(
        sandbox_root / STATE_FILENAME,
        json.dumps(state, ensure_ascii=False, indent=2),
    )
    _atomic_write_text(
        sandbox_root / STATUS_FILENAME,
        render_status_markdown(state),
    )
