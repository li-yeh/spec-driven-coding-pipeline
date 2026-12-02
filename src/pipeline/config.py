from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

# Control artifacts generated inside the sandbox and removed upon completion
CONTROL_FILES: set[str] = {
    "_CLEAN_SPEC.md",
    "_FILE_TREE.txt",
    "_AVAILABLE_TOOLS.txt",
    "_AVAILABLE_MODELS.txt",
    "_PLAN.json",
    "_STATUS.md",
    "_STATE.json",
    "_CHANGE_DIFF.patch",
}

# Isolated scratch directories for Stage 5/6 temporary tests and sandbox_guard baseline
TEMP_DIRS: set[str] = {
    "_ai_tmp",
    "_ai_guard",
}

# Filename prefix for rendered PDF visual pages
SPEC_PAGE_PREFIX = "_spec_page"

DEFAULT_WATCH_DIR = "./dropzone"
DEFAULT_SANDBOX_DIR = "./active_sandbox"
DEFAULT_PROCESSED_DIR = "./processed_drops"
DEFAULT_NEEDS_REVIEW_DIR = "./needs_review"
DEFAULT_DOMAIN = "GENERAL"
DEFAULT_PROMPT_LANGUAGE = "en"
DEFAULT_PDF_RENDER_DPI = 120
DEFAULT_MAX_VISUAL_PAGES = 8
DEFAULT_MAX_GOLDFISH_PATCH_LINES = 30

DEFAULT_PROTECTED_GLOBS: tuple[str, ...] = (
    "*_tb.*",
    "tb_*.*",
    "tb.*",
    "test_*.*",
    "*_test.*",
    "*.mem",
    "*.dat",
    "*.golden",
    "*.xdc",
)

DEFAULT_PREFERRED_FAMILIES: tuple[str, ...] = ("pro", "neon", "hydrogen", "flash")

VALID_ROUTING_EFFORTS: set[str] = {"low", "medium", "high", "xhigh", "max"}

DEFAULT_STAGE_EFFORTS: dict[str, str] = {
    "plan": "high",
    "audit_plan": "medium",
    "implement": "high",
    "batch_worker": "medium",
    "debug": "medium",
    "debug_escalation": "high",
    "goldfish": "high",
}

SUPPORTED_PROMPT_LANGUAGES: dict[str, str] = {
    "en": "en",
    "en-us": "en",
    "zh-tw": "zh-TW",
    "zh_tw": "zh-TW",
    "zh": "zh-TW",
}

DEFAULT_ARCHIVE_ROUTES: dict[str, str] = {
    "HARDWARE_RTL": "./archive/hardware",
    "SOFTWARE_BACKEND": "./archive/software",
    "ALGORITHMS": "./archive/algorithms",
    "GENERAL": "./archive/general",
}

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def normalize_prompt_language(raw: str) -> str:
    """Normalize a prompt language code to 'en' or 'zh-TW'."""
    key = raw.strip().lower()
    if key in SUPPORTED_PROMPT_LANGUAGES:
        return SUPPORTED_PROMPT_LANGUAGES[key]
    raise ValueError(
        f"Unsupported prompt_language '{raw}'. Supported values: 'en', 'zh-TW'."
    )


@dataclass(frozen=True)
class ModelPolicy:
    """Deterministic model selection and quota-protection policy."""

    prefer_google_models: bool = True
    strict_google_models: bool = False
    allow_patterns: tuple[str, ...] = ("gemini-*",)
    deny_patterns: tuple[str, ...] = ()
    preferred_families: tuple[str, ...] = DEFAULT_PREFERRED_FAMILIES


@dataclass(frozen=True)
class StageModelRoute:
    """Per-stage ordered model candidates and fallback effort level."""

    models: tuple[str, ...] = ("auto",)
    effort: str = "high"


def default_model_routing() -> dict[str, StageModelRoute]:
    return {
        role: StageModelRoute(models=("auto",), effort=effort)
        for role, effort in DEFAULT_STAGE_EFFORTS.items()
    }


@dataclass(frozen=True)
class PipelineConfig:
    """Runtime paths and behavioral configuration for the pipeline."""

    watch_dir: Path
    sandbox_dir: Path
    processed_dir: Path
    needs_review_dir: Path
    archive_routes: dict[str, Path]
    default_domain: str = DEFAULT_DOMAIN
    prompt_language: str = DEFAULT_PROMPT_LANGUAGE
    prefer_google_models: bool = True
    extra_tool_dirs: list[Path] = field(default_factory=list)
    pdf_render_dpi: int = DEFAULT_PDF_RENDER_DPI
    max_visual_pages: int = DEFAULT_MAX_VISUAL_PAGES
    model_policy: ModelPolicy = field(default_factory=ModelPolicy)
    model_routing: dict[str, StageModelRoute] = field(default_factory=default_model_routing)
    always_audit_plan: bool = False
    protected_globs: tuple[str, ...] = DEFAULT_PROTECTED_GLOBS
    max_goldfish_patch_lines: int = DEFAULT_MAX_GOLDFISH_PATCH_LINES
    strict_post_patch_recheck: bool = False
    config_path: Path | None = None
    loaded_from_file: bool = False

    def resolve_archive_dir(self, domain: str | None) -> Path:
        """Resolve the archive directory for a domain with safe fallback."""
        if domain and domain in self.archive_routes:
            return self.archive_routes[domain]
        for fallback_key in (self.default_domain, "GENERAL", "DEFAULT"):
            if fallback_key in self.archive_routes:
                return self.archive_routes[fallback_key]
        if self.archive_routes:
            return next(iter(self.archive_routes.values()))
        return self.watch_dir.parent / "archive" / "general"


def resolve_config_path(explicit_path: Path | str | None = None) -> Path:
    """Resolve config.yaml path: explicit arg > PIPELINE_CONFIG env > CWD > project root."""
    if explicit_path is not None:
        return Path(explicit_path).expanduser()

    env_path = os.environ.get("PIPELINE_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()

    cwd_candidate = Path.cwd() / "config.yaml"
    if cwd_candidate.is_file():
        return cwd_candidate

    repo_candidate = PROJECT_ROOT / "config.yaml"
    if repo_candidate.is_file():
        return repo_candidate

    return cwd_candidate


def _resolve_path(raw: str, base_dir: Path) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    return p.resolve()


def _validate_str_list(val: Any, field_name: str, *, allow_empty: bool = True) -> None:
    if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
        raise ValueError(f"Config field '{field_name}' must be a list of non-empty strings.")
    if not allow_empty and not val:
        raise ValueError(f"Config field '{field_name}' must not be empty.")


def _validate_model_policy(policy: Any) -> None:
    if not isinstance(policy, dict):
        raise ValueError("Config field 'model_policy' must be a YAML mapping.")
    for bkey in ("prefer_google_models", "strict_google_models"):
        if bkey in policy and not isinstance(policy[bkey], bool):
            raise ValueError(f"Config field 'model_policy.{bkey}' must be a boolean (true/false).")
    for lkey in ("allow_patterns", "deny_patterns", "preferred_families"):
        if lkey in policy:
            _validate_str_list(policy[lkey], f"model_policy.{lkey}")


def _validate_model_routing(routing: Any) -> None:
    if not isinstance(routing, dict):
        raise ValueError("Config field 'model_routing' must be a YAML mapping.")
    for role, entry in routing.items():
        if not isinstance(role, str) or not role.strip():
            raise ValueError("Keys in 'model_routing' must be non-empty strings.")
        if isinstance(entry, str):
            if not entry.strip():
                raise ValueError(f"Config field 'model_routing.{role}' must be a non-empty string.")
        elif isinstance(entry, list):
            _validate_str_list(entry, f"model_routing.{role}", allow_empty=False)
        elif isinstance(entry, dict):
            if "models" in entry:
                _validate_str_list(entry["models"], f"model_routing.{role}.models", allow_empty=False)
            if "model" in entry:
                if not isinstance(entry["model"], str) or not entry["model"].strip():
                    raise ValueError(f"Config field 'model_routing.{role}.model' must be a non-empty string.")
            if "effort" in entry:
                eff = entry["effort"]
                if not isinstance(eff, str) or eff.strip().lower() not in VALID_ROUTING_EFFORTS:
                    raise ValueError(
                        f"Config field 'model_routing.{role}.effort' must be one of {sorted(VALID_ROUTING_EFFORTS)}."
                    )
        else:
            raise ValueError(
                f"Config field 'model_routing.{role}' must be a string, list of strings, or mapping."
            )


def validate_config_data(data: Any) -> dict[str, Any]:
    """Validate the parsed YAML configuration schema."""
    if not isinstance(data, dict):
        raise ValueError("config.yaml root must be a YAML mapping (key-value pairs).")

    for key in (
        "watch_dir",
        "sandbox_dir",
        "processed_dir",
        "needs_review_dir",
        "default_domain",
        "prompt_language",
    ):
        if key in data and (not isinstance(data[key], str) or not data[key].strip()):
            raise ValueError(f"Config field '{key}' must be a non-empty string.")

    if "prompt_language" in data:
        normalize_prompt_language(data["prompt_language"])

    if "archive_routes" in data:
        routes = data["archive_routes"]
        if not isinstance(routes, dict) or not routes:
            raise ValueError("Config field 'archive_routes' must be a non-empty mapping.")
        for domain, target in routes.items():
            if not isinstance(domain, str) or not domain.strip():
                raise ValueError("Domain keys in 'archive_routes' must be non-empty strings.")
            if not isinstance(target, str) or not target.strip():
                raise ValueError(f"Path for 'archive_routes.{domain}' must be a non-empty string.")

    for bkey in ("prefer_google_models", "always_audit_plan", "strict_post_patch_recheck"):
        if bkey in data and not isinstance(data[bkey], bool):
            raise ValueError(f"Config field '{bkey}' must be a boolean (true/false).")

    if "extra_tool_dirs" in data:
        _validate_str_list(data["extra_tool_dirs"], "extra_tool_dirs")

    if "protected_globs" in data:
        _validate_str_list(data["protected_globs"], "protected_globs")

    if "pdf_render_dpi" in data:
        dpi = data["pdf_render_dpi"]
        if isinstance(dpi, bool) or not isinstance(dpi, int) or dpi <= 0:
            raise ValueError("Config field 'pdf_render_dpi' must be a positive integer.")

    if "max_visual_pages" in data:
        max_pages = data["max_visual_pages"]
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 0:
            raise ValueError("Config field 'max_visual_pages' must be a non-negative integer.")

    if "max_goldfish_patch_lines" in data:
        max_lines = data["max_goldfish_patch_lines"]
        if isinstance(max_lines, bool) or not isinstance(max_lines, int) or max_lines < 0:
            raise ValueError("Config field 'max_goldfish_patch_lines' must be a non-negative integer.")

    if "model_policy" in data:
        _validate_model_policy(data["model_policy"])

    if "model_routing" in data:
        _validate_model_routing(data["model_routing"])

    return data


def _parse_model_policy(data: dict[str, Any]) -> ModelPolicy:
    raw = data.get("model_policy") or {}
    prefer_google = raw.get("prefer_google_models", data.get("prefer_google_models", True))
    strict_google = raw.get("strict_google_models", False)
    if "allow_patterns" in raw:
        allow_patterns = tuple(p.strip() for p in raw["allow_patterns"])
    else:
        allow_patterns = ("gemini-*",) if prefer_google else ("*",)
    deny_patterns = tuple(p.strip() for p in raw.get("deny_patterns", ()))
    preferred_families = tuple(
        f.strip().lower() for f in raw.get("preferred_families", DEFAULT_PREFERRED_FAMILIES)
    )
    return ModelPolicy(
        prefer_google_models=prefer_google,
        strict_google_models=strict_google,
        allow_patterns=allow_patterns,
        deny_patterns=deny_patterns,
        preferred_families=preferred_families,
    )


def _parse_model_routing(data: dict[str, Any]) -> dict[str, StageModelRoute]:
    routing = default_model_routing()
    raw = data.get("model_routing") or {}
    for role, entry in raw.items():
        default_eff = DEFAULT_STAGE_EFFORTS.get(role, "medium")
        if isinstance(entry, str):
            routing[role] = StageModelRoute(models=(entry.strip(),), effort=default_eff)
        elif isinstance(entry, list):
            routing[role] = StageModelRoute(
                models=tuple(m.strip() for m in entry),
                effort=default_eff,
            )
        elif isinstance(entry, dict):
            if "models" in entry:
                models = tuple(m.strip() for m in entry["models"])
            elif "model" in entry:
                models = (entry["model"].strip(),)
            else:
                models = ("auto",)
            eff = entry.get("effort", default_eff).strip().lower()
            routing[role] = StageModelRoute(models=models, effort=eff)
    return routing


def _build_default_config(base_dir: Path, config_path: Path) -> PipelineConfig:
    return PipelineConfig(
        watch_dir=_resolve_path(DEFAULT_WATCH_DIR, base_dir),
        sandbox_dir=_resolve_path(DEFAULT_SANDBOX_DIR, base_dir),
        processed_dir=_resolve_path(DEFAULT_PROCESSED_DIR, base_dir),
        needs_review_dir=_resolve_path(DEFAULT_NEEDS_REVIEW_DIR, base_dir),
        archive_routes={
            domain: _resolve_path(raw_path, base_dir)
            for domain, raw_path in DEFAULT_ARCHIVE_ROUTES.items()
        },
        default_domain=DEFAULT_DOMAIN,
        prompt_language=DEFAULT_PROMPT_LANGUAGE,
        prefer_google_models=True,
        extra_tool_dirs=[],
        pdf_render_dpi=DEFAULT_PDF_RENDER_DPI,
        max_visual_pages=DEFAULT_MAX_VISUAL_PAGES,
        model_policy=ModelPolicy(),
        model_routing=default_model_routing(),
        always_audit_plan=False,
        protected_globs=DEFAULT_PROTECTED_GLOBS,
        max_goldfish_patch_lines=DEFAULT_MAX_GOLDFISH_PATCH_LINES,
        strict_post_patch_recheck=False,
        config_path=config_path,
        loaded_from_file=False,
    )


def load_config(
    config_path: Path | str | None = None,
    *,
    warn_missing: bool = True,
) -> PipelineConfig:
    """Load YAML configuration; fall back to defaults with a setup hint if missing."""
    target = resolve_config_path(config_path)

    if not target.is_file():
        if warn_missing:
            print(
                f"[!] Configuration file not found at '{target}'. Falling back to built-in defaults.\n"
                "    Please create one from the template: cp config.example.yaml config.yaml"
            )
        base_dir = target.parent.resolve() if target.parent != Path("") else Path.cwd().resolve()
        return _build_default_config(base_dir, target)

    try:
        raw_text = target.read_text(encoding="utf-8")
        parsed = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ValueError(f"Failed to parse YAML in '{target}': {exc}") from exc

    data = validate_config_data(parsed)
    base_dir = target.resolve().parent

    raw_routes = data.get("archive_routes") or DEFAULT_ARCHIVE_ROUTES
    archive_routes = {
        domain: _resolve_path(raw_path, base_dir)
        for domain, raw_path in raw_routes.items()
    }
    extra_tool_dirs = [
        _resolve_path(raw_dir, base_dir)
        for raw_dir in data.get("extra_tool_dirs", [])
    ]
    prompt_language = normalize_prompt_language(
        data.get("prompt_language", DEFAULT_PROMPT_LANGUAGE)
    )
    policy = _parse_model_policy(data)
    routing = _parse_model_routing(data)
    protected_globs = tuple(
        g.strip() for g in data.get("protected_globs", DEFAULT_PROTECTED_GLOBS)
    )

    return PipelineConfig(
        watch_dir=_resolve_path(data.get("watch_dir", DEFAULT_WATCH_DIR), base_dir),
        sandbox_dir=_resolve_path(data.get("sandbox_dir", DEFAULT_SANDBOX_DIR), base_dir),
        processed_dir=_resolve_path(data.get("processed_dir", DEFAULT_PROCESSED_DIR), base_dir),
        needs_review_dir=_resolve_path(
            data.get("needs_review_dir", DEFAULT_NEEDS_REVIEW_DIR), base_dir
        ),
        archive_routes=archive_routes,
        default_domain=data.get("default_domain", DEFAULT_DOMAIN),
        prompt_language=prompt_language,
        prefer_google_models=policy.prefer_google_models,
        extra_tool_dirs=extra_tool_dirs,
        pdf_render_dpi=data.get("pdf_render_dpi", DEFAULT_PDF_RENDER_DPI),
        max_visual_pages=data.get("max_visual_pages", DEFAULT_MAX_VISUAL_PAGES),
        model_policy=policy,
        model_routing=routing,
        always_audit_plan=data.get("always_audit_plan", False),
        protected_globs=protected_globs,
        max_goldfish_patch_lines=data.get(
            "max_goldfish_patch_lines", DEFAULT_MAX_GOLDFISH_PATCH_LINES
        ),
        strict_post_patch_recheck=data.get("strict_post_patch_recheck", False),
        config_path=target.resolve(),
        loaded_from_file=True,
    )
