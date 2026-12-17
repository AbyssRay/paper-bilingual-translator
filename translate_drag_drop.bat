@echo off
chcp 65001 >nul
setlocal

rem ============================================================================
rem  Local Ollama Academic PDF Translator - Windows Drag-and-Drop Launcher
rem  Usage: Drag and drop one or more .pdf files or folders onto this .bat
rem  Output: Same folder & basename .md - 100% compatible with BilingualReader.html
rem
rem  [Hardware Profile: RTX 2080 Ti - 11 GB VRAM Verified Sweet-Spot Defaults]
rem    - Model: gemma4-12b-8k [overridden via API to num_ctx=4096 + num_gpu=34]
rem    - Verified on RTX 2080 Ti: dedicated VRAM ~8.5 GB, ~77% GPU util, ~49 C
rem    - Note: Set OLLAMA_FLASH_ATTENTION=1 and OLLAMA_KV_CACHE_TYPE=q8_0 in
rem      Windows System Environment Variables and restart Ollama for KV cache
rem      compression to take effect on the background Ollama server.
rem    - Future GPU upgrade [16-24+ GB VRAM]: set NUM_GPU=-1 and raise NUM_CTX.
rem ============================================================================

set "MODEL=gemma4-12b-8k"
set "NUM_CTX=4096"
set "NUM_GPU=34"
set "BATCH_SIZE=4"
set "MAX_BATCH_CHARS=2800"
set "COOLDOWN=0.5"

rem Force UTF-8 output for Python on Windows
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if "%~1"=="" goto :usage

set "SCRIPT_DIR=%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [Error] python not found. Please install Python 3.10+ and check Add Python to PATH.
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
echo Starting local Ollama translation [RTX 2080 Ti safe mode]...
echo   Model: %MODEL% / num_ctx=%NUM_CTX% / num_gpu=%NUM_GPU% / max_batch_chars=%MAX_BATCH_CHARS% / cooldown=%COOLDOWN%s
echo.
python "%SCRIPT_DIR%scripts\ollama_translate.py" --model "%MODEL%" --num-ctx %NUM_CTX% --num-gpu %NUM_GPU% --batch-size %BATCH_SIZE% --max-batch-chars %MAX_BATCH_CHARS% --cooldown %COOLDOWN% %*

echo.
if errorlevel 1 (
    echo [Warning] Translation ended with errors. Check messages above - re-drag PDF to resume.
) else (
    echo [Done] Translation completed! Open the PDF and .md in BilingualReader.html.
)
echo.
pause
endlocal
exit /b 0

:usage
echo.
echo [Usage] Drag and drop one or more .pdf files or folders onto this .bat file.
echo         Safe profile [RTX 2080 Ti]: %MODEL% / num_ctx=%NUM_CTX% / num_gpu=%NUM_GPU%
echo.
pause
endlocal
exit /b 1
