# Spec-Driven Autonomous Coding Pipeline

[![CI](https://github.com/li-yeh/spec-driven-coding-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/li-yeh/spec-driven-coding-pipeline/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**English** | [繁體中文](README.zh-TW.md)

A **spec-driven**, 6-stage autonomous coding and stateless red-team review pipeline built on **Python Watchdog**, **PyMuPDF template-aware visual filtering**, **deterministic sandbox guardrails**, and **Antigravity CLI (`agy`)**. Drop a project folder containing a technical specification (`.pdf` or `spec.md`), and the pipeline automates specification ingestion, adaptive planning, implementation, local build/test verification, stateless review with post-patch verification, and domain-based archiving inside a resumable sandbox.

---

## Key Features

- **Resumable Sandbox & Checkpoint State Machine**: Persists `_STATE.json` and `_STATUS.md` atomically after every stage and `BATCH_FAST` sub-task. Interruptions (`Ctrl+C`) or transient failures preserve the workspace and resume automatically by source fingerprint (override with `--fresh`, or run non-interactively with `--once`).
- **Deterministic Sandbox Guardrails (`sandbox_guard`)**: Snapshots baseline hashes and protected files (existing testbenches, test suites, golden data) inside `_ai_guard/` before any agent runs—without touching an existing `.git/` directory. Automatically detects and restores deleted files or tampered tests after Stages 4, 5, and 6, and generates `_CHANGE_DIFF.patch` for focused review.
- **Template-Aware PDF Filtering & Visual Budget**: Uses single-pass `pymupdf` profiling (`PdfTemplateProfile`) to filter recurring slide logos, header dividers, full-page backdrops, and theme titles. Converts non-theme colored callouts into inline `[Emphasis Text: ...]` annotations and renders only high-value diagram/image pages within `max_visual_pages` (default `8` at `120 DPI`).
- **Live Streaming, Conflict-Free CLI & Policy-Guarded Model Routing**: Streams `agy --output-format stream-json` progress with periodic heartbeats, guarantees `--model` and `--effort` are never passed together, and supports zero-config defaults plus optional `model_policy` (`allow_patterns`, `deny_patterns`, `preferred_families`, `strict_google_models`) and per-stage `model_routing`.
- **Stateless Goldfish Review & Patch-Aware Recheck**: Launches a fresh, memoryless review process in Stage 6 focused on `_CHANGE_DIFF.patch` and domain-specific checklists. Enforces strict final-line marker matching (`[STATUS: VERIFIED]`), independently re-runs `test_command` in Python whenever Stage 6 patches code, and escalates patches exceeding `max_goldfish_patch_lines` to a read-only **Stage 6b** recheck.
- **Multi-Language Tool Probing, Bilingual Prompts & Doctor CLI**: Auto-detects local toolchains across RTL, C/C++, Python/`uv`, JS/TS, Rust, Go, Java, and .NET; switches all prompts and reports between `en` and `zh-TW`; and previews effective per-stage model routes via `python -m pipeline --doctor`.

---

## Architecture

```text
dropzone/<task_folder>/      (Contains .pdf or spec.md plus any project hierarchy)
         │
         ▼
[Stage 0] Sandbox Init / Checkpoint Resume (prep.py, status_tracker.py, sandbox_guard.py)
         ├─ Resume matching source fingerprint if unfinished (unless --fresh)
         ├─ Copy full layout (temporarily excluding .pdf) & build _ai_guard/ baseline
         ├─ Profile PDF chrome, inline [Emphasis Text], render <= max_visual_pages PNGs
         └─ Emit _CLEAN_SPEC.md / _FILE_TREE.txt / _AVAILABLE_TOOLS.txt / _AVAILABLE_MODELS.txt
         │
         ▼
[Stage 1] Planning & Spec Contract (model_routing.plan)
         └─ Emit _PLAN.json (domain, complexity, execution_mode, target/protected files, test_command)
         │
         ▼
[Stage 2] Stateless Plan Audit (auto-skipped for SIMPLE + SINGLE_STRONG unless always_audit_plan)
         └─ Fresh process verifies spec coverage, file protection list, and test_command
         │
         ▼
[Stage 4] Adaptive Implementation + Post-Stage Guard Check
         ├─ SINGLE_STRONG : Single-shot core pass (quick syntax sanity check allowed)
         └─ BATCH_FAST    : 4a locks cross-file skeleton → 4b implements sub-tasks with checkpoints
         │
         ▼
[Stage 5] Local Build & Iterative Debugging (scratch tests isolated under _ai_tmp/)
         ├─ Round 1 : Run verification command; check strict final-line [TESTS: PASSED] & guard
         ├─ Round 2 : Auto-escalate to debug_escalation on failure or guard violation
         └─ Emit _CHANGE_DIFF.patch against _ai_guard/baseline/
         │
         ▼
[Stage 6] Goldfish Stateless Red-Team Review (domain-scoped focus + minimal surgical fix)
         ├─ Read-only pass + strict [STATUS: VERIFIED] → Ready to archive
         ├─ Small surgical patch (<= max_goldfish_patch_lines) → Python re-runs test_command
         └─ Large patch (> threshold or strict_post_patch_recheck) → Read-only Stage 6b recheck
         │
         ▼
[Finalize] Clean control files, _spec_page_*.png, _ai_tmp/, and _ai_guard/; restore original .pdf
         ├─ VERIFIED     → Archive by domain via archive_routes; move drop to processed_drops/
         ├─ NEEDS_REVIEW → Preserve workspace & AI_FINAL_REVIEW.md in needs_review/
         └─ Interrupted  → Keep sandbox & _STATE.json in place for automatic resume
```

---

## Design Trade-offs

### 1. Harness Enforces Invariants; Prompts State Contracts
- Relying on repeated negative prompt rules ("never delete files, create `.bak` backups") wastes tool calls and remains a soft constraint. Moving file-integrity and testbench protection into `sandbox_guard.py` guarantees deterministic auto-restoration while keeping prompts concise for high-reasoning models.

### 2. Coupling-Aware Execution & Adaptive Auditing
- **Tightly coupled cores** (`SINGLE_STRONG`) run in one high-reasoning pass; **loosely coupled multi-file modules** (`BATCH_FAST`) lock cross-file interfaces in Stage 4a before iterating through checkpointed sub-tasks in Stage 4b.
- Straightforward single-file tasks (`SIMPLE` + `SINGLE_STRONG`) skip Stage 2 by default to reduce latency and quota burn, while `STANDARD`, `COMPLEX`, and `BATCH_FAST` tasks keep stateless plan auditing (configurable via `always_audit_plan`).

### 3. Template-Aware PDF Filtering & Inline Emphasis
- Rendering every slide with a course logo, divider line, or red text inflates multimodal token cost. Profiling cross-page recurring images, vector frames, and theme colors filters master chrome automatically, while converting colored emphasis spans into inline `[Emphasis Text: ...]` preserves critical constraints at zero image-token cost.

---

## Project Structure

```text
spec-driven-coding-pipeline/
├── src/pipeline/
│   ├── __init__.py
│   ├── __main__.py        # Enables `python -m pipeline`
│   ├── main.py            # Watchdog observer, checkpointed orchestration, Stage 6b, CLI (--doctor/--once/--fresh)
│   ├── agy_runner.py      # stream-json progress renderer, conflict-free CLI, ModelPolicy routing & fallback
│   ├── status_tracker.py  # Atomic _STATE.json / _STATUS.md checkpointing and fingerprint resume
│   ├── sandbox_guard.py   # Baseline SHA-256 manifest, protected file restoration, diff & patch-size tracking
│   ├── prep.py            # Template-aware PDF extraction, visual budget, file tree, multi-language tool probe
│   ├── prompts.py         # Slim bilingual (en / zh-TW) prompts with domain-scoped Goldfish checklists
│   └── config.py          # YAML loader, schema validation, zero-config ModelPolicy & StageModelRoute defaults
├── skills/
│   └── goldfish-review/
│       └── SKILL.md       # Stage 6 stateless red-team review skill template
├── tests/
│   ├── test_agy_runner.py     # Model/effort mutual exclusion, stream-json parsing, policy & strict fallback
│   ├── test_config.py         # YAML schema validation, model_policy/model_routing parsing, defaults
│   ├── test_pipeline_resume.py# Checkpoint resume, BATCH_FAST/R2 resume, Stage 2 skip, Stage 6b & guard blocks
│   ├── test_prep.py           # Structure copy, template-aware PDF filtering, visual budget, tool probing
│   ├── test_prompts.py        # Bilingual prompts, domain-scoped Stage 6 focus, CLI flag parsing
│   └── test_sandbox_guard.py  # Baseline restore, protected file enforcement, diff & patch-line measurement
├── examples/
│   └── token_bucket_demo/
│       └── spec.md        # Self-contained demo spec (Thread-Safe Token Bucket Rate Limiter)
├── scripts/
│   └── start.bat          # Minimal Windows launcher using local .venv
├── config.example.yaml    # Sanitized configuration template (with optional advanced routing examples)
├── pyproject.toml         # PEP 621 project metadata (Python >= 3.12)
├── .gitignore
├── LICENSE                # MIT License
├── README.md              # English documentation
└── README.zh-TW.md        # Traditional Chinese documentation
```

---

## Quick Start

### 1. Install Dependencies
Requires **Python >= 3.12** and an authenticated **Antigravity CLI (`agy`)**:

```bash
uv sync --extra dev
```

### 2. Create Local Configuration (Zero-Config Defaults Included)
Copy the template to `config.yaml` (ignored by Git so personal paths and model policies stay local):

```bash
# macOS / Linux / Git Bash
cp config.example.yaml config.yaml

# Windows PowerShell
Copy-Item config.example.yaml config.yaml
```

All advanced fields (`model_policy`, `model_routing`, `always_audit_plan`, `max_goldfish_patch_lines`) are **optional**—omitting them uses built-in zero-config defaults. To tighten model quota controls locally, uncomment `model_policy` / `model_routing` in `config.yaml` (supporting single model strings, ordered fallback lists, or `{ models, effort }` mappings):

```yaml
model_policy:
  prefer_google_models: true
  strict_google_models: true       # Abort at checkpoint instead of falling back to `auto`
  deny_patterns: ["*carbon*"]      # Exclude specific model families
```

### 3. Install the Goldfish Review Skill (Recommended)
Copy the included skill template into your local Gemini skills directory:

```bash
# macOS / Linux
mkdir -p ~/.gemini/skills/goldfish-review
cp skills/goldfish-review/SKILL.md ~/.gemini/skills/goldfish-review/SKILL.md

# Windows PowerShell
New-Item -ItemType Directory -Force "$HOME\.gemini\skills\goldfish-review" | Out-Null
Copy-Item skills\goldfish-review\SKILL.md "$HOME\.gemini\skills\goldfish-review\SKILL.md"
```

### 4. Run Environment Diagnostics (`--doctor`)
Verify your config, `agy` CLI, Goldfish skill, detected toolchains, and effective per-stage model routes:

```bash
uv run python -m pipeline --doctor
```

### 5. Launch the Pipeline & Try the Demo
Before the first run, open `agy` once inside your configured `sandbox_dir` to trust the folder, then run:

```bash
# Continuous watch mode (supports automatic checkpoint resume)
uv run python -m pipeline

# Single-pass batch mode (process existing dropzone packages and exit)
uv run python -m pipeline --once

# Restart from Stage 0 ignoring any saved checkpoint, with Traditional Chinese prompts
uv run python -m pipeline --once --fresh --lang zh-TW

# Or via the installed entry point:
uv run spec-pipeline --config ./config.yaml
```

On Windows, you may also run `scripts\start.bat`. To try the included demo end-to-end:

```bash
cp -r examples/token_bucket_demo dropzone/token_bucket_demo
uv run python -m pipeline --once
```

---

## Running Unit Tests

```bash
uv run pytest -v
```

---

## Roadmap

- [x] 6-stage sandboxed pipeline with live `stream-json` progress and tiered fallback
- [x] Atomic checkpoint resume (`_STATE.json` / `_STATUS.md`), `--once`, and `--fresh`
- [x] Deterministic `sandbox_guard` protection, `_CHANGE_DIFF.patch`, and Stage 6b post-patch recheck
- [x] Template-aware PDF filtering, inline `[Emphasis Text]`, and configurable visual page budget
- [x] Policy-driven model routing (`model_policy` / `model_routing`) with `--doctor` route preview
- [x] GitHub Actions CI for automated `pytest` and `--doctor` checks
- [ ] Integrate local Ollama (3B) for log compression and pre-filtering
- [ ] Fine-tune a lightweight local router model for strict JSON planning

---

## License

Released under the [MIT License](LICENSE).
