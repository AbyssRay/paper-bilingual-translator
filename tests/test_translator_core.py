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


def test_coalesce_and_filter_wide_justified_copyright_footer(tmp_path: Path) -> None:
    pdf_path = tmp_path / "justified_footer.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_textbox(
        fitz.Rect(40, 100, 560, 200),
        "Main body paragraph discussing catalytic pyrolysis of mixed polyolefin waste.",
        fontsize=10,
    )
    # Simulate Elsevier ultra-wide justified copyright line around y = 0.91
    words = [
        ("0956-053X/©", 40), ("2021", 105), ("The", 132), ("Author(s).", 155),
        ("Published", 205), ("by", 252), ("Elsevier", 272), ("Ltd.", 310),
        ("This", 340), ("is", 368), ("an", 386), ("open", 408),
        ("access", 438), ("article", 475), ("under", 512), ("the", 545), ("CC", 566),
    ]
    for w, x in words:
        page.insert_text((x, 725), w, fontsize=7.5)
    doc.save(pdf_path)
    doc.close()

    blocks = extract_blocks.extract_pdf_blocks(pdf_path)
    texts = [b["text"] for b in blocks]
    assert any("catalytic pyrolysis" in t for t in texts)
    # No single-word copyright fragments should survive
    assert not any(t in {"This", "is", "an", "open", "access", "article", "under", "the"} for t in texts)


def test_extract_blocks_three_column_slide_with_bottom_cards(tmp_path: Path) -> None:
    pdf_path = tmp_path / "three_col_report.pdf"
    doc = fitz.open()
    page = doc.new_page(width=960, height=540)
    page.insert_text((30, 50), "Message from our President and CEO", fontsize=16)
    page.insert_textbox(
        fitz.Rect(30, 90, 300, 380),
        "Column one paragraph one explains strategic resilience.\n\nColumn one paragraph two continues.",
        fontsize=10,
    )
    page.insert_textbox(
        fitz.Rect(340, 90, 620, 380),
        "Column two paragraph one sits directly across page center.\n\nColumn two paragraph two stays intact.",
        fontsize=10,
    )
    page.insert_textbox(
        fitz.Rect(660, 90, 930, 380),
        "Column three paragraph one finishes the main narrative.",
        fontsize=10,
    )
    page.draw_line((20, 420), (940, 420), color=(0.5, 0.5, 0.5), width=1)
    page.insert_textbox(fitz.Rect(30, 440, 300, 510), "Card 1: Corporate Strategy 2027", fontsize=9)
    page.insert_textbox(fitz.Rect(340, 440, 620, 510), "Card 2: Message from our CFO", fontsize=9)
    doc.save(pdf_path)
    doc.close()

    blocks = extract_blocks.extract_pdf_blocks(pdf_path)
    joined = "\n".join(b["text"] for b in blocks)
    positions = [
        joined.index("Message from our President"),
        joined.index("Column one paragraph one"),
        joined.index("Column one paragraph two"),
        joined.index("Column two paragraph one"),
        joined.index("Column two paragraph two"),
        joined.index("Column three paragraph one"),
        joined.index("Card 1: Corporate Strategy"),
        joined.index("Card 2: Message from our CFO"),
    ]
    assert positions == sorted(positions), f"Reading order broken:\n{joined}"


def test_extract_blocks_indented_paragraphs_do_not_merge(tmp_path: Path) -> None:
    pdf_path = tmp_path / "indented_paras.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    # All 3 paragraphs have indented first lines (x=54) and flush-left body lines (x=40)
    y = 100
    paras = [
        [
            (54, "During recent years, energy and carbon efficiency became"),
            (40, "increasingly important in the circular economy transition."),
            (40, "Recycling plays a key role (Meys et al., 2021)."),
        ],
        [
            (54, "Plastics production in Europe reached 62 million tons in"),
            (40, "2018 with packaging making up 40% of total demand."),
        ],
        [
            (54, "Consequently, the demand increases for chemical recycling"),
            (40, "technologies capable of producing virgin-grade feedstocks."),
        ],
    ]
    for para in paras:
        for x, line in para:
            page.insert_text((x, y), line, fontsize=9.5)
            y += 11.5
    doc.save(pdf_path)
    doc.close()

    blocks = extract_blocks.extract_pdf_blocks(pdf_path)
    assert len(blocks) == 3, f"Expected 3 distinct paragraphs, got {len(blocks)}: {[b['text'] for b in blocks]}"
    assert blocks[0]["text"].startswith("During recent years")
    assert blocks[1]["text"].startswith("Plastics production")
    assert blocks[2]["text"].startswith("Consequently, the demand")


def test_deduplicate_repeated_slide_nav_header(tmp_path: Path) -> None:
    pdf_path = tmp_path / "slide_nav.pdf"
    doc = fitz.open()
    for pno in range(1, 4):
        page = doc.new_page(width=960, height=540)
        page.insert_text((500, 42), "SECTION 01 Corporate Value Story | SECTION 02 Governance", fontsize=9)
        page.insert_textbox(
            fitz.Rect(40, 120, 900, 300),
            f"Unique body content on slide page {pno} describing strategic milestones.",
            fontsize=11,
        )
    doc.save(pdf_path)
    doc.close()

    blocks = extract_blocks.extract_pdf_blocks(pdf_path)
    nav_blocks = [b for b in blocks if "SECTION 01" in b["text"]]
    assert len(nav_blocks) == 1, f"Expected first-only nav header, got {len(nav_blocks)}"
    assert nav_blocks[0]["page"] == 1
    assert len([b for b in blocks if "Unique body content" in b["text"]]) == 3


def test_cross_page_continuation_merge_translate_and_refusal_guard(tmp_path: Path) -> None:
    import re

    ollama_mod = _load_module(
        "ollama_translate",
        REPO_ROOT / "scripts" / "ollama_translate.py",
    )

    # 1. Verify LLM refusal detection and stopword passthrough
    assert ollama_mod.is_llm_refusal("由於您提供的原文僅為單一字母「an」，內容不足以構成完整的學術段落。")
    assert ollama_mod.is_llm_refusal("由於您尚未提供需要翻譯的英文學術段落，請提供該段落內容。")
    assert not ollama_mod.is_llm_refusal("觸媒在低溫條件下展現優異的脫附效能。")
    assert ollama_mod.is_passthrough_block("an")
    assert ollama_mod.is_passthrough_block("the")

    # 2. Verify fallback punctuation split when LLM omits <<<SPLIT>>>
    left, right = ollama_mod.split_merged_translation(
        "這是一個跨頁的完整學術句子，前半段說明了觸媒的活性表現，後半段進一步探討其在工業製程上的應用潛力。",
        ratio=0.5,
    )
    assert left and right
    assert left.endswith("，")

    # 3. End-to-end cross-page continuation linking & merge-translate-split-back
    pdf_path = tmp_path / "cross_page.pdf"
    doc = fitz.open()
    p1 = doc.new_page(width=612, height=792)
    p1.insert_textbox(
        fitz.Rect(60, 650, 540, 720),
        "Borealis is one of the world leading providers of circular polyolefin solutions building",
        fontsize=10,
    )
    p2 = doc.new_page(width=612, height=792)
    p2.insert_textbox(
        fitz.Rect(60, 80, 540, 150),
        "on its commitment to safety, its people and excellence in Europe.",
        fontsize=10,
    )
    doc.save(pdf_path)
    doc.close()

    extracted = extract_blocks.extract_pdf_blocks(pdf_path)
    assert len(extracted) == 2
    assert extracted[0].get("continues_to") == extracted[1]["id"]
    assert extracted[1].get("continued_from") == extracted[0]["id"]

    seen_merged_prompt = []

    class _SplitAwareFakeClient:
        model = "gemma4:12b"

        def chat(self, system_prompt: str, user_prompt: str, *, json_mode: bool = False, **kwargs) -> str:
            if "<<<BLOCK:" not in user_prompt:
                return "- polyolefin → 聚烯烴"
            chunks = []
            for m in re.finditer(r"<<<BLOCK:([^>\s]+)>>>\n([\s\S]*?)\n<<<END>>>", user_prompt):
                bid, text = m.group(1), m.group(2)
                if "<<<SPLIT>>>" in text:
                    seen_merged_prompt.append(text)
                    tr = "Borealis 是全球領先的循環聚烯烴解決方案供應商之一，奠基於\n<<<SPLIT>>>\n其對安全、員工與卓越營運的承諾。"
                else:
                    tr = text
                chunks.append(f"<<<BLOCK:{bid}>>>\n{tr}\n<<<END>>>")
            return "\n\n".join(chunks)

    out_md = ollama_mod.translate_pdf(
        pdf_path,
        client=_SplitAwareFakeClient(),
        batch_size=4,
        progress_cb=lambda _: None,
    )
    content = out_md.read_text(encoding="utf-8")
    assert len(seen_merged_prompt) == 1, "Cross-page pair should have been merged for translation"
    assert "<<<SPLIT>>>" not in content
    assert '"id": "p1_b1"' in content and '"id": "p2_b1"' in content
    assert "Borealis 是全球領先的循環聚烯烴解決方案供應商之一，奠基於" in content
    assert "其對安全、員工與卓越營運的承諾。" in content

    # 4. Verify figure text formatting in assemble_markdown
    fig_md = ollama_mod.assemble_markdown(
        [{"id": "p1_b9", "page": 1, "bbox": [0.1, 0.2, 0.5, 0.5], "text": "Pyrolysis reactor | Condenser", "is_figure_text": True}],
        {"p1_b9": "熱裂解反應器 | 冷凝器"},
    )
    assert "> **[圖內標註]** 熱裂解反應器 | 冷凝器" in fig_md


def test_realign_md_splits_oversized_and_drops_refusals(tmp_path: Path) -> None:
    realign_mod = _load_module("realign_md", REPO_ROOT / "scripts" / "realign_md.py")

    pdf_path = tmp_path / "sample_realign.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    y = 100
    for para in [
        [
            (54, "Recycling plays a key role in the circular economy transition"),
            (40, "because plastics have high energy intensity (Meys et al., 2021)."),
        ],
        [
            (54, "European plastics production reached 62 million tons in 2018"),
            (40, "with 40% coming from packaging (Plastics Europe, 2020)."),
        ],
    ]:
        for x, line in para:
            page.insert_text((x, y), line, fontsize=10)
            y += 12
    doc.save(pdf_path)
    doc.close()

    # Simulate an old MD where both paragraphs were glued into one giant block + a Page 1 refusal fragment
    old_md = tmp_path / "sample_realign.md"
    old_md.write_text(
        '<!-- sync: {"id": "p1_b1", "page": 1, "bbox": [0.06, 0.11, 0.85, 0.20]} -->\n'
        "回收在循環經濟中扮演關鍵角色（Meys et al., 2021）。塑膠在整個生命週期中具有高度耗能特性。"
        "歐洲塑膠產量達到 6,200 萬噸（Plastics Europe, 2020）。其中約 40% 需求來自包裝應用。\n\n"
        '<!-- sync: {"id": "p1_b2", "page": 1, "bbox": [0.55, 0.91, 0.58, 0.93]} -->\n'
        "由於您提供的原文僅為單一單字「an」，內容不足以構成完整的學術段落。\n",
        encoding="utf-8",
    )

    out_md = tmp_path / "sample_realign_fixed.md"
    stats = realign_mod.realign_markdown(pdf_path, old_md, output_path=out_md, detect_tables=False)
    assert stats["dropped_refusals"] == 1
    assert stats["split_oversized_old"] == 1
    assert stats["split_into_new"] == 2

    _, realigned_blocks = realign_mod.parse_synced_markdown(out_md.read_text(encoding="utf-8"))
    assert len(realigned_blocks) == 2
    assert "Meys et al., 2021" in realigned_blocks[0]["text"]
    assert "Plastics Europe, 2020" in realigned_blocks[1]["text"]
    assert "由於您提供的原文僅為" not in out_md.read_text(encoding="utf-8")


def test_staggered_two_column_with_figure_preserves_column_order(tmp_path: Path) -> None:
    """
    Regression test for Elsevier Page 3 layout:
    - Full-width Fig. 2 caption at y ~ 0.30
    - Left column has a tall figure (y ~ 0.34-0.58) with text only below y ~ 0.59 down to y ~ 0.93
    - Right column has text from y ~ 0.33 down to y ~ 0.93, staggered vertically by half a line height
    Left column must come completely before right column, and staggered lines must never chain/merge.
    """
    pdf_path = tmp_path / "staggered_fig_page.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=794)
    # Full-width caption
    page.insert_text((65, 245), "Fig. 2. Schematic overview of domestic waste recycling schemes and thermochemical recycling.", fontsize=8)
    # Left column (below an empty figure gap y=260..465)
    page.insert_text((38, 480), "Fig. 3. Schematic overview of a GC x GC setup.", fontsize=8)
    left_lines = [
        (510, "plastic waste pyrolysis oils are discussed with emphasis on"),
        (522, "trace amounts of nitrogen, sulfur, oxygen and halogens."),
        (555, "In scientific literature, little systematic information is available."),
        (600, "The presented study provides a strong benchmark foundation."),
        (650, "2. State-of-the-art molecular characterization techniques"),
        (670, "Plastic waste pyrolysis oils as steam cracking feedstocks will"),
        (682, "be evaluated based on their chemical composition in light of"),
        (694, "potentially harmful compounds that put stable operation"),
    ]
    for y, txt in left_lines:
        page.insert_text((38, y), txt, fontsize=8)
    # Right column starting high up at y=268 and continuing down (staggered near bottom y=655..699)
    right_lines = [
        (268, "of industrial crackers at risk. Determining trace elements is"),
        (280, "challenging and requires sophisticated analytical techniques."),
        (310, "The most flexible analytical tool is gas chromatography (GC)."),
        (340, "All GC techniques separate compounds before selective detection."),
        (370, "2.1. Capillary gas chromatography coupled to detectors"),
        (400, "The most frequently used GC method is one-dimensional GC."),
        (430, "However peak capacity is limited for complex pyrolysis oils."),
        (460, "Comprehensive GC x GC provides much higher separation power."),
        (510, "Two columns with independent separation mechanisms are used."),
        (560, "No information gained in the first column is lost downstream."),
        (610, "The first column uses a non-polar stationary phase."),
        (655, "Both columns may be placed in a single heated oven."),
        (666, "For the comprehensive analysis of plastic waste pyrolysis oils"),
        (677, "which often contain high amounts of large hydrocarbons,"),
        (688, "high temperature chromatographic columns are required."),
    ]
    for y, txt in right_lines:
        page.insert_text((306, y), txt, fontsize=8)
    doc.save(pdf_path)
    doc.close()

    blocks = extract_blocks.extract_pdf_blocks(pdf_path, detect_tables=False)
    joined = "\n".join(b["text"] for b in blocks)
    # No cross-column line corruption
    assert not any("2. State-of-the-art" in b["text"] and "heated oven" in b["text"] for b in blocks)
    # Exact reading order: Fig. 2 -> Left column -> Right column
    pos_fig2 = joined.index("Fig. 2.")
    pos_left_start = joined.index("plastic waste pyrolysis oils are discussed")
    pos_sec2 = joined.index("2. State-of-the-art")
    pos_right_start = joined.index("of industrial crackers at risk")
    pos_sec21 = joined.index("2.1. Capillary gas chromatography")
    assert pos_fig2 < pos_left_start < pos_sec2 < pos_right_start < pos_sec21, f"Wrong order:\n{joined}"


def test_extract_booktabs_three_line_table(tmp_path: Path) -> None:
    """Three-line (booktabs) academic table with zero vertical lines must become a single Markdown table."""
    pdf_path = tmp_path / "booktabs_table.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=794)
    page.insert_text((307, 72), "Table 1. Naphtha specifications", fontsize=8)
    # Top, mid, and bottom horizontal rules (no vertical gridlines)
    page.draw_line((307, 84), (558, 84), color=(0, 0, 0), width=0.8)
    page.draw_line((307, 114), (558, 114), color=(0, 0, 0), width=0.5)
    page.draw_line((307, 175), (558, 175), color=(0, 0, 0), width=0.8)

    # Header (multi-line)
    page.insert_text((370, 96), "Steam cracker", fontsize=7.5)
    page.insert_text((370, 106), "feedstock", fontsize=7.5)
    page.insert_text((445, 96), "Commercial", fontsize=7.5)
    page.insert_text((445, 106), "naphtha", fontsize=7.5)
    page.insert_text((510, 96), "Heavy", fontsize=7.5)
    page.insert_text((510, 106), "naphtha", fontsize=7.5)

    # Body rows
    rows = [
        (128, "Cl (ppm)", "3 Max", "1 Max", "5-10 Max"),
        (142, "N (ppm)", "100 Max", "-", "1 Max"),
        (156, "S (ppm)", "500 Max", "650 Max", "500-1500 Max"),
        (170, "C/H Ratio", "-", "-", "5.5-6.5"),
    ]
    for y, c0, c1, c2, c3 in rows:
        page.insert_text((310, y), c0, fontsize=7.5)
        page.insert_text((370, y), c1, fontsize=7.5)
        page.insert_text((445, y), c2, fontsize=7.5)
        page.insert_text((510, y), c3, fontsize=7.5)

    doc.save(pdf_path)
    doc.close()

    blocks = extract_blocks.extract_pdf_blocks(pdf_path, detect_tables=True)
    tbl_blocks = [b for b in blocks if b.get("is_table")]
    assert len(tbl_blocks) == 1, f"Expected 1 booktabs table, got {len(tbl_blocks)}"
    md = tbl_blocks[0]["text"]
    assert "| --- | --- | --- | --- |" in md
    assert "| Cl (ppm) | 3 Max | 1 Max | 5-10 Max |" in md
    assert "| N (ppm) | 100 Max | - | 1 Max |" in md
    assert "| S (ppm) | 500 Max | 650 Max | 500-1500 Max |" in md
    assert "| C/H Ratio | - | - | 5.5-6.5 |" in md
    assert "Steam cracker feedstock" in md

    # Also verify realign_md.py protects the reconstructed Markdown table from fragmented non-table old MD
    realign_mod = _load_module("realign_md", REPO_ROOT / "scripts" / "realign_md.py")
    old_md = tmp_path / "booktabs_old.md"
    old_md.write_text(
        '<!-- sync: {"id": "p1_b1", "page": 1, "bbox": [0.51, 0.08, 0.90, 0.10]} -->\n表 1. 輕油規格\n\n'
        '<!-- sync: {"id": "p1_b2", "page": 1, "bbox": [0.52, 0.11, 0.70, 0.14]} -->\n商業級\n\n'
        '<!-- sync: {"id": "p1_b3", "page": 1, "bbox": [0.52, 0.15, 0.70, 0.21]} -->\n最大 3\n',
        encoding="utf-8",
    )
    out_md = tmp_path / "booktabs_realigned.md"
    stats = realign_mod.realign_markdown(pdf_path, old_md, output_path=out_md, detect_tables=True)
    assert stats["tables_preserved_structure"] == 1
    out_text = out_md.read_text(encoding="utf-8")
    assert "| Cl (ppm) | 3 Max | 1 Max | 5-10 Max |" in out_text
    assert "商業級" not in out_text


def test_single_column_book_page_no_line_shattering(tmp_path: Path) -> None:
    """
    Regression test for single-column book chapters with:
      - a right-aligned running header (non-overlapping vertically with body short last lines)
      - trailing superscript citation numbers after periods (e.g. 'efficiency. 2,3')
      - body paragraphs starting with 'Figure 10.1 is a schematic...'
      - hanging-indent list items '(a)', '(b)'
    Ensures XY-Cut never shatters single-column paragraphs line-by-line.
    """
    pdf_path = tmp_path / "book_chapter.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)

    # Right-aligned running header near top (y ~ 0.068)
    page.insert_text((420, 56), "10.1 Introduction", fontsize=9)

    # Paragraph 1: 3 full-width lines + short last line ending with superscript citation
    y = 95
    p1_lines = [
        "The adsorbent selectively removes impurities at high feed pressure to produce high-purity",
        "hydrogen product gas in a packed column containing zeolites and activated carbon layers",
        "operating under a cyclic steady state with continuous adsorption and desorption steps",
        "and to optimize the overall separation efficiency. 2,3",
    ]
    for ln in p1_lines:
        page.insert_text((75, y), ln, fontsize=10)
        y += 14

    # Paragraph 2: indented first line starting with 'Figure 10.1 is...'
    page.insert_text((100, y), "Figure 10.1 is a schematic box diagram for the most commonly used steam", fontsize=10)
    y += 14
    page.insert_text((75, y), "methane reforming and water-gas shift route for industrial hydrogen production.", fontsize=10)
    y += 20

    # Hanging-indent list items (a) and (b)
    page.insert_text((95, y), "(a)", fontsize=10)
    page.insert_text((130, y), "Cocurrent depressurization reduces column pressure and recovers high-purity", fontsize=10)
    y += 14
    page.insert_text((130, y), "hydrogen gas that is stored in a dedicated equalization vessel.", fontsize=10)
    y += 16
    page.insert_text((95, y), "(b)", fontsize=10)
    page.insert_text((130, y), "Countercurrent purge removes strongly adsorbed impurities at low pressure.", fontsize=10)

    doc.save(pdf_path)
    doc.close()

    blocks = extract_blocks.extract_pdf_blocks(pdf_path)
    body_blocks = [b for b in blocks if "10.1 Introduction" not in b["text"]]

    # Should produce exactly 4 coherent blocks: Para 1, Para 2 (Figure 10.1...), item (a), item (b)
    assert len(body_blocks) == 4, f"Expected 4 coherent blocks, got {len(body_blocks)}: {[b['text'][:40] for b in body_blocks]}"
    assert "The adsorbent selectively" in body_blocks[0]["text"]
    assert "separation efficiency. 2,3" in body_blocks[0]["text"]
    assert "Figure 10.1 is a schematic" in body_blocks[1]["text"]
    assert "industrial hydrogen production." in body_blocks[1]["text"]
    assert body_blocks[2]["text"].startswith("(a) Cocurrent depressurization")
    assert "equalization vessel." in body_blocks[2]["text"]
    assert body_blocks[3]["text"].startswith("(b) Countercurrent purge")


def test_two_column_centered_header_with_coincident_gap_preserves_column_order(tmp_path: Path) -> None:
    """
    Regression test for two-column papers with a centered running header (<58% page width)
    above a two-column body where both columns happen to share a coincident vertical gap
    (~0.02 page height) between upper and lower sections.
    Ensures the entire left column precedes the entire right column (never top-L, top-R, bot-L, bot-R).
    """
    pdf_path = tmp_path / "centered_header_two_col.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)

    # Centered running header (~36% width, below default header_margin 0.062)
    page.insert_text((205, 56), "A.M. Ribeiro et al. / Chem. Eng. Sci. 63 (2008)", fontsize=8)

    # Top-Left and Top-Right (short 2-line paragraphs ending around y ~ 105)
    page.insert_textbox(
        fitz.Rect(44, 80, 300, 115),
        "Top-left introduction paragraph discussing layered bed PSA objectives and scope.",
        fontsize=9,
    )
    page.insert_textbox(
        fitz.Rect(320, 80, 578, 115),
        "Top-right assumptions list ending with item 9 Ergun equation valid locally.",
        fontsize=9,
    )

    # Coincident ~20pt (~0.025 page height) vertical gap in BOTH columns, then Bottom-Left and Bottom-Right
    page.insert_textbox(
        fitz.Rect(44, 132, 300, 220),
        "2. Mathematical model\nBottom-left mathematical model description continues here.",
        fontsize=9,
    )
    page.insert_textbox(
        fitz.Rect(320, 132, 578, 220),
        "Bottom-right balance equations and boundary conditions summary.",
        fontsize=9,
    )

    doc.save(pdf_path)
    doc.close()

    blocks = extract_blocks.extract_pdf_blocks(pdf_path)
    joined = "\n---\n".join(b["text"] for b in blocks)
    idx_tl = joined.index("Top-left introduction")
    idx_bl = joined.index("2. Mathematical model")
    idx_tr = joined.index("Top-right assumptions")
    idx_br = joined.index("Bottom-right balance")
    assert idx_tl < idx_bl < idx_tr < idx_br, f"Columns interleaved!\n{joined}"


def test_bottom_margin_body_line_preserved_while_footer_filtered(tmp_path: Path) -> None:
    """
    Regression test for compactly typeset journals (e.g. Elsevier) where the last
    body line sits at ny0 ~ 0.942 (> default footer_margin 0.935).
    Ensures contiguous body lines are preserved & merged, while true copyright/DOI
    footers and isolated page numbers in the same band are still filtered.
    """
    pdf_path = tmp_path / "tight_bottom_margin.pdf"
    doc = fitz.open()

    # Page 1: body + genuine copyright & DOI footer in bottom margin
    p1 = doc.new_page(width=612, height=792)
    p1.insert_text((45, 120), "Main body paragraph on page one with standard eight-point font.", fontsize=8)
    p1.insert_text((35, 742), "0009-2509/$ - see front matter © 2008 Elsevier Ltd. All rights reserved.", fontsize=6.4)
    p1.insert_text((35, 752), "doi:10.1016/j.ces.2008.07.017", fontsize=6.4)

    # Page 2: body extending down to ny0 ~ 0.942 (y = 746 on 792pt page) + isolated page number
    p2 = doc.new_page(width=612, height=792)
    p2.insert_text((45, 716), "In a fixed bed, three phases can be distinguished: gas, solid, and wall.", fontsize=8)
    p2.insert_text((56, 736), "The development of a complete mathematical model capable to", fontsize=8)
    p2.insert_text((45, 746), "describe the dynamic behaviour of multicomponent adsorption in a", fontsize=8)
    p2.insert_text((295, 770), "5259", fontsize=8)

    doc.save(pdf_path)
    doc.close()

    blocks = extract_blocks.extract_pdf_blocks(pdf_path)
    p1_text = "\n".join(b["text"] for b in blocks if b["page"] == 1)
    p2_text = "\n".join(b["text"] for b in blocks if b["page"] == 2)

    assert "Elsevier Ltd." not in p1_text
    assert "doi:10.1016/j.ces.2008.07.017" not in p1_text
    assert "The development of a complete mathematical model capable to describe the dynamic behaviour" in p2_text
    assert "5259" not in p2_text











