#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在线下载开源贴纸 + 程序化生成中文强调贴纸，并写登记表。

为什么不用 curl
---------------
Windows 走 Schannel 时 curl 直连 GitHub raw 常报
`schannel: CRYPT_E_NO_REVOCATION_CHECK (0x80092012)`，直接失败。
本脚本用 `urllib.request` + `ssl.create_default_context()`，实测可通；
公司网络更严时加 `--insecure`（只跳过证书校验，不改协议）。

素材与许可
----------
- OpenMoji：GitHub `hfg-gmuend/openmoji`，路径 `color/618x618/<CODE>.png`，
  618×618 透明 PNG，许可 **CC BY-SA 4.0**，商用需署名。
- 中文强调贴纸：本脚本用 PIL + 系统粗体字程序化生成，无第三方素材。

用法
----
  python fetch_stickers.py --out "D:/work/素材/贴纸"
  python fetch_stickers.py --out "D:/work/素材/贴纸" --codes 2757,1F4A1,1F95A
  python fetch_stickers.py --out "D:/work/素材/贴纸" --no-zh --insecure
"""
from __future__ import annotations

import argparse
import os
import io
import json
import ssl
import sys
import time
import urllib.request
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

RAW = "https://raw.githubusercontent.com/hfg-gmuend/openmoji/master/color/618x618/{code}.png"

# 医疗口播常用的一组：警示、知识点、指向、肯定、否定、放大镜、鸡蛋、火
DEFAULT_CODES = {
    "2757": "红色感叹号 ❗",
    "1F4A1": "知识点灯泡 💡",
    "1F449": "指向右 👉",
    "1F448": "指向左 👈",
    "2B50": "星星 ⭐",
    "1F44D": "点赞 👍",
    "1F95A": "鸡蛋 🥚",
    "1F6A8": "警示灯 🚨",
    "1F9E0": "大脑 🧠",
    "1F4CC": "图钉 📌",
    "2705": "对勾 ✅",
    "274C": "叉号 ❌",
    "1F525": "火 🔥",
    "2764": "爱心 ❤️",
    "1F4AC": "对话框 💬",
    "1F50D": "放大镜 🔍",
    "1F4AF": "一百分 💯",
    "1F44F": "鼓掌 👏",
}

# 抖音口播科普风格：红底白字 / 黄底黑字 / 深底白字 / 绿底白字
ZH_STYLES = [
    ("别慌！",       (196, 26, 38, 255),  (255, 255, 255, 255)),
    ("划重点",       (255, 212, 0, 255),  (20, 20, 26, 255)),
    ("不是鸡蛋的锅", (196, 26, 38, 255),  (255, 255, 255, 255)),
    ("真正该少碰",   (20, 20, 26, 235),   (255, 212, 0, 255)),
    ("记住这4样",    (255, 212, 0, 255),  (20, 20, 26, 255)),
    ("真相来了",     (196, 26, 38, 255),  (255, 255, 255, 255)),
    ("别再背锅了",   (20, 20, 26, 235),   (255, 255, 255, 255)),
    ("重点看这里",   (255, 212, 0, 255),  (20, 20, 26, 255)),
    ("管住盐和油",   (196, 26, 38, 255),  (255, 255, 255, 255)),
    ("放心吃",       (46, 160, 90, 255),  (255, 255, 255, 255)),
]


def ctx(insecure: bool):
    c = ssl.create_default_context()
    if insecure:
        c.check_hostname = False
        c.verify_mode = ssl.CERT_NONE
    return c


def dl(url: str, context) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=45, context=context) as r:
        return r.read()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--codes", default="", help="逗号分隔的 OpenMoji 码点；默认内置 18 个")
    ap.add_argument("--no-emoji", action="store_true")
    ap.add_argument("--no-zh", action="store_true")
    ap.add_argument("--insecure", action="store_true")
    ap.add_argument("--font", default="",
                    help="字体文件；不指定则按 雅黑粗→雅黑→黑体 依次找，都没有就用 PIL 默认字体")
    args = ap.parse_args()

    def _pick_font(user_path: str) -> str:
        """字体回退：精简版 Windows 不一定装了雅黑粗体，硬编码会直接报错。"""
        if user_path:
            return user_path
        # 用 %WINDIR%：Windows 不在 C 盘的机器（少见但存在）也要能找到字体
        win_dir = Path(os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:/Windows")
        for name in ("msyhbd.ttc", "msyh.ttc", "SimHei.ttf", "simhei.ttf"):
            fp = win_dir / "Fonts" / name
            if fp.is_file():
                return str(fp)
        return ""

    args.font = _pick_font(args.font)

    root = Path(args.out)
    emo_dir = root / "openmoji"
    zh_dir = root / "中文强调"
    emo_dir.mkdir(parents=True, exist_ok=True)
    records, errors = [], []

    codes = DEFAULT_CODES
    if args.codes:
        codes = {c.strip(): c.strip() for c in args.codes.split(",") if c.strip()}

    try:
        from PIL import Image
    except ImportError:
        Image = None

    if not args.no_emoji:
        context = ctx(args.insecure)
        for code, desc in codes.items():
            url = RAW.format(code=code)
            try:
                b = dl(url, context)
                if Image is not None:
                    im = Image.open(io.BytesIO(b))
                    if im.mode != "RGBA":
                        im = im.convert("RGBA")
                    p = emo_dir / f"贴纸_{code}.png"
                    im.save(p)
                    size, alpha = list(im.size), list(im.getchannel("A").getextrema())
                else:
                    p = emo_dir / f"贴纸_{code}.png"
                    p.write_bytes(b)
                    size, alpha = None, None
                records.append({
                    "file": p.as_posix(), "name": desc, "code": code,
                    "source_url": url, "license": "CC BY-SA 4.0 (OpenMoji)",
                    "size": size, "alpha_range": alpha, "bytes": len(b),
                })
            except Exception as exc:  # noqa: BLE001
                errors.append({"code": code, "error": f"{type(exc).__name__}: {exc}"[:200]})

    if not args.no_zh:
        try:
            from PIL import Image, ImageDraw, ImageFont
            W, H = 1000, 300
            if args.font:
                font = ImageFont.truetype(args.font, 130)
            else:
                # 一个中文字体都没有时别崩，用 PIL 内置字体出图（会是方框，但流程不断）
                print("警告：没找到中文字体，中文贴纸用 PIL 默认字体渲染，可能显示方框")
                font = ImageFont.load_default()
            for i, (text, bg, fg) in enumerate(ZH_STYLES, 1):
                im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
                d = ImageDraw.Draw(im)
                bb = d.textbbox((0, 0), text, font=font)
                tw = bb[2] - bb[0]
                d.rounded_rectangle((30, 34, W - 10, H - 6), radius=58, fill=(0, 0, 0, 110))
                d.rounded_rectangle((20, 20, W - 20, H - 20), radius=58, fill=bg,
                                    outline=(255, 255, 255, 255), width=8)
                tx = (W - tw) // 2
                ty = (H - (bb[3] - bb[1])) // 2 - bb[1] - 8
                stroke = (0, 0, 0, 190) if sum(fg[:3]) > 420 else (255, 255, 255, 150)
                d.text((tx, ty), text, font=font, fill=fg, stroke_width=3, stroke_fill=stroke)
                p = zh_dir / f"中文贴纸_{i:02d}_{text}.png"
                im.save(p)
                records.append({
                    "file": p.as_posix(), "name": f"中文强调贴纸「{text}」", "code": None,
                    "source_url": "本地程序化生成（PIL）", "license": "自制，无第三方素材",
                    "size": [W, H], "alpha_range": [0, 255], "bytes": p.stat().st_size,
                })
        except ImportError:
            errors.append({"stage": "zh", "error": "缺 Pillow，中文贴纸未生成（pip install pillow）"})
        except OSError as exc:
            errors.append({"stage": "zh", "error": f"字体不可用：{args.font} / {exc}"})

    reg = {
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": "OpenMoji https://openmoji.org/ (GitHub hfg-gmuend/openmoji, color/618x618)",
        "license_note": "CC BY-SA 4.0：署名 + 相同方式共享；商用前请确认团队许可政策",
        "download_note": "Python urllib 直连 raw.githubusercontent.com；curl 在 Windows 常报 "
                         "CRYPT_E_NO_REVOCATION_CHECK，故不用 curl",
        "count": len(records),
        "items": records,
        "errors": errors,
    }
    reg_path = root / "贴纸登记表.json"
    reg_path.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps({"ok": not errors or len(records) > 0, "out": root.as_posix(),
                      "count": len(records), "errors": errors,
                      "register": reg_path.as_posix()}, ensure_ascii=False, indent=2))
    return 0 if records else 2


if __name__ == "__main__":
    sys.exit(main())
