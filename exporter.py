"""把「应用完素材」的工程导出成能直接用剪映剪的素材包。

剪映 11.x 的草稿文件（draft_content.json）已加密，外部程序写不了工程，
所以这里走另一条路：**按镜头把素材切成一条条等长片段**。
每个片段的长度精确等于该镜头的时长，剪映里全选拖进时间轴，
它们首尾相接就自动对上了口播，不用对着时间码一个个摆。

产物（工程/<标题>_<sid>/导出/）：

    片段/S01_桌面空镜005.mp4 …    每镜一段，1080x1920 / 30fps
    口播.m4a                      按段拼好的完整口播（没配音的段补等长静音）
    字幕.srt                      台词时间码，剪映「本地字幕 → 导入」直接读
    清单.html                     带缩略图的对照表，能打印、能发微信
    清单.csv                      Excel 能开，列名中文，带 BOM 不乱码
    怎么用.txt                    三步说明

关键约定：
- 时长按帧算，不是按秒四舍五入。每镜帧数 = round(累计秒*30) 的差，
  这样 33 段加起来的误差不会累积，总长和音轨差不到 1 帧。
- 素材不够长的镜头（口播比素材长）先慢放到 1.5 倍，还差就用最后一帧定格补。
- 所有片段统一 1080x1920，3:4 的原片按铺满裁切，不留黑边。
"""
from __future__ import annotations

import csv
import html
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import media
import store

from paths import ROOT            # exe 同级，见 paths.py

FPS = 30
OUT_W, OUT_H = 1080, 1920
CRF = "20"
PRESET = "veryfast"
MAX_SLOW = 1.5          # 自动兜底：最多慢到 1.5 倍，再长就定格，免得卡成幻灯片
# 用户自己点了「慢放填满」时另算：这时候他要的就是整段慢放，
# 后半段定格（复制最后一帧）在剪映里看就是「画面卡住了」，不能接受。
MAX_SLOW_FIT = 4.0      # 最多慢到 4 倍；再长实在没法看，才留一点定格
WORKERS = 4             # 同时开几个 ffmpeg


# ------------------------------------------------------------------ 素材对齐
def _seg_text(segs: list[dict], idx: int, narration: str) -> str:
    """镜头台词为空时，从所属段的口播里按位置裁一段出来。"""
    if narration:
        return narration
    if 0 <= idx < len(segs):
        return (segs[idx].get("text") or "").strip()
    return ""


def build_items(doc: dict) -> tuple[list[dict], float]:
    """把 doc.shots 摊成「一条片段一个 dict」，顺便算好帧数。

    返回 (items, 总时长秒)。items 里每项带 frames，所有 frames 加起来
    等于 round(总时长*30)，所以片段顺序拖进去就是完整画面轨。
    """
    shots = doc.get("shots") or []
    audio = doc.get("audio") or {}
    segs = audio.get("segments") or []
    total = float(audio.get("duration_sec") or 0)

    # 没出分镜：一段就是一个画面，段上的素材直接当这一镜的素材。
    # 这样「不拆镜、直接配素材」也能导出，不用为了导出回头再出一次分镜。
    if not shots:
        shots = []
        for i, s in enumerate(segs):
            dur = float(s.get("duration") or s.get("dur_plan") or 0)
            shots.append({
                "id": f"SG{i + 1:02d}", "segment": i, "role": "",
                "narration": s.get("text") or "",
                "start": float(s.get("start") or 0),
                "duration": dur,
                "asset": s.get("asset") or {},
            })

    items: list[dict] = []
    cum = 0.0
    for i, s in enumerate(shots):
        dur = float(s.get("duration") or 0)
        if dur <= 0:                      # 兜底：没算时长就用时间轴差
            dur = float(s.get("end") or 0) - float(s.get("start") or 0)
        dur = max(dur, 1.0 / FPS)
        cum += dur

        a = s.get("asset") or {}
        clip = store.get_clip(a["ref"]) if a.get("ref") else None
        src = None
        if clip and clip.get("source_path"):
            # 素材库里的实拍素材、ai库 里的 AI 成片：按片段所属的库拼根目录
            p = store.source_abs(clip)
            src = p if (p and p.exists()) else None

        t_in = a.get("in")
        t_out = a.get("out")
        if t_in is None or t_out is None:
            t_in = (clip or {}).get("t_in") or 0
            t_out = (clip or {}).get("t_out") or 0
        t_in, t_out = float(t_in), float(t_out)
        avail = max(0.05, t_out - t_in)

        seg_idx = int(s.get("segment") or 0)
        # 老数据没有 source 字段，只有 ai:true，也要认出来
        kind = "ai" if a.get("ai") else (a.get("source") or ("library" if a.get("ref") else ""))
        items.append({
            "no": i + 1,
            "shot_id": s.get("id") or f"S{i + 1:02d}",
            "role": s.get("role") or "",
            "start": float(s.get("start") or 0),
            "end": float(s.get("start") or 0) + dur,
            "dur": dur,
            "narration": (s.get("narration") or "").strip(),
            "text": _seg_text(segs, seg_idx, (s.get("narration") or "").strip()),
            "visual": ((s.get("visual") or {}).get("description") or "").strip(),
            "shot_size": ((s.get("visual") or {}).get("shot_size") or ""),
            "overlay": ((s.get("visual") or {}).get("overlay_text") or "").strip(),
            "clip_id": (clip or {}).get("id") or "",
            "clip_name": (clip or {}).get("name") or "",
            # 这条素材哪来的：AI 生成 / 手动挑的 / 素材库建议 / 没配
            "src_kind": kind or "none",
            "ai_task": a.get("task_id") or "",
            "src": src,
            "t_in": t_in,
            "t_out": t_out,
            "avail": avail,
            "status": "ok" if src else "missing",
            # 这一镜的素材怎么填满镜头：exact / slow（用户点的慢放填满）/ extend
            "fit": a.get("fit") or "",
            "speed": 1.0,
            "hold": 0.0,
        })

    # 按累计秒取整分帧：误差不会一镜一镜累积
    acc = 0
    for it in items:
        f_end = round(it["end"] * FPS)
        it["frames"] = max(1, f_end - acc)
        it["out_dur"] = it["frames"] / FPS      # 片段真实长度（帧对齐后）
        acc = f_end

    if total <= 0:
        total = acc / FPS

    # 素材不够长：先慢放。用户点了「慢放填满」就整段慢放（最多 4 倍），
    # 只有没点过、或超过 4 倍的极端情况才用定格兜底。
    for it in items:
        if it["status"] != "ok":
            continue
        need = it["out_dur"]
        # 差不到 1.5 帧就别折腾了，tpad 定格补上，看不出来
        if it["avail"] + 0.05 >= need:
            continue
        speed = it["avail"] / need
        if it.get("fit") == "slow":
            speed = max(speed, 1.0 / MAX_SLOW_FIT)
            it["fit_slow"] = True
        else:
            speed = max(speed, 1.0 / MAX_SLOW)
        it["speed"] = round(speed, 4)
        it["hold"] = max(0.0, need - it["avail"] / speed)

    return items, total


def _file_name(it: dict) -> str:
    """S01_桌面空镜005.mp4 —— 补零保证按文件名排序就是镜头顺序。"""
    tag = "".join(ch for ch in (it["clip_name"] or "") if ch not in '\\/:*?"<>|').strip()
    tag = tag.replace(" ", "")
    # AI 片段本身就叫 S01_MiniMaxH3…，前缀已经带了镜号，别再叠一层
    sid = (it.get("shot_id") or "").upper()
    if sid and tag.upper().startswith(sid):
        tag = tag[len(sid):].lstrip("_-· ")
    tag = tag[:18]
    return f"S{it['no']:02d}_{tag}.mp4" if tag else f"S{it['no']:02d}.mp4"


def _vfilter(it: dict) -> str:
    """统一到 1080x1920/30fps。慢放用 setpts，补帧用 tpad 定格。"""
    chain = [
        f"scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase",
        f"crop={OUT_W}:{OUT_H}",
        "setsar=1",
    ]
    if it["speed"] < 0.999:
        chain.append(f"setpts=(PTS-STARTPTS)/{it['speed']}")
    chain.append(f"fps={FPS}")
    # 多补一点，后面用 -frames:v 精确截断；素材短、或 tpad 兜住时都不会缺帧
    chain.append(f"tpad=stop_mode=clone:stop_duration={it['out_dur'] + 1:.2f}")
    return ",".join(chain)


def _cut_one(it: dict, dest: Path) -> dict:
    """切一条片段。失败不抛，写进返回值让上层汇总。

    缺素材的镜头也要出一条深灰占位片段：片段必须一条不落，
    否则剪映里拖进去会整体错位，比缺一条更麻烦。
    """
    dest.parent.mkdir(parents=True, exist_ok=True)

    if it["status"] != "ok":
        ok = _placeholder(it, dest)
        return {**it, "file": dest.name if ok else "",
                "placeholder": ok, "error": "" if ok else "缺素材，占位也没生成"}

    args = [
        media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{it['t_in']:.3f}", "-t", f"{it['avail']:.3f}",
        "-i", str(it["src"]),
        "-vf", _vfilter(it),
        "-frames:v", str(it["frames"]),
        "-an",
        "-c:v", "libx264", "-preset", PRESET, "-crf", CRF,
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(dest),
    ]
    r = media.run(args, timeout=600)
    if r.returncode != 0 or not dest.exists():
        # 切失败也得留个位子，否则后面的镜头全错位
        ok = _placeholder(it, dest)
        return {**it, "error": (r.stderr or "ffmpeg 失败")[-240:],
                "file": dest.name if ok else "", "placeholder": ok}
    return {**it, "file": dest.name}


def _placeholder(it: dict, dest: Path) -> bool:
    """深灰底占位片段，帧数和该镜头一致。"""
    args = [
        media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=0x33383d:s={OUT_W}x{OUT_H}:r={FPS}",
        "-frames:v", str(it["frames"]),
        "-c:v", "libx264", "-preset", PRESET, "-crf", CRF,
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(dest),
    ]
    r = media.run(args, timeout=120)
    return r.returncode == 0 and dest.exists()


# ------------------------------------------------------------------ 口播音轨
def _ffmpeg_audio(segs: list[dict], out: Path, tmp: Path) -> dict:
    """按段拼完整口播。没有配音文件的段补等长静音，保证总长对得上画面。"""
    tmp.mkdir(parents=True, exist_ok=True)
    parts: list[Path] = []
    gaps: list[int] = []

    for i, s in enumerate(segs):
        dur = float(s.get("duration") or 0)
        if dur <= 0:
            dur = float(s.get("end") or 0) - float(s.get("start") or 0)
        if dur <= 0:
            dur = float(s.get("dur_plan") or 0)
        if dur <= 0:
            continue
        f = (s.get("file") or "").strip()
        src = (store.ROOT / f) if f and not os.path.isabs(f) else Path(f) if f else None
        if not (src and Path(src).exists()):
            src = None
        part = tmp / f"a{i:03d}.wav"
        if src:
            args = [media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                    "-i", str(src), "-t", f"{dur:.3f}",
                    "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(part)]
        else:
            gaps.append(int(s.get("idx", i)))
            args = [media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                    "-t", f"{dur:.3f}", "-c:a", "pcm_s16le", str(part)]
        r = media.run(args, timeout=300)
        if r.returncode == 0 and part.exists():
            parts.append(part)

    if not parts:
        return {"ok": False, "error": "没有任何音频"}

    lst = tmp / "concat.txt"
    lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")
    r = media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                   "-f", "concat", "-safe", "0", "-i", str(lst),
                   "-c:a", "aac", "-b:a", "192k", str(out)], timeout=600)
    if r.returncode != 0 or not out.exists():
        return {"ok": False, "error": (r.stderr or "")[-240:]}
    return {"ok": True, "duration": media.probed_duration(out), "silent_segs": gaps}


# ------------------------------------------------------------------ 字幕 / 清单
def _ts(t: float) -> str:
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h:02d}:{m:02d}:{int(s):02d},{int(round((s - int(s)) * 1000)):03d}"


def _srt(items: list[dict]) -> str:
    out, n = [], 0
    for it in items:
        text = (it["narration"] or it["text"] or "").strip()
        if not text:
            continue
        n += 1
        # 用帧对齐后的边界，字幕和画面切点不会差一帧
        end = it["start"] + it["out_dur"]
        out.append(f"{n}\n{_ts(it['start'])} --> {_ts(end)}\n{text}\n")
    return "\n".join(out)


def _copy_thumbs(items: list[dict], dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    for it in items:
        if not it["clip_id"]:
            continue
        c = store.get_clip(it["clip_id"]) or {}
        cover = (c.get("cover") or "").strip()
        if not cover:
            continue
        p = store.library_dir() / cover
        if p.exists():
            try:
                shutil.copy2(p, dest_dir / f"S{it['no']:02d}.jpg")
                it["thumb"] = f"缩略图/S{it['no']:02d}.jpg"
            except OSError:
                pass


ROLE_CN = {"hook": "钩子", "proof": "证明", "detail": "细节", "cta": "引导",
           "transition": "过渡", "dialog": "对白", "broll": "空镜"}
# 景别词表跟 storyplanner / config/tags.yaml 保持一致，别各写一套
SIZE_CN = {"close": "特写", "medium_close": "近景", "medium": "中景",
           "wide": "全景", "empty": "空镜"}


def _list_html(sid: str, doc: dict, items: list[dict], total: float,
               meta: dict) -> str:
    title = (doc.get("meta") or {}).get("title") or sid
    ok = sum(1 for i in items if i["status"] == "ok")
    slow = [i for i in items if i["speed"] < 0.999]
    ai_n = sum(1 for i in items if i.get("src_kind") == "ai")
    e = html.escape

    rows = []
    for it in items:
        thumb = (f'<img src="{e(it["thumb"])}" alt="">'
                 if it.get("thumb") else '<div class="noimg">无图</div>')
        flag = ""
        if it["status"] != "ok":
            flag = '<span class="tag bad">缺素材</span>'
        elif it["speed"] < 0.999:
            flag = f'<span class="tag slow">慢放 {1 / it["speed"]:.2f}×</span>'
            if it["hold"] > 0.05:
                flag += f'<span class="tag slow">定格 {it["hold"]:.1f}s</span>'
        # 素材来源不写清楚，事后想改这一镜都找不到是哪条片子
        if it.get("src_kind") == "ai":
            tip = f'AI 生成 · 任务 {it["ai_task"]}' if it.get("ai_task") else "AI 生成"
            flag = f'<span class="tag ai" title="{e(tip)}">AI 生成</span>' + flag
        elif it.get("src_kind") == "manual":
            flag = '<span class="tag man">手动挑的</span>' + flag
        rows.append(f"""<tr class="{'miss' if it['status'] != 'ok' else ''}">
<td class="no">{it['no']:02d}</td>
<td class="th">{thumb}</td>
<td class="time"><b>{it['start']:.2f} – {it['start'] + it['out_dur']:.2f}</b><span>{it['out_dur']:.2f}s</span></td>
<td class="say">{e(it['narration'] or '—')}{f'<i>{e(it["overlay"])}</i>' if it['overlay'] else ''}</td>
<td class="vis">{e(it['visual'] or '—')}<em>{e(SIZE_CN.get(it['shot_size'], it['shot_size']))} · {e(ROLE_CN.get(it['role'], it['role']))}</em></td>
<td class="file"><code>{e(it['file'] if it.get('file') else '—')}</code><span>{e(it['clip_name'])}</span>{flag}</td>
</tr>""")

    note = ""
    if slow:
        names = "、".join(f"S{i['no']:02d}" for i in slow)
        held = [i for i in slow if i["hold"] > 0.05]
        if held:
            held_names = "、".join(f"S{i['no']:02d}" for i in held)
            note = (f'<p class="note">⚠️ {names} 的素材比镜头短，已按上表倍率慢放；'
                    f'{held_names} 慢到上限仍差一点，末尾有定格。这几条建议换更长的素材。</p>')
        else:
            note = (f'<p class="note">ℹ️ {names} 的素材比镜头短，整段都做了慢放（倍率见上表），'
                    f'没有定格。嫌太慢就换一条更长的素材。</p>')

    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>{e(title)} · 剪辑清单</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;padding:28px 32px 60px;font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
color:#22262b;background:#f6f7f9}}
h1{{font-size:22px;margin:0 0 6px}}
.sub{{color:#7a828c;font-size:13px;margin-bottom:18px}}
.kpi{{display:flex;gap:26px;margin:0 0 18px;padding:14px 18px;background:#fff;border-radius:10px;
border:1px solid #e6e9ee}}
.kpi b{{display:block;font-size:19px}}
.kpi span{{color:#7a828c;font-size:12px}}
table{{width:100%;border-collapse:collapse;background:#fff;border-radius:10px;overflow:hidden;
border:1px solid #e6e9ee}}
th,td{{padding:9px 10px;text-align:left;vertical-align:top;border-bottom:1px solid #eef0f3}}
th{{background:#f0f2f5;font-weight:600;font-size:12px;color:#5b636d;position:sticky;top:0}}
td.no{{font:600 15px/1.4 ui-monospace,monospace;color:#2b6cb0;width:44px}}
td.th{{width:104px}} td.th img{{width:92px;border-radius:6px;display:block}}
.noimg{{width:92px;height:60px;background:#f0f2f5;border-radius:6px;color:#a2a9b3;
font-size:11px;display:flex;align-items:center;justify-content:center}}
td.time{{width:112px;white-space:nowrap}} td.time span{{display:block;color:#8b929b;font-size:12px}}
td.say{{width:26%}} td.say i{{display:block;color:#b45309;font-style:normal;font-size:12px;margin-top:3px}}
td.vis{{width:26%;color:#4a5158}} td.vis em{{display:block;color:#98a0a9;font-style:normal;font-size:12px;margin-top:3px}}
td.file code{{font-size:12px;background:#f0f2f5;padding:1px 5px;border-radius:4px}}
td.file span{{display:block;color:#98a0a9;font-size:11px;margin-top:2px}}
.tag{{display:inline-block;font-size:11px;padding:1px 6px;border-radius:4px;margin-top:3px}}
.tag.slow{{background:#fef3c7;color:#92400e}} .tag.bad{{background:#fee2e2;color:#b91c1c}}
.tag.ai{{background:#efe7fd;color:#6b39c9}} .tag.man{{background:#e8f1fa;color:#2f6a9e}}
tr.miss td{{background:#fff7f7}}
.note{{background:#fffbeb;border:1px solid #fde68a;color:#92400e;padding:10px 14px;border-radius:8px}}
.how{{background:#eff6ff;border:1px solid #bfdbfe;color:#1e3a8a;padding:11px 14px;border-radius:8px;
font-size:13px;line-height:1.7;margin:0 0 14px}}
.how b{{display:inline-block;margin-right:8px}}
.how code{{background:#dbeafe;padding:1px 5px;border-radius:4px;font-size:12px}}
footer{{margin-top:16px;color:#98a0a9;font-size:12px}}
@media print{{body{{background:#fff;padding:0}} .kpi,table{{border-color:#ccc}}}}
</style></head><body>
<h1>{e(title)}</h1>
<div class="sub">剪辑清单 · 共 {len(items)} 个镜头 · 生成于 {e(meta.get('at', ''))}</div>
<div class="kpi">
  <div><b>{total:.1f}s</b><span>总时长</span></div>
  <div><b>{len(items)}</b><span>镜头数</span></div>
  <div><b>{ok}/{len(items)}</b><span>素材已配</span></div>
  <div><b>{len(slow)}</b><span>慢放/定格补时长</span></div>
  {f'<div><b>{ai_n}</b><span>AI 生成镜头</span></div>' if ai_n else ''}
</div>
{note}
<p class="how"><b>怎么用</b>把「片段」文件夹里的 mp4 全选拖进剪映主轨，按 S01 → S{len(items):02d} 顺序首尾相接（每条长度就是上表时长，接完自动对齐）；再把 <code>口播.m4a</code> 拖到音频轨对齐开头，<code>字幕.srt</code> 从「文本 → 本地字幕」导入。要换某个镜头，照上表的秒数和画面要求挑素材即可。</p>
<table><thead><tr><th>镜号</th><th>缩略图</th><th>时间码 / 时长</th>
<th>台词</th><th>画面要求</th><th>素材文件</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>
<footer>片段已按 1080×1920 / 30fps 切好，每条长度等于上表时长；在剪映里全选拖入即首尾相接。</footer>
</body></html>"""


def _list_csv(items: list[dict], dest: Path) -> None:
    with dest.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        # 不列原片名：片段已经切好、文件名就是 S01_xxx，原片名（下载器给的 GUID）对拼装没用
        w.writerow(["镜号", "素材文件", "入点秒", "出点秒", "片段时长秒",
                    "时间轴起", "时间轴止", "台词", "画面要求", "素材名",
                    "素材来源", "AI任务号", "备注"])
        SRC_CN = {"ai": "AI 生成", "manual": "手动挑的", "library": "素材库", "none": "缺"}
        for it in items:
            note = []
            if it["status"] != "ok":
                note.append("缺素材")
            if it["speed"] < 0.999:
                note.append(f"慢放{1 / it['speed']:.2f}倍")
            if it["hold"] > 0.05:
                note.append(f"定格{it['hold']:.1f}秒")
            w.writerow([it["shot_id"], it.get("file", ""), f"{it['t_in']:.3f}",
                        f"{it['t_out']:.3f}", f"{it['out_dur']:.3f}",
                        f"{it['start']:.3f}", f"{it['start'] + it['out_dur']:.3f}",
                        it["narration"] or it["text"], it["visual"],
                        it["clip_name"],
                        SRC_CN.get(it.get("src_kind") or "none", ""), it.get("ai_task") or "",
                        "；".join(note)])


def _howto(items: list[dict], total: float, n_silent: int, has_audio: bool = True) -> str:
    first = items[0].get("file") if items else "S01_xxx.mp4"
    last = items[-1].get("file") if items else "S33_xxx.mp4"
    step2 = ("""2) 放口播
   把 口播.m4a 拖到音频轨，和画面开头对齐。
   因为每条片段的长度就是那个镜头的时长，画面和口播是天然同步的，不用手动对。
   %s""" % ("（有 %d 段当时没配音，音频里对应位置是等长静音，画面照常。）" % n_silent
             if n_silent else "")
            if has_audio else
            """2) 配音
   这个工程还没有配音，所以没有 口播.m4a。
   在剪映里录/生成配音后再对着画面调时长，或者回软件先配音、再重新导出一次。""")
    return f"""怎么用这个包（剪映三步）

一共 {len(items)} 个镜头，总长 {total:.2f} 秒。

1) 导入片段
   打开剪映 → 开始创作 → 左上「导入」→ 进到 片段 文件夹 → 全选
   （第一个是 {first}，最后一个是 {last}，补了 01 02 03，按名字排序就是镜头顺序）
   全选后一次性拖到主轨，它们会首尾相接。总长度应该正好等于 {total:.1f} 秒。

{step2}

3) 上字幕
   顶部「文本」→「本地字幕」→ 导入 字幕.srt。
   想用剪映自己听音频断句，就用「智能字幕 → 识别字幕」，两种都行。

之后就是常规细调：换掉不满意的镜头、调色、加背景音乐、贴花字。
清单.html 里每个镜头的秒数、台词、画面要求、用的哪个素材都写着，
要换镜头或者挑毛病，对着它看最快。

几个要知道的地方
- 片段是预切好的，原片一条没动（还在 素材库/ 里），随时可以重新配。
- 3:4 的素材已按 9:16 铺满裁切（不留黑边），想露出全画面在剪映里缩一下就行。
- 素材比口播短的镜头会慢放或定格，清单里标了黄色「慢放/定格」，这几条建议换素材。
- 这个包可以整个发给剪辑师，他自己就能剪，不用再问你这句配什么画面。
"""


# ------------------------------------------------------------------ 入口
def _prune(d: Path, keep: set[str]) -> list[str]:
    """删掉上一版有、这一版没有的文件（同名直接覆盖写）。

    不要整目录清空 —— 环境的批量删除保护在单次调用删超过 50 个文件时
    会直接掐掉进程，报出来只是一个莫名其妙的 "1"。
    正常情况这里最多删几条（换了素材的镜头），远够不到阈值。
    """
    left: list[str] = []
    if not d.is_dir():
        return left
    for p in d.iterdir():
        if p.is_file() and p.name not in keep:
            try:
                p.unlink()
            except OSError as e:
                left.append(f"{p.name}: {e}")
    return left


def export_pack(sid: str, doc: dict | None = None, clean: bool = True,
                progress=None) -> dict:
    """生成整包。progress(done, total, label) 可选，用来推进度条。"""
    doc = doc or (store.get_storyboard(sid) or {}).get("doc") or {}
    if not (doc.get("shots") or (doc.get("audio") or {}).get("segments")):
        raise ValueError("这个工程还没有配音段，先拆段配音再导出")

    items, total = build_items(doc)
    meta_title = (doc.get("meta") or {}).get("title") or sid
    base = store.project_dir(sid, meta_title)
    out = base / "临时导出"
    clips_dir = out / "片段"
    # 中间 wav 放 data 下，别在工程文件夹里堆一堆临时文件
    tmp = ROOT / "data" / "tmp" / f"export_{sid}"

    keep_clips = {_file_name(it) for it in items}
    keep_thumbs = {f"S{it['no']:02d}.jpg" for it in items}
    out.mkdir(parents=True, exist_ok=True)
    clips_dir.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    # 只清「上一版有、这一版没有」的，同名文件靠覆盖写；tmp 里的 wav 也直接覆盖
    left = (_prune(clips_dir, keep_clips) + _prune(out / "缩略图", keep_thumbs)
            ) if clean else []

    def tick(done, total_n, label):
        if progress:
            try:
                progress(done, total_n, label)
            except Exception:
                pass

    # 1) 切片段（并行）
    results: list[dict] = []
    done = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = []
        for it in items:
            dest = clips_dir / _file_name(it)
            it["file"] = dest.name
            futs.append(ex.submit(_cut_one, it, dest))
        for f in futs:
            results.append(f.result())
            done += 1
            tick(done, len(items) + 2, f"切片段 {done}/{len(items)}")

    results.sort(key=lambda x: x["no"])
    for it, r in zip(items, results):
        it["file"] = r.get("file", it.get("file"))
        it["error"] = r.get("error", "")
        it["placeholder"] = bool(r.get("placeholder"))

    # 2) 口播音轨
    tick(len(items), len(items) + 2, "拼口播音轨")
    segs = (doc.get("audio") or {}).get("segments") or []
    audio_path = out / "口播.m4a"
    ares = _ffmpeg_audio(segs, audio_path, tmp) if segs else {"ok": False, "error": "没有音频段"}

    # 3) 字幕 / 缩略图 / 清单
    tick(len(items) + 1, len(items) + 2, "写字幕和清单")
    (out / "字幕.srt").write_text(_srt(items), encoding="utf-8")
    _copy_thumbs(items, out / "缩略图")
    meta = {"at": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M")}
    (out / "清单.html").write_text(_list_html(sid, doc, items, total, meta), encoding="utf-8")
    _list_csv(items, out / "清单.csv")
    (out / "怎么用.txt").write_text(
        _howto(items, total, len(ares.get("silent_segs") or []),
               has_audio=audio_path.exists()), encoding="utf-8")

    tick(len(items) + 2, len(items) + 2, "完成")

    audio_dur = float(ares.get("duration") or 0)
    return {
        "dir": str(out),
        "name": out.parent.name,
        "clips": len([i for i in items if not i.get("error")]),
        "total": round(total, 3),
        "audio": round(audio_dur, 3),
        "drift": round(total - audio_dur, 3) if audio_dur else None,
        "silent_segs": ares.get("silent_segs") or [],
        "audio_error": "" if ares.get("ok") else ares.get("error", ""),
        "missing": [i["shot_id"] for i in items if i["status"] != "ok"],
        "placeholder": [i["shot_id"] for i in items if i.get("placeholder")],
        "slow": [i["shot_id"] for i in items if i["speed"] < 0.999],
        "failed": [{"shot": i["shot_id"], "error": i.get("error")} for i in items if i.get("error")],
        "left": left[:10],
        "files": sorted(p.name for p in out.iterdir()),
    }


if __name__ == "__main__":
    import sys
    import json as _json
    sid = sys.argv[1] if len(sys.argv) > 1 else "PJ-20261125-115006"
    r = export_pack(sid, progress=lambda d, t, l: print(f"  {l}", flush=True))
    print(_json.dumps(r, ensure_ascii=False, indent=2))
