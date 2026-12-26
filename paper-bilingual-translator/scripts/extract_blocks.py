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
from typing import Any, Dict, List, Optional, Sequence

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24
except ImportError:
    import fitz


def clean_block_text(raw_text: str) -> str:
    """Clean PDF line breaks and hyphenation while preserving paragraph text."""
    # Rejoin words hyphenated across line breaks (ASCII hyphen, soft hyphen, Unicode hyphens)
    text = re.sub(r"([A-Za-z])[-\u00ad\u2010\u2011]\s*\n\s*([A-Za-z])", r"\1\2", raw_text)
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


def _reconstruct_booktabs_table(
    page: Any,
    x0: float,
    y_top: float,
    x1: float,
    y_bot: float,
    y_mid: float,
) -> tuple[str, int]:
    """
    Reconstruct a three-line (booktabs) academic table with no vertical gridlines
    into a clean GitHub-Flavored Markdown table. Returns (md_table, body_row_count).
    """
    rect = fitz.Rect(max(0.0, x0 - 2.0), max(0.0, y_top - 1.5), x1 + 2.0, y_bot + 1.5)
    tdict = page.get_text("dict", clip=rect)

    frags: List[Dict[str, Any]] = []
    for blk in tdict.get("blocks", []):
        if blk.get("type", 0) != 0:
            continue
        for ln in blk.get("lines", []):
            txt = "".join(s.get("text", "") for s in ln.get("spans", []))
            txt = clean_cell_text(txt)
            if not txt:
                continue
            fx0, fy0, fx1, fy1 = ln["bbox"]
            frags.append(
                {
                    "x0": fx0,
                    "y0": fy0,
                    "x1": fx1,
                    "y1": fy1,
                    "ym": (fy0 + fy1) / 2.0,
                    "text": txt,
                }
            )

    if len(frags) < 4:
        return "", 0

    # Coalesce same-baseline fragments separated by tiny word spacing (<= 4.5pt)
    frags.sort(key=lambda f: (round(f["ym"], 1), f["x0"]))
    coal: List[Dict[str, Any]] = []
    for f in frags:
        merged = False
        for p in reversed(coal[-6:]):
            if abs(f["ym"] - p["ym"]) <= 3.5 and -2.0 <= (f["x0"] - p["x1"]) <= 4.5:
                p["text"] = f"{p['text']} {f['text']}".strip()
                p["x1"] = max(p["x1"], f["x1"])
                p["y0"] = min(p["y0"], f["y0"])
                p["y1"] = max(p["y1"], f["y1"])
                merged = True
                break
        if not merged:
            coal.append(dict(f))

    # Discover column X-intervals via X-projection
    by_x = sorted(coal, key=lambda f: f["x0"])
    cols: List[List[float]] = [[by_x[0]["x0"], by_x[0]["x1"]]]
    for f in by_x[1:]:
        if f["x0"] - cols[-1][1] >= 4.0:
            cols.append([f["x0"], f["x1"]])
        else:
            cols[-1][1] = max(cols[-1][1], f["x1"])

    num_cols = len(cols)
    if num_cols < 2 or num_cols > 12:
        return "", 0

    def assign_col(frag: Dict[str, Any]) -> int:
        best_c, best_ov = 0, -1e9
        for ci, (cx0, cx1) in enumerate(cols):
            ov = min(frag["x1"], cx1) - max(frag["x0"], cx0)
            if ov > best_ov:
                best_ov = ov
                best_c = ci
        return best_c

    # Build unified header row from all fragments above y_mid
    header = [""] * num_cols
    hdr_frags = sorted([f for f in coal if f["ym"] < y_mid], key=lambda f: (f["y0"], f["x0"]))
    for f in hdr_frags:
        c = assign_col(f)
        header[c] = f"{header[c]} {f['text']}".strip() if header[c] else f["text"]

    if not any(header):
        return "", 0

    # Group body fragments below y_mid into visual rows by baseline Y
    body_frags = sorted([f for f in coal if f["ym"] >= y_mid], key=lambda f: (f["ym"], f["x0"]))
    row_groups: List[Dict[str, Any]] = []
    for f in body_frags:
        if row_groups and abs(f["ym"] - row_groups[-1]["ym"]) <= 4.5:
            row_groups[-1]["items"].append(f)
        else:
            row_groups.append({"ym": f["ym"], "items": [f]})

    body_rows: List[List[str]] = []
    for rg in row_groups:
        row = [""] * num_cols
        for f in sorted(rg["items"], key=lambda it: it["x0"]):
            c = assign_col(f)
            row[c] = f"{row[c]} {f['text']}".strip() if row[c] else f["text"]
        if not any(row):
            continue
        # Merge wrapped continuation rows (empty col 0, or wrapped unit/paren suffix in col 0 alone)
        if body_rows and (
            (row[0] == "" and body_rows[-1][0] != "")
            or (
                all(cell == "" for cell in row[1:])
                and bool(re.match(r"^(?:%|\(|[a-z])", row[0]))
            )
        ):
            for ci in range(num_cols):
                if row[ci]:
                    body_rows[-1][ci] = (
                        f"{body_rows[-1][ci]} {row[ci]}".strip()
                        if body_rows[-1][ci]
                        else row[ci]
                    )
        else:
            body_rows.append(row)

    if len(body_rows) < 2:
        return "", 0

    md_lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(["---"] * num_cols) + " |",
    ]
    for r in body_rows:
        md_lines.append("| " + " | ".join(r) + " |")
    return "\n".join(md_lines), len(body_rows)


def _extract_booktabs_tables(
    page: Any,
    page_num: int,
    w: float,
    h: float,
) -> List[Dict[str, Any]]:
    """Detect academic three-line (booktabs) tables from horizontal rules."""
    if not hasattr(page, "get_drawings"):
        return []
    try:
        drawings = page.get_drawings()
    except Exception:
        return []

    raw_rules: List[tuple[float, float, float]] = []
    for d in drawings:
        r = d.get("rect")
        if r is None:
            continue
        rw, rh = r.x1 - r.x0, r.y1 - r.y0
        if rw >= 25.0 and rh <= 3.5:
            raw_rules.append((r.x0, (r.y0 + r.y1) / 2.0, r.x1))

    if len(raw_rules) < 3:
        return []

    # Group horizontally aligned segments at the same Y (within 2.5pt)
    # Keep distinct columns separate if separated by > 24pt and not bridged
    raw_rules.sort(key=lambda x: (x[1], x[0]))
    full_rules: List[tuple[float, float, float]] = []
    for rx0, ry, rx1 in raw_rules:
        if (rx1 - rx0) >= 0.28 * w:
            if full_rules and abs(ry - full_rules[-1][1]) <= 2.5 and abs(rx0 - full_rules[-1][0]) <= 15.0:
                px0, py, px1 = full_rules[-1]
                full_rules[-1] = (min(px0, rx0), py, max(px1, rx1))
            else:
                full_rules.append((rx0, ry, rx1))

    if len(full_rules) < 2:
        return []

    # Pair top/bottom full-width rules with matching X span and a mid-rule strictly between them
    booktabs: List[Dict[str, Any]] = []
    used_y_ranges: List[tuple[float, float, float, float]] = []

    for i in range(len(full_rules)):
        tx0, ty, tx1 = full_rules[i]
        tw = tx1 - tx0
        # Find the furthest matching bottom rule before a large gap or next table
        best_j = -1
        for j in range(i + 1, len(full_rules)):
            bx0, by, bx1 = full_rules[j]
            if abs(bx0 - tx0) <= 0.03 * w and abs(bx1 - tx1) <= 0.03 * w:
                span_h = by - ty
                if 0.035 * h <= span_h <= 0.85 * h:
                    best_j = j
        if best_j < 0:
            continue

        bx0, by, bx1 = full_rules[best_j]
        # Skip if already covered by an outer booktabs region
        if any(ux0 - 8 <= tx0 and ux1 + 8 >= tx1 and uy0 - 4 <= ty and uy1 + 4 >= by for ux0, uy0, ux1, uy1 in used_y_ranges):
            continue

        # Find header separator rule (y_mid) strictly between ty + 8 and by - 14
        mid_candidates: Dict[int, List[tuple[float, float, float]]] = {}
        for rx0, ry, rx1 in raw_rules:
            if ty + 8.0 <= ry <= by - 14.0 and rx0 >= tx0 - 8.0 and rx1 <= tx1 + 8.0:
                bucket = int(round(ry / 3.0))
                mid_candidates.setdefault(bucket, []).append((rx0, ry, rx1))

        y_mid = -1.0
        for bucket in sorted(mid_candidates.keys()):
            segs = mid_candidates[bucket]
            cov_x0 = min(s[0] for s in segs)
            cov_x1 = max(s[2] for s in segs)
            if (cov_x1 - cov_x0) >= 0.45 * tw:
                y_mid = sum(s[1] for s in segs) / len(segs)
                break

        if y_mid < 0:
            continue

        md_table, row_cnt = _reconstruct_booktabs_table(page, min(tx0, bx0), ty, max(tx1, bx1), by, y_mid)
        if not md_table:
            continue
        if page_num == 1:
            compact_hdr = re.sub(r"\s+", "", md_table[:180]).upper()
            if "ARTICLEINFO" in compact_hdr and "ABSTRACT" in compact_hdr:
                continue

        nx0 = round(max(0.0, min(1.0, min(tx0, bx0) / w)), 4)
        ny0 = round(max(0.0, min(1.0, ty / h)), 4)
        nx1 = round(max(0.0, min(1.0, max(tx1, bx1) / w)), 4)
        ny1 = round(max(0.0, min(1.0, by / h)), 4)
        used_y_ranges.append((min(tx0, bx0), ty, max(tx1, bx1), by))
        booktabs.append(
            {
                "page": page_num,
                "bbox": [nx0, ny0, nx1, ny1],
                "text": md_table,
                "is_table": True,
                "_row_count": row_cnt,
            }
        )

    return booktabs


def extract_page_tables(
    page: Any,
    page_num: int,
    w: float,
    h: float,
) -> List[Dict[str, Any]]:
    """
    Detect tables on a page and convert each into a single unified Markdown block.
    Combines PyMuPDF's `find_tables()` with a specialized three-line (booktabs)
    academic table reconstructor, preferring whichever yields cleaner row fidelity.
    """
    table_blocks: List[Dict[str, Any]] = []

    if hasattr(page, "find_tables"):
        try:
            found = page.find_tables()
        except Exception:
            found = None

        for tbl in getattr(found, "tables", []) if found else []:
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
            body_rows = max(0, len(md_table.splitlines()) - 2)
            table_blocks.append(
                {
                    "page": page_num,
                    "bbox": [nx0, ny0, nx1, ny1],
                    "text": md_table,
                    "is_table": True,
                    "_row_count": body_rows,
                }
            )

    # Supplement / upgrade with three-line (booktabs) academic table reconstruction
    booktabs_tables = _extract_booktabs_tables(page, page_num, w, h)
    for bt in booktabs_tables:
        overlapping_idx = [
            idx
            for idx, ft in enumerate(table_blocks)
            if max(
                bbox_overlap_ratio(bt["bbox"], ft["bbox"], pad=0.01),
                bbox_overlap_ratio(ft["bbox"], bt["bbox"], pad=0.01),
            )
            >= 0.45
        ]
        if not overlapping_idx:
            table_blocks.append(bt)
        else:
            # Prefer booktabs reconstruction when it recovers strictly more distinct rows
            existing_rows = max(table_blocks[idx].get("_row_count", 0) for idx in overlapping_idx)
            if bt.get("_row_count", 0) > existing_rows:
                for idx in reversed(overlapping_idx):
                    table_blocks.pop(idx)
                table_blocks.append(bt)

    for tb in table_blocks:
        tb.pop("_row_count", None)

    return table_blocks


_COPYRIGHT_FOOTER_RE = re.compile(
    r"(?:"
    r"^\d{4}-\d{3}[\dX]\s*/\s*©"
    r"|^\d{4}-\d{3}[\dX]/\$"
    r"|open\s+access\s+article\s+under\s+the\s+CC\b"
    r"|creativecommons\.org/licenses/"
    r"|(?:©|\(c\))\s*(?:19|20)\d{2}\s+(?:The\s+Author|Elsevier|Springer|Wiley|Taylor|ACS|RSC|IEEE|MDPI)"
    r"|Published\s+by\s+(?:Elsevier|Springer|Wiley|Taylor|MDPI|Nature|American\s+Chemical\s+Society)"
    r"|^doi:\s*10\.\d{4,9}/\S+$"
    r"|^https?://\S+$"
    r"|^ISSN\b"
    r"|Downloaded\s+from\s+https?://"
    r"|Available\s+online\s+at\s+"
    r")",
    re.IGNORECASE,
)


def _estimate_page_body_font_size(lines: Sequence[Dict[str, Any]]) -> float:
    """Estimate the dominant (char-weighted modal) body font size on a page."""
    counts: Dict[float, int] = {}
    for ln in lines:
        ny0 = ln["bbox"][1]
        if 0.10 <= ny0 <= 0.88:
            sz = round(float(ln.get("font_size", 0.0)), 1)
            if sz > 0:
                counts[sz] = counts.get(sz, 0) + len(ln.get("text", ""))
    if not counts:
        return 0.0
    return max(counts.items(), key=lambda kv: kv[1])[0]


def _is_attached_body_line(
    ln: Dict[str, Any],
    all_lines: Sequence[Dict[str, Any]],
    body_font_size: float,
    edge: str,
) -> bool:
    """
    Return True if a line sitting inside the top/bottom margin band is actually
    a contiguous body-text line (same font size as main body, normal intra-paragraph
    vertical spacing <= 0.012, and horizontally overlapping the adjacent body line)
    so compactly typeset journals (e.g. Elsevier/ACS/Wiley) never lose their last line.
    """
    if body_font_size <= 0:
        return False
    if abs(float(ln.get("font_size", 0.0)) - body_font_size) > 0.6:
        return False
    x0, y0, x1, y1 = ln["bbox"]
    if edge == "bottom" and y0 > 0.975:
        return False
    if edge == "top" and y1 < 0.025:
        return False

    for other in all_lines:
        if other is ln:
            continue
        if abs(float(other.get("font_size", 0.0)) - body_font_size) > 0.6:
            continue
        ox0, oy0, ox1, oy1 = other["bbox"]
        # Must overlap horizontally in the same column
        h_ov = min(x1, ox1) - max(x0, ox0)
        if h_ov <= 0.05:
            continue
        if edge == "bottom":
            gap = y0 - oy1
            if -0.004 <= gap <= 0.012 and oy0 < y0:
                return True
        elif edge == "top":
            gap = oy0 - y1
            if -0.004 <= gap <= 0.012 and oy1 > y1:
                return True
    return False


def is_header_or_footer(
    text: str,
    ny0: float,
    ny1: float,
    header_margin: float,
    footer_margin: float,
    *,
    is_attached_body: bool = False,
) -> bool:
    """Heuristically filter running headers, footers, copyright boilerplate, and page numbers."""
    # Pure page number near top or bottom
    if (ny0 < 0.10 or ny1 > 0.90) and re.fullmatch(
        r"[-–—\s]*(?:page\s*)?\d{1,4}[-–—\s]*", text, flags=re.IGNORECASE
    ):
        return True
    # Publisher copyright / CC license / DOI / ISSN boilerplate near bottom of page
    if ny0 >= 0.85 and len(text) < 260 and _COPYRIGHT_FOOTER_RE.search(text):
        return True
    # Never drop a contiguous body-text line that merely sits inside a tight margin
    if is_attached_body:
        return False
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


def _has_column_edge_between(
    left_x1: float,
    right_x0: float,
    y_mid: float,
    all_lines: List[Dict[str, Any]],
) -> bool:
    """
    Detect whether the horizontal gap [left_x1, right_x0] crosses a true multi-line
    column gutter: multiple nearby lines lie strictly to the left of `right_x0 - 0.01`,
    multiple nearby lines start near `right_x0`, and no nearby body line crosses that gutter.
    """
    left_side = 0
    right_aligned = 0
    gutter_x = right_x0 - 0.008
    for ln in all_lines:
        ly0, ly1 = ln["bbox"][1], ln["bbox"][3]
        ly_mid = (ly0 + ly1) / 2.0
        if abs(ly_mid - y_mid) < 0.004 or abs(ly_mid - y_mid) > 0.30:
            continue
        # A line crossing right through the candidate gutter means it's not a column split
        if ln["bbox"][0] < left_x1 - 0.01 and ln["bbox"][2] > right_x0 + 0.01:
            return False
        if ln["bbox"][2] <= gutter_x:
            left_side += 1
        if abs(ln["bbox"][0] - right_x0) <= 0.018:
            right_aligned += 1
        if left_side >= 2 and right_aligned >= 2:
            return True
    return False


def coalesce_same_line_fragments(page_lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Reassemble horizontally fragmented pieces that sit on the exact same baseline
    (e.g. heavily justified Elsevier copyright lines or split inline spans)
    without chaining vertically staggered lines or merging across column gutters.
    """
    if len(page_lines) <= 1:
        return list(page_lines)

    # Sort top-to-bottom (bucketing same-baseline fragments within ~0.004 height) then left-to-right
    sorted_lines = sorted(
        page_lines,
        key=lambda ln: (round(((ln["bbox"][1] + ln["bbox"][3]) / 2.0) / 0.004), ln["bbox"][0]),
    )
    merged: List[Dict[str, Any]] = []

    for ln in sorted_lines:
        ly0, ly1 = ln["bbox"][1], ln["bbox"][3]
        lh = max(1e-5, ly1 - ly0)
        ly_mid = (ly0 + ly1) / 2.0

        # Search recent merged lines for an exact same-baseline left neighbor
        target_prev: Optional[Dict[str, Any]] = None
        best_h_gap = 1e9
        for prev in reversed(merged[-12:]):
            py0, py1 = prev["bbox"][1], prev["bbox"][3]
            ph = max(1e-5, py1 - py0)
            py_mid = (py0 + py1) / 2.0

            # Strict same-baseline check (prevents chaining vertically staggered columns)
            if abs(ly_mid - py_mid) > 0.35 * min(lh, ph):
                continue
            v_ov = min(ly1, py1) - max(ly0, py0)
            if v_ov / min(lh, ph) < 0.65:
                continue

            # Must be horizontally to the right (never merge vertically stacked lines!)
            h_gap = ln["bbox"][0] - prev["bbox"][2]
            if h_gap < -0.004:
                continue

            font_diff = abs(ln["font_size"] - prev["font_size"])
            if font_diff > 1.8:
                continue

            # Allow short hanging-indent list markers like "(a)", "(c)", "1.", "•" to coalesce with their body line
            prev_w = prev["bbox"][2] - prev["bbox"][0]
            is_list_marker = (
                prev_w <= 0.065
                and len(prev["text"]) <= 8
                and bool(re.fullmatch(r"(?:\(?[a-zA-Z0-9ivxIVX]{1,4}[.)]|[•●▪■◦\-–*])", prev["text"].strip()))
            )

            # Wider gap tolerance only in bottom copyright/footer zone (y >= 0.90) or top header (y <= 0.08)
            in_extreme_margin = py0 >= 0.90 or py1 <= 0.08
            max_gap = 0.095 if in_extreme_margin else (0.055 if is_list_marker else 0.040)
            if h_gap > max_gap:
                continue

            if h_gap > 0.014 and not is_list_marker:
                # Never merge across bold/non-bold boundary with wide gap (e.g. left heading + right body)
                if prev["is_bold"] != ln["is_bold"]:
                    continue
                # Never merge two wide column-body lines across a wide gap
                ln_w = ln["bbox"][2] - ln["bbox"][0]
                if not in_extreme_margin and (prev_w > 0.25 and ln_w > 0.25):
                    continue
                if _has_column_edge_between(prev["bbox"][2], ln["bbox"][0], py_mid, sorted_lines):
                    continue

            if h_gap < best_h_gap:
                best_h_gap = h_gap
                target_prev = prev

        if target_prev is not None:
            prev_len = max(1, len(target_prev["text"]))
            frag_len = max(1, len(ln["text"]))
            target_prev["text"] = f"{target_prev['text']} {ln['text']}".strip()
            target_prev["bbox"] = [
                round(min(target_prev["bbox"][0], ln["bbox"][0]), 4),
                round(min(target_prev["bbox"][1], ln["bbox"][1]), 4),
                round(max(target_prev["bbox"][2], ln["bbox"][2]), 4),
                round(max(target_prev["bbox"][3], ln["bbox"][3]), 4),
            ]
            target_prev["font_size"] = round(
                (target_prev["font_size"] * prev_len + ln["font_size"] * frag_len) / (prev_len + frag_len),
                1,
            )
            target_prev["is_bold"] = target_prev["is_bold"] and ln["is_bold"]
            target_prev["force_full_width"] = target_prev.get("force_full_width", False) or ln.get("force_full_width", False)
        else:
            merged.append(dict(ln))

    return merged


def detect_horizontal_dividers(page: Any, w: float, h: float) -> List[tuple[float, float, float]]:
    """
    Detect wide horizontal rules or section separator edges from vector drawings.
    Returns list of (ny, nx0, nx1) in normalized coordinates.
    """
    if not hasattr(page, "get_drawings"):
        return []
    dividers: List[tuple[float, float, float]] = []
    try:
        drawings = page.get_drawings()
    except Exception:
        return []

    for d in drawings:
        rect = d.get("rect")
        if rect is None:
            continue
        rx0, ry0, rx1, ry1 = rect.x0 / w, rect.y0 / h, rect.x1 / w, rect.y1 / h
        rw = rx1 - rx0
        rh = ry1 - ry0
        if rw < 0.35:
            continue
        # Thin horizontal line
        if rh <= 0.008:
            ny = round((ry0 + ry1) / 2.0, 4)
            if 0.05 <= ny <= 0.95:
                dividers.append((ny, round(rx0, 4), round(rx1, 4)))
        # Wide shaded banner/footer card box: its top edge acts as a structural band separator
        elif rw >= 0.65 and rh >= 0.05 and d.get("fill") is not None:
            ny_top = round(ry0, 4)
            if 0.08 <= ny_top <= 0.92:
                dividers.append((ny_top, round(rx0, 4), round(rx1, 4)))
    return dividers


def _project_and_split_x(
    items: List[Dict[str, Any]],
    min_gutter: float = 0.016,
) -> List[List[Dict[str, Any]]]:
    """Project items onto X-axis and split at vertical whitespace gutters >= min_gutter."""
    if len(items) <= 1:
        return [items]
    by_x = sorted(items, key=lambda b: (b["bbox"][0], b["bbox"][2]))
    groups: List[List[Dict[str, Any]]] = [[by_x[0]]]
    cur_max_x = by_x[0]["bbox"][2]
    for blk in by_x[1:]:
        if blk["bbox"][0] - cur_max_x >= min_gutter:
            groups.append([blk])
            cur_max_x = blk["bbox"][2]
        else:
            groups[-1].append(blk)
            if blk["bbox"][2] > cur_max_x:
                cur_max_x = blk["bbox"][2]
    return groups


def _project_and_split_y(
    items: List[Dict[str, Any]],
    min_gap: float = 0.018,
    dividers: Sequence[tuple[float, float, float]] = (),
) -> List[List[Dict[str, Any]]]:
    """Project items onto Y-axis and split at horizontal whitespace bands >= min_gap or divider rules."""
    if len(items) <= 1:
        return [items]
    reg_x0 = min(b["bbox"][0] for b in items)
    reg_x1 = max(b["bbox"][2] for b in items)
    reg_w = max(0.05, reg_x1 - reg_x0)

    # Filter dividers that span at least 55% of this region's width
    active_divs = [
        dy for (dy, dx0, dx1) in dividers
        if (min(dx1, reg_x1) - max(dx0, reg_x0)) / reg_w >= 0.55
    ]

    by_y = sorted(items, key=lambda b: (b["bbox"][1], b["bbox"][3]))
    groups: List[List[Dict[str, Any]]] = [[by_y[0]]]
    cur_max_y = by_y[0]["bbox"][3]
    for blk in by_y[1:]:
        gap = blk["bbox"][1] - cur_max_y
        has_div = gap >= 0.004 and any(cur_max_y - 0.004 <= dy <= blk["bbox"][1] + 0.004 for dy in active_divs)
        if gap >= min_gap or has_div:
            groups.append([blk])
            cur_max_y = blk["bbox"][3]
        else:
            groups[-1].append(blk)
            if blk["bbox"][3] > cur_max_y:
                cur_max_y = blk["bbox"][3]
    return groups


def _has_vertical_overlap_across_groups(x_groups: List[List[Dict[str, Any]]]) -> bool:
    """Return True if at least two X-projection groups share overlapping Y-spans (true side-by-side columns)."""
    if len(x_groups) < 2:
        return False
    spans = [
        (min(b["bbox"][1] for b in g), max(b["bbox"][3] for b in g))
        for g in x_groups
    ]
    for i in range(len(spans)):
        for j in range(i + 1, len(spans)):
            if min(spans[i][1], spans[j][1]) - max(spans[i][0], spans[j][0]) > 0.002:
                return True
    return False


def _coalesce_compatible_y_bands(
    y_groups: List[List[Dict[str, Any]]],
    min_x_gutter: float,
) -> List[List[Dict[str, Any]]]:
    """
    Re-merge adjacent Y-bands that should NOT be horizontally sliced apart:
      1. Consecutive single-column bands (so isolating one multi-column band
         never shatters adjacent single-column paragraphs into separate `_col_id`s).
      2. Consecutive multi-column bands that share a compatible vertical X-gutter
         (so a coincident section/paragraph gap in both columns never slices a
         two-column page horizontally into top-half vs. bottom-half reading order).
    """
    coalesced: List[List[Dict[str, Any]]] = []
    for g in y_groups:
        g_is_multi = _has_vertical_overlap_across_groups(
            _project_and_split_x(g, min_gutter=min_x_gutter)
        )
        if not coalesced:
            coalesced.append(list(g))
            continue

        prev = coalesced[-1]
        prev_is_multi = _has_vertical_overlap_across_groups(
            _project_and_split_x(prev, min_gutter=min_x_gutter)
        )
        if not prev_is_multi and not g_is_multi:
            prev.extend(g)
        elif prev_is_multi and g_is_multi:
            # Merge back if the combined union still splits cleanly across a shared X-gutter
            combined = prev + g
            if _has_vertical_overlap_across_groups(
                _project_and_split_x(combined, min_gutter=min_x_gutter)
            ):
                prev.extend(g)
            else:
                coalesced.append(list(g))
        else:
            coalesced.append(list(g))
    return coalesced


def sort_blocks_xy_cut(
    blocks: List[Dict[str, Any]],
    dividers: Sequence[tuple[float, float, float]] = (),
    min_x_gutter: float = 0.016,
) -> List[Dict[str, Any]]:
    """
    Universal N-column reading-order segmentation using Recursive XY-Cut:
      1. Major horizontal band breaks (wide divider rules or large whitespace >= 0.045)
         separate structurally distinct bands (e.g. title, multi-col body, bottom cards).
      2. Vertical projection (X-Cut) splits any number of columns (1, 2, 3, N) left-to-right,
         including asymmetric sidebar + wide-column bands.
      3. When full-width elements bridge across columns, progressive Y-Cut isolates them
         so multi-column bands above/below still split cleanly.
    Assigns each leaf column a unique `_col_id` to prevent cross-column paragraph merging.
    """
    if not blocks:
        return []

    ordered: List[Dict[str, Any]] = []
    col_counter = [0]

    def _recurse(items: List[Dict[str, Any]], depth: int = 0) -> None:
        if not items:
            return
        if len(items) == 1 or depth >= 12:
            cid = f"c{col_counter[0]}"
            col_counter[0] += 1
            leaf = sorted(items, key=lambda b: (round(b["bbox"][1], 4), b["bbox"][0]))
            for blk in leaf:
                blk["_col_id"] = cid
            ordered.extend(leaf)
            return

        # 1. Major horizontal band separation (divider line or large vertical gap >= 0.045)
        major_y = _project_and_split_y(items, min_gap=0.045, dividers=dividers)
        if len(major_y) > 1:
            for band in major_y:
                _recurse(band, depth + 1)
            return

        # 2. Vertical projection (X-Cut) for arbitrary N columns (must overlap vertically)
        x_groups = _project_and_split_x(items, min_gutter=min_x_gutter)
        if _has_vertical_overlap_across_groups(x_groups):
            for col in x_groups:
                _recurse(col, depth + 1)
            return

        # 3. Isolate full-width or centered center-crossing bridging elements (e.g., running
        #    header, title, or wide Fig./Table caption spanning above/below a multi-column region).
        #    Only trigger when at least one contiguous non-bridge band actually contains true
        #    side-by-side columns, and keep consecutive compatible bands grouped together.
        reg_x0 = min(b["bbox"][0] for b in items)
        reg_x1 = max(b["bbox"][2] for b in items)
        reg_w = max(0.05, reg_x1 - reg_x0)
        reg_mid = (reg_x0 + reg_x1) / 2.0
        bridges: List[Dict[str, Any]] = []
        for b in items:
            bx0, by0, bx1, by1 = b["bbox"]
            bw = bx1 - bx0
            crosses_mid = bx0 < (reg_mid - 0.02) and bx1 > (reg_mid + 0.02)
            if not (b.get("force_full_width") or bw >= 0.58 * reg_w or crosses_mid):
                continue
            has_side_neighbor = any(
                other is not b
                and (min(by1, other["bbox"][3]) - max(by0, other["bbox"][1])) > 0.002
                and (other["bbox"][2] <= bx0 - 0.012 or other["bbox"][0] >= bx1 + 0.012)
                for other in items
            )
            if not has_side_neighbor:
                bridges.append(b)

        if bridges and len(bridges) < len(items):
            bridge_ids = {id(b) for b in bridges}
            by_y = sorted(items, key=lambda b: (b["bbox"][1], b["bbox"][0]))
            # Partition into alternating contiguous bridge vs. non-bridge bands
            segments: List[tuple[bool, List[Dict[str, Any]]]] = []
            for blk in by_y:
                is_br = id(blk) in bridge_ids
                if segments and segments[-1][0] == is_br:
                    segments[-1][1].append(blk)
                else:
                    segments.append((is_br, [blk]))

            has_true_multicol_band = any(
                (not is_br)
                and _has_vertical_overlap_across_groups(
                    _project_and_split_x(seg, min_gutter=min_x_gutter)
                )
                for is_br, seg in segments
            )
            if has_true_multicol_band:
                final_bands = _coalesce_compatible_y_bands(
                    [seg for _, seg in segments],
                    min_x_gutter=min_x_gutter,
                )
                if len(final_bands) > 1:
                    for band in final_bands:
                        _recurse(band, depth + 1)
                    return

        # 4. Progressive Y-Cut fallback (e.g., asymmetric sidebar+Abstract band directly above
        #    symmetric 2-column body with no shared full-height X-gutter).
        for y_thresh in (0.018, 0.010, 0.004, 0.0005):
            y_groups = _project_and_split_y(items, min_gap=y_thresh, dividers=())
            if len(y_groups) > 1:
                if any(
                    _has_vertical_overlap_across_groups(
                        _project_and_split_x(g, min_gutter=min_x_gutter)
                    )
                    for g in y_groups
                ):
                    final_bands = _coalesce_compatible_y_bands(
                        y_groups,
                        min_x_gutter=min_x_gutter,
                    )
                    if len(final_bands) > 1:
                        for band in final_bands:
                            _recurse(band, depth + 1)
                        return

        # Leaf single column
        cid = f"c{col_counter[0]}"
        col_counter[0] += 1
        leaf = sorted(items, key=lambda b: (round(b["bbox"][1], 4), b["bbox"][0]))
        for blk in leaf:
            blk["_col_id"] = cid
        ordered.extend(leaf)

    _recurse(blocks, 0)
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
    if re.search(r"[A-Za-z][-\u2010\u2011]$", prev_text) and re.match(r"^[a-z]", curr_text):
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
    r"^(?:(?:Abstract|Highlights|Introduction|Conclusions?|Declarations?|Acknowledgments?|"
    r"Data\s+availability(?:\s+statement)?|References)\b|(?:Figures?|Tables?)\s*$)",
    re.IGNORECASE,
)
_NUMBERED_HEADING_RE = re.compile(r"^\d+(?:\.\d+)*\.?\s+[A-Z]")
_CAPTION_RE = re.compile(r"^(?:Table|Tab\.|Figure|Fig\.)\s+\d+\b", re.IGNORECASE)
_LIST_ITEM_RE = re.compile(r"^(?:[•●▪■◦\-–*]|\d{1,3}\.|\([a-zA-Z0-9]{1,3}\))\s+")
_SENTENCE_END_CHARS = (".", "?", "!", ":", ")", '"', "”", "’", "]")
_SENTENCE_END_RE = re.compile(r'[.?!:)"”’\]]\s*(?:\d+(?:\s*[,–\-]\s*\d+)*)?$')


def _column_side(blk: Dict[str, Any]) -> str:
    if "_col_id" in blk:
        return blk["_col_id"]
    nx0, _, nx1, _ = blk["bbox"]
    if blk.get("force_full_width") or is_full_width(nx0, nx1):
        return "full"
    return "left" if ((nx0 + nx1) / 2.0) < 0.5 else "right"


def _compute_column_stats(
    ordered_items: List[Dict[str, Any]],
    fallback_gap: float,
) -> Dict[str, Dict[str, float]]:
    """
    Compute per-column geometric baselines (left margin, right margin, width, intra-paragraph gap)
    so indentation and short-last-line paragraph breaks work accurately in any column layout.
    """
    by_col: Dict[str, List[Dict[str, Any]]] = {}
    for item in ordered_items:
        if item.get("is_table"):
            continue
        cid = _column_side(item)
        by_col.setdefault(cid, []).append(item)

    stats: Dict[str, Dict[str, float]] = {}
    for cid, items in by_col.items():
        x0s = sorted(it["bbox"][0] for it in items)
        x1s = sorted(it["bbox"][2] for it in items)
        # 15th percentile of x0 avoids indented first lines; 85th percentile of x1 avoids short last lines
        left_x = x0s[min(len(x0s) - 1, max(0, int(len(x0s) * 0.15)))]
        right_x = x1s[min(len(x1s) - 1, int(len(x1s) * 0.85))]
        col_gap = estimate_typical_line_gap(items) if len(items) >= 3 else fallback_gap
        stats[cid] = {
            "left_x": left_x,
            "right_x": right_x,
            "width": max(0.05, right_x - left_x),
            "line_gap": col_gap,
            "line_count": float(len(items)),
        }
    return stats


def should_merge_lines(
    prev: Dict[str, Any],
    curr: Dict[str, Any],
    gap_threshold: float,
    col_stats: Optional[Dict[str, float]] = None,
    max_block_chars: int = 1400,
) -> bool:
    """Decide whether `curr` line belongs to the same paragraph as `prev` block."""
    if prev.get("is_table") or curr.get("is_table"):
        return False
    if prev.get("is_figure_text") or curr.get("is_figure_text"):
        return False

    if prev["_col_id"] != curr["_col_id"]:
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
    ends_sentence = p_last_text.endswith(_SENTENCE_END_CHARS) or bool(
        _SENTENCE_END_RE.search(p_last_text)
    )

    # Never merge into or out of explicit headings or captions
    if _HEADING_RE.match(c_text) and len(c_text) < 80:
        return False
    if _HEADING_RE.match(prev["text"]) and len(prev["text"]) < 80:
        return False
    if _NUMBERED_HEADING_RE.match(c_text) and len(c_text) < 90 and (
        curr["is_bold"] or curr["font_size"] >= prev["_last_font_size"]
    ):
        # Distinguish numbered references (contain year / comma / short author list) from section headings
        if not re.search(r"\b(?:19|20)\d{2}\b", c_text) and ends_sentence:
            return False
    if _CAPTION_RE.match(c_text) and ends_sentence:
        return False

    col_left_x = col_stats["left_x"] if col_stats else prev["_min_nx0"]
    col_right_x = col_stats["right_x"] if col_stats else prev["bbox"][2]
    col_width = col_stats["width"] if col_stats else max(0.05, col_right_x - col_left_x)
    indent_base = min(col_left_x, prev["_min_nx0"])

    # Bullet / numbered list / hanging-indent reference item boundary
    if _LIST_ITEM_RE.match(c_text):
        if abs(c_bbox[0] - indent_base) > 0.010 or re.match(r"^\d{1,3}\.\s+", c_text):
            return False

    # First-line paragraph indentation (compared against true column left margin, not previous first line!)
    indent_thresh = max(0.008, 0.018 * col_width)
    if (c_bbox[0] - indent_base) > indent_thresh and ends_sentence:
        return False

    # Short last line signal (unindented paragraphs ending well before column right margin)
    if ends_sentence and col_width >= 0.15:
        right_shortfall = col_right_x - prev["_last_nx1"]
        if right_shortfall > max(0.055, 0.14 * col_width):
            # Guard against narrow centered titles or equations; ensure first word of curr would easily fit
            first_word = c_text.split(" ", 1)[0]
            est_char_w = max(0.004, (c_bbox[2] - c_bbox[0]) / max(1, len(c_text)))
            if len(first_word) * est_char_w < right_shortfall * 0.85:
                return False

    # Soft readability cap: split genuinely gigantic single paragraphs at clean sentence-end lines
    if max_block_chars > 0 and len(prev["text"]) >= max_block_chars and ends_sentence:
        return False

    return True


def merge_ordered_lines(
    ordered_items: List[Dict[str, Any]],
    typical_gap: float,
    max_block_chars: int = 1400,
) -> List[Dict[str, Any]]:
    """Merge consecutive lines into coherent paragraph blocks while preserving reading order."""
    merged: List[Dict[str, Any]] = []
    all_col_stats = _compute_column_stats(ordered_items, typical_gap)

    for item in ordered_items:
        item_side = _column_side(item)
        if item.get("is_table") or item.get("is_figure_text"):
            merged.append(item)
            continue

        cstats = all_col_stats.get(item_side)
        line_h = max(0.008, item["bbox"][3] - item["bbox"][1])
        if cstats and cstats.get("line_count", 0) >= 4:
            col_gap = cstats["line_gap"]
            gap_threshold = min(0.42 * line_h, max(col_gap * 1.6, col_gap + 0.0035))
        else:
            gap_threshold = max(typical_gap * 1.45, 0.36 * line_h)

        if merged and should_merge_lines(
            merged[-1],
            {**item, "_col_id": item_side},
            gap_threshold,
            col_stats=cstats,
            max_block_chars=max_block_chars,
        ):
            prev = merged[-1]
            prev["text"] = join_line_texts(prev["text"], item["text"])
            prev["bbox"] = [
                round(min(prev["bbox"][0], item["bbox"][0]), 4),
                round(min(prev["bbox"][1], item["bbox"][1]), 4),
                round(max(prev["bbox"][2], item["bbox"][2]), 4),
                round(max(prev["bbox"][3], item["bbox"][3]), 4),
            ]
            prev["_min_nx0"] = min(prev["_min_nx0"], item["bbox"][0])
            prev["_last_nx1"] = item["bbox"][2]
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
                    "_col_id": item_side,
                    "_first_nx0": item["bbox"][0],
                    "_min_nx0": item["bbox"][0],
                    "_last_nx1": item["bbox"][2],
                    "_last_ny1": item["bbox"][3],
                    "_last_text": item["text"],
                    "_last_font_size": item["font_size"],
                    "_last_is_bold": item["is_bold"],
                }
            )

    return merged


_FIGURE_NOISE_RE = re.compile(
    r"^(?:"
    r"[\d.,\-–+/%°×·=<>≤≥±()\[\]\s]+"
    r"|[A-Za-z]\d?[.)]?"
    r"|\([a-zA-Z0-9]{1,2}\)"
    r"|(?:wt\.?|vol\.?|mol\.?|ppm|ppb|mg|kg|g|mL|L|min|h|s|K|°C|bar|MPa|kPa|nm|µm|mm|cm|m|eV|kJ|MJ|GW|MW|kW|Hz|a\.u\.|cps)"
    r"(?:\s*/\s*[A-Za-z0-9°µ\-–^]+)?"
    r")$",
    re.IGNORECASE,
)


def _is_figure_noise(text: str) -> bool:
    """Return True for pure axis ticks, panel letters, or standalone units inside figures."""
    s = text.strip()
    if not s:
        return True
    if _FIGURE_NOISE_RE.fullmatch(s):
        return True
    # Fewer than 3 alphabetic characters (e.g. "T1", "10%", "C4")
    if len(re.findall(r"[A-Za-z]", s)) < 3:
        return True
    return False


def detect_figure_regions(
    page: Any,
    w: float,
    h: float,
    table_blocks: Sequence[Dict[str, Any]] = (),
) -> List[List[float]]:
    """
    Detect non-background raster image regions (normalized bboxes) that represent
    embedded figures/charts, excluding detected tables and tiny icons/logos.
    """
    regions: List[List[float]] = []
    if not hasattr(page, "get_images") or not hasattr(page, "get_image_rects"):
        return regions

    try:
        images = page.get_images(full=True)
    except Exception:
        return regions

    seen_xrefs: set[int] = set()
    for img in images:
        xref = img[0]
        if xref in seen_xrefs:
            continue
        seen_xrefs.add(xref)
        try:
            rects = page.get_image_rects(xref)
        except Exception:
            continue
        for r in rects:
            nx0 = round(max(0.0, min(1.0, r.x0 / w)), 4)
            ny0 = round(max(0.0, min(1.0, r.y0 / h)), 4)
            nx1 = round(max(0.0, min(1.0, r.x1 / w)), 4)
            ny1 = round(max(0.0, min(1.0, r.y1 / h)), 4)
            rw, rh = nx1 - nx0, ny1 - ny0
            area = rw * rh
            if rw < 0.12 or rh < 0.08 or area < 0.015 or area > 0.72:
                continue
            if ny0 < 0.05 and rh < 0.14:
                continue  # Likely a top slide/report logo banner
            bbox = [nx0, ny0, nx1, ny1]
            if any(bbox_overlap_ratio(bbox, tb["bbox"]) >= 0.4 for tb in table_blocks):
                continue
            regions.append(bbox)

    return regions


def _header_fingerprint(text: str) -> str:
    """Normalize header/footer/nav text by stripping standalone page numbers and extra whitespace."""
    cleaned = re.sub(r"\b(?:page\s*)?\d{1,4}\b", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
    return cleaned


def deduplicate_repeated_headers_footers(
    pages_merged: List[tuple[int, List[Dict[str, Any]]]],
) -> List[tuple[int, List[Dict[str, Any]]]]:
    """
    Detect running headers, footers, or slide navigation bars repeated across pages
    in the top (ny1 <= 0.14) or bottom (ny0 >= 0.88) margin bands.
    Keeps the FIRST occurrence (so it gets translated once) and filters subsequent repeats.
    """
    total_pages = len(pages_merged)
    if total_pages < 2:
        return pages_merged

    min_repeats = 2 if total_pages <= 3 else max(3, int(total_pages * 0.28))

    # Count distinct pages per (band, fingerprint)
    fp_pages: Dict[tuple[str, str], set[int]] = {}
    for page_num, blks in pages_merged:
        for blk in blks:
            if blk.get("is_table") or blk.get("is_figure_text"):
                continue
            txt = blk["text"].strip()
            if not txt or len(txt) > 180:
                continue
            if _HEADING_RE.match(txt) or _CAPTION_RE.match(txt):
                continue
            ny0, ny1 = blk["bbox"][1], blk["bbox"][3]
            band = "top" if ny1 <= 0.14 else ("bot" if ny0 >= 0.88 else "")
            if not band:
                continue
            fp = _header_fingerprint(txt)
            if len(fp) < 3:
                continue
            fp_pages.setdefault((band, fp), set()).add(page_num)

    repeated_keys = {k for k, pgs in fp_pages.items() if len(pgs) >= min_repeats}
    if not repeated_keys:
        return pages_merged

    seen_first: set[tuple[str, str]] = set()
    filtered_pages: List[tuple[int, List[Dict[str, Any]]]] = []
    for page_num, blks in pages_merged:
        kept: List[Dict[str, Any]] = []
        for blk in blks:
            ny0, ny1 = blk["bbox"][1], blk["bbox"][3]
            band = "top" if ny1 <= 0.14 else ("bot" if ny0 >= 0.88 else "")
            if band and not blk.get("is_table") and not blk.get("is_figure_text"):
                key = (band, _header_fingerprint(blk["text"]))
                if key in repeated_keys:
                    if key in seen_first:
                        continue  # Drop subsequent duplicate
                    seen_first.add(key)
            kept.append(blk)
        filtered_pages.append((page_num, kept))
    return filtered_pages


_NON_BODY_SKIP_RE = re.compile(
    r"^(?:(?:Table|Tab\.|Figure|Fig\.)\s+\d+\b|https?://|doi:|©)",
    re.IGNORECASE,
)


def _is_intervening_non_body(blk: Dict[str, Any]) -> bool:
    """Return True if a block is a caption, table, figure label, or margin footer that can sit between split halves of a sentence."""
    if blk.get("is_table") or blk.get("is_figure_text"):
        return True
    txt = blk["text"].strip()
    if _NON_BODY_SKIP_RE.match(txt):
        return True
    # Short bottom-margin footer (e.g. first-occurrence HQ address)
    if blk["bbox"][1] >= 0.88 and len(txt) < 160:
        return True
    return False


def link_continuation_blocks(blocks: List[Dict[str, Any]]) -> None:
    """
    Detect sentences split across a column break or page break while keeping
    each block's original page and bbox intact. Marks `continues_to` / `continued_from`
    so the translator can merge-translate them seamlessly and split back.
    """
    n = len(blocks)
    for i in range(n - 1):
        prev = blocks[i]
        if prev.get("is_table") or prev.get("is_figure_text") or prev.get("continues_to"):
            continue
        p_txt = prev["text"].strip()
        if len(p_txt) < 40:
            continue
        if _HEADING_RE.match(p_txt) or _CAPTION_RE.match(p_txt) or _NUMBERED_HEADING_RE.match(p_txt):
            continue
        # Must NOT end with strong sentence-ending punctuation
        if p_txt.endswith((".", "?", "!", ":", '"', "”")):
            continue

        # Look ahead up to 3 positions, skipping intervening captions/tables/footers
        for j in range(i + 1, min(n, i + 4)):
            curr = blocks[j]
            if _is_intervening_non_body(curr):
                continue
            if curr.get("continued_from"):
                break
            c_txt = curr["text"].strip()
            if len(c_txt) < 20:
                break
            if _HEADING_RE.match(c_txt) or _CAPTION_RE.match(c_txt) or _NUMBERED_HEADING_RE.match(c_txt):
                break
            # Must cross a column or page boundary
            same_page = curr["page"] == prev["page"]
            next_page = curr["page"] == prev["page"] + 1
            if not (same_page or next_page):
                break
            if same_page and curr.get("_col_id") == prev.get("_col_id"):
                break
            # Strong continuation signal: curr starts lowercase, OR prev ends with open comma/semicolon/paren/hyphen
            starts_lower = bool(re.match(r"^[a-z]", c_txt))
            open_punct = bool(re.search(r"[,;(\-\u2010\u2011]$", p_txt))
            if starts_lower or open_punct:
                prev["continues_to"] = curr["id"]
                curr["continued_from"] = prev["id"]
            break


def extract_pdf_blocks(
    pdf_path: Path,
    header_margin: float = 0.062,
    footer_margin: float = 0.935,
    min_chars: int = 2,
    detect_tables: bool = True,
    max_block_chars: int = 1400,
    skip_figure_text: bool = False,
    deduplicate_headers: bool = True,
    link_continuations: bool = True,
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
            dividers = detect_horizontal_dividers(page, w, h)
            figure_regions = detect_figure_regions(page, w, h, table_blocks=table_blocks)

            text_dict = page.get_text("dict")
            raw_lines: List[Dict[str, Any]] = []

            for rb in text_dict.get("blocks", []):
                if rb.get("type", 0) != 0:  # 0 = text, 1 = image
                    continue
                for line in rb.get("lines", []):
                    style = get_line_style(line)
                    text = clean_block_text(style["raw_text"])
                    if not text:
                        continue

                    x0, y0, x1, y1 = line["bbox"]
                    nx0 = round(max(0.0, min(1.0, x0 / w)), 4)
                    ny0 = round(max(0.0, min(1.0, y0 / h)), 4)
                    nx1 = round(max(0.0, min(1.0, x1 / w)), 4)
                    ny1 = round(max(0.0, min(1.0, y1 / h)), 4)
                    bbox = [nx0, ny0, nx1, ny1]

                    # Skip text lines already absorbed into a detected table
                    if any(bbox_overlap_ratio(bbox, tb["bbox"]) >= 0.4 for tb in table_blocks):
                        continue

                    # Keep a "Table N" caption attached as full-width right above a full-width table
                    force_full_width = False
                    if full_width_tables and re.match(r"^(?:Table|Tab\.)\s+\d+", text, flags=re.IGNORECASE):
                        if any(0.0 <= (tb["bbox"][1] - ny1) <= 0.045 for tb in full_width_tables):
                            force_full_width = True

                    raw_lines.append(
                        {
                            "page": page_num,
                            "bbox": bbox,
                            "text": text,
                            "font_size": style["font_size"],
                            "is_bold": style["is_bold"],
                            "force_full_width": force_full_width,
                        }
                    )

            # Reassemble horizontally fragmented lines (e.g. wide-spaced justified footers) BEFORE filtering
            coalesced_lines = coalesce_same_line_fragments(raw_lines)
            body_font_size = _estimate_page_body_font_size(coalesced_lines)
            page_lines: List[Dict[str, Any]] = []
            fig_buckets: Dict[int, List[Dict[str, Any]]] = {}

            for ln in coalesced_lines:
                if len(ln["text"]) < min_chars:
                    continue
                ny0, ny1 = ln["bbox"][1], ln["bbox"][3]
                attached_body = False
                if ny0 >= footer_margin:
                    attached_body = _is_attached_body_line(ln, coalesced_lines, body_font_size, "bottom")
                elif ny1 <= header_margin:
                    attached_body = _is_attached_body_line(ln, coalesced_lines, body_font_size, "top")
                if is_header_or_footer(
                    ln["text"], ny0, ny1, header_margin, footer_margin, is_attached_body=attached_body
                ):
                    continue

                # Detect text lying inside an embedded figure image (never touch captions)
                fig_idx = -1
                if figure_regions and not _CAPTION_RE.match(ln["text"]):
                    for fi, fbox in enumerate(figure_regions):
                        if bbox_overlap_ratio(ln["bbox"], fbox, pad=0.002) >= 0.65:
                            fig_idx = fi
                            break
                if fig_idx >= 0:
                    if not skip_figure_text and not _is_figure_noise(ln["text"]):
                        fig_buckets.setdefault(fig_idx, []).append(ln)
                    continue

                page_lines.append(ln)

            # Consolidate meaningful in-figure labels into one clearly tagged block per figure
            figure_text_blocks: List[Dict[str, Any]] = []
            for fi, flines in sorted(fig_buckets.items()):
                flines.sort(key=lambda it: (round(it["bbox"][1], 3), it["bbox"][0]))
                joined_fig = " | ".join(it["text"] for it in flines)
                if len(joined_fig) < min_chars:
                    continue
                figure_text_blocks.append(
                    {
                        "page": page_num,
                        "bbox": list(figure_regions[fi]),
                        "text": joined_fig,
                        "font_size": flines[0]["font_size"],
                        "is_bold": False,
                        "is_figure_text": True,
                    }
                )

            ordered_items = sort_blocks_xy_cut(
                page_lines + table_blocks + figure_text_blocks,
                dividers=dividers,
            )
            pages_ordered.append((page_num, ordered_items))
            all_text_lines.extend(ordered_items)

        typical_gap = estimate_typical_line_gap(all_text_lines)

        pages_merged: List[tuple[int, List[Dict[str, Any]]]] = []
        for page_num, ordered_items in pages_ordered:
            merged_blocks = merge_ordered_lines(
                ordered_items,
                typical_gap,
                max_block_chars=max_block_chars,
            )
            pages_merged.append((page_num, merged_blocks))

        if deduplicate_headers:
            pages_merged = deduplicate_repeated_headers_footers(pages_merged)

        for page_num, merged_blocks in pages_merged:
            for idx, blk in enumerate(merged_blocks, start=1):
                blk_id = f"p{page_num}_b{idx}"
                entry: Dict[str, Any] = {
                    "id": blk_id,
                    "page": page_num,
                    "bbox": blk["bbox"],
                    "text": blk["text"],
                    "_col_id": blk.get("_col_id", ""),
                }
                if blk.get("is_table"):
                    entry["is_table"] = True
                if blk.get("is_figure_text"):
                    entry["is_figure_text"] = True
                all_blocks.append(entry)

        if link_continuations:
            link_continuation_blocks(all_blocks)

        # Strip internal-only `_col_id` before returning clean public block dicts
        for blk in all_blocks:
            blk.pop("_col_id", None)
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
        body = blk["text"]
        if blk.get("is_figure_text"):
            body = f"> **[圖內標註]** {body}"
        lines.append(body)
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
        "--skip-figure-text",
        action="store_true",
        help="Skip all text detected inside embedded figure images instead of tagging them",
    )
    parser.add_argument(
        "--max-block-chars",
        type=int,
        default=1400,
        help="Soft character limit for splitting oversized single paragraphs at sentence boundaries (0 to disable; default: 1400)",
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
        max_block_chars=max(0, args.max_block_chars),
        skip_figure_text=args.skip_figure_text,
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
