@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
title SimWorld - Bang Theo Doi The Gioi (Chi doc)

echo Dang khoi dong Bang Theo Doi SimWorld tai http://127.0.0.1:8765 ...
echo (Se tu dong mo trinh duyet khi may chu san sang; tu thu cong ke tiep neu 8765 bi chiem)
echo.

python viewer\server.py --open-browser
if errorlevel 1 (
    echo.
    echo [LOI] Khong the khoi dong may chu Python. Vui long kiem tra cai dat Python 3 trong PATH.
    pause
)
endlocal
