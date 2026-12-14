@echo off
chcp 65001 >nul
setlocal

rem ============================================================================
rem  Local Ollama Academic PDF Translator - Windows Drag-and-Drop Launcher
rem  Usage: Drag and drop one or more .pdf files (or folders) onto this .bat
rem  Output: Same folder & basename .md (100% compatible with BilingualReader.html)
rem ============================================================================

rem Change model here if needed (e.g. gemma4:12b, gemma4:12b-it-qat, qwen3:14b)
set "MODEL=gemma4:12b"
set "NUM_CTX=8192"
set "BATCH_SIZE=6"

rem Force UTF-8 output for Python on Windows
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

rem VRAM-saving hints for 11-12GB GPUs (e.g. RTX 2080 Ti)
set "OLLAMA_FLASH_ATTENTION=1"
set "OLLAMA_KV_CACHE_TYPE=q8_0"

if "%~1"=="" (
    echo.
    echo [Usage] Drag and drop one or more .pdf files or folders onto this .bat file.
    echo         Default model: %MODEL%
    echo.
    pause
    exit /b 1
)

set "SCRIPT_DIR=%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [Error] python not found. Please install Python 3.10+ and check "Add Python to PATH".
    pause
    exit /b 1
)

python -c "import pymupdf" >nul 2>nul
if errorlevel 1 (
    echo [Info] Installing pymupdf...
    python -m pip install -r "%SCRIPT_DIR%requirements.txt"
    if errorlevel 1 (
        echo [Error] Failed to install pymupdf. Please run: pip install pymupdf
        pause
        exit /b 1
    )
)

echo.
echo Starting local Ollama translation with model [%MODEL%]...
echo.
python "%SCRIPT_DIR%scripts\ollama_translate.py" --model "%MODEL%" --num-ctx %NUM_CTX% --batch-size %BATCH_SIZE% %*

echo.
if errorlevel 1 (
    echo [Warning] Translation ended with errors. Check messages above (re-drag PDF to resume).
) else (
    echo [Done] Translation completed! Open the PDF and .md in BilingualReader.html.
)
echo.
pause
endlocal
