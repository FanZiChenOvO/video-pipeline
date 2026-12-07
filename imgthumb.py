"""图片缩略图：原图一个字节都不动，另存一套小 webp。

角色库一张静帧平均 3.3MB（1519×2759 的 PNG），弹窗里只占 84×112 的位置。
直接发原图，浏览器要同时留住 88 张、约 3.5 亿像素的位图，滚动重绘时
每一帧都在搬这些像素，掉帧就掉在这里。

按显示尺寸生成 3:4 的 webp（约 10～30KB），画面看起来一样，解码量降到 1/20。
裁切也搬到服务端做：本来就是 cover 居中裁，服务端先裁好，浏览器不用拿着
原图再去裁一遍。
"""
from __future__ import annotations

import hashlib
import threading
from pathlib import Path

from PIL import Image, ImageOps

QUALITY = 80
RATIO = 4 / 3          # 卡片和弹窗格子都是 3:4
_LOCK = threading.Lock()   # 同一张图被并发请求时只做一次


def cache_file(src: Path, w: int, cache_root: Path) -> Path:
    """缓存放哪：按路径哈希取名，带宽度分目录，换宽度互不影响。"""
    key = hashlib.sha1(str(Path(src).resolve()).encode("utf-8")).hexdigest()[:16]
    return Path(cache_root) / str(w) / f"{key}.webp"


def ensure_thumb(src: Path, w: int, cache_root: Path) -> Path:
    """拿缩略图，没有就现做。原图比缓存新时重做。

    失败直接抛，调用方自己决定退回原图还是报错——缩略图是锦上添花，
    不能因为它坏了就让图彻底看不见。
    """
    src = Path(src)
    w = max(64, min(int(w), 1600))
    h = max(1, round(w * RATIO))
    dest = cache_file(src, w, cache_root)

    if _fresh(dest, src):
        return dest

    with _LOCK:
        # 等锁的这会儿，别人可能已经做好了
        if _fresh(dest, src):
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im)              # 手机竖拍带旋转标记的先摆正
            has_alpha = "A" in im.getbands() or im.mode in ("LA", "PA")
            im = im.convert("RGBA" if has_alpha else "RGB")
            im = ImageOps.fit(im, (w, h), method=Image.LANCZOS, centering=(0.5, 0.5))
            if im.mode == "RGBA":
                # 卡片底色是 #f3f2ee，透明的地方按这个铺，和页面看着一致
                bg = Image.new("RGB", im.size, (243, 242, 238))
                bg.paste(im, mask=im.split()[-1])
                im = bg
            tmp = dest.with_name(dest.stem + f".{threading.get_ident()}.tmp")
            im.save(tmp, "WEBP", quality=QUALITY, method=4)
        tmp.replace(dest)
    return dest


def _fresh(dest: Path, src: Path) -> bool:
    try:
        return (dest.exists() and dest.stat().st_size > 0
                and dest.stat().st_mtime >= src.stat().st_mtime)
    except OSError:
        return False


def warm(pairs, cache_root: Path) -> None:
    """后台把缺的缩略图先做出来，省得第一次点开弹窗等。

    pairs: [(原图路径, 宽度), ...]。做失败就算了，用的时候还会再试一次。
    """
    for src, w in pairs:
        try:
            ensure_thumb(src, w, cache_root)
        except Exception:  # noqa: BLE001 单张坏图不该拖垮整批
            continue
