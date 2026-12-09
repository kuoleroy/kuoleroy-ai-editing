#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""字幕卡生成（SUBTITLE_CARD_V1）——把文案里的「字幕：xxx」画成整屏文字卡。

解决什么问题
------------
同事有一类片子是「字幕卡 + 医生入画说两个字」交替，比如：

    字幕：1.化妆、染发建议康复期稳定时候染发，不要频繁，注意对苯二胺和间苯二酚
    医生：可以
    字幕：2.狂吃补品
    医生：不可以!

医生只负责点头/摇头，「信息全在卡上」。以前只能人工做图，现在脚本生成，
能直接当插入素材进工程。

拆两层（用户 2026-11-26：「字幕长的可以上下做分割」）
--------------------------------------------------
一条字幕拆成「上半大字（序号+名词短语）」+「下半小字（说明）」：

    1.化妆、染发                        ← 大字，一眼看到
    建议康复期稳定时候染发，不要频繁      ← 小字，细节
    注意对苯二胺和间苯二酚

拆的规则：序号后、第一个谓词（建议/不要/要/注意/别/需/可…）之前算标题，
其余算说明；找不到谓词就按 12 字断。实测这条文案 5 条全拆对。

用法
----
    # 直接给一条文字，出一张卡
    python scripts/make_cards.py --text "1.化妆、染发建议康复期稳定时候…" --out ./card1.png

    # 从文案文件批量出（每行一个「字幕：」）
    python scripts/make_cards.py --script 文案.txt --out-dir ./卡片

    # 只拆不画（校对拆分位置用）
    python scripts/make_cards.py --script 文案.txt --split-only
"""
import argparse
import json
import re
import sys
from pathlib import Path

# 谓词开头：出现在这里就断开当说明。顺序敏感——长的放前面（"建议"优先于"要"）。
SPLIT_WORDS = ("建议", "千万不要", "不要", "注意", "记得", "尽量", "最好",
               "别", "要", "需", "可", "千万", "一定")
# 序号：1. 1、 1) （1）
NUM_RE = re.compile(r"^\s*[（(]?\s*(\d+)\s*[）)]?\s*[.、．]\s*")

CARD_W, CARD_H = 1080, 1920
MARGIN = 110


def split_card(text: str, max_title: int = 12) -> tuple:
    """一条字幕 → (上半大字, 下半小字)。

    上半 = 序号 + 名词短语；下半 = 谓词往后的说明。
    """
    t = (text or "").strip()
    m = NUM_RE.match(t)
    num, body = (m.group(0).strip(), t[m.end():]) if m else ("", t)
    if num and not num.endswith((".", "、", "．", ")", "）")):
        num += "."
    for w in SPLIT_WORDS:
        i = body.find(w)
        if 2 <= i <= max_title:
            return (num + body[:i]).strip(), body[i:].strip()
    if len(body) > max_title:
        return (num + body[:max_title]).strip(), body[max_title:].strip()
    return (num + body).strip(), ""


def wrap(text: str, font, max_w: int) -> list:
    """按标点优先折行。

    逐字量的版本会把「不要频繁」断成「不要频 / 繁」，读起来别扭；
    所以先按标点切句，句子放得下就整句上，放不下再逐字断。
    """
    parts = [x for x in re.split(r"(?<=[，。、！？；：,.!?;:])", text or "") if x]
    lines, cur = [], ""
    for part in parts:
        if font.getlength(cur + part) <= max_w:
            cur += part
            continue
        if cur:
            lines.append(cur)
            cur = ""
        if font.getlength(part) <= max_w:
            cur = part
            continue
        # 单句仍超宽 → 逐字断
        tmp = ""
        for ch in part:
            if font.getlength(tmp + ch) <= max_w:
                tmp += ch
            else:
                lines.append(tmp)
                tmp = ch
        cur = tmp
    if cur:
        lines.append(cur)
    return lines


def find_font(bold: bool = True) -> str:
    cands = (["C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/msyh.ttc"]
             if bold else ["C:/Windows/Fonts/msyh.ttc"])
    for c in cands:
        if Path(c).is_file():
            return c
    return ""      # 交给 PIL 用默认字体（会很小，但能出图）


def make_card(title: str, detail: str, out: Path, theme: dict | None = None) -> dict:
    """画一张 1080x1920 的卡。返回 {ok, path, title, detail}。"""
    from PIL import Image, ImageDraw, ImageFont

    th = theme or {}
    bg = th.get("bg") or (16, 42, 67)          # 深蓝
    fg = th.get("fg") or (255, 255, 255)
    accent = th.get("accent") or (255, 205, 60)  # 序号用亮黄
    sub = th.get("sub") or (222, 230, 238)

    img = Image.new("RGB", (CARD_W, CARD_H), bg)
    d = ImageDraw.Draw(img)

    fp_b = find_font(True)
    fp_r = find_font(False)
    # 标题字号按字数自适应：4 字用 150，12 字用 96
    t_len = max(len(title), 1)
    t_size = int(min(150, max(88, 150 - (t_len - 4) * 6)))
    f_title = ImageFont.truetype(fp_b, t_size) if fp_b else ImageFont.load_default()
    f_detail = ImageFont.truetype(fp_r, 56) if fp_r else ImageFont.load_default()

    inner = CARD_W - MARGIN * 2
    title_lines = wrap(title, f_title, inner)

    # 垂直居中整块
    line_h = int(t_size * 1.28)
    title_block = line_h * len(title_lines)
    detail_lines = wrap(detail, f_detail, inner) if detail else []
    d_line_h = 84
    detail_block = d_line_h * len(detail_lines)
    gap = 90 if detail_lines else 0
    total = title_block + gap + detail_block
    y = max(int(CARD_H * 0.30), (CARD_H - total) // 2)

    for ln in title_lines:
        w = f_title.getlength(ln)
        d.text(((CARD_W - w) / 2, y), ln, font=f_title, fill=accent if ln == title_lines[0] else fg)
        y += line_h
    if detail_lines:
        y += gap
        for ln in detail_lines:
            w = f_detail.getlength(ln)
            d.text(((CARD_W - w) / 2, y), ln, font=f_detail, fill=sub)
            y += d_line_h

    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    return {"ok": True, "path": str(out), "title": title, "detail": detail}


def main() -> int:
    ap = argparse.ArgumentParser(description="字幕卡生成 SUBTITLE_CARD_V1")
    ap.add_argument("--text", default="", help="一条字幕文字（不含「字幕：」前缀也行）")
    ap.add_argument("--script", default="", help="文案文件；只取「字幕：」开头的行")
    ap.add_argument("--out", default="", help="单张输出 png 路径")
    ap.add_argument("--out-dir", default="", help="批量输出目录")
    ap.add_argument("--split-only", action="store_true", help="只打印拆分结果，不画图")
    args = ap.parse_args()

    items = []
    if args.text:
        items.append(args.text)
    if args.script:
        p = Path(args.script)
        if not p.is_file():
            print(json.dumps({"ok": False, "error": f"文案不存在：{p}"}, ensure_ascii=False))
            return 2
        for ln in p.read_text(encoding="utf-8").splitlines():
            s = ln.strip()
            m = re.match(r"^字幕\s*[:：]\s*(.+)$", s)
            if m:
                items.append(m.group(1).strip())
    if not items:
        print(json.dumps({"ok": False, "error": "没找到字幕行（需要「字幕：xxx」或 --text）"},
                         ensure_ascii=False))
        return 2

    if args.split_only:
        out = [{"raw": t, "title": split_card(t)[0], "detail": split_card(t)[1]} for t in items]
        print(json.dumps({"ok": True, "count": len(out), "rows": out}, ensure_ascii=False, indent=2))
        return 0

    results = []
    if args.out and len(items) == 1:
        t, d = split_card(items[0])
        r = make_card(t, d, Path(args.out))
        results.append(r)
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0

    out_dir = Path(args.out_dir or "./卡片")
    for i, t in enumerate(items, 1):
        title, detail = split_card(t)
        r = make_card(title, detail, out_dir / f"card{i:02d}.png")
        results.append(r)
    print(json.dumps({"ok": True, "count": len(results),
                      "dir": str(out_dir), "cards": results}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
