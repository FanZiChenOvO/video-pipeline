"""打「给别人用」的软件包。

和 pack.py 不一样：pack.py 是给自己换机器用的（连数据库、素材、API Key 一起打）；
这个只打**能跑起来的软件本体**，对方装完 Python 跑一次 安装依赖.bat 就能用。

包含：代码、web、assets、tools/ffmpeg（139M，对方不用另装）、两个 bat、说明文件
排除：.venv（换机器就废）、data/ 里的库和素材、素材库/、ai库/、工程/、logs/、tmp/、
      config/api.env（**你的密钥不给**）、.workbuddy 工作日志

用法（在 video-pipeline 目录下）：
    python make_dist.py                # 默认输出到上一级：video-pipeline-软件包-<时间>.zip
    python make_dist.py -o D:/x.zip
    python make_dist.py --no-ffmpeg    # 不带 ffmpeg，包会从 145M 降到 6M（对方得自己装）
"""
from __future__ import annotations

import argparse
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# 整个目录都不进包
SKIP_DIRS = {
    ".venv", "__pycache__", ".git", ".idea", "node_modules", ".pytest_cache",
    "logs", "tmp", "out", "raw", "素材库", "ai库", "工程", ".workbuddy",
}
# data 下只放空目录占位，别把库和素材带出去
SKIP_DATA_DIRS = {"exports", "uploads", "tmp", "audio", "thumbs", "ai",
                  "characters", "library", "素材库", "ai库", "工程"}
SKIP_SUFFIX = {".pyc", ".pyo", ".log", ".zip", ".bak"}
SKIP_FILES = {"server.log", "api.env", "HANDOFF.md"}   # 交接文档里有内部信息，不对外

# 对方第一次用要有的说明
README = """素材与配音流水线 —— 首次使用
=================================

一、装环境（只做一次）
  1. 装 Python 3.11 或更新版本：https://www.python.org/downloads/
     安装时务必勾上「Add python.exe to PATH」。
  2. 双击「安装依赖.bat」，等它跑完（会建 .venv 并装 fastapi 等）。
     没网就换源，脚本里写了清华源的命令。
  3. 双击「启动.bat」，浏览器会自动打开 http://127.0.0.1:8787

二、配你自己的 Key（不配就只能当纯本地素材库用）
  「设置」页里填：
    · 晨羽智云 API Key（配音、AI 出片走它）
    · 分镜模型 Key（DeepSeek / 通义千问 等，OpenAI 兼容即可）
    · 配音工作流 ID 和版本 ID：**必须是你的账号下能跑的工作流**，
      别人默认的那套在你账号里通常没有，照抄会全部失败。
      Key 存在 config/api.env，只留在本机，不会随代码走。

三、目录怎么放
  整个文件夹解压到哪都行（D:\\、移动硬盘都行），素材库 / ai库 / 工程 / 角色库
  默认就在软件目录下，跟着走，不用改路径。
  要放到别的盘：「设置 → 数据目录」里填绝对路径，改完重启。

四、怎么把别人的素材搬过来
  · 素材库：素材库页「导入」，选对方导出的 zip
  · ai库：ai库页「导入」，mp4 + 标签 + 备注一起还原
  · 角色库：角色库页「导入」
  · 单个工程：工程页「导入工程包」
  都是「新增/跳过重复」，不会覆盖你已有的东西。

五、常见毛病
  · 8787 被占用：改 config/app.json 里的 port，或者关掉占用的程序。
  · 端口能开但页面白屏：多半是依赖没装全，重跑「安装依赖.bat」。
  · 切片/导出报 ffmpeg 错：确认 tools/ffmpeg/bin/ffmpeg.exe 在（包里有）；
    被安全软件隔离的话，加白名单或自己装 ffmpeg 放系统 PATH。
  · 别把软件放进中文路径很深的目录（比如桌面套三层），ffmpeg 偶尔会读不到。

六、数据在哪，怎么备份
  data\\library.db         所有记录（品类、标签、素材索引、工程）
  素材库\\、ai库\\、工程\\  实际文件
  角色库：data\\characters\\
  备份就整目录拷贝；恢复就拷回去，别在服务开着的时候覆盖。
"""


def _skip(rel: Path) -> bool:
    parts = rel.parts
    if any(p in SKIP_DIRS for p in parts[:-1]):
        return True
    # data 下只留目录结构，不带内容
    if parts and parts[0] == "data":
        if len(parts) > 2 and parts[1] in SKIP_DATA_DIRS:
            return True
        if rel.suffix in {".db", ".db-wal", ".db-shm"}:
            return True
    name = rel.name
    if name in SKIP_FILES:
        return True
    if name.startswith("library.db"):
        return True
    return rel.suffix in SKIP_SUFFIX


def collect(include_ffmpeg: bool) -> list[tuple[Path, Path]]:
    out: list[tuple[Path, Path]] = []
    for p in sorted(ROOT.rglob("*")):
        if p.is_dir():
            continue
        rel = p.relative_to(ROOT)
        if not include_ffmpeg and rel.parts[:2] == ("tools", "ffmpeg"):
            continue
        if _skip(rel):
            continue
        out.append((p, Path("video-pipeline") / rel))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="打给别人用的软件包")
    ap.add_argument("-o", "--out", default="", help="输出 zip 路径")
    ap.add_argument("--no-ffmpeg", action="store_true", help="不带 tools/ffmpeg")
    args = ap.parse_args()

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    out = Path(args.out) if args.out else ROOT.parent / f"video-pipeline-软件包-{stamp}.zip"
    items = collect(include_ffmpeg=not args.no_ffmpeg)

    base = "video-pipeline"
    out.parent.mkdir(parents=True, exist_ok=True)
    # README 开头那段是指向 HANDOFF 的，包里没有 HANDOFF，别留个死链接
    readme_fix = ("> **换机器、隔了一段时间回来、或者接手开发——先读 [HANDOFF.md](HANDOFF.md)。**\n"
                  "> 那里记着为什么这么设计、踩过哪些坑。README 只讲现在有什么、怎么用。\n")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for src, arc in items:
            if arc.name == "README.md":
                txt = src.read_text(encoding="utf-8").replace(readme_fix, "")
                z.writestr(arc.as_posix(), txt)
            elif arc.as_posix().endswith("config/app.json"):
                # 配置当作模板给：工作流 ID 和账号都是本机绑定的，
                # 照抄到别人账号上会"任务提交成功但一个都跑不出来"
                import json as _json
                cfg = _json.loads(src.read_text(encoding="utf-8"))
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
                z.writestr(arc.as_posix(),
                           _json.dumps(cfg, ensure_ascii=False, indent=2))
            else:
                z.write(src, arc.as_posix())
        z.writestr(f"{base}/首次使用.txt", README)
        # 空目录占位：对方解压后目录结构就是全的，不用等第一次运行去建
        for d in ("data", "data/uploads", "data/exports", "data/audio",
                  "data/thumbs", "data/characters", "素材库", "ai库", "工程", "tmp"):
            z.writestr(f"{base}/{d}/.keep", "")

    size = out.stat().st_size
    n = len(items)
    has_ff = any(arc.parts[:3] == ("video-pipeline", "tools", "ffmpeg") for _, arc in items)
    print(f"打包完成：{out}")
    print(f"  {n} 个文件，{size / 1048576:.1f} MB")
    print(f"  ffmpeg：{'已包含（对方不用另装）' if has_ff else '未包含（对方要自己装）'}")
    print("  已排除：.venv、data 里的库、素材库/、ai库/、工程/、logs、config/api.env")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
