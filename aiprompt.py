"""按 MiniMax H3 官方规范重写提示词，并且先"看懂"真正传进去的那几张图。

为什么单独一个模块：
- aishot.build_prompt 是"没有模型也能出稿"的本地兜底，纯规则、秒出、不花钱；
- 这里走的是另一条路：视觉模型逐张读图 → 文本模型把这堆事实和用户手写的
  提示词一起重写成官方结构。要能单独关掉、单独报错，所以不塞进 aishot。

规范来源：MiniMax-H3 仓库 skills/h3-prompt-writing
  base 模式（T2VA / I2VA / FL2VA / L2VA）三段：
    integrated_multimodal_description / overall_soundscape / non_diegetic_music
    首帧图模式前面还要一行对齐指令
  全参考模式（Ref2VA）六段：
    subject_definitions / summary / retention_analysis /
    detailed_description / overall_soundscape / non_diegetic_music
  正文用简体中文（自己读得懂、改得动）；字段名、<Subject N>/<Picture N>/<Audio N>、
  [Shot N]、retention 标记、首帧对齐句这些 H3 术语原样保留英文。
  台词写进 <d>[Chinese] ...</d>，画面上的文字保留原文。
"""

from __future__ import annotations

import base64
import hashlib
import io
import re
from pathlib import Path

import aishot
import llm
import store

from paths import ROOT            # exe 同级，见 paths.py
MAX_PROMPT_CHARS = 6900          # 官方上限 7000，留点余量

# ---------------------------------------------------------------- 官方规范（喂给模型）
GUIDE_BASE = """You are writing a MiniMax H3 video prompt in BASE mode (T2VA / I2VA).
Follow the official h3-prompt-writing format exactly. Write all descriptive content in
Simplified Chinese (简体中文); keep the H3 tokens in English as listed below.

LANGUAGE RULE - this is the most important rule:
- Every descriptive sentence (subject, action, environment, lighting, camera, sound) must be
  written in natural Simplified Chinese. Do not write those sentences in English.
- The following tokens must stay in English, verbatim, never translated, re-cased or re-spaced:
  * field names: integrated_multimodal_description / overall_soundscape / non_diegetic_music
  * shot labels: [Shot 1] [Shot 2] ... and the cut timestamp form "At 00:03.500"
  * reference labels: <Subject N> <Picture N> <Audio N>
  * speaker ids: (S1) (S2)
  * the first-frame alignment sentence (item 1 below) - copy it as one English line
- Dialogue stays inside the tag verbatim in its original Chinese:
  <d>[Chinese] 原台词，一个字都不能改</d>
- On-screen text (packaging copy, titles) keeps its original characters inside double quotes.
- Do not translate camera language into English; write 「镜头缓慢推近」「手持轻微晃动」in Chinese.
- Never let a stray English word slip into a Chinese sentence (wrong: "光影落在 her 脸上";
  right: "光影落在她的脸上"). Before answering, reread every Chinese sentence and rewrite any
  sentence that still contains an English word - the only allowed English is the token list above.

OUTPUT LAYOUT (base mode):
1. If a first-frame image is used, the very FIRST line must be exactly:
For the target video, at 0.00 seconds into the target video, <Picture 1> (from [Shot 1]) is fully referenced.
Then exactly one blank line.
2. Then these three fields, in this order and with these exact spellings, each followed by
   Chinese content:
integrated_multimodal_description: ...
overall_soundscape: ...
non_diegetic_music: ...

WRITING RULES:
- Build the scene ONLY from the supplied reference images, the reference video (if any) and
  the user's hand-written prompt. There is no shot description to copy from. Never invent
  people, objects, places or on-screen text that do not appear in the references or in the
  user's text. A reference video lends camera work and action rhythm ONLY - never carry over
  its people, clothes, location or on-screen text unless the user explicitly asks for that.
- [Shot 1] opens the description and carries NO timestamp. Later shots start with
  "[Shot 2] At 00:03.500，镜头切到……" using strictly increasing cut times inside the duration.
- Camera motion is written in Chinese inside the sentence: 运镜方式 + 幅度/速度,
  e.g. 「镜头以小幅度缓慢推近到碗边」.
- Speaking subjects get stable IDs (S1), (S2). Format example:
  「穿蓝色围裙的中年女人（S1）用温暖微哑的嗓音说，<d>[Chinese] 台词</d>」.
  Copy the dialogue verbatim - never translate, shorten or rewrite it.
- Describe only what is visible or audible: 构图、主体外形与位置、环境与光线、动作与状态变化、
  镜头运动、同步声音.
- overall_soundscape: 1-4 句中文，覆盖环境底噪、动作实音、人物非语言声音。不要重复台词。
  全片无声时写 N/A。
- non_diegetic_music: 1-3 句中文，写乐器、速度、节奏、强弱变化，不要写抽象情绪词。
  没有配乐时这一行只写 N/A（不要写成「无配乐，N/A」）。
- Match the total described action to the requested duration (4-15 seconds).
- Keep the whole prompt under 7000 characters. Never output markdown fences or comments.
- This pipeline generates ONE continuous shot per call. Do not invent extra shots;
  only use [Shot 2] or a cut when the hand-written prompt explicitly describes a cut.
"""

GUIDE_REF = """You are writing a MiniMax H3 video prompt in FULL-REFERENCE mode (Ref2VA).
Follow the official h3-prompt-writing format exactly. Write all descriptive content in
Simplified Chinese (简体中文); keep the H3 tokens in English as listed below.

LANGUAGE RULE - this is the most important rule:
- Every descriptive sentence must be natural Simplified Chinese. Do not write the body in English.
- These tokens stay in English, verbatim, never translated:
  * field names: subject_definitions / summary / retention_analysis / detailed_description /
    overall_soundscape / non_diegetic_music / integrated_multimodal_description
  * reference labels: <Subject N> <Picture N> <Audio N>, plus Video N for a reference video
    (write it as "Video 1", no angle brackets)
  * shot labels: [Shot 1] [Shot 2] and the cut timestamp form "At 00:03.500"
  * speaker ids: (S1) (S2)
  * retention markers: fully_preserved / partially_preserved / attribute_transfer /
    weak_reference / fully_copy / partially_copy / reference
  * summary task prefix: [reference generation] / [reference generation + audio reference]
- Dialogue stays verbatim inside <d>[Chinese] 原台词</d>; on-screen text keeps original characters
  inside double quotes.
- Never let a stray English word slip into a Chinese sentence (wrong: "光影落在 her 脸上";
  right: "光影落在她的脸上"). Only the tokens listed above may appear in English.

OUTPUT LAYOUT - six sections in this order, each starting with its field name on its own line,
content written in Chinese:
subject_definitions:
<Subject 1> 是 Image 1 中的……（每张参考图一行；如果给了参考视频，再加一行 Video 1：……）
summary:
[reference generation] 一段简短中文概述
retention_analysis:
<Subject 1> (appears in [Shot 1]): fully_preserved - 中文说明保留了什么
detailed_description:
先用一两句中文定调（画面风格、质感、光线），再 [Shot 1] …… [Shot 2] At 00:03.500，镜头切到……
overall_soundscape:
中文……
non_diegetic_music:
中文……

REFERENCE LABELS (keep the same meaning across every section):
- <Subject N> 视频里要复用的可见内容（人物、产品、场景、道具、风格）。
- <Picture N> 只在某张图被当作具体帧锚点（首帧 / 关键帧 / 尾帧）时使用；
  只用来定义人物或产品的图，写在 <Subject N> 的定义句里。
- <Audio N> 被复制或参考的音频信号。
- Video N 是参考视频（不带尖括号）：只借用它的运镜、景别变化和动作节奏，**不复用**
  原片里的人物长相、服装、场景布置和画面文字。retention_analysis 里用 partially_copy，
  并用一句中文写清「借了什么、排除了什么」，例如：
  Video 1 (appears in [Shot 1]): partially_copy - 沿用缓慢推近和手部特写节奏；
  片中的人物、厨房场景和字幕一律不复用。
  正文里要把它写成自然的中文句子（「镜头照着 Video 1 的节奏缓慢推近」），
  不要只甩一个 Video 1 了事。

RULES:
- Build the scene ONLY from the supplied reference images, the reference video (if any) and
  the user's hand-written prompt. There is no shot description to copy from. Never invent
  people, objects, places or on-screen text that do not appear in the references or in the
  user's text. A reference video lends camera work and action rhythm ONLY - never carry over
  its people, clothes, location or on-screen text unless the user explicitly asks for that.
- summary 以方括号任务类型开头，如 [reference generation] 或 [reference generation + audio reference]，
  后面接中文。
- retention_analysis 的标记词原样用英文，说明文字用中文，例如：
  <Subject 1> (appears in [Shot 1]): fully_preserved - 短发、米白色上衣和深色裤子与 Image 1 一致。
  图片用 fully_preserved / partially_preserved / attribute_transfer / weak_reference，
  音频用 fully_copy / partially_copy / reference / weak_reference。
- detailed_description 通常 500-800 字中文。写清构图、主体外形与位置、环境与光线、动作、
  镜头运动、声音，以及每个参考素材从哪一刻开始起作用。不要写剧情梗概，不要罗列引用关系。
- 镜头运动、说话人 (S1)、台词 <d>[Chinese] ...</d>、镜头时间码和画面文字的规则同 base 模式。
- overall_soundscape：1-4 句中文（环境与动作实音）；non_diegetic_music：1-3 句中文，
  没有配乐时这一行只写 N/A，不要加中文解释。
- 描述的动作总长度要对上目标时长（4-15 秒），总字数不超过 7000。
- Never output markdown fences or comments.
- This pipeline generates ONE continuous shot per call. Do not invent extra shots;
  only use [Shot 2] or a cut when the hand-written prompt explicitly describes a cut."""

LIPSYNC_NOTE = """LIPSYNC RULES (this workflow drives the mouth with a real audio track):
- The uploaded audio is <Audio 1>. The speaker's lip movements, jaw and facial expression must
  follow <Audio 1> exactly. 描述用中文写。
- The on-screen person is <Picture 1>: keep identity, hairstyle, clothing and background unchanged.
- Write the spoken line from the provided transcript inside <d>[Chinese] ...</d>, verbatim,
  attributed to the on-screen speaker (S1).
- If extra reference images are supplied (Image 2, Image 3 ...), define each one as <Subject N>
  and state what it supplies (product packaging, background, prop). Do not ignore them.
- Describe only subtle natural motion: breathing, blinking, small head movement, hand gestures.
  Do not ask for exaggerated nodding, walking, or a second person entering the frame."""

TIDY_HEADERS = ("integrated_multimodal_description", "overall_soundscape", "non_diegetic_music",
                "subject_definitions", "summary", "retention_analysis", "detailed_description")


def _tidy(text: str) -> str:
    """把模型爱犯的小毛病收一下：段名前面多空格、空行堆三行、末尾空行。"""
    out: list[str] = []
    for ln in (text or "").replace("\r\n", "\n").split("\n"):
        s = ln.strip()
        head = s.split(":", 1)[0].strip().lower()
        if head in TIDY_HEADERS and ":" in s:
            s = head + ":" + s.split(":", 1)[1].rstrip()
        out.append(s)
    # 压缩连续空行
    lines: list[str] = []
    for ln in out:
        if not ln and lines and not lines[-1]:
            continue
        lines.append(ln)
    return "\n".join(lines).strip()

# 中文句子里夹进去的英文虚词（模型偶尔漏改）：只在"中文字 空格 词 空格 中文字"时替换，
# 不碰 <Picture 1> / Image 1 / fully_preserved / [Shot 1] 这些必须保留英文的写法。
_STRAY_EN = {"her": "她的", "his": "他的", "their": "他们的", "the": "", "a": "", "an": "",
             "and": "，", "with": "，", "at": "在", "in": "在", "on": "在", "to": "向",
             "of": "的", "is": "", "are": "", "was": "", "were": ""}
_STRAY_RE = re.compile(
    r"(?<=[\u4e00-\u9fff，。、；：！？])\s+(her|his|their|the|a|an|and|with|at|in|on|to|of|is|are|was|were)\s+"
    r"(?=[\u4e00-\u9fff])", re.I)


def _deenglish(text: str) -> str:
    """把「在 her 脸上」这种漏网的英文虚词换成中文。宁可粗糙一点，也别交中英混排的稿子。"""
    return _STRAY_RE.sub(lambda m: _STRAY_EN.get(m.group(1).lower(), ""), text or "")


VISION_SYSTEM = """你是短视频分镜师。用户会给你同一个镜头要用的几张参考图，按上传顺序编号。
你的任务是把每张图如实描述清楚，供后面写生成提示词使用：不要评价、不要推测剧情、不要写建议。

每张图回答：
- kind: 人物 / 产品 / 场景 / 道具 四选一
- content: 一句话到两句话，必须包含：画面主体是谁或是什么、长相或包装的可辨识特征、
  姿态或摆放、背景环境、光线与色调。人物要写清年龄段、发型、服装；产品要写清包装形状、
  主色、上面能看清的文字。
- frame: 如果这张图看着像可以直接当首帧（正面、构图完整、有明确主体和场景）就写 yes，否则 no。

只回一个 JSON 对象：{"images":[{"index":1,"kind":"人物","content":"...","frame":"yes"}]}
index 从 1 开始，必须与上传顺序一致，几张图就几项。"""


# ---------------------------------------------------------------- 图片处理
def _data_url(path: Path, max_side: int) -> str:
    """把图压到 max_side 以内再转 base64 —— 4MB 的 PNG 直接塞进去多半被接口拒。"""
    raw = path.read_bytes()
    mime = "image/jpeg"
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(raw))
        im = im.convert("RGB")
        w, h = im.size
        scale = min(1.0, float(max_side) / max(w, h))
        if scale < 1.0:
            im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=86, optimize=True)
        raw = buf.getvalue()
    except Exception:  # noqa: BLE001 没装 PIL 或图坏了，原样发
        mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def _sha(path: Path) -> str:
    try:
        return hashlib.sha1(path.read_bytes()).hexdigest()[:20]
    except OSError:
        return ""


# ---------------------------------------------------------------- 看图
def describe_images(refs: list[dict], force: bool = False) -> dict:
    """逐张看懂参考图，返回 {notes: [...], vision: bool, error: str}。

    认过的图按内容哈希缓存：同一个角色图在几十个镜头里反复用，不该每次都花钱再看一遍。
    """
    out: list[dict] = []
    todo: list[dict] = []
    for i, r in enumerate(refs[:9], start=1):
        p = (r.get("path") or "").replace("\\", "/")
        fp = ROOT / p if p and not Path(p).is_absolute() else Path(p or "")
        item = {"index": i, "path": p, "name": r.get("name") or "",
                "role": r.get("role") or "", "note": "", "kind": "", "frame": "",
                "cached": False}
        if not p or not fp.exists():
            item["note"] = "（文件不在磁盘上，没法看图）"
            out.append(item)
            continue
        sha = _sha(fp)
        cached = None if force else store.get_image_note(p, sha)
        if cached:
            item.update({"note": cached.get("note") or "", "kind": cached.get("kind") or "",
                         "frame": cached.get("frame") or "", "cached": True})
            out.append(item)
            continue
        out.append(item)
        # todo 里是副本，要记住它在 out 里的位置，否则模型看完的结果写不回去
        todo.append({**item, "_fp": fp, "_sha": sha, "_i": len(out) - 1})

    def set_note(it: dict, **kw) -> None:
        it.update(kw)
        out[it["_i"]].update(kw)

    if not todo:
        # 全命中缓存：也算"看过了"，只是这次没花模型调用
        seen = any(n.get("note") and not n["note"].startswith("（") for n in out)
        return {"notes": out, "vision": seen, "error": ""}
    if not llm.vision_ready():
        for it in todo:
            set_note(it, note="（没配视觉模型，这张图里是什么只能按名字猜）")
        return {"notes": out, "vision": False,
                "error": llm.vision_note() or "视觉模型没配好，AI 优化只能按文字改"}

    vcfg = llm.get_vision_config()
    content: list[dict] = [{"type": "text",
                            "text": f"这是同一个镜头要用的 {len(todo)} 张参考图，按顺序编号 1..{len(todo)}。"}]
    for n, it in enumerate(todo, start=1):
        content.append({"type": "text", "text": f"第 {n} 张（index={n}）："})
        content.append({"type": "image_url",
                        "image_url": {"url": _data_url(it["_fp"], vcfg["max_side"])}})

    try:
        r, meta = llm.chat_json(
            [{"role": "system", "content": VISION_SYSTEM},
             {"role": "user", "content": content}],
            model=vcfg["model"], base_url=vcfg["base_url"], key=llm.get_vision_key(),
            temperature=0.2, json_mode=True, timeout=180, max_tokens=max(1600, 500 * len(todo)),
        )
        got = r.get("images") or r.get("data") or []
        if isinstance(got, dict):
            got = got.get("images") or []
        notes = {int(g.get("index") or 0): g for g in got if isinstance(g, dict)}
        for n, it in enumerate(todo, start=1):
            g = notes.get(n) or {}
            note = str(g.get("content") or "").strip() or "（模型没描述这张图）"
            kind = str(g.get("kind") or "").strip()
            frame = str(g.get("frame") or "").strip()
            set_note(it, note=note, kind=kind, frame=frame)
            store.put_image_note(it["path"], it["_sha"], note, kind, frame,
                                 vcfg["model"])
        return {"notes": out, "vision": True, "error": "",
                "model": meta.get("model") or vcfg["model"], "elapsed": meta.get("elapsed")}
    except llm.LLMError as e:
        for it in todo:
            set_note(it, note="（看图失败，先按名字猜）")
        return {"notes": out, "vision": False, "error": f"看图失败：{e.msg}"}


# ---------------------------------------------------------------- 重写
def _shot_facts(shot: dict, seg: dict | None, duration: float, product: str,
                mode: str = "") -> str:
    """只给"必须知道"的硬信息：时长、产品、口播台词。

    画面内容一概不从这里来。分镜描述是当初让模型按文案猜的，和实际素材经常
    对不上（分镜写「老人吃藕粉」，图里却是阿婆站在灶台边），拿它当输入，
    AI 就会照着分镜编画面，把参考图里真实的东西说丢。
    口播台词只在 lipsync 模式给：那是对口型的原文，必须写进 <d>；
    其它模式给了台词，模型容易把画面写成「一个人对着镜头说话」。
    """
    lines = [f"- 目标时长：{int(max(4, min(15, round(float(duration or 5)))))} 秒"]
    if product:
        lines.append(f"- 产品/品牌：{product}")
    if mode == "lipsync":
        txt = ((seg or {}).get("text") or shot.get("narration") or "").strip()
        if txt:
            lines.append(f"- 口播台词（原样写进 <d>[Chinese] ...</d>，一个字都不能改）：{txt}")
    return "\n".join(lines)


def _ref_lines(notes: list[dict], mode: str, has_audio: bool = False) -> str:
    if not notes:
        return "- 这次没有参考图（纯文生）"
    out = []
    for n in notes:
        # 看出来的类型优先于用户手点的标签：用户经常懒得改，图里是产品却还挂着"人物"
        role = n.get("kind") or {"person": "人物", "product": "产品",
                                 "scene": "场景"}.get(n.get("role") or "", "参考")
        out.append(f"- Image {n['index']}（{role}，{n.get('name') or '未命名'}）：{n.get('note') or ''}")
    # 多参工作流也有音频槽：那段音频是这一镜的台词/语气参考，口型要跟它走
    if has_audio and mode in ("lipsync", "ref"):
        out.append("- 另外还有一段口播音频 <Audio 1>，就是这个镜头的台词，"
                   "口型、语气和节奏要严格跟它走（它是音频参考，不是画面素材）。")
    return "\n".join(out)


def _clip(text: str) -> str:
    """超长就按句子边界砍，别把最后一个字段砍掉半句。"""
    s = (text or "").strip()
    if len(s) <= MAX_PROMPT_CHARS:
        return s
    cut = s[:MAX_PROMPT_CHARS]
    for mark in ("\n", "。", ". ", "！", "？"):
        i = cut.rfind(mark)
        if i > MAX_PROMPT_CHARS * 0.8:
            return cut[:i + len(mark)].rstrip()
    return cut.rstrip()


def _mention_lines(mentions: list[dict], notes: list[dict], n_images: int,
                   seg: dict | None, video: dict | None = None) -> str:
    """用户 @ 到的素材 → 明确告诉他 @图像2 到底是哪张图、图里是什么。"""
    if not mentions:
        return ""
    rows = []
    for m in mentions:
        if (m.get("kind") or "") == "audio":
            if (seg or {}).get("file"):
                idx = int((seg or {}).get("index") or 0) + 1
                rows.append(f"- {m.get('raw')} → <Audio 1>（seg{idx}，"
                            f"{float((seg or {}).get('duration') or 0):.1f} 秒；"
                            f"台词：{((seg or {}).get('text') or '')[:40]}）")
            else:
                rows.append(f"- {m.get('raw')} → 这次没有可用的口播音频，这处引用要改写掉")
            continue
        if (m.get("kind") or "") == "video":
            if video:
                d = float(video.get("duration") or 0)
                rows.append(f"- {m.get('raw')} → Video 1（{video.get('name') or '参考视频'}"
                            + (f"，{d:.1f} 秒" if d > 0.05 else "") +
                            "）：只借运镜和动作节奏，原片的人物/服装/场景不复用")
            else:
                rows.append(f"- {m.get('raw')} → 这次没有传参考视频，这处引用要改写掉")
            continue
        n = int(m.get("index") or 0)
        if 1 <= n <= n_images and n - 1 < len(notes):
            nt = notes[n - 1]
            role = nt.get("kind") or {"person": "人物", "product": "产品",
                                      "scene": "场景"}.get(nt.get("role") or "", "参考")
            rows.append(f"- {m.get('raw')} → Image {n}（{role}，{nt.get('name') or '未命名'}）"
                        f"图里是：{nt.get('note') or '（还没看到）'}")
        else:
            rows.append(f"- {m.get('raw')} → 这次只选了 {n_images} 张图，没有第 {n} 张，"
                        f"按上下文改写或删掉这处引用")
    return "\n".join(rows)


_SEC_ORDER = ("subject_definitions", "summary", "retention_analysis", "detailed_description",
              "integrated_multimodal_description", "overall_soundscape", "non_diegetic_music")


def _as_text(raw) -> str:
    """模型有时把六段拆成 JSON 对象回（{"prompt": {"summary": "..."} }），
    直接 str() 会得到 Python 字面量，得按官方顺序拼回带字段名的文本。"""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        return "\n\n".join(_as_text(x) for x in raw)
    if not isinstance(raw, dict):
        return "" if raw is None else str(raw)
    if "prompt" in raw and len(raw) <= 2:      # {"prompt": {...}} 再拆一层
        return _as_text(raw.get("prompt"))
    keys = [k for k in _SEC_ORDER if k in raw] + [k for k in raw if k not in _SEC_ORDER]
    parts = []
    for k in keys:
        v = raw.get(k)
        if v in (None, "", [], {}):
            continue
        if isinstance(v, list):
            v = "\n".join(_as_text(x) for x in v)
        parts.append(f"{k}:\n{_as_text(v).strip()}")
    return "\n\n".join(parts)


def optimize(shot: dict, seg: dict | None, mode: str, refs: list[dict] | None,
             user_prompt: str, duration: float = 0, product: str = "",
             force: bool = False, mentions: list[dict] | None = None,
             video: dict | None = None) -> dict:
    """看懂图 + 结合手写提示词 → 官方格式的最终提示词。

    返回 {prompt, notes, vision, error, model, elapsed, warns}：
    prompt 是空串表示没改成（调用方保留原来的）。
    """
    refs = refs or []
    mentions = mentions or []
    mine = (user_prompt or "").strip()
    # 画面只认图和手写提示词，两样都没有就没有依据可推（口播除外：台词本身就是依据）
    if not mine and not refs and mode != "lipsync":
        return {"prompt": "", "notes": [], "vision": False,
                "error": "没写提示词、也没选参考图：AI 没有依据。先写一句你要的画面，或选几张参考图"
                         "（参考视频只给运镜和节奏，撑不起画面内容）",
                "model": "", "elapsed": 0}
    vision = describe_images(refs, force=force)

    guide = GUIDE_REF if mode == "ref" else GUIDE_BASE
    if mode == "lipsync":
        guide += "\n\n" + LIPSYNC_NOTE

    mode_line = {
        "t2v": "文生视频（T2VA）：没有首帧图，从文字构建整条时间线。",
        "i2v": "图生视频（I2VA）：<Picture 1> 是 0.00 秒的首帧，先锚定它的风格/主体/构图，再写后续动作。",
        "ref": "多参考生视频（Ref2VA）：按六段格式写，每张图先定义成 <Subject N> 并说明它管什么。",
        "lipsync": "数字人口播：<Picture 1> 是首帧出镜人物，<Audio 1> 是口播音频，口型必须对上。",
    }.get(mode, "")

    mention_block = _mention_lines(mentions, vision["notes"], len(refs), seg, video)
    if mention_block:
        mention_block = ("\n\n## 我在提示词里 @ 的素材（@ 是给我看的，最终提示词里不要出现 @）\n"
                         + mention_block)

    # 参考视频单独摆一段：模型最容易犯的错就是把参考片里的人/场景当素材照搬，
    # 所以除了给它名字和时长，还要把"借什么、不借什么"写成硬规则。
    video_block = ""
    if video:
        vd = float(video.get("duration") or 0)
        video_block = (f"\n\n## 参考视频（只有一路，编号 Video 1）\n"
                       f"- Video 1：{video.get('name') or '上传的片段'}"
                       + (f"，{vd:.1f} 秒" if vd > 0.05 else "") + "\n"
                       "- 只借运镜、景别变化和动作节奏；**原片的人物长相、服装、场景布置和"
                       "画面文字一律不复用**（除非我手写的提示词明确要求照搬某一样）。\n"
                       "- 正文里要写成自然的中文句子，比如「镜头照着 Video 1 的节奏缓慢推近」，"
                       "不要只甩一个 Video 1。\n"
                       "- 多参考模式（Ref2VA）里，subject_definitions 末尾加一行 Video 1 的说明，"
                       "retention_analysis 里写 partially_copy，并说明借了什么、排除了什么。")

    user = f"""## 这条视频
{mode_line}
{_shot_facts(shot, seg, duration, product, mode=mode)}

## 参考图（顺序 = 上传顺序 = Image 1..N）
{_ref_lines(vision["notes"], mode, bool((seg or {}).get("file")))}{mention_block}{video_block}

## 我手写的提示词（画面内容的唯一来源，保留我的意图和取舍）
{mine or "（没写）"}

## 硬规则
- 画面里出现什么，只认三样凭据：上面写清的参考图、参考视频的运镜，和我手写的提示词。
  **没有分镜描述可以抄，也不要凭空编造图里没有的人、物、场景、道具和文字。**
- 我手写的提示词和参考图冲突时（比如我写成「老人」，图里其实是中年女人），以图为准，
  但保留我写的动作、运镜和取舍。
- 参考图里能看清的长相、服装、包装形状和包装上的文字，要原样写进定义句和 retention，
  别用「一个女人」「一袋产品」这种空话替代。
- 手写提示词里没提到的动作，不要自己加戏；只补必要的自然动作（呼吸、眨眼、轻微手部动作）。

## 输出
只回一个 JSON 对象：{{"prompt": "完整的提示词，严格按规范的结构和字段名"}}
正文（画面、动作、光线、镜头、声音、配乐）一律写简体中文；
字段名、<Subject N>、<Picture N>、<Audio N>、Video N、[Shot N]、首帧对齐句、
fully_preserved 这类标记和 summary 的方括号前缀保持英文原样，不要翻译。
台词原样放进 <d>[Chinese] 台词</d>。
@图像N 要换成 H3 的引用写法（图生/口播的第 1 张用 <Picture 1>，多参考用 Image N，
配 subject_definitions 的 <Subject N>），@口播1 写成 <Audio 1>，
@视频1 写成 Video 1（不带尖括号）；输出里不要留 @ 符号。"""

    try:
        got, meta = llm.chat_json(
            [{"role": "system", "content": guide},
             {"role": "user", "content": user}],
            temperature=0.4, json_mode=True, timeout=180, max_tokens=4000,
        )
    except llm.LLMError as e:
        return {"prompt": "", "notes": vision["notes"], "vision": vision["vision"],
                "error": f"重写失败：{e.msg}", "model": "", "elapsed": 0}

    raw = got.get("prompt") or got.get("text") or got
    prompt = _clip(_deenglish(_tidy(_as_text(raw))))
    err = vision.get("error") or ""
    # 模型偶尔会把 @图像1 原样抄回来，出门前统一换成 H3 认的写法
    if prompt:
        fix = aishot.resolve_mentions(prompt, mode, len(refs),
                                      bool((seg or {}).get("file")),
                                      bool(video))
        prompt = fix["text"]
    txt = ((seg or {}).get("text") or shot.get("narration") or "").strip()
    if prompt and txt and mode == "lipsync" and "<d>" not in prompt:
        # 口播片没把台词写进去 = 出来的口型对不上，宁可不换
        return {"prompt": "", "notes": vision["notes"], "vision": vision["vision"],
                "error": "AI 版漏了台词，已保留原来的提示词，再点一次试试",
                "model": meta.get("model") or "", "elapsed": meta.get("elapsed")}
    return {"prompt": prompt, "notes": vision["notes"], "vision": vision["vision"],
            "error": err, "model": meta.get("model") or "",
            "elapsed": meta.get("elapsed"), "raw_len": len(prompt)}
