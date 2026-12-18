"""Anti-hallucination Markdown quality gate and PR-ready JSON/Markdown report generator."""

from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .extractor import parse_raw_pages

try:
    from PIL import Image

    HAS_PIL = True
except ImportError:
    Image = None  # type: ignore[assignment]
    HAS_PIL = False

FENCE_RE = re.compile(r"^((?: {0,3}> ?)*)( *)(\x60{3,}|~{3,})(.*)$")
PAGE_HEADING_MD_RE = re.compile(r"^##\s+第\s*(\d+)\s*页(?:\s*$|[\s（(：:—\-·【\[])")
MD_LINK_RE = re.compile(
    r"(!?)\[([^\]]*)\]\((<[^>]+>|[^()\s]+(?:\([^()]*\)[^()\s]*)*)(?:\s+\"[^\"]*\")?\)"
)
HTML_IMG_RE = re.compile(r"""<img\s+[^>]*src=["']([^"']+)["']""", re.IGNORECASE)
INLINE_CODE_RE = re.compile(r"(`+)(.+?)\1")
PLACEHOLDER_RE = re.compile(r"\b(TODO|FIXME|TBD|PLACEHOLDER)\b")
INDEX_ROW_RE = re.compile(
    r"^\|\s*\d+\s*\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|\s*(\d+)\s*\|.*?\|\s*`([^`]+\.md)`\s*\|"
)


@dataclass
class Issue:
    """Single quality-gate finding."""

    severity: str  # "ERROR" | "WARN"
    file: str
    line: int | None
    code: str
    message: str


@dataclass
class DocReport:
    """Per-document verification metrics and findings."""

    doc_id: str
    rel_path: str
    target_md: str
    expected_pages: int
    exists: bool = False
    bytes_size: int = 0
    lines_count: int = 0
    chars_count: int = 0
    found_pages: int = 0
    pages_ok: bool = False
    fences_balanced: bool = False
    fence_count: int = 0
    has_cheatsheet: bool = False
    has_backlink: bool = False
    link_refs: int = 0
    image_refs: int = 0
    avg_recall: float | None = None
    min_recall: float | None = None
    audited_pages: int = 0
    high_recall_pages_90: int = 0
    low_recall_pages: list[dict[str, Any]] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    @property
    def error_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == "ERROR")

    @property
    def warning_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == "WARN")

    @property
    def status(self) -> str:
        if self.error_count > 0:
            return "FAIL"
        if self.warning_count > 0:
            return "WARN"
        return "PASS"

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "rel_path": self.rel_path,
            "target_md": self.target_md,
            "expected_pages": self.expected_pages,
            "exists": self.exists,
            "bytes_size": self.bytes_size,
            "lines_count": self.lines_count,
            "chars_count": self.chars_count,
            "found_pages": self.found_pages,
            "pages_ok": self.pages_ok,
            "fences_balanced": self.fences_balanced,
            "fence_count": self.fence_count,
            "has_cheatsheet": self.has_cheatsheet,
            "has_backlink": self.has_backlink,
            "link_refs": self.link_refs,
            "image_refs": self.image_refs,
            "avg_recall": self.avg_recall,
            "min_recall": self.min_recall,
            "audited_pages": self.audited_pages,
            "high_recall_pages_90": self.high_recall_pages_90,
            "low_recall_pages": self.low_recall_pages,
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "status": self.status,
            "issues": [i.__dict__ for i in self.issues],
        }


@dataclass
class QualityReport:
    """Aggregate corpus quality-gate report."""

    summary: dict[str, Any]
    documents: list[DocReport]
    global_issues: list[Issue]
    assets: list[dict[str, Any]]
    spot_checks: list[dict[str, Any]]

    @property
    def passed(self) -> bool:
        return int(self.summary.get("errors", 1)) == 0

    @property
    def error_count(self) -> int:
        return int(self.summary.get("errors", 0))

    @property
    def warning_count(self) -> int:
        return int(self.summary.get("warnings", 0))

    def all_issues(self) -> list[Issue]:
        out = list(self.global_issues)
        for doc in self.documents:
            out.extend(doc.issues)
        return out

    def to_dict(self) -> dict[str, Any]:
        all_iss = self.all_issues()
        return {
            "summary": self.summary,
            "documents": [d.to_dict() for d in self.documents],
            "errors": [i.__dict__ for i in all_iss if i.severity == "ERROR"],
            "warnings": [i.__dict__ for i in all_iss if i.severity == "WARN"],
            "assets": self.assets,
            "spot_checks": self.spot_checks,
        }


def strip_inline_code(line: str) -> str:
    """Remove inline code spans so literal code examples don't trigger link/TODO false positives."""
    return INLINE_CODE_RE.sub("", line)


def scan_lines_with_fence_state(
    lines: list[str],
) -> tuple[list[tuple[int, str, bool]], list[tuple[int, str]], int]:
    """Track CommonMark code fences including indented and blockquote-nested fences.

    Returns:
        ``(annotated, unclosed, total_fence_lines)`` where ``annotated`` yields
        ``(lineno, line, is_inside_or_marker)`` and ``unclosed`` yields
        ``(open_lineno, marker_display)``.
    """
    annotated: list[tuple[int, str, bool]] = []
    open_state: dict[int, tuple[str, int, int, str]] = {}
    total_fence_lines = 0
    unclosed: list[tuple[int, str]] = []

    for lineno, line in enumerate(lines, start=1):
        cur_depth = 0
        tmp = line
        while True:
            mbq = re.match(r"^ {0,3}>", tmp)
            if mbq:
                cur_depth += 1
                tmp = tmp[mbq.end() :]
            else:
                break

        # Exiting a blockquote while a fence opened inside it remains unclosed is a syntax bug.
        for d in sorted(list(open_state.keys())):
            if d > cur_depth:
                _, _, oln, omk = open_state.pop(d)
                unclosed.append((oln, f"{'>' * d} {omk}"))

        m = FENCE_RE.match(line)
        if m:
            bq_prefix, _spaces, marker, info = m.groups()
            depth = bq_prefix.count(">")
            st = open_state.get(depth)
            if st is None:
                if any(d < depth for d in open_state):
                    annotated.append((lineno, line, True))
                    continue
                if not (marker[0] == "`" and "`" in info):
                    open_state[depth] = (marker[0], len(marker), lineno, marker)
                    total_fence_lines += 1
                    annotated.append((lineno, line, True))
                    continue
            else:
                open_char, open_len, _, _ = st
                if marker[0] == open_char and len(marker) >= open_len and info.strip() == "":
                    del open_state[depth]
                    total_fence_lines += 1
                    annotated.append((lineno, line, True))
                    continue

        annotated.append((lineno, line, any(d <= cur_depth for d in open_state)))

    for d in sorted(open_state.keys()):
        _, _, oln, omk = open_state[d]
        prefix = f"{'>' * d} " if d > 0 else ""
        unclosed.append((oln, f"{prefix}{omk}"))

    return annotated, unclosed, total_fence_lines


def resolve_target_path(md_path: Path, raw_target: str) -> tuple[bool, Path | None, str]:
    """Resolve a relative or ``file://`` link/image target relative to *md_path*."""
    target = raw_target.strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1].strip()
    if not target or target.startswith("#"):
        return True, None, "anchor"
    lower = target.lower()
    if lower.startswith(("http://", "https://", "mailto:", "tel:", "data:")):
        return True, None, "external"

    if lower.startswith("file://"):
        parsed = urlparse(target)
        url_path = unquote(parsed.path)
        if re.match(r"^/[A-Za-z]:/", url_path):
            url_path = url_path[1:]
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            url_path = f"//{parsed.netloc}{url_path}"
        return False, Path(url_path), "file_uri"

    path_part = unquote(target.split("#", 1)[0].split("?", 1)[0])
    if not path_part:
        return True, None, "anchor"
    p = Path(path_part)
    if not p.is_absolute():
        p = (md_path.parent / p).resolve()
    return False, p, "relative"


def normalize_for_tokens(text: str) -> str:
    """Normalize text for recall matching (collapse whitespace, lowercase)."""
    return re.sub(r"\s+", "", text.replace("\u00a0", " ")).lower()


def extract_content_tokens(text: str) -> set[str]:
    """Extract ASCII alphanumeric tokens (len >= 2) and CJK character bigrams."""
    tokens: set[str] = set()
    for word in re.findall(r"[A-Za-z0-9_]{2,}", text.lower()):
        tokens.add(word)
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        if len(run) == 1:
            tokens.add(run)
        else:
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    return tokens


def compute_page_recall(raw_text: str, md_section_text: str) -> tuple[float, int, int]:
    """Return ``(recall, hit_count, total_raw_tokens)`` for one raw page vs MD section."""
    raw_tokens = extract_content_tokens(raw_text)
    if not raw_tokens:
        return 1.0, 0, 0
    md_norm = normalize_for_tokens(md_section_text)
    hits = sum(1 for tok in raw_tokens if tok in md_norm)
    return hits / len(raw_tokens), hits, len(raw_tokens)


def extract_md_page_sections(
    annotated: list[tuple[int, str, bool]],
) -> tuple[list[tuple[int, int, str]], dict[int, str]]:
    """Extract ``## 第 K 页`` headings outside code fences and their text spans."""
    headings: list[tuple[int, int, str]] = []
    for lineno, line, in_fence in annotated:
        if in_fence:
            continue
        m = PAGE_HEADING_MD_RE.match(line)
        if m:
            headings.append((lineno, int(m.group(1)), line))

    sections: dict[int, str] = {}
    all_lines = [line for _, line, _ in annotated]
    for idx, (lineno, page_num, _) in enumerate(headings):
        start_idx = lineno - 1
        end_idx = headings[idx + 1][0] - 1 if idx + 1 < len(headings) else len(all_lines)
        body = "\n".join(all_lines[start_idx:end_idx])
        if idx + 1 == len(headings):
            body = re.split(r"\n#{1,3}\s+.*本篇速查表", body, maxsplit=1)[0]
        if page_num in sections:
            sections[page_num] += "\n" + body
        else:
            sections[page_num] = body
    return headings, sections


def parse_index_targets(index_path: Path) -> dict[str, dict[str, Any]]:
    """Parse doc mapping table rows from master index Markdown."""
    text = index_path.read_text(encoding="utf-8", errors="strict")
    mapping: dict[str, dict[str, Any]] = {}
    for lineno, line in enumerate(text.splitlines(), start=1):
        m = INDEX_ROW_RE.match(line.strip())
        if m:
            doc_id, rel_path, pages_str, target_md = m.groups()
            mapping[doc_id] = {
                "id": doc_id,
                "rel_path": rel_path,
                "pages": int(pages_str),
                "target_md": target_md,
                "index_line": lineno,
            }
    return mapping


def _validate_image_file(path: Path) -> tuple[bool, str | None, list[int] | None, str | None]:
    """Validate image bytes using Pillow if available, else pure-stdlib magic bytes."""
    size = path.stat().st_size
    if size == 0:
        return False, None, None, "Image file is 0 bytes"
    if HAS_PIL and Image is not None:
        try:
            with Image.open(path) as im:
                im.verify()
            with Image.open(path) as im:
                return True, im.format, list(im.size), None
        except Exception as exc:
            return False, None, None, f"PIL verify failed: {exc}"

    head = path.read_bytes()[:64]
    if head.startswith(b"\x89PNG\r\n\x1a\n") and len(head) >= 24:
        w = int.from_bytes(head[16:20], "big")
        h = int.from_bytes(head[20:24], "big")
        return True, "PNG", [w, h], None
    if head.startswith(b"\xff\xd8\xff"):
        return True, "JPEG", None, None
    if head.startswith((b"GIF87a", b"GIF89a")):
        return True, "GIF", None, None
    if head.startswith(b"BM"):
        return True, "BMP", None, None
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return True, "WEBP", None, None
    if path.suffix.lower() == ".svg":
        txt = path.read_text(encoding="utf-8", errors="ignore").lower()
        if "<svg" in txt:
            return True, "SVG", None, None
    return False, None, None, "Unrecognized or corrupt image header"


def _check_links_and_images(
    md_path: Path,
    rel_md: str,
    index_path: Path,
    assets_dir: Path | None,
    annotated: list[tuple[int, str, bool]],
    issues: list[Issue],
    referenced_assets: set[Path],
) -> tuple[int, int, bool]:
    link_count = 0
    image_count = 0
    has_valid_backlink = False
    assets_resolved = assets_dir.resolve() if assets_dir and assets_dir.exists() else None
    index_resolved = index_path.resolve()

    for lineno, line, in_fence in annotated:
        if in_fence:
            continue
        cleaned = strip_inline_code(line)
        for m in MD_LINK_RE.finditer(cleaned):
            is_img = m.group(1) == "!"
            text = m.group(2).strip()
            target = m.group(3).strip()
            if is_img:
                image_count += 1
            else:
                link_count += 1

            is_ext, resolved, kind = resolve_target_path(md_path, target)
            if is_ext or resolved is None:
                continue

            if not is_img and text == "返回总索引":
                try:
                    if resolved.exists() and resolved.resolve() == index_resolved:
                        has_valid_backlink = True
                except OSError:
                    pass

            if not resolved.exists():
                issues.append(
                    Issue(
                        "ERROR",
                        rel_md,
                        lineno,
                        "BROKEN_IMAGE" if is_img else "BROKEN_LINK",
                        f"Target does not exist ({kind}): {target}",
                    )
                )
            elif is_img:
                try:
                    res_real = resolved.resolve()
                    if assets_resolved and assets_resolved in res_real.parents:
                        referenced_assets.add(res_real)
                except OSError:
                    pass
                if resolved.is_file() and resolved.stat().st_size == 0:
                    issues.append(
                        Issue("ERROR", rel_md, lineno, "EMPTY_IMAGE", f"Image file is 0 bytes: {target}")
                    )

        for m in HTML_IMG_RE.finditer(cleaned):
            target = m.group(1).strip()
            image_count += 1
            is_ext, resolved, kind = resolve_target_path(md_path, target)
            if is_ext or resolved is None:
                continue
            if not resolved.exists():
                issues.append(
                    Issue("ERROR", rel_md, lineno, "BROKEN_IMAGE", f"HTML img does not exist ({kind}): {target}")
                )
            else:
                try:
                    res_real = resolved.resolve()
                    if assets_resolved and assets_resolved in res_real.parents:
                        referenced_assets.add(res_real)
                except OSError:
                    pass

    return link_count, image_count, has_valid_backlink


def verify_corpus(
    manifest_path: str | Path,
    docs_dir: str | Path,
    *,
    index_path: str | Path | None = None,
    assets_dir: str | Path | None = None,
    recall_threshold: float = 0.55,
    recall_error_threshold: float = 0.40,
    min_raw_len_for_recall: int = 25,
    placeholder_severity: str = "ERROR",
    orphan_asset_severity: str = "ERROR",
    seed: int = 42,
    spot_check_count: int = 6,
) -> QualityReport:
    """Verify every companion Markdown doc against its raw extracted corpus and manifest."""
    mpath = Path(manifest_path).resolve()
    docs_root = Path(docs_dir).resolve()
    idx_path = Path(index_path).resolve() if index_path else docs_root / "00_总索引.md"
    ast_dir = Path(assets_dir).resolve() if assets_dir else docs_root / "_assets"

    global_issues: list[Issue] = []
    if not mpath.is_file():
        global_issues.append(Issue("ERROR", str(mpath), None, "MISSING_MANIFEST", "manifest.json not found"))
        return QualityReport(
            summary={"status": "FAIL", "errors": 1, "warnings": 0, "passing_docs": 0, "total_docs": 0},
            documents=[],
            global_issues=global_issues,
            assets=[],
            spot_checks=[],
        )

    manifest = json.loads(mpath.read_text(encoding="utf-8", errors="strict"))
    manifest_docs: list[dict[str, Any]] = manifest.get("documents", [])
    manifest_dir = mpath.parent

    if not idx_path.is_file():
        global_issues.append(Issue("ERROR", idx_path.name, None, "MISSING_INDEX", f"Master index not found: {idx_path}"))
        return QualityReport(
            summary={"status": "FAIL", "errors": 1, "warnings": 0, "passing_docs": 0, "total_docs": len(manifest_docs)},
            documents=[],
            global_issues=global_issues,
            assets=[],
            spot_checks=[],
        )

    index_rel = idx_path.relative_to(docs_root).as_posix() if docs_root in idx_path.parents else idx_path.name
    try:
        index_bytes = idx_path.read_bytes()
        index_text = index_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        global_issues.append(Issue("ERROR", index_rel, None, "INVALID_UTF8", str(exc)))
        index_text = ""

    if "\ufffd" in index_text:
        global_issues.append(Issue("ERROR", index_rel, None, "REPLACEMENT_CHAR", "Index contains U+FFFD"))
    if "\x00" in index_text:
        global_issues.append(Issue("ERROR", index_rel, None, "NUL_CHAR", "Index contains NUL byte"))

    referenced_assets: set[Path] = set()
    idx_annotated, idx_unclosed, _ = scan_lines_with_fence_state(index_text.splitlines())
    for ln, mk in idx_unclosed:
        global_issues.append(Issue("ERROR", index_rel, ln, "UNCLOSED_FENCE", f"Unclosed fence `{mk}`"))
    if index_text:
        _check_links_and_images(idx_path, index_rel, idx_path, ast_dir, idx_annotated, global_issues, referenced_assets)

    index_map = parse_index_targets(idx_path) if index_text else {}
    manifest_ids = {str(d["id"]) for d in manifest_docs}
    index_ids = set(index_map.keys())
    for missing_id in sorted(manifest_ids - index_ids):
        global_issues.append(Issue("ERROR", index_rel, None, "INDEX_MISSING_ID", f"Manifest ID missing from index: {missing_id}"))
    for extra_id in sorted(index_ids - manifest_ids):
        global_issues.append(Issue("ERROR", index_rel, None, "INDEX_EXTRA_ID", f"Index ID missing from manifest: {extra_id}"))

    expected_targets = {info["target_md"] for info in index_map.values()}
    actual_md_files = {
        p.relative_to(docs_root).as_posix()
        for p in docs_root.rglob("*.md")
        if p.resolve() != idx_path.resolve()
    }
    for extra in sorted(actual_md_files - expected_targets):
        global_issues.append(Issue("WARN", extra, None, "UNEXPECTED_MD", "Extra Markdown file not listed in index"))

    doc_reports: list[DocReport] = []
    spot_candidates: list[dict[str, Any]] = []
    total_pages_expected = 0
    total_pages_found = 0
    total_audited_pages = 0
    total_high_recall_90 = 0
    all_page_recalls: list[float] = []
    total_bytes = 0
    total_lines = 0
    total_chars = 0

    for doc_meta in manifest_docs:
        doc_id = str(doc_meta["id"])
        expected_pages = int(doc_meta["pages"])
        total_pages_expected += expected_pages
        idx_info = index_map.get(doc_id)
        if not idx_info:
            continue
        target_md = str(idx_info["target_md"])
        rep = DocReport(
            doc_id=doc_id,
            rel_path=str(doc_meta["rel_path"]),
            target_md=target_md,
            expected_pages=expected_pages,
        )
        md_path = docs_root / target_md
        if not md_path.is_file():
            rep.issues.append(Issue("ERROR", target_md, None, "MISSING_FILE", f"Target companion missing: {target_md}"))
            doc_reports.append(rep)
            continue

        rep.exists = True
        raw_bytes = md_path.read_bytes()
        rep.bytes_size = len(raw_bytes)
        if rep.bytes_size == 0:
            rep.issues.append(Issue("ERROR", target_md, None, "EMPTY_FILE", "Target companion is 0 bytes"))
            doc_reports.append(rep)
            continue

        try:
            text = raw_bytes.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            rep.issues.append(Issue("ERROR", target_md, None, "INVALID_UTF8", str(exc)))
            doc_reports.append(rep)
            continue

        if "\ufffd" in text:
            bad_lines = [i for i, ln in enumerate(text.splitlines(), 1) if "\ufffd" in ln]
            rep.issues.append(
                Issue(
                    "ERROR",
                    target_md,
                    bad_lines[0],
                    "REPLACEMENT_CHAR",
                    f"Found {text.count(chr(0xFFFD))} U+FFFD char(s) at lines {bad_lines[:10]}",
                )
            )
        if "\x00" in text:
            rep.issues.append(Issue("ERROR", target_md, None, "NUL_CHAR", "Contains NUL (\\x00) byte"))

        lines = text.splitlines()
        rep.lines_count = len(lines)
        rep.chars_count = len(text)
        total_bytes += rep.bytes_size
        total_lines += rep.lines_count
        total_chars += rep.chars_count

        annotated, unclosed, fence_lines = scan_lines_with_fence_state(lines)
        rep.fence_count = fence_lines
        rep.fences_balanced = len(unclosed) == 0
        for ln, marker in unclosed:
            rep.issues.append(
                Issue("ERROR", target_md, ln, "UNCLOSED_FENCE", f"Unclosed markdown code fence `{marker}` opened at line {ln}")
            )

        non_fence_text = "\n".join(line for _, line, in_fence in annotated if not in_fence)
        rep.has_cheatsheet = "本篇速查表" in non_fence_text
        if not rep.has_cheatsheet:
            rep.issues.append(Issue("ERROR", target_md, None, "MISSING_CHEATSHEET", "Missing '本篇速查表' section"))

        l_cnt, i_cnt, has_bl = _check_links_and_images(
            md_path, target_md, idx_path, ast_dir, annotated, rep.issues, referenced_assets
        )
        rep.link_refs = l_cnt
        rep.image_refs = i_cnt
        rep.has_backlink = has_bl
        if not has_bl:
            rep.issues.append(
                Issue("ERROR", target_md, None, "MISSING_BACKLINK", "Missing valid [返回总索引](...) backlink to master index")
            )

        # Placeholder check (outside fences and inline code spans)
        placeholder_hits: list[tuple[int, str]] = []
        for lineno, line, in_fence in annotated:
            if in_fence:
                continue
            for m_ph in PLACEHOLDER_RE.finditer(strip_inline_code(line)):
                placeholder_hits.append((lineno, m_ph.group(1)))
        if placeholder_hits:
            rep.issues.append(
                Issue(
                    placeholder_severity,
                    target_md,
                    placeholder_hits[0][0],
                    "PLACEHOLDER_TOKEN",
                    f"Found {len(placeholder_hits)} TODO/FIXME/TBD/PLACEHOLDER token(s): {placeholder_hits[:5]}",
                )
            )

        # Sequential 1..N page coverage
        headings, sections = extract_md_page_sections(annotated)
        page_nums = [p for _, p, _ in headings]
        rep.found_pages = len(page_nums)
        total_pages_found += len(set(page_nums))

        expected_seq = list(range(1, expected_pages + 1))
        seen_counts: dict[int, int] = {}
        for p in page_nums:
            seen_counts[p] = seen_counts.get(p, 0) + 1
        dups = sorted(p for p, c in seen_counts.items() if c > 1)
        missing = sorted(set(expected_seq) - set(page_nums))
        out_of_range = sorted(p for p in set(page_nums) if p < 1 or p > expected_pages)
        in_order = page_nums == expected_seq

        if missing:
            rep.issues.append(Issue("ERROR", target_md, None, "MISSING_PAGES", f"Missing {len(missing)} page(s): {missing[:20]}"))
        if dups:
            dup_lines = [ln for ln, p, _ in headings if p in dups]
            rep.issues.append(Issue("ERROR", target_md, dup_lines[0], "DUPLICATE_PAGES", f"Duplicate page heading(s): {dups[:20]}"))
        if out_of_range:
            oor_lines = [ln for ln, p, _ in headings if p in out_of_range]
            rep.issues.append(Issue("ERROR", target_md, oor_lines[0], "OUT_OF_RANGE_PAGES", f"Out-of-range page heading(s): {out_of_range[:20]}"))
        if not missing and not dups and not out_of_range and not in_order:
            rep.issues.append(Issue("ERROR", target_md, None, "OUT_OF_ORDER_PAGES", f"Pages not strictly sequential 1..{expected_pages}"))
        rep.pages_ok = not missing and not dups and not out_of_range and in_order

        # Raw-to-companion token recall audit
        raw_txt_path = manifest_dir / str(doc_meta["extracted_file"])
        if raw_txt_path.is_file():
            raw_pages = parse_raw_pages(raw_txt_path)
            if len(raw_pages) != expected_pages:
                global_issues.append(
                    Issue(
                        "WARN",
                        str(doc_meta["extracted_file"]),
                        None,
                        "RAW_PAGE_MISMATCH",
                        f"Manifest expects {expected_pages} pages, raw corpus has {len(raw_pages)}",
                    )
                )
            low_text_set = set(doc_meta.get("low_text_pages", []))
            doc_recalls: list[float] = []
            missing_struct: list[int] = []
            for pnum in expected_seq:
                md_p = sections.get(pnum, "")
                if not md_p:
                    continue
                if pnum not in low_text_set and ("原文" not in md_p) and ("精讲" not in md_p):
                    missing_struct.append(pnum)
                raw_p = raw_pages.get(pnum, "")
                raw_compact_len = len(normalize_for_tokens(raw_p))
                if pnum not in low_text_set and raw_compact_len >= min_raw_len_for_recall:
                    recall, hits, total_toks = compute_page_recall(raw_p, md_p)
                    doc_recalls.append(recall)
                    all_page_recalls.append(recall)
                    total_audited_pages += 1
                    rep.audited_pages += 1
                    if recall >= 0.90:
                        rep.high_recall_pages_90 += 1
                        total_high_recall_90 += 1
                    if recall < recall_threshold:
                        rep.low_recall_pages.append(
                            {
                                "page": pnum,
                                "recall": round(recall, 3),
                                "hits": hits,
                                "total_tokens": total_toks,
                            }
                        )
                    spot_candidates.append(
                        {
                            "doc_id": doc_id,
                            "target_md": target_md,
                            "page": pnum,
                            "recall": round(recall, 3),
                            "hits": hits,
                            "total_tokens": total_toks,
                            "raw_preview": raw_p.replace("\n", " ")[:120],
                        }
                    )

            if doc_recalls:
                rep.avg_recall = round(sum(doc_recalls) / len(doc_recalls), 4)
                rep.min_recall = round(min(doc_recalls), 4)
            severe_drops = [item for item in rep.low_recall_pages if item["recall"] < recall_error_threshold]
            mild_drops = [item for item in rep.low_recall_pages if item["recall"] >= recall_error_threshold]
            if severe_drops:
                rep.issues.append(
                    Issue(
                        "ERROR",
                        target_md,
                        None,
                        "CRITICAL_LOW_RECALL",
                        f"{len(severe_drops)} page(s) below error recall threshold {recall_error_threshold}: "
                        f"{[(x['page'], x['recall']) for x in severe_drops[:10]]}",
                    )
                )
            if mild_drops:
                rep.issues.append(
                    Issue(
                        "WARN",
                        target_md,
                        None,
                        "LOW_TOKEN_RECALL",
                        f"{len(mild_drops)} page(s) below recall threshold {recall_threshold}: "
                        f"{[(x['page'], x['recall']) for x in mild_drops[:10]]}",
                    )
                )
            if missing_struct:
                rep.issues.append(
                    Issue(
                        "WARN",
                        target_md,
                        None,
                        "NO_ORIG_OR_EXPLAIN",
                        f"Non-low-text page(s) missing both '原文' and '精讲': {missing_struct[:15]}",
                    )
                )
        else:
            global_issues.append(
                Issue("ERROR", str(doc_meta["extracted_file"]), None, "MISSING_RAW_CORPUS", "Extracted raw corpus file missing")
            )

        doc_reports.append(rep)

    # Asset integrity & zero-orphan check
    asset_reports: list[dict[str, Any]] = []
    if ast_dir.is_dir():
        for asset_path in sorted(p for p in ast_dir.rglob("*") if p.is_file()):
            rel_asset = asset_path.relative_to(docs_root).as_posix()
            valid, fmt, size, err = _validate_image_file(asset_path)
            is_ref = asset_path.resolve() in referenced_assets
            if not valid:
                code = "EMPTY_ASSET" if asset_path.stat().st_size == 0 else "CORRUPT_IMAGE"
                global_issues.append(Issue("ERROR", rel_asset, None, code, err or "Invalid image"))
            if not is_ref:
                global_issues.append(
                    Issue(
                        orphan_asset_severity,
                        rel_asset,
                        None,
                        "ORPHAN_ASSET",
                        f"Asset file is not referenced by any document: {rel_asset}",
                    )
                )
            asset_reports.append(
                {
                    "path": rel_asset,
                    "bytes": asset_path.stat().st_size,
                    "referenced": is_ref,
                    "valid_image": valid,
                    "format": fmt,
                    "size": size,
                }
            )

    rng = random.Random(seed)
    pool = list(spot_candidates)
    rng.shuffle(pool)
    spot_selected = sorted(pool[:spot_check_count], key=lambda item: (item["target_md"], item["page"]))

    all_issues = list(global_issues)
    for rep in doc_reports:
        all_issues.extend(rep.issues)
    errors = [i for i in all_issues if i.severity == "ERROR"]
    warnings = [i for i in all_issues if i.severity == "WARN"]
    passing_docs = sum(1 for rep in doc_reports if rep.error_count == 0)
    avg_recall = round(sum(all_page_recalls) / len(all_page_recalls), 4) if all_page_recalls else 1.0
    high_recall_rate = round(total_high_recall_90 / total_audited_pages, 4) if total_audited_pages else 1.0

    summary = {
        "status": "PASS" if not errors else "FAIL",
        "passing_docs": passing_docs,
        "total_docs": len(manifest_docs),
        "pages_found": total_pages_found,
        "pages_expected": total_pages_expected,
        "total_bytes": total_bytes,
        "total_lines": total_lines,
        "total_chars": total_chars,
        "audited_pages": total_audited_pages,
        "avg_recall": avg_recall,
        "high_recall_rate_90": high_recall_rate,
        "assets_total": len(asset_reports),
        "assets_valid": sum(1 for a in asset_reports if a["valid_image"]),
        "assets_referenced": sum(1 for a in asset_reports if a["referenced"]),
        "errors": len(errors),
        "warnings": len(warnings),
        "recall_threshold": recall_threshold,
        "recall_error_threshold": recall_error_threshold,
    }
    return QualityReport(
        summary=summary,
        documents=doc_reports,
        global_issues=global_issues,
        assets=asset_reports,
        spot_checks=spot_selected,
    )


def write_json_report(report: QualityReport, out_path: str | Path) -> Path:
    """Serialize *report* to formatted UTF-8 JSON."""
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def write_markdown_report(report: QualityReport, out_path: str | Path) -> Path:
    """Render a PR-ready GitHub-flavored Markdown Quality Gate report."""
    s = report.summary
    badge = "PASS" if report.passed else "FAIL"
    lines: list[str] = [
        f"# Quality Gate Report — {badge}",
        "",
        f"> **状态**：`{badge}` ｜ **通过文档**：`{s['passing_docs']}/{s['total_docs']}` ｜ "
        f"**页码覆盖**：`{s['pages_found']}/{s['pages_expected']}` ｜ "
        f"**平均词元召回率**：`{s['avg_recall']:.1%}` ｜ "
        f"**错误 / 警告**：`{s['errors']} / {s['warnings']}`",
        "",
        "## 汇总指标",
        "",
        "| 指标 | 数值 |",
        "| :--- | ---: |",
        f"| 文档通过率 | {s['passing_docs']}/{s['total_docs']} |",
        f"| 严格顺序页码覆盖 (`1..N`) | {s['pages_found']}/{s['pages_expected']} |",
        f"| 审计非低文本页数 | {s['audited_pages']} |",
        f"| 平均词元召回率 | {s['avg_recall']:.2%} |",
        f"| 高召回率页占比 (`>=90%`) | {s['high_recall_rate_90']:.2%} |",
        f"| 总字节 / 行数 / 字符数 | {s['total_bytes']:,} B / {s['total_lines']:,} / {s['total_chars']:,} |",
        f"| 图片资源（有效 / 已引用 / 总数） | {s['assets_valid']} / {s['assets_referenced']} / {s['assets_total']} |",
        f"| 硬错误 (ERROR) | {s['errors']} |",
        f"| 警告 (WARN) | {s['warnings']} |",
        "",
        "## 逐文档检查结果",
        "",
        "| 文档 | 页码 | 围栏平衡 | 速查表 | 返回索引 | 平均召回 | 错误 | 警告 | 状态 |",
        "| :--- | :--- | :---: | :---: | :---: | ---: | ---: | ---: | :---: |",
    ]

    for doc in sorted(report.documents, key=lambda d: d.target_md):
        rec = f"{doc.avg_recall:.1%}" if doc.avg_recall is not None else "n/a"
        fence_ok = "YES" if doc.fences_balanced else "NO"
        cs_ok = "YES" if doc.has_cheatsheet else "NO"
        bl_ok = "YES" if doc.has_backlink else "NO"
        lines.append(
            f"| `{doc.target_md}` | {doc.found_pages}/{doc.expected_pages} | {fence_ok} | {cs_ok} | {bl_ok} | "
            f"{rec} | {doc.error_count} | {doc.warning_count} | `{doc.status}` |"
        )

    all_issues = report.all_issues()
    if all_issues:
        lines.extend(
            [
                "",
                "## 问题明细",
                "",
                "| 级别 | 代码 | 文件与行号 | 说明 |",
                "| :---: | :--- | :--- | :--- |",
            ]
        )
        for iss in all_issues:
            loc = f"{iss.file}:{iss.line}" if iss.line else iss.file
            msg = iss.message.replace("|", "\\|")
            lines.append(f"| `{iss.severity}` | `{iss.code}` | `{loc}` | {msg} |")
    else:
        lines.extend(["", "## 问题明细", "", "无错误、无警告，全部检查项通过。"])

    if report.assets:
        lines.extend(
            [
                "",
                "## 图片资源审计",
                "",
                "| 资源路径 | 格式 | 大小 (B) | 有效 | 已引用 |",
                "| :--- | :--- | ---: | :---: | :---: |",
            ]
        )
        for a in report.assets:
            lines.append(
                f"| `{a['path']}` | {a.get('format') or 'UNKNOWN'} | {a['bytes']:,} | "
                f"{'YES' if a['valid_image'] else 'NO'} | {'YES' if a['referenced'] else 'NO'} |"
            )

    if report.spot_checks:
        lines.extend(
            [
                "",
                "## 随机抽样核验",
                "",
                "| 文档 | 页码 | 召回率 | 命中/总词元 | 原文预览 |",
                "| :--- | ---: | ---: | ---: | :--- |",
            ]
        )
        for sp in report.spot_checks:
            prev = sp["raw_preview"].replace("|", "\\|")
            lines.append(
                f"| `{sp['target_md']}` | {sp['page']} | {sp['recall']:.1%} | "
                f"{sp['hits']}/{sp['total_tokens']} | {prev} |"
            )

    lines.append("")
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
