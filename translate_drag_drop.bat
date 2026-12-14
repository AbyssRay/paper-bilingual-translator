@echo off
chcp 65001 >nul
setlocal

REM ============================================================================
REM  學術 PDF 本機 Ollama 繁中精譯 — Windows 滑鼠拖曳啟動腳本
REM  使用方式：將一或多個 .pdf 檔（或資料夾）直接拖曳到此 .bat 圖示上放開
REM  產出位置：原 PDF 相同資料夾內的同名 .md 檔（100% 相容 BilingualReader.html）
REM ============================================================================

REM 可依需求切換模型，例如：gemma4:12b、gemma4:12b-it-qat、qwen3:14b
set "MODEL=gemma4:12b"
set "NUM_CTX=8192"
set "BATCH_SIZE=6"

REM 建議給 RTX 2080 Ti (11GB VRAM) 等顯卡的省 VRAM 環境變數（若由本機自啟 Ollama 時生效）
set "OLLAMA_FLASH_ATTENTION=1"
set "OLLAMA_KV_CACHE_TYPE=q8_0"

if "%~1"=="" (
    echo.
    echo [使用方式] 請直接將一或多個 .pdf 檔案（或資料夾）拖曳到此檔案圖示上放開！
    echo            目前預設模型：%MODEL%
    echo.
    pause
    exit /b 1
)

set "SCRIPT_DIR=%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [錯誤] 找不到 python 指令，請先安裝 Python 3.10+ 並勾選 "Add Python to PATH"。
    pause
    exit /b 1
)

python -c "import pymupdf" >nul 2>nul
if errorlevel 1 (
    echo [提示] 尚未安裝 pymupdf，正在自動安裝...
    python -m pip install -r "%SCRIPT_DIR%requirements.txt"
    if errorlevel 1 (
        echo [錯誤] 安裝 pymupdf 失敗，請手動執行：pip install pymupdf
        pause
        exit /b 1
    )
)

echo.
echo 正在使用 Ollama 模型 [%MODEL%] 進行三階段繁體中文精譯...
echo.
python "%SCRIPT_DIR%scripts\ollama_translate.py" --model "%MODEL%" --num-ctx %NUM_CTX% --batch-size %BATCH_SIZE% %*

echo.
if errorlevel 1 (
    echo [提醒] 翻譯過程中發生錯誤，請檢視上方訊息（可重新拖曳以斷點續傳）。
) else (
    echo [完成] 全部翻譯完成！可直接將原 PDF 與產出的 .md 拖入 BilingualReader.html 閱讀。
)
echo.
pause
endlocal
