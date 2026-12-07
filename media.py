"""ffmpeg 封装：路径探测、时长、按静音把整篇音频切回各段。

ffmpeg 装在 tools/ffmpeg/bin 下（不碰系统 PATH）；找不到就退回 PATH 里的 ffmpeg。
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
from pathlib import Path

from paths import ROOT            # exe 同级，见 paths.py
BIN = ROOT / "tools" / "ffmpeg" / "bin"
_EXE = ".exe" if os.name == "nt" else ""


def ffmpeg() -> str:
    p = BIN / f"ffmpeg{_EXE}"
    return str(p) if p.exists() else "ffmpeg"


def ffprobe() -> str:
    p = BIN / f"ffprobe{_EXE}"
    return str(p) if p.exists() else "ffprobe"


def available() -> bool:
    try:
        run([ffmpeg(), "-version"], timeout=20)
        return True
    except Exception:
        return False


# Windows 打包成无控制台程序（pywebview + windowed exe）后，子进程默认会
# 自己开一个新的控制台窗口 —— 抽帧、切片、探测一次弹一个黑框，满屏闪。
# CREATE_NO_WINDOW 让它们彻底静默；其它系统没有这个 flag，传 0。
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0        # subprocess.CREATE_NO_WINDOW


def run(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          encoding="utf-8", errors="replace",
                          creationflags=_NO_WINDOW)


def probed_duration(path: str | Path) -> float:
    """优先 ffprobe，失败返回 0.0（调用方自己兜底）。"""
    try:
        r = run([ffprobe(), "-v", "error", "-show_entries", "format=duration",
                 "-of", "json", str(path)], timeout=60)
        return float(json.loads(r.stdout or "{}")["format"]["duration"])
    except Exception:
        return 0.0


def silence_gaps(path: str | Path, noise_db: int = -32,
                 min_sil: float = 0.18) -> list[tuple[float, float]]:
    """返回静音区间 [(start, end), ...]，按时间升序。

    阈值实测调过：-35dB/0.28s 会漏掉短停顿（实测有一条 0.44 秒的句子间隔没被识别），
    -32dB/0.18s 能抓到，误报的部分靠 plan_cuts 的「只在期望位置附近吸附」过滤。
    """
    r = run([ffmpeg(), "-hide_banner", "-i", str(path),
             "-af", f"silencedetect=noise={noise_db}dB:d={min_sil}",
             "-f", "null", "-"], timeout=300)
    log = (r.stderr or "") + (r.stdout or "")
    gaps: list[tuple[float, float]] = []
    start = None
    for line in log.splitlines():
        m = re.search(r"silence_start:\s*([\d.]+)", line)
        if m:
            start = float(m.group(1))
            continue
        m = re.search(r"silence_end:\s*([\d.]+)", line)
        if m and start is not None:
            gaps.append((start, float(m.group(1))))
            start = None
    return gaps


def cut(src: str | Path, start: float, end: float, dest: str | Path,
        reencode: bool = True) -> Path:
    """截取 [start, end]。默认重编码，切点才准；copy 会卡在音频帧边界上。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dur = max(0.05, end - start)
    codec = ["-c:a", "flac"] if reencode else ["-c", "copy"]
    args = [ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(src),
            *codec]
    if dest.suffix.lower() in (".mp3", ".m4a") and reencode:
        args = [ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(src),
                "-c:a", "libmp3lame", "-q:a", "2"]
    r = run([*args, str(dest)], timeout=300)
    if r.returncode != 0 or not dest.exists():
        raise RuntimeError(f"切分失败：{r.stderr[-300:]}")
    return dest


def concat_audio(files: list, dest: str | Path) -> Path:
    """按顺序把几段音频拼成一条（合并镜头 / 合并配音段用）。

    不能走 concat + `-c copy`：FLAC 的总样本数写在 STREAMINFO 头里，copy 会把
    第一段的长度原样抄过去，文件实际有 3.2 秒、播放器只认 1.3 秒，后面直接被截掉。
    统一用 concat 滤镜重编码，几秒的音频是毫秒级开销，换来头信息是对的。
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    srcs = [Path(f) for f in files if f]
    if not srcs:
        raise RuntimeError("没有可拼接的音频")
    if len(srcs) == 1:
        shutil.copyfile(srcs[0], dest)
        return dest

    args = [ffmpeg(), "-hide_banner", "-loglevel", "error", "-y"]
    for p in srcs:
        args += ["-i", str(p)]
    codec = (["-c:a", "libmp3lame", "-q:a", "2"]
             if dest.suffix.lower() in (".mp3", ".m4a") else ["-c:a", "flac"])
    args += ["-filter_complex", f"concat=n={len(srcs)}:v=0:a=1[out]",
             "-map", "[out]", *codec, str(dest)]
    r = run(args, timeout=300)
    if r.returncode != 0 or not dest.exists():
        raise RuntimeError(f"拼接音频失败：{(r.stderr or '')[-300:]}")

    # 拼完核对一遍：明显短于各段之和就是只拼进去一段，宁可报错也别交出半条音频
    want = sum(probed_duration(p) for p in srcs)
    got = probed_duration(dest)
    if want > 0.5 and got < want * 0.8:
        raise RuntimeError(f"拼接结果只有 {got:.2f}s，应该是 {want:.2f}s")
    return dest


def _speak_chars(t: str) -> int:
    """只数念得出来的字。标点不发音，算进去会让长句的权重虚高。"""
    return len("".join(ch for ch in (t or "") if not ch.isspace()
                       and ch not in "，。！？、,.!?“”\"'（）()：:；;…—-"))


def waveform(src: str | Path, dest: str | Path, width: int = 1800,
             height: int = 150) -> Path:
    """画整条音频的波形图，给切点微调用。有缓存就复用（按源文件大小+时间判断）。"""
    src, dest = Path(src), Path(dest)
    try:
        st = src.stat()
        key = f"{st.st_size}-{int(st.st_mtime)}-{width}x{height}"
    except OSError:
        key = ""
    stamp = dest.with_suffix(".key")
    if dest.exists() and stamp.exists() and stamp.read_text() == key and key:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    r = run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
             "-filter_complex",
             f"aformat=channel_layouts=mono,showwavespic=s={width}x{height}:colors=#7a9a8a",
             "-frames:v", "1", str(dest)], timeout=300)
    if r.returncode != 0 or not dest.exists():
        raise RuntimeError(f"波形生成失败：{r.stderr[-300:]}")
    try:
        stamp.write_text(key)
    except OSError:
        pass
    return dest


def plan_cuts_detail(total: float, texts: list[str],
                     gaps: list[tuple[float, float]]) -> tuple[list[tuple[float, float]], list[float], list[str]]:
    """按字权重算期望切点，再吸附到静音中点。返回 (每段区间, 切点, 置信度)。

    容差是关键：整篇切分时字数比例估出来的位置，实测误差只有 0.4~0.5 秒，
    而一段本身有 6~8 秒。容差给到段长的 35%（2~3 秒）就会把切点吸到
    句子中间的逗号停顿上——一条 6 秒的句子从中间断开，前半句跑到上一段。
    所以容差按绝对秒数卡死：先 0.6 秒内找，找不到再放宽到 1.6 秒，
    再没有就按估算点硬切，并标成可疑让人复核。
    """
    n = len(texts)
    if n <= 1:
        return [(0.0, total)], [], []

    weights = [max(1, _speak_chars(t)) for t in texts]
    acc = sum(weights)
    cum, run_ = [], 0.0
    for w in weights[:-1]:
        run_ += w
        cum.append(total * run_ / acc)

    # 静音区间按长度排序，用于「距离差不多时优先长停顿」——长停顿多半是句间
    centers = [((a + b) / 2.0, b - a) for a, b in gaps]

    cuts: list[float] = []
    confs: list[str] = []
    prev = 0.0
    for i, want in enumerate(cum):
        seg_len = total * weights[i] / acc
        tol_tight = max(0.40, min(0.60, seg_len * 0.09))
        tol_loose = max(1.0, min(1.6, seg_len * 0.24))
        # 后面还要放得下 n-i-1 段，别把切点推到太靠后
        room = total - (n - i - 1) * 0.5

        cands = [(c, w) for c, w in centers
                 if prev + 0.25 < c < min(room, total - 0.25)]

        def pick(tol: float):
            near = [(abs(c - want), -w, c) for c, w in cands if abs(c - want) <= tol]
            if not near:
                return None
            near.sort()          # 距离优先；距离几乎相同时取更长的停顿
            return near[0][2]

        pos, conf = None, "hard"
        hit = pick(tol_tight)
        if hit is not None:
            pos, conf = hit, "ok"
        else:
            hit = pick(tol_loose)
            if hit is not None:
                pos, conf = hit, "soft"

        if pos is None:
            pos = want
        cuts.append(max(prev + 0.20, min(pos, total - 0.20)))
        confs.append(conf)
        prev = cuts[-1]

    bounds = [0.0, *cuts, total]
    return ([(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)], cuts, confs)


def plan_cuts(total: float, texts: list[str],
              gaps: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """只要切分结果时用这个（兼容旧调用）。"""
    return plan_cuts_detail(total, texts, gaps)[0]


# ---------------------------------------------------------------- 视频素材
def probe_video(path: str | Path) -> dict:
    """一次读全：时长、宽高、帧率、编码、体积。读不到就给 0，不抛异常。"""
    out = {"duration": 0.0, "width": 0, "height": 0, "fps": 0.0,
           "vcodec": "", "acodec": "", "size": 0}
    try:
        r = run([ffprobe(), "-v", "error", "-show_entries",
                 "format=duration,size:stream=codec_type,codec_name,width,height,r_frame_rate",
                 "-of", "json", str(path)], timeout=120)
        data = json.loads(r.stdout or "{}")
    except Exception:
        data = {}
    fmt = data.get("format") or {}
    try:
        out["duration"] = round(float(fmt.get("duration") or 0), 3)
        out["size"] = int(float(fmt.get("size") or 0))
    except (TypeError, ValueError):
        pass
    for s in data.get("streams") or []:
        kind = s.get("codec_type")
        if kind == "video" and not out["width"]:
            out["width"] = int(s.get("width") or 0)
            out["height"] = int(s.get("height") or 0)
            out["vcodec"] = s.get("codec_name") or ""
            num, _, den = (s.get("r_frame_rate") or "0/1").partition("/")
            try:
                out["fps"] = round(float(num) / float(den or 1), 2)
            except (TypeError, ValueError, ZeroDivisionError):
                pass
        elif kind == "audio" and not out["acodec"]:
            out["acodec"] = s.get("codec_name") or ""
    return out


def frame_at(src: str | Path, t: float, dest: str | Path, width: int = 560) -> bool:
    """取单帧。t 是原片时间轴上的绝对秒数。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    r = run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
             "-ss", f"{max(0.0, t):.3f}", "-i", str(src), "-frames:v", "1",
             "-vf", f"scale={width}:-2", "-q:v", "3", str(dest)], timeout=120)
    return r.returncode == 0 and dest.exists() and dest.stat().st_size > 0


def scene_cuts(src: str | Path, t_in: float = 0.0, t_out: float | None = None,
               threshold: float = 0.32, min_gap: float = 0.4,
               max_n: int = 400) -> list[float]:
    """整段视频里所有镜头切换点（绝对秒，含 t_in 偏移）。

    跟 scene_times 的区别：那个只给胶片条挑几张图（限 12 个、相对时间），
    这个要拿来切素材，所以不去重、不封顶，并且按 min_gap 过滤掉
    同一处切换被连续报两次的抖动。
    """
    dur = (t_out - t_in) if t_out else probed_duration(src)
    if dur <= 0:
        return []
    args = [ffmpeg(), "-hide_banner", "-nostats"]
    if t_in:
        args += ["-ss", f"{t_in:.3f}"]
    args += ["-t", f"{dur:.3f}", "-i", str(src), "-an",
             "-vf", f"select='gt(scene,{threshold})',showinfo",
             "-f", "null", "-"]
    try:
        r = run(args, timeout=900)
    except subprocess.TimeoutExpired:
        return []
    out: list[float] = []
    for line in (r.stderr or "").splitlines():
        m = re.search(r"pts_time:([\d.]+)", line)
        if not m:
            continue
        v = float(m.group(1))
        if v <= 0.06 or v >= dur - 0.06:
            continue
        absv = round(v + t_in, 3)
        if out and absv - out[-1] < min_gap:
            continue
        out.append(absv)
        if len(out) >= max_n:
            break
    return out


def scene_times(src: str | Path, t_in: float, t_out: float,
                threshold: float = 0.3, max_n: int = 12) -> list[float]:
    """场景切换点（相对 t_in 的秒数）。检测不到就返回空，由调用方兜底。"""
    dur = max(0.05, t_out - t_in)
    try:
        r = run([ffmpeg(), "-hide_banner", "-nostats",
                 "-ss", f"{t_in:.3f}", "-t", f"{dur:.3f}", "-i", str(src), "-an",
                 "-vf", f"select='gt(scene,{threshold})',showinfo",
                 "-f", "null", "-"], timeout=600)
    except subprocess.TimeoutExpired:
        return []
    out: list[float] = []
    for line in (r.stderr or "").splitlines():
        m = re.search(r"pts_time:([\d.]+)", line)
        if not m:
            continue
        v = float(m.group(1))
        if 0.05 < v < dur - 0.05 and (not out or v - out[-1] > 0.35):
            out.append(v)
    return out[:max_n]


def strip_sheet(src: str | Path, t_in: float, t_out: float, dest: str | Path,
                cols: int = 5, thumb_w: int = 180) -> bool:
    """1 秒 1 帧拼成一张长图。短素材 3 帧看不出中间发生了什么，这张才是兜底。"""
    dur = max(0.2, t_out - t_in)
    n = max(1, min(40, int(round(dur))))
    fps = n / dur
    rows = max(1, math.ceil(n / cols))
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    r = run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
             "-ss", f"{t_in:.3f}", "-t", f"{dur:.3f}", "-i", str(src),
             "-vf", f"fps={fps:.4f},scale={thumb_w}:-2,"
                    f"tile={cols}x{rows}:padding=3:margin=3:color=white",
             "-frames:v", "1", "-q:v", "4", str(dest)], timeout=300)
    return r.returncode == 0 and dest.exists() and dest.stat().st_size > 0


def clip_frames(src: str | Path, t_in: float, t_out: float, dest_dir: str | Path,
                cover_w: int = 560) -> dict:
    """给一条片段抽图：封面 1 张 + 场景帧 3-8 张 + 胶片条 1 张。

    帧数按时长自适应：≤3 秒 3 帧，3-8 秒 5 帧，再长就 8 帧 + 胶片条。
    场景切换点优先，不够就按均分位置补，保证不会只有 3 张。
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dur = max(0.1, float(t_out) - float(t_in))

    cover = dest_dir / "封面.jpg"
    cover_ok = frame_at(src, t_in + min(0.25, dur * 0.1), cover, width=cover_w)

    want = 3 if dur <= 3 else (5 if dur <= 8 else 8)
    pos = scene_times(src, t_in, t_out, max_n=8) if dur > 1.2 else []
    if len(pos) < max(2, want // 2):
        pos = [dur * (i + 0.5) / want for i in range(want)]
    else:
        # 场景点之外再补几刀，避免某段特别长却只有一帧
        extra = [dur * (i + 0.5) / want for i in range(want)]
        pos = sorted({round(p, 2) for p in pos} | {round(p, 2) for p in extra})
        pos = [p for p in pos if 0.05 < p < dur - 0.02][:8]

    frames: list[str] = []
    for i, p in enumerate(pos):
        f = dest_dir / f"帧{i + 1:02d}.jpg"
        if frame_at(src, t_in + p, f, width=cover_w):
            frames.append(f.name)

    # 尾帧单独一张：很多镜头结尾才是成品状态（冲好的羹、盖上的盖子）
    tail = dest_dir / "尾帧.jpg"
    if frame_at(src, max(float(t_in) + 0.05, float(t_out) - 0.2), tail, width=cover_w):
        frames.append(tail.name)

    strip_ok = strip_sheet(src, t_in, t_out, dest_dir / "胶片条.jpg") if dur >= 1.2 else False

    return {"cover": cover.name if cover_ok else "",
            "frames": frames,
            "strip": "胶片条.jpg" if strip_ok else ""}


def cut_video(src: str | Path, t_in: float, t_out: float, dest: str | Path) -> Path:
    """导出成能直接拖进剪映的 mp4。重编码，切点精确到帧。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dur = max(0.05, float(t_out) - float(t_in))
    r = run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
             "-ss", f"{t_in:.3f}", "-t", f"{dur:.3f}", "-i", str(src),
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
             "-movflags", "+faststart", str(dest)], timeout=900)
    if r.returncode != 0 or not dest.exists():
        raise RuntimeError(f"导出失败：{(r.stderr or '')[-300:]}")
    return dest
