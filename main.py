"""桌面启动入口：打包后双击 exe 走这里。

它只干三件事，别往里加业务逻辑：

1. **单实例**：端口上已经有一份在跑，就只把窗口指过去，不再起第二份服务。
   以前双击两次会有两个进程抢 8787，第二个直接崩在 bind 上。
2. **后台线程跑 uvicorn**，等 /api/config 真通了才弹窗口。数据库初始化、
   ai库搬家、备注回填这些要几秒，先弹个白窗只会让人以为卡死。
3. **窗口三层降级**：pywebview（系统自带 WebView2）→ Edge 的 --app 无地址栏
   模式 → 默认浏览器。哪一层能用就用哪层，不让对方因为缺个运行时打不开。

窗口关闭即退出，uvicorn 是 daemon 线程，随之回收。

两种启动方式：

  · 双击 exe（默认）—— 弹桌面窗口，窗口关了程序就退。
  · 双击「网页版.bat」或 exe --browser —— **不开桌面窗口**，交给系统默认
    浏览器，有地址栏、能装插件、能多标签，窗口关了服务继续跑。
    要停服务用「停止服务.bat」（POST /api/shutdown），别去任务管理器猜。
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import webbrowser

from paths import ROOT, is_frozen

from pathlib import Path

APP_NAME = "藕粉视频流水线"
WIN_W, WIN_H = 1500, 940


# ------------------------------------------------------------------ 日志
def _log(msg: str) -> None:
    try:
        d = ROOT / "logs"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "desktop.log", "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def _redirect_io() -> None:
    """无控制台模式下 stdout/stderr 是 None，uvicorn 的日志会直接丢。

    重定向到 logs/app.log，出问题时对方能把文件发过来。
    """
    if not is_frozen():
        return
    try:
        d = ROOT / "logs"
        d.mkdir(parents=True, exist_ok=True)
        f = open(d / "app.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = f
        sys.stderr = f
    except Exception:
        pass


def _alert(text: str, icon: int = 0x10) -> None:
    _log(text)
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, icon)
    except Exception:
        pass


# ------------------------------------------------------------------ 端口
def _listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _free_to_bind(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _wait_ready(port: int, limit: float) -> bool:
    import urllib.request
    url = f"http://127.0.0.1:{port}/api/config"
    deadline = time.time() + limit
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if getattr(r, "status", 200) == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.35)
    return False


def _peek_version(port: int) -> dict:
    """问一下端口上那份服务是谁、什么版本。

    用来分辨「已经在跑的这份」到底是不是自己（同一个程序目录）。
    """
    import json
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/version", timeout=2) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return {}


# ------------------------------------------------------------------ 服务
def _serve(port: int) -> None:
    try:
        import uvicorn
        from app import app, shutdown_event

        server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=port,
            log_level="info", access_log=False,
            timeout_graceful_shutdown=2,
        ))

        def _watch():
            # /api/shutdown 置位后优雅退出：浏览器模式下没有窗口可关，
            # 这是唯一能正常收尾的路径。
            shutdown_event().wait()
            _log("收到 /api/shutdown，停止服务")
            server.should_exit = True

        threading.Thread(target=_watch, daemon=True, name="shutdown-watch").start()
        server.run()
    except Exception:
        _log("uvicorn 异常：\n" + traceback.format_exc())


# ------------------------------------------------------------------ 窗口
def _edge_exe() -> str:
    for c in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"):
        if os.path.exists(c):
            return c
    import shutil
    return shutil.which("msedge") or ""


def _open_edge(url: str) -> bool:
    exe = _edge_exe()
    if not exe:
        return False
    # 必须用独立 profile：否则 Edge 会把参数转交给已经在跑的实例，
    # 我们拿到的进程立刻退出 —— 窗口还开着，程序却以为结束了
    profile = ROOT / "data" / "edge-profile"
    try:
        profile.mkdir(parents=True, exist_ok=True)
        p = subprocess.Popen([exe, f"--app={url}",
                              f"--user-data-dir={profile}",
                              f"--window-size={WIN_W},{WIN_H}",
                              "--no-first-run", "--no-default-browser-check"])
        p.wait()
        return True
    except Exception:
        _log("Edge 应用模式失败：\n" + traceback.format_exc())
        return False


def _open_window(url: str) -> None:
    # 自动化测试 / 想当后台服务跑时用：OUFEN_NO_WINDOW=1 只起服务不弹窗
    if os.environ.get("OUFEN_NO_WINDOW") == "1":
        _log("OUFEN_NO_WINDOW=1，只跑服务不弹窗")
        _wait_for_shutdown()
        return

    try:
        import webview
        # text_select 必须显式给 True。pywebview 6 的默认值是 False，它会给
        # body 塞一条 user-select: none，整页文字就选不中、光标永远是箭头
        # （用户反馈「鼠标选不了字、复制不了」就是这个）。
        webview.create_window(APP_NAME, url, width=WIN_W, height=WIN_H,
                              min_size=(1080, 680), confirm_close=False,
                              text_select=True)
        # 右键菜单、Ctrl+C/V/A 这些浏览器加速键在 pywebview 里跟 debug 绑死
        # （edgechromium.py: AreDefaultContextMenusEnabled/AreBrowserAcceleratorKeysEnabled
        # = debug）。所以只能开 debug 才有「右键→复制」；但把自动弹 DevTools
        # 关掉，用户不按 F12 就看不到面板，界面上没有差别。
        webview.settings['OPEN_DEVTOOLS_IN_DEBUG'] = False
        webview.start(debug=True)
        return
    except Exception:
        _log("pywebview 起不来，退到 Edge 应用模式：\n" + traceback.format_exc())

    if _open_edge(url):
        return

    webbrowser.open(url)
    _log("退到默认浏览器；服务保持运行，关掉浏览器后请再双击一次图标（会复用同一份服务）")
    _wait_for_shutdown()


# ------------------------------------------------------------------ 常驻
def _wait_for_shutdown() -> None:
    """等 /api/shutdown，置位就返回，让 main() 正常收尾退出。

    这里等的必须是 app 里那个真事件。早期版本等的是临时 new 出来的 Event，
    永远没人 set：端口早就释放了、「停止服务.bat」也提示成功，进程却一直挂着
    （实测挂过 28 小时），任务管理器里留一个不占端口的僵尸。
    """
    try:
        from app import shutdown_event
        shutdown_event().wait()
    except Exception:
        _log("拿不到 shutdown 事件，退成永久等待：\n" + traceback.format_exc())
        threading.Event().wait()
    _log("收到退出请求，进程结束")


# ------------------------------------------------------------------ 网页版
def _browser_mode() -> bool:
    """要不要走「网页版」：--browser 参数，或 网页版.bat 设的 OUFEN_BROWSER=1。"""
    return "--browser" in sys.argv[1:] or os.environ.get("OUFEN_BROWSER") == "1"


def _open_browser(url: str) -> None:
    """用系统默认浏览器打开，然后常驻等 /api/shutdown。

    为什么不直接用 pywebview：WebView2 里下载容易被拦成 .tmp、装不了插件、
    没有多标签，遇到「点下载没反应」这种问题也难排查。普通浏览器更像在用一个
    网页系统，用户按 Ctrl+D 收藏、开多个标签对照都行。
    """
    try:
        webbrowser.open(url)
        _log(f"浏览器模式：已交给默认浏览器 {url}")
    except Exception:
        _log("打开默认浏览器失败：\n" + traceback.format_exc())
        _alert(f"没能自动打开浏览器。\n\n手动在浏览器里打开：\n{url}\n\n"
               f"（服务已经在跑，这个窗口可以留着）", icon=0x30)
    _log("服务常驻中；停止请双击「停止服务.bat」，或关掉这个进程")
    _wait_for_shutdown()


# ------------------------------------------------------------------ 入口
def main() -> int:
    _redirect_io()
    _log("=" * 56)
    _log(f"启动  ROOT={ROOT}  frozen={is_frozen()}")

    try:
        from app import load_config
        port = int(load_config().get("port") or 8787)
    except Exception:
        port = 8787
        _log("读配置失败，用默认端口：\n" + traceback.format_exc())

    url = f"http://127.0.0.1:{port}/"
    want_browser = _browser_mode()

    if _listening(port):
        # 端口上有人，不等于「就是自己」。源码调试版、装在别处的旧版本都会占
        # 这个端口，直接复用会让用户以为「我双击的这个程序就是那版本」——
        # 绿色版明明 1.0.3，页面却显示 1.0.2，就是这个坑。
        info = _peek_version(port)
        other = Path(str(info.get("app_dir") or "")).resolve() if info.get("app_dir") else None
        if other and other != ROOT.resolve():
            msg = (
                f"端口 {port} 上已经跑着另一份「{APP_NAME}」：\n\n"
                f"    版本：{info.get('full') or '未知'}\n"
                f"    目录：{other}\n\n"
                f"现在打开（或即将打开）的窗口是那一份，不是：\n{ROOT}\n\n"
                f"想用这一份：先关掉那边（窗口关掉，或任务管理器结束它），\n"
                f"再双击这里的图标。"
            )
            if want_browser:
                # 浏览器模式下别弹模态框：用户只是想开个页面，
                # 把情况写进日志就够了，浏览器照样指过去
                _log(msg)
            else:
                _alert(msg, icon=0x30)                  # 感叹号，不是错误叉
        else:
            _log(f"{port} 已有一份在跑（同一个目录），复用，不再起服务")
        if want_browser:
            webbrowser.open(url)
            _log(f"浏览器模式：复用已在跑的服务，打开 {url}")
            return 0
        _open_window(url)
        return 0

    if not _free_to_bind(port):
        _alert(f"端口 {port} 被别的程序占用了。\n\n"
               f"改法：打开程序目录下的 config/app.json，把 port 改成别的数字，再启动。")
        return 2

    threading.Thread(target=_serve, args=(port,), daemon=True, name="serve").start()

    if not _wait_ready(port, 120):
        _alert("后台服务没能在两分钟内启动。\n\n详情见程序目录下的 logs/app.log。")
        return 3

    _log(f"服务就绪 {url}")

    if want_browser:
        _open_browser(url)                 # 内部常驻，等 /api/shutdown
        _log("浏览器模式退出")
        return 0

    _open_window(url)
    _log("窗口关闭，退出")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        pass
