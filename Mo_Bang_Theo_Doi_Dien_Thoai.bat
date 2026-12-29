@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
title SimWorld - Bang Theo Doi The Gioi (Dien thoai LAN / Tailscale - Chi doc)

echo ================================================================
echo   KHOI DONG SO TAY THE GIOI SIMWORLD CHO DIEN THOAI (CHI DOC)
echo   Che do: 0.0.0.0:8765 (SQLite mode=ro, chan POST/PUT/DELETE/PATCH)
echo ================================================================
echo.

python viewer\server.py --host 0.0.0.0 --port 8765
if errorlevel 1 (
    echo.
    echo [LOI] Khong the khoi dong may chu Python. Vui long kiem tra cai dat Python 3 trong PATH.
    pause
)
endlocal
