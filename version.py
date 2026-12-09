"""版本号的唯一来源。

改版本只改这里，其它地方全都读它：

  · exe 文件属性（右键 → 属性 → 详细信息）      ← build_exe.py 生成 version_info
  · 安装包文件名 藕粉视频流水线_安装包_1.0.0.exe ← build_exe.py 传给 ISCC
  · 页面右上角的小字 v1.0.0                      ← /api/version
  · 设置页「关于」里的版本 / 构建日期 / 程序目录

BUILD_DATE 由 build_exe.py 打包时自动写成当天，不用手改。
开发模式（直接跑 python app.py）显示 dev，不显示日期 —— 免得把源码目录里的
旧日期当成"当前版本"。

版本号规则（发版时递增）：
  1.0.0 → 1.0.1  小修补、改文案、修 bug
  1.0.1 → 1.1.0  加功能，但不破坏已有数据
  1.1.0 → 2.0.0  数据库结构大改 / 不能直接覆盖安装
"""
from __future__ import annotations

import sys

APP_NAME = "藕粉视频流水线"

APP_VERSION = "1.0.14"

# build_exe.py 打包前会改成当天日期（YYYY-MM-DD）。
# 它会留在文件里，所以源码模式下不能直接显示 —— 那是"上次打包那天"，
# 不是"现在跑的这版"。full_text() 按 frozen 判断。
BUILD_DATE = "2026-12-09"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def is_dev() -> bool:
    return not is_frozen()


def version_text() -> str:
    return f"v{APP_VERSION}"


def full_text() -> str:
    """页面/日志用：打包版 v1.0.0 · 2026-12-06，源码模式 v1.0.0 · dev"""
    if not is_frozen():
        return f"v{APP_VERSION} · dev"
    return f"v{APP_VERSION} · {BUILD_DATE or 'dev'}"
