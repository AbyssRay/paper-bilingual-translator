#!/usr/bin/env python3
"""
Local offline academic PDF -> Taiwan Traditional Chinese Markdown translator
powered by Ollama (default: gemma4:12b; also supports qwen3:14b, etc.).

Implements the project's three-stage precision translation pipeline:
  Step 0: Extract two-column text/table blocks + normalized sync bboxes via extract_blocks.py
  Pass 1: Global context & English-Traditional Chinese glossary extraction
  Pass 2: Batched structured translation with 100% locked `<!-- sync: ... -->` markers
          (auto-skips References section and supports checkpoint resume)
  Pass 3: KaTeX strict-mode sanitizer & Taiwan academic/engineering terminology enforcement

Zero external dependencies beyond `pymupdf` (uses Python standard library for Ollama HTTP API).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


REPO_ROOT = Path(__file__).resolve().parent.parent
EXTRACT_BLOCKS_PATH = (
    REPO_ROOT / "paper-bilingual-translator" / "scripts" / "extract_blocks.py"
)

# Default safety profile tuned & verified on RTX 2080 Ti (11 GB VRAM):
#   4K context + 34 GPU layers -> dedicated VRAM ~8.5 GB, ~77% GPU util, ~49°C.
# When upgrading to a 16-24+ GB GPU, raise --num-ctx or pass --num-gpu -1 for full GPU offload.
DEFAULT_MODEL = os.environ.get("OLLAMA_MODEL", "gemma4-12b-8k")
DEFAULT_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
DEFAULT_NUM_CTX = 4096
DEFAULT_NUM_GPU = 34
DEFAULT_BATCH_SIZE = 4
DEFAULT_MAX_BATCH_CHARS = 2800
DEFAULT_COOLDOWN_SEC = 0.5

# Mandatory Taiwan academic & chemical-engineering terminology baseline
TAIWAN_GLOSSARY_BASELINE = """\
- naphtha → 輕油（禁止譯為「石腦油」）
- breakthrough curve / breakthrough time → 貫穿曲線 / 貫穿時間（禁止譯為「穿透曲線」或「突破曲線」）
- residence time → 停留時間（禁止譯為「駐留時間」）
- purge → 吹驅（禁止譯為「吹掃」）
- catalyst → 觸媒（禁止譯為「催化劑」）
- process → 製程（禁止譯為「工藝」）
- operating conditions → 操作條件（禁止譯為「工況」）
- characterization → 特性分析（禁止譯為「表徵」）
- support / carrier (catalysis) → 擔體（禁止譯為「載體」）
- simulation → 模擬（禁止譯為「仿真」）
- optimization → 最佳化（禁止譯為「優化」）
- algorithm → 演算法（禁止譯為「算法」）
- robustness → 強健性 / 穩健性（禁止譯為「魯棒性」）
- laser → 雷射（禁止譯為「激光」）
- information → 資訊（禁止譯為「信息」）
- data → 資料（數值量測語境可用「數據」）
- software / hardware → 軟體 / 硬體
- interface → 介面
- quality → 品質（物理質量除外）
- default → 預設
- module → 模組
- vector / matrix → 向量 / 矩陣
- network → 網路
"""

# Deterministic Pass-3 Mainland -> Taiwan technical term replacements
TAIWAN_TERM_REPLACEMENTS: List[Tuple[str, str]] = [
    ("催化劑", "觸媒"),
    ("催化剂", "觸媒"),
    ("石腦油", "輕油"),
    ("石脑油", "輕油"),
    ("穿透曲線", "貫穿曲線"),
    ("穿透曲线", "貫穿曲線"),
    ("突破曲線", "貫穿曲線"),
    ("突破曲线", "貫穿曲線"),
    ("駐留時間", "停留時間"),
    ("驻留时间", "停留時間"),
    ("吹掃", "吹驅"),
    ("吹扫", "吹驅"),
    ("表徵分析", "特性分析"),
    ("表征分析", "特性分析"),
    ("表徵", "特性分析"),
    ("表征", "特性分析"),
    ("工況", "操作條件"),
    ("工况", "操作條件"),
    ("魯棒性", "強健性"),
    ("鲁棒性", "強健性"),
    ("激光", "雷射"),
    ("仿真", "模擬"),
    ("算法", "演算法"),
    ("軟件", "軟體"),
    ("软件", "軟體"),
    ("硬件", "硬體"),
    ("視頻", "視訊"),
    ("视频", "視訊"),
    ("音頻", "音訊"),
    ("音频", "音訊"),
    ("默認", "預設"),
    ("默认", "預設"),
    ("模塊", "模組"),
    ("模块", "模組"),
    ("矢量", "向量"),
    ("網絡", "網路"),
    ("网络", "網路"),
    ("信息", "資訊"),
]

_REF_HEADING_RE = re.compile(
    r"^(?:\d+(?:\.\d+)*\.?\s+)?(?:references|bibliography|literature\s+cited)\s*$",
    re.IGNORECASE,
)
_HEADING_HINT_RE = re.compile(
    r"^(?:\d+(?:\.\d+)*\.?\s+[A-Z]|abstract\b|introduction\b|experimental\b|methods?\b|"
    r"results?\b|discussion\b|conclusions?\b|acknowledg|appendix\b|nomenclature\b)",
    re.IGNORECASE,
)
_THINK_TAG_RE = re.compile(r"<think>[\s\S]*?</think>\s*", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^```(?:json|markdown|md)?\s*\n([\s\S]*?)\n```\s*$", re.IGNORECASE)


def load_extract_blocks_module() -> Any:
    """Dynamically load extract_blocks.py from the repository."""
    if not EXTRACT_BLOCKS_PATH.exists():
        raise FileNotFoundError(
            f"找不到 extract_blocks.py：{EXTRACT_BLOCKS_PATH}"
        )
    spec = importlib.util.spec_from_file_location("extract_blocks", EXTRACT_BLOCKS_PATH)
    if not spec or not spec.loader:
        raise RuntimeError(f"無法載入模組：{EXTRACT_BLOCKS_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def strip_thinking_and_fences(text: str) -> str:
    """Remove accidental <think>...</think> tags and outer markdown fences."""
    cleaned = _THINK_TAG_RE.sub("", text).strip()
    m = _CODE_FENCE_RE.match(cleaned)
    if m:
        cleaned = m.group(1).strip()
    return cleaned


def is_references_heading(text: str) -> bool:
    """Return True if a block text is the References / Bibliography section heading."""
    s = text.strip()
    if len(s) > 60:
        return False
    return bool(_REF_HEADING_RE.match(s))


_STANDALONE_STOPWORD_RE = re.compile(
    r"^(?:a|an|the|is|are|was|were|be|of|in|on|at|to|by|for|and|or|as|it|its|this|that|under|with|from)$",
    re.IGNORECASE,
)

_LLM_REFUSAL_RE = re.compile(
    r"(?:"
    r"由於您提供的原文僅為"
    r"|由於您尚未提供"
    r"|請提供完整的英文"
    r"|請提供該段落"
    r"|不足以構成完整的學術段落"
    r"|無法進行精準的學術翻譯"
    r"|无法进行精准的学术翻译"
    r"|由于您提供的原文仅为"
    r"|由于您尚未提供"
    r"|请提供完整的英文"
    r"|Please\s+provide\s+(?:the\s+)?(?:complete|full)\s+(?:English\s+)?(?:paragraph|text)"
    r"|I\s+cannot\s+translate\s+a\s+single\s+word"
    r")",
    re.IGNORECASE,
)


def is_passthrough_block(text: str) -> bool:
    """Return True for pure URLs, DOIs, symbol-only strings, or isolated stopword fragments."""
    s = text.strip()
    if not s:
        return True
    if re.fullmatch(r"https?://\S+", s, flags=re.IGNORECASE):
        return True
    if re.fullmatch(r"(?:doi:\s*)?10\.\d{4,9}/\S+", s, flags=re.IGNORECASE):
        return True
    # Pure numbers / punctuation / single symbol
    if not re.search(r"[A-Za-z]{2,}", s):
        return True
    # Isolated stopword/article/preposition fragment (e.g. from broken PDF lines)
    if _STANDALONE_STOPWORD_RE.fullmatch(s):
        return True
    return False


def is_llm_refusal(text: str) -> bool:
    """Detect chatty LLM refusal / 'please provide full paragraph' boilerplate."""
    s = text.strip()
    if not s:
        return False
    return bool(_LLM_REFUSAL_RE.search(s))


def _escape_percent_in_math(match: re.Match[str]) -> str:
    """Escape bare `%` inside $...$ / $$...$$ so KaTeX doesn't treat it as a comment."""
    return re.sub(r"(?<!\\)%", r"\\%", match.group(0))


def sanitize_katex(text: str) -> str:
    """
    Enforce KaTeX strict-mode rules and repair common local-LLM LaTeX glitches:
      1. Recover accidental control chars (\t, \x08, \x0c, \r) before LaTeX commands
         (e.g. `\x09ext{CO}_2` -> `\\text{CO}_2`).
      2. Never allow spacing commands (\\, \\; \\: \\! \\quad) immediately before ^ or _.
         Convert e.g. `150\\,^\\circ` -> `150\\,{}^\\circ`.
      3. Escape bare `%` inside math spans (`$...$` / `$$...$$`).
    """
    out = text
    # 1. Recover control-char-corrupted LaTeX commands
    out = re.sub(r"\t(?=(?:ext|imes|heta|au|o\b|extbf|extit|extrm|extsf|exttt)\b)", r"\\t", out)
    out = re.sub(r"\x08(?=(?:eta|ar|f|m|ig|inom|oldsymbol)\b)", r"\\b", out)
    out = re.sub(r"\x0c(?=(?:rac|orall)\b)", r"\\f", out)
    out = re.sub(r"\r(?=(?:ho|ight|ightarrow|ightleftharpoons|m\b))", r"\\r", out)
    # 2. KaTeX spacing-command before ^ or _
    out = re.sub(r"(\\(?:[,;:!]|quad|qquad))\s*([\^_])", r"\1{}\2", out)
    # 3. Escape unescaped % inside $$...$$ and $...$
    out = re.sub(r"\$\$[\s\S]+?\$\$", _escape_percent_in_math, out)
    out = re.sub(r"(?<!\$)\$(?!\$)([^\n$]+?)(?<!\$)\$(?!\$)", _escape_percent_in_math, out)
    return out


def enforce_taiwan_terms(text: str) -> str:
    """Replace unambiguous Mainland China technical terms with Taiwan academic equivalents."""
    out = text
    for src, dst in TAIWAN_TERM_REPLACEMENTS:
        if src in out:
            out = out.replace(src, dst)
    return out


def polish_translation(text: str) -> str:
    """Pass 3 deterministic post-processing (strip think tags, KaTeX lock, Taiwan terms)."""
    cleaned = strip_thinking_and_fences(text)
    cleaned = sanitize_katex(cleaned)
    cleaned = enforce_taiwan_terms(cleaned)
    return cleaned


def build_pass1_sample(blocks: Sequence[Dict[str, Any]], max_chars: int = 4000) -> str:
    """
    Select Title, Abstract, Section Headings, and Conclusions for Pass 1
    so the prompt stays compact for 4K-context local models.
    """
    selected: List[str] = []
    used = 0
    seen_ids: set[str] = set()

    def add_block(blk: Dict[str, Any]) -> None:
        nonlocal used
        bid = blk["id"]
        if bid in seen_ids:
            return
        txt = blk["text"].strip()
        if not txt:
            return
        if used + len(txt) > max_chars and selected:
            return
        seen_ids.add(bid)
        selected.append(f"[{bid}] {txt}")
        used += len(txt) + 12

    # First ~14 blocks usually cover title, authors, abstract, and start of intro
    for blk in blocks[:14]:
        if is_references_heading(blk["text"]):
            break
        add_block(blk)

    # All section headings before References
    ref_idx = len(blocks)
    for i, blk in enumerate(blocks):
        if is_references_heading(blk["text"]):
            ref_idx = i
            break
        txt = blk["text"].strip()
        if len(txt) < 120 and _HEADING_HINT_RE.match(txt):
            add_block(blk)

    # Last ~8 blocks before References usually cover Conclusions
    for blk in blocks[max(0, ref_idx - 8) : ref_idx]:
        add_block(blk)

    return "\n\n".join(selected)


class OllamaClient:
    """Minimal stdlib-only HTTP client for local Ollama `/api/chat` and `/api/tags`."""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        model: str = DEFAULT_MODEL,
        num_ctx: int = DEFAULT_NUM_CTX,
        num_gpu: Optional[int] = DEFAULT_NUM_GPU,
        temperature: float = 0.2,
        think: bool = False,
        timeout: int = 300,
    ) -> None:
        self.host = host.rstrip("/")
        if not self.host.startswith(("http://", "https://")):
            self.host = "http://" + self.host
        self.model = model
        self.num_ctx = num_ctx
        self.num_gpu = num_gpu
        self.temperature = temperature
        self.think = think
        self.timeout = timeout

    def list_models(self) -> List[str]:
        req = urllib.request.Request(f"{self.host}/api/tags", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.URLError as exc:
            raise ConnectionError(
                f"無法連線至 Ollama（{self.host}）。請確認已啟動 Ollama 服務。\n原始錯誤：{exc}"
            ) from exc
        return [m.get("name", "") for m in data.get("models", []) if m.get("name")]

    def ensure_model_available(self) -> None:
        models = self.list_models()
        target = self.model
        # Match exact name or implicit :latest tag
        candidates = {target, f"{target}:latest"}
        if any(m in candidates or m.split(":")[0] == target for m in models):
            return
        available = ", ".join(models) if models else "(目前尚未下載任何模型)"
        raise RuntimeError(
            f"Ollama 找不到模型 '{target}'。\n"
            f"請先在終端機執行：ollama pull {target}（或依 README 建立 {target} Modelfile）\n"
            f"目前本機已安裝的模型：{available}"
        )

    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        json_mode: bool = False,
        think: Optional[bool] = None,
        retries: int = 2,
    ) -> str:
        options: Dict[str, Any] = {
            "temperature": self.temperature,
            "num_ctx": self.num_ctx,
        }
        if self.num_gpu is not None and self.num_gpu >= 0:
            options["num_gpu"] = self.num_gpu
        payload: Dict[str, Any] = {
            "model": self.model,
            "stream": False,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "options": options,
        }
        if json_mode:
            payload["format"] = "json"
        use_think = self.think if think is None else think
        payload["think"] = use_think

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_err: Optional[Exception] = None

        for attempt in range(retries + 1):
            req = urllib.request.Request(
                f"{self.host}/api/chat",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                msg = data.get("message") or {}
                return str(msg.get("content", "")).strip()
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                # Some older Ollama versions reject the `think` field with HTTP 400
                if exc.code == 400 and "think" in payload and "think" in err_body.lower():
                    payload.pop("think", None)
                    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    continue
                last_err = RuntimeError(f"Ollama HTTP {exc.code}: {err_body}")
            except Exception as exc:  # noqa: BLE001
                last_err = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))

        raise RuntimeError(f"Ollama API 呼叫失敗（重試 {retries} 次後放棄）：{last_err}")


def extract_glossary_pass1(
    client: OllamaClient,
    blocks: Sequence[Dict[str, Any]],
) -> str:
    """Pass 1: Extract core thesis + English-Traditional Chinese glossary."""
    sample_text = build_pass1_sample(blocks)
    system_prompt = (
        "你是專精於化學工程、材料科學與能源領域的台灣學術論文翻譯專家。"
        "請使用道地的台灣繁體中文學術用語，嚴禁使用中國大陸詞彙。"
    )
    user_prompt = (
        "以下是英文學術論文的標題、摘要、各節標題與結論摘錄。\n"
        "請完成 Pass 1 任務：\n"
        "1. 用 2–3 句繁體中文摘要本文核心論點與研究方法。\n"
        "2. 列出本文最重要的 15–25 個專有名詞與縮寫之「英文 → 台灣繁體中文」對照表。\n"
        "   （務必遵守以下台灣用語規範，不可違反）：\n"
        f"{TAIWAN_GLOSSARY_BASELINE}\n"
        "請直接輸出精簡的純文字摘要與術語清單，不要加多餘開場白。\n\n"
        f"=== 論文摘錄 ===\n{sample_text}"
    )
    raw = client.chat(system_prompt, user_prompt, json_mode=False)
    return polish_translation(raw)


def _build_pass2_system_prompt(glossary: str) -> str:
    return (
        "你是專精於化學工程、材料科學與能源領域的台灣學術論文精譯專家。\n"
        "請嚴格遵守以下翻譯規範：\n"
        "1. 使用流暢、精準的台灣學術繁體中文，消除直譯與機翻感，絕不使用簡體字或中國大陸用語。\n"
        "2. 強制遵守台灣用語規範：\n"
        f"{TAIWAN_GLOSSARY_BASELINE}\n"
        "3. 本文專屬術語與語境對照表（全文務必一致）：\n"
        f"{glossary}\n"
        "4. 首次出現的關鍵專有名詞請標註原文，格式如「布朗斯特酸位點（Brønsted acid sites, BAS）」；後續統一使用繁體中文或縮寫。\n"
        "5. 標題使用 Markdown 語法（主標題 `#`，大節 `##`，小節 `###`）；圖表標題使用 `**圖 1：**` / `**表 1：**`；若原文為 Markdown 表格請保留表格結構並翻譯表頭與文字。\n"
        "6. LaTeX 與化學式規範：\n"
        "   - 只有真正含上下標、希臘字母或運算符號的化學式與數學式才用 `$...$` 包裹，例如 `$\\text{CO}_2$`、`$90^\\circ\\text{C}$`、`$36.7\\%$`、`$^{13}\\text{C}$ NMR`。\n"
        "   - 一般英文縮寫、代號或純數字百分比（如 `HOOCMIMCl`、`MEA`、`FT-IR`、`36.7%`）直接用純文字即可，不要硬包成 `$\\text{...}$`。\n"
        "   - 【KaTeX 嚴格禁令】：絕對不可在 `\\,`、`\\;`、`\\:`、`\\!` 後直接接 `^` 或 `_`（禁止 `150\\,^\\circ\\text{C}`，必須寫成 `$150^\\circ\\text{C}$` 或 `$150\\,{}^\\circ\\text{C}$`），且數學式內的 `%` 必須寫成 `\\%`。\n"
        "7. 完整保留所有文獻引用編號與格式（如 `[1–3]`、`[12, 13]`），不可更改任何數值、單位或作者姓名。\n"
        "8. 期刊頁眉、作者姓名、DOI 與機構名稱維持精簡準確（作者姓名保留英文）。\n"
    )


_BLOCK_DELIM_RE = re.compile(
    r"<<<BLOCK:([^>\s]+)>>>\s*\n([\s\S]*?)(?=\n?<<<(?:END|BLOCK:)[^>]*>>>|\Z)",
    re.MULTILINE,
)


def parse_delimited_blocks(raw_text: str, expected_ids: Sequence[str]) -> Dict[str, str]:
    """Parse `<<<BLOCK:id>>> ... <<<END>>>` sections without JSON backslash corruption."""
    cleaned = strip_thinking_and_fences(raw_text)
    expected_set = set(expected_ids)
    results: Dict[str, str] = {}
    for m in _BLOCK_DELIM_RE.finditer(cleaned):
        bid = m.group(1).strip()
        body = m.group(2).strip()
        if bid in expected_set and body:
            results[bid] = polish_translation(body)
    return results


SPLIT_MARKER = "<<<SPLIT>>>"


def split_merged_translation(translated_text: str, ratio: float) -> Tuple[str, str]:
    """
    Split a merged cross-column/cross-page translation back into its two original blocks.
    Prefers the explicit `<<<SPLIT>>>` marker; falls back to splitting at the nearest
    Chinese/English punctuation boundary around `ratio` if the LLM omitted the marker.
    """
    text = translated_text.strip()
    if not text:
        return "", ""

    if SPLIT_MARKER in text:
        left, right = text.split(SPLIT_MARKER, 1)
        left, right = left.strip(), right.strip()
        if left and right:
            return left, right

    # Fallback: split near proportional character index on natural punctuation
    clean = text.replace(SPLIT_MARKER, "").strip()
    if len(clean) < 8:
        mid = max(1, len(clean) // 2)
        return clean[:mid].strip(), clean[mid:].strip()

    target = max(1, min(len(clean) - 1, int(len(clean) * max(0.15, min(0.85, ratio)))))
    window = max(12, int(len(clean) * 0.25))
    lo = max(1, target - window)
    hi = min(len(clean) - 1, target + window)

    best_idx = -1
    best_dist = 10**9
    for idx in range(lo, hi):
        ch = clean[idx]
        if ch in "。！？；，、.;,":
            dist = abs((idx + 1) - target)
            if dist < best_dist:
                best_dist = dist
                best_idx = idx + 1

    split_at = best_idx if best_idx > 0 else target
    return clean[:split_at].strip(), clean[split_at:].strip()


def _prepare_translation_units(
    to_translate: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Merge linked cross-column/cross-page continuation pairs (`continues_to`) into
    a single translation unit with `<<<SPLIT>>>` so the LLM translates the complete
    sentence seamlessly, while preserving both original block IDs for split-back.
    """
    by_id = {blk["id"]: blk for blk in to_translate}
    consumed: set[str] = set()
    units: List[Dict[str, Any]] = []

    for blk in to_translate:
        bid = blk["id"]
        if bid in consumed:
            continue
        next_id = blk.get("continues_to")
        if next_id and next_id in by_id and next_id not in consumed:
            nxt = by_id[next_id]
            consumed.add(bid)
            consumed.add(next_id)
            p_txt = blk["text"].strip()
            n_txt = nxt["text"].strip()
            ratio = len(p_txt) / max(1, len(p_txt) + len(n_txt))
            units.append(
                {
                    "id": bid,
                    "text": f"{p_txt}\n{SPLIT_MARKER}\n{n_txt}",
                    "_split_targets": (bid, next_id, ratio, p_txt, n_txt),
                }
            )
        else:
            consumed.add(bid)
            units.append(blk)

    return units


def translate_batch_pass2(
    client: OllamaClient,
    system_prompt: str,
    batch: Sequence[Dict[str, Any]],
) -> Dict[str, str]:
    """
    Translate a batch of blocks using plain-text `<<<BLOCK:id>>>` delimiters
    (avoiding JSON mode so LaTeX backslashes like `\\text` are never mangled).
    Falls back to per-block translation for any missing IDs.
    """
    expected_ids = [blk["id"] for blk in batch]
    has_split = any(SPLIT_MARKER in str(blk.get("text", "")) for blk in batch)
    has_table = any("| --- |" in str(blk.get("text", "")) for blk in batch)
    formatted_inputs = "\n\n".join(
        f"<<<BLOCK:{blk['id']}>>>\n{blk['text']}\n<<<END>>>" for blk in batch
    )
    split_rule = (
        f"- 若區塊內含有 `{SPLIT_MARKER}`（代表跨欄／跨頁斷句），請先將前後文視為完整一句通順翻譯，並在譯文對應語意斷點放回一次 `{SPLIT_MARKER}`。\n"
        if has_split
        else ""
    )
    table_rule = (
        "- 若區塊為 Markdown 表格（含 `| --- |`），必須嚴格保留原本的欄數、列數與 `|` 表格語法，僅翻譯表頭與文字說明，所有數值、單位與化學符號維持原貌。\n"
        if has_table
        else ""
    )
    user_prompt = (
        "請將以下每個 `<<<BLOCK:id>>>` 到 `<<<END>>>` 之間的英文學術段落精譯為台灣繁體中文 Markdown。\n"
        "【輸出格式要求】：\n"
        "- 必須嚴格沿用相同的 `<<<BLOCK:id>>>` 與 `<<<END>>>` 標記包裹每一段譯文，不可增減、合併或更改 id。\n"
        f"{split_rule}"
        f"{table_rule}"
        "- 直接輸出純 Markdown 與標準 LaTeX（例如 `$\\text{CO}_2$`），不要輸出 JSON，也不要輸出 `<!-- sync: ... -->`。\n\n"
        f"{formatted_inputs}"
    )

    results: Dict[str, str] = {}
    try:
        raw = client.chat(system_prompt, user_prompt, json_mode=False)
        parsed = parse_delimited_blocks(raw, expected_ids)
        for bid, body in parsed.items():
            if not is_llm_refusal(body):
                results[bid] = body
    except Exception:  # noqa: BLE001
        pass

    # Fallback: individually translate any blocks that failed in batch mode
    missing = [blk for blk in batch if blk["id"] not in results]
    for blk in missing:
        bid = blk["id"]
        blk_split_hint = (
            f"若內文含 `{SPLIT_MARKER}`，請整段通順翻譯並在對應斷點保留一次 `{SPLIT_MARKER}`。\n"
            if SPLIT_MARKER in str(blk.get("text", ""))
            else ""
        )
        single_prompt = (
            "請將以下英文文字精譯為台灣繁體中文 Markdown（即使僅為短詞、標題或片段，亦請直接翻譯或保留原文）。\n"
            f"{blk_split_hint}"
            "僅輸出翻譯後的 Markdown 內容，不要加任何說明文字、拒答語句、標記框或 `<!-- sync -->`：\n\n"
            f"{blk['text']}"
        )
        try:
            raw_single = client.chat(system_prompt, single_prompt, json_mode=False)
            translated = polish_translation(raw_single)
            if translated and not is_llm_refusal(translated):
                results[bid] = translated
            else:
                results[bid] = blk["text"]
        except Exception:  # noqa: BLE001
            results[bid] = blk["text"]

    # Unpack merged cross-column/cross-page units back into their two original block IDs
    unpacked: Dict[str, str] = {}
    for blk in batch:
        bid = blk["id"]
        val = results.get(bid, blk["text"])
        split_info = blk.get("_split_targets")
        if split_info:
            id_a, id_b, ratio, orig_a, orig_b = split_info
            part_a, part_b = split_merged_translation(val, ratio)
            unpacked[id_a] = part_a or orig_a
            unpacked[id_b] = part_b or orig_b
        else:
            unpacked[bid] = val

    return unpacked


def assemble_markdown(
    blocks: Sequence[Dict[str, Any]],
    translations: Dict[str, str],
    frontmatter: str = "",
) -> str:
    """Assemble final Markdown with 100% verbatim sync markers."""
    lines: List[str] = []
    for blk in blocks:
        meta = {
            "id": blk["id"],
            "page": blk["page"],
            "bbox": blk["bbox"],
        }
        lines.append(f"<!-- sync: {json.dumps(meta, ensure_ascii=False)} -->")
        body = translations.get(blk["id"], blk["text"]).strip()
        if blk.get("is_figure_text") and not body.startswith("> **[圖內標註]**"):
            body = f"> **[圖內標註]** {body}"
        lines.append(body)
        lines.append("")
    return frontmatter + "\n".join(lines)


def _group_batches(
    blocks: Sequence[Dict[str, Any]],
    max_blocks: int,
    max_chars: int,
) -> List[List[Dict[str, Any]]]:
    """Group blocks enforcing both max block count and max total character budget per batch."""
    batches: List[List[Dict[str, Any]]] = []
    cur: List[Dict[str, Any]] = []
    cur_chars = 0
    for blk in blocks:
        blk_len = len(str(blk.get("text") or ""))
        if cur and (len(cur) >= max_blocks or (max_chars > 0 and cur_chars + blk_len > max_chars)):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(blk)
        cur_chars += blk_len
    if cur:
        batches.append(cur)
    return batches


def translate_pdf(
    pdf_path: Path,
    *,
    output_path: Optional[Path] = None,
    suffix: str = "",
    client: OllamaClient,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_batch_chars: int = DEFAULT_MAX_BATCH_CHARS,
    cooldown_sec: float = DEFAULT_COOLDOWN_SEC,
    skip_references: bool = True,
    emit_frontmatter: bool = True,
    detect_tables: bool = True,
    skip_figure_text: bool = False,
    resume: bool = True,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Path:
    """Run the full Step 0 + Pass 1–3 local translation pipeline for a single PDF."""
    log = progress_cb or (lambda msg: print(msg, flush=True))

    if not pdf_path.exists():
        raise FileNotFoundError(f"找不到 PDF 檔案：{pdf_path}")

    out_path = output_path or pdf_path.with_name(f"{pdf_path.stem}{suffix}.md")
    cache_path = out_path.with_suffix(".ollama_cache.json")

    extract_blocks = load_extract_blocks_module()
    log(f"[Step 0] 正在提取區塊與座標：{pdf_path.name}")
    blocks = extract_blocks.extract_pdf_blocks(
        pdf_path,
        detect_tables=detect_tables,
        skip_figure_text=skip_figure_text,
    )
    if not blocks:
        raise RuntimeError(f"無法從 PDF 提取任何文字區塊（可能為純掃描圖片檔）：{pdf_path}")

    frontmatter = ""
    if emit_frontmatter:
        doi = extract_blocks.detect_pdf_doi(pdf_path)
        frontmatter = extract_blocks.build_frontmatter(
            source_pdf=pdf_path.name,
            doi=doi,
        )

    # Load checkpoint cache if resuming
    glossary = ""
    translations: Dict[str, str] = {}
    if resume and cache_path.exists():
        try:
            cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
            if cache_data.get("source_pdf") == pdf_path.name and cache_data.get("block_count") == len(blocks):
                glossary = str(cache_data.get("glossary", ""))
                translations = dict(cache_data.get("translations", {}))
                log(
                    f"[續傳] 已載入暫存進度：完成 {len(translations)}/{len(blocks)} 個區塊"
                )
        except Exception:  # noqa: BLE001
            pass

    def save_cache() -> None:
        cache_payload = {
            "source_pdf": pdf_path.name,
            "model": client.model,
            "block_count": len(blocks),
            "glossary": glossary,
            "translations": translations,
        }
        cache_path.write_text(
            json.dumps(cache_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    # Pass 1: Global context & glossary
    if not glossary:
        t0 = time.time()
        log(f"[Pass 1] 正在抽取全文語境與台灣術語表（模型：{client.model}）...")
        glossary = extract_glossary_pass1(client, blocks)
        save_cache()
        log(f"[Pass 1] 完成（耗時 {time.time() - t0:.1f}s）")

    system_prompt = _build_pass2_system_prompt(glossary)

    # Partition blocks: body vs references / passthrough
    to_translate: List[Dict[str, Any]] = []
    in_references = False
    ref_skipped = 0
    for blk in blocks:
        bid = blk["id"]
        txt = blk["text"]
        if skip_references and not in_references and is_references_heading(txt):
            in_references = True
            if bid not in translations:
                translations[bid] = "### 參考文獻"
            continue
        if in_references:
            if bid not in translations:
                translations[bid] = sanitize_katex(txt)
            ref_skipped += 1
            continue
        if is_passthrough_block(txt):
            if bid not in translations:
                translations[bid] = txt
            continue
        if bid not in translations:
            to_translate.append(blk)

    translation_units = _prepare_translation_units(to_translate)
    merged_pairs = len(to_translate) - len(translation_units)
    batches = _group_batches(translation_units, max_blocks=batch_size, max_chars=max_batch_chars)
    total_batches = len(batches)
    log(
        f"[Pass 2] 總區塊 {len(blocks)} 個｜待翻譯 {len(to_translate)} 個"
        + (f"（含 {merged_pairs} 組跨欄／跨頁合譯）" if merged_pairs else "")
        + f"（分 {total_batches} 批，每批上限 {batch_size} 塊 / {max_batch_chars} 字元）"
        + (f"｜略過參考文獻 {ref_skipped} 塊" if ref_skipped else "")
    )

    t_start = time.time()
    done_cnt = 0
    for batch_num, batch in enumerate(batches, start=1):
        t_b = time.time()
        batch_res = translate_batch_pass2(client, system_prompt, batch)
        translations.update(batch_res)
        save_cache()
        done_cnt += sum(2 if b.get("_split_targets") else 1 for b in batch)
        elapsed = time.time() - t_b
        log(
            f"  -> 批次 {batch_num}/{total_batches} 完成"
            f"（{done_cnt}/{len(to_translate)} 塊，本批 {elapsed:.1f}s）"
        )
        if cooldown_sec > 0 and batch_num < total_batches:
            time.sleep(cooldown_sec)

    # Pass 3: Assemble & verify 100% sync tag alignment
    final_md = assemble_markdown(blocks, translations, frontmatter=frontmatter)
    sync_count = len(re.findall(r"<!-- sync: .*? -->", final_md))
    if sync_count != len(blocks):
        raise RuntimeError(
            f"Sync 座標標記數量不符：預期 {len(blocks)}，實際 {sync_count}"
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(final_md, encoding="utf-8")

    # Clean up checkpoint file after successful write
    if cache_path.exists():
        try:
            cache_path.unlink()
        except OSError:
            pass

    log(
        f"[完成] 已輸出：{out_path}\n"
        f"       座標標記：{sync_count}/{len(blocks)}（100% 對齊）｜總耗時：{time.time() - t_start:.1f}s"
    )
    return out_path


def collect_pdf_inputs(paths: Sequence[Path], recursive: bool = False) -> List[Path]:
    """Expand CLI file/directory arguments into a sorted list of PDF paths."""
    pdfs: List[Path] = []
    seen: set[Path] = set()
    for p in paths:
        if p.is_dir():
            it = p.rglob("*.pdf") if recursive else p.glob("*.pdf")
            for child in sorted(it):
                resolved = child.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    pdfs.append(child)
        elif p.is_file() and p.suffix.lower() == ".pdf":
            resolved = p.resolve()
            if resolved not in seen:
                seen.add(resolved)
                pdfs.append(p)
        else:
            print(f"[略過] 非 PDF 檔案或路徑不存在：{p}", file=sys.stderr)
    return pdfs


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="使用本機 Ollama 模型（預設 gemma4:12b）將雙欄英文學術 PDF 精譯為台灣繁體中文 Markdown。"
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        help="一或多個 PDF 檔案路徑或包含 PDF 的資料夾",
    )
    parser.add_argument(
        "-m",
        "--model",
        default=DEFAULT_MODEL,
        help=f"Ollama 模型名稱（預設：{DEFAULT_MODEL}，例如 gemma4:12b-it-qat 或 qwen3:14b）",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"Ollama API 位址（預設：{DEFAULT_HOST}）",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="單檔翻譯時可指定輸出 .md 路徑（預設與原 PDF 同目錄同名）",
    )
    parser.add_argument(
        "--suffix",
        default="",
        help="輸出檔名後綴（預設空字串，產出 <原檔名>.md；可設為 _zh 產出 <原檔名>_zh.md）",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"每批送給模型的最大段落數（預設：{DEFAULT_BATCH_SIZE}）",
    )
    parser.add_argument(
        "--max-batch-chars",
        type=int,
        default=DEFAULT_MAX_BATCH_CHARS,
        help=f"單批總字元上限，避免大表格／長段撐爆上下文（預設：{DEFAULT_MAX_BATCH_CHARS}）",
    )
    parser.add_argument(
        "--num-ctx",
        type=int,
        default=DEFAULT_NUM_CTX,
        help=f"Ollama 上下文視窗大小（預設：{DEFAULT_NUM_CTX}，RTX 2080 Ti 11 GB 安全預設）",
    )
    parser.add_argument(
        "--num-gpu",
        type=int,
        default=DEFAULT_NUM_GPU,
        help=f"載入至 GPU 的模型層數（預設：{DEFAULT_NUM_GPU}，專為 RTX 2080 Ti 控管顯存 < 8.5 GB；升級 16-24 GB+ 顯卡時可傳 -1 解除鎖定）",
    )
    parser.add_argument(
        "--cooldown",
        type=float,
        default=DEFAULT_COOLDOWN_SEC,
        help=f"批次間冷卻間隔秒數，降低長篇翻譯連續滿載黑屏風險（預設：{DEFAULT_COOLDOWN_SEC}）",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=0.2,
        help="模型採樣溫度（預設：0.2，較低以維持學術精確度）",
    )
    parser.add_argument(
        "--think",
        action="store_true",
        help="啟用模型思考模式（預設關閉以提升翻譯速度）",
    )
    parser.add_argument(
        "--translate-references",
        action="store_true",
        help="連同 References 區段一併送交模型（預設略過以節省時間並保留引用原文）",
    )
    parser.add_argument(
        "--no-frontmatter",
        action="store_true",
        help="不在 .md 檔頭加入 YAML frontmatter",
    )
    parser.add_argument(
        "--no-tables",
        action="store_true",
        help="停用自動表格偵測",
    )
    parser.add_argument(
        "--skip-figure-text",
        action="store_true",
        help="完全略過嵌入圖片內的文字標註（預設會過濾座標軸雜訊並以 `> **[圖內標註]**` 區分翻譯）",
    )
    parser.add_argument(
        "--no-resume",
        action="store_true",
        help="忽略先前的斷點續傳暫存檔，強制從頭重譯",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="當輸入為資料夾時，遞迴掃描子資料夾內的 PDF",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="單次 Ollama API 逾時秒數（預設：300）",
    )

    args = parser.parse_args(argv)
    pdfs = collect_pdf_inputs(args.inputs, recursive=args.recursive)
    if not pdfs:
        print("錯誤：未找到任何可翻譯的 PDF 檔案。", file=sys.stderr)
        return 1
    if args.output and len(pdfs) > 1:
        print("錯誤：同時處理多個 PDF 時無法使用 -o/--output，請改用 --suffix。", file=sys.stderr)
        return 1

    client = OllamaClient(
        host=args.host,
        model=args.model,
        num_ctx=args.num_ctx,
        num_gpu=args.num_gpu,
        temperature=args.temperature,
        think=args.think,
        timeout=args.timeout,
    )
    try:
        client.ensure_model_available()
    except Exception as exc:  # noqa: BLE001
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1

    failed = 0
    for idx, pdf in enumerate(pdfs, start=1):
        print(f"\n================ [{idx}/{len(pdfs)}] {pdf.name} ================", flush=True)
        try:
            translate_pdf(
                pdf,
                output_path=args.output,
                suffix=args.suffix,
                client=client,
                batch_size=max(1, args.batch_size),
                max_batch_chars=max(0, args.max_batch_chars),
                cooldown_sec=max(0.0, args.cooldown),
                skip_references=not args.translate_references,
                emit_frontmatter=not args.no_frontmatter,
                detect_tables=not args.no_tables,
                skip_figure_text=args.skip_figure_text,
                resume=not args.no_resume,
            )
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"[失敗] {pdf.name}：{exc}", file=sys.stderr)

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
