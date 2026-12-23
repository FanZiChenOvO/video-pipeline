"""后台任务队列。

**N 条并行消费**（默认 5，等于平台给的单账户并发额度）。每条消费线独占
一个「平台运行名额」，从上传素材、提交、等到出片、下载入库全在一条线里走；
排超过额度的任务就留在本地 pending，等的是一条线空出来，而不是
等前一条从头跑到尾。

以前这里是单线程串行：一次排三条，第二条要等第一条下完片子才开始提交，
5 分钟的任务三条就是 15 分钟。现在三条同时提交、同时等，总耗时按最长那条算。

一条线失败不影响别的线；本地文件读改写按「工程」加锁，避免两条线
同时改同一个分镜文档时互相覆盖。

分两段式：TTS 生成完就把音频真实时长回填进分镜，重排整条时间轴，
画面秒数由此确定，不再靠文案里估的数字。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

import chenyu
import media
import store

from paths import ROOT            # exe 同级，见 paths.py
AUDIO_DIR = ROOT / "data" / "audio"

_client: chenyu.ChenyuClient | None = None
_client_lock = threading.Lock()
_manifest_cache: dict[str, dict] = {}
_manifest_lock = threading.Lock()

# 平台单账户同时运行上限。改 config/app.json 的 queue.concurrency 即可，
# 临时调试也可以用环境变量 CHENYU_CONCURRENCY 覆盖（改完重启服务生效）。
DEFAULT_CONCURRENCY = 5
MAX_CONCURRENCY = 10

# 平台回「并发满了」时，任务退回 pending 等一会儿再试，别记成失败：
# 那是排队，不是错。重试到头还进不去才判失败。
DEFER_WAIT = 12.0
DEFER_MAX = 40
_BUSY_HINTS = ("并发", "同时运行", "运行中的任务", "too many", "rate limit",
               "429", "请求过于频繁", "队列已满", "系统繁忙")

# 同一进程里多条消费线抢任务：store 的 SELECT+UPDATE 中间有窗口，
# 两条线可能同时选中同一条 → 同一次提交被发两遍、扣两次钱。这里加进程内锁。
_take_lock = threading.Lock()

# 本地文件读改写要按 key 串行：分镜文档是「读-改-写」，两条线同时改同一篇
# 会有一条的改动被覆盖（比如两个镜头同时回填时长）。上传同一个文件也同理。
_key_locks: dict[str, threading.RLock] = {}
_key_locks_guard = threading.Lock()
# 入库挑文件名要独占：并行的两条线可能同时给同一镜头出片
_ingest_lock = threading.Lock()


def _key_lock(key: str) -> threading.RLock:
    with _key_locks_guard:
        lk = _key_locks.get(key)
        if lk is None:
            lk = _key_locks[key] = threading.RLock()
        return lk


def _concurrency() -> int:
    n = 0
    env = (os.environ.get("CHENYU_CONCURRENCY") or "").strip()
    if env.isdigit():
        n = int(env)
    else:
        try:
            cfg = json.loads((ROOT / "config" / "app.json").read_text(encoding="utf-8"))
            n = int(((cfg.get("queue") or {}).get("concurrency")) or 0)
        except (OSError, ValueError, TypeError):
            n = 0
    return max(1, min(n or DEFAULT_CONCURRENCY, MAX_CONCURRENCY))


def _log(tag: str, msg: str) -> None:
    """跟 app.log_event 同一个文件：任务失败时能对着时间点查是哪个工作流。"""
    try:
        d = ROOT / "logs"
        d.mkdir(parents=True, exist_ok=True)
        with (d / "app.log").open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{tag}] {msg}\n")
    except OSError:
        pass


def get_client() -> chenyu.ChenyuClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = chenyu.ChenyuClient()
        return _client


def reset_client() -> None:
    """改了 api.env 后清掉缓存的 client。"""
    global _client
    with _client_lock:
        _client = None
    _manifest_cache.clear()


# ---------------------------------------------------------------- 素材上传
# 平台的 temp_input 资源只活 48 小时（/assets 返回的 expires_at）。
# 拿过期地址去提交，平台会回「node_xxx 资源无效：资源已过期」——不是参数错，
# 是地址死了。所以缓存必须带有效期，快到期就重传。
_EXPIRED_HINTS = ("资源已过期", "资源无效", "过期", "expired", "asset_expired",
                  "invalid asset", "asset not found")


def _looks_expired(msg: str) -> bool:
    m = (msg or "").lower()
    return any(h.lower() in m for h in _EXPIRED_HINTS)


def _run_error(info: dict) -> str:
    """把平台给的 error_message 抬成人看得懂的话；素材过期顺带说清怎么办。"""
    msg = info.get("error_message") or info.get("error_code") or ""
    if _looks_expired(msg):
        msg = f"{msg}｜素材在平台只留 48 小时，点「重新生成」会自动重传，参数不用改"
    return msg


def asset_uri(client: chenyu.ChenyuClient, path: Path, media_type: str,
              force: bool = False) -> str:
    """拿一个可用的 asset:// 地址。缓存过期（或 force）就重新上传并记新有效期。

    按文件路径加锁：并行的两条线同时用同一个素材（比如两个镜头共用一张参考图）
    时只上传一次，另一条等它传完直接读缓存，别把同一个 100MB 视频传两遍。
    """
    key = str(path)
    with _key_lock("asset:" + key):
        if not force:
            hit = store.get_asset_uri(key)
            if hit:
                return hit
        meta = client.upload_asset_meta(path, media_type)
        store.set_asset_uri(key, media_type, meta["uri"], meta.get("expires_at"))
        left = (meta.get("expires_at") or 0) - time.time()
        _log("asset", f"上传 {path.name} → {meta['uri']}（剩 {left / 3600:.1f} 小时）")
        return meta["uri"]


def submit_with_retry(client: chenyu.ChenyuClient, workflow_id: str, revision_id: str,
                      inputs: dict, uploads: dict[str, tuple[Path, str]],
                      idempotency_key: str, accept_risk: bool = False,
                      tag: str = "") -> dict:
    """提交工作流；报「资源已过期」就把素材重传一遍再试一次。

    平台是在**提交时**校验素材的，过期直接拒绝、不建 run，所以这一步重试
    不会重复扣费。重传后还失败，就不是地址的问题，原样抛出去给人看。
    """
    def _submit(key: str) -> dict:
        return client.submit_run(workflow_id, revision_id, inputs,
                                 idempotency_key=key,
                                 accept_external_cost_risk=accept_risk)

    try:
        return _submit(idempotency_key)
    except chenyu.ChenyuError as e:
        if not uploads or not _looks_expired(str(e)):
            raise
        _log("asset", f"{tag} 提交报资源过期（{e}），重传 {len(uploads)} 个素材后重试")
        for name, (path, mt) in uploads.items():
            store.drop_asset_uri(str(path))
            inputs[name] = asset_uri(client, path, mt, force=True)
        return _submit(f"{idempotency_key}-r1")


def required_params(client: chenyu.ChenyuClient, workflow_id: str) -> dict:
    """取工作流的参数清单（带缓存）。工作流改版后参数名会变，靠它兜底。"""
    with _manifest_lock:
        if workflow_id not in _manifest_cache:
            d = client.get_workflow(workflow_id)
            _manifest_cache[workflow_id] = {
                p["name"]: p for p in (d.get("editable_parameter_manifest") or [])
            }
        return _manifest_cache[workflow_id]


def fill_required(man: dict, inputs: dict) -> None:
    """补齐遗漏的必填项：数字补 0，其他类型直接报错说明缺哪个。"""
    for name, spec in man.items():
        if not spec.get("required") or name in inputs:
            continue
        vt = spec.get("value_type")
        if vt in ("float", "int", "number"):
            inputs[name] = 0.0 if vt == "float" else 0
        else:
            raise chenyu.ChenyuError(
                "工作流缺必填参数",
                f"{name}（{spec.get('display_name', '')}），去设置页补上",
            )


def rel(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT)).replace("\\", "/")
    except ValueError:
        return str(path).replace("\\", "/")


# ---------------------------------------------------------------- 时间轴
def seg_kind(seg: dict) -> str:
    """段类型：vo 要配音；dialog 是画面对白（观众提问、对方说话），不配音；
    silent 是无对白空镜。非 vo 段的时长由画面决定，不看配音。"""
    k = str(seg.get("kind") or "vo")
    return k if k in ("vo", "dialog", "silent") else "vo"


def seg_say_text(seg: dict) -> str:
    """这一段实际送去念的文本。

    多音字（冲 chōng / 充）这类问题靠「单段临时替换」解决：
    段设置 seg.tts.text > 原文 seg.text。临时文本只在生成时用，
    seg.text、分镜台词、导出清单都不动，所以改错了随时清掉就行。
    """
    tts = seg.get("tts") if isinstance(seg.get("tts"), dict) else {}
    return str((tts or {}).get("text") or "").strip() or str(seg.get("text") or "").strip()


# ---------------------------------------------------------------- 配音候选架
# 一段口播的声音有三种出身：
#   full    从整篇音频里按 [入,出] 切出来的，位置在 src_span 上，可以反复重切
#   tts     单独配的（重配 / 单段生成），整篇里没有它
#   merged  合并两段时拼出来的
# 不管哪种，落到 seg.file 上的那条 =「当前采用」。被换下来、被弃用的都进
# seg.takes 候选架：能试听、能切回去，文件不删。这样「重配」永远不丢旧声音，
# 「全部重切」这类批量操作也没有存在的必要了——一次只动一段。
TAKES_MAX = 8


def text_sig(t: str) -> str:
    """文案指纹：判断一条旧配音还配不配得上这段现在的文字。"""
    plain = "".join(ch for ch in str(t or "") if not ch.isspace())
    return hashlib.md5(plain.encode("utf-8")).hexdigest()[:8]


def seg_sig(seg: dict) -> str:
    return text_sig((seg or {}).get("text") or "")


def current_take(seg: dict) -> dict:
    """把「当前采用的那条音频」拍成一条候选。为空说明这段现在是没声的。"""
    f = str((seg or {}).get("file") or "")
    if not f:
        return {}
    sp = seg.get("src_span")
    span = None
    if isinstance(sp, (list, tuple)) and len(sp) == 2:
        try:
            span = [round(float(sp[0]), 3), round(float(sp[1]), 3)]
        except (TypeError, ValueError):
            span = None
    try:
        dur = round(float(seg.get("duration") or 0), 3)
    except (TypeError, ValueError):
        dur = 0.0
    return {"file": f, "duration": dur,
            "kind": str(seg.get("audio_src") or ("full" if span else "tts")),
            "span": span,
            "task_id": str(seg.get("audio_task") or ""),
            "sig": str(seg.get("audio_sig") or seg_sig(seg)),
            "conf": str(seg.get("cut_conf") or ""),
            "at": int(time.time() * 1000)}


def _drop_take_file(seg: dict, take: dict) -> None:
    """候选架满了一条被挤出去：把它的文件删掉，别在磁盘上留垃圾。

    只删「自己切的段音频」——必须落在 data/audio 下、文件名以 seg 开头，
    而且不是当前采用的那条、也没有别的候选还引用它。
    """
    f = str((take or {}).get("file") or "")
    if not f or f == str(seg.get("file") or ""):
        return
    if any(t.get("file") == f for t in (seg.get("takes") or [])):
        return
    p = ROOT / f
    try:
        if not p.is_file() or not p.name.startswith("seg"):
            return
        if AUDIO_DIR.resolve() not in p.resolve().parents:
            return
        p.unlink()
    except OSError:
        pass


def push_take(seg: dict, take: dict) -> None:
    """把一条音频放进候选架（同文件同位置视为同一条，只更新不重复记）。"""
    if not take or not take.get("file"):
        return
    lst = list(seg.get("takes") or [])
    for t in lst:
        if t.get("file") == take["file"] and t.get("span") == take.get("span"):
            t.update({k: v for k, v in take.items() if v not in (None, "")})
            seg["takes"] = lst
            return
    lst.append(take)
    keep = lst[-TAKES_MAX:]
    seg["takes"] = keep
    for old in lst[:-TAKES_MAX]:
        _drop_take_file(seg, old)


def shelf_current(seg: dict) -> dict:
    """把当前采用的那条退回候选架，并把这段清成「待配音」。"""
    cur = current_take(seg)
    if cur:
        push_take(seg, cur)
    seg["file"] = ""
    seg["duration"] = 0
    for k in ("src_span", "cut_conf", "own_audio", "audio_src", "audio_task", "audio_sig"):
        seg.pop(k, None)
    seg["needs_revoice"] = True
    bump_audio_ver(seg)
    return cur


def adopt_take(seg: dict, take: dict, fallback_dur: float = 0.0) -> dict:
    """把候选架里的一条设为当前采用。"""
    f = str(take.get("file") or "")
    if not f:
        raise ValueError("这条候选没有音频文件")
    if not (ROOT / f).is_file():
        raise ValueError("这条候选的音频文件已经不在磁盘上了")
    dur = float(take.get("duration") or 0) or float(fallback_dur or 0)
    if dur <= 0:
        dur = media.probed_duration(ROOT / f) or 0
    seg["file"] = f
    seg["duration"] = round(dur, 3)
    kind = str(take.get("kind") or "tts")
    span = take.get("span")
    if kind == "full" and isinstance(span, (list, tuple)) and len(span) == 2:
        seg["src_span"] = [round(float(span[0]), 3), round(float(span[1]), 3)]
        seg.pop("own_audio", None)
    else:
        # 这条声音不在整篇里，别留一个指向别人的位置
        seg.pop("src_span", None)
        seg["own_audio"] = True
        kind = "tts" if kind == "full" else kind
    conf = str(take.get("conf") or "")
    if conf:
        seg["cut_conf"] = conf
    else:
        seg.pop("cut_conf", None)
    seg["audio_src"] = kind
    seg["audio_task"] = str(take.get("task_id") or "")
    seg["audio_sig"] = str(take.get("sig") or seg_sig(seg))
    seg["est_duration"] = seg["duration"]
    seg.pop("needs_revoice", None)
    bump_audio_ver(seg)
    return {"file": seg["file"], "duration": seg["duration"], "from": (seg.get("src_span") or [None, None])[0],
            "to": (seg.get("src_span") or [None, None])[1], "kind": kind}


def seg_seconds(seg: dict) -> float:
    """这一段在时间轴上占多少秒。

    vo 段优先用配音真实时长；还没配音就用预估。
    dialog / silent 段没有音频，用 dur_plan（生成的画面多长就是多长）。
    """
    real = float(seg.get("duration") or 0)
    if real > 0:
        return real
    if seg_kind(seg) != "vo":
        return float(seg.get("dur_plan") or 0)
    return float(seg.get("est_duration") or 0)


def recompute_timeline(doc: dict) -> dict:
    """按每段音频的真实时长，重排 segments 与 shots 的时间轴。

    约定：
    - audio.segments[i].duration 是这段音频的实际秒数
    - shots 里每项用 segment 字段指向它属于第几段（从 0 开始）
    - 同一段内的多个镜头按 weight 比例分配该段时长，默认均分
    - 不配音的段（dialog / silent）用 dur_plan 占位，等画面生成完再回填真实长度
    """
    audio = doc.setdefault("audio", {})
    segs = audio.get("segments") or []

    t = 0.0
    for s in segs:
        d = round(seg_seconds(s), 3)
        s["start"] = round(t, 3)
        s["end"] = round(t + d, 3)
        t += d
    audio["duration_sec"] = round(t, 3)

    shots = doc.get("shots") or []
    groups: dict[int, list[dict]] = {}
    for sh in shots:
        groups.setdefault(int(sh.get("segment") or 0), []).append(sh)

    for idx, seg in enumerate(segs):
        group = groups.get(idx) or []
        if not group:
            continue
        base = float(seg.get("end") or 0) - float(seg.get("start") or 0)
        weights = [max(float(sh.get("weight") or 1), 0.01) for sh in group]
        total_w = sum(weights)
        cur = float(seg.get("start") or 0)
        for sh, w in zip(group, weights):
            d = base * w / total_w
            sh["start"] = round(cur, 3)
            sh["end"] = round(cur + d, 3)
            sh["duration"] = round(d, 3)
            cur += d

    return doc


def auto_match(sid: str) -> dict | None:
    """分镜定下来之后自动跑一次素材匹配。

    只产出「候选清单」存到 match_plans，不写 doc.shots[].asset —— 用户点了
    「应用」才落库。任何异常都吞掉：匹配失败不能连累出分镜/配音结果。
    """
    try:
        import matcher
        sb = store.get_storyboard(sid)
        if not sb:
            return None
        doc = sb["doc"]
        # 没分镜就别配：只看台词猜出来的画面跟镜头要表达的内容对不上，
        # 顺序必须是 配音 → 出分镜 → 配素材
        if not (doc.get("shots") or []):
            return None
        cat = (doc.get("meta") or {}).get("category_id") or ""
        clips = store.clips_for_match(cat)
        old = store.get_match_plan(sid)
        keep = {it["shot_id"]: it for it in (old or {}).get("items") or [] if it.get("keep")}
        plan = matcher.match_doc(doc, clips, category_id=cat, keep=keep)
        plan["sid"] = sid
        plan["auto"] = True
        store.save_match_plan(sid, plan)
        print(f"[match] {sid} 自动匹配完成 {plan['stats']}")
        return plan
    except Exception as e:  # noqa: BLE001
        print(f"[match] {sid} 自动匹配失败：{e}")
        return None


def bump_audio_ver(seg: dict) -> int:
    """给这一段换一个音频版本号（毫秒时间戳，保证单调递增）。

    重配、重切写的都是同一个文件名（seg07.flac），URL 不变的话浏览器、页面里
    常驻的 <audio> 都会继续用之前那份。前端把版本号拼进 query，才一定会重取。
    同一毫秒连点两下也得是两个不同的值，所以和旧值比一下。
    """
    try:
        prev = int(seg.get("audio_ver") or 0)
    except (TypeError, ValueError):
        prev = 0
    ver = max(int(time.time() * 1000), prev + 1)
    seg["audio_ver"] = ver
    return ver


def apply_segment_result(sid: str, idx: int, audio_rel: str, duration: float,
                         kind: str = "tts", task_id: str = "", adopt: bool = True) -> None:
    """把一段配音写回工程。

    kind：这条声音的出身（见「配音候选架」那一节）。
      full   整篇音频切出来的一截 → 位置由 src_span 决定，调用方随后写入
      tts    单独配的 / 单段生成 → 整篇里没有它，标 own_audio
      merged 合并时拼出来的 → 同上
    adopt=False 只放进候选架、不替换当前采用的那条。
    换下来（或弃用）的那条一律进 seg.takes，文件不删——重配弄坏了能切回来。
    """
    # 分镜文档是「读-改-写」：并行的几条配音同时回来时，不加锁会互相覆盖，
    # 表现是配了 5 段只留下 2 段有时长。锁按工程分，不同工程照旧并行。
    with _key_lock("doc:" + sid):
        sb = store.get_storyboard(sid)
        if not sb:
            return
        prev_status = sb.get("status")
        doc = sb["doc"]
        segs = (doc.get("audio") or {}).get("segments") or []
        if idx >= len(segs):
            return
        seg = segs[idx]
        cur = current_take(seg)
        if cur and (cur["file"] != str(audio_rel or "") or not adopt):
            push_take(seg, cur)          # 旧的先上架，再换新的
        if adopt:
            seg["file"] = audio_rel
            seg["duration"] = duration
            seg["audio_src"] = str(kind or "tts")
            seg["audio_task"] = str(task_id or "")
            seg["audio_sig"] = seg_sig(seg)
            bump_audio_ver(seg)
            if kind == "full":
                seg.pop("own_audio", None)
                seg.pop("cut_conf", None)
                # src_span 由 split_full_audio 稍后按切点写入
            else:
                # 单独配的：旧的切点对它没意义，留着只会一直提示「建议复核」
                seg["own_audio"] = True
                seg.pop("cut_conf", None)
                seg.pop("src_span", None)
            if float(duration or 0) > 0:
                seg.pop("needs_revoice", None)
        recompute_timeline(doc)
        # 只算要配音的段：画面对白、空镜本来就不产生音频，不能因为它们卡住「配完」
        voiced = [s for s in segs if seg_kind(s) == "vo"]
        done = bool(voiced) and all((s.get("duration") or 0) > 0 for s in voiced)
        store.save_storyboard(doc, status="voiced" if done else "voicing")
    # 第一次配满所有段时顺手挑素材；后面单段重配不再反复覆盖建议
    if adopt and done and prev_status != "voiced":
        auto_match(sid)


def discard_segment_audio(sid: str, idx: int) -> dict:
    """弃用这一段现在的声音：退回候选架，这一段变回「待配音」。

    文件不删、也不从候选架里消失，点「应用」能原样切回来。
    """
    with _key_lock("doc:" + sid):
        sb = store.get_storyboard(sid)
        if not sb:
            raise ValueError("工程不存在")
        doc = sb["doc"]
        segs = (doc.get("audio") or {}).get("segments") or []
        if not (0 <= idx < len(segs)):
            raise ValueError("没有这一段")
        cur = shelf_current(segs[idx])
        if not cur:
            raise ValueError("这一段本来就没有配音")
        recompute_timeline(doc)
        voiced = [s for s in segs if seg_kind(s) == "vo"]
        done = bool(voiced) and all((s.get("duration") or 0) > 0 for s in voiced)
        store.save_storyboard(doc, status="voiced" if done else "voicing")
    return cur


def use_segment_take(sid: str, idx: int, take_index: int) -> dict:
    """从候选架里挑一条当这一段的声音（当前那条自动上架，随时能换回去）。"""
    with _key_lock("doc:" + sid):
        sb = store.get_storyboard(sid)
        if not sb:
            raise ValueError("工程不存在")
        doc = sb["doc"]
        segs = (doc.get("audio") or {}).get("segments") or []
        if not (0 <= idx < len(segs)):
            raise ValueError("没有这一段")
        seg = segs[idx]
        takes = list(seg.get("takes") or [])
        if not (0 <= take_index < len(takes)):
            raise ValueError("没有这条候选")
        take = takes.pop(take_index)
        seg["takes"] = takes
        cur = current_take(seg)
        if cur and cur["file"] != str(take.get("file") or ""):
            push_take(seg, cur)
        out = adopt_take(seg, take)
        recompute_timeline(doc)
        voiced = [s for s in segs if seg_kind(s) == "vo"]
        done = bool(voiced) and all((s.get("duration") or 0) > 0 for s in voiced)
        store.save_storyboard(doc, status="voiced" if done else "voicing")
    return out


def drop_segment_take(sid: str, idx: int, take_index: int) -> dict:
    """从候选架里删掉一条（文件一起删，不可恢复）。"""
    with _key_lock("doc:" + sid):
        sb = store.get_storyboard(sid)
        if not sb:
            raise ValueError("工程不存在")
        segs = (sb["doc"].get("audio") or {}).get("segments") or []
        if not (0 <= idx < len(segs)):
            raise ValueError("没有这一段")
        seg = segs[idx]
        takes = list(seg.get("takes") or [])
        if not (0 <= take_index < len(takes)):
            raise ValueError("没有这条候选")
        take = takes.pop(take_index)
        seg["takes"] = takes
        _drop_take_file(seg, take)
        store.save_storyboard(sb["doc"])
    return {"dropped": take}


# ---------------------------------------------------------------- 入队
def emotion_key_from_weights(emotion: dict) -> str:
    """取权重最大的那个情绪名，用来挑角色的情绪参考音频。

    n8_happy=0.4 → "happy"；全 0 时返回 "calm"。
    """
    best, best_v = "", 0.0
    for k, v in (emotion or {}).items():
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f > best_v:
            best, best_v = k.replace("n8_", ""), f
    return best or "calm"


def _seg_emotion_audio(char: dict, key: str) -> str:
    """角色的情绪音频：先找对应情绪，再找 default，最后退回音色源本身。

    用同一个人自己的音色当情感参考，比拿一段陌生人的测试音稳得多。
    """
    audios = (char or {}).get("emotion_audios") or {}
    return (audios.get(key) or audios.get("default") or (char or {}).get("voice_ref") or "")


SILENCE_PATH = ROOT / "assets" / "silence_3s.wav"


def silence_audio() -> Path:
    """3 秒静音，给「不用情感参考音频」当占位。

    平台把这个参数设成必填，省略会直接报「缺少必填参数」；但 IndexTTS2 的情感
    本来就可以只靠 8 个情绪权重控制。传一段静音既满足必填，又不会把情感带偏。
    """
    p = SILENCE_PATH
    if p.exists() and p.stat().st_size > 1000:
        return p
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        media.run([media.ffmpeg(), "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                   "-t", "3", "-c:a", "pcm_s16le", str(p)])
    except Exception:  # noqa: BLE001 生成失败就让上层报"文件不存在"
        pass
    return p


def plan_storyboard_voice(sid: str, opts: dict) -> tuple[dict, list[dict]]:
    """算出「每段要提交什么」，但不入库、不提交。

    返回 (doc, plan)：plan 每项 {segment, label, payload}。
    预览参数和真入队走同一套逻辑，看到的就是会提交的。

    opts 结构（app.py 已经和 config 合并过）：
      workflow_id / revision_id / text_param
      voice_param / emotion_param      文件类参数名（从工作流清单识别）
      files         {参数名: 路径}     全局默认音频
      manual_files  {参数名: 路径}     面板上手动换过的音频，优先级最高
      emotion       {n8_calm: 0.4, ...} 情绪权重
      params        {其他参数: 值}     数字/下拉等非文件参数
      character_id  角色库里的角色
      emotion_name  指定情绪（不传则按权重最大值）
      segments      [0,2]  只重跑这几段；不传表示全部待配段
      force         允许重跑已有音频的段

    音频优先级：manual_files > 角色 > files（config 默认）。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise ValueError(f"分镜 {sid} 不存在")
    doc = sb["doc"]
    segs = (doc.get("audio") or {}).get("segments") or []
    if not segs:
        raise ValueError("分镜里没有 audio.segments，无法配音")

    char = store.get_character(opts["character_id"]) if opts.get("character_id") else None
    voice_param = opts.get("voice_param") or ""
    emotion_param = opts.get("emotion_param") or ""
    base_files = dict(opts.get("files") or {})
    manual_files = {k: v for k, v in (opts.get("manual_files") or {}).items() if v}

    voice_ref = (manual_files.get(voice_param) if voice_param else "") or \
                ((char or {}).get("voice_ref") or "") or \
                (base_files.get(voice_param) if voice_param else "")
    if not voice_ref and not base_files and voice_param:
        raise ValueError("没有任何可用的音色音频：去角色库给角色传一段，或手动上传")
    if not base_files and not voice_ref:
        raise ValueError("没有配置文件类参数，去设置页检查配音工作流")

    only = {int(i) for i in (opts.get("segments") or []) if str(i).isdigit()}
    force = bool(opts.get("force"))
    default_emotion = dict(opts.get("emotion") or {})
    extra_params = dict(opts.get("params") or {})

    existing = {(t.get("segment_index") or 0): t
                for t in store.list_tasks(storyboard_id=sid)
                if t["kind"] == "tts_segment"}
    plan: list[dict] = []
    # 每次提交用一组独立的文件名：同一条素材配两遍，两条都要留在候选架上
    stamp = int(time.time() * 1000) % 10 ** 8

    for i, seg in enumerate(segs):
        if only and i not in only:
            continue
        # 画面对白、空镜不走 TTS：那一段的声音来自生成出来的视频
        if seg_kind(seg) != "vo":
            continue
        if (seg.get("duration") or 0) > 0 and not force:
            continue
        prev = existing.get(i)
        if prev and prev["status"] in ("pending", "running", "submitted") and not force:
            continue

        # 段级设置（seg.tts）> 总参数。前端「单段参数」面板写的就是这个
        seg_tts = seg.get("tts") if isinstance(seg.get("tts"), dict) else {}

        # 送来念的文本：临时替换优先（多音字），原文一个字都不动
        text = seg_say_text(seg)
        text_tmp = str((seg_tts or {}).get("text") or "").strip()
        if not text:
            continue

        seg_files_extra = {k: v for k, v in (seg_tts.get("files") or {}).items() if v}

        # 本段用的音频：段级设置 > 角色 > 全局
        seg_files = dict(base_files)
        seg_voice = ((seg_files_extra.pop(voice_param, "") if voice_param else "")
                     or seg.get("voice_ref") or voice_ref)
        if voice_param and seg_voice:
            seg_files[voice_param] = seg_voice
        emo_key = ""
        if emotion_param:
            if opts.get("emotion_off"):
                # 用户不想用情感参考：传静音占位（平台必填），情感只由权重控制
                seg_files[emotion_param] = str(silence_audio())
            else:
                emo_key = str(seg_tts.get("emotion_name") or seg.get("emotion")
                              or opts.get("emotion_name")
                              or emotion_key_from_weights(default_emotion))
                emo_audio = ((seg_files_extra.pop(emotion_param, "") if emotion_param else "")
                             or seg.get("emotion_audio")
                             or _seg_emotion_audio(char, emo_key)
                             or manual_files.get(emotion_param) or "")
                if emo_audio:
                    seg_files[emotion_param] = emo_audio
                # 情绪参考是必填项：没给就退回音色源本身，同一人声做中性参考也成立
                if not seg_files.get(emotion_param) and seg_voice:
                    seg_files[emotion_param] = seg_voice
        for k, v in seg_files_extra.items():
            seg_files[k] = v
        for k, v in manual_files.items():
            seg_files[k] = v                      # 手动换的优先级最高
        if emotion_param and opts.get("emotion_off"):
            seg_files[emotion_param] = str(silence_audio())   # 静音占位始终优先

        emotion = dict(default_emotion)
        if isinstance(seg_tts.get("emotion"), dict):
            emotion.update(seg_tts["emotion"])
        if isinstance(seg.get("emotion_weights"), dict):
            emotion.update(seg["emotion_weights"])

        params = dict(extra_params)
        params.update({k: v for k, v in (seg_tts.get("params") or {}).items()
                       if v not in (None, "")})

        payload = {
            "workflow_id": opts["workflow_id"],
            "revision_id": opts.get("revision_id", ""),
            "text": text,
            # 临时替换文本只影响这一次生成，留一份原文方便事后对照
            "text_override": text_tmp,
            "text_original": str(seg.get("text") or "").strip() if text_tmp else "",
            "text_param": opts.get("text_param"),
            "files": seg_files,
            "emotion": emotion,
            "params": params,
            "character_id": (char or {}).get("id", ""),
            "character_name": (char or {}).get("name", ""),
            "emotion_name": emo_key,
            "out_name": f"seg{i + 1:02d}_t{stamp}{len(plan)}.mp3",
            # 任务认「段的稳定编号」而不是段号：合并/拆分后段号会整体挪位，
            # 按段号找会挂到别人身上。uid 保留在 uids 数组里，合并也认得出。
            "seg_uid": str(seg.get("uid") or ""),
            "seg_sig": text_sig(seg.get("text") or ""),
        }
        plan.append({
            "segment": i,
            "label": f"第 {i + 1} 段 · {text[:14]}" + ("（临时文本）" if text_tmp else ""),
            "payload": payload,
            "out_name": payload["out_name"],
        })

    return doc, plan


def enqueue_storyboard_voice(sid: str, opts: dict) -> list[str]:
    """按 plan_storyboard_voice 的结果真正建任务，force 时清掉旧音频。"""
    doc, plan = plan_storyboard_voice(sid, opts)
    force = bool(opts.get("force"))
    # 回写时长前先留一版原稿：时长一改，稿子就和「文案原样」不一样了
    if plan:
        store.save_version(sid, "配音前", doc)
    segs = (doc.get("audio") or {}).get("segments") or []
    created: list[str] = []
    for item in plan:
        i = item["segment"]
        tid = store.create_task("tts_segment", storyboard_id=sid, segment_index=i,
                                label=item["label"], payload=item["payload"])
        created.append(tid)
        if force and i < len(segs):
            # 旧声音不删，先上候选架：新的一条要是配砸了，点「应用」就能切回来
            shelf_current(segs[i])
    if created:
        if force:
            recompute_timeline(doc)
        store.save_storyboard(doc, status="voicing")
    return created


# ---------------------------------------------------------------- 整篇一次
def join_texts(texts: list[str]) -> str:
    """把各段拼成一段连续文本。段尾已经有停顿标点就不再插，否则补逗号。"""
    out = ""
    for t in texts:
        t = t.strip()
        if not t:
            continue
        if out and out[-1] not in "。！？，、；：…,.!?;:":
            out += "，"
        out += t
    return out


def build_full_task(sid: str, opts: dict) -> tuple[dict, dict | None]:
    """把整条文案合成一次提交，返回 (doc, item)。item 结构和逐段的一样，方便前端预览。"""
    doc, plan = plan_storyboard_voice(sid, opts)
    if not plan:
        return doc, None
    segs = (doc.get("audio") or {}).get("segments") or []
    idxs = [p["segment"] for p in plan]
    # 整篇也要用「实际要念的文本」：带临时替换的段跟着换，
    # 否则切点估算按原文算、音频按改过的字念，切出来会整体错位
    texts = [seg_say_text(segs[i]) for i in idxs]
    joined = join_texts(texts)

    payload = dict(plan[0]["payload"])
    payload.update({
        "text": joined,
        "mode": "full",
        "segments_idx": idxs,
        "segments_texts": texts,
        "out_name": "full.mp3",
    })
    return doc, {
        "segment": idxs,
        "label": f"整篇 {len(idxs)} 段 · {len(joined)} 字",
        "payload": payload,
        "out_name": "full.mp3",
    }


def enqueue_storyboard_full(sid: str, opts: dict) -> list[str]:
    doc, item = build_full_task(sid, opts)
    if not item:
        return []
    store.save_version(sid, "配音前", doc)
    segs = (doc.get("audio") or {}).get("segments") or []
    if opts.get("force"):
        for i in item["segment"]:
            if i < len(segs):
                segs[i]["duration"] = 0
                segs[i]["file"] = ""
        recompute_timeline(doc)
    tid = store.create_task("tts_full", storyboard_id=sid, segment_index=None,
                            label=item["label"], payload=item["payload"])
    store.save_storyboard(doc, status="voicing")
    return [tid]


# ---------------------------------------------------------------- 整篇切分
def split_full_audio(sid: str, src: Path, p: dict,
                     cuts: list[float] | None = None, task_id: str = "") -> list[dict]:
    """整篇音频 → 切回各段，逐段回写时长。不重新生成，可反复调用。

    cuts 给了就按人定的切点切（前端微调过），没给就按字权重估 + 静音吸附。
    切完把切点和每段的可信度写进 doc.audio，前端据此标出「建议复核」的段。
    """
    idxs = [int(i) for i in (p.get("segments_idx") or [])]
    texts = p.get("segments_texts") or []
    total = media.probed_duration(src) or chenyu.audio_duration(src)
    if total <= 0:
        raise chenyu.ChenyuError("整篇音频读不出时长", str(src))

    if cuts:
        clean = []
        prev = 0.0
        for c in cuts[:len(idxs) - 1]:
            v = max(prev + 0.2, min(float(c), total - 0.2))
            clean.append(v)
            prev = v
        if len(clean) != len(idxs) - 1:
            raise chenyu.ChenyuError("切点数量和段落数对不上",
                                     f"{len(clean)} 个切点 vs {len(idxs)} 段")
        bounds = [(a, b) for a, b in zip([0.0, *clean], [*clean, total])]
        confs = ["manual"] * len(clean)
    else:
        gaps = media.silence_gaps(src)
        bounds, clean, confs = media.plan_cuts_detail(total, texts, gaps)
        if len(bounds) != len(idxs):
            raise chenyu.ChenyuError("切分数量和段落数对不上",
                                     f"{len(bounds)} 段 vs {len(idxs)} 段")

    out: list[dict] = []
    # 文件名带时间戳：整篇重跑一次就是一批新文件，上一批留作候选，
    # 不会像以前那样被同名覆盖、连「想回到上一版切点」都没法回。
    stamp = int(time.time() * 1000) % 10 ** 8
    for n, ((a, b), idx) in enumerate(zip(bounds, idxs)):
        dest = AUDIO_DIR / str(sid) / f"seg{idx + 1:02d}_f{stamp}{n}.flac"
        media.cut(src, a, b, dest)
        d = media.probed_duration(dest) or round(b - a, 3)
        apply_segment_result(sid, idx, rel(dest), d, kind="full", task_id=task_id)
        out.append({"segment": idx, "audio": rel(dest), "duration": round(d, 3),
                    "from": round(a, 3), "to": round(b, 3)})

    # 切点本身也存进工程：重切、微调、导出都要用
    # 这段也是读-改-写（cut_conf / src_span），跟别的线回填时长共用一把工程锁
    with _key_lock("doc:" + sid):
        sb = store.get_storyboard(sid)
        if sb:
            doc = sb["doc"]
            audio = doc.setdefault("audio", {})
            audio["cuts"] = [round(c, 3) for c in (clean or [])]
            audio["cut_conf"] = confs
            audio["src_audio"] = rel(src)
            audio["src_duration"] = round(total, 3)
            audio["src_idxs"] = idxs          # 这条音频是按哪几段拼的，重切要用
            audio["src_texts"] = texts
            segs = audio.get("segments") or []
            for i, idx in enumerate(idxs):
                if idx < len(segs):
                    segs[idx]["cut_conf"] = confs[i] if i < len(confs) else ""
                    segs[idx].pop("own_audio", None)   # 这一段现在归这一版整篇管了
                    # 每段自己记 [入, 出]：段合并/拆分后按段走，不再靠段号对齐一张全片切点表
                    if i < len(bounds):
                        segs[idx]["src_span"] = [round(bounds[i][0], 3), round(bounds[i][1], 3)]
            # 这一版整篇音频里没有的段（只配了一部分）：它们的声音还是它自己的，
            # 但已经不在这一版整篇里，旧切点指向的是上一版的位置，必须清掉并标成
            # 「单独配的」，否则重切会拿新整篇里别人的声音去盖它。
            inside = set(idxs)
            for j, s in enumerate(segs):
                if j in inside or seg_kind(s) != "vo":
                    continue
                if float(s.get("duration") or 0) > 0:
                    s["own_audio"] = True
                else:
                    s.pop("own_audio", None)
                s.pop("src_span", None)
                s.pop("cut_conf", None)
            recompute_timeline(doc)
            store.save_storyboard(doc)
    return out


# ---------------------------------------------------------------- worker
class Worker:
    """N 条消费线共用一张任务表。

    每条线先抢一个「平台运行名额」（= 账户并发上限），抢到了才去拿任务；
    名额满了就在原地等，任务还留在本地 pending。这样本地排队和平台并发
    是同一个数，不会出现「本地排 3 条、平台只跑 1 条」的错位。
    """

    def __init__(self, interval: float = 1.0, concurrency: int | None = None):
        self.interval = interval
        self.concurrency = max(1, int(concurrency or _concurrency()))
        self._stop = threading.Event()
        self._slots = threading.Semaphore(self.concurrency)
        self._lanes: list[threading.Thread] = []
        self._busy = 0
        self._busy_lock = threading.Lock()

    # ---------- 生命周期 ----------
    def start(self) -> None:
        # 先把重启前还挂在平台上的任务接回来（并按条数预留名额），再开消费线
        self._resume_open()
        for i in range(self.concurrency):
            t = threading.Thread(target=self._lane, args=(i,), daemon=True,
                                 name=f"chenyu-worker-{i}")
            t.start()
            self._lanes.append(t)
        _log("worker", f"启动 {self.concurrency} 条并行消费线")

    def is_alive(self) -> bool:
        return any(t.is_alive() for t in self._lanes)

    def stop(self) -> None:
        self._stop.set()

    def stats(self) -> dict:
        with self._busy_lock:
            busy = self._busy
        return {"concurrency": self.concurrency, "busy": busy,
                "free": max(0, self.concurrency - busy)}

    # ---------- 一条消费线 ----------
    def _lane(self, i: int) -> None:
        while not self._stop.is_set():
            # 名额是「平台同时在跑几条」，占着它跑完上传→出片→入库；
            # 名额满了就等，不会把任务标成 running 却干等着。
            if not self._slots.acquire(timeout=1.0):
                continue
            task = None
            try:
                with _take_lock:
                    task = store.take_next_pending()
                if task:
                    with self._busy_lock:
                        self._busy += 1
                    try:
                        self._run_task(task)
                    finally:
                        with self._busy_lock:
                            self._busy -= 1
            finally:
                self._slots.release()   # 只在这里放，别在分支里再放一次
            if not task:
                self._stop.wait(self.interval)

    def _run_task(self, task: dict) -> None:
        try:
            if task["kind"] in ("tts_segment", "tts_full"):
                self._run_tts(task)
            elif task["kind"] == "workflow_run":
                self._run_generic(task)
            elif task["kind"] == "shot_ai":
                self._run_shot_ai(task)
            else:
                raise chenyu.ChenyuError("未知任务类型", task["kind"])
        except chenyu.Cancelled:
            cur = store.get_task(task["id"]) or {}
            store.update_task(task["id"], status="cancelled", progress=0,
                              error=cur.get("error") or "已取消")
        except Exception as e:  # noqa: BLE001 任何异常都要落到任务上
            msg = f"{e.msg}：{e.detail}" if isinstance(e, chenyu.ChenyuError) and e.detail else str(e)
            if self._defer_if_busy(task, msg):
                return
            store.update_task(task["id"], status="failed", error=msg[:800])
            _log("task", f"{task['id']} {task['kind']} 失败：{msg[:400]}")

    def _defer_if_busy(self, task: dict, msg: str) -> bool:
        """平台说「并发满了 / 请求太频繁」→ 退回 pending 等一会儿，别当失败。

        只在还没拿到 run_order_id 时退：提交成功之后的重试会重复扣费。
        """
        low = (msg or "").lower()
        if not any(h.lower() in low for h in _BUSY_HINTS):
            return False
        cur = store.get_task(task["id"]) or {}
        if cur.get("run_order_id"):
            return False
        p = dict(cur.get("payload") or task.get("payload") or {})
        n = int(p.get("_defer") or 0) + 1
        if n > DEFER_MAX:
            return False
        p["_defer"] = n
        store.update_task(task["id"], status="pending", phase="waiting",
                          payload=p, error="")
        _log("task", f"{task['id']} 平台并发满，第 {n} 次退回排队：{msg[:160]}")
        self._stop.wait(DEFER_WAIT)
        return True

    # ---------- 等 + 收尾（提交之后的部分，重启接管也走同一套）----------
    def _wait(self, task: dict, run_id: str, timeout: float = 3600) -> dict:
        """等一条已经提交过的运行，顺便把进度回写到任务上。

        提交之后的所有步骤都从这里接：正常提交、服务重启后接管，走的是同一段，
        免得「接管」那条路和正常路各写一份，改一个漏一个。
        """
        client = get_client()
        tid = task["id"]
        last = [0.0]

        def on_tick(info: dict) -> None:
            ts = time.time()
            if ts - last[0] < 5:
                return
            last[0] = ts
            pg = client.progress_of(run_id)
            store.update_task(
                tid,
                phase=pg.get("phase") or (info.get("run_status") or ""),
                progress=max(2, min(95, int(pg.get("percent") or 0))),
                result={"run_status": (info.get("run_status") or "").lower(),
                        "queue_pos": pg.get("queue_pos"),
                        "eta_sec": pg.get("eta_sec"),
                        "nodes_done": pg.get("nodes_done"),
                        "nodes_total": pg.get("nodes_total")},
            )

        def should_stop() -> bool:
            cur = store.get_task(tid)
            return bool(cur and cur["status"] == "cancelled")

        info = client.wait_run(run_id, interval=3.0, timeout=timeout,
                               on_tick=on_tick, should_stop=should_stop)
        status = (info.get("run_status") or "").lower()
        if status != "succeeded":
            raise chenyu.ChenyuError(f"运行{status}", _run_error(info))
        return info

    # ---------- TTS 分段 ----------
    def _run_tts(self, task: dict) -> None:
        p = task.get("payload") or {}
        client = get_client()
        tid = task["id"]

        inputs: dict = {}
        if not p.get("text_param"):
            raise chenyu.ChenyuError("配置缺 text_param", "先去工作流页面确认参数名")
        inputs[p["text_param"]] = p["text"]

        voice_ref = (p.get("voice_ref") or "").strip()
        files = dict(p.get("files") or {})
        if voice_ref and p.get("voice_param"):
            files.setdefault(p["voice_param"], voice_ref)

        uploads: dict[str, tuple[Path, str]] = {}
        for param, ref in files.items():
            ref = (ref or "").strip()
            if not ref:
                continue
            vpath = (ROOT / ref) if not Path(ref).is_absolute() else Path(ref)
            if not vpath.exists():
                raise chenyu.ChenyuError("参考音频不存在", f"{param} → {vpath}")
            uploads[param] = (vpath, "audio")
            inputs[param] = asset_uri(client, vpath, "audio")

        for k, v in (p.get("emotion") or {}).items():
            if v in (None, ""):
                continue
            inputs[k] = float(v)

        man = required_params(client, p["workflow_id"])
        for k, v in (p.get("params") or {}).items():
            if v in (None, ""):
                continue                       # 留空的参数一律不传，让工作流用默认值
            if k == p.get("text_param") or k in files:
                continue                       # 文本和音频由上面专门处理，别被覆盖
            spec = man.get(k) or {}
            vt = (spec.get("value_type") or "").lower()
            try:
                if vt in ("int", "integer"):
                    inputs[k] = int(float(v))
                elif vt in ("float", "number", "double"):
                    inputs[k] = float(v)
                elif vt in ("bool", "boolean"):
                    inputs[k] = bool(v)
                else:
                    inputs[k] = v
            except (TypeError, ValueError):
                raise chenyu.ChenyuError("参数类型不对", f"{k} 需要 {vt}，收到 {v!r}")

        fill_required(man, inputs)

        store.update_task(tid, status="submitted")
        sub = submit_with_retry(client, p["workflow_id"], p.get("revision_id", ""),
                                inputs, uploads,
                                idempotency_key=f"{tid}-{int(time.time())}", tag=tid)
        run_id = sub.get("run_order_id")
        if not run_id:
            raise chenyu.ChenyuError("提交成功但没拿到 run_order_id", str(sub)[:300])
        store.update_task(tid, run_order_id=run_id, status="running")

        info = self._wait(task, run_id, timeout=1800)
        self._finish_tts(task, info)

    def _finish_tts(self, task: dict, info: dict) -> None:
        """音频已经生成好了：下载 → 按时长回填分镜（整篇还要切回各段）。"""
        p = task.get("payload") or {}
        tid = task["id"]
        client = get_client()

        outputs = info.get("outputs") or {}
        url = _first_url(outputs)
        if not url:
            raise chenyu.ChenyuError("运行成功但没有输出地址", str(outputs)[:300])

        sid = task.get("storyboard_id") or "unknown"
        full_mode = p.get("mode") == "full"
        if full_mode:
            out_path = AUDIO_DIR / str(sid) / (p.get("out_name") or "full.mp3")
        else:
            idx = int(task.get("segment_index") or 0)
            out_path = AUDIO_DIR / str(sid) / (p.get("out_name") or f"seg{idx + 1:02d}.mp3")
        client.download(url, out_path)
        out_path = chenyu.fix_audio_ext(out_path)   # 实际常是 flac，扩展名要纠正

        if full_mode:
            parts = self._split_full(sid, out_path, p, tid)
            store.update_task(
                tid, status="succeeded", cost=str(info.get("final_amount") or ""),
                progress=100, phase="succeeded",
                result={"audio": rel(out_path), "parts": parts, "source_url": url},
            )
            return

        dur = chenyu.audio_duration(out_path)
        # 重配写的是同名文件，出了问题只能靠这条日志判断到底换没换：
        # 大小/时长/写入时间三者都变，说明磁盘上确实已经是新的一条。
        try:
            st = out_path.stat()
            _log("tts", f"{sid} 第 {idx + 1} 段配音落盘 {out_path.name} "
                        f"{st.st_size} 字节 {dur:.2f} 秒 写于 {time.strftime('%H:%M:%S', time.localtime(st.st_mtime))}")
        except OSError:
            pass
        store.update_task(
            tid, status="succeeded", cost=str(info.get("final_amount") or ""),
            progress=100, phase="succeeded",
            result={"audio": rel(out_path), "duration": dur, "source_url": url},
        )
        apply_segment_result(sid, idx, rel(out_path), dur, kind="tts", task_id=tid)

    # ---------- 整篇切分 ----------
    def _split_full(self, sid: str, src: Path, p: dict, tid: str = "") -> list[dict]:
        return split_full_audio(sid, src, p, task_id=tid)

    # ---------- 通用工作流 ----------
    def _run_generic(self, task: dict) -> None:
        p = task.get("payload") or {}
        client = get_client()
        tid = task["id"]
        inputs = dict(p.get("inputs") or {})

        uploads: dict[str, tuple[Path, str]] = {}
        for name, spec in (p.get("uploads") or {}).items():
            fp = Path(spec["path"])
            if not fp.exists():
                raise chenyu.ChenyuError("待上传文件不存在", str(fp))
            mt = spec.get("media_type", "file")
            uploads[name] = (fp, mt)
            inputs[name] = asset_uri(client, fp, mt)

        store.update_task(tid, status="submitted")
        sub = submit_with_retry(client, p["workflow_id"], p.get("revision_id", ""),
                                inputs, uploads,
                                idempotency_key=f"{tid}-{int(time.time())}",
                                accept_risk=bool(p.get("accept_external_cost_risk")),
                                tag=tid)
        run_id = sub.get("run_order_id")
        store.update_task(tid, run_order_id=run_id, status="running")

        info = self._wait(task, run_id, timeout=3600)
        self._finish_generic(task, info)

    def _finish_generic(self, task: dict, info: dict) -> None:
        store.update_task(task["id"], status="succeeded", progress=100, phase="succeeded",
                          cost=str(info.get("final_amount") or ""),
                          result={"outputs": info.get("outputs") or {},
                                  "inputs": info.get("inputs") or {}})


    # ---------- 镜头 AI 生成 ----------
    def _run_shot_ai(self, task: dict) -> None:
        """跑一次镜头生成：上传参考音/图 → 提交 → 等 → 下载 → 进素材库 → 回填镜头。

        跟通用任务的区别只在最后一公里：通用任务把 outputs 记进任务就算了，
        这里必须落成一条素材并挂回分镜，否则用户拿到的只是任务列表里一个链接。
        """
        p = task.get("payload") or {}
        client = get_client()
        tid = task["id"]
        sid = p.get("sid") or ""
        shot_id = p.get("shot_id") or ""

        inputs = dict(p.get("inputs") or {})
        uploads: dict[str, tuple[Path, str]] = {}
        for name, spec in (p.get("uploads") or {}).items():
            fp = ROOT / spec["path"]
            if not fp.exists():
                raise chenyu.ChenyuError("待上传文件不存在", str(fp))
            mt = spec.get("media_type") or "file"
            if mt == "audio":
                fp = _h3_audio(fp)
            uploads[name] = (fp, mt)
            inputs[name] = asset_uri(client, fp, mt)

        store.update_task(tid, status="submitted", phase="submitted", progress=2)
        sub = submit_with_retry(client, p["workflow_id"], p.get("revision_id", ""),
                                inputs, uploads,
                                idempotency_key=f"{tid}-{int(time.time())}",
                                accept_risk=bool(p.get("accept_external_cost_risk")),
                                tag=tid)
        run_id = sub.get("run_order_id")
        if not run_id:
            raise chenyu.ChenyuError("提交后没拿到 run_order_id", str(sub)[:200])
        store.update_task(tid, run_order_id=run_id, status="running", phase="queued")
        _log("ai-run", f"{tid} 已提交 run={run_id} wf={p.get('workflow_title')} "
                       f"上游参数={sorted((p.get('inputs') or {}).keys())}")

        info = self._wait(task, run_id, timeout=3600)
        self._finish_shot_ai(task, info)

    def _finish_shot_ai(self, task: dict, info: dict) -> None:
        """片子出来了：下载 → 进素材库（草稿） → 记回任务。"""
        p = task.get("payload") or {}
        client = get_client()
        tid = task["id"]
        sid = p.get("sid") or ""
        shot_id = p.get("shot_id") or ""

        url = _first_url(info.get("outputs") or {})
        if not url:
            raise chenyu.ChenyuError("跑完了但没有视频地址", str(info.get("outputs"))[:300])

        store.update_task(tid, phase="downloading", progress=96)
        raw = ROOT / "data" / "ai" / f"{tid}.mp4"
        raw.parent.mkdir(parents=True, exist_ok=True)
        client.download(url, raw)

        store.update_task(tid, phase="saving", progress=98)
        got = _ingest_ai_video(sid, shot_id, raw, (p.get("workflow_title") or "")[:24],
                               task_id=tid)
        store.update_task(tid, status="succeeded", progress=100, phase="succeeded",
                          cost=str(info.get("final_amount") or ""),
                          result={"clip_id": got["clip_id"], "shot_id": shot_id,
                                  "duration": got["duration"], "url": got["url"],
                                  "name": got.get("name") or "",
                                  "source_url": url, "inputs": info.get("inputs") or {}})

    # ---------- 重启后接管 ----------
    def _resume_open(self) -> None:
        """把服务重启前已经提交到平台的任务接回来。

        worker 只认 pending，服务一重启，之前 running 的任务就永远停在
        「生成中」——平台那边跑完了也没人下载、没回填分镜，钱等于白花。
        这里按 run_order_id 重新挂上去等，**绝不重新提交**（那会再扣一次钱）。

        三种任务都要接：配音（整篇/单段）、通用工作流、镜头出片。
        """
        try:
            items = store.list_tasks(limit=300)
        except Exception:  # noqa: BLE001 表还没建好之类的，别挡着正常消费
            return
        jobs = []
        for t in items:
            if t.get("status") not in ("running", "submitted"):
                continue
            if t.get("kind") not in ("tts_segment", "tts_full", "shot_ai", "workflow_run"):
                continue
            if not t.get("run_order_id"):
                store.update_task(t["id"], status="failed",
                                  error="服务重启前没提交成功，请重新提交")
                continue
            jobs.append(t)
        if not jobs:
            return
        # 先给这些「平台上还在跑」的任务把名额占住，再开新消费线。
        # 否则刚起来 5 条线就把额度占满，老任务跑完了也没人去下载入库
        # （平台侧那几条本来就在占额度，总数不能超）。收尾线程负责归还。
        reserved = min(len(jobs), self.concurrency)
        for _ in range(reserved):
            self._slots.acquire()
        # 串行收尾：入库要写素材库和工程，几个任务同时写容易撞名字，不值得省这点时间
        threading.Thread(target=self._adopt_all, args=(jobs, reserved), daemon=True,
                         name="adopt-open").start()

    def _adopt_all(self, jobs: list[dict], reserved: int = 0) -> None:
        """先把已经跑完的收进屋，再去等还在跑的。"""
        try:
            client = get_client()
            live: list[dict] = []
            for t in jobs:
                try:
                    info = client.get_run(t["run_order_id"])
                except Exception:  # noqa: BLE001 查不动就当它还在跑
                    live.append(t)
                    continue
                st = (info.get("run_status") or "").lower()
                _log("ai-run", f"{t['id']} 重启后接管 run={t['run_order_id']} 状态={st}")
                if st in ("succeeded", "failed", "cancelled"):
                    self._adopt_one(t)
                else:
                    live.append(t)
            for t in live:
                self._adopt_one(t)
        finally:
            for _ in range(reserved):
                self._slots.release()

    def _adopt_one(self, task: dict) -> None:
        """接管也算占一个名额，页面上的「在跑 N/5」才是真的。"""
        with self._busy_lock:
            self._busy += 1
        try:
            self._adopt_task(task)
        finally:
            with self._busy_lock:
                self._busy -= 1

    def _adopt_task(self, task: dict) -> None:
        """接着等一个已经提交过的运行：跑完照常下载、入库、回填分镜。"""
        tid = task["id"]
        kind = task.get("kind")
        rid = task.get("run_order_id") or ""
        try:
            info = self._wait(task, rid, timeout=3600)
            if kind in ("tts_segment", "tts_full"):
                self._finish_tts(task, info)
            elif kind == "workflow_run":
                self._finish_generic(task, info)
            else:
                self._finish_shot_ai(task, info)
            _log("ai-run", f"{tid} 重启后接管完成 kind={kind}")
        except chenyu.Cancelled:
            store.update_task(tid, status="cancelled", error="已取消（重启后接管时）")
        except Exception as e:  # noqa: BLE001
            msg = f"{e.msg}：{e.detail}" if isinstance(e, chenyu.ChenyuError) and e.detail else str(e)
            store.update_task(tid, status="failed", error=("重启后接管失败：" + msg)[:800])
            _log("ai-run", f"{tid} 重启后接管失败：{msg[:300]}")


def _h3_audio(path: Path) -> Path:
    """H3 只吃 WAV/MP3，TTS 回来的常是 flac。转一道再传，别指望扩展名。"""
    fmt = chenyu.detect_audio_format(path)
    if fmt in ("mp3", "wav"):
        return path
    out = ROOT / "data" / "tmp" / f"{path.stem}_h3.mp3"
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        media.run([media.ffmpeg(), "-y", "-i", str(path), "-vn",
                   "-ar", "44100", "-ac", "2", "-b:a", "192k", str(out)])
    except Exception:
        return path
    return out if out.exists() and out.stat().st_size > 0 else path


def _ingest_ai_video(sid: str, shot_id: str, raw: Path, label: str,
                     task_id: str = "") -> dict:
    """把生成好的 mp4 落到库里，返回给任务记录。

    这里**不做成素材**：AI 出片是抽卡，一次可能跑好几条、能用的没几条。所以
    clip 带 `origin='ai'` 入库后是「草稿」——素材库列表一律不列它，只挂在任务
    记录里能预览。等人在段下面点「应用」，或者点「存进素材库」，才把 origin
    清空、正式变成素材。

    也**不自动挂到段上**：由人点「应用」才进工程（可以应用多条）。导出 AI 视频
    读的是这段的应用列表，不是任务跑成功就算数。
    """
    sb = store.get_storyboard(sid) or {}
    cats = store.list_categories()
    cid = (sb.get("category_id") or "").strip()
    if cid not in {c["id"] for c in cats}:
        cid = cats[0]["id"] if cats else ""
    folder = next((c["name"] for c in cats if c["id"] == cid), "未分类")
    folder = "".join("_" if ch in '\\/:*?"<>|\r\n\t' else ch for ch in folder).strip() or "未分类"

    # 进 ai库，不进素材库：抽卡产物和实拍素材分开管，找东西才不混。
    # 小类按镜号分：GX01… 是自定义任务，其余（SG01…）是口播段出的片子。
    sub = "custom" if re.match(r"^GX\d+", (shot_id or "").strip()) else "seg"
    dest_dir = store.ai_library_dir() / folder / store.AI_SUBS[sub]
    dest_dir.mkdir(parents=True, exist_ok=True)
    # 并行抽卡时，同一个镜头的两条片子几乎同时回来：名字只到分钟会撞，
    # 两条 DB 记录指向同一个文件（后到的把先到的覆盖掉）。加秒 + 一把锁兜住。
    name = f"{shot_id}_{label or 'AI'}_{time.strftime('%m%d%H%M%S')}"
    name = "".join("_" if ch in '\\/:*?"<>|\r\n\t' else ch for ch in name)[:60]
    with _ingest_lock:
        dest = dest_dir / f"{name}.mp4"
        n = 2
        while dest.exists():
            dest = dest_dir / f"{name}_{n}.mp4"
            n += 1
        raw.replace(dest)

    info = media.probe_video(dest)
    dur = float(info.get("duration") or 0)
    rel = dest.relative_to(store.ai_library_dir()).as_posix()
    src = store.add_source(category_id=cid, name=name, rel_path=rel,
                           duration=dur, width=info.get("width") or 0,
                           height=info.get("height") or 0, fps=info.get("fps") or 0,
                           vcodec=info.get("vcodec") or "", acodec=info.get("acodec") or "",
                           size=info.get("size") or 0, lib="ai", sub=sub)
    # 备注直接写这一镜的口播原文：ai库 里一堆 SG01/SG02 长一个样，
    # 有原文才认得出这条是哪句台词出的片。取不到再退回工作流名。
    vo = store.shot_vo_text(sid, shot_id=shot_id) or (label or "")
    clip_id = store.add_clip(source_id=src["id"], category_id=cid, name=name,
                             t_in=0.0, t_out=round(dur, 3),
                             summary="AI 生成", note=vo,
                             status="extracting", origin="ai")
    # 小类型是个标签：进库就挂上，ai库 页面按标签筛，人之后也能改
    try:
        tid = store.ai_kind_tag_ids().get(sub)
        if tid:
            store.set_clip_tags(clip_id, [tid])
    except Exception:
        pass

    # 抽帧交给 app 里那套（封面/帧/尾帧/胶片条一次生成），失败不影响入库
    try:
        import app
        app._extract_clip(clip_id)
        app._enqueue_cut(clip_id)       # 整片入库：file 直接指向这条 mp4，面板能立刻拖
    except Exception:
        pass

    return {"clip_id": clip_id, "duration": round(dur, 2), "name": name,
            "url": "/ai-files/" + rel}


def _first_url(outputs: dict) -> str | None:
    for v in outputs.values():
        if isinstance(v, str) and v.startswith(("http://", "https://")):
            return v
        if isinstance(v, list) and v and isinstance(v[0], str):
            return v[0]
    return None


_worker: Worker | None = None


def start_worker() -> Worker:
    global _worker
    if _worker is None or not _worker.is_alive():
        _worker = Worker()
        _worker.start()
    return _worker


def stats() -> dict:
    """给网页看：同时能跑几条、此刻占了几条。worker 还没起来时给个默认值。"""
    w = _worker
    if w is not None:
        return w.stats()
    n = _concurrency()
    return {"concurrency": n, "busy": 0, "free": n}
