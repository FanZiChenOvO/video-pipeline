"""本机服务入口。

启动后浏览器打开 http://127.0.0.1:8787
- /            工作流市场：搜工作流、自动生成输入表单、试跑
- /storyboard  分镜配音：导入分镜 JSON、排队生成、看实时时长
"""
from __future__ import annotations

import copy
import csv
import json
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlparse

import uvicorn
from fastapi import Body, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

import chenyu
import aiprompt
import aishot
import exporter
import imgthumb
import jsonc
import llm
import manifest
import matcher
import media
import portable
import store
import storyplanner
import subjectlib
import version
import worker

from paths import ROOT, is_frozen   # exe 同级，见 paths.py
WEB = ROOT / "web"
UPLOADS = ROOT / "data" / "uploads"
# 四个数据目录都从 store 取：设置页改过 config/app.json 的 paths 之后，
# 这里每次启动按新路径重算（改路径要重启，见设置页提示）。
CHARS_DIR = store.chars_dir()
CONFIG_FILE = ROOT / "config" / "app.json"
# 素材库物理根目录：素材库/<品类>/原片 · 帧图 · 片段
MATERIAL_DIR = store.library_dir()
# ai库根目录：ai库/<品类>/AI口播视频|自定义AI视频
AI_LIB_DIR = store.ai_library_dir()
LOG_DIR = ROOT / "logs"


def log_event(tag: str, msg: str) -> None:
    """服务端留一份流水账。

    弹窗上的报错只留最后一次，用户第二天回来说"没提交成功"就查不到了；
    提交、优化这类要花钱的动作都记一行，出问题能对着时间点翻。
    """
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        p = LOG_DIR / "app.log"
        if p.exists() and p.stat().st_size > 2 * 1024 * 1024:
            p.replace(LOG_DIR / "app.log.1")
        with p.open("a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} [{tag}] {msg}\n")
    except OSError:
        pass

# 口播语速（字/秒）。实测 13 段真实配音：整体 4.30，最快 4.65 最慢 3.94，
# 用这个值估算时长，平均误差 6.6%。配音回来会用真实时长覆盖。
SPEECH_CHARS_PER_SEC = 4.30

# 角色库里可上传的文件类型：音色、三视图、静帧、按情绪的情感参考
CHAR_KINDS = ("voice", "ref", "still")
# 本地任务状态 → 中文。平台侧的 run_status 由 worker 存在 phase 里，前端另有一份映射
STATUS_CN = {
    "pending": "待排队",
    "submitted": "已提交",
    "running": "生成中",
    "succeeded": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
    "dropped": "已作废",
}
EMOTION_KEYS = ("happy", "angry", "sad", "disgusted",
                "afraid", "melancholic", "surprised", "calm", "default")

DEFAULT_CONFIG = {
    "port": 8787,
    # 工程文件夹放哪。空 = 项目下的 工程/；填了就在这个目录下建 <标题>_<工程ID>
    "projects_root": "",
    # 四个数据目录：library / ai_library / characters / projects。
    # 空 = 各自默认（项目下的 素材库/、ai库/、data/characters/、工程/）；
    # 填了绝对路径就放别的盘，改完重启生效。
    "paths": {},
    "account": {
        "owner_user_id": 0,
        "owner_name": "",
    },
    # 分镜用的文本模型。Key 不在这个文件里，在 config/api.env 的 LLM_API_KEY
    "llm": {
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "temperature": 0.6,
        "timeout": 90,
        "json_mode": True,
        "enabled": True,
    },
    # 控制台登录 token：只有它能调私有取消接口 /api/workflow/runs/cancel
    # 取法：控制台 F12 → Application → Local Storage → 复制 token 值
    "chenyu": {
        "web_token": "",
    },
    # 后台任务并行数。平台单账户同时能跑几条就填几条（默认 5），
    # 多填没用——超出的那几条平台也只能排队；改完重启服务生效。
    "queue": {
        "concurrency": 5,
    },
    "tts": {
        "workflow_id": "wf_b972fe24e79cafd7f47d",
        "revision_id": "wfr_2ae7421dfd0ffd03671c",
        "text_param": "n3_text",
        # 文件类参数：{参数名: 本地路径}。工作流改版后参数名会变，全写在这里
        # 留空表示「必须选角色或手动上传」，不再默默拿一段测试音去配
        "files": {},
        "voice_param": "node_27_audio",
        "emotion_param": "node_29_audio",
        # 情绪强度全部必填，缺一个提交就失败；总和不能超过 1.5
        # 默认给「开心 0.05、其余 0」：留一点点上扬就够，0.5 出来太兴奋，
        # 以前 happy 0.2 + calm 0.4 又偏平像念稿
        "emotion": {
            "n8_happy": 0.05, "n8_angry": 0.0, "n8_sad": 0.0, "n8_disgusted": 0.0,
            "n8_afraid": 0.0, "n8_melancholic": 0.0, "n8_surprised": 0.0, "n8_calm": 0.0,
        },
        "params": {},
    },
}


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_FILE.exists():
        try:
            saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            for k, v in saved.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
        except ValueError:
            pass
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


@asynccontextmanager
async def lifespan(_: FastAPI):
    log_event("app", f"启动 {version.full_text()}"
                     f"{'（打包版）' if is_frozen() else '（源码模式）'}")
    store.init_db()
    store.keep_warm()          # 常驻一条连接，别让 -wal/-shm 被反复删建
    UPLOADS.mkdir(parents=True, exist_ok=True)
    CHARS_DIR.mkdir(parents=True, exist_ok=True)
    MATERIAL_DIR.mkdir(parents=True, exist_ok=True)
    AI_LIB_DIR.mkdir(parents=True, exist_ok=True)
    store.projects_root().mkdir(parents=True, exist_ok=True)
    try:
        _am = _migrate_ai_library()
        if _am["moved"] or _am["bad"]:
            log_event("ai库", f"AI 成片从素材库搬到 ai库：搬了 {_am['moved']} 个"
                              f"{'，' + str(len(_am['bad'])) + ' 个没搬成' if _am['bad'] else ''}")
    except Exception as e:  # 搬不动不能挡住服务启动，下次再试
        log_event("ai库", f"AI 成片搬家失败：{e}")
    try:
        # 给还没备注的 AI 片补上这一段的口播原文（只补空白/工作流名的，人写的不动）
        _bn = store.backfill_ai_notes()
        if _bn["filled"]:
            log_event("ai库", f"口播原文补进备注：{_bn['filled']} 条")
    except Exception as e:  # 回填失败不影响启动
        log_event("ai库", f"口播原文回填失败：{e}")
    try:
        _mv = store.migrate_project_dirs()
        if _mv["moved"] or _mv["skipped"]:
            log_event("project", f"工程文件夹按日期归位：搬了 {len(_mv['moved'])} 个"
                                 f"{'，' + str(len(_mv['skipped'])) + ' 个被占用留到下次' if _mv['skipped'] else ''}")
    except Exception as e:  # 归位失败不能挡住服务启动
        log_event("project", f"工程文件夹归位失败：{e}")
    try:
        _nf = _normalize_project_folders()
        if _nf["done"] or _nf["bad"]:
            log_event("project", f"工程文件夹结构对齐：{len(_nf['done'])} 处改动"
                                 f"{'，' + str(len(_nf['bad'])) + ' 处没动成' if _nf['bad'] else ''}")
    except Exception as e:
        log_event("project", f"工程文件夹结构对齐失败：{e}")
    if not CONFIG_FILE.exists():
        save_config(DEFAULT_CONFIG)
    # 上次抽帧中途被关掉的会卡在「抽帧中…」，退回来，让他们进补封面名单
    try:
        _stuck = store.reset_stuck_extracting()
        if _stuck:
            log_event("素材", f"{_stuck} 条抽帧中断的素材已重置，页面点「补封面」可续抽")
    except Exception as e:  # noqa: BLE001
        log_event("素材", f"重置抽帧中断状态失败：{e}")
    worker.start_worker()
    threading.Thread(target=_backfill_cuts, daemon=True).start()
    threading.Thread(target=_warm_char_thumbs, daemon=True).start()
    yield


app = FastAPI(title="素材与配音流水线", lifespan=lifespan)


class _NoCacheStatic(StaticFiles):
    """同名文件会被原地覆盖的静态目录用这个挂。

    重新配一段音频、重切一个片段、重跑一次镜头，落盘路径都不变。浏览器对
    没有 Cache-Control 的响应会按 Last-Modified 猜一个新鲜期（通常 10% 存活
    时长），猜中的那段时间内根本不来问 —— 表现就是「重新配了，听的还是上一条」。
    这里统一加 no-cache：本地服务，回一次 304 的成本可以忽略，换来一定拿新的。
    """

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["cache-control"] = "no-cache"
        return resp


app.mount("/static", StaticFiles(directory=WEB), name="static")
# 生成的音频/素材要能被浏览器直接取到，否则前端只能给个 404 链接
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
# 角色图缩略图缓存：原图不动，这里单独放一套小 webp
THUMB_DIR = DATA_DIR / "thumbs" / "char"
THUMB_W_GRID = 420     # 列表卡片 212px 宽，按 2 倍图给
THUMB_W_MODAL = 200    # 弹窗里 84px 的格子，2 倍多一点
app.mount("/media", _NoCacheStatic(directory=DATA_DIR), name="media")
# 素材库单独挂：原片要能拖动进度条预览，StaticFiles 支持 Range
MATERIAL_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/library-files", _NoCacheStatic(directory=MATERIAL_DIR), name="library-files")
# ai库 单独挂：两个库的根不同，URL 也不能混（否则 /library-files 下根本找不到文件）
AI_LIB_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/ai-files", _NoCacheStatic(directory=AI_LIB_DIR), name="ai-files")


# ---------------------------------------------------------------- 退出
# 浏览器模式（--browser / 网页版.bat）没有桌面窗口，关了浏览器服务还在跑。
# 给「停止服务.bat」留一个能正常收尾的出口：置位后 main.py 的看门线程
# 把 uvicorn 的 should_exit 打开，走优雅退出，不硬杀进程。
_shutdown_event = threading.Event()


def shutdown_event() -> threading.Event:
    return _shutdown_event


@app.post("/api/shutdown")
def api_shutdown(request: Request):
    host = (request.client.host if request.client else "") or ""
    if host not in ("127.0.0.1", "::1"):
        raise HTTPException(403, "只允许本机调用")
    _shutdown_event.set()
    return {"ok": True, "msg": "服务正在退出"}



# ---------------------------------------------------------------- 页面
def _page(name: str) -> FileResponse:
    """页面入口统一 no-cache：改完前端普通刷新就生效，不用记得强刷。

    这里只给入口 HTML 用；CSS/JS 走各自的 ?v= 版本号长缓存，别混在一起。
    """
    return FileResponse(WEB / name, headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/")
def index():
    return _page("index.html")


@app.get("/aipic")
def aipic_page():
    """AI 图像处理：照市场那套「选工作流 → 自动出表单 → 提交」，只是按图像场景收窄。

    这里不另写一套提交逻辑 —— 复用 /api/workflows/{wid}/run 和 /api/tasks 轮询，
    少一份会跑偏的副本。
    """
    return _page("aipic.html")


@app.get("/storyboard")
def storyboard_page():
    return _page("storyboard.html")


@app.get("/tasks")
def tasks_page():
    return _page("tasks.html")


@app.get("/characters")
def characters_page():
    return _page("characters.html")


@app.get("/library")
def library_page():
    return _page("library.html")


@app.get("/ai-library")
def ai_library_page():
    """ai库：AI 出的片子（口播段 / 自定义任务）单独看，不再混在素材库里。"""
    return _page("ai-library.html")


@app.get("/library/upload")
def library_upload_page():
    return _page("library-new.html")


@app.get("/settings")
def settings_page():
    return _page("settings.html")


# ---------------------------------------------------------------- 基础
@app.get("/api/version")
def get_version():
    """版本号：页面右上角的小字、设置页「关于」都取这里。

    单独一个接口而不是塞进 /api/config：那个是用户可写的配置，混进只读的
    版本信息，保存时容易被整体回写污染。这里也不碰数据库，永远是毫秒级。
    """
    return {
        "name": version.APP_NAME,
        "version": version.APP_VERSION,
        # 源码模式下 BUILD_DATE 是"上次打包那天"，别当成本版构建日期
        "build": version.BUILD_DATE if is_frozen() else "",
        "text": version.version_text(),
        "full": version.full_text(),
        "frozen": is_frozen(),
        "app_dir": str(ROOT),
    }


@app.get("/api/health")
def health():
    out = {"db": True, "api": False, "msg": "", "version": version.APP_VERSION}
    try:
        worker.get_client().list_workflows(page=1, page_size=1)
        out["api"] = True
    except Exception as e:  # noqa: BLE001
        out["msg"] = str(e)
    out["config"] = load_config()
    out["key_masked"] = chenyu.mask_key(_current_key())
    out["has_key"] = bool(_current_key())
    out["account"] = (load_config().get("account") or {})
    return out


@app.get("/api/config")
def get_config():
    return load_config()


@app.post("/api/config")
def set_config(body: dict = Body(...)):
    cfg = load_config()
    for k, v in (body or {}).items():
        if k == "tts" and isinstance(v, dict):
            cfg["tts"].update(v)
        else:
            cfg[k] = v
    save_config(cfg)
    worker.reset_client()
    return cfg


# ---------------------------------------------------------------- 设置（API Key / 账号）
def _current_key() -> str:
    saved = chenyu.read_env()
    return saved.get("CHENYU_API_KEY") or os.environ.get("CHENYU_API_KEY", "")


def _current_base() -> str:
    """接口地址：api.env 里填了就用作私有部署，没填用内置默认值。"""
    return chenyu.current_base_url()


@app.get("/api/settings")
def get_settings():
    cfg = load_config()
    key = _current_key()
    return {
        "base_url": _current_base(),
        "base_url_default": chenyu.DEFAULT_BASE_URL,
        "has_key": bool(key),
        "key_masked": chenyu.mask_key(key),
        "env_file": str(chenyu.ENV_FILE.relative_to(ROOT)),
        "account": cfg.get("account") or {},
        "port": cfg.get("port"),
        "projects_root": cfg.get("projects_root") or "",
        "projects_root_actual": str(store.projects_root()),
        "paths": store.path_settings(),
        "tts": cfg.get("tts") or {},
        "llm": llm.public_config(),
        "vision": llm.public_vision_config(),
    }


@app.post("/api/settings")
def save_settings(body: dict = Body(...)):
    """保存 API Key / 接口地址 / 我的账号 / 分镜模型。Key 写进 config/api.env，不进代码。"""
    env_updates: dict = {}
    raw_key = (body.get("api_key") or "").strip()
    if raw_key and "…" not in raw_key and "*" not in raw_key:
        env_updates["CHENYU_API_KEY"] = raw_key
    base = (body.get("base_url") or "").strip()
    base_clear: list[str] = []
    if base:
        env_updates["CHENYU_BASE_URL"] = base.rstrip("/")
    else:
        # 清空输入框 = 退回内置默认地址，而不是留一条空记录继续报错
        base_clear.append("CHENYU_BASE_URL")
    if env_updates or base_clear:
        chenyu.write_env(env_updates, remove=base_clear)

    cfg = load_config()
    saved_llm: list[str] = []
    l = body.get("llm")
    if isinstance(l, dict):
        cur = dict(cfg.get("llm") or {})
        lk = (l.get("api_key") or "").strip()
        if lk and "…" not in lk and "*" not in lk:
            chenyu.write_env({"LLM_API_KEY": lk})
            saved_llm.append("LLM_API_KEY")
        for k, cast in (("provider", str), ("base_url", str), ("model", str)):
            if k in l and l[k] is not None:
                cur[k] = cast(l[k]).strip()
        cur["base_url"] = str(cur.get("base_url") or "").rstrip("/")
        if "temperature" in l and l["temperature"] is not None:
            try:
                cur["temperature"] = max(0.0, min(1.5, float(l["temperature"])))
            except (TypeError, ValueError):
                pass
        if "json_mode" in l:
            cur["json_mode"] = bool(l["json_mode"])
        if "enabled" in l:
            cur["enabled"] = bool(l["enabled"])
        cfg["llm"] = cur
    v = body.get("vision")
    if isinstance(v, dict):
        cur_v = dict(cfg.get("vision") or {})
        vk = (v.get("api_key") or "").strip()
        if vk and "…" not in vk and "*" not in vk:
            chenyu.write_env({"VISION_API_KEY": vk})
            saved_llm.append("VISION_API_KEY")
        for k in ("provider", "base_url", "model"):
            if k in v and v[k] is not None:
                cur_v[k] = str(v[k]).strip()
        cur_v["base_url"] = str(cur_v.get("base_url") or "").rstrip("/")
        if "max_side" in v and v["max_side"] is not None:
            try:
                cur_v["max_side"] = max(256, min(2048, int(v["max_side"])))
            except (TypeError, ValueError):
                pass
        if "enabled" in v:
            cur_v["enabled"] = bool(v["enabled"])
        cfg["vision"] = cur_v
    acc = body.get("account")
    if isinstance(acc, dict):
        cfg["account"] = {
            "owner_user_id": int(acc.get("owner_user_id") or 0),
            "owner_name": str(acc.get("owner_name") or "").strip(),
        }
        if cfg["account"]["owner_user_id"] < 0:
            cfg["account"]["owner_user_id"] = 0
    if body.get("port"):
        cfg["port"] = int(body["port"])
    if "projects_root" in body:
        root = str(body.get("projects_root") or "").strip().strip('"')
        if root:
            p = Path(root).expanduser()
            if not p.is_absolute():
                p = ROOT / p
            try:
                p.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise HTTPException(400, f"这个目录建不出来：{e}")
            root = str(p)
        cfg["projects_root"] = root
    # 数据目录：素材库 / ai库 / 角色库 / 工程 都能指到别的盘。
    # 只写进配置，运行时按新路径读写要重启 —— 静态文件挂载是启动时绑的。
    if isinstance(body.get("paths"), dict):
        labels = {"library": "素材库", "ai_library": "ai库",
                  "characters": "角色库", "projects": "工程"}
        defaults = {"library": store.DEFAULT_LIBRARY_DIR,
                    "ai_library": store.DEFAULT_AI_LIBRARY_DIR,
                    "characters": store.DEFAULT_CHARS_DIR,
                    "projects": store.DEFAULT_PROJECTS_DIR}
        paths = dict(cfg.get("paths") or {})
        for key in labels:
            if key not in body["paths"]:
                continue
            raw = str(body["paths"].get(key) or "").strip().strip('"')
            if not raw:
                paths.pop(key, None)        # 清空 = 回到默认目录
                continue
            p = Path(raw).expanduser()
            if not p.is_absolute():
                p = ROOT / p
            try:
                p.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise HTTPException(400, f"{labels[key]} 这个目录建不出来：{e}")
            paths[key] = str(p.resolve())
        # 互相套起来会把"按目录扫描""迁移""导出"全搅乱，直接在保存时拦住
        finals: dict[str, Path] = {}
        for key in labels:
            raw = paths.get(key)
            if raw:
                p = Path(raw).expanduser()
                finals[key] = p.resolve() if p.is_absolute() else (ROOT / p).resolve()
            else:
                finals[key] = defaults[key].resolve()
        keys = list(labels)
        for i, a in enumerate(keys):
            for b in keys[i + 1:]:
                pa, pb = finals[a], finals[b]
                if pa == pb or pa in pb.parents or pb in pa.parents:
                    raise HTTPException(400, f"{labels[a]} 和 {labels[b]} 不能是同一个目录，"
                                             "也不能互相包含")
        cfg["paths"] = paths
        cfg["projects_root"] = paths.get("projects", "")   # 老字段同步一份，别处还在读
    save_config(cfg)
    worker.reset_client()

    out = get_settings()
    out["saved"] = sorted(env_updates) + saved_llm
    return out


@app.post("/api/settings/open-dir")
def open_data_dir(body: dict = Body(...)):
    """在资源管理器里打开某个数据目录（不存在就建）。搬文件、对路径都用它。"""
    key = str(body.get("key") or "").strip()
    st = store.path_settings().get(key)
    if not st:
        raise HTTPException(400, "不认识的目录")
    p = Path(st["actual"])
    try:
        p.mkdir(parents=True, exist_ok=True)
        os.startfile(str(p))          # noqa: S606  —— 本机工具，弹资源管理器
    except OSError as e:
        raise HTTPException(400, f"打不开：{e}")
    return {"ok": True, "dir": str(p)}


@app.post("/api/settings/move-dir")
def move_data_dir(body: dict = Body(...)):
    """把默认目录里的东西搬到设置里指定的目录。

    库里存的全是相对路径（相对各自库根），所以整个根目录搬过去记录就对得上。
    已经有同名子项的跳过：不覆盖、不合并，留给人工判断谁对。
    """
    key = str(body.get("key") or "").strip()
    st = store.path_settings().get(key)
    if not st:
        raise HTTPException(400, "不认识的目录")
    if not st["custom"]:
        raise HTTPException(400, "这个目录还是默认位置，没有可搬的目标")
    src, dst = Path(st["default"]), Path(st["actual"])
    try:
        if src.resolve() == dst.resolve():
            raise HTTPException(400, "源目录和目标目录是同一个")
    except OSError:
        pass
    if not src.is_dir():
        raise HTTPException(400, "默认目录不存在，没东西可搬")
    dst.mkdir(parents=True, exist_ok=True)
    moved, skipped = 0, []
    for item in sorted(src.iterdir()):
        t = dst / item.name
        if t.exists():
            skipped.append(item.name)
            continue
        try:
            shutil.move(str(item), str(t))
            moved += 1
        except OSError as e:
            skipped.append(f"{item.name}（{e}）")
    log_event("目录迁移", f"{st['label']}：搬到 {dst}，成功 {moved}，跳过 {len(skipped)}")
    return {"ok": True, "moved": moved, "skipped": skipped,
            "src": str(src), "dst": str(dst)}


@app.post("/api/settings/llm/test")
def test_llm(body: dict = Body(default={})):
    """用表单里填的（或已保存的）配置试一次，返回延迟和模型原话。"""
    body = body or {}
    return llm.test(key=body.get("api_key"), base_url=body.get("base_url"),
                    model=body.get("model"), provider=body.get("provider"))


@app.post("/api/settings/vision/test")
def test_vision(body: dict = Body(default={})):
    """试视觉模型：真发一张小图过去，看它能不能收图。

    只发文字测不出"支持不支持看图"，很多模型文字通了、一给图就 400。
    """
    body = body or {}
    key = (body.get("api_key") or "").strip() or llm.get_vision_key()
    base = (body.get("base_url") or "").strip() or llm.get_vision_config().get("base_url") or ""
    model = (body.get("model") or "").strip() or llm.get_vision_config().get("model") or ""
    if not key or not base or not model:
        return {"ok": False, "error": "Key / 接口地址 / 模型名 至少要能凑齐一套"}

    # 1×1 的纯色 PNG，够让接口走一遍图像通道了
    tiny = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4"
            "nGP4z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg==")
    t0 = time.time()
    try:
        r = llm.chat([{"role": "user", "content": [
            {"type": "text", "text": "这张图是什么颜色？只回一个词。"},
            {"type": "image_url", "image_url": {"url": tiny}},
        ]}], model=model, base_url=base, key=key, temperature=0, json_mode=False,
            timeout=60, max_tokens=20)
    except llm.LLMError as e:
        return {"ok": False, "error": f"{e.msg}{('：' + e.detail) if e.detail else ''}"}
    return {"ok": True, "elapsed": round(time.time() - t0, 2), "model": r.get("model"),
            "reply": (r.get("content") or "").strip()[:40]}


@app.post("/api/settings/test")
def test_settings(body: dict = Body(default={})):
    """用表单里填的（或已保存的）key 试一次，返回连通性、余额、市场数量。"""
    key = (body.get("api_key") or "").strip()
    if not key or "…" in key or "*" in key:
        key = None
    base = (body.get("base_url") or "").strip() or None
    try:
        client = chenyu.ChenyuClient(api_key=key, base_url=base)
        data = client.list_workflows(page=1, page_size=1)
        out = {"ok": True, "error": "", "total": data.get("total") or 0,
               "balance": None, "card_balance": None}
        try:
            bal = client.balance()
            out["balance"] = bal.get("balance")
            out["card_balance"] = bal.get("card_balance")
        except chenyu.ChenyuError:
            pass
        return out
    except chenyu.ChenyuError as e:
        return {"ok": False, "error": str(e), "total": 0}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e), "total": 0}


def _all_workflows(keyword: str = "", tag: str = "", max_pages: int = 6) -> list:
    """翻页取全量（当前市场约 150 个，2 页就够）。"""
    client = worker.get_client()
    items: list = []
    page, size = 1, 100
    while page <= max_pages:
        d = client.list_workflows(keyword, tag, page, size)
        batch = d.get("items") or []
        items.extend(batch)
        total = d.get("total") or 0
        if len(batch) < size or len(items) >= total:
            break
        page += 1
    return items


@app.get("/api/owners")
def list_owners(keyword: str = ""):
    """市场里出现过的所有发布者，给设置页选「我的账号」用。"""
    try:
        items = _all_workflows(keyword)
    except chenyu.ChenyuError as e:
        raise HTTPException(502, str(e))
    stat: dict = {}
    for w in items:
        o = w.get("owner") or {}
        uid = int(o.get("user_id") or 0)
        if not uid:
            continue
        rec = stat.setdefault(uid, {"user_id": uid,
                                    "name": o.get("display_name") or f"用户{uid}",
                                    "count": 0})
        rec["count"] += 1
    return {"items": sorted(stat.values(), key=lambda x: -x["count"])}


@app.get("/api/unpublished")
def unpublished_workflows():
    """跑过、但市场里查不到的工作流 —— 就是自己的草稿，接口读不到也提交不了。"""
    try:
        client = worker.get_client()
        market = {w.get("workflow_id") for w in _all_workflows()}
    except chenyu.ChenyuError as e:
        raise HTTPException(502, str(e))

    seen: dict = {}
    page = 1
    while page <= 5:
        try:
            d = client.list_runs(page, 100)
        except chenyu.ChenyuError:
            break
        batch = d.get("items") or []
        for r in batch:
            wid = r.get("workflow_id")
            if not wid or wid in market:
                continue
            rec = seen.setdefault(wid, {"workflow_id": wid,
                                        "title": r.get("title") or wid,
                                        "status": r.get("run_status") or "",
                                        "at": r.get("created_at") or "",
                                        "runs": 0})
            rec["runs"] += 1
            if (r.get("created_at") or "") > rec["at"]:
                rec["at"] = r.get("created_at") or rec["at"]
                rec["status"] = r.get("run_status") or rec["status"]
        if len(batch) < 100:
            break
        page += 1

    items = sorted(seen.values(), key=lambda x: x["at"], reverse=True)
    return {"items": items,
            "hint": "这些是你的草稿工作流。开放接口只认已发布的，草稿读不到详情、"
                    "也提交不了运行。去晨羽控制台点「发布」（可以不公开）之后才可用。"}


# ---------------------------------------------------------------- 收藏
@app.get("/api/favorites")
def get_favorites():
    items = store.list_favorites()
    return {"items": items, "ids": [i["workflow_id"] for i in items]}


@app.post("/api/favorites")
def post_favorite(body: dict = Body(...)):
    wid = (body.get("workflow_id") or "").strip()
    if not wid:
        raise HTTPException(400, "缺少 workflow_id")
    store.add_favorite(
        wid,
        title=body.get("title") or "",
        description=body.get("description") or "",
        owner_name=body.get("owner_name") or "",
        quote_amount=str(body.get("quote_amount") or ""),
        note=body.get("note") or "",
    )
    return {"ok": True, "ids": sorted(store.favorite_ids())}


@app.delete("/api/favorites/{wid}")
def delete_favorite(wid: str):
    store.remove_favorite(wid)
    return {"ok": True, "ids": sorted(store.favorite_ids())}


# ---------------------------------------------------------------- 工作流市场
@app.get("/api/workflows")
def list_workflows(keyword: str = "", tag: str = "", page: int = 1, page_size: int = 24,
                   mine: int = 0, owner: int = 0):
    cfg = load_config()
    my_id = int((cfg.get("account") or {}).get("owner_user_id") or 0)
    favs = sorted(store.favorite_ids())

    if mine and not my_id:
        return {"items": [], "total": 0, "page": 1, "need_owner": True,
                "owner": {"user_id": 0, "name": ""}, "my_id": 0, "fav_ids": favs}

    # 只看某个发布者：接口没有服务端筛选，本地按 owner 过滤
    target = my_id if mine else owner
    if target:
        try:
            items = _all_workflows(keyword, tag)
        except chenyu.ChenyuError as e:
            raise HTTPException(502, str(e))
        picked = [w for w in items if int(((w.get("owner") or {}).get("user_id")) or 0) == target]
        start = max(page - 1, 0) * page_size
        return {"items": picked[start:start + page_size], "total": len(picked),
                "page": page, "need_owner": False, "fav_ids": favs,
                "owner": {"user_id": target,
                          "name": (cfg.get("account") or {}).get("owner_name", "") if mine else ""}}

    try:
        data = worker.get_client().list_workflows(keyword, tag, page, page_size)
    except chenyu.ChenyuError as e:
        raise HTTPException(502, str(e))
    items = data.get("items") or []
    return {"items": items, "total": data.get("total") or 0, "page": page,
            "my_id": my_id, "fav_ids": favs}


_TAG_CACHE = {"at": 0.0, "items": []}


@app.get("/api/workflow-tags")
def workflow_tags():
    """全市场标签计数。

    卡片是一页一页拉的，标签栏不能只用这一页的标签拼——那样搜过一次之后
    剩下的标签就再也点不到了。这里单独把全量翻一遍，缓存 10 分钟。
    """
    if _TAG_CACHE["items"] and time.time() - _TAG_CACHE["at"] < 600:
        return {"items": _TAG_CACHE["items"]}
    try:
        items = _all_workflows()
    except chenyu.ChenyuError as e:
        raise HTTPException(502, str(e))
    cnt: dict = {}
    for w in items:
        for t in (w.get("tags") or []):
            if t:
                cnt[t] = cnt.get(t, 0) + 1
    out = [{"name": k, "count": v}
           for k, v in sorted(cnt.items(), key=lambda x: (-x[1], x[0]))]
    _TAG_CACHE.update({"at": time.time(), "items": out})
    return {"items": out}


@app.get("/api/workflows/{wid}")
def workflow_detail(wid: str):
    try:
        d = worker.get_client().get_workflow(wid)
    except chenyu.ChenyuError as e:
        raise HTTPException(502, str(e))
    fields = manifest.build_form_fields(d.get("editable_parameter_manifest"))
    aishot._pair_enables(fields)      # 标出跟着素材槽走的 enabled 开关
    return {"detail": d, "fields": fields, "roles": manifest.detect_roles(fields),
            "favorited": wid in store.favorite_ids()}


@app.post("/api/workflows/{wid}/run")
def run_workflow(wid: str, body: dict = Body(...)):
    """通用提交：后端重新读 manifest，避免前端传错类型。"""
    try:
        d = worker.get_client().get_workflow(wid)
    except chenyu.ChenyuError as e:
        raise HTTPException(502, str(e))

    fields = manifest.build_form_fields(d.get("editable_parameter_manifest"))
    aishot._pair_enables(fields)
    by_name = {f["name"]: f for f in fields}
    values = body.get("values") or {}

    uploads: dict = {}
    clean_values = {}
    for name, raw in values.items():
        f = by_name.get(name)
        if not f:
            continue
        if f["kind"] == "file":
            p = str(raw or "").strip()
            if p:
                uploads[name] = {"path": p, "media_type": f.get("media_type") or "file"}
            continue
        clean_values[name] = raw

    # 多参考图工作流：每个可选槽是 node_x_image + node_x_enabled 一对，开关默认 false，
    # 只传图不开开关等于素材被丢在门外。按「这一路到底传没传」自动写，
    # 和分镜弹窗同一条规则，界面上就不必摆一排同名开关给人挑。
    turned = _auto_enable_slots(fields, uploads, clean_values)

    try:
        # 文件参数由 worker 上传后换成 asset:// 再塞，不能参与 build_inputs 的必填校验
        inputs = manifest.build_inputs([f for f in fields if f["kind"] != "file"], clean_values)
    except ValueError as e:
        raise HTTPException(400, str(e))

    payload = {
        "workflow_id": wid,
        "revision_id": d.get("revision_id", ""),
        "inputs": inputs,
        "uploads": uploads,
        "accept_external_cost_risk": bool(d.get("may_incur_external_model_cost")),
    }
    tid = store.create_task("workflow_run", label=d.get("title") or wid, payload=payload)
    return {"task_id": tid, "inputs": inputs, "uploads": list(uploads),
            "enabled_slots": turned}


@app.post("/api/stage")
async def stage_file(file: UploadFile = File(...)):
    """把本地文件先存到 data/uploads，提交时再由 worker 上传到晨羽。

    顺手探一下时长、给个能直接播放的地址：AI 弹窗里上传完就要能预览，
    不能传完只显示一个文件名。
    """
    UPLOADS.mkdir(parents=True, exist_ok=True)
    safe = Path(file.filename or "upload.bin").name
    dest = UPLOADS / f"{uuid.uuid4().hex[:8]}_{safe}"
    with dest.open("wb") as fh:
        shutil.copyfileobj(file.file, fh)
    dur = 0.0
    if dest.suffix.lower() in (".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".flv",
                               ".mp3", ".m4a", ".wav", ".flac", ".aac", ".ogg"):
        try:
            dur = float(media.probed_duration(dest) or 0)
        except Exception:  # noqa: BLE001 探不出时长不影响上传本身
            dur = 0.0
    rel = worker.rel(dest)
    return {"path": rel, "name": safe, "size": dest.stat().st_size,
            "duration": round(dur, 3), "url": _media_url(rel)}


@app.get("/api/image-result")
def image_result(url: str = "", name: str = "", probe: int = 0):
    """把平台出图转成附件下载。

    出图地址在第三方域，浏览器里 `<a download>` 跨域无效，点「下载」只会
    新开一个标签页看大图；WebView2 下更糟，什么都不发生。所以走服务端转发，
    带 Content-Disposition: attachment，落盘才有文件名。

    probe=1 只取 1 个字节，给前端提交前探活（4xx/超时当场报错，别下个空文件）。
    """
    import urllib.request

    u = str(url or "").strip()
    if not u.lower().startswith(("http://", "https://")):
        raise HTTPException(400, "url 必须是 http/https")
    req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
    try:
        resp = urllib.request.urlopen(req, timeout=30)
    except Exception as e:  # noqa: BLE001 网络层什么都可能抛
        raise HTTPException(502, f"取图失败：{e}")

    if probe:
        resp.read(1)
        resp.close()
        return {"ok": True, "size": resp.headers.get("Content-Length")}

    ctype = resp.headers.get("Content-Type") or "application/octet-stream"
    if name:
        # 前端给的常是「工作流名_01」，没扩展名；按 URL 里的后缀补，别把 jpg 存成 .png
        base = Path(name).stem or "image"
        suffix = Path(name).suffix or Path(urlparse(u).path).suffix or ".png"
        if len(suffix) > 6 or not suffix.startswith("."):
            suffix = ".png"
        disp = f"attachment; filename*=UTF-8''{quote(_safe_name(base) + suffix)}"
    else:
        disp = "attachment"

    def _iter():
        try:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            resp.close()

    return StreamingResponse(_iter(), media_type=ctype,
                             headers={"Content-Disposition": disp})


@app.post("/api/video-strip-audio")
def video_strip_audio(body: dict):
    """把参考视频的音轨剥掉，给不想让原声混进成片的镜头用。

    这个工作流（以及市场上 155 个里任何一个）都没有"禁用参考视频音轨"的参数，
    平台只按视频文件本身走，所以只能上传前处理：
    -c copy 只换封装不重编码，几百兆也就一两秒；结果按「文件名+大小」缓存，
    同一段视频反复用只做一次。本来就无声的视频直接回原路径，不做无用文件。
    """
    src_rel = str((body or {}).get("path") or "").strip()
    if not src_rel:
        raise HTTPException(400, "缺少 path")
    p = (ROOT / src_rel).resolve()
    try:
        p.relative_to(ROOT)
    except ValueError:
        raise HTTPException(400, "路径不在工程目录内")
    if not p.is_file():
        raise HTTPException(404, "文件不存在")

    probe = media.run([media.ffprobe(), "-v", "error", "-select_streams", "a",
                       "-show_entries", "stream=index", "-of", "csv=p=0", str(p)], timeout=60)
    if not (probe.stdout or "").strip():
        return {"path": src_rel, "url": _media_url(src_rel), "muted": False,
                "cached": True, "note": "这条本来就没有音轨"}

    out_dir = DATA_DIR / "tmp"
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"mute_{p.stem}_{p.stat().st_size}.mp4"
    if dest.exists() and dest.stat().st_size > 0:
        rel = worker.rel(dest)
        return {"path": rel, "url": _media_url(rel), "muted": True, "cached": True,
                "duration": round(float(media.probed_duration(dest) or 0), 3)}

    # 先试 copy（快）；vp9/av1 之类塞不进 mp4 时再退回重编码
    r = media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                   "-i", str(p), "-c", "copy", "-an", "-movflags", "+faststart",
                   str(dest)], timeout=300)
    if r.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        r = media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                       "-i", str(p), "-an", "-c:v", "libx264", "-preset", "veryfast",
                       "-crf", "20", "-movflags", "+faststart", str(dest)], timeout=1800)
    if r.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        raise HTTPException(500, "去音轨失败：" + (r.stderr or "")[-300:])

    rel = worker.rel(dest)
    return {"path": rel, "url": _media_url(rel), "muted": True, "cached": False,
            "size": dest.stat().st_size,
            "duration": round(float(media.probed_duration(dest) or 0), 3)}


# ---------------------------------------------------------------- 任务
def _task_prompt(t: dict) -> dict | None:
    """这条 AI 任务用过的提示词：自己写的那版 + 实际提交的那版。

    老任务（加这个记录之前建的）payload 里只有上游 inputs，没有原稿，
    就把最长的那段文本当提交版（提示词本来就是最长那个字段）。
    界面要能看出「这条没存原稿」，而不是以为原稿是空的。
    """
    if t.get("kind") != "shot_ai":
        return None
    p = t.get("payload") or {}
    used = str(p.get("prompt_used") or "").strip()
    orig = str(p.get("prompt_orig") or "").strip()
    if not used:
        cands = [v for v in (p.get("inputs") or {}).values()
                 if isinstance(v, str) and v.strip()]
        used = max(cands, key=len) if cands else ""
    if not used and not orig:
        return None
    return {"orig": orig, "used": used, "optimized": bool(p.get("prompt_opt"))}


@app.get("/api/tasks")
def list_tasks(storyboard_id: str = "", limit: int = 200, kind: str = "",
               start: str = "", end: str = ""):
    """start / end 是 YYYY-MM-DD，按提交日期筛。"""
    items = store.list_tasks(storyboard_id or None,
                             limit * 2 if kind else limit,
                             start=start, end=end, kind=kind)
    if kind:
        items = items[:limit]
    # 总列表要跨工程，光有 sid 认不出是哪一条片子，带上工程名
    titles = store.storyboard_titles([t.get("storyboard_id") for t in items])
    for t in items:
        t["status_cn"] = STATUS_CN.get(t["status"], t["status"])
        p = t.get("payload") or {}
        t["sb_title"] = titles.get(t.get("storyboard_id") or "", "")
        t["shot_id"] = p.get("shot_id") or ""
        t["workflow_title"] = p.get("workflow_title") or ""
        t["seg_index"] = t.get("segment_index")
        t["prompt"] = _task_prompt(t)
    return {"items": items, "counts": store.count_by_status(),
            "worker": worker.stats()}


@app.get("/api/tasks/stats")
def tasks_stats(start: str = "", end: str = "", days: int = 0):
    """按天汇总消耗。days>0 时表示「最近 N 天」，start/end 显式给了就用显式的。

    单独走一个接口，是因为「每天花了多少」要看全部历史，
    不能只算列表现存的那 300 条。
    """
    if days and not (start or end):
        end = datetime.now().strftime("%Y-%m-%d")
        start = (datetime.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    rows = store.task_days(start, end)
    total = {
        "n": sum(d["n"] for d in rows),
        "ok": sum(d["ok"] for d in rows),
        "failed": sum(d["failed"] for d in rows),
        "cost": round(sum(d["cost"] for d in rows), 4),
    }
    paid_days = [d for d in rows if d["cost"] > 0]
    total["avg_day"] = round(total["cost"] / len(paid_days), 4) if paid_days else 0
    total["paid_days"] = len(paid_days)
    return {"days": rows, "total": total, "range": {"start": start, "end": end}}


@app.get("/api/tasks/{tid}")
def task_detail(tid: str):
    t = store.get_task(tid)
    if not t:
        raise HTTPException(404, "任务不存在")
    t["status_cn"] = STATUS_CN.get(t["status"], t["status"])
    t["prompt"] = _task_prompt(t)
    return t


@app.post("/api/tasks/{tid}/retry")
def retry_task(tid: str):
    if not store.get_task(tid):
        raise HTTPException(404, "任务不存在")
    store.update_task(tid, status="pending", error="", progress=0, phase="")
    return {"ok": True}


@app.post("/api/tasks/{tid}/rerun")
def rerun_task(tid: str):
    """用原任务的参数重新生成一次（不是原地重试）。

    取消掉的、跑失败的、出片不满意的，都靠它：payload 里存着提交时的
    工作流 + 全部参数 + 素材路径，原样复制成一条新任务，人不用重选一遍。
    原地 retry 只对 failed 有意义；已成功/已取消的任务要重跑就得新建。
    """
    t = store.get_task(tid)
    if not t:
        raise HTTPException(404, "任务不存在")
    if t.get("kind") != "shot_ai":
        raise HTTPException(400, "只有 AI 出画面任务能这样重跑")
    p = copy.deepcopy(t.get("payload") or {})
    sid = p.get("sid") or t.get("storyboard_id") or ""
    shot_id = str(p.get("shot_id") or "")
    if not p.get("workflow_id"):
        raise HTTPException(400, "这条任务没留下工作流，没法原样重跑")
    try:
        sb, _doc, shot = _ai_shot(sid, shot_id)
    except HTTPException as e:
        raise HTTPException(409, f"这个镜头已经没了（{e.detail}）")
    # 素材要还在，否则提交上去也是白跑一趟，还照样扣钱
    for spec in (p.get("uploads") or {}).values():
        fp = ROOT / str(spec.get("path") or "")
        if not spec.get("path") or not fp.exists():
            raise HTTPException(409, f"原参数里的素材「{spec.get('path') or '?'}」已经不在了，"
                                     "用「改参数」打开窗口重新选一下")
    p.update({
        "sid": sid,
        "shot_id": shot_id,
        "seg_index": int(shot.get("seg_index") or 0),
        "seg_uid": shot.get("uid") or "",
        "shot_duration": float(shot.get("duration") or 0),
        "rerun_of": tid,
    })
    label = f"{sb.get('title') or sid} · {shot_id} AI 重新生成"
    new_tid = store.create_task("shot_ai", label=label, payload=p,
                                storyboard_id=sid,
                                segment_index=int(shot.get("seg_index") or 0))
    log_event("ai-run", f"重跑 {tid} → {new_tid} {sid}/{shot_id} "
                        f"wf={p.get('workflow_title')}")
    return {"task_id": new_tid, "of": tid}


@app.post("/api/tasks/{tid}/drop")
def drop_task(tid: str):
    if not store.get_task(tid):
        raise HTTPException(404, "任务不存在")
    store.update_task(tid, status="dropped")
    return {"ok": True}


@app.post("/api/tasks/{tid}/cancel")
def cancel_task(tid: str):
    """取消一个任务。

    未提交（pending）→ 直接从队列撤掉，一分钱不花。
    已提交 → 有控制台 token 就调私有接口真撤回；没有就只能本地作废，
             平台那边继续跑、照会计费（公开 API 没有取消能力）。
    """
    t = store.get_task(tid)
    if not t:
        raise HTTPException(404, "任务不存在")
    return _cancel_one(t)


@app.post("/api/tasks/cancel-open")
def cancel_open_tasks(storyboard_id: str = ""):
    """把这个工程里所有没结束的任务一起取消。"""
    items = store.list_tasks(storyboard_id or None, limit=500)
    out = []
    for t in items:
        if t["status"] in ("pending", "submitted", "running"):
            out.append(_cancel_one(t))
    return {"items": out, "count": len(out)}


def _cancel_one(t: dict) -> dict:
    tid = t["id"]
    if t["status"] in ("succeeded", "failed", "cancelled", "dropped"):
        return {"id": tid, "ok": False,
                "msg": f"已经是「{STATUS_CN.get(t['status'], t['status'])}」，不用取消"}

    if t["status"] == "pending":
        store.update_task(tid, status="cancelled", progress=0,
                          error="已取消（还没提交，没有产生费用）")
        return {"id": tid, "ok": True, "mode": "local", "msg": "已取消，未提交所以没花钱"}

    token = ((load_config().get("chenyu") or {}).get("web_token") or "").strip()
    run_id = t.get("run_order_id") or ""
    if token and run_id:
        try:
            chenyu.ChenyuClient().cancel_run(run_id, token)
            store.update_task(tid, status="cancelled", progress=0,
                              error="已在平台取消")
            return {"id": tid, "ok": True, "mode": "platform", "msg": "已在平台取消"}
        except chenyu.ChenyuError as e:
            store.update_task(tid, status="cancelled", progress=0,
                              error=f"本地作废（平台取消失败：{e.msg}）")
            return {"id": tid, "ok": True, "mode": "local",
                    "msg": f"平台取消失败：{e.msg}"}

    store.update_task(tid, status="cancelled", progress=0,
                      error="本地作废：已提交平台，若仍在跑会计费；填了控制台 token 才能真正撤回")
    return {"id": tid, "ok": True, "mode": "local",
            "msg": "已本地作废（没配控制台 token，平台任务撤不回）"}


# ---------------------------------------------------------------- 角色库
@app.get("/api/character-categories")
def list_character_categories():
    return {"items": store.list_categories()}


@app.post("/api/character-categories")
def create_character_category(body: dict = Body(...)):
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "分类名称不能为空")
    return store.add_category(name)


@app.patch("/api/character-categories/order")
def reorder_character_categories(body: dict = Body(...)):
    """拖完排序一次提交：传当前完整顺序的 id 数组。"""
    ids = [str(x) for x in (body.get("ids") or []) if str(x).strip()]
    if not ids:
        raise HTTPException(400, "没有要排序的品类")
    store.reorder_categories(ids)
    return {"ok": True, "items": store.list_categories()}


@app.patch("/api/character-categories/{cid}")
def update_character_category(cid: str, body: dict = Body(...)):
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "分类名称不能为空")
    store.rename_category(cid, name)
    return {"ok": True}


@app.get("/api/character-categories/{cid}/impact")
def category_delete_impact(cid: str):
    """删品类前的影响面：多少素材/原片/角色/工程会被牵连，磁盘占多少。"""
    info = store.category_impact(cid)
    if not info:
        raise HTTPException(404, "品类不存在")
    roots = _cat_roots(cid)
    files = size = 0
    for r in roots:
        a, b = _dir_stats(r)
        files += a
        size += b
    info["files"] = files
    info["bytes"] = size
    info["folders"] = [r.name for r in roots]
    return info


_PURGE_JOBS: dict[str, dict] = {}


@app.delete("/api/character-categories/{cid}")
def remove_character_category(cid: str, confirm: int = 0):
    """删品类 = 连素材一起删，必须带 confirm=1 才会真的动手。

    库里的记录当场删干净（毫秒级），磁盘上的原片/切片/帧图交给后台慢慢删：
    上千个文件逐个 unlink 要十几分钟，卡在请求里前端会一直转圈。
    """
    info = store.category_impact(cid)
    if not info:
        raise HTTPException(404, "品类不存在")
    if not confirm:
        raise HTTPException(409, "删除品类会连带删掉该品类下所有素材，先确认影响面再删")

    roots = _cat_roots(cid)          # 先记下目录，记录删完就推不出来了
    res = store.delete_category_cascade(cid)
    job = {"state": "running", "name": res.get("name") or info.get("name") or "",
           "done": 0, "total": 0, "files": 0, "bytes": 0, "failed": 0,
           "removed": res, "folders": [r.name for r in roots]}
    _PURGE_JOBS[cid] = job
    if not roots:
        job.update(state="done")

    def run() -> None:
        try:
            files = size = failed = 0
            for r in roots:
                one = _purge_tree(
                    r, progress=lambda d, t: job.update(done=files + d, total=t))
                files += one["files"]
                size += one["bytes"]
                failed += one["failed"]
            job.update(state="done", done=files, total=files, files=files,
                       bytes=size, failed=failed)
        except BaseException as e:      # 线程里没人接异常，自己收
            job.update(state="error", error=str(e)[:300])

    if roots:
        threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "removed": res, "job": job,
            "folders": job["folders"]}


@app.get("/api/character-categories/{cid}/purge-status")
def category_purge_status(cid: str):
    """磁盘清理进度。前端删完轮询这个，不看也不影响。"""
    return _PURGE_JOBS.get(cid) or {"state": "none"}


@app.get("/api/characters")
def list_characters(category: str = ""):
    return {"items": store.list_characters(category)}


@app.get("/api/characters/{cid}")
def get_character(cid: str):
    """单个角色的最新记录。

    列表是页面上一次加载时的快照，传完图不重新拉列表就还是旧的；
    打开编辑弹窗时用这个接口现取，才不会「传上去了但再点进去看不到」。
    """
    rec = store.get_character(cid)
    if not rec:
        raise HTTPException(404, "角色不存在")
    return rec


@app.post("/api/characters")
def create_character(body: dict = Body(...)):
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "角色名称不能为空")
    cid = "chr_" + uuid.uuid4().hex[:10]
    rec = store.upsert_character(cid, name=name,
                                 category_id=(body.get("category_id") or "").strip(),
                                 note=(body.get("note") or "").strip())
    (CHARS_DIR / cid).mkdir(parents=True, exist_ok=True)
    return rec


def _char_files(rec: dict | None) -> set[str]:
    """一条角色记录牵着的所有磁盘文件（相对项目根，统一成正斜杠）。"""
    out: set[str] = set()
    if not rec:
        return out
    for key in ("ref_images", "stills"):
        for p in rec.get(key) or []:
            q = p if isinstance(p, str) else (p or {}).get("path", "")
            if q:
                out.add(str(q).replace("\\", "/"))
    if rec.get("voice_ref"):
        out.add(str(rec["voice_ref"]).replace("\\", "/"))
    ea = rec.get("emotion_audios") or {}
    for v in (ea.values() if isinstance(ea, dict) else []):
        if isinstance(v, str) and v:
            out.add(v.replace("\\", "/"))
    return out


def _safe_unlink(p: Path) -> bool:
    """删一个文件，删不掉就当没这回事，返回是否真删了。

    为什么不能直接 unlink 就完事：WorkBuddy 那类沙箱会给 Python 装一个
    sitecustomize 钩子，把 unlink 改道回收站，并且「一个回合里删超过 50 个」
    就抛 SystemExit 拒绝（日志写 [safe-delete][SAFE_DELETE_BULK_CONFIRM_REQUIRED]）。
    SystemExit 不是 Exception，接不住就会把整个 PATCH 打成 500——界面上表现为
    「删图失败」，其实库已经改好了，只剩文件没删掉。删文件本来就是收尾动作，
    失败了留给 tools/clean_char_orphans.py 兜底，绝不能反向影响记录本身。
    """
    try:
        if p.is_file():
            p.unlink()
            return True
    except (OSError, SystemExit):
        pass
    return False


def _drop_char_thumbs(paths) -> int:
    """扔掉这些图片的缩略图缓存，返回删了几个。"""
    n = 0
    for p in paths:
        for w in (THUMB_W_GRID, THUMB_W_MODAL):
            try:
                cf = imgthumb.cache_file(Path(p), w, THUMB_DIR)
            except (OSError, ValueError):
                continue
            if _safe_unlink(cf):
                n += 1
    return n


def _drop_char_files(rels) -> dict:
    """删掉这些角色文件（连带缩略图缓存）。

    只认 data/characters 底下的路径：这个函数是给删除收尾用的，
    调用方传进来的路径可能来自库里存的旧值，越界的一律不碰。
    """
    base = CHARS_DIR.resolve()
    stat = {"files": 0, "bytes": 0, "thumbs": 0, "skipped": 0}
    for rel in rels:
        try:
            p = (ROOT / rel).resolve()
            p.relative_to(base)
        except (OSError, ValueError):
            stat["skipped"] += 1
            continue
        stat["thumbs"] += _drop_char_thumbs([p])
        try:
            size = p.stat().st_size if p.is_file() else 0
        except OSError:
            size = 0
        if _safe_unlink(p):
            stat["files"] += 1
            stat["bytes"] += size
        else:
            stat["skipped"] += 1
    return stat


@app.patch("/api/characters/{cid}")
def patch_character(cid: str, body: dict = Body(...)):
    old = store.get_character(cid)
    if not old:
        raise HTTPException(404, "角色不存在")
    rec = store.upsert_character(
        cid,
        name=body.get("name"),
        category_id=body.get("category_id"),
        note=body.get("note"),
        voice_ref=body.get("voice_ref"),
        emotion_audios=body.get("emotion_audios"),
        ref_images=body.get("ref_images"),
        stills=body.get("stills"),
    )
    # 界面上点掉一张图，文件也要跟着走：库里都没了，磁盘上再留着就是永远
    # 打不开的垃圾（角色库之前积了 370MB 就是这么来的）。
    gone = _char_files(old) - _char_files(rec)
    if gone:
        _drop_char_files(gone)
    return rec


@app.delete("/api/characters/{cid}")
def remove_character(cid: str):
    if not store.get_character(cid):
        raise HTTPException(404, "角色不存在")
    store.delete_character(cid)
    d = CHARS_DIR / cid
    if d.is_dir():
        files = [p for p in d.rglob("*") if p.is_file()]
        _drop_char_thumbs(files)          # 缓存先清，否则缩略图会一直挂在库里
        # 图片多的时候删起来要几秒，别卡在请求里
        threading.Thread(target=_purge_tree, args=(d,), daemon=True).start()
    return {"ok": True, "purged": d.is_dir()}


@app.post("/api/characters/delete-batch")
def remove_characters(body: dict = Body(...)):
    """一次删多个角色（角色库多选 → 删除选中）。

    逐个删，一个失败不影响其它：返回删掉几个、哪几个失败，前端能如实
    告诉用户「删了 8 个，2 个没删掉」。不能撤销，前端已先确认过。
    """
    ids = [str(x).strip() for x in (body.get("ids") or []) if str(x).strip()]
    if not ids:
        raise HTTPException(400, "没选要删的角色")
    gone: list[str] = []
    failed: list[dict] = []
    dirs: list[Path] = []
    for cid in ids:
        if not store.get_character(cid):
            failed.append({"id": cid, "error": "角色不存在"})
            continue
        try:
            store.delete_character(cid)
        except Exception as e:             # noqa: BLE001 —— 一条烂了不拖死整批
            failed.append({"id": cid, "error": str(e) or e.__class__.__name__})
            continue
        gone.append(cid)
        d = CHARS_DIR / cid
        if d.is_dir():
            files = [p for p in d.rglob("*") if p.is_file()]
            _drop_char_thumbs(files)       # 缓存先清，否则缩略图一直挂在库里
            dirs.append(d)
    for d in dirs:                         # 图多时删几秒，别卡在请求里
        threading.Thread(target=_purge_tree, args=(d,), daemon=True).start()
    if gone:
        log_event("character", f"批量删除 {len(gone)} 个角色")
    return {"ok": True, "deleted": len(gone), "ids": gone, "failed": failed}


@app.post("/api/characters/open-folder")
def open_characters_folder(cid: str = ""):
    """在资源管理器里打开角色库目录；带 cid 就打开那个角色的子目录。"""
    if cid:
        if not store.get_character(cid):
            raise HTTPException(404, "角色不存在")
        p = CHARS_DIR / cid
        if not p.is_dir():
            raise HTTPException(404, "这个角色还没有文件夹")
    else:
        p = CHARS_DIR
        p.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            os.startfile(str(p))          # noqa: S606  —— 本机工具，弹资源管理器
        else:
            import subprocess
            subprocess.Popen(["open" if os.uname().sysname == "Darwin" else "xdg-open", str(p)])
    except Exception as e:
        raise HTTPException(500, f"打不开文件夹：{e}")
    return {"ok": True, "dir": str(p)}


@app.post("/api/characters/{cid}/files")
async def upload_character_file(cid: str, kind: str = "still",
                                file: UploadFile = File(...)):
    """kind: voice / ref / still / emotion:<情绪键>"""
    if not store.get_character(cid):
        raise HTTPException(404, "角色不存在")
    if kind.startswith("emotion:"):
        key = kind.split(":", 1)[1]
        if key not in EMOTION_KEYS:
            raise HTTPException(400, f"未知情绪：{key}")
    elif kind not in CHAR_KINDS:
        raise HTTPException(400, f"未知文件类型：{kind}")

    dest_dir = CHARS_DIR / cid
    dest_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(file.filename or "").suffix.lower() or ".bin"
    safe_kind = kind.replace(":", "_")
    dest = dest_dir / f"{safe_kind}_{uuid.uuid4().hex[:6]}{suffix}"
    with dest.open("wb") as fh:
        shutil.copyfileobj(file.file, fh)
    if safe_kind in ("ref", "still"):
        # 传完就把缩略图做好：缩略图是「看图」这条路的必经之地，
        # 等第一次打开才现做，用户看到的是一格一格慢慢刷出来
        for w in (THUMB_W_GRID, THUMB_W_MODAL):
            try:
                imgthumb.ensure_thumb(dest, w, THUMB_DIR)
            except Exception:      # noqa: BLE001 做不出缩略图不影响原图入库
                pass
    return {"path": worker.rel(dest), "kind": kind, "name": file.filename,
            "size": dest.stat().st_size}


# ---------------------------------------------------------------- 图片缩略图
_IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}


def _data_image(p: str) -> Path:
    """把 data/... 这种库内路径变成真实文件，越界的直接拒。"""
    raw = str(p or "").strip().replace("\\", "/")
    if raw.startswith("data/"):
        raw = raw[5:]
    if not raw or raw.startswith("/") or ".." in raw.split("/"):
        raise HTTPException(400, "路径不对")
    src = DATA_DIR / raw
    if src.suffix.lower() not in _IMG_EXT:
        raise HTTPException(400, "不是图片")
    try:
        src = src.resolve()
        src.relative_to(DATA_DIR.resolve())      # 防 ../../ 跑出 data 目录
    except (ValueError, OSError):
        raise HTTPException(400, "路径不对")
    if not src.is_file():
        raise HTTPException(404, "图不在了")
    return src


@app.get("/api/img/thumb")
def img_thumb(p: str, w: int = THUMB_W_MODAL):
    """角色图 / 静帧的缩略图。

    列表和弹窗都走这里，点开看大图才回原图。原图 3.3MB 一张，88 张同时
    留在内存里就是滚动掉帧的来源；换成 3:4 的 webp 后一张只有 20KB 左右。
    """
    src = _data_image(p)
    try:
        w = max(64, min(int(w or THUMB_W_MODAL), 1200))
    except (TypeError, ValueError):
        w = THUMB_W_MODAL
    try:
        dest = imgthumb.ensure_thumb(src, w, THUMB_DIR)
    except Exception:                            # noqa: BLE001 缩略图坏了也得能看图
        return FileResponse(src, headers={"Cache-Control": "max-age=86400"})
    return FileResponse(dest, media_type="image/webp",
                        headers={"Cache-Control": "public, max-age=604800"})


def _warm_char_thumbs() -> None:
    """开机慢慢补缩略图。

    一个角色 88 张静帧，第一次点开要一张张现做，会顿一下。启动后在后台补，
    用户翻别的页面时这事就做完了。补不完也没关系，用的时候还会再试。
    """
    try:
        chars = store.list_characters()
    except Exception:                            # noqa: BLE001 库还没建好就先不预热
        return
    pairs: list[tuple[Path, int]] = []
    for c in chars:
        for p in (c.get("ref_images") or []):
            pairs.append((ROOT / p, THUMB_W_GRID))
        for p in (c.get("stills") or []):
            pairs.append((ROOT / p, THUMB_W_MODAL))
    imgthumb.warm(pairs, THUMB_DIR)


# ---------------------------------------------------------------- 分镜
@app.get("/api/storyboards")
def list_storyboards():
    return {"items": store.list_storyboards()}


@app.post("/api/storyboards")
def import_storyboard(body: dict = Body(...)):
    doc = body.get("doc") if "doc" in body else body
    if isinstance(doc, str):                       # 也接受整段 JSONC 文本
        try:
            doc = jsonc.loads(doc)
        except Exception as e:
            raise HTTPException(400, f"JSON 解析失败：{e}")
    if not isinstance(doc, dict) or "shots" not in doc:
        raise HTTPException(400, "这不是分镜 JSON：缺少 shots 字段")
    doc.setdefault("audio", {"duration_sec": 0, "segments": []})
    sid = store.save_storyboard(doc, status="draft")
    # 第一次保存会生成 id，写回 doc.meta：不然第二次保存会被当成新工程再插一条
    doc.setdefault("meta", {})["id"] = sid
    worker.recompute_timeline(doc)
    store.save_storyboard(doc)
    return {"id": sid}


@app.post("/api/storyboards/import-file")
def import_storyboard_file(body: dict = Body(...)):
    """按本地路径导入，方便生成完 JSON 直接入库，不用手动粘贴。"""
    raw = (body.get("path") or "").strip()
    if not raw:
        raise HTTPException(400, "缺少 path")
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = ROOT / p
    if not p.exists():
        raise HTTPException(404, f"文件不存在：{p}")
    try:
        doc = jsonc.load_file(p)
    except Exception as e:
        raise HTTPException(400, f"JSON 解析失败：{e}")
    if not isinstance(doc, dict) or "shots" not in doc:
        raise HTTPException(400, "这不是分镜 JSON：缺少 shots 字段")
    doc.setdefault("audio", {"duration_sec": 0, "segments": []})
    sid = store.save_storyboard(doc, status="draft")
    worker.recompute_timeline(doc)
    store.save_storyboard(doc)
    return {"id": sid, "path": str(p)}


def _plain_chars(t: str) -> int:
    """只数念得出来的字，标点和空白不计。用来估配音时长。"""
    return len("".join(ch for ch in (t or "") if not ch.isspace()
                       and ch not in "，。！？、,.!?“”\"'（）()：:；;…—"))


_ELLIPSIS_RE = re.compile(r"\.{2,}|…+|。{2,}")


def _no_ellipsis(t: str) -> str:
    """口播台词里不留省略号。

    配音不会念省略号，数字人也只在标点处换气：台词里挂个「…」，
    TTS 停顿长短不可控、口型还会对不上。中间的省略号当停顿（逗号），
    句尾的当收尾（句号）。写成「...」「……」「。。」都按同一件事处理。
    """
    s = t or ""
    if not _ELLIPSIS_RE.search(s):
        return s

    def rep(m):
        rest = re.sub(r"[\s，。！？、；：,.!?;:）)\]」』”’\"']", "", s[m.end():])
        return "，" if rest else "。"

    return _ELLIPSIS_RE.sub(rep, s)


def _fix_doc_meta(doc: dict) -> None:
    """补齐导出和自检要用的字段：script.full_text / char_count、meta.status / product。"""
    meta = doc.setdefault("meta", {})
    meta.setdefault("status", "draft")
    cat = str(meta.get("category_id") or "")
    if not meta.get("product"):
        if cat.endswith("oufen"):
            meta["product"] = "oufen"
        elif cat.endswith("tianma"):
            meta["product"] = "tianma"
    script = doc.setdefault("script", {})
    segs = (doc.get("audio") or {}).get("segments") or []
    # 老工程、导入的工程可能自带省略号：口播里不能有，保存时顺手清一遍（幂等）
    dirty = False
    for seg in segs:
        old = str(seg.get("text") or "")
        new = _no_ellipsis(old)
        if new != old:
            seg["text"] = new
            dirty = True
    if dirty:
        script["full_text"] = "".join(str(s.get("text") or "") for s in segs)
        script["char_count"] = _plain_chars(script["full_text"])
    text = "".join(str(s.get("text") or "") for s in segs) or str(script.get("raw") or "")
    if text:
        if not script.get("full_text"):
            script["full_text"] = text
        if not script.get("char_count"):
            script["char_count"] = _plain_chars(text)


@app.post("/api/storyboards/{sid}/split")
def split_into_segments(sid: str, body: dict = Body(...)):
    """把文案拆成配音段。人工在前端切好，这里只负责落库。

    segments 里每项可以是字符串（口播段），也可以是
    {"text": "...", "kind": "dialog|silent", "dur_plan": 3.5}。
    dialog 是画面对白（观众提问、对方说话），不配音，时长由生成的画面决定。
    只写 text / kind / est_duration / dur_plan，真实时长等配音回来填。
    已经配过音的段落被覆盖时会提醒，避免误操作。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    items = []
    for raw in (body.get("segments") or []):
        if isinstance(raw, dict):
            txt = (raw.get("text") or "").strip()
            kind = raw.get("kind") if raw.get("kind") in ("vo", "dialog", "silent") else "vo"
            dur_plan = raw.get("dur_plan")
        else:
            txt, kind, dur_plan = (raw or "").strip(), "vo", None
        txt = _no_ellipsis(txt)      # 口播里不留省略号（配音不念，口型会飘）
        if txt:
            items.append({"text": txt, "kind": kind, "dur_plan": dur_plan})
    if not items:
        raise HTTPException(400, "至少要有一段")

    doc = sb["doc"]
    old = (doc.get("audio") or {}).get("segments") or []
    voiced = sum(1 for s in old if (s.get("duration") or 0) > 0)
    if voiced and not (body or {}).get("force"):
        raise HTTPException(409, f"这个工程已经有 {voiced} 段配过音，重新拆会丢掉音频，确认后再来")

    segs = []
    for i, it in enumerate(items):
        t, kind = it["text"], it["kind"]
        chars = _plain_chars(t)
        est = round(chars / SPEECH_CHARS_PER_SEC, 2) if chars else 0
        seg = {
            "idx": i,
            "text": t,
            "kind": kind,
            "duration": 0,
            "est_duration": est,
            "file": "",
        }
        if kind != "vo":
            # 画面多长这一段就多长：先给个占位，生成完可以改
            plan = it["dur_plan"]
            if not plan:
                plan = round(max(2.0 if kind == "dialog" else 1.5,
                                 chars / SPEECH_CHARS_PER_SEC + 0.6), 1)
            seg["dur_plan"] = float(plan)
            seg["time_source"] = "asset" if kind == "dialog" else "fixed"
        segs.append(seg)
    doc.setdefault("audio", {})["segments"] = segs
    doc["audio"]["duration_sec"] = 0
    # 导出和自检都要用 script.full_text；这里按拆好的段重算一次
    script = doc.setdefault("script", {})
    script["full_text"] = "".join(s["text"] for s in segs)
    script["char_count"] = _plain_chars(script["full_text"])
    # 空白工程（批量新建 / 手工建）第一次拆段时没有原文，把这次拆出来的
    # 各行补记成 raw：以后点「拆段 / 改文案」还能按原文重排，不用重新粘一遍。
    if not (script.get("raw") or "").strip():
        script["raw"] = "\n".join(s["text"] for s in segs)
    _fix_doc_meta(doc)
    worker.recompute_timeline(doc)
    store.save_storyboard(doc, status="draft")
    return {"ok": True, "count": len(segs),
            "vo_count": sum(1 for s in segs if s["kind"] == "vo"),
            "est_total": round(float((doc.get("audio") or {}).get("duration_sec") or 0), 2)}


@app.patch("/api/storyboards/{sid}/segments/{idx}")
def patch_segment(sid: str, idx: int, body: dict = Body(...)):
    """改某一段的单段设置。

    - tts=null        清掉单段参数，回退到总参数
    - kind            vo / dialog / silent，换类型（改成 dialog 会把已生成的音频作废）
    - dur_plan        不配音的段占多少秒
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = sb["doc"]
    segs = (doc.get("audio") or {}).get("segments") or []
    if not (0 <= idx < len(segs)):
        raise HTTPException(404, "没有这一段")
    seg = segs[idx]

    if "kind" in body:
        kind = body.get("kind")
        if kind not in ("vo", "dialog", "silent"):
            raise HTTPException(400, "kind 只能是 vo / dialog / silent")
        seg["kind"] = kind
        if kind == "vo":
            seg.pop("dur_plan", None)
            seg.pop("time_source", None)
        else:
            if (seg.get("duration") or 0) > 0:
                seg["duration"] = 0
                seg["file"] = ""
            seg.setdefault("dur_plan", round(max(2.0, float(seg.get("est_duration") or 0) + 0.6), 1))
            seg["time_source"] = "asset" if kind == "dialog" else "fixed"

    if "dur_plan" in body and body.get("dur_plan") is not None:
        seg["dur_plan"] = max(0.4, round(float(body["dur_plan"]), 2))

    if "time_source" in body and body.get("time_source") in ("voice", "asset", "fixed"):
        seg["time_source"] = body["time_source"]

    if "tts" in body:
        if body.get("tts") is None:
            seg.pop("tts", None)
        else:
            seg["tts"] = body.get("tts") or {}

    worker.recompute_timeline(doc)
    store.save_storyboard(doc)
    return {"ok": True, "seg": seg}


def _seg_new_uid(i: int) -> str:
    return f"s{i + 1:02d}_{uuid.uuid4().hex[:6]}"


def _renumber(doc: dict) -> None:
    """段序号重排：idx 连续、uid 补全、全文重算。拆段/并段之后都要过一遍。"""
    segs = (doc.get("audio") or {}).get("segments") or []
    for i, s in enumerate(segs):
        s["idx"] = i
        if not s.get("uid"):
            s["uid"] = _seg_new_uid(i)
    script = doc.setdefault("script", {})
    script["full_text"] = "".join(str(s.get("text") or "") for s in segs)
    script["char_count"] = _plain_chars(script["full_text"])


@app.post("/api/storyboards/{sid}/segments/{idx}/split")
def split_segment(sid: str, idx: int, body: dict = Body(...)):
    """把一段口播切成几段（前端把切好的文字传来，通常是两段）。

    切开等于换了台词，原来那一整段配音对不上，所以新段一律清空音频等重配；
    已经应用的 AI 片子留在第一段上（它对应的是切之前的整句话）。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = _doc_for_edit(sid, sb)
    segs = (doc.get("audio") or {}).get("segments") or []
    if not (0 <= idx < len(segs)):
        raise HTTPException(404, "没有这一段")
    texts = []
    for t in (body.get("texts") or []):
        t = _no_ellipsis(str(t or "").strip())
        if t:
            texts.append(t)
    if len(texts) < 2:
        raise HTTPException(400, "至少要切成两段：在要断开的位置回车")

    seg = segs[idx]
    kind = str(seg.get("kind") or "vo")
    # 候选架不跟着每个孩子复制一份：拆开以后文案都变了，旧的那些只算历史，
    # 统一挂在第一个孩子上，其余孩子自己按切点长出新的一条。
    shelf = list(seg.get("takes") or [])
    cur = worker.current_take(seg)
    if cur:
        shelf.insert(0, cur)
    keep = {k: v for k, v in seg.items()
            if k not in ("text", "duration", "file", "start", "end", "dur_plan",
                         "time_source", "ai_videos", "uids", "idx", "visual",
                         "src_span", "cut_conf", "est_duration",
                         "takes", "audio_src", "audio_task", "audio_sig", "own_audio")}
    parts = []
    for k, t in enumerate(texts):
        p = dict(keep)
        p["text"] = t
        p["kind"] = kind
        p["idx"] = idx + k
        p["uid"] = seg.get("uid") if (k == 0 and seg.get("uid")) else _seg_new_uid(idx + k)
        p["duration"] = 0
        p["file"] = ""
        chars = _plain_chars(t)
        p["est_duration"] = round(chars / SPEECH_CHARS_PER_SEC, 2) if chars else 0
        if k == 0:
            if seg.get("uids"):
                p["uids"] = seg["uids"]
            if seg.get("ai_videos"):
                p["ai_videos"] = seg["ai_videos"]
            if seg.get("asset"):
                p["asset"] = seg["asset"]
            if isinstance(seg.get("visual"), dict) and seg["visual"]:
                p["visual"] = seg["visual"]
        if isinstance(p.get("tts"), dict):        # 单段音色参数跟着走，文本别名丢掉
            p["tts"] = {kk: vv for kk, vv in p["tts"].items() if kk != "text"}
        if kind != "vo":
            p["dur_plan"] = round(max(1.5, chars / SPEECH_CHARS_PER_SEC + 0.6), 1)
            p["time_source"] = "asset" if kind == "dialog" else "fixed"
        parts.append(p)

    # 拆开不一定等于改台词：把合并的段重新断开时，整篇音频里这一段的声音还在。
    # 只要新文案拼起来跟原来一字不差，就按字数把原来的 [入,出] 分给几个孩子，
    # 直接从整篇切出各自的音频 —— 不然后面点「切点」会说这段不是切出来的，
    # 明明声音就在那儿，白让人重配一遍。改了字才照旧清空等重配。
    had_audio = bool(seg.get("file")) or bool(_span_of(seg))
    kept = _inherit_split_audio(sid, doc, seg, parts, kind)
    if had_audio and kept < len(parts):
        # 文字真改了、音频没跟过来：记一笔「这段要重配」，
        # 免得打开切点面板时被当成「弄丢的声音」又按字数估一段对不上台词的音频。
        for p in parts:
            if not p.get("file"):
                p["needs_revoice"] = True
    if shelf:
        parts[0]["takes"] = shelf[:worker.TAKES_MAX]

    segs[idx:idx + 1] = parts
    _renumber(doc)
    worker.recompute_timeline(doc)
    _fix_doc_meta(doc)
    store.save_storyboard(doc, status=_status_after_edit(sb.get("status"), segs))
    return {"ok": True, "count": len(segs), "at": idx, "added": len(parts)}


def _inherit_split_audio(sid: str, doc: dict, seg: dict, parts: list[dict],
                         kind: str) -> int:
    """拆分时把原来的音频按字数比例分给新段，返回切成功的段数。

    只在「新文案拼起来跟原段一字不差」时动手（那说明只是把合并的段重新断开，
    声音本来就在整篇音频里）。文字真改了就不猜，留给「重配」。
    """
    if kind != "vo" or len(parts) < 2:
        return 0
    old_plain = _plain_chars(str(seg.get("text") or ""))
    new_plain = sum(_plain_chars(p.get("text") or "") for p in parts)
    if not old_plain or old_plain != new_plain:
        return 0

    span = _span_of(seg)
    src = None
    span_mode = False
    if span:
        rel_src = str((doc.get("audio") or {}).get("src_audio") or "")
        cand = (ROOT / rel_src) if rel_src else None
        if cand and cand.is_file():
            src, span_mode = cand, True
    base_dur = 0.0
    if not src:
        # 整篇音频没了就退一步：按字符比例切这一段的现成音频，
        # 至少声音还在（这种段没法回溯整篇，切点面板仍然不认它）。
        cand = (ROOT / str(seg.get("file") or "")) if seg.get("file") else None
        if cand and cand.is_file():
            src = cand
            base_dur = float(seg.get("duration") or 0) or round(media.probed_duration(cand) or 0, 3)
    if not src:
        return 0

    a0, a1 = (span[0], span[1]) if span_mode else (0.0, base_dur)
    if a1 - a0 < 0.2:
        return 0

    chars = [_plain_chars(p.get("text") or "") for p in parts]
    total_ch = sum(chars) or 1
    edges, acc = [a0], 0
    for ch in chars:
        acc += ch
        edges.append(a0 + (a1 - a0) * acc / total_ch)
    edges[-1] = a1

    stamp = int(time.time() * 1000) % 1000000
    done = 0
    for k, p in enumerate(parts):
        s0, s1 = edges[k], edges[k + 1]
        if s1 - s0 < 0.15:                      # 太碎的片不切，留空等重配
            continue
        dest = worker.AUDIO_DIR / str(sid) / \
            f"seg{int(p.get('idx') or 0) + 1:02d}_c{stamp}{k}.flac"
        try:
            media.cut(src, s0, s1, dest)
        except Exception:  # noqa: BLE001 切不出来就维持原样（空着等重配）
            continue
        dur = media.probed_duration(dest) or round(s1 - s0, 3)
        p["file"] = worker.rel(dest)
        p["duration"] = round(dur, 3)
        p["est_duration"] = p["duration"]
        p["audio_src"] = "full" if span_mode else "tts"
        p["audio_task"] = ""
        p["audio_sig"] = worker.text_sig(p.get("text") or "")
        if span_mode:
            p["src_span"] = [round(s0, 3), round(s1, 3)]
            p["cut_conf"] = "soft"             # 按字数分的，边界不一定落在停顿上
        else:
            p["own_audio"] = True
        done += 1
    return done


def _status_after_edit(prev: str | None, segs: list) -> str | None:
    """合并/拆分之后：原来配满了、现在有段没配音，就退回「配音中」。"""
    if prev != "voiced":
        return None
    voiced = [s for s in segs if worker.seg_kind(s) == "vo"]
    if voiced and all((s.get("duration") or 0) > 0 for s in voiced):
        return None
    return "voicing"


def _doc_for_edit(sid: str, sb: dict) -> dict:
    """取 doc 之前先把老数据摊平（段 uid、AI 片子、老的整片切点表 → 每段入出点）。"""
    doc = sb["doc"]
    if _prepare_doc(sid, doc):
        store.save_storyboard(doc)
    return doc


@app.post("/api/storyboards/{sid}/segments/{idx}/merge-prev")
def merge_segment_prev(sid: str, idx: int):
    """把这一段并到上一段：文字接上，两段配音直接拼成一整段。

    以前合并只把文字接起来、配音清空等重配，还把「全片切点表」留在工程里；
    那张表是按段号排的，段一少就跟段对不上，切点面板里几行文案会凭空消失。
    现在每段自己记 [入, 出]：先把两截从整篇音频里切出来拼上，
    切不出来（比如某段是单独重配的）就拼现成的两段音频，都不行才留空等重配。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = _doc_for_edit(sid, sb)
    segs = (doc.get("audio") or {}).get("segments") or []
    if idx <= 0:
        raise HTTPException(400, "第一段没有上一段可并")
    if not (idx < len(segs)):
        raise HTTPException(404, "没有这一段")
    a, b = segs[idx - 1], segs[idx]
    ka, kb = str(a.get("kind") or "vo"), str(b.get("kind") or "vo")
    if ka != kb:
        raise HTTPException(400, "两段类型不同（口播 / 对白 / 空镜），先改成同一类型再合并")

    merged_file, merged_dur, merged_span = "", 0.0, None
    sa, sb2 = _span_of(a), _span_of(b)
    rel_src = str((doc.get("audio") or {}).get("src_audio") or "")
    src = ROOT / rel_src if rel_src else None
    if sa and sb2 and src and src.exists():
        span = [min(sa[0], sb2[0]), max(sa[1], sb2[1])]
        dest = worker.AUDIO_DIR / str(sid) / f"seg{idx:02d}_m{int(time.time())}.flac"
        try:
            media.cut(src, span[0], span[1], dest)
            merged_dur = media.probed_duration(dest) or round(span[1] - span[0], 3)
            merged_file = worker.rel(dest)
            merged_span = [round(span[0], 3), round(span[1], 3)]
        except Exception:  # noqa: BLE001 切不出来就退回拼现成音频
            merged_file = ""
    if not merged_file:
        fa = ROOT / str(a.get("file") or "") if a.get("file") else None
        fb = ROOT / str(b.get("file") or "") if b.get("file") else None
        if fa and fb and fa.is_file() and fb.is_file():
            dest = worker.AUDIO_DIR / str(sid) / f"seg{idx:02d}_m{int(time.time())}.flac"
            try:
                media.concat_audio([fa, fb], dest)
                merged_dur = media.probed_duration(dest) or 0
                merged_file = worker.rel(dest)
            except Exception:  # noqa: BLE001 拼不上就让用户重配，别硬来
                merged_file = ""

    # 两边的候选先收进架里再动文字：文字一改，旧配音就只作参考（前端标「文案已改」），
    # 但文件不能丢——万一合错了，拆回去还能切回原来那条。
    shelf: list[dict] = []
    for side in (a, b):
        cur = worker.current_take(side)
        if cur:
            shelf.append(cur)
        shelf.extend(list(side.get("takes") or []))

    a["text"] = _no_ellipsis(str(a.get("text") or "") + str(b.get("text") or ""))
    chars = _plain_chars(a["text"])
    a["est_duration"] = round(chars / SPEECH_CHARS_PER_SEC, 2) if chars else 0
    if merged_file:
        a["file"] = merged_file
        a["duration"] = round(merged_dur or 0, 3)
        a["est_duration"] = a["duration"]
        a.pop("needs_revoice", None)
        a["audio_src"] = "merged"
        a["audio_task"] = ""
        a["audio_sig"] = worker.seg_sig(a)
        worker.bump_audio_ver(a)
        if merged_span:
            a["src_span"] = merged_span
            a["cut_conf"] = "manual"
            a["audio_src"] = "full"
            a.pop("own_audio", None)
        else:
            a.pop("src_span", None)
            a.pop("cut_conf", None)
            a["own_audio"] = True
    else:
        a["file"] = ""
        a["duration"] = 0
        a["needs_revoice"] = True
        for k in ("src_span", "cut_conf", "audio_src", "audio_task", "audio_sig", "own_audio"):
            a.pop(k, None)
    for t in shelf:
        worker.push_take(a, t)
    if ka != "vo":
        a["dur_plan"] = round(float(a.get("dur_plan") or 0) + float(b.get("dur_plan") or 0), 1)
        a["time_source"] = a.get("time_source") or ("asset" if ka == "dialog" else "fixed")

    merged_v = list(a.get("ai_videos") or [])
    for v in b.get("ai_videos") or []:
        if not any(x.get("clip_id") == v.get("clip_id") for x in merged_v):
            merged_v.append(v)
    if merged_v:
        a["ai_videos"] = merged_v
    if not a.get("asset") and b.get("asset"):
        a["asset"] = b["asset"]
    # 被并掉那段的 uid 记下来：它名下的 AI 任务还得能认回这一段
    uids = [u for u in (a.get("uids") or []) if u]
    if b.get("uid") and b["uid"] != a.get("uid"):
        uids.append(b["uid"])
    for u in (b.get("uids") or []):
        if u and u not in uids:
            uids.append(u)
    if uids:
        a["uids"] = sorted(set(uids))

    segs.pop(idx)
    _renumber(doc)
    worker.recompute_timeline(doc)
    _fix_doc_meta(doc)
    store.save_storyboard(doc, status=_status_after_edit(sb.get("status"), segs))
    return {"ok": True, "count": len(segs), "at": idx - 1, "text": a["text"]}


def _media_url(p: str) -> str:
    """工程内的相对路径 → 浏览器能取的 /media 地址（data/ 前缀要去掉）。"""
    s = str(p or "").replace("\\", "/")
    if s.startswith("data/"):
        s = s[5:]
    return "/media/" + s.lstrip("/")


def _span_of(seg: dict) -> list[float] | None:
    """这一段对应整篇音频里的哪一截 [入点, 出点]。没有就当它没走整篇切分。"""
    v = (seg or {}).get("src_span")
    if not isinstance(v, (list, tuple)) or len(v) != 2:
        return None
    try:
        a, b = float(v[0]), float(v[1])
    except (TypeError, ValueError):
        return None
    if b - a < 0.05:
        return None
    return [round(a, 3), round(b, 3)]


def _mapped_spans(doc: dict) -> list[tuple[int, list[float]]]:
    """所有「能追回到整篇音频」的段：[ (段号, [入, 出]), ... ]，按段号升序。"""
    segs = (doc.get("audio") or {}).get("segments") or []
    out = []
    for i, s in enumerate(segs):
        sp = _span_of(s)
        if sp:
            out.append((i, sp))
    return out


def _migrate_seg_spans(doc: dict) -> bool:
    """老工程：把 audio.cuts + src_idxs 摊成每段的 src_span。

    以前切点是一张「全片切点表」+「按哪几段切的」两个数组，靠段号对齐。
    段一合并/拆分，数组就跟段对不上（重切面板里会看到几行文案凭空消失）。
    现在每段自己记 [入, 出]，合并只是把两截并成一截，再也不会错位。
    """
    audio = doc.get("audio") or {}
    segs = audio.get("segments") or []
    if not segs or not audio.get("src_audio"):
        return False
    if any(_span_of(s) for s in segs):
        return False
    idxs = [int(i) for i in (audio.get("src_idxs") or [])]
    cuts = [float(c) for c in (audio.get("cuts") or [])]
    total = float(audio.get("src_duration") or 0)
    struct_ok = (total > 0 and idxs and len(cuts) == len(idxs) - 1
                 and all(0 <= i < len(segs) for i in idxs)
                 and all(idxs[k] < idxs[k + 1] for k in range(len(idxs) - 1)))
    # 光看数量不够：拆过段的工程里段号会整段前移，位置对得上但内容对不上。
    # 顺手用 src_texts 核一遍文字，对不上就说明这张表已经作废了。
    aligned = True
    texts = [str(t or "") for t in (audio.get("src_texts") or [])]
    if struct_ok and len(texts) == len(idxs):
        aligned = all(_plain_chars(texts[k]) == _plain_chars(segs[idxs[k]].get("text") or "")
                      for k in range(len(idxs)))
    if struct_ok and aligned:
        bounds = [0.0, *cuts, total]
        confs = audio.get("cut_conf") or []
        for k, idx in enumerate(idxs):
            segs[idx]["src_span"] = [round(bounds[k], 3), round(bounds[k + 1], 3)]
            if k < len(confs) and confs[k]:
                segs[idx]["cut_conf"] = confs[k]
        return True

    # 对不上：这些工程在旧版里合并/拆过段，全片切点表已经和段错位了。
    # 不动任何音频文件，只按现在的文案重新估一遍入出点，让人还能逐段调。
    if total <= 0:
        return False
    vo = [(i, s) for i, s in enumerate(segs) if worker.seg_kind(s) == "vo"]
    if not vo:
        return False
    text = [str(s.get("text") or "") for _i, s in vo]
    gaps = []
    try:
        src = ROOT / str(audio.get("src_audio") or "")
        if src.exists():
            gaps = media.silence_gaps(src)      # 吸附到停顿上，估得准一点
    except Exception:  # noqa: BLE001 检测不出静音就纯按字数估
        gaps = []
    try:
        parts, _c, _conf = media.plan_cuts_detail(total, text, gaps)
    except Exception:  # noqa: BLE001
        return False
    for k, (i, _s) in enumerate(vo):
        if k < len(parts):
            segs[i]["src_span"] = [round(parts[k][0], 3), round(parts[k][1], 3)]
            segs[i]["cut_conf"] = "soft"      # 估出来的，面板上会标「切点存疑」
    audio["src_duration"] = round(total, 3)
    return True


def _resolve_full_audio(sid: str, doc: dict) -> tuple[str, dict]:
    """整篇音频 + 切分上下文。工程里没记也认目录里的 full.*，老工程一样能调切点。"""
    audio = doc.get("audio") or {}
    segs = audio.get("segments") or []
    rel_src = str(audio.get("src_audio") or "")
    if rel_src and not (ROOT / rel_src).exists():
        rel_src = ""
    payload: dict = {}
    if not rel_src:
        rel_src, payload = _full_task_of(sid)
    if not rel_src:
        d = ROOT / "data" / "audio" / str(sid)
        if d.exists():
            for f in sorted(d.glob("full.*")):
                if f.suffix.lower() in (".flac", ".mp3", ".wav", ".m4a", ".ogg"):
                    rel_src = str(f.relative_to(ROOT)).replace("\\", "/")
                    break
    pairs = _mapped_spans(doc)
    if pairs:
        payload = {
            "segments_idx": [i for i, _ in pairs],
            "segments_texts": [str(segs[i].get("text") or "") for i, _ in pairs],
            "spans": [sp for _, sp in pairs],
        }
    elif rel_src and not (payload or {}).get("segments_idx"):
        idxs = [i for i, s in enumerate(segs) if worker.seg_kind(s) == "vo"]
        payload = {"segments_idx": idxs,
                   "segments_texts": [segs[i].get("text") or "" for i in idxs]}
    return rel_src, (payload or {})


def _full_task_of(sid: str) -> tuple[str, dict]:
    tasks = [t for t in store.list_tasks(sid) if t["kind"] == "tts_full"
             and (t.get("result") or {}).get("audio")]
    if not tasks:
        return "", {}
    t = tasks[0]
    return t["result"]["audio"], (t.get("payload") or {})


@app.get("/api/storyboards/{sid}/cuts")
def get_cuts(sid: str):
    """切点面板要的数据：每段自己的入点/出点 + 整篇音频 + 静音块。

    以前这里是「一张全片切点表」，一段的两个边被相邻段共用，拖一根线同时改两段；
    现在每段记自己的 [入, 出]，面板一次只服务一段，应用也只切这一段。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = _doc_for_edit(sid, sb)
    audio = doc.get("audio") or {}
    segs = audio.get("segments") or []
    rel_src, _payload = _resolve_full_audio(sid, doc)
    if not rel_src:
        raise HTTPException(400, "这个工程还没有整篇生成的音频")
    src = ROOT / rel_src
    if not src.exists():
        raise HTTPException(404, f"整篇音频不在了：{rel_src}")

    total = float(audio.get("src_duration") or 0) or         (media.probed_duration(src) or chenyu.audio_duration(src))

    # 面板只列「位置确实来自这条整篇音频」的段。以前这里会给没位置的段按字数猜
    # 一个入出点（_claim_missing_spans），猜出来的位置落在面板里、还能被整批重切，
    # 于是单独重配的段被旧录音盖掉过。现在不猜了：没位置就是没位置，
    # 那一段在配音表里显示「单独配音」，要动它请用弃用/重配。

    items = []
    for i, sp in _mapped_spans(doc):
        s = segs[i]
        if s.get("own_audio"):
            continue          # 声音不在整篇里，切点对它没意义
        conf = str(s.get("cut_conf") or "")
        items.append({
            "idx": i,
            "no": len(items) + 1,
            "text": str(s.get("text") or ""),
            "from": sp[0],
            "to": sp[1],
            "duration": round(max(0.0, sp[1] - sp[0]), 3),
            "conf": conf,
        })
    if not items:
        raise HTTPException(400, "这个工程没有能追回到整篇音频的段，先用「整篇一次」重配一遍")

    gaps: list = []
    try:
        gaps = [[round(a, 3), round(b, 3)] for a, b in media.silence_gaps(src)]
    except Exception:  # noqa: BLE001 静音块只是辅助显示，取不到不影响调切点
        gaps = []

    # 整篇音频也是「同名覆盖」：重新整篇生成后还是 full.flac，面板直接 new Audio()
    # 会把浏览器里那份旧的拉出来播。带上文件时间，换过就是新地址。
    try:
        src_ver = int(src.stat().st_mtime * 1000)
    except OSError:
        src_ver = 0
    src_url = _media_url(rel_src) + (f"?v={src_ver}" if src_ver else "")

    return {"audio": rel_src, "audio_url": src_url,
            "duration": round(total, 3), "gaps": gaps, "items": items}


@app.get("/api/storyboards/{sid}/cuts/wave")
def get_cut_wave(sid: str, index: int = 0,
                 frm: float | None = Query(None, alias="from"),
                 to: float | None = None):
    """画一段波形。默认「本段 + 前后各留一点」，也可以指定看哪一段区间。

    整片波形放大到能看清 0.05 秒的切口要两三万像素，浏览器扛不住；
    所以只出当前视野这一块。拖入点要够到前一段时，前端把视野开宽再要一张。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = _doc_for_edit(sid, sb)
    audio = doc.get("audio") or {}
    segs = audio.get("segments") or []
    if not (0 <= index < len(segs)):
        raise HTTPException(404, "没有这一段")
    sp = _span_of(segs[index])
    if not sp:
        raise HTTPException(400, "这一段不是从整篇音频切出来的")
    rel_src, _payload = _resolve_full_audio(sid, doc)
    if not rel_src:
        raise HTTPException(400, "这个工程还没有整篇生成的音频")
    src = ROOT / rel_src
    if not src.exists():
        raise HTTPException(404, f"整篇音频不在了：{rel_src}")

    total = float(audio.get("src_duration") or 0) or \
        (media.probed_duration(src) or chenyu.audio_duration(src))
    a, b = sp
    if frm is None or to is None:
        pad = max(0.7, min(4.0, (b - a) * 0.55))
        w0 = max(0.0, a - pad)
        w1 = min(total, b + pad)
    else:
        w0 = max(0.0, min(float(frm), max(0.0, total - 0.3)))
        w1 = min(float(total or 1e9), float(to))
    w0, w1 = round(w0, 3), round(w1, 3)
    if w1 - w0 < 0.3:
        raise HTTPException(400, "这一段太短，画不出波形")

    folder = ROOT / "data" / "audio" / str(sid)
    tag = f"seg{index + 1:02d}_{int(round(w0 * 100))}_{int(round(w1 * 100))}"
    dest = folder / f"wave_{tag}.png"
    if not dest.exists():
        tmp = ROOT / "data" / "tmp" / f"wv_{tag}_{int(time.time() * 1000)}.flac"
        try:
            media.cut(src, w0, w1, tmp)
            width = max(900, min(2600, int((w1 - w0) * 300)))
            media.waveform(tmp, dest, width=width, height=180)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    v = int(dest.stat().st_mtime)
    return {"url": f"/media/audio/{sid}/{dest.name}?v={v}",
            "from": a, "to": b, "w0": w0, "w1": w1}


def _apply_span(sid: str, doc: dict, idx: int, a: float, b: float, src: Path,
                tag: str = "") -> dict:
    """把 [a, b] 切出来当第 idx 段的配音，并把入/出点记到这一段身上。

    切出来的文件带时间戳，不覆盖同名文件：换下来的那条要留在候选架上，
    文件被覆盖了「切回上一版」就成了空话。
    """
    segs = (doc.get("audio") or {}).get("segments") or []
    if not (0 <= idx < len(segs)):
        raise HTTPException(404, "没有这一段")
    seg = segs[idx]
    stamp = int(time.time() * 1000) % 10 ** 8
    dest = worker.AUDIO_DIR / str(sid) / f"seg{idx + 1:02d}_c{stamp}{tag}.flac"
    try:
        media.cut(src, a, b, dest)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"切这一段失败：{e}") from e
    dur = media.probed_duration(dest) or round(b - a, 3)
    # 现在这条先上架（可能来自整篇、也可能是单独配的），再换成新切的一截
    cur = worker.current_take(seg)
    if cur:
        worker.push_take(seg, cur)
    seg["file"] = worker.rel(dest)
    seg["duration"] = round(dur, 3)
    seg["src_span"] = [round(a, 3), round(b, 3)]
    seg["cut_conf"] = "manual"
    seg["audio_src"] = "full"
    seg["audio_task"] = ""
    seg["audio_sig"] = worker.seg_sig(seg)
    seg["est_duration"] = seg["duration"]
    seg.pop("needs_revoice", None)
    # 文件名虽然变了，页面里那条常驻 <audio> 还是按 URL 认资源，版本号一并换掉
    worker.bump_audio_ver(seg)
    seg.pop("own_audio", None)
    return {"segment": idx, "audio": worker.rel(dest), "duration": round(dur, 3),
            "from": round(a, 3), "to": round(b, 3)}


@app.post("/api/storyboards/{sid}/cuts/apply-one")
def apply_one_cut(sid: str, body: dict = Body(...)):
    """只把这一段按它的入点/出点重切一遍，别的段一根头发都不动。"""
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = _doc_for_edit(sid, sb)
    audio = doc.get("audio") or {}
    segs = audio.get("segments") or []
    try:
        idx = int(body.get("index"))
        a = float(body.get("from"))
        b = float(body.get("to"))
    except (TypeError, ValueError):
        raise HTTPException(400, "要传 index / from / to")
    if not (0 <= idx < len(segs)):
        raise HTTPException(404, "没有这一段")
    if b - a < 0.2:
        raise HTTPException(400, "这一段不足 0.2 秒，切出来是空的")

    rel_src, _payload = _resolve_full_audio(sid, doc)
    if not rel_src:
        raise HTTPException(400, "这个工程还没有整篇生成的音频，只能整段重配")
    src = ROOT / rel_src
    if not src.exists():
        raise HTTPException(404, f"整篇音频不在了：{rel_src}")
    total = float(audio.get("src_duration") or 0) or media.probed_duration(src)
    if a < 0 or (total and b > total + 0.05):
        raise HTTPException(400, "入点/出点超出整篇音频的长度")

    out = _apply_span(sid, doc, idx, a, b, src)
    audio["src_audio"] = rel_src
    if total:
        audio["src_duration"] = round(float(total), 3)
    worker.recompute_timeline(doc)
    store.save_storyboard(doc)
    log_event("cut-apply", f"{sid} 第 {idx + 1} 段只应用这一段 {a:.2f}~{b:.2f}"
                           f"（{out['duration']:.2f}s）")
    return {"ok": True, **out}


@app.post("/api/storyboards/{sid}/audio/discard")
def discard_segment_audio_api(sid: str, body: dict = Body(...)):
    """弃用这一段现在用的声音：它退回候选架，这一段变回「待配音」。

    以前只能靠「整篇重切」把不满意的段落掉，那一刀砍的是所有段，
    重新配过的那几条也跟着被旧录音覆盖。现在一次只弃用一段，别的段不碰。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    try:
        idx = int(body.get("index"))
    except (TypeError, ValueError):
        raise HTTPException(400, "要传 index")
    try:
        cur = worker.discard_segment_audio(sid, idx)
    except ValueError as e:
        raise HTTPException(400, str(e))
    log_event("audio-discard", f"{sid} 第 {idx + 1} 段弃用 {cur.get('file', '')}"
                               f"（{cur.get('duration', 0)}s，已进候选架）")
    return {"ok": True, "discarded": cur}


@app.post("/api/storyboards/{sid}/audio/use")
def use_segment_take_api(sid: str, body: dict = Body(...)):
    """从候选架里挑一条当这一段的声音。当前那条自动上架，能再换回来。"""
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = _doc_for_edit(sid, sb)
    segs = (doc.get("audio") or {}).get("segments") or []
    try:
        idx = int(body.get("index"))
        k = int(body.get("take"))
    except (TypeError, ValueError):
        raise HTTPException(400, "要传 index / take")
    if not (0 <= idx < len(segs)):
        raise HTTPException(404, "没有这一段")
    takes = segs[idx].get("takes") or []
    if not (0 <= k < len(takes)):
        raise HTTPException(404, "没有这条候选")
    take = takes[k]
    # 文案改过的旧录音只作参考：硬要采用得前端二次确认（force）
    sig = str(take.get("sig") or "")
    if sig and sig != worker.seg_sig(segs[idx]) and not (body or {}).get("force"):
        raise HTTPException(400, "这条配音录的是改之前的文案，可能对不上；"
                                 "确认要用就带上 force=true")
    try:
        out = worker.use_segment_take(sid, idx, k)
    except ValueError as e:
        raise HTTPException(400, str(e))
    log_event("audio-use", f"{sid} 第 {idx + 1} 段改用候选 {out.get('file', '')}"
                           f"（{out.get('duration', 0)}s）")
    return {"ok": True, **out}


@app.post("/api/storyboards/{sid}/audio/take-drop")
def drop_segment_take_api(sid: str, body: dict = Body(...)):
    """删掉候选架里的一条（音频文件一起删，不可恢复）。"""
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    try:
        idx = int(body.get("index"))
        k = int(body.get("take"))
    except (TypeError, ValueError):
        raise HTTPException(400, "要传 index / take")
    try:
        out = worker.drop_segment_take(sid, idx, k)
    except ValueError as e:
        raise HTTPException(400, str(e))
    log_event("audio-take-drop", f"{sid} 第 {idx + 1} 段删掉候选 "
                                 f"{(out.get('dropped') or {}).get('file', '')}")
    return {"ok": True, **out}


@app.post("/api/storyboards/{sid}/resplit")
def resplit_storyboard(sid: str, body: dict = Body(default={})):
    """拿上次整篇生成的音频重新切一遍，不重新花钱。

    切点不满意（比如某段开头带上了前一句的尾音）时用这个。
    传 keep_cuts=true 就沿用上次的切点（只重切，不重算）。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = _doc_for_edit(sid, sb)
    rel_src, _payload = _resolve_full_audio(sid, doc)
    if not rel_src:
        raise HTTPException(400, "这个工程还没有整篇生成的音频，先用「整篇一次」跑一遍")
    src = ROOT / rel_src
    if not src.exists():
        raise HTTPException(404, f"整篇音频文件不在了：{src}")
    # 整篇重切：所有口播段按顺序重新分，不管它现在挂没挂入出点。
    # 但「单独配的」段不参与——它们的声音根本不在这一版整篇音频里，
    # 一起切就等于把重配的稿子换回旧录音。
    segs = (doc.get("audio") or {}).get("segments") or []
    idxs = [i for i, s in enumerate(segs)
            if worker.seg_kind(s) == "vo" and not s.get("own_audio")]
    if not idxs:
        raise HTTPException(400, "这个工程没有可用的口播段（剩下的都是单独配的）")
    payload = {"segments_idx": idxs,
               "segments_texts": [str(segs[i].get("text") or "") for i in idxs]}
    keep = bool((body or {}).get("keep_cuts"))
    # 沿用现有切点 = 拿每段的出点当边界（入点由上一段的出点决定，切不了两套）
    in_idxs = set(idxs)
    old = [sp[1] for i, sp in _mapped_spans(doc) if i in in_idxs]
    if keep and len(old) != len(idxs):
        keep = False        # 有段没切点，沿用的边界和段对不上，宁可重估
    try:
        parts = worker.split_full_audio(sid, src, payload,
                                        cuts=[float(c) for c in old] if keep and old else None)
    except chenyu.ChenyuError as e:
        raise HTTPException(400, str(e))
    return {"parts": parts, "count": len(parts), "source": rel_src}


@app.get("/api/storyboards/{sid}")
def storyboard_detail(sid: str):
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    if _prepare_doc(sid, sb["doc"]):     # 补段 uid / 老工程的 AI 片子收回段里
        store.save_storyboard(sb["doc"])
    # 文案指纹给前端比对候选架：候选的 sig 和这里不一样，说明录的是老文案
    for s in ((sb["doc"].get("audio") or {}).get("segments") or []):
        if isinstance(s, dict):
            s["text_sig"] = worker.text_sig(s.get("text") or "")
    rel_src, _p = _resolve_full_audio(sid, sb["doc"])
    sb["has_full_audio"] = bool(rel_src)
    sb["project_dir"] = str(store.project_dir(sid, (sb["doc"].get("meta") or {}).get("title") or ""))
    return sb


# ---------------------------------------------------------------- 版本
@app.get("/api/projects/{sid}/versions")
def list_project_versions(sid: str):
    return {"items": store.list_versions(sid)}


@app.post("/api/projects/{sid}/versions")
def snapshot_project(sid: str, body: dict = Body(default={})):
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    label = (body or {}).get("label") or "手动存档"
    vid = store.save_version(sid, label, sb["doc"])
    return {"id": vid, "label": label}


@app.post("/api/projects/{sid}/versions/{vid}/restore")
def restore_project(sid: str, vid: int):
    v = store.get_version(vid)
    if not v or v["sid"] != sid:
        raise HTTPException(404, "版本不存在")
    doc = v["doc"]
    store.save_version(sid, "回退前的当前稿", store.get_storyboard(sid)["doc"])
    store.save_storyboard(doc)
    worker.recompute_timeline(doc)
    store.save_storyboard(doc)
    return {"ok": True, "restored": v["label"]}


# ---------------------------------------------------------------- 工程
# 工程 = 一条文案 + 一个类目。分镜 JSON 就是工程的主体文件，
# 所以工程直接复用 storyboards 表，只是多挂了 category_id。

def _project_meta(doc: dict) -> dict:
    meta = doc.get("meta")
    if not isinstance(meta, dict):
        meta = doc["meta"] = {}
    if not meta.get("id"):
        meta["id"] = "PJ-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    return meta


def _new_project_sid(taken: set[str] | None = None) -> str:
    """批量建工程时保证工程号唯一。

    单个新建直接用「到秒」的时间戳；一次建 5 个的话同一秒会撞，所以冲突就
    往后借 1 秒。最多借 120 秒，正常批量（≤50）够用。
    """
    taken = taken or set()
    base = datetime.now().replace(microsecond=0)
    for i in range(120):
        sid = "PJ-" + (base + timedelta(seconds=i)).strftime("%Y%m%d-%H%M%S")
        if sid in taken or store.get_storyboard(sid):
            continue
        taken.add(sid)
        return sid
    raise HTTPException(500, "工程号生成失败：同一秒建太多了，等一下再试")


@app.get("/api/projects")
def list_projects(category: str = ""):
    cats = {c["id"]: c["name"] for c in store.list_categories()}
    items = []
    for s in store.list_storyboards():
        if category and (s.get("category_id") or "") != category:
            continue
        s["category_name"] = cats.get(s.get("category_id") or "", "")
        items.append(s)
    return {"items": items, "categories": store.list_categories()}


@app.post("/api/projects")
def create_project(body: dict = Body(...)):
    doc = body.get("doc")
    if isinstance(doc, str):
        try:
            doc = jsonc.loads(doc)
        except Exception as e:
            raise HTTPException(400, f"JSON 解析失败：{e}")
    if isinstance(doc, dict) and "shots" not in doc:
        raise HTTPException(400, "这不是分镜 JSON：缺少 shots 字段")
    if not isinstance(doc, dict):
        doc = {"meta": {}, "script": {}, "audio": {"duration_sec": 0, "segments": []},
               "shots": []}

    meta = _project_meta(doc)
    name = (body.get("name") or "").strip()
    if name:
        meta["title"] = name
    if body.get("category_id") is not None:
        meta["category_id"] = (body.get("category_id") or "").strip()
    doc.setdefault("audio", {"duration_sec": 0, "segments": []})

    sid = store.save_storyboard(doc, status="draft")
    worker.recompute_timeline(doc)
    store.save_storyboard(doc)
    try:
        _write_project_folder(sid, doc)
    except (OSError, ValueError):
        pass
    return {"id": sid, "meta": meta}


@app.post("/api/projects/batch")
def create_projects_batch(body: dict = Body(...)):
    """一次建一批空白工程：标题按 `20261206-01 / -02 …`，分类一次选好。

    空白工程只写 meta + 空的 audio/shots，进去贴文案就能拆段。用途很直接：
    「今天要做 5 条」，先把 5 个坑位摆好，不用一条条起名。
    工程文件夹自动落到 `工程/20261206/` 下（见 store.project_dir）。
    """
    try:
        count = int(body.get("count") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "数量要是数字")
    if not 1 <= count <= 50:
        raise HTTPException(400, "一次建 1~50 个")

    cat = (body.get("category_id") or "").strip()
    if cat and cat not in {c["id"] for c in store.list_categories()}:
        raise HTTPException(400, "分类不存在，刷新一下再选")

    today = datetime.now().strftime("%Y%m%d")
    prefix = (body.get("prefix") or today).strip() or today
    if not re.fullmatch(r"[0-9A-Za-z_\-\u4e00-\u9fa5]{1,24}", prefix):
        raise HTTPException(400, "前缀只能用日期、字母、数字、横线和中文")

    used = {str(s.get("title") or "") for s in store.list_storyboards()}
    raw_start = body.get("start")
    if raw_start not in (None, ""):
        try:
            n = max(1, int(raw_start))
        except (TypeError, ValueError):
            raise HTTPException(400, "起始序号要是数字")
    else:
        # 接着今天已有的号往后排：20261206-01 已经存在就从 -02 开始
        n = 1
        for t in used:
            m = re.fullmatch(rf"{re.escape(prefix)}-(\d{{1,3}})", t)
            if m:
                n = max(n, int(m.group(1)) + 1)

    items, seen_sids, tries = [], set(), 0
    while len(items) < count:
        tries += 1
        if tries > count * 10 + 50:
            raise HTTPException(409, "连续重名太多，换个起始序号或前缀")
        title = f"{prefix}-{n:02d}"
        n += 1
        if title in used:
            continue
        used.add(title)
        sid = _new_project_sid(seen_sids)
        doc = {"meta": {"id": sid, "title": title, "category_id": cat},
               "script": {"raw": "", "full_text": ""},
               "audio": {"duration_sec": 0, "segments": []},
               "shots": []}
        store.save_storyboard(doc, status="draft")
        try:
            _write_project_folder(sid, doc)
        except (OSError, ValueError):
            pass
        items.append({"id": sid, "title": title})

    log_event("project", f"批量新建 {len(items)} 个工程：{items[0]['title']} … "
                         f"{items[-1]['title']}，分类 {cat or '未分类'}")
    return {"ok": True, "items": items, "prefix": prefix,
            "start": items[0]["title"], "next": f"{prefix}-{n:02d}"}


@app.post("/api/projects/order")
def reorder_projects(body: dict = Body(...)):
    """保存工程列表的手工排序。

    前端把「拖动后从上到下的完整 id 列表」整批发过来，这里一律重编号：
    不用算中间值，也不会出现两个工程 sort 一样、刷新后顺序乱跳的情况。
    """
    ids = body.get("ids")
    if not isinstance(ids, list):
        raise HTTPException(400, "ids 要是数组")
    n = store.set_project_order(ids)
    return {"ok": True, "saved": n}


@app.patch("/api/projects/{sid}")
def patch_project(sid: str, body: dict = Body(...)):
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = sb["doc"]
    meta = doc.setdefault("meta", {})
    old_title = meta.get("title") or ""
    if "name" in body:
        # 允许传空：空 = 不要显示名，回落到工程号（以前空值等于没改）
        meta["title"] = (body.get("name") or "").strip()
    if "category_id" in body:
        # 单独写一次：空值要能把工程改回「未分类」，save_storyboard 里的
        # `cat or 原值` 会把空值当成"这次没改"。内存里的 doc 也同步，
        # 否则下面这次 save 又用旧值盖回去。
        cat = (body.get("category_id") or "").strip()
        meta["category_id"] = cat
        store.set_project_category(sid, cat)
    store.save_storyboard(doc, status=body.get("status") or None)
    new_title = meta.get("title") or ""
    if new_title != old_title:
        _move_project_dir(sid, old_title, new_title)
    return {"ok": True, "meta": meta}


def _move_project_dir(sid: str, old_title: str, new_title: str) -> None:
    """工程改名时把文件夹跟着改。

    `工程/<日期>/<名字>_<sid>` 这种新布局只在日期那一层里改名字，
    不会把工程从日期目录里搬出来。改不动就放着：`store.project_dir`
    按 sid 还能找回旧目录，最多是文件夹名旧一点，不影响读写。
    Windows 上目录被资源管理器或剪映占着就会 OSError，这里静默跳过。
    """
    old_name = store._project_folder_name(sid, old_title)
    new_name = store._project_folder_name(sid, new_title)
    if old_name == new_name:
        return
    seen = set()
    for base in (store.projects_root(), store.DEFAULT_PROJECTS_DIR):
        if base in seen:
            continue
        seen.add(base)
        old = store.find_project_dir(base, sid, old_name)
        if not old:
            continue
        new = old.parent / new_name
        if new.exists():          # 已经有同名目录，宁可不动，也不能覆盖
            return
        try:
            old.rename(new)
        except OSError:
            pass
        return


def _purge_project_files(sid: str, title: str = "") -> dict:
    """删工程真的落盘：配音、切片、导出包、分镜.json 都清掉。

    只删能确认是这个工程自己的目录（名字里带 sid），绝不按标题模糊匹配。
    """
    freed = 0
    dirs = []
    cands = [worker.AUDIO_DIR / str(sid),
             ROOT / "data" / "ai" / str(sid)]
    if title:
        cands.append(store.DEFAULT_PROJECTS_DIR / f"{(''.join(ch for ch in title if ch not in '\\/:*?\"<>|').strip()[:40] or sid)}_{sid}")
    for d in cands:
        if not d.is_dir():
            continue
        # 双保险：目录名必须含 sid，否则宁可不删
        if str(sid) not in d.name:
            continue
        try:
            freed += sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        except OSError:
            pass
        shutil.rmtree(d, ignore_errors=True)
        dirs.append(str(d.relative_to(ROOT)))
    # 工程文件夹在 工程/ 下，名字带 sid；这里再扫一遍兜住改过标题的老工程。
    # 新布局多一层日期目录，所以平铺和 日期/<名字>_<sid> 都要扫；自定义根目录也一起。
    for pdir in {store.projects_root(), store.DEFAULT_PROJECTS_DIR}:
        if not pdir.is_dir():
            continue
        for pat in (f"*_{sid}", f"*/*_{sid}"):
            for d in pdir.glob(pat):
                if not d.is_dir() or not d.name.endswith(f"_{sid}"):
                    continue
                try:
                    freed += sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
                except OSError:
                    pass
                parent = d.parent
                shutil.rmtree(d, ignore_errors=True)
                try:
                    dirs.append(str(d.relative_to(ROOT)))
                except ValueError:
                    dirs.append(str(d))
                # 日期目录只有这一个工程时一并收掉，不然一年下来一堆空文件夹。
                # rmdir 只在空目录成功，误删不了别人的工程。
                if parent != pdir:
                    try:
                        parent.rmdir()
                    except OSError:
                        pass
    return {"dirs": dirs, "freed": freed}


@app.delete("/api/projects/{sid}")
def delete_project(sid: str, confirm: bool = False):
    """删工程：不可恢复，必须显式二次确认；跑着的任务一并作废。"""
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    if not confirm:
        raise HTTPException(409, "删除工程不可恢复，需要二次确认")
    title = ((sb.get("doc") or {}).get("meta") or {}).get("title") or ""
    cancelled = 0
    for t in store.list_tasks(storyboard_id=sid):
        if t.get("status") in ("pending", "submitted", "running"):
            store.update_task(t["id"], status="cancelled", progress=0,
                              error="工程已删除")
            cancelled += 1
    store.delete_storyboard(sid)
    purge = _purge_project_files(sid, title)
    log_event("project", f"删除工程 {sid}「{title}」取消任务 {cancelled} 个，"
                         f"清理 {len(purge['dirs'])} 个目录 {purge['freed'] / 1048576:.1f}MB")
    return {"ok": True, "cancelled_tasks": cancelled,
            "purged": purge["dirs"], "freed_mb": round(purge["freed"] / 1048576, 1)}


def _tts_context(workflow_id: str = "") -> dict:
    """读配音工作流的真实参数清单：前端表单、提交校验都用它，避免写死参数名。"""
    cfg = load_config()
    tts = cfg.get("tts") or {}
    wid = workflow_id or tts.get("workflow_id")
    if not wid:
        raise HTTPException(400, "没有配音工作流 ID")
    try:
        d = worker.get_client().get_workflow(wid)
    except chenyu.ChenyuError as e:
        raise HTTPException(502, str(e))
    fields = manifest.build_form_fields(d.get("editable_parameter_manifest"))
    roles = manifest.detect_roles(fields)
    return {
        "workflow_id": wid,
        "revision_id": d.get("revision_id") or tts.get("revision_id") or "",
        "title": d.get("title") or "",
        "fields": fields,
        "roles": roles,
    }


@app.get("/api/tts/schema")
def tts_schema(workflow_id: str = ""):
    """配音工作流的完整参数表：文件类（可换音频）、情绪权重、其他数字/下拉参数。"""
    ctx = _tts_context(workflow_id)
    cfg = load_config()
    tts = cfg.get("tts") or {}
    ctx["saved"] = {
        "files": tts.get("files") or {},
        "emotion": tts.get("emotion") or {},
        "params": tts.get("params") or {},
        "text_param": tts.get("text_param") or "",
        "voice_param": tts.get("voice_param") or "",
        "emotion_param": tts.get("emotion_param") or "",
    }
    ctx["emotion_keys"] = list(EMOTION_KEYS)
    return ctx


def _build_voice_opts(doc: dict, body: dict) -> dict:
    """把「配置默认 + 分镜上次的设置 + 本次请求」合并成 worker 要的一套参数。"""
    ctx = _tts_context()
    cfg = load_config()
    tts = cfg.get("tts") or {}
    roles = ctx["roles"]
    voice_param = tts.get("voice_param") or roles.get("voice") or ""
    emotion_param = tts.get("emotion_param") or roles.get("emotion_ref") or ""

    saved_voice = doc.get("voice") or {}
    emotion = dict(tts.get("emotion") or {})
    emotion.update(saved_voice.get("emotion") or {})
    emotion.update({k: v for k, v in (body.get("emotion") or {}).items() if v is not None})

    char_id = body.get("character_id")
    if char_id is None:
        char_id = saved_voice.get("character_id") or ""
    if char_id and not store.get_character(char_id):
        raise HTTPException(400, "角色不存在，去角色库确认")

    manual_files = {k: v for k, v in (body.get("files") or {}).items() if v}
    params = dict(tts.get("params") or {})
    params.update(saved_voice.get("params") or {})
    params.update(body.get("params") or {})

    # 不用情感参考音频：body 里显式给了就听 body，其次上次存的，最后吃全局默认
    if "emotion_off" in (body or {}):
        emotion_off = bool(body.get("emotion_off"))
    elif "emotion_off" in saved_voice:
        emotion_off = bool(saved_voice.get("emotion_off"))
    else:
        emotion_off = bool(tts.get("emotion_off"))

    opts = {
        "workflow_id": ctx["workflow_id"],
        "revision_id": ctx["revision_id"],
        "text_param": tts.get("text_param") or roles.get("text") or "text",
        "voice_param": voice_param,
        "emotion_param": emotion_param,
        "emotion_off": emotion_off,
        "files": tts.get("files") or {},
        "manual_files": manual_files,
        "emotion": emotion,
        "params": params,
        "character_id": char_id or "",
        "emotion_name": body.get("emotion_name") or saved_voice.get("emotion_name") or "",
        "segments": body.get("segments") or [],
        "force": bool(body.get("force")),
    }
    saved = {
        "character_id": char_id or "",
        "emotion_name": opts["emotion_name"],
        "mode": "seg" if (body.get("mode") == "seg") else "full",
        "emotion": emotion,
        "emotion_off": emotion_off,
        "files": {**(saved_voice.get("files") or {}), **manual_files},
        "params": params,
        "workflow_id": ctx["workflow_id"],
        "revision_id": ctx["revision_id"],
    }
    return {"opts": opts, "saved": saved}


@app.post("/api/storyboards/{sid}/voice-config")
def save_voice_config(sid: str, body: dict = Body(default={})):
    """只保存配音设置不跑任务：改完参数先存着，下次打开还是这一套。"""
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]
    merged = _build_voice_opts(doc, body or {})
    doc["voice"] = merged["saved"]
    store.save_storyboard(doc)
    # 用户在面板上勾/取消了这个开关，就当全局偏好记下来，新工程默认跟着走
    if "emotion_off" in (body or {}):
        cfg = load_config()
        cfg.setdefault("tts", {})["emotion_off"] = bool(merged["saved"].get("emotion_off"))
        save_config(cfg)
    return {"ok": True, "voice": doc["voice"]}


@app.post("/api/storyboards/{sid}/voice")
def voice_storyboard(sid: str, body: dict = Body(default={})):
    """排队配音。body 里给什么就用什么，没给就吃配置默认。

    {
      "character_id": "chr_x",       用角色库里的音色 + 情绪音频
      "emotion_name": "calm",        指定情绪（不传则按权重最大的那个）
      "emotion": {"n8_calm": 0.4},   情绪权重覆盖
      "files": {"node_27_audio": "..."},   手动换的音频，优先级最高
      "params": {"speed": 1.0},      其他参数
      "segments": [0, 2],            只重跑这几段
      "force": true                  已有音频也重跑
    }
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]

    merged = _build_voice_opts(doc, body or {})
    full = (body or {}).get("mode") == "full"

    if (body or {}).get("preview"):
        try:
            item = (worker.build_full_task(sid, merged["opts"])[1] if full
                    else None)
            plan = [item] if item else (
                [] if full else worker.plan_storyboard_voice(sid, merged["opts"])[1])
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"preview": plan, "count": len(plan), "mode": "full" if full else "seg",
                "voice": merged["saved"]}

    try:
        created = (worker.enqueue_storyboard_full(sid, merged["opts"]) if full
                   else worker.enqueue_storyboard_voice(sid, merged["opts"]))
    except ValueError as e:
        raise HTTPException(400, str(e))

    # 记住这次用的角色/权重，下次打开面板还是这一套，导出 JSON 也带着
    doc["voice"] = merged["saved"]
    store.save_storyboard(doc)
    return {"created": created, "count": len(created), "voice": doc["voice"]}


@app.post("/api/storyboards/{sid}/recompute")
def recompute(sid: str):
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]
    worker.recompute_timeline(doc)
    store.save_storyboard(doc)
    return {"duration_sec": (doc.get("audio") or {}).get("duration_sec")}


@app.post("/api/storyboards/{sid}/reset")
def reset_voice(sid: str):
    """清掉所有段的时长，重新配音用。"""
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]
    for s in (doc.get("audio") or {}).get("segments") or []:
        s["duration"] = 0
        s["file"] = ""
    worker.recompute_timeline(doc)
    store.save_storyboard(doc, status="draft")
    return {"ok": True}


# ================================================================ 自动配素材
def _is_voiced(doc: dict) -> bool:
    """要配音的段都配完了才算。画面对白、空镜本来就没有音频。"""
    segs = (doc.get("audio") or {}).get("segments") or []
    vo = [s for s in segs if worker.seg_kind(s) == "vo"]
    return bool(vo) and all((s.get("duration") or 0) > 0 for s in vo)


def _plan_json(plan: dict | None) -> dict | None:
    """给候选卡片补上封面 URL，前端直接 <img src> 就行。"""
    if not plan:
        return plan
    for it in plan.get("items") or []:
        cards = [it.get("best"), it.get("fill")] + list(it.get("alts") or [])
        for c in cards:
            if not c:
                continue
            if c.get("cover"):
                c["cover_url"] = _lib_url(c["cover"])
            elif c.get("clip_id"):
                # 刚上传的素材抽帧还没跑完，卡片上没封面：顺手跟库里的记录补一次
                live = store.get_clip(c["clip_id"]) or {}
                if live.get("cover"):
                    c["cover"] = live["cover"]
                    c["cover_url"] = _lib_url(live["cover"])
    return plan


def _run_match(sid: str, keep_manual: bool = True) -> dict:
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]
    # 不再强制先出分镜：有分镜就按镜头配，没分镜就一段配一个画面。
    # 「出分镜」从必经步骤降级成可选——它的作用只剩把一段拆成两三镜、
    # 给每镜写画面描述，多花一次模型调用；不拆也能直接从文案挑素材。
    units, _mode = matcher.match_units(doc)
    if not units:
        raise HTTPException(409, "这个工程还没有配音段：先在「配音」里拆段并生成音频")
    if not any(float(u.get("duration") or 0) > 0 for u in units):
        raise HTTPException(409, "配音段还没有音频：先点「配整篇」或逐段配音，再挑素材")
    cat = (doc.get("meta") or {}).get("category_id") or ""
    clips = store.clips_for_match(cat)
    old = store.get_match_plan(sid) if keep_manual else None
    keep = ({it["shot_id"]: it for it in (old or {}).get("items") or [] if it.get("keep")}
            if old else {})
    plan = matcher.match_doc(doc, clips, category_id=cat, keep=keep)
    plan["sid"] = sid
    store.save_match_plan(sid, plan)
    return plan


def _recalc_item(item: dict) -> None:
    """用户改完之后重算这镜的状态。"""
    b = item.get("best")
    target = float(item.get("target") or 0)
    if not b:
        item["status"] = "none"
        item["need"] = 0.0
        return
    if b.get("duration", 0) + 1e-6 >= target:
        item["status"] = "ready"
        item["need"] = 0.0
        if item.get("fit") != "extend":
            item["fit"] = "exact"
    else:
        item["need"] = round(target - float(b.get("duration") or 0), 2)
        # 主素材不够长，但已经定了用第二条补 → 这镜算解决了
        item["status"] = "filled" if (item.get("fit") == "extend" and item.get("fill")) else "short"


def _clip_card(clip: dict, target: float = 0) -> dict:
    """把库里的一条素材变成建议卡片（前端卡片和导出都用这个形状）。"""
    dur = float(clip.get("duration") or 0)
    tags = clip.get("tags") or []
    return {
        "clip_id": clip["id"], "name": clip.get("name") or "",
        "duration": round(dur, 2), "t_in": round(float(clip["t_in"]), 2),
        "t_out": round(float(clip["t_out"]), 2),
        "cover": clip.get("cover") or "", "source_id": clip.get("source_id") or "",
        "source_name": clip.get("source_name") or "",
        "subject": (tags[0]["name"] if tags else ""),
        "score": 1.0, "enough": dur + 1e-6 >= target,
        "short_by": round(max(0.0, target - dur), 2),
    }


def _apply_item_to_doc(doc: dict, item: dict) -> bool:
    """把一条建议写进工程：有分镜落到镜头，没分镜落到配音段。"""
    if not item.get("best"):
        return False
    for shot in doc.get("shots") or []:
        if shot.get("id") == item.get("shot_id"):
            shot["asset"] = _asset_from_item(item)
            return True
    segs = (doc.get("audio") or {}).get("segments") or []
    i = item.get("seg_index")
    if i is not None and 0 <= int(i) < len(segs):
        segs[int(i)]["asset"] = _asset_from_item(item)
        return True
    return False


def _asset_from_item(item: dict) -> dict:
    b = item["best"]
    target = float(item.get("target") or 0)
    dur = float(b.get("duration") or 0)
    enough = dur + 1e-6 >= target
    fit = "exact" if enough else (item.get("fit") or "slow")
    out = round(b["t_in"] + min(target, dur), 3) if enough else round(b["t_out"], 3)
    # AI 出的片子再点一次「应用」也算 AI，别被改回 library——不然「AI 生成」标
    # 会消失，连任务号一起丢掉，之后查不到这条是怎么来的
    is_ai = item.get("pick_source") == "ai" or b.get("source") == "ai"
    asset = {
        "status": "matched",
        "source": "ai" if is_ai else ("manual" if item.get("pick_source") == "manual" else "library"),
        "ref": b["clip_id"],
        "in": round(float(b["t_in"]), 3),
        "out": out,
        "fit": fit,
        "score": b.get("score"),
        "why": item.get("why") or "",
    }
    if is_ai:
        asset["ai"] = True
        if b.get("task_id"):
            asset["task_id"] = b["task_id"]
        if b.get("name"):
            asset["name"] = b["name"]
    if fit == "extend" and item.get("fill"):
        f = item["fill"]
        asset["extra"] = [{"ref": f["clip_id"], "in": f["t_in"], "out": f["t_out"]}]
    return asset


@app.get("/api/storyboards/{sid}/match")
def get_match(sid: str):
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]
    return {"plan": _plan_json(store.get_match_plan(sid)),
            "voiced": _is_voiced(doc),
            # 没有分镜时页面不显示卡片，直接给「先出分镜」的引导
            "has_shots": bool(doc.get("shots") or []),
            "shots": len(doc.get("shots") or [])}


@app.post("/api/storyboards/{sid}/match")
def run_match(sid: str, body: dict = Body(default={})):
    return {"plan": _plan_json(_run_match(sid, bool((body or {}).get("keep_manual", True))))}


# ---------------------------------------------------------------- AI 读文案配素材
AI_HINTS_SYSTEM = """你是短视频的选片导演。用户会给你一条带货视频的口播文案（已经按段拆好），
以及他素材库里**真实存在**的画面分类清单（含条数）。你要为每一段判一个最适合的画面分类，
并写一句这个画面该怎么拍。

硬约束：
- subject 必须从给定的分类清单里原样挑一个；实在没有合适的就填空字符串，不要造新名字。
- 优先选条数多的分类：条数少的那一类很快会被前面的段落用完。
- description 写 12~30 个汉字，具体到能直接照着找素材或拍：主体 + 动作 + 环境/细节。
  不要写"画面感很强""氛围感"这种空话，不要写景别术语，不要复述台词。
- 相邻两段的画面不要雷同：同一类可以复用，但动作/角度要能区分开。
- 只输出 JSON，不要解释。

输出格式：
{"items":[{"index":1,"subject":"分类名","description":"一句话画面"}]}
index 从 1 开始，对应我给你的段号，必须每段都有一条。"""


@app.post("/api/storyboards/{sid}/match/ai-hints")
def match_ai_hints(sid: str, body: dict = Body(default={})):
    """让模型读一遍文案，给每段判画面分类 + 一句画面描述，然后按这个重配。

    跟「出分镜」的区别：不拆镜头、不写分镜表、不改时间轴，只是给每段补一条
    「这段该配什么画面」的判读，让按段配素材不再只能靠台词里碰巧出现的词。
    已经手写过画面描述的段不会被覆盖。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = sb["doc"]
    body = body or {}
    overwrite = bool(body.get("overwrite"))
    units, mode = matcher.match_units(doc)
    if not units:
        raise HTTPException(409, "这个工程还没有配音段：先拆段并生成音频")
    if not llm.ready():
        raise HTTPException(409, "还没配文本模型：去设置页填一个（deepseek-chat 就行）")

    profiles = subjectlib.load()
    cats = [{"name": p["name"], "n": p["n"]} for p in profiles if int(p.get("n") or 0) > 0]
    if not cats:
        raise HTTPException(409, "素材库里还没有带分类的素材：先给素材打分类")

    # 已有手写画面描述的段不动（除非明确要求覆盖）：用户自己写的一定比模型准
    work = []
    for i, u in enumerate(units):
        v = u.get("visual") if isinstance(u.get("visual"), dict) else {}
        if (v.get("description") or "").strip() and not overwrite:
            continue
        work.append((i, u))
    if not work:
        return {"updated": 0, "items": [], "note": "每一段都已经写了画面描述，没有需要 AI 判读的"}

    product = _product_name(sb)
    cat_lines = "、".join(f"{c['name']}（{c['n']} 条）" for c in cats)
    hints = []
    errors = []
    for start in range(0, len(work), 30):
        batch = work[start:start + 30]
        lines = []
        for n, (i, u) in enumerate(batch, start=1):
            lines.append(f"{n}. 台词：{(u.get('narration') or '').strip()}"
                         f"（时长 {float(u.get('duration') or 0):.1f} 秒）")
        user = (f"商品：{product or '（未填）'}\n"
                f"素材库里真实存在的画面分类：{cat_lines}\n\n"
                f"这条视频的口播文案，按顺序：\n" + "\n".join(lines) + "\n\n"
                f"给上面这 {len(batch)} 段各判一个画面分类 + 一句画面描述。"
                f"只回 JSON：{{\"items\":[{{\"index\":1,\"subject\":\"...\",\"description\":\"...\"}}]}}")
        try:
            got, _meta = llm.chat_json(
                [{"role": "system", "content": AI_HINTS_SYSTEM},
                 {"role": "user", "content": user}],
                temperature=0.4, json_mode=True, timeout=180,
                max_tokens=max(1200, 120 * len(batch)),
            )
        except llm.LLMError as e:
            errors.append(f"第 {start // 30 + 1} 批失败：{e.msg}")
            continue
        got_items = got.get("items") or got.get("data") or []
        if isinstance(got_items, dict):
            got_items = got_items.get("items") or []
        by_idx = {}
        for g in got_items:
            if isinstance(g, dict):
                try:
                    by_idx[int(g.get("index") or 0)] = g
                except (TypeError, ValueError):
                    continue
        names = {c["name"] for c in cats}
        for n, (i, u) in enumerate(batch, start=1):
            g = by_idx.get(n) or {}
            subj = str(g.get("subject") or "").strip()
            desc = str(g.get("description") or "").strip()[:80]
            if subj not in names:
                subj = ""
            if not desc and not subj:
                continue
            hints.append({"index": i, "unit_id": u.get("id"), "segment": u.get("segment"),
                          "subject": subj, "description": desc})

    # 写回：段模式写在段上，分镜模式写在镜头上
    segs = (doc.get("audio") or {}).get("segments") or []
    shots = doc.get("shots") or []
    written = 0
    for h in hints:
        i = h["index"]
        target = None
        if mode == "segments" and 0 <= i < len(segs):
            target = segs[i]
        elif mode == "shots" and 0 <= i < len(shots):
            target = shots[i]
        if target is None:
            continue
        v = target.get("visual")
        if not isinstance(v, dict):
            v = target["visual"] = {}
        if h["description"] and (overwrite or not (v.get("description") or "").strip()):
            v["description"] = h["description"]
        if h["subject"]:
            v["ai_subject"] = h["subject"]
        v["ai_at"] = time.strftime("%Y-%m-%d %H:%M")
        written += 1

    if written:
        _fix_doc_meta(doc)
        store.save_storyboard(doc)
        _run_match(sid, keep_manual=True)     # 按新判读写回的结果重配一轮

    return {"updated": written, "items": hints, "unit": mode,
            "error": "；".join(errors) if errors else ""}


@app.delete("/api/storyboards/{sid}/match")
def clear_match(sid: str):
    store.drop_match_plan(sid)
    return {"ok": True}


@app.patch("/api/storyboards/{sid}/match/{shot_id}")
def patch_match_item(sid: str, shot_id: str, body: dict = Body(...)):
    """单镜调整：换主素材 / 改慢放或补片段 / 从素材库里手动指定一条。"""
    plan = store.get_match_plan(sid)
    if not plan:
        raise HTTPException(404, "还没有匹配建议，先跑一次")
    item = next((x for x in plan.get("items") or [] if x["shot_id"] == shot_id), None)
    if not item:
        raise HTTPException(404, f"镜头 {shot_id} 不在建议里")
    body = body or {}
    target = float(item.get("target") or 0)

    def card(clip: dict) -> dict:
        return _clip_card(clip, target)

    if "clip_id" in body:
        cid = body.get("clip_id")
        if not cid:
            item["best"] = None
            item["status"] = "none"
        else:
            clip = store.get_clip(cid)
            if not clip:
                raise HTTPException(404, "素材不存在")
            # 换掉的那条退回备选，方便一键换回来
            old = item.get("best")
            alts = [a for a in (item.get("alts") or []) if a.get("clip_id") != cid]
            if old and old.get("clip_id") != cid and all(a.get("clip_id") != old["clip_id"] for a in alts):
                alts.insert(0, old)
            item["best"] = card(clip)
            item["alts"] = alts[:2]
            item["pick_source"] = "manual"
            item["fit"] = None
            _recalc_item(item)
        item["keep"] = True

    if "fill_clip_id" in body:
        fc = body.get("fill_clip_id")
        if fc:
            clip = store.get_clip(fc)
            if not clip:
                raise HTTPException(404, "补充素材不存在")
            need = float(item.get("need") or 0)
            fdur = float(clip.get("duration") or 0)
            item["fill"] = {"clip_id": clip["id"], "name": clip.get("name") or "",
                            "duration": round(fdur, 2),
                            "t_in": round(float(clip["t_in"]), 2),
                            "t_out": round(float(clip["t_out"]), 2),
                            "cover": clip.get("cover") or "",
                            "source_name": clip.get("source_name") or "",
                            "enough": fdur + 1e-6 >= need,
                            "short_by": round(max(0.0, need - fdur), 2)}
            item["fit"] = "extend"
        else:
            item["fill"] = None
            if item.get("fit") == "extend":
                item["fit"] = None
        item["keep"] = True
        _recalc_item(item)

    if body.get("fit") in ("exact", "slow", "extend"):
        item["fit"] = body["fit"]
        item["keep"] = True
        _recalc_item(item)

    if "note" in body:
        item["note"] = (body.get("note") or "")[:300]
        item["keep"] = True

    store.save_match_plan(sid, plan)
    return {"item": _plan_json({"items": [item]})["items"][0]}


@app.post("/api/storyboards/{sid}/match/apply")
def apply_match(sid: str, body: dict = Body(default={})):
    """把建议写进 doc.shots[].asset。body.shot_ids 为空表示全部应用。"""
    plan = store.get_match_plan(sid)
    if not plan:
        raise HTTPException(404, "还没有匹配建议")
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]
    only = set((body or {}).get("shot_ids") or [])
    by_id = {it["shot_id"]: it for it in plan.get("items") or []}
    applied, skipped, kept = 0, 0, 0

    shots = doc.get("shots") or []
    if shots:
        for shot in shots:
            it = by_id.get(shot.get("id"))
            if not it or (only and it["shot_id"] not in only):
                continue
            cur = shot.get("asset") or {}
            # 用户自己换过的（manual）、AI 生成回填的（ai）都不许被建议覆盖
            if cur.get("source") in ("manual", "ai") and not only:
                kept += 1
                continue
            if not it.get("best"):
                skipped += 1
                continue
            shot["asset"] = _asset_from_item(it)
            it["keep"] = True   # 应用过的不再被「重新挑」改掉
            applied += 1
    else:
        # 还没出分镜：一段就是一个画面，直接落到段上，后面 AI 出分镜时可以继承
        segs = (doc.get("audio") or {}).get("segments") or []
        for it in plan.get("items") or []:
            i = it.get("seg_index")
            if i is None or not (0 <= int(i) < len(segs)):
                continue
            if only and it["shot_id"] not in only:
                continue
            seg = segs[int(i)]
            cur = seg.get("asset") or {}
            if cur.get("source") in ("manual", "ai") and not only:
                kept += 1
                continue
            if not it.get("best"):
                skipped += 1
                continue
            seg["asset"] = _asset_from_item(it)
            it["keep"] = True   # 应用过的不再被「重新挑」改掉
            applied += 1

    store.save_storyboard(doc)
    store.save_match_plan(sid, plan)
    return {"applied": applied, "skipped": skipped, "kept_manual": kept}


VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}


@app.post("/api/storyboards/{sid}/shots/{shot_id}/upload")
async def upload_shot_clip(sid: str, shot_id: str, name: str = "",
                           file: UploadFile = File(...)):
    """这一镜在库里没素材时，直接传一条：入库 + 写进这一镜，一次做完。

    素材归到工程所属的品类，不是另开一个「上传」类——以后重新挑素材还能用上。
    传进来就是要用的，所以不再让用户多点一次「应用」。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]
    plan = store.get_match_plan(sid)
    if not plan:
        raise HTTPException(409, "先点「挑素材」生成这一镜的建议，再上传素材")
    item = next((x for x in plan.get("items") or [] if x.get("shot_id") == shot_id), None)
    if not item:
        raise HTTPException(404, f"镜头 {shot_id} 不在建议里")

    suffix = (Path(file.filename or "").suffix or ".mp4").lower()
    if suffix not in VIDEO_SUFFIXES:
        raise HTTPException(400, f"不支持 {suffix} 这个格式，传 mp4 / mov / webm 就行")
    cats = {c["id"]: c for c in store.list_categories()}
    cat = (doc.get("meta") or {}).get("category_id") or ""
    if cat not in cats:
        cat = next(iter(cats), "")
    label = (name or "").strip() or Path(file.filename or "上传素材").stem.strip() or "上传素材"
    dest_dir = MATERIAL_DIR / _cat_folder(cat) / "上传"
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe = _safe_name(label, "上传素材")
    dest = dest_dir / f"{safe}{suffix}"
    n = 2
    while dest.exists():
        dest = dest_dir / f"{safe}_{n}{suffix}"
        n += 1
    with dest.open("wb") as fh:
        shutil.copyfileobj(file.file, fh, 1024 * 1024)
    try:
        info = media.probe_video(dest)
    except Exception as e:
        raise HTTPException(400, f"读不出这个视频：{e}")
    dur = float(info.get("duration") or 0)
    if dur < 0.3:
        raise HTTPException(400, "这个视频太短了（不到 0.3 秒）")

    src = store.add_source(category_id=cat, name=label,
                           rel_path=dest.relative_to(MATERIAL_DIR).as_posix(),
                           duration=dur, width=info["width"], height=info["height"],
                           fps=info["fps"], vcodec=info["vcodec"],
                           acodec=info["acodec"], size=info["size"])
    cid = store.add_clip(source_id=src["id"], category_id=cat, name=label,
                         t_in=0.0, t_out=round(dur, 3))
    # 抽帧放后台：封面晚一两秒出来，卡片先有名字和时长，不用卡着等
    threading.Thread(target=_extract_clip, args=(cid,), daemon=True).start()
    _enqueue_cut(cid)               # 整条上传：file 直接指上传的原片，几乎不花时间
    clip = store.get_clip(cid) or {}

    old = item.get("best")
    item["best"] = _clip_card(clip, float(item.get("target") or 0))
    # 换掉的那条退回备选：传错了还能一键换回来
    alts = [a for a in (item.get("alts") or []) if (a or {}).get("clip_id") != cid]
    if old and old.get("clip_id") != cid and all(a.get("clip_id") != old["clip_id"] for a in alts):
        alts.insert(0, old)
    item["alts"] = alts[:2]
    item["pick_source"] = "manual"
    item["fit"] = None
    item["keep"] = True
    item.pop("note", None)
    _recalc_item(item)
    store.save_match_plan(sid, plan)

    _apply_item_to_doc(doc, item)
    store.save_storyboard(doc)
    log_event("clip-upload", f"{sid} {shot_id} ← {label} {dur:.1f}s ({cid})")
    return {"clip": _clip_json(clip), "applied": True,
            "item": _plan_json({"items": [item]})["items"][0]}


@app.delete("/api/storyboards/{sid}/match/{shot_id}/clip/{cid}")
def drop_match_clip(sid: str, shot_id: str, cid: str):
    """这一镜不用这条素材了：只从这一镜的候选里摘掉，素材库里原样留着。

    唯一不给摘的是「已经写进这一镜画面」的那条（页面也不显示这个按钮）——
    摘了工程就少一块画面，得先「换」一条或点「重新选择」。
    """
    plan = store.get_match_plan(sid)
    if not plan:
        raise HTTPException(404, "还没有匹配建议")
    item = next((x for x in plan.get("items") or [] if x.get("shot_id") == shot_id), None)
    if not item:
        raise HTTPException(404, f"镜头 {shot_id} 不在建议里")
    clip = store.get_clip(cid)
    nm = (clip or {}).get("name") or "这条素材"

    # 已经落到画面上的不许摘
    sb = store.get_storyboard(sid)
    doc = (sb or {}).get("doc") or {}
    cur: dict = {}
    segs = (doc.get("audio") or {}).get("segments") or []
    for shot in doc.get("shots") or []:
        if shot.get("id") == shot_id:
            cur = shot.get("asset") or {}
            break
    else:
        i = item.get("seg_index")
        if i is not None and 0 <= int(i) < len(segs):
            cur = segs[int(i)].get("asset") or {}
    if cur.get("status") == "matched" and (cur.get("ref") == cid
                                           or any((e or {}).get("ref") == cid
                                                  for e in cur.get("extra") or [])):
        raise HTTPException(409, "这条已经写进这一镜的画面了，先用「换」或「重新选择」换掉")

    if (item.get("best") or {}).get("clip_id") == cid:
        item["best"] = None
    item["alts"] = [a for a in (item.get("alts") or []) if (a or {}).get("clip_id") != cid]
    if (item.get("fill") or {}).get("clip_id") == cid:
        item["fill"] = None
        if item.get("fit") == "extend":
            item["fit"] = None
    # 主素材被摘了：把第一条备选顶上来，这一镜不用重新挑
    if not item.get("best") and item.get("alts"):
        item["best"] = item["alts"].pop(0)
        item["fit"] = None
        item["note"] = f"「{nm}」这一镜不用了，先用备选顶上"
    elif item.get("best"):
        item["note"] = f"「{nm}」这一镜不用了（素材库里还在）"
    else:
        item["note"] = f"「{nm}」这一镜不用了，点「重新匹配」再挑一条"
    _recalc_item(item)
    store.save_match_plan(sid, plan)
    log_event("shot-clip-drop", f"{sid} {shot_id} − {nm} ({cid})")
    return {"item": _plan_json({"items": [item]})["items"][0]}


@app.get("/api/storyboards/{sid}/shots/plan")
def get_shot_plan(sid: str):
    """已经出过但没确认的分镜草稿。"""
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    return {"plan": store.get_shot_plan(sid),
            "has_shots": bool(sb["doc"].get("shots")),
            "has_llm": storyplanner.llm_ready()}


@app.post("/api/storyboards/{sid}/shots/plan")
def make_shot_plan(sid: str, body: dict = Body(default={})):
    """把配音段拆成镜头草稿。mode=rule 走本地规则，mode=llm 走大模型。"""
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]
    segs = (doc.get("audio") or {}).get("segments") or []
    if not segs:
        raise HTTPException(409, "还没有配音段，先拆段再出分镜")
    # 分镜要把每段音频的真实时长分给镜头，没配音只能按字数估，拆出来的时长全错
    if not _is_voiced(doc):
        raise HTTPException(409, "配音还没配完：先配完音再出分镜，镜头时长要按真实音频拆")
    body = body or {}
    mode = body.get("mode") or "rule"
    cat = (doc.get("meta") or {}).get("category_id") or ""
    if mode == "llm":
        if not storyplanner.llm_ready():
            raise HTTPException(400, "还没配置分镜用的文本模型，先到设置页填 Key")
        try:
            plan = storyplanner.plan_llm(doc, body, store.clips_for_match(cat))
        except llm.LLMError as e:
            raise HTTPException(400, f"{e.msg}{('：' + e.detail) if e.detail else ''}") from None
    else:
        plan = storyplanner.plan_rules(doc, store.clips_for_match(cat))
    plan["sid"] = sid
    store.save_shot_plan(sid, plan)
    return {"plan": plan}


@app.patch("/api/storyboards/{sid}/shots/plan/{key}")
def patch_shot_plan(sid: str, key: str, body: dict = Body(...)):
    """改一个镜头：画面描述、景别、角色、删掉/恢复。"""
    plan = store.get_shot_plan(sid)
    if not plan:
        raise HTTPException(404, "还没有分镜草稿，先点「出分镜」")
    it = next((x for x in plan.get("items") or [] if x.get("key") == key), None)
    if not it:
        raise HTTPException(404, f"镜头 {key} 不在草稿里")
    body = body or {}
    v = it.setdefault("visual", {})
    if "description" in body:
        v["description"] = (body.get("description") or "").strip()[:400]
    if "shot_size" in body and body["shot_size"] in storyplanner.SIZE_CN:
        v["shot_size"] = body["shot_size"]
    if "role" in body and body["role"] in ("hook", "body", "proof", "cta"):
        it["role"] = body["role"]
    if "narration" in body:
        it["narration"] = (body.get("narration") or "").strip()[:300]
        it["weight"] = storyplanner._speak_chars(it["narration"])
    if "deleted" in body:
        it["deleted"] = bool(body.get("deleted"))
    plan["stats"] = {
        "segments": plan.get("stats", {}).get("segments") or len(
            (store.get_storyboard(sid)["doc"].get("audio") or {}).get("segments") or []),
        "shots": sum(1 for x in plan.get("items") or [] if not x.get("deleted")),
        "with_asset": sum(1 for x in plan.get("items") or []
                          if not x.get("deleted") and (x.get("asset") or {}).get("ref")),
    }
    store.save_shot_plan(sid, plan)
    return {"item": it, "stats": plan["stats"]}


@app.post("/api/storyboards/{sid}/shots/plan/apply")
def apply_shot_plan(sid: str):
    """确认写入：生成 doc.shots，重排时间轴，段上已配的素材继承给该段第一个镜头。"""
    plan = store.get_shot_plan(sid)
    if not plan:
        raise HTTPException(404, "还没有分镜草稿")
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]
    res = storyplanner.apply_plan(doc, plan)
    _fix_doc_meta(doc)
    store.save_storyboard(doc)
    # 分镜一变，按段算出来的素材建议（SG01…）就对不上了，作废；素材已经继承到镜头上了
    store.drop_match_plan(sid)
    store.drop_shot_plan(sid)
    # 分镜出来了，正好按镜头配一次素材：用户下一步就是逐镜检查/换素材，
    # 不用再手动点一次「挑素材」
    try:
        worker.auto_match(sid)
    except Exception:  # noqa: BLE001 自动匹配失败不该挡住出分镜
        pass
    return res


@app.delete("/api/storyboards/{sid}/shots/plan")
def drop_shot_plan(sid: str):
    store.drop_shot_plan(sid)
    return {"ok": True}


SHOT_ROLES = ("hook", "body", "proof", "cta")


MIN_SHOT_SEC = 0.4      # 一个镜头最短留 0.4 秒，再短剪映里就是一帧闪


def _set_shot_seconds(doc: dict, shot: dict, target: float) -> tuple[float, float]:
    """把某一镜的时长定成 target 秒，同段其他镜头按原比例分剩下的时间。

    段的总长由这段口播音频决定，改单个镜头改不了总长，只能重新分配：
    这一镜拿走 want 秒，其余镜头按原来的权重比例吃掉 base - want。
    返回 (实际分配到的秒数, 该段总长)；段不存在或总长为 0 时返回 (0, 0)。
    """
    segs = (doc.get("audio") or {}).get("segments") or []
    idx = int(shot.get("segment") or 0)
    if not (0 <= idx < len(segs)):
        return 0.0, 0.0
    seg = segs[idx]
    base = float(seg.get("end") or 0) - float(seg.get("start") or 0)
    if base <= 0:
        return 0.0, 0.0
    group = [s for s in (doc.get("shots") or []) if int(s.get("segment") or 0) == idx]
    others = [s for s in group if s is not shot]
    if not others:                       # 这一段就一个镜头，时长只能等于整段
        return round(base, 3), round(base, 3)
    want = min(max(float(target), MIN_SHOT_SEC),
               base - MIN_SHOT_SEC * len(others))
    want = max(want, MIN_SHOT_SEC)
    rest = max(base - want, MIN_SHOT_SEC * len(others))
    ow = sum(max(float(s.get("weight") or 1), 0.01) for s in others) or 1.0
    for s in others:
        s["weight"] = round(max(float(s.get("weight") or 1), 0.01) / ow * rest, 4)
    shot["weight"] = round(want, 4)
    shot["dur_fixed"] = round(want, 3)   # 记住「这一镜是我定的秒数」，改台词时别被字数盖掉
    return round(want, 3), round(base, 3)


def _sync_plan_targets(sid: str, doc: dict) -> None:
    """建议表里每条的目标时长跟着分镜走。

    卡片上的「12.3s」和「够用 / 差 0.2s」都是按 target 算的，
    不同步的话改完时长卡片还显示老秒数，配素材也会按错的长度挑。
    """
    plan = store.get_match_plan(sid)
    if not plan:
        return
    dur = {s.get("id"): float(s.get("duration") or 0) for s in doc.get("shots") or []}
    changed = False
    for it in plan.get("items") or []:
        d = dur.get(it.get("shot_id"))
        if d and abs(float(it.get("target") or 0) - d) > 0.01:
            it["target"] = round(d, 3)
            changed = True
    if changed:
        store.save_match_plan(sid, plan)


@app.patch("/api/storyboards/{sid}/shots/{shot_id}")
def patch_shot(sid: str, shot_id: str, body: dict = Body(...)):
    """改一条分镜：台词、画面描述、景别、角色。只动这一条，别的镜头不受影响。

    配素材面板上「配的素材很差」多半是因为画面描述太笼统（或压根没写），
    所以这里必须能就地改，改完再对这一条重配素材才有意义。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]
    seg_mode = False
    shot = next((s for s in doc.get("shots") or [] if s.get("id") == shot_id), None)
    if not shot:
        # 没拆镜时卡片 id 是 SG01 这种，直接改对应那一段的画面描述。
        # 段上的 visual 会被 matcher 当画面线索用，写一句话比只有台词准得多。
        m = re.match(r"^SG(\d+)$", shot_id or "")
        segs = (doc.get("audio") or {}).get("segments") or []
        if m and 1 <= int(m.group(1)) <= len(segs):
            shot = segs[int(m.group(1)) - 1]
            seg_mode = True
        else:
            raise HTTPException(404, f"分镜里没有镜头 {shot_id}")
    body = body or {}
    reweight = False
    sec_info = None

    # 「这一镜占多少秒」：一段口播拆成好几个镜头时，默认按台词字数分，
    # 想给某个镜头多一点就得能手动定，否则只能全段均分。
    if "seconds" in body and not seg_mode:
        if body.get("seconds") in (None, "", "auto"):
            # 交回「按字数分」：用户不想再固定这一镜了
            shot.pop("dur_fixed", None)
            shot["weight"] = max(float(storyplanner._speak_chars(shot.get("narration") or "")), 0.01)
            reweight = True
        else:
            try:
                want = float(body["seconds"])
            except (TypeError, ValueError):
                raise HTTPException(400, "seconds 要是数字（秒）")
            used, base = _set_shot_seconds(doc, shot, want)
            if used <= 0:
                raise HTTPException(400, "这一段还没有配音时长，先在配音面板生成音频再来调镜头时长")
            sec_info = {"seconds": used, "seg_total": base, "wanted": round(want, 3)}
            reweight = True

    # 段模式下台词就是配音原文，改了字音频对不上，只让它改画面
    if "narration" in body and not seg_mode:
        txt = (body.get("narration") or "").strip()[:300]
        shot["narration"] = txt
        # 台词字数决定这一镜在该段音频里占多少时长，改字必须重算权重，
        # 否则时间轴还是按老字数分的；用户手动定过秒数就按那个秒数重排。
        if shot.get("dur_fixed"):
            _set_shot_seconds(doc, shot, float(shot["dur_fixed"]))
        else:
            shot["weight"] = max(float(storyplanner._speak_chars(txt)), 0.01)
        reweight = True

    v = shot.get("visual")
    if not isinstance(v, dict):
        v = shot["visual"] = {}
    if "description" in body:
        v["description"] = (body.get("description") or "").strip()[:400]
    if body.get("shot_size") in storyplanner.SIZE_CN:
        v["shot_size"] = body["shot_size"]
    if body.get("role") in SHOT_ROLES:
        shot["role"] = body["role"]

    if reweight:
        worker.recompute_timeline(doc)
    _fix_doc_meta(doc)
    store.save_storyboard(doc)
    _sync_plan_targets(sid, doc)
    out = {"shot": shot, "seg_mode": seg_mode}
    if sec_info:
        out.update(sec_info)
    return out


def _join_narration(a: str, b: str) -> str:
    """两句台词接成一句：前一句有标点就直接接，没有补逗号，别糊成「...元一罐...」。"""
    a, b = (a or "").strip(), (b or "").strip()
    if not a:
        return b
    if not b:
        return a
    return a + ("" if a[-1] in "，。！？、；：,.!?;:…" else "，") + b


def _merge_next_segment(sid: str, doc: dict, shot_id: str) -> dict:
    """段模式下的「并下一镜」：把这一段和下一段的配音接成一条。

    没出分镜时一段就是一个画面，合并两段等于「一个画面盖住两段话」：
    音频真拼一条、台词接上、时长相加，后面各段顺次前移、重新编号。
    还原点存整份 segments + 建议表快照，撤销就是把两份写回去。
    """
    audio = doc.setdefault("audio", {})
    segs = audio.get("segments") or []
    key = str(shot_id or "")
    if not (key.startswith("SG") and key[2:].isdigit()):
        raise HTTPException(404, f"没有 {key or '这一段'}（段编号是 SG01、SG02…）")
    i = int(key[2:]) - 1
    if not (0 <= i < len(segs)):
        raise HTTPException(404, f"配音里没有 {key} 这一段，刷新页面再试")
    if i + 1 >= len(segs):
        raise HTTPException(409, "这是最后一段，后面没有可合并的段")
    a, b = segs[i], segs[i + 1]

    def _abs(p: str) -> Path:
        s = str(p or "").replace("\\", "/")
        return (ROOT / s) if s and not s.startswith("/") else Path(s)

    fa, fb = _abs(a.get("file") or ""), _abs(b.get("file") or "")
    if not (fa.exists() and fb.exists()):
        raise HTTPException(409, "这两段的配音文件不全，先去配音页重新合成再合并")

    dest = ROOT / "data" / "audio" / sid / f"seg{i + 1:02d}_merged_{int(time.time())}.flac"
    try:
        media.concat_audio([fa, fb], dest)
    except Exception as e:
        raise HTTPException(502, f"拼配音失败：{e}")
    dur = float(chenyu.audio_duration(dest) or 0) or (
        float(a.get("duration") or 0) + float(b.get("duration") or 0))
    if dur <= 0.1:
        raise HTTPException(502, "拼出来的配音时长不对，没敢改：先检查这两段的音频")
    rel = worker.rel(dest)

    plan = store.get_match_plan(sid)
    undo = {
        "type": "seg", "shot_id": key, "b": {"id": f"SG{i + 2:02d}"},
        "at": datetime.now().strftime("%m-%d %H:%M"),
        "segments": copy.deepcopy(segs),
        "duration_sec": audio.get("duration_sec"),
        "plan": copy.deepcopy(plan) if plan else None,
        "merged_file": rel,
    }

    # 台词接上：上一句结尾已经有标点就直接接，没有才补逗号（别拼出「。，」）
    ta = (a.get("text") or "").strip()
    tb = (b.get("text") or "").strip()
    if ta and tb:
        a["text"] = ta + tb if ta[-1] in "。！？；，、,.!?" else f"{ta}，{tb}"
    else:
        a["text"] = ta or tb
    a["file"] = rel
    a["duration"] = round(dur, 3)
    a["dur_plan"] = round(dur, 3)
    a["est_duration"] = round(dur, 3)
    va, vb = a.get("visual") or {}, b.get("visual") or {}
    da = (va.get("description") or "").strip()
    db = (vb.get("description") or "").strip()
    if da or db:
        a["visual"] = {**va, "description": "；".join([x for x in (da, db) if x])}
    # 下一段已经配好的画面别丢：这一段空着就接过来
    if not (a.get("asset") or {}).get("ref") and (b.get("asset") or {}).get("ref"):
        a["asset"] = b["asset"]

    del segs[i + 1]
    t = 0.0
    for k, s in enumerate(segs):
        s["idx"] = k
        s["start"] = round(t, 3)
        t += float(s.get("duration") or 0)
        s["end"] = round(t, 3)
    audio["duration_sec"] = round(t, 3)

    # 建议表：删掉被并掉的那条，后面重编号；合并后这条时长变了要重判状态
    if plan:
        items = [x for x in (plan.get("items") or []) if x.get("shot_id") != f"SG{i + 2:02d}"]
        for k, x in enumerate(items):
            x["shot_id"] = f"SG{k + 1:02d}"
            si = x.get("seg_index")
            if si is not None and int(si) > i + 1:
                x["seg_index"] = int(si) - 1
        it = next((x for x in items if x.get("shot_id") == key), None)
        if it:
            it["target"] = round(dur, 2)
            it["note"] = "两段已合并，时长变了，点「重新匹配」重挑"
            _recalc_item(it)
        plan["items"] = items
        plan["stats"] = _stat_items(items)
        store.save_match_plan(sid, plan)

    doc.setdefault("meta", {})["id"] = sid
    doc["meta"]["undo_merge"] = undo
    _fix_doc_meta(doc)
    store.save_storyboard(doc)
    log_event("merge-seg", f"{sid} {key} + {undo['b']['id']} → {dur:.2f}s")
    return {"shot": {"id": key, "duration": round(dur, 2), "text": a["text"]},
            "removed": undo["b"]["id"], "cleared_assets": 0, "cancelled_tasks": 0,
            "note": "两段已合并，时长变了，点「重新匹配」重挑",
            "audio_merged": True, "audio_note": "", "duration": round(dur, 2),
            "seg_mode": True, "undo": undo}


@app.post("/api/storyboards/{sid}/shots/{shot_id}/merge-next")
def merge_next_shot(sid: str, shot_id: str):
    """把这一镜和后面紧挨着的一镜合并成一镜（同一段配音内才行）。

    两镜都想用 AI 生成时，合成一镜只出一次画面：时长相加、台词接上、
    画面描述用「；」连起来，编号不重排（后一镜的号空着），
    免得打断已经生成的素材和任务对镜头的引用。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]
    shots = doc.get("shots") or []
    # 还没出分镜：一段就是一个画面，合并两段走段模式那条路（拼音频 + 重编号）
    if not shots:
        return _merge_next_segment(sid, doc, shot_id)
    i = next((k for k, s in enumerate(shots) if s.get("id") == shot_id), None)
    if i is None:
        raise HTTPException(404, f"分镜里没有镜头 {shot_id}")
    if i + 1 >= len(shots):
        raise HTTPException(409, "这是最后一镜，后面没有可合并的镜头")
    a, b = shots[i], shots[i + 1]
    ai = int(a.get("segment") or 0)
    bi = int(b.get("segment") or 0)

    # 跨段合并：两镜分属两段配音时，段也要合成一条，否则合并后的镜头没有连续音频。
    # 只允许合并相邻的两段（a 段的最后一段 + b 段），中间隔着别的段就没法用一条音轨表达。
    audio_undo = None
    merged_note = ""
    if ai != bi:
        if bi != ai + 1:
            raise HTTPException(409, f"{a['id']} 在第 {ai + 1} 段、{b['id']} 在第 {bi + 1} 段，"
                                    f"中间隔着别的段：只能合并相邻两段。先把中间的段合过来再试")
        segs = (doc.get("audio") or {}).get("segments") or []
        if not (0 <= ai < len(segs) and bi < len(segs)):
            raise HTTPException(409, "音频段信息对不上，没法合并这两镜的配音")
        seg_a, seg_b = segs[ai], segs[bi]

        def _abs(p: str) -> Path:
            s = str(p or "").replace("\\", "/")
            return (ROOT / s) if s and not s.startswith("/") else Path(s)

        fa, fb = _abs(seg_a.get("file") or ""), _abs(seg_b.get("file") or "")
        merged_file = ""
        merged_dur = 0.0
        if fa.is_file() and fb.is_file():
            dest = ROOT / "data" / "audio" / str(sid) / f"seg{ai + 1:02d}_m{int(time.time())}.flac"
            try:
                media.concat_audio([fa, fb], dest)
                merged_file = str(dest.relative_to(ROOT)).replace("\\", "/")
                merged_dur = media.probed_duration(dest)
            except Exception as e:  # noqa: BLE001 拼不上就别硬合，宁可报错让用户重配音
                raise HTTPException(500, f"两段配音拼不到一起：{e}") from e
        else:
            merged_note = "其中一段还没有配音，只合并了文字和时长，配音要重新生成"

        audio_undo = {
            "segments": copy.deepcopy(segs),
            "meta": {k: copy.deepcopy((doc.get("audio") or {}).get(k))
                     for k in ("cuts", "cut_conf", "src_audio", "src_duration",
                               "src_idxs", "src_texts")},
            "merged_file": merged_file,
            "shift_after": bi,
        }
        seg_a["text"] = _join_narration(seg_a.get("text"), seg_b.get("text"))[:400]
        if merged_file:
            seg_a["file"] = merged_file
            seg_a["duration"] = round(merged_dur or 0, 3)
            seg_a["est_duration"] = seg_a["duration"]
        else:
            seg_a["duration"] = round(float(seg_a.get("duration") or 0)
                                      + float(seg_b.get("duration") or 0), 3)
        seg_a["cut_conf"] = "merged"
        segs.pop(bi)
        for k, s in enumerate(segs):
            s["idx"] = k
        # 段少了一段，后面所有段索引前移；镜头上的 segment 一起跟着改
        for sh in shots:
            if int(sh.get("segment") or 0) > bi:
                sh["segment"] = int(sh["segment"]) - 1
        # 切点体系（src_audio + cuts）按"一段一句"排的，段合并后对不上，清掉走自动重排
        audio = doc.setdefault("audio", {})
        for k in ("cuts", "cut_conf", "src_audio", "src_duration", "src_idxs", "src_texts"):
            audio.pop(k, None)

    # 点错了要能退回去：把这两镜的原样、以及建议表里对应的两条一起存进
    # doc.meta.undo_merge，只保留最近一次合并（再合一次就覆盖）
    undo = {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "shot_id": a["id"],
        "removed_index": i + 1,
        # 必须深拷贝：下面会就地改 a["visual"]，浅引用会把还原点一起改掉
        "a_before": {
            "narration": a.get("narration"),
            "weight": a.get("weight"),
            "visual": copy.deepcopy(a.get("visual") or {}),
            "asset": copy.deepcopy(a.get("asset") or {}),
        },
        "b": copy.deepcopy(b),
        # 跨段合并才有的还原点：原段数组、切点元数据、临时拼出来的音频文件
        "audio": audio_undo,
    }
    plan = store.get_match_plan(sid)
    if plan:
        items = plan.get("items") or []
        ia = next((k for k, x in enumerate(items) if x.get("shot_id") == a["id"]), None)
        ib = next((k for k, x in enumerate(items) if x.get("shot_id") == b["id"]), None)
        undo["items"] = {
            "a": copy.deepcopy(items[ia]) if ia is not None else None, "a_index": ia,
            "b": copy.deepcopy(items[ib]) if ib is not None else None, "b_index": ib,
        }

    a["narration"] = _join_narration(a.get("narration"), b.get("narration"))[:300]
    a["weight"] = max(float(storyplanner._speak_chars(a["narration"])), 0.01)

    va = a.get("visual") if isinstance(a.get("visual"), dict) else {}
    vb = b.get("visual") if isinstance(b.get("visual"), dict) else {}
    a["visual"] = va
    da = (va.get("description") or "").strip()
    db = (vb.get("description") or "").strip()
    if db and db != da:
        va["description"] = (da + "；" + db)[:400] if da else db[:400]

    # 合成一镜后原来那两条素材的时长都对不上了（尤其 AI 生成的短片），
    # 留着比清掉更容易误用，所以清掉并告诉前端清了几条
    cleared = 0
    for s in (a, b):
        if (s.get("asset") or {}).get("ref"):
            s["asset"] = {}
            cleared += 1

    shots.pop(i + 1)
    worker.recompute_timeline(doc)

    # 建议表：删掉被合并那条，留下的一条标成需要重挑（时长变了）
    stale_note = ""
    if plan:
        items = plan.get("items") or []
        dropped = [x for x in items if x.get("shot_id") in (a["id"], b["id"])]
        keep = next((x for x in dropped if x.get("shot_id") == a["id"]), None)
        rest = [x for x in items if x.get("shot_id") not in (a["id"], b["id"])]
        if keep:
            keep.update({
                "narration": a["narration"],
                "description": va.get("description") or keep.get("description") or "",
                "target": a.get("duration") or keep.get("target"),
                "status": "none", "best": None, "alts": [], "fill": None,
                "need": 0.0, "keep": False,
                "note": "镜头已合并，时长变了，点「重新匹配」重挑",
            })
            rest.insert(min(i, len(rest)), keep)
            stale_note = keep["note"]
        plan["items"] = rest
        plan["stats"] = _stat_items(rest)
        store.save_match_plan(sid, plan)

    # 这两镜还没跑完的 AI 生成任务作废：回来也是按老时长出的片子
    cancelled = 0
    for t in store.list_tasks(sid, limit=500):
        if t.get("kind") != "shot_ai" or t.get("status") not in ("pending", "submitted", "running"):
            continue
        if (t.get("payload") or {}).get("shot_id") in (a["id"], b["id"]):
            try:
                _cancel_one(t)
                cancelled += 1
            except Exception:
                pass

    _fix_doc_meta(doc)
    # 合并信息存进 doc.meta：刷新页面也还能撤销
    doc["meta"].setdefault("id", sid)
    doc["meta"]["undo_merge"] = undo
    store.save_storyboard(doc)
    return {"shot": a, "removed": b["id"], "cleared_assets": cleared,
            "cancelled_tasks": cancelled, "note": stale_note,
            "audio_merged": bool(audio_undo), "audio_note": merged_note,
            "duration": a.get("duration"), "undo": undo}


@app.post("/api/storyboards/{sid}/shots/undo-merge")
def undo_merge_shots(sid: str):
    """撤销上一次「并下一镜」：两镜复原，建议表里那两条也复原。

    只保留最近一次合并的还原点；再合一次就被新的覆盖，避免存一长串历史。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]
    undo = (doc.get("meta") or {}).get("undo_merge")
    if not undo:
        raise HTTPException(409, "没有可撤销的合并（只保留最近一次）")

    # 段模式：快照里有整份 segments，直接写回去就行
    if undo.get("type") == "seg":
        audio = doc.setdefault("audio", {})
        audio["segments"] = undo.get("segments") or []
        if undo.get("duration_sec") is not None:
            audio["duration_sec"] = undo["duration_sec"]
        mf = undo.get("merged_file") or ""
        if mf:
            try:
                (ROOT / mf).unlink(missing_ok=True)
            except OSError:
                pass
        doc["meta"].pop("undo_merge", None)
        _fix_doc_meta(doc)
        store.save_storyboard(doc)
        if undo.get("plan"):
            store.save_match_plan(sid, undo["plan"])
        log_event("undo-merge", f"{sid} 段模式 {undo.get('shot_id')} + {undo.get('b', {}).get('id')}")
        return {"restored": undo.get("b", {}).get("id") or "下一段",
                "seg_mode": True}

    shots = doc.get("shots") or []
    a = next((s for s in shots if s.get("id") == undo.get("shot_id")), None)
    if not a:
        raise HTTPException(409, f"合并后的镜头 {undo.get('shot_id')} 已经不在了，撤销对不上")
    before = undo.get("a_before") or {}
    a["narration"] = before.get("narration") or ""
    a["weight"] = before.get("weight") or max(
        float(storyplanner._speak_chars(a["narration"])), 0.01)
    a["visual"] = before.get("visual") or {}
    a["asset"] = before.get("asset") or {}
    at = int(undo.get("removed_index") or len(shots))
    shots.insert(min(max(at, 0), len(shots)), undo["b"])

    # 跨段合并过：把音频段还原回去（原来的段文件都还在，只是被从数组里摘掉了），
    # 后面各段的索引再顺次加一，最后删掉临时拼出来的那条音频
    au = undo.get("audio")
    if isinstance(au, dict):
        audio = doc.setdefault("audio", {})
        audio["segments"] = au.get("segments") or []
        for k, v in (au.get("meta") or {}).items():
            if v is None:
                audio.pop(k, None)
            else:
                audio[k] = v
        shift = au.get("shift_after")
        if shift is not None:
            for s in shots:
                if s.get("id") == undo["b"].get("id"):
                    continue
                if int(s.get("segment") or 0) >= int(shift):
                    s["segment"] = int(s["segment"]) + 1
        mf = au.get("merged_file") or ""
        if mf:
            try:
                (ROOT / mf).unlink(missing_ok=True)
            except OSError:
                pass

    worker.recompute_timeline(doc)
    doc["meta"].pop("undo_merge", None)
    _fix_doc_meta(doc)
    store.save_storyboard(doc)

    plan = store.get_match_plan(sid)
    if plan and isinstance(undo.get("items"), dict):
        u = undo["items"]
        items = [x for x in (plan.get("items") or [])
                 if x.get("shot_id") not in (undo["shot_id"], undo["b"].get("id"))]
        for key, idx_key in (("a", "a_index"), ("b", "b_index")):
            it = u.get(key)
            if not it:
                continue
            pos = u.get(idx_key)
            pos = len(items) if pos is None else min(int(pos), len(items))
            items.insert(pos, it)
        plan["items"] = items
        plan["stats"] = _stat_items(items)
        store.save_match_plan(sid, plan)
    return {"ok": True, "restored": undo["b"].get("id"), "shot": a}


def _stat_items(items: list[dict]) -> dict:
    st = {"shots": len(items), "ready": 0, "short": 0, "none": 0, "filled": 0, "weak": 0}
    for it in items:
        k = it.get("status") or "none"
        if k in st:
            st[k] += 1
    return st


@app.post("/api/storyboards/{sid}/match/{shot_id}/rematch")
def rematch_shot(sid: str, shot_id: str):
    """只重配这一条镜头，其他镜头的选择原样留着。

    改完画面描述后从库里按新线索再挑一次，比让用户去「重新挑素材」把
    几十条全部推翻重来合理得多。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]
    units, _m = matcher.match_units(doc)
    if not units:
        raise HTTPException(409, "这个工程还没有配音段：先在「配音」里拆段生成音频")
    plan = store.get_match_plan(sid) or _run_match(sid)
    items = plan.get("items") or []
    old = next((x for x in items if x.get("shot_id") == shot_id), None)
    if not old:
        raise HTTPException(404, f"镜头 {shot_id} 不在建议里")

    cat = (doc.get("meta") or {}).get("category_id") or ""
    fresh = matcher.match_doc(doc, store.clips_for_match(cat), category_id=cat)
    new = next((x for x in fresh.get("items") or [] if x.get("shot_id") == shot_id), None)
    if not new:
        raise HTTPException(400, "这一镜没有可匹配的候选")
    # 备注是用户写的，重配素材不该把它清掉
    new["note"] = old.get("note") or ""
    items[items.index(old)] = new
    plan["items"] = items
    plan["stats"] = _stat_items(items)
    store.save_match_plan(sid, plan)
    return {"item": _plan_json({"items": [new]})["items"][0], "stats": plan["stats"]}


@app.get("/api/storyboards/{sid}/shots/{shot_id}/ai-prompt")
def shot_ai_prompt(sid: str, shot_id: str):
    """给「AI 生成」入口用：把镜头画面描述整理成一段可直接用的视频提示词。"""
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    doc = sb["doc"]
    plan = store.get_match_plan(sid) or {}
    item = next((x for x in plan.get("items") or [] if x["shot_id"] == shot_id), None)

    shot = next((s for s in doc.get("shots") or [] if s.get("id") == shot_id), None)
    if not shot:
        # 还没出分镜：按配音段生成提示词
        segs = (doc.get("audio") or {}).get("segments") or []
        i = (item or {}).get("seg_index")
        seg = segs[int(i)] if i is not None and 0 <= int(i) < len(segs) else None
        if not seg:
            raise HTTPException(404, "镜头不存在")
        shot = {"narration": seg.get("text") or "", "duration": item.get("target") if item else 0,
                "visual": {}}

    v = shot.get("visual")
    if not isinstance(v, dict):
        v = {"description": str(v or "")}
    desc = (v.get("description") or "").strip()
    size = {"close": "特写", "medium_close": "近景", "medium": "中景",
            "wide": "全景", "extreme_close": "大特写"}.get(v.get("shot_size") or "", "")
    dur = float(shot.get("duration") or 0)
    best = ((item or {}).get("best") or {})
    ref = best.get("cover_url") or _lib_url(best.get("cover") or "")
    parts = [desc or shot.get("narration") or ""]
    if size:
        parts.append(size)
    if dur:
        parts.append(f"{dur:.1f}秒，竖屏 9:16")
    parts.append("真实实拍质感，暖光，不要字幕，不要水印")
    return {
        "shot_id": shot_id,
        "prompt": "，".join(p for p in parts if p),
        "negative": "字幕，水印，变形，多余手指，塑料感，AI 味",
        "duration": round(dur, 2),
        "ref_frame": ref,
    }


# ---------------------------------------------------------------- 镜头 AI 生成
def _media_url(p: str) -> str:
    """把库里的相对路径变成能直接 <img src> 的地址。

    data/ 下的是角色图、配音；其余都是相对 素材库/ 的（藕粉/帧图/xxx.jpg），
    走 library-files 挂载。
    """
    p = (p or "").replace("\\", "/").lstrip("/")
    if not p:
        return ""
    if p.startswith("data/"):
        return "/media/" + p[5:]
    if p.startswith("素材库/"):
        return "/library-files/" + p[4:]
    return "/library-files/" + p


# ---------------------------------------------------------------- 段与 AI 画面
def _seg_units(doc: dict) -> list[dict]:
    """按配音段列出「能生成画面的单位」：SG01、SG02…

    分镜这一层已经砍掉，AI 生成的单位就是一条口播。老工程里还有 shots 也
    不再按镜头走，否则一段话会被拆成几个任务、应用的时候对不上音频。
    """
    segs = (doc.get("audio") or {}).get("segments") or []
    units = []
    for i, s in enumerate(segs):
        units.append({
            "id": f"SG{i + 1:02d}",
            "segment": i,
            "kind": str(s.get("kind") or "vo"),
            "narration": s.get("text") or "",
            "duration": round(float(s.get("duration") or s.get("dur_plan") or 0), 3),
            "role": "",
            "visual": s.get("visual") if isinstance(s.get("visual"), dict) else {},
            "uid": s.get("uid") or "",
        })
    return units


def _ensure_seg_uids(doc: dict) -> bool:
    """每段一个稳定编号 uid：拆段、并段之后，AI 任务靠它认回自己那一段。"""
    segs = (doc.get("audio") or {}).get("segments") or []
    changed = False
    for i, s in enumerate(segs):
        if not s.get("uid"):
            s["uid"] = f"s{i + 1:02d}_{uuid.uuid4().hex[:6]}"
            changed = True
    return changed


def _ai_video_item(clip_id: str, task_id: str = "", name: str = "",
                   duration: float = 0.0) -> dict:
    """一条「已应用」的 AI 片子。名字和地址都从库里现查，库里删了也能看出来。"""
    clip = store.get_clip(clip_id) or {}
    rel = clip.get("source_path") or ""
    return {
        "clip_id": clip_id,
        "task_id": task_id or "",
        "name": name or clip.get("name") or "AI 生成",
        "duration": round(float(duration or clip.get("t_out") or 0), 2),
        "url": _lib_url(rel, clip.get("lib") or "ai") if rel else "",
        "applied_at": time.strftime("%Y-%m-%d %H:%M"),
    }


def _migrate_legacy_ai(sid: str, doc: dict) -> bool:
    """老工程把 AI 出的片子记在 shots[].asset / match_plans 上，砍掉分镜后收到所属段。

    只搬 source=='ai' 的，搬完打标记，不会重复搬，也不会动别的数据。
    分镜被删过的老工程（assets 已经不在 doc 里）靠 match_plans 兜回来。
    """
    meta = doc.setdefault("meta", {})
    if meta.get("legacy_ai_moved"):
        return False
    segs = (doc.get("audio") or {}).get("segments") or []
    if not segs:
        return False
    shots = doc.get("shots") or []
    shot_seg = {s.get("id"): int(s.get("segment") or 0) for s in shots}
    changed = False

    def put(i: int, clip_id: str, task_id: str = "", name: str = "", dur: float = 0.0):
        nonlocal changed
        if not (0 <= i < len(segs)) or not clip_id:
            return
        seg = segs[i]
        lst = seg.setdefault("ai_videos", [])
        if any(v.get("clip_id") == clip_id for v in lst):
            return
        lst.append(_ai_video_item(clip_id, task_id, name, dur))
        # 老工程早就把它当画面用了，算采用：草稿转正，素材库里能看见
        store.update_clip(clip_id, origin="")
        changed = True

    for sh in shots:
        a = sh.get("asset") or {}
        if a.get("source") != "ai" or not a.get("ref"):
            continue
        dur = float(a.get("out") or 0) - float(a.get("in") or 0)
        put(int(sh.get("segment") or 0), a["ref"], a.get("task_id") or "",
            a.get("name") or "", dur)

    plan = store.get_match_plan(sid) or {}
    for it in plan.get("items") or []:
        b = it.get("best") or {}
        if b.get("source") != "ai" or not b.get("clip_id"):
            continue
        sid_key = str(it.get("shot_id") or "")
        if isinstance(it.get("seg_index"), int):
            i = int(it["seg_index"])
        elif sid_key.startswith("SG") and sid_key[2:].isdigit():
            i = int(sid_key[2:]) - 1
        else:
            i = shot_seg.get(sid_key, -1)
        put(i, b["clip_id"], b.get("task_id") or "", b.get("name") or "",
            float(b.get("duration") or 0))

    meta["legacy_ai_moved"] = True
    return True


def _prepare_doc(sid: str, doc: dict) -> bool:
    """读工程时顺手做的三件小事：补段 uid、老工程 AI 片子收回段、老切点摊成入出点。"""
    changed = _ensure_seg_uids(doc)
    if _migrate_legacy_ai(sid, doc):
        changed = True
    if _migrate_seg_spans(doc):
        changed = True
    return changed


def _ai_shot(sid: str, shot_id: str):
    """取这条口播段（SG01、SG02…）。分镜砍掉后不再有「镜头」这一层。

    老任务里记的是 S12 这类镜头号，这里翻成它所属的段，保证「重来」还能用。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = sb["doc"]
    key = str(shot_id or "")
    # 自定义任务：不绑口播段。GX01、GX02… 是工程级的「空槽」，
    # 没有台词、没有配音，时长也不跟任何一段走（默认 5 秒，弹窗里能改）。
    if re.fullmatch(r"GX\d+", key):
        return sb, doc, {"id": key, "role": "custom", "narration": "",
                         "duration": 5.0, "segment": -1, "seg_index": -1,
                         "uid": "", "asset": {}, "custom": True}
    if not key.startswith("SG"):
        legacy = next((s for s in (doc.get("shots") or []) if s.get("id") == key), None)
        if legacy:
            key = f"SG{int(legacy.get('segment') or 0) + 1:02d}"
    unit = next((u for u in _seg_units(doc) if u["id"] == key), None)
    if not unit:
        raise HTTPException(404, f"配音里没有 {key} 这一段"
                                 f"（段编号从 SG01 起，改过文案或段数就会变，刷新页面再点）")
    segs = (doc.get("audio") or {}).get("segments") or []
    i = int(unit["segment"])
    shot = dict(unit)
    shot["seg_index"] = i
    shot["uid"] = segs[i].get("uid") or ""
    if segs[i].get("asset"):
        shot["asset"] = segs[i]["asset"]
    return sb, doc, shot


def _ai_refs(shot: dict) -> list[dict]:
    """能给 AI 当参考图的图：角色库的三视图/剧照 + 这个镜头现在配的那条素材封面。"""
    out: list[dict] = []
    for c in store.list_characters():
        for i, p in enumerate(c.get("ref_images") or [], 1):
            out.append({"path": p, "url": _media_url(p),
                        "name": f"{c['name']} · 三视图{i}", "role": "person",
                        "from": "character", "character": c["name"]})
        for i, p in enumerate(c.get("stills") or [], 1):
            out.append({"path": p, "url": _media_url(p),
                        "name": f"{c['name']} · 剧照{i}", "role": "person",
                        "from": "character", "character": c["name"]})
    a = shot.get("asset") or {}
    clip = store.get_clip(a["ref"]) if a.get("ref") else None
    if clip and clip.get("cover") and (ROOT / clip["cover"]).exists():
        out.append({"path": clip["cover"], "url": _media_url(clip["cover"]),
                    "name": f"当前素材封面 · {clip.get('name') or ''}".strip(" ·"),
                    "role": "scene", "from": "clip", "character": ""})
    # 三视图排前面：对口型/图生视频要的是正面清晰的脸，剧照多半是侧脸或远景
    out.sort(key=lambda r: (0 if r.get("from") == "character" else 1,
                            0 if "三视图" in r["name"] else 1 if "剧照" in r["name"] else 2))
    return out


def _product_name(sb: dict) -> str:
    """工程里记的产品名，写提示词要用（包装上的字不能让模型瞎编）。

    meta.product 常常只是个代号（oufen），这时候退到品类名；拿不到就留空，
    让提示词只说"产品"，别硬编一个品牌上去。
    """
    meta = (sb.get("doc") or {}).get("meta") or {}
    p = str(meta.get("product") or "").strip()
    if p and not any("\u4e00" <= ch <= "\u9fff" for ch in p):
        cid = sb.get("category_id") or meta.get("category_id") or ""
        cats = {c["id"]: c["name"] for c in store.list_categories()}
        if cats.get(cid):
            return cats[cid]
    return p


def _not_for_shot(title: str) -> bool:
    """看着就不是出视频的工作流（TTS / 图生图这类）。

    收藏是全站通用的，用户可能收藏了配音工作流；镜头弹窗只该出视频，
    这类收藏就算被钉在「我的收藏」里也没法用。
    """
    t = (title or "").lower()
    audio = ("tts", "声音克隆", "配音", "音频", "音色", "语音合成", "音乐", "唱歌")
    image = ("图生图", "文生图", "修图", "精修", "放大", "抠图", "去水印",
             "资产", "画布", "表情包", "头像", "印花")
    return any(k in t for k in audio) or any(k in t for k in image)


def _shot_workflows(client) -> tuple[list, list]:
    """镜头弹窗的工作流列表：能出视频的候选 + 用户收藏的。

    候选是按标题关键词筛的（155 个里只留 72 个），收藏是用户自己点的星，
    哪怕被筛掉、或者标题里一个关键词都没有，也得摆在弹窗里能用；
    否则就会出现「市场里收藏了，弹窗里还是找不到」。
    """
    items = aishot.list_candidates(client)
    fav_ids = store.favorite_ids()
    known = {w.get("id") for w in items}

    extra = []
    for f in store.list_favorites():
        wid = f.get("workflow_id")
        title = f.get("title") or wid or ""
        if not wid or wid in known or _not_for_shot(title):
            continue
        mode = aishot.classify(title) or "other"
        extra.append({
            "id": wid,
            "title": title or wid,
            "mode": mode,
            "mode_cn": aishot.MODE_CN.get(mode, mode),
            "tags": [],
            "owner": f.get("owner_name") or "",
            "fav": True,
            "extra": True,     # 不在候选里，是收藏补进来的
        })
    for w in items:
        w["fav"] = w.get("id") in fav_ids
    return extra + items, sorted(fav_ids)


@app.get("/api/storyboards/{sid}/shots/{shot_id}/ai-setup")
def shot_ai_setup(sid: str, shot_id: str, workflow_id: str = ""):
    """AI 出画面弹窗要的全部上下文：可选工作流、口播段、参考图、四版提示词。"""
    sb, doc, shot = _ai_shot(sid, shot_id)
    is_custom = bool(shot.get("custom"))
    segs = (doc.get("audio") or {}).get("segments") or []
    idx = int(shot.get("segment") or 0)
    cur = segs[idx] if 0 <= idx < len(segs) else None
    dur = float(shot.get("duration") or (cur or {}).get("duration") or 5)

    segments = []
    for i, s in enumerate(segs):
        f = (s.get("file") or "").replace("\\", "/")
        ok = bool(f) and (ROOT / f).exists()
        segments.append({
            "index": i,
            "text": s.get("text") or "",
            "duration": round(float(s.get("duration") or 0), 2),
            "path": f if ok else "",
            "url": _media_url(f) if ok else "",
            "current": i == idx,
            "kind": s.get("kind") or "vo",
            # 没合成配音的段不能拿去对口型，前端要能看出来并跳过
            "has_audio": ok,
        })

    refs = _ai_refs(shot)

    # 四版提示词都给出去，前端按选中的工作流模式取；用户改了就不覆盖
    prod = _product_name(sb)
    prompts = {}
    for m in ("t2v", "i2v", "ref", "lipsync"):
        prompts[m] = aishot.build_prompt(shot, cur, m, refs=[], duration=dur, product=prod)

    out = {
        "shot": {"id": shot.get("id"), "role": shot.get("role") or "",
                 "narration": shot.get("narration") or "",
                 "duration": round(dur, 2),
                 "segment": idx,
                 "custom": is_custom,
                 "asset": shot.get("asset") or {}},
        "custom": is_custom,
        "segments": segments,
        "refs": refs,
        "prompts": prompts,
        "defaults": {"duration": aishot.clamp_duration(dur), "ratio": "9:16"},
        "workflows": [],
        "workflow": None,
        "values": {},
        "titles": {"product": _product_name(sb)},
        # 弹窗要先知道能不能"看图+重写"，不能就只给基础版，别让用户点了没反应
        "ai": {"text_ready": llm.ready(), "vision_ready": llm.vision_ready(),
               "vision_model": (llm.get_vision_config() or {}).get("model") or "",
               "vision_error": llm.vision_note()},
    }

    try:
        client = worker.get_client()
        out["workflows"], out["fav_ids"] = _shot_workflows(client)
        if workflow_id:
            wf = aishot.describe(client, workflow_id)
            out["workflow"] = wf
            # 口播类要跟音频同长，不能用镜头时长：一个口播段常拆成好几个镜头，
            # 按 3 秒镜头生成会得到一条对不上嘴的 4 秒片
            seg_dur = float((cur or {}).get("duration") or 0)
            eff = seg_dur if (wf["mode"] == "lipsync" and seg_dur > 0) else dur
            vals = {}
            prompts = dict(prompts)
            prompts[wf["mode"]] = aishot.build_prompt(shot, cur, wf["mode"], refs=[],
                                                      duration=eff, product=out["titles"]["product"])
            n_audio = sum(1 for f in wf["fields"]
                          if str(f.get("role") or "").startswith("audio"))
            audio_i = 0
            for f in wf["fields"]:
                r = f.get("role") or ""
                if r == "prompt":
                    # 不再预填整段提示词：用户先写自己的意图，再用 @ 指素材，
                    # 「AI 优化」才按官方格式补全。空的就交给前端提示。
                    vals[f["name"]] = ""
                elif r.startswith("audio"):
                    audio_i += 1
                    # 单路口播才默认挂本段配音；多路参考音频默认留空，让用户自己挑。
                    # 自定义任务一律不预填音频：它本来就不跟口播走，要对口型自己选一段。
                    vals[f["name"]] = ("" if is_custom else
                                       ((cur or {}).get("file") or "") if (n_audio == 1 and audio_i == 1) else "")
                elif r.startswith("image") or r.startswith("video"):
                    # 素材槽不放进 values：它们的 default 是作者留的示例素材，
                    # 不填时本该"不传"，混进 values 会被当成本地文件路径去校验
                    continue
                elif r == "duration":
                    vals[f["name"]] = aishot.clamp_duration(eff)
                elif r == "frames":
                    vals[f["name"]] = int(round(aishot.clamp_duration(eff) * 24))
                elif r == "seed":
                    vals[f["name"]] = random.randint(1, 2**31 - 1)
                elif r == "quality":
                    # 百万像素：平台默认 1，出片慢一截、也贵；0.8 是清晰度与速度的折中
                    # （字符串档位的工作流不认数字，照旧用它自己的默认）
                    qd = f.get("default")
                    vals[f["name"]] = 0.8 if qd is None or isinstance(qd, (int, float)) else qd
                else:
                    vals[f["name"]] = f.get("default")
            out["values"] = vals
            out["effective_duration"] = round(eff, 2)
    except chenyu.ChenyuError as e:
        out["workflows_error"] = str(e)

    return out


@app.post("/api/storyboards/{sid}/shots/{shot_id}/ai-prompt-build")
def shot_ai_prompt_build(sid: str, shot_id: str, body: dict = Body(...)):
    """前端选完参考图后重算提示词 —— 多参考模式必须知道每张图是谁。"""
    sb, doc, shot = _ai_shot(sid, shot_id)
    doc_segs = (doc.get("audio") or {}).get("segments") or []
    idx = int(body.get("segment_index", shot.get("segment") or 0))
    seg = doc_segs[idx] if 0 <= idx < len(doc_segs) else None
    dur = float(body.get("duration") or shot.get("duration") or 5)
    mode = (body.get("mode") or "t2v").strip()
    refs = body.get("refs") or []
    return {"prompt": aishot.build_prompt(shot, seg, mode, refs=refs, duration=dur,
                                          product=_product_name(sb),
                                          hint=str(body.get("hint") or ""),
                                          video=body.get("video") or None)}


@app.post("/api/storyboards/{sid}/shots/{shot_id}/ai-prompt-optimize")
def shot_ai_prompt_optimize(sid: str, shot_id: str, body: dict = Body(...)):
    """看懂真正要传的那几张图，再把手写提示词重写成 H3 官方格式。

    跟 ai-prompt-build 的区别：那个是本地模板秒出（中文、按规则拼），
    这个要调两次模型（看图 + 重写），慢十几秒、花几分钱，所以必须用户点。
    """
    sb, doc, shot = _ai_shot(sid, shot_id)
    segs = (doc.get("audio") or {}).get("segments") or []
    idx = int(body.get("segment_index", shot.get("segment") or 0))
    seg = segs[idx] if 0 <= idx < len(segs) else None
    mode = (body.get("mode") or "t2v").strip()
    refs = body.get("refs") or []
    prompt = str(body.get("prompt") or "")
    dur = float(body.get("duration") or shot.get("duration") or 5)
    # 参考视频：前端把当前选中的那一条（含时长）带上来，提示词里要按 Video 1 写
    video = body.get("video") or None
    if video and not video.get("path"):
        video = None

    if not llm.ready():
        raise HTTPException(400, "还没配分镜模型：设置页填一个文本模型，AI 才能重写提示词")

    # 先核对提示词里 @ 到的素材是不是真的有：对不上就在花钱之前拦下来
    mentions = aishot.parse_mentions(prompt)
    lack = [m["raw"] for m in mentions
            if (m["kind"] == "image" and m["index"] > len(refs))
            or (m["kind"] == "audio" and not (seg or {}).get("file"))
            or (m["kind"] == "video" and not video)]
    if lack:
        raise HTTPException(
            400, "提示词里的 " + "、".join(lack) +
            f" 对不上素材（这次选了 {len(refs)} 张图"
            + ("" if (seg or {}).get("file") else "，这一段也没有音频")
            + ("" if video else "，也没有参考视频") +
            "）。改成实际有的编号，或者先把图/音频/视频选上")

    t0 = time.time()
    try:
        got = aiprompt.optimize(shot, seg, mode, refs=refs, user_prompt=prompt,
                                duration=dur, product=_product_name(sb),
                                force=bool(body.get("force")), mentions=mentions,
                                video=video)
    except llm.LLMError as e:
        log_event("ai-optimize", f"{sid}/{shot_id} 失败：{e.msg} {e.detail[:120]}")
        raise HTTPException(502, f"{e.msg}{('：' + e.detail) if e.detail else ''}")
    got["elapsed_total"] = round(time.time() - t0, 2)
    got["mentions"] = mentions
    log_event("ai-optimize", f"{sid}/{shot_id} mode={mode} refs={len(refs)} "
                             f"vision={got.get('vision')} len={len(got.get('prompt') or '')} "
                             f"{got.get('elapsed_total')}s err={got.get('error') or '-'}")
    return got


@app.get("/api/image-notes")
def image_notes(paths: str = ""):
    """只看已缓存的看图结果：弹窗里选完图先把 AI 已经看过的内容摆出来，不花钱。"""
    out = {}
    for p in [x.strip() for x in (paths or "").split("|") if x.strip()][:9]:
        n = store.get_image_note(p, "")
        if n and n.get("note"):
            out[p] = {"note": n.get("note"), "kind": n.get("kind") or "",
                      "frame": n.get("frame") or ""}
    return {"notes": out}


def _auto_enable_slots(fields: list[dict], uploads: dict, clean: dict) -> list[str]:
    """按"这一路素材到底传没传"把配对的 enabled 开关写成 true/false。

    多参考工作流里每个可选槽位是一对 node_924_image + node_924_enabled，
    开关默认 false；只传文件不打开关，等于把素材丢在门外。
    这里返回被打开的槽位名，方便日志里核对"这次到底用了几路"。

    传了素材默认就开（用户不用管这些同名开关）；但如果人在界面上把这个槽
    手动关掉了（clean 里明确给了 false），就按他的来——"传了但这一镜不用"是
    合理需求，比如同一条参考视频只借第二段的运镜。
    """
    turned = []
    for f in fields:
        if f.get("role") != "enable":
            continue
        tgt = f.get("enable_for") or ""
        has = bool(tgt and tgt in uploads)
        want = clean.get(f["name"])
        if isinstance(want, str):
            want = want.strip().lower() not in ("", "false", "0", "no", "off")
        # 没传素材时开关必须是 false；传了才轮到"用户关没关"
        on = has and want is not False
        clean[f["name"]] = on
        if on:
            turned.append(f.get("enable_of") or tgt)
    return turned


@app.post("/api/storyboards/{sid}/shots/{shot_id}/ai-run")
def shot_ai_run(sid: str, shot_id: str, body: dict = Body(...)):
    """提交一次镜头 AI 生成。文件参数先记本地路径，由后台任务上传。"""
    sb, doc, shot = _ai_shot(sid, shot_id)
    wid = (body.get("workflow_id") or "").strip()
    if not wid:
        raise HTTPException(400, "没有选工作流")
    values = dict(body.get("values") or {})
    files = body.get("files") or {}

    try:
        wf = aishot.describe(worker.get_client(), wid)
    except chenyu.ChenyuError as e:
        raise HTTPException(502, str(e))

    uploads: dict = {}
    clean = {}
    for f in wf["fields"]:
        name = f["name"]
        if f.get("kind") == "file":
            raw = files.get(name) or values.pop(name, "")
            # 参数表里素材的 default 是作者留的示例素材对象，不是这次选的文件
            if isinstance(raw, dict):
                raw = ""
            raw = str(raw or "").strip()
            if not raw:
                continue
            p = Path(raw)
            if not p.is_absolute():
                p = ROOT / raw
            p = p.resolve()
            try:
                p.relative_to(ROOT)
            except ValueError:
                raise HTTPException(400, f"「{f['label']}」的文件不在项目目录里")
            if not p.exists():
                raise HTTPException(400, f"「{f['label']}」的文件不存在")
            uploads[name] = {"path": worker.rel(p), "media_type": f.get("media_type") or "file"}
        elif name in values:
            clean[name] = values[name]

    # 槽位开关自动跟着素材走：平台的 node_xxx_enabled 默认 false，
    # 文件传了但开关没开，跑起来等于没传这一路（多参考工作流全靠它决定用几张图）。
    # 用户不需要知道这些同名开关谁是谁，传了哪一路就开哪一路。
    turned = _auto_enable_slots(wf["fields"], uploads, clean)
    if turned:
        log_event("ai-run", f"{sid}/{shot_id} 自动打开槽位：{turned}")

    # 文件类必填项先查（manifest 只知道"必填但没值"，说不清是缺图还是缺音频）
    lack = [f for f in wf["fields"]
            if f.get("kind") == "file" and f.get("required") and f["name"] not in uploads]
    if lack:
        msgs = []
        for f in lack:
            if f.get("media_type") == "audio":
                msgs.append("「%s」：这一段还没合成配音，先去配音或换一段有配音的"
                            % f["label"])
            elif f.get("media_type") == "image":
                msgs.append("「%s」：还没选图" % f["label"])
            else:
                msgs.append("「%s」：还没选文件" % f["label"])
        log_event("ai-run", f"{sid}/{shot_id} 缺必填：{[f['name'] for f in lack]}")
        raise HTTPException(400, "；".join(msgs))

    # 提示词里的 @图像1 / @口播1 是给人看的，H3 不认识：提交前换成 <Picture 1>/Image N/<Audio 1>
    pname = next((f["name"] for f in wf["fields"] if f.get("role") == "prompt"), "")
    n_img = sum(1 for v in uploads.values() if v.get("media_type") == "image")
    n_audio = sum(1 for v in uploads.values() if v.get("media_type") == "audio")
    n_video = sum(1 for v in uploads.values() if v.get("media_type") == "video")
    has_audio = n_audio > 0
    has_video = n_video > 0
    if pname and clean.get(pname):
        raw_prompt = str(clean[pname])
        bad = [m["raw"] for m in aishot.parse_mentions(raw_prompt)
               if (m["kind"] == "image" and m["index"] > n_img)
               or (m["kind"] == "audio" and m["index"] > n_audio)
               or (m["kind"] == "video" and m["index"] > n_video)]
        if bad:
            raise HTTPException(400, "提示词里的 " + "、".join(bad) +
                                f" 对不上这次上传的素材（{n_img} 张图"
                                + (f"，{n_audio} 段音频" if n_audio else "，没有音频")
                                + (f"，{n_video} 段视频" if n_video else "，没有视频") + "）")
        fixed = aishot.resolve_mentions(raw_prompt, wf["mode"], n_img, has_audio, has_video,
                                        n_audios=n_audio, n_videos=n_video)
        clean[pname] = fixed["text"]
        if fixed["warns"]:
            log_event("ai-run", f"{sid}/{shot_id} 提示词引用提醒：{fixed['warns']}")

    # 文件参数不走 inputs：它们由后台任务上传后换成 asset:// 再塞进去，
    # 混进 build_inputs 会因为"必填但没值"被当成缺参数（以前就是这里把提交卡死的）
    try:
        inputs = manifest.build_inputs([f for f in wf["fields"] if f.get("kind") != "file"],
                                       clean)
    except ValueError as e:
        raise HTTPException(400, str(e))

    # 提示词存两版：你自己写的那版（AI 优化前）和真正提交上去的那版。
    # 抽卡不成功时得能对着两版改——只有提交版的话，看不出是"写歪了"还是"优化歪了"。
    orig = str(body.get("prompt_before") or "").strip()
    payload = {
        "sid": sid,
        "shot_id": shot_id,
        # 自定义任务（GX01…）不绑段：seg_index 记 -1，导出/应用都走 custom_ai 那一摊
        "custom": bool(shot.get("custom")),
        "seg_index": int(shot.get("seg_index") or 0),
        # 段 uid：拆段、并段之后靠它把老任务认回正确的那一段
        "seg_uid": shot.get("uid") or "",
        "workflow_id": wid,
        "workflow_title": wf["title"],
        "revision_id": wf["revision_id"],
        "inputs": inputs,
        "uploads": uploads,
        "accept_external_cost_risk": wf["may_cost"],
        "shot_duration": float(shot.get("duration") or 0),
        "prompt_orig": orig,
        "prompt_used": str(inputs.get(pname) or "") if pname else "",
        # 原稿和提交版一字不差 = 这次没走 AI 优化，界面上就别摆个空的"原稿"
        "prompt_opt": bool(orig),
    }
    label = (f"{sb.get('title') or sid} · {shot_id} "
             f"{'自定义 AI' if shot.get('custom') else 'AI 生成'}")
    tid = store.create_task("shot_ai", label=label, payload=payload,
                            storyboard_id=sid, segment_index=int(shot.get("seg_index") or 0))
    log_event("ai-run", f"{sid}/{shot_id} 建任务 {tid} wf={wf['title']} "
                        f"uploads={list(uploads)} 提示词={len(str(inputs.get(pname) or ''))}字")
    return {"task_id": tid, "inputs": inputs, "uploads": list(uploads)}


@app.post("/api/storyboards/{sid}/segments/{idx}/ai-apply")
def apply_seg_ai(sid: str, idx: int, body: dict = Body(...)):
    """把某次生成的片子应用到这个段上。

    AI 出片是抽卡：一段可能跑好几条、有的不能用，所以生成完不自动进工程，
    人看过再点「应用」。可以应用多条，导出 AI 视频时全都带走。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = sb["doc"]
    segs = (doc.get("audio") or {}).get("segments") or []
    if not (0 <= idx < len(segs)):
        raise HTTPException(404, "没有这一段")
    seg = segs[idx]

    task_id = str(body.get("task_id") or "").strip()
    clip_id = str(body.get("clip_id") or "").strip()
    name, dur = "", 0.0
    if task_id:
        t = store.get_task(task_id)
        if not t or t.get("storyboard_id") != sid:
            raise HTTPException(404, "任务不在这个工程里")
        r = t.get("result") or {}
        if t.get("status") != "succeeded" or not r.get("clip_id"):
            raise HTTPException(409, "这次生成还没成功出片，不能应用")
        clip_id = clip_id or str(r.get("clip_id") or "")
        name = str(r.get("name") or "")
        dur = float(r.get("duration") or 0)
    if not clip_id or not store.get_clip(clip_id):
        raise HTTPException(400, "找不到这条片子的素材记录（可能已经在素材库里删掉了）")

    lst = seg.setdefault("ai_videos", [])
    if any(v.get("clip_id") == clip_id for v in lst):
        return {"ok": True, "already": True, "count": len(lst)}
    item = _ai_video_item(clip_id, task_id, name, dur)
    lst.append(item)
    # 段上的 asset 给缩略图和「这段有画面」用，取第一条应用的
    if not (seg.get("asset") or {}).get("ref"):
        seg["asset"] = {"status": "matched", "source": "ai", "ref": clip_id,
                        "in": 0.0, "out": float(item["duration"] or 0), "ai": True,
                        "task_id": task_id, "name": item["name"]}
    store.save_storyboard(doc)
    # 应用 = 人认可这条片子，草稿转正：素材库从此能看见它（也才能被别的工程复用）
    store.update_clip(clip_id, origin="")
    log_event("ai-apply", f"{sid} SG{idx + 1:02d} 应用 {clip_id}（共 {len(lst)} 条）")
    return {"ok": True, "count": len(lst), "item": item}


@app.delete("/api/storyboards/{sid}/segments/{idx}/ai-apply")
def unapply_seg_ai(sid: str, idx: int, clip_id: str = ""):
    """取消应用某一条（片子还在素材库里，只是不跟这个工程走了）。"""
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = sb["doc"]
    segs = (doc.get("audio") or {}).get("segments") or []
    if not (0 <= idx < len(segs)):
        raise HTTPException(404, "没有这一段")
    seg = segs[idx]
    lst = seg.get("ai_videos") or []
    left = [v for v in lst if v.get("clip_id") != clip_id]
    if len(left) == len(lst):
        raise HTTPException(404, "这一段没应用过这条片子")
    seg["ai_videos"] = left
    if (seg.get("asset") or {}).get("ref") == clip_id:
        if left:
            v = left[0]
            seg["asset"] = {"status": "matched", "source": "ai", "ref": v["clip_id"],
                            "in": 0.0, "out": float(v.get("duration") or 0), "ai": True,
                            "task_id": v.get("task_id") or "", "name": v.get("name") or ""}
        else:
            seg.pop("asset", None)
    store.save_storyboard(doc)
    return {"ok": True, "count": len(left)}


# ---------------------------------------------------------------- 自定义 AI 视频
# 不绑口播段的那一类：工程级「空槽」GX01、GX02…，生成完点应用收进 custom_ai.videos，
# 导出 AI 视频时跟各段的片子一起打包。
def _custom_ai_list(doc: dict) -> list[dict]:
    return doc.setdefault("custom_ai", {}).setdefault("videos", [])


@app.post("/api/storyboards/{sid}/custom-ai/apply")
def apply_custom_ai(sid: str, body: dict = Body(...)):
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = sb["doc"]
    task_id = str(body.get("task_id") or "").strip()
    if not task_id:
        raise HTTPException(400, "没给任务号")
    t = store.get_task(task_id)
    if not t or t.get("storyboard_id") != sid:
        raise HTTPException(404, "任务不在这个工程里")
    p = t.get("payload") or {}
    gx = str(p.get("shot_id") or "")
    if not re.fullmatch(r"GX\d+", gx):
        raise HTTPException(400, "这不是自定义任务，应用请走口播段下面那个按钮")
    r = t.get("result") or {}
    if t.get("status") != "succeeded" or not r.get("clip_id"):
        raise HTTPException(409, "这次生成还没成功出片，不能应用")
    clip_id = str(r.get("clip_id") or "")
    if not store.get_clip(clip_id):
        raise HTTPException(400, "找不到这条片子的素材记录（可能已经在素材库里删掉了）")

    lst = _custom_ai_list(doc)
    if any(v.get("clip_id") == clip_id for v in lst):
        return {"ok": True, "already": True, "count": len(lst)}
    item = _ai_video_item(clip_id, task_id, str(r.get("name") or ""),
                          float(r.get("duration") or 0))
    item["gx"] = gx
    lst.append(item)
    store.save_storyboard(doc)
    store.update_clip(clip_id, origin="")
    log_event("ai-apply", f"{sid} {gx} 应用自定义视频 {clip_id}（共 {len(lst)} 条）")
    return {"ok": True, "count": len(lst), "item": item}


@app.delete("/api/storyboards/{sid}/custom-ai/apply")
def unapply_custom_ai(sid: str, clip_id: str = ""):
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = sb["doc"]
    lst = _custom_ai_list(doc)
    left = [v for v in lst if v.get("clip_id") != clip_id]
    if len(left) == len(lst):
        raise HTTPException(404, "这个工程没应用过这条片子")
    doc["custom_ai"]["videos"] = left
    store.save_storyboard(doc)
    return {"ok": True, "count": len(left)}


# ================================================================ 素材库
_BAD_CHARS = '\\/:*?"<>|\r\n\t'


def _safe_name(s: str, fallback: str = "素材") -> str:
    out = "".join(("_" if ch in _BAD_CHARS else ch) for ch in (s or "")).strip().strip(".")
    return out[:60] or fallback


def _cat_folder(category_id: str) -> str:
    names = {c["id"]: c["name"] for c in store.list_categories()}
    return _safe_name(names.get(category_id or "", ""), "未分类")


def _rewrite_ai_urls(text: str) -> tuple[str, bool]:
    """把 JSON 里指着 素材库/<品类>/AI生成/… 的地址换成 ai库 的地址。

    文件已经搬到新位置，老地址点开就是 404（任务页「看片子」、工程里已应用的
    AI 片子缩略图都会中招）。只在目标文件确实存在时才改，否则保持原样。
    """
    try:
        d = json.loads(text or "{}")
    except ValueError:
        return text, False
    hit: list[str] = []

    def fix_one(u: str) -> str:
        if not u.startswith("/library-files/") or f"/{store.LEGACY_AI_FOLDER}/" not in u:
            return u
        rel = u[len("/library-files/"):]
        parts = Path(rel).parts
        if len(parts) < 3:
            return u
        sub = store.ai_sub_of(parts[-1])
        new_rel = Path(parts[0]) / store.AI_SUBS[sub] / parts[-1]
        if not (store.ai_library_dir() / new_rel).is_file():
            return u
        hit.append(new_rel.as_posix())
        return "/ai-files/" + new_rel.as_posix()

    def walk(node) -> None:
        if isinstance(node, dict):
            for k, v in list(node.items()):
                if isinstance(v, str):
                    node[k] = fix_one(v)
                else:
                    walk(v)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                if isinstance(v, str):
                    node[i] = fix_one(v)
                else:
                    walk(v)

    walk(d)
    if not hit:
        return text, False
    return json.dumps(d, ensure_ascii=False), True


def _fix_ai_stored_urls() -> dict:
    """启动时把任务记录、工程文档里的旧预览地址改到 ai库。

    一次事务改完：几百条各开一个连接地写，跑在启动阶段容易撞上别的写入方
    （sqlite 会直接甩 "attempt to write a readonly database"）。
    """
    n_task = n_sb = 0
    with store._conn() as c:
        for tid, res in c.execute(
                "SELECT id, result FROM tasks WHERE result LIKE '%/library-files/%'"):
            new, changed = _rewrite_ai_urls(res or "")
            if changed:
                c.execute("UPDATE tasks SET result=? WHERE id=?", (new, tid))
                n_task += 1
        for sid, doc in c.execute(
                "SELECT id, doc FROM storyboards WHERE doc LIKE '%/library-files/%'"):
            new, changed = _rewrite_ai_urls(doc or "")
            if changed:
                c.execute("UPDATE storyboards SET doc=? WHERE id=?", (new, sid))
                n_sb += 1
    return {"tasks": n_task, "storyboards": n_sb}


def _migrate_ai_library() -> dict:
    """把 素材库/<品类>/AI生成/* 搬进 ai库/<品类>/<小类>/，并改库里的路径。

    AI 出片和实拍素材混在一个库里，找素材时一眼分不出来，所以单独一个 ai库。
    小类按镜号认：GX01… 是自定义任务，其余（SG01…）是口播段出的片子。

    幂等：文件已经在新位置就只改记录；老文件不在（手工搬过/删过）也不报错，
    记一笔下次启动再试。搬完顺手收掉空的 AI生成 目录。
    """
    out = {"moved": 0, "bad": []}
    rows = store.legacy_ai_sources()
    touched: set[Path] = set()
    for r in rows:
        rel = (r.get("rel_path") or "").replace("\\", "/")
        parts = Path(rel).parts
        if len(parts) < 3:                        # <品类>/AI生成/<文件>
            continue
        folder, name = parts[0], parts[-1]
        sub = store.ai_sub_of(name)
        old_abs = store.library_dir() / rel
        dest = store.ai_library_dir() / folder / store.AI_SUBS[sub] / name
        new_rel = dest.relative_to(store.ai_library_dir()).as_posix()
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                if old_abs.is_file():
                    shutil.move(str(old_abs), str(dest))
            elif old_abs.is_file() and old_abs.stat().st_size != dest.stat().st_size:
                # 目标已有同名但内容不同：另存一个，别覆盖
                n = 2
                alt = dest
                while alt.exists():
                    alt = dest.with_name(f"{dest.stem}_{n}{dest.suffix}")
                    n += 1
                shutil.move(str(old_abs), str(alt))
                dest, new_rel = alt, alt.relative_to(store.ai_library_dir()).as_posix()
        except OSError as e:                      # 被占用/权限：这次跳过，下次再试
            out["bad"].append(f"{rel}: {e}")
            continue
        store.set_source_lib(r["id"], lib="ai", sub=sub, rel_path=new_rel)
        store.remap_clip_files(r["id"], rel, new_rel)
        touched.add(old_abs.parent)
        out["moved"] += 1

    # 空的 AI生成 目录一并收掉（有残留文件就留着，别硬删）
    for d in touched:
        try:
            d.rmdir()
        except OSError:
            pass

    # 每个品类先立好两个小类目录：资源管理器里一眼就能看到分类结构，
    # 不用等第一条片子生成才出现
    for c in store.list_categories():
        base = store.ai_library_dir() / _cat_folder(c["id"])
        for name in store.AI_SUBS.values():
            try:
                (base / name).mkdir(parents=True, exist_ok=True)
            except OSError as e:
                out["bad"].append(f"{base / name}: {e}")
    # 小类型从侧栏小分类升级成了标签：给老片子补上这一组标签，页面才能按标签筛
    try:
        out["tagged"] = store.tag_ai_clips()
    except Exception as e:                        # noqa: BLE001
        out["bad"].append(f"小类型标签补齐失败: {e}")
    # 老任务的预览地址指向搬走前的路径，顺手改过来
    try:
        out["urls"] = _fix_ai_stored_urls()
    except Exception as e:                        # noqa: BLE001
        out["bad"].append(f"旧地址改写失败: {e}")
    return out


def _cat_roots(cid: str) -> list[Path]:
    """这个品类的素材在磁盘上的根目录（素材库/<品类名> 和 ai库/<品类名>）。

    优先用库里记录反推（品类改过名，目录还是老名字也能找出来）；
    再补一个按当前名字拼的目录，兜住「素材记录都删了、目录还在」的情况。
    只认各自库下的一级目录，绝不会把库根或 _审阅 带进去。
    """
    roots: dict[str, Path] = {}
    for lib, rel in store.category_files(cid):
        root = store.lib_root(lib)
        try:
            parts = (root / rel).resolve().relative_to(root.resolve()).parts
        except (OSError, ValueError):
            continue
        if len(parts) >= 2:                 # <品类>/<子目录>/<文件>
            roots[str(root / parts[0])] = root / parts[0]

    name = _cat_folder(cid)
    cats = store.list_categories()
    same = [c for c in cats if _safe_name(c["name"], "未分类") == name]
    if len(same) <= 1:                      # 重名品类共用目录，别替别人删
        for root in (MATERIAL_DIR, AI_LIB_DIR):
            d = root / name
            if d.is_dir():
                roots[str(d)] = d
    return list(roots.values())


def _walk_files(root: Path) -> list[str]:
    """递归列出文件路径。

    用 os.scandir 而不是 Path.rglob：这台机器上 rglob 每个文件都要走一次
    慢系统调用，8000 个文件要几分钟；scandir 是 0.1 秒。
    """
    out: list[str] = []
    stack = [str(root)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            out.append(e.path)
                    except OSError:
                        continue
        except OSError:
            continue
    return out


def _dir_stats(d: Path) -> tuple[int, int]:
    """(文件数, 字节数)。算不清就当 0，不影响删除。"""
    n = size = 0
    if not d.is_dir():
        return n, size
    for p in _walk_files(d):
        try:
            n += 1
            size += os.path.getsize(p)
        except OSError:
            continue
    return n, size


def _purge_tree(root: Path, progress=None) -> dict:
    """删掉一个品类目录：逐文件删，最后自底向上收空目录。

    不用 shutil.rmtree —— 一是要统计删了多少/失败多少，二是这里 unlink
    本身很慢（上千个文件要几分钟），得能报进度。
    """
    stat = {"files": 0, "bytes": 0, "failed": 0}
    if not root.is_dir():
        return stat
    files = _walk_files(root)
    total = len(files)
    for p in files:
        try:
            sz = os.path.getsize(p)
            os.remove(p)
            stat["files"] += 1
            stat["bytes"] += sz
        except (OSError, SystemExit):
            # SystemExit：沙箱的 safe-delete 钩子在「一回合删太多」时会这样拒绝，
            # 当失败记账就行，别让它把整个后台线程带走
            stat["failed"] += 1
        if progress and (stat["files"] + stat["failed"]) % 20 == 0:
            progress(stat["files"] + stat["failed"], total)
    for cur, _dirs, _names in os.walk(root, topdown=False):
        try:
            os.rmdir(cur)
        except (OSError, SystemExit):
            stat["failed"] += 1
    if progress:
        progress(total, total)
    return stat


def _lib_url(rel: str, lib: str = "") -> str:
    """相对路径 → 浏览器地址。ai库 挂的是另一个根，URL 前缀不一样。"""
    rel = (rel or "").replace("\\", "/")
    if not rel:
        return ""
    base = "/ai-files/" if (lib or "").strip() == "ai" else "/library-files/"
    return base + quote(rel)


def _clip_json(c: dict) -> dict:
    d = dict(c)
    lib = (c.get("source_lib") or c.get("lib") or "mat")
    d["src_url"] = _lib_url(c.get("source_path") or "", lib)
    d["cover_url"] = _lib_url(c.get("cover") or "")
    d["strip_url"] = _lib_url(c.get("strip") or "")
    d["frame_urls"] = [_lib_url(p) for p in (c.get("frames") or [])]
    d["frame_names"] = [Path(p).stem for p in (c.get("frames") or [])]
    # 实体文件：面板/剪映要拖的就是这一条。<品类>/片段/xxx.mp4，或整片入库时的原片。
    # AI 成片的 file 指的是 ai库 下的路径，所以按这条片段所属的库拼 URL 和存在性。
    f = (c.get("file") or "").strip()
    d["file"] = f
    d["cut_url"] = _lib_url(f, lib) if f else ""
    p = store.media_abs(f, lib)
    d["cut_ready"] = bool(p and p.exists())
    d["lib"] = lib
    return d


def _extract_clip(cid: str) -> None:
    try:
        clip = store.get_clip(cid)
        if not clip:
            return
        src = store.get_source(clip["source_id"])
        if not src:
            raise RuntimeError("原片记录丢失")
        src_file = store.source_abs(src)
        if not src_file:
            raise RuntimeError("原片路径为空")
        cat = _cat_folder(clip.get("category_id") or "")
        out_dir = MATERIAL_DIR / cat / "帧图" / cid
        # 不删旧图：文件名固定（封面/帧NN/尾帧/胶片条），重抽会直接覆盖；
        # 改短后多出来的高序号帧只是留在磁盘上，不会被引用（删文件在这个环境里会触发安全拦截）
        r = None
        last_err: Exception | None = None
        for attempt in range(2):
            try:
                r = media.clip_frames(src_file,
                                      clip["t_in"], clip["t_out"], out_dir)
                break
            except Exception as e:   # 多个 ffmpeg 抢资源时偶发失败，退一下再试一次
                last_err = e
                if attempt == 0:
                    time.sleep(0.8)
        if r is None:
            raise last_err or RuntimeError("抽帧失败")
        base = f"{cat}/帧图/{cid}"
        store.update_clip(
            cid,
            cover=f"{base}/{r['cover']}" if r["cover"] else "",
            frames=[f"{base}/{f}" for f in r["frames"]],
            strip=f"{base}/{r['strip']}" if r["strip"] else "",
            status="ready", err="")
    except Exception as e:  # 抽帧失败不能卡住整批
        store.update_clip(cid, status="failed", err=str(e)[:300])


_FRAME_LOCK = threading.Lock()          # 同一时间只让一批在抽，别几个 ffmpeg 抢资源
_FRAME_ACTIVE: set[str] = set()         # 已经排上队的 id，重复点「补封面」时跳过
_FRAME_ACTIVE_LOCK = threading.Lock()


def _extract_many(ids: list[str]) -> None:
    ids = [i for i in ids if i]
    with _FRAME_ACTIVE_LOCK:
        _FRAME_ACTIVE.update(ids)
    try:
        with _FRAME_LOCK:
            for cid in ids:
                if store.get_clip(cid):      # 排队期间被删了就别抽了
                    _extract_clip(cid)
    finally:
        with _FRAME_ACTIVE_LOCK:
            _FRAME_ACTIVE.difference_update(ids)


@app.get("/api/library/covers")
def library_covers(lib: str = "mat", category: str = ""):
    """还缺多少条帧图、有没有批次在跑——页面「补封面」按钮上的数字。"""
    ids = store.clips_missing_cover(lib=lib, category_id=category)
    return {"missing": len(ids), "running": len(_FRAME_ACTIVE)}


@app.post("/api/library/covers")
def library_covers_rebuild(body: dict = Body(default={}) or {}):
    """手动补封面：把当前库里缺图的都排上队。

    导入时会自动跑一遍；如果中途关了程序、或者某几条抽图失败，
    点这里接着补，不用一条条进详情点「按数字重抽」。
    """
    lib = "ai" if str(body.get("lib") or "") == "ai" else "mat"
    cat = str(body.get("category") or "")
    missing = store.clips_missing_cover(lib=lib, category_id=cat)
    with _FRAME_ACTIVE_LOCK:
        ids = [i for i in missing if i not in _FRAME_ACTIVE]
        busy = len(_FRAME_ACTIVE)
    if ids:
        threading.Thread(target=_extract_many, args=(ids,), daemon=True,
                         name="rebuild-frames").start()
    log_event("补帧图", f"{'ai库' if lib == 'ai' else '素材库'}排队 {len(ids)} 条"
                        f"（缺图 {len(missing)}，在跑 {busy}）")
    return {"queued": len(ids), "missing": len(missing), "running": busy}


@app.get("/api/library/tags")
def library_tags(lib: str = "mat"):
    """标签 + 维度。lib 必须分：素材库和 ai库 各一套，同名标签互不相干。

    不传就是素材库（老页面/老脚本都按素材库用，保持兼容）。
    """
    lb = "ai" if lib == "ai" else "mat"
    return {"axes": store.list_axes(lb), "tags": store.list_tags(lib=lb)}


@app.get("/api/library/subjects")
def library_subjects():
    """主体分类档案：每个类怎么从文案认出来 + 体检。

    分类是用户在库里随时增删改的，这份档案跟着 tag_id 走：
    改名不影响词表，新建的分类自动有一条空档案（靠类名本身命中）。
    """
    import subjectlib
    return {"profiles": subjectlib.load(), "diag": subjectlib.diagnosis()}


@app.patch("/api/library/subjects/{tid}")
def update_library_subject(tid: str, body: dict = Body(...)):
    """改某个分类的触发词或权重。不动标签本身，也不动素材。"""
    import subjectlib
    row = next((t for t in store.list_tags("subject") if t["id"] == tid), None)
    if not row:
        raise HTTPException(404, "这个分类不存在")
    cues = body.get("cues")
    if cues is not None:
        if not isinstance(cues, list):
            raise HTTPException(400, "cues 要是字符串数组")
        cues = [str(x).strip() for x in cues if str(x).strip()]
    weight = body.get("weight")
    if weight is not None:
        weight = float(weight)
        if not 0.1 <= weight <= 3.0:
            raise HTTPException(400, "权重范围 0.1 ~ 3.0")
    subjectlib.save(tid, cues=cues, weight=weight)
    return {"ok": True, "profile": next((p for p in subjectlib.load() if p["id"] == tid), None)}


@app.get("/api/library/axes")
def library_axes(lib: str = "mat"):
    return {"axes": store.list_axes("ai" if lib == "ai" else "mat")}


@app.post("/api/library/axes")
def create_library_axis(body: dict = Body(...)):
    lb = "ai" if (body.get("lib") or "") == "ai" else "mat"
    try:
        ax = store.add_axis(body.get("name") or "", lib=lb)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "axis": ax, "axes": store.list_axes(lb)}


@app.patch("/api/library/axes/order")
def reorder_library_axes(body: dict = Body(...)):
    keys = [str(x) for x in (body.get("keys") or []) if str(x).strip()]
    if not keys:
        raise HTTPException(400, "缺少维度顺序")
    store.reorder_axes(keys)
    return {"ok": True, "axes": store.list_axes()}


@app.patch("/api/library/axes/{key}")
def rename_library_axis(key: str, body: dict = Body(...)):
    try:
        store.rename_axis(key, body.get("name") or "")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "axes": store.list_axes()}


@app.delete("/api/library/axes/{key}")
def delete_library_axis(key: str, confirm: int = 0):
    """删维度会连它下面的分类一起删，必须 confirm=1。"""
    if key == store.AI_KIND_AXIS:
        raise HTTPException(409, "「小类型」对应 ai库 的目录，不能删；分类名可以改")
    if not confirm:
        raise HTTPException(409, "删除维度会连带删掉该维度下所有分类，先确认")
    try:
        res = store.delete_axis(key)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"ok": True, "removed": res, "axes": store.list_axes(),
            "tags": store.list_tags()}


@app.post("/api/library/tags")
def create_library_tag(body: dict = Body(...)):
    lb = "ai" if (body.get("lib") or "") == "ai" else "mat"
    try:
        return store.add_tag(body.get("axis") or "", body.get("name") or "", lib=lb)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.patch("/api/library/tags/order")
def reorder_library_tags(body: dict = Body(...)):
    """拖完排序一次提交：{axis, ids:[...]}。"""
    axis = (body.get("axis") or "").strip()
    ids = [str(x) for x in (body.get("ids") or []) if str(x).strip()]
    if not axis or not ids:
        raise HTTPException(400, "缺少维度或顺序")
    store.reorder_tags(axis, ids)
    return {"ok": True, "tags": store.list_tags()}


@app.patch("/api/library/tags/{tid}")
def rename_library_tag(tid: str, body: dict = Body(...)):
    try:
        store.rename_tag(tid, body.get("name") or "")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.delete("/api/library/tags/{tid}")
def delete_library_tag(tid: str):
    t = store.get_tag(tid)
    if t and t.get("axis") == store.AI_KIND_AXIS:
        raise HTTPException(409, "「小类型」是 ai库 的分类锚点，不能删；要换名字可以改名")
    return {"ok": True, "unlinked": store.delete_tag(tid)}


@app.get("/api/library/stats")
def library_stats():
    st = store.clip_stats()
    cats = store.list_categories()
    for c in cats:
        c["clips"] = st["by_category"].get(c["id"], 0)
    return {"stats": st, "categories": cats,
            "sources": [dict(s) for s in store.list_sources()]}


# ---------------------------------------------------------------- ai库
def _lib_cat_folder(lib: str, cid: str, must_exist: bool = True) -> Path:
    """品类在某个库里的目录。品类改过名的话，库里记录指向的老目录优先。"""
    root = store.lib_root(lib)
    root.mkdir(parents=True, exist_ok=True)
    if cid:
        for lb, rel in store.category_files(cid):
            if lb != lib or not rel:
                continue
            parts = Path(rel).parts
            if parts:
                d = root / parts[0]
                if d.is_dir():
                    return d
        d = root / _cat_folder(cid)
        if d.is_dir() or not must_exist:
            return d
        return d
    return root


@app.post("/api/library/open")
def open_library_folder(category: str = ""):
    """在资源管理器里打开素材库（或选中的品类目录）。"""
    d = _lib_cat_folder("mat", category)
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.startfile(str(d))          # noqa: S606  —— 本机工具，弹资源管理器
    except OSError as e:
        raise HTTPException(500, f"打不开文件夹：{e}")
    return {"ok": True, "path": str(d),
            "label": d.relative_to(store.library_dir()).as_posix()
                     if d != store.library_dir() else "素材库"}


@app.get("/api/ai-library/stats")
def ai_library_stats():
    st = store.ai_stats()
    cats = store.list_categories()
    for c in cats:
        c["clips"] = st["by_category"].get(c["id"], 0)
        per = st["per_category"].get(c["id"]) or {}
        c["seg"] = per.get("seg", 0)
        c["custom"] = per.get("custom", 0)
    # 小类型从「侧栏小分类」变成了标签组：名字、数量、顺序全按标签表来，
    # 人改名/加标签这边立刻跟着变；key 只是物理目录的别名（seg/custom），
    # 认不出来的新标签 key 为空，只用来决定 chip 配色
    cnt = st.get("by_kind") or {}
    ids = store.ai_kind_tag_ids()
    key_of = {v: k for k, v in ids.items()}
    kinds = [{"key": key_of.get(t["id"], ""), "name": t["name"],
              "tag_id": t["id"], "count": cnt.get(t["id"], 0)}
             for t in store.list_tags(store.AI_KIND_AXIS, lib="ai")]
    return {"stats": st, "categories": cats, "kinds": kinds}


@app.get("/api/ai-library/tags")
def ai_library_tags():
    """ai库 自己的标签表（lib='ai'），和素材库那套完全隔开。

    同名标签各建各的：素材库的「特写」和 ai库 的「特写」是两条记录，
    这边改名/删除都不会影响素材库。小类型（aikind）只长在 ai 这一侧。
    """
    used = store.tag_counts_ai()
    tags = store.list_tags(lib="ai")
    for t in tags:
        t["n"] = used.get(t["id"], 0)
    return {"tags": tags, "axes": store.list_axes("ai")}


@app.get("/api/ai-library/clips")
def ai_library_clips(category: str = "", sub: str = "", q: str = "", tags: str = "",
                     limit: int = 200, offset: int = 0):
    tag_ids = [t for t in (tags or "").split(",") if t.strip()]
    res = store.list_ai_clips(category_id=category, sub=sub, q=q, tag_ids=tag_ids,
                              limit=min(int(limit), 500), offset=offset)
    return {"clips": [_clip_json(c) for c in res["clips"]], "total": res["total"],
            "offset": offset}


@app.post("/api/ai-library/batch-delete")
def ai_library_batch_delete(body: dict = Body(...)):
    """删 ai库 的片子：记录、标签、工程引用、磁盘上的 mp4 一起清。

    和素材库那边不一样——素材库删的是「切片」，原片永远留着；ai库 一条片子
    就是一个 mp4，没人引用之后再留着就是垃圾，所以这里文件是真删。
    也正因为不可恢复，必须先 confirm。
    """
    ids = [str(x) for x in (body.get("ids") or []) if str(x).strip()]
    if not ids:
        raise HTTPException(400, "没有选中片子")
    if not body.get("confirm"):
        raise HTTPException(409, "删除 ai库 的片子会连 mp4 一起删，先确认影响面")
    rows = [c for c in (store.get_clip(i) for i in ids) if c]
    sids = [r.get("source_id") or "" for r in rows]
    res = store.delete_clips(ids)                # 能复用就复用：标签和工程引用都清
    freed = store.purge_ai_sources(sids)         # 源记录 + 磁盘 mp4
    if rows:
        threading.Thread(target=_drop_clip_files, args=(rows,), daemon=True).start()
    log_event("ai库删除", f"{res.get('deleted', 0)} 条，{freed.get('files', 0)} 个文件")
    return {"ok": True, **res, "freed": freed}


@app.post("/api/ai-library/fill-notes")
def ai_library_fill_notes(body: dict = Body(default={})):
    """把 ai库 片子的口播原文补进备注。

    只补「备注空着 / 还是工作流名」的；用户在备注里自己写过字的不动。
    force=true 才全部覆盖（页面上要二次确认）。
    """
    res = store.backfill_ai_notes(force=bool((body or {}).get("force")))
    log_event("ai库备注", f"补了口播原文 {res['filled']} 条，保留人写的 {res['kept']} 条")
    return {"ok": True, **res}


@app.post("/api/ai-library/upload")
async def ai_library_upload(category_id: str = Form(""), sub: str = Form("seg"),
                            files: list[UploadFile] = File(...)):
    """往 ai库 传片子：进去就是一条能用的整片，不切、不标时间码。

    和素材库上传不同——那边传的是「原片」，还要切片、打标签；这里可以是别处
    生成好的成片、外部买的素材，传完在 ai库 能看到，工程里也能直接挑。
    """
    if sub not in store.AI_SUBS:
        sub = "seg"
    cats = {c["id"]: c for c in store.list_categories()}
    cid = category_id if category_id in cats else next(iter(cats), "")
    dest_dir = _lib_cat_folder("ai", cid, must_exist=False) / store.AI_SUBS[sub]
    dest_dir.mkdir(parents=True, exist_ok=True)
    kind = store.ai_kind_tag_ids().get(sub) or ""
    out: list[dict] = []
    bad: list[dict] = []
    for f in files:
        raw = Path(f.filename or "上传")
        stem = _safe_name(raw.stem, "AI片")
        suffix = (raw.suffix or ".mp4").lower()
        if suffix not in (".mp4", ".mov", ".m4v", ".webm", ".mkv"):
            bad.append({"name": raw.name, "why": "只收视频文件（mp4/mov/m4v/webm/mkv）"})
            continue
        # 复用切片那把命名锁：并发上传同名文件时别互相覆盖
        with _CUT_NAME_LOCK:
            dest = dest_dir / f"{stem}{suffix}"
            n = 2
            while dest.exists():
                dest = dest_dir / f"{stem} ({n}){suffix}"
                n += 1
            try:
                with dest.open("wb") as fh:
                    shutil.copyfileobj(f.file, fh, 1024 * 1024)
            except OSError as e:
                bad.append({"name": raw.name, "why": f"写文件失败：{e}"})
                continue
        info = media.probe_video(dest)
        dur = float(info.get("duration") or 0)
        if dur <= 0:
            try:
                dest.unlink()
            except OSError:
                pass
            bad.append({"name": raw.name, "why": "读不出时长，可能不是视频"})
            continue
        rel = dest.relative_to(store.ai_library_dir()).as_posix()
        src = store.add_source(category_id=cid, name=dest.stem, rel_path=rel,
                               duration=dur, width=info.get("width") or 0,
                               height=info.get("height") or 0, fps=info.get("fps") or 0,
                               vcodec=info.get("vcodec") or "", acodec=info.get("acodec") or "",
                               size=info.get("size") or 0, lib="ai", sub=sub)
        # 人主动传的，不是抽卡草稿：origin 留空，工程素材面板也能挑到
        clip_id = store.add_clip(source_id=src["id"], category_id=cid, name=dest.stem,
                                 t_in=0.0, t_out=round(dur, 3), summary="上传",
                                 status="extracting", origin="")
        if kind:
            store.set_clip_tags(clip_id, [kind])
        try:
            _extract_clip(clip_id)
            _enqueue_cut(clip_id)
        except Exception:                       # noqa: BLE001  —— 抽帧失败不影响入库
            pass
        out.append({"clip_id": clip_id, "name": dest.stem,
                    "duration": round(dur, 2), "url": "/ai-files/" + rel})
    log_event("ai库上传", f"{len(out)} 条，失败 {len(bad)}")
    return {"ok": True, "items": out, "bad": bad}


@app.post("/api/ai-library/open")
def open_ai_library_folder(category: str = "", sub: str = ""):
    """打开 ai库 根目录 / 品类目录 / 品类下的小分类目录。"""
    if sub and sub not in store.AI_SUBS:
        raise HTTPException(400, "小分类不认识")
    d = _lib_cat_folder("ai", category)
    if category and sub:
        d = d / store.AI_SUBS[sub]
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.startfile(str(d))          # noqa: S606  —— 本机工具，弹资源管理器
    except OSError as e:
        raise HTTPException(500, f"打不开文件夹：{e}")
    rel = d.relative_to(store.ai_library_dir()).as_posix()
    return {"ok": True, "path": str(d), "label": "ai库" if rel == "." else "ai库/" + rel}


@app.post("/api/sources")
async def upload_source(category_id: str = "", file: UploadFile = File(...)):
    """上传原片。原片不动，只是登记 + 读元信息。"""
    cats = {c["id"]: c for c in store.list_categories()}
    cid = category_id if category_id in cats else next(iter(cats), "")
    name = Path(file.filename or "原片").stem or "原片"
    suffix = (Path(file.filename or "").suffix or ".mp4").lower()
    dest_dir = MATERIAL_DIR / _cat_folder(cid) / "原片"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{_safe_name(name, '原片')}{suffix}"
    n = 2
    while dest.exists():
        dest = dest_dir / f"{_safe_name(name, '原片')}_{n}{suffix}"
        n += 1
    with dest.open("wb") as fh:
        shutil.copyfileobj(file.file, fh, 1024 * 1024)
    info = media.probe_video(dest)
    src = store.add_source(category_id=cid, name=name,
                           rel_path=dest.relative_to(MATERIAL_DIR).as_posix(),
                           duration=info["duration"], width=info["width"],
                           height=info["height"], fps=info["fps"],
                           vcodec=info["vcodec"], acodec=info["acodec"],
                           size=info["size"])
    return {"source": {**src, "url": _lib_url(src["rel_path"])}, "probe": info}


@app.get("/api/sources")
def get_sources(category: str = ""):
    out = []
    for s in store.list_sources(category):
        out.append({**s, "url": _lib_url(s["rel_path"])})
    return {"sources": out}


@app.get("/api/sources/{sid}/tiles")
def source_tiles(sid: str, start: float = 0.0, end: float = 0.0,
                 n: int = 24, cell: int = 96):
    """时间轴放大条用：把 [start,end] 压成一行 n 格缩略图，一格一帧。

    一次 ffmpeg 调用拼完，比前端逐帧 seek 快一个量级（40 格也只要 0.3 秒左右）。
    结果按参数名缓存到 素材库/<品类>/预览/，重复拖动不会反复解码。
    """
    src = store.get_source(sid)
    if not src:
        raise HTTPException(404, "原片不存在")
    dur = float(src.get("duration") or 0)
    start = max(0.0, min(float(start), max(0.0, dur - 0.05)))
    end = max(start + 0.05, min(float(end), dur or (start + 1)))
    span = max(0.05, end - start)
    n = max(2, min(int(n), 40))
    cell = max(48, min(int(cell), 160))

    cat = _cat_folder(src.get("category_id") or "")
    src_fps = float(src.get("fps") or 30)
    # 按帧号取样：一格 = step 帧。span 正好等于 n 帧时 step=1，得到连续帧，
    # 不会像 fps=n/span 那样因取整而重复或跳帧
    step = max(1, int(round(span * src_fps / n)))
    key = f"{sid}_{start:.3f}_{end:.3f}_{n}_{cell}_s{step}"
    cache = MATERIAL_DIR / cat / "预览" / f"{key}.jpg"
    if cache.exists() and cache.stat().st_size > 0:
        return FileResponse(cache, media_type="image/jpeg",
                            headers={"Cache-Control": "max-age=86400"})

    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_name(cache.stem + ".tmp.jpg")
    vf = (f"select='not(mod(n\\,{step}))',setpts=N/FRAME_RATE/TB,"
          f"scale={cell}:{cell}:force_original_aspect_ratio=increase,"
          f"crop={cell}:{cell},"
          f"tile={n}x1:padding=2:margin=2:color=0x1b1b19")
    r = media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                   "-ss", f"{start:.3f}", "-t", f"{span + step / src_fps:.3f}",
                   "-i", str(MATERIAL_DIR / src["rel_path"]),
                   "-vsync", "0", "-vf", vf, "-frames:v", "1", "-q:v", "4", str(tmp)],
                  timeout=180)
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        raise HTTPException(500, "生成放大条失败：" + (r.stderr or "")[-200:])
    tmp.replace(cache)
    return FileResponse(cache, media_type="image/jpeg",
                        headers={"Cache-Control": "max-age=86400"})


@app.delete("/api/sources/{sid}")
def remove_source(sid: str):
    """只删记录，原片文件留着——素材引用没了等于原片白传，不动它更安全。"""
    store.delete_source(sid)
    return {"ok": True}


@app.post("/api/sources/{sid}/autocut")
def autocut_source(sid: str, body: dict = Body(...)):
    """按镜头切换点自动切段，只给建议，不落库。

    用 ffmpeg 的 scene 分数找切换点（画面变化超过阈值就算一刀），
    再按「太短的并进前一段、太长的均分」收拾成人能过一遍的片段。
    切歪了也不要紧：前端拿到的是入出点，人可以逐段拖、打标签，确认了才入库。
    """
    src = store.get_source(sid)
    if not src:
        raise HTTPException(404, "原片不存在")
    path = MATERIAL_DIR / src["rel_path"]
    if not path.exists():
        raise HTTPException(404, "原片文件不在了")

    dur = float(src.get("duration") or 0) or media.probed_duration(path)
    if dur <= 0:
        raise HTTPException(400, "读不出这个视频的时长")
    t_in = max(0.0, min(float(body.get("t_in") or 0), dur))
    t_out = float(body.get("t_out") or dur)
    t_out = min(max(t_out, t_in + 0.5), dur)
    threshold = max(0.10, min(0.90, float(body.get("threshold") or 0.32)))
    min_len = max(0.5, float(body.get("min_len") or 1.2))
    max_len = max(min_len * 2, float(body.get("max_len") or 8.0))

    cuts = media.scene_cuts(path, t_in, t_out, threshold)

    # 先按切换点切成原始段，再收拾：短段并进前一段，长段从中间均分
    bounds = [t_in] + [c for c in cuts if t_in + 0.2 < c < t_out - 0.2] + [t_out]
    raw = [{"t_in": bounds[i], "t_out": bounds[i + 1]} for i in range(len(bounds) - 1)]
    merged: list[dict] = []
    for s in raw:
        if merged and (s["t_out"] - s["t_in"] < min_len
                       or merged[-1]["t_out"] - merged[-1]["t_in"] < min_len):
            merged[-1]["t_out"] = s["t_out"]
        else:
            merged.append(dict(s))
    if len(merged) > 1:
        # 第一段太短：并到下一段（并进前一段的话它前面没东西）
        if merged[0]["t_out"] - merged[0]["t_in"] < min_len:
            merged[1]["t_in"] = merged[0]["t_in"]
            merged.pop(0)

    out: list[dict] = []
    for s in merged:
        span = s["t_out"] - s["t_in"]
        n = int(span // max_len) + (1 if span % max_len > 0.15 else 0) or 1
        step = span / n
        for k in range(n):
            a = round(s["t_in"] + k * step, 3)
            b = round(s["t_in"] + (k + 1) * step, 3)
            if b - a >= 0.3:
                out.append({"t_in": a, "t_out": b})

    log_event("autocut", f"{sid} {dur:.1f}s thr={threshold} 切换点 {len(cuts)} 个 → {len(out)} 段")
    return {"segments": out, "cuts": [round(c, 3) for c in cuts],
            "duration": round(dur, 3), "threshold": threshold,
            "min_len": min_len, "max_len": max_len}


@app.post("/api/sources/{sid}/clips")
def create_clips(sid: str, body: dict = Body(...)):
    """一次提交多条：同一段原片里标出来的多个素材。"""
    src = store.get_source(sid)
    if not src:
        raise HTTPException(404, "原片不存在")
    dur = float(src.get("duration") or 0)
    items = body.get("clips") or []
    if not items:
        raise HTTPException(400, "没有要入库的片段")
    ids: list[str] = []
    for it in items:
        t_in = max(0.0, float(it.get("t_in") or 0))
        t_out = float(it.get("t_out") or 0)
        if dur:
            t_out = min(t_out, dur)
        if t_out - t_in < 0.2:
            raise HTTPException(400, f"片段太短：{t_in:.2f} → {t_out:.2f}")
        ids.append(store.add_clip(
            source_id=sid, category_id=src.get("category_id") or "",
            name=(it.get("name") or "").strip() or f"{src['name']} {t_in:.1f}-{t_out:.1f}s",
            t_in=t_in, t_out=t_out,
            summary=(it.get("summary") or "").strip(),
            note=(it.get("note") or "").strip(),
            tag_ids=it.get("tag_ids") or []))
    threading.Thread(target=_extract_many, args=(ids,), daemon=True).start()
    for cid in ids:                 # 入库即切：面板要拖的就是切好的文件
        _enqueue_cut(cid)
    return {"ids": ids, "count": len(ids)}


@app.get("/api/clips")
def get_clips(category: str = "", q: str = "", tags: str = "", source: str = "",
              limit: int = 200, offset: int = 0, lib: str = "all"):
    """lib：'all' 全库（工程里挑素材要两边都能挑）、'mat' 只素材库。"""
    tag_ids = [t for t in (tags or "").split(",") if t.strip()]
    rows = store.list_clips(category_id=category, q=q, tag_ids=tag_ids,
                            source_id=source, limit=min(int(limit), 500), offset=offset,
                            lib=lib)
    total = store.count_clips(category_id=category, q=q, tag_ids=tag_ids,
                              source_id=source, lib=lib)
    return {"clips": [_clip_json(c) for c in rows], "count": len(rows),
            "total": total, "offset": offset}


@app.get("/api/clips/delete-impact")
def clips_delete_impact(ids: str = ""):
    """批量删除前的影响面：这几条素材有没有被工程用着。"""
    lst = [x for x in (ids or "").split(",") if x.strip()]
    return store.clips_usage(lst)


@app.post("/api/clips/{cid}/adopt")
def adopt_clip(cid: str):
    """把 AI 草稿转正（不改工程）。

    AI 抽卡出来的片子默认只是草稿，素材面板不列。转正后素材面板能搜到、能拖，
    但它**仍然留在 ai库**，不会跑到素材库里——两个库本来就是按来源分的。
    """
    c = store.get_clip(cid)
    if not c:
        raise HTTPException(404, "这条片子已经不在了")
    if (c.get("origin") or "") != "ai":
        return {"ok": True, "already": True}
    store.update_clip(cid, origin="")
    log_event("clip-adopt", f"{cid} 转正为素材")
    return {"ok": True, "name": c.get("name") or ""}


def _drop_clip_files(rows: list[dict]) -> None:
    """删帧图目录和切好的片段文件。record 已经删了，这里失败只是留垃圾。

    只删 片段/ 下的东西：整片入库的 file 指向原片，那条原片别动
    （删片段不等于删原片，这是两回事）。
    """
    for c in rows:
        cat = _cat_folder(c.get("category_id") or "")
        d = MATERIAL_DIR / cat / "帧图" / str(c.get("id") or "")
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
        f = MATERIAL_DIR / (c.get("file") or f"{cat}/片段/{_safe_name(c.get('name') or c.get('id') or '素材')}.mp4")
        try:
            f = f.resolve()
            f.relative_to((MATERIAL_DIR / cat / "片段").resolve())
        except (OSError, ValueError):
            continue                       # 不在 片段/ 里（原片）就别删
        if f.is_file():
            try:
                f.unlink()
                _export_meta(f).unlink(missing_ok=True)
            except OSError:
                pass


@app.post("/api/clips/batch-delete")
def batch_delete_clips(body: dict = Body(...)):
    """批量删素材，必须显式 confirm，删完的文件清理丢后台。"""
    ids = [str(x) for x in (body.get("ids") or []) if str(x).strip()]
    if not ids:
        raise HTTPException(400, "没有选中素材")
    if not body.get("confirm"):
        raise HTTPException(409, "批量删除不可恢复，先确认影响面再删")
    rows = [c for c in (store.get_clip(i) for i in ids) if c]
    res = store.delete_clips(ids)
    if rows:
        threading.Thread(target=_drop_clip_files, args=(rows,), daemon=True).start()
    return {"ok": True, **res}


@app.get("/api/clips/{cid}")
def get_clip(cid: str):
    c = store.get_clip(cid)
    if not c:
        raise HTTPException(404, "素材不存在")
    return _clip_json(c)


@app.patch("/api/clips/{cid}")
def patch_clip(cid: str, body: dict = Body(...)):
    c = store.get_clip(cid)
    if not c:
        raise HTTPException(404, "素材不存在")
    fields: dict = {}
    for k in ("name", "summary", "note"):
        if k in body:
            fields[k] = (body.get(k) or "").strip()
    redraw = False
    if "t_in" in body or "t_out" in body:
        t_in = float(body.get("t_in", c["t_in"]))
        t_out = float(body.get("t_out", c["t_out"]))
        if t_out - t_in < 0.2:
            raise HTTPException(400, "出点必须大于入点 0.2 秒以上")
        fields["t_in"], fields["t_out"] = round(t_in, 3), round(t_out, 3)
        redraw = abs(t_in - c["t_in"]) > 0.01 or abs(t_out - c["t_out"]) > 0.01
    if fields:
        store.update_clip(cid, **fields)
    # 改了入出点或名字，之前切出来的 mp4 就过期了。重切在后台做：
    # 面板拖的是实体文件，旧文件留着会让人拖到已经改过的旧片段。
    stage = (c.get("file") or "").strip()
    renamed = "name" in fields and fields["name"] != (c.get("name") or "")
    if redraw:
        _enqueue_cut(cid)
    elif renamed and stage.startswith(f"{_cat_folder(c.get('category_id') or '')}/片段/"):
        # 只改名字不用重编码：把文件挪到新名字上就够了（秒完成），挪不动再重切
        cat = _cat_folder(c.get("category_id") or "")
        dst = _cut_dest(cat, cid, fields["name"] or cid)
        try:
            shutil.move(str(MATERIAL_DIR / stage), str(dst))
            meta = _export_meta(dst)
            if _export_meta(MATERIAL_DIR / stage).exists():
                shutil.move(str(_export_meta(MATERIAL_DIR / stage)), str(meta))
            store.update_clip(cid, file=dst.relative_to(MATERIAL_DIR).as_posix())
        except OSError:
            _enqueue_cut(cid)
    elif renamed:
        _enqueue_cut(cid)
    if "tag_ids" in body:
        store.set_clip_tags(cid, body.get("tag_ids") or [])
    if redraw:
        store.update_clip(cid, status="extracting", err="")
        threading.Thread(target=_extract_clip, args=(cid,), daemon=True).start()
    return _clip_json(store.get_clip(cid) or {})


@app.delete("/api/clips/{cid}")
def remove_clip(cid: str):
    c = store.get_clip(cid)
    # 走批量那套，工程里对这个片段的引用会一起摘掉，别留悬空 ref
    store.delete_clips([cid])
    if c:
        threading.Thread(target=_drop_clip_files, args=([c],), daemon=True).start()
    return {"ok": True}


@app.post("/api/clips/retry-failed")
def retry_failed_clips():
    """把抽帧失败的片段排队重抽（并发抽帧时 ffmpeg 偶尔抢不到资源，重跑基本都能过）。"""
    ids = store.failed_clip_ids()
    if not ids:
        return {"count": 0}
    for cid in ids:
        store.update_clip(cid, status="extracting", err="")

    def run() -> None:
        for cid in ids:      # 串行跑，别和正常任务抢资源
            try:
                _extract_clip(cid)
            except SystemExit:
                # 极少数情况下沙箱的安全删除策略会 SystemExit，别让它把整批线程带走
                store.update_clip(cid, status="failed", err="被环境安全策略中断")
            except BaseException as e:
                store.update_clip(cid, status="failed", err=str(e)[:300])

    threading.Thread(target=run, daemon=True).start()
    return {"count": len(ids)}


@app.post("/api/clips/{cid}/reframe")
def reframe_clip(cid: str):
    """改完入出点或想重新抽图时手动触发。"""
    if not store.get_clip(cid):
        raise HTTPException(404, "素材不存在")
    store.update_clip(cid, status="extracting", err="")
    threading.Thread(target=_extract_clip, args=(cid,), daemon=True).start()
    return {"ok": True}


def _export_meta(dest: Path) -> Path:
    return dest.with_name(dest.stem + ".mp4.json")


def _export_matches(dest: Path, clip: dict) -> bool:
    """切好的 mp4 旁边记着一份时间码，和片段现在的入出点对得上才算能复用。

    改过入出点的片段，旧 mp4 就会判为不匹配，下次导出直接重切（覆盖，不删文件）。
    """
    if not dest.exists():
        return False
    try:
        m = json.loads(_export_meta(dest).read_text(encoding="utf-8"))
        return (abs(float(m["t_in"]) - float(clip["t_in"])) < 0.002
                and abs(float(m["t_out"]) - float(clip["t_out"])) < 0.002)
    except Exception:
        return False


def _is_whole_source(c: dict, src: dict) -> bool:
    """这条片段就是整条原片（AI 生成基本都是）。这种不用切，直接指原片省一份磁盘。"""
    dur = float(src.get("duration") or 0)
    return float(c.get("t_in") or 0) <= 0.05 and dur > 0 and float(c.get("t_out") or 0) >= dur - 0.15


_CUT_NAME_LOCK = threading.Lock()


def _cut_dest(cat: str, cid: str, name: str) -> Path:
    """片段要落成 素材库/<品类>/片段/<名字>.mp4。

    同名的两条素材（库里确实有，比如「吃藕粉 · 近景」出现好几次）不能共用一个文件，
    否则后切的把前一条盖掉。被别的片段占着就让位成「名字 (2).mp4」。

    挑名字和占位必须在同一把锁里：两个切片线程同时跑同名片段时，
    先到的写进 clips.file 占住，后到的看到占用就走下一个名字。
    """
    out_dir = MATERIAL_DIR / cat / "片段"
    out_dir.mkdir(parents=True, exist_ok=True)
    base = _safe_name(name or cid)
    with _CUT_NAME_LOCK:
        n = 1
        while True:
            dest = out_dir / (f"{base}.mp4" if n == 1 else f"{base} ({n}).mp4")
            owner = store.clip_by_file(dest.relative_to(MATERIAL_DIR).as_posix())
            # 只看"有没有人认领"，不看文件在不在：刚占位时 mp4 还没生成，
            # 用文件是否存在来判断会让两个线程都抢到同一个名字。
            if owner in ("", cid):
                store.update_clip(cid, file=dest.relative_to(MATERIAL_DIR).as_posix())
                return dest
            n += 1


def _export_one(cid: str, force: bool = False) -> dict:
    c = store.get_clip(cid)
    if not c:
        raise HTTPException(404, f"素材不存在：{cid}")
    src = store.get_source(c["source_id"])
    if not src:
        raise HTTPException(404, "原片记录丢失")

    # 整片入库的（AI 生成、整段导入）不切也不复制：file 直接指向原片。
    # 剪映拖的就是那条 mp4，内容和片段完全一致，白复制一份没意义。
    if _is_whole_source(c, src):
        rel = src["rel_path"]
        lib = src.get("lib") or "mat"
        if c.get("file") != rel:
            store.update_clip(cid, file=rel)
        p = store.source_abs(src)
        return {"id": cid, "path": rel, "lib": lib, "url": _lib_url(rel, lib), "cached": True,
                "size": p.stat().st_size if p and p.exists() else 0, "whole": True}

    cat = _cat_folder(c.get("category_id") or "")
    dest = _cut_dest(cat, cid, c.get("name") or cid)
    rel = dest.relative_to(MATERIAL_DIR).as_posix()
    if _export_matches(dest, c) and not force:
        if c.get("file") != rel:
            store.update_clip(cid, file=rel)
        return {"id": cid, "path": rel, "url": _lib_url(rel),
                "cached": True, "size": dest.stat().st_size}
    src_file = store.source_abs(src)
    if not src_file:
        raise HTTPException(404, "原片路径为空")
    media.cut_video(src_file, c["t_in"], c["t_out"], dest)
    try:
        _export_meta(dest).write_text(
            json.dumps({"t_in": c["t_in"], "t_out": c["t_out"], "clip": cid}, ensure_ascii=False),
            encoding="utf-8")
    except OSError:
        pass
    store.update_clip(cid, file=rel)
    # 名字改过、重切到新名字上了：旧那个文件没人引用了，顺手收拾掉
    old = (c.get("file") or "").strip()
    if old and old != rel and old.startswith(f"{cat}/片段/"):
        try:
            (MATERIAL_DIR / old).unlink()
            _export_meta(MATERIAL_DIR / old).unlink(missing_ok=True)
        except OSError:
            pass
    return {"id": cid, "path": rel, "url": _lib_url(rel),
            "cached": False, "size": dest.stat().st_size}


# ---------------------------------------------------------------- 入库即切
# 面板（素材面板）拖出去的必须是磁盘上真实存在的文件，而拖拽那一刻来不及切（切一条要 1~3 秒）。
# 所以片段一入库就排进后台队列切好，面板打开就有文件可拖。
# 两个线程：一个 ffmpeg 已经能吃满几核，开太多反而互相抢。
_CUT_Q: "queue.Queue[str]" = queue.Queue()
_CUT_SEEN: set[str] = set()
_CUT_LOCK = threading.Lock()


def _enqueue_cut(cid: str) -> None:
    """排队切这一条。重复入队会被合并，正在切的也不会切两遍。"""
    if not cid:
        return
    with _CUT_LOCK:
        if cid in _CUT_SEEN:
            return
        _CUT_SEEN.add(cid)
    _CUT_Q.put(cid)


def _cut_worker() -> None:
    while True:
        cid = _CUT_Q.get()
        try:
            # 切的过程中入出点可能又被改了：切完核一遍，对不上再切一次（最多 3 遍）
            for _ in range(3):
                info = _export_one(cid, force=True)
                if info.get("whole"):
                    log_event("autocut", f"{cid} → {info['path']}（整片，不复制）")
                    break
                c2 = store.get_clip(cid)
                if not c2 or _export_matches(MATERIAL_DIR / info["path"], c2):
                    log_event("autocut", f"{cid} → {info['path']} ({info.get('size', 0)}B)")
                    break
        except Exception as e:                      # 切坏了不影响入库，面板会显示「未切好」
            tb = traceback.format_exc().strip().splitlines()
            log_event("autocut", f"{cid} 切片失败：{e} | "
                                 + " ← ".join(x.strip() for x in tb[-4:-1]))
        finally:
            with _CUT_LOCK:
                _CUT_SEEN.discard(cid)
            _CUT_Q.task_done()


for _i in range(2):
    threading.Thread(target=_cut_worker, name=f"autocut{_i + 1}", daemon=True).start()


def _backfill_cuts() -> None:
    """启动时把片段文件对齐一遍：

    1. 没有 file 的老片段——补切；
    2. 记了 file 但文件不在——清掉重切；
    3. 好几条记到同一个文件上（并发抢名字留下的）——留一条，其余清掉重切。
    整片的瞬间完成，真切片的一条一两秒。
    """
    try:
        ids = store.clips_without_file()
    except Exception:
        return
    fix: list[str] = []
    try:
        groups: dict[str, list[str]] = {}
        for c in store.list_clips(limit=5000):
            rel = (c.get("file") or "").strip()
            if not rel:
                continue
            if not (MATERIAL_DIR / rel).exists():
                fix.append(c["id"])
                continue
            if "/片段/" in rel:
                groups.setdefault(rel, []).append(c["id"])
        for rel, lst in groups.items():
            if len(lst) > 1:
                fix.extend(lst[1:])          # 留最早那条，其余让位
    except Exception as e:
        log_event("autocut", f"对齐检查失败：{e}")
    fix = [c for c in dict.fromkeys(fix) if c not in set(ids)]
    for cid in fix:                          # 先清掉认领，重切才会挑空名字
        try:
            store.update_clip(cid, file="")
        except Exception:
            pass
    todo = list(dict.fromkeys(ids + fix))
    if not todo:
        return
    log_event("autocut", f"补切 {len(ids)} 条、需要重切 {len(fix)} 条")
    for cid in todo:
        _enqueue_cut(cid)


def _after_library_import(ids: list[str]) -> None:
    """素材库导入后的收尾：补帧图 + 把还没落成 mp4 的片段排进切片队列。

    整库包（带原片那种）里**没有**片段文件，片段是靠本机按时间码切出来的，
    导完 clips.file 还是空的。不排这一步，素材面板整页都是「未切好」——
    素材、时长、标签、封面都在，就缺那一个 mp4，看着像导入失败。
    """
    ids = [i for i in ids if i]
    if not ids:
        return
    threading.Thread(target=_extract_many, args=(ids,), daemon=True,
                     name="import-frames").start()
    need = []
    for cid in ids:
        c = store.get_clip(cid) or {}
        if not (c.get("file") or "").strip():
            need.append(cid)
    for cid in need:
        _enqueue_cut(cid)
    if need:
        log_event("autocut", f"导入的 {len(need)} 条片段排进切片队列（本批共 {len(ids)} 条）")


@app.post("/api/clips/export")
def export_clips(body: dict = Body(...)):
    """按时间码切出实体 mp4，放进 素材库/<品类>/片段/。"""
    ids = body.get("ids") or []
    force = bool(body.get("force"))
    if not ids:
        raise HTTPException(400, "没选素材")
    return {"items": [_export_one(str(i), force) for i in ids]}


@app.post("/api/clips/cut")
def queue_clips_cut(body: dict = Body(...)):
    """排队把这几条切成实体文件（入库时已经自动排过，这里是手动补/重切用）。"""
    ids = [str(i) for i in (body.get("ids") or []) if str(i).strip()]
    if not ids:
        ids = store.clips_without_file()
    for cid in ids:
        _enqueue_cut(cid)
    return {"queued": len(ids), "pending": len(_CUT_SEEN)}


@app.post("/api/clips/{cid}/ref-file")
def clip_ref_file(cid: str):
    """把素材库的一条切片落成实体 mp4，给 AI 生成当参考视频/参考图。

    AI 弹窗里的参考槽只认磁盘路径（提交后由后台任务上传），
    所以选素材库里的片段时先按时间码切出来，不重复切（有缓存就用缓存）。
    """
    info = _export_one(cid, False)
    p = (store.media_abs(info["path"], info.get("lib")) or MATERIAL_DIR).resolve()
    c = store.get_clip(cid) or {}
    return {"id": cid, "path": p.relative_to(ROOT).as_posix(), "url": info["url"],
            "name": c.get("name") or cid,
            "duration": round(float(c.get("t_out") or 0) - float(c.get("t_in") or 0), 2),
            "size": info["size"], "cached": bool(info.get("cached"))}


@app.get("/api/clips/{cid}/thumb")
def clip_thumb(cid: str, w: int = 140):
    """素材缩略图：按这条的入点抓一帧，缓存成 jpg。

    分镜页「已应用的 AI 片子」要一眼看到画面。直接拿 mp4 当缩略图，
    一屏几十个 <video> 太重，所以在后端抓一帧存下来，之后都是读图。
    """
    c = store.get_clip(cid)
    if not c:
        raise HTTPException(404, "素材不存在")
    w = max(60, min(int(w), 480))
    cache = DATA_DIR / "thumbs" / f"{cid}_{w}.jpg"
    if cache.exists() and cache.stat().st_size > 0:
        return FileResponse(cache, media_type="image/jpeg",
                            headers={"Cache-Control": "max-age=86400"})
    src = store.source_abs(c)
    if not src or not src.exists():
        raise HTTPException(404, "原片不在了，抓不出缩略图")
    t_in = float(c.get("t_in") or 0)
    span = max(0.0, float(c.get("t_out") or 0) - t_in)
    at = t_in + min(0.8, span / 2) if span > 0.2 else t_in
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_name(cache.stem + ".tmp.jpg")
    r = media.run([media.ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                   "-ss", f"{at:.3f}", "-i", str(src),
                   "-frames:v", "1", "-vf", f"scale={w}:-2", "-q:v", "4", str(tmp)],
                  timeout=90)
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        raise HTTPException(500, "抓缩略图失败：" + (r.stderr or "")[-160:])
    tmp.replace(cache)
    return FileResponse(cache, media_type="image/jpeg",
                        headers={"Cache-Control": "max-age=86400"})


@app.get("/api/clips/{cid}/download")
def download_clip(cid: str, force: int = 0):
    info = _export_one(cid, bool(force))
    c = store.get_clip(cid) or {}
    path = store.media_abs(info["path"], info.get("lib")) or MATERIAL_DIR
    return FileResponse(path, media_type="video/mp4",
                        filename=f"{_safe_name(c.get('name') or cid)}.mp4")


# ================================================================ 工程文件夹
# 一个工程 = 一个文件夹。固定这几样，剪辑师拿到就能干活：
#   文案.txt              口播全文，一段一行，直接照读
#   总导出/                交付包，整个文件夹发给剪辑师就够
#     AI生成口播视频/      每段口播抽中的 AI 视频
#     自定义AI视频/        不绑口播段的 GX 任务出片
#     导出音频/            逐段口播 m4a
#   成品/                 剪好的成片自己丢进来
#   临时导出/              片段 + 字幕 + 清单，拖进剪映用，剪完可清
#   工程数据/              内部资料，剪辑师不用看：分镜.json + AI 视频清单
PROJ_SUBDIRS = ("成品", "临时导出", "总导出", "工程数据")
# 总导出下面这三类，都是直接给剪辑师的成品
DELIVER_SUBDIRS = ("AI生成口播视频", "自定义AI视频", "导出音频")

# 内部资料目录：分镜快照和各种清单都塞这里，顶层只留剪辑要用的
DATA_SUBDIR = "工程数据"
# 交付目录：三类成品都放它下面，整个文件夹发给剪辑师就够
TOTAL_SUBDIR = "总导出"
AI_SEG_CSV = "清单-AI生成口播视频.csv"
AI_GX_CSV = "清单-自定义AI视频.csv"


def _project_script(doc: dict) -> str:
    """工程的口播全文。有配音段就按段一行（就是界面里看到的那份台词），
    还没拆段就退回粘进来的原始文案。"""
    segs = (doc.get("audio") or {}).get("segments") or []
    lines = [str(s.get("text") or "").strip() for s in segs]
    lines = [t for t in lines if t]
    if lines:
        return "\n".join(lines)
    sc = doc.get("script") or {}
    return str(sc.get("raw") or sc.get("full_text") or "").strip()


def _write_project_folder(sid: str, doc: dict) -> dict:
    """落地/刷新工程文件夹：目录建齐、分镜.json 和 文案.txt 重写。

    doc 必须是完整分镜；空字典一律拒写——以前拿列表摘要当 doc 写盘，
    会把 分镜.json 清成 `{}`（2026-12-06 迁移时踩过一次）。
    """
    if not isinstance(doc, dict) or not doc:
        raise ValueError("doc 为空，拒绝写工程文件夹")
    meta = doc.get("meta") or {}
    d = store.project_dir(sid, meta.get("title") or "")
    for sub in PROJ_SUBDIRS:
        (d / sub).mkdir(exist_ok=True)
    for sub in DELIVER_SUBDIRS:
        (d / TOTAL_SUBDIR / sub).mkdir(exist_ok=True)
    (d / DATA_SUBDIR / "分镜.json").write_text(
        json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    (d / "文案.txt").write_text(_project_script(doc), encoding="utf-8")
    return {"dir": str(d), "name": d.name}


@app.post("/api/projects/{sid}/folder")
def sync_project_folder(sid: str):
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    return _write_project_folder(sid, sb["doc"])


def _merge_move(src: Path, dst: Path) -> None:
    """把 src 里的东西并进 dst：同名就覆盖/合并，挪不动就算了。

    只用于老工程目录改名的迁移，挪的都是导出副本，原始数据在库里和素材库。
    """
    dst.mkdir(parents=True, exist_ok=True)
    for p in list(src.iterdir()):
        target = dst / p.name
        try:
            if p.is_dir():
                if target.is_dir():
                    _merge_move(p, target)
                    p.rmdir()
                else:
                    p.rename(target)
            elif target.exists():
                p.unlink()
            else:
                p.rename(target)
        except OSError:
            pass


def _split_ai_csv(src: Path, data_dir: Path) -> None:
    """老 AI视频/清单.csv 是 SG 和 GX 混在一份的，按第一列段号拆两份。"""
    try:
        with src.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
    except (OSError, csv.Error):
        return
    if not rows:
        return
    head, body = rows[0], [r for r in rows[1:] if r]
    seg = [r for r in body if not str(r[0]).upper().startswith("GX")]
    gx = [r for r in body if str(r[0]).upper().startswith("GX")]
    for part, name in ((seg, AI_SEG_CSV), (gx, AI_GX_CSV)):
        target = data_dir / name
        if not part:
            if target.exists():
                target.unlink()
            continue
        with target.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(head)
            w.writerows(part)


def _merge_newer(src: Path, dst: Path) -> None:
    """把 src 并进 dst，同名的留 mtime 新的那份，空的 src 目录外面负责删。

    `_merge_move` 是「目标有就丢源」，用在旧导出副本上会把新片丢掉；
    交付目录（总导出）合并时同名文件一定是新抽的那条更可信。
    """
    dst.mkdir(parents=True, exist_ok=True)
    for p in list(src.iterdir()):
        if p.is_dir():
            _merge_newer(p, dst / p.name)
            continue
        t = dst / p.name
        try:
            if t.is_file() and t.stat().st_mtime >= p.stat().st_mtime:
                p.unlink()
            else:
                p.replace(t)
        except OSError:
            pass


def _align_project_tree(d: Path, tag: str) -> tuple[list[str], list[str]]:
    """把一个工程目录里老的子文件夹并进新结构（不碰 文案.txt）。

    配音/ 音频/     → 总导出/导出音频/
    AI视频/         → 按文件名拆成 总导出/AI生成口播视频/ 和 总导出/自定义AI视频/
    导出/           → 临时导出/
    顶层 AI生成口播视频/ 自定义AI视频/ 导出音频/ → 总导出/ 下同名子目录
    分镜.json、各目录里的 清单.csv → 工程数据/（内部资料，不摆在外面）
    """
    done: list[str] = []
    bad: list[str] = []

    data_dir = d / DATA_SUBDIR
    data_dir.mkdir(exist_ok=True)
    total_dir = d / TOTAL_SUBDIR
    total_dir.mkdir(exist_ok=True)

    # 分镜.json 不再放顶层；下面的 _write_project_folder 会重写一份新的
    root_json = d / "分镜.json"
    if root_json.is_file():
        try:
            root_json.replace(data_dir / "分镜.json")
            done.append(f"{tag}: 分镜.json→工程数据")
        except OSError:
            bad.append(f"{tag}:分镜.json")

    # 上一版这三个目录还在工程顶层，现在都归到 总导出/ 下面
    for sub in DELIVER_SUBDIRS:
        old_dir = d / sub
        if not old_dir.is_dir():
            continue
        # 清单是内部资料，先抽走，别跟着视频搬进去
        old_csv = old_dir / "清单.csv"
        if old_csv.is_file():
            try:
                old_csv.replace(data_dir / (AI_SEG_CSV if sub == "AI生成口播视频" else AI_GX_CSV))
            except OSError:
                bad.append(f"{tag}:{sub}/清单.csv")
        _merge_newer(old_dir, total_dir / sub)
        try:
            old_dir.rmdir()
            done.append(f"{tag}: {sub}→总导出")
        except OSError:
            bad.append(f"{tag}:{sub}")

    voice = d / "配音"
    if voice.is_dir():
        if any(voice.iterdir()):
            _merge_newer(voice, total_dir / "导出音频")
        try:
            voice.rmdir()
            done.append(f"{tag}: 删配音")
        except OSError:
            bad.append(f"{tag}:配音")

    old_audio = d / "音频"
    if old_audio.is_dir():
        _merge_newer(old_audio, total_dir / "导出音频")
        try:
            old_audio.rmdir()
            done.append(f"{tag}: 音频→导出音频")
        except OSError:
            bad.append(f"{tag}:音频")

    old_exp = d / "导出"
    if old_exp.is_dir() and old_exp.resolve() != (d / "临时导出").resolve():
        _merge_move(old_exp, d / "临时导出")
        try:
            old_exp.rmdir()
            done.append(f"{tag}: 导出→临时导出")
        except OSError:
            bad.append(f"{tag}:导出")

    old_ai = d / "AI视频"
    if old_ai.is_dir():
        seg_dir, gx_dir = total_dir / "AI生成口播视频", total_dir / "自定义AI视频"
        seg_dir.mkdir(exist_ok=True)
        gx_dir.mkdir(exist_ok=True)
        for p in list(old_ai.iterdir()):
            if p.name == "清单.csv":
                _split_ai_csv(p, data_dir)
                try:
                    p.unlink()
                except OSError:
                    pass
                continue
            dest = gx_dir / p.name if re.match(r"^GX\d+_", p.name) else seg_dir / p.name
            try:
                if dest.exists():
                    p.unlink()
                else:
                    p.rename(dest)
            except OSError:
                bad.append(f"{tag}:{p.name}")
        try:
            old_ai.rmdir()
            done.append(f"{tag}: AI视频→拆两类")
        except OSError:
            bad.append(f"{tag}:AI视频")
    return done, bad


def _normalize_project_folders() -> dict:
    """把工程文件夹对齐到新结构（启动时跑，幂等）。

    新结构见 `_write_project_folder` 上面那段注释。库里每个工程都会
    重写 分镜.json + 文案.txt；库外的孤儿目录（工程删过没清干净的）
    只整理子文件夹，不凭空造 json。
    """
    done: list[str] = []
    bad: list[str] = []
    seen: set[Path] = set()
    for brief in store.list_storyboards():
        # list_storyboards 为了列表轻量，把 doc 摘掉了；这里要完整 doc 才能
        # 重写 分镜.json / 文案.txt，绝不能拿摘要当 doc 写盘（会把快照清空）。
        sid = str(brief.get("id") or "")
        row = store.get_storyboard(sid)
        if not row:
            continue
        doc = row.get("doc") or {}
        title = (doc.get("meta") or {}).get("title") or ""
        try:
            d = store.project_dir(sid, title)
        except OSError:
            bad.append(sid)
            continue
        seen.add(d.resolve())
        a, b = _align_project_tree(d, sid)
        done += a
        bad += b
        try:
            _write_project_folder(sid, doc)     # 建齐目录 + 刷新 json/文案
        except (OSError, ValueError):
            bad.append(f"{sid}:写目录")

    # 库外的孤儿目录：只整理子文件夹，不动里面的东西
    for base in {store.projects_root(), store.DEFAULT_PROJECTS_DIR}:
        if not base.is_dir():
            continue
        for day in base.iterdir():
            if not day.is_dir() or not re.fullmatch(r"20\d{6}", day.name):
                continue
            for p in day.iterdir():
                if not p.is_dir() or p.resolve() in seen:
                    continue
                if not re.search(r"_(PJ|OF|SB)-", p.name):
                    continue
                seen.add(p.resolve())
                a, b = _align_project_tree(p, p.name)
                done += a
                bad += b
                # 孤儿没有 doc，写不了 分镜.json/文案.txt，但目录形状还是要一致
                try:
                    for sub in PROJ_SUBDIRS:
                        (p / sub).mkdir(exist_ok=True)
                    for sub in DELIVER_SUBDIRS:
                        (p / TOTAL_SUBDIR / sub).mkdir(exist_ok=True)
                except OSError:
                    bad.append(f"{p.name}:建目录")
    return {"done": done, "bad": bad}


# ================================================================ 导出成片包
# 剪映 11.x 的草稿已加密，写不了工程；改成「按镜头切好片段 + 清单」，
# 剪映里全选拖进主轨就自动首尾相接。导出要切几十个视频，走后台线程 + 轮询。
_EXPORT_JOBS: dict[str, dict] = {}
_EXPORT_LOCK = threading.Lock()


@app.post("/api/projects/{sid}/export-pack")
def start_export_pack(sid: str):
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = sb.get("doc") or {}
    if not (doc.get("shots") or (doc.get("audio") or {}).get("segments")):
        raise HTTPException(400, "这个工程还没有配音段，先拆段配音再导出")

    with _EXPORT_LOCK:
        cur = _EXPORT_JOBS.get(sid)
        if cur and cur.get("state") == "running":
            return {"started": False, "job": _pub_job(cur)}
        job = {"state": "running", "done": 0, "total": 0,
               "label": "准备中", "started": time.time()}
        _EXPORT_JOBS[sid] = job

    def on_progress(done: int, total: int, label: str) -> None:
        job.update(done=done, total=total, label=label)

    def run() -> None:
        try:
            res = exporter.export_pack(sid, doc, progress=on_progress)
            try:
                # 顺便把最新的分镜写进工程文件夹，导出的包和 json 是同一版
                _write_project_folder(sid, doc)
            except (OSError, ValueError):
                pass
            job.update(state="done", label="完成", result=res, ended=time.time())
        except BaseException as e:      # 线程里的异常没人接，必须自己收
            job.update(state="error", label="失败",
                       error=str(e)[:400], ended=time.time())

    threading.Thread(target=run, daemon=True).start()
    return {"started": True, "job": _pub_job(job)}


def _pub_job(job: dict) -> dict:
    out = {k: v for k, v in job.items() if k != "result"}
    if job.get("result"):
        r = job["result"]
        out["result"] = {k: r[k] for k in
                         ("dir", "clips", "total", "audio", "drift", "missing",
                          "slow", "placeholder", "failed", "files", "audio_error")
                         if k in r}
    return out


@app.get("/api/projects/{sid}/export-pack")
def get_export_pack(sid: str):
    job = _EXPORT_JOBS.get(sid)
    if job:
        return _pub_job(job)
    # 服务重启后内存里没了，但磁盘上可能还留着上次的包，别让界面误以为没导出过
    sb = store.get_storyboard(sid)
    if not sb:
        return {"state": "idle"}
    doc = sb.get("doc") or {}
    out = store.project_dir(sid, (doc.get("meta") or {}).get("title") or "") / "临时导出"
    clips_dir = out / "片段"
    n = len(list(clips_dir.glob("*.mp4"))) if clips_dir.is_dir() else 0
    if not n:
        return {"state": "idle"}
    return {"state": "done", "label": "完成", "from": "disk",
            "result": {"dir": str(out), "clips": n,
                       "total": round(float((doc.get("audio") or {}).get("duration_sec") or 0), 3),
                       "slow": [], "placeholder": [], "missing": [],
                       "files": sorted(p.name for p in out.iterdir())}}


@app.post("/api/projects/{sid}/export-open")
def open_export_dir(sid: str):
    """在资源管理器里打开导出目录（用户唯一需要的手动操作就是拖进剪映）。"""
    job = _EXPORT_JOBS.get(sid) or {}
    d = (job.get("result") or {}).get("dir")
    if not d or not Path(d).is_dir():
        sb = store.get_storyboard(sid)
        if not sb:
            raise HTTPException(404, "工程不存在")
        d = str(store.project_dir(sid, (sb["doc"].get("meta") or {}).get("title") or "") / "临时导出")
    p = Path(d)
    if not p.is_dir():
        raise HTTPException(404, "还没有导出过")
    try:
        if os.name == "nt":
            os.startfile(str(p))          # noqa: S606  —— 本机工具，弹资源管理器
        else:
            import subprocess
            subprocess.Popen(["open" if os.uname().sysname == "Darwin" else "xdg-open", str(p)])
    except Exception as e:
        raise HTTPException(500, f"打不开文件夹：{e}")
    return {"ok": True, "dir": str(p)}


@app.get("/api/projects/{sid}/export-file/{name}")
def export_file(sid: str, name: str):
    """清单.html / 字幕.srt 这类单个文件，浏览器里直接看。"""
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    base = store.project_dir(sid, (sb["doc"].get("meta") or {}).get("title") or "") / "临时导出"
    target = (base / name).resolve()
    if not str(target).startswith(str(base.resolve())) or not target.is_file():
        raise HTTPException(404, "文件不存在")
    return FileResponse(target)


# ================================================================ 导出音频 / AI 视频
# 成片在剪映里剪，这里只负责把「口播音频」和「抽卡抽中的 AI 视频」按段摆好。
def _project_dir_of(sid: str, doc: dict) -> Path:
    return store.project_dir(sid, (doc.get("meta") or {}).get("title") or "")


def _export_name(no: int, text: str, ext: str, tag: str = "") -> str:
    safe = _safe_name((text or "").strip()[:12], "片段")
    return f"{no:02d}{(('_' + tag) if tag else '')}_{safe}{ext}"


@app.get("/api/projects/{sid}/path")
def project_path(sid: str):
    """工程的落盘位置：页面顶部显示给人看，「打开文件夹」也用它。"""
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    d = _project_dir_of(sid, sb["doc"])
    return {"dir": str(d), "name": d.name, "root": str(store.projects_root()),
            "custom_root": bool(store.path_settings()["projects"]["custom"])}


@app.post("/api/projects/{sid}/open-folder")
def open_project_folder(sid: str, sub: str = ""):
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    p = _project_dir_of(sid, sb["doc"])
    if sub:
        # 支持一层子路径（总导出/导出音频），但不许跳出工程目录
        parts = [x for x in sub.replace("\\", "/").split("/") if x]
        if any(x in (".", "..") for x in parts):
            raise HTTPException(400, "路径不合法")
        p = p.joinpath(*[_safe_name(x, x) for x in parts])
        if not p.is_dir():
            raise HTTPException(404, f"「{sub}」文件夹还没有，先导出一次")
    try:
        if os.name == "nt":
            os.startfile(str(p))          # noqa: S606  —— 本机工具，弹资源管理器
        else:
            import subprocess
            subprocess.Popen(["open" if os.uname().sysname == "Darwin" else "xdg-open", str(p)])
    except Exception as e:
        raise HTTPException(500, f"打不开文件夹：{e}")
    return {"ok": True, "dir": str(p)}


@app.post("/api/projects/{sid}/export-audio")
def export_audio(sid: str):
    """按段导出所有口播音频：一段一个 m4a，放 <工程文件夹>/总导出/导出音频/。

    TTS 回来是 flac，剪映吃 m4a 更稳，顺手转一道 aac（很快，不重跑配音）。
    没配音的段列在 missing 里，不会悄悄漏掉。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = sb["doc"]
    if _prepare_doc(sid, doc):
        store.save_storyboard(doc)
    segs = (doc.get("audio") or {}).get("segments") or []
    if not segs:
        raise HTTPException(400, "这个工程还没有分段")
    out = _project_dir_of(sid, doc) / TOTAL_SUBDIR / "导出音频"
    out.mkdir(parents=True, exist_ok=True)
    ff = media.ffmpeg()
    files, missing, total = [], [], 0.0
    for i, s in enumerate(segs):
        if str(s.get("kind") or "vo") != "vo":
            continue
        src = ROOT / str(s.get("file") or "")
        if not s.get("file") or not src.is_file():
            missing.append({"no": i + 1, "why": "还没配音", "text": s.get("text") or ""})
            continue
        dest = out / _export_name(i + 1, s.get("text") or "", ".m4a")
        rr = media.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                        "-vn", "-c:a", "aac", "-b:a", "192k", str(dest)], timeout=300)
        if rr.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
            dur = round(float(s.get("duration") or 0), 2)
            files.append({"no": i + 1, "name": dest.name, "duration": dur})
            total += dur
        else:
            missing.append({"no": i + 1, "why": (rr.stderr or "转码失败").strip()[:80],
                            "text": s.get("text") or ""})
    # 段数改少了/改了文案，旧文件名就没人认领了，顺手清掉
    keep = {f["name"] for f in files}
    for old in out.glob("*.m4a"):
        if old.name not in keep:
            try:
                old.unlink()
            except OSError:
                pass
    log_event("export-audio", f"{sid} 导出 {len(files)} 段音频 → {out}")
    return {"ok": True, "dir": str(out), "files": files, "missing": missing,
            "count": len(files), "total": round(total, 2)}


@app.get("/api/projects/{sid}/audio/{no}/download")
def download_seg_audio(sid: str, no: int, fmt: str = "", probe: int = 0, take: int = -1):
    """单独下载某一段配音（附件形式，浏览器必落盘）。

    为什么不直接在 /media/... 上挂 `<a download>`：静态挂载的响应没有
    Content-Disposition，flac/wav 这种浏览器不认的格式点了要么当媒体流播掉、
    要么交给系统默认播放器打开，看着像"没下载"。这里显式发 attachment，
    并把文件名起成「03_这一段的前几个字.flac」，下下来直接能对上第几段。

    fmt=m4a 时优先给「导出音频」里已经转好的那份（剪映认 m4a），没有就回原始 flac。
    take>=0 时给候选架上的第 take 条（界面上每条候选自己一个「下载」），
    不带 take 就是当前采用的那条。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = sb["doc"]
    segs = (doc.get("audio") or {}).get("segments") or []
    idx = int(no) - 1
    if not (0 <= idx < len(segs)):
        raise HTTPException(404, f"这个工程没有第 {no} 段")
    seg = segs[idx]
    stem = _safe_name((seg.get("text") or "").strip()[:12], "片段")

    if take >= 0:
        # 候选架上的一条：文件各存各的（segNN_c<序号>.flac），直接给它那份
        takes = seg.get("takes") or []
        if not (0 <= take < len(takes)):
            raise HTTPException(404, f"第 {no} 段没有第 {take + 1} 条候选")
        p = ROOT / str(takes[take].get("file") or "")
        if not p.is_file():
            raise HTTPException(404, "这条候选的文件不在了")
        name = f"{no:02d}_{stem}_候选{take + 1}{p.suffix or '.flac'}"
        if not probe:
            log_event("download", f"{sid} 下载第 {no} 段候选 {take + 1} → {name}")
        return FileResponse(p, filename=name, media_type="application/octet-stream",
                            headers={"Cache-Control": "no-store"})

    src: Path | None = None
    ext = ""
    if fmt == "m4a":
        out = _project_dir_of(sid, doc) / TOTAL_SUBDIR / "导出音频"
        if out.is_dir():
            hit = sorted(out.glob(f"{no:02d}_*.m4a"))
            if hit:
                src, ext = hit[0], ".m4a"
    if src is None:
        rel = str(seg.get("file") or "")
        if not rel:
            raise HTTPException(404, "这一段还没配音")
        p = ROOT / rel
        if not p.is_file():
            raise HTTPException(404, "音频文件不在了，重配一次这段")
        src, ext = p, (p.suffix or ".flac")

    name = f"{no:02d}_{stem}{ext}"
    if not probe:                      # 前端的 1 字节探测不当成一次下载记日志
        log_event("download", f"{sid} 下载第 {no} 段音频 → {name}")
    return FileResponse(src, filename=name, media_type="application/octet-stream",
                        headers={"Cache-Control": "no-store"})


@app.get("/api/projects/{sid}/full-audio/download")
def download_full_audio(sid: str, probe: int = 0):
    """整篇配音（按段切之前的那条），同样发成附件。

    按段下载走 /audio/<no>/download；这条是「不想逐段拿，整条给剪辑」时用的。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = sb["doc"]
    rel = str((doc.get("audio") or {}).get("src_audio") or "")
    if not rel:
        raise HTTPException(404, "这个工程还没有整篇配音")
    src = ROOT / rel
    if not src.is_file():
        raise HTTPException(404, "整篇音频文件不在了，重配一次")
    title = _safe_name((doc.get("meta") or {}).get("title") or sid, "工程")[:24]
    name = f"{title}_整篇配音{src.suffix or '.flac'}"
    if not probe:
        log_event("download", f"{sid} 下载整篇音频 → {name}")
    return FileResponse(src, filename=name, media_type="application/octet-stream",
                        headers={"Cache-Control": "no-store"})


@app.post("/api/projects/{sid}/export-ai")
def export_ai(sid: str):
    """把「已应用」的 AI 视频按来源分两个文件夹导出，清单进 工程数据/。

    总导出/AI生成口播视频/  绑口播段的：SG01_1_xxx.mp4（段号_第几条）
    总导出/自定义AI视频/     GX 任务的：GX01_1_xxx.mp4（GX号_第几条）
    分开摆是因为前者要按段号对口播，后者是空镜/转场，混在一起挑起来费劲。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    doc = sb["doc"]
    if _prepare_doc(sid, doc):
        store.save_storyboard(doc)
    segs = (doc.get("audio") or {}).get("segments") or []
    base = _project_dir_of(sid, doc) / TOTAL_SUBDIR
    seg_out = base / "AI生成口播视频"
    gx_out = base / "自定义AI视频"
    seg_out.mkdir(parents=True, exist_ok=True)
    gx_out.mkdir(parents=True, exist_ok=True)

    seg_rows, gx_rows, missing, total = [], [], [], 0.0
    for i, s in enumerate(segs):
        for k, v in enumerate(s.get("ai_videos") or []):
            clip = store.get_clip(v.get("clip_id") or "")
            src = store.source_abs(clip)
            if not src or not src.is_file():
                missing.append({"no": i + 1, "name": v.get("name") or "",
                                "why": "库里的原文件不在了"})
                continue
            dst = seg_out / f"SG{i + 1:02d}_{k + 1}_{_safe_name((s.get('text') or '')[:10], '片段')}.mp4"
            try:
                shutil.copy2(src, dst)
            except OSError as e:
                missing.append({"no": i + 1, "name": v.get("name") or "", "why": str(e)})
                continue
            dur = round(float(v.get("duration") or 0), 2)
            seg_rows.append({"no": i + 1, "seq": k + 1, "file": dst.name, "duration": dur,
                             "task_id": v.get("task_id") or "", "text": s.get("text") or "",
                             "name": v.get("name") or ""})
            total += dur

    # 自定义任务（GX01…）不挂段，单独一个文件夹。文件名前缀就是 GX 号，
    # 拖进剪映一眼能跟 SG 那些口播段区分开。
    seen_gx: dict[str, int] = {}
    for v in ((doc.get("custom_ai") or {}).get("videos") or []):
        gx = str(v.get("gx") or "GX")
        k = seen_gx.get(gx, 0) + 1
        seen_gx[gx] = k
        clip = store.get_clip(v.get("clip_id") or "")
        src = store.source_abs(clip)
        if not src or not src.is_file():
            missing.append({"no": gx, "name": v.get("name") or "",
                            "why": "库里的原文件不在了"})
            continue
        dst = gx_out / f"{gx}_{k}_{_safe_name((v.get('name') or '')[:10], '自定义')}.mp4"
        try:
            shutil.copy2(src, dst)
        except OSError as e:
            missing.append({"no": gx, "name": v.get("name") or "", "why": str(e)})
            continue
        dur = round(float(v.get("duration") or 0), 2)
        gx_rows.append({"no": gx, "seq": k, "file": dst.name, "duration": dur,
                        "task_id": v.get("task_id") or "", "text": "(自定义)",
                        "name": v.get("name") or ""})
        total += dur

    def _csv(rows: list[dict], name: str) -> None:
        # 清单是内部资料，统一放 工程数据/，别混在视频旁边让剪辑师多认一个文件
        data_dir = base / DATA_SUBDIR
        data_dir.mkdir(parents=True, exist_ok=True)
        out = data_dir / name
        if not rows:
            # 这一版没有就不留旧清单，免得看到过期的条目
            if out.exists():
                out.unlink()
            return
        text = "段号,第几条,文件名,时长秒,任务号,口播文本\n" + "".join(
            f'{r["no"]},{r["seq"]},"{r["file"]}",{r["duration"]},{r["task_id"]},"{r["text"].replace(chr(34), chr(39))}"\n'
            for r in rows)
        out.write_text(text, encoding="utf-8-sig")

    _csv(seg_rows, AI_SEG_CSV)
    _csv(gx_rows, AI_GX_CSV)
    # 旧版把清单放在视频目录里，导出一次顺手清掉
    for stale in (seg_out / "清单.csv", gx_out / "清单.csv"):
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass
    # 取消应用、重抽之后，旧段号对应的 mp4 就没人认领了：按本次结果对齐，
    # 免得剪辑师拿到上一次的废片。只删目录里的 mp4，别的不碰。
    for out, rows in ((seg_out, seg_rows), (gx_out, gx_rows)):
        keep = {r["file"] for r in rows}
        for old in out.glob("*.mp4"):
            if old.name not in keep:
                try:
                    old.unlink()
                except OSError:
                    pass
    count = len(seg_rows) + len(gx_rows)
    log_event("export-ai", f"{sid} 导出 {count} 条 AI 视频"
                           f"（口播 {len(seg_rows)} / 自定义 {len(gx_rows)}）→ {base}")
    return {"ok": True, "dir": str(base),
            "dirs": {"seg": str(seg_out), "custom": str(gx_out)},
            "files": seg_rows + gx_rows, "missing": missing,
            "count": count, "seg_count": len(seg_rows), "custom_count": len(gx_rows),
            "total": round(total, 2)}


@app.post("/api/projects/{sid}/export-all")
def export_all(sid: str):
    """一键交付：AI 口播视频 + 自定义 AI 视频 + 导出音频，全都落在 <工程>/总导出/。

    三个目录本来就是交付目录的子目录，这里只是按顺序跑一遍（各自会按当前
    结果对齐一次，删掉上次多出来的文件）。剪辑师拿 总导出/ 一个文件夹就够，
    清单、分镜那些内部资料在 工程数据/，不混进来。
    """
    sb = store.get_storyboard(sid)
    if not sb:
        raise HTTPException(404, "工程不存在")
    ai = export_ai(sid)
    try:
        au = export_audio(sid)
    except HTTPException as e:
        if e.status_code != 400:      # 400 = 还没分段，那就不导音频，其余照旧
            raise
        au = {"ok": True, "count": 0, "files": [], "missing": [], "total": 0,
              "dir": ""}

    out = Path(ai["dir"])
    log_event("export-all", f"{sid} 汇总交付 {ai['count'] + au['count']} 个文件 → {out}")
    return {"ok": True, "dir": str(out), "copied": 0, "removed": 0,
            "ai": {"count": ai["count"], "seg_count": ai["seg_count"],
                   "custom_count": ai["custom_count"]},
            "audio": {"count": au["count"]},
            "total": round(float(ai.get("total") or 0) + float(au.get("total") or 0), 2),
            "missing": (ai.get("missing") or []) + (au.get("missing") or []),
            "errors": []}


# ================================================================ 导入导出（工程 / 素材库 / 角色库）
# 打包与还原都在 portable.py，这里只做 HTTP 这层。分成两步：
#   1) POST 把 zip 先在服务端做出来 —— 能拿到条数、体积、缺了哪些素材，前端好回显；
#   2) GET 再从 data/exports 取文件 —— 让浏览器直接落盘，几百兆的包不进内存。
def _bundle_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except portable.BundleError as e:
        raise HTTPException(400, str(e))
    except zipfile.BadZipFile:
        raise HTTPException(400, "这不是一个 zip 包，或者下载时没下完")
    except FileNotFoundError as e:
        raise HTTPException(404, f"文件不在了：{e.filename or e}")
    except OSError as e:
        raise HTTPException(500, f"读写失败：{e}")


def _mb(n: int | float) -> float:
    return round(float(n or 0) / 1048576, 1)


def _with_paths(res: dict) -> dict:
    """补上包的绝对路径。

    前端完成卡片要显示「到底存哪了」，光有文件名不够 —— 用户点完导出，
    想知道的是「我上哪找这个 zip」，不是「下载到浏览器的下载文件夹」。
    """
    p = portable.EXPORT_DIR / res["file"]
    res["dir"] = str(portable.EXPORT_DIR)
    res["path"] = str(p)
    return res


def _export_payload(kind: str, payload: dict) -> dict:
    """真正干活：调 portable 打包，组装前端要的那几个字段。

    同步接口和后台任务都走这里，避免「两个入口两套逻辑，改一处漏一处」。
    出错抛 ValueError（后台线程里不能抛 HTTPException）。
    """
    payload = payload or {}
    if kind == "project":
        sid = (payload.get("sid") or "").strip()
        if not sid:
            raise ValueError("缺工程 id")
        dest, info = _bundle_call(portable.export_project, sid,
                                  bool(payload.get("media", True)))
        log_event("export", f"工程 {sid} → {dest.name}"
                            f"（{info['clips']} 条素材 / {_mb(info['bytes'])} MB）")
        return _with_paths({"file": dest.name, "url": "/api/exports/" + quote(dest.name),
                "title": info.get("title") or "", "clips": info["clips"],
                "audio": info["audio"], "missing": info.get("missing") or [],
                "bytes": info["bytes"], "mb": _mb(info["bytes"])})

    if kind == "library":
        ids = portable._ids(payload.get("clip_ids"))
        dest, info = _bundle_call(portable.export_library,
                                  bool(payload.get("media", True)),
                                  (payload.get("category_id") or "").strip(),
                                  ids)
        what = f"选中 {info.get('picked')} 条" if ids else "整库"
        log_event("export", f"素材库（{what}）→ {dest.name}"
                            f"（{info.get('clips')} 条片段 / {_mb(info['bytes'])} MB）")
        return _with_paths({"file": dest.name, "url": "/api/exports/" + quote(dest.name),
                "bytes": info.get("bytes") or 0, "mb": _mb(info.get("bytes") or 0),
                **{k: v for k, v in info.items() if k not in ("bytes",)}})

    if kind == "ai-library":
        ids = portable._ids(payload.get("clip_ids"))
        dest, info = _bundle_call(portable.export_ai_library,
                                  (payload.get("category_id") or "").strip(),
                                  (payload.get("sub") or "").strip(),
                                  ids)
        what = f"选中 {info.get('picked')} 条" if ids else "整库"
        log_event("export", f"ai库（{what}）→ {dest.name}"
                            f"（{info['clips']} 条 / {_mb(info['bytes'])} MB）")
        return _with_paths({"file": dest.name, "url": "/api/exports/" + quote(dest.name),
                **info, "mb": _mb(info["bytes"])})

    if kind == "characters":
        ids = portable._ids(payload.get("char_ids"))
        dest, info = _bundle_call(portable.export_characters, ids)
        what = f"选中 {info.get('picked')} 个" if ids else "全部"
        log_event("export", f"角色库（{what}）→ {dest.name}"
                            f"（{info['characters']} 个角色 / {_mb(info['bytes'])} MB）")
        return _with_paths({"file": dest.name, "url": "/api/exports/" + quote(dest.name),
                "characters": info["characters"], "files": info["files"],
                "bytes": info["bytes"], "mb": _mb(info["bytes"]),
                "picked": info.get("picked") or 0})

    raise ValueError(f"不认识的导出类型：{kind}")


# ---------------------------------------------------------------- 后台导出任务
# 为什么要有这个：1GB 的素材库包在前端是一个 await fetch 等十几秒，页面只有转圈，
# 用户看不到「在打包什么、打了多少」，会以为卡死。改成后台任务 + 轮询：
# 任务线程里 portable._put 每写一个文件就回调一次，进度能显示到「已打包 812 MB」。
_EXPORT_TASKS: dict = {}
_EXPORT_LOCK = threading.Lock()
_EXPORT_KINDS = ("project", "library", "ai-library", "characters")


@app.post("/api/export-task/{kind}")
def start_export_task(kind: str, payload: dict = Body(default={}) or {}):
    if kind not in _EXPORT_KINDS:
        raise HTTPException(404, f"不认识的导出类型：{kind}")
    tid = uuid.uuid4().hex[:10]
    t0 = time.time()
    with _EXPORT_LOCK:
        # 顺手把超过 1 小时的旧任务丢掉，别让这个字典无限长
        for k in [k for k, v in _EXPORT_TASKS.items() if t0 - v["t0"] > 3600]:
            _EXPORT_TASKS.pop(k, None)
        state = {"task": tid, "kind": kind, "state": "running", "t0": t0,
                 "bytes": 0, "files": 0, "note": "", "result": None, "error": ""}
        _EXPORT_TASKS[tid] = state

    def cb(nbytes: int, arc: str) -> None:
        state["bytes"] += nbytes
        state["files"] += 1
        state["note"] = arc

    def work() -> None:
        portable.set_progress(cb)       # thread-local，不会和别的导出串
        try:
            state["result"] = _export_payload(kind, payload)
            state["state"] = "done"
        except Exception as e:          # noqa: BLE001
            # _bundle_call 抛的是 HTTPException，detail 才是给人看的那句话
            detail = getattr(e, "detail", None) or str(e) or e.__class__.__name__
            state["state"] = "error"
            state["error"] = str(detail)
            log_event("export", f"{kind} 导出失败：{state['error']}")
        finally:
            portable.set_progress(None)

    threading.Thread(target=work, daemon=True, name=f"export-{kind}").start()
    return {"task": tid, "kind": kind}


@app.get("/api/export-task/{tid}")
def get_export_task(tid: str):
    with _EXPORT_LOCK:
        st = _EXPORT_TASKS.get(tid)
        if not st:
            raise HTTPException(404, "任务不在了（服务重启过？重新导一次）")
        snap = dict(st)
    snap["elapsed"] = round(time.time() - snap.pop("t0"), 1)
    snap["mb"] = _mb(snap.pop("bytes"))
    return snap


def _reveal_in_explorer(target: Path, folder: Path) -> None:
    """在资源管理器里打开 folder；target 存在就顺手选中它。

    为什么不用 `explorer /select,"路径"`：subprocess 用 list 传参时会把整个
    `/select,"C:\\a b\\x.zip"` 再包一层引号，explorer 收到的是带字面引号的
    命令行，解析失败就退回「快速访问」—— 用户看到的现象就是「点了打开文件夹，
    弹出来的根本不是导出目录」。SHOpenFolderAndSelectItems 是资源管理器自己
    用的接口，不经过命令行解析，路径带空格、逗号、中文都稳。
    """
    if os.name != "nt":
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.Popen([opener, str(folder)])
        return
    inited = False
    try:
        import ctypes
        from ctypes import wintypes

        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        ole32.CoInitializeEx.restype = ctypes.c_long
        # SHOpenFolderAndSelectItems 是 COM 接口。没初始化 COM 时它返回
        # 0x800401F0（CO_E_NOTINITIALIZED），代码只好退回「只开目录、不选中」。
        hr = ole32.CoInitializeEx(None, 2)     # COINIT_APARTMENTTHREADED
        inited = hr in (0, 1)                  # S_OK / S_FALSE（本线程已初始化过）
        if inited:
            # 64 位下必须写明签名，否则 pidl 指针会被当 32 位整数截断
            shell32.SHParseDisplayName.argtypes = [
                wintypes.LPCWSTR, ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p), wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD)]
            shell32.SHParseDisplayName.restype = ctypes.c_long
            shell32.SHOpenFolderAndSelectItems.argtypes = [
                ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, wintypes.DWORD]
            shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
            if target.is_file():
                pidl = ctypes.c_void_p()
                if shell32.SHParseDisplayName(str(target), None,
                                              ctypes.byref(pidl), 0, None) == 0 and pidl:
                    ok = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0) == 0
                    ole32.CoTaskMemFree(pidl)
                    if ok:
                        return
    except Exception:                      # noqa: BLE001 —— 选中失败退回「只开目录」
        pass
    finally:
        if inited:
            try:
                ole32.CoUninitialize()     # 线程池会复用线程，配平一下
            except Exception:              # noqa: BLE001
                pass
    os.startfile(str(folder))              # noqa: S606 —— 本机工具


@app.post("/api/exports/open")
def open_exports_dir(body: dict = Body(default={}) or {}):
    """在资源管理器里打开导出目录，能定位就直接选中那个 zip。"""
    name = Path(str(body.get("file") or "")).name
    d = portable.EXPORT_DIR
    d.mkdir(parents=True, exist_ok=True)
    p = (d / name) if name else d
    try:
        _reveal_in_explorer(p, d)
    except OSError as e:
        raise HTTPException(400, f"打不开：{e}")
    return {"ok": True, "dir": str(d), "path": str(p)}


@app.post("/api/export/project")
def export_project_bundle(payload: dict = Body(...)):
    """打包一个工程：doc + 它引用到的片段 + 配音。"""
    try:
        return _export_payload("project", payload)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/export/library")
def export_library_bundle(payload: dict = Body(default={}) or {}):
    """打包素材库：原片 + 片段 + 元数据（标签、品类一起带上）。"""
    return _export_payload("library", payload)


@app.post("/api/export/ai-library")
def export_ai_library_bundle(payload: dict = Body(default={}) or {}):
    """打包 ai库：mp4 + 小类型 + 标签 + 备注（口播原文）。

    选着某个品类 / 某个小类型时只导这一块，方便只把藕粉的口播片带走。
    """
    return _export_payload("ai-library", payload)


@app.post("/api/export/characters")
def export_characters_bundle(payload: dict = Body(default={}) or {}):
    """打包角色库：角色 + 声纹 / 情绪音频 / 参考图 / 剧照。

    传 char_ids 只导选中的那几个角色。
    """
    return _export_payload("characters", payload)


@app.get("/api/exports/{name}")
def download_bundle(name: str):
    safe = Path(name).name                      # 只认文件名，挡住 ../ 这类
    p = portable.EXPORT_DIR / safe
    if not p.is_file():
        raise HTTPException(404, "导出文件不存在（可能已过期清理，重新导一次）")
    return FileResponse(p, filename=safe, media_type="application/zip")


def _take_upload(file: UploadFile) -> Path:
    """把上传的 zip 落到 data/uploads，交给 portable 处理。"""
    UPLOADS.mkdir(parents=True, exist_ok=True)
    name = Path(file.filename or "bundle.zip").name
    if not name.lower().endswith(".zip"):
        raise HTTPException(400, "只支持 .zip 包")
    dest = UPLOADS / f"import-{uuid.uuid4().hex[:8]}_{name}"
    with dest.open("wb") as fh:
        shutil.copyfileobj(file.file, fh, 1024 * 1024)
    return dest


@app.post("/api/import/project")
def import_project_bundle(file: UploadFile = File(...)):
    tmp = _take_upload(file)
    try:
        info = _bundle_call(portable.import_project, tmp)
    finally:
        tmp.unlink(missing_ok=True)
    # 导入进来的工程也把目录建齐、文案写出来，别等第一次导出
    row = store.get_storyboard(info.get("sid") or "") if info.get("sid") else None
    if row:
        try:
            _write_project_folder(info["sid"], row["doc"])
        except (OSError, ValueError):
            pass
    log_event("import", f"工程 {info['sid']}「{info['title']}」"
                        f"（{info['clips']} 条素材 / 缺 {info['missing_clips']}）")
    return info


@app.post("/api/import/library")
def import_library_bundle(file: UploadFile = File(...)):
    tmp = _take_upload(file)
    try:
        info = _bundle_call(portable.import_library, tmp)
    finally:
        tmp.unlink(missing_ok=True)
    # 包里只有视频：帧图要重抽，片段 mp4 也要按时间码切出来（整库包不带片段）
    ids = info.pop("clip_ids", []) or []
    _after_library_import(ids)
    log_event("import", f"素材库导入：新增原片 {info.get('sources')} / 片段 {info.get('clips')}"
                        f"，跳过重复原片 {info.get('sources_skipped')}"
                        f"，待补帧图 {len(ids)}")
    return info


@app.post("/api/import/ai-library")
def import_ai_library_bundle(file: UploadFile = File(...)):
    tmp = _take_upload(file)
    try:
        info = _bundle_call(portable.import_ai_library, tmp)
    finally:
        tmp.unlink(missing_ok=True)
    # 导入的片子也要有封面/帧图，不然卡片一片空白；串行补，不挡返回
    ids = info.pop("clip_ids", []) or []
    if ids:
        threading.Thread(target=_extract_many, args=(ids,), daemon=True,
                         name="import-frames").start()
    log_event("import", f"ai库导入：新增 {info['clips']}，跳过重复 {info['skipped']}，"
                        f"缺文件 {info['missing']}")
    return info


@app.post("/api/import/characters")
def import_characters_bundle(file: UploadFile = File(...)):
    tmp = _take_upload(file)
    try:
        info = _bundle_call(portable.import_characters, tmp)
    finally:
        tmp.unlink(missing_ok=True)
    log_event("import", f"角色库导入：{info.get('characters')} 个角色")
    return info


# ---------------- 导入：先预览，确认后才落盘
# 大包（素材库能到 1GB）只上传一次：stage 落到 data/uploads/stage-<token>.zip，
# 预览和提交都认这个文件，提交或取消后立刻删掉，不留垃圾。
IMPORT_KINDS = {
    "library": portable.KIND_LIBRARY,
    "ai-library": portable.KIND_AI_LIBRARY,
    "characters": portable.KIND_CHARS,
}


def _stage_path(token: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{12}", token or ""):
        raise HTTPException(400, "包标识不对，重新选一次文件")
    p = UPLOADS / f"stage-{token}.zip"
    if not p.is_file():
        raise HTTPException(404, "这个包已经过期了（或已经导过），重新选一次文件")
    return p


def _sweep_stage() -> None:
    """清掉一小时前没人确认的暂存包，别让 data/uploads 被堆满。"""
    for p in UPLOADS.glob("stage-*.zip"):
        try:
            if time.time() - p.stat().st_mtime > 3600:
                p.unlink()
        except OSError:
            pass


@app.post("/api/import/{kind}/stage")
def stage_import(kind: str, file: UploadFile = File(...)):
    """收包 + 算预览：会新建哪些品类、每个品类加几条。不写库。"""
    if kind not in IMPORT_KINDS:
        raise HTTPException(404, "这种包不支持预览导入")
    name = Path(file.filename or "bundle.zip").name
    if not name.lower().endswith(".zip"):
        raise HTTPException(400, "只支持 .zip 包")
    UPLOADS.mkdir(parents=True, exist_ok=True)
    _sweep_stage()
    token = uuid.uuid4().hex[:12]
    dest = UPLOADS / f"stage-{token}.zip"
    with dest.open("wb") as fh:
        shutil.copyfileobj(file.file, fh, 1024 * 1024)
    try:
        info = _bundle_call(portable.preview_bundle, IMPORT_KINDS[kind], dest)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    info.update({"token": token, "name": name, "bytes": dest.stat().st_size})
    return info


@app.post("/api/import/{kind}/commit")
def commit_import(kind: str, body: dict = Body(default={}) or {}):
    """用户在预览里点了确认，才真正写库。"""
    if kind not in IMPORT_KINDS:
        raise HTTPException(404, "这种包不支持导入")
    dest = _stage_path(str(body.get("token") or ""))
    fn = {"library": portable.import_library,
          "ai-library": portable.import_ai_library,
          "characters": portable.import_characters}[kind]
    try:
        info = _bundle_call(fn, dest)
    finally:
        dest.unlink(missing_ok=True)

    if kind == "ai-library":
        ids = info.pop("clip_ids", []) or []
        if ids:
            threading.Thread(target=_extract_many, args=(ids,), daemon=True,
                             name="import-frames").start()
        log_event("import", f"ai库导入：新增 {info.get('clips')}，"
                            f"跳过重复 {info.get('skipped')}，缺文件 {info.get('missing')}")
    elif kind == "library":
        ids = info.pop("clip_ids", []) or []
        _after_library_import(ids)
        log_event("import", f"素材库导入：新增原片 {info.get('sources')} / "
                            f"片段 {info.get('clips')}，"
                            f"跳过重复原片 {info.get('sources_skipped')}，"
                            f"待补帧图 {len(ids)}")
    else:
        log_event("import", f"角色库导入：{info.get('characters')} 个角色")
    return info


@app.post("/api/import/{kind}/cancel")
def cancel_import(kind: str, body: dict = Body(default={}) or {}):
    """用户点了取消：把暂存包删掉，什么都不写。"""
    try:
        _stage_path(str(body.get("token") or "")).unlink(missing_ok=True)
    except HTTPException:
        pass                      # 已经过期删了也算取消成功
    return {"ok": True}


if __name__ == "__main__":
    cfg = load_config()
    port = int(cfg.get("port") or 8787)
    print(f"\n  打开浏览器访问  http://127.0.0.1:{port}\n")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
