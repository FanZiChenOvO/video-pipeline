"""工程 / 素材库 / 角色库 的导入导出。

三样东西分开打包，体积和用途都不一样：

    工程    json + 这个工程用到的素材片段 + 配音   → 换台机器接着剪，自包含
    素材库  元数据 + 原片/片段视频                 → 搬家、备份
    角色库  角色 + 声纹 / 情绪音频 / 参考图        → 人设跟着走

几条硬约定：

- 导入**一律新建 id**，绝不覆盖本机已有数据。所以同一个包导两次，只会多出
  「副本」，不会把原来的改坏。
- 素材按「名字 + 文件大小」去重：包里带的片段如果本机已经有了，直接复用，
  不会因为导了一次工程就让素材库翻倍。
- 路径全部重写。工程里的 `data/audio/<sid>/seg01.flac`、`clip_xxx` 这种
  带 id 的引用，导入后都指向新目录/新记录，跟原机器无关。
- 包里只放**用得到的东西**：工程导出只带该工程真正引用的片段，不是整个库。

不用 `import app`（`python app.py` 时它叫 `__main__`，再导一次会起第二个服务），
所以切片这里自己调 `media.cut_video`，不借 app 里那套带缓存的下游逻辑。
"""
from __future__ import annotations

import json
import re
import shutil
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

import media
import store

from paths import ROOT            # exe 同级，见 paths.py
AUDIO_DIR = ROOT / "data" / "audio"
EXPORT_DIR = ROOT / "data" / "exports"


def LIB() -> Path:
    """素材库根。现取，不在导入时锁死 —— 设置页能改。"""
    return store.library_dir()


def CHARS_DIR() -> Path:
    return store.chars_dir()

SCHEMA = 1
KIND_PROJECT = "project"
KIND_LIBRARY = "library"
KIND_CHARS = "characters"
KIND_AI_LIBRARY = "ai_library"

# 导出时那条本来就没品类（品类被删了 / 老数据）→ 包里写这个，导入方按名字合并或新建。
# 以前 `_ensure_category("")` 回落到「排序第一的品类」，等于把别人的素材悄悄塞进「藕粉」。
NO_CATEGORY = "未分类"



_KIND_CN = {KIND_PROJECT: "工程", KIND_LIBRARY: "素材库",
            KIND_CHARS: "角色库", KIND_AI_LIBRARY: "ai库"}

_BAD = '\\/:*?"<>|\r\n\t'
MEDIA_SUFFIX = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}


class BundleError(Exception):
    """包不对、缺文件、不是这个工具导出来的……都是这一类。"""


def _ids(v) -> list[str]:
    """把前端传来的 id 列表洗干净（去空、去重、保序）。空 = 全导。"""
    if not v:
        return []
    if isinstance(v, str):
        v = [x for x in v.split(",")]
    out: list[str] = []
    for x in v:
        s = str(x or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def _in_clause(ids: list[str]) -> str:
    """IN (?,?,…) 的占位符。空列表绝不能拼出 IN ()，那是语法错。"""
    return "(" + ",".join("?" * len(ids)) + ")"


# ---------------------------------------------------------------- 进度上报
# 导出 1GB 素材库要十几秒，前端只有一个转圈，用户根本不知道有没有在动。
# 这里用 thread-local：导出任务本身在自己的线程里跑，同时点两个导出也不会串。
_tl = threading.local()


def set_progress(cb) -> None:
    """注册进度回调 cb(累计字节, 刚写入的文件名)。传 None 取消。"""
    _tl.cb = cb


def _tick(nbytes: int, arc: str = "") -> None:
    cb = getattr(_tl, "cb", None)
    if cb is None:
        return
    try:
        cb(nbytes, arc)
    except Exception:       # 进度坏了不能把导出搞崩
        pass


# ------------------------------------------------------------------ 小工具
def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _safe(name: str, fallback: str = "未命名", limit: int = 60) -> str:
    s = "".join("_" if ch in _BAD else ch for ch in str(name or "")).strip()
    return (s or fallback)[:limit]


def _expired_ok(p: Path) -> bool:
    """清理一天前的导出包，别让 data/exports 越堆越大。"""
    try:
        return (time.time() - p.stat().st_mtime) > 24 * 3600
    except OSError:
        return False


def _prune_exports() -> None:
    if not EXPORT_DIR.is_dir():
        return
    for p in EXPORT_DIR.glob("*.zip"):
        if _expired_ok(p):
            try:
                p.unlink()
            except OSError:
                pass


def _zip_out(name: str) -> Path:
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    _prune_exports()
    dest = EXPORT_DIR / name
    n = 2
    while dest.exists():
        dest = EXPORT_DIR / f"{dest.stem.split('~')[0]}~{n}{dest.suffix}"
        n += 1
    return dest


def _uniq_arc(used: set[str], arc: str) -> str:
    """包内路径去重，重名的追加「 (2)」「 (3)」。

    zip 允许写同名条目，但读的时候 `zf.read(name)`/`getinfo(name)` 只认**最后一条**：
    库里三条同名的片段（比如「吃藕粉 · 近景」出现好几次）打成一个包，
    导进来就成了三条一模一样的片子。所以包内路径必须唯一。
    """
    key = arc.casefold()                       # Windows 文件名不区分大小写
    if key not in used:
        used.add(key)
        return arc

    head, _, name = arc.rpartition("/")
    stem, dot, ext = name.rpartition(".")
    if not stem:                               # 没有扩展名
        stem, dot, ext = name, "", ""
    n = 2
    while True:
        cand = f"{stem} ({n}){dot}{ext}"
        full = f"{head}/{cand}" if head else cand
        if full.casefold() not in used:
            used.add(full.casefold())
            return full
        n += 1


def _put(zf: zipfile.ZipFile, disk: Path, arc: str) -> int:
    """往 zip 里塞文件。视频压不动，直接存（STORED），省几分钟 CPU。"""
    if not disk.is_file():
        return 0
    comp = zipfile.ZIP_STORED if disk.suffix.lower() in MEDIA_SUFFIX else zipfile.ZIP_DEFLATED
    zf.write(disk, arc, compress_type=comp)
    try:
        size = disk.stat().st_size
    except OSError:
        size = 0
    _tick(size, arc)
    return size


def _put_json(zf: zipfile.ZipFile, arc: str, data: dict) -> None:
    zf.writestr(arc, json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"))


def _read_json(zf: zipfile.ZipFile, arc: str) -> dict:
    try:
        return json.loads(zf.read(arc).decode("utf-8"))
    except KeyError:
        raise BundleError(f"包里缺少 {arc}，不是这里导出来的？")
    except ValueError as e:
        raise BundleError(f"{arc} 解析失败：{e}")


def _arc_pool(zf: zipfile.ZipFile) -> dict[str, list[zipfile.ZipInfo]]:
    """包内路径 → 同名条目（按写入顺序排）。

    老包（1.0.11 之前）导出时片段名就是包内路径，同名的几条会写成多个同名条目。
    数据其实都在包里，只是 `zf.getinfo(name)` 永远只返回最后一条 ——
    这里按顺序一个个取出来，把被「覆盖」的那几条也还原回去。
    """
    pool: dict[str, list[zipfile.ZipInfo]] = {}
    for i in zf.infolist():
        pool.setdefault(i.filename, []).append(i)
    return pool


def _take_arc(pool: dict[str, list[zipfile.ZipInfo]], arc: str) -> zipfile.ZipInfo | None:
    """取这个路径的下一条，取完就从队列里去掉（同名条目按写入顺序消费）。"""
    q = pool.get(arc) or []
    if not q:
        return None
    return q.pop(0)


def _manifest(kind: str, counts: dict, extra: dict | None = None) -> dict:
    d = {"app": "video-pipeline", "schema": SCHEMA, "kind": kind,
         "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
         "counts": counts}
    if extra:
        d.update(extra)
    return d


def _check_manifest(zf: zipfile.ZipFile, kind: str) -> dict:
    man = _read_json(zf, "manifest.json")
    if man.get("app") != "video-pipeline":
        raise BundleError("这个 zip 不是本工具导出的（manifest 里没有 app 标记）")
    if man.get("kind") != kind:
        want = _KIND_CN.get(kind, kind)
        got = _KIND_CN.get(man.get("kind"), man.get("kind"))
        raise BundleError(f"包的用途不对：这个是「{got}」包，这里要导「{want}」")
    if int(man.get("schema") or 0) > SCHEMA:
        raise BundleError("包的格式比本程序新，先升级程序再导")
    return man


# ------------------------------------------------------------------ 分类 / 标签
def _ensure_category(name: str) -> str:
    """按名字找品类/分类，没有就建。角色库和素材库共用同一张表。

    名字为空 = 导出方那条本来就没品类，统一落到「未分类」：对方有就合并进去，
    没有就建一个。绝不借用「排序第一的品类」——那会把别人的素材塞进「藕粉」。
    """
    name = (name or "").strip() or NO_CATEGORY
    for c in store.list_categories():
        if c["name"] == name:
            return c["id"]
    return store.add_category(name)["id"]


def _cat_folder(cid: str) -> str:
    names = {c["id"]: c["name"] for c in store.list_categories()}
    return _safe(names.get(cid or "", ""), "未分类")


def _ensure_axis(axis_name: str) -> str:
    """按名字对齐维度，没有就建一个空维度。**绝不建占位标签。**

    这里原本写成 `_ensure_tag(name, "_")`，本意只是「把维度建出来」，实际每导入
    一次，包里每个维度下就多一个名字叫 `_` 的标签 —— 一个维度一个、永远不挂素材，
    标签页里就是一堆莫名其妙的条目。用户库里那 5 个 `_` 就是这么来的。
    """
    name = (axis_name or "").strip()
    if not name:
        return ""
    for a in store.list_axes("mat"):
        if a["name"] == name:
            return a["key"]
    try:
        return store.add_axis(name)["key"]
    except ValueError:                     # 并发/重名：再查一次
        for a in store.list_axes("mat"):
            if a["name"] == name:
                return a["key"]
    return ""


def _ensure_tag(axis_name: str, tag_name: str) -> str:
    """(维度名, 标签名) → 标签 id。维度按名字对齐，用户的命名才不会乱。"""
    axis_name, tag_name = (axis_name or "").strip(), (tag_name or "").strip()
    if not tag_name:
        return ""
    ax = _ensure_axis(axis_name)
    if not ax:
        return ""
    try:
        return store.add_tag(ax, tag_name)["id"]
    except ValueError:
        return ""


# ------------------------------------------------------------------ 素材文件
def _clip_media(c, tmpdir: Path) -> Path | None:
    """把一条片段落成实体文件（已有切片直接拿，没有就按时间码切）。

    只切到临时目录，不写回素材库——导出不该改用户的库。
    片段可能在素材库，也可能是 ai库 里的 AI 成片：路径按各自库根拼。
    """
    lib = c.get("lib") or "mat"
    f = (c.get("file") or "").strip()
    if f:
        p = store.media_abs(f, lib)
        if p and p.is_file():
            return p
    src = store.get_source(c.get("source_id") or "")
    if not src:
        return None
    sp = store.source_abs(src)
    if not sp or not sp.is_file():
        return None
    t_in, t_out = float(c.get("t_in") or 0), float(c.get("t_out") or 0)
    s_dur = float(src.get("duration") or 0)
    if t_in < 0.05 and (s_dur <= 0 or t_out >= s_dur - 0.05):
        return sp                       # 整片，不用切
    dest = tmpdir / f"{c['id']}{sp.suffix or '.mp4'}"
    media.cut_video(sp, t_in, t_out, dest)
    return dest if dest.is_file() else None


def _file_size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 0


def _clip_index() -> dict[tuple[str, int], str]:
    """本机已有素材的「名字+大小」索引，导入时用来去重。"""
    idx: dict[tuple[str, int], str] = {}
    with store._conn() as c:
        rows = c.execute("SELECT id,name,file,source_id FROM clips").fetchall()
    for r in rows:
        rel = (r["file"] or "").strip()
        src = store.get_source(r["source_id"]) or {}
        lib = src.get("lib") or "mat"
        if not rel:
            rel = src.get("rel_path") or ""
        p = store.media_abs(rel, lib)
        size = _file_size(p) if p else 0
        if size:
            idx[(r["name"] or "", size)] = r["id"]
    return idx


def _source_index() -> dict[tuple[str, int], str]:
    """原片的「名字+大小」索引。

    没有这张表，同一个素材库包导第二次会把几 GB 的原片再拷一份进来——
    片段那边已经按名字+大小复用了，原片也必须同样处理。
    """
    idx: dict[tuple[str, int], str] = {}
    with store._conn() as c:
        # lib 要一起选出来：ai库 和素材库的 rel_path 是各自相对的，
        # 少了这一列，导出预览时取 r["lib"] 会直接 IndexError。
        rows = c.execute(
            "SELECT id,name,rel_path,COALESCE(lib,'mat') lib FROM sources").fetchall()
    for r in rows:
        rel = (r["rel_path"] or "").strip()
        if not rel:
            continue
        p = store.media_abs(rel, r["lib"] or "mat")
        size = _file_size(p) if p else 0
        if size:
            idx[(r["name"] or "", size)] = r["id"]
    return idx


def _clip_sig_index() -> dict[tuple, str]:
    """「原片 + 名字 + 时间码」索引，用来认出第二次导入的同一条片段。

    `_clip_index` 比的是片段自己的文件大小，只对「整片入库」的片段有效；
    从原片里截出来的片段文件是空的，只能靠时间码判断是不是同一条。
    """
    idx: dict[tuple, str] = {}
    with store._conn() as c:
        rows = c.execute("SELECT id,source_id,name,t_in,t_out FROM clips"
                         " WHERE COALESCE(origin,'')<>'ai'").fetchall()
    for r in rows:
        idx[(r["source_id"] or "", r["name"] or "",
             round(float(r["t_in"] or 0), 2), round(float(r["t_out"] or 0), 2))] = r["id"]
    return idx


# ================================================================== 工程
def _project_clip_ids(doc: dict) -> list[str]:
    """按文档顺序收集这个工程引用的片段 id（去重保序）。"""
    out: list[str] = []
    seen: set[str] = set()

    def add(cid):
        cid = str(cid or "").strip()
        if cid and cid not in seen:
            seen.add(cid)
            out.append(cid)

    for sh in doc.get("shots") or []:
        a = sh.get("asset") or {}
        if a.get("ref"):
            add(a["ref"])
    for seg in (doc.get("audio") or {}).get("segments") or []:
        a = seg.get("asset") or {}
        if a.get("ref"):
            add(a["ref"])
        for ai in seg.get("ai_videos") or []:
            add(ai.get("clip_id"))
    # 自定义 AI 视频（GX01…）也在工程里，导工程包要一起带走
    for v in (doc.get("custom_ai") or {}).get("videos") or []:
        add(v.get("clip_id"))
    return out


def export_project(sid: str, with_media: bool = True) -> tuple[Path, dict]:
    sb = store.get_storyboard(sid)
    if not sb:
        raise BundleError("工程不存在")
    doc = sb["doc"]
    title = sb.get("title") or sid
    cats = {c["id"]: c["name"] for c in store.list_categories()}

    clip_ids = _project_clip_ids(doc)
    clips, missing = [], []
    tmpdir = EXPORT_DIR / f".cut~{uuid.uuid4().hex[:6]}"
    tmpdir.mkdir(parents=True, exist_ok=True)

    # 配音文件：段上的 file 和整篇的 src_audio
    audio_files: list[dict] = []
    audio = doc.get("audio") or {}
    candidates = [(seg.get("file") or "") for seg in (audio.get("segments") or [])]
    if audio.get("src_audio"):
        candidates.append(str(audio["src_audio"]))
    seen_audio: set[str] = set()
    audio_arcs: set[str] = set()
    for rel in candidates:
        rel = (rel or "").strip()
        if not rel or rel in seen_audio:
            continue
        seen_audio.add(rel)
        disk = (ROOT / rel) if not Path(rel).is_absolute() else Path(rel)
        if disk.is_file():
            audio_files.append({"old": rel, "arc": _uniq_arc(audio_arcs, f"audio/{disk.name}")})

    try:
        for cid in clip_ids:
            c = store.get_clip(cid)
            if not c:
                missing.append(cid)
                continue
            entry = {
                "key": cid, "name": c.get("name") or cid,
                "category": cats.get(c.get("category_id") or "", ""),
                "duration": round(float(c.get("duration") or 0), 3),
                "summary": c.get("summary") or "", "note": c.get("note") or "",
                "tags": [[t["axis_name"] if "axis_name" in t else t["axis"], t["name"]]
                         for t in (c.get("tags") or [])],
                "arc": "",
            }
            if with_media:
                try:
                    p = _clip_media(c, tmpdir)
                except Exception:                     # noqa: BLE001 切片失败就当没带
                    p = None
                if p:
                    entry["arc"] = f"media/{cid}{p.suffix or '.mp4'}"
                    entry["_src"] = str(p)
                else:
                    missing.append(cid)
            clips.append(entry)

        payload = {
            "project": {
                "id": sid, "title": title, "status": sb.get("status") or "draft",
                "category_id": sb.get("category_id") or "",
                "category_name": cats.get(sb.get("category_id") or "", ""),
                "created_at": sb.get("created_at") or "",
                "doc": doc,
            },
            "clips": [{k: v for k, v in c.items() if k != "_src"} for c in clips],
            "audio": audio_files,
            "with_media": bool(with_media),
        }
        dest = _zip_out(f"{_safe(title, sid)}_{_stamp()}.zip")
        size = 0
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            _put_json(zf, "manifest.json",
                      _manifest(KIND_PROJECT,
                                {"clips": len(clips), "audio": len(audio_files),
                                 "missing": len(missing)}, {"title": title, "sid": sid}))
            _put_json(zf, "project.json", payload)
            for a in audio_files:
                disk = (ROOT / a["old"]) if not Path(a["old"]).is_absolute() else Path(a["old"])
                size += _put(zf, disk, a["arc"])
            for c in clips:
                if c.get("_src"):
                    size += _put(zf, Path(c["_src"]), c["arc"])
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    return dest, {"clips": len(clips), "audio": len(audio_files),
                  "missing": missing, "bytes": size, "title": title}


def _walk_rewrite(node, path_map: dict[str, str]):
    """把 doc 里所有等于旧路径的字符串换成新路径（原地改，返回 node）。"""
    if isinstance(node, dict):
        for k, v in list(node.items()):
            node[k] = _walk_rewrite(v, path_map)
        return node
    if isinstance(node, list):
        return [_walk_rewrite(v, path_map) for v in node]
    if isinstance(node, str) and node in path_map:
        return path_map[node]
    return node


def _new_sid() -> str:
    base = "PJ-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    sid, n = base, 2
    while store.get_storyboard(sid):
        sid = f"{base}-{n}"
        n += 1
    return sid


def _import_clip_from_zip(zf: zipfile.ZipFile, entry: dict, cat_id: str,
                          cat_folder: str, idx: dict, src_cache: dict) -> str:
    """把包里一条片段还原成素材，返回新的 clip id。

    包里的片段都是实体文件（导出时已经切好），所以一律按「整片入库」处理：
    source 就指向这条 mp4，clip 覆盖全片。时间码语义不变，画面一模一样。
    """
    arc = entry.get("arc") or ""
    zinfo = zf.getinfo(arc) if arc else None
    if not zinfo:
        raise BundleError(f"片段「{entry.get('name')}」没带文件")
    size = zinfo.file_size
    hit = idx.get((entry.get("name") or "", size))
    if hit:
        return hit                                # 本机已经有了，直接复用

    name = _safe(entry.get("name") or "片段", "片段")
    dest_dir = LIB() / cat_folder / "导入"
    dest_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(arc).suffix.lower() or ".mp4"
    dest = dest_dir / f"{name}{suffix}"
    n = 2
    while dest.exists() and _file_size(dest) != size:
        dest = dest_dir / f"{name}_{n}{suffix}"
        n += 1
    if not dest.exists():
        tmp = dest.with_name(dest.stem + ".part" + dest.suffix)
        with zf.open(zinfo) as fh, tmp.open("wb") as out:
            shutil.copyfileobj(fh, out, 1024 * 1024)
        tmp.replace(dest)

    rel = dest.relative_to(LIB()).as_posix()
    info = {}
    try:
        info = media.probe_video(dest)
    except Exception:                             # noqa: BLE001 读不出就当 0，不挡导入
        info = {}
    dur = float(info.get("duration") or entry.get("duration") or 0)
    src = store.add_source(category_id=cat_id, name=name, rel_path=rel, duration=dur,
                           width=info.get("width") or 0, height=info.get("height") or 0,
                           fps=info.get("fps") or 0, vcodec=info.get("vcodec") or "",
                           acodec=info.get("acodec") or "", size=_file_size(dest))
    cid = store.add_clip(source_id=src["id"], category_id=cat_id, name=name,
                         t_in=0.0, t_out=round(dur, 3),
                         summary=entry.get("summary") or "",
                         note=entry.get("note") or "", status="ready")
    store.update_clip(cid, file=rel)              # 整片入库：file 直接指这条 mp4
    tag_ids = []
    for pair in entry.get("tags") or []:
        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
            tid = _ensure_tag(pair[0], pair[1])
            if tid:
                tag_ids.append(tid)
    if tag_ids:
        store.set_clip_tags(cid, tag_ids)
    idx[(name, size)] = cid
    return cid


def import_project(zip_path: Path) -> dict:
    with zipfile.ZipFile(zip_path) as zf:
        _check_manifest(zf, KIND_PROJECT)
        payload = _read_json(zf, "project.json")
        apool = _arc_pool(zf)         # 配音可能同名，按顺序取
        proj = payload.get("project") or {}
        doc = proj.get("doc") or {}
        if not isinstance(doc, dict):
            raise BundleError("project.json 里的 doc 不合法")

        title = (proj.get("title") or "导入的工程").strip() or "导入的工程"
        cat_id = _ensure_category(proj.get("category_name") or "")
        cat_folder = _cat_folder(cat_id)
        sid = _new_sid()

        meta = doc.setdefault("meta", {})
        meta["id"] = sid
        meta["title"] = title
        meta["category_id"] = cat_id
        meta["imported_from"] = proj.get("id") or ""

        # 1) 素材
        idx = _clip_index()
        clip_map: dict[str, str] = {}
        reused = 0
        for entry in payload.get("clips") or []:
            try:
                new_cid = _import_clip_from_zip(zf, entry, cat_id, cat_folder, idx, {})
            except BundleError:
                continue
            if new_cid and new_cid == idx.get((entry.get("name") or "", 0)):
                pass
            clip_map[entry.get("key") or ""] = new_cid

        # 2) 配音文件
        path_map: dict[str, str] = {}
        (AUDIO_DIR / sid).mkdir(parents=True, exist_ok=True)
        for a in payload.get("audio") or []:
            arc, old = a.get("arc") or "", a.get("old") or ""
            if not arc or not old:
                continue
            zinfo = _take_arc(apool, arc)
            if not zinfo:
                continue
            dest = AUDIO_DIR / sid / Path(arc).name
            with zf.open(zinfo) as fh, dest.open("wb") as out:
                shutil.copyfileobj(fh, out, 1024 * 1024)
            path_map[old] = dest.relative_to(ROOT).as_posix()
        if path_map:
            _walk_rewrite(doc, path_map)

        # 3) 片段引用：shots[].asset.ref、segments[].asset.ref、ai_videos[].clip_id
        dropped = 0
        for sh in doc.get("shots") or []:
            a = sh.get("asset") or {}
            ref = a.get("ref")
            if ref:
                if ref in clip_map:
                    a["ref"] = clip_map[ref]
                else:
                    a.pop("ref", None)
                    a["status"] = "missing"
                    a["why"] = "导入时没带上这条素材，重新挑一条"
                    dropped += 1
        for seg in (doc.get("audio") or {}).get("segments") or []:
            a = seg.get("asset") or {}
            if a.get("ref"):
                if a["ref"] in clip_map:
                    a["ref"] = clip_map[a["ref"]]
                else:
                    a.pop("ref", None)
                    a["status"] = "missing"
            for ai in seg.get("ai_videos") or []:
                old = ai.get("clip_id")
                if old in clip_map:
                    nc = clip_map[old]
                    ai["clip_id"] = nc
                    c = store.get_clip(nc) or {}
                    f = (c.get("file") or "").strip()
                    if f:
                        ai["url"] = "/library-files/" + f
                    ai["imported"] = True

        store.save_storyboard(doc, status=proj.get("status") or "draft")
        try:
            store.project_dir(sid, title)          # 建工程文件夹，导出时直接往里写
        except OSError:
            pass

    return {"sid": sid, "title": title, "clips": len(clip_map), "reused": reused,
            "audio": len(path_map), "missing_clips": dropped}


# ================================================================== 素材库
def export_library(with_media: bool = True, category_id: str = "",
                   clip_ids=None) -> tuple[Path, dict]:
    """打包素材库。

    两档：
      · 不传 clip_ids —— 整库（或某个品类）打包：原片 + 片段，对方能拿到完整上下文；
      · 传 clip_ids   —— 只打这几条（多选后「导出选中」）：**不带原片**，每条片段
        切成自己的文件（whole），包能小一个数量级。导进来会各自成为一条原片，
        不影响使用，只是丢掉了「同源」这层关系。
    """
    picked = _ids(clip_ids)
    cats = {c["id"]: c["name"] for c in store.list_categories()}
    axes = [{"name": a["name"], "sort": a.get("sort") or 0}
            for a in store.list_axes("mat")]
    tags = [{"axis_name": t.get("axis_name") or t["axis"], "name": t["name"],
             "sort": t.get("sort") or 0} for t in store.list_tags(lib="mat")
            if (t.get("name") or "").strip() not in ("", "_")]
    # 「我删过哪些默认维度/标签」必须跟着库走。不带的话，对方新装的程序启动时
    # 已经按默认值全量 seed 过一轮，一导入就把删掉的东西全复活了。
    tombstones = store.list_tombstones()

    # 素材库包只装素材库：ai库 的片子（AI 抽卡产物）不走这个包
    src_rows = []
    if not picked:                       # 选中模式不导原片，省体积也省时间
        with store._conn() as c:
            sql = "SELECT * FROM sources WHERE COALESCE(lib,'mat')<>'ai'"
            args = []
            if category_id:
                sql += " AND category_id=?"
                args.append(category_id)
            src_rows = [dict(r) for r in c.execute(sql, args)]

    clip_rows = []
    with store._conn() as c:
        sql = ("SELECT * FROM clips WHERE COALESCE(origin,'')<>'ai'"
               " AND EXISTS(SELECT 1 FROM sources s2 WHERE s2.id=clips.source_id"
               "             AND COALESCE(s2.lib,'mat')<>'ai')")
        args = []
        if category_id and not picked:
            sql += " AND category_id=?"
            args.append(category_id)
        if picked:
            sql += f" AND id IN {_in_clause(picked)}"
            args.extend(picked)
        clip_rows = [dict(r) for r in c.execute(sql, args)]

    tags_of = store.tags_of([r["id"] for r in clip_rows])
    clip_map_src = {r["id"]: r for r in clip_rows}

    sources, clips, missing = [], [], 0
    arcs: set[str] = set()          # 包内路径，重名的加序号（同名原片/片段很常见）
    tmpdir = EXPORT_DIR / f".lib~{uuid.uuid4().hex[:6]}"
    tmpdir.mkdir(parents=True, exist_ok=True)
    try:
        for r in src_rows:
            rel = (r.get("rel_path") or "").strip()
            disk = LIB() / rel
            has = with_media and disk.is_file()
            arc = ""
            if has:
                arc = _uniq_arc(arcs, f"files/{_safe(r.get('name') or Path(rel).stem, '原片')}"
                                      f"{disk.suffix}")
            sources.append({
                "key": r["id"], "name": r.get("name") or "",
                "category": cats.get(r.get("category_id") or "", ""),
                "duration": r.get("duration") or 0, "width": r.get("width") or 0,
                "height": r.get("height") or 0, "fps": r.get("fps") or 0,
                "vcodec": r.get("vcodec") or "", "acodec": r.get("acodec") or "",
                "note": r.get("note") or "",
                "arc": arc,
                "_src": str(disk) if has else "",
            })
            if with_media and not has:
                missing += 1

        for r in clip_rows:
            src = next((s for s in src_rows if s["id"] == r["source_id"]), None)
            t = tags_of.get(r["id"]) or []
            entry = {
                "key": r["id"], "source_key": r.get("source_id") or "",
                "name": r.get("name") or "",
                "category": cats.get(r.get("category_id") or "", ""),
                "t_in": r.get("t_in") or 0, "t_out": r.get("t_out") or 0,
                "summary": r.get("summary") or "", "note": r.get("note") or "",
                "tags": [[x.get("axis_name") or x["axis"], x["name"]] for x in t],
                "arc": "", "whole": False,
            }
            # 原片文件没带（或本来就没有）时，退回用这条片段自己的文件
            sp = store.source_abs(src) if src else None
            if with_media and not (sp and sp.is_file()):
                c = store.get_clip(r["id"]) or {}
                try:
                    p = _clip_media(c, tmpdir)
                except Exception:                 # noqa: BLE001
                    p = None
                if p:
                    entry["arc"] = _uniq_arc(
                        arcs, f"clips/{_safe(r.get('name') or r['id'], '片段')}{p.suffix}")
                    entry["whole"] = True
                    entry["_src"] = str(p)
                else:
                    missing += 1
            clips.append(entry)

        if picked and not clips:
            raise BundleError(f"选中的 {len(picked)} 条都不在素材库了（可能已被删除）")
        dest = _zip_out(f"素材库_{_stamp()}.zip")
        size = 0
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            _put_json(zf, "manifest.json",
                      _manifest(KIND_LIBRARY, {"sources": len(sources), "clips": len(clips),
                                               "missing": missing}))
            _put_json(zf, "library.json",
                      {"axes": axes, "tags": tags, "tombstones": tombstones,
                       "sources": sources, "clips": clips,
                       "with_media": bool(with_media)})
            for s in sources:
                if s.get("_src"):
                    size += _put(zf, Path(s["_src"]), s["arc"])
            for c in clips:
                if c.get("_src"):
                    size += _put(zf, Path(c["_src"]), c["arc"])
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    return dest, {"sources": len(sources), "clips": len(clips),
                  "missing": missing, "bytes": size, "picked": len(picked)}


def export_ai_library(category_id: str = "", sub: str = "",
                      clip_ids=None) -> tuple[Path, dict]:
    """打包 ai库：一条片子一个 mp4，按「品类/小类型」原样存档。

    和素材库包的区别：这里没有原片/切片两层，也不带帧图（导入后能重抽）。
    重点是把 **标签、备注（口播原文）、小类型** 一起带上 —— 光搬 mp4 等于丢了索引。

    传 clip_ids 就只打这几条（多选后「导出选中」）。
    """
    picked = _ids(clip_ids)
    cats = {c["id"]: c["name"] for c in store.list_categories()}
    axes = [{"name": a["name"], "sort": a.get("sort") or 0}
            for a in store.list_axes("ai")]
    tags = [{"axis_name": t.get("axis_name") or t["axis"], "name": t["name"],
             "sort": t.get("sort") or 0} for t in store.list_tags(lib="ai")
            if (t.get("name") or "").strip() not in ("", "_")]
    with store._conn() as c:
        sql = ("SELECT c.*, s.name AS source_name, s.rel_path AS rel_path, s.sub AS sub"
               " FROM clips c JOIN sources s ON s.id=c.source_id"
               " WHERE COALESCE(s.lib,'')='ai'")
        args: list = []
        if category_id and not picked:
            sql += " AND c.category_id=?"
            args.append(category_id)
        if sub and not picked:
            sql += " AND COALESCE(s.sub,'')=?"
            args.append(sub)
        if picked:
            sql += f" AND c.id IN {_in_clause(picked)}"
            args.extend(picked)
        rows = [dict(r) for r in c.execute(sql + " ORDER BY c.created_at", args)]

    tagmap = store.tags_of([r["id"] for r in rows])
    entries: list[dict] = []
    arcs: set[str] = set()
    missing = 0
    for r in rows:
        sub_key = (r.get("sub") or "seg").strip() or "seg"
        sub_name = store.AI_SUBS.get(sub_key) or store.AI_SUB_SEG
        folder = cats.get(r.get("category_id") or "", "未分类")
        disk = store.media_abs(r.get("rel_path") or "", "ai")
        has = bool(disk and disk.is_file())
        if not has:
            missing += 1
        arc = ""
        if has:
            arc = _uniq_arc(arcs, f"files/{_safe(folder)}/{_safe(sub_name)}/"
                                  f"{_safe(r.get('name') or Path(r['rel_path']).stem, '片子')}"
                                  f"{disk.suffix}")
        entries.append({
            "name": r.get("name") or "",
            "category": folder,
            "sub": sub_key,
            "note": r.get("note") or "",
            "summary": r.get("summary") or "",
            "t_in": r.get("t_in") or 0, "t_out": r.get("t_out") or 0,
            "tags": [[x.get("axis_name") or x["axis"], x["name"]]
                     for x in (tagmap.get(r["id"]) or [])],
            "arc": arc,
            "_src": str(disk) if has else "",
        })

    if picked and not entries:
        raise BundleError(f"选中的 {len(picked)} 条都不在 ai库 了（可能已被删除）")
    dest = _zip_out(f"ai库_{_stamp()}.zip")
    size = 0
    # 全是已压好的 mp4，deflate 只会白烧 CPU（569M 的库能差出十几分钟），直接存
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_STORED) as zf:
        _put_json(zf, "manifest.json",
                  _manifest(KIND_AI_LIBRARY, {"clips": len(entries), "missing": missing}))
        _put_json(zf, "ai.json", {"axes": axes, "tags": tags, "clips": entries})
        for e in entries:
            if e.get("_src"):
                size += _put(zf, Path(e["_src"]), e["arc"])
    return dest, {"clips": len(entries), "missing": missing, "bytes": size,
                  "picked": len(picked)}


def _ai_tag_id(axis_name: str, name: str) -> str:
    """按「维度名 + 标签名」在 ai库 里找标签，没有就建一个。

    只认 ai库 已有的维度：包里带了别的维度就跳过（不为了一个标签新建维度，
    那是人在「分类管理」里该做的决定）。
    """
    name = (name or "").strip()
    if not name:
        return ""
    want = (axis_name or "").strip()
    key = ""
    if want in (store.AI_KIND_AXIS, "小类型"):
        key = store.AI_KIND_AXIS
    else:
        for a in store.list_axes("ai"):
            if a["name"] == want or a["key"] == want:
                key = a["key"]
                break
    if not key:
        return ""
    for t in store.list_tags(axis=key, lib="ai"):
        if t["name"] == name:
            return t["id"]
    try:
        return store.add_tag(key, name, lib="ai")["id"]
    except Exception:                   # noqa: BLE001  —— 同名并发建过就查回来
        for t in store.list_tags(axis=key, lib="ai"):
            if t["name"] == name:
                return t["id"]
    return ""


def import_ai_library(zip_path: Path) -> dict:
    """把 ai库 包导进来：落回 品类/小类型 目录，标签和备注一起还原。

    去重口径：同目录下有同名且同大小的文件就当你已经导过，跳过。
    """
    have_before = {c["name"] for c in store.list_categories()}
    AI = store.ai_library_dir()
    kinds = store.ai_kind_tag_ids()       # 保证两个小类型标签在
    added = skipped = missing = 0
    tag_links = 0
    new_ids: list[str] = []
    with zipfile.ZipFile(zip_path) as zf:
        _check_manifest(zf, KIND_AI_LIBRARY)
        data = _read_json(zf, "ai.json")
        pool = _arc_pool(zf)          # 同名片子按顺序取，别都被最后一条顶掉
        taken: set[Path] = set()
        for e in (data.get("clips") or []):
            arc = (e.get("arc") or "").strip()
            zinfo = _take_arc(pool, arc) if arc else None
            if not zinfo:
                missing += 1
                continue
            sub = (e.get("sub") or "seg").strip() or "seg"
            sub_name = store.AI_SUBS.get(sub) or store.AI_SUB_SEG
            folder = _safe(e.get("category") or "未分类")
            cat_id = _ensure_category(e.get("category") or "")
            name = _safe(e.get("name") or Path(arc).stem, "片子")
            suffix = Path(arc).suffix.lower() or ".mp4"
            size = int(zinfo.file_size or 0)
            dest = _unique_dest(AI / folder / sub_name, name, suffix, size, taken)
            if dest.exists() and _file_size(dest) == size:
                skipped += 1          # 这条已经导过了，别重复建记录
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                with zf.open(zinfo) as fh, dest.open("wb") as out:
                    shutil.copyfileobj(fh, out, 1024 * 1024)
            except OSError:
                missing += 1
                continue
            info = media.probe_video(dest)
            dur = float(info.get("duration") or 0)
            if dur <= 0:
                dur = max(0.0, float(e.get("t_out") or 0) - float(e.get("t_in") or 0))
            rel = dest.relative_to(AI).as_posix()
            src = store.add_source(category_id=cat_id, name=dest.stem, rel_path=rel,
                                   duration=dur, width=info.get("width") or 0,
                                   height=info.get("height") or 0, fps=info.get("fps") or 0,
                                   vcodec=info.get("vcodec") or "", acodec=info.get("acodec") or "",
                                   size=info.get("size") or size, lib="ai", sub=sub)
            # 人主动导进来的成片，不是抽卡草稿：origin 留空，工程素材面板能挑到
            cid = store.add_clip(source_id=src["id"], category_id=cat_id, name=dest.stem,
                                 t_in=0.0, t_out=round(dur, 3),
                                 summary=e.get("summary") or "AI 生成",
                                 note=e.get("note") or "",
                                 status="extracting", origin="")
            # 整片入库：file 直接指向这条 mp4。不在导入线程里排队切片 —— 
            # 189 个后台任务同时写库会把库顶成只读（readonly database）。
            store.update_clip(cid, file=rel)
            ids = [tid for tid in (_ai_tag_id(a, n) for a, n in (e.get("tags") or [])) if tid]
            if not ids and sub in kinds:
                ids = [kinds[sub]]
            if ids:
                store.set_clip_tags(cid, ids)
                tag_links += len(ids)
            new_ids.append(cid)
            added += 1
    return {"clips": added, "skipped": skipped, "missing": missing,
            "tags": tag_links, "clip_ids": new_ids,
            "new_categories": _new_cats(have_before)}


def _unique_dest(dest_dir: Path, stem: str, suffix: str, size: int,
                 taken: set[Path] | None = None) -> Path:
    """落盘路径：同名就加 _2、_3；同大小且没被本次导入占用过 → 复用。

    `taken` 是本次导入已经写过的路径。同名同大小的三条不同片段，光看「文件存在
    且大小一样」会以为是同一条，全指到同一个文件上 —— 必须靠这个集合排除掉。
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    taken = taken if taken is not None else set()
    dest = dest_dir / f"{stem}{suffix}"
    n = 2
    while True:
        if dest not in taken:
            if not dest.exists():
                break
            if _file_size(dest) == size:
                taken.add(dest)
                return dest                      # 同样大小：就是它，别重复拷
        dest = dest_dir / f"{stem}_{n}{suffix}"
        n += 1
    taken.add(dest)
    return dest


def import_library(zip_path: Path) -> dict:
    have_before = {c["name"] for c in store.list_categories()}
    with zipfile.ZipFile(zip_path) as zf:
        _check_manifest(zf, KIND_LIBRARY)
        data = _read_json(zf, "library.json")

        # 「源库删过什么」先搬进来再清一次。本机是新装的话，启动那一步已经按默认值
        # 把维度标签全 seed 了一遍 —— 墓碑后到，光写进表不管用，得立刻照它清。
        buried = data.get("tombstones") or []
        if buried:
            store.import_tombstones(buried)
        purged = store.purge_buried()

        # 维度先铺好（只建维度，不建占位标签），标签按名字对齐
        for ax in data.get("axes") or []:
            _ensure_axis(ax.get("name") or "")
        for t in data.get("tags") or []:
            _ensure_tag(t.get("axis_name") or "", t.get("name") or "")

        idx = _clip_index()
        src_idx = _source_index()
        sig_idx = _clip_sig_index()
        pool = _arc_pool(zf)          # 同名条目按顺序取（老包会撞名，见 _arc_pool）
        taken: set[Path] = set()      # 本次导入已落过的路径
        src_map: dict[str, str] = {}
        added_src = skipped_src = 0

        for s in data.get("sources") or []:
            cat_id = _ensure_category(s.get("category") or "")
            folder = _cat_folder(cat_id)
            arc = s.get("arc") or ""
            if not arc:
                # 没带文件：只留个念想没意义，跳过（片段会走自己的文件）
                skipped_src += 1
                continue
            zinfo = _take_arc(pool, arc)
            if not zinfo:
                skipped_src += 1
                continue
            size = zinfo.file_size
            name = _safe(s.get("name") or Path(arc).stem, "原片")

            # 本机已经有同名的同大小原片 → 直接挂上，不再拷一份
            hit_src = src_idx.get((name, size))
            if hit_src:
                src_map[s.get("key") or ""] = hit_src
                skipped_src += 1
                continue

            suffix = Path(arc).suffix.lower() or ".mp4"
            dest = _unique_dest(LIB() / folder / "导入", name, suffix, size, taken)
            if not dest.exists():
                tmp = dest.with_name(dest.stem + ".part" + dest.suffix)
                with zf.open(zinfo) as fh, tmp.open("wb") as out:
                    shutil.copyfileobj(fh, out, 1024 * 1024)
                tmp.replace(dest)
            info = {}
            try:
                info = media.probe_video(dest)
            except Exception:                     # noqa: BLE001
                info = {}
            rec = store.add_source(
                category_id=cat_id, name=name, rel_path=dest.relative_to(LIB()).as_posix(),
                duration=float(info.get("duration") or s.get("duration") or 0),
                width=int(info.get("width") or s.get("width") or 0),
                height=int(info.get("height") or s.get("height") or 0),
                fps=float(info.get("fps") or s.get("fps") or 0),
                vcodec=info.get("vcodec") or s.get("vcodec") or "",
                acodec=info.get("acodec") or s.get("acodec") or "",
                size=_file_size(dest), note=s.get("note") or "")
            src_map[s.get("key") or ""] = rec["id"]
            src_idx[(name, size)] = rec["id"]
            added_src += 1

        added_clip = reused_clip = 0
        # 包里不带帧图（那是本机缓存），新加的这些片段要回后台补抽，
        # 否则素材库里整页都是灰占位，得一条条手动点「按数字重抽」。
        new_ids: list[str] = []
        for c in data.get("clips") or []:
            name = _safe(c.get("name") or "片段", "片段")
            cat_id = _ensure_category(c.get("category") or "")
            folder = _cat_folder(cat_id)
            src_id = src_map.get(c.get("source_key") or "")

            # 没原片（或这条自带整片文件）→ 自己当一条原片
            if not src_id or c.get("whole"):
                arc = c.get("arc") or ""
                if not arc:
                    continue
                zinfo = _take_arc(pool, arc)
                if not zinfo:
                    continue
                size = zinfo.file_size
                hit = idx.get((name, size))
                if hit:
                    reused_clip += 1
                    continue
                suffix = Path(arc).suffix.lower() or ".mp4"
                dest = _unique_dest(LIB() / folder / "导入", name, suffix, size, taken)
                if not dest.exists():
                    tmp = dest.with_name(dest.stem + ".part" + dest.suffix)
                    with zf.open(zinfo) as fh, tmp.open("wb") as out:
                        shutil.copyfileobj(fh, out, 1024 * 1024)
                    tmp.replace(dest)
                try:
                    info = media.probe_video(dest)
                except Exception:                 # noqa: BLE001
                    info = {}
                dur = float(info.get("duration") or 0)
                srec = store.add_source(
                    category_id=cat_id, name=name, rel_path=dest.relative_to(LIB()).as_posix(),
                    duration=dur, width=info.get("width") or 0,
                    height=info.get("height") or 0, fps=info.get("fps") or 0,
                    vcodec=info.get("vcodec") or "", acodec=info.get("acodec") or "",
                    size=_file_size(dest))
                cid = store.add_clip(source_id=srec["id"], category_id=cat_id, name=name,
                                     t_in=0.0, t_out=round(dur, 3),
                                     summary=c.get("summary") or "",
                                     note=c.get("note") or "", status="ready")
                store.update_clip(cid, file=dest.relative_to(LIB()).as_posix())
                added_clip += 1
                new_ids.append(cid)
            else:
                t_in = float(c.get("t_in") or 0)
                t_out = float(c.get("t_out") or 0)
                # 同一个包的第二次导入：原片、名字、时间码都一样，就是同一条片段
                sig = (src_id, name, round(t_in, 2), round(t_out, 2))
                hit2 = sig_idx.get(sig)
                if hit2:
                    cid = hit2
                    reused_clip += 1
                else:
                    cid = store.add_clip(source_id=src_id, category_id=cat_id, name=name,
                                         t_in=t_in, t_out=t_out,
                                         summary=c.get("summary") or "",
                                         note=c.get("note") or "", status="ready")
                    sig_idx[sig] = cid
                    added_clip += 1
                    new_ids.append(cid)

            tag_ids = [_ensure_tag(p[0], p[1]) for p in (c.get("tags") or [])
                       if isinstance(p, (list, tuple)) and len(p) >= 2]
            if tag_ids:
                store.set_clip_tags(cid, [t for t in tag_ids if t])

    return {"sources": added_src, "sources_skipped": skipped_src,
            "clips": added_clip, "clips_reused": reused_clip,
            "new_categories": _new_cats(have_before),
            "purged": purged,
            "clip_ids": new_ids}


# ================================================================== 角色库
def _char_files(ch: dict) -> list[str]:
    out = []
    if ch.get("voice_ref"):
        out.append(ch["voice_ref"])
    for v in (ch.get("emotion_audios") or {}).values():
        if v:
            out.append(v)
    out.extend([p for p in (ch.get("ref_images") or []) if p])
    out.extend([p for p in (ch.get("stills") or []) if p])
    return out


def export_characters(char_ids=None) -> tuple[Path, dict]:
    """打包角色库。

    传 char_ids 就只打这几个角色（多选后「导出选中」）—— 一个角色带三视图、
    静帧和情绪音频，几十个角色能到几百 MB，只挑要用的那几个很实在。
    """
    picked = _ids(char_ids)
    cats = store.list_categories()
    chars = store.list_characters()
    if picked:
        keep = set(picked)
        chars = [ch for ch in chars if ch["id"] in keep]
    cat_name = {c["id"]: c["name"] for c in cats}

    items, files, used = [], 0, []
    arcs: set[str] = set()
    for ch in chars:
        cat = cat_name.get(ch.get("category_id") or "", "") or NO_CATEGORY
        if cat not in used:
            used.append(cat)
        entry = {"id": ch["id"], "name": ch["name"],
                 "category": cat,
                 "note": ch.get("note") or "", "voice_ref": ch.get("voice_ref") or "",
                 "emotion_audios": ch.get("emotion_audios") or {},
                 "ref_images": ch.get("ref_images") or [],
                 "stills": ch.get("stills") or [], "arcs": {}}
        for p in _char_files(ch):
            disk = (ROOT / p) if not Path(p).is_absolute() else Path(p)
            if disk.is_file():
                entry["arcs"][p] = _uniq_arc(arcs, f"files/{ch['id']}/{disk.name}")
                files += 1
        items.append(entry)

    if picked and not items:
        raise BundleError(f"选中的 {len(picked)} 个角色都不在了（可能已被删除）")
    dest = _zip_out(f"角色库_{_stamp()}.zip")
    size = 0
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        _put_json(zf, "manifest.json",
                  _manifest(KIND_CHARS, {"characters": len(items), "files": files}))
        # 只带「这次真的导出的角色用到的品类」。以前带整张品类表，导入方会
        # 照着全建一遍 —— 导一个角色，凭空多出七八个空品类。
        _put_json(zf, "characters.json",
                  {"categories": [{"name": n} for n in used], "characters": items})
        for it in items:
            for old, arc in it["arcs"].items():
                disk = (ROOT / old) if not Path(old).is_absolute() else Path(old)
                size += _put(zf, disk, arc)
    return dest, {"characters": len(items), "files": files, "bytes": size,
                  "picked": len(picked)}


def import_characters(zip_path: Path) -> dict:
    have_before = {c["name"] for c in store.list_categories()}
    with zipfile.ZipFile(zip_path) as zf:
        _check_manifest(zf, KIND_CHARS)
        data = _read_json(zf, "characters.json")
        # 包里的 categories 只是快照，不再照着全建：只按实际导入的角色建品类。
        # （老包会带整张表，这里也一并不理，避免导入一个角色带出一堆空品类。）

        added = 0
        cpool = _arc_pool(zf)
        for ch in data.get("characters") or []:
            cat_id = _ensure_category(ch.get("category") or "")
            cid = "chr_" + uuid.uuid4().hex[:10]
            dest_dir = CHARS_DIR() / cid
            dest_dir.mkdir(parents=True, exist_ok=True)

            path_map: dict[str, str] = {}
            for old, arc in (ch.get("arcs") or {}).items():
                zinfo = _take_arc(cpool, arc)
                if not zinfo:
                    continue
                disk = dest_dir / Path(arc).name
                with zf.open(zinfo) as fh, disk.open("wb") as out:
                    shutil.copyfileobj(fh, out, 1024 * 1024)
                path_map[old] = disk.relative_to(ROOT).as_posix()

            def fix(p: str) -> str:
                return path_map.get(p, "")

            emotions = {}
            for k, v in (ch.get("emotion_audios") or {}).items():
                nv = fix(v)
                if nv:
                    emotions[k] = nv
            store.upsert_character(
                cid, name=ch.get("name") or "导入的角色", category_id=cat_id,
                note=ch.get("note") or "",
                voice_ref=fix(ch.get("voice_ref") or ""),
                emotion_audios=emotions,
                ref_images=[p for p in (fix(x) for x in ch.get("ref_images") or []) if p],
                stills=[p for p in (fix(x) for x in ch.get("stills") or []) if p])
            added += 1

    return {"characters": added, "new_categories": _new_cats(have_before)}


# ================================================================== 导入预览
# 导入前先算清楚「会新建哪些品类、每个品类加几条」，让用户确认后再落盘。
# 只读包里的 json 和本机库，不写任何文件。
def _slot(acc: dict, name: str) -> dict:
    return acc.setdefault(name, {"count": 0, "files": 0, "sources": 0})


def _cat_rows(acc: dict) -> list[dict]:
    """{品类名: 计数} → 前端要的行：已有品类排前面，要新建的排后面。"""
    have = {c["name"] for c in store.list_categories()}
    rows = []
    for name, v in acc.items():
        row = {"name": name, "exists": name in have}
        row.update(v)
        rows.append(row)
    rows.sort(key=lambda r: (not r["exists"], -(r.get("count") or 0), r["name"]))
    return rows


def _new_cats(before: set[str]) -> list[str]:
    """导入过程中真正新建的品类名，给完成提示用。"""
    return sorted(c["name"] for c in store.list_categories() if c["name"] not in before)


def _pack(kind: str, unit: str, rows: list[dict], totals: dict,
          exported_at: str = "", notes: list[str] | None = None) -> dict:
    return {"kind": kind, "unit": unit, "categories": rows,
            "new_categories": [r["name"] for r in rows if not r["exists"]],
            "totals": totals, "exported_at": exported_at or "",
            "notes": notes or []}


def preview_bundle(kind: str, zip_path: Path) -> dict:
    """按包类型出预览。工程包不支持：它导入时才碰品类，预览意义不大。"""
    if kind == KIND_CHARS:
        return _preview_characters(zip_path)
    if kind == KIND_LIBRARY:
        return _preview_library(zip_path)
    if kind == KIND_AI_LIBRARY:
        return _preview_ai_library(zip_path)
    raise BundleError("这种包没有导入预览")


def _preview_characters(zip_path: Path) -> dict:
    with zipfile.ZipFile(zip_path) as zf:
        man = _check_manifest(zf, KIND_CHARS)
        data = _read_json(zf, "characters.json")
        have = {i.filename for i in zf.infolist()}
    acc, files = {}, 0
    for ch in data.get("characters") or []:
        slot = _slot(acc, (ch.get("category") or "").strip() or NO_CATEGORY)
        slot["count"] += 1
        n = sum(1 for arc in (ch.get("arcs") or {}).values() if arc in have)
        slot["files"] += n
        files += n
    rows = _cat_rows(acc)
    return _pack(KIND_CHARS, "角色", rows,
                 {"count": sum(r["count"] for r in rows), "files": files,
                  "skipped": 0, "missing": 0},
                 man.get("exported_at"),
                 ["角色不做去重：同一个包导两次会出现两份，想避免就先删掉旧的"])


def _preview_library(zip_path: Path) -> dict:
    with zipfile.ZipFile(zip_path) as zf:
        man = _check_manifest(zf, KIND_LIBRARY)
        data = _read_json(zf, "library.json")
        sizes = {i.filename: i.file_size for i in zf.infolist()}
    src_idx = _source_index()            # (名字, 大小) → 本机原片 id，精确
    acc, files, skip_src, missing = {}, 0, 0, 0
    for s in data.get("sources") or []:
        slot = _slot(acc, (s.get("category") or "").strip() or NO_CATEGORY)
        slot["sources"] += 1
        arc = s.get("arc") or ""
        if not arc or arc not in sizes:
            missing += 1
            continue
        if (s.get("name") or "", int(sizes[arc])) in src_idx:
            skip_src += 1                # 库里已有同名同大小的原片
            continue
        slot["files"] += 1
        files += 1
    for c in data.get("clips") or []:
        slot = _slot(acc, (c.get("category") or "").strip() or NO_CATEGORY)
        slot["count"] += 1
        arc = c.get("arc") or ""
        if arc and arc in sizes:
            slot["files"] += 1
            files += 1
    rows = _cat_rows(acc)
    return _pack(KIND_LIBRARY, "片段", rows,
                 {"count": sum(r["count"] for r in rows),
                  "sources": sum(r["sources"] for r in rows),
                  "files": files, "skipped": skip_src, "missing": missing},
                 man.get("exported_at"),
                 ["原片按「名字＋大小」去重，已有会跳过；片段按「原片＋时间码」去重，"
                  "具体跳过几条要等导入完才知道"])


def _preview_ai_library(zip_path: Path) -> dict:
    AI = store.ai_library_dir()
    with zipfile.ZipFile(zip_path) as zf:
        man = _check_manifest(zf, KIND_AI_LIBRARY)
        data = _read_json(zf, "ai.json")
        sizes = {i.filename: i.file_size for i in zf.infolist()}
    acc, files, skipped, missing = {}, 0, 0, 0
    for e in data.get("clips") or []:
        arc = (e.get("arc") or "").strip()
        if not arc or arc not in sizes:
            missing += 1
            continue
        name = (e.get("category") or "").strip() or NO_CATEGORY
        sub = (e.get("sub") or "seg").strip() or "seg"
        sub_name = store.AI_SUBS.get(sub) or store.AI_SUB_SEG
        stem = _safe(e.get("name") or Path(arc).stem, "片子")
        suffix = Path(arc).suffix.lower() or ".mp4"
        # 和 import 那边的落脚点保持一致：品类/小类型/名字.mp4
        dest = AI / _safe(name) / sub_name / (stem + suffix)
        if dest.is_file() and _file_size(dest) == int(sizes[arc]):
            skipped += 1                 # 同名同大小，导过了
            continue
        slot = _slot(acc, name)
        slot["count"] += 1
        files += 1
    rows = _cat_rows(acc)
    return _pack(KIND_AI_LIBRARY, "片子", rows,
                 {"count": sum(r["count"] for r in rows), "files": files,
                  "skipped": skipped, "missing": missing},
                 man.get("exported_at"),
                 ["同名同大小的片子会跳过；封面导入后在后台补，刷新一下就能看到"])
