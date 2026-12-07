"""配音完成后，按镜头文案从素材库里自动挑候选片段。

设计约束（来自实际数据）：
- 素材库目前只有「主体分类」一轴有值（12 类 / 1178 条），景别、运镜、氛围、
  可用位置四轴是空的。所以这里只能保证「挑对类别」，同类里挑哪一条靠
  「时长刚好 + 不重复用同一条原片」这类轮换规则。
- 素材平均 2.5 秒，镜头普遍 3-5 秒，所以大量镜头会「时长不足」。这里不硬凑：
  够长就 ready，不够就 short 并把差多少算出来，让用户决定补第二条还是慢放。
- 本模块只产出建议（候选清单），不写 doc.shots[].asset。用户点「应用」才落库。
"""
from __future__ import annotations

import re
import time
from typing import Any

from subjectlib import NAME_WEIGHT, SEED_CUES

# 词表已经搬进 subject_profiles 表（按 tag_id 存），这里只留一份种子给老调用和
# 首次建档案用。真正打分走 _profiles()，不要再用这个常量当规则源。
SUBJECT_RULES = SEED_CUES

# 字段权重：关键词是人工提炼的，最可信；描述比口播更接近画面
FIELD_WEIGHTS = {"description": 1.0, "narration": 0.8, "keywords": 1.2}

# 镜头角色提示：给特定角色偏好的分类加一点分，纠正「木桌→桌面空镜」这类误判
ROLE_HINT: dict[str, dict[str, float]] = {
    "hook": {"冲泡错误": 1.0, "假藕粉添加剂": 0.8},
    "cta": {"藕粉成品羹": 1.6, "桌面空镜": 0.4},
    "proof": {"藕粉成品羹": 0.6, "藕粉片细节": 0.5, "原料藕": 0.5, "藕田": 0.4},
    "solution": {"藕粉冲调": 0.8},
}

MAX_CLIP_SECONDS = 60.0   # 超过这个长度的是「整条原片没切」的素材，不进自动匹配
SOURCE_REUSE_PENALTY = 0.30   # 同一条原片已经用过的扣分（每次，越用越贵）
# 同一条原片的上限不再卡 1 次：一条 40 秒原片切出五六段，本来就是不同时间段，
# 一刀只给一个镜头用等于把素材量砍到 1/N。现在放到 3 次，靠两道软约束防重复：
#   1) 每多用一次扣 0.30 分（够长的候选里自然往后排）
#   2) 紧挨着的上一个镜头如果用的也是这条原片，重罚 1.6 分——观众最容易发现"刚才那个又来了"
MAX_SOURCE_REUSE = 3
ADJACENT_SOURCE_PENALTY = 1.6
ALTS = 2                  # 除主候选外再给几个备选

# ---------------------------------------------------------------- 结构化标签打分
# 关键词是从口播文案里提炼的，碰上「分镜描述」这种书面语常常一个都不命中
#（「中年女性站在厨房柜前」里没有任何词表里的词）。所以镜头如果带了
# action / topic / subject 这几轴受控标签，就按它们补一份分。
# 权重比关键词轻（TAG_WEIGHT），有明确关键词时仍然听关键词的。
TAG_WEIGHT = 0.75

ACTION_SUBJECT: dict[str, dict[str, float]] = {
    "brew": {"藕粉冲调": 1.5, "藕粉成品羹": 0.3},
    "stir": {"藕粉冲调": 1.2},
    "stretch": {"藕粉成品羹": 1.6},
    "scoop": {"藕粉成品羹": 0.9, "原料藕": 0.5},
    "pack": {"工厂车间": 1.0, "藕粉成品羹": 0.3},
    "weigh": {"原料藕": 1.2},
    "raw_material": {"原料藕": 1.5},
    "origin": {"藕田": 1.5, "原料藕": 0.4},
    "process": {"工厂车间": 1.0, "藕粉片细节": 0.9},
    "display": {"藕粉成品羹": 0.7, "桌面空镜": 0.4},
    # 开箱/举着罐子说话 ≠ 假货。库里「假藕粉添加剂」拍的是别人的药铺和杂粮店，
    # 不能因为镜头里有"罐子"就往那儿送（这曾让连续 8 个镜头变成别人的店）。
    "unbox": {"桌面空镜": 0.5, "藕粉成品羹": 0.3},
}

TOPIC_SUBJECT: dict[str, dict[str, float]] = {
    "origin_story": {"藕田": 1.0, "原料藕": 0.5},
    "craft": {"工厂车间": 0.8, "藕粉片细节": 0.7},
    "how_to": {"藕粉冲调": 1.0, "藕粉成品羹": 0.5},
    # 「对比」本身不指向假货：可能是拿真货对比，也可能是在揭穿假货。
    # 交给下面的假货闸门按文案措辞判断，这里只给中性的产品画面。
    "compare": {"藕粉成品羹": 0.5, "桌面空镜": 0.3},
    "feedback": {"藕粉成品羹": 0.5},
    "pain_point": {"冲泡错误": 0.7},
}

SUBJECT_HINT_TAG: dict[str, dict[str, float]] = {
    "product": {"藕粉成品羹": 0.4},
    "hand": {"藕粉冲调": 0.3, "藕粉成品羹": 0.2},
    "person": {"桌面空镜": -0.2},
    "environment": {"藕田": 0.3, "工厂车间": 0.2},
    "package": {"桌面空镜": 0.3, "藕粉成品羹": 0.2},
}

# ---------------------------------------------------------------- 假货闸门（硬约束）
# 素材库里「假藕粉添加剂」这 84 条，拍的是别人的药铺、五谷杂粮店、中医馆。
# 一旦配到「这第一种就是纯藕粉」这种正面句子上，观众一眼看出"这不是你家店"，
# 整条片的可信度就没了。所以这个分类不许被标签顺带带出来，
# 必须文案自己明确在讲假货，才放行。
FAKE_CUES = (
    "假", "掺", "淀粉", "木薯", "添加剂", "配料表", "香精", "色素", "勾兑",
    "不是纯", "不纯", "超市", "货架", "几十块", "几块钱", "便宜", "劣质",
    "市面上", "八罐", "十罐", "忽悠", "坑", "上当",
)
REAL_CUES = (
    "咱家", "我们家", "我家", "自家", "纯藕粉", "真藕粉", "真的", "宝应",
    "九孔", "老红藕", "老师傅", "手工", "不出粉", "刚挖", "咱们",
)


def fake_allowed(text: str) -> bool:
    """这句话有没有资格用「假货」画面。

    正面句（出现"咱家/纯藕粉/真的/宝应"等）默认不给，
    除非它同一句里确实在揭穿假货（"假""掺""淀粉""配料表"）。
    """
    if any(w in text for w in REAL_CUES):
        return any(w in text for w in ("假", "掺", "淀粉", "添加剂", "配料表"))
    return any(w in text for w in FAKE_CUES)


# 说自家真货的句子，画面该落在"东西本身"上。给得很轻，
# 只在本来就有别的线索时当助推，不会把整段硬拉过去。
REAL_BOOST: dict[str, float] = {
    "藕粉成品羹": 0.5, "藕粉冲调": 0.45, "藕粉片细节": 0.25,
    "原料藕": 0.3, "藕田": 0.3,
}

# 「桌面空镜」的触发词太泛（桌面 / 台面 / 空镜），几乎每段描述都会带一个，
# 容易把所有镜头都吸进去。给它整体打个折，只在真的没有别的主体时才选中。
CATEGORY_BIAS = {"桌面空镜": 0.5}


# ---------------------------------------------------------------- 打分
def _profiles() -> list[dict]:
    """读分类档案（库里的 subject_profiles，按 tag_id 挂）。

    库读不出来就退回种子词表，不能让配素材整个挂掉。
    """
    try:
        import subjectlib
        got = subjectlib.load()
        if got:
            return got
    except Exception:  # noqa: BLE001
        pass
    return [{"id": "", "name": n, "cues": list(c), "weight": 1.0, "note": ""}
            for n, c in SEED_CUES.items()]


def subject_scores(shot: dict, extra_subjects: list[str] | None = None,
                   profiles: list[dict] | None = None) -> list[tuple[str, float, list[str]]]:
    """算这个镜头对每个主体分类的得分，返回从高到低 [(分类名, 分, 命中)]。

    分类和词表都来自库，不再写死在代码里：
    - 词表命中按字段权重累加（description 1.0 / narration 0.8 / keywords 1.2）；
    - 分类名本身命中给 NAME_WEIGHT，比任何同义词都硬——用户新建的分类因此天然可用；
    - 动作/主题/主体这几轴受控标签再补一份，但同义标签取最大值而不是相加
      （origin 和 origin_story 说的是同一件事，相加等于同一条证据算两遍）。

    返回值第一项仍是分类名，前端和老调用点不用改；id 在 match_doc 里补。
    """
    profs = profiles if profiles is not None else _profiles()
    if extra_subjects:
        have = {p.get("name") for p in profs}
        profs = list(profs) + [{"id": "", "name": n, "cues": [], "weight": 1.0}
                               for n in extra_subjects if n and n not in have]
    v = shot.get("visual")
    if not isinstance(v, dict):   # 老工程里 visual 是纯字符串
        v = {"description": str(v or "")}
    m = v.get("match") or {}
    if not isinstance(m, dict):
        m = {}
    fields = {
        "description": str(v.get("description") or ""),
        "narration": str(shot.get("narration") or ""),
        "keywords": " ".join(str(x) for x in (m.get("keywords") or [])),
    }
    role = (shot.get("role") or "").strip()
    hint = ROLE_HINT.get(role) or {}

    # 整句合起来判一次：是在讲自家真货，还是在揭穿假货
    text_all = " ".join(x for x in fields.values() if x)
    gate_ok = fake_allowed(text_all)
    real = any(w in text_all for w in REAL_CUES)

    out = []
    for p in profs:
        subj = str(p.get("name") or "")
        if not subj:
            continue
        # 闸门：文案没在讲假货，就不许用假货画面（哪怕标签里有 compare / package）
        if subj == "假藕粉添加剂" and not gate_ok:
            continue
        cues = [str(x) for x in (p.get("cues") or []) if str(x).strip()]
        raw = 0.0
        hits: list[str] = []
        for field, w in FIELD_WEIGHTS.items():
            text = fields.get(field) or ""
            if not text:
                continue
            for kw in cues:
                if kw and kw in text:
                    raw += w
                    hits.append(kw)
        # 类名本身就是最精确的触发词：用户新建「吃藕粉」，文案提到就该命中，
        # 不用先补词表。已经写在词表里的不重复计分。
        if subj in text_all and subj not in cues:
            raw += NAME_WEIGHT
            hits.append("类名:" + subj)
        # 强调自家真货的句子，给"真东西"的画面加分（但不硬塞，权重很轻）
        if real and subj in REAL_BOOST:
            raw += REAL_BOOST[subj]

        # 结构化标签补分：同一分类被多个标签指向时取最强的那个，不叠乘
        tag_best, tag_hits = 0.0, []
        for a in m.get("action") or []:
            val = (ACTION_SUBJECT.get(str(a)) or {}).get(subj, 0.0)
            if val:
                tag_best = max(tag_best, val)
                tag_hits.append("动作:" + str(a))
        tp = m.get("topic")
        if tp:
            val = (TOPIC_SUBJECT.get(str(tp)) or {}).get(subj, 0.0)
            if val:
                tag_best = max(tag_best, val)
                tag_hits.append("主题:" + str(tp))
        sj = m.get("subject")
        if sj:
            val = (SUBJECT_HINT_TAG.get(str(sj)) or {}).get(subj, 0.0)
            if val:
                tag_best = max(tag_best, val)
                tag_hits.append("主体:" + str(sj))
        if tag_best:
            raw += tag_best * TAG_WEIGHT
            hits += tag_hits
        # 角色提示只在本来就有线索时纠偏；一点线索都没有就别硬安一个分类
        if raw > 0:
            raw += hint.get(subj, 0.0)
            raw *= CATEGORY_BIAS.get(subj, 1.0)
            raw *= float(p.get("weight") or 1.0)
        if raw > 0:
            out.append((subj, round(raw, 2), sorted(set(hits))))
    out.sort(key=lambda x: -x[1])
    return out


def _shot_desc(shot: dict) -> str:
    v = shot.get("visual")
    if isinstance(v, dict):
        return str(v.get("description") or "")
    return str(v or "")


def _duration_fit(dur: float, target: float) -> float:
    """时长贴合度：刚够最好，太长浪费，不够按覆盖率打折。"""
    if target <= 0:
        return 0.5
    if dur < target:
        cover = dur / target
        return round(max(0.05, 0.62 * cover), 3)     # 差得越多分越低，但仍有基础分
    ratio = dur / target
    if ratio <= 1.5:
        return 1.0
    if ratio <= 2.5:
        return 0.88
    if ratio <= 4.0:
        return 0.7
    return 0.5


_PUNCT = re.compile(r"[\s，。、；：！？…·—\-–_/\\()（）\[\]【】\"'“”‘’]+")


def _grams(text: str) -> set[str]:
    """中文二元词。不引第三方分词，两条短句之间够用了。"""
    t = _PUNCT.sub("", str(text or ""))
    return {t[i:i + 2] for i in range(len(t) - 1)}


def _desc_bonus(shot_text: str, clip: dict) -> float:
    """素材描述跟这只镜头的文案有多贴。

    以前同一分类里只按时长挑，写没写描述完全没区别。现在描述里和镜头文案重合的
    二元词越多分越高，最多 0.35——不会盖过「够长」这个硬条件，只在同样够长时
    决定先给谁。按标签自动拼的描述（带「·」）信息量低，打折使用。
    """
    desc = str(clip.get("summary") or "").strip()
    if not desc:
        desc = str(clip.get("name") or "").strip()
    if not desc:
        return 0.0
    a, b = _grams(shot_text), _grams(desc)
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    ratio = inter / min(len(a), len(b))
    hand = "·" not in desc          # 手写的描述才带真实画面信息
    return round(min(0.35, ratio * 0.55) * (1.0 if hand else 0.45), 3)


def _clip_card(c: dict, score: float, target: float, shot_text: str = "") -> dict:
    dur = float(c.get("duration") or 0)
    bonus = _desc_bonus(shot_text, c)
    return {
        "clip_id": c["id"],
        "name": c.get("name") or "",
        "duration": round(dur, 2),
        "t_in": round(float(c.get("t_in") or 0), 2),
        "t_out": round(float(c.get("t_out") or 0), 2),
        "cover": c.get("cover") or "",
        "source_id": c.get("source_id") or "",
        "source_name": c.get("source_name") or "",
        "subject": (c.get("subjects") or [""])[0],
        "score": round(score + bonus, 3),
        "text_bonus": bonus,
        "enough": dur + 1e-6 >= target,
        "short_by": round(max(0.0, target - dur), 2),
    }


# ---------------------------------------------------------------- 匹配单位
def _seg_seconds(seg: dict) -> float:
    """这一段落多少秒：有真实配音用真实值，不配音的用计划时长。"""
    real = float(seg.get("duration") or 0)
    if real > 0:
        return real
    if str(seg.get("kind") or "vo") != "vo":
        return float(seg.get("dur_plan") or 0)
    return float(seg.get("est_duration") or 0)


def match_units(doc: dict) -> tuple[list[dict], str]:
    """这次按什么配：已经有分镜就按镜头，还没出分镜就按配音段（一段一个画面）。

    用户当前流程是「文案 → 拆段 → 配音 → 配素材 → AI 出分镜」，
    所以绝大多数时候 doc.shots 是空的，必须能直接用 audio.segments 当匹配单位，
    否则一跑就是 0 个镜头。
    """
    shots = doc.get("shots") or []
    if shots:
        return shots, "shots"
    segs = (doc.get("audio") or {}).get("segments") or doc.get("segments") or []
    units = []
    for i, s in enumerate(segs):
        kind = str(s.get("kind") or "vo")
        units.append({
            "id": f"SG{i + 1:02d}",
            "segment": i,
            "kind": kind,
            "narration": s.get("text") or "",
            "duration": round(_seg_seconds(s), 3),
            "role": "",
            # 没拆镜也能在段上写一句画面描述：有它就跟镜头一样按描述配，
            # 没写才退化成只看台词
            "visual": s.get("visual") if isinstance(s.get("visual"), dict) else {},
        })
    return units, "segments"


# ---------------------------------------------------------------- 主流程
def match_doc(doc: dict, clips: list[dict], *, category_id: str = "",
              keep: dict | None = None) -> dict:
    """给每个镜头产出候选清单。

    keep: 上一版计划里用户已经手动挑过的镜头 {shot_id: {clip_id,...}}，
          重算时保留，不被自动结果覆盖。
    """
    keep = keep or {}
    profiles = _profiles()
    by_name = {p["name"]: p["id"] for p in profiles if p.get("name")}
    name_of = {p["id"]: p["name"] for p in profiles if p.get("id")}
    pool: dict[str, list[dict]] = {}          # 键是 tag_id：分类改名不影响这里
    usable_all: list[dict] = []
    skipped_long = 0
    for c in clips:
        dur = float(c.get("duration") or 0)
        if dur <= 0.2:
            continue
        if dur > MAX_CLIP_SECONDS:
            skipped_long += 1
            continue
        usable_all.append(c)
        ids = [x for x in (c.get("subject_ids") or []) if x]
        if not ids:   # 老调用没带 id 的，按名字回查一次
            ids = [by_name.get(s) for s in (c.get("subjects") or [])]
        for tid in {x for x in ids if x}:
            pool.setdefault(tid, []).append(c)

    # 每个分类按「时长降序」预备好，挑的时候好拿最长的兜底
    for s in pool:
        pool[s].sort(key=lambda c: -(c.get("duration") or 0))
    # 口播里完全找不到画面线索时，从全库里按「够长」兜底
    usable_all.sort(key=lambda c: -(c.get("duration") or 0))

    units, unit_mode = match_units(doc)
    # 分类和词表全部来自库：库里有什么类就能配什么类，新建的分类不用改代码
    ranked_all = [subject_scores(u, profiles=profiles) for u in units]

    used_sources: dict[str, int] = {}
    used_clips: set[str] = set()
    prev_source = ""      # 上一个镜头用的原片：紧挨着重复最刺眼，单独重罚
    items: list[dict] = []
    stat = {"shots": 0, "ready": 0, "short": 0, "none": 0, "filled": 0, "weak": 0}

    for idx, shot in enumerate(units):
        stat["shots"] += 1
        target = round(float(shot.get("duration") or 0), 3)
        ranked = ranked_all[idx]
        subject, raw, hits = (ranked[0] if ranked else ("", 0.0, []))

        # AI 读过文案判出来的分类（visual.ai_subject）：有货就直接用它。
        # 模型是看着"这段在讲什么"判的，比词表里碰巧撞上的词准；没货就照旧往下走，
        # 后面「首选类没货→按分数退」的逻辑会接手。
        _v = shot.get("visual") if isinstance(shot.get("visual"), dict) else {}
        ai_subj = str(_v.get("ai_subject") or "").strip()
        if ai_subj and ai_subj in by_name and pool.get(by_name[ai_subj]):
            subject = ai_subj
            raw = max(float(raw or 0.0), 1.05)
            hits = list(hits or []) + ["AI判读:" + ai_subj]
            ranked = [(ai_subj, raw, hits)] + [x for x in ranked if x[0] != ai_subj]
        # 这一段口播没提画面，就看相邻段在讲什么：一条片子里的画面主题是连续的
        inherited = ""
        if not ranked:
            for step in (1, 2):
                for j in (idx - step, idx + step):
                    if 0 <= j < len(units) and ranked_all[j]:
                        inherited = ranked_all[j][0][0]
                        break
                if inherited:
                    break

        item = {
            "shot_id": shot.get("id") or f"S{idx + 1:02d}",
            "seg_index": shot.get("segment", idx),
            "kind": shot.get("kind") or "",
            "index": idx,
            "segment": shot.get("segment"),
            "role": shot.get("role") or "",
            "narration": shot.get("narration") or "",
            "description": _shot_desc(shot),
            "target": target,
            "subject": subject or inherited,
            "subject_id": by_name.get(subject or inherited) or "",
            "subject_score": raw,
            "why": ("命中 " + " / ".join(hits[:5])) if hits else (
                f"口播没提画面，沿用邻近镜头主题「{inherited}」" if inherited
                else "口播里没有画面线索"),
            "alts_subject": [{"name": n, "score": s} for n, s, _ in ranked[1:3]],
            "status": "none",
            "best": None,
            "fill": None,
            "alts": [],
            "need": 0.0,
            "stock": len(pool.get(by_name.get(subject or inherited) or "") or []),
            "keep": False,
            "note": "",
        }

        # 用户已经手动挑过的，原样保留（只覆盖「选择结果」，静态信息用当前 doc 的）
        kept = keep.get(item["shot_id"])
        if kept:
            for k in ("status", "best", "fill", "alts", "need", "note", "pick_source"):
                if k in kept:
                    item[k] = kept[k]
            item["keep"] = True
            # 段时长改过以后，保留的那条素材「够不够」要按新目标重算
            b = item.get("best")
            if b:
                bd = float(b.get("duration") or 0)
                b["enough"] = bd + 1e-6 >= target
                b["short_by"] = round(max(0.0, target - bd), 2)
            st = item.get("status") or "ready"
            stat[st if st in ("ready", "short", "none", "filled", "weak") else "ready"] += 1
            prev_source = (item.get("best") or {}).get("source_id") or ""
            items.append(item)
            continue

        subj_id = item["subject_id"]
        subj_name = item["subject"]
        shot_text = f"{item['description']} {item['narration']}"

        def _cands_for(tid: str) -> list[dict]:
            got: list[dict] = []
            for c in (pool.get(tid) or ([] if tid else usable_all)):
                if c["id"] in used_clips:
                    continue
                src = c.get("source_id") or ""
                # 同一条原片切出来的片段画面几乎一样，用够次数就别再用了
                if used_sources.get(src, 0) >= MAX_SOURCE_REUSE:
                    continue
                dur = float(c.get("duration") or 0)
                s = _duration_fit(dur, target) - SOURCE_REUSE_PENALTY * used_sources.get(src, 0)
                # 紧接上一个镜头还用同一条原片：画面几乎连着，重罚让它排到最后
                if src and src == prev_source:
                    s -= ADJACENT_SOURCE_PENALTY
                got.append(_clip_card(c, s, target, shot_text))
            # 够长的优先 → 分高的优先 → 时长最贴近目标的优先（别拿 6 秒去填 3 秒）
            got.sort(key=lambda x: (not x["enough"], -x["score"], abs(x["duration"] - target)))
            return got

        cands = _cands_for(subj_id)

        # 首选分类没可用素材（这一类库里 0 条，或者都被前面的镜头用完了），
        # 就按打分往下找第一个有货的类。不写「A 退化成 B」的映射表：
        # 库存一变、分类一增删，这里自动跟着变。差太远（不到首选分的 45%）就不硬凑。
        if not cands and subj_id and len(ranked) > 1:
            floor = max(0.0, (item.get("subject_score") or 0.0) * 0.45)
            for nm, sc, _h in ranked[1:]:
                tid = by_name.get(nm)
                if not tid or not pool.get(tid) or sc < floor:
                    continue
                trial = _cands_for(tid)
                if not trial:
                    continue
                cands = trial
                item["intent_subject"] = subj_name
                item["subject"] = nm
                item["used_subject"] = nm
                item["used_subject_id"] = tid
                item["note"] = (f"「{subj_name}」这类没有可用素材，"
                                f"退到相近的「{nm}」（{sc:g} 分）")
                subj_id, subj_name = tid, nm
                break

        if not cands:
            item["status"] = "none"
            raw_pool = pool.get(subj_id) or []
            used_n = sum(1 for c in raw_pool if c["id"] in used_clips)
            src_left = [c for c in raw_pool if c["id"] not in used_clips]
            src_blocked = sum(1 for c in src_left
                              if used_sources.get(c.get("source_id") or "", 0) >= MAX_SOURCE_REUSE)
            if not subj_name:
                item["note"] = "文案里找不到能对上素材分类的线索"
            elif not raw_pool:
                item["note"] = f"「{subj_name}」这一类库里一条素材都没有"
            elif used_n >= len(raw_pool):
                item["note"] = f"「{subj_name}」的 {len(raw_pool)} 条已经被前面的镜头用完了"
            elif src_blocked >= len(src_left):
                item["note"] = (f"「{subj_name}」剩下的 {len(src_left)} 条都来自用过的原片"
                                f"（同一原片最多给 {MAX_SOURCE_REUSE} 个镜头）")
            else:
                item["note"] = f"「{subj_name}」这一类没有可用素材"
            stat["none"] += 1
            items.append(item)
            continue

        best = cands[0]
        item["best"] = best
        item["alts"] = cands[1:1 + ALTS]

        # 没有画面线索、靠全库兜底挑出来的，标成 weak：能看，但别当准的
        generic = (not hits) and (not inherited)
        if generic:
            item["note"] = "口播没提画面，这是库里的通用素材，建议手动换或让 AI 出画面"

        if best["enough"]:
            item["status"] = "weak" if generic else "ready"
            stat[item["status"]] += 1
        else:
            item["status"] = "short"
            item["need"] = best["short_by"]
            stat["short"] += 1
            # 顺手给一条补足的建议（同类里够长的，或者最长的）
            for c in (pool.get(subj_id) or ([] if subj_id else usable_all)):
                if c["id"] == best["clip_id"] or c["id"] in used_clips:
                    continue
                if float(c.get("duration") or 0) >= item["need"]:
                    item["fill"] = _clip_card(c, _duration_fit(float(c["duration"]), item["need"]),
                                              item["need"], shot_text)
                    break

        used_clips.add(best["clip_id"])
        used_sources[best["source_id"]] = used_sources.get(best["source_id"], 0) + 1
        prev_source = best["source_id"]

        # 不配音的段（画面对白 / 空镜）真正的画面要靠 AI 生成，库里这条只是垫底
        if item.get("kind") in ("dialog", "silent"):
            item["note"] = "这段不配音，画面通常由 AI 生成，库里这条只是垫底"

        items.append(item)

    # 库里各分类的存货情况，给 UI 提示「这一类本身就不够」。pool 的键是 tag_id，
    # 这里换回名字，前端不用改。
    stock = {}
    for tid, lst in pool.items():
        stock[name_of.get(tid) or tid] = {
            "total": len(lst),
            "long_enough_3s": sum(1 for c in lst if (c.get("duration") or 0) >= 3),
        }

    return {
        "sid": (doc.get("meta") or {}).get("id") or "",
        "version": 3,
        "unit": unit_mode,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "scope": {"category_id": category_id, "pool": len(clips),
                  "usable": len(usable_all),
                  "skipped_long": skipped_long},
        "stats": stat,
        "stock": stock,
        "items": items,
    }
