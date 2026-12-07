"""把一整个文件夹的素材批量切条入库（素材库）。

切法：ffmpeg 场景检测找切点 → 单条超过 max-clip 秒的等分 → 短于 min-clip 的丢掉。
标签：按子文件夹名给一个「主体内容」标签（父目录下的散文件给「未分类」）。
文件：硬链接进 素材库/<品类>/原片/（同盘不占额外空间），原目录不动。

    python tools/import_batch.py --root "E:\\jianji\\固​定资产\\sucai" --dry-run
    python tools/import_batch.py --root "..." --run --limit 3
    python tools/import_batch.py --root "..." --run

--run 之后可以再跑一次 --fill-frames 补详情帧和胶片条（第一轮只抽封面，快）。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

import media  # noqa: E402
import store  # noqa: E402

VIDEO_EXT = (".mp4", ".mov", ".mkv", ".avi", ".flv", ".m4v", ".webm")

# 子文件夹 → 主体内容标签。库里没有的标签会自动建。
GROUPS = {
    "qita": "其他素材",
    "九孔藕": "原料藕",
    "产品空镜": "桌面空镜",
    "假藕粉添加剂": "假藕粉添加剂",
    "失眠": "失眠场景",
    "挖藕、藕塘场景": "藕田",
    "脸上干干巴巴": "皮肤干燥",
    "藕粉冲泡 错误": "冲泡错误",
    "藕粉冲泡好成品": "藕粉冲调",
    "藕粉加工场景": "工厂车间",
    "藕粉片片细节展示": "藕粉片细节",
    "观众喝藕粉场景": "藕粉成品羹",
}
ROOT_GROUP = "未分类"
# 整条不切的组：参考片/竞品长视频，切碎反而没法看
NO_CUT = {"qita"}

BAD = re.compile(r'[\\/:*?"<>|\r\n\t]')


def safe(name: str, limit: int = 60) -> str:
    s = BAD.sub("_", (name or "").strip()).strip(". ")
    return (s[:limit] or "未命名").strip()


def cat_folder(cid: str) -> str:
    names = {c["id"]: c["name"] for c in store.list_categories()}
    return safe(names.get(cid, "未分类"))


def plan_cuts(path: str, dur: float, max_clip: float, min_clip: float) -> list[tuple[float, float]]:
    """返回要切的段。场景点之间是一个镜头，太长的等分，太短的丢掉。"""
    try:
        cuts = media.scene_times(path, 0.0, dur, threshold=0.3, max_n=400)
    except Exception:
        cuts = []
    bounds = [0.0] + [c for c in cuts if 0.05 < c < dur - 0.05] + [dur]
    segs: list[tuple[float, float]] = []
    for a, b in zip(bounds, bounds[1:]):
        span = b - a
        if span < min_clip:
            continue
        if span <= max_clip:
            segs.append((a, b))
        else:
            k = math.ceil(span / max_clip)
            step = span / k
            segs.extend((a + i * step, a + (i + 1) * step) for i in range(k))
    if len(segs) >= 2 and segs[-1][1] - segs[-1][0] < min_clip:
        segs.pop()
    return [(round(a, 3), round(b, 3)) for a, b in segs]


def collect(root: Path, include_root: bool) -> list[tuple[Path, str]]:
    """(路径, 组名)。组名 = 一级子文件夹名；根目录下的散文件给「未分类」。"""
    out: list[tuple[Path, str]] = []
    for p in sorted(root.iterdir()):
        if p.is_dir():
            for cur, _dirs, files in os.walk(p):
                for f in sorted(files):
                    if f.lower().endswith(VIDEO_EXT):
                        out.append((Path(cur) / f, p.name))
        elif include_root and p.suffix.lower() in VIDEO_EXT:
            out.append((p, ROOT_GROUP))
    return out


def import_files(args) -> None:
    root = Path(args.root)
    items = collect(root, args.include_root)
    if args.limit:
        items = items[: args.limit]
    if not items:
        print("没找到视频")
        return

    store.init_db()
    cat_id = args.category
    folder = cat_folder(cat_id)
    dest_dir = store.LIBRARY_DIR / folder / "原片"
    dest_dir.mkdir(parents=True, exist_ok=True)

    done = {s.get("note") or "" for s in store.list_sources(cat_id)}
    todo = [(p, g) for p, g in items if str(p) not in done]
    print(f"共 {len(items)} 个视频，已入库 {len(items) - len(todo)}，本次处理 {len(todo)}")

    tag_ids: dict[str, str] = {}
    if not args.dry_run:
        for g, nm in GROUPS.items():
            tag_ids[g] = store.add_tag("subject", nm)["id"]
        tag_ids[ROOT_GROUP] = store.add_tag("subject", ROOT_GROUP)["id"]
    counters: dict[str, int] = {}

    t0 = time.time()
    for idx, (path, group) in enumerate(todo, 1):
        tag = tag_ids.get(group) or tag_ids.get(ROOT_GROUP) or ""
        if not tag and not args.dry_run:
            tag = store.add_tag("subject", GROUPS.get(group, group))["id"]
        try:
            info = media.probe_video(path)
        except Exception as e:
            print(f"[{idx}/{len(todo)}] 跳过 {path.name}: {e}")
            continue
        dur = float(info.get("duration") or 0)
        if dur <= 0:
            print(f"[{idx}/{len(todo)}] 跳过 {path.name}: 时长读不出")
            continue
        if group in NO_CUT:
            segs = [(0.0, round(dur, 3))]
        else:
            segs = plan_cuts(str(path), dur, args.max_clip, args.min_clip)
        if not segs:
            print(f"[{idx}/{len(todo)}] 跳过 {path.name}: 切不出可用段")
            continue

        name = f"{safe(path.stem, 40)}"
        dst = dest_dir / f"{folder}_{safe(group, 6)}_{name}.mp4"

        if args.dry_run:
            print(f"[{idx}/{len(todo)}] {path.name}  {dur:.1f}s → {len(segs)} 段  ({group})")
            counters[group] = counters.get(group, 0) + len(segs)
            continue

        n = 2
        while dst.exists():
            dst = dest_dir / f"{folder}_{safe(group, 6)}_{name}_{n}.mp4"
            n += 1
        try:
            os.link(path, dst)          # 同盘硬链接，不占额外空间
        except OSError:
            shutil.copy2(path, dst)

        src = store.add_source(
            category_id=cat_id, name=dst.name, rel_path=f"{folder}/原片/{dst.name}",
            duration=dur, width=info.get("width") or 0, height=info.get("height") or 0,
            fps=info.get("fps") or 0, vcodec=info.get("vcodec") or "",
            acodec=info.get("acodec") or "", size=dst.stat().st_size,
            note=str(path))
        for j, (a, b) in enumerate(segs, 1):
            counters[group] = counters.get(group, 0) + 1
            cname = f"{GROUPS.get(group, group)} {counters[group]:03d}"
            store.add_clip(source_id=src["id"], category_id=cat_id, name=cname,
                           t_in=a, t_out=b, summary=GROUPS.get(group, group),
                           note="", tag_ids=[tag], status="extracting")
        print(f"[{idx}/{len(todo)}] {path.name}  {dur:.1f}s → {len(segs)} 段  "
              f"累计 {sum(counters.values())} 条  {time.time() - t0:.0f}s")

    if args.dry_run:
        print("\n试运行，没有写库、没有拷文件。")
        return
    print(f"\n切条完成，共 {sum(counters.values())} 条，用时 {time.time() - t0:.0f}s")
    print("下一步：python tools/import_batch.py --fill-frames")


def fill_frames(args) -> None:
    """给还没出图的片段抽封面 + 场景帧 + 胶片条。可反复跑，只补缺少的。"""
    store.init_db()
    rows = [c for c in store.list_clips(limit=100000) if c.get("status") != "ready" or not c.get("cover")]
    if not rows:
        print("没有需要抽图的片段")
        return
    print(f"待抽图 {len(rows)} 条")
    done = 0
    lock_t0 = time.time()

    def one(clip):
        try:
            src = store.get_source(clip["source_id"])
            if not src:
                return False
            cat = cat_folder(clip.get("category_id") or "")
            out_dir = store.LIBRARY_DIR / cat / "帧图" / clip["id"]
            r = media.clip_frames(store.LIBRARY_DIR / src["rel_path"],
                                  clip["t_in"], clip["t_out"], out_dir)
            base = f"{cat}/帧图/{clip['id']}"
            store.update_clip(
                clip["id"],
                cover=f"{base}/{r['cover']}" if r["cover"] else "",
                frames=[f"{base}/{f}" for f in r["frames"]],
                strip=f"{base}/{r['strip']}" if r["strip"] else "",
                status="ready", err="")
            return True
        except Exception as e:
            store.update_clip(clip["id"], status="failed", err=str(e)[:300])
            return False

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for ok in ex.map(one, rows):
            done += 1
            if ok and done % 20 == 0:
                rate = done / max(1, time.time() - lock_t0)
                print(f"  {done}/{len(rows)}  {rate:.1f} 条/秒", flush=True)
    print(f"抽图完成 {done} 条，用时 {time.time() - lock_t0:.0f}s")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=r"E:\jianji")
    ap.add_argument("--category", default="cat_oufen")
    ap.add_argument("--max-clip", type=float, default=6.0)
    ap.add_argument("--min-clip", type=float, default=0.9)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--include-root", action="store_true", help="根目录下的散文件也收")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--fill-frames", action="store_true")
    args = ap.parse_args()
    if args.fill_frames:
        fill_frames(args)
    elif args.dry_run:
        import_files(args)
    elif args.run:
        import_files(args)
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
