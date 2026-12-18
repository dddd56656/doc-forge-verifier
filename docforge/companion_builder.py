"""Study-companion Markdown scaffolder, pluggable annotator hook, and boilerplate/diff cleaner."""

from __future__ import annotations

import difflib
import hashlib
import json
import math
import os
import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .extractor import parse_raw_pages

AnnotatorHook = Callable[[int, str, dict[str, Any]], str]

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
_MULTI_WS_RE = re.compile(r"\s+")
_CN_PAGE_RE = re.compile(r"第\s*\d+\s*页(?:\s*/\s*共\s*\d+\s*页)?")
_EN_PAGE_RE = re.compile(r"\bpage\s*\d+(?:\s*(?:of|/)\s*\d+)?\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b\d{4}[-/\.]\d{1,2}[-/\.]\d{1,2}\b")
_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_UNSAFE_SLUG_RE = re.compile(r'[\\/:*?"<>|\s]+')


@dataclass
class BoilerplateEntry:
    """Metadata describing a detected running header/footer line."""

    fingerprint: str
    sample_text: str
    position: str  # "header" | "footer" | "window"
    occurrences: int
    pages: list[int]


@dataclass
class CleanSummary:
    """Result of running boilerplate removal and optional exact-line deduplication."""

    cleaned_pages: list[str]
    boilerplate_entries: list[BoilerplateEntry] = field(default_factory=list)
    boilerplate_removed_count: int = 0
    exact_duplicates_removed: int = 0
    original_chars: int = 0
    cleaned_chars: int = 0


@dataclass
class DiffSummary:
    """Structured diff statistics between two text versions."""

    label_v1: str
    label_v2: str
    similarity: float
    added_lines: int
    removed_lines: int
    unchanged_lines: int
    unified_diff: str


def normalize_line(line: str, *, mask_numbers: bool = False) -> str:
    """Normalize a line with NFKC, zero-width stripping, and whitespace collapsing."""
    text = unicodedata.normalize("NFKC", line)
    text = _ZERO_WIDTH_RE.sub("", text)
    text = text.replace("\u3000", " ").strip()
    text = _MULTI_WS_RE.sub(" ", text)
    if mask_numbers:
        text = _CN_PAGE_RE.sub("第#页", text)
        text = _EN_PAGE_RE.sub("page #", text)
        text = _ISO_DATE_RE.sub("#-#-#", text)
        text = _TIME_RE.sub("#:#", text)
    return text.lower()


def clean_boilerplate(
    pages: Sequence[str],
    *,
    window_size: int = 2,
    min_page_ratio: float = 0.5,
    min_occurrences: int = 2,
    rolling_window_pages: int = 5,
    max_boilerplate_len: int = 120,
    dedup_exact_lines: bool = False,
    min_exact_dedup_len: int = 10,
) -> CleanSummary:
    """Strip repeating running headers/footers across pages using sliding margin windows."""
    page_lines = [p.replace("\r\n", "\n").replace("\r", "\n").split("\n") for p in pages]
    original_chars = sum(len(p) for p in pages)
    if len(page_lines) < min_occurrences or window_size <= 0:
        return CleanSummary(
            cleaned_pages=[p.rstrip() for p in pages],
            original_chars=original_chars,
            cleaned_chars=sum(len(p.rstrip()) for p in pages),
        )

    occurrences: dict[str, list[tuple[int, int, str, str]]] = defaultdict(list)
    for page_idx, lines in enumerate(page_lines):
        non_empty = [
            (line_idx, ln)
            for line_idx, ln in enumerate(lines)
            if ln.strip() and not ln.strip().startswith(("```", "~~~", "#"))
        ]
        if not non_empty:
            continue
        margin = min(window_size, max(1, len(non_empty) // 3))
        header_slice = non_empty[:margin]
        header_ids = {idx for idx, _ in header_slice}
        footer_slice = [(idx, ln) for idx, ln in non_empty[-margin:] if idx not in header_ids]

        for pos, slice_items in (("header", header_slice), ("footer", footer_slice)):
            for line_idx, ln in slice_items:
                norm = normalize_line(ln, mask_numbers=True)
                if not norm or len(norm) > max_boilerplate_len:
                    continue
                fp = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
                occurrences[fp].append((page_idx, line_idx, pos, ln.strip()))

    drop_coords: set[tuple[int, int]] = set()
    entries: list[BoilerplateEntry] = []
    global_threshold = max(min_occurrences, math.ceil(len(page_lines) * min_page_ratio))

    for fp, hits in occurrences.items():
        distinct_pages = sorted({p for p, _, _, _ in hits})
        is_global = len(distinct_pages) >= global_threshold
        is_rolling = False
        if not is_global and rolling_window_pages >= 2 and len(distinct_pages) >= min_occurrences:
            left = 0
            for right in range(len(distinct_pages)):
                while distinct_pages[right] - distinct_pages[left] >= rolling_window_pages:
                    left += 1
                win_count = right - left + 1
                if win_count >= max(min_occurrences, min(3, rolling_window_pages)):
                    is_rolling = True
                    break
        if not (is_global or is_rolling):
            continue

        positions = {pos for _, _, pos, _ in hits}
        label = next(iter(positions)) if len(positions) == 1 else "window"
        for p_idx, l_idx, _, _ in hits:
            drop_coords.add((p_idx, l_idx))
        entries.append(
            BoilerplateEntry(
                fingerprint=fp,
                sample_text=hits[0][3],
                position=label,
                occurrences=len(hits),
                pages=[p + 1 for p in distinct_pages],
            )
        )

    entries.sort(key=lambda e: (-e.occurrences, e.sample_text))
    cleaned_pages: list[str] = []
    boilerplate_removed = 0
    exact_dups_removed = 0
    seen_exact: set[str] = set()

    for page_idx, lines in enumerate(page_lines):
        kept: list[str] = []
        in_fence = False
        for line_idx, ln in enumerate(lines):
            stripped = ln.strip()
            if stripped.startswith(("```", "~~~")):
                in_fence = not in_fence
                kept.append(ln)
                continue
            if (page_idx, line_idx) in drop_coords and not in_fence:
                boilerplate_removed += 1
                continue
            if dedup_exact_lines and not in_fence and stripped:
                norm = normalize_line(ln)
                if len(norm) >= min_exact_dedup_len:
                    if norm in seen_exact:
                        exact_dups_removed += 1
                        continue
                    seen_exact.add(norm)
            kept.append(ln)
        cleaned_pages.append("\n".join(kept).strip())

    return CleanSummary(
        cleaned_pages=cleaned_pages,
        boilerplate_entries=entries,
        boilerplate_removed_count=boilerplate_removed,
        exact_duplicates_removed=exact_dups_removed,
        original_chars=original_chars,
        cleaned_chars=sum(len(p) for p in cleaned_pages),
    )


def diff_documents(
    text_v1: str,
    text_v2: str,
    *,
    label_v1: str = "v1",
    label_v2: str = "v2",
    context_lines: int = 2,
) -> DiffSummary:
    """Compute similarity score and unified diff statistics between two text versions."""
    lines_v1 = text_v1.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    lines_v2 = text_v2.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    matcher = difflib.SequenceMatcher(a=lines_v1, b=lines_v2)
    diff_lines = list(
        difflib.unified_diff(
            lines_v1,
            lines_v2,
            fromfile=label_v1,
            tofile=label_v2,
            n=context_lines,
            lineterm="",
        )
    )
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    unchanged = sum(block.size for block in matcher.get_matching_blocks())
    return DiffSummary(
        label_v1=label_v1,
        label_v2=label_v2,
        similarity=round(matcher.ratio(), 4),
        added_lines=added,
        removed_lines=removed,
        unchanged_lines=unchanged,
        unified_diff="\n".join(diff_lines),
    )


def _safe_filename(rel_path: str) -> str:
    stem = Path(rel_path).with_suffix("").as_posix()
    cleaned = _UNSAFE_SLUG_RE.sub("_", stem).strip("._")
    return cleaned or "document"


def _quote_verbatim(text: str) -> list[str]:
    stripped = text.strip()
    if not stripped:
        return ["> 原文：（本页无提取文本，请对照原图或扫描件核阅）"]
    lines = stripped.splitlines()
    quoted = [f"> 原文：{lines[0]}"]
    for ln in lines[1:]:
        quoted.append(f"> {ln}" if ln.strip() else ">")
    return quoted


def _default_annotation(page_num: int, raw_text: str, doc_meta: dict[str, Any], *, use_placeholders: bool) -> str:
    low_pages = set(doc_meta.get("low_text_pages", []))
    img_pages = set(doc_meta.get("low_text_with_images", []))
    if use_placeholders:
        return f"TODO: 请补充第 {page_num} 页的逐句精讲、关键术语解释与工程避坑提示。"
    if page_num in img_pages:
        return f"本页为低文本图示页（提取字符 < {doc_meta.get('low_text_threshold', 30)}），已检测到内嵌图像对象，建议对照原图补充关键流程说明。"
    if page_num in low_pages or not raw_text.strip():
        return "本页文本密度较低，建议结合上下文确认是否为封面、分隔页或留白页。"

    first_line = next((ln.strip() for ln in raw_text.splitlines() if ln.strip()), "")
    preview = re.sub(r"^#+\s*", "", first_line)[:60]
    line_count = len([ln for ln in raw_text.splitlines() if ln.strip()])
    return f"本页围绕「{preview}」展开，共提取 {line_count} 行有效文本、{len(raw_text.strip())} 字符；关键术语与原文已逐行对齐，便于核查与检索。"


def _escape_md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def scaffold_companions(
    manifest_path: str | Path,
    out_docs_dir: str | Path,
    *,
    annotator: AnnotatorHook | None = None,
    include_todo_placeholders: bool = False,
    clean_headers_footers: bool = False,
    index_filename: str = "00_总索引.md",
    subdir_name: str = "companions",
    asset_map: dict[tuple[str, int], list[str]] | None = None,
) -> dict[str, Any]:
    """Generate structured side-by-side companion Markdown files and master index.

    Each companion contains:
      - ``## 第 N 页`` headings for exact ``1..N`` sequential coverage
      - ``> 原文：...`` verbatim quotes from extracted raw corpus
      - ``- **精讲**：...`` pluggable annotation (custom hook, placeholder, or summary)
      - ``## 本篇速查表`` page-by-page quick reference table
      - ``[返回总索引](...)`` verified relative backlink to *index_filename*
    """
    mpath = Path(manifest_path).resolve()
    manifest = json.loads(mpath.read_text(encoding="utf-8", errors="strict"))
    manifest_dir = mpath.parent
    docs_root = Path(out_docs_dir).resolve()
    target_dir = docs_root / subdir_name if subdir_name else docs_root
    target_dir.mkdir(parents=True, exist_ok=True)
    docs_root.mkdir(parents=True, exist_ok=True)
    index_path = docs_root / index_filename

    generated_docs: list[dict[str, Any]] = []
    index_rows: list[str] = []
    boilerplate_report: dict[str, list[dict[str, Any]]] = {}

    for doc in manifest.get("documents", []):
        doc_id = str(doc["id"])
        rel_path = str(doc["rel_path"])
        raw_path = manifest_dir / str(doc["extracted_file"])
        raw_map = parse_raw_pages(raw_path)
        expected_pages = int(doc["pages"])
        page_texts = [raw_map.get(p, "") for p in range(1, expected_pages + 1)]

        if clean_headers_footers and len(page_texts) >= 2:
            cleaned = clean_boilerplate(page_texts)
            if cleaned.boilerplate_entries:
                boilerplate_report[doc_id] = [
                    {
                        "sample_text": e.sample_text,
                        "position": e.position,
                        "occurrences": e.occurrences,
                        "pages": e.pages,
                    }
                    for e in cleaned.boilerplate_entries
                ]
            working_pages = cleaned.cleaned_pages
        else:
            working_pages = page_texts

        # Avoid filename clashes by including doc index prefix when needed.
        safe_name = f"{doc['index']:02d}_{_safe_filename(rel_path)}_精读.md"
        md_path = target_dir / safe_name
        rel_md = md_path.relative_to(docs_root).as_posix()
        backlink_target = os.path.relpath(index_path, md_path.parent).replace("\\", "/")

        low_set = set(doc.get("low_text_pages", []))
        low_img_set = set(doc.get("low_text_with_images", []))
        title = doc.get("metadata", {}).get("Title") or Path(rel_path).stem

        md_lines: list[str] = [
            f"# {title} — 逐页精读",
            "",
            f"> 来源：`{rel_path}` ｜ 文档 ID：`{doc_id}` ｜ 共 **{expected_pages}** 页 ｜ 字符数：**{doc['chars_total']}** ｜ [返回总索引]({backlink_target})",
            "",
            "---",
            "",
        ]

        cheatsheet_rows: list[str] = []
        for pnum in range(1, expected_pages + 1):
            p_text = working_pages[pnum - 1]
            orig_len = len(page_texts[pnum - 1].strip())
            md_lines.append(f"## 第 {pnum} 页")
            md_lines.append("")
            md_lines.extend(_quote_verbatim(p_text))
            md_lines.append("")

            if pnum in low_img_set:
                md_lines.append(
                    f"> 提示：检测到低文本图示页（提取仅 {orig_len} 字符，含内嵌图像对象）。"
                )
                md_lines.append("")
            if asset_map and (doc_id, pnum) in asset_map:
                for img_rel in asset_map[(doc_id, pnum)]:
                    md_lines.append(f"![第 {pnum} 页原图]({img_rel})")
                md_lines.append("")

            if annotator is not None:
                note = annotator(pnum, p_text, doc).strip()
            else:
                note = _default_annotation(
                    pnum,
                    p_text,
                    doc,
                    use_placeholders=include_todo_placeholders,
                )
            md_lines.append(f"- **精讲**：{note}")
            md_lines.append("")

            first_preview = next((ln.strip() for ln in p_text.splitlines() if ln.strip()), "（低文本/图示页）")
            first_preview = re.sub(r"^#+\s*", "", first_preview)[:42]
            status_tag = "图示页" if pnum in low_img_set else ("低文本" if pnum in low_set else "正文")
            cheatsheet_rows.append(
                f"| 第 {pnum} 页 | {status_tag} | {orig_len} | {_escape_md_cell(first_preview)} |"
            )

        md_lines.extend(
            [
                "---",
                "",
                "## 本篇速查表",
                "",
                "| 页码 | 类型 | 原文字符 | 摘要预览 |",
                "| :--- | :--- | ---: | :--- |",
                *cheatsheet_rows,
                "",
                f"[返回总索引]({backlink_target})",
                "",
            ]
        )

        md_path.write_text("\n".join(md_lines), encoding="utf-8")
        generated_docs.append(
            {
                "id": doc_id,
                "rel_path": rel_path,
                "target_md": rel_md,
                "pages": expected_pages,
                "bytes": md_path.stat().st_size,
            }
        )
        low_label = str(doc["low_text_pages"]) if doc["low_text_pages"] else "—"
        index_rows.append(
            f"| {doc['index']} | `{doc_id}` | `{rel_path}` | {expected_pages} | {doc['chars_total']} | {low_label} | `{rel_md}` | [阅读]({rel_md}) |"
        )

    summary = manifest.get("summary", {})
    index_lines = [
        "# 逐页精读总索引",
        "",
        f"> 文档数：**{summary.get('total_docs', len(generated_docs))}** ｜ 总页数：**{summary.get('total_pages', 0)}** ｜ 总字符：**{summary.get('total_chars', 0)}** ｜ 低文本页：**{summary.get('total_low_text_pages', 0)}**",
        "",
        "## 文档清单",
        "",
        "| 序号 | 文档 ID | 源文件 | 页数 | 字符数 | 低文本页 | 精读文档路径 | 链接 |",
        "| ---: | :--- | :--- | ---: | ---: | :--- | :--- | :--- |",
        *index_rows,
        "",
    ]
    index_path.write_text("\n".join(index_lines), encoding="utf-8")

    return {
        "index_path": str(index_path),
        "docs_dir": str(docs_root),
        "generated_count": len(generated_docs),
        "documents": generated_docs,
        "boilerplate_removed": boilerplate_report,
    }
