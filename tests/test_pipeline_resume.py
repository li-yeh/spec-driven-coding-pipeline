from __future__ import annotations

import json
from pathlib import Path

import pytest

from pipeline import agy_runner, main as pipeline_main, prep, status_tracker
from pipeline.config import PipelineConfig


def _make_config(root: Path) -> PipelineConfig:
    return PipelineConfig(
        watch_dir=root / "dropzone",
        sandbox_dir=root / "active_sandbox",
        processed_dir=root / "processed_drops",
        needs_review_dir=root / "needs_review",
        archive_routes={"GENERAL": root / "archive" / "general"},
        default_domain="GENERAL",
        prompt_language="en",
        prefer_google_models=True,
    )


def _create_pdf_drop(drop_root: Path, name: str = "demo_pkg") -> Path:
    try:
        fitz = pytest.importorskip("pymupdf")
    except pytest.skip.Exception:
        fitz = pytest.importorskip("fitz")

    task_dir = drop_root / name
    (task_dir / "src").mkdir(parents=True)
    (task_dir / "src" / "top.v").write_text("module top; endmodule\n", encoding="utf-8")

    doc = fitz.open()
    try:
        pg = doc.new_page()
        pg.insert_text((72, 72), "Demo Spec: build module top", color=(0, 0, 0))
        doc.save(str(task_dir / "Spec.pdf"))
    finally:
        doc.close()
    return task_dir


def _sample_plan(mode: str = "SINGLE_STRONG") -> dict:
    return {
        "domain": "GENERAL",
        "spec_summary": "build top",
        "milestones": ["Implement core module", "Run verification suite"],
        "execution_mode": mode,
        "test_command": "echo ok",
        "models": {
            "implement": {"model": "gemini-4-neon-high", "effort": "high"},
            "batch_worker": {"model": "gemini-3.8-flash-medium", "effort": "medium"},
            "debug": {"model": "gemini-4-neon-medium", "effort": "medium"},
            "debug_escalation": {"model": "gemini-4-neon-xhigh", "effort": "high"},
            "goldfish": {"model": "gemini-4-neon-xhigh", "effort": "high"},
        },
        "implementation_prompt": "edit src/top.v",
        "skeleton_prompt": "lock headers" if mode == "BATCH_FAST" else "",
        "sub_tasks": ["task A", "task B", "task C"] if mode == "BATCH_FAST" else [],
    }


def test_resume_from_stage5_failure_skips_completed_stages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config(tmp_path)
    task_dir = _create_pdf_drop(cfg.watch_dir, "lab_resume")
    called_steps: list[str] = []
    fail_once = {"stage5": True}

    def fake_detailed(cwd: Path, step_name: str, prompt: str, **kwargs) -> agy_runner.AgyRunResult:
        called_steps.append(step_name)
        if "Stage 1" in step_name or "Stage 2" in step_name:
            (cwd / "_PLAN.json").write_text(json.dumps(_sample_plan("SINGLE_STRONG")), encoding="utf-8")
            return agy_runner.AgyRunResult(output="PLAN_OK", model_used="gemini-4-neon-high", elapsed_sec=1.0)
        if "Stage 4" in step_name:
            (cwd / "src" / "top.v").write_text("module top; /* impl */ endmodule\n", encoding="utf-8")
            return agy_runner.AgyRunResult(output="IMPL_OK", model_used="gemini-4-neon-high", elapsed_sec=1.2)
        if "Stage 5" in step_name:
            if fail_once["stage5"]:
                fail_once["stage5"] = False
                raise RuntimeError("simulated stage 5 crash")
            return agy_runner.AgyRunResult(output="all good\n[TESTS: PASSED]", model_used="auto", elapsed_sec=0.8)
        if "Stage 6" in step_name:
            assert "echo ok" in prompt
            return agy_runner.AgyRunResult(output="review ok\n[STATUS: VERIFIED]", model_used="auto", elapsed_sec=0.6)
        return agy_runner.AgyRunResult(output="OK", model_used="auto", elapsed_sec=0.1)

    monkeypatch.setattr(prep, "wait_until_stable", lambda *a, **kw: True)
    monkeypatch.setattr(agy_runner, "fetch_live_models", lambda **kw: "gemini-4-neon-high")
    monkeypatch.setattr(agy_runner, "run_agy_detailed", fake_detailed)

    # First run: Stage 5 fails -> sandbox checkpoint must remain intact
    pipeline_main.run_pipeline(task_dir, cfg)

    sb = cfg.sandbox_dir / "lab_resume"
    assert sb.is_dir()
    state = status_tracker.load_state(sb)
    assert state is not None
    assert state["overall_status"] == "FAILED"
    assert state["stages"]["stage1"]["status"] == "done"
    assert state["stages"]["stage2"]["status"] == "done"
    assert state["stages"]["stage4"]["status"] == "done"
    assert state["stages"]["stage5"]["status"] == "failed"
    assert (sb / "_STATUS.md").is_file()
    assert len(called_steps) == 4

    # Second run: auto-resume -> only Stage 5 and Stage 6 execute
    called_steps.clear()
    pipeline_main.run_pipeline(task_dir, cfg)

    assert len(called_steps) == 2
    assert "Stage 5" in called_steps[0]
    assert "Stage 6" in called_steps[1]

    archived = cfg.archive_routes["GENERAL"] / "lab_resume"
    assert archived.is_dir()
    assert (archived / "Spec.pdf").is_file()
    assert (archived / "AI_FINAL_REVIEW.md").is_file()
    assert not (archived / "_STATE.json").exists()
    assert not (archived / "_STATUS.md").exists()
    assert "/* impl */" in (archived / "src" / "top.v").read_text(encoding="utf-8")
    assert (cfg.processed_dir / "lab_resume").is_dir()


def test_batch_fast_resumes_mid_subtask_after_keyboard_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config(tmp_path)
    task_dir = _create_pdf_drop(cfg.watch_dir, "lab_batch")
    called_steps: list[str] = []
    interrupt_task2 = {"flag": True}

    def fake_detailed(cwd: Path, step_name: str, prompt: str, **kwargs) -> agy_runner.AgyRunResult:
        called_steps.append(step_name)
        if "Stage 1" in step_name or "Stage 2" in step_name:
            (cwd / "_PLAN.json").write_text(json.dumps(_sample_plan("BATCH_FAST")), encoding="utf-8")
        if "(2/3)" in step_name and interrupt_task2["flag"]:
            interrupt_task2["flag"] = False
            raise KeyboardInterrupt()
        if "Stage 5" in step_name:
            return agy_runner.AgyRunResult(output="[TESTS: PASSED]", model_used="auto", elapsed_sec=0.5)
        if "Stage 6" in step_name:
            return agy_runner.AgyRunResult(output="[STATUS: VERIFIED]", model_used="auto", elapsed_sec=0.5)
        return agy_runner.AgyRunResult(output="OK", model_used="auto", elapsed_sec=0.5)

    monkeypatch.setattr(prep, "wait_until_stable", lambda *a, **kw: True)
    monkeypatch.setattr(agy_runner, "fetch_live_models", lambda **kw: "gemini-4-neon-high")
    monkeypatch.setattr(agy_runner, "run_agy_detailed", fake_detailed)

    with pytest.raises(KeyboardInterrupt):
        pipeline_main.run_pipeline(task_dir, cfg)

    sb = cfg.sandbox_dir / "lab_batch"
    state = status_tracker.load_state(sb)
    assert state is not None
    assert state["overall_status"] == "INTERRUPTED"
    assert state["stage4_skeleton_done"] is True
    assert state["batch_tasks"][0]["status"] == "done"
    assert state["batch_tasks"][1]["status"] == "in_progress"

    called_steps.clear()
    pipeline_main.run_pipeline(task_dir, cfg)
    assert called_steps == [
        "Stage 4b: Batch Worker (2/3)",
        "Stage 4b: Batch Worker (3/3)",
        "Stage 5 (Round 1): Local Build & Verification",
        "Stage 6: Goldfish Stateless Red-Team Review",
    ]


def test_stage5_round2_resume_and_fresh_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config(tmp_path)
    task_dir = _create_pdf_drop(cfg.watch_dir, "lab_r2")
    called_steps: list[str] = []
    r2_fail = {"flag": True}

    def fake_detailed(cwd: Path, step_name: str, prompt: str, **kwargs) -> agy_runner.AgyRunResult:
        called_steps.append(step_name)
        if "Stage 1" in step_name or "Stage 2" in step_name:
            (cwd / "_PLAN.json").write_text(json.dumps(_sample_plan("SINGLE_STRONG")), encoding="utf-8")
            return agy_runner.AgyRunResult(output="PLAN_OK", model_used="auto", elapsed_sec=0.3)
        if "Round 1" in step_name:
            return agy_runner.AgyRunResult(output="compile error\n[TESTS: FAILED]", model_used="m1", elapsed_sec=0.4)
        if "Round 2" in step_name:
            assert "compile error" in prompt
            if r2_fail["flag"]:
                r2_fail["flag"] = False
                raise RuntimeError("round2 transient failure")
            return agy_runner.AgyRunResult(output="fixed\n[TESTS: PASSED]", model_used="m2", elapsed_sec=0.5)
        if "Stage 6" in step_name:
            return agy_runner.AgyRunResult(output="[STATUS: VERIFIED]", model_used="m3", elapsed_sec=0.3)
        return agy_runner.AgyRunResult(output="OK", model_used="m0", elapsed_sec=0.2)

    monkeypatch.setattr(prep, "wait_until_stable", lambda *a, **kw: True)
    monkeypatch.setattr(agy_runner, "fetch_live_models", lambda **kw: "gemini-4-neon-high")
    monkeypatch.setattr(agy_runner, "run_agy_detailed", fake_detailed)

    # Run 1: Round 1 fails tests, Round 2 crashes
    pipeline_main.run_pipeline(task_dir, cfg)
    sb = cfg.sandbox_dir / "lab_r2"
    state = status_tracker.load_state(sb)
    assert state is not None
    assert state["stage5_r1_done"] is True
    assert state["stage5_r1_passed"] is False

    # Run 2 with fresh=True: restarts from Stage 1
    r2_fail["flag"] = True
    called_steps.clear()
    pipeline_main.run_pipeline(task_dir, cfg, fresh=True)
    assert "Stage 1: Planning & Spec Contract" in called_steps
    assert "Stage 5 (Round 1): Local Build & Verification" in called_steps

    # Run 3 with fresh=False: skips Stage 1/2/4 and Stage 5 Round 1, resumes at Round 2
    called_steps.clear()
    pipeline_main.run_pipeline(task_dir, cfg, fresh=False)
    assert called_steps == [
        "Stage 5 (Round 2 Escalation): Deep Debug & Remediation",
        "Stage 6: Goldfish Stateless Red-Team Review",
    ]


def test_markdown_spec_package_and_once_fresh_cli_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
watch_dir: "./dropzone"
sandbox_dir: "./active_sandbox"
processed_dir: "./processed_drops"
needs_review_dir: "./needs_review"
archive_routes:
  GENERAL: "./archive/general"
""".strip(),
        encoding="utf-8",
    )

    md_pkg = tmp_path / "dropzone" / "md_demo"
    md_pkg.mkdir(parents=True)
    (md_pkg / "spec.md").write_text("# Token Bucket Spec\n", encoding="utf-8")

    def fake_detailed(cwd: Path, step_name: str, prompt: str, **kwargs) -> agy_runner.AgyRunResult:
        if "Stage 1" in step_name or "Stage 2" in step_name:
            (cwd / "_PLAN.json").write_text(json.dumps(_sample_plan("SINGLE_STRONG")), encoding="utf-8")
        if "Stage 5" in step_name:
            return agy_runner.AgyRunResult(output="[TESTS: PASSED]", model_used="auto", elapsed_sec=0.2)
        if "Stage 6" in step_name:
            return agy_runner.AgyRunResult(output="[STATUS: VERIFIED]", model_used="auto", elapsed_sec=0.2)
        return agy_runner.AgyRunResult(output="OK", model_used="auto", elapsed_sec=0.2)

    monkeypatch.setattr(prep, "wait_until_stable", lambda *a, **kw: True)
    monkeypatch.setattr(agy_runner, "fetch_live_models", lambda **kw: "gemini-4-neon-high")
    monkeypatch.setattr(agy_runner, "run_agy_detailed", fake_detailed)

    rc = pipeline_main.main(["--config", str(cfg_file), "--once", "--fresh"])
    assert rc == 0
    assert (tmp_path / "archive" / "general" / "md_demo" / "AI_FINAL_REVIEW.md").is_file()
    assert (tmp_path / "processed_drops" / "md_demo").is_dir()


def test_simple_single_strong_skips_stage2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config(tmp_path)
    md_pkg = cfg.watch_dir / "simple_task"
    md_pkg.mkdir(parents=True)
    (md_pkg / "spec.md").write_text("# Simple Spec\n", encoding="utf-8")

    called_steps: list[str] = []

    def fake_detailed(cwd: Path, step_name: str, prompt: str, **kwargs) -> agy_runner.AgyRunResult:
        called_steps.append(step_name)
        if "Stage 1" in step_name:
            plan = _sample_plan("SINGLE_STRONG")
            plan["complexity"] = "SIMPLE"
            (cwd / "_PLAN.json").write_text(json.dumps(plan), encoding="utf-8")
        if "Stage 5" in step_name:
            return agy_runner.AgyRunResult(output="[TESTS: PASSED]", model_used="auto", elapsed_sec=0.1)
        if "Stage 6" in step_name:
            return agy_runner.AgyRunResult(output="[STATUS: VERIFIED]", model_used="auto", elapsed_sec=0.1)
        return agy_runner.AgyRunResult(output="OK", model_used="auto", elapsed_sec=0.1)

    monkeypatch.setattr(prep, "wait_until_stable", lambda *a, **kw: True)
    monkeypatch.setattr(agy_runner, "fetch_live_models", lambda **kw: "gemini-4-neon-high")
    monkeypatch.setattr(agy_runner, "run_agy_detailed", fake_detailed)

    pipeline_main.run_pipeline(md_pkg, cfg)
    assert not any("Stage 2" in s for s in called_steps)
    assert (cfg.archive_routes["GENERAL"] / "simple_task" / "AI_FINAL_REVIEW.md").is_file()


def test_strict_final_marker_and_stage6_large_patch_triggers_stage6b(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert pipeline_main._has_final_marker("All ok\n[STATUS: VERIFIED]\n", "[STATUS: VERIFIED]") is True
    assert (
        pipeline_main._has_final_marker("Cannot emit [STATUS: VERIFIED] due to bug.", "[STATUS: VERIFIED]")
        is False
    )

    cfg = _make_config(tmp_path)
    cfg = PipelineConfig(
        watch_dir=cfg.watch_dir,
        sandbox_dir=cfg.sandbox_dir,
        processed_dir=cfg.processed_dir,
        needs_review_dir=cfg.needs_review_dir,
        archive_routes=cfg.archive_routes,
        max_goldfish_patch_lines=2,  # Low threshold so a 4-line patch triggers Stage 6b
    )
    md_pkg = cfg.watch_dir / "patch_demo"
    md_pkg.mkdir(parents=True)
    (md_pkg / "spec.md").write_text("# Spec\n", encoding="utf-8")
    (md_pkg / "app.py").write_text("x = 1\n", encoding="utf-8")

    called_steps: list[str] = []

    def fake_detailed(cwd: Path, step_name: str, prompt: str, **kwargs) -> agy_runner.AgyRunResult:
        called_steps.append(step_name)
        if "Stage 1" in step_name or "Stage 2" in step_name:
            plan = _sample_plan("SINGLE_STRONG")
            plan["complexity"] = "STANDARD"
            plan["test_command"] = "python -c \"print('ok')\""
            (cwd / "_PLAN.json").write_text(json.dumps(plan), encoding="utf-8")
        elif "Stage 5" in step_name:
            return agy_runner.AgyRunResult(output="[TESTS: PASSED]", model_used="auto", elapsed_sec=0.1)
        elif "Stage 6:" in step_name:
            # Goldfish modifies 4 lines (> max_goldfish_patch_lines=2)
            (cwd / "app.py").write_text("x = 1\ny = 2\nz = 3\nw = 4\n", encoding="utf-8")
            return agy_runner.AgyRunResult(output="Fixed.\n[STATUS: VERIFIED]", model_used="auto", elapsed_sec=0.1)
        elif "Stage 6b" in step_name:
            return agy_runner.AgyRunResult(output="Recheck OK.\n[STATUS: VERIFIED]", model_used="auto", elapsed_sec=0.1)
        return agy_runner.AgyRunResult(output="OK", model_used="auto", elapsed_sec=0.1)

    monkeypatch.setattr(prep, "wait_until_stable", lambda *a, **kw: True)
    monkeypatch.setattr(agy_runner, "fetch_live_models", lambda **kw: "gemini-4-neon-high")
    monkeypatch.setattr(agy_runner, "run_agy_detailed", fake_detailed)
    monkeypatch.setattr(pipeline_main, "_run_verification_command", lambda *a, **kw: (True, "ok"))

    pipeline_main.run_pipeline(md_pkg, cfg)
    assert any("Stage 6b" in s for s in called_steps)
    assert (cfg.archive_routes["GENERAL"] / "patch_demo" / "AI_FINAL_REVIEW.md").is_file()


def test_stage6_guard_violation_restores_tb_and_blocks_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config(tmp_path)
    md_pkg = cfg.watch_dir / "tb_guard_demo"
    md_pkg.mkdir(parents=True)
    (md_pkg / "spec.md").write_text("# Spec\n", encoding="utf-8")
    (md_pkg / "top_tb.v").write_text("module top_tb; endmodule\n", encoding="utf-8")

    def fake_detailed(cwd: Path, step_name: str, prompt: str, **kwargs) -> agy_runner.AgyRunResult:
        if "Stage 1" in step_name:
            plan = _sample_plan("SINGLE_STRONG")
            plan["complexity"] = "SIMPLE"
            (cwd / "_PLAN.json").write_text(json.dumps(plan), encoding="utf-8")
        elif "Stage 5" in step_name:
            return agy_runner.AgyRunResult(output="[TESTS: PASSED]", model_used="auto", elapsed_sec=0.1)
        elif "Stage 6:" in step_name:
            # Stage 6 illicitly tampers with protected testbench
            (cwd / "top_tb.v").write_text("module top_tb; /* hacked */ endmodule\n", encoding="utf-8")
            return agy_runner.AgyRunResult(output="[STATUS: VERIFIED]", model_used="auto", elapsed_sec=0.1)
        return agy_runner.AgyRunResult(output="OK", model_used="auto", elapsed_sec=0.1)

    monkeypatch.setattr(prep, "wait_until_stable", lambda *a, **kw: True)
    monkeypatch.setattr(agy_runner, "fetch_live_models", lambda **kw: "gemini-4-neon-high")
    monkeypatch.setattr(agy_runner, "run_agy_detailed", fake_detailed)

    pipeline_main.run_pipeline(md_pkg, cfg)
    quarantined = cfg.needs_review_dir / "tb_guard_demo"
    assert quarantined.is_dir()
    assert (quarantined / "top_tb.v").read_text(encoding="utf-8") == "module top_tb; endmodule\n"
    assert "SANDBOX GUARD" in (quarantined / "AI_FINAL_REVIEW.md").read_text(encoding="utf-8")
