"""Offline regression tests for extract_blocks.py and unified build_readers.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pymupdf as fitz


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


REPO_ROOT = Path(__file__).resolve().parent.parent
extract_blocks = _load_module(
    "extract_blocks",
    REPO_ROOT / "paper-bilingual-translator" / "scripts" / "extract_blocks.py",
)
build_readers = _load_module(
    "build_readers",
    REPO_ROOT / "scripts" / "build_readers.py",
)


def test_clean_block_text_repairs_hyphenation() -> None:
    raw = "Selective hydro-\ngenation of methyl-\nacetylene in C4\nstreams."
    assert extract_blocks.clean_block_text(raw) == "Selective hydrogenation of methylacetylene in C4 streams."


def test_extract_blocks_two_column_and_table(tmp_path: Path) -> None:
    pdf_path = tmp_path / "two_col.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((60, 70), "Two-Column Paper Title", fontsize=14)
    page.insert_textbox(
        fitz.Rect(50, 120, 285, 300),
        "Left column text appears first in natural reading order.",
        fontsize=10,
    )
    page.insert_textbox(
        fitz.Rect(320, 120, 560, 300),
        "Right column text appears second in natural reading order.",
        fontsize=10,
    )
    doc.save(pdf_path)
    doc.close()

    blocks = extract_blocks.extract_pdf_blocks(str(pdf_path))
    texts = [b["text"] for b in blocks]
    joined = "\n".join(texts)
    assert "Left column text appears first" in joined
    assert "Right column text appears second" in joined
    assert joined.index("Left column text") < joined.index("Right column text")
    for b in blocks:
        assert len(b["bbox"]) == 4
        assert all(0.0 <= coord <= 1.0 for coord in b["bbox"])


def test_build_cloud_reader_html_is_hardened_and_self_contained() -> None:
    import base64
    import re

    base_html = (REPO_ROOT / "BilingualReader.html").read_text(encoding="utf-8")
    overlay_html = (REPO_ROOT / "templates" / "cloud_overlay.html").read_text(encoding="utf-8")
    compiled = build_readers.build_cloud_reader_html(base_html, overlay_html)

    # Every executable <script> tag must have zero ES6 backticks (GAS HtmlService compatibility)
    for m in re.finditer(r"<script(?:\s[^>]*)?>([\s\S]*?)</script>", compiled, re.IGNORECASE):
        assert "`" not in m.group(1), "Executable <script> contains backtick (breaks GAS HtmlService)"

    # Decode armored URL-safe Base64 bundles and verify hardened runtime contents
    decoded_bundles: list[str] = []
    for m in re.finditer(r'<div hidden data-gas-script-b64="[^"]+">([A-Za-z0-9_\-=]+)</div>', compiled):
        decoded_bundles.append(base64.urlsafe_b64decode(m.group(1).encode("ascii")).decode("utf-8"))
    joined = "\n".join(decoded_bundles)

    assert "DOMPurify 3.5.1" in joined
    assert "DOMPurify.sanitize" in joined
    assert "window.__cloudReaderHooks" in joined
    assert 'id="gas-pdf-worker-b64"' in compiled
    assert "<!--GAS_BOOT_PARAMS-->" in compiled
    assert "gasGetPdfMeta" in compiled
    assert "gasGetPdfChunk" in compiled
    assert "gasGetMarkdown" in compiled
    assert "inMemoryAccessToken" in compiled
    assert "sessionStorage.setItem" not in compiled
    assert "urlClientId" not in compiled
    assert "abyssray.github.io" not in compiled


def test_detect_pdf_doi_and_frontmatter(tmp_path: Path) -> None:
    pdf_path = tmp_path / "catalyst_study.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((50, 70), "Journal of Catalysis | https://doi.org/10.1016/j.jcat.2025.115999", fontsize=10)
    doc.save(pdf_path)
    doc.close()

    doi = extract_blocks.detect_pdf_doi(pdf_path)
    assert doi == "10.1016/j.jcat.2025.115999"
    fm = extract_blocks.build_frontmatter(source_pdf=pdf_path.name, doi=doi)
    assert 'source_pdf: "catalyst_study.pdf"' in fm
    assert 'doi: "10.1016/j.jcat.2025.115999"' in fm
    assert 'paper_id: "doi:10.1016/j.jcat.2025.115999"' in fm

