"""清理角色库里「库里已经不认」的图片和音频。

为什么会有这类文件：早期删角色只删数据库记录、删剧照只改数组，磁盘上的
文件没人管，越积越多（2026-12-03 一次清出 111 个文件 370MB）。现在
app.py 的删除路径会同步清盘，这个脚本只是兜底，用来核对历史遗留。

用法：
    .venv\\Scripts\\python.exe tools\\clean_char_orphans.py        # 只报告，不删
    .venv\\Scripts\\python.exe tools\\clean_char_orphans.py --yes  # 真删

删之前会在 data/tmp/ 留一份清单（路径、大小、md5），删完复核所有引用文件
都还在；有任何引用文件对不上就报错退出。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import imgthumb  # noqa: E402

DB = ROOT / "data" / "library.db"
CHARS = ROOT / "data" / "characters"
THUMBS = ROOT / "data" / "thumbs" / "char"


def norm(p) -> str:
    if isinstance(p, str):
        return p.replace("\\", "/")
    return (p or {}).get("path", "").replace("\\", "/")


def load_refs() -> set[str]:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    refs: set[str] = set()
    for r in conn.execute(
            "select id,ref_images,stills,voice_ref,emotion_audios from characters"):
        for k in ("ref_images", "stills"):
            for p in json.loads(r[k] or "[]"):
                refs.add(norm(p))
        if r["voice_ref"]:
            refs.add(norm(r["voice_ref"]))
        ea = json.loads(r["emotion_audios"] or "{}")
        for v in (ea.values() if isinstance(ea, dict) else []):
            if isinstance(v, str) and v:
                refs.add(norm(v))
    conn.close()
    return refs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true", help="真的删，不加只报告")
    args = ap.parse_args()

    refs = load_refs()
    if not refs:
        print("引用列表是空的，八成数据库路径不对，停手。")
        return 1

    orphans = []
    for f in CHARS.rglob("*"):
        if f.is_file() and f.relative_to(ROOT).as_posix() not in refs:
            orphans.append(f)

    total = sum(f.stat().st_size for f in orphans)
    print("库里引用 %d 个文件；磁盘上多出来 %d 个，%.1f MB"
          % (len(refs), len(orphans), total / 1048576))
    if not orphans:
        return 0
    if not args.yes:
        for f in sorted(orphans, key=lambda p: -p.stat().st_size)[:10]:
            print("   %-52s %6.2f MB" % (f.relative_to(ROOT).as_posix(),
                                         f.stat().st_size / 1048576))
        print("\n加 --yes 才会真删。")
        return 0

    items, deleted, fail, freed = [], 0, 0, 0
    for f in orphans:
        rel = f.relative_to(ROOT).as_posix()
        try:
            st = f.stat()
            digest = hashlib.md5(f.read_bytes()).hexdigest()[:12]
            f.unlink()
            deleted += 1
            freed += st.st_size
            items.append({"path": rel, "size": st.st_size, "md5": digest,
                          "mtime": st.st_mtime})
        except OSError as e:
            fail += 1
            items.append({"path": rel, "error": str(e)[:120]})
            continue
        for w in (200, 420):
            try:
                cf = imgthumb.cache_file(f, w, THUMBS)
                if cf.exists():
                    cf.unlink()
            except OSError:
                pass

    left = [p for p in refs if not (ROOT / p).exists()]
    log = ROOT / "data" / "tmp" / ("角色库清理清单_%s.json" % datetime.now().strftime("%Y%m%d-%H%M%S"))
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(json.dumps({"deleted": deleted, "failed": fail, "freed_bytes": freed,
                               "refs_ok": not left, "items": items},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    print("删了 %d 个，失败 %d 个，释放 %.1f MB" % (deleted, fail, freed / 1048576))
    print("清单：%s" % log)
    if left:
        print("!! 有 %d 个被引用的文件不见了：%s" % (len(left), left[:5]))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
