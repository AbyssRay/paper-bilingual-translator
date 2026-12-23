# 學術期刊繁體中文精譯與離線雙語閱讀器 (`paper-bilingual-translator`)

本專案採用**「翻譯產製」與「閱讀渲染」解耦的雙軌架構**，將英文雙欄學術期刊 PDF 精譯為台灣慣用學術繁體中文 Markdown（`.md`），並搭配完全離線（Zero-CDN）的單一 HTML 雙欄閱讀器進行同步對照閱讀。

```text
[Google Drive: Paper_Translate (僅第一層 PDF，忽略子資料夾)]
   │
   ├──► (軌道 A: extract_blocks.py + paper-bilingual-translator Skill) ──► [帶 sync 座標的 *_zh.md]
   │                                                                                 │
   └──► (軌道 B: BilingualReader.html — Zero-CDN 單一離線網頁) ◄─────────────────────┘
                     │
                     ▼
        [左：原版 PDF + 透明感應框 / 右：繁中譯文 + KaTeX 公式]
                 (支援左指右亮、右指左亮雙向同步對齊)
```

---

## 專案結構

```text
.
├── BilingualReader.html                     # 軌道 B：Zero-CDN 離線單檔雙欄閱讀器（目前版本：V3）
├── CHANGELOG.md                             # 版本更新紀錄
├── paper-bilingual-translator/              # 軌道 A：Antigravity Agent Skill
│   ├── SKILL.md                             # 三階段精譯工作流與 Google Drive 讀取規範
│   └── scripts/
│       └── extract_blocks.py                # PyMuPDF 通用 N 欄（Recursive XY-Cut）座標提取腳本
├── scripts/
│   ├── ollama_translate.py                  # 本機 Ollama 離線精譯管線（支援跨欄／跨頁合譯與拒答防呆）
│   └── realign_md.py                        # 舊版已翻譯 .md 免重譯重切與座標對齊工具
├── requirements.txt                         # Python 相依套件 (pymupdf)
└── README.md
```

---

## 完整工作流程（Workflow）

### 1. 前置準備
* **Python 環境**：安裝 `PyMuPDF`（用於 `extract_blocks.py`）：
  ```bash
  pip install -r requirements.txt
  ```
* **Google Drive 來源規範**：
  * 欲翻譯的英文期刊 `.pdf` 請直接放置於 Google Drive 的 **`Paper_Translate`** 資料夾**第一層**。
  * **僅讀取 `Paper_Translate` 資料夾內的直接檔案（Non-recursive），更深層的子資料夾將自動忽略不予處理。**

---

### 2. 軌道 A：PDF 座標提取與三階段精譯

#### 步驟 1：提取文字區塊與正規化座標
```bash
python3 paper-bilingual-translator/scripts/extract_blocks.py "paper.pdf" --format md -o "paper_extracted.md"
```
* 自動合併同行寬字距碎片、過濾頁首／版權頁尾與跨頁重複導覽列（首次出現保留翻譯、後續自動去重），並還原跨行連字號（hyphenation）。
* 採用 **Recursive XY-Cut** 通用 N 欄切分（支援單欄、雙欄論文、非對稱 Abstract、三欄簡報與底部卡片區），並具備欄位基準縮排與短尾行偵測，為每個段落生成 `0.0 ~ 1.0` 正規化座標標記：
  ```markdown
  <!-- sync: {"id": "p1_b12", "page": 1, "bbox": [0.0631, 0.5576, 0.1683, 0.5741]} -->
  ```
* 可選參數：`--skip-figure-text`（完全略過嵌入式圖片內文字；預設會過濾座標刻度雜訊並以 `> **[圖內標註]**` 區分呈現）、`--max-block-chars 1400`（超長單段於句末軟性切分）。

#### 步驟 2：三階段學術繁中精譯（`paper-bilingual-translator` Skill）
1. **Pass 1（全域語境與術語抽取）**：閱讀 Title、Abstract、章節標題與 Conclusions，建立英繁專有名詞對照表。
2. **Pass 2（結構化逐節精譯）**：逐節翻譯並完整保留每段上方的 `<!-- sync: ... -->` 標記；首次出現的關鍵術語採「繁體中文（原文）」格式標註。
3. **Pass 3（台灣學術繁中潤飾與公式鎖定）**：強制轉換為台灣慣用學術與工程詞彙（如：雷射、資訊、強健性、擔體、模擬、最佳化），鎖定所有 LaTeX 公式（`$...$`）與文獻引用編號，最終輸出 `<原檔名>_zh.md` 並寫回 `Paper_Translate` 資料夾。

#### 本機離線精譯（Ollama + `gemma4-12b-8k`｜RTX 2080 Ti 實測安全甜蜜點預設）
若希望於個人電腦完全離線將本機 PDF 精譯為相容 `BilingualReader.html` 的 `.md` 檔（零 API 費用），可使用內建的 [`scripts/ollama_translate.py`](./scripts/ollama_translate.py) 與 [`translate_drag_drop.bat`](./translate_drag_drop.bat)。

> **⚠️ 硬體規格註記（RTX 2080 Ti / 11 GB VRAM 實測安全預設）**
> 目前預設參數（`model=gemma4-12b-8k`、`num_ctx=4096`、`num_gpu=34`、`batch_size=4`、`max_batch_chars=2800`、`cooldown=0.5s`）是專為 **RTX 2080 Ti（11 GB VRAM）** 實測調校的防黑屏高效甜蜜點——將專用顯存精準穩控在 **~8.5 GB**、GPU 使用率 ~77%、核心溫度 ~49 °C（低噪音且遠離黑屏風險），速度大幅優於 `8K / 25 GPU`。
> 若翻譯時會同時開啟大量瀏覽器分頁或影片，可將 `--num-gpu` 略降至 `33` 保留額外顯存緩衝；若改做長篇文獻彙整需要 8K 上下文，可改傳 `--num-ctx 8192 --num-gpu 25`。
> **未來升級更高顯存顯卡（如 16–24 GB+ VRAM）時**，可將 `--num-gpu` 改為 `-1`（交由 Ollama 全層載入 GPU）、視顯存調高 `--num-ctx`（例如 `16384`）並改用原版 `gemma4:12b` 或更大模型。

1. **設定 Windows 系統環境變數壓縮 KV Cache**（須設於系統環境變數並**完全關閉重啟 Ollama** 才會對背景服務生效）：
   ```powershell
   setx OLLAMA_FLASH_ATTENTION 1
   setx OLLAMA_KV_CACHE_TYPE q8_0
   ```
2. **建立安全底座模型 `gemma4-12b-8k`**（翻譯腳本會於 API 呼叫時覆蓋為 `num_ctx=4096`、`num_gpu=34`）：
   ```bash
   ollama pull gemma4:12b
   ```
   建立 `Modelfile`：
   ```dockerfile
   FROM gemma4:12b
   PARAMETER num_ctx 8192
   PARAMETER num_gpu 25
   ```
   執行建立：
   ```bash
   ollama create gemma4-12b-8k -f Modelfile
   ```
3. **Windows 最簡用法**：直接將一或多個 `.pdf` 檔（或資料夾）拖曳至專案根目錄的 [`translate_drag_drop.bat`](./translate_drag_drop.bat) 圖示上放開，即會以安全甜蜜點模式自動在原 PDF 同目錄產出同名 `.md`（中斷後重新拖曳同一 PDF 會自動從 `.ollama_cache.json` 接續進度）。
4. **命令列用法**：
   ```bash
   # 使用 RTX 2080 Ti 實測預設參數（gemma4-12b-8k, num_ctx=4096, num_gpu=34）
   python scripts/ollama_translate.py "paper.pdf"

   # 若想完全略過圖表內嵌文字標註：
   python scripts/ollama_translate.py "paper.pdf" --skip-figure-text

   # 未來升級高階顯卡（16-24 GB+ VRAM）解除層數鎖定範例：
   python scripts/ollama_translate.py "./pdfs" --model gemma4:12b --num-gpu -1 --num-ctx 16384 --cooldown 0
   ```
   * 由 Python 程式 100% 鎖定 `<!-- sync: ... -->` 座標與 YAML frontmatter、自動略過 References 區段、跨欄／跨頁斷句先合譯再切回原版面區塊、雙重上限分批（最多 4 塊且單批 $\le 2800$ 字元）、支援斷點續傳（`.ollama_cache.json`），並自動執行 Pass 3 KaTeX 語法修正、LLM 拒答攔截與台灣化工／工程詞彙檢查。

#### 舊版已翻譯 `.md` 免重譯重切與座標對齊（`scripts/realign_md.py`）
若你手邊已有**過去以舊版切塊器翻譯好的 `.md` 檔**（例如曾出現頁尾單字切碎／LLM 拒答，或多個段落黏成單一超大區塊），不需重新花時間或 API 費用精譯，直接執行 [`scripts/realign_md.py`](./scripts/realign_md.py) 即可在 **0 LLM 呼叫**下重新切分並對齊至新版座標：

```bash
# 另存為新檔檢視（建議先用 -o 比對）
python3 scripts/realign_md.py "paper.pdf" "paper.md" -o "paper_realigned.md"

# 直接原地覆蓋更新原本的 .md
python3 scripts/realign_md.py "paper.pdf" "paper.md"
```
* **運作方式**：以新版 `extract_blocks.py` 重新計算原版 PDF 的精準段落與三線表 `bbox`，接著透過同頁座標重疊對應舊版譯文——自動清除頁尾碎片與 LLM 拒答文字、原封不動保留 1 對 1 段落、保護新版還原出的 Markdown 表格不被舊碎塊覆蓋，並對「1 對 N」的超大黏死段落使用**動態規劃（DP）錨點句對齊**（比對文獻引用、年份、數值單位、圖表編號與字數比例），在中文句號處精準拆回各個獨立段落。
* 可選參數：`--retranslate-tables`（僅針對新版還原出且舊檔缺少表格語法的 Markdown 表格呼叫本機 Ollama 補譯，不重譯正文）、`--no-tables`（停用表格偵測）、`--skip-figure-text`（略過圖片內文字標註）。

---

### 3. 軌道 B：離線雙欄同步閱讀（`BilingualReader.html`）

1. 直接雙擊本機的 `BilingualReader.html`（支援 `file://` 協議，無需任何網路連線或外部 CDN，內建 `PDF.js`、`marked.js` 與 `KaTeX` 及其字型）。
2. 點擊工具列按鈕（或直接將檔案拖曳進視窗）載入原版 `.pdf` 與翻譯後的 `*_zh.md`。
3. 享受**左指右亮、右指左亮**的雙向懸停高亮與平滑置中捲動對照體驗，並可隨時縮放 PDF、拖曳調整左右欄寬度或切換閱讀設定：
   * 按 **`S`** 鍵可快速開關「同步對齊」，避免滑鼠游標移往工具列時誤觸其他段落而跑開；暫停時會鎖定當前高亮段落，點擊任一段落仍可單次手動對齊。
   * 按 **`A`** 鍵或點擊工具列**「符合寬度」**可立即將 PDF 縮放至符合左欄寬度並切換為連續捲動模式。
   * 工具列支援**輸入頁碼按 `Enter` 跳轉**與上／下一頁按鈕，並可按 **`P`** 鍵切換**「符合完整一頁」**（自動依視窗寬高縮放顯示完整單頁，並可用**滑鼠滾輪**或 `PageUp`／`PageDown` 快速翻頁，右側雙向同步時也會自動切頁）。
   * 按 **`B`** 鍵或點擊工具列**「📑 側邊欄」**可開啟／隱藏左側邊欄，檢視**「頁面縮圖」**與**「PDF 書籤目錄」**，點擊即可直接跳轉至對應頁面。
   * 點擊工具列左上角的 **`V3`** 標記可開啟內建的快捷鍵與版本更新紀錄視窗。

---

### 4. 版本發布與雲端同步流程（Release Workflow）

每次更新 `BilingualReader.html` 並推送（`git push`）至 GitHub 時，需同步執行以下發布流程：
1. 更新 `BilingualReader.html` 內的 `<title>`、工具列版本徽章（`V<N>`）與內建版本更新紀錄視窗，並同步維護 [`CHANGELOG.md`](./CHANGELOG.md) 與 `README.md`。
2. 提交並推送變更至 GitHub 遠端儲存庫（`git push`）。
3. 將最新版的 `BilingualReader.html` 更名為 **`BilingualReader_V<版本號>.html`**（例如 `BilingualReader_V3.html`），上傳至 Google Drive 的 **`Paper_Translate` 資料夾主層**（Folder ID: `1tSvWXtaXRlWVBxhE9dV8ABa9OCXloIlI`）：
   ```bash
   cp BilingualReader.html /tmp/BilingualReader_V3.html
   gdrive mutate upload /tmp/BilingualReader_V3.html --parent 1tSvWXtaXRlWVBxhE9dV8ABa9OCXloIlI --mime-type "text/html"
   ```
   （若同版號檔案已存在於主層，則以 `gdrive mutate update <FILE_ID> /tmp/BilingualReader_V<N>.html` 原地更新。）

---

## 版本更新紀錄

目前版本：**V3**（完整變更請見 [`CHANGELOG.md`](./CHANGELOG.md)）。
* **V3 (2026-12-10)**：新增 `A` 鍵「符合寬度」快捷鍵與提示徽章、內建 KaTeX 數學公式渲染自動容錯（自動修正 `\,^` 等間距指令緊接上下標所造成的紅字解析錯誤）、更新 `V3` 彈出說明視窗與 `SKILL.md` Pass 3 KaTeX 防呆規範。
* **V2 (2026-11-23)**：新增 `S` 鍵「同步對齊」快捷鍵與高亮鎖定、頁碼輸入跳轉與上／下一頁控制、`P` 鍵「符合完整一頁」（支援滑鼠滾輪快速翻頁）、`B` 鍵可隱藏側邊欄（頁面縮圖與 PDF 書籤跳轉）、修正放大 PDF 時水平捲軸無法捲至左右邊界的問題、新增工具列 `V2` 版本更新紀錄視窗，並建立推送同步上傳 `BilingualReader_V<N>.html` 至 Google Drive `Paper_Translate` 主層的發布流程。
* **V1 (2026-11-23)**：初始版本發布（雙欄座標提取、三階段繁中精譯與 Zero-CDN 離線雙欄閱讀器）。
