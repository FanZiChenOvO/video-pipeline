"""程序根目录的唯一来源。

开发时 = 代码所在目录；打包成 exe 后 = exe 所在目录（不是 PyInstaller 的
_internal 临时目录）。web / assets / tools / schema / config 这些资源，和
data / 素材库 / ai库 / 工程 这些数据，全都相对这一个根 —— 整个文件夹搬到
哪都能跑，装到 Program Files 也不会去找错地方。

之所以要单独一个模块：以前 11 个文件各自写
    ROOT = Path(__file__).resolve().parent
打进包里以后 __file__ 指向 _internal/app.pyc，ROOT 就变成 _internal，
静态目录、ffmpeg、数据库全找不到。现在只在这里判断一次。
"""
from __future__ import annotations

import sys
from pathlib import Path


def _detect() -> Path:
    if getattr(sys, "frozen", False):
        # PyInstaller：sys.executable 就是 exe 本体，它的同级才是"程序目录"
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


ROOT = _detect()

# 别名，读代码时更清楚
APP_DIR = ROOT


def data_path(*parts: str) -> Path:
    """data/ 下的路径，保证父目录存在。"""
    p = ROOT.joinpath("data", *parts)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))
