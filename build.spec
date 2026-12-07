# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（onedir）。

为什么是 onedir 不是 onefile：tools/ffmpeg 有 139MB，onefile 每次启动都要
把它解压到临时目录，冷启动慢到没法用，还更容易被杀软拦。

为什么 web/assets/tools/schema/config 不放进 _internal：
    打包时只塞 Python 代码和第三方库；页面、图标、ffmpeg、默认配置由
    build_exe.py 复制到 exe 同级。这样 paths.ROOT（= exe 所在目录）下面的
    老写法 ROOT/"web" 全部照旧，不用改一行业务代码；对方改个 html 也不用
    重新打包。
"""
from PyInstaller.utils.hooks import collect_all

from pathlib import Path
# 版本资源（exe 右键属性里那一栏）由 build_exe.py 按 version.py 生成。
# 手动跑 pyinstaller build.spec 时可能还没生成 —— 缺了就退回"无版本信息"，
# 不要因为一个显示用的字段把打包卡死。
_vf = Path("build/version_info.txt")
_version_file = str(_vf) if _vf.exists() else None

datas, binaries, hidden = [], [], []
# pywebview 在 Windows 走 WebView2，靠 pythonnet/clr 反射调用，静态分析看不到
for pkg in ("webview", "pythonnet", "clr_loader"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hidden += h

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden + [
        # uvicorn 这几处是按字符串挑实现的，不写进来打包后会 ImportError
        "uvicorn.logging",
        "uvicorn.loops.auto",
        "uvicorn.loops.asyncio",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.http.h11_impl",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan.on",
    ],
    hookspath=[],
    runtime_hooks=[],
    # tkinter 只在 pywebview 找不到后端时才用，Windows 上走 WebView2，省 10MB
    excludes=["tkinter", "unittest", "pydoc", "doctest", "pytest", "setuptools"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="藕粉视频流水线",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,                 # UPX 会让杀软误报率明显上升，不压
    console=False,             # 双击不弹黑框；日志进 logs/app.log
    disable_windowed_traceback=False,   # 崩溃时给个能看懂的详情框，别只闪一下
    icon="assets/app.ico",
    version=_version_file,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="藕粉视频流水线",
)
