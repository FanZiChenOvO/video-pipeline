"""工作流体检：看参数被识别成了什么，缺口在哪里。

弹窗能不能用好一个工作流，全看 `aishot.describe()` 把每个参数认成了什么角色
（提示词/时长/素材槽/槽位开关…）。这个工具就是把那张表打印出来。

用法：

    # 看一个工作流的完整识别结果，末尾附可粘贴的 hints 骨架
    python tools/inspect_workflow.py wf_41e1fdf4608915780017

    # 按标题搜（只搜本地候选列表，不额外请求）
    python tools/inspect_workflow.py --search 双采

    # 扫全部候选，只列出"有参数没认出来"的工作流
    python tools/inspect_workflow.py --list

判读方法：`角色` 空的参数会落进弹窗的「其他参数」折叠区，按类型原样渲染
（bool → 是/否，枚举 → 下拉，数字 → 输入框），能用但没语义；
如果它是时长/提示词这类关键参数，就把骨架里对应的键填上角色，
写进 `config/workflow_hints.json`，不用改代码。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import aishot      # noqa: E402
import chenyu      # noqa: E402
import wf_hints    # noqa: E402


def _cut(s: str, n: int) -> str:
    s = str(s or "").replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


def show_one(client, wid: str) -> None:
    d = aishot.describe(client, wid)
    print(f'\n{d["title"]}   [{d["mode"]} / {d["mode_cn"]}]   rev={d["revision_id"]}')
    h = d.get("hints") or {}
    if h.get("ids") or h.get("labels") or h.get("ignored"):
        print(f'  hints 命中：按名 {h.get("ids", 0)}、按标签 {h.get("labels", 0)}、'
              f'忽略 {h.get("ignored", 0)}')
    print(f'  {"参数名":24} {"角色":10} {"类型":7} 必填  标签')
    print("  " + "-" * 78)
    for f in d["fields"]:
        print(f'  {_cut(f.get("name"), 24):24} {_cut(f.get("role"), 10):10} '
              f'{_cut(f.get("kind"), 7):7} {"是" if f.get("required") else "  "}   '
              f'{_cut(f.get("label"), 34)}')
        if f.get("enable_for"):
            print(f'  {"":24} └─ 控制 {f["enable_for"]}')
    un = d.get("unrecognized") or []
    print("\n  没认出角色的参数：" + ("（无，全部认出来了）" if not un else ""))
    for u in un:
        print("   ·", u)
    if un:
        print("\n  可粘进 config/workflow_hints.json 的骨架（把空串填成角色）：")
        print(wf_hints.skeleton(wid, d["fields"]))


def search(client, kw: str) -> None:
    items = aishot.list_candidates(client)
    hit = [w for w in items if kw.lower() in (w["title"] or "").lower()]
    if not hit:
        print(f"候选里没有标题含「{kw}」的工作流（共 {len(items)} 个）")
        return
    for w in hit:
        print(f'{w["id"]}  {w["mode_cn"]:6}  {w["title"]}')
    if len(hit) == 1:
        show_one(client, hit[0]["id"])


def scan_all(client) -> None:
    items = aishot.list_candidates(client, force=True)
    print(f"候选 {len(items)} 个，逐个读参数表…\n")
    bad: list[tuple[str, list]] = []
    for i, w in enumerate(items, 1):
        try:
            d = aishot.describe(client, w["id"])
        except Exception as e:                       # noqa: BLE001
            print(f'  ERR {w["id"]} {w["title"][:20]}：{e}')
            continue
        un = d.get("unrecognized") or []
        print(f'{"!" if un else " "} {i:3}. {w["id"]}  {d["mode_cn"]:6} '
              f'{len(d["fields"]):2}参数  {_cut(d["title"], 30)}')
        if un:
            bad.append((w["id"], d["title"], un))
    print(f"\n有未识别参数的工作流：{len(bad)} 个")
    for wid, title, un in bad:
        print(f'  {wid}  {_cut(title, 24)}  →  {"、".join(map(str, un[:6]))}'
              + (" …" if len(un) > 6 else ""))
    if bad:
        print("\n挑一个跑：python tools/inspect_workflow.py <工作流ID>")


def main() -> None:
    args = [a for a in sys.argv[1:] if a.strip()]
    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return
    client = chenyu.ChenyuClient()
    if args[0] == "--list":
        scan_all(client)
    elif args[0] in ("--search", "-s") and len(args) > 1:
        search(client, args[1])
    else:
        show_one(client, args[0])


if __name__ == "__main__":
    main()
