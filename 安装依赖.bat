@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 安装运行环境

echo ============================================
echo   第一次用、或者换电脑后，先跑这个
echo   只做一次，装完以后直接双击「启动.bat」
echo ============================================
echo.

if not exist ".venv\Scripts\python.exe" (
  echo [1/2] 建虚拟环境...
  python -m venv .venv
  if errorlevel 1 goto nopython
) else (
  echo [1/2] 虚拟环境已经有了，跳过
)

echo.
echo [2/2] 装依赖（fastapi / uvicorn / pillow 等）...
".venv\Scripts\python.exe" -m pip install --upgrade pip -q
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto pipfail

echo.
echo 装完了。以后双击「启动.bat」就能用。
echo.
pause
exit /b 0

:nopython
echo.
echo 没找到 python：这台机器还没装 Python，或者装的时候没勾"加入 PATH"。
echo 去 python.org 装一个 3.11 以上的版本，装的时候勾上 Add python.exe to PATH，再回来跑这个。
echo.
pause
exit /b 1

:pipfail
echo.
echo 依赖没装成功，多半是网络问题。可以换个源再试：
echo   .venv\Scripts\python.exe -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
echo.
pause
exit /b 1
