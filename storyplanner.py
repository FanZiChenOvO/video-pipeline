"""把配音段拆成分镜镜头（shots）。

两种模式：
- rule：纯本地规则，不联网、零成本。按标点把一个配音段拆成 1~3 个镜头，
  景别按内容分类定，标签走 config/tags.yaml 的受控词表，保证能过 check_storyboard。
- llm：交给文本大模型写画面描述（接口在 app.py，本模块只负责拼提示词和校验回包）。

设计约束：
- 一个配音段必须至少有一个镜头，否则那段音频没有画面（check_storyboard 会报错）。
- 同一段内的多个镜头按字数比例分时长（weight），recompute_timeline 会重算 start/end。
- 段上已经配好的素材（audio.segments[i].asset）要继承给该段的第一个镜头，
  这样先配素材再出分镜也不会白配。
"""
from __future__ import annotations

import re
import time

# matcher 的主体分类 → 受控词表里的标签组合。值必须都能在 config/tags.yaml 里找到，
# 否则 check_storyboard.py 会报「不在词表」。
SUBJECT_TAGS: dict[str, dict] = {
    "冲泡错误": {"action": ["brew"], "subject": "product",
                 "mood": ["appetite", "trust"], "topic": "compare", "size": "close"},
    "假藕粉添加剂": {"action": ["display", "pack"], "subject": "package",
                     "mood": ["trust"], "topic": "compare", "size": "medium_close"},
    "藕粉冲调": {"action": ["brew", "stir"], "subject": "hand",
                 "mood": ["appetite", "clean"], "topic": "how_to", "size": "medium_close"},
    "藕粉成品羹": {"action": ["stretch"], "subject": "product",
                   "mood": ["appetite"], "topic": "how_to", "size": "close"},
    "藕粉片细节": {"action": ["process"], "subject": "product",
                   "mood": ["trust"], "topic": "craft", "size": "close"},
    "原料藕": {"action": ["raw_material"], "subject": "product",
               "mood": ["trust"], "topic": "origin_story", "size": "close"},
    "藕田": {"action": ["origin"], "subject": "environment",
             "mood": ["clean"], "topic": "origin_story", "size": "wide"},
    "工厂车间": {"action": ["process"], "subject": "environment",
                 "mood": ["busy"], "topic": "craft", "size": "medium"},
    "失眠场景": {"action": [], "subject": "person",
                 "mood": ["healing"], "topic": "scene", "size": "medium"},
    "皮肤干燥": {"action": [], "subject": "person",
                 "mood": ["healing"], "topic": "scene", "size": "medium_close"},
    "桌面空镜": {"action": [], "subject": "environment",
                 "mood": ["clean"], "topic": "scene", "size": "empty"},
    "其他素材": {"action": ["display"], "subject": "product",
                 "mood": ["clean"], "topic": "scene", "size": "medium"},
}

# 每个分类的「基本画面」，拼描述时用。写具体一点，剪辑师/找素材时才知道要什么
SUBJECT_DESC: dict[str, str] = {
    "冲泡错误": "碗里结成白疙瘩的藕粉糊，筷子戳下去顶到硬块",
    "假藕粉添加剂": "超市货架上的廉价藕粉罐，手把它翻到背面看配料表",
    "藕粉冲调": "玻璃杯里注入滚水，筷子把藕粉搅开",
    "藕粉成品羹": "搅好的藕粉羹挑起来拉丝，透亮能挂住",
    "藕粉片细节": "刀贴着藕块削出薄片，片薄到能透光",
    "原料藕": "带泥的老红藕摆在台面上，旁边一台电子秤",
    "藕田": "荷塘水面与藕叶，人在泥里采挖",
    "工厂车间": "车间里清洗、摊晒、磨粉的流水线",
    "失眠场景": "夜里翻身、手机屏幕的光打在脸上",
    "皮肤干燥": "脸部或手部特写，干燥起皮的位置",
    "桌面空镜": "木桌上的产品与道具，画面里没有人",
    "其他素材": "产品放在画面中央，背景干净",
}

SIZE_CN = {"close": "特写", "medium_close": "近景", "medium": "中景",
           "wide": "全景", "empty": "空镜"}

# 同一段里第 2 个镜头换个景别，避免两个镜头挨着长得一样
SIZE_NEXT = {"close": "medium_close", "medium_close": "close",
             "medium": "close", "wide": "medium", "empty": "wide"}

MOOD_LIGHT = {
    "appetite": "暖光、靠近实物拍",
    "trust": "自然光、不美化",
    "clean": "干净背景、柔光",
    "busy": "现场感、允许手持",
    "healing": "柔和侧光、慢一点",
}

MOTION_SEQ = ["static", "handheld", "push"]

# 口播里常见套路 → 具体画面。优先级高于「沿用邻近段的分类」，低于明确的关键词命中。
# 只写真正能落到实拍画面上、而且在素材库里找得到的描述。
SCENE_HINTS: list[tuple[str, dict]] = [
    (r"四大罐|四罐|一罐的钱|买一罐",
     {"desc": "四罐产品并排摆在桌上，手把其中一罐往镜头方向推",
      "subject": "product", "action": ["display"], "size": "medium_close", "topic": "scene"}),
    (r"一块钱|算下来|一天",
     {"desc": "手机计算器和产品一起入画，手指点着屏幕上的数字",
      "subject": "hand", "action": ["display"], "size": "medium_close", "topic": "scene"}),
    (r"退货|不满意|运费|直接退",
     {"desc": "快递箱和产品摆在桌上，手把箱子往镜头方向推",
      "subject": "package", "action": ["unbox"], "size": "medium_close", "topic": "scene"}),
    (r"直播间|头像|进直播|当场冲",
     {"desc": "主播手边放着冲好的藕粉，镜头从产品推到碗",
      "subject": "hand", "action": ["brew"], "size": "medium_close", "topic": "how_to"}),
    (r"十罐|八罐|配料表|淀粉|木薯",
     {"desc": "超市货架上并排的藕粉罐，手翻到背面看配料表",
      "subject": "package", "action": ["display"], "size": "medium_close", "topic": "compare"}),
    (r"两种粉|第一种|第二种",
     {"desc": "台面上并排摆着两罐不同的粉，手先后点了两下",
      "subject": "product", "action": ["display"], "size": "medium_close", "topic": "compare"}),
]

ROLE_DESC = {
    "hook": "把最扎眼的对比先给出来，产品占画面大半，镜头稳住别晃",
    "body": "产品放在干净桌面，手部入画做一个小动作",
    "proof": "工艺或产地的实拍细节，动作要真，不要摆拍",
    "cta": "四罐产品并排，手把它们往镜头方向推",
}

DIALOG_DESC = "人物在台面前说话，面前摆着产品，声音来自画面本身"

ROLE_CTA = re.compile(r"下单|直播间|头像|退货|运费|链接|拍下|四大罐|一单|橱窗|点击|领券")
ROLE_PROOF = re.compile(r"宝应|产地|藕田|车间|刀削|削片|工艺|清洗|晾晒|晒干|出粉|"
                        r"一斤粉|老师傅|老红藕|蕲质土|霜降|采挖|烘干")

CLAUSE_SEP = "，。！？；、,.!?;：:"


# ---------------------------------------------------------------- 文本工具
def _clauses(text: str) -> list[str]:
    """按标点切短句，标点跟着前一句走。逗号也切，因为一个逗号往往就是换画面的位置。"""
    out: list[str] = []
    buf = ""
    for ch in text or "":
        buf += ch
        if ch in CLAUSE_SEP:
            if buf.strip(CLAUSE_SEP + " "):
                out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out or ([text.strip()] if (text or "").strip() else [])


def _speak_chars(s: str) -> int:
    """只数会念出来的字，标点不算。用来分配时长权重。"""
    return len(re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]", s or "")) or 1


def _shot_count(seg: dict, clauses: list[str], seconds: float) -> int:
    """这个段拆几个镜头。断得太多会碎，断得太少一个镜头要撑五六秒。"""
    n_clause = len(clauses)
    text = seg.get("text") or ""
    chars = _speak_chars(text)
    if n_clause <= 1 or chars <= 12:
        return 1
    if seconds >= 8.5 and n_clause >= 3:
        return 3
    if seconds >= 4.6 and n_clause >= 2:
        return 2
    return 1


def _distribute(clauses: list[str], n: int) -> list[str]:
    """把短句按顺序分成 n 组，尽量平均，保证每组的字数量级差不多。"""
    n = max(1, min(n, len(clauses)))
    if n == 1:
        return ["".join(clauses)]
    total = sum(_speak_chars(c) for c in clauses)
    target = total / n
    groups: list[list[str]] = []
    cur: list[str] = []
    acc = 0
    for c in clauses:
        cur.append(c)
        acc += _speak_chars(c)
        left_groups = n - len(groups) - 1
        left_clauses = len(clauses) - (sum(len(g) for g in groups) + len(cur))
        # 够量了就收一组，但得给后面留够句子
        if acc >= target and left_groups > 0 and left_clauses >= left_groups:
            groups.append(cur)
            cur = []
            acc = 0
    if cur:
        groups.append(cur)
    return ["".join(g) for g in groups]


def _role(seg_idx: int, n_segs: int, text: str) -> str:
    if seg_idx == 0:
        return "hook"
    if ROLE_CTA.search(text or "") and seg_idx >= n_segs - 3:
        return "cta"
    if ROLE_PROOF.search(text or ""):
        return "proof"
    return "body"


# ---------------------------------------------------------------- 画面描述
def _description(subject: str, size: str, mood: str, k: int, role: str) -> str:
    base = SUBJECT_DESC.get(subject, "产品放在画面中央")
    light = MOOD_LIGHT.get(mood, "自然光")
    tail = "" if k == 0 else "，换个角度再补一个"
    return f"{base}，{SIZE_CN.get(size, '近景')}，{light}{tail}"


def _visual(subject: str, size: str, mood: str, k: int, role: str,
            need_audio: bool, keywords: list[str], desc: str | None = None,
            action: list[str] | None = None, topic: str | None = None) -> dict:
    tags = SUBJECT_TAGS.get(subject) or SUBJECT_TAGS["其他素材"]
    return {
        "description": desc or _description(subject, size, mood, k, role),
        "shot_size": size,
        "match": {
            "asset_type": "broll",
            "action": list(action if action is not None else (tags.get("action") or [])),
            "subject": tags.get("subject") or "product",
            "mood": [mood] if mood else list(tags.get("mood") or []),
            "motion": MOTION_SEQ[min(k, len(MOTION_SEQ) - 1)],
            "topic": topic or tags.get("topic") or "scene",
            "keywords": keywords,
        },
        "tags": [],
        "overlay_text": "",
        "need_audio": need_audio,
    }


def _scene_hint(text: str) -> dict | None:
    for pat, hint in SCENE_HINTS:
        if re.search(pat, text or ""):
            return hint
    return None


def _subject_map(doc: dict, clips: list[dict] | None) -> dict[int, dict]:
    """借 matcher 的分类判断（含「沿用邻近段主题」和「全库兜底」），按段索引返回。"""
    if not clips:
        return {}
    try:
        import matcher
        plan = matcher.match_doc(doc, clips)
        return {int(it["seg_index"]): it for it in plan.get("items") or []
                if it.get("seg_index") is not None}
    except Exception:  # noqa: BLE001 分类失败不该挡住出分镜
        return {}


def _subject_of(seg: dict) -> str:
    """这段落在哪个主体分类：优先用已配素材的分类，没有就现场跑一次关键词打分。"""
    tags = seg.get("subjects") or []
    if tags:
        return str(tags[0])
    try:
        import matcher
        ranked = matcher.subject_scores({"narration": seg.get("text") or ""})
        if ranked:
            return ranked[0][0]
    except Exception:  # noqa: BLE001 打分失败不该挡住出分镜
        pass
    return "其他素材"


def _basis(text: str, kind: str, role: str, info: dict) -> dict:
    """定这段画面的基调。优先级：明确命中 > 口播套路 > 沿用邻近段 > 按角色兜底。

    返回 {subject, size, desc, action, topic, source}，source 只用于前端提示怎么来的。
    """
    if kind == "dialog":
        said = (text or "").strip()[:16]
        return {"subject": "其他素材", "size": "medium_close",
                "desc": f"人物在画面里说「{said}」，声音来自画面本身，嘴型要对上",
                "action": [], "topic": "scene", "source": "对白段"}
    if kind == "silent":
        return {"subject": "桌面空镜", "size": "empty",
                "desc": "无对白空镜：环境或桌面，用来换气", "action": [],
                "topic": "scene", "source": "空镜段"}

    subj = str(info.get("subject") or "")
    why = str(info.get("why") or "")
    hit = why.startswith("命中")
    inherited = why.startswith("口播没提画面")
    tags = SUBJECT_TAGS.get(subj) or {}

    if hit and subj:
        parts = [h for h in why[3:].split(" / ")]
        plain = [h for h in parts if not h.startswith(("动作:", "主题:", "主体:"))]
        label = "、".join(plain[:3]) or "画面标签"
        return {"subject": subj, "size": tags.get("size") or "medium", "desc": None,
                "action": None, "topic": None, "source": "分类：" + label[:16]}
    hint = _scene_hint(text)
    if hint:
        return {"subject": hint["subject"], "size": hint["size"], "desc": hint["desc"],
                "action": hint["action"], "topic": hint["topic"], "source": "口播套路"}
    if subj and inherited:
        return {"subject": subj, "size": tags.get("size") or "medium", "desc": None,
                "action": None, "topic": None, "source": "沿用邻近段主题"}
    return {"subject": "其他素材", "size": "medium", "desc": ROLE_DESC.get(role, ROLE_DESC["body"]),
            "action": None, "topic": "scene", "source": "按位置兜底"}


# ---------------------------------------------------------------- 主流程
def plan_rules(doc: dict, clips: list[dict] | None = None) -> dict:
    """纯规则出一版分镜草稿。不写 doc.shots，等用户确认后由 apply_plan 落库。"""
    audio = doc.get("audio") or {}
    segs = audio.get("segments") or []
    items: list[dict] = []
    n_segs = len(segs)
    smap = _subject_map(doc, clips)
    last_subject, last_size = "", ""

    for i, seg in enumerate(segs):
        text = (seg.get("text") or "").strip()
        kind = str(seg.get("kind") or "vo")
        seconds = float(seg.get("duration") or 0)
        if seconds <= 0:
            seconds = float(seg.get("dur_plan") or 0) if kind != "vo" else float(seg.get("est_duration") or 0)
        clauses = _clauses(text)
        n = _shot_count(seg, clauses, seconds)
        chunks = _distribute(clauses, n)
        role = _role(i, n_segs, text)
        base = _basis(text, kind, role, smap.get(i) or {})
        tags = SUBJECT_TAGS.get(base["subject"]) or SUBJECT_TAGS["其他素材"]
        # 连着两段都是同一个分类、同一个景别会很闷，第二段起换个景别
        if base["subject"] == last_subject and base["size"] == last_size and not base["desc"]:
            base["size"] = SIZE_NEXT.get(base["size"], base["size"])

        for k, chunk in enumerate(chunks):
            size = base["size"] if k == 0 else SIZE_NEXT.get(base["size"], base["size"])
            mood = (list(tags.get("mood") or ["clean"]) or ["clean"])[0]
            desc = base["desc"]
            if role == "cta":
                mood = "trust"
            if k > 0 and desc:
                desc = desc + "，换个角度再补一个"
            last_subject, last_size = base["subject"], size
            kw = [w for w in re.split(r"[^\w\u4e00-\u9fa5]+", chunk) if 2 <= len(w) <= 6][:4]
            items.append({
                "key": f"seg{i}-{k}",
                "segment": i,
                "in_seg": k,
                "narration": chunk,
                "weight": _speak_chars(chunk),
                "seconds": round(seconds if len(chunks) == 1 else
                                 seconds * _speak_chars(chunk) /
                                 sum(_speak_chars(c) for c in chunks), 3),
                "role": role,
                "subject": base["subject"],
                "basis": base["source"],
                "visual": _visual(base["subject"], size, mood, k, role,
                                  need_audio=(kind != "vo"), keywords=kw,
                                  desc=desc, action=base["action"], topic=base["topic"]),
                "asset": dict(seg.get("asset") or {}) if k == 0 else {},
                "deleted": False,
            })

    return {
        "sid": (doc.get("meta") or {}).get("id") or "",
        "mode": "rule",
        "version": 1,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "items": items,
        "stats": {
            "segments": n_segs,
            "shots": len(items),
            "with_asset": sum(1 for it in items if (it.get("asset") or {}).get("ref")),
        },
    }


def llm_ready() -> bool:
    """有没有配好分镜用的文本模型（服务商/地址/模型名/Key 都齐了）。"""
    try:
        import llm
        return llm.ready()
    except Exception:  # noqa: BLE001 配置读不出来就当没配
        return False


# ---------------------------------------------------------------- 大模型分镜
SIZE_KEYS = ["close", "medium_close", "medium", "wide", "empty"]
ACTION_KEYS = ["brew", "stretch", "scoop", "stir", "pack", "weigh",
               "raw_material", "origin", "process", "display", "unbox"]
SUBJECT_KEYS = ["product", "hand", "person", "environment", "package"]
MOOD_KEYS = ["appetite", "clean", "healing", "trust", "busy"]
MOTION_KEYS = ["static", "handheld", "push", "pull", "pan"]
TOPIC_KEYS = ["origin_story", "craft", "how_to", "compare", "feedback",
              "scene", "pain_point"]

ENUM_CN = {
    "shot_size": "close=特写（产品细节充满画面）/ medium_close=近景（半身、手部动作）/ "
                 "medium=中景（人物+环境）/ wide=全景（环境交代）/ empty=空镜（没人没主体，过渡用）",
    "action": "brew=冲泡 / stretch=拉丝 / scoop=挖粉 / stir=搅拌 / pack=包装封口 / "
              "weigh=称重 / raw_material=原料本体 / origin=产地环境 / process=加工过程 / "
              "display=手持展示 / unbox=开箱拆袋",
    "subject": "product=产品本体 / hand=手部 / person=人物 / environment=环境 / package=包装",
    "mood": "appetite=食欲 / clean=干净 / healing=治愈 / trust=可信 / busy=忙碌",
    "motion": "static=固定 / handheld=手持 / push=推近 / pull=拉远 / pan=摇移",
    "topic": "origin_story=产地溯源 / craft=古法工艺 / how_to=冲泡吃法 / compare=真假优劣 / "
             "feedback=用户反馈 / scene=场景种草 / pain_point=痛点直击",
}

SYS_PROMPT = """你是带货短视频的分镜师。用户给你一段已经录好的口播文稿，按配音段拆成拍摄镜头。

硬性要求：
1. 每段至少 1 个、最多 3 个镜头。段时长是固定的（配音已经录好），你只决定这一段拆几刀。
2. 一句话只对应一个镜头；镜头顺序要和台词顺序一致。
3. narration 照抄这段原文里对应的那几个字，一个字都不要改、不要漏、不要加标点以外的字。
   同一段里第 2、3 个镜头的 narration 接着往下抄，不要重复前面的。
4. description 写「怎么拍」：主体 + 动作 + 环境 + 光线，18~40 个汉字。
   必须是能实拍、或者能拿去生成视频的具体画面。
   不许写「展现品质」「突出优势」这类空话，不许写品牌口号，不许写字幕。
5. 同一条片子里，相邻镜头不要连续用同一个景别，也不要连续两个都是同一个动作。
6. 画面要贴着台词说的事：说藕田就拍荷塘采挖，说配料表就拍罐子背面，说四罐就四罐并排。
7. 只输出 JSON，不要解释，不要 markdown 代码块。

枚举只能从下面取值（写错会被丢弃）：
- shot_size：%s
- action（数组，可空）：%s
- subject：%s
- mood（数组）：%s
- motion：%s
- topic：%s""" % (ENUM_CN["shot_size"], ENUM_CN["action"], ENUM_CN["subject"],
                   ENUM_CN["mood"], ENUM_CN["motion"], ENUM_CN["topic"])

USER_TMPL = """片子信息：
- 商品：{product}
- 账号定位：{positioning}
- 全片 {n_seg} 段、约 {total:.1f} 秒，本批是第 {lo}~{hi} 段

素材库里现有的画面分类（写 description 时尽量落在这些能拍到的内容上）：
{pool}

本批段落（seg 是段号，必须原样回传；kind=vo 是口播，dialog 是画面对白，silent 是空镜）：
{segs}

按这个结构回 JSON：
{{"segments":[{{"seg":0,"shots":[{{"narration":"台词原文片段","description":"画面怎么拍",
"shot_size":"medium_close","action":["brew"],"subject":"hand","mood":["appetite"],
"motion":"static","topic":"how_to","keywords":["冲调","拉丝"]}}]}}]}}

只回 JSON。每个 seg 都要出现，顺序不变。"""


def _human_desc(text: str, subject: str) -> str:
    """挑出真正手写的描述。

    素材描述默认是按标签自动拼的（「藕粉成品 · 特写」），用「·」当分隔符，
    跟分类名、景别完全重复，喂给模型等于把同一句话说了两遍。
    所以只认不含「·」的——那是人自己敲的句子，才有画面信息。
    """
    t = (text or "").strip()
    if len(t) < 4 or "·" in t:
        return ""
    if t == subject:
        return ""
    return t[:40]


def _pool_hint(clips: list[dict] | None) -> str:
    """告诉模型素材库里到底有什么，免得它写出库里根本没有的画面。

    分类名必须来自素材本身，不能用代码里的标准类——用户自建的分类
    （「吃藕粉」「藕粉成品」）占了库里的绝大多数，之前按代码常量列举，
    模型只能看到「藕田 2 条、原料藕 1 条」，等于告诉它库里几乎没东西。
    """
    if not clips:
        return "（素材库未接入，按常识写实拍画面）"
    cnt: dict[str, int] = {}
    samples: dict[str, list[str]] = {}
    for c in clips:
        for s in (c.get("subjects") or []):
            if not s:
                continue
            cnt[s] = cnt.get(s, 0) + 1
            d = _human_desc(c.get("summary") or "", s)
            if d:
                bucket = samples.setdefault(s, [])
                if d not in bucket and len(bucket) < 2:
                    bucket.append(d)
    if not cnt:
        return "（素材库为空）"
    rows = sorted(cnt.items(), key=lambda x: -x[1])[:20]
    out = []
    for name, n in rows:
        line = f"{name}（{n} 条）"
        if samples.get(name):
            line += "：" + "；".join(samples[name])
        out.append("- " + line)
    return "\n".join(out)


def _seg_seconds(seg: dict) -> float:
    kind = str(seg.get("kind") or "vo")
    sec = float(seg.get("duration") or 0)
    if sec > 0:
        return sec
    return float(seg.get("dur_plan") or 0) if kind != "vo" else float(seg.get("est_duration") or 0)


def _pick(value, allowed: list[str], default: str) -> str:
    v = str(value or "").strip()
    return v if v in allowed else default


def _pick_list(value, allowed: list[str]) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(x).strip() for x in value if str(x).strip() in allowed]


def _llm_items_for_seg(seg_idx: int, seg: dict, segs: list[dict], raw: dict,
                       fallback: list[dict], smap: dict) -> list[dict]:
    """把模型给这一段的结果校验一遍，转成 plan item。不合格就用规则版的。"""
    text = (seg.get("text") or "").strip()
    kind = str(seg.get("kind") or "vo")
    seconds = _seg_seconds(seg)
    role = _role(seg_idx, len(segs), text)
    base_subject = (smap.get(seg_idx) or {}).get("subject") or _subject_of(seg)
    tags = SUBJECT_TAGS.get(base_subject) or SUBJECT_TAGS["其他素材"]

    shots = raw.get("shots") if isinstance(raw, dict) else None
    if not isinstance(shots, list) or not shots:
        return fallback

    shots = [s for s in shots if isinstance(s, dict)][:3]
    if not shots:
        return fallback

    # 台词：模型有时把同一句分给两个镜头，或者只回一句剩下的都留空。
    # 重复的直接退回规则版（那种分镜在剪辑台上没法用）；留空的按均分给时间。
    narrs = [str(s.get("narration") or "").strip() for s in shots]
    signs = [(_speak_chars(n) if n else 0) for n in narrs]
    filled = [i for i, n in enumerate(narrs) if n]
    if not filled:
        return fallback
    if len({narrs[i] for i in filled}) < len(filled):
        return fallback
    avg = sum(signs[i] for i in filled) / len(filled)
    weights = [signs[k] if narrs[k] else max(avg * 0.45, 1.0) for k in range(len(shots))]
    total_w = sum(weights) or 1

    out: list[dict] = []
    for k, s in enumerate(shots):
        desc = str(s.get("description") or "").strip()
        if len(desc) < 6:  # 描述太空，等于没写
            return fallback
        size = _pick(s.get("shot_size"), SIZE_KEYS, tags.get("size") or "medium")
        actions = _pick_list(s.get("action"), ACTION_KEYS) or list(tags.get("action") or [])
        subj = _pick(s.get("subject"), SUBJECT_KEYS, tags.get("subject") or "product")
        moods = _pick_list(s.get("mood"), MOOD_KEYS) or list(tags.get("mood") or ["clean"])
        motion = _pick(s.get("motion"), MOTION_KEYS, MOTION_SEQ[min(k, len(MOTION_SEQ) - 1)])
        topic = _pick(s.get("topic"), TOPIC_KEYS, tags.get("topic") or "scene")
        kws = [str(x).strip()[:8] for x in (s.get("keywords") or []) if str(x).strip()][:6]

        # 画面主体分类：先按描述+台词打分，打不出来就沿用规则版的分类
        cat = base_subject
        try:
            import matcher
            ranked = matcher.subject_scores({
                "narration": narrs[k] or text,
                "visual": {"description": desc, "match": {"keywords": kws}},
            })
            if ranked and ranked[0][1] > 0:
                cat = ranked[0][0]
        except Exception:  # noqa: BLE001 分类失败不影响出分镜
            pass

        out.append({
            "key": f"seg{seg_idx}-{k}",
            "segment": seg_idx,
            "in_seg": k,
            "narration": narrs[k],
            "weight": weights[k],
            "seconds": round(seconds * weights[k] / total_w, 3),
            "role": role,
            "subject": cat,
            "basis": "AI 写的",
            "visual": {
                "description": desc[:120],
                "shot_size": size,
                "match": {
                    "asset_type": "broll",
                    "action": actions,
                    "subject": subj,
                    "mood": moods,
                    "motion": motion,
                    "topic": topic,
                    "keywords": kws,
                },
                "tags": [],
                "overlay_text": "",
                "need_audio": kind != "vo",
            },
            "asset": dict(seg.get("asset") or {}) if k == 0 else {},
            "deleted": False,
        })

    # 不到 0.7 秒的镜头剪辑台上切不出来，直接丢掉；段上的素材要挪给剩下第一个
    if len(out) > 1:
        keep = [x for x in out if x["seconds"] >= 0.7]
        if keep:
            first_asset = next((x["asset"] for x in out if (x.get("asset") or {}).get("ref")), {})
            if first_asset and not (keep[0].get("asset") or {}).get("ref"):
                keep[0]["asset"] = first_asset
            total = sum(x["weight"] for x in keep) or 1
            for i, x in enumerate(keep):
                x["key"] = f"seg{seg_idx}-{i}"
                x["in_seg"] = i
                x["seconds"] = round(seconds * x["weight"] / total, 3)
            out = keep
    return out


def plan_llm(doc: dict, opts: dict | None = None, clips: list[dict] | None = None,
             batch: int = 10) -> dict:
    """交给文本大模型写画面描述。规则版做兜底：模型漏掉的段、写坏的镜头都退回规则。"""
    import llm

    if not llm.ready():
        raise llm.LLMError("还没配分镜用的文本模型，先去设置页填 Key")

    opts = opts or {}
    segs = (doc.get("audio") or {}).get("segments") or []
    if not segs:
        raise llm.LLMError("还没有配音段，先拆段再出分镜")

    base = plan_rules(doc, clips)
    smap = _subject_map(doc, clips)
    base_by_seg: dict[int, list[dict]] = {}
    for it in base["items"]:
        base_by_seg.setdefault(int(it["segment"]), []).append(it)

    meta = doc.get("meta") or {}
    product = {"oufen": "藕粉（江苏宝应纯藕粉）", "tianma": "天麻"}.get(
        str(meta.get("product") or ""), "食品")
    positioning = str(opts.get("positioning") or meta.get("positioning")
                      or "家庭食补粉类，卖点是真的原料、真的工艺、算下来一天不到一块钱")
    pool = _pool_hint(clips)

    groups: dict[int, list[dict]] = {}
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    elapsed = 0.0
    model_name = ""
    fails: list[str] = []

    step = max(4, min(int(batch or 10), 20))
    for lo in range(0, len(segs), step):
        hi = min(lo + step, len(segs))
        lines = []
        for i in range(lo, hi):
            seg = segs[i]
            kind = str(seg.get("kind") or "vo")
            guess = (smap.get(i) or {}).get("subject") or _subject_of(seg)
            lines.append(f"[seg={i}] kind={kind} 时长={_seg_seconds(seg):.2f}s "
                         f"分类参考={guess}\n台词：{(seg.get('text') or '').strip() or '（无台词）'}")
        user = USER_TMPL.format(product=product, positioning=positioning,
                                n_seg=len(segs), total=sum(_seg_seconds(s) for s in segs),
                                lo=lo + 1, hi=hi, pool=pool, segs="\n\n".join(lines))
        messages = [{"role": "system", "content": SYS_PROMPT},
                    {"role": "user", "content": user}]

        data: dict = {}
        last_err: Exception | None = None
        for attempt in range(2):
            try:
                data, info = llm.chat_json(messages)
                elapsed += float(info.get("elapsed") or 0)
                model_name = info.get("model") or model_name
                for k in usage:
                    usage[k] += int((info.get("usage") or {}).get(k) or 0)
                last_err = None
                break
            except llm.LLMError as e:
                last_err = e
                if e.status in (401, 402, 403, 404):
                    raise
                if attempt == 0:
                    messages = messages + [
                        {"role": "assistant", "content": getattr(e, "detail", "") or str(e)},
                        {"role": "user", "content": "上面的输出格式不对。只输出一个 JSON 对象，"
                                                    "不要任何解释和代码块标记。"}]
        if last_err is not None:
            fails.append(f"第 {lo + 1}~{hi} 段：{last_err}")
            continue

        rows = data.get("segments") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            fails.append(f"第 {lo + 1}~{hi} 段：返回里没有 segments")
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                idx = int(row.get("seg"))
            except (TypeError, ValueError):
                continue
            if not (lo <= idx < hi):
                continue
            groups[idx] = _llm_items_for_seg(idx, segs[idx], segs, row,
                                             base_by_seg.get(idx) or [], smap)

    # 按段顺序拼回来；模型没覆盖的段用规则版顶上
    items: list[dict] = []
    ai_segs = 0
    for i in range(len(segs)):
        got = groups.get(i)
        if got:
            ai_segs += 1
        else:
            got = base_by_seg.get(i) or []
            for it in got:
                it["basis"] = (it.get("basis") or "") + "·AI 没给，规则兜底"
        items.extend(got)

    plan = {
        "sid": (doc.get("meta") or {}).get("id") or "",
        "mode": "llm",
        "version": 1,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "items": items,
        "llm": {
            "model": model_name,
            "elapsed": round(elapsed, 2),
            "usage": usage,
            "ai_segments": ai_segs,
            "total_segments": len(segs),
            "errors": fails,
        },
        "stats": {
            "segments": len(segs),
            "shots": len(items),
            "with_asset": sum(1 for it in items if (it.get("asset") or {}).get("ref")),
        },
    }
    if not groups:
        # 一段都没成功：直接抛，别让用户以为出的是 AI 版
        raise llm.LLMError("模型这次没给出可用的分镜",
                           "；".join(fails)[:400])
    return plan


def apply_plan(doc: dict, plan: dict) -> dict:
    """把草稿写进 doc.shots，并重排时间轴。返回写入统计。"""
    import worker

    segs = (doc.get("audio") or {}).get("segments") or []
    kept: list[dict] = []
    by_seg: dict[int, list[dict]] = {}
    for it in plan.get("items") or []:
        if it.get("deleted"):
            continue
        by_seg.setdefault(int(it.get("segment") or 0), []).append(it)

    # 一段都没留下镜头的，补一个兜底的，否则那段音频会没有画面
    for i, seg in enumerate(segs):
        if by_seg.get(i):
            continue
        by_seg[i] = [{
            "key": f"seg{i}-0",
            "segment": i,
            "narration": seg.get("text") or "",
            "weight": _speak_chars(seg.get("text") or ""),
            "role": _role(i, len(segs), seg.get("text") or ""),
            "visual": _visual("其他素材", "medium", "clean", 0, "body",
                              need_audio=str(seg.get("kind") or "vo") != "vo", keywords=[]),
            "asset": dict(seg.get("asset") or {}),
        }]

    n = 0
    with_asset = 0
    for i in sorted(by_seg):
        for it in by_seg[i]:
            n += 1
            asset = dict(it.get("asset") or {})
            if asset.get("ref"):
                with_asset += 1
            visual = dict(it.get("visual") or {})
            visual.setdefault("match", {})
            kept.append({
                "id": f"S{n:02d}",
                "segment": i,
                "weight": max(float(it.get("weight") or 1), 0.01),
                "start": 0.0,
                "end": 0.0,
                "duration": 0.0,
                "role": it.get("role") or "body",
                "narration": it.get("narration") or "",
                "visual": visual,
                "asset": asset,
            })

    doc["shots"] = kept
    worker.recompute_timeline(doc)
    return {"shots": len(kept), "with_asset": with_asset}
