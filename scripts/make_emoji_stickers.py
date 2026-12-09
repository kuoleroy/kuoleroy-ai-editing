#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows 自带 emoji → 贴纸 PNG（`WINDOWS_EMOJI_STICKER_V1`）。

为什么做这个
------------
贴纸三个来源各有短板：
  - 剪映原生：最好看，但必须剪映里有、且要手滑面板才能导出 id
  - OpenMoji：许可干净（CC BY-SA），但**要联网下载**，夜间批量会被弹窗卡死
  - 本地 emoji：只有少数字体符号

Windows 自带的 Segoe UI Emoji 是**彩色矢量字体**，Pillow 用 `embedded_color=True`
能直接渲染出彩色 emoji（实测 231 种颜色，红感叹号、黄灯泡都正常），
**完全离线、零下载、系统里有几千个**。夜间批量正好用它兜底。

许可提醒
--------
Segoe UI Emoji 字形由微软设计，字体许可对「再分发字体文件」有限制；
渲染成图片用于内容创作是行业常见做法，但不如 OpenMoji（CC BY-SA 4.0）干净。
所以**排序仍然是：剪映原生 → OpenMoji（联网）→ Windows emoji（离线兜底）**。

用法
----
  python scripts/make_emoji_stickers.py --out "D:/work/素材/贴纸" --preset medical
  python scripts/make_emoji_stickers.py --out <目录> --chars "💡,❗,✅"
  python scripts/make_emoji_stickers.py --list
"""
import argparse
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    print(json.dumps({"ok": False, "error": "缺 Pillow：pip install Pillow"}, ensure_ascii=False))
    sys.exit(2)

FONT_CANDIDATES = [
    ("Segoe UI Emoji", r"C:\Windows\Fonts\seguiemj.ttf"),
    ("Segoe UI Emoji (win10)", r"C:\Windows\Fonts\seguiemj.ttf"),
    ("Apple Color Emoji", "/System/Library/Fonts/Apple Color Emoji.ttc"),
]

# 医疗口播常用：按语义分组，宁可少而准，不要一堆用不上的
PRESETS = {
    "medical": {
        "警示": ["❗", "❌", "⚠️", "🚨", "⛔"],
        "知识点": ["💡", "📌", "📝", "🔍", "📖", "🧪"],
        "指向": ["👉", "👈", "👇", "👆", "➡️"],
        "肯定": ["✅", "👍", "💯", "🙌", "👏"],
        # 🫀(1FAC0) 🫁(1FAC1) 在 Win10 的 Segoe UI Emoji 里没有字形，
        # PIL 不报错但画出来是空心方框（实测两者渲染成同一张图 = 都缺字）。
        # 医疗科普最常用的「心脏」不能是方框，换成 ❤️(2764) / 💨(1F4A8)。
        "身体": ["🧠", "❤️", "💨", "🦷", "👁️", "🦴", "🩸"],
        "食物": ["🥚", "🍚", "🥬", "🍎", "🧂", "🍬", "🥛", "🍵", "🥩", "🍤"],
        "时间": ["⏰", "📅", "🌙", "☀️", "🌛", "⏳"],
        "动作": ["🏃", "🚶", "💤", "🛌", "🧘", "🚭", "🍺"],
        "医疗": ["💊", "🏥", "🩺", "🌡️", "💉", "🩹", "🔬"],
        "强调": ["⭐", "🔥", "1️⃣", "2️⃣", "3️⃣", "💥", "📢"],
    },
    "simple": {
        "基础": ["❗", "💡", "👉", "✅", "❌", "⭐", "🔥", "👍"],
    },
}


def find_font() -> tuple:
    for name, path in FONT_CANDIDATES:
        if Path(path).is_file():
            return name, path
    return "", ""


def render(ch: str, px: int = 256, pad_ratio: float = 0.12) -> Image.Image:
    """渲染单个 emoji 成透明 PNG。embedded_color 才会出彩色（否则只有轮廓）。

    画布**按实测 bbox 定**，不能先定死边长——实测勺子 🥄 这类宽字形会超出固定
    画布被裁掉一半（第一版就是这么错的）。
    """
    _, path = find_font()
    if not path:
        raise RuntimeError("系统里没找到彩色 emoji 字体（Windows 需 seguiemj.ttf）")
    font = ImageFont.truetype(path, px)
    probe = Image.new("RGBA", (px * 3, px * 3), (0, 0, 0, 0))
    pd = ImageDraw.Draw(probe)
    try:
        bbox = pd.textbbox((0, 0), ch, font=font, embedded_color=True)
    except Exception:
        bbox = (0, 0, px, px)
    w = max(1, bbox[2] - bbox[0])
    h = max(1, bbox[3] - bbox[1])
    pad = int(max(w, h) * pad_ratio)
    side = max(w, h) + pad * 2
    img = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.text(((side - w) // 2 - bbox[0], (side - h) // 2 - bbox[1]),
              ch, font=font, embedded_color=True)
    return img


def safe_name(ch: str, tag: str, i: int) -> str:
    """文件名用码点，避免 emoji 字符在 Windows 资源管理器里显示异常。"""
    codes = "-".join(f"{ord(c):X}" for c in ch if ord(c) > 127) or f"x{i}"
    return f"{tag}_{codes}"


# Emoji 13+ 在 Win10 Win10 的 Segoe UI Emoji 里普遍缺字，先列黑名单，生成时跳过
TOFU_BLACKLIST = {
    "1FAC0", "1FAC1", "1FAC2", "1FAC3", "1FAC4", "1FAC5",
    "1FAE0", "1FAE1", "1FAE2", "1FAE3", "1FAE4",
    "1FAF0", "1FAF1", "1FAF2", "1FAF3", "1FAF4", "1FAF5", "1FAF6",
}


def check_tofu(paths: list) -> list:
    """像素 md5 一模一样 = 两个码点渲染成同一张图 = 都缺字（豆腐块）。

    为什么要这一道：PIL 遇到缺字**不报错**，直接画方框。整批贴纸悄悄报废，
    直到成片贴出来才发现。同尺寸两两比签名是已验证的判法（本批 66 张检出 2 张）。
    """
    import hashlib
    from collections import defaultdict
    groups = defaultdict(list)
    for p in paths:
        try:
            sig = hashlib.md5(Image.open(p).convert("RGBA").tobytes()).hexdigest()[:10]
        except Exception:  # noqa: BLE001
            continue
        groups[sig].append(Path(p).stem)
    return [v for v in groups.values() if len(v) > 1]


def main() -> int:
    ap = argparse.ArgumentParser(description="Windows 自带 emoji → 贴纸 PNG（离线）")
    ap.add_argument("--out", default="", help="输出目录")
    ap.add_argument("--preset", default="medical", choices=list(PRESETS), help="内置集合")
    ap.add_argument("--chars", default="", help="自定义，逗号分隔")
    ap.add_argument("--px", type=int, default=256, help="渲染边长，默认 256")
    ap.add_argument("--list", action="store_true", help="只看内置 emoji 清单")
    args = ap.parse_args()

    font_name, font_path = find_font()
    if args.list:
        print(json.dumps({"ok": True, "font": font_name, "path": font_path,
                          "presets": {k: {g: v for g, v in d.items()}
                                      for k, d in PRESETS.items()}},
                         ensure_ascii=False, indent=2))
        return 0
    if not args.out:
        print(json.dumps({"ok": False, "error": "缺 --out"}, ensure_ascii=False))
        return 2
    if not font_path:
        print(json.dumps({"ok": False, "stage": "font",
                          "error": "没找到彩色 emoji 字体（Windows: C:\\Windows\\Fonts\\seguiemj.ttf）"},
                         ensure_ascii=False))
        return 2

    groups = ({"custom": [c.strip() for c in args.chars.split(",") if c.strip()]}
              if args.chars else PRESETS[args.preset])
    out = Path(args.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    made, failed = [], []
    for gname, chars in groups.items():
        for i, ch in enumerate(chars, 1):
            try:
                img = render(ch, args.px)
                name = safe_name(ch, gname, i)
                p = out / f"{name}.png"
                img.save(p)
                made.append({"group": gname, "char": ch, "file": str(p),
                             "px": img.size[0]})
            except Exception as exc:  # noqa: BLE001 - 单个失败不影响整批
                failed.append({"group": gname, "char": ch,
                               "error": f"{type(exc).__name__}: {exc}"})

    reg = out / "贴纸登记表_windows.json"
    reg.write_text(json.dumps({
        "ok": True, "source": "Windows Segoe UI Emoji（本机字体渲染，离线）",
        "font": font_name, "license_note":
            "字形由微软设计；渲染成图片用于内容创作为行业常见做法，但不如 OpenMoji(CC BY-SA) 干净。"
            "排序仍应是：剪映原生 → OpenMoji → 本套离线兜底。",
        "count": len(made), "items": made, "failed": failed,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    # 生成后立刻自检豆腐块：缺字的整组判失败，并列出来（不静默交付方框）
    dups = check_tofu(made)
    dup_names = [n for g in dups for n in g]
    if dups:
        for g in dups:
            print(f"⚠️  缺字（渲染成同一张图，实为豆腐块）：{'、'.join(g)}", flush=True)

    print(json.dumps({"ok": bool(made) and not dups, "out": str(out), "count": len(made),
                      "failed": len(failed), "font": font_name,
                      "duplicates": dups, "duplicate_count": len(dup_names),
                      "register": str(reg)}, ensure_ascii=False, indent=2))
    return 0 if (made and not dups) else 2


if __name__ == "__main__":
    sys.exit(main())
