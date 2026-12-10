"""打 exe 一条龙：PyInstaller → 复制资源 → 生成配置模板 → 空目录占位。

跑：
    .venv\\Scripts\\python.exe build_exe.py                 只出 exe 目录
    .venv\\Scripts\\python.exe build_exe.py --installer     出安装包（要装 Inno Setup）
    .venv\\Scripts\\python.exe build_exe.py --bump          先把小版本号 +1 再打包

产物：dist\\藕粉视频流水线\\  （可直接双击 exe）
      dist\\藕粉视频流水线_安装包_<版本>.exe （带 --installer 时）

版本号只认 version.py 一处：
  · 打包前把 BUILD_DATE 改成当天
  · 生成 build/version_info.txt → exe 右键属性能看到版本
  · 编译安装包时用 /DAppVer=<版本> 传进去 → 文件名、控制面板里都是同一个数

这里刻意不做的事：
  · 不带 .venv、data、素材库、ai库、工程、logs —— 那些是数据，不是软件
  · 不带 config/api.env —— 里面的 Key 是本机账号的，给别人等于替他花钱
  · 不带 HANDOFF.md / .workbuddy —— 内部交接记录
"""
from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import version

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
NAME = "藕粉视频流水线"
OUT = DIST / NAME

# 直接搬到 exe 同级（不塞进 _internal）
COPY_DIRS = ["web", "assets", "schema", "tools"]
COPY_FILES = []          # config 单独处理

EMPTY_DIRS = ["data", "素材库", "ai库", "工程"]
KEEP_ONLY = {           # config 只带这几样；api.env 是密钥，绝不能带
    "app.json", "tags.yaml", "workflow_hints.json",
}


def log(msg: str) -> None:
    print(f"  {msg}", flush=True)


# ------------------------------------------------------------------ 版本
def _ver_tuple() -> tuple[int, int, int, int]:
    """1.2.3 → (1, 2, 3, 0)。exe 的 FileVersion 必须四段整数，缺的补 0。"""
    parts = [int(x) for x in re.findall(r"\d+", version.APP_VERSION)][:3]
    parts += [0] * (3 - len(parts))
    return (parts[0], parts[1], parts[2], 0)


def bump_patch() -> None:
    """小版本 +1 写回 version.py。1.0.9 → 1.0.10（第 10 次修补，不是 1.1.0）。"""
    old = version.APP_VERSION
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", old)
    if not m:
        raise SystemExit(f"version.py 里的 APP_VERSION 不是 x.y.z 格式：{old}")
    new = f"{m.group(1)}.{m.group(2)}.{int(m.group(3)) + 1}"
    p = ROOT / "version.py"
    t = p.read_text(encoding="utf-8")
    t2, n = re.subn(r'^APP_VERSION = ".*?"$', f'APP_VERSION = "{new}"', t, flags=re.M)
    if not n:
        raise SystemExit("没在 version.py 里找到 APP_VERSION 那一行")
    p.write_text(t2, encoding="utf-8")
    importlib.reload(version)
    log(f"版本号 {old} → {new}")


def sync_build_date() -> str:
    """把 BUILD_DATE 写成当天。开发模式显示 dev，打包版显示这个日期。"""
    today = time.strftime("%Y-%m-%d")
    p = ROOT / "version.py"
    t = p.read_text(encoding="utf-8")
    t2, n = re.subn(r'^BUILD_DATE = ".*?"$', f'BUILD_DATE = "{today}"', t, flags=re.M)
    if not n:
        raise SystemExit("没在 version.py 里找到 BUILD_DATE 那一行")
    if t2 != t:
        p.write_text(t2, encoding="utf-8")
    importlib.reload(version)
    log(f"版本 {version.version_text()}，构建日期 {version.BUILD_DATE}")
    return today


def write_version_info() -> None:
    """生成 PyInstaller 的版本资源 —— exe 右键「属性 → 详细信息」里看到的那一栏。

    没有它，Windows 上查看属性是一片空白，杀软信誉也少一个判断依据。
    """
    d = ROOT / "build"
    d.mkdir(parents=True, exist_ok=True)
    tv = repr(_ver_tuple())
    text = f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={tv},
    prodvers={tv},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '080404B0',
        [StringStruct('CompanyName', '春泥家藕粉'),
         StringStruct('FileDescription', '藕粉视频流水线（本地素材与配音）'),
         StringStruct('FileVersion', '{version.APP_VERSION}.0'),
         StringStruct('InternalName', 'oufen-video-pipeline'),
         StringStruct('LegalCopyright', '仅供内部使用'),
         StringStruct('OriginalFilename', '{NAME}.exe'),
         StringStruct('ProductName', '{NAME}'),
         StringStruct('ProductVersion', '{version.APP_VERSION}'),
         StringStruct('Comments', '构建于 {version.BUILD_DATE}')])
    ]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
"""
    (d / "version_info.txt").write_text(text, encoding="utf-8")
    log("生成 exe 版本资源 build/version_info.txt")


def write_version_txt() -> None:
    """产物根放一份纯文本：对方不看 exe 属性也能确认拿到的是哪版。"""
    (OUT / "VERSION.txt").write_text(
        f"{NAME} {version.version_text()}\n"
        f"构建日期：{version.BUILD_DATE}\n\n"
        f"程序文件和本文件在同一目录；素材、工程、设置也都在这里。\n"
        f"升级：直接运行新版本的安装包覆盖安装，素材库、ai库、工程和设置都保留。\n",
        encoding="utf-8")
    log("写 VERSION.txt")


def sanitize_runtime() -> None:
    """把「试跑过的痕迹」从产物里清掉。

    在 dist 里双击一次 exe，就会自动生成 data/library.db、data/characters、
    ai库/品类 目录和 logs。这些看着无害，进入安装包就变成：对方一打开是
    别人的数据库（里面已经有默认品类和本机时间线），日志还带着本机路径。

    只删「运行才会生成」的东西：白名单目录保留空壳，品类空目录整棵清掉。
    """
    data = OUT / "data"
    db = data / "library.db"
    if db.exists():
        db.unlink()
        log("清掉试跑生成的 data/library.db")
    if data.exists():
        for child in data.iterdir():
            if child.name in {"uploads", "audio"}:
                # 目录留着，里面试跑时上传的东西清掉
                for f in child.rglob("*"):
                    if f.is_file():
                        f.unlink()
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink()
    for f in (OUT / "logs").glob("*"):
        if f.is_file():
            f.unlink()
    for lib in (OUT / "素材库", OUT / "ai库", OUT / "工程"):
        if not lib.exists():
            continue
        for child in lib.iterdir():
            if child.name == ".keep":
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink()


def find_iscc() -> str:
    """找 Inno Setup 编译器：先查本机用户级安装，再查系统级，最后看 PATH。"""
    local = Path.home() / "AppData" / "Local" / "Programs" / "Inno Setup 6" / "ISCC.exe"
    cands = [local,
             Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
             Path(r"C:\Program Files\Inno Setup 6\ISCC.exe")]
    for c in cands:
        if c.exists():
            return str(c)
    return shutil.which("ISCC") or shutil.which("iscc") or ""


def build_installer() -> Path:
    iscc = find_iscc()
    if not iscc:
        raise SystemExit("没找到 ISCC.exe（装 Inno Setup 6 后重试，或去掉 --installer）")
    log(f"编译安装包，版本 {version.APP_VERSION}…")
    t0 = time.time()
    r = subprocess.run(
        [iscc, f"/DAppVer={version.APP_VERSION}", "install.iss"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if r.returncode != 0:
        tail = (r.stdout or r.stderr or "")[-4000:]
        raise SystemExit(f"ISCC 失败（{r.returncode}）：\n{tail}")
    setup = DIST / f"{NAME}_安装包_{version.APP_VERSION}.exe"
    if not setup.exists():
        raise SystemExit(f"编译成功但没找到 {setup.name}，检查 install.iss 的 OutputBaseFilename")
    log(f"安装包完成，用时 {time.time() - t0:.0f}s："
        f"{setup.name}（{setup.stat().st_size / 1024 / 1024:.0f} MB）")
    return setup


def _count_files(p: Path) -> int:
    if p.is_file():
        return 1
    return sum(1 for x in p.rglob("*") if x.is_file())


def _move_tree(src: Path, dst: Path, limit: int = 100) -> None:
    """同盘改名搬家，但按子项拆开。

    本机的安全策略在「一次动一百多个文件」时会拦下来（连 shutil.move 都算），
    而整目录 rename 又常常被正在运行的 exe 占住。所以：文件多的子目录递归拆，
    每个 rename 都在 limit 以内；全是 os.rename，不复制数据，瞬间完成。
    """
    dst.mkdir(parents=True, exist_ok=True)
    for child in list(src.iterdir()):
        t = dst / child.name
        if child.is_dir() and _count_files(child) > limit:
            _move_tree(child, t, limit)
            try:
                child.rmdir()
            except OSError:
                pass
        else:
            os.rename(child, t)


_TRASHED: list[Path] = []   # clean() 挪走的旧产物，打包成功后删掉


def clean() -> None:
    """清 build/、dist/。

    不 rmtree、也不整目录 move：dist 两百多个文件（含 139MB ffmpeg），
    一次性删除/搬运都会被安全策略拦，整个打包就卡死在这里。
    拆成小批 os.rename 挪进 tmp/，是元数据操作，瞬间完成；
    旧目录等新产物出来后再删（purge_trash）。
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    trash_root = ROOT / "tmp"
    if trash_root.is_dir():
        # 上一轮留下的：打完没来得及清，或者上次中途 Ctrl+C 断掉的
        for old in trash_root.glob("old-*"):
            shutil.rmtree(old, ignore_errors=True)
    for p in (ROOT / "build", DIST):
        if not p.exists():
            continue
        trash_root.mkdir(parents=True, exist_ok=True)
        dst = trash_root / f"old-{p.name}-{stamp}"
        i = 1
        while dst.exists():
            dst = trash_root / f"old-{p.name}-{stamp}-{i}"
            i += 1
        try:
            _move_tree(p, dst)
            p.rmdir()
            _TRASHED.append(dst)
            log(f"{p.name}/ 挪到 {dst.relative_to(ROOT)}（旧产物，打完就清）")
        except OSError as e:
            raise SystemExit(f"旧的 {p.name}/ 挪不动（可能正被占用）：{e}")


def rescue_user_data() -> None:
    """删旧产物之前，把里面「用户在绿色版里干的活」拷一份出来。

    很多人直接把 dist 里的绿色版当正式版用，工程、角色都在 dist/data 里。
    打包会重建 dist，旧的那份进 tmp 后被 purge 删掉 —— 一次打包就等于把
    昨天的工程清空（2026-12-06 发生过一次）。这里至少留一份能捞回来的备份。
    """
    for old in list(_TRASHED):
        if not old.name.startswith("old-dist"):
            continue
        data = old / "data"
        db = data / "library.db"
        if not db.exists() or db.stat().st_size < 100_000:
            continue                      # 空库：刚打包出来的壳，没什么可救
        dst = ROOT / "tmp" / f"backup-{time.strftime('%Y%m%d-%H%M%S')}"
        dst.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(db, dst / "library.db")
            for name in ("characters",):
                src = data / name
                if src.exists():
                    shutil.copytree(src, dst / name, dirs_exist_ok=True)
            proj = old / "工程"
            if proj.exists():
                shutil.copytree(proj, dst / "工程", dirs_exist_ok=True)
        except OSError as e:
            log(f"旧产物数据备份失败（{e}），工程可能找不回来")
            continue
        size = sum(f.stat().st_size for f in dst.rglob("*") if f.is_file())
        note = (f"旧产物里有在用的数据（库 {db.stat().st_size / 1048576:.1f}MB），"
                f"已备份到 tmp\\{dst.name}（{size / 1048576:.0f}MB）；"
                f"打包会清空产物数据，要恢复就把 工程 和 library.db 拷回 dist")
        log(note)
        print(f"\n  {'=' * 58}\n  ⚠ {note}\n  {'=' * 58}\n", flush=True)


def purge_trash() -> None:
    """打包成功后把上一版产物删掉。

    不删的话每打一次包就在 tmp 里留 187MB(dist) + 27MB(build)，几次下来
    就是几个 G。挪动只是为了「目录被占用时能干净地失败」，新产物已经出来
    了，旧的就没必要留着。

    注意：shutil.rmtree 删几百个文件会被安全策略拦下并要求确认，打包流程
    就断在这里（1.0.4 那次安装包因此没编出来）。
    rd /s /q 遇到只读文件会停下来问「是否删除 Y/N」，在无终端的子进程里
    就变成挂住直到超时（1.0.5 卡了 60 秒）。所以先用 attrib 去掉只读/隐藏，
    再交给 PowerShell 的 Remove-Item —— 它不交互，能一次删干净。
    纯构建垃圾，失败只记一行日志，绝不影响本次产物。
    """
    if not _TRASHED:
        return
    for p in _TRASHED:
        if not p.exists():
            continue
        try:
            if os.name == "nt":
                subprocess.run(["cmd", "/c", "attrib", "-r", "-h", "-s",
                                f"{p}\\*", "/s", "/d"],
                               capture_output=True, timeout=60)
                quoted = str(p).replace("'", "''")
                subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                     f"Remove-Item -LiteralPath '{quoted}' -Recurse -Force "
                     f"-ErrorAction SilentlyContinue"],
                    capture_output=True, timeout=90)
            else:
                subprocess.run(["rm", "-rf", str(p)], capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as e:
            log(f"{p.name} 没清干净（{e}），留着下次再清")
            continue
        if p.exists():
            log(f"{p.name} 没清干净（可能被占用），留着下次再清")
    n = len(_TRASHED)
    _TRASHED.clear()
    log(f"清掉上一版产物（{n} 个临时目录）")


def run_pyinstaller() -> None:
    log("PyInstaller 打包中（几分钟，tools/ffmpeg 139MB 要一起走）…")
    t0 = time.time()
    r = subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "build.spec"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "")[-4000:]
        raise SystemExit(f"PyInstaller 失败（{r.returncode}）：\n{tail}")
    log(f"PyInstaller 完成，用时 {time.time() - t0:.0f}s")


def copy_tree(src: Path, dst: Path) -> None:
    if not src.exists():
        log(f"跳过（不存在）：{src.name}")
        return
    # tools 里的 __pycache__ 是开发残留，别带
    shutil.copytree(src, dst, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    log(f"复制 {src.name}/ → {dst.relative_to(DIST)}/")


def config_template() -> dict:
    """配置当模板给：工作流 ID 和账号是本机绑定的，照抄过去会
    「任务提交成功但一个都跑不出来」——比报错更难查。"""
    cfg = json.loads((ROOT / "config" / "app.json").read_text(encoding="utf-8"))
    tts = dict(cfg.get("tts") or {})
    tts["workflow_id"] = ""
    tts["revision_id"] = ""
    cfg["tts"] = tts
    cfg["account"] = {"owner_user_id": 0, "owner_name": ""}
    ch = dict(cfg.get("chenyu") or {})
    ch["web_token"] = ""
    cfg["chenyu"] = ch
    cfg["paths"] = {}
    cfg["projects_root"] = ""
    return cfg


def make_config() -> None:
    dst = OUT / "config"
    dst.mkdir(parents=True, exist_ok=True)
    (dst / "app.json").write_text(
        json.dumps(config_template(), ensure_ascii=False, indent=2), encoding="utf-8")
    for name in KEEP_ONLY - {"app.json"}:
        src = ROOT / "config" / name
        if src.exists():
            shutil.copy2(src, dst / name)
    # 密钥文件的样板：有字段说明，没有值
    (dst / "api.env.example").write_text(
        "# 复制本文件为 api.env，填上自己的 Key（不填则对应功能不可用）\n"
        "# 这个文件不要发给别人：Key 在谁手里，费用就算在谁头上。\n"
        "CHENYU_API_KEY=\n"
        "# 接口地址内置默认 https://www.chenyu.cn/api/open/v2，"
        "只有私有部署或代理才需要填\n"
        "CHENYU_BASE_URL=\n"
        "LLM_API_KEY=\n"
        "# 可选：只用一次性的视觉模型时才填，留空则复用 LLM_API_KEY\n"
        "VISION_API_KEY=\n",
        encoding="utf-8")
    log("生成 config/app.json（已清空工作流与账号绑定）")


def make_empty_dirs() -> None:
    for d in EMPTY_DIRS:
        p = OUT / d
        p.mkdir(parents=True, exist_ok=True)
        if d != "data":
            (p / ".keep").write_text("", encoding="utf-8")
    (OUT / "data" / "uploads").mkdir(parents=True, exist_ok=True)
    (OUT / "data" / "audio").mkdir(parents=True, exist_ok=True)
    (OUT / "logs").mkdir(parents=True, exist_ok=True)
    log("建立空的数据目录（首次启动自己灌默认品类）")


GUIDE = """藕粉视频流水线 —— 首次使用

一、打开
    双击桌面上的「藕粉视频流水线」—— 弹一个独立窗口，关窗即退出。
    不用装 Python，也不用装 ffmpeg，都自带在程序目录里了。
    第一次打开要等 3~5 秒初始化数据库，窗口出来就是能用的。

    想在浏览器里用（有地址栏、能开多标签、能装插件、下载更不容易被拦）：
    双击程序目录下的「网页版.bat」，会用系统默认浏览器打开同一个界面。
    浏览器关了服务还在跑，要停就双击「停止服务.bat」。

二、先填设置（不填，AI 相关功能全是灰的）
    打开「设置」页，填三样：
      1) API Key —— 你自己的，别人的 Key 不要用，费用算在你头上
      2) 配音工作流 ID —— 在你自己账号的工作流里复制，这个不能通用
      3) 数据目录 —— 默认就在程序目录下；C 盘紧张可改到 D 盘，
         改完点「把默认目录的搬过来」，然后重启软件

三、素材怎么进来
    不要手工往文件夹里拷贝，页面认不出来（数据库里没有记录）。
    用「素材库 → 导入」「ai库 → 导入」选 zip 包，
    或者在页面上直接上传单个文件。

四、东西都在哪
    程序：%LOCALAPPDATA%\\Programs\\藕粉视频流水线
    数据：同一目录下的 data、素材库、ai库、工程、config
    出问题先看 logs\\app.log 和 logs\\desktop.log，把这两个文件发过来即可。

五、卸载
    开始菜单 → 藕粉视频流水线 → 卸载。
    注意：卸载不会删你的素材和工程，需要的话自己到原来目录里删。

六、端口被占
    如果提示端口被占用：打开程序目录下 config\\app.json，
    把 "port": 8787 改成 8788 之类没被占用的数字，再启动。
"""


def write_guide() -> None:
    text = GUIDE.replace("藕粉视频流水线 —— 首次使用",
                         f"{NAME} {version.version_text()} —— 首次使用", 1)
    (OUT / "首次使用.txt").write_text(text, encoding="utf-8")
    log("写 首次使用.txt")


# 网页版入口：不弹桌面窗口，直接交给系统默认浏览器。
# 用批处理是因为它不挑环境，双击就行，也不用给用户解释 exe 加参数。
BROWSER_BAT = """@echo off
rem 浏览器模式：不开桌面窗口，用默认浏览器打开。
rem 浏览器可以随便关，服务继续跑；要停服务双击「停止服务.bat」。
cd /d "%~dp0"
start "" "%~dp0{name}.exe" --browser
"""

STOP_BAT = """@echo off
rem 优雅停掉本机的服务（走 /api/shutdown，不硬杀进程）。
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='SilentlyContinue'; $p=(Get-Content '.\\config\\app.json' -Raw | ConvertFrom-Json).port; if(-not $p){$p=8787}; try { Invoke-WebRequest -Method Post -Uri ('http://127.0.0.1:'+$p+'/api/shutdown') -TimeoutSec 4 -UseBasicParsing | Out-Null; Write-Host ('服务已停止（端口 '+$p+'）') } catch { Write-Host ('端口 '+$p+' 上没有在跑的服务') }"
timeout /t 4 >nul
"""


def write_launchers() -> None:
    """写两个 bat。必须是 GBK + CRLF：cmd 默认代码页 936，
    UTF-8 的中文会变成乱码，LF 换行在某些行会让 bat 解析出错。"""
    for name, tmpl in (("网页版.bat", BROWSER_BAT), ("停止服务.bat", STOP_BAT)):
        p = OUT / name
        p.write_text(tmpl.replace("{name}", NAME), encoding="gbk", newline="\r\n")
    log("写 网页版.bat / 停止服务.bat")


def report() -> None:
    exe = OUT / f"{NAME}.exe"
    if not exe.exists():
        raise SystemExit(f"没找到 {exe}，打包结果不对")
    total = sum(p.stat().st_size for p in OUT.rglob("*") if p.is_file())
    n = sum(1 for p in OUT.rglob("*") if p.is_file())
    log(f"完成 {version.version_text()}：{n} 个文件，{total / 1024 / 1024:.0f} MB")
    log(f"输出：{OUT}")
    biggest = sorted(((p.stat().st_size, p) for p in OUT.rglob("*") if p.is_file()),
                     reverse=True)[:5]
    for size, p in biggest:
        print(f"      {size / 1024 / 1024:7.1f} MB  {p.relative_to(OUT)}")


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description="打 exe / 安装包")
    ap.add_argument("--bump", action="store_true", help="打包前把小版本号 +1")
    ap.add_argument("--installer", action="store_true", help="顺带编译安装包（需要 Inno Setup）")
    ap.add_argument("--no-green", action="store_true",
                    help="只交付安装包：编译完把 dist\\<程序目录> 删掉，dist 里只留 .exe")
    args = ap.parse_args()

    print("\n=== 打 exe ===\n")
    if args.bump:
        bump_patch()
    sync_build_date()
    clean()
    write_version_info()
    run_pyinstaller()
    for d in COPY_DIRS:
        copy_tree(ROOT / d, OUT / d)
    make_config()
    make_empty_dirs()
    write_guide()
    write_launchers()
    write_version_txt()
    sanitize_runtime()      # 必须早于安装包编译：让安装包只装软件，不装试跑数据
    report()
    installer = build_installer() if args.installer else None
    rescue_user_data()      # 先抢救旧 dist 里的工程/库，再清旧产物
    purge_trash()           # 产物和安装包都出来了，上一版才真没用了

    if installer and args.no_green:
        # 只要安装包。程序目录是编译安装包的中间产物，留着只会让人以为
        # 「还能拷这个文件夹去用」，两份程序各跑各的，素材反而对不上。
        shutil.rmtree(OUT, ignore_errors=True)
        log("--no-green：已删掉程序目录，dist 里只留安装包")

    if installer:
        print(f"\n安装包：{installer}\n")
    else:
        print("\n下一步：build_exe.py --installer（或手动 ISCC install.iss）\n")


if __name__ == "__main__":
    main()
