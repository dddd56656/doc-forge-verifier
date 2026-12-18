"""doc-forge-verifier: zero-hallucination document companion pipeline & static site builder."""

from __future__ import annotations

__version__ = "0.1.0"

from .companion_builder import (
    BoilerplateEntry,
    CleanSummary,
    DiffSummary,
    clean_boilerplate,
    diff_documents,
    scaffold_companions,
)
from .extractor import (
    LOW_TEXT_THRESHOLD,
    build_synthetic_pdf,
    extract_corpus,
    parse_raw_pages,
    split_text_pages,
)
from .quality_gate import (
    DocReport,
    Issue,
    QualityReport,
    scan_lines_with_fence_state,
    verify_corpus,
    write_json_report,
    write_markdown_report,
)
from .site_builder import build_static_site, render_markdown_html

__all__ = [
    "__version__",
    "LOW_TEXT_THRESHOLD",
    "BoilerplateEntry",
    "CleanSummary",
    "DiffSummary",
    "DocReport",
    "Issue",
    "QualityReport",
    "build_static_site",
    "build_synthetic_pdf",
    "clean_boilerplate",
    "diff_documents",
    "extract_corpus",
    "parse_raw_pages",
    "render_markdown_html",
    "scaffold_companions",
    "scan_lines_with_fence_state",
    "split_text_pages",
    "verify_corpus",
    "write_json_report",
    "write_markdown_report",
]
