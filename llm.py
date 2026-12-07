"""文本大模型客户端（OpenAI 兼容协议）。

只做三件事：读配置、发一次 chat/completions、把回包抠成 JSON。
不掺业务逻辑，分镜提示词在 storyplanner.plan_llm 里。

配置分两处存：
- config/app.json 的 llm 段：服务商、接口地址、模型名、温度（不敏感）
- config/api.env 的 LLM_API_KEY：Key 本身，不进 app.json，也不进版本库

为什么默认把 Key 和环境分开：app.json 是要跟着工程目录一起备份/拷贝的，
api.env 已经是在存晨羽的 Key 了，密钥集中在一个文件里更好管。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import requests

from paths import ROOT            # exe 同级，见 paths.py
CONFIG_FILE = ROOT / "config" / "app.json"
ENV_FILE = ROOT / "config" / "api.env"

# 常见服务商的预设。base_url 都能改，走的是 OpenAI 兼容协议
PROVIDERS: dict[str, dict] = {
    "deepseek": {
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "models": ["deepseek-chat", "deepseek-flash", "deepseek-v4-pro"],
        "note": "最便宜，中文短文案够用。deepseek-chat 快、且现在能看图；"
                "deepseek-flash 是它的多模态版本；v4-pro 只收文本。",
    },
    "qwen": {
        "label": "通义千问（阿里百炼）",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "models": ["qwen-plus", "qwen-max", "qwen-turbo"],
        "note": "有免费额度，qwen-plus 综合最稳。",
    },
    "glm": {
        "label": "智谱 GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "models": ["glm-4-flash", "glm-4-plus", "glm-4-air"],
        "note": "glm-4-flash 免费额度大，适合先试。",
    },
    "moonshot": {
        "label": "月之暗面 Kimi",
        "base_url": "https://api.moonshot.cn/v1",
        "models": ["moonshot-v1-8k", "moonshot-v1-32k"],
        "note": "中文语感好，长文稳。",
    },
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "models": ["gpt-4o-mini", "gpt-4o"],
        "note": "国内需要代理地址。",
    },
    "custom": {
        "label": "自定义（OpenAI 兼容）",
        "base_url": "",
        "models": [],
        "note": "任何兼容 /chat/completions 的服务，填地址和模型名即可。",
    },
}

DEFAULT_CFG = {
    "provider": "deepseek",
    "base_url": PROVIDERS["deepseek"]["base_url"],
    "model": "deepseek-chat",
    "temperature": 0.6,
    "timeout": 90,
    "json_mode": True,
    "enabled": True,
}

# 视觉模型（看图写提示词用）。跟分镜模型分开配：写分镜要便宜的中文模型，
# 看图要能收图的多模态模型，两者往往不是一家。
VISION_PROVIDERS: dict[str, dict] = {
    "same": {
        "label": "跟分镜模型同一个（推荐先试）",
        "base_url": "",
        "models": [],
        "note": "deepseek-chat / glm-4v / qwen-vl / gpt-4o 这类本身能看图，选这个就行，不用再配 Key。"
                "能不能收图以接口探测为准，点「测试看图」会真发一张图验证。",
    },
    "glm": {
        "label": "智谱 GLM-4V",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "models": ["glm-4.5v", "glm-4v-plus", "glm-4v-flash"],
        "note": "glm-4v-flash 免费额度大，先拿它试水够了。",
    },
    "qwen": {
        "label": "通义千问 VL（阿里百炼）",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "models": ["qwen-vl-max", "qwen-vl-plus", "qwen3-vl-plus"],
        "note": "中文画面描述最稳，qwen-vl-plus 便宜。",
    },
    "doubao": {
        "label": "豆包视觉（火山方舟）",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "models": ["doubao-1.5-vision-pro-32k"],
        "note": "模型名要填方舟里的接入点 ID（ep-xxx），不是模型原名。",
    },
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "models": ["gpt-4o-mini", "gpt-4o"],
        "note": "国内要代理地址。",
    },
    "custom": {
        "label": "自定义（OpenAI 兼容 VL）",
        "base_url": "",
        "models": [],
        "note": "任何接受 image_url 的 /chat/completions 服务。",
    },
}

DEFAULT_VISION = {
    "provider": "same",
    "base_url": "",
    "model": "",
    "enabled": True,
    "max_side": 1024,
}


class LLMError(Exception):
    def __init__(self, msg: str, detail: str = "", status: int | None = None):
        self.msg = msg
        self.detail = detail
        self.status = status
        super().__init__(f"{msg}{(' | ' + detail) if detail else ''}")


# ---------------------------------------------------------------- 配置读写
def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def get_config() -> dict:
    """读 llm 配置，缺的字段用默认值补齐。"""
    cfg = dict(DEFAULT_CFG)
    saved = _read_json(CONFIG_FILE).get("llm")
    if isinstance(saved, dict):
        for k, v in saved.items():
            if v is not None:
                cfg[k] = v
    cfg["base_url"] = str(cfg.get("base_url") or "").rstrip("/")
    cfg["model"] = str(cfg.get("model") or "")
    try:
        cfg["temperature"] = float(cfg.get("temperature") if cfg.get("temperature") is not None else 0.6)
    except (TypeError, ValueError):
        cfg["temperature"] = 0.6
    try:
        cfg["timeout"] = int(cfg.get("timeout") or 90)
    except (TypeError, ValueError):
        cfg["timeout"] = 90
    return cfg


def get_key() -> str:
    """先看 api.env，再看环境变量。"""
    try:
        import chenyu
        key = (chenyu.read_env().get("LLM_API_KEY") or "").strip()
    except Exception:  # noqa: BLE001
        key = ""
    return key or (os.environ.get("LLM_API_KEY") or "").strip()


# ---------------------------------------------------------------- 视觉模型配置
def get_vision_config() -> dict:
    """视觉模型的配置。provider=same 时沿用分镜模型的地址和模型名。"""
    cfg = get_config()
    vis = dict(DEFAULT_VISION)
    saved = _read_json(CONFIG_FILE).get("vision")
    if isinstance(saved, dict):
        for k, v in saved.items():
            if v is not None:
                vis[k] = v
    vis["provider"] = str(vis.get("provider") or "same")
    vis["base_url"] = str(vis.get("base_url") or "").rstrip("/")
    vis["model"] = str(vis.get("model") or "")
    try:
        vis["max_side"] = max(256, min(2048, int(vis.get("max_side") or 1024)))
    except (TypeError, ValueError):
        vis["max_side"] = 1024
    if vis["provider"] == "same" or not vis["provider"]:
        vis["base_url"] = vis["base_url"] or cfg.get("base_url") or ""
        vis["model"] = vis["model"] or cfg.get("model") or ""
    vis["enabled"] = bool(vis.get("enabled", True))
    return vis


def get_vision_key() -> str:
    """视觉模型的 Key：优先 VISION_API_KEY，没填就借用分镜模型的。"""
    try:
        import chenyu
        env = chenyu.read_env()
        key = (env.get("VISION_API_KEY") or "").strip()
    except Exception:  # noqa: BLE001
        key = ""
    return key or (os.environ.get("VISION_API_KEY") or "").strip() or get_key()


# 判断"这个模型能不能收图"分三级：先问 /models 自报的 input_modalities（最准），
# 再用下面这张已知表兜底（对话别名常不在 /models 列表里），最后才按名字猜。
# 早先按名字猜会把 deepseek-chat 误判成纯文本 —— 它现在由 deepseek-flash 承接，能收图。
_KNOWN_VISION = {
    "deepseek-chat": True,
    "deepseek-flash": True,
    "deepseek-reasoner": False,
    "deepseek-v4-pro": False,
}

VISION_HINTS = ("vl", "vision", "4v", "4o", "omni", "multimodal", "gemini",
                "claude", "internvl", "llava", "pixtral", "qvq")

# /models 的结果缓存 10 分钟，别每次开弹窗都请求一遍
_CAP_TTL = 600
_cap_cache: dict[str, tuple[float, dict[str, bool]]] = {}


def model_caps(base_url: str, key: str, timeout: int = 8) -> dict[str, bool]:
    """问 /models 拿每个模型能不能收图，返回 {模型名: bool}；问不到就空字典。"""
    base = (base_url or "").rstrip("/")
    if not base or not key:
        return {}
    now = time.time()
    hit = _cap_cache.get(base)
    if hit and now - hit[0] < _CAP_TTL:
        return hit[1]
    cap: dict[str, bool] = {}
    try:
        r = requests.get(base + "/models",
                         headers={"Authorization": f"Bearer {key}"}, timeout=timeout)
        if r.status_code == 200:
            for m in (r.json() or {}).get("data") or []:
                mid = str(m.get("id") or "")
                if not mid:
                    continue
                mods = m.get("input_modalities")
                if isinstance(mods, list):
                    cap[mid] = "image" in [str(x).lower() for x in mods]
                elif isinstance(m.get("supports_vision"), bool):
                    cap[mid] = m["supports_vision"]
    except (requests.RequestException, ValueError):
        cap = {}
    if cap:
        _cap_cache[base] = (now, cap)
    return cap


def looks_multimodal(model: str) -> bool:
    m = (model or "").lower()
    return any(h in m for h in VISION_HINTS)


def model_sees_images(model: str, base_url: str = "", key: str = "") -> bool:
    """这个模型能不能收图。以接口自报能力为准，不靠名字猜。"""
    model = (model or "").strip()
    if not model:
        return False
    caps = model_caps(base_url, key or get_vision_key())
    if model in caps:
        return caps[model]
    if model.lower() in _KNOWN_VISION:
        return _KNOWN_VISION[model.lower()]
    return looks_multimodal(model)


def vision_note() -> str:
    """不能看图时给用户一句人话，说清差在哪。"""
    cfg = get_vision_config()
    if not cfg.get("enabled"):
        return "视觉模型被关掉了（设置页可以重新打开）"
    if not cfg.get("base_url") or not cfg.get("model"):
        return "视觉模型还没填接口地址和模型名"
    if not get_vision_key():
        return "视觉模型没有 Key"
    if cfg.get("provider") == "same" and not model_sees_images(
            cfg.get("model") or "", cfg.get("base_url") or ""):
        return f"当前模型 {cfg['model']} 收不了图（接口能力里没有 image），在设置页换一个 VL 模型"
    return ""


def vision_ready() -> bool:
    cfg = get_vision_config()
    if not (cfg.get("enabled") and cfg.get("base_url") and cfg.get("model") and get_vision_key()):
        return False
    return model_sees_images(cfg.get("model") or "", cfg.get("base_url") or "")


def public_vision_config() -> dict:
    cfg = get_vision_config()
    key = get_vision_key()
    return {
        "provider": cfg.get("provider") or "same",
        "base_url": cfg.get("base_url") or "",
        "model": cfg.get("model") or "",
        "max_side": cfg.get("max_side"),
        "enabled": bool(cfg.get("enabled", True)),
        "has_key": bool(key),
        "key_masked": mask_key(key),
        "ready": vision_ready(),
        "providers": {k: {"label": v["label"], "base_url": v["base_url"],
                          "models": v["models"], "note": v["note"]}
                      for k, v in VISION_PROVIDERS.items()},
    }


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 12:
        return key[:4] + "…"
    return f"{key[:6]}…{key[-4:]}"


def ready() -> bool:
    cfg = get_config()
    return bool(cfg.get("enabled", True) and cfg.get("base_url") and cfg.get("model") and get_key())


def public_config() -> dict:
    """给设置页和前端用的版本，不含 Key 原文。"""
    cfg = get_config()
    key = get_key()
    return {
        "provider": cfg.get("provider") or "custom",
        "base_url": cfg.get("base_url") or "",
        "model": cfg.get("model") or "",
        "temperature": cfg.get("temperature"),
        "json_mode": bool(cfg.get("json_mode")),
        "enabled": bool(cfg.get("enabled", True)),
        "has_key": bool(key),
        "key_masked": mask_key(key),
        "ready": ready(),
        "sees_images": model_sees_images(cfg.get("model") or "", cfg.get("base_url") or ""),
        "providers": {k: {"label": v["label"], "base_url": v["base_url"],
                          "models": v["models"], "note": v["note"]}
                      for k, v in PROVIDERS.items()},
    }


# ---------------------------------------------------------------- 调用
def _endpoint(base_url: str) -> str:
    base = (base_url or "").rstrip("/")
    if not base:
        raise LLMError("还没填接口地址")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def chat(messages: list[dict], *, model: str | None = None,
         temperature: float | None = None, json_mode: bool | None = None,
         timeout: int | None = None, max_tokens: int | None = None,
         base_url: str | None = None, key: str | None = None) -> dict:
    """发一次对话，返回 {content, model, usage, elapsed, raw}。

    base_url / key 可以临时覆盖：视觉模型常跟分镜模型不是同一家，
    但两条路都是 OpenAI 兼容协议，没必要写两套。
    """
    cfg = get_config()
    use_key = (key or "").strip() or get_key()
    if not use_key:
        raise LLMError("还没配 Key，去设置页填一个")
    use_base = (base_url or "").strip() or cfg.get("base_url") or ""
    url = _endpoint(use_base)
    body: dict = {
        "model": model or cfg.get("model"),
        "messages": messages,
        "temperature": cfg["temperature"] if temperature is None else float(temperature),
        "stream": False,
    }
    if json_mode is None:
        json_mode = bool(cfg.get("json_mode"))
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    if max_tokens:
        body["max_tokens"] = int(max_tokens)

    t0 = time.time()
    try:
        resp = requests.post(url, json=body, timeout=timeout or cfg["timeout"],
                             headers={"Authorization": f"Bearer {use_key}",
                                      "Content-Type": "application/json"})
    except requests.exceptions.Timeout:
        raise LLMError(f"等太久了（超过 {timeout or cfg['timeout']} 秒），模型没回",
                       status=None) from None
    except requests.exceptions.RequestException as e:
        raise LLMError("连不上接口地址", str(e)[:200]) from None

    if resp.status_code == 400 and json_mode and "response_format" in (resp.text or ""):
        # 有些兼容实现不认 response_format，去掉再来一次
        body.pop("response_format", None)
        resp = requests.post(url, json=body, timeout=timeout or cfg["timeout"],
                             headers={"Authorization": f"Bearer {use_key}",
                                      "Content-Type": "application/json"})

    if resp.status_code >= 400:
        detail = (resp.text or "").strip()[:400]
        hint = ""
        if resp.status_code in (401, 403):
            hint = "Key 不对或没权限"
        elif resp.status_code == 402:
            hint = "账户余额不足"
        elif resp.status_code == 404:
            hint = "接口地址或模型名不对"
        elif resp.status_code == 429:
            hint = "请求太频繁，稍等再试"
        raise LLMError(hint or f"接口返回 {resp.status_code}", detail, resp.status_code)

    try:
        data = resp.json()
    except ValueError:
        raise LLMError("接口返回的不是 JSON", (resp.text or "")[:200]) from None

    choices = data.get("choices") or []
    if not choices:
        raise LLMError("接口返回里没有内容", json.dumps(data, ensure_ascii=False)[:300])
    msg = choices[0].get("message") or {}
    content = msg.get("content") or ""
    if isinstance(content, list):  # 少数服务按分段返回
        content = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    if not content.strip() and (msg.get("reasoning_content") or "").strip():
        # 思考型模型把预算全花在思考区了，正文被截断成空
        raise LLMError("模型只输出了思考过程，正文是空的（max_tokens 不够或该换 deepseek-chat）",
                       str(msg.get("reasoning_content") or "")[:200])
    return {
        "content": content,
        "model": data.get("model") or body["model"],
        "usage": data.get("usage") or {},
        "elapsed": round(time.time() - t0, 2),
        "finish": choices[0].get("finish_reason") or "",
    }


def parse_json(text: str) -> dict:
    """从回包里抠 JSON：去掉 ``` 围栏，再退一步取最外层花括号。"""
    s = (text or "").strip()
    if not s:
        raise LLMError("模型返回了空内容")
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s).strip()
    try:
        return json.loads(s)
    except ValueError:
        pass
    i, j = s.find("{"), s.rfind("}")
    if i >= 0 and j > i:
        try:
            return json.loads(s[i:j + 1])
        except ValueError:
            pass
    raise LLMError("模型返回的不是合法 JSON", s[:300])


def chat_json(messages: list[dict], **kw) -> tuple[dict, dict]:
    """要一段 JSON。返回 (解析后的 dict, 调用信息)。"""
    out = chat(messages, **kw)
    return parse_json(out["content"]), out


def test(key: str | None = None, base_url: str | None = None, model: str | None = None,
         provider: str | None = None) -> dict:
    """设置页的「测试」：用表单里的值试一次，不改配置。"""
    cfg = get_config()
    use_key = (key or "").strip() or get_key()
    use_base = (base_url or "").strip() or cfg.get("base_url") or ""
    use_model = (model or "").strip() or cfg.get("model") or ""
    if provider and provider in PROVIDERS and not (base_url or "").strip():
        use_base = PROVIDERS[provider]["base_url"]
    if not use_key:
        return {"ok": False, "error": "还没填 Key"}
    if not use_base:
        return {"ok": False, "error": "还没填接口地址"}
    if not use_model:
        return {"ok": False, "error": "还没填模型名"}

    url = _endpoint(use_base)
    body = {"model": use_model, "stream": False,
            "messages": [{"role": "user",
                          "content": "只回一个词：收到。不要标点，不要解释。"}],
            "temperature": 0, "max_tokens": 8}
    t0 = time.time()
    try:
        resp = requests.post(url, json=body, timeout=30,
                             headers={"Authorization": f"Bearer {use_key}",
                                      "Content-Type": "application/json"})
    except requests.exceptions.Timeout:
        return {"ok": False, "error": "等超过 30 秒没有响应，检查接口地址或网络"}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "error": f"连不上：{str(e)[:160]}"}

    elapsed = round(time.time() - t0, 2)
    if resp.status_code >= 400:
        return {"ok": False, "status": resp.status_code, "elapsed": elapsed,
                "error": f"HTTP {resp.status_code}：{(resp.text or '')[:200]}"}
    try:
        data = resp.json()
    except ValueError:
        return {"ok": False, "error": "返回的不是 JSON，地址可能不对（是不是少了 /v1）"}
    choices = data.get("choices") or []
    content = ((choices[0].get("message") or {}).get("content") if choices else "") or ""
    if not content:
        return {"ok": False, "error": "通了，但没有返回内容",
                "raw": json.dumps(data, ensure_ascii=False)[:300]}
    return {"ok": True, "elapsed": elapsed, "reply": content.strip()[:40],
            "model": data.get("model") or use_model,
            "usage": data.get("usage") or {}}
