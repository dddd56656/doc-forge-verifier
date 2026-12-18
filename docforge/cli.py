"""Command-line interface for doc-forge-verifier."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .companion_builder import clean_boilerplate, diff_documents, scaffold_companions
from .extractor import (
    HAS_PYPDF,
    LOW_TEXT_THRESHOLD,
    build_synthetic_pdf,
    extract_corpus,
    parse_raw_pages,
    write_sample_png,
)
from .quality_gate import verify_corpus, write_json_report, write_markdown_report
from .site_builder import build_static_site


def _configure_stdio() -> None:
    """Avoid UnicodeEncodeError on Windows consoles using legacy encodings."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _cmd_extract(args: argparse.Namespace) -> int:
    manifest = extract_corpus(
        args.source,
        args.out,
        low_text_threshold=args.low_text_threshold,
        split_mode=args.split_mode,
        use_cache=not args.no_cache,
    )
    s = manifest["summary"]
    print(
        f"[extract] docs={s['total_docs']} pages={s['total_pages']} chars={s['total_chars']} "
        f"low_text={s['total_low_text_pages']} (with_img={s['total_low_text_with_images']}) "
        f"cache_hits={s['cache_hits']} errors={s['total_errors']}"
    )
    print(f"[extract] manifest -> {Path(args.out).resolve() / 'manifest.json'}")
    return 0 if s["total_errors"] == 0 else 1


def _cmd_scaffold(args: argparse.Namespace) -> int:
    res = scaffold_companions(
        args.manifest,
        args.out,
        include_todo_placeholders=args.placeholders,
        clean_headers_footers=args.clean,
        index_filename=args.index_name,
        subdir_name=args.subdir,
    )
    print(f"[scaffold] generated={res['generated_count']} index={res['index_path']}")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    report = verify_corpus(
        args.manifest,
        args.docs,
        index_path=args.index or None,
        assets_dir=args.assets or None,
        recall_threshold=args.recall_threshold,
        recall_error_threshold=args.recall_error_threshold,
        placeholder_severity="WARN" if args.warn_placeholders else "ERROR",
        orphan_asset_severity="WARN" if args.warn_orphans else "ERROR",
        seed=args.seed,
    )
    s = report.summary
    print(
        f"[verify] status={s['status']} docs={s['passing_docs']}/{s['total_docs']} "
        f"pages={s['pages_found']}/{s['pages_expected']} avg_recall={s['avg_recall']:.2%} "
        f"high90={s['high_recall_rate_90']:.2%} errors={s['errors']} warnings={s['warnings']}"
    )
    for iss in report.all_issues()[:20]:
        loc = f":{iss.line}" if iss.line else ""
        print(f"  [{iss.severity}] {iss.file}{loc} | {iss.code} | {iss.message}")
    if args.json_out:
        out_j = write_json_report(report, args.json_out)
        print(f"[verify] json -> {out_j}")
    if args.md_out:
        out_m = write_markdown_report(report, args.md_out)
        print(f"[verify] markdown -> {out_m}")
    return 0 if report.passed else 1


def _cmd_build_site(args: argparse.Namespace) -> int:
    info = build_static_site(
        args.manifest,
        args.docs,
        args.out,
        quality_report=args.report or None,
        index_path=args.index or None,
        assets_dir=args.assets or None,
        site_title=args.title,
    )
    print(
        f"[build-site] status={info['overall_status']} docs={info['docs_rendered']} "
        f"html_pages={info['pages_generated']} search_entries={info['search_entries']} "
        f"assets={info['assets_copied']} out={info['site_dir']}"
    )
    return 0


def _write_demo_markdown_handbook(path: Path) -> Path:
    content = """\
# DocForge 工程规范手册

## 1. 逐页精读与防幻觉契约

每一份伴读文档必须满足严格顺序页码覆盖（`1..N`），禁止跳页、重页与乱序。
所有代码块围栏均需严格配对，包括列表缩进围栏与引用块嵌套围栏。

```python
from docforge import verify_corpus

report = verify_corpus("extracted/manifest.json", "docs")
assert report.passed, f"Quality gate failed: {report.error_count} errors"
```

## 2. 词元召回率审计机制

质量门禁同时提取英文/数字标识符（长度 >= 2）与中文字符二元组（CJK Bigrams），
逐页核对提取原文是否被完整保留在对应章节中，防止静默删节或摘要幻觉。

- 召回率 >= 90%：高保真通过，纳入核心指标统计
- 召回率 55% ~ 90%：建议复核是否过度压缩或存在页眉页脚清洗差异
- 召回率 < 40%：触发 `CRITICAL_LOW_RECALL` 硬错误阻断发布

## 3. 零外部依赖静态站点交付

生成的静态知识库不包含任何外部 CDN 脚本或字体链接，支持通过 `file://` 直接打开检索，
并提供明暗主题切换、质量门禁徽章与打印友好样式表。
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _inject_broken_draft(text: str) -> str:
    """Mutate a valid companion doc to introduce 5 canonical anti-hallucination defects."""
    mutated = text

    # 1. Strip page 2 body to trigger CRITICAL_LOW_RECALL + insert TODO placeholder.
    mutated = __import__("re").sub(
        r"(## 第 2 页\n\n)(.*?)(?=\n## 第 3 页)",
        r"\1> 原文：摘要已省略。\n\n- **精讲**：TODO: 请补全本页缺失的精讲内容。\n",
        mutated,
        count=1,
        flags=__import__("re").DOTALL,
    )

    # 2. Insert an unclosed blockquote-nested code fence + broken relative link on page 1.
    mutated = mutated.replace(
        "## 第 2 页",
        (
            "扩展阅读：[缺失附录](missing_appendix.md)\n\n"
            "> ```python\n"
            "> # intentionally unclosed quoted code fence\n"
            "> print('broken draft')\n\n"
            "## 第 2 页"
        ),
        1,
    )

    # 3. Drop page 4 section completely to trigger MISSING_PAGES.
    mutated = __import__("re").sub(
        r"\n## 第 4 页\n.*?(?=\n---\n\n## 本篇速查表)",
        "\n",
        mutated,
        count=1,
        flags=__import__("re").DOTALL,
    )
    return mutated


def run_demo(out_dir: str | Path = "demo_output") -> dict[str, Any]:
    """Run the end-to-end demo: synthetic PDF -> broken draft caught -> fixed PASS -> static site."""
    base = Path(out_dir).resolve()
    samples_dir = base / "samples"
    extracted_dir = base / "extracted"
    docs_dir = base / "docs"
    assets_dir = docs_dir / "_assets"
    reports_dir = base / "reports"
    site_dir = base / "site"

    # 1. Build synthetic fixtures (zero copyright)
    pdf_path = build_synthetic_pdf(samples_dir / "synthetic_guide.pdf")
    _write_demo_markdown_handbook(samples_dir / "markdown_handbook.md")
    diagram_path = write_sample_png(assets_dir / "architecture_diagram.png")

    # 2. Extract (first run + second run to demonstrate SHA-256 hash cache hits)
    manifest_first = extract_corpus(samples_dir, extracted_dir, low_text_threshold=LOW_TEXT_THRESHOLD)
    manifest_cached = extract_corpus(samples_dir, extracted_dir, low_text_threshold=LOW_TEXT_THRESHOLD)
    manifest_path = extracted_dir / "manifest.json"

    pdf_doc = next(d for d in manifest_first["documents"] if d["source_type"] == "pdf")
    pdf_doc_id = str(pdf_doc["id"])
    raw_pdf_pages = parse_raw_pages(extracted_dir / str(pdf_doc["extracted_file"]))
    page_list = [raw_pdf_pages.get(i, "") for i in range(1, int(pdf_doc["pages"]) + 1)]
    clean_stats = clean_boilerplate(page_list)
    diff_stats = diff_documents(
        "\n\n".join(page_list),
        "\n\n".join(clean_stats.cleaned_pages),
        label_v1="raw_pdf",
        label_v2="cleaned_pdf",
    )

    # 3. Scaffold verified companions (link architecture diagram onto PDF low-text image page 3)
    asset_map: dict[tuple[str, int], list[str]] = {}
    if pdf_doc["low_text_with_images"]:
        for pnum in pdf_doc["low_text_with_images"]:
            asset_map[(pdf_doc_id, int(pnum))] = ["../_assets/architecture_diagram.png"]
    else:
        asset_map[(pdf_doc_id, 3)] = ["../_assets/architecture_diagram.png"]

    scaffold_res = scaffold_companions(manifest_path, docs_dir, asset_map=asset_map)
    pdf_target_md = next(d["target_md"] for d in scaffold_res["documents"] if d["id"] == pdf_doc_id)
    pdf_md_path = docs_dir / pdf_target_md
    clean_backup = pdf_md_path.read_text(encoding="utf-8")

    # 4. Stage A: Inject intentionally broken draft -> prove quality_gate blocks it!
    pdf_md_path.write_text(_inject_broken_draft(clean_backup), encoding="utf-8")
    broken_report = verify_corpus(manifest_path, docs_dir, assets_dir=assets_dir)
    broken_json = write_json_report(broken_report, reports_dir / "broken_gate_report.json")
    broken_md = write_markdown_report(broken_report, reports_dir / "broken_gate_report.md")
    caught_codes = sorted({i.code for i in broken_report.all_issues()})

    # 5. Stage B: Restore clean companion -> prove quality_gate passes 100%!
    pdf_md_path.write_text(clean_backup, encoding="utf-8")
    pass_report = verify_corpus(manifest_path, docs_dir, assets_dir=assets_dir)
    pass_json = write_json_report(pass_report, reports_dir / "quality_gate_report.json")
    pass_md = write_markdown_report(pass_report, reports_dir / "quality_gate_report.md")

    # 6. Stage C: Build zero-CDN searchable static HTML site
    site_info = build_static_site(
        manifest_path,
        docs_dir,
        site_dir,
        quality_report=pass_report,
        assets_dir=assets_dir,
        site_title="DocForge Demo 知识库",
    )

    summary = {
        "out_dir": str(base),
        "has_pypdf": HAS_PYPDF,
        "fixtures": {
            "synthetic_pdf": str(pdf_path),
            "diagram_png": str(diagram_path),
        },
        "extract": manifest_first["summary"],
        "cache_second_run_hits": manifest_cached["summary"]["cache_hits"],
        "boilerplate_removed_lines": clean_stats.boilerplate_removed_count,
        "boilerplate_diff_similarity": diff_stats.similarity,
        "broken_stage": {
            "status": broken_report.summary["status"],
            "errors": broken_report.summary["errors"],
            "warnings": broken_report.summary["warnings"],
            "caught_codes": caught_codes,
            "json_report": str(broken_json),
            "md_report": str(broken_md),
        },
        "verified_stage": {
            "status": pass_report.summary["status"],
            "passing_docs": pass_report.summary["passing_docs"],
            "total_docs": pass_report.summary["total_docs"],
            "pages_found": pass_report.summary["pages_found"],
            "pages_expected": pass_report.summary["pages_expected"],
            "avg_recall": pass_report.summary["avg_recall"],
            "high_recall_rate_90": pass_report.summary["high_recall_rate_90"],
            "errors": pass_report.summary["errors"],
            "warnings": pass_report.summary["warnings"],
            "json_report": str(pass_json),
            "md_report": str(pass_md),
        },
        "site": site_info,
    }
    (base / "demo_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def _cmd_demo(args: argparse.Namespace) -> int:
    if not HAS_PYPDF:
        sys.stderr.write(
            'ERROR: demo requires pypdf for PDF extraction. Install: pip install "doc-forge-verifier[pdf]"\n'
        )
        return 2
    summary = run_demo(args.out)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        ext = summary["extract"]
        brk = summary["broken_stage"]
        ok = summary["verified_stage"]
        site = summary["site"]
        print("=" * 72)
        print("DOC-FORGE-VERIFIER END-TO-END DEMO")
        print("=" * 72)
        print(
            f"[1/4] Extract : {ext['total_docs']} docs, {ext['total_pages']} pages, "
            f"{ext['total_chars']} chars, low_text={ext['total_low_text_pages']} "
            f"(with_img={ext['total_low_text_with_images']}), "
            f"cache_hits_on_rerun={summary['cache_second_run_hits']}"
        )
        print(
            f"      Cleaner : removed {summary['boilerplate_removed_lines']} running header/footer lines "
            f"(diff similarity={summary['boilerplate_diff_similarity']:.3f})"
        )
        print(
            f"[2/4] Broken  : status={brk['status']} errors={brk['errors']} warnings={brk['warnings']} "
            f"caught={brk['caught_codes']}"
        )
        print(
            f"[3/4] Fixed   : status={ok['status']} docs={ok['passing_docs']}/{ok['total_docs']} "
            f"pages={ok['pages_found']}/{ok['pages_expected']} "
            f"avg_recall={ok['avg_recall']:.2%} high90={ok['high_recall_rate_90']:.2%} "
            f"errors={ok['errors']} warnings={ok['warnings']}"
        )
        print(
            f"[4/4] Site    : {site['pages_generated']} HTML pages, {site['search_entries']} search entries, "
            f"{site['assets_copied']} assets -> {site['site_dir']}"
        )
        print(f"Summary JSON  : {Path(summary['out_dir']) / 'demo_summary.json'}")
    return 0 if summary["verified_stage"]["status"] == "PASS" and summary["broken_stage"]["status"] == "FAIL" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="docforge",
        description="Zero-hallucination study-companion pipeline, quality gate & static site builder.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ext = sub.add_parser("extract", help="Extract PDF/Markdown/TXT sources into === PAGE N === corpus + manifest.json")
    p_ext.add_argument("--source", required=True, help="Input file or directory")
    p_ext.add_argument("--out", default="extracted", help="Output directory")
    p_ext.add_argument("--low-text-threshold", type=int, default=LOW_TEXT_THRESHOLD)
    p_ext.add_argument("--split-mode", choices=("auto", "markers", "formfeed", "headings", "single"), default="auto")
    p_ext.add_argument("--no-cache", action="store_true", help="Disable SHA-256 extraction cache")
    p_ext.set_defaults(func=_cmd_extract)

    p_scaf = sub.add_parser("scaffold", help="Scaffold side-by-side companion Markdown files and master index")
    p_scaf.add_argument("--manifest", required=True, help="Path to manifest.json")
    p_scaf.add_argument("--out", default="docs", help="Output docs directory")
    p_scaf.add_argument("--placeholders", action="store_true", help="Emit TODO placeholders instead of summary notes")
    p_scaf.add_argument("--clean", action="store_true", help="Strip repeating running headers/footers before scaffolding")
    p_scaf.add_argument("--index-name", default="00_总索引.md")
    p_scaf.add_argument("--subdir", default="companions")
    p_scaf.set_defaults(func=_cmd_scaffold)

    p_ver = sub.add_parser("verify", help="Run anti-hallucination quality gate verification")
    p_ver.add_argument("--manifest", required=True, help="Path to manifest.json")
    p_ver.add_argument("--docs", required=True, help="Docs directory containing master index and companions")
    p_ver.add_argument("--index", default="", help="Optional explicit path to master index Markdown")
    p_ver.add_argument("--assets", default="", help="Optional explicit path to assets directory")
    p_ver.add_argument("--recall-threshold", type=float, default=0.55)
    p_ver.add_argument("--recall-error-threshold", type=float, default=0.40)
    p_ver.add_argument("--warn-placeholders", action="store_true", help="Treat TODO/FIXME tokens as WARN instead of ERROR")
    p_ver.add_argument("--warn-orphans", action="store_true", help="Treat orphan image assets as WARN instead of ERROR")
    p_ver.add_argument("--seed", type=int, default=42)
    p_ver.add_argument("--json-out", default="", help="Write JSON quality report")
    p_ver.add_argument("--md-out", default="", help="Write PR-ready Markdown quality report")
    p_ver.set_defaults(func=_cmd_verify)

    p_site = sub.add_parser("build-site", help="Build zero-CDN searchable static HTML knowledge site")
    p_site.add_argument("--manifest", required=True, help="Path to manifest.json")
    p_site.add_argument("--docs", required=True, help="Docs directory")
    p_site.add_argument("--out", default="site_out", help="Output site directory")
    p_site.add_argument("--report", default="", help="Optional quality report JSON path")
    p_site.add_argument("--index", default="", help="Optional explicit index Markdown path")
    p_site.add_argument("--assets", default="", help="Optional explicit assets directory")
    p_site.add_argument("--title", default="DocForge 知识库")
    p_site.set_defaults(func=_cmd_build_site)

    p_demo = sub.add_parser("demo", help="Run full synthetic demo (broken draft FAIL -> fixed PASS -> static site)")
    p_demo.add_argument("--out", default="demo_output", help="Demo output directory")
    p_demo.add_argument("--json", action="store_true", help="Print JSON summary")
    p_demo.set_defaults(func=_cmd_demo)

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
