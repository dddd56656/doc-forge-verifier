"""Page-by-page PDF/Markdown/TXT extractor, synthetic PDF fixture builder, and SHA-256 cache."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import struct
import sys
import time
import zlib
from pathlib import Path
from typing import Any

try:
    from pypdf import PdfReader
    from pypdf.generic import IndirectObject

    HAS_PYPDF = True
except ImportError:
    PdfReader = None  # type: ignore[assignment,misc]
    IndirectObject = None  # type: ignore[assignment,misc]
    HAS_PYPDF = False

LOW_TEXT_THRESHOLD = 30
SUPPORTED_EXTENSIONS = (".pdf", ".md", ".markdown", ".txt")
PAGE_MARKER_RAW_RE = re.compile(r"^=== PAGE (\d+) ===\s*$")
_FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_MD_HEADING_RE = re.compile(r"^(#{1,2})\s+(.+?)\s*$")
_PAGEBREAK_COMMENT_RE = re.compile(r"^\s*<!--\s*pagebreak\s*-->\s*$", re.IGNORECASE)
_IMAGE_REF_RE = re.compile(r"!\[[^\]]*\]\([^)]+\)|<img\s+[^>]*src=", re.IGNORECASE)

logging.getLogger("pypdf").setLevel(logging.ERROR)


def sha256_bytes(data: bytes) -> str:
    """Return the hex SHA-256 digest for raw bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    """Compute SHA-256 digest for a file in streaming 64 KiB chunks."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def to_posix_rel(path: Path, base: Path) -> str:
    """Return a POSIX-style path relative to *base*."""
    return path.resolve().relative_to(base.resolve()).as_posix()


def make_doc_id(index: int, rel_path: str) -> str:
    """Generate a deterministic, filesystem-safe document identifier."""
    digest = hashlib.sha1(rel_path.encode("utf-8")).hexdigest()[:6]
    return f"doc_{index:02d}_{digest}"


def _escape_pdf_text(text: str) -> str:
    # Helvetica Type1 accepts ASCII/Latin-1 cleanly; keep printable ASCII for deterministic extraction.
    safe = text.encode("ascii", errors="replace").decode("ascii")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _make_text_stream(lines: list[tuple[int, int, int, str]]) -> bytes:
    commands = ["BT"]
    for x, y, size, text in lines:
        commands.append(f"/F1 {size} Tf")
        commands.append(f"1 0 0 1 {x} {y} Tm")
        commands.append(f"({_escape_pdf_text(text)}) Tj")
    commands.append("ET")
    return ("\n".join(commands) + "\n").encode("ascii")


def _make_image_stream(x: int = 72, y: int = 480, width: int = 240, height: int = 120) -> bytes:
    return f"q\n{width} 0 0 {height} {x} {y} cm\n/Im1 Do\nQ\n".encode("ascii")


def _assemble_pdf_bytes(objects: list[bytes], info_obj_id: int) -> bytes:
    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj_id, body in enumerate(objects, start=1):
        offsets.append(len(buf))
        buf.extend(f"{obj_id} 0 obj\n".encode("ascii"))
        buf.extend(body)
        if not body.endswith(b"\n"):
            buf.extend(b"\n")
        buf.extend(b"endobj\n")

    xref_offset = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    buf.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info {info_obj_id} 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(buf)


def default_synthetic_pages() -> list[dict[str, Any]]:
    """Default 4-page zero-copyright synthetic technical PDF specification."""
    header = "DocForge Synthetic Guide - Internal Engineering Spec"
    footer = "Copyright 2026 DocForge Lab - All Rights Reserved"
    return [
        {
            "lines": [
                (72, 760, 9, header),
                (72, 720, 16, "1. Pipeline Architecture Overview"),
                (72, 688, 11, "DocForge extracts source PDF and Markdown files page by page."),
                (72, 668, 11, "Each extracted document receives a SHA-256 content digest."),
                (72, 648, 11, "The extractor flags low-text scanned pages below 30 characters."),
                (72, 620, 11, "Stage 1: Extract raw corpus with === PAGE N === boundaries."),
                (72, 600, 11, "Stage 2: Scaffold structured side-by-side companion notes."),
                (72, 580, 11, "Stage 3: Verify fidelity, code fences, links, and assets."),
                (72, 560, 11, "Stage 4: Build a zero-CDN searchable static HTML site."),
                (72, 48, 9, footer),
            ],
            "with_image": False,
        },
        {
            "lines": [
                (72, 760, 9, header),
                (72, 720, 16, "2. Anti-Hallucination Quality Gate"),
                (72, 688, 11, "Sequential coverage enforces pages 1..N with zero gaps."),
                (72, 668, 11, "CommonMark fence scanner validates indented and quoted blocks."),
                (72, 648, 11, "Token recall compares CJK bigrams and ASCII identifiers."),
                (72, 628, 11, "Strict UTF-8 checks forbid U+FFFD replacement and NUL bytes."),
                (72, 600, 10, "report = verify_corpus(manifest_path, docs_dir)"),
                (72, 582, 10, "assert report.passed and report.error_count == 0"),
                (72, 556, 11, "Relative links and file:// URIs must resolve on disk."),
                (72, 48, 9, footer),
            ],
            "with_image": False,
        },
        {
            "lines": [],
            "with_image": True,
        },
        {
            "lines": [
                (72, 760, 9, header),
                (72, 720, 16, "4. Zero-CDN Static Knowledge Site"),
                (72, 688, 11, "SiteBuilder renders Markdown safely with HTML escaping."),
                (72, 668, 11, "Instant client-side search works offline over file:// URLs."),
                (72, 648, 11, "Dark and light themes persist with CSS custom properties."),
                (72, 628, 11, "Quality badges display pass status, recall, and issue counts."),
                (72, 608, 11, "Print CSS formats clean paper and PDF exports automatically."),
                (72, 48, 9, footer),
            ],
            "with_image": False,
        },
    ]


def build_synthetic_pdf(
    output_path: str | Path,
    pages: list[dict[str, Any]] | None = None,
    *,
    title: str = "DocForge Synthetic Guide",
    author: str = "Su Weiwei",
) -> Path:
    """Create a valid PDF 1.4 fixture in pure Python (zero external dependencies).

    Each item in *pages* is a dict supporting:
      - ``lines``: list of ``(x, y, font_size, text)`` tuples (or plain strings).
      - ``with_image``: optional bool to embed a 2x2 RGB XObject image on the page.
    """
    spec_pages = pages if pages is not None else default_synthetic_pages()
    if not spec_pages:
        raise ValueError("build_synthetic_pdf requires at least one page")

    # Object layout:
    # 1: Catalog, 2: Pages, 3: Font, 4: Image XObject, 5: Info
    # Followed by pairs of (Page, ContentStream) starting at object 6.
    objects: list[bytes] = []
    font_id = 3
    image_id = 4
    info_id = 5

    page_ids: list[int] = []
    page_and_stream_objs: list[bytes] = []
    next_id = 6

    for page_spec in spec_pages:
        raw_lines = page_spec.get("lines", [])
        with_image = bool(page_spec.get("with_image", False))
        normalized_lines: list[tuple[int, int, int, str]] = []
        y_cursor = 720
        for item in raw_lines:
            if isinstance(item, str):
                normalized_lines.append((72, y_cursor, 11, item))
                y_cursor -= 20
            else:
                x, y, size, text = item
                normalized_lines.append((int(x), int(y), int(size), str(text)))

        stream_parts: list[bytes] = []
        if normalized_lines:
            stream_parts.append(_make_text_stream(normalized_lines))
        if with_image:
            stream_parts.append(_make_image_stream())
        stream_data = b"".join(stream_parts) if stream_parts else b"q Q\n"

        page_id = next_id
        stream_id = next_id + 1
        next_id += 2
        page_ids.append(page_id)

        resources: list[str] = []
        if normalized_lines:
            resources.append(f"/Font << /F1 {font_id} 0 R >>")
        if with_image:
            resources.append(f"/XObject << /Im1 {image_id} 0 R >>")
        res_str = " ".join(resources)

        page_obj = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << {res_str} >> /Contents {stream_id} 0 R >>"
        ).encode("ascii")
        stream_obj = (
            f"<< /Length {len(stream_data)} >>\nstream\n".encode("ascii")
            + stream_data
            + b"\nendstream"
        )
        page_and_stream_objs.append(page_obj)
        page_and_stream_objs.append(stream_obj)

    rgb_pixels = bytes(
        [
            37, 99, 235, 16, 185, 129,
            15, 23, 42, 226, 232, 240,
        ]
    )
    img_obj = (
        f"<< /Type /XObject /Subtype /Image /Width 2 /Height 2 /ColorSpace /DeviceRGB "
        f"/BitsPerComponent 8 /Length {len(rgb_pixels)} >>\nstream\n".encode("ascii")
        + rgb_pixels
        + b"\nendstream"
    )
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)

    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii"))
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    objects.append(img_obj)
    objects.append(
        f"<< /Title ({_escape_pdf_text(title)}) /Author ({_escape_pdf_text(author)}) >>".encode("ascii")
    )
    objects.extend(page_and_stream_objs)

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(_assemble_pdf_bytes(objects, info_obj_id=info_id))
    return out


def write_sample_png(output_path: str | Path, width: int = 240, height: int = 120) -> Path:
    """Write a valid RGB PNG diagram fixture in pure Python stdlib (no Pillow needed)."""

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    # Render a clean 4-stage pipeline diagram using colored blocks.
    bg = (241, 245, 249)
    border = (30, 41, 59)
    box_colors = [
        (37, 99, 235),   # Extract
        (14, 165, 233),  # Scaffold
        (16, 185, 129),  # Verify
        (99, 102, 241),  # Build Site
    ]
    rows: list[bytes] = []
    box_w = 42
    box_h = 56
    gap = 12
    start_x = (width - (4 * box_w + 3 * gap)) // 2
    start_y = (height - box_h) // 2

    for y in range(height):
        row = bytearray([0])  # PNG filter type 0 (None)
        for x in range(width):
            rgb = bg
            if x < 2 or x >= width - 2 or y < 2 or y >= height - 2:
                rgb = border
            else:
                for i, color in enumerate(box_colors):
                    bx0 = start_x + i * (box_w + gap)
                    bx1 = bx0 + box_w
                    by0 = start_y
                    by1 = start_y + box_h
                    if bx0 <= x < bx1 and by0 <= y < by1:
                        if x in (bx0, bx1 - 1) or y in (by0, by1 - 1):
                            rgb = border
                        else:
                            rgb = color
                        break
                    # Connector bar between stages
                    if i < 3 and bx1 <= x < bx1 + gap and (height // 2 - 2 <= y <= height // 2 + 2):
                        rgb = border
                        break
            row.extend(rgb)
        rows.append(bytes(row))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"".join(rows), level=6)
    png_bytes = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(png_bytes)
    return out


def _safe_resolve_pdf_obj(obj: Any) -> Any:
    try:
        if IndirectObject is not None and isinstance(obj, IndirectObject):
            return obj.get_object()
    except Exception:
        return None
    return obj


def count_page_images(page: Any) -> tuple[bool, int]:
    """Inspect ``/Resources/XObject`` recursively without decoding image bytes."""
    count = 0
    visited: set[int] = set()

    def walk_resources(res_obj: Any) -> None:
        nonlocal count
        res = _safe_resolve_pdf_obj(res_obj)
        if not isinstance(res, dict):
            return
        xobjs = _safe_resolve_pdf_obj(res.get("/XObject"))
        if not isinstance(xobjs, dict):
            return
        for ref in xobjs.values():
            rid = getattr(ref, "idnum", None)
            if rid is not None:
                if rid in visited:
                    continue
                visited.add(rid)
            obj = _safe_resolve_pdf_obj(ref)
            if not isinstance(obj, dict):
                continue
            subtype = obj.get("/Subtype")
            if subtype == "/Image":
                count += 1
            elif subtype == "/Form":
                sub_res = obj.get("/Resources")
                if sub_res is not None:
                    walk_resources(sub_res)

    try:
        walk_resources(page.get("/Resources"))
    except Exception:
        return False, 0
    return count > 0, count


def extract_pdf_outline(reader: Any) -> list[dict[str, Any]]:
    """Safely extract PDF bookmarks/outline into a nested JSON-serializable structure."""
    try:
        raw_outline = reader.outline
    except Exception:
        return []
    if not raw_outline:
        return []

    def convert(items: list[Any], depth: int = 0) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        if depth > 6:
            return result
        for item in items:
            if isinstance(item, list):
                if result:
                    result[-1]["children"] = convert(item, depth + 1)
                else:
                    result.extend(convert(item, depth + 1))
                continue
            try:
                title = str(getattr(item, "title", "") or "").strip()
            except Exception:
                title = ""
            page_num: int | None = None
            try:
                idx = reader.get_destination_page_number(item)
                if idx is not None:
                    page_num = int(idx) + 1
            except Exception:
                page_num = None
            result.append({"title": title, "page": page_num})
        return result

    try:
        return convert(list(raw_outline))
    except Exception:
        return []


def split_text_pages(text: str, *, mode: str = "auto") -> list[str]:
    """Split Markdown or plain text into logical pages.

    Supported *mode* values:
      - ``auto``: prefers explicit ``=== PAGE N ===`` markers, then ``\\f``,
        then ``<!-- pagebreak -->``, then Markdown H1/H2 headings (fence-aware).
      - ``markers``: split only on ``=== PAGE N ===`` markers.
      - ``formfeed``: split on ``\\f`` form-feed delimiters.
      - ``headings``: split on H1/H2 headings outside fenced code blocks.
      - ``single``: keep the entire text as one page.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    if mode == "single":
        return [normalized.rstrip()]

    def by_markers() -> list[str] | None:
        if not any(PAGE_MARKER_RAW_RE.match(ln) for ln in lines):
            return None
        chunks: list[list[str]] = []
        cur: list[str] | None = None
        for ln in lines:
            if PAGE_MARKER_RAW_RE.match(ln):
                if cur is not None:
                    chunks.append(cur)
                cur = []
            elif cur is not None:
                cur.append(ln)
        if cur is not None:
            chunks.append(cur)
        return ["\n".join(c).rstrip() for c in chunks] if chunks else None

    def by_formfeed() -> list[str] | None:
        if "\f" not in normalized:
            return None
        return [chunk.rstrip() for chunk in normalized.split("\f")]

    def by_pagebreak_comment() -> list[str] | None:
        if not any(_PAGEBREAK_COMMENT_RE.match(ln) for ln in lines):
            return None
        chunks: list[list[str]] = [[]]
        for ln in lines:
            if _PAGEBREAK_COMMENT_RE.match(ln):
                chunks.append([])
            else:
                chunks[-1].append(ln)
        return ["\n".join(c).rstrip() for c in chunks if "\n".join(c).strip() or len(chunks) == 1]

    def by_headings() -> list[str] | None:
        in_fence = False
        fence_char = ""
        fence_len = 0
        split_indices: list[tuple[int, int]] = []  # (line_idx, heading_level)
        for idx, ln in enumerate(lines):
            fm = _FENCE_LINE_RE.match(ln)
            if fm:
                marker, info = fm.groups()
                if not in_fence:
                    if not (marker[0] == "`" and "`" in info):
                        in_fence = True
                        fence_char = marker[0]
                        fence_len = len(marker)
                elif marker[0] == fence_char and len(marker) >= fence_len and not info.strip():
                    in_fence = False
                continue
            if in_fence:
                continue
            hm = _MD_HEADING_RE.match(ln)
            if hm:
                split_indices.append((idx, len(hm.group(1))))

        h2_indices = [idx for idx, lvl in split_indices if lvl == 2]
        h1_indices = [idx for idx, lvl in split_indices if lvl == 1]
        chosen = h2_indices if len(h2_indices) >= 2 else (h1_indices if len(h1_indices) >= 2 else [])
        if not chosen:
            return None

        # Prepend preamble lines before the first heading to the first chunk if non-empty.
        chunks: list[str] = []
        preamble = "\n".join(lines[: chosen[0]]).strip()
        for pos, start in enumerate(chosen):
            end = chosen[pos + 1] if pos + 1 < len(chosen) else len(lines)
            body = "\n".join(lines[start:end]).rstrip()
            if pos == 0 and preamble:
                body = f"{preamble}\n\n{body}"
            chunks.append(body)
        return chunks

    if mode == "markers":
        return by_markers() or [normalized.rstrip()]
    if mode == "formfeed":
        return by_formfeed() or [normalized.rstrip()]
    if mode == "headings":
        return by_headings() or [normalized.rstrip()]
    if mode == "auto":
        return (
            by_markers()
            or by_formfeed()
            or by_pagebreak_comment()
            or by_headings()
            or [normalized.rstrip()]
        )
    raise ValueError(f"Unsupported split_mode: {mode!r}")


def parse_raw_pages(raw_txt_path: str | Path) -> dict[int, str]:
    """Read a raw corpus file and return ``{page_num: page_text}``."""
    text = Path(raw_txt_path).read_text(encoding="utf-8", errors="strict")
    pages: dict[int, list[str]] = {}
    current_page: int | None = None
    for line in text.splitlines():
        m = PAGE_MARKER_RAW_RE.match(line)
        if m:
            current_page = int(m.group(1))
            pages[current_page] = []
        elif current_page is not None:
            pages[current_page].append(line)
    return {num: "\n".join(body).strip() for num, body in pages.items()}


def _write_raw_corpus(
    out_txt: Path,
    rel_path: str,
    file_hash: str,
    page_texts: list[str],
    *,
    low_text_threshold: int,
    low_text_pages: list[int],
    image_pages_count: int,
    toc_count: int,
) -> int:
    chars_total = sum(len(t.strip()) for t in page_texts)
    header = [
        f"# SOURCE: {rel_path}",
        f"# SHA256: {file_hash}",
        f"# PAGES: {len(page_texts)}",
        f"# CHARS_TOTAL: {chars_total}",
        f"# LOW_TEXT_PAGES (<{low_text_threshold} chars): {low_text_pages}",
        f"# IMAGE_PAGES_COUNT: {image_pages_count}",
        f"# TOC_ENTRIES: {toc_count}",
        "",
    ]
    blocks = [f"=== PAGE {i} ===\n{t.rstrip()}\n" for i, t in enumerate(page_texts, start=1)]
    out_txt.parent.mkdir(parents=True, exist_ok=True)
    out_txt.write_text("\n".join(header) + "\n".join(blocks), encoding="utf-8")
    return out_txt.stat().st_size


def _analyze_pages(
    page_texts: list[str],
    image_counts: list[int],
    low_text_threshold: int,
) -> dict[str, Any]:
    chars_total = 0
    low_text_pages: list[int] = []
    image_pages: list[int] = []
    low_text_with_images: list[int] = []
    low_text_details: list[dict[str, Any]] = []
    total_images_hint = 0

    for idx, text in enumerate(page_texts, start=1):
        stripped = text.strip()
        stripped_len = len(stripped)
        chars_total += stripped_len
        img_cnt = image_counts[idx - 1] if idx - 1 < len(image_counts) else 0
        has_img = img_cnt > 0
        if has_img:
            image_pages.append(idx)
            total_images_hint += img_cnt
        if stripped_len < low_text_threshold:
            low_text_pages.append(idx)
            if has_img:
                low_text_with_images.append(idx)
            low_text_details.append(
                {
                    "page": idx,
                    "chars": stripped_len,
                    "has_images": has_img,
                    "images_count": img_cnt,
                    "preview": stripped.replace("\n", " ")[:80],
                }
            )

    pages_count = len(page_texts)
    return {
        "pages": pages_count,
        "chars_total": chars_total,
        "avg_chars_per_page": round(chars_total / pages_count, 1) if pages_count else 0.0,
        "low_text_threshold": low_text_threshold,
        "low_text_pages": low_text_pages,
        "low_text_count": len(low_text_pages),
        "low_text_with_images": low_text_with_images,
        "low_text_details": low_text_details,
        "has_images_hint": bool(image_pages),
        "image_pages_count": len(image_pages),
        "total_images_hint": total_images_hint,
    }


def extract_pdf_file(
    pdf_path: Path,
    rel_path: str,
    out_txt: Path,
    *,
    low_text_threshold: int = LOW_TEXT_THRESHOLD,
    file_hash: str | None = None,
) -> dict[str, Any]:
    """Extract text, outline, low-text flags, and XObject image hints from a PDF."""
    if not HAS_PYPDF or PdfReader is None:
        raise RuntimeError(
            "pypdf is required for PDF extraction. Install optional extra: "
            'pip install "doc-forge-verifier[pdf]"'
        )

    t0 = time.monotonic()
    digest = file_hash or sha256_file(pdf_path)
    errors: list[str] = []
    encrypted = False
    metadata: dict[str, str] = {}
    toc: list[dict[str, Any]] = []
    page_texts: list[str] = []
    image_counts: list[int] = []

    try:
        reader = PdfReader(str(pdf_path), strict=False)
        encrypted = bool(getattr(reader, "is_encrypted", False))
        if encrypted:
            try:
                reader.decrypt("")
            except Exception as exc:
                errors.append(f"decrypt_failed: {exc}")

        try:
            if reader.metadata:
                for key in ("/Title", "/Author", "/Subject", "/Creator", "/Producer"):
                    val = reader.metadata.get(key)
                    if val:
                        metadata[key.lstrip("/")] = str(val).strip()[:200]
        except Exception:
            pass

        toc = extract_pdf_outline(reader)
        for p_idx, page in enumerate(reader.pages, start=1):
            text = ""
            img_cnt = 0
            try:
                raw_text = page.extract_text() or ""
                text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
                _has_img, img_cnt = count_page_images(page)
            except Exception as exc:
                errors.append(f"page_{p_idx}: {type(exc).__name__}: {exc}")
            page_texts.append(text)
            image_counts.append(img_cnt)
    except Exception as exc:
        errors.append(f"reader_failed: {type(exc).__name__}: {exc}")

    stats = _analyze_pages(page_texts, image_counts, low_text_threshold)
    raw_bytes_written = _write_raw_corpus(
        out_txt,
        rel_path,
        digest,
        page_texts,
        low_text_threshold=low_text_threshold,
        low_text_pages=stats["low_text_pages"],
        image_pages_count=stats["image_pages_count"],
        toc_count=len(toc),
    )

    return {
        "source_type": "pdf",
        "rel_path": rel_path,
        "sha256": digest,
        "file_size_bytes": pdf_path.stat().st_size,
        **stats,
        "toc": toc,
        "toc_count": len(toc),
        "extracted_txt_bytes": raw_bytes_written,
        "encrypted": encrypted,
        "metadata": metadata,
        "errors": errors,
        "elapsed_sec": round(time.monotonic() - t0, 3),
    }


def extract_text_file(
    text_path: Path,
    rel_path: str,
    out_txt: Path,
    *,
    low_text_threshold: int = LOW_TEXT_THRESHOLD,
    split_mode: str = "auto",
    file_hash: str | None = None,
) -> dict[str, Any]:
    """Split a Markdown or plain TXT file into ``=== PAGE N ===`` raw corpus pages."""
    t0 = time.monotonic()
    digest = file_hash or sha256_file(text_path)
    errors: list[str] = []
    source_type = "markdown" if text_path.suffix.lower() in {".md", ".markdown"} else "text"

    try:
        raw_bytes = text_path.read_bytes()
        text = raw_bytes.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        errors.append(f"invalid_utf8: {exc}")
        text = text_path.read_bytes().decode("utf-8", errors="replace")

    page_texts = split_text_pages(text, mode=split_mode)
    image_counts: list[int] = []
    toc: list[dict[str, Any]] = []
    for p_idx, page_body in enumerate(page_texts, start=1):
        img_cnt = len(_IMAGE_REF_RE.findall(page_body))
        image_counts.append(img_cnt)
        for line in page_body.splitlines():
            hm = _MD_HEADING_RE.match(line)
            if hm:
                toc.append({"title": hm.group(2).strip()[:120], "page": p_idx})
                break

    stats = _analyze_pages(page_texts, image_counts, low_text_threshold)
    raw_bytes_written = _write_raw_corpus(
        out_txt,
        rel_path,
        digest,
        page_texts,
        low_text_threshold=low_text_threshold,
        low_text_pages=stats["low_text_pages"],
        image_pages_count=stats["image_pages_count"],
        toc_count=len(toc),
    )

    return {
        "source_type": source_type,
        "rel_path": rel_path,
        "sha256": digest,
        "file_size_bytes": text_path.stat().st_size,
        **stats,
        "toc": toc,
        "toc_count": len(toc),
        "extracted_txt_bytes": raw_bytes_written,
        "encrypted": False,
        "metadata": {"Title": text_path.stem},
        "errors": errors,
        "elapsed_sec": round(time.monotonic() - t0, 3),
    }


def _discover_sources(source: Path, extensions: tuple[str, ...]) -> tuple[Path, list[Path]]:
    ext_set = {e.lower() for e in extensions}
    if source.is_file():
        if source.suffix.lower() not in ext_set:
            raise ValueError(f"Unsupported file extension: {source.name} (expected {sorted(ext_set)})")
        return source.parent.resolve(), [source.resolve()]
    if not source.is_dir():
        raise FileNotFoundError(f"Source path not found: {source}")
    files = sorted(
        (p.resolve() for p in source.rglob("*") if p.is_file() and p.suffix.lower() in ext_set),
        key=lambda p: to_posix_rel(p, source),
    )
    return source.resolve(), files


def extract_corpus(
    source: str | Path,
    out_dir: str | Path,
    *,
    low_text_threshold: int = LOW_TEXT_THRESHOLD,
    split_mode: str = "auto",
    use_cache: bool = True,
    extensions: tuple[str, ...] = SUPPORTED_EXTENSIONS,
) -> dict[str, Any]:
    """Extract a file or directory of PDF/Markdown/TXT sources into raw corpora + ``manifest.json``."""
    t0 = time.monotonic()
    source_root, files = _discover_sources(Path(source), extensions)
    out_root = Path(out_dir).resolve()
    raw_root = out_root / "raw"
    cache_root = out_root / ".cache"
    raw_root.mkdir(parents=True, exist_ok=True)
    if use_cache:
        cache_root.mkdir(parents=True, exist_ok=True)

    documents: list[dict[str, Any]] = []
    cache_hits = 0

    for idx, src_path in enumerate(files, start=1):
        rel_path = to_posix_rel(src_path, source_root)
        # Preserve original extension in raw filename to avoid collisions between e.g. foo.pdf and foo.md.
        out_txt = raw_root / f"{rel_path}.txt"
        extracted_rel = to_posix_rel(out_txt, out_root)
        digest = sha256_file(src_path)
        ext = src_path.suffix.lower()
        cache_key = f"{digest[:24]}_thr{low_text_threshold}_{split_mode}_{ext.lstrip('.')}.json"
        cache_file = cache_root / cache_key

        entry: dict[str, Any] | None = None
        if use_cache and cache_file.is_file() and out_txt.is_file():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                if cached.get("sha256") == digest and cached.get("low_text_threshold") == low_text_threshold:
                    entry = dict(cached)
                    entry["rel_path"] = rel_path
                    entry["extracted_file"] = extracted_rel
                    entry["cache_hit"] = True
                    cache_hits += 1
            except Exception:
                entry = None

        if entry is None:
            if ext == ".pdf":
                entry = extract_pdf_file(
                    src_path,
                    rel_path,
                    out_txt,
                    low_text_threshold=low_text_threshold,
                    file_hash=digest,
                )
            else:
                entry = extract_text_file(
                    src_path,
                    rel_path,
                    out_txt,
                    low_text_threshold=low_text_threshold,
                    split_mode=split_mode,
                    file_hash=digest,
                )
            entry["extracted_file"] = extracted_rel
            entry["cache_hit"] = False
            if use_cache and not entry.get("errors"):
                cache_file.write_text(json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8")

        entry["index"] = idx
        entry["id"] = make_doc_id(idx, rel_path)
        documents.append(entry)

    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "source_root": str(source_root),
        "generated_at_epoch": int(time.time()),
        "python_version": sys.version.split()[0],
        "low_text_threshold": low_text_threshold,
        "split_mode": split_mode,
        "summary": {
            "total_docs": len(documents),
            "total_pages": sum(int(d["pages"]) for d in documents),
            "total_chars": sum(int(d["chars_total"]) for d in documents),
            "docs_with_low_text_pages": sum(1 for d in documents if d["low_text_count"] > 0),
            "total_low_text_pages": sum(int(d["low_text_count"]) for d in documents),
            "total_low_text_with_images": sum(len(d["low_text_with_images"]) for d in documents),
            "cache_hits": cache_hits,
            "total_errors": sum(len(d["errors"]) for d in documents),
            "elapsed_sec": round(time.monotonic() - t0, 3),
        },
        "documents": documents,
    }

    manifest_path = out_root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest
