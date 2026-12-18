"""Zero-CDN, XSS-safe, searchable static HTML knowledge site generator."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .quality_gate import QualityReport, scan_lines_with_fence_state, write_markdown_report

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_HR_RE = re.compile(r"^\s*(?:---+|\*\*\*+|___+)\s*$")
_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_OL_RE = re.compile(r"^(\s*)\d+[.)]\s+(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_INLINE_CODE_RE = re.compile(r"(`+)(.+?)\1")
_MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\((<[^>]+>|[^()\s]+(?:\([^()]*\)[^()\s]*)*)\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((<[^>]+>|[^()\s]+(?:\([^()]*\)[^()\s]*)*)\)")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*\n]+?)\*(?!\*)")
_STRIKE_RE = re.compile(r"~~(.+?)~~")
_SAFE_SCHEMES = {"http", "https", "mailto"}
_PAGE_HEADING_RE = re.compile(r"^第\s*(\d+)\s*页")
_UNSAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9\u4e00-\u9fff_-]+")


def _slugify(text: str, used: set[str]) -> str:
    pm = _PAGE_HEADING_RE.match(text.strip())
    if pm:
        base = f"page-{pm.group(1)}"
    elif "本篇速查表" in text:
        base = "cheatsheet"
    else:
        base = _UNSAFE_SLUG_RE.sub("-", text.strip().lower()).strip("-") or "section"
    candidate = base
    idx = 2
    while candidate in used:
        candidate = f"{base}-{idx}"
        idx += 1
    used.add(candidate)
    return candidate


def _sanitize_url(raw_url: str, *, allow_mailto: bool = True) -> tuple[str, bool]:
    """Allow only relative URLs, anchors, and safe schemes. Returns ``(url, is_safe)``."""
    url = raw_url.strip()
    if url.startswith("<") and url.endswith(">"):
        url = url[1:-1].strip()
    if not url:
        return "#blocked-unsafe-url", False
    # Strip control characters that browsers ignore when parsing schemes.
    cleaned = re.sub(r"[\x00-\x20\x7f]+", "", url)
    if cleaned.startswith("#"):
        return url, True
    if cleaned.startswith("//"):
        return "#blocked-unsafe-url", False
    parsed = urlsplit(cleaned)
    if parsed.scheme:
        scheme = parsed.scheme.lower()
        allowed = _SAFE_SCHEMES if allow_mailto else {"http", "https"}
        if scheme not in allowed:
            return "#blocked-unsafe-url", False
        return url, True
    return url, True


def _rewrite_relative_href(
    url: str,
    md_to_html_map: dict[str, str],
    current_md_rel: str | None,
    current_html_rel: str,
    index_rel: str,
) -> str:
    """Map relative Markdown links to their rendered HTML counterparts."""
    safe_url, is_safe = _sanitize_url(url, allow_mailto=True)
    if not is_safe:
        return safe_url
    if safe_url.startswith(("#", "http://", "https://", "mailto:")):
        return safe_url
    if current_md_rel is None:
        return safe_url

    parts = urlsplit(safe_url)
    path_part = unquote(parts.path)
    if not path_part:
        return safe_url

    current_dir = Path(current_md_rel).parent
    resolved = Path(os.path.normpath((current_dir / path_part).as_posix())).as_posix()
    target_html: str | None = None
    if resolved == index_rel:
        target_html = "index.html"
    elif resolved in md_to_html_map:
        target_html = md_to_html_map[resolved]

    if target_html is None:
        return safe_url

    cur_html_dir = Path(current_html_rel).parent.as_posix()
    rel_out = os.path.relpath(target_html, cur_html_dir if cur_html_dir != "." else ".").replace("\\", "/")
    if parts.fragment:
        return f"{rel_out}#{parts.fragment}"
    return rel_out


def _rewrite_image_src(
    src: str,
    current_md_rel: str | None,
    current_html_rel: str,
    docs_root: Path,
    assets_dir: Path | None,
    copied_assets_rel_root: str,
) -> str:
    safe_src, is_safe = _sanitize_url(src, allow_mailto=False)
    if not is_safe:
        return safe_src
    if safe_src.startswith(("http://", "https://")):
        # Block remote images? Keep as safe link-escaped or pass; zero-CDN site assets stay local.
        return safe_src
    if current_md_rel is None or assets_dir is None:
        return safe_src

    src_path = unquote(urlsplit(safe_src).path)
    abs_target = (docs_root / Path(current_md_rel).parent / src_path).resolve()
    try:
        rel_inside_assets = abs_target.relative_to(assets_dir.resolve()).as_posix()
    except ValueError:
        return safe_src
    site_asset_path = f"{copied_assets_rel_root}/{rel_inside_assets}"
    cur_html_dir = Path(current_html_rel).parent.as_posix()
    return os.path.relpath(site_asset_path, cur_html_dir if cur_html_dir != "." else ".").replace("\\", "/")


def _render_inline(
    text: str,
    *,
    md_to_html_map: dict[str, str] | None = None,
    current_md_rel: str | None = None,
    current_html_rel: str = "index.html",
    index_rel: str = "00_总索引.md",
    docs_root: Path | None = None,
    assets_dir: Path | None = None,
    copied_assets_rel_root: str = "_assets",
) -> str:
    """Safely render inline Markdown while escaping all HTML and blocking unsafe URLs."""
    text = text.replace("\x00", "")
    tokens: list[str] = []

    def stash(html_fragment: str) -> str:
        idx = len(tokens)
        tokens.append(html_fragment)
        return f"\x00T{idx}T\x00"

    # 1. Inline code first (protects inner characters from formatting & HTML parsing).
    def repl_code(match: re.Match[str]) -> str:
        return stash(f"<code>{html.escape(match.group(2), quote=True)}</code>")

    working = _INLINE_CODE_RE.sub(repl_code, text)

    # 2. Images before links.
    def repl_img(match: re.Match[str]) -> str:
        alt = html.escape(match.group(1), quote=True)
        raw_src = match.group(2)
        if docs_root is not None:
            resolved_src = _rewrite_image_src(
                raw_src, current_md_rel, current_html_rel, docs_root, assets_dir, copied_assets_rel_root
            )
        else:
            resolved_src, _ = _sanitize_url(raw_src, allow_mailto=False)
        return stash(
            f'<img class="doc-img" src="{html.escape(resolved_src, quote=True)}" alt="{alt}" loading="lazy">'
        )

    working = _MD_IMG_RE.sub(repl_img, working)

    # 3. Links.
    def repl_link(match: re.Match[str]) -> str:
        label = html.escape(match.group(1), quote=True)
        raw_url = match.group(2)
        if md_to_html_map is not None:
            href = _rewrite_relative_href(raw_url, md_to_html_map, current_md_rel, current_html_rel, index_rel)
        else:
            href, _ = _sanitize_url(raw_url, allow_mailto=True)
        extra = ' target="_blank" rel="noopener noreferrer"' if href.startswith(("http://", "https://")) else ""
        return stash(f'<a href="{html.escape(href, quote=True)}"{extra}>{label}</a>')

    working = _MD_LINK_RE.sub(repl_link, working)

    # 4. Escape ALL remaining text (neutralizes raw <script>, <img onerror=...>, etc.).
    escaped = html.escape(working, quote=True)

    # 5. Safe inline emphasis.
    escaped = _BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = _ITALIC_RE.sub(r"<em>\1</em>", escaped)
    escaped = _STRIKE_RE.sub(r"<del>\1</del>", escaped)

    # 6. Restore stashed HTML fragments.
    def restore(match: re.Match[str]) -> str:
        return tokens[int(match.group(1))]

    return re.sub(r"\x00T(\d+)T\x00", restore, escaped)


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    cells: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(stripped):
        ch = stripped[i]
        if ch == "\\" and i + 1 < len(stripped) and stripped[i + 1] == "|":
            cur.append("|")
            i += 2
            continue
        if ch == "|":
            cells.append("".join(cur).strip())
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    cells.append("".join(cur).strip())
    return cells


def _render_code_block(code_lines: list[str], lang: str) -> str:
    safe_lang = html.escape(re.sub(r"[^a-zA-Z0-9_+#.-]", "", lang)[:32] or "text", quote=True)
    safe_code = html.escape("\n".join(code_lines), quote=False)
    return (
        f'<div class="code-wrap">'
        f'<div class="code-bar"><span class="code-lang">{safe_lang}</span>'
        f'<button type="button" class="copy-btn" data-copy="true">复制</button></div>'
        f'<pre><code class="lang-{safe_lang}">{safe_code}</code></pre>'
        f"</div>"
    )


def render_markdown_html(
    md_text: str,
    *,
    md_to_html_map: dict[str, str] | None = None,
    current_md_rel: str | None = None,
    current_html_rel: str = "index.html",
    index_rel: str = "00_总索引.md",
    docs_root: Path | None = None,
    assets_dir: Path | None = None,
    copied_assets_rel_root: str = "_assets",
) -> tuple[str, list[dict[str, Any]]]:
    """Render Markdown to strictly XSS-safe HTML and return ``(html_body, toc_entries)``."""
    lines = md_text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "").split("\n")
    used_slugs: set[str] = set()
    toc: list[dict[str, Any]] = []
    out: list[str] = []

    inline_kw = {
        "md_to_html_map": md_to_html_map,
        "current_md_rel": current_md_rel,
        "current_html_rel": current_html_rel,
        "index_rel": index_rel,
        "docs_root": docs_root,
        "assets_dir": assets_dir,
        "copied_assets_rel_root": copied_assets_rel_root,
    }

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # Fenced code block (top-level or list-indented)
        fm = re.match(r"^( *)(\x60{3,}|~{3,})(.*)$", line)
        if fm and not (fm.group(2)[0] == "`" and "`" in fm.group(3)):
            f_char = fm.group(2)[0]
            f_len = len(fm.group(2))
            lang = fm.group(3).strip().split()[0] if fm.group(3).strip() else "text"
            code_lines: list[str] = []
            i += 1
            while i < n:
                close_m = re.match(r"^( *)(\x60{3,}|~{3,})\s*$", lines[i])
                if close_m and close_m.group(2)[0] == f_char and len(close_m.group(2)) >= f_len:
                    i += 1
                    break
                code_lines.append(lines[i])
                i += 1
            out.append(_render_code_block(code_lines, lang))
            continue

        # Horizontal rule
        if _HR_RE.match(line):
            out.append("<hr>")
            i += 1
            continue

        # ATX Heading
        hm = _HEADING_RE.match(line)
        if hm:
            lvl = len(hm.group(1))
            raw_title = hm.group(2).strip()
            slug = _slugify(raw_title, used_slugs)
            inner = _render_inline(raw_title, **inline_kw)
            if 2 <= lvl <= 3:
                toc.append({"level": lvl, "title": raw_title, "id": slug})
            out.append(f'<h{lvl} id="{slug}"><a class="anchor" href="#{slug}" aria-hidden="true">#</a>{inner}</h{lvl}>')
            i += 1
            continue

        # Blockquote (supports nested quote-fences recursively!)
        if re.match(r"^ {0,3}>", line):
            bq_lines: list[str] = []
            while i < n and re.match(r"^ {0,3}>", lines[i]):
                bq_lines.append(re.sub(r"^ {0,3}> ?", "", lines[i], count=1))
                i += 1
            joined_bq = "\n".join(bq_lines)
            cls = "quote-block quote-verbatim" if "原文：" in joined_bq or "原文:" in joined_bq else "quote-block"
            inner_html, _ = render_markdown_html(joined_bq, **inline_kw)
            out.append(f'<blockquote class="{cls}">{inner_html}</blockquote>')
            continue

        # GFM Table
        if "|" in line and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
            headers = _split_table_row(line)
            i += 2
            rows_html: list[str] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                cells = _split_table_row(lines[i])
                tds = "".join(f"<td>{_render_inline(c, **inline_kw)}</td>" for c in cells)
                rows_html.append(f"<tr>{tds}</tr>")
                i += 1
            ths = "".join(f"<th>{_render_inline(h, **inline_kw)}</th>" for h in headers)
            out.append(
                f'<div class="table-wrap"><table><thead><tr>{ths}</tr></thead>'
                f'<tbody>{"".join(rows_html)}</tbody></table></div>'
            )
            continue

        # Unordered list
        if _UL_RE.match(line):
            items: list[str] = []
            while i < n and _UL_RE.match(lines[i]):
                m = _UL_RE.match(lines[i])
                assert m is not None
                items.append(f"<li>{_render_inline(m.group(2).strip(), **inline_kw)}</li>")
                i += 1
            out.append(f"<ul>{''.join(items)}</ul>")
            continue

        # Ordered list
        if _OL_RE.match(line):
            items = []
            while i < n and _OL_RE.match(lines[i]):
                m = _OL_RE.match(lines[i])
                assert m is not None
                items.append(f"<li>{_render_inline(m.group(2).strip(), **inline_kw)}</li>")
                i += 1
            out.append(f"<ol>{''.join(items)}</ol>")
            continue

        # Paragraph
        para_lines: list[str] = []
        while i < n:
            cur = lines[i]
            if not cur.strip():
                break
            if (
                _HEADING_RE.match(cur)
                or _HR_RE.match(cur)
                or re.match(r"^ {0,3}>", cur)
                or _UL_RE.match(cur)
                or _OL_RE.match(cur)
                or re.match(r"^( *)(\x60{3,}|~{3,})", cur)
            ):
                break
            if "|" in cur and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
                break
            para_lines.append(cur.strip())
            i += 1
        out.append(f"<p>{'<br>'.join(_render_inline(p, **inline_kw) for p in para_lines)}</p>")

    return "\n".join(out), toc


def _build_search_entries(
    doc_md_text: str,
    doc_title: str,
    doc_html_rel: str,
    status: str,
) -> list[dict[str, str]]:
    """Index each ``## 第 N 页`` / H2 section for instant client-side search."""
    lines = doc_md_text.replace("\r\n", "\n").splitlines()
    annotated, _, _ = scan_lines_with_fence_state(lines)
    used: set[str] = set()
    sections: list[tuple[str, str, list[str]]] = []
    cur_title = doc_title
    cur_id = ""
    cur_buf: list[str] = []

    for _lineno, ln, in_fence in annotated:
        if not in_fence:
            hm = _HEADING_RE.match(ln)
            if hm and len(hm.group(1)) == 2:
                if cur_buf:
                    sections.append((cur_title, cur_id, cur_buf))
                cur_title = hm.group(2).strip()
                cur_id = _slugify(cur_title, used)
                cur_buf = []
                continue
        cur_buf.append(ln)
    if cur_buf:
        sections.append((cur_title, cur_id, cur_buf))

    entries: list[dict[str, str]] = []
    for sec_title, sec_id, buf in sections:
        cleaned_lines = [re.sub(r"^\s*(?:>\s*)+", "", ln) for ln in buf]
        raw_plain = re.sub(r"[#*`|_~]", " ", " ".join(cleaned_lines))
        raw_plain = re.sub(r"\s+", " ", raw_plain).strip()
        if not raw_plain:
            continue
        url = f"{doc_html_rel}#{sec_id}" if sec_id else doc_html_rel
        entries.append(
            {
                "doc": doc_title,
                "section": sec_title,
                "status": status,
                "url": url,
                "snippet": raw_plain[:180],
                "body": raw_plain[:1200].lower(),
            }
        )
    return entries


_STYLE_CSS = """\
:root {
  --bg: #f8fafc;
  --surface: #ffffff;
  --surface-alt: #f1f5f9;
  --text: #0f172a;
  --muted: #475569;
  --border: #e2e8f0;
  --accent: #2563eb;
  --accent-soft: #eff6ff;
  --pass-bg: #ecfdf5;
  --pass-fg: #047857;
  --pass-bd: #a7f3d0;
  --warn-bg: #fffbeb;
  --warn-fg: #b45309;
  --warn-bd: #fde68a;
  --fail-bg: #fef2f2;
  --fail-fg: #b91c1c;
  --fail-bd: #fecaca;
  --code-bg: #0f172a;
  --code-fg: #e2e8f0;
  --shadow: 0 1px 3px rgba(15, 23, 42, .07), 0 1px 2px rgba(15, 23, 42, .04);
  --font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  --font-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
}
[data-theme="dark"] {
  --bg: #0b1120;
  --surface: #111827;
  --surface-alt: #1e293b;
  --text: #e2e8f0;
  --muted: #94a3b8;
  --border: #1e293b;
  --accent: #60a5fa;
  --accent-soft: #172554;
  --pass-bg: #052e16;
  --pass-fg: #6ee7b7;
  --pass-bd: #065f46;
  --warn-bg: #451a03;
  --warn-fg: #fcd34d;
  --warn-bd: #92400e;
  --fail-bg: #450a0a;
  --fail-fg: #fca5a5;
  --fail-bd: #991b1b;
  --code-bg: #020617;
  --code-fg: #e2e8f0;
  --shadow: 0 1px 3px rgba(0, 0, 0, .4);
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: var(--font-sans);
  font-size: 15px;
  line-height: 1.72;
}
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }

.topbar {
  position: sticky; top: 0; z-index: 40;
  display: flex; align-items: center; gap: 12px;
  height: 58px; padding: 0 18px;
  background: var(--surface); border-bottom: 1px solid var(--border);
  box-shadow: var(--shadow);
}
.brand { display: flex; align-items: center; gap: 9px; font-weight: 700; color: var(--text); white-space: nowrap; }
.brand svg { width: 24px; height: 24px; flex: 0 0 auto; }
.menu-btn {
  display: none; background: transparent; border: 1px solid var(--border);
  color: var(--text); border-radius: 8px; padding: 5px 9px; cursor: pointer;
}
.search-box { position: relative; flex: 1; max-width: 460px; margin: 0 auto; }
.search-input {
  width: 100%; padding: 7px 38px 7px 12px; border-radius: 9px;
  border: 1px solid var(--border); background: var(--surface-alt); color: var(--text);
  font-size: 14px; outline: none;
}
.search-input:focus { border-color: var(--accent); background: var(--surface); }
.search-kbd {
  position: absolute; right: 9px; top: 50%; transform: translateY(-50%);
  font-family: var(--font-mono); font-size: 11px; color: var(--muted);
  border: 1px solid var(--border); border-radius: 4px; padding: 0 5px; pointer-events: none;
}
.search-results {
  position: absolute; top: calc(100% + 6px); left: 0; right: 0; z-index: 60;
  max-height: 420px; overflow-y: auto;
  background: var(--surface); border: 1px solid var(--border);
  border-radius: 10px; box-shadow: 0 12px 32px rgba(15, 23, 42, .18);
  padding: 6px; display: none;
}
.search-results.open { display: block; }
.search-item { display: block; padding: 8px 10px; border-radius: 7px; color: var(--text); }
.search-item:hover { background: var(--surface-alt); text-decoration: none; }
.search-item-title { font-size: 13px; font-weight: 600; display: flex; justify-content: space-between; gap: 8px; }
.search-item-snip { font-size: 12px; color: var(--muted); margin-top: 2px; }
.search-empty { padding: 14px; font-size: 13px; color: var(--muted); text-align: center; }

.topbar-right { display: flex; align-items: center; gap: 8px; }
.theme-btn {
  display: inline-flex; align-items: center; justify-content: center;
  width: 34px; height: 34px; border-radius: 8px;
  border: 1px solid var(--border); background: var(--surface-alt);
  color: var(--text); cursor: pointer;
}
.badge {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 2px 9px; border-radius: 999px; font-size: 12px; font-weight: 600;
  border: 1px solid transparent; white-space: nowrap;
}
.badge-pass { background: var(--pass-bg); color: var(--pass-fg); border-color: var(--pass-bd); }
.badge-warn { background: var(--warn-bg); color: var(--warn-fg); border-color: var(--warn-bd); }
.badge-fail { background: var(--fail-bg); color: var(--fail-fg); border-color: var(--fail-bd); }

.layout { display: grid; grid-template-columns: 280px minmax(0, 1fr); min-height: calc(100vh - 58px); }
.sidebar {
  position: sticky; top: 58px; height: calc(100vh - 58px); overflow-y: auto;
  padding: 16px 14px 32px; background: var(--surface); border-right: 1px solid var(--border);
}
.nav-section-title {
  margin: 16px 6px 8px; font-size: 11px; font-weight: 700;
  text-transform: uppercase; letter-spacing: .06em; color: var(--muted);
}
.nav-link {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 7px 9px; border-radius: 8px; color: var(--text); font-size: 13.5px;
}
.nav-link:hover { background: var(--surface-alt); text-decoration: none; }
.nav-link.active { background: var(--accent-soft); color: var(--accent); font-weight: 600; }
.nav-toc { list-style: none; padding: 0 0 0 6px; margin: 0; border-left: 2px solid var(--border); }
.nav-toc a { display: block; padding: 4px 10px; font-size: 12.5px; color: var(--muted); border-radius: 0 6px 6px 0; }
.nav-toc a:hover, .nav-toc a.active { color: var(--accent); background: var(--accent-soft); text-decoration: none; }

.main { padding: 28px 34px 64px; max-width: 960px; width: 100%; margin: 0 auto; }
.hero {
  background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
  padding: 26px 28px; box-shadow: var(--shadow); margin-bottom: 22px;
}
.hero h1 { margin: 0 0 8px; font-size: 26px; line-height: 1.3; }
.hero p { margin: 0; color: var(--muted); }
.kpi-grid {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 12px; margin-bottom: 22px;
}
.kpi-card {
  background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
  padding: 14px 16px; box-shadow: var(--shadow);
}
.kpi-label { font-size: 12px; color: var(--muted); }
.kpi-value { font-size: 22px; font-weight: 700; margin-top: 2px; font-variant-numeric: tabular-nums; }
.doc-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 14px; }
.doc-card {
  display: flex; flex-direction: column; gap: 8px;
  background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
  padding: 16px 18px; box-shadow: var(--shadow); color: var(--text);
  transition: transform .12s ease, border-color .12s ease;
}
.doc-card:hover { transform: translateY(-2px); border-color: var(--accent); text-decoration: none; }
.doc-card-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.doc-card-title { font-weight: 700; font-size: 15px; }
.doc-card-meta { font-size: 12.5px; color: var(--muted); }
.recall-bar { height: 6px; border-radius: 99px; background: var(--surface-alt); overflow: hidden; }
.recall-fill { height: 100%; background: #10b981; }

.article-card {
  background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
  padding: 28px 32px; box-shadow: var(--shadow);
}
.meta-strip {
  display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
  padding: 10px 14px; margin-bottom: 18px; border-radius: 10px;
  background: var(--surface-alt); border: 1px solid var(--border); font-size: 12.5px; color: var(--muted);
}
.article-card h1 { margin-top: 0; font-size: 25px; line-height: 1.3; }
.article-card h2 {
  margin-top: 30px; padding-bottom: 6px; border-bottom: 1px solid var(--border);
  font-size: 19px; scroll-margin-top: 72px;
}
.article-card h3 { margin-top: 22px; font-size: 16px; scroll-margin-top: 72px; }
.anchor { margin-right: 6px; color: var(--muted); opacity: 0; font-weight: 400; }
h1:hover .anchor, h2:hover .anchor, h3:hover .anchor { opacity: 1; }
.quote-block {
  margin: 12px 0; padding: 10px 14px; border-left: 4px solid var(--accent);
  background: var(--accent-soft); border-radius: 0 8px 8px 0;
}
.quote-block p:first-child { margin-top: 0; }
.quote-block p:last-child { margin-bottom: 0; }
.code-wrap { margin: 14px 0; border-radius: 10px; overflow: hidden; border: 1px solid var(--border); }
.code-bar {
  display: flex; justify-content: space-between; align-items: center;
  padding: 5px 12px; background: #1e293b; color: #cbd5e1; font-size: 11.5px;
}
.copy-btn {
  background: transparent; color: #cbd5e1; border: 1px solid #475569;
  border-radius: 5px; padding: 2px 8px; font-size: 11px; cursor: pointer;
}
.copy-btn:hover { background: #334155; color: #fff; }
pre { margin: 0; padding: 14px; background: var(--code-bg); color: var(--code-fg); overflow-x: auto; font-size: 13px; line-height: 1.55; }
code { font-family: var(--font-mono); font-size: .9em; }
p code, li code, td code, blockquote code {
  background: var(--surface-alt); border: 1px solid var(--border);
  border-radius: 4px; padding: 1px 5px;
}
.table-wrap { overflow-x: auto; margin: 14px 0; }
table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
th, td { border: 1px solid var(--border); padding: 8px 10px; text-align: left; }
th { background: var(--surface-alt); font-weight: 600; }
.doc-img { max-width: 100%; height: auto; border-radius: 8px; border: 1px solid var(--border); margin: 10px 0; display: block; }
hr { border: none; border-top: 1px solid var(--border); margin: 22px 0; }
.pager { display: flex; justify-content: space-between; gap: 12px; margin-top: 22px; }
.pager a {
  flex: 1; padding: 12px 16px; border-radius: 10px;
  border: 1px solid var(--border); background: var(--surface);
  color: var(--text); box-shadow: var(--shadow); font-size: 13.5px;
}
.pager a:hover { border-color: var(--accent); text-decoration: none; }
.pager .next { text-align: right; }
.footer { margin-top: 32px; font-size: 12px; color: var(--muted); text-align: center; }

@media (max-width: 900px) {
  .layout { grid-template-columns: 1fr; }
  .menu-btn { display: inline-flex; }
  .sidebar {
    position: fixed; left: 0; top: 58px; z-index: 50; width: 280px;
    transform: translateX(-100%); transition: transform .18s ease; box-shadow: 0 8px 24px rgba(0, 0, 0, .2);
  }
  .sidebar.open { transform: translateX(0); }
  .main { padding: 18px 14px 48px; }
  .article-card { padding: 18px 16px; }
}

@media print {
  .topbar, .sidebar, .pager, .copy-btn, .search-results, .anchor { display: none !important; }
  .layout { display: block; }
  body, .article-card, .hero, .kpi-card { background: #fff !important; color: #000 !important; box-shadow: none !important; border-color: #cbd5e1 !important; }
  .main { max-width: none; padding: 0; }
  pre, .code-wrap, table, blockquote { break-inside: avoid; }
  pre { background: #f8fafc !important; color: #000 !important; border: 1px solid #cbd5e1; }
  a { color: #000 !important; text-decoration: underline; }
}
"""

_APP_JS = """\
(function () {
  "use strict";
  var root = document.documentElement;
  var themeBtn = document.getElementById("theme-toggle");
  var menuBtn = document.getElementById("menu-toggle");
  var sidebar = document.getElementById("sidebar");
  var searchInput = document.getElementById("search-input");
  var searchBox = document.getElementById("search-results");
  var basePrefix = document.body.getAttribute("data-root") || "";

  function applyTheme(theme) {
    root.setAttribute("data-theme", theme);
    try { localStorage.setItem("docforge-theme", theme); } catch (_) {}
  }
  var saved = null;
  try { saved = localStorage.getItem("docforge-theme"); } catch (_) {}
  if (saved === "dark" || saved === "light") {
    applyTheme(saved);
  } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
    applyTheme("dark");
  }
  if (themeBtn) {
    themeBtn.addEventListener("click", function () {
      var cur = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
      applyTheme(cur);
    });
  }
  if (menuBtn && sidebar) {
    menuBtn.addEventListener("click", function () { sidebar.classList.toggle("open"); });
  }

  document.addEventListener("click", function (ev) {
    var btn = ev.target && ev.target.closest ? ev.target.closest("[data-copy]") : null;
    if (btn) {
      var wrap = btn.closest(".code-wrap");
      var code = wrap ? wrap.querySelector("code") : null;
      if (code && navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(code.textContent || "").then(function () {
          btn.textContent = "已复制";
          setTimeout(function () { btn.textContent = "复制"; }, 1400);
        }).catch(function () {});
      }
      return;
    }
    if (searchBox && !ev.target.closest(".search-box")) {
      searchBox.classList.remove("open");
    }
  });

  function badgeClass(status) {
    if (status === "PASS") return "badge badge-pass";
    if (status === "WARN") return "badge badge-warn";
    return "badge badge-fail";
  }

  function renderSearch(query) {
    if (!searchBox) return;
    while (searchBox.firstChild) searchBox.removeChild(searchBox.firstChild);
    var q = query.trim().toLowerCase();
    if (!q) { searchBox.classList.remove("open"); return; }
    var index = Array.isArray(window.__DOCFORGE_SEARCH__) ? window.__DOCFORGE_SEARCH__ : [];
    var hits = [];
    for (var i = 0; i < index.length; i++) {
      var item = index[i];
      var hay = (item.doc + " " + item.section + " " + item.body).toLowerCase();
      if (hay.indexOf(q) !== -1) {
        hits.push(item);
        if (hits.length >= 20) break;
      }
    }
    if (hits.length === 0) {
      var empty = document.createElement("div");
      empty.className = "search-empty";
      empty.textContent = "未找到匹配内容：" + query;
      searchBox.appendChild(empty);
    } else {
      for (var j = 0; j < hits.length; j++) {
        var h = hits[j];
        var link = document.createElement("a");
        link.className = "search-item";
        link.href = basePrefix + h.url;

        var title = document.createElement("div");
        title.className = "search-item-title";
        var label = document.createElement("span");
        label.textContent = h.doc + " · " + h.section;
        var pill = document.createElement("span");
        pill.className = badgeClass(h.status);
        pill.textContent = h.status;
        title.appendChild(label);
        title.appendChild(pill);

        var snip = document.createElement("div");
        snip.className = "search-item-snip";
        snip.textContent = h.snippet;

        link.appendChild(title);
        link.appendChild(snip);
        searchBox.appendChild(link);
      }
    }
    searchBox.classList.add("open");
  }

  if (searchInput) {
    searchInput.addEventListener("input", function () { renderSearch(searchInput.value); });
    searchInput.addEventListener("focus", function () {
      if (searchInput.value.trim()) renderSearch(searchInput.value);
    });
    document.addEventListener("keydown", function (ev) {
      if ((ev.key === "/" && document.activeElement !== searchInput && document.activeElement.tagName !== "INPUT") ||
          ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k")) {
        ev.preventDefault();
        searchInput.focus();
      } else if (ev.key === "Escape" && searchBox) {
        searchBox.classList.remove("open");
      }
    });
  }
})();
"""

_LOGO_SVG = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>'
    '<polyline points="14 2 14 8 20 8"/>'
    '<path d="m9 15 2 2 4-4"/>'
    "</svg>"
)


def _badge_html(status: str, text: str | None = None) -> str:
    cls = "badge-pass" if status == "PASS" else ("badge-warn" if status == "WARN" else "badge-fail")
    label = html.escape(text or status, quote=True)
    return f'<span class="badge {cls}">{label}</span>'


def _shell_html(
    *,
    title: str,
    site_title: str,
    root_prefix: str,
    overall_status: str,
    overall_label: str,
    sidebar_html: str,
    main_html: str,
) -> str:
    safe_title = html.escape(title, quote=True)
    safe_site = html.escape(site_title, quote=True)
    safe_prefix = html.escape(root_prefix, quote=True)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{safe_title} · {safe_site}</title>
<link rel="stylesheet" href="{safe_prefix}assets/style.css">
</head>
<body data-root="{safe_prefix}">
<header class="topbar">
  <button type="button" id="menu-toggle" class="menu-btn" aria-label="切换目录">菜单</button>
  <a class="brand" href="{safe_prefix}index.html">{_LOGO_SVG}<span>{safe_site}</span></a>
  <div class="search-box">
    <input id="search-input" class="search-input" type="search" placeholder="搜索文档、页码或术语..." autocomplete="off">
    <span class="search-kbd">/</span>
    <div id="search-results" class="search-results" role="listbox"></div>
  </div>
  <div class="topbar-right">
    {_badge_html(overall_status, overall_label)}
    <button type="button" id="theme-toggle" class="theme-btn" aria-label="切换明暗主题" title="切换明暗主题">◐</button>
  </div>
</header>
<div class="layout">
  <aside id="sidebar" class="sidebar">{sidebar_html}</aside>
  <main class="main">
    {main_html}
    <footer class="footer">Built by doc-forge-verifier · Zero-CDN · Offline Searchable · MIT 2026 苏炜炜</footer>
  </main>
</div>
<script src="{safe_prefix}assets/search_index.js"></script>
<script src="{safe_prefix}assets/app.js"></script>
</body>
</html>
"""


def _build_sidebar_html(
    *,
    root_prefix: str,
    active_href: str,
    docs_nav: list[dict[str, Any]],
    page_toc: list[dict[str, Any]] | None = None,
) -> str:
    parts: list[str] = [
        '<div class="nav-section-title">导航</div>',
        f'<a class="nav-link{" active" if active_href == "index.html" else ""}" href="{root_prefix}index.html"><span>总览与目录</span></a>',
        f'<a class="nav-link{" active" if active_href == "quality-report.html" else ""}" href="{root_prefix}quality-report.html"><span>质量门禁报告</span></a>',
        '<div class="nav-section-title">精读文档</div>',
    ]
    for item in docs_nav:
        act = " active" if active_href == item["html_rel"] else ""
        parts.append(
            f'<a class="nav-link{act}" href="{root_prefix}{html.escape(item["html_rel"], quote=True)}">'
            f'<span>{html.escape(item["short_title"], quote=True)}</span>'
            f'{_badge_html(item["status"])}</a>'
        )
    if page_toc:
        parts.append('<div class="nav-section-title">本页目录</div><ul class="nav-toc">')
        for entry in page_toc:
            parts.append(
                f'<li><a href="#{html.escape(entry["id"], quote=True)}">'
                f'{html.escape(entry["title"], quote=True)}</a></li>'
            )
        parts.append("</ul>")
    return "\n".join(parts)


def build_static_site(
    manifest_path: str | Path,
    docs_dir: str | Path,
    out_site_dir: str | Path,
    *,
    quality_report: QualityReport | dict[str, Any] | str | Path | None = None,
    index_path: str | Path | None = None,
    assets_dir: str | Path | None = None,
    site_title: str = "DocForge 知识库",
) -> dict[str, Any]:
    """Build a zero-CDN, searchable static HTML site from verified companion Markdown files."""
    mpath = Path(manifest_path).resolve()
    docs_root = Path(docs_dir).resolve()
    site_root = Path(out_site_dir).resolve()
    idx_path = Path(index_path).resolve() if index_path else docs_root / "00_总索引.md"
    ast_dir = Path(assets_dir).resolve() if assets_dir else docs_root / "_assets"

    manifest = json.loads(mpath.read_text(encoding="utf-8", errors="strict"))
    report_dict: dict[str, Any]
    report_md_text: str

    if isinstance(quality_report, QualityReport):
        report_dict = quality_report.to_dict()
        tmp_md = site_root / ".tmp_report.md"
        site_root.mkdir(parents=True, exist_ok=True)
        write_markdown_report(quality_report, tmp_md)
        report_md_text = tmp_md.read_text(encoding="utf-8")
        tmp_md.unlink(missing_ok=True)
    elif isinstance(quality_report, dict):
        report_dict = quality_report
        report_md_text = f"# Quality Gate Report — {report_dict.get('summary', {}).get('status', 'UNKNOWN')}\n"
    elif isinstance(quality_report, (str, Path)) and Path(quality_report).is_file():
        report_dict = json.loads(Path(quality_report).read_text(encoding="utf-8"))
        md_sibling = Path(quality_report).with_suffix(".md")
        if md_sibling.is_file():
            report_md_text = md_sibling.read_text(encoding="utf-8")
        else:
            s = report_dict.get("summary", {})
            report_md_text = (
                f"# Quality Gate Report — {s.get('status', 'UNKNOWN')}\n\n"
                f"- 通过文档：`{s.get('passing_docs', 0)}/{s.get('total_docs', 0)}`\n"
                f"- 平均召回率：`{s.get('avg_recall', 0):.2%}`\n"
                f"- 错误 / 警告：`{s.get('errors', 0)} / {s.get('warnings', 0)}`\n"
            )
    else:
        from .quality_gate import verify_corpus

        auto_rep = verify_corpus(mpath, docs_root, index_path=idx_path, assets_dir=ast_dir)
        report_dict = auto_rep.to_dict()
        site_root.mkdir(parents=True, exist_ok=True)
        tmp_md = site_root / ".tmp_report.md"
        write_markdown_report(auto_rep, tmp_md)
        report_md_text = tmp_md.read_text(encoding="utf-8")
        tmp_md.unlink(missing_ok=True)

    # Prepare clean output directories
    (site_root / "assets").mkdir(parents=True, exist_ok=True)
    (site_root / "docs").mkdir(parents=True, exist_ok=True)
    (site_root / "assets" / "style.css").write_text(_STYLE_CSS, encoding="utf-8")
    (site_root / "assets" / "app.js").write_text(_APP_JS, encoding="utf-8")

    # Copy image assets cleanly into site/_assets/
    copied_assets = 0
    if ast_dir.is_dir():
        site_assets_dir = site_root / "_assets"
        for src_file in sorted(p for p in ast_dir.rglob("*") if p.is_file()):
            rel_asset = src_file.relative_to(ast_dir)
            dst_file = (site_assets_dir / rel_asset).resolve()
            if site_assets_dir.resolve() not in dst_file.parents:
                continue
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
            copied_assets += 1

    # Map docs from report_dict + manifest
    rep_by_id: dict[str, dict[str, Any]] = {
        str(d["doc_id"]): d for d in report_dict.get("documents", [])
    }
    docs_nav: list[dict[str, Any]] = []
    md_to_html_map: dict[str, str] = {}
    used_html_names: set[str] = set()

    for doc in manifest.get("documents", []):
        doc_id = str(doc["id"])
        rep_d = rep_by_id.get(doc_id)
        if rep_d is None:
            continue
        rel_md = str(rep_d["target_md"])
        md_file = docs_root / rel_md
        if not md_file.is_file():
            continue
        stem = _UNSAFE_SLUG_RE.sub("-", Path(rel_md).stem.lower()).strip("-") or doc_id
        html_name = f"{stem}.html"
        counter = 2
        while html_name in used_html_names:
            html_name = f"{stem}-{counter}.html"
            counter += 1
        used_html_names.add(html_name)
        html_rel = f"docs/{html_name}"
        md_to_html_map[rel_md] = html_rel

        title = doc.get("metadata", {}).get("Title") or Path(doc["rel_path"]).stem
        docs_nav.append(
            {
                "doc_id": doc_id,
                "title": str(title),
                "short_title": str(title)[:24],
                "rel_path": str(doc["rel_path"]),
                "rel_md": rel_md,
                "html_rel": html_rel,
                "pages": int(rep_d.get("expected_pages", doc["pages"])),
                "found_pages": int(rep_d.get("found_pages", 0)),
                "avg_recall": rep_d.get("avg_recall"),
                "fences_balanced": bool(rep_d.get("fences_balanced", True)),
                "error_count": int(rep_d.get("error_count", 0)),
                "warning_count": int(rep_d.get("warning_count", 0)),
                "status": str(rep_d.get("status", "PASS")),
            }
        )

    summary = report_dict.get("summary", {})
    overall_status = str(summary.get("status", "PASS"))
    avg_rec_val = float(summary.get("avg_recall", 1.0))
    overall_label = f"{overall_status} · {avg_rec_val:.1%} Recall"
    index_rel = idx_path.relative_to(docs_root).as_posix() if docs_root in idx_path.parents else idx_path.name

    search_entries: list[dict[str, str]] = []
    # Render individual companion HTML pages
    for idx, item in enumerate(docs_nav):
        md_text = (docs_root / item["rel_md"]).read_text(encoding="utf-8", errors="replace")
        body_html, page_toc = render_markdown_html(
            md_text,
            md_to_html_map=md_to_html_map,
            current_md_rel=item["rel_md"],
            current_html_rel=item["html_rel"],
            index_rel=index_rel,
            docs_root=docs_root,
            assets_dir=ast_dir,
            copied_assets_rel_root="_assets",
        )
        search_entries.extend(_build_search_entries(md_text, item["title"], item["html_rel"], item["status"]))

        rec_str = f"{item['avg_recall']:.1%}" if item["avg_recall"] is not None else "n/a"
        fence_str = "围栏平衡" if item["fences_balanced"] else "围栏异常"
        meta_strip = (
            '<div class="meta-strip">'
            f"{_badge_html(item['status'], '门禁 ' + item['status'])}"
            f"<span>页码：{item['found_pages']}/{item['pages']}</span>"
            f"<span>词元召回率：{rec_str}</span>"
            f"<span>{fence_str}</span>"
            f"<span>错误/警告：{item['error_count']}/{item['warning_count']}</span>"
            f"<span>源文件：{html.escape(item['rel_path'], quote=True)}</span>"
            "</div>"
        )
        prev_link = (
            f"<a href=\"../{html.escape(docs_nav[idx - 1]['html_rel'], quote=True)}\">← {html.escape(docs_nav[idx - 1]['title'], quote=True)}</a>"
            if idx > 0
            else '<a href="../index.html">← 返回总览</a>'
        )
        next_link = (
            f"<a class=\"next\" href=\"../{html.escape(docs_nav[idx + 1]['html_rel'], quote=True)}\">{html.escape(docs_nav[idx + 1]['title'], quote=True)} →</a>"
            if idx + 1 < len(docs_nav)
            else '<a class="next" href="../quality-report.html">质量门禁报告 →</a>'
        )
        sidebar = _build_sidebar_html(
            root_prefix="../",
            active_href=item["html_rel"],
            docs_nav=docs_nav,
            page_toc=page_toc,
        )
        full_html = _shell_html(
            title=item["title"],
            site_title=site_title,
            root_prefix="../",
            overall_status=overall_status,
            overall_label=overall_label,
            sidebar_html=sidebar,
            main_html=f'<article class="article-card">{meta_strip}{body_html}</article><nav class="pager">{prev_link}{next_link}</nav>',
        )
        (site_root / item["html_rel"]).write_text(full_html, encoding="utf-8")

    # Render quality-report.html
    rep_html, rep_toc = render_markdown_html(report_md_text)
    rep_sidebar = _build_sidebar_html(
        root_prefix="",
        active_href="quality-report.html",
        docs_nav=docs_nav,
        page_toc=rep_toc,
    )
    (site_root / "quality-report.html").write_text(
        _shell_html(
            title="质量门禁报告",
            site_title=site_title,
            root_prefix="",
            overall_status=overall_status,
            overall_label=overall_label,
            sidebar_html=rep_sidebar,
            main_html=f'<article class="article-card">{rep_html}</article>',
        ),
        encoding="utf-8",
    )

    # Render index.html landing dashboard
    cards_html: list[str] = []
    for item in docs_nav:
        rec = item["avg_recall"] if item["avg_recall"] is not None else 1.0
        rec_pct = max(0, min(100, round(rec * 100, 1)))
        cards_html.append(
            f'<a class="doc-card" href="{html.escape(item["html_rel"], quote=True)}">'
            f'<div class="doc-card-head"><span class="doc-card-title">{html.escape(item["title"], quote=True)}</span>'
            f'{_badge_html(item["status"])}</div>'
            f'<div class="doc-card-meta">页码 {item["found_pages"]}/{item["pages"]} · 召回 {rec_pct:.1f}% · '
            f'错误 {item["error_count"]} / 警告 {item["warning_count"]}</div>'
            f'<div class="recall-bar"><div class="recall-fill" style="width:{rec_pct}%"></div></div>'
            f'<div class="doc-card-meta">{html.escape(item["rel_path"], quote=True)}</div>'
            f"</a>"
        )

    hero_html = (
        f'<section class="hero">'
        f'<div style="margin-bottom:8px">{_badge_html(overall_status, f"Quality Gate: {overall_status}")}</div>'
        f"<h1>{html.escape(site_title, quote=True)}</h1>"
        f"<p>零外部 CDN · 离线全文检索 · 明暗主题 · 逐页防幻觉质量门禁认证静态知识站</p>"
        f"</section>"
        f'<section class="kpi-grid">'
        f'<div class="kpi-card"><div class="kpi-label">通过文档</div><div class="kpi-value">{summary.get("passing_docs", 0)}/{summary.get("total_docs", 0)}</div></div>'
        f'<div class="kpi-card"><div class="kpi-label">顺序页码覆盖</div><div class="kpi-value">{summary.get("pages_found", 0)}/{summary.get("pages_expected", 0)}</div></div>'
        f'<div class="kpi-card"><div class="kpi-label">平均词元召回率</div><div class="kpi-value">{avg_rec_val:.1%}</div></div>'
        f'<div class="kpi-card"><div class="kpi-label">高召回占比 (≥90%)</div><div class="kpi-value">{float(summary.get("high_recall_rate_90", 1.0)):.1%}</div></div>'
        f'<div class="kpi-card"><div class="kpi-label">硬错误</div><div class="kpi-value">{summary.get("errors", 0)}</div></div>'
        f'<div class="kpi-card"><div class="kpi-label">警告</div><div class="kpi-value">{summary.get("warnings", 0)}</div></div>'
        f"</section>"
        f'<h2 style="margin:6px 0 12px;font-size:18px">精读文档目录</h2>'
        f'<section class="doc-grid">{"".join(cards_html)}</section>'
    )
    idx_sidebar = _build_sidebar_html(root_prefix="", active_href="index.html", docs_nav=docs_nav)
    (site_root / "index.html").write_text(
        _shell_html(
            title="总览",
            site_title=site_title,
            root_prefix="",
            overall_status=overall_status,
            overall_label=overall_label,
            sidebar_html=idx_sidebar,
            main_html=hero_html,
        ),
        encoding="utf-8",
    )

    # Escape `</` so content inside JSON can never close an enclosing <script> tag.
    search_json = json.dumps(search_entries, ensure_ascii=False).replace("</", "<\\/")
    (site_root / "assets" / "search_index.js").write_text(
        f"window.__DOCFORGE_SEARCH__ = {search_json};\n",
        encoding="utf-8",
    )
    (site_root / "search_index.json").write_text(
        json.dumps(search_entries, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return {
        "site_dir": str(site_root),
        "pages_generated": len(docs_nav) + 2,  # index + quality-report + docs
        "docs_rendered": len(docs_nav),
        "search_entries": len(search_entries),
        "assets_copied": copied_assets,
        "overall_status": overall_status,
    }
