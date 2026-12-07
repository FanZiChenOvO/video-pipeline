"""镜头 AI 生成：挑工作流、装配输入、按 MiniMax H3 的规则写提示词。

为什么单独一个模块：app.py 已经两千多行，而这里的东西是"业务规则"——
工作流怎么分类、哪个参数是提示词、提示词按什么结构写，跟 HTTP 路由不是一回事。

H3 的三条路子（官方提示词指南）：
- 文生视频：主体 + 动作 + 环境 + 风格 + 镜头 + 声音
- 图生视频：首帧图定住长相，提示词只描述"怎么动"
- 多参考：先说清每张图各管什么（Image 1 人物 / Image 2 产品 / Image 3 场景），再写动作

硬限制：时长 4-15 秒整数、提示词 ≤ 7000 字符、图片 ≤ 9 张、音频 ≤ 3 段且单段 2-15 秒。
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import chenyu
import wf_hints

from paths import ROOT            # exe 同级，见 paths.py

# ---------------------------------------------------------------- 工作流分类
MODE_CN = {
    "lipsync": "数字人口播",
    "ref": "多参考生视频",
    "i2v": "图生视频",
    "t2v": "文生视频",
    "other": "其他",
}

# 提示词里要用的中文映射
SIZE_CN = {"extreme_close": "大特写", "close": "特写", "medium_close": "近景",
           "medium": "中景", "medium_wide": "中远景", "wide": "全景"}
MOVE_CN = {"static": "固定机位", "push": "缓慢推近", "pull": "缓慢拉远",
           "pan": "横移跟拍", "handheld": "手持轻微晃动", "top": "俯拍"}

_CAND_CACHE: dict = {"at": 0.0, "items": []}
CAND_TTL = 1800


def classify(title: str, tags: list | None = None) -> str:
    """按标题/标签猜这个工作流属于哪种生成方式。

    平台上的命名很杂（「MiniMaxH3·数字人口播」「H3漫剧1.0版本视频生成」），
    关键词比 tag 更可靠，所以先看标题。
    """
    t = (title or "").lower()
    tg = " ".join([str(x).lower() for x in (tags or [])])
    both = t + " " + tg
    if any(k in both for k in ("数字人", "口播", "对口型", "lip")):
        return "lipsync"
    if any(k in both for k in ("多参", "多参考", "参考图", "多图生", "人物替换", "换背景")):
        return "ref"
    if any(k in both for k in ("图生", "首帧", "首尾帧")):
        return "i2v"
    if "文生" in both:
        return "t2v"
    # 内置关键词都不中时，看用户有没有在 config/workflow_hints.json 里补词；
    # 补词优先于下面这条宽泛兜底，否则标题带 h3 就永远进「其他」了
    extra = wf_hints.classify_extra(both)
    if extra:
        return extra
    if any(k in both for k in ("h3", "minimax", "视频生成", "生视频")):
        return "other"
    return ""


def list_candidates(client: chenyu.ChenyuClient, force: bool = False) -> list[dict]:
    """把市场里的工作流拉一遍，只留可能出视频的。

    以前是按 "h3"/"MiniMax"/"视频" 三个关键词搜，标题里没有这些词的工作流
    （「Wan2.2-S2V+音频合成数字人」「YZ金鱼-超强人物替换」）永远进不来，
    155 个只认出 72 个。现在直接翻全量再按标题+标签分类，两页就够，反而更省请求。
    """
    if not force and time.time() - _CAND_CACHE["at"] < CAND_TTL and _CAND_CACHE["items"]:
        return _CAND_CACHE["items"]

    seen: dict[str, dict] = {}
    page = 1
    while page <= 4:
        try:
            d = client.list_workflows(page=page, page_size=100)
        except chenyu.ChenyuError:
            break
        items = d.get("items") or []
        for w in items:
            wid = w.get("workflow_id")
            if not wid or wid in seen:
                continue
            mode = classify(w.get("title"), w.get("tags"))
            if not mode:
                continue
            seen[wid] = {
                "id": wid,
                "title": w.get("title") or wid,
                "mode": mode,
                "mode_cn": MODE_CN.get(mode, mode),
                "tags": w.get("tags") or [],
                "owner": ((w.get("owner") or {}).get("user_name") or ""),
            }
        if len(items) < 100:
            break
        page += 1

    # 同一个模式里，官方命名通常最短（「MiniMaxH3·数字人口播」），
    # 排在前面可以让默认选中它，而不是某个名字巨长的第三方魔改版
    items = sorted(seen.values(),
                   key=lambda x: (["lipsync", "i2v", "ref", "t2v", "other"].index(x["mode"]),
                                  len(x["title"]), x["title"]))
    _CAND_CACHE["at"] = time.time()
    _CAND_CACHE["items"] = items
    return items


# ---------------------------------------------------------------- 参数语义
def param_role(name: str, label: str, value_type: str, idx: int) -> str:
    """把工作流的参数翻成"这个槽位该喂什么"。

    平台参数名是节点号（node_26001_image），只有 label 有意义；
    label 也缺的时候按类型兜底：第一个 image_input 当首帧。
    """
    text = f"{name} {label}".lower()
    if "提示词" in text or "prompt" in text:
        return "prompt"
    if value_type in ("image_input", "image"):
        return f"image{idx}"
    if value_type in ("audio_input", "audio"):
        return "audio"
    if value_type in ("video_input", "video"):
        return "video"
    if "宽高比" in text or "画幅" in text or "aspect" in text or "比例" in label:
        return "ratio"
    if "像素" in text or "清晰度" in text or "megapixel" in text:
        return "quality"
    if "帧数" in text or "length" in text:
        return "frames"
    if "帧率" in label or "fps" in text or "分辨率" in label or "长边" in label:
        return "tech"        # 技术参数：不改，但别被后面猜成时长
    if ("时长" in label or "时间长" in label or "秒数" in label or "秒" in label
            or "duration" in text or "seconds" in text
            or re.search(r"\d+\s*[-~]\s*\d+\s*s", label)):
        return "duration"
    if "seed" in text or "种子" in text:
        return "seed"
    return ""


def describe(client: chenyu.ChenyuClient, wid: str) -> dict:
    """读工作流的参数表，标好每个参数该喂什么。"""
    import manifest

    d = client.get_workflow(wid)
    fields = manifest.build_form_fields(d.get("editable_parameter_manifest") or [])
    img_i = 0
    for f in fields:
        if f.get("media_type") == "image":
            img_i += 1
        f["role"] = param_role(f.get("name") or "", f.get("label") or "",
                               f.get("value_type") or "", img_i)
    _label_media(fields)
    _pair_enables(fields)
    # 人工提示（config/workflow_hints.json）优先于下面这些猜测：
    # 猜错了才需要人来补，补完就不该再被通用规则盖掉
    hint_info = wf_hints.apply(wid, fields)
    _guess_prompt(fields)
    _guess_duration(fields)

    # 同一类素材可能有多个槽位（这个工作流是 9 图 + 3 音频 + 3 视频）。
    # 角色必须唯一，否则前端只认得出"有一个音频"，第二、第三路永远传不上去；
    # 也正好对应 H3 提示词里的 Image N / <Audio N> / Video N。
    cnt = {"image": 0, "audio": 0, "video": 0}
    for f in fields:
        mt = f.get("media_type")
        if mt in cnt:
            cnt[mt] += 1
            f["role"] = f"{mt}{cnt[mt]}"
    # 收藏的工作流可能被关键词筛掉（标题里没有 H3/数字人 这些词），
    # 但参数表照样能读；mode 兜底成 other，别把空串传给提示词模板。
    # hints 里显式写了 mode 就以它为准（人工判断 > 关键词猜）
    mode = wf_hints.mode_of(wid) or classify(d.get("title"), d.get("tags")) or "other"
    return {
        "id": wid,
        "title": d.get("title") or wid,
        "revision_id": d.get("revision_id") or d.get("current_revision_id") or "",
        "mode": mode,
        "mode_cn": MODE_CN.get(mode, mode),
        "fields": fields,
        "may_cost": bool(d.get("may_incur_external_model_cost")),
        # 体检用：哪些参数没认出角色（会落在「其他参数」里按原样提交），
        # 以及 hints 命中了几条，出问题时有据可查
        "hints": hint_info,
        "unrecognized": [f.get("label") or f.get("name") for f in fields
                         if not f.get("role") and not f.get("media_type")],
    }


# ---------------------------------------------------------------- 参数清理
_NODE_RE = re.compile(r"^(node_[0-9A-Za-z]+)_([A-Za-z0-9]+)$")

_ENABLE_LABELS = ("enabled", "enable", "开关", "启用", "true/false")
_DURATION_LABELS = ("值", "value", "数值", "时长", "秒", "seconds", "second", "duration")


def _label_media(fields: list[dict]) -> None:
    """给多槽位工作流的素材参数起个人能看懂的名字。

    第三方工作流里 6 个图槽位全叫「image」，出错提示只会说「image 还没选图」，
    用户根本不知道是第几张。这里按顺序编号，并把视频/音频槽位单独命名。
    """
    n = 0
    na = 0
    nv = 0
    for f in fields:
        mt = f.get("media_type")
        if mt == "image":
            n += 1
            f["label"] = f"参考图 {n}" + ("（主图，必填）" if f.get("required") else "")
        elif mt == "video":
            nv += 1
            f["label"] = f"参考视频 {nv}"
        elif mt == "audio":
            na += 1
            f["label"] = f"参考音频 {na}"
        if mt and not f.get("role"):
            # 兜底：没识别出角色的媒体参数也当素材槽，别掉到"更多参数"里显示路径
            f["role"] = {"image": f"image{n}", "video": f"video{nv}",
                         "audio": f"audio{na}"}[mt]


def _pair_enables(fields: list[dict]) -> None:
    """把「同节点号的 enabled」挂到它管的那个素材槽上。

    平台的节点图里每个可选素材槽是 `node_924_image` + `node_924_enabled` 一对，
    enabled 默认 false —— 文件传上去了但开关没开，生成时会被当成没这一路素材。
    参数表里又有七八个同名的 enabled，让人自己挑哪个该开是不现实的，
    所以这里标好 enable_for，提交前按"这个槽有没有文件"自动开关。
    """
    groups: dict[str, list[dict]] = {}
    for f in fields:
        m = _NODE_RE.match(f.get("name") or "")
        if m:
            groups.setdefault(m.group(1), []).append(f)
    paired: set[str] = set()
    for node, group in groups.items():
        media = next((g for g in group if g.get("media_type") in ("image", "video", "audio")), None)
        if not media:
            continue
        for g in group:
            if g is media:
                continue
            label = (g.get("label") or "").strip().lower()
            if g.get("name", "").endswith("_enabled") or label in _ENABLE_LABELS:
                g["role"] = "enable"
                g["enable_for"] = media["name"]
                g["enable_of"] = media.get("label") or media["name"]
                paired.add(g["name"])
    # 没配上对的 bool 开关（作者没写说明的「切换」之类）：标一下，界面单独放，别混进素材槽
    for f in fields:
        if f.get("kind") == "bool" and f["name"] not in paired and f.get("role") != "enable":
            f["role"] = "switch"
            if (f.get("label") or "").strip().lower() in _ENABLE_LABELS:
                f["label"] = "未配对的开关"


def _guess_prompt(fields: list[dict]) -> None:
    """整张表里没有叫「提示词」的参数时，把最像提示词的那条认出来。

    第三方工作流常把它叫「描述词」「描述」甚至就是「value」，
    默认值里还留着一段官方格式的样例。认不出来的人只能眼看着
    一个没地方写提示词的弹窗 —— 那等于这个工作流不能用。
    """
    if any(f.get("role") == "prompt" for f in fields):
        return
    best, best_score = None, 0
    for f in fields:
        if f.get("kind") != "string" or f.get("media_type") or f.get("role"):
            continue
        label = f.get("label") or ""
        dv = f.get("default")
        text = dv if isinstance(dv, str) else ""
        score = 0
        if any(k in text for k in ("subject_definitions", "detailed_description",
                                   "overall_soundscape", "integrated_multimodal_description")):
            score += 100
        if any(k in label for k in ("提示词", "描述", "文本", "prompt", "text", "value", "值")):
            score += 30
        if len(text) >= 80:
            score += min(40, len(text) // 40)
        if score > best_score:
            best, best_score = f, score
    if best is not None and best_score >= 30:
        best["role"] = "prompt"
        best["label"] = "提示词"


def _guess_duration(fields: list[dict]) -> None:
    """作者把时长节点叫「值」的工作流：猜一下，别让它埋在更多参数里没人认出。

    只在整张表既没时长、也没帧数参数时才猜（帧数决定时长，两个都设会打架）。
    有默认值的必须在 1~60 秒之间；名字就叫「值 / value」且是浮点的，没默认值也认，
    这是 H3 时长节点的固定写法（节点 id 每个工作流不一样）。
    """
    if any(f.get("role") in ("duration", "frames") for f in fields):
        return
    for f in fields:
        if f.get("role") or f.get("kind") not in ("int", "float"):
            continue
        if f.get("media_type"):
            continue
        label = (f.get("label") or "").strip().lower()
        if label not in _DURATION_LABELS:
            continue
        try:
            dv = float(f.get("default"))
        except (TypeError, ValueError):
            dv = None
        if (dv is None and f.get("kind") == "float") or (dv is not None and 1 <= dv <= 60):
            f["role"] = "duration"
            f["label"] = "时长（秒）"
            return


# ---------------------------------------------------------------- 提示词
def _visual(shot: dict) -> tuple[str, str, str]:
    """拆出（画面描述, 景别中文, 运镜中文），兼容 visual 是字符串的老分镜。"""
    v = shot.get("visual")
    if isinstance(v, dict):
        desc = (v.get("description") or "").strip()
        size = SIZE_CN.get(v.get("shot_size") or "", "")
        move = MOVE_CN.get(v.get("camera") or v.get("move") or "", "")
        return desc, size, move
    return (str(v or "").strip(), "", "")


def _fmt_t(sec: float) -> str:
    """官方要求时长固定两位小数，5 秒写成 5.00。"""
    return f"{float(sec):.2f}"


def build_prompt(shot: dict, seg: dict | None, mode: str, refs: list[dict] | None = None,
                 duration: float = 0, product: str = "", hint: str = "",
                 video: dict | None = None) -> str:
    """按 H3 官方结构拼一版"不花钱也能出"的提示词。

    结构照 skills/h3-prompt-writing：
    - 文生/图生/口播：可选的首帧对齐指令 + integrated_multimodal_description /
      overall_soundscape / non_diegetic_music 三个字段
    - 多参考：subject_definitions / summary / retention_analysis / detailed_description /
      overall_soundscape / non_diegetic_music 六段

    这一版正文仍是中文（没调模型就没法翻成地道的英文），字段名和段落顺序严格照官方；
    想要英文正文和"看懂图再写"，用弹窗里的「AI 优化」（aiprompt.optimize）。

    refs 是这次真的要传的参考图，每项 {role, name}，顺序必须和上传顺序一致——
    H3 靠"Image 1 是谁"来分工，说错了它就把产品当背景。
    video 是这次传的参考视频 {name, duration}：按类型单独编号成 Video 1，
    只借运镜和动作节奏，原片的人物/服装/场景不复用（不想照抄时才敢选它）。
    """
    desc, size, move = _visual(shot)
    txt = ((seg or {}).get("text") or shot.get("narration") or "").strip()
    # 用户自己写的那句优先：本地起稿只是把他的话塞进官方骨架，不是替他重写
    if (hint or "").strip():
        desc = _mentions_to_plain(hint.strip(), mode)
    desc = desc or txt or "人物自然地出现在画面里"
    dur = clamp_duration(duration or shot.get("duration") or 5)
    refs = refs or []

    look = "真实实拍质感，一个连续镜头"
    if size:
        look += f"，{size}"
    if move:
        look += f"，{move}"
    clean = "画面里不出现字幕、水印、贴纸和任何文字。"

    # 参考视频按类型单独编号（Video 1，不带尖括号——比 <Subject N> 更不容易被当成人物）。
    # 只说"照着运镜和动作节奏"，并明确排掉原片的人物/服装/场景：
    # 不说这句，模型最爱把参考片里的阿婆和灶台一起搬过来。
    vid_name = str((video or {}).get("name") or "").strip() or "上传的片段"
    vid_dur = float((video or {}).get("duration") or 0)
    vdesc = vid_name + (f"，{vid_dur:.1f} 秒" if vid_dur > 0.05 else "")
    # 用户自己在提示词里已经写了 @视频1，就别再补一句"运镜照 Video 1"，读起来重复
    vnote = ""
    if video and not re.search(r"[@＠]\s*(视频|影片|video|vid)", hint or "", re.I):
        vnote = (f"运镜、景别变化和动作节奏照 Video 1（{vdesc}），"
                 f"但不要出现原片里的人物、服装、场景和文字。")

    if mode == "t2v":
        body = (f"[Shot 1] {look}，{_fmt_t(dur)} 秒。{desc}。{vnote}"
                f"环境光线自然，画面干净。{clean}")
        return (f"integrated_multimodal_description: {body}\n\n"
                f"overall_soundscape: 安静的环境底噪，只有轻微的空间混响和衣物摩擦声。\n\n"
                f"non_diegetic_music: N/A")

    if mode == "i2v":
        who = "人物长相、发型、服装" if not product else f"{product}的包装和上面的文字"
        body = (f"[Shot 1] {look}，{_fmt_t(dur)} 秒。以 <Picture 1> 作为首帧，保持画面里{who}、"
                f"桌面陈设和光线方向完全一致。动作：{desc}。{vnote}"
                f"不要换脸，不要改变包装上的文字。{clean}")
        return (f"For the target video, at 0.00 seconds into the target video, "
                f"<Picture 1> (from [Shot 1]) is fully referenced.\n\n"
                f"integrated_multimodal_description: {body}\n\n"
                f"overall_soundscape: 安静的室内底噪，能听到轻微的动作声和衣物摩擦声。\n\n"
                f"non_diegetic_music: N/A")

    if mode == "ref":
        defs, ret, labels = [], [], []
        for i, r in enumerate(refs[:9], start=1):
            role = (r.get("role") or "").strip()
            nm = (r.get("name") or "").strip() or f"参考图 {i}"
            labels.append(f"<Subject {i}>")
            if role == "person":
                defs.append(f"<Subject {i}> 是 Image {i} 中的人物（{nm}），负责长相、发型和服装。")
                ret.append(f"<Subject {i}> (appears in [Shot 1]): fully_preserved - "
                           f"长相、发型、服装与 Image {i} 保持一致。")
            elif role == "product":
                defs.append(f"<Subject {i}> 是 Image {i} 中的产品（{nm}），负责包装外观和包装上的文字，不得改动。")
                ret.append(f"<Subject {i}> (appears in [Shot 1]): fully_preserved - "
                           f"包装形状、主色和文字与 Image {i} 保持一致。")
            else:
                defs.append(f"<Subject {i}> 是 Image {i} 中的场景（{nm}），负责环境布置和光线氛围。")
                ret.append(f"<Subject {i}> (appears in [Shot 1]): fully_preserved - "
                           f"环境布置与光线氛围与 Image {i} 保持一致。")
        if not defs:
            defs.append("<Subject 1> 是画面主体，按提示词描述确定。")
            ret.append("<Subject 1> (appears in [Shot 1]): weak_reference - 没有传参考图，按文字描述生成。")
            labels.append("<Subject 1>")
        if video:
            defs.append(f"Video 1 是参考视频（{vdesc}），只提供运镜、景别变化和动作节奏，"
                        f"是一段可借用拍法的片段，不是本片要复用的人物或场景。")
            ret.append("Video 1 (appears in [Shot 1]): partially_copy - "
                       "镜头运动、景别变化和动作节奏与 Video 1 一致；"
                       "原片里的人物长相、服装、场景布置和画面文字一律不复用。")
            tags = list(labels) + ["Video 1"]
        else:
            tags = list(labels)
        basis = "人物长相、产品包装和场景布置都以参考图为准。" if refs else ""
        body = (f"[Shot 1] {look}，{_fmt_t(dur)} 秒。画面中出现{'、'.join(labels)}，"
                f"{basis}{desc}。{vnote}{clean}")
        return ("subject_definitions:\n" + "\n".join(defs) + "\n\n"
                "summary:\n[reference generation] 用 " + "、".join(tags) +
                f" 作参考生成一个 {_fmt_t(dur)} 秒的镜头：{desc[:80]}。\n\n"
                "retention_analysis:\n" + "\n".join(ret) + "\n\n"
                "detailed_description:\n" + body + "\n\n"
                "overall_soundscape: 安静的室内底噪，能听到轻微的动作声。\n\n"
                "non_diegetic_music: N/A")

    # lipsync：数字人口播，口型必须跟音频走
    line = txt or "自然地对着镜头说话"
    extra = ""
    if len(refs) > 1:
        # 有些口播工作流能挂 2~3 张参考图（产品/背景），不说清它只认第一张
        parts = []
        for i, r in enumerate(refs[1:], start=2):
            role = (r.get("role") or "").strip()
            nm = (r.get("name") or "").strip()
            kind = {"product": "产品包装", "person": "人物", "scene": "场景"}.get(role, "参考")
            parts.append(f"<Subject {i}>（Image {i}，{nm or kind}）负责{kind}")
        extra = "另外，" + "；".join(parts) + "，包装上的文字不要改动。"
    body = (f"[Shot 1] {look}，{_fmt_t(dur)} 秒。<Picture 1> 中的人出镜，保持长相、发型、服装和背景不变。"
            f"人物 (S1) 对着镜头说话，口型、下颌和表情严格跟随 <Audio 1>：<d>[Chinese] {line}</d>。"
            f"说话时有自然的呼吸、眨眼和轻微头部动作，不要夸张点头。{extra}"
            f"动作：{desc}。{vnote}背景保持稳定，不要出现第二个人。{clean}")
    return (f"For the target video, at 0.00 seconds into the target video, "
            f"<Picture 1> (from [Shot 1]) is fully referenced.\n\n"
            f"integrated_multimodal_description: {body}\n\n"
            f"overall_soundscape: 安静的室内底噪，只有说话声和轻微的呼吸声。\n\n"
            f"non_diegetic_music: N/A")


def clamp_duration(sec: float) -> int:
    return int(max(4, min(15, round(float(sec or 5)))))


# ---------------------------------------------------------------- 提示词里的 @ 引用
# 用户写提示词时用 @图像1 / @图片1 / @图1 / @Image1 / @口播1 / @音频1 / @视频1 指素材。
# 这些符号 H3 不认识，提交前必须换成它认的写法：<Picture 1> / Image 2 / <Audio 1> / Video 1。
MENTION_RE = re.compile(r"[@＠]\s*(图像|图片|图|image|img|音频|口播|audio|视频|影片|video|vid)\s*([1-9])", re.I)
_AUDIO_WORDS = ("音频", "口播", "audio")
_VIDEO_WORDS = ("视频", "影片", "video", "vid")


def parse_mentions(text: str) -> list[dict]:
    """把提示词里出现的 @ 引用抠出来，按首次出现去重。"""
    out, seen = [], set()
    for m in MENTION_RE.finditer(text or ""):
        w = m.group(1).lower()
        kind = "audio" if w in _AUDIO_WORDS else ("video" if w in _VIDEO_WORDS else "image")
        key = (kind, int(m.group(2)))
        if key in seen:
            continue
        seen.add(key)
        out.append({"kind": kind, "index": int(m.group(2)), "raw": m.group(0)})
    return out


def resolve_mentions(text: str, mode: str, n_images: int = 0,
                     has_audio: bool = False, has_video: bool = False,
                     n_audios: int | None = None, n_videos: int | None = None) -> dict:
    """@ 符号换成 H3 的写法，返回 {text, warns}。

    - 图生 / 口播：第 1 张是首帧，写 <Picture 1>，其余 Image N
    - 多参考：统一 Image N（配合 subject_definitions 里的 <Subject N>）
    - 口播音频：<Audio N>；多参工作流还能挂 2~3 段参考音频，编号要跟槽位对上
    - 参考视频：写 Video N（官方文档里是 reference video 1，发布示例是 Video 1，
      都是不带尖括号的；<Subject N> 会被当成"要复用的人物/场景"，别用）

    n_audios / n_videos 是这次实际传的条数；老调用方只传 has_audio / has_video，
    这里按 1 条处理，行为不变。
    """
    warns: list[str] = []
    n_audio = int(n_audios if n_audios is not None else (1 if has_audio else 0))
    n_video = int(n_videos if n_videos is not None else (1 if has_video else 0))

    def rep(m: re.Match) -> str:
        word, n = m.group(1).lower(), int(m.group(2))
        if word in _AUDIO_WORDS:
            if n > n_audio:
                warns.append(f"{m.group(0)} 指向第 {n} 段音频，这次只传了 {n_audio} 段")
                return "口播音频"          # 别把 @ 留给 H3，它不认识
            # 以前只放行数字人口播；多参（ref）工作流也有音频槽，
            # 口播音频拿来带语气、对口型，一样要落成 <Audio N>
            return f"<Audio {n}>"
        if word in _VIDEO_WORDS:
            if n > n_video:
                warns.append(f"{m.group(0)} 指向第 {n} 段参考视频，这次只传了 {n_video} 段")
                return "参考视频"
            return f"Video {n}"
        if n > n_images:
            warns.append(f"{m.group(0)} 指向第 {n} 张图，这次只选了 {n_images} 张")
            return "参考图"
        if mode in ("i2v", "lipsync") and n == 1:
            return "<Picture 1>"
        if mode == "ref":
            # 正文里指"图里的那个人/物"，官方用 <Subject N>（Image N 只用在定义句里）
            return f"<Subject {n}>"
        return f"Image {n}"

    return {"text": MENTION_RE.sub(rep, text or ""), "warns": list(dict.fromkeys(warns))}


def _mentions_to_plain(text: str, mode: str = "") -> str:
    """本地起稿用：把 @ 换成 H3 认的写法，塞进句子里也读得通。

    图和 mode 有关：图生/口播的第一张是首帧 <Picture 1>，多参考是 <Subject N>
    （定义句里才用 Image N）；视频落 Video 1，音频落 <Audio 1>。都猜不出来的
    才退成「（图 1）」这种大白话。
    """
    def rep(m: re.Match) -> str:
        w = m.group(1).lower()
        n = int(m.group(2))
        if w in _AUDIO_WORDS:
            return f"<Audio {n}>"
        if w in _VIDEO_WORDS:
            return "Video 1"
        if mode in ("i2v", "lipsync") and n == 1:
            return "<Picture 1>"
        if mode == "ref":
            return f"<Subject {n}>"
        return f"（图 {n}）"
    return MENTION_RE.sub(rep, text or "")
