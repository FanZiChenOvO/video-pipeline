"""打迁移包。

把项目压成一个 zip，换到别的机器解压即可继续，不用重新配置。

包含：代码、配置（含 API Key）、数据库快照、参考音频、工作日志
排除：__pycache__、运行日志、SQLite 的 wal/shm 临时文件

用法（在 video-pipeline 目录下）：
    python pack.py                 # 打完整包，含 API Key
    python pack.py --no-key        # 不含 API Key，换机器后自己填
    python pack.py -o D:/x.zip     # 指定输出位置

数据库用 sqlite3 的 backup API 导出，服务正在跑也能拿到一致快照，
不会拷到写了一半的库。
"""
from __future__ import annotations

import argparse
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent      # video-pipeline
WS = ROOT.parent                            # 工作区根（含 .workbuddy）

SKIP_DIRS = {"__pycache__", ".git", ".idea", "node_modules", ".pytest_cache"}
SKIP_SUFFIX = {".pyc", ".pyo", ".log"}
SKIP_FILES = {"server.log"}


def snapshot_db(src: Path, dest: Path) -> bool:
    """把 SQLite 库备份成干净的单文件副本。

    注意：with sqlite3.connect(...) 只提交事务、不关闭连接，
    不显式 close 的话 Windows 会占着文件句柄，临时目录删不掉。
    """
    if not src.exists():
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(src))
    out = sqlite3.connect(str(dest))
    try:
        conn.backup(out)
    finally:
        out.close()
        conn.close()
    return True


def collect(include_key: bool) -> list[tuple[Path, Path]]:
    """返回 [(磁盘路径, zip 内路径)]。"""
    items: list[tuple[Path, Path]] = []

    for p in sorted(ROOT.rglob("*")):
        if p.is_dir():
            continue
        if any(part in SKIP_DIRS for part in p.relative_to(ROOT).parts):
            continue
        if p.suffix in SKIP_SUFFIX or p.name in SKIP_FILES:
            continue
        if p.name.startswith("library.db"):
            continue                                  # 单独做成快照
        if p.name == "api.env" and not include_key:
            continue
        items.append((p, Path("video-pipeline") / p.relative_to(ROOT)))

    mem = WS / ".workbuddy" / "memory"
    if mem.is_dir():
        for p in sorted(mem.rglob("*")):
            if p.is_file():
                items.append((p, Path(".workbuddy/memory") / p.relative_to(mem)))

    return items


def main() -> int:
    ap = argparse.ArgumentParser(description="打迁移包")
    ap.add_argument("--no-key", action="store_true", help="不含 API Key")
    ap.add_argument("-o", "--out", default="", help="输出 zip 路径")
    args = ap.parse_args()

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    out = Path(args.out) if args.out else WS / f"migrate-{stamp}.zip"

    db_src = ROOT / "data" / "library.db"
    items = collect(include_key=not args.no_key)

    with tempfile.TemporaryDirectory() as tmp:
        db_snap = Path(tmp) / "library.db"
        has_db = snapshot_db(db_src, db_snap)

        out.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for src, arc in items:
                z.write(src, arc.as_posix())
            if has_db:
                z.write(db_snap, "video-pipeline/data/library.db")

    size = out.stat().st_size
    n = len(items) + (1 if has_db else 0)
    print(f"打包完成：{out}")
    print(f"  {n} 个文件，{size / 1024:.0f} KB")
    print(f"  数据库快照：{'已包含' if has_db else '无（还没有数据库）'}")
    print(f"  API Key：{'已包含（注意别外传）' if not args.no_key else '未包含，换机器后去 /settings 填'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
