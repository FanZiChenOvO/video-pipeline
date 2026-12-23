#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""藕粉视频流水线 · MCP 服务（stdio）。

把「建工程 → 提 AI 画面任务 → 查进度和产出」包装成 MCP 工具，给其他智能体调用。
这里只做转发，不直接碰数据库：真正干活的是本机 8787 上跑着的藕粉视频流水线。

用法：
    python mcp_server.py

环境变量：
    CHENYU_API_BASE     服务地址，默认 http://127.0.0.1:8787
    CHENYU_MCP_TIMEOUT  单次接口超时秒数，默认 60
"""
import json
import logging
import os
import re
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP

# httpx 默认会把每条请求打到 stderr；stdio 下没必要刷屏
logging.getLogger("httpx").setLevel(logging.WARNING)

BASE = (os.environ.get("CHENYU_API_BASE") or "http://127.0.0.1:8787").rstrip("/")
TIMEOUT = float(os.environ.get("CHENYU_MCP_TIMEOUT") or "60")

mcp = FastMCP(
    "chenyu-video-pipeline",
    instructions=(
        "藕粉视频流水线（本机 127.0.0.1:8787）的 MCP 入口。"
        "典型流程：list_workflows 找工作流 → describe_workflow 看参数（name / options / 哪些必填）"
        " → create_project 建工程（可带文案拆段）→ submit_ai_task 提交 AI 画面任务"
        "（提示词放 prompt，其他参数放 values，参考图等素材放 files 并给本地文件路径）"
        "→ get_task 查进度和出片地址；产物会落在工程里，用户自己打开 page_url 查看。"
        "注意：submit_ai_task 会真实调用平台并扣费，参数没确认前别重复提交。"
    ),
)


class ApiError(RuntimeError):
    pass


def _api(method: str, path: str, *, params: dict | None = None, body: dict | None = None,
         files: dict | None = None, timeout: float | None = None) -> dict:
    url = BASE + path
    headers = {}
    content = None
    if body is not None:
        content = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    try:
        r = httpx.request(method, url, params=params or None, content=content, headers=headers,
                          files=files, timeout=timeout or TIMEOUT)
    except httpx.RequestError as e:
        raise ApiError(
            f"连不上本机服务 {BASE}（{type(e).__name__}）。"
            "请先启动「藕粉视频流水线」（网页版），确认端口后用 service_status 再试。"
        ) from e
    if r.status_code >= 400:
        detail = r.text[:500]
        try:
            j = r.json()
            if isinstance(j, dict) and "detail" in j:
                detail = j["detail"]
                if not isinstance(detail, str):
                    detail = json.dumps(detail, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            pass
        raise ApiError(f"接口 {method} {path} 返回 {r.status_code}：{detail}")
    if not r.content:
        return {}
    try:
        return r.json()
    except Exception:  # noqa: BLE001
        return {"raw": r.text[:500]}


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def _clip(s: str, n: int) -> str:
    s = str(s or "")
    return s if len(s) <= n else s[:n] + f"…（共 {len(s)} 字，截断显示）"


def _page_url(sid: str) -> str:
    return f"{BASE}/storyboard?sid={sid}"


def _abs_url(u: str) -> str:
    u = str(u or "")
    if not u:
        return ""
    if u.startswith(("http://", "https://")):
        return u
    return BASE + (u if u.startswith("/") else "/" + u)


# ---------------------------------------------------------------- 工作流参数整理
def _prompt_field(fields: list[dict], roles: dict) -> str | None:
    """找出提示词字段名：优先「提示词 / prompt / 描述」这类字符串字段，再退到后端认的 text 角色。"""
    strings = [f for f in fields if f.get("kind") == "string" and not f.get("media_type")]

    def blob(f):
        return f"{f.get('name') or ''} {f.get('label') or ''}".lower()

    for kw in ("提示词", "prompt", "描述词", "描述"):
        for f in strings:
            if kw in blob(f):
                return f["name"]
    t = roles.get("text")
    if t and any(f.get("name") == t for f in strings):
        return t
    return strings[0]["name"] if strings else None


def _duration_field(fields: list[dict]) -> dict | None:
    for f in fields:
        if (f.get("role") or "").startswith("duration"):
            return f
    for f in fields:
        if f.get("kind") in ("int", "float", "string") and not f.get("media_type") and not f.get("options"):
            blob = f"{f.get('name') or ''} {f.get('label') or ''}".lower()
            if any(k in blob for k in ("duration", "时长", "秒")):
                return f
    return None


def _clean_field(f: dict) -> dict:
    o = {
        "name": f.get("name"),
        "label": f.get("label") or f.get("name"),
        "kind": f.get("kind"),
        "required": bool(f.get("required")),
        "media_type": f.get("media_type") or "",
        "default": None,
        "options": [],
    }
    if f.get("description"):
        o["description"] = str(f["description"])[:200]
    if f.get("kind") != "file":
        d = f.get("default")
        if isinstance(d, (str, int, float, bool)):
            o["default"] = d
    opts = f.get("options") or []
    if opts:
        o["options"] = [{"label": str(x.get("label", "")), "value": x.get("value")}
                        for x in opts[:80]]
        if len(opts) > 80:
            o["options_note"] = f"还有 {len(opts) - 80} 个选项未列出"
    if f.get("role"):
        o["role"] = f["role"]
    if f.get("enable_for"):
        o["note"] = "开关字段，不用传：对应的素材槽传了文件会自动打开"
    return o


def _wf_detail(wid: str):
    d = _api("GET", f"/api/workflows/{wid}")
    det = d.get("detail") or {}
    fields = d.get("fields") or []
    roles = d.get("roles") or {}
    return d, det, fields, roles


def _stage_file(p: Path) -> dict:
    with p.open("rb") as fh:
        r = _api("POST", "/api/stage", files={"file": (p.name, fh, "application/octet-stream")})
    return r


def _split_script(text: str) -> list[str]:
    """把整段文案拆成口播段：先按换行，只有一行时按句末标点拆。"""
    s = (text or "").strip()
    if not s:
        return []
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if len(lines) == 1:
        parts = re.split(r"(?<=[。！？!?；;])", lines[0])
        lines = [p.strip() for p in parts if p.strip()]
    return lines


def _next_gx(sid: str) -> str:
    """下一个没被用过的自定义镜头号（与页面「新建自定义任务」同一规则）。"""
    tasks = _api("GET", "/api/tasks",
                 params={"storyboard_id": sid, "kind": "shot_ai", "limit": 500}).get("items") or []
    sb = _api("GET", f"/api/storyboards/{sid}")
    doc = sb.get("doc") or {}
    used: set[int] = set()
    for t in tasks:
        m = re.fullmatch(r"GX(\d+)", str((t.get("payload") or {}).get("shot_id") or ""))
        if m:
            used.add(int(m.group(1)))
    for v in ((doc.get("custom_ai") or {}).get("videos") or []):
        m = re.fullmatch(r"GX(\d+)", str(v.get("gx") or ""))
        if m:
            used.add(int(m.group(1)))
    n = 1
    while n in used:
        n += 1
    return f"GX{n:02d}"


def _task_summary(t: dict) -> dict:
    p = t.get("payload") or {}
    r = t.get("result") or {}
    res = None
    if r:
        res = {
            "clip_id": r.get("clip_id") or "",
            "name": r.get("name") or "",
            "duration": r.get("duration"),
            "path": r.get("url") or "",
            "url": _abs_url(r.get("url") or ""),
        }
    out = {
        "task_id": t.get("id"),
        "kind": t.get("kind"),
        "status": t.get("status"),
        "status_cn": t.get("status_cn") or "",
        "progress": t.get("progress"),
        "phase": t.get("phase") or "",
        "error": str(t.get("error") or "")[:500],
        "created_at": t.get("created_at"),
        "updated_at": t.get("updated_at"),
        "cost": t.get("cost") or "",
        "sid": t.get("storyboard_id") or "",
        "shot_id": p.get("shot_id") or t.get("shot_id") or "",
        "workflow_id": p.get("workflow_id") or "",
        "workflow_title": p.get("workflow_title") or "",
        "prompt_used": _clip(p.get("prompt_used") or "", 300),
        "result": res,
        "page_url": _page_url(t.get("storyboard_id") or "") if t.get("storyboard_id") else "",
    }
    st = t.get("status")
    if st in ("pending", "submitted", "running"):
        out["hint"] = "还没跑完：等一会再调 get_task 查，别重复提交（会重复扣费）"
    elif st == "succeeded":
        out["hint"] = "已出片：打开 page_url 在工程页「AI 画面」里看，或直接打开 result.url"
    return out


# ================================================================ MCP 工具
@mcp.tool()
def service_status() -> str:
    """检查本机「藕粉视频流水线」服务是否在运行、装的是哪个版本。调用其他工具报连不上时先用它诊断。"""
    try:
        v = _api("GET", "/api/version", timeout=8)
        return _dump({"ok": True, "base_url": BASE, "version": v.get("version"),
                      "full": v.get("full") or "", "frozen": v.get("frozen")})
    except Exception as e:  # noqa: BLE001
        return _dump({"ok": False, "base_url": BASE, "error": str(e),
                      "hint": "先启动「藕粉视频流水线」（网页版），默认端口 8787"})


@mcp.tool()
def list_categories() -> str:
    """列出工程分类（id 和名字）。建工程时 category_id 用这里的 id。"""
    d = _api("GET", "/api/projects")
    cats = [{"id": c.get("id"), "name": c.get("name")} for c in (d.get("categories") or [])]
    return _dump({"items": cats})


@mcp.tool()
def list_projects(keyword: str = "", limit: int = 30) -> str:
    """列出工程，按最近更新排序。keyword 按标题模糊筛；只返回摘要，看详情用 get_project。"""
    d = _api("GET", "/api/storyboards")
    items = d.get("items") or []
    kw = (keyword or "").strip().lower()
    if kw:
        items = [s for s in items if kw in str(s.get("title") or "").lower()]
    items.sort(key=lambda s: str(s.get("updated_at") or ""), reverse=True)
    out = []
    for s in items[:max(1, min(int(limit or 30), 200))]:
        out.append({
            "sid": s.get("id"), "title": s.get("title"), "status": s.get("status"),
            "category_id": s.get("category_id") or "",
            "segments": s.get("segments"), "voiced": s.get("voiced"),
            "duration_sec": s.get("duration_sec"),
            "created_at": s.get("created_at"), "updated_at": s.get("updated_at"),
            "page_url": _page_url(s.get("id") or ""),
        })
    return _dump({"count": len(out), "total": len(items), "items": out})


@mcp.tool()
def get_project(sid: str) -> str:
    """看一个工程的详情：口播段文案、哪些段有配音、已经应用的 AI 视频、最近 AI 任务。"""
    sid = (sid or "").strip()
    sb = _api("GET", f"/api/storyboards/{sid}")
    doc = sb.get("doc") or {}
    audio = doc.get("audio") or {}
    segs = []
    for i, s in enumerate(audio.get("segments") or []):
        segs.append({
            "index": i + 1,
            "text": s.get("text") or "",
            "kind": s.get("kind") or "vo",
            "duration": round(float(s.get("duration") or 0), 2),
            "has_audio": bool(s.get("file")),
            "takes": len(s.get("takes") or []),
            "ai_videos": len(s.get("ai_videos") or []),
        })
    tasks = _api("GET", "/api/tasks",
                 params={"storyboard_id": sid, "kind": "shot_ai", "limit": 500}).get("items") or []
    tasks.sort(key=lambda t: str(t.get("created_at") or ""), reverse=True)
    return _dump({
        "sid": sb.get("id"), "title": sb.get("title"), "status": sb.get("status"),
        "category_id": (doc.get("meta") or {}).get("category_id") or sb.get("category_id") or "",
        "segments": segs,
        "custom_ai": [
            {"clip_id": v.get("clip_id"), "task_id": v.get("task_id"), "gx": v.get("gx") or "",
             "name": v.get("name"), "duration": v.get("duration"),
             "url": _abs_url(v.get("url") or ""), "applied_at": v.get("applied_at") or ""}
            for v in ((doc.get("custom_ai") or {}).get("videos") or [])
        ],
        "recent_ai_tasks": [_task_summary(t) for t in tasks[:10]],
        "page_url": _page_url(sid),
    })


@mcp.tool()
def create_project(title: str, category_id: str = "", script: str = "",
                   segments: list[str] | None = None) -> str:
    """新建一个工程。

    - title：工程标题（必填）
    - category_id：分类 id 或分类名（如「藕粉」）；不传就是未分类
    - script：整段口播文案。给了就自动拆成口播段（先按换行，只有一行时按 。！？ 拆句）
    - segments：也可以直接给已经切好的口播段列表（优先于 script）
    返回 sid 和 page_url。之后就用这个 sid 提 AI 任务。
    """
    title = (title or "").strip()
    if not title:
        raise ValueError("title 不能为空")

    cat = (category_id or "").strip()
    if cat:
        cats = _api("GET", "/api/projects").get("categories") or []
        hit = next((c for c in cats if c.get("id") == cat or c.get("name") == cat), None)
        if not hit:
            raise ValueError("分类不存在：" + cat + "；可用：" +
                             "、".join(f"{c.get('name')}({c.get('id')})" for c in cats))
        cat = hit.get("id") or ""

    doc = {"meta": {"title": title, "category_id": cat}, "shots": [],
           "audio": {"duration_sec": 0, "segments": []}, "script": {}}
    r = _api("POST", "/api/projects", body={"name": title, "category_id": cat, "doc": doc})
    sid = r.get("id")
    if not sid:
        raise ApiError("创建工程后没拿到 sid：" + _dump(r))

    parts = None
    if segments:
        parts = [str(x).strip() for x in segments if str(x or "").strip()]
    elif (script or "").strip():
        parts = _split_script(script)
    if parts:
        _api("POST", f"/api/storyboards/{sid}/split", body={"segments": parts})

    return _dump({
        "sid": sid, "title": title, "category_id": cat,
        "segments": parts or [],
        "segment_count": len(parts or []),
        "page_url": _page_url(sid),
        "hint": "工程已建好；接下来用 submit_ai_task 提 AI 画面任务（sid 传这个）",
    })


@mcp.tool()
def list_workflows(keyword: str = "", page: int = 1, page_size: int = 12) -> str:
    """搜索平台工作流。返回 workflow_id、标题、标签、报价等；选好后用 describe_workflow 看要填哪些参数。"""
    d = _api("GET", "/api/workflows",
             params={"keyword": keyword or "", "page": max(1, int(page or 1)),
                     "page_size": max(1, min(int(page_size or 12), 50))})
    items = []
    for w in (d.get("items") or []):
        items.append({
            "workflow_id": w.get("workflow_id") or w.get("id"),
            "title": w.get("title") or "",
            "tags": w.get("tags") or [],
            "description": str(w.get("description") or "")[:160],
            "quote_amount": w.get("quote_amount"),
            "creator_fee_amount": w.get("creator_fee_amount"),
            "quote_currency": w.get("quote_currency") or "",
            "may_incur_external_model_cost": bool(w.get("may_incur_external_model_cost")),
            "owner": (w.get("owner") or {}).get("display_name") or "",
        })
    return _dump({"total": d.get("total"), "page": d.get("page") or page, "items": items})


@mcp.tool()
def describe_workflow(workflow_id: str) -> str:
    """看一个工作流的参数表：每个参数的 name / label / 类型 / 是否必填 / 默认值 / 可选项。

    要点：
    - 下拉参数（options 非空）必须传 options 里 value 的原文，例如 "9:16 (Portrait Widescreen)"；
    - kind=file（media_type=image/audio/video）的是素材槽，提交时放 submit_ai_task 的 files；
    - role=enable / switch 的开关字段不用传，系统按槽位有没有素材自动处理；
    - prompt_field 就是放提示词的参数名（submit_ai_task 的 prompt 会自动填进去）。
    """
    workflow_id = (workflow_id or "").strip()
    d, det, fields, roles = _wf_detail(workflow_id)
    return _dump({
        "workflow_id": det.get("workflow_id") or workflow_id,
        "title": det.get("title") or workflow_id,
        "description": str(det.get("description") or "")[:400],
        "tags": det.get("tags") or [],
        "quote_amount": det.get("quote_amount"),
        "creator_fee_amount": det.get("creator_fee_amount"),
        "quote_currency": det.get("quote_currency") or "",
        "may_incur_external_model_cost": bool(det.get("may_incur_external_model_cost")),
        "prompt_field": _prompt_field(fields, roles),
        "fields": [_clean_field(f) for f in fields],
        "how_to_call": "submit_ai_task(workflow_id=..., prompt='提示词', values={name: value}, files={素材字段name: 本地文件绝对路径}, duration=可选)",
    })


@mcp.tool()
def upload_file(local_path: str) -> str:
    """把本地文件（参考图/参考视频/参考音频）传到服务端暂存，返回服务端路径 path。

    一般不用单独调它：submit_ai_task 的 files 直接给本地绝对路径会自动上传。
    返回的 path 也可以作为 files 的值复用。
    """
    raw = (local_path or "").strip().strip('"')
    if not raw:
        raise ValueError("local_path 不能为空")
    p = Path(raw).expanduser()
    if not p.exists() or not p.is_file():
        raise ValueError(f"文件不存在：{raw}（请给本地绝对路径）")
    r = _stage_file(p)
    return _dump({"path": r.get("path"), "name": r.get("name"), "size": r.get("size"),
                  "duration": r.get("duration"), "url": _abs_url(r.get("url") or "")})


@mcp.tool()
def submit_ai_task(sid: str, workflow_id: str, prompt: str = "",
                   values: dict | None = None, files: dict | None = None,
                   shot_id: str = "", duration: float | None = None) -> str:
    """给工程提交一个 AI 画面任务（异步，提交后立刻返回 task_id）。

    会真实调用平台并扣费，一次提交只生成一条；要另一条就换参数再提交（或重新调本工具）。
    参数：
    - sid：工程 id（create_project 返回的）
    - workflow_id：list_workflows 查到的 workflow_id
    - prompt：提示词，自动填进工作流的提示词字段
    - values：其他参数的 {参数name: 值}，先看 describe_workflow；下拉值必须与 options 的 value 完全一致
    - files：素材槽 {参数name: 本地文件绝对路径}，会自动上传；也接受 upload_file 返回的 data/... 路径
    - shot_id：不传就自动取下一个 GX 编号（GX01…，工程级自定义镜头，不绑口播段）；
      传 SG01… 则是绑到第 1 条口播段
    - duration：可选，工作流有时长参数时自动填进去
    提交后产物会落在工程里，用户打开 page_url 就能看；进度用 get_task 查。
    """
    sid = (sid or "").strip()
    workflow_id = (workflow_id or "").strip()
    if not sid or not workflow_id:
        raise ValueError("sid 和 workflow_id 都要传")

    d, det, fields, roles = _wf_detail(workflow_id)
    by_name = {f["name"]: f for f in fields}
    values = dict(values or {})
    files = dict(files or {})

    available = [f["name"] for f in fields if f.get("name")]
    for label, keys in (("values", values), ("files", files)):
        unknown = [k for k in keys if k not in by_name]
        if unknown:
            raise ValueError(f"{label} 里有这个工作流不认识的参数：{unknown}；"
                             f"可用参数 name：{available}")

    # 文件字段被写进 values 也认，挪到 files
    for name in list(values):
        if by_name[name].get("kind") == "file":
            files[name] = values.pop(name)

    # 下拉参数：必须传 options 里的 value 原文，顺手做匹配与纠错
    for name, v in list(values.items()):
        f = by_name[name]
        opts = f.get("options") or []
        if opts:
            hit = next((o for o in opts if str(o.get("value")) == str(v)), None)
            if hit is None:
                cand = " | ".join(str(o.get("value")) for o in opts[:15])
                raise ValueError(f"「{f.get('label') or name}」的值 {v!r} 不在可选项里；"
                                 f"必须从这些 value 里原样选一个：{cand}")
            values[name] = hit.get("value")

    prompt = (prompt or "").strip()
    pf = _prompt_field(fields, roles)
    if prompt:
        if not pf:
            raise ValueError("这个工作流没有可用的提示词/文本字段，prompt 无处可填；可改传 values")
        values[pf] = prompt

    if duration is not None:
        df = _duration_field(fields)
        if not df:
            raise ValueError("这个工作流没有时长参数，不要传 duration；可看 describe_workflow 的 fields")
        values[df["name"]] = duration

    # 素材：本地路径就上传换服务端路径；data/ 开头视为已经上传/暂存好的
    staged: dict[str, str] = {}
    for name, raw in files.items():
        f = by_name[name]
        if f.get("kind") != "file":
            raise ValueError(f"「{f.get('label') or name}」不是素材字段，请放 values 里")
        raw = str(raw or "").strip()
        if not raw:
            continue
        if raw.lower().startswith(("http://", "https://")):
            raise ValueError(f"「{f.get('label') or name}」要本地文件路径，不收链接；"
                             "请先把文件下载到本地再传")
        if re.match(r"^data[/\\]", raw):
            staged[name] = raw.replace("\\", "/")
            continue
        p = Path(raw).expanduser()
        if not p.exists() or not p.is_file():
            raise ValueError(f"「{f.get('label') or name}」的文件不存在：{raw}")
        up = _stage_file(p)
        staged[name] = up.get("path") or ""

    # 必填素材先查，省得提交后被服务端打回
    lack = [f for f in fields
            if f.get("kind") == "file" and f.get("required") and f["name"] not in staged]
    if lack:
        raise ValueError("缺必填素材：" + "；".join(
            f"{f.get('label') or f['name']}（files 的 key 用 {f['name']}）" for f in lack))

    # 镜头号
    shot_id = (shot_id or "").strip()
    if not shot_id:
        shot_id = _next_gx(sid)
    elif not (re.fullmatch(r"GX\d+", shot_id) or re.fullmatch(r"SG\d+", shot_id)):
        raise ValueError("shot_id 只能是 GX01 这类工程级自定义镜头号，或 SG01 这类口播段号")

    body = {"workflow_id": workflow_id, "values": values, "files": staged}
    try:
        r = _api("POST", f"/api/storyboards/{sid}/shots/{shot_id}/ai-run", body=body)
    except ApiError as e:
        raise ApiError(f"提交失败：{e}") from e

    tid = r.get("task_id")
    return _dump({
        "task_id": tid,
        "sid": sid,
        "shot_id": shot_id,
        "workflow_id": workflow_id,
        "workflow_title": det.get("title") or workflow_id,
        "prompt_field": pf,
        "prompt_used": _clip(values.get(pf, ""), 300) if pf else "",
        "sent_values": {k: (v if len(str(v)) <= 300 else _clip(str(v), 300))
                        for k, v in values.items() if k != pf},
        "sent_files": {k: Path(v).name for k, v in staged.items()},
        "quote_amount": det.get("quote_amount"),
        "quote_currency": det.get("quote_currency") or "",
        "page_url": _page_url(sid),
        "next": f"已提交（task_id={tid}）。角色没跑完时别重复提交；隔一会调 get_task('{tid}') 查进度，"
                f"或直接让用户打开 page_url 看",
    })


@mcp.tool()
def get_task(task_id: str) -> str:
    """查一个 AI 任务的进度和结果（出片地址、时长、费用、失败原因）。"""
    task_id = (task_id or "").strip()
    if not task_id:
        raise ValueError("task_id 不能为空")
    t = _api("GET", f"/api/tasks/{task_id}")
    return _dump(_task_summary(t))


@mcp.tool()
def list_tasks(sid: str = "", status: str = "", limit: int = 20) -> str:
    """列出 AI 画面任务（最新的在前）。可按工程 sid、状态（pending/submitted/running/succeeded/failed/cancelled）筛。"""
    params = {"kind": "shot_ai", "limit": 500}
    if sid:
        params["storyboard_id"] = sid
    items = _api("GET", "/api/tasks", params=params).get("items") or []
    if status:
        items = [t for t in items if t.get("status") == status]
    items.sort(key=lambda t: str(t.get("created_at") or ""), reverse=True)
    limit = max(1, min(int(limit or 20), 100))
    return _dump({"count": min(len(items), limit), "total": len(items),
                  "items": [_task_summary(t) for t in items[:limit]]})


@mcp.tool()
def list_outputs(sid: str, limit: int = 30) -> str:
    """汇总一个工程的所有 AI 产出：每条成功任务（含出片地址、是否已应用）和已应用的片子。

    用户自己看产出时把 page_url 给他；result.url 可以直接打开看/下载。
    """
    sid = (sid or "").strip()
    sb = _api("GET", f"/api/storyboards/{sid}")
    doc = sb.get("doc") or {}
    tasks = _api("GET", "/api/tasks",
                 params={"storyboard_id": sid, "kind": "shot_ai", "limit": 500}).get("items") or []

    applied_custom = ((doc.get("custom_ai") or {}).get("videos") or [])
    applied_seg = []
    for i, s in enumerate(((doc.get("audio") or {}).get("segments") or [])):
        for v in (s.get("ai_videos") or []):
            applied_seg.append({"segment": i + 1, "text": (s.get("text") or "")[:40],
                                "clip_id": v.get("clip_id"), "task_id": v.get("task_id") or "",
                                "name": v.get("name"), "duration": v.get("duration"),
                                "url": _abs_url(v.get("url") or "")})
    applied_tids = {v.get("task_id") for v in applied_custom if v.get("task_id")}
    applied_tids |= {v.get("task_id") for v in applied_seg if v.get("task_id")}

    ok = [t for t in tasks if t.get("status") == "succeeded" and (t.get("result") or {}).get("url")]
    ok.sort(key=lambda t: str(t.get("created_at") or ""), reverse=True)
    limit = max(1, min(int(limit or 30), 100))
    outputs = []
    for t in ok[:limit]:
        s = _task_summary(t)
        outputs.append({
            "task_id": s["task_id"], "shot_id": s["shot_id"],
            "workflow_title": s["workflow_title"], "created_at": s["created_at"],
            "cost": s["cost"], "name": (s["result"] or {}).get("name"),
            "duration": (s["result"] or {}).get("duration"),
            "url": (s["result"] or {}).get("url"),
            "applied": s["task_id"] in applied_tids,
        })
    return _dump({
        "sid": sb.get("id"), "title": sb.get("title"),
        "output_count": len(ok),
        "outputs": outputs,
        "applied_custom": [{"gx": v.get("gx") or "", "name": v.get("name"),
                            "duration": v.get("duration"), "url": _abs_url(v.get("url") or ""),
                            "task_id": v.get("task_id") or ""} for v in applied_custom],
        "applied_segments": applied_seg,
        "page_url": _page_url(sid),
    })


if __name__ == "__main__":
    mcp.run()
