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


def test_ollama_translate_postprocessing_helpers() -> None:
    ollama_mod = _load_module(
        "ollama_translate",
        REPO_ROOT / "scripts" / "ollama_translate.py",
    )
    assert ollama_mod.sanitize_katex(r"$150\,^\circ\text{C}$") == r"$150\,{}^\circ\text{C}$"
    # Recover control-char-corrupted LaTeX (\t + ext -> \text, \f + rac -> \frac)
    assert ollama_mod.sanitize_katex("$\text{CO}_2$ and $\frac{1}{2}$") == r"$\text{CO}_2$ and $\frac{1}{2}$"
    # Escape bare % inside math spans
    assert ollama_mod.sanitize_katex(r"提升 $36.7%$，保留文字 38.6%") == r"提升 $36.7\%$，保留文字 38.6%"
    assert (
        ollama_mod.enforce_taiwan_terms("該催化劑在工況下經表徵分析並以氮氣吹掃")
        == "該觸媒在操作條件下經特性分析並以氮氣吹驅"
    )
    assert ollama_mod.strip_thinking_and_fences("<think>reasoning</think>\n```json\n{\"a\": 1}\n```") == '{"a": 1}'
    assert ollama_mod.is_references_heading("References")
    assert ollama_mod.is_references_heading("5. Bibliography")
    assert not ollama_mod.is_references_heading("References to previous studies show...")
    assert ollama_mod.is_passthrough_block("https://doi.org/10.1016/j.fuel.2025.135130")
    assert not ollama_mod.is_passthrough_block("Fast CO2 desorption in amine solution")


def test_ollama_translate_pdf_end_to_end_mocked(tmp_path: Path) -> None:
    import re

    ollama_mod = _load_module(
        "ollama_translate",
        REPO_ROOT / "scripts" / "ollama_translate.py",
    )
    pdf_path = tmp_path / "sample_paper.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((60, 80), "Fast CO2 Desorption Study", fontsize=14)
    page.insert_textbox(
        fitz.Rect(60, 120, 540, 220),
        "Abstract: This catalyst lowers regeneration heat duty at 90 C.",
        fontsize=10,
    )
    page.insert_text((60, 260), "References", fontsize=12)
    page.insert_textbox(
        fitz.Rect(60, 285, 540, 340),
        "[1] Rochelle GT. Amine scrubbing for CO2 capture. Science 2009.",
        fontsize=10,
    )
    doc.save(pdf_path)
    doc.close()

    class _FakeOllamaClient:
        model = "gemma4:12b"

        def chat(self, system_prompt: str, user_prompt: str, *, json_mode: bool = False, **kwargs) -> str:
            assert not json_mode, "Pass 2 should use plain-text delimiters to avoid JSON backslash corruption"
            if "<<<BLOCK:" not in user_prompt:
                return "- catalyst → 觸媒\n- regeneration heat duty → 再生熱負荷"
            chunks = []
            for m in re.finditer(r"<<<BLOCK:([^>\s]+)>>>\n([\s\S]*?)\n<<<END>>>", user_prompt):
                bid, text = m.group(1), m.group(2)
                if "Abstract" in text:
                    tr = r"摘要：此催化劑可在 $90\,^\circ\text{C}$ 降低 $\text{CO}_2$ 再生熱負荷 $38.6%$。"
                else:
                    tr = f"# {text}（繁中精譯）"
                chunks.append(f"<<<BLOCK:{bid}>>>\n{tr}\n<<<END>>>")
            return "\n\n".join(chunks)

    out_md = ollama_mod.translate_pdf(
        pdf_path,
        client=_FakeOllamaClient(),
        batch_size=4,
        skip_references=True,
        progress_cb=lambda _: None,
    )
    assert out_md == tmp_path / "sample_paper.md"
    content = out_md.read_text(encoding="utf-8")
    assert 'source_pdf: "sample_paper.pdf"' in content
    # Mainland term auto-corrected, \text{CO}_2 intact, % escaped, and KaTeX spacing-superscript fixed
    assert r"此觸媒可在 $90\,{}^\circ\text{C}$ 降低 $\text{CO}_2$ 再生熱負荷 $38.6\%$。" in content
    # References section preserved verbatim
    assert "### 參考文獻" in content
    assert "[1] Rochelle GT. Amine scrubbing for CO2 capture. Science 2009." in content
    # Checkpoint cache cleaned up after success
    assert not out_md.with_suffix(".ollama_cache.json").exists()


def test_extract_blocks_asymmetric_keywords_and_abstract(tmp_path: Path) -> None:
    pdf_path = tmp_path / "elsevier_style.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    # Full-width title
    page.insert_text((40, 70), "Fast CO2 Desorption Using Acidic Ionic Liquids", fontsize=14)
    # Narrow left sidebar (ARTICLE INFO + Keywords)
    page.insert_textbox(
        fitz.Rect(40, 120, 145, 240),
        "ARTICLE INFO\nKeywords:\nCO2 capture\nMEA solution\nHeat duty",
        fontsize=9,
    )
    # Wide right Abstract crossing page center (x0 ~ 0.34, x1 ~ 0.93)
    page.insert_textbox(
        fitz.Rect(210, 120, 570, 320),
        "ABSTRACT\nTo encourage industrial CO2 capture, lowering solvent regeneration heat duty is essential. "
        "Twelve ionic liquids were tested in rich MEA solution at 90 C, and HOOCMIMCl showed the highest catalytic performance.",
        fontsize=10,
    )
    # Symmetric two-column body below
    page.insert_textbox(
        fitz.Rect(40, 360, 290, 520),
        "1. Introduction\nLeft column introduction paragraph begins here.",
        fontsize=10,
    )
    page.insert_textbox(
        fitz.Rect(315, 360, 570, 520),
        "Right column introduction paragraph continues here.",
        fontsize=10,
    )
    doc.save(pdf_path)
    doc.close()

    blocks = extract_blocks.extract_pdf_blocks(pdf_path)
    texts = [b["text"] for b in blocks]
    joined = "\n---\n".join(texts)

    # Keywords must not interleave inside Abstract, and Abstract must come before Introduction
    kw_idx = next(i for i, t in enumerate(texts) if "Keywords" in t)
    abs_idx = next(i for i, t in enumerate(texts) if "To encourage industrial" in t)
    intro_idx = next(i for i, t in enumerate(texts) if "1. Introduction" in t)
    assert kw_idx < abs_idx < intro_idx, f"Unexpected order:\n{joined}"
    # Entire abstract should stay together without being split by Heat duty
    assert "Heat duty" not in texts[abs_idx]
    assert "HOOCMIMCl" in texts[abs_idx]



