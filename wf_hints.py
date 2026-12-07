"""工作流适配提示（hints）：不改代码，也能把「怪」工作流接进来。

平台上的工作流由不同作者发布，参数名是节点号（node_700_audio），label 常常
只有「值」「切换」「文本内容」。`aishot` 有一套通用规则在猜：

  - 素材槽：看 value_type / media_type（image_input / audio_input / video_input），
    有几个就自动编成 image1..N / audio1..N / video1..N；
  - 槽位开关：同节点号的 `_enabled` 自动配给对应素材（node_924_image ↔ node_924_enabled）；
  - 提示词：label 含「提示词/描述/文本」，或默认值是 H3 那套 JSON 结构；
  - 时长：label 含「时长/秒」，或者叫「值」且默认值在 1~60 之间的浮点。

绝大多数工作流靠这些规则就能用。剩下三种情况只能人工判断，但**不用改代码**，
写进 `config/workflow_hints.json` 就行：

{
  "classify": {
    "lipsync": ["口播人像"],
    "ref": ["多素材"],
    "i2v": ["首帧驱动"],
    "t2v": ["纯文字"]
  },
  "workflows": {
    "wf_41e1fdf4608915780017": {
      "title": "文武双全（备注，只给人看）",
      "mode": "ref",
      "roles": { "node_702_value": "duration" },
      "label_roles": { "秒数B": "duration" },
      "ignore": ["node_999_value"]
    }
  }
}

`roles` 按参数名指定角色，`label_roles` 按 label 指定（只在该工作流内生效），
可选角色：prompt / duration / frames / ratio / quality / seed / switch / tech，
写 "slot" 表示"这是个素材槽、按 media_type 编号"。
`ignore` 里的参数不会出现在表单里（提交时也用默认值）。
"""
from __future__ import annotations

import json
from pathlib import Path

from paths import ROOT            # exe 同级，见 paths.py
PATH = ROOT / "config" / "workflow_hints.json"

# 可选角色，防止手写 JSON 时拼错单词导致"看起来生效了其实没有"
ROLES = {"prompt", "duration", "frames", "ratio", "quality", "seed",
         "switch", "tech", "slot", "audio1", "audio2", "audio3",
         "video1", "video2", "video3"}

_cache: dict = {"at": 0.0, "data": {}}


def load() -> dict:
    """读 hints（按 mtime 缓存）。文件不存在或写坏了都当空配置，不能拖垮弹窗。"""
    try:
        mtime = PATH.stat().st_mtime
    except OSError:
        return {}
    if _cache["data"] and _cache["at"] == mtime:
        return _cache["data"]
    try:
        data = json.loads(PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    _cache["at"] = mtime
    _cache["data"] = data
    return data


def classify_extra(text: str) -> str:
    """按 hints 里追加的关键词补一次分类，没命中返回空串。

    只补 aishot.classify() 原来认不出的那些词，命中顺序按 mode 的固定优先级，
    避免同一段文字同时命中两类时结果不稳定。
    """
    t = (text or "").lower()
    if not t:
        return ""
    table = load().get("classify") or {}
    for mode in ("lipsync", "ref", "i2v", "t2v"):
        for kw in table.get(mode) or []:
            if str(kw).lower() in t:
                return mode
    return ""


def mode_of(wid: str) -> str:
    """这个工作流被强制指定的分类（没写就空串）。"""
    wf = (load().get("workflows") or {}).get(wid) or {}
    mode = str(wf.get("mode") or "").strip()
    return mode


def apply(wid: str, fields: list[dict]) -> dict:
    """按 hints 覆盖参数角色，返回处理摘要（给体检工具和日志用）。

    - roles 按参数名，label_roles 按 label（都只在这个工作流内生效）
    - ignore 里的参数直接从表单里摘掉
    """
    wf = (load().get("workflows") or {}).get(wid) or {}
    roles = wf.get("roles") or {}
    labels = {str(k).strip(): v for k, v in (wf.get("label_roles") or {}).items()}
    ignore = set(wf.get("ignore") or [])
    out = {"ids": 0, "labels": 0, "ignored": 0, "unknown_role": []}

    keep: list[dict] = []
    for f in fields:
        name = f.get("name") or ""
        if name in ignore:
            out["ignored"] += 1
            continue
        role = ""
        if name in roles:
            role = str(roles[name] or "").strip()
            out["ids"] += 1
        else:
            lab = (f.get("label") or "").strip()
            if lab in labels:
                role = str(labels[lab] or "").strip()
                out["labels"] += 1
        if role:
            if role not in ROLES:
                out["unknown_role"].append(f"{name}:{role}")
            elif role == "slot":
                # 交回给通用规则：素材槽的编号由 media_type 决定
                f.pop("role", None)
            else:
                f["role"] = role
        keep.append(f)

    fields[:] = keep
    return out


def skeleton(wid: str, fields: list[dict]) -> str:
    """生成一段可以直接粘进 hints 的 JSON 骨架（体检工具用）。"""
    roles = {}
    for f in fields:
        # 只列"还没认出角色"的：已经认出来的（素材槽、enable、提示词、时长…）
        # 不需要人再写一遍，写多了反而容易被后来的改动带偏
        if f.get("role") or f.get("media_type"):
            continue
        roles[f.get("name") or ""] = ""
    obj = {"workflows": {wid: {"roles": roles}}}
    return json.dumps(obj, ensure_ascii=False, indent=2)
