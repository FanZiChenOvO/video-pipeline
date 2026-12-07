"""工作流参数清单（manifest）解析。

晨羽的工作流每个都不一样，输入参数由作者定义。这里把
editable_parameter_manifest 翻译成网页能直接渲染的表单描述，
并负责提交前把用户输入按 value_type 转成正确的 JSON 类型
（int 不能传字符串，否则执行引擎会拒）。
"""
from __future__ import annotations

from typing import Any

# value_type -> 媒体类型
FILE_TYPES = {
    "image_input": "image", "image": "image",
    "video_input": "video", "video": "video",
    "audio_input": "audio", "audio": "audio",
    "file_input": "file", "file": "file",
}
NUM_TYPES = {"int", "integer", "float", "number", "double"}
BOOL_TYPES = {"bool", "boolean"}

# 视频号竖屏固定用 9:16，凡是有宽高比参数的工作流都默认选它
PREFERRED_ASPECT = "9:16"


def normalize_options(raw: Any) -> list[dict]:
    """可选值既可能是字符串数组，也可能是 {label,value} 对象数组，统一成对象数组。"""
    out: list[dict] = []
    for o in raw or []:
        if isinstance(o, dict):
            v = o.get("value", o.get("label"))
            if v is None:
                continue
            out.append({"label": str(o.get("label", v)), "value": v})
        elif o is not None:
            out.append({"label": str(o), "value": o})
    return out


def is_aspect_field(name: str, label: str) -> bool:
    blob = f"{name or ''} {label or ''}".lower()
    if "aspect" in blob:
        return True
    return any(k in (label or "") for k in ("宽高比", "比例", "画幅"))


def pick_preferred(options: list[dict], prefer: str = PREFERRED_ASPECT):
    """在选项里挑出 9:16 那一项的 value；优先精确前缀匹配，再退化到 label 包含。"""
    for o in options:
        if str(o["value"]).startswith(prefer):
            return o["value"]
    for o in options:
        if prefer in str(o["label"]):
            return o["value"]
    return None


def field_kind(value_type: str | None) -> str:
    vt = (value_type or "").lower()
    if vt in FILE_TYPES:
        return "file"
    if vt in ("int", "integer"):
        return "int"
    if vt in ("float", "number", "double"):
        return "float"
    if vt in BOOL_TYPES:
        return "bool"
    return "string"


def media_type_of(value_type: str | None) -> str | None:
    return FILE_TYPES.get((value_type or "").lower())


def build_form_fields(manifest: list[dict]) -> list[dict]:
    """把参数清单转成前端表单字段数组。按 sort_order 排好。

    注意：可选值在参数的顶层 `options` 字段（不是 ui_schema 里），
    这里必须读顶层，否则下拉框会退化成文本框。
    """
    fields: list[dict] = []
    for p in sorted(manifest or [], key=lambda x: x.get("sort_order") or 9999):
        name = p.get("name")
        if not name:
            continue
        ui = p.get("ui_schema") or {}
        label = p.get("display_name") or p.get("label") or name
        options = normalize_options(p.get("options") or ui.get("options"))
        kind = field_kind(p.get("value_type"))
        control = "select" if options else kind
        default = p.get("default_value")

        # 宽高比统一默认 9:16（竖屏），覆盖作者给的 16:9
        if options and is_aspect_field(name, label):
            preferred = pick_preferred(options)
            if preferred is not None:
                default = preferred

        fields.append({
            "name": name,
            "label": label,
            "description": p.get("description") or "",
            "kind": kind,
            "value_type": p.get("value_type") or "string",
            "control": control,
            "options": options,
            "required": bool(p.get("required")),
            "default": default,
            "media_type": media_type_of(p.get("value_type")),
        })
    return fields


def coerce(field: dict, raw: Any) -> Any:
    """按字段类型把网页传来的值转成正确 JSON 类型。空值返回 None 表示省略。"""
    if raw is None:
        return None
    if isinstance(raw, str) and raw.strip() == "":
        return None
    kind = field.get("kind")
    if kind == "int":
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            raise ValueError(f"「{field.get('label')}」需要整数，收到 {raw!r}")
    if kind == "float":
        try:
            return float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"「{field.get('label')}」需要数字，收到 {raw!r}")
    if kind == "bool":
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    return raw


def build_inputs(fields: list[dict], values: dict[str, Any]) -> dict[str, Any]:
    """按 manifest 组装 inputs：只放声明过的参数，类型转好，空的可选参数直接省略。

    必填参数没传时，若有默认值就用默认值（宽高比这类统一默认 9:16），
    只有既没传又没默认值才报错。
    """
    inputs: dict[str, Any] = {}
    missing: list[str] = []
    for f in fields:
        name = f["name"]
        v = coerce(f, values.get(name))
        if v is None:
            if not f["required"]:
                continue
            d = f.get("default")
            if d is not None:
                inputs[name] = d
                continue
            missing.append(f["label"])
            continue
        inputs[name] = v
    if missing:
        raise ValueError("缺少必填参数：" + "、".join("「%s」" % m for m in missing))
    return inputs


# ---------------------------------------------------------------- 角色识别
def detect_roles(fields: list[dict]) -> dict[str, str | None]:
    """从表单字段里猜出关键角色，用于 TTS 这类已知用途的自动填参。

    返回 {text, voice, emotion_ref} 各对应哪个参数名。
    """
    text_name = None
    voice_name = None
    emotion_ref = None

    text_candidates = [f for f in fields
                       if f["kind"] == "string" and f["control"] == "string"]
    for f in text_candidates:
        blob = f"{f['name']} {f['label']}".lower()
        if "文本" in f["label"] or "text" in blob or "prompt" in blob or "提示词" in f["label"]:
            text_name = f["name"]
            break
    if not text_name and text_candidates:
        text_name = text_candidates[0]["name"]

    audio_fields = [f for f in fields if f.get("media_type") == "audio"]
    # 情感参考：label 里写了「情感/情绪/emotion」的那个优先
    for f in audio_fields:
        blob = f"{f['name']} {f['label']}".lower()
        if "情感" in f["label"] or "情绪" in f["label"] or "emotion" in blob:
            emotion_ref = f["name"]
            break
    required_audio = [f for f in audio_fields if f["required"]]
    optional_audio = [f for f in audio_fields if not f["required"] and f["name"] != emotion_ref]
    if required_audio:
        voice_name = next((f["name"] for f in required_audio if f["name"] != emotion_ref),
                          required_audio[0]["name"])
        if emotion_ref is None and optional_audio:
            emotion_ref = optional_audio[0]["name"]
    elif audio_fields:
        voice_name = next((f["name"] for f in audio_fields if f["name"] != emotion_ref),
                          audio_fields[0]["name"])

    return {"text": text_name, "voice": voice_name, "emotion_ref": emotion_ref}
