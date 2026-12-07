"""分镜 JSON 自检。

用法：
    python tools/check_storyboard.py examples/OF-20261124-001.jsonc
    python tools/check_storyboard.py examples/OF-20261124-001.jsonc --stats

检查的是「导进去之后会不会出问题」，不是形式上是否符合 schema：
  字数/时长、结构段、镜头与音频段的对应关系、标签是否在受控词表内。
标签写错是最常见的坑——写成「拉丝」而不是 stretch，匹配器就永远找不到素材。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import jsonc  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TAGS = ROOT / "config" / "tags.yaml"

ROLES = {"hook", "body", "proof", "cta"}
STRUCT = {"hook", "pain", "solution", "proof", "cta"}
SHOT_SIZES = {"close", "medium_close", "medium", "wide", "empty"}
ASSET_STATUS = {"matched", "missing", "generated", "skipped"}
FILL = {"ai_generate", "self_find", "substitute", "rewrite_shot"}
MAX_SEC = 75
CPS = 4.3                     # 实测语速：字/秒（13 段真实配音测得 4.30，原来按 5.5 估会低估 25%）


def load_vocab() -> dict[str, set[str]]:
    """从 tags.yaml 抠出每个维度的合法值。不引 yaml 依赖，按缩进硬解就够。"""
    text = TAGS.read_text(encoding="utf-8")
    vocab: dict[str, set[str]] = {}
    cur = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"^  (\w+):\s*$", line)          # 维度名（两空格缩进）
        if m and m.group(1) != "values":
            cur = m.group(1)
            vocab.setdefault(cur, set())
            continue
        m = re.match(r"^      (\w+):", line)          # 维度下的值（六空格缩进）
        if m and cur:
            vocab[cur].add(m.group(1))
    return vocab


def cjk_count(s: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fa5]", s or ""))


def check(doc: dict, vocab: dict[str, set[str]]) -> tuple[list[str], list[str]]:
    errs: list[str] = []
    warns: list[str] = []

    meta = doc.get("meta") or {}
    sid = meta.get("id", "")
    # 早期手写工程用三位序号（OF-20261124-001），新建工程用时间（PJ-20261125-115006）
    if not re.match(r"^[A-Z]{2,4}-\d{8}-\d{3,6}$", sid):
        errs.append(f"meta.id 格式不对：{sid!r}，应形如 OF-20261124-001 或 PJ-20261125-115006")
    if not meta.get("product"):
        errs.append("meta.product 没填，素材库没法分库")
    if meta.get("status") not in {"draft", "approved", "assets_ready", "rendered", "published", "dropped"}:
        errs.append(f"meta.status 非法：{meta.get('status')!r}")

    script = doc.get("script") or {}
    full = script.get("full_text") or ""
    real_chars = cjk_count(full)
    if not full:
        errs.append("script.full_text 是空的，配音没有稿子可念")
    if script.get("char_count") and abs(script["char_count"] - real_chars) > 3:
        warns.append(f"char_count 写的是 {script['char_count']}，实际 {real_chars} 字，建议改成实际值")
    for s in script.get("structure") or []:
        if s not in STRUCT:
            errs.append(f"script.structure 里有非法段：{s!r}")

    est = real_chars / CPS if real_chars else 0
    if est > MAX_SEC:
        errs.append(f"估算 {est:.1f}s，超过 {MAX_SEC}s 上限，需要删字")

    segs = (doc.get("audio") or {}).get("segments") or []
    if not segs:
        errs.append("audio.segments 是空的，没有东西可配音")
    for i, s in enumerate(segs):
        if not (s.get("text") or "").strip():
            errs.append(f"audio.segments[{i}] 没有 text")

    shots = doc.get("shots") or []
    if not shots:
        errs.append("shots 是空的，导进去也是一个空分镜")

    ids = set()
    covered: dict[int, int] = {}
    for sh in shots:
        shid = sh.get("id", "?")
        if shid in ids:
            errs.append(f"镜头 id 重复：{shid}")
        ids.add(shid)
        if not re.match(r"^S\d{2}$", str(shid)):
            warns.append(f"镜头 id 命名不规范：{shid}（建议 S01 两位数字）")

        seg_i = sh.get("segment")
        if not isinstance(seg_i, int) or not (0 <= seg_i < len(segs)):
            errs.append(f"{shid}.segment={seg_i!r} 越界，audio.segments 只有 {len(segs)} 段（下标 0~{len(segs)-1}）")
        else:
            covered[seg_i] = covered.get(seg_i, 0) + 1

        if sh.get("role") not in ROLES:
            errs.append(f"{shid}.role 非法：{sh.get('role')!r}")

        v = sh.get("visual") or {}
        if not (v.get("description") or "").strip():
            errs.append(f"{shid} 缺 visual.description，剪辑师不知道拍什么")
        if v.get("shot_size") and v["shot_size"] not in SHOT_SIZES:
            errs.append(f"{shid}.visual.shot_size 非法：{v['shot_size']!r}")

        m = v.get("match") or {}
        if m:
            if m.get("asset_type") and m["asset_type"] not in vocab.get("asset_type", set()):
                errs.append(f"{shid}.match.asset_type 不在词表：{m['asset_type']!r}")
            for key in ("action", "mood"):
                for val in m.get(key) or []:
                    if val not in vocab.get(key, set()):
                        errs.append(f"{shid}.match.{key} 不在词表：{val!r}（可用：{'/'.join(sorted(vocab.get(key, [])))}）")
            if m.get("subject") and m["subject"] not in vocab.get("subject", set()):
                errs.append(f"{shid}.match.subject 不在词表：{m['subject']!r}")
            if m.get("motion") and m["motion"] not in vocab.get("motion", set()):
                errs.append(f"{shid}.match.motion 不在词表：{m['motion']!r}")
            if m.get("topic") and m["topic"] not in vocab.get("topic", set()):
                errs.append(f"{shid}.match.topic 不在词表：{m['topic']!r}")
            if m.get("asset_type") in ("ai_talk", "ai_hook") and not m.get("topic"):
                warns.append(f"{shid} 是 AI 素材但没填 match.topic，只能靠关键词搜")
        for t in v.get("tags") or []:
            all_vals = set().union(*vocab.values()) if vocab else set()
            if t not in all_vals:
                warns.append(f"{shid}.visual.tags 里的 {t!r} 不在词表（新版只写 match 就行）")

        a = sh.get("asset") or {}
        if a.get("status") and a["status"] not in ASSET_STATUS:
            errs.append(f"{shid}.asset.status 非法：{a['status']!r}")
        for f in a.get("fill_options") or []:
            if f not in FILL:
                errs.append(f"{shid}.asset.fill_options 非法：{f!r}")
        if a.get("status") == "missing" and not a.get("missing_hint"):
            warns.append(f"{shid} 标了 missing 但没写 missing_hint，找人拍的时候还得再问一遍")

    for i in range(len(segs)):
        if not covered.get(i):
            errs.append(f"audio.segments[{i}] 没有任何镜头认领，这段音频会没有画面")

    return errs, warns


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--stats", action="store_true", help="只打印字数与估算时长")
    args = ap.parse_args()

    p = Path(args.path)
    doc = jsonc.load_file(p)
    vocab = load_vocab()

    script = doc.get("script") or {}
    chars = cjk_count(script.get("full_text"))
    print(f"文件      {p.name}")
    print(f"编号      {(doc.get('meta') or {}).get('id')}")
    print(f"字数      {chars} 字（不含标点）")
    print(f"估算时长  {chars / CPS:.1f}s / 上限 {MAX_SEC}s")
    print(f"段落      {len((doc.get('audio') or {}).get('segments') or [])} 段")
    print(f"镜头      {len(doc.get('shots') or [])} 个")
    if args.stats:
        return 0

    errs, warns = check(doc, vocab)
    print()
    if errs:
        print(f"❌ {len(errs)} 个错误（导入会出问题）")
        for e in errs:
            print("   ·", e)
    else:
        print("✅ 无错误")
    if warns:
        print(f"\n⚠️  {len(warns)} 个提醒")
        for w in warns:
            print("   ·", w)
    return 1 if errs else 0


if __name__ == "__main__":
    raise SystemExit(main())
