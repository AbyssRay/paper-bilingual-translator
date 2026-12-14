#!/usr/bin/env python3
"""
Extract text blocks from an academic PDF in two-column reading order with
normalized bounding-box coordinates for bilingual synchronized reading.

Output formats:
  - md:   Markdown-ready blocks with `<!-- sync: {"id": ..., "page": ..., "bbox": [...]} -->`
  - json: Structured JSON array of blocks
"""

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24
except ImportError:
    import fitz


def clean_block_text(raw_text: str) -> str:
    """Clean PDF line breaks and hyphenation while preserving paragraph text."""
    # Rejoin words hyphenated across line breaks (ASCII hyphen or soft hyphen U+00AD)
    text = re.sub(r"([A-Za-z])[-\u00ad]\s*\n\s*([A-Za-z])", r"\1\2", raw_text)
    # Remove any remaining standalone soft hyphens
    text = text.replace("\u00ad", "")
    # Collapse internal newlines and redundant whitespace
    text = re.sub(r"\s+", " ", text).strip()
    return text


def clean_cell_text(raw_text: str) -> str:
    """Clean text inside a table cell and escape pipe characters for Markdown."""
    text = clean_block_text(raw_text)
    return text.replace("|", "\\|")


def is_header_continuation(header: List[str], row: List[str]) -> bool:
    """Detect whether a row is a wrapped second line of the table header."""
    non_empty = [c for c in row if c]
    if not non_empty:
        return False
    # If any header cell has an unclosed parenthesis or trailing hyphen/slash
    has_unclosed = any(
        c.count("(") > c.count(")") or c.endswith(("-", "–", "/"))
        for c in header
        if c
    )
    if has_unclosed and len(non_empty) < len(row):
        return True
    # Common wrapped header pattern: first column is empty (or single lowercase word like "solvent")
    # and all cells are short unit/label fragments rather than data citations
    if (
        len(non_empty) < len(row)
        and all(len(c) <= 35 for c in non_empty)
        and not any(re.search(r"\b(?:et al\.|19\d\d|20\d\d)\b", c) for c in non_empty)
        and (
            row[0] == ""
            or (row[0][0].islower() and not any(ch.isdigit() for ch in row[0]))
        )
    ):
        # Avoid mistaking a numeric data row with empty first column as a header continuation
        if not any(re.fullmatch(r"[\d.\-–+%]+", c) for c in non_empty):
            return True
    return False


def table_to_markdown(page: Any, table: Any) -> str:
    """Convert a PyMuPDF detected table into a clean GitHub-Flavored Markdown table."""
    raw_rows: List[List[str]] = []
    col_count = int(getattr(table, "col_count", 0) or 0)

    for row in table.rows:
        cells: List[str] = []
        for cell in row.cells:
            if cell is None:
                cells.append("")
            else:
                rect = fitz.Rect(cell)
                txt = page.get_text("text", clip=rect)
                cells.append(clean_cell_text(txt))
        if any(cells):
            raw_rows.append(cells)

    if len(raw_rows) < 2:
        return ""

    # Normalize column count across rows
    num_cols = max(col_count, max(len(r) for r in raw_rows))
    if num_cols < 2:
        return ""
    for r in raw_rows:
        if len(r) < num_cols:
            r.extend([""] * (num_cols - len(r)))

    # Merge wrapped header continuation rows into row 0
    header = list(raw_rows[0])
    body_start = 1
    while body_start < len(raw_rows) and is_header_continuation(header, raw_rows[body_start]):
        cont = raw_rows[body_start]
        for idx in range(num_cols):
            if cont[idx]:
                header[idx] = f"{header[idx]} {cont[idx]}".strip() if header[idx] else cont[idx]
        body_start += 1

    # Merge wrapped body continuation rows (empty first column) into previous data row
    body_rows: List[List[str]] = []
    for row in raw_rows[body_start:]:
        if row[0] == "" and body_rows and body_rows[-1][0] != "":
            prev = body_rows[-1]
            for idx in range(num_cols):
                if row[idx]:
                    prev[idx] = f"{prev[idx]} {row[idx]}".strip() if prev[idx] else row[idx]
        else:
            body_rows.append(list(row))

    if not body_rows:
        return ""

    # Mark empty visual/structure columns (e.g., chemical structure diagrams)
    for col_idx in range(num_cols):
        col_header = header[col_idx].lower()
        if any(k in col_header for k in ("structure", "diagram", "scheme", "image", "figure", "圖")):
            if all(r[col_idx] == "" for r in body_rows):
                for r in body_rows:
                    r[col_idx] = "（見原文圖示）"

    md_lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(["---"] * num_cols) + " |",
    ]
    for r in body_rows:
        md_lines.append("| " + " | ".join(r) + " |")
    return "\n".join(md_lines)


def bbox_overlap_ratio(inner: List[float], outer: List[float], pad: float = 0.004) -> float:
    """Return fraction of `inner` bbox area covered by `outer` bbox (with small padding)."""
    ix0 = max(inner[0], outer[0] - pad)
    iy0 = max(inner[1], outer[1] - pad)
    ix1 = min(inner[2], outer[2] + pad)
    iy1 = min(inner[3], outer[3] + pad)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter_area = (ix1 - ix0) * (iy1 - iy0)
    inner_area = max(1e-9, (inner[2] - inner[0]) * (inner[3] - inner[1]))
    return inter_area / inner_area


def extract_page_tables(
    page: Any,
    page_num: int,
    w: float,
    h: float,
) -> List[Dict[str, Any]]:
    """Detect tables on a page and convert each into a single unified Markdown block."""
    if not hasattr(page, "find_tables"):
        return []

    table_blocks: List[Dict[str, Any]] = []
    try:
        found = page.find_tables()
    except Exception:
        return []

    for tbl in getattr(found, "tables", []):
        md_table = table_to_markdown(page, tbl)
        if not md_table:
            continue
        # Skip Elsevier-style page-1 "ARTICLE INFO | ABSTRACT" layout boxes misdetected as data tables
        if page_num == 1:
            compact_hdr = re.sub(r"\s+", "", md_table[:180]).upper()
            if "ARTICLEINFO" in compact_hdr and "ABSTRACT" in compact_hdr:
                continue
        x0, y0, x1, y1 = tbl.bbox
        nx0 = round(max(0.0, min(1.0, x0 / w)), 4)
        ny0 = round(max(0.0, min(1.0, y0 / h)), 4)
        nx1 = round(max(0.0, min(1.0, x1 / w)), 4)
        ny1 = round(max(0.0, min(1.0, y1 / h)), 4)
        table_blocks.append(
            {
                "page": page_num,
                "bbox": [nx0, ny0, nx1, ny1],
                "text": md_table,
                "is_table": True,
            }
        )
    return table_blocks


def is_header_or_footer(
    text: str,
    ny0: float,
    ny1: float,
    header_margin: float,
    footer_margin: float,
) -> bool:
    """Heuristically filter running headers, footers, and page numbers."""
    # Pure page number near top or bottom
    if (ny0 < 0.10 or ny1 > 0.90) and re.fullmatch(
        r"[-–—\s]*(?:page\s*)?\d{1,4}[-–—\s]*", text, flags=re.IGNORECASE
    ):
        return True
    # Short running header at top margin
    if ny1 <= header_margin and len(text) < 140:
        return True
    # Short running footer / copyright / DOI line at bottom margin
    if ny0 >= footer_margin and len(text) < 140:
        return True
    return False


def is_full_width(nx0: float, nx1: float) -> bool:
    """Determine whether a block spans across both columns."""
    width = nx1 - nx0
    crosses_center = nx0 < 0.42 and nx1 > 0.58
    return crosses_center or width > 0.55


def _is_two_column_page(blocks: List[Dict[str, Any]]) -> bool:
    left_candidates = [
        b
        for b in blocks
        if not b.get("force_full_width")
        and not is_full_width(*b["bbox"][0::2])
        and b["bbox"][2] < 0.54
    ]
    right_candidates = [
        b
        for b in blocks
        if not b.get("force_full_width")
        and not is_full_width(*b["bbox"][0::2])
        and b["bbox"][0] > 0.46
    ]
    has_vertical_overlap = any(
        min(l["bbox"][3], r["bbox"][3]) > max(l["bbox"][1], r["bbox"][1])
        for l in left_candidates
        for r in right_candidates
    )
    return (len(left_candidates) >= 2 and len(right_candidates) >= 2) or (
        len(left_candidates) >= 1 and len(right_candidates) >= 1 and has_vertical_overlap
    )


def _is_truly_full_width(
    blk: Dict[str, Any],
    all_blocks: List[Dict[str, Any]],
) -> bool:
    """
    Determine whether a block truly spans the page width (acting as a vertical
    band separator). Rejects right-offset wide columns (such as Elsevier's
    Abstract beside a narrow left Keywords sidebar) so they stay intact in the
    right column instead of interleaving line-by-line with the sidebar.
    """
    if blk.get("force_full_width"):
        return True
    nx0, ny0, nx1, ny1 = blk["bbox"]
    if not is_full_width(nx0, nx1):
        return False

    # Any horizontally disjoint block overlapping vertically means this is NOT full-width
    for other in all_blocks:
        if other is blk:
            continue
        ox0, oy0, ox1, oy1 = other["bbox"]
        v_overlap = min(ny1, oy1) - max(ny0, oy0)
        if v_overlap > 0.002 and (ox1 <= nx0 - 0.015 or ox0 >= nx1 + 0.015):
            return False

    # Right-offset wide column (e.g. Abstract continuing below a shorter left Keywords sidebar)
    if nx0 >= 0.28 and nx1 > 0.72:
        for other in all_blocks:
            if other is blk:
                continue
            ox0, oy0, ox1, oy1 = other["bbox"]
            if ox1 <= nx0 - 0.015 and -0.02 <= (ny0 - oy0) <= 0.25:
                return False

    return True


def sort_two_column_blocks(blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Sort blocks on a page in reading order:
    Full-width blocks (title, wide tables/figures) act as vertical band
    separators. Within each band, left-column blocks come top-to-bottom,
    followed by right-column blocks top-to-bottom. Handles both symmetric
    two-column layouts and asymmetric sidebar+wide-column bands (e.g., Elsevier
    ARTICLE INFO/Keywords + ABSTRACT).
    """
    if not blocks:
        return []

    is_two_col = _is_two_column_page(blocks)

    if not is_two_col:
        ordered = sorted(blocks, key=lambda b: (round(b["bbox"][1], 3), b["bbox"][0]))
        for blk in ordered:
            blk["_side"] = "single"
        return ordered

    # Sort vertically first, then partition by truly full-width blocks
    blocks_by_y = sorted(blocks, key=lambda b: (b["bbox"][1], b["bbox"][0]))
    ordered: List[Dict[str, Any]] = []
    current_band: List[Dict[str, Any]] = []

    def _flush_symmetric(items: List[Dict[str, Any]]) -> None:
        band_left: List[Dict[str, Any]] = []
        band_right: List[Dict[str, Any]] = []
        for b in items:
            center_x = (b["bbox"][0] + b["bbox"][2]) / 2.0
            if center_x < 0.5:
                band_left.append(b)
            else:
                band_right.append(b)
        band_left.sort(key=lambda b: (b["bbox"][1], b["bbox"][0]))
        band_right.sort(key=lambda b: (b["bbox"][1], b["bbox"][0]))
        for b in band_left:
            b["_side"] = "left"
        for b in band_right:
            b["_side"] = "right"
        ordered.extend(band_left)
        ordered.extend(band_right)

    def flush_band() -> None:
        if not current_band:
            return
        # Detect asymmetric sub-band (e.g., narrow left sidebar x1 <= 0.30 + wide right column crossing center x0 in [0.28, 0.45], x1 > 0.72)
        asym_right = [
            b
            for b in current_band
            if 0.28 <= b["bbox"][0] <= 0.45 and b["bbox"][2] > 0.72
        ]
        if asym_right:
            split_x = min(b["bbox"][0] for b in asym_right) - 0.02
            asym_min_y = min(b["bbox"][1] for b in asym_right) - 0.03
            asym_max_y = max(b["bbox"][3] for b in asym_right) + 0.01
            has_narrow_left = any(
                b["bbox"][2] <= split_x and b["bbox"][1] <= asym_max_y and b["bbox"][3] >= asym_min_y
                for b in current_band
            )
            if has_narrow_left:
                above = [b for b in current_band if b["bbox"][3] < asym_min_y]
                asym_items = [b for b in current_band if asym_min_y <= b["bbox"][1] <= asym_max_y and b not in above]
                below = [b for b in current_band if b not in above and b not in asym_items]

                if above:
                    _flush_symmetric(above)

                a_left = [b for b in asym_items if b["bbox"][0] < split_x]
                a_right = [b for b in asym_items if b["bbox"][0] >= split_x]
                a_left.sort(key=lambda b: (b["bbox"][1], b["bbox"][0]))
                a_right.sort(key=lambda b: (b["bbox"][1], b["bbox"][0]))
                for b in a_left:
                    b["_side"] = "left"
                for b in a_right:
                    b["_side"] = "right"
                ordered.extend(a_left)
                ordered.extend(a_right)

                if below:
                    _flush_symmetric(below)
                current_band.clear()
                return

        _flush_symmetric(current_band)
        current_band.clear()

    for blk in blocks_by_y:
        if _is_truly_full_width(blk, blocks_by_y):
            flush_band()
            blk["_side"] = "full"
            ordered.append(blk)
        else:
            current_band.append(blk)

    flush_band()
    return ordered


def get_line_style(line: Dict[str, Any]) -> Dict[str, Any]:
    """Compute dominant font size (char-weighted) and bold status for a PyMuPDF dict line."""
    size_counts: Dict[float, int] = {}
    bold_chars = 0
    total_chars = 0
    text_parts: List[str] = []

    for span in line.get("spans", []):
        stext = span.get("text", "")
        text_parts.append(stext)
        stripped = stext.strip()
        if not stripped:
            continue
        n = len(stripped)
        sz = round(float(span.get("size", 0.0)), 1)
        size_counts[sz] = size_counts.get(sz, 0) + n
        total_chars += n
        flags = int(span.get("flags", 0))
        font_name = str(span.get("font", "")).lower()
        if (flags & 16) or ("bold" in font_name) or ("black" in font_name):
            bold_chars += n

    dom_size = max(size_counts.items(), key=lambda kv: kv[1])[0] if size_counts else 0.0
    is_bold = total_chars > 0 and (bold_chars / total_chars) >= 0.65
    raw_text = "".join(text_parts)
    return {
        "raw_text": raw_text,
        "font_size": dom_size,
        "is_bold": is_bold,
    }


def join_line_texts(prev_text: str, curr_text: str) -> str:
    """Join consecutive lines of the same paragraph, rejoining end-of-line hyphenation."""
    if prev_text.endswith("\u00ad"):
        return prev_text[:-1] + curr_text
    if re.search(r"[A-Za-z]-$", prev_text) and re.match(r"^[a-z]", curr_text):
        return prev_text[:-1] + curr_text
    return f"{prev_text} {curr_text}".strip()


def estimate_typical_line_gap(lines: List[Dict[str, Any]]) -> float:
    """Estimate modal/median intra-paragraph vertical gap from body-like consecutive lines."""
    gaps: List[float] = []
    for i in range(1, len(lines)):
        prev = lines[i - 1]
        curr = lines[i]
        if prev.get("is_table") or curr.get("is_table"):
            continue
        if abs(prev["font_size"] - curr["font_size"]) > 0.6:
            continue
        if abs(prev["bbox"][0] - curr["bbox"][0]) > 0.03:
            continue
        line_h = max(1e-4, prev["bbox"][3] - prev["bbox"][1])
        gap = curr["bbox"][1] - prev["bbox"][3]
        if 0.0 <= gap <= 0.65 * line_h:
            gaps.append(gap)
    if not gaps:
        return 0.003
    gaps.sort()
    return gaps[len(gaps) // 2]


_HEADING_RE = re.compile(
    r"^(?:Abstract|Highlights|Introduction|Conclusions?|Declarations?|Acknowledgments?|"
    r"Data\s+availability(?:\s+statement)?|References|Figures?|Tables?)\b",
    re.IGNORECASE,
)
_NUMBERED_HEADING_RE = re.compile(r"^\d+(?:\.\d+)*\.?\s+[A-Z]")
_CAPTION_RE = re.compile(r"^(?:Table|Tab\.|Figure|Fig\.)\s+\d+\b", re.IGNORECASE)
_LIST_ITEM_RE = re.compile(r"^(?:[•●▪■◦\-–*]|\d{1,3}\.)\s+")


def _column_side(blk: Dict[str, Any]) -> str:
    if "_side" in blk:
        return blk["_side"]
    nx0, _, nx1, _ = blk["bbox"]
    if blk.get("force_full_width") or is_full_width(nx0, nx1):
        return "full"
    return "left" if ((nx0 + nx1) / 2.0) < 0.5 else "right"


def should_merge_lines(
    prev: Dict[str, Any],
    curr: Dict[str, Any],
    gap_threshold: float,
) -> bool:
    """Decide whether `curr` line belongs to the same paragraph as `prev` block."""
    if prev.get("is_table") or curr.get("is_table"):
        return False

    if prev["_side"] != curr["_side"]:
        return False

    c_bbox = curr["bbox"]

    # Vertical gap check (allow tiny negative overlap from subscripts/superscripts)
    gap = c_bbox[1] - prev["_last_ny1"]
    if gap < -0.006 or gap > gap_threshold:
        return False

    # Font size or bold transition indicates heading / caption / footnote boundary
    if abs(curr["font_size"] - prev["_last_font_size"]) > 0.8:
        return False
    if curr["is_bold"] != prev["_last_is_bold"]:
        return False

    c_text = curr["text"]
    p_last_text = prev["_last_text"]

    # Never merge into or out of explicit headings or captions
    if _HEADING_RE.match(c_text) and len(c_text) < 80:
        return False
    if _HEADING_RE.match(prev["text"]) and len(prev["text"]) < 80:
        return False
    if _NUMBERED_HEADING_RE.match(c_text) and len(c_text) < 90 and (
        curr["is_bold"] or curr["font_size"] >= prev["_last_font_size"]
    ):
        # Distinguish numbered references (contain year / comma / short author list) from section headings
        if not re.search(r"\b(?:19|20)\d{2}\b", c_text) and p_last_text.endswith((".", "?", "!", ")", ":")):
            return False
    if _CAPTION_RE.match(c_text) and p_last_text.endswith((".", "?", "!", ")")):
        return False

    # Bullet / numbered list / hanging-indent reference item boundary
    if _LIST_ITEM_RE.match(c_text):
        # Indented bullet or hanging-indent reference item
        if abs(c_bbox[0] - prev["_first_nx0"]) > 0.012 or re.match(r"^\d{1,3}\.\s+", c_text):
            return False

    # First-line paragraph indentation after sentence-ending punctuation
    if (c_bbox[0] - prev["_first_nx0"]) > 0.012 and p_last_text.endswith((".", "?", "!", ":", ")")):
        return False

    return True


def merge_ordered_lines(
    ordered_items: List[Dict[str, Any]],
    typical_gap: float,
) -> List[Dict[str, Any]]:
    """Merge consecutive lines into coherent paragraph blocks while preserving reading order."""
    merged: List[Dict[str, Any]] = []

    for item in ordered_items:
        item_side = _column_side(item)
        if item.get("is_table"):
            merged.append(item)
            continue

        line_h = max(0.008, item["bbox"][3] - item["bbox"][1])
        gap_threshold = max(typical_gap * 1.45, 0.42 * line_h)

        if merged and should_merge_lines(merged[-1], {**item, "_side": item_side}, gap_threshold):
            prev = merged[-1]
            prev["text"] = join_line_texts(prev["text"], item["text"])
            prev["bbox"] = [
                round(min(prev["bbox"][0], item["bbox"][0]), 4),
                round(min(prev["bbox"][1], item["bbox"][1]), 4),
                round(max(prev["bbox"][2], item["bbox"][2]), 4),
                round(max(prev["bbox"][3], item["bbox"][3]), 4),
            ]
            prev["_last_ny1"] = item["bbox"][3]
            prev["_last_text"] = item["text"]
            prev["_last_font_size"] = item["font_size"]
            prev["_last_is_bold"] = item["is_bold"]
        else:
            merged.append(
                {
                    "page": item["page"],
                    "bbox": list(item["bbox"]),
                    "text": item["text"],
                    "force_full_width": item.get("force_full_width", False),
                    "_side": item_side,
                    "_first_nx0": item["bbox"][0],
                    "_last_ny1": item["bbox"][3],
                    "_last_text": item["text"],
                    "_last_font_size": item["font_size"],
                    "_last_is_bold": item["is_bold"],
                }
            )

    return merged


def extract_pdf_blocks(
    pdf_path: Path,
    header_margin: float = 0.062,
    footer_margin: float = 0.935,
    min_chars: int = 2,
    detect_tables: bool = True,
) -> List[Dict[str, Any]]:
    """Extract normalized, reading-order text and table blocks from all pages of a PDF."""
    doc = fitz.open(str(pdf_path))
    all_blocks: List[Dict[str, Any]] = []

    try:
        # First pass: collect sorted lines & tables per page so we can estimate document line spacing
        pages_ordered: List[tuple[int, List[Dict[str, Any]]]] = []
        all_text_lines: List[Dict[str, Any]] = []

        for page_idx in range(len(doc)):
            page = doc[page_idx]
            page_num = page_idx + 1
            w = float(page.rect.width) or 1.0
            h = float(page.rect.height) or 1.0

            table_blocks = (
                extract_page_tables(page, page_num, w, h) if detect_tables else []
            )
            full_width_tables = [
                tb for tb in table_blocks if is_full_width(tb["bbox"][0], tb["bbox"][2])
            ]

            text_dict = page.get_text("dict")
            page_lines: List[Dict[str, Any]] = []

            for rb in text_dict.get("blocks", []):
                if rb.get("type", 0) != 0:  # 0 = text, 1 = image
                    continue
                for line in rb.get("lines", []):
                    style = get_line_style(line)
                    text = clean_block_text(style["raw_text"])
                    if len(text) < min_chars:
                        continue

                    x0, y0, x1, y1 = line["bbox"]
                    nx0 = round(max(0.0, min(1.0, x0 / w)), 4)
                    ny0 = round(max(0.0, min(1.0, y0 / h)), 4)
                    nx1 = round(max(0.0, min(1.0, x1 / w)), 4)
                    ny1 = round(max(0.0, min(1.0, y1 / h)), 4)
                    bbox = [nx0, ny0, nx1, ny1]

                    if is_header_or_footer(text, ny0, ny1, header_margin, footer_margin):
                        continue

                    # Skip text lines already absorbed into a detected table
                    if any(bbox_overlap_ratio(bbox, tb["bbox"]) >= 0.4 for tb in table_blocks):
                        continue

                    # Keep a "Table N" caption attached as full-width right above a full-width table
                    force_full_width = False
                    if full_width_tables and re.match(r"^(?:Table|Tab\.)\s+\d+", text, flags=re.IGNORECASE):
                        if any(0.0 <= (tb["bbox"][1] - ny1) <= 0.045 for tb in full_width_tables):
                            force_full_width = True

                    line_item = {
                        "page": page_num,
                        "bbox": bbox,
                        "text": text,
                        "font_size": style["font_size"],
                        "is_bold": style["is_bold"],
                        "force_full_width": force_full_width,
                    }
                    page_lines.append(line_item)

            ordered_items = sort_two_column_blocks(page_lines + table_blocks)
            pages_ordered.append((page_num, ordered_items))
            all_text_lines.extend(ordered_items)

        typical_gap = estimate_typical_line_gap(all_text_lines)

        for page_num, ordered_items in pages_ordered:
            merged_blocks = merge_ordered_lines(ordered_items, typical_gap)
            for idx, blk in enumerate(merged_blocks, start=1):
                blk_id = f"p{page_num}_b{idx}"
                all_blocks.append(
                    {
                        "id": blk_id,
                        "page": page_num,
                        "bbox": blk["bbox"],
                        "text": blk["text"],
                    }
                )
    finally:
        doc.close()

    return all_blocks


def format_as_markdown(blocks: List[Dict[str, Any]]) -> str:
    """Format extracted blocks with HTML sync comments for bilingual translation."""
    lines: List[str] = []
    for blk in blocks:
        meta = {
            "id": blk["id"],
            "page": blk["page"],
            "bbox": blk["bbox"],
        }
        lines.append(f"<!-- sync: {json.dumps(meta, ensure_ascii=False)} -->")
        lines.append(blk["text"])
        lines.append("")
    return "\n".join(lines)


_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Z0-9]+)\b", re.IGNORECASE)


def detect_pdf_doi(pdf_path: Path) -> str:
    """Best-effort DOI detection from PDF metadata or first 2 pages."""
    try:
        with fitz.open(str(pdf_path)) as doc:
            meta_blob = " ".join(str(v or "") for v in (doc.metadata or {}).values())
            m = _DOI_RE.search(meta_blob)
            if m:
                return m.group(1).rstrip(".,;)")
            for idx in range(min(2, len(doc))):
                m = _DOI_RE.search(doc[idx].get_text("text") or "")
                if m:
                    return m.group(1).rstrip(".,;)")
    except Exception:
        pass
    return ""


def build_frontmatter(
    *,
    source_pdf: str = "",
    doi: str = "",
    paper_id: str = "",
) -> str:
    """Build a minimal YAML frontmatter header for canonical paper binding."""
    clean_doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", (doi or "").strip(), flags=re.IGNORECASE).rstrip(".,;)")
    resolved_id = (paper_id or "").strip() or (f"doi:{clean_doi.lower()}" if clean_doi else "")
    entries: List[str] = []
    if source_pdf:
        safe_pdf = source_pdf.replace("\\", "\\\\").replace('"', '\\"')
        entries.append(f'source_pdf: "{safe_pdf}"')
    if clean_doi:
        entries.append(f'doi: "{clean_doi}"')
    if resolved_id:
        safe_id = resolved_id.replace("\\", "\\\\").replace('"', '\\"')
        entries.append(f'paper_id: "{safe_id}"')
    if not entries:
        return ""
    return "---\n" + "\n".join(entries) + "\n---\n\n"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract two-column PDF text and table blocks with normalized sync coordinates."
    )
    parser.add_argument("pdf_path", type=Path, help="Path to the input PDF file")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Optional output file path (defaults to stdout)",
    )
    parser.add_argument(
        "--format",
        choices=["md", "json"],
        default="md",
        help="Output format: 'md' (with sync comments) or 'json' (default: md)",
    )
    parser.add_argument(
        "--header-margin",
        type=float,
        default=0.062,
        help="Normalized top margin threshold for filtering running headers (default: 0.062)",
    )
    parser.add_argument(
        "--footer-margin",
        type=float,
        default=0.935,
        help="Normalized bottom margin threshold for filtering footers (default: 0.935)",
    )
    parser.add_argument(
        "--min-chars",
        type=int,
        default=2,
        help="Minimum character length for a text block (default: 2)",
    )
    parser.add_argument(
        "--no-tables",
        action="store_true",
        help="Disable automatic table detection and Markdown table merging",
    )
    parser.add_argument(
        "--doi",
        default="",
        help="Optional explicit DOI to embed in YAML frontmatter (auto-detected from PDF if omitted)",
    )
    parser.add_argument(
        "--paper-id",
        default="",
        help="Optional canonical paper_id (e.g. doi:10.xxxx/...) to embed in YAML frontmatter",
    )
    parser.add_argument(
        "--no-frontmatter",
        action="store_true",
        help="Disable emitting canonical YAML frontmatter at top of Markdown output",
    )

    args = parser.parse_args()
    if not args.pdf_path.exists():
        print(f"Error: PDF file not found: {args.pdf_path}", file=sys.stderr)
        return 1

    blocks = extract_pdf_blocks(
        args.pdf_path,
        header_margin=args.header_margin,
        footer_margin=args.footer_margin,
        min_chars=args.min_chars,
        detect_tables=not args.no_tables,
    )

    if args.format == "json":
        output_text = json.dumps(blocks, ensure_ascii=False, indent=2) + "\n"
    else:
        body_md = format_as_markdown(blocks)
        if args.no_frontmatter:
            output_text = body_md
        else:
            detected_doi = (args.doi or "").strip() or detect_pdf_doi(args.pdf_path)
            fm = build_frontmatter(
                source_pdf=args.pdf_path.name,
                doi=detected_doi,
                paper_id=args.paper_id,
            )
            output_text = fm + body_md

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output_text, encoding="utf-8")
        print(
            f"Extracted {len(blocks)} blocks from {args.pdf_path.name} -> {args.output}",
            file=sys.stderr,
        )
    else:
        sys.stdout.write(output_text)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
