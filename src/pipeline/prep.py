from __future__ import annotations

import json
import math
import os
import re
import shutil
import time
from collections import Counter
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from typing import Any

from pipeline.config import CONTROL_FILES, SPEC_PAGE_PREFIX, TEMP_DIRS

# Candidate local CLI compilers, simulators, linters, and test runners probed in Stage 0/5
LOCAL_CLI_TOOLS: list[str] = [
    # Hardware / RTL
    "iverilog", "vvp", "verilator",
    # C / C++
    "gcc", "g++", "clang", "clang++", "make", "cmake", "ninja",
    # Python
    "python", "python3", "uv", "pytest", "ruff", "mypy",
    # JavaScript / TypeScript
    "node", "npm", "npx", "pnpm", "yarn", "bun", "tsc",
    # Rust / Go / Java / .NET
    "cargo", "rustc", "go", "javac", "java", "mvn", "gradle", "dotnet",
    # Containers / Shell environments
    "wsl", "docker",
]

# Filtered only when generating _FILE_TREE.txt; original project files are never physically deleted
IGNORED_DIR_SUFFIXES = (".runs", ".cache", ".sim", ".ip_user_files", ".gen", ".hw", ".hbs")
IGNORED_DIR_NAMES = {"__pycache__", ".git", ".Xil", "node_modules", ".venv"} | TEMP_DIRS
IGNORED_FILE_SUFFIXES = (".jou", ".log", ".bak")

# Visual page filtering thresholds (exclude slide chrome, page-sized backgrounds, dividers, tiny icons)
_COLOR_CHROMA_THRESHOLD = 35
_IMAGE_MIN_WIDTH_PT, _IMAGE_MIN_HEIGHT_PT, _IMAGE_MIN_AREA_PT2 = 36.0, 24.0, 1200.0
_VECTOR_BG_RATIO = 0.85
_VECTOR_DIVIDER_THICKNESS_PT, _VECTOR_DIVIDER_SPAN_RATIO = 2.0, 0.35
_VECTOR_AREA_MIN_PT, _VECTOR_PRIMITIVE_MIN_PT = 15.0, 10.0
_VECTOR_MIN_AREA_SHAPES, _VECTOR_MIN_SUBSTANTIAL_SHAPES = 3, 5
DEFAULT_RENDER_DPI = 120
DEFAULT_MAX_VISUAL_PAGES = 8


@dataclass
class PdfTemplateProfile:
    """Multi-page PDF master template fingerprint (repeated images, vector frames, and theme colors)."""

    template_image_xrefs: set[int] = field(default_factory=set)
    template_drawing_keys: set[tuple[int, int, int, int]] = field(default_factory=set)
    theme_text_colors: set[int] = field(default_factory=set)


@dataclass
class _PageSnapshot:
    """Single-pass cached snapshot of a PyMuPDF page for template profiling and visual analysis."""

    index: int
    page: Any
    lines: list[str]
    images: list[Any]
    drawings: list[Any]
    span_lines: list[list[tuple[str, int | None]]]


def wait_until_stable(folder: Path, timeout: int = 20, poll_interval: float = 0.8) -> bool:
    """Debounce incoming drops by waiting until file sizes stop changing."""
    start = time.time()
    last_snap: dict[str, int] = {}
    while time.time() - start < timeout:
        snap: dict[str, int] = {}
        for p in folder.rglob("*"):
            if p.is_file():
                try:
                    snap[str(p)] = p.stat().st_size
                except OSError:
                    continue
        if snap and snap == last_snap:
            return True
        last_snap = snap
        time.sleep(poll_interval)
    return bool(last_snap)


def _normalize_page_text(raw: str) -> list[str]:
    return [ln for ln in (re.sub(r"[ \t]+", " ", x).strip() for x in raw.splitlines()) if ln]


def _is_colored_rgb(color_int: int) -> bool:
    r = (color_int >> 16) & 0xFF
    g = (color_int >> 8) & 0xFF
    b = color_int & 0xFF
    return (max(r, g, b) - min(r, g, b)) > _COLOR_CHROMA_THRESHOLD


def _drawing_bbox_key(rect: Any) -> tuple[int, int, int, int]:
    """Quantize a vector bounding box to a 2pt grid for cross-page master frame matching."""
    return tuple(  # type: ignore[return-value]
        int(round(float(v) / 2.0) * 2) for v in (rect.x0, rect.y0, rect.x1, rect.y1)
    )


def _extract_span_lines(page: Any) -> list[list[tuple[str, int | None]]]:
    result: list[list[tuple[str, int | None]]] = []
    try:
        for block in (page.get_text("dict") or {}).get("blocks", []):
            for line in block.get("lines", []):
                spans = [
                    (
                        (s.get("text") or "").strip(),
                        s.get("color") if isinstance(s.get("color"), int) else None,
                    )
                    for s in line.get("spans", [])
                ]
                if spans:
                    result.append(spans)
    except Exception:
        pass
    return result


def _snapshot_page(index: int, page: Any) -> _PageSnapshot:
    try:
        images = list(page.get_images(full=True) or [])
    except Exception:
        images = []
    try:
        drawings = list(page.get_drawings() or [])
    except Exception:
        drawings = []
    return _PageSnapshot(
        index=index,
        page=page,
        lines=_normalize_page_text(page.get_text("text") or ""),
        images=images,
        drawings=drawings,
        span_lines=_extract_span_lines(page),
    )


def _build_template_profile(snapshots: list[_PageSnapshot]) -> PdfTemplateProfile:
    """Identify recurring master-slide images, vector frames, and theme colors across pages."""
    total = len(snapshots)
    if total < 3:
        return PdfTemplateProfile()

    repeat_min = max(3, math.ceil(total * 0.4))
    theme_min = max(3, math.ceil(total * 0.65))
    img_cnt: Counter[int] = Counter()
    draw_cnt: Counter[tuple[int, int, int, int]] = Counter()
    color_cnt: Counter[int] = Counter()

    for snap in snapshots:
        img_cnt.update({int(im[0]) for im in snap.images})
        draw_cnt.update({_drawing_bbox_key(d["rect"]) for d in snap.drawings if d.get("rect") is not None})
        color_cnt.update(
            {
                color
                for spans in snap.span_lines
                for txt, color in spans
                if txt and color is not None and _is_colored_rgb(color)
            }
        )

    return PdfTemplateProfile(
        template_image_xrefs={k for k, c in img_cnt.items() if c >= repeat_min},
        template_drawing_keys={k for k, c in draw_cnt.items() if c >= repeat_min},
        theme_text_colors={k for k, c in color_cnt.items() if c >= theme_min},
    )


def _extract_emphasis_phrases(
    span_lines: list[list[tuple[str, int | None]]],
    theme_colors: set[int],
    max_phrases: int = 8,
) -> list[str]:
    """Merge adjacent colored non-theme text spans on the same line into inline emphasis phrases."""
    phrases: list[str] = []
    seen: set[str] = set()
    for spans in span_lines:
        for is_emph, group in groupby(
            spans,
            key=lambda item: (
                bool(item[0])
                and item[1] is not None
                and _is_colored_rgb(item[1])
                and item[1] not in theme_colors
            ),
        ):
            if not is_emph:
                continue
            phrase = re.sub(r"\s+", " ", " ".join(txt for txt, _ in group)).strip()
            if len(phrase) >= 2 and phrase not in seen:
                seen.add(phrase)
                phrases.append(phrase)
                if len(phrases) >= max_phrases:
                    return phrases
    return phrases


def _analyze_snapshot(snap: _PageSnapshot, prof: PdfTemplateProfile) -> tuple[list[str], int, list[str]]:
    """Analyze a cached page snapshot and return (render_reasons, visual_score, emphasis_phrases)."""
    reasons: list[str] = []
    score = 0
    page_rect = getattr(snap.page, "rect", None)
    page_w = abs(float(page_rect.width)) if page_rect is not None else 720.0
    page_h = abs(float(page_rect.height)) if page_rect is not None else 540.0

    # 1. Non-template raster content images
    content_imgs = 0
    for im in snap.images:
        xref = int(im[0])
        if xref in prof.template_image_xrefs:
            continue
        try:
            rects = snap.page.get_image_rects(xref) or []
        except Exception:
            rects = []
        valid = False
        for r in rects:
            clipped = (r & page_rect) if page_rect is not None else r
            if getattr(clipped, "is_empty", False):
                continue
            w, h = abs(float(clipped.width)), abs(float(clipped.height))
            if w >= _IMAGE_MIN_WIDTH_PT and h >= _IMAGE_MIN_HEIGHT_PT and (w * h) >= _IMAGE_MIN_AREA_PT2:
                valid = True
                break
        if not rects and len(im) >= 4 and int(im[2] or 0) >= 48 and int(im[3] or 0) >= 32:
            valid = True
        content_imgs += int(valid)
    if content_imgs:
        reasons.append("images")
        score += 20 * content_imgs

    # 2. Non-template structured vector graphics (exclude full-page backdrops, dividers, stray chrome)
    area_shapes = 0
    substantial = 0
    for d in snap.drawings:
        rect = d.get("rect")
        if rect is None or _drawing_bbox_key(rect) in prof.template_drawing_keys:
            continue
        w, h = abs(float(rect.width)), abs(float(rect.height))
        if w >= page_w * _VECTOR_BG_RATIO and h >= page_h * _VECTOR_BG_RATIO:
            continue
        if (h < _VECTOR_DIVIDER_THICKNESS_PT and w >= page_w * _VECTOR_DIVIDER_SPAN_RATIO) or (
            w < _VECTOR_DIVIDER_THICKNESS_PT and h >= page_h * _VECTOR_DIVIDER_SPAN_RATIO
        ):
            continue
        if w < _VECTOR_PRIMITIVE_MIN_PT and h < _VECTOR_PRIMITIVE_MIN_PT:
            continue
        substantial += 1
        if w >= _VECTOR_AREA_MIN_PT and h >= _VECTOR_AREA_MIN_PT:
            area_shapes += 1

    if area_shapes >= _VECTOR_MIN_AREA_SHAPES or substantial >= _VECTOR_MIN_SUBSTANTIAL_SHAPES:
        reasons.append("vector_graphics")
        score += min(50, area_shapes * 4 + substantial)

    # 3. Non-theme colored emphasis text (inlined as text annotation; does not trigger PNG rendering alone)
    emphasis = _extract_emphasis_phrases(snap.span_lines, prof.theme_text_colors)
    return reasons, score, emphasis


def analyze_page_visuals(
    page: Any,
    profile: PdfTemplateProfile | None = None,
) -> tuple[list[str], int, list[str]]:
    """Analyze visual rendering reasons, priority score, and emphasis text for a single PyMuPDF page."""
    return _analyze_snapshot(_snapshot_page(1, page), profile or PdfTemplateProfile())


def detect_page_visual_elements(
    page: Any,
    profile: PdfTemplateProfile | None = None,
) -> list[str]:
    """Backward-compatible helper returning visual render reasons for a single page."""
    return analyze_page_visuals(page, profile=profile)[0]


def _extract_pdf_with_pypdf(pdf_path: Path) -> str:
    """Text-only fallback extractor using pypdf when PyMuPDF is unavailable."""
    from pypdf import PdfReader

    pages = [
        f"--- Page {i} ---\n" + "\n".join(lines)
        for i, page in enumerate(PdfReader(str(pdf_path)).pages, 1)
        if (lines := _normalize_page_text(page.extract_text() or ""))
    ]
    return "\n\n".join(pages)


def extract_and_simplify_pdf(
    pdf_path: Path,
    output_dir: Path | None = None,
    page_prefix: str = SPEC_PAGE_PREFIX,
    render_dpi: int = DEFAULT_RENDER_DPI,
    max_visual_pages: int = DEFAULT_MAX_VISUAL_PAGES,
) -> str:
    """
    Extract and whitespace-compress PDF text while profiling multi-page master chrome.
    Renders only pages containing substantive diagrams/images within `max_visual_pages` budget,
    and annotates non-theme colored emphasis text inline to minimize multimodal token overhead.
    """
    try:
        try:
            import pymupdf as fitz  # type: ignore[import-not-found]
        except ImportError:
            import fitz  # type: ignore[import-not-found]
    except ImportError:
        return _extract_pdf_with_pypdf(pdf_path)

    with fitz.open(str(pdf_path)) as doc:
        snapshots = [_snapshot_page(i, page) for i, page in enumerate(doc, 1)]
        profile = _build_template_profile(snapshots)
        analyzed = [(snap, *_analyze_snapshot(snap, profile)) for snap in snapshots]

        visual_pages = [(snap.index, score) for snap, reasons, score, _ in analyzed if reasons]
        if max_visual_pages > 0 and len(visual_pages) > max_visual_pages:
            render_set = {
                idx for idx, _ in sorted(visual_pages, key=lambda x: (-x[1], x[0]))[:max_visual_pages]
            }
        else:
            render_set = {idx for idx, _ in visual_pages}

        pages_md: list[str] = []
        for snap, reasons, _, emphasis in analyzed:
            notes: list[str] = []
            if reasons:
                reason_str = ", ".join(reasons)
                if output_dir is not None and snap.index in render_set:
                    output_dir.mkdir(parents=True, exist_ok=True)
                    img_name = f"{page_prefix}_{snap.index}.png"
                    snap.page.get_pixmap(dpi=render_dpi).save(str(output_dir / img_name))
                    notes.append(f"[Visual Content Detected: {reason_str} -> see {img_name}]")
                elif output_dir is not None:
                    notes.append(f"[Visual Content Detected: {reason_str} (skipped by visual budget)]")
                else:
                    notes.append(f"[Visual Content Detected: {reason_str}]")

            if emphasis:
                notes.append(f"[Emphasis Text: {'; '.join(f'\"{p}\"' for p in emphasis)}]")

            if snap.lines or notes:
                body = notes + (["\n".join(snap.lines)] if snap.lines else [])
                pages_md.append(f"--- Page {snap.index} ---\n" + "\n".join(body))

    return "\n\n".join(pages_md)


def copy_project_preserving_structure(src_dir: Path, dst_dir: Path) -> list[Path]:
    """
    Copy the full task directory hierarchy into the sandbox while temporarily excluding
    PDF files (avoiding redundant raw PDF reads by agents). Returns excluded PDF paths.
    """
    src_root = src_dir.resolve()
    excluded_pdfs: list[Path] = []

    def _ignore_pdfs(current_dir: str, names: list[str]) -> set[str]:
        cur = Path(current_dir)
        ignored: set[str] = set()
        for name in names:
            p = cur / name
            if p.is_file() and p.suffix.lower() == ".pdf":
                excluded_pdfs.append(p.resolve().relative_to(src_root))
                ignored.add(name)
        return ignored

    shutil.copytree(src_root, dst_dir, ignore=_ignore_pdfs)
    return sorted(excluded_pdfs)


def restore_excluded_files(src_dir: Path, dst_dir: Path, rel_paths: list[Path]) -> None:
    """Restore excluded PDFs to their exact original relative paths during finalization."""
    for rel in rel_paths:
        src = src_dir / rel
        dst = dst_dir / rel
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def _is_tree_noise(rel_path: Path) -> bool:
    if any(part in IGNORED_DIR_NAMES or part.endswith(IGNORED_DIR_SUFFIXES) for part in rel_path.parts[:-1]):
        return True
    name = rel_path.name
    if name in CONTROL_FILES or (name.startswith(f"{SPEC_PAGE_PREFIX}_") and name.lower().endswith(".png")):
        return True
    return name.lower().endswith(IGNORED_FILE_SUFFIXES)


def build_file_tree(work_dir: Path) -> str:
    """List relevant source/config/test files with sizes, filtering IDE noise non-destructively."""
    return "\n".join(
        f"{rel.as_posix()} ({p.stat().st_size / 1024:.1f} KB)"
        for p in sorted(work_dir.rglob("*"))
        if p.is_file() and not _is_tree_noise(rel := p.relative_to(work_dir))
    )


def detect_local_tools(extra_dirs: list[Path] | None = None) -> str:
    """Probe locally installed CLI build/test tools so planned commands stay executable."""
    search_path = os.environ.get("PATH", "")
    candidate_dirs = list(extra_dirs or [])
    default_iverilog = Path(r"C:\iverilog\bin")
    if os.name == "nt" and default_iverilog.is_dir():
        candidate_dirs.append(default_iverilog)

    for tool_dir in candidate_dirs:
        if tool_dir.is_dir() and str(tool_dir).lower() not in search_path.lower():
            search_path = f"{tool_dir}{os.pathsep}{search_path}"

    found = [tool for tool in LOCAL_CLI_TOOLS if shutil.which(tool, path=search_path)]
    return "\n".join(found) if found else "(No standard CLI build/test tools detected)"


def load_plan_json(plan_path: Path) -> dict[str, Any]:
    """Parse _PLAN.json while tolerating occasional Markdown code fences."""
    text = plan_path.read_text(encoding="utf-8").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
    return json.loads(text)


def safe_clean_junk(work_dir: Path, globs: list[str]) -> int:
    """Remove sandbox-scoped junk matching vetted globs while blocking traversal and protecting control files."""
    root = work_dir.resolve()
    removed = 0
    for pattern in globs:
        pat = (pattern or "").strip()
        if not pat or pat in {"*", "*.*", ".", "..", "/", "\\"} or ".." in pat:
            continue
        if Path(pat).is_absolute():
            continue
        for target in list(root.rglob(pat)):
            if not target.exists() or target == root or target.name in CONTROL_FILES:
                continue
            # Prevent symlink or path-resolution escapes outside the sandbox root
            if not target.resolve().is_relative_to(root):
                continue
            try:
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
                removed += 1
            except OSError:
                pass
    return removed
