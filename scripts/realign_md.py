#!/usr/bin/env python3
"""
Zero-retranslation Markdown re-segmenter & bbox realigner.

Given an academic PDF and an already-translated BilingualReader Markdown (.md)
produced by an older version of `extract_blocks.py`, this script:
  1. Re-extracts clean paragraph/column/table blocks using the latest `extract_blocks.py`.
  2. Drops garbage fragments & LLM refusal blocks (e.g. wide-spaced copyright footers).
  3. Preserves 1-to-1 translated blocks verbatim.
  4. Splits oversized multi-paragraph translated blocks into their new individual
     paragraphs using DP anchor-guided sentence alignment (citations, numbers,
     acronyms, figure/table refs + proportional length), with ZERO LLM re-translation.
  5. Merges over-fragmented old blocks (N-to-1) cleanly in reading order.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


REPO_ROOT = Path(__file__).resolve().parent.parent
EXTRACT_BLOCKS_PATH = REPO_ROOT / "paper-bilingual-translator" / "scripts" / "extract_blocks.py"
OLLAMA_TRANSLATE_PATH = REPO_ROOT / "scripts" / "ollama_translate.py"

_SYNC_BLOCK_RE = re.compile(
    r"<!-- sync: (\{.*?\}) -->\s*\r?\n([\s\S]*?)(?=\r?\n<!-- sync: |\Z)"
)
_FRONTMATTER_RE = re.compile(r"^(---\r?\n[\s\S]*?\r?\n---\r?\n+)")

_STOP_ACRONYMS = {"THE", "AND", "FOR", "ARE", "NOT", "BUT", "WITH", "FROM", "THIS", "THAT"}


def _load_mod(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if not spec or not spec.loader:
        raise RuntimeError(f"Cannot load module: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def parse_synced_markdown(md_text: str) -> Tuple[str, List[Dict[str, Any]]]:
    """Parse YAML frontmatter and all `<!-- sync: {...} -->` blocks from a Markdown file."""
    fm_match = _FRONTMATTER_RE.match(md_text)
    frontmatter = fm_match.group(1) if fm_match else ""
    blocks: List[Dict[str, Any]] = []
    for m in _SYNC_BLOCK_RE.finditer(md_text):
        meta = json.loads(m.group(1))
        meta["text"] = m.group(2).strip()
        blocks.append(meta)
    return frontmatter, blocks


def _extract_en_anchors(text: str) -> set[str]:
    anchors: set[str] = set()
    for yr in re.findall(r"\b(?:19|20)\d{2}[a-b]?\b", text):
        anchors.add(yr)
    for author in re.findall(r"\b([A-Z][a-z]{2,})\s+et\s+al\.", text):
        anchors.add(author)
    for m in re.findall(r"\b(?:Fig\.|Figure|Tab\.|Table)\s*(\d+)\b", text, re.IGNORECASE):
        anchors.add(f"FIGTAB_{m}")
    for num in re.findall(r"\b\d+(?:\.\d+)?\s*(?:%|wt%|ppm|ppb|°C|K|MPa|bar|Mt|kt)\b", text):
        digits = re.search(r"\d+(?:\.\d+)?", num)
        if digits:
            anchors.add(f"NUM_{digits.group(0)}")
    for acr in re.findall(r"\b[A-Z]{2,6}\b", text):
        if acr not in _STOP_ACRONYMS:
            anchors.add(acr)
    return anchors


def _extract_zh_anchors(text: str) -> set[str]:
    anchors: set[str] = set()
    for yr in re.findall(r"\b(?:19|20)\d{2}[a-b]?\b", text):
        anchors.add(yr)
    for author in re.findall(r"\b([A-Z][a-z]{2,})(?=\s+et\s+al\.|\s+and\s+)", text):
        anchors.add(author)
    for m in re.findall(r"(?:圖|表|Fig\.|Figure|Table)\s*(\d+)", text, re.IGNORECASE):
        anchors.add(f"FIGTAB_{m}")
    for num in re.findall(r"\d+(?:\.\d+)?(?=\s*(?:\\?%|wt|ppm|ppb|°C|\^\\circ|K|MPa|bar|萬噸|噸))", text):
        anchors.add(f"NUM_{num}")
    for acr in re.findall(r"\b[A-Z]{2,6}\b", text):
        if acr not in _STOP_ACRONYMS:
            anchors.add(acr)
    return anchors


def _split_zh_sentences(text: str) -> List[str]:
    """Split translated Chinese text into sentences while keeping closing punctuation attached."""
    # Respect explicit paragraph breaks if any exist
    chunks = [c.strip() for c in re.split(r"\n{2,}", text) if c.strip()]
    sents: List[str] = []
    for chunk in chunks:
        parts = re.split(r"(?<=[。！？])(?=\s*[^」』）\)\"”])", chunk)
        for p in parts:
            s = p.strip()
            if s:
                sents.append(s)
    return sents


def _en_first_last_anchors(text: str) -> Tuple[set[str], set[str]]:
    en_sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z(])", text.strip()) if s.strip()]
    if not en_sents:
        return set(), set()
    return _extract_en_anchors(en_sents[0]), _extract_en_anchors(en_sents[-1])


def align_split_chinese(zh_text: str, sub_en_blocks: Sequence[Dict[str, Any]]) -> List[str]:
    """
    Split a single oversized Chinese translation into `len(sub_en_blocks)` paragraphs
    aligned to `sub_en_blocks` using DP anchor-guided sentence alignment.
    """
    k = len(sub_en_blocks)
    if k <= 1:
        return [zh_text]

    # Special case: first sub-block is a short heading (e.g. "A B S T R A C T" / "ARTICLE INFO")
    first_en_compact = re.sub(r"\s+", "", sub_en_blocks[0]["text"]).upper()
    if len(first_en_compact) <= 20:
        prefix_m = re.match(r"^(摘要|文章資訊|關鍵字|前言|結論)\s*[：:\s]\s*([\s\S]+)$", zh_text.strip())
        if prefix_m and first_en_compact in {"ABSTRACT", "ARTICLEINFO", "KEYWORDS", "INTRODUCTION", "CONCLUSION", "CONCLUSIONS"}:
            return [prefix_m.group(1)] + align_split_chinese(prefix_m.group(2).strip(), sub_en_blocks[1:])

    sents = _split_zh_sentences(zh_text)
    m = len(sents)
    if m < k:
        # Rare fallback: fewer Chinese sentences than English blocks -> proportional split on commas/chars
        en_lens = [max(1, len(b["text"])) for b in sub_en_blocks]
        tot_en = sum(en_lens)
        out: List[str] = []
        pos = 0
        for idx, elen in enumerate(en_lens):
            if idx == k - 1:
                out.append(zh_text[pos:].strip())
            else:
                target = pos + max(1, int(len(zh_text) * (elen / tot_en)))
                target = min(len(zh_text) - (k - 1 - idx), target)
                out.append(zh_text[pos:target].strip())
                pos = target
        return out

    en_lens = [max(1, len(b["text"])) for b in sub_en_blocks]
    tot_en = sum(en_lens)
    zh_lens = [max(1, len(s)) for s in sents]
    tot_zh = sum(zh_lens)
    cum_zh = [0]
    for l in zh_lens:
        cum_zh.append(cum_zh[-1] + l)

    en_anch = [_extract_en_anchors(b["text"]) for b in sub_en_blocks]
    en_edge = [_en_first_last_anchors(b["text"]) for b in sub_en_blocks]
    s_anch = [_extract_zh_anchors(s) for s in sents]

    # Precompute union of anchors for segments [j:i]
    neg_inf = -1e9
    dp = [[neg_inf] * (m + 1) for _ in range(k + 1)]
    parent = [[0] * (m + 1) for _ in range(k + 1)]
    dp[0][0] = 0.0

    cum_en = 0
    for p in range(1, k + 1):
        cum_en += en_lens[p - 1]
        target_ratio = cum_en / tot_en
        expected_seg_ratio = en_lens[p - 1] / tot_en
        want_all = en_anch[p - 1]
        want_first, want_last = en_edge[p - 1]

        for i in range(p, m - (k - p) + 1):
            best_val = neg_inf
            best_prev = p - 1
            for j in range(p - 1, i):
                if dp[p - 1][j] <= neg_inf / 2:
                    continue
                seg_anch: set[str] = set()
                for idx in range(j, i):
                    seg_anch |= s_anch[idx]

                # Full-segment anchor overlap + strong boundary bonus on first & last sentence
                overlap = len(want_all & seg_anch)
                first_bonus = len(want_first & s_anch[j])
                last_bonus = len(want_last & s_anch[i - 1])

                actual_ratio = cum_zh[i] / tot_zh
                seg_ratio = (cum_zh[i] - cum_zh[j]) / tot_zh
                pos_pen = abs(actual_ratio - target_ratio) * 10.0
                len_pen = abs(seg_ratio - expected_seg_ratio) * 12.0

                score = (
                    dp[p - 1][j]
                    + overlap * 3.5
                    + first_bonus * 5.0
                    + last_bonus * 6.0
                    - pos_pen
                    - len_pen
                )
                if score > best_val:
                    best_val = score
                    best_prev = j
            dp[p][i] = best_val
            parent[p][i] = best_prev

    cuts = [m]
    cur = m
    for p in range(k, 0, -1):
        cur = parent[p][cur]
        cuts.append(cur)
    cuts.reverse()

    return ["".join(sents[cuts[idx] : cuts[idx + 1]]).strip() for idx in range(k)]


_CJK_PUNCT = r"\u4e00-\u9fff，。、；：！？（）「」『』《》【】"
_INTER_CJK_SPACE_RE = re.compile(rf"(?<=[{_CJK_PUNCT}])\s+(?=[{_CJK_PUNCT}])")


def _join_merged_zh(parts: Sequence[str]) -> str:
    """Join N-to-1 merged Chinese fragments cleanly without awkward inter-CJK spaces or leaked split markers."""
    cleaned = [
        re.sub(r"\s*<<<SPLIT>>>\s*", " ", p).strip()
        for p in parts
        if p and p.strip()
    ]
    joined = " ".join(cleaned).strip()
    joined = _INTER_CJK_SPACE_RE.sub("", joined)
    return re.sub(r"[ \t]{2,}", " ", joined).strip()


def realign_markdown(
    pdf_path: Path,
    old_md_path: Path,
    output_path: Optional[Path] = None,
    *,
    detect_tables: bool = True,
    skip_figure_text: bool = False,
    retranslate_tables: bool = False,
    retranslate_merged: bool = False,
    min_merged_parts: int = 3,
    ollama_model: str = "",
    ollama_host: str = "",
) -> Dict[str, Any]:
    """Re-segment an existing translated Markdown to match latest extract_blocks.py without re-translating."""
    extract_blocks = _load_mod("extract_blocks", EXTRACT_BLOCKS_PATH)
    ollama_translate = _load_mod("ollama_translate", OLLAMA_TRANSLATE_PATH)

    raw_md = old_md_path.read_text(encoding="utf-8")
    frontmatter, old_blocks = parse_synced_markdown(raw_md)
    new_blocks = extract_blocks.extract_pdf_blocks(
        pdf_path,
        detect_tables=detect_tables,
        skip_figure_text=skip_figure_text,
    )

    # Filter out LLM refusal blocks and stray copyright fragments from old_blocks
    clean_old: List[Dict[str, Any]] = []
    dropped_refusals = 0
    for ob in old_blocks:
        if ollama_translate.is_llm_refusal(ob["text"]):
            dropped_refusals += 1
            continue
        if ob["page"] == 1 and ob["bbox"][1] >= 0.905 and len(ob["text"]) <= 25:
            continue
        clean_old.append(ob)

    old_by_page: Dict[int, List[Dict[str, Any]]] = {}
    for ob in clean_old:
        old_by_page.setdefault(int(ob["page"]), []).append(ob)

    new_by_page: Dict[int, List[Dict[str, Any]]] = {}
    for nb in new_blocks:
        new_by_page.setdefault(int(nb["page"]), []).append(nb)

    translations: Dict[str, str] = {}
    tables_to_retranslate: List[Dict[str, Any]] = []
    merged_to_retranslate: List[Dict[str, Any]] = []
    stats = {
        "old_blocks": len(old_blocks),
        "new_blocks": len(new_blocks),
        "dropped_refusals": dropped_refusals,
        "one_to_one": 0,
        "split_oversized_old": 0,
        "split_into_new": 0,
        "merged_old_into_one": 0,
        "merged_retranslated": 0,
        "tables_preserved_structure": 0,
        "tables_retranslated": 0,
        "unmatched_fallback_en": 0,
    }

    for page_num, page_new in sorted(new_by_page.items()):
        page_old = old_by_page.get(page_num, [])
        if not page_old:
            for nb in page_new:
                translations[nb["id"]] = nb["text"]
                if nb.get("is_table"):
                    stats["tables_preserved_structure"] += 1
                    tables_to_retranslate.append(nb)
                else:
                    stats["unmatched_fallback_en"] += 1
            continue

        # Map each new block to its best-overlapping old block(s)
        old_to_new: Dict[str, List[Dict[str, Any]]] = {}
        new_to_olds: Dict[str, List[Dict[str, Any]]] = {}
        new_lookup = {nb["id"]: nb for nb in page_new}

        for nb in page_new:
            overlaps: List[Tuple[float, float, Dict[str, Any]]] = []
            for ob in page_old:
                r_in = extract_blocks.bbox_overlap_ratio(nb["bbox"], ob["bbox"], pad=0.004)
                r_out = extract_blocks.bbox_overlap_ratio(ob["bbox"], nb["bbox"], pad=0.004)
                if max(r_in, r_out) >= 0.40:
                    overlaps.append((r_in, r_out, ob))
            if not overlaps:
                continue

            # Protect newly reconstructed Markdown tables from being overwritten by fragmented non-table text
            if nb.get("is_table"):
                old_tables = [t[2] for t in overlaps if "| --- |" in t[2]["text"]]
                if old_tables:
                    best_old_tbl = max(old_tables, key=lambda o: len(o["text"].splitlines()))
                    if len(best_old_tbl["text"].splitlines()) >= max(3, int(len(nb["text"].splitlines()) * 0.75)):
                        translations[nb["id"]] = best_old_tbl["text"]
                        stats["one_to_one"] += 1
                        continue
                # Preserve clean newly extracted Markdown table structure instead of garbled fragments
                translations[nb["id"]] = nb["text"]
                stats["tables_preserved_structure"] += 1
                tables_to_retranslate.append(nb)
                continue

            # If nb is mostly contained inside one larger ob -> 1-to-N split candidate
            best_in = max(overlaps, key=lambda t: t[0])
            contained_olds = [t[2] for t in overlaps if t[1] >= 0.50]
            if len(contained_olds) >= 2 and best_in[0] < 0.85:
                # Multiple old blocks absorbed into one new block (N-to-1 merge)
                new_to_olds[nb["id"]] = contained_olds
            else:
                old_to_new.setdefault(best_in[2]["id"], []).append(nb)

        old_lookup = {ob["id"]: ob for ob in page_old}

        # 1. Handle N-to-1 merges
        for nb_id, obs in new_to_olds.items():
            if nb_id in translations:
                continue
            raw_parts = [o["text"] for o in obs if o["text"]]
            has_split_leak = any("<<<SPLIT>>>" in p for p in raw_parts)
            joined = _join_merged_zh(raw_parts)
            translations[nb_id] = joined
            stats["merged_old_into_one"] += 1
            if retranslate_merged and (len(obs) >= max(2, min_merged_parts) or has_split_leak):
                merged_to_retranslate.append(new_lookup[nb_id])

        # 2. Handle 1-to-1 and 1-to-N splits
        for ob_id, children in old_to_new.items():
            ob = old_lookup[ob_id]
            pending_children = [c for c in children if c["id"] not in translations]
            if not pending_children:
                continue
            if len(pending_children) == 1:
                nb = pending_children[0]
                translations[nb["id"]] = ob["text"]
                stats["one_to_one"] += 1
            else:
                zh_parts = align_split_chinese(ob["text"], pending_children)
                stats["split_oversized_old"] += 1
                stats["split_into_new"] += len(pending_children)
                for nb, zh in zip(pending_children, zh_parts):
                    translations[nb["id"]] = zh if zh else nb["text"]

        # 3. Any unmatched new blocks fall back to English text
        for nb in page_new:
            if nb["id"] not in translations:
                translations[nb["id"]] = nb["text"]
                if nb.get("is_table"):
                    stats["tables_preserved_structure"] += 1
                    tables_to_retranslate.append(nb)
                else:
                    stats["unmatched_fallback_en"] += 1

    # Optional: re-translate newly reconstructed tables and/or previously shattered merged paragraphs via local Ollama
    need_ollama = (retranslate_tables and tables_to_retranslate) or (
        retranslate_merged and merged_to_retranslate
    )
    if need_ollama:
        client = ollama_translate.OllamaClient(
            host=ollama_host or ollama_translate.DEFAULT_HOST,
            model=ollama_model or ollama_translate.DEFAULT_MODEL,
        )
        client.ensure_model_available()
        sys_prompt = ollama_translate._build_pass2_system_prompt(ollama_translate.TAIWAN_GLOSSARY_BASELINE)

        if retranslate_tables and tables_to_retranslate:
            for tbl_blk in tables_to_retranslate:
                res = ollama_translate.translate_batch_pass2(client, sys_prompt, [tbl_blk])
                if tbl_blk["id"] in res and "| --- |" in res[tbl_blk["id"]]:
                    translations[tbl_blk["id"]] = res[tbl_blk["id"]]
                    stats["tables_retranslated"] += 1

        if retranslate_merged and merged_to_retranslate:
            batch_sz = 3
            for i in range(0, len(merged_to_retranslate), batch_sz):
                batch = merged_to_retranslate[i : i + batch_sz]
                res = ollama_translate.translate_batch_pass2(client, sys_prompt, batch)
                for blk in batch:
                    tr = res.get(blk["id"], "").strip()
                    if tr and not ollama_translate.is_llm_refusal(tr):
                        translations[blk["id"]] = tr
                        stats["merged_retranslated"] += 1

    final_md = ollama_translate.assemble_markdown(
        new_blocks,
        translations,
        frontmatter=frontmatter,
    )

    out_path = output_path or old_md_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(final_md, encoding="utf-8")
    stats["output_path"] = str(out_path)
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Re-segment an existing translated BilingualReader .md file to match the latest PDF block extractor without re-translating."
    )
    parser.add_argument("pdf_path", type=Path, help="Original PDF file path")
    parser.add_argument("old_md_path", type=Path, help="Existing translated .md file path")
    parser.add_argument("-o", "--output", type=Path, default=None, help="Output .md path (defaults to overwriting old_md_path)")
    parser.add_argument("--no-tables", action="store_true", help="Disable table detection")
    parser.add_argument("--skip-figure-text", action="store_true", help="Skip in-figure text blocks")
    parser.add_argument(
        "--retranslate-tables",
        action="store_true",
        help="Re-translate ONLY newly reconstructed Markdown tables via local Ollama (preserves all existing body translations)",
    )
    parser.add_argument(
        "--retranslate-merged",
        action="store_true",
        help="Re-translate N-to-1 merged paragraphs (previously shattered line-by-line) via local Ollama for fluent paragraph syntax",
    )
    parser.add_argument(
        "--min-merged-parts",
        type=int,
        default=3,
        help="Minimum number of old fragments merged into one block to trigger --retranslate-merged (default: 3)",
    )
    parser.add_argument("--model", default="", help="Ollama model name for --retranslate-* modes")
    parser.add_argument("--host", default="", help="Ollama host URL for --retranslate-* modes")
    args = parser.parse_args()

    stats = realign_markdown(
        args.pdf_path,
        args.old_md_path,
        output_path=args.output,
        detect_tables=not args.no_tables,
        skip_figure_text=args.skip_figure_text,
        retranslate_tables=args.retranslate_tables,
        retranslate_merged=args.retranslate_merged,
        min_merged_parts=max(2, args.min_merged_parts),
        ollama_model=args.model,
        ollama_host=args.host,
    )
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
