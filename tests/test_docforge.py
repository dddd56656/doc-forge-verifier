"""Comprehensive unittest + pytest-compatible test suite for doc-forge-verifier."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from docforge.cli import run_demo
from docforge.companion_builder import clean_boilerplate, diff_documents, scaffold_companions
from docforge.extractor import (
    HAS_PYPDF,
    build_synthetic_pdf,
    extract_corpus,
    parse_raw_pages,
    split_text_pages,
    write_sample_png,
)
from docforge.quality_gate import (
    compute_page_recall,
    extract_content_tokens,
    resolve_target_path,
    scan_lines_with_fence_state,
    verify_corpus,
    write_json_report,
    write_markdown_report,
)
from docforge.site_builder import build_static_site, render_markdown_html


class ExtractorTests(unittest.TestCase):
    def test_synthetic_pdf_extract_and_low_text_detection(self) -> None:
        if not HAS_PYPDF:
            self.skipTest("pypdf not installed")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            out = root / "out"
            build_synthetic_pdf(src / "guide.pdf")

            manifest = extract_corpus(src, out, low_text_threshold=30)
            self.assertEqual(manifest["summary"]["total_docs"], 1)
            self.assertEqual(manifest["summary"]["total_pages"], 4)
            self.assertEqual(manifest["summary"]["total_errors"], 0)
            self.assertEqual(manifest["summary"]["cache_hits"], 0)

            doc = manifest["documents"][0]
            self.assertEqual(doc["low_text_pages"], [3])
            self.assertEqual(doc["low_text_with_images"], [3])
            self.assertTrue(doc["has_images_hint"])
            self.assertEqual(doc["image_pages_count"], 1)

            raw_pages = parse_raw_pages(out / doc["extracted_file"])
            self.assertEqual(sorted(raw_pages.keys()), [1, 2, 3, 4])
            self.assertIn("Pipeline Architecture Overview", raw_pages[1])
            self.assertEqual(raw_pages[3], "")

            # Second run should hit SHA-256 hash cache.
            cached = extract_corpus(src, out, low_text_threshold=30)
            self.assertEqual(cached["summary"]["cache_hits"], 1)
            self.assertTrue(cached["documents"][0]["cache_hit"])

            # Deleting raw output forces re-extraction even when cache JSON exists.
            (out / doc["extracted_file"]).unlink()
            rebuilt = extract_corpus(src, out, low_text_threshold=30)
            self.assertEqual(rebuilt["summary"]["cache_hits"], 0)
            self.assertTrue((out / doc["extracted_file"]).is_file())

    def test_markdown_and_txt_splitters_are_fence_aware(self) -> None:
        md = (
            "# Title\n\n"
            "## Section One\n"
            "Alpha content\n"
            "```bash\n"
            "## Not a heading inside fence\n"
            "echo hello\n"
            "```\n\n"
            "## Section Two\n"
            "Beta content\n"
        )
        pages = split_text_pages(md, mode="auto")
        self.assertEqual(len(pages), 2)
        self.assertIn("Section One", pages[0])
        self.assertIn("## Not a heading inside fence", pages[0])
        self.assertIn("Section Two", pages[1])

        ff_pages = split_text_pages("Page A\fPage B\fPage C", mode="auto")
        self.assertEqual(len(ff_pages), 3)

        mk_pages = split_text_pages("=== PAGE 1 ===\nOne\n=== PAGE 2 ===\nTwo\n", mode="auto")
        self.assertEqual(mk_pages, ["One", "Two"])

    def test_markdown_corpus_extraction_without_pypdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            src.mkdir()
            (src / "notes.md").write_text(
                "## First Topic\nDetailed technical content about pipelines.\n\n## Second Topic\nHi\n",
                encoding="utf-8",
            )
            with patch("docforge.extractor.HAS_PYPDF", False):
                manifest = extract_corpus(src, root / "out", low_text_threshold=30)
            self.assertEqual(manifest["summary"]["total_docs"], 1)
            self.assertEqual(manifest["summary"]["total_pages"], 2)
            # Page 2 is "## Second Topic\nHi" (18 chars < 30 threshold)
            self.assertEqual(manifest["documents"][0]["low_text_pages"], [2])


class CompanionAndCleanerTests(unittest.TestCase):
    def test_boilerplate_cleaner_and_diff_engine(self) -> None:
        pages = [
            "Acme Spec v1\nBody line alpha unique one.\nAnother alpha detail.\nPage 1 of 3",
            "Acme Spec v1\nBody line beta unique two.\nAnother beta detail.\nPage 2 of 3",
            "Acme Spec v1\nBody line gamma unique three.\nAnother gamma detail.\nPage 3 of 3",
        ]
        cleaned = clean_boilerplate(pages)
        self.assertEqual(cleaned.boilerplate_removed_count, 6)
        self.assertGreaterEqual(len(cleaned.boilerplate_entries), 2)
        for p in cleaned.cleaned_pages:
            self.assertNotIn("Acme Spec v1", p)
            self.assertNotIn("Page ", p)
        self.assertIn("Body line alpha", cleaned.cleaned_pages[0])

        diff = diff_documents("line1\nold\nline3", "line1\nnew\nadded\nline3", label_v1="v1", label_v2="v2")
        self.assertEqual(diff.added_lines, 2)
        self.assertEqual(diff.removed_lines, 1)
        self.assertGreater(diff.similarity, 0.0)
        self.assertIn("@@", diff.unified_diff)

    def test_scaffold_with_custom_annotator_and_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            src.mkdir()
            (src / "sample.md").write_text(
                "## 一、架构总览\n核心模块包括提取器、脚手架与验证器，确保零幻觉交付。\n\n"
                "## 二、质量门禁\n严格核验页码覆盖、代码块围栏、链接解析与词元召回率。\n",
                encoding="utf-8",
            )
            extract_corpus(src, root / "ext")
            calls: list[int] = []

            def hook(page_num: int, _text: str, _meta: dict) -> str:
                calls.append(page_num)
                return f"自定义精讲内容（第 {page_num} 页）"

            res = scaffold_companions(root / "ext" / "manifest.json", root / "docs", annotator=hook)
            self.assertEqual(calls, [1, 2])
            self.assertEqual(res["generated_count"], 1)
            md_path = root / "docs" / res["documents"][0]["target_md"]
            text = md_path.read_text(encoding="utf-8")
            self.assertIn("## 第 1 页", text)
            self.assertIn("## 第 2 页", text)
            self.assertIn("> 原文：", text)
            self.assertIn("- **精讲**：自定义精讲内容（第 1 页）", text)
            self.assertIn("## 本篇速查表", text)
            self.assertIn("[返回总索引](../00_总索引.md)", text)

            rep = verify_corpus(root / "ext" / "manifest.json", root / "docs")
            self.assertTrue(rep.passed)
            self.assertEqual(rep.error_count, 0)

            # Placeholder mode emits TODO markers caught by quality gate
            scaffold_companions(root / "ext" / "manifest.json", root / "docs_todo", include_todo_placeholders=True)
            todo_rep = verify_corpus(root / "ext" / "manifest.json", root / "docs_todo")
            self.assertFalse(todo_rep.passed)
            self.assertIn("PLACEHOLDER_TOKEN", {i.code for i in todo_rep.all_issues()})


class QualityGateTests(unittest.TestCase):
    def test_fence_scanner_handles_indented_and_blockquote_nested_fences(self) -> None:
        balanced = [
            "Intro",
            "  - item",
            "    ```python",
            "    x = 1",
            "    ```",
            "> Quoted example:",
            "> ```bash",
            "> echo ok",
            "> ```",
            ">> ~~~yaml",
            ">> key: val",
            ">> ~~~",
            "````markdown",
            "> ```python",
            "> literal inside outer fence",
            "````",
            "Inline ```not_a_fence`backtick``` text",
        ]
        annotated, unclosed, count = scan_lines_with_fence_state(balanced)
        self.assertEqual(unclosed, [])
        self.assertEqual(count, 8)
        self.assertTrue(annotated[3][2])  # inside indented fence
        self.assertTrue(annotated[7][2])  # inside quoted fence
        self.assertTrue(annotated[13][2])  # literal line inside outer 4-backtick fence

        # Exiting blockquote while nested fence is still open MUST fail
        unclosed_bq = [
            "> ```python",
            "> x = 1",
            "Back to top level without closing quoted fence",
        ]
        _ann, bad, _cnt = scan_lines_with_fence_state(unclosed_bq)
        self.assertEqual(len(bad), 1)
        self.assertEqual(bad[0][0], 1)

        # Mismatched closing fence char/length stays unclosed
        _ann2, bad2, _cnt2 = scan_lines_with_fence_state(["````py", "code", "```"])
        self.assertEqual(len(bad2), 1)

    def test_token_recall_math_cjk_and_ascii(self) -> None:
        raw = "ROS2 通信机制支持 Topic 发布订阅模式与 QoS 配置"
        tokens = extract_content_tokens(raw)
        self.assertIn("ros2", tokens)
        self.assertIn("topic", tokens)
        self.assertIn("qos", tokens)
        self.assertIn("通信", tokens)
        self.assertIn("机制", tokens)

        full_recall, hits, total = compute_page_recall(raw, "原文：" + raw)
        self.assertEqual(hits, total)
        self.assertAlmostEqual(full_recall, 1.0)

        partial_recall, p_hits, p_total = compute_page_recall(raw, "仅提及 Topic 话题")
        self.assertEqual(p_total, total)
        self.assertLess(p_hits, total)
        self.assertLess(partial_recall, 0.4)

    def test_file_uri_resolution_windows_and_relative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            md = root / "docs" / "a.md"
            md.parent.mkdir(parents=True)
            sibling = root / "docs" / "b.md"
            sibling.write_text("ok", encoding="utf-8")

            is_ext, resolved, kind = resolve_target_path(md, "b.md#sec")
            self.assertFalse(is_ext)
            self.assertEqual(kind, "relative")
            self.assertEqual(resolved, sibling.resolve())

            uri = sibling.resolve().as_uri()
            is_ext2, resolved2, kind2 = resolve_target_path(md, uri)
            self.assertFalse(is_ext2)
            self.assertEqual(kind2, "file_uri")
            self.assertEqual(resolved2.resolve(), sibling.resolve())

    def test_catches_all_core_defects_and_ignores_inline_code_todo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            src.mkdir()
            (src / "spec.md").write_text(
                "## Alpha\nDocForge verifies sequential page coverage, token recall, and strict UTF-8 encoding.\n\n"
                "## Beta\nEvery markdown companion must close nested blockquote fences and resolve relative links.\n\n"
                "## Gamma\nStatic site outputs exclude external CDN links and escape untrusted HTML safely.\n",
                encoding="utf-8",
            )
            extract_corpus(src, root / "ext")
            res = scaffold_companions(root / "ext" / "manifest.json", root / "docs")
            md_path = root / "docs" / res["documents"][0]["target_md"]
            assets_dir = root / "docs" / "_assets"
            write_sample_png(assets_dir / "orphan.png")
            (assets_dir / "corrupt.png").write_bytes(b"not a png image")

            # Add inline-code `TODO` (should NOT trigger) vs bare TODO/FIXME (MUST trigger),
            # missing page 3, broken relative link, broken file:// link, broken image,
            # unclosed fence, replacement char U+FFFD, NUL byte, and low recall on page 2.
            broken = md_path.read_text(encoding="utf-8")
            broken = re.sub(
                r"## 第 2 页.*?(?=## 第 3 页)",
                (
                    "## 第 2 页\n\n"
                    "> 原文：truncated\n\n"
                    "- **精讲**：FIXME 缺失正文，包含 `TODO` 行内代码示例与 \ufffd 字符。\n"
                    "断链A：[缺失](nope.md) 断链B：[坏URI](file:///Z:/definitely_missing_docforge_file.md) ![缺图](../_assets/missing.png)\n"
                    "> ```python\n> unclosed quoted fence\n\n"
                ),
                broken,
                count=1,
                flags=re.DOTALL,
            )
            broken = re.sub(r"\n## 第 3 页.*?(?=\n---\n\n## 本篇速查表)", "\n", broken, count=1, flags=re.DOTALL)
            broken += "\x00"
            md_path.write_text(broken, encoding="utf-8")

            report = verify_corpus(root / "ext" / "manifest.json", root / "docs", assets_dir=assets_dir)
            codes = {i.code for i in report.all_issues()}
            self.assertFalse(report.passed)
            for expected_code in (
                "MISSING_PAGES",
                "UNCLOSED_FENCE",
                "BROKEN_LINK",
                "BROKEN_IMAGE",
                "CORRUPT_IMAGE",
                "ORPHAN_ASSET",
                "REPLACEMENT_CHAR",
                "NUL_CHAR",
                "PLACEHOLDER_TOKEN",
                "CRITICAL_LOW_RECALL",
            ):
                self.assertIn(expected_code, codes, f"Expected defect {expected_code} not found in {codes}")

            # Verify JSON and PR-ready Markdown reports serialize cleanly.
            jpath = write_json_report(report, root / "out.json")
            mpath = write_markdown_report(report, root / "out.md")
            parsed = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertEqual(parsed["summary"]["status"], "FAIL")
            md_report_text = mpath.read_text(encoding="utf-8")
            self.assertIn("# Quality Gate Report — FAIL", md_report_text)
            self.assertIn("UNCLOSED_FENCE", md_report_text)

            # Inline-code `TODO` alone on a clean doc must NOT trigger PLACEHOLDER_TOKEN.
            clean_res = scaffold_companions(root / "ext" / "manifest.json", root / "docs_clean")
            clean_md = root / "docs_clean" / clean_res["documents"][0]["target_md"]
            clean_md.write_text(
                clean_md.read_text(encoding="utf-8") + "\n说明：门禁会忽略行内代码 `TODO` 与 `FIXME`。\n",
                encoding="utf-8",
            )
            clean_rep = verify_corpus(root / "ext" / "manifest.json", root / "docs_clean")
            self.assertTrue(clean_rep.passed, f"Unexpected issues: {clean_rep.all_issues()}")

    def test_invalid_utf8_file_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            src.mkdir()
            (src / "a.txt").write_text("Hello world valid UTF-8 source text for verification.", encoding="utf-8")
            extract_corpus(src, root / "ext")
            res = scaffold_companions(root / "ext" / "manifest.json", root / "docs")
            md_path = root / "docs" / res["documents"][0]["target_md"]
            md_path.write_bytes(b"\xff\xfe\x00invalid utf8")

            rep = verify_corpus(root / "ext" / "manifest.json", root / "docs")
            self.assertFalse(rep.passed)
            self.assertIn("INVALID_UTF8", {i.code for i in rep.all_issues()})


class StaticSiteAndDemoTests(unittest.TestCase):
    def test_xss_safety_and_zero_cdn_in_rendered_site(self) -> None:
        payload = (
            "# XSS Test\n\n"
            "<script>alert(1)</script>\n\n"
            "<img src=x onerror=alert(2)>\n\n"
            "[badjs](javascript:alert(3))\n\n"
            "![badimg](data:text/html,<script>alert(4)</script>)\n\n"
            "Closing test: </script><script>alert(5)</script>\n"
        )
        rendered, _toc = render_markdown_html(payload)
        self.assertNotIn("<script>", rendered)
        self.assertNotIn("<img src=x", rendered)
        self.assertNotIn("javascript:", rendered.lower())
        self.assertNotIn("data:text/html", rendered.lower())
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", rendered)
        self.assertIn("#blocked-unsafe-url", rendered)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            src.mkdir()
            (src / "xss.md").write_text("## Section\n" + payload, encoding="utf-8")
            extract_corpus(src, root / "ext")
            scaffold_companions(root / "ext" / "manifest.json", root / "docs")
            report = verify_corpus(root / "ext" / "manifest.json", root / "docs")
            build_static_site(
                root / "ext" / "manifest.json",
                root / "docs",
                root / "site",
                quality_report=report,
            )

            # Check search_index.js escapes `</` so </script> cannot break out.
            search_js = (root / "site" / "assets" / "search_index.js").read_text(encoding="utf-8")
            self.assertNotIn("</script>", search_js.lower())
            self.assertIn(r"<\/script>", search_js.lower())

            # Zero-CDN invariant across all HTML/CSS/JS assets.
            for asset in (root / "site").rglob("*"):
                if asset.suffix in {".html", ".css", ".js"}:
                    text = asset.read_text(encoding="utf-8")
                    self.assertIsNone(re.search(r'<script[^>]+src=["\']https?://', text, re.I), asset.name)
                    self.assertIsNone(re.search(r'<link[^>]+href=["\']https?://', text, re.I), asset.name)
                    self.assertIsNone(re.search(r'@import\s+["\']?https?://', text, re.I), asset.name)
                    self.assertIsNone(re.search(r'url\(\s*["\']?https?://', text, re.I), asset.name)
                    self.assertIsNone(re.search(r'<img[^>]+src=["\']https?://', text, re.I), asset.name)

            style_css = (root / "site" / "assets" / "style.css").read_text(encoding="utf-8")
            self.assertIn("@media print", style_css)
            self.assertIn('[data-theme="dark"]', style_css)

    def test_full_end_to_end_demo(self) -> None:
        if not HAS_PYPDF:
            self.skipTest("pypdf not installed")
        with tempfile.TemporaryDirectory() as tmp:
            summary = run_demo(Path(tmp) / "demo")
            self.assertEqual(summary["extract"]["total_docs"], 2)
            self.assertEqual(summary["extract"]["total_pages"], 7)  # 4 PDF + 3 MD
            self.assertEqual(summary["extract"]["total_low_text_pages"], 1)
            self.assertEqual(summary["extract"]["total_low_text_with_images"], 1)
            self.assertEqual(summary["cache_second_run_hits"], 2)
            self.assertGreater(summary["boilerplate_removed_lines"], 0)

            brk = summary["broken_stage"]
            self.assertEqual(brk["status"], "FAIL")
            for code in ("MISSING_PAGES", "UNCLOSED_FENCE", "BROKEN_LINK", "CRITICAL_LOW_RECALL", "PLACEHOLDER_TOKEN"):
                self.assertIn(code, brk["caught_codes"])

            ok = summary["verified_stage"]
            self.assertEqual(ok["status"], "PASS")
            self.assertEqual(ok["errors"], 0)
            self.assertEqual(ok["warnings"], 0)
            self.assertEqual(ok["pages_found"], ok["pages_expected"])
            self.assertGreaterEqual(ok["avg_recall"], 0.99)

            site_dir = Path(summary["site"]["site_dir"])
            self.assertTrue((site_dir / "index.html").is_file())
            self.assertTrue((site_dir / "quality-report.html").is_file())
            self.assertTrue((site_dir / "assets" / "search_index.js").is_file())
            self.assertTrue((site_dir / "_assets" / "architecture_diagram.png").is_file())


if __name__ == "__main__":
    unittest.main()
