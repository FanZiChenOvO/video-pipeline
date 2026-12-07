"""JSONC 支持：允许分镜文件里写 // 和 /* */ 注释。

为什么需要这个：
给人和 AI 看的模板必须带注释，否则每个字段填什么得翻文档；
但 json.loads 不认注释，所以要读之前先剥掉。

剥注释必须按字符扫描、跟踪字符串边界，不能直接用正则替换——
提示词里出现 "https://..." 这种字符串时，正则会把 // 之后全删掉。
"""
from __future__ import annotations

import json
import re


def strip_comments(text: str) -> str:
    """剥掉 // 行注释和 /* */ 块注释，字符串内容原样保留。"""
    out: list[str] = []
    i, n = 0, len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:      # 转义序列整对跳过，避免 \" 提前收尾
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def loads(text: str):
    """先按标准 JSON 解析，失败再剥注释、去尾逗号后重试。"""
    if isinstance(text, (dict, list)):
        return text
    raw = text.lstrip("\ufeff")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    clean = strip_comments(raw)
    try:
        return json.loads(clean)
    except json.JSONDecodeError:
        # 手写/模型生成时容易多写一个尾逗号，这里兜一次
        return json.loads(re.sub(r",(\s*[}\]])", r"\1", clean))


def load_file(path) -> dict:
    with open(path, encoding="utf-8-sig") as f:
        return loads(f.read())
