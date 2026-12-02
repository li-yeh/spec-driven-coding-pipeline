from __future__ import annotations

from pathlib import Path

import pytest

from pipeline.config import (
    CONTROL_FILES,
    DEFAULT_ARCHIVE_ROUTES,
    TEMP_DIRS,
    load_config,
    normalize_prompt_language,
    resolve_config_path,
)


def test_load_config_from_valid_yaml(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
watch_dir: "./incoming"
sandbox_dir: "./sandbox_box"
processed_dir: "./done_drops"
needs_review_dir: "./manual_review"
default_domain: "SOFTWARE_BACKEND"
prompt_language: "zh-TW"
prefer_google_models: false
pdf_render_dpi: 144
max_visual_pages: 5
extra_tool_dirs:
  - "./custom_tools/bin"
archive_routes:
  HARDWARE_RTL: "./out/hw"
  SOFTWARE_BACKEND: "./out/sw"
""".strip(),
        encoding="utf-8",
    )

    cfg = load_config(cfg_file)

    assert cfg.loaded_from_file is True
    assert cfg.config_path == cfg_file.resolve()
    assert cfg.watch_dir == (tmp_path / "incoming").resolve()
    assert cfg.sandbox_dir == (tmp_path / "sandbox_box").resolve()
    assert cfg.processed_dir == (tmp_path / "done_drops").resolve()
    assert cfg.needs_review_dir == (tmp_path / "manual_review").resolve()
    assert cfg.prompt_language == "zh-TW"
    assert cfg.prefer_google_models is False
    assert cfg.pdf_render_dpi == 144
    assert cfg.max_visual_pages == 5
    assert cfg.extra_tool_dirs == [(tmp_path / "custom_tools" / "bin").resolve()]
    assert cfg.resolve_archive_dir("HARDWARE_RTL") == (tmp_path / "out" / "hw").resolve()
    assert cfg.resolve_archive_dir("UNKNOWN_DOMAIN") == (tmp_path / "out" / "sw").resolve()


def test_load_config_missing_falls_back_with_hint(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "config.yaml"
    cfg = load_config(missing, warn_missing=True)

    captured = capsys.readouterr().out
    assert "config.example.yaml" in captured
    assert cfg.loaded_from_file is False
    assert cfg.prompt_language == "en"
    assert cfg.watch_dir == (tmp_path / "dropzone").resolve()
    assert cfg.sandbox_dir == (tmp_path / "active_sandbox").resolve()
    assert set(cfg.archive_routes.keys()) == set(DEFAULT_ARCHIVE_ROUTES.keys())


def test_resolve_config_path_uses_env_variable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_cfg = tmp_path / "env_config.yaml"
    monkeypatch.setenv("PIPELINE_CONFIG", str(env_cfg))

    assert resolve_config_path() == env_cfg


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("en", "en"),
        ("EN-US", "en"),
        ("zh-TW", "zh-TW"),
        ("zh_tw", "zh-TW"),
        ("zh", "zh-TW"),
    ],
)
def test_normalize_prompt_language(raw: str, expected: str) -> None:
    assert normalize_prompt_language(raw) == expected


@pytest.mark.parametrize(
    "content",
    [
        "- not-a-mapping",
        "watch_dir: 12345",
        "archive_routes: []",
        "prefer_google_models: 'yes'",
        "extra_tool_dirs: 'not-a-list'",
        "prompt_language: 'fr'",
        "pdf_render_dpi: 0",
        "pdf_render_dpi: true",
        "max_visual_pages: -1",
        "max_visual_pages: false",
        "watch_dir: [unclosed",
    ],
)
def test_load_config_rejects_invalid_yaml_or_schema(tmp_path: Path, content: str) -> None:
    bad_cfg = tmp_path / "bad.yaml"
    bad_cfg.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError):
        load_config(bad_cfg, warn_missing=False)


def test_control_files_and_temp_dirs_constants() -> None:
    assert {
        "_CLEAN_SPEC.md",
        "_FILE_TREE.txt",
        "_PLAN.json",
        "_STATUS.md",
        "_STATE.json",
        "_CHANGE_DIFF.patch",
    }.issubset(CONTROL_FILES)
    assert {"_ai_tmp", "_ai_guard"}.issubset(TEMP_DIRS)


def test_model_policy_and_routing_yaml_parsing(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
always_audit_plan: true
max_goldfish_patch_lines: 20
strict_post_patch_recheck: true
model_policy:
  prefer_google_models: true
  strict_google_models: true
  allow_patterns: ["gemini-*"]
  deny_patterns: ["*carbon*"]
  preferred_families: ["neon", "hydrogen"]
model_routing:
  plan: "gemini-4-neon-high"
  implement: ["gemini-4-neon-high", "gemini-4-hydrogen-high"]
  goldfish:
    models: ["gemini-4-neon-xhigh"]
    effort: "xhigh"
""".strip(),
        encoding="utf-8",
    )

    cfg = load_config(cfg_file)
    assert cfg.always_audit_plan is True
    assert cfg.max_goldfish_patch_lines == 20
    assert cfg.strict_post_patch_recheck is True
    assert cfg.model_policy.strict_google_models is True
    assert cfg.model_policy.deny_patterns == ("*carbon*",)
    assert cfg.model_policy.preferred_families == ("neon", "hydrogen")
    assert cfg.model_routing["plan"].models == ("gemini-4-neon-high",)
    assert cfg.model_routing["implement"].models == ("gemini-4-neon-high", "gemini-4-hydrogen-high")
    assert cfg.model_routing["goldfish"].models == ("gemini-4-neon-xhigh",)
    assert cfg.model_routing["goldfish"].effort == "xhigh"
    # Unspecified roles keep zero-config defaults
    assert cfg.model_routing["debug"].models == ("auto",)
