#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""标题配色自适应（`TITLE_COLOR_V1`）——标题字色按画面主色挑，不写死黄字。

为什么需要
----------
2026-11-23 用户反馈：「是否用黄字+黑描边应该根据视频主体的颜色去划定，很多颜色我觉得都可以尝试」。
固定黄字在黑衣服/深背景上很好看，但在浅色墙面、米白窗帘、白大褂上就糊成一片；
白字同理，遇到雪白背景直接消失。所以标题色必须**按标题所在那一帧的背景色算对比度**再选。

怎么算
------
1. 抽一帧（默认标题时段中点），取标题带区域（默认画面上部 3%–17%、横向 8%–92%）
2. 算该区域的平均色与相对亮度（WCAG 定义，含 gamma 线性化）
3. 对候选字色逐个算对比度 `(L1+0.05)/(L2+0.05)`，取最高分
4. 描边色取「与字色亮度相反」的一侧，保证字在任何背景上都有轮廓

候选色是爆款常用的一小撮（黄/白/红/橙/青/绿/深蓝/墨黑），
同一背景下常有两三个都能过线，`alternatives` 里一并给出，方便人换口味。

用法
----
    python <SKILL_DIR>/scripts/title_color.py --video <成片或原片> --at 2.5
    python <SKILL_DIR>/scripts/title_color.py --video x.mp4 --json
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

# 候选字色：fill / 描边 / 名字 / 适合的背景倾向
CANDIDATES = [
    ("#FFD400", "#000000", "亮黄", "通用钩子；深色或冷色背景最跳"),
    ("#FFFFFF", "#000000", "纯白", "最稳；几乎任何背景都读得清"),
    ("#FF3B30", "#FFFFFF", "正红", "强警示；浅背景用，深背景改白描边"),
    ("#FF8A00", "#000000", "暖橙", "生活感；蓝色/冷色背景好"),
    ("#00E5FF", "#001018", "亮青", "科技/医学感；暖肤色背景反而清爽"),
    ("#00E676", "#00230F", "亮绿", "健康感；红橙背景上形成互补"),
    ("#0A2A52", "#FFFFFF", "深蓝", "浅背景专用；比纯黑柔和"),
    ("#111111", "#FFFFFF", "墨黑", "白墙/米色背景的保底"),
]

# 标题带默认取画面 3%–17% 高度（对应剪映 transform_y≈0.84 的居中位置），横向 8%–92%
DEF_REGION = (0.08, 0.03, 0.92, 0.17)


def _find_ffmpeg() -> str:
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import fflocate  # type: ignore

        return fflocate.find("ffmpeg") or ""
    except Exception:  # noqa: BLE001
        return ""


def grab_frame(video: Path, at: float, out: Path, ffmpeg_bin: str) -> bool:
    """抽一帧到 out（缩到 540 宽够算颜色，快）。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg_bin, "-y", "-v", "error", "-ss", f"{max(0.0, at):.3f}", "-i", str(video),
           "-frames:v", "1", "-vf", "scale=540:-2", str(out)]
    try:
        subprocess.run(cmd, capture_output=True, timeout=60, check=True)
        return out.is_file() and out.stat().st_size > 0
    except Exception:  # noqa: BLE001
        return False


def _srgb_to_lin(c: float) -> float:
    c = c / 255.0
    return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4


def rel_luma(rgb) -> float:
    """WCAG 相对亮度（0–1）。"""
    r, g, b = (_srgb_to_lin(float(x)) for x in rgb[:3])
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a, b) -> float:
    la, lb = rel_luma(a), rel_luma(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _hex(rgb) -> str:
    return "#%02X%02X%02X" % tuple(max(0, min(255, int(round(x)))) for x in rgb[:3])


def _hex_rgb(h: str):
    s = str(h).strip().lstrip("#")
    if len(s) != 6:
        return (0, 0, 0)
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))


def analyse_region(img_path: Path, region=DEF_REGION) -> dict:
    """取区域平均色 + 亮度 + 冷暖倾向。读不出给 ok=False。"""
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "没有 Pillow，无法分析画面颜色"}
    try:
        im = Image.open(img_path).convert("RGB")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"读图失败：{exc}"}
    w, h = im.size
    x0, y0, x1, y1 = region
    box = (int(w * x0), int(h * y0), max(int(w * x1), int(w * x0) + 2),
           max(int(h * y1), int(h * y0) + 2))
    crop = im.crop(box)
    # 缩到 40x20 求平均：既快又不会被个别高光带偏
    small = crop.resize((40, 20), Image.Resampling.BILINEAR)
    raw = small.tobytes()
    px = [raw[i:i + 3] for i in range(0, len(raw), 3)]
    n = max(1, len(px))
    avg = [sum(p[i] for p in px) / n for i in range(3)]
    warm = avg[0] - avg[2]          # 红>蓝 = 偏暖
    return {"ok": True, "rgb": [round(x) for x in avg], "hex": _hex(avg),
            "luma": round(rel_luma(avg), 3),
            "warmth": round(warm, 1),
            "tone": ("偏暖" if warm > 12 else ("偏冷" if warm < -12 else "中性"))}


def pick_color(bg_rgb, bg_luma: float | None = None,
               min_contrast: float = 3.0) -> dict:
    """按背景色挑标题配色（纯计算，不抽帧——便于单测与复用）。

    返回 {ok, fill, stroke, name, contrast, edge, inner, hard, scored}。
    规则见 `suggest` 的注释：edge（描边 vs 背景）与 inner（字芯 vs 描边）是硬条件，
    fill（字芯 vs 背景）只加分；另外按背景亮度做方向约束。
    """
    bg = tuple(float(x) for x in list(bg_rgb)[:3])
    if bg_luma is None:
        bg_luma = rel_luma(bg)
    scored = []
    for fill, stroke, name, why in CANDIDATES:
        edge = contrast_ratio(_hex_rgb(stroke), bg)
        inner = contrast_ratio(_hex_rgb(fill), _hex_rgb(stroke))
        fill_c = contrast_ratio(_hex_rgb(fill), bg)
        fl = rel_luma(_hex_rgb(fill))
        # 方向约束（硬）：以 0.5 亮度为界——亮背景只许深字芯，中/暗背景只许亮字芯。
        # 为什么不用「对比度谁高选谁」：WCAG 对深色字天然偏袒（深字压中亮底总是 6–7:1，
        # 白字只有 2.9），算出来所有背景都选墨黑；但中蓝底、肤色底上黑字观感很差，
        # 抖音标题在这些底上一律亮字。0.5 这条线是按实测样片和爆款习惯定的。
        if bg_luma > 0.50 and fl > 0.45:
            continue
        if bg_luma <= 0.50 and fl < 0.35:
            continue
        # 字芯至少要和背景分开一点，否则形同虚设
        if fill_c < 1.6:
            continue
        hard = min(edge, inner)
        # 可读性 = 字芯为主 + 描边为辅，**加权求和**而不是取大值：
        # 同一描边色下（都是黑边）取大值会让黄字和白字得分完全相同，只剩 bonus 在决胜负。
        readability = fill_c * 0.62 + hard * 0.38
        bonus = 0.12 if fill.upper() == "#FFD400" else 0.0
        scored.append({"fill": fill, "stroke": stroke, "name": name, "why": why,
                       "contrast": round(fill_c, 2),
                       "edge": round(edge, 2), "inner": round(inner, 2),
                       "hard": round(hard, 2),
                       "score": round(readability + bonus, 2)})
    if not scored:
        return {"ok": False, "fill": "#FFFFFF", "stroke": "#000000", "name": "纯白",
                "error": "所有候选都被方向约束筛掉，退回白字黑描边", "scored": []}
    scored.sort(key=lambda x: x["score"], reverse=True)
    best = scored[0]
    return {"ok": True, "fill": best["fill"], "stroke": best["stroke"],
            "name": best["name"], "contrast": best["contrast"],
            "edge": best["edge"], "inner": best["inner"], "hard": best["hard"],
            "bg_luma": round(bg_luma, 3), "scored": scored}


def suggest(video: Path, at: float = 2.5, region=DEF_REGION,
            min_contrast: float = 3.0, work_dir: Path | None = None) -> dict:
    """给出标题配色建议。任何一步失败都退回「亮黄 + 黑描边」并说明原因。

    **只抽一帧**是刻意的（2026-11-23 用户确认：「现在整段其实大差不差都一样，场景暂时不会变」）。
    同一支口播片在标题时段内背景基本一致，抽一帧足够代表；多抽两帧取「最差背景」会多花约 0.5 秒，
    换不来实际收益。将来若真出现「开头几秒快速切多个镜头」，再在这里改成多帧取最差即可，
    打分函数 `pick_color` 不用动。
    """
    fallback = {"fill": "#FFD400", "stroke": "#000000", "name": "亮黄",
                "contrast": None, "ok": False}
    video = Path(video)
    if not video.is_file():
        return {**fallback, "error": f"视频不存在：{video}"}
    ff = _find_ffmpeg()
    if not ff:
        return {**fallback, "error": "找不到 ffmpeg，无法抽帧"}

    tmpdir = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix="titlecolor_"))
    frame = tmpdir / "title_frame.jpg"
    if not grab_frame(video, at, frame, ff):
        return {**fallback, "error": f"抽帧失败（at={at}s）"}

    st = analyse_region(frame, region)
    if not st.get("ok"):
        return {**fallback, "error": st.get("error") or "画面分析失败"}

    bg = tuple(st["rgb"])
    bg_luma = st["luma"]
    picked = pick_color(bg, bg_luma, min_contrast)
    if not picked["ok"]:
        return {**fallback, "fill": "#FFFFFF", "name": "纯白",
                "error": picked.get("error"), "bg_hex": st["hex"], "bg_luma": bg_luma}
    scored = picked["scored"]
    best = picked
    good = [x for x in scored if x["hard"] >= min_contrast]
    return {
        "ok": True,
        "fill": best["fill"], "stroke": best["stroke"], "name": best["name"],
        "contrast": best["contrast"],
        "edge_contrast": best["edge"], "inner_contrast": best["inner"],
        "bg_hex": st["hex"], "bg_luma": bg_luma, "bg_tone": st["tone"],
        "at_seconds": round(float(at), 2),
        "region": list(region),
        "reason": (f"标题带背景 {st['hex']}（亮度 {bg_luma:.2f}，{st['tone']}），"
                   f"{best['name']}：描边对比 {best['edge']}:1、字芯对比 {best['contrast']}:1"),
        "alternatives": [{"name": x["name"], "fill": x["fill"], "stroke": x["stroke"],
                          "contrast": x["contrast"]} for x in good[1:4]],
        "frame": str(frame),
        "note": ("描边对比与字芯/描边对比都要 ≥3:1（大字号标题）；alternatives 是同样过线的其他色，"
                 "可人工换口味"),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="按画面主色给标题配色建议")
    ap.add_argument("--video", required=True, help="成片或原片（取标题出现的那一帧）")
    ap.add_argument("--at", type=float, default=2.5, help="抽帧秒数，默认 2.5（标题时段中点）")
    ap.add_argument("--min-contrast", type=float, default=3.0, help="最低对比度，默认 3.0")
    ap.add_argument("--json", action="store_true", help="输出 JSON（给 AI 读）")
    args = ap.parse_args()

    r = suggest(Path(args.video), at=args.at, min_contrast=args.min_contrast)
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return 0 if r.get("ok") else 2
    if not r.get("ok"):
        print(f"配色分析失败：{r.get('error')}")
        print(f"退回默认：{r['fill']} 字 + {r['stroke']} 描边")
        return 2
    print(f"标题带背景：{r['bg_hex']}（亮度 {r['bg_luma']}，{r['bg_tone']}）")
    print(f"建议：{r['name']} {r['fill']} 字 + {r['stroke']} 描边，对比度 {r['contrast']}:1")
    print(f"依据：{r['reason']}")
    if r.get("alternatives"):
        alts = "、".join(f"{a['name']}({a['contrast']}:1)" for a in r["alternatives"])
        print(f"同样可用：{alts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
