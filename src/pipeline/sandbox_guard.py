from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import difflib
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import shutil
from typing import Any

from pipeline.config import (
    CONTROL_FILES,
    DEFAULT_PROTECTED_GLOBS,
    SPEC_PAGE_PREFIX,
    TEMP_DIRS,
)

GUARD_DIR_NAME = "_ai_guard"
MANIFEST_FILENAME = "manifest.json"
BASELINE_SUBDIR = "baseline"
CHANGE_DIFF_FILENAME = "_CHANGE_DIFF.patch"

_MAX_BASELINE_COPY_BYTES = 2 * 1024 * 1024
_IGNORED_DIR_SUFFIXES = (".runs", ".cache", ".sim", ".ip_user_files", ".gen", ".hw", ".hbs")
_IGNORED_DIR_NAMES = {"__pycache__", ".git", ".Xil", "node_modules", ".venv"} | TEMP_DIRS | {GUARD_DIR_NAME}
_IGNORED_FILE_SUFFIXES = (".jou", ".log", ".bak")


@dataclass(frozen=True)
class GuardViolation:
    """Record of an invariant violation detected by sandbox_guard."""

    path: str
    kind: str  # "deleted" | "protected_modified"


@dataclass(frozen=True)
class ReviewSnapshot:
    """Pre-Stage-6 file hashes and text lines for measuring Goldfish patch scope."""

    hashes: dict[str, str]
    texts: dict[str, list[str]]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_ignored(rel: Path) -> bool:
    if any(part in _IGNORED_DIR_NAMES or part.endswith(_IGNORED_DIR_SUFFIXES) for part in rel.parts[:-1]):
        return True
    name = rel.name
    if name in CONTROL_FILES or name == CHANGE_DIFF_FILENAME:
        return True
    if any(name == f"{cf}.tmp" for cf in CONTROL_FILES):
        return True
    if name.startswith(f"{SPEC_PAGE_PREFIX}_") and name.lower().endswith(".png"):
        return True
    return name.lower().endswith(_IGNORED_FILE_SUFFIXES)


def _matches_protected(rel: Path, globs: Sequence[str]) -> bool:
    rel_posix = rel.as_posix().lower()
    name = rel.name.lower()
    for pat in globs:
        norm = pat.strip().lower()
        if not norm:
            continue
        if fnmatch.fnmatch(name, norm) or fnmatch.fnmatch(rel_posix, norm):
            return True
    return False


def _read_text_lines_safe(path: Path) -> list[str] | None:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw[:4096]:
        return None
    try:
        return raw.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return None


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _guard_paths(sandbox_root: Path) -> tuple[Path, Path, Path]:
    guard_dir = sandbox_root / GUARD_DIR_NAME
    return guard_dir, guard_dir / MANIFEST_FILENAME, guard_dir / BASELINE_SUBDIR


def create_baseline(
    sandbox_root: Path,
    protected_globs: Sequence[str] = DEFAULT_PROTECTED_GLOBS,
) -> dict[str, Any]:
    """Snapshot all non-noise files and protected testbenches/data inside `_ai_guard/`."""
    guard_dir, manifest_path, baseline_dir = _guard_paths(sandbox_root)
    if guard_dir.exists():
        shutil.rmtree(guard_dir, ignore_errors=True)
    baseline_dir.mkdir(parents=True, exist_ok=True)

    files: dict[str, str] = {}
    protected: list[str] = []

    for p in sorted(sandbox_root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(sandbox_root)
        if _is_ignored(rel):
            continue
        rel_posix = rel.as_posix()
        files[rel_posix] = _sha256_file(p)
        if _matches_protected(rel, protected_globs):
            protected.append(rel_posix)
        try:
            if p.stat().st_size <= _MAX_BASELINE_COPY_BYTES:
                dst = baseline_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dst)
        except OSError:
            pass

    manifest = {
        "files": files,
        "protected": sorted(set(protected)),
    }
    _atomic_write_json(manifest_path, manifest)
    return manifest


def load_manifest(sandbox_root: Path) -> dict[str, Any] | None:
    _, manifest_path, _ = _guard_paths(sandbox_root)
    if not manifest_path.is_file():
        return None
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def register_protected_files(sandbox_root: Path, extra_rel_paths: Sequence[str]) -> list[str]:
    """Merge AI-identified protected files (must exist in baseline) into `_ai_guard/manifest.json`."""
    manifest = load_manifest(sandbox_root)
    if not manifest:
        return []
    known_files = manifest.get("files") or {}
    protected = set(manifest.get("protected") or [])
    added: list[str] = []

    for raw in extra_rel_paths:
        norm = str(raw or "").strip().replace("\\", "/").lstrip("./")
        if not norm or ".." in Path(norm).parts:
            continue
        if norm in known_files and norm not in protected:
            protected.add(norm)
            added.append(norm)

    if added:
        manifest["protected"] = sorted(protected)
        _, manifest_path, _ = _guard_paths(sandbox_root)
        _atomic_write_json(manifest_path, manifest)
    return added


def verify_invariants(sandbox_root: Path, *, restore: bool = True) -> list[GuardViolation]:
    """Verify no baseline file was deleted and no protected file was modified; restore violations."""
    manifest = load_manifest(sandbox_root)
    if not manifest:
        return []

    _, _, baseline_dir = _guard_paths(sandbox_root)
    files: dict[str, str] = manifest.get("files") or {}
    protected: set[str] = set(manifest.get("protected") or [])
    violations: list[GuardViolation] = []

    for rel_posix, orig_hash in files.items():
        current = sandbox_root / rel_posix
        backup = baseline_dir / rel_posix
        if not current.is_file():
            violations.append(GuardViolation(path=rel_posix, kind="deleted"))
            if restore and backup.is_file():
                current.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(backup, current)
        elif rel_posix in protected:
            if _sha256_file(current) != orig_hash:
                violations.append(GuardViolation(path=rel_posix, kind="protected_modified"))
                if restore and backup.is_file():
                    shutil.copy2(backup, current)

    return violations


def format_violations(violations: Sequence[GuardViolation]) -> str:
    if not violations:
        return ""
    lines = ["[SANDBOX GUARD] The following invariant violations were detected and auto-restored:"]
    for v in violations:
        desc = "deleted baseline file" if v.kind == "deleted" else "modified protected test/data file"
        lines.append(f"- {v.path} ({desc})")
    return "\n".join(lines)


def generate_change_diff(sandbox_root: Path, max_chars: int = 32000) -> str:
    """Generate unified diff (`_CHANGE_DIFF.patch`) against `_ai_guard/baseline/` for Goldfish review."""
    manifest = load_manifest(sandbox_root)
    if not manifest:
        return ""

    _, _, baseline_dir = _guard_paths(sandbox_root)
    orig_files: dict[str, str] = manifest.get("files") or {}
    chunks: list[str] = []

    for p in sorted(sandbox_root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(sandbox_root)
        if _is_ignored(rel):
            continue
        rel_posix = rel.as_posix()
        cur_hash = _sha256_file(p)
        if orig_files.get(rel_posix) == cur_hash:
            continue

        new_lines = _read_text_lines_safe(p)
        if new_lines is None:
            chunks.append(f"--- a/{rel_posix}\n+++ b/{rel_posix}\n(binary or non-UTF-8 file changed)\n")
            continue

        backup = baseline_dir / rel
        old_lines = _read_text_lines_safe(backup) if backup.is_file() else []
        if old_lines is None:
            old_lines = []

        diff_iter = difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{rel_posix}" if rel_posix in orig_files else "/dev/null",
            tofile=f"b/{rel_posix}",
            n=3,
        )
        diff_text = "".join(diff_iter)
        if diff_text:
            chunks.append(diff_text)

    full_diff = "\n".join(chunks).strip()
    if not full_diff:
        full_diff = "(No source file changes detected against baseline.)"
    elif len(full_diff) > max_chars:
        full_diff = full_diff[:max_chars] + "\n... [diff truncated due to length] ...\n"

    (sandbox_root / CHANGE_DIFF_FILENAME).write_text(full_diff + "\n", encoding="utf-8")
    return full_diff


def capture_review_snapshot(sandbox_root: Path) -> ReviewSnapshot:
    """Capture hashes and text lines immediately before Stage 6 to measure Goldfish patch size."""
    hashes: dict[str, str] = {}
    texts: dict[str, list[str]] = {}
    for p in sorted(sandbox_root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(sandbox_root)
        if _is_ignored(rel):
            continue
        rel_posix = rel.as_posix()
        hashes[rel_posix] = _sha256_file(p)
        lines = _read_text_lines_safe(p)
        if lines is not None:
            texts[rel_posix] = lines
    return ReviewSnapshot(hashes=hashes, texts=texts)


def measure_patch_impact(
    sandbox_root: Path,
    before: ReviewSnapshot,
) -> tuple[list[str], int, str]:
    """Compare current sandbox against pre-Stage-6 snapshot; return (changed_files, changed_lines, patch_diff)."""
    changed_files: list[str] = []
    changed_lines = 0
    diff_chunks: list[str] = []

    current_files: dict[str, Path] = {}
    for p in sorted(sandbox_root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(sandbox_root)
        if _is_ignored(rel):
            continue
        current_files[rel.as_posix()] = p

    all_paths = sorted(set(before.hashes.keys()) | set(current_files.keys()))
    for rel_posix in all_paths:
        p = current_files.get(rel_posix)
        if p is None:
            changed_files.append(rel_posix)
            old_lines = before.texts.get(rel_posix, [])
            changed_lines += max(1, len(old_lines))
            continue

        cur_hash = _sha256_file(p)
        if before.hashes.get(rel_posix) == cur_hash:
            continue

        changed_files.append(rel_posix)
        old_lines = before.texts.get(rel_posix, [])
        new_lines = _read_text_lines_safe(p)
        if new_lines is None:
            changed_lines += 1
            diff_chunks.append(f"--- a/{rel_posix}\n+++ b/{rel_posix}\n(binary file changed)\n")
            continue

        diff_lines = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{rel_posix}" if rel_posix in before.hashes else "/dev/null",
                tofile=f"b/{rel_posix}",
                n=2,
            )
        )
        for dl in diff_lines:
            if (dl.startswith("+") and not dl.startswith("+++")) or (
                dl.startswith("-") and not dl.startswith("---")
            ):
                changed_lines += 1
        if diff_lines:
            diff_chunks.append("".join(diff_lines))

    return changed_files, changed_lines, "\n".join(diff_chunks).strip()
