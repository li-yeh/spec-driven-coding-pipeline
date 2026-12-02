from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from pipeline import agy_runner


def test_build_agy_cmd_never_combines_model_and_effort() -> None:
    cmd_model = agy_runner.build_agy_cmd(
        "hello", model="gemini-4-neon-xhigh", effort="high", timeout="10m"
    )
    assert "--model" in cmd_model
    assert "gemini-4-neon-xhigh" in cmd_model
    assert "--effort" not in cmd_model
    assert "--output-format" in cmd_model
    assert "stream-json" in cmd_model

    for auto_val in (None, "", "auto", "AUTO"):
        cmd_auto = agy_runner.build_agy_cmd("hello", model=auto_val, effort="HIGH", timeout="8m")
        assert "--model" not in cmd_auto
        assert "--effort" in cmd_auto
        assert cmd_auto[cmd_auto.index("--effort") + 1] == "high"

    cmd_invalid = agy_runner.build_agy_cmd("hello", model="auto", effort="ultra")
    assert "--model" not in cmd_invalid
    assert "--effort" not in cmd_invalid


def test_stream_progress_renderer_parses_ndjson_events() -> None:
    buf = io.StringIO()
    renderer = agy_runner.StreamProgressRenderer("Test Stage", stream=buf, start_ts=0.0)

    events = [
        {"event": "init", "init": {"model": "gemini-4-neon-high"}},
        {"event": "step_update", "step_update": {"step_index": 1, "step_type": "thinking", "state": "ACTIVE"}},
        {"event": "step_update", "step_update": {"step_index": 1, "step_type": "thinking", "state": "ACTIVE"}},
        {
            "event": "step_update",
            "step_update": {
                "step_index": 2,
                "step_type": "tool_call",
                "tool_info": {"name": "read_file", "arguments": {"path": "_CLEAN_SPEC.md"}},
            },
        },
        # Duplicate tool event on the same step should be deduplicated
        {
            "event": "step_update",
            "step_update": {
                "step_index": 2,
                "step_type": "tool_call",
                "tool_info": {"name": "read_file", "arguments": {"path": "_CLEAN_SPEC.md"}},
            },
        },
        {"event": "step_update", "step_update": {"step_index": 3, "text_delta": "Analysis done\n"}},
        {"event": "step_update", "step_update": {"step_index": 3, "text_delta": "[TESTS: PASSED]"}},
        {"event": "result", "result": {"status": "SUCCESS", "response": "Analysis done\n[TESTS: PASSED]"}},
    ]
    for ev in events:
        renderer.feed_line(json.dumps(ev))
    renderer.emit_heartbeat()
    renderer.finish()

    rendered = buf.getvalue()
    assert renderer.tool_calls == 1
    assert renderer.final_output() == "Analysis done\n[TESTS: PASSED]"
    assert "read_file (_CLEAN_SPEC.md)" in rendered
    assert "Model reasoning..." in rendered
    assert "still running" in rendered
    assert rendered.count("read_file (_CLEAN_SPEC.md)") == 1


def test_stream_progress_renderer_handles_plain_text_fallback() -> None:
    buf = io.StringIO()
    renderer = agy_runner.StreamProgressRenderer("Plain Fallback", stream=buf, start_ts=0.0)
    renderer.feed_line("line one")
    renderer.feed_line("[STATUS: VERIFIED]")
    renderer.finish()

    assert renderer.final_output() == "line one\n[STATUS: VERIFIED]"


def test_run_agy_detailed_fallback_ladder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_cmds: list[list[str]] = []

    def fake_stream(
        cmd: list[str],
        cwd: Path,
        step_name: str,
        heartbeat_sec: float = 15.0,
        extra_tool_dirs: list[Path] | None = None,
    ) -> tuple[int, str, str, int, float]:
        seen_cmds.append(cmd)
        if len(seen_cmds) == 1:
            return 1, "", "model not available", 0, 0.2
        if len(seen_cmds) == 2:
            return 1, "", "error: --effort is not supported for this profile", 0, 0.2
        return 0, "OK_RESULT", "", 2, 0.5

    monkeypatch.setattr(agy_runner, "_run_streaming_once", fake_stream)

    res = agy_runner.run_agy_detailed(
        tmp_path,
        "Fallback Test",
        "do work",
        model="gemini-4-neon-xhigh",
        effort="high",
        timeout="5m",
    )

    assert res.output == "OK_RESULT"
    assert res.fallback_used is True
    assert res.model_used == "auto"
    assert res.tool_calls == 2
    assert len(seen_cmds) == 3

    # Attempt 1: explicit --model only (no --effort)
    assert "--model" in seen_cmds[0]
    assert "--effort" not in seen_cmds[0]
    # Attempt 2: fallback to auto + --effort high
    assert "--model" not in seen_cmds[1]
    assert "--effort" in seen_cmds[1]
    # Attempt 3: --effort unsupported -> plain auto
    assert "--model" not in seen_cmds[2]
    assert "--effort" not in seen_cmds[2]


def test_non_google_model_policy_respects_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_cmds: list[list[str]] = []

    def fake_stream(
        cmd: list[str],
        cwd: Path,
        step_name: str,
        heartbeat_sec: float = 15.0,
        extra_tool_dirs: list[Path] | None = None,
    ) -> tuple[int, str, str, int, float]:
        seen_cmds.append(cmd)
        return 0, "DONE", "", 1, 0.1

    monkeypatch.setattr(agy_runner, "_run_streaming_once", fake_stream)

    res_blocked = agy_runner.run_agy_detailed(
        tmp_path,
        "Intercept Test",
        "p",
        model="claude-sonnet-4",
        effort="medium",
        prefer_google_models=True,
    )
    assert res_blocked.model_used == "auto (effort=medium)"
    assert "--model" not in seen_cmds[0]
    assert "--effort" in seen_cmds[0]

    res_allowed = agy_runner.run_agy_detailed(
        tmp_path,
        "Allow Test",
        "p",
        model="claude-sonnet-4",
        effort="medium",
        prefer_google_models=False,
    )
    assert res_allowed.model_used == "claude-sonnet-4"
    assert "--model" in seen_cmds[1]
    assert "--effort" not in seen_cmds[1]


def test_run_agy_wrapper_passes_extra_tool_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_dirs: list[list[Path] | None] = []

    def fake_stream(
        cmd: list[str],
        cwd: Path,
        step_name: str,
        heartbeat_sec: float = 15.0,
        extra_tool_dirs: list[Path] | None = None,
    ) -> tuple[int, str, str, int, float]:
        captured_dirs.append(extra_tool_dirs)
        return 0, "WRAPPED_OK", "", 0, 0.1

    monkeypatch.setattr(agy_runner, "_run_streaming_once", fake_stream)

    custom_dir = tmp_path / "tools"
    out = agy_runner.run_agy(
        tmp_path,
        "Wrapper Test",
        "prompt",
        model="auto",
        effort="low",
        extra_tool_dirs=[custom_dir],
    )
    assert out == "WRAPPED_OK"
    assert captured_dirs == [[custom_dir]]


def test_model_policy_excludes_denied_and_ranks_preferred_families() -> None:
    from pipeline.config import ModelPolicy, StageModelRoute

    live = [
        "claude-sonnet-4",
        "gemini-4-carbon-high",
        "gemini-4-hydrogen-high",
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-3.8-flash-medium",
    ]
    policy = ModelPolicy(
        prefer_google_models=True,
        strict_google_models=True,
        allow_patterns=("gemini-*",),
        deny_patterns=("*carbon*",),
        preferred_families=("neon", "hydrogen", "flash"),
    )

    filtered = agy_runner.filter_models_by_policy(live, policy)
    assert "claude-sonnet-4" not in filtered
    assert "gemini-4-carbon-high" not in filtered
    assert "gemini-4-neon-xhigh" in filtered

    goldfish_cands, _ = agy_runner.resolve_stage_candidates(
        "goldfish", StageModelRoute(models=("auto",), effort="high"), live, policy
    )
    assert goldfish_cands[0] == "gemini-4-neon-xhigh"
    assert all("carbon" not in m for m in goldfish_cands)

    explicit_cands, _ = agy_runner.resolve_stage_candidates(
        "implement",
        StageModelRoute(models=("gemini-4-carbon-high", "gemini-4-hydrogen-high"), effort="high"),
        live,
        policy,
    )
    assert explicit_cands == ["gemini-4-hydrogen-high"]


def test_strict_google_models_aborts_instead_of_falling_back_to_auto(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pipeline.config import ModelPolicy

    seen_cmds: list[list[str]] = []

    def fake_stream(
        cmd: list[str],
        cwd: Path,
        step_name: str,
        heartbeat_sec: float = 15.0,
        extra_tool_dirs: list[Path] | None = None,
    ) -> tuple[int, str, str, int, float]:
        seen_cmds.append(cmd)
        return 1, "", "model unavailable", 0, 0.1

    monkeypatch.setattr(agy_runner, "_run_streaming_once", fake_stream)
    policy = ModelPolicy(
        prefer_google_models=True,
        strict_google_models=True,
        allow_patterns=("gemini-*",),
        deny_patterns=("*carbon*",),
    )

    with pytest.raises(RuntimeError):
        agy_runner.run_agy_detailed(
            tmp_path,
            "Strict Test",
            "prompt",
            model_candidates=["gemini-4-neon-high", "gemini-4-hydrogen-high"],
            effort="high",
            model_policy=policy,
        )

    assert len(seen_cmds) == 2
    assert all("--model" in c for c in seen_cmds)
    assert all("--effort" not in c for c in seen_cmds)
