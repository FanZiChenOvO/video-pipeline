"""主体分类档案：怎么从文案认出「这一类画面」。

以前这套词表写死在 matcher.SUBJECT_RULES 里，靠分类名相等跟素材库对齐：
库里改名就断、新建分类就是空词表（永远 0 分）、代码里的类名在库里没有就悬空。
现在档案存在 subject_profiles 表里、挂在 tags.id 上，名字只负责显示。

三条规则：
- 分类名本身就是最精确的触发词。用户新建「吃藕粉」，文案里出现这四个字就该命中，
  不用回来改代码，也不用先补词表。
- 种子词表只在第一次建档案时灌一次，之后以库里的为准，界面上改了不会被覆盖。
- 库里没有同名标签的种子（比如代码里的「藕粉成品羹」），按包含关系唯一时自动挂到
  最接近的标签上，note 里记来源，方便以后认领或改掉；有歧义就只在诊断里报出来。
"""
from __future__ import annotations

import store

# 分类名命中的基础分。比词表里任何单个词都高（描述命中一个词才 1.0），
# 因为「吃藕粉」这四个字出现，比任何同义词都更确定要这一类画面。
NAME_WEIGHT = 1.8

# 首次建档案时灌进去的种子词表。改这里只影响还没建过档案的分类。
SEED_CUES: dict[str, list[str]] = {
    "冲泡错误": ["结块", "疙瘩", "白块", "硬块", "凉水浇", "冲失败", "失败", "倒掉",
                 "碗底", "坨", "夹生", "不化", "糊嘴", "搅不开", "一坨", "结成一团"],
    "假藕粉添加剂": ["木薯", "添加剂", "掺", "廉价", "三四十", "几十块", "配料表", "假藕粉",
                     "香精", "色素", "淀粉", "几块钱", "便宜", "超市货架", "翻看背面",
                     "不是纯", "勾兑"],
    "藕粉冲调": ["冲", "滚水", "开水", "沸水", "搅拌", "化开", "搅", "水壶", "冲泡",
                 "调", "凉水", "注水", "边冲边搅"],
    "藕粉成品羹": ["透明", "胶质", "拉丝", "筷子", "羹", "粘稠", "晶莹", "成品",
                   "喝一口", "口感", "顺滑", "挑起来", "透亮", "拉丝悬垂", "冒热气"],
    "藕粉片细节": ["削片", "刀削", "薄片", "刀贴", "刨", "片状", "刀口", "削下", "卷曲"],
    "原料藕": ["鲜藕", "藕身", "带泥", "原料", "藕节", "称重", "电子秤", "一百斤",
               "出粉", "斤鲜藕", "称量", "六斤粉"],
    "藕田": ["藕田", "挖藕", "荷塘", "泥里", "产地", "田里", "采挖", "宝应", "水塘", "荷塘"],
    "工厂车间": ["工厂", "车间", "流水线", "机器", "设备", "工人", "烘干", "磨粉",
                 "生产线", "包装线", "无菌", "车间里", "清洗", "去蒂", "晾晒", "晒干",
                 "太阳底下"],
    "失眠场景": ["失眠", "睡不着", "熬夜", "翻来覆去", "凌晨", "夜里醒", "睡不好"],
    "皮肤干燥": ["干燥", "起皮", "皮肤", "气色", "脸色", "补水", "养颜", "粗糙", "暗沉"],
    "桌面空镜": ["空镜", "木桌", "桌面", "背景板", "摆盘"],
    "其他素材": [],
}

_seeded = False
_diag: dict = {"seeded": [], "adopted": [], "orphans": []}


def _adopt(name: str, tags: list[dict]) -> dict | None:
    """种子名在库里找不到同名标签时，找一个能顶替的。

    「藕粉成品羹」在库里叫「藕粉成品」，只差一个字，属于同一个东西；
    但「原料藕」和「九孔藕」谁也不是谁，这种就不猜，交给人工。
    """
    cands = [t for t in tags if name in t["name"] or t["name"] in name]
    return cands[0] if len(cands) == 1 else None


def ensure_seeded() -> dict:
    """第一次跑时把种子词表灌进库。幂等：建过档案的分类一律跳过。"""
    global _seeded, _diag
    if _seeded:
        return _diag
    tags = store.list_tags("subject")
    have = store.subject_profiles()
    seeded, adopted, orphans = [], [], []
    for name, cues in SEED_CUES.items():
        exact = next((t for t in tags if t["name"] == name), None)
        target = exact or _adopt(name, tags)
        if not target:
            orphans.append(name)
            continue
        if target["id"] in have:
            continue
        note = "seed" if exact else f"seed:{name}"
        store.save_subject_profile(target["id"], cues=cues, note=note)
        (seeded if exact else adopted).append(
            name if exact else f"{name}→{target['name']}")
    _diag = {"seeded": seeded, "adopted": adopted, "orphans": orphans}
    _seeded = True
    return _diag


def load() -> list[dict]:
    """当前所有主体分类的档案，按素材库的排序。

    库里新加的分类没有档案也算一条（词表为空），靠 NAME_WEIGHT 的名字命中兜底，
    所以「新增分类要改代码」这件事从此不存在。
    """
    ensure_seeded()
    profs = store.subject_profiles()
    out = []
    for t in store.list_tags("subject"):
        p = profs.get(t["id"]) or {}
        out.append({
            "id": t["id"],
            "name": t["name"],
            "cues": list(p.get("cues") or []),
            "weight": float(p.get("weight") or 1.0),
            "note": p.get("note") or "",
            "n": int(t.get("n") or 0),
        })
    return out


def diagnosis() -> dict:
    """分类体检：哪些分类没有词表、哪些种子词表悬空。

    adopted 从档案的 note 推导（"seed:藕粉成品羹"），这样服务重启后也查得到，
    不依赖进程内的迁移记录。
    """
    ensure_seeded()
    profs = load()
    no_cues = [p["name"] for p in profs if not p["cues"]]
    empty = [p["name"] for p in profs if not p["n"]]
    adopted = [f"{p['note'].split(':', 1)[1]}→{p['name']}"
               for p in profs if p["note"].startswith("seed:")]
    return {
        "total": len(profs),
        "no_cues": no_cues,
        "empty_class": empty,
        "adopted": adopted,
        "orphans": _diag.get("orphans") or [],
    }


def save(tid: str, cues: list[str] | None = None, weight: float | None = None) -> None:
    """界面上改词表/权重走这里。改完不影响 tag 本身，也不动素材。"""
    store.save_subject_profile(tid, cues=cues, weight=weight)
