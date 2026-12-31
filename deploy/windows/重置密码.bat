@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1
if exist "A Cat Girl.exe" (
    "A Cat Girl.exe" --reset-password
) else if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m catgirl.auth
) else (
    echo 未找到运行环境，请先启动一次一只猫娘。
    pause
    exit /b 1
)
set "result=%errorlevel%"
pause
exit /b %result%
