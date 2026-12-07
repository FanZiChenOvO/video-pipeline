@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"

set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo.
  echo  [x] 没找到 .venv\Scripts\python.exe
  echo      先双击「安装依赖.bat」把环境装好，再来打包。
  echo.
  pause
  exit /b 1
)

:menu
cls
echo.
echo  ============================================
echo    藕粉视频流水线  ·  打包
echo  ============================================
echo.
echo    1   只打程序（免安装版，出到 dist\ 里）
echo        约 1 分钟，不生成安装包
echo.
echo    2   打程序 + 安装包
echo        约 2 分钟，电脑里要装有 Inno Setup
echo.
echo    3   版本号 +1，再打程序 + 安装包
echo        发给别人新版用这个（1.0.2 会变 1.0.3）
echo.
echo    0   退出
echo.
set "CH="
set /p "CH=  输入数字后回车："

if "%CH%"=="1" goto only_exe
if "%CH%"=="2" goto with_setup
if "%CH%"=="3" goto bump_setup
if "%CH%"=="0" exit /b 0
goto menu

:only_exe
echo.
echo  打包前请确认两件事：
echo    1. dist 里的「藕粉视频流水线」已经关掉
echo    2. 没有资源管理器窗口停在 dist 文件夹里
echo.
pause
"%PY%" build_exe.py
goto finish

:with_setup
echo.
echo  打包前请确认两件事：
echo    1. dist 里的「藕粉视频流水线」已经关掉
echo    2. 没有资源管理器窗口停在 dist 文件夹里
echo.
pause
"%PY%" build_exe.py --installer
goto finish

:bump_setup
echo.
echo  这次会先把 version.py 的小版本号 +1（例如 1.0.2 变 1.0.3），
echo  再打程序 + 安装包。
echo.
pause
"%PY%" build_exe.py --bump --installer
goto finish

:finish
echo.
if errorlevel 1 (
  echo  [x] 打包失败。往上翻，最后几行红字/报错就是原因。
  echo      最常见的：dist 里的程序还开着、或者 Inno Setup 没装。
) else (
  echo  [ok] 打包完成，产物在 dist 里，这就给你打开。
  start "" "%~dp0dist"
)
echo.
pause
exit /b 0
