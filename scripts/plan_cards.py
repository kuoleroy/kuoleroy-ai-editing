#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""字幕卡编排（PLAN_CARDS_V1）——把「字幕：xxx / 医生：可以」的文案拆成卡片清单。

场景（用户 2026-11-26 给的原型）
------------------------------
    乳腺癌患者这些事能不能做?
    字幕：1.化妆、染发建议康复期稳定时候染发，不要频繁，注意对苯二胺和间苯二酚
    医生：可以
    字幕：2.狂吃补品
    医生：不可以!
    ...

医生只负责入画说两个字，信息全在卡上。这条片子的节奏是：

    卡片1 → 医生入画「可以」→ 卡片2 → 医生入画「不可以!」→ …

所以需要：
1. 把每条「字幕：」拆成 (大字标题, 小字说明) —— 和 make_cards 同一套拆分规则
2. 把每条「医生：」记下来，和走位图谱的 dwell 段按顺序配对
3. 数量对不上就明确报警（不猜）

输出
----
    {"ok": true, "title": "...", "cards": [{"title","detail","line"}],
     "doctor_lines": ["可以","不可以!"...], "units": 5,
     "aligned": true/false, "warnings": [...]}

用法
----
    python scripts/plan_cards.py --script 文案.txt --walkin 输出/走位/走位图谱.json \\
        --out 输出/字幕卡/卡片清单.json
"""
import argparse
import json
import re
import sys
from pathlib import Path

# 和 make_cards.py 保持一致：序号后、第一个谓词之前算标题
SPLIT_WORDS = ("建议", "千万不要", "不要", "注意", "记得", "尽量", "最好",
               "别", "要", "需", "可", "千万", "一定")
NUM_RE = re.compile(r"^\s*[（(]?\s*(\d+)\s*[）)]?\s*[.、．]\s*")
CARD_RE = re.compile(r"^字幕\s*[:：]\s*(.+)$")
DOC_RE = re.compile(r"^(?:医生|口播|医生口播)\s*[:：]\s*(.+)$")


def split_card(text: str, max_title: int = 12) -> tuple:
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


def voiced_windows(video: str, a: float, b: float, noise: str = "-32dB",
                   min_sil: float = 0.25) -> list:
    """用 ffmpeg silencedetect 找 [a,b] 区间里**真正有声音**的时间窗。

    为什么不用 ASR 词时间：这条片子的 ASR 只认出 3 个词，且「可以」被判在 0.00s
    （走位还没开始），完全是幻觉。静音检测拿到的是物理事实：
    每段只有 0.5 秒有声，其余都是走路。
    """
    import subprocess
    import shutil
    ff = shutil.which("ffmpeg") or ""
    if not ff:
        for c in (r"D:/work/tools/kuoleroy-deps-v2.109-py313/ffmpeg/ffmpeg.exe",):
            if Path(c).is_file():
                ff = c
                break
    if not ff:
        return []
    r = subprocess.run([ff, "-v", "info", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}",
                        "-i", video, "-vn", "-af",
                        f"silencedetect=noise={noise}:d={min_sil}", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    txt = r.stderr or ""
    marks = []
    for m in re.finditer(r"silence_start: ([\d.]+)", txt):
        marks.append((float(m.group(1)), "s"))
    for m in re.finditer(r"silence_end: ([\d.]+)", txt):
        marks.append((float(m.group(1)), "e"))
    marks.sort()
    voiced, cur, dur = [], 0.0, b - a
    for tt, kind in marks:
        if kind == "s":
            if tt - cur > 0.15:
                voiced.append((cur + a, tt + a))
            cur = tt
        else:
            cur = max(cur, tt)
    if dur - cur > 0.15:
        voiced.append((cur + a, a + dur))
    return voiced


def load_units(path: str) -> list:
    if not path:
        return []
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for u in d.get("units") or []:
        try:
            out.append({"no": u.get("no"), "dwell_start": float(u.get("dwell_start") or 0),
                        "dwell_end": float(u.get("dwell_end") or 0),
                        "in_start": float(u.get("in_start") or 0),
                        "clip_in": float(u.get("clip_in") or 0),
                        "clip_out": float(u.get("clip_out") or 0)})
        except (TypeError, ValueError):
            continue
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="字幕卡编排 PLAN_CARDS_V1")
    ap.add_argument("--script", required=True, help="文案 txt（含「字幕：/医生：」）")
    ap.add_argument("--walkin", default="", help="走位图谱 json（用来配对医生台词）")
    ap.add_argument("--video", default="",
                    help="原片 mp4：给了就用静音检测把花字卡到「真正说话的 0.5 秒」上，"
                         "而不是整段 4 秒都挂；不给则按整段显示")
    ap.add_argument("--out", default="", help="输出 json 路径")
    ap.add_argument("--max-title", type=int, default=12, help="标题最多几个字（超出按此断）")
    args = ap.parse_args()

    p = Path(args.script)
    if not p.is_file():
        print(json.dumps({"ok": False, "error": f"文案不存在：{p}"}, ensure_ascii=False))
        return 2
    lines = p.read_text(encoding="utf-8").splitlines()

    title, cards, doctor_lines = "", [], []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        m = CARD_RE.match(s)
        if m:
            t, d = split_card(m.group(1), args.max_title)
            cards.append({"title": t, "detail": d, "line": s})
            continue
        m = DOC_RE.match(s)
        if m:
            doctor_lines.append(m.group(1).strip())
            continue
        if not title and not cards:
            title = s          # 第一条非标记行当标题

    units = load_units(args.walkin)
    warnings = []
    aligned = None
    if units:
        aligned = len(units) == len(cards)
        if len(units) != len(cards):
            warnings.append(f"卡片 {len(cards)} 张 ≠ 走位单元 {len(units)} 段："
                            f"按顺序配对，多出的卡片接在最后、多的单元不加卡")
        if doctor_lines and len(doctor_lines) != len(units):
            warnings.append(f"医生台词 {len(doctor_lines)} 条 ≠ 走位单元 {len(units)} 段")
    elif doctor_lines:
        warnings.append("没给走位图谱：卡片和医生台词只按顺序排，不做时间配对")

    # 卡片模式的分段表：**直接按走位单元切**，不走 ASR。
    # 为什么必须这样：医生在这种片子里只说了「可以/不可以」几个字，ASR 词级结果只有
    # 3–5 个词，气口剪会把它当成「说到第 2 个词就没了」，剩下 30 多秒全当片尾静音删掉
    # （实测 2026-11-26 C7190：38.88s 被压到 5.6s）。走位图谱的 unit.clip_in/clip_out
    # 才是这段说话的真正边界。
    keep_segments, _t = [], 0.0
    for u in units:
        si, so = u.get("clip_in"), u.get("clip_out")
        try:
            si, so = float(si), float(so)
        except (TypeError, ValueError):
            continue
        if so - si <= 0.05:
            continue
        keep_segments.append({"keep_index": len(keep_segments) + 1,
                              "source_in": round(si, 3), "source_out": round(so, 3),
                              "target_in": round(_t, 3), "duration": round(so - si, 3)})
        _t += so - si

    # 医生台词配时间：按走位单元顺序一一对应。
    # 用途：卡片模式下把「可以/不可以」做成花字压在口播画面上（用户 2026-11-26：
    # 「医生的口播字幕能不能以花字出现，这样与字幕能做好区分」）。
    # 注意不能用 ASR 时间——这条片子 ASR 只认出 2 个词，5 段里 3 段是空的。
    doctor_cards = []
    for _i, _line in enumerate(doctor_lines):
        if _i >= len(keep_segments):
            break
        _k = keep_segments[_i]
        _start, _dur = _k["target_in"], _k["duration"]
        if args.video:
            # 有声区间 → 成片时间：段内偏移 + 该段 target_in
            _vw = voiced_windows(args.video, _k["source_in"], _k["source_out"])
            if _vw:
                _v0, _v1 = max(_vw, key=lambda x: x[1] - x[0])   # 取最长的一段
                _start = _k["target_in"] + (_v0 - _k["source_in"]) - 0.08
                _dur = (_v1 - _v0) + 0.16                        # 前后各留 0.08s 缓冲
        doctor_cards.append({"text": _line,
                             "start": round(max(0.0, _start), 3),
                             "duration": round(max(0.2, _dur), 3),
                             "synced": bool(args.video)})

    out = {"ok": True, "title": title, "card_count": len(cards), "cards": cards,
           "doctor_lines": doctor_lines, "units": units, "aligned": aligned,
           "doctor_cards": doctor_cards,
           "keep_segments": keep_segments,
           "card_mode_duration": round(_t, 3),
           "warnings": warnings}
    if args.out:
        dst = Path(args.out)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        out["written"] = str(dst)
        # 同时写一份标准 时间映射.json（apply_trim 同格式），
        # build_full_draft --trim-map 直接吃，不用再跑气口剪。
        if keep_segments:
            tm = {"duration_before": (units[-1].get("clip_out") if units else 0),
                  "keep_segments": keep_segments, "card_mode": True,
                  "note": "卡片模式：按走位单元切，不走 ASR 气口剪"}
            (dst.parent / "时间映射.json").write_text(
                json.dumps(tm, ensure_ascii=False, indent=2), encoding="utf-8")
            out["trim_map"] = str(dst.parent / "时间映射.json")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
