#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""CARD_FRAME_V1 —— 把素材图裁成统一比例的「卡片画幅」，让全片插入图大小一致。

为什么要这一步：参考样片 2.mp4 的插入图全是同一个形状（4:3 卡片、50% 画宽、顶边 59.1%），
所以它们看着像同一套模板。原素材比例一竖一横时，如果只固定宽度，竖图会高出一大截，
顶边对齐后底边能压到免责声明上；如果固定高度，宽度又忽大忽小——两种都会「看着不像一套」。

这里先把图裁成统一比例，下游就只剩「固定宽度」一个变量，版式立刻稳定。

用法：
    python make_card_frame.py --in a.png --out cards/a.png --aspect 4:3
    python make_card_frame.py --dir 图片目录 --out-dir 输出/配片/卡片 --aspect 4:3 --width 1080
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


def parse_aspect(s: str) -> float:
    """'4:3' / '4/3' / '1.333' → 1.333（宽/高）"""
    s = str(s).strip()
    if ":" in s:
        a, b = s.split(":", 1)
        return float(a) / float(b)
    return float(s)


def crop_to_aspect(im, aspect: float, anchor: str = "center"):
    """居中（或按 anchor）裁到目标宽高比，不缩放、不变形。"""
    from PIL import Image  # noqa: F401
    w, h = im.size
    cur = w / h
    if abs(cur - aspect) < 1e-4:
        return im, (0, 0, w, h)
    if cur > aspect:                      # 太宽 → 裁左右
        tw = int(round(h * aspect))
        th = h
        x0 = 0 if anchor == "left" else (w - tw if anchor == "right" else (w - tw) // 2)
        y0 = 0
    else:                                 # 太高 → 裁上下
        tw = w
        th = int(round(w / aspect))
        y0 = 0 if anchor == "top" else (h - th if anchor == "bottom" else (h - th) // 2)
        x0 = 0
    return im.crop((x0, y0, x0 + tw, y0 + th)), (x0, y0, tw, th)


def main() -> int:
    ap = argparse.ArgumentParser(description="素材图 → 统一比例卡片画幅")
    ap.add_argument("--in", dest="src", help="单张输入图")
    ap.add_argument("--out", dest="dst", help="单张输出图")
    ap.add_argument("--dir", help="批量输入目录")
    ap.add_argument("--out-dir", help="批量输出目录")
    ap.add_argument("--aspect", default="4:3", help="目标宽高比，如 4:3 / 1:1")
    ap.add_argument("--width", type=int, default=1080, help="输出宽度上限（只缩不放）")
    ap.add_argument("--anchor", default="center", choices=["center", "top", "bottom", "left", "right"],
                    help="裁切时保留哪一侧（默认居中）")
    args = ap.parse_args()

    try:
        from PIL import Image
    except ImportError:
        print(json.dumps({"ok": False, "error": "缺 Pillow：pip install pillow"}, ensure_ascii=False))
        return 2

    aspect = parse_aspect(args.aspect)
    jobs = []
    if args.src:
        jobs.append((Path(args.src), Path(args.dst or (Path(args.src).stem + "_card.png"))))
    elif args.dir:
        out_dir = Path(args.out_dir or "cards")
        out_dir.mkdir(parents=True, exist_ok=True)
        for p in sorted(Path(args.dir).rglob("*")):
            if p.suffix.lower() in EXTS:
                jobs.append((p, out_dir / f"{p.stem}_card.png"))
    if not jobs:
        print(json.dumps({"ok": False, "error": "没有输入（用 --in 或 --dir）"}, ensure_ascii=False))
        return 2

    rows = []
    for src, dst in jobs:
        if not src.is_file():
            rows.append({"source": str(src), "ok": False, "error": "文件不存在"})
            continue
        im = Image.open(src).convert("RGB")
        w0, h0 = im.size
        im2, box = crop_to_aspect(im, aspect, args.anchor)
        if im2.width > args.width:
            hh = int(round(im2.height * args.width / im2.width))
            im2 = im2.resize((args.width, hh), Image.LANCZOS)
        dst.parent.mkdir(parents=True, exist_ok=True)
        im2.save(dst, quality=95)
        rows.append({"source": str(src), "out": str(dst), "ok": True,
                     "src_size": [w0, h0], "crop_box": list(box),
                     "out_size": [im2.width, im2.height],
                     "crop_ratio": round(1 - (box[2] * box[3]) / (w0 * h0), 3)})
    ok = all(r.get("ok") for r in rows)
    print(json.dumps({"ok": ok, "aspect": args.aspect, "count": len(rows), "items": rows},
                     ensure_ascii=False, indent=2))
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
