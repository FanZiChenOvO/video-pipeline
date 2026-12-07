@echo off
chcp 65001 >nul
cd /d "%~dp0"
title video-pipeline 8787

echo ============================================
echo   素材库 / 分镜工具
echo   http://127.0.0.1:8787
echo   关掉这个窗口或按 Ctrl+C 就停止服务
echo ============================================
echo.

netstat -ano | findstr ":8787" | findstr LISTENING >nul
if not errorlevel 1 (
  echo 8787 已经有人在跑了，直接开浏览器。
  start "" http://127.0.0.1:8787
  timeout /t 3 >nul
  exit /b
)

rem 用项目自带的虚拟环境：系统里那个 python 不一定装了 fastapi，之前就是栽在这
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo 还没装运行环境。先双击「安装依赖.bat」，然后回来再双击这个。
  echo.
  pause
  exit /b
)

start "" /b powershell -NoProfile -Command "Start-Sleep -Seconds 4; Start-Process 'http://127.0.0.1:8787'"

"%PY%" app.py

echo.
echo 服务已停止。
pause
