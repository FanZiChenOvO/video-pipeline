"""晨羽智云开放接口客户端。

只封装本项目用到的接口，保持薄。所有错误统一抛 ChenyuError，
带上平台返回的 msg 和执行引擎的 detail，方便在网页上直接显示。
"""
from __future__ import annotations

import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import requests

from paths import ROOT            # exe 同级，见 paths.py
ENV_FILE = ROOT / "config" / "api.env"

# 晨羽智云开放接口的默认地址。写在代码里，api.env 里不写也能用 ——
# 打包时不会带 api.env（里面有别人的 Key），如果地址只存在那个文件里，
# 换台电脑一装就会报「缺少接口地址」。设置页会把这个值直接显示出来。
DEFAULT_BASE_URL = "https://www.chenyu.cn/api/open/v2"

TERMINAL = {"succeeded", "failed", "cancelled"}

_ISO_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(\.\d+)?(.*)$")


def iso_epoch(s: str | None) -> float | None:
    """平台时间串 → epoch 秒。能吃掉纳秒精度（...987007526Z）。

    datetime.fromisoformat 只认最多 6 位小数，直接喂纳秒会炸，先截断。
    """
    if not s:
        return None
    m = _ISO_RE.match(str(s).strip())
    if not m:
        return None
    frac = (m.group(2) or "")
    if len(frac) > 7:                      # 含小数点，留 .123456
        frac = frac[:7]
    tail = (m.group(3) or "").replace("Z", "+00:00") or "+00:00"
    try:
        return datetime.fromisoformat(m.group(1) + frac + tail).timestamp()
    except ValueError:
        return None


class Cancelled(Exception):
    """本地取消：平台那边可能还在跑，但我们不再等了。"""


class ChenyuError(Exception):
    def __init__(self, msg: str, detail: str = "", code: Any = None):
        self.msg = msg
        self.detail = detail
        self.code = code
        super().__init__(f"{msg}{(' | ' + detail) if detail else ''}")


def read_env(path: Path = ENV_FILE) -> dict:
    """读 config/api.env 成字典。文件不存在返回空字典。"""
    out: dict = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def write_env(updates: dict, path: Path = ENV_FILE, remove=()) -> None:
    """把键值合并写回 api.env，保留原有注释和其他键的顺序。

    remove 里列的键会从文件里删掉（用于「清空接口地址 = 退回内置默认」）。
    """
    updates = {k: str(v) for k, v in updates.items() if v is not None}
    remove = {str(k) for k in remove} - set(updates)
    if not updates and not remove:
        return
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    done: set[str] = set()
    out: list[str] = []
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in remove:
                continue
            if k in updates:
                out.append(f"{k}={updates[k]}")
                done.add(k)
                continue
        out.append(line)
    for k, v in updates.items():
        if k not in done:
            out.append(f"{k}={v}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    # 同步当前进程，供本次运行直接使用
    os.environ.update(updates)
    for k in remove:
        os.environ.pop(k, None)


def load_env(path: Path = ENV_FILE) -> None:
    """兼容旧调用：把 api.env 读进环境变量，已存在的变量不覆盖。"""
    for k, v in read_env(path).items():
        os.environ.setdefault(k, v)


def current_base_url(path: Path = ENV_FILE) -> str:
    """当前生效的接口地址：api.env > 环境变量 > 内置默认，永远有值。"""
    saved = read_env(path)
    base = (saved.get("CHENYU_BASE_URL")
            or os.environ.get("CHENYU_BASE_URL", "")
            or DEFAULT_BASE_URL)
    return base.strip().rstrip("/")


def mask_key(key: str) -> str:
    """只露头和尾，中间打点。"""
    if not key:
        return ""
    if len(key) <= 12:
        return "*" * len(key)
    return f"{key[:6]}…{key[-4:]}"


class ChenyuClient:
    def __init__(self, api_key: str | None = None, base_url: str | None = None):
        saved = read_env()
        # 优先级：显式传参 > api.env 文件 > 进程环境变量 > 内置默认地址
        self.api_key = (api_key or saved.get("CHENYU_API_KEY")
                        or os.environ.get("CHENYU_API_KEY", ""))
        self.base_url = (base_url or saved.get("CHENYU_BASE_URL")
                         or os.environ.get("CHENYU_BASE_URL", "")
                         or DEFAULT_BASE_URL).rstrip("/")
        if not self.api_key:
            raise ChenyuError("缺少 API Key", "请检查 config/api.env")
        if not self.base_url:
            raise ChenyuError("缺少接口地址", "请检查 config/api.env")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        })

    # ---------- 底层 ----------
    def _call(self, method: str, path: str, *, params=None, json_body=None,
              timeout: int = 60) -> dict:
        url = f"{self.base_url}{path}"
        try:
            resp = self.session.request(method, url, params=params,
                                        json=json_body, timeout=timeout)
        except requests.Timeout:
            raise ChenyuError("请求超时", f"{method} {path}")
        except requests.RequestException as e:
            raise ChenyuError("网络请求失败", str(e))

        try:
            body = resp.json()
        except ValueError:
            raise ChenyuError(f"返回的不是 JSON（HTTP {resp.status_code}）",
                              resp.text[:300])

        if body.get("code") != 0:
            err = (body.get("data") or {}).get("error") or {}
            raise ChenyuError(body.get("msg") or "接口返回失败",
                              err.get("detail", ""), body.get("code"))
        return body.get("data") or {}

    # ---------- 工作流 ----------
    def list_workflows(self, keyword: str = "", tag: str = "", page: int = 1,
                       page_size: int = 20, sort: str = "latest") -> dict:
        params = {"page": page, "page_size": page_size, "sort": sort}
        if keyword:
            params["keyword"] = keyword
        if tag:
            params["tag"] = tag
        return self._call("GET", "/workflow/market/list", params=params)

    def get_workflow(self, workflow_id: str) -> dict:
        return self._call("GET", "/workflow/market/info",
                          params={"workflow_id": workflow_id})

    def list_runs(self, page: int = 1, page_size: int = 20) -> dict:
        return self._call("GET", "/workflow/run/list",
                          params={"page": page, "page_size": page_size})

    # ---------- 账户 ----------
    def balance(self) -> dict:
        return self._call("GET", "/balance/info", timeout=20)

    # ---------- 资源上传 ----------
    def upload_asset(self, file_path: str | Path, media_type: str,
                     purpose: str = "temp_input") -> str:
        """上传本地文件，返回 asset://xxx 完整串。media_type: image/video/audio/file"""
        return self.upload_asset_meta(file_path, media_type, purpose)["uri"]

    def upload_asset_meta(self, file_path: str | Path, media_type: str,
                          purpose: str = "temp_input") -> dict:
        """同上，但把平台给的有效期一起带回来。

        temp_input 的资源只活 48 小时（返回里的 expires_at），
        调用方必须把它存下来，别拿过期地址反复复用。
        """
        path = Path(file_path)
        if not path.exists():
            raise ChenyuError("文件不存在", str(path))
        url = f"{self.base_url}/assets"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        try:
            with path.open("rb") as fh:
                resp = requests.post(
                    url, headers=headers,
                    files={"file": (path.name, fh)},
                    data={"media_type": media_type, "purpose": purpose},
                    timeout=600,
                )
        except requests.RequestException as e:
            raise ChenyuError("上传失败", str(e))

        try:
            body = resp.json()
        except ValueError:
            raise ChenyuError(f"上传返回非 JSON（HTTP {resp.status_code}）",
                              resp.text[:300])
        if body.get("code") != 0:
            raise ChenyuError(body.get("msg") or "上传失败",
                              str(body.get("data"))[:300])

        data = body.get("data") or {}
        uri = data.get("asset_uri") or data.get("uri")
        if not uri and data.get("asset_id"):
            uri = f"asset://{data['asset_id']}"
        if not uri:
            raise ChenyuError("上传成功但没拿到 asset_uri", str(data)[:300])
        exp = iso_epoch(data.get("expires_at"))
        if exp is None:
            # 平台没给有效期就当 48 小时（temp_input 的实测值），
            # 有个保守的上限总比无条件复用强。
            exp = time.time() + 48 * 3600
        return {"uri": uri, "asset_id": data.get("asset_id"),
                "expires_at": exp, "expires_at_raw": data.get("expires_at"),
                "purpose": data.get("purpose"), "persistent": data.get("persistent")}

    # ---------- 运行 ----------
    def submit_run(self, workflow_id: str, revision_id: str, inputs: dict,
                   idempotency_key: str | None = None,
                   accept_external_cost_risk: bool = False) -> dict:
        payload = {
            "workflow_id": workflow_id,
            "inputs": inputs,
            "idempotency_key": idempotency_key or uuid.uuid4().hex,
        }
        if revision_id:
            payload["revision_id"] = revision_id
        if accept_external_cost_risk:
            payload["accept_external_cost_risk"] = True
        return self._call("POST", "/workflow/run/submit", json_body=payload)

    def get_run(self, run_order_id: str) -> dict:
        return self._call("GET", "/workflow/run/info",
                          params={"run_order_id": run_order_id})

    def get_execution(self, run_order_id: str) -> dict:
        return self._call("GET", "/workflow/run/execution",
                          params={"run_order_id": run_order_id})

    def progress_of(self, run_order_id: str) -> dict:
        """把执行进度压成前端要的几项。查不到就返回空，不让轮询被打断。"""
        try:
            e = self.get_execution(run_order_id)
        except ChenyuError:
            return {}
        q = e.get("queue_info") or {}
        snap = e.get("progress_snapshot") or {}
        return {
            "percent": int(e.get("progress_percent") or 0),
            "phase": e.get("phase") or e.get("status") or "",
            "can_cancel": bool(e.get("can_cancel")),
            "queue_pos": q.get("position"),
            "eta_sec": q.get("estimated_wait_sec"),
            "nodes_done": snap.get("completed_node_count"),
            "nodes_total": snap.get("total_runnable_nodes"),
        }

    def cancel_run(self, run_order_id: str, token: str) -> dict:
        """取消已提交的运行。走控制台私有接口，必须带登录 token。

        开放 API（/api/open/v2）没有取消能力，探测 /workflow/run/cancel 是 404。
        控制台前端用的 /api/workflow/runs/cancel 存在，但要 cookie/localStorage
        里的 token，API Key 调不动（会返回「无权进行此操作，提供的token不正确」）。
        """
        token = (token or "").strip()
        if not token:
            raise ChenyuError("缺少控制台 token",
                              "在控制台 F12 → Application → Local Storage 里取 token 填到设置页")
        url = "https://www.chenyu.cn/api/workflow/runs/cancel"
        try:
            resp = requests.post(url, json={"run_order_id": run_order_id},
                                 headers={"token": token,
                                          "Content-Type": "application/json"},
                                 timeout=30)
        except requests.RequestException as e:
            raise ChenyuError("取消请求失败", str(e))
        try:
            body = resp.json()
        except ValueError:
            raise ChenyuError(f"取消接口返回非 JSON（HTTP {resp.status_code}）",
                              resp.text[:200])
        if body.get("code") != 0:
            raise ChenyuError(body.get("msg") or "取消失败", str(body.get("data"))[:200])
        return body.get("data") or {}

    def wait_run(self, run_order_id: str, interval: float = 3.0,
                 timeout: float = 1800.0,
                 on_tick: Callable[[dict], None] | None = None,
                 should_stop: Callable[[], bool] | None = None) -> dict:
        """轮询到终态。返回最后一次的 run/info 数据。

        should_stop 返回 True 时抛 Cancelled，用于「本地取消」——平台任务撤不回来，
        但我们不再等它、也不下载结果。
        """
        deadline = time.time() + timeout
        wait = interval
        last: dict = {}
        while time.time() < deadline:
            if should_stop and should_stop():
                raise Cancelled("已取消")
            last = self.get_run(run_order_id)
            status = (last.get("run_status") or "").lower()
            if on_tick:
                on_tick(last)
            if status in TERMINAL:
                return last
            time.sleep(wait)
            wait = min(wait * 1.4, 8.0)
        raise ChenyuError("轮询超时", f"{run_order_id} 仍未结束，最后状态 "
                                     f"{last.get('run_status')}")

    # ---------- 下载 ----------
    def download(self, url: str, dest: str | Path, timeout: int = 600) -> Path:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with requests.get(url, stream=True, timeout=timeout) as resp:
            resp.raise_for_status()
            with dest.open("wb") as fh:
                for chunk in resp.iter_content(1 << 16):
                    if chunk:
                        fh.write(chunk)
        return dest


_MAGIC = [
    (b"fLaC", "flac"),
    (b"RIFF", "wav"),
    (b"OggS", "ogg"),
    (b"ID3", "mp3"),
    (b"\xff\xfb", "mp3"),
    (b"\xff\xf3", "mp3"),
    (b"\xff\xf2", "mp3"),
]


def detect_audio_format(path: str | Path) -> str:
    """按文件头判断真实音频格式，不信扩展名。

    晨羽的工作流虽然叫 mp3，实际常返回 FLAC，扩展名会骗人。
    """
    try:
        head = Path(path).open("rb").read(16)
    except OSError:
        return "unknown"
    for magic, fmt in _MAGIC:
        if head.startswith(magic):
            return fmt
    if head[4:8] == b"ftyp":
        return "m4a"
    return "unknown"


def audio_duration(path: str | Path) -> float:
    """读音频时长（秒）。失败返回 0.0，不抛异常。

    用 BytesIO 让 mutagen 按内容嗅探，这样扩展名写错也能读出来。
    """
    try:
        from io import BytesIO
        from mutagen import File as MutagenFile
        data = Path(path).read_bytes()
        mf = MutagenFile(BytesIO(data))
        if mf is not None and mf.info and mf.info.length:
            return round(float(mf.info.length), 3)
    except Exception:
        pass
    return 0.0


def fix_audio_ext(path: str | Path) -> Path:
    """把扩展名改成真实格式。返回最终路径。"""
    p = Path(path)
    fmt = detect_audio_format(p)
    if fmt != "unknown" and p.suffix.lower().lstrip(".") != fmt:
        target = p.with_suffix("." + fmt)
        p.replace(target)
        return target
    return p
