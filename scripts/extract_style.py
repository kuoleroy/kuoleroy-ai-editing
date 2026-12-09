#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""参考风格提取（STYLE_REPLICA_V1）：优先明文参考工程，读不了退成片，再退公司基线。

用法:
  python <SKILL_DIR>/scripts/extract_style.py \
      --reference <参考工程目录|明文draft.json|成片mp4> \
      [--sample <成片mp4|样片库目录>] [--sample-type oral|live|auto] \
      [--sample-lib <样片库根> --sample-doctor <医生名>] \
      [--out 风格卡.json] [--detect-shots] [--loudness]

样片库（SAMPLE_LIBRARY_V1）：--sample 传目录、或 --sample-lib + --sample-doctor 时，
按原片类型自动取出该医生的口播 / 实拍样片（实拍移动机位优先），并带出对应封面。
团队默认只给样片与封面，不要求剪映工程。

设计要点（重要）:
  - 剪映工程文件常加密（draft_content.json 不是明文）。本脚本**不解密**；读不了就如实降级。
  - 成片永远可读，且已包含比例/滤镜/转场/字幕/音量的最终效果，是更稳的风格源。
  - 成片只能量出 canvas/fps/duration/镜头均值/响度；字体、动画、滤镜名、转场类型无法从像素可靠反推，
    统一放进 needs_visual_review，交给 AI 逐帧目视对齐，不猜。
  - 本脚本纯标准库；读成片需要 ffmpeg/ffprobe（缺失会明确报错，不编数值）。
"""
import fflocate
import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from pick_sample import (pick as pick_sample, pick_from_drafts,
                             find_batch_sample)
except Exception:  # pragma: no cover - 单独拷贝本脚本时降级为纯文件模式
    pick_sample = None
    pick_from_drafts = None
    find_batch_sample = None

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
DRAFT_FILES = ["draft_info.json", "draft_content.json", "draft.json"]
SEC = 1_000_000
BASELINE = {
    "canvas": {"width": 1080, "height": 1920, "fps": 30, "aspect": "9:16"},
    "avg_shot_seconds": 1.9,
    "loudness_lufs": -16.0,
}
VISUAL_ONLY = ["font_family", "font_size", "subtitle_animation",
               "filter_name", "transition_type", "sticker_layout", "bgm_track_name"]


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def which(name: str):
    return shutil.which(name)


def aspect(w, h):
    if not w or not h:
        return None
    from math import gcd
    g = gcd(int(w), int(h)) or 1
    return f"{int(w) // g}:{int(h) // g}"


def parse_rate(value):
    try:
        s = str(value)
        if "/" in s:
            a, b = s.split("/", 1)
            return round(float(a) / float(b), 3) if float(b) else None
        return round(float(s), 3)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def ffprobe_json(path: Path, ffprobe: str):
    cmd = [ffprobe, "-v", "error", "-print_format", "json",
           "-show_streams", "-show_format", str(path)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout or "{}")
    except ValueError:
        return None


def probe_video(path: Path) -> dict:
    ffprobe = fflocate.find("ffprobe")
    if not ffprobe:
        return {"ok": False, "error": "找不到 ffprobe，无法读取成片参数（安装 FFmpeg 后重试）"}
    data = ffprobe_json(path, ffprobe)
    if not data:
        return {"ok": False, "error": "ffprobe 读取失败，请确认这是有效视频文件"}
    streams = data.get("streams", []) or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not v:
        return {"ok": False, "error": "文件没有视频流"}
    dur = None
    try:
        dur = round(float((data.get("format") or {}).get("duration")), 3)
    except (TypeError, ValueError):
        pass
    # 手机竖拍的坑：文件存的是 1920x1080 + rotation=90，**实际显示是 1080x1920**。
    # 只看 width/height 会把竖屏判成横屏，后面按 16:9 裁切/缩放，画面直接拉变形。
    # 实测 2026-11-26 C7190.MP4（同事的走进走出素材）：ffprobe 报 1920x1080、
    # rotation=90，抽出来的帧其实是竖的。
    w, h = v.get("width"), v.get("height")
    rot = 0
    for sd in (v.get("side_data_list") or []):
        if sd.get("rotation") is not None:
            try:
                rot = abs(int(float(sd.get("rotation"))))
            except (TypeError, ValueError):
                pass
    if rot in (90, 270) and w and h:
        w, h = h, w
    return {"ok": True, "width": w, "height": h, "rotation": rot,
            "fps": parse_rate(v.get("r_frame_rate") or v.get("avg_frame_rate")),
            "duration": dur, "has_audio": a is not None}


def detect_shots(path: Path):
    ffmpeg = fflocate.find("ffmpeg")
    if not ffmpeg:
        return None
    cmd = [ffmpeg, "-hide_banner", "-i", str(path), "-filter:v",
           "select='gt(scene,0.35)',showinfo", "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=300)
    except (OSError, subprocess.SubprocessError):
        return None
    times = []
    for line in (r.stderr or "").splitlines():
        if "pts_time:" in line:
            try:
                times.append(float(line.split("pts_time:", 1)[1].split()[0]))
            except (IndexError, ValueError):
                pass
    return sorted(times) if times else None


def measure_loudness(path: Path):
    ffmpeg = fflocate.find("ffmpeg")
    if not ffmpeg:
        return None
    cmd = [ffmpeg, "-hide_banner", "-i", str(path), "-af", "ebur128", "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=300)
    except (OSError, subprocess.SubprocessError):
        return None
    val = None
    for line in (r.stderr or "").splitlines():
        s = line.strip()
        if s.startswith("I:") and "LUFS" in s:
            try:
                val = float(s.split("I:", 1)[1].split("LUFS")[0].strip())
            except (IndexError, ValueError):
                pass
    return val


def _rgb(arr) -> str:
    """剪映颜色是 0–1 浮点数组 → #RRGGBB。"""
    try:
        r, g, b = (max(0, min(255, int(round(float(x) * 255)))) for x in arr[:3])
        return f"#{r:02X}{g:02X}{b:02X}"
    except Exception:  # noqa: BLE001
        return ""


def _text_of(mat: dict) -> str:
    try:
        return str(json.loads(mat.get("content") or "{}").get("text") or "")
    except Exception:  # noqa: BLE001
        return ""


def _pick_subtitle_texts(materials: dict, tracks: list = None) -> list:
    """认出哪条轨是**字幕**——同事的工程和本技能写的工程结构完全不同。

    实测五个组员样板（2026-11-20）踩到的坑：
      ① 轨道 `type` 全是 **`mixed`**（剪映新版混合轨），不是 `text`。
         只找 `type=="text"` 会一条都找不到，然后回退到全部 texts，挑到标题。
      ② 免责声明单段 80 字、标题 30 字，按「平均文本长度」会把它们当字幕。
      ③ 花字轨段数可能比字幕多。

    所以改成：**不看 type，直接看每段的 material_id 是不是文本材质**，然后按
    「段数多 + 单段长度适中（3–40 字）+ 贯穿全片」挑，长文本（免责/正文）直接排除。
    """
    texts = materials.get("texts") or []
    if not tracks:
        return texts
    text_ids = {t.get("id") for t in texts}
    by_id = {t.get("id"): t for t in texts}

    def seg_len(sg):
        mat = by_id.get(sg.get("material_id"))
        return len(_text_of(mat)) if mat else 0

    cands = []
    for tr in tracks:
        segs = [sg for sg in (tr.get("segments") or [])
                if sg.get("material_id") in text_ids]
        if not segs:
            continue
        lens = [n for n in (seg_len(sg) for sg in segs) if n > 0]
        if not lens:
            continue
        # 单段平均 > 40 字的多半是免责声明 / 正文卡，不是字幕
        avg = sum(lens) / len(lens)
        if avg > 40 and len(segs) <= 3:
            continue
        cover = 0.0
        spans = []
        for sg in segs:
            rt = sg.get("target_timerange") or {}
            st = float(rt.get("start") or 0)
            du = float(rt.get("duration") or 0)
            if du:
                spans.append((st, st + du))
        if spans:
            lo = min(a for a, _ in spans)
            hi = max(b for _, b in spans)
            total = sum(b - a for a, b in spans)
            cover = total / (hi - lo) if hi > lo else 0.0
        # 长度适中加分：3–40 字最像字幕；过长过短都降权
        fit = 1.0 if 3 <= avg <= 24 else (0.5 if avg <= 40 else 0.2)
        name_bonus = 2.0 if "字幕" in str(tr.get("name") or "") else 0.0
        score = fit * 0.45 + min(cover, 1.0) * 0.35 + min(len(segs) / 15.0, 1.0) * 0.2 + name_bonus
        cands.append((score, len(segs), avg, tr, [by_id[sg["material_id"]] for sg in segs]))

    if not cands:
        return texts
    cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
    best = cands[0]
    # 段数太少（<3）说明可能只是零星文字，仍返回但调用方可据此提示
    return best[4]


def _text_material_style(texts: dict, seg: dict) -> dict:
    """取某段文字材质的第一套样式：{'text','style'}，读不出给 {}。"""
    m = texts.get(seg.get("material_id")) or {}
    try:
        c = json.loads(m.get("content") or "{}")
    except Exception:  # noqa: BLE001
        return {}
    sts = c.get("styles") or []
    if not sts:
        return {}
    return {"text": str(c.get("text") or ""), "style": sts[0]}


def extract_title_style(materials: dict, tracks: list = None) -> dict:
    """从工程里把**顶标题**抠出来：有没有这条轨、什么样式、出现在哪一段。

    为什么必须先判「有没有」：真人剪辑并不统一——有人会给医生加顶部标题
    （开头几秒的黄字钩子），有人干脆不加。一律套「黑字 + 黄底 + 全片常驻」是拍脑袋。
    2026-11-23 实测 `口播样片/癸医生/1.mp4`：顶部只有开头约 3 秒的**黄字黑描边两行**标题，
    之后整片留空；底部才是常驻的黄字强调 + 白色免责。我们当时是全片常驻黑字黄底，
    用户原话「标题轨生成出来的东西有点丑，参考样片工程指定了不起作用」。

    `exists=False` 表示样片没有标题轨 → 构建时**不要建**。
    """
    out = {"exists": False, "segments": 0, "start_s": None, "end_s": None,
           "duration_s": None, "full_length": False,
           "text_color": "", "border_color": "", "border_width": None,
           "font_size": None, "transform_x": 0.0, "transform_y": None,
           "lines": 0, "has_pill": False, "sample_text": "", "source_track": "",
           "note": ""}
    texts = {t.get("id"): t for t in (materials.get("texts") or [])
             if isinstance(t, dict) and t.get("id")}
    tracks = tracks or []

    cand = None
    for t in tracks:
        if str(t.get("type")) != "text":
            continue
        name = str(t.get("name") or "")
        if "标题" in name:
            cand = t
            break
    if cand is None:
        # 没有明确命名：取「字号最大 + 段数少」的 text 轨——标题通常 1–2 段，字幕几十段
        best = None
        for t in tracks:
            if str(t.get("type")) != "text":
                continue
            segs = t.get("segments") or []
            if not segs or len(segs) > 5:
                continue
            info = _text_material_style(texts, segs[0])
            size = float(((info.get("style") or {}).get("size")) or 0)
            if size and (best is None or size > best[0]):
                best = (size, t)
        if best:
            cand = best[1]
            out["note"] = "轨名没有「标题」，按「字号最大且段数少」推断"
    if cand is None:
        out["note"] = out["note"] or "样片里没有标题轨（也没有可推断的大字号短文本轨）"
        return out

    segs = cand.get("segments") or []
    out["exists"] = True
    out["segments"] = len(segs)
    out["source_track"] = str(cand.get("name") or "")

    info = _text_material_style(texts, segs[0])
    st = info.get("style") or {}
    out["sample_text"] = info.get("text") or ""
    out["lines"] = max(1, out["sample_text"].count("\n") + 1)
    out["font_size"] = st.get("size")
    out["text_color"] = _rgb(((st.get("fill") or {}).get("content") or {})
                             .get("solid", {}).get("color") or [])
    sk = (st.get("strokes") or [{}])[0]
    out["border_color"] = _rgb((sk.get("content") or {}).get("solid", {}).get("color") or [])
    out["border_width"] = sk.get("width")

    clip = segs[0].get("clip") or {}
    tr = clip.get("transform") or {}
    out["transform_x"] = float(tr.get("x") or 0.0)
    out["transform_y"] = float(tr.get("y") or 0.0) if tr.get("y") is not None else None

    # 时段：标题是「开头几秒」还是「全片常驻」，这决定构建时铺多长
    spans = []
    for s in segs:
        tg = s.get("target_timerange") or {}
        try:
            a = float(tg.get("start") or 0) / SEC
            b = a + float(tg.get("duration") or 0) / SEC
        except (TypeError, ValueError):
            continue
        spans.append((a, b))
    if spans:
        out["start_s"] = round(min(a for a, _ in spans), 2)
        out["end_s"] = round(max(b for _, b in spans), 2)
        out["duration_s"] = round(out["end_s"] - out["start_s"], 2)
        # 是否常驻要拿**全片时长**比，不能拿标题自己的结束时间比
        # （3 秒的标题和自己比当然「覆盖到片尾」，曾把开头钩子误判成常驻）
        total_us = 0
        for t2 in tracks:
            for s2 in (t2.get("segments") or []):
                tg2 = s2.get("target_timerange") or {}
                try:
                    total_us = max(total_us, int(tg2.get("start") or 0)
                                   + int(tg2.get("duration") or 0))
                except (TypeError, ValueError):
                    continue
        total_s = total_us / SEC
        out["project_duration_s"] = round(total_s, 2) if total_s else None
        out["full_length"] = bool(out["duration_s"] and total_s
                                  and out["duration_s"] >= total_s * 0.95)

    out["has_pill"] = any(str(t.get("name") or "") in ("标题底条", "标题底色", "底条")
                          for t in tracks)
    return out


def extract_subtitle_style(materials: dict, tracks: list = None) -> dict:
    """从工程里把**字幕样式**完整抠出来（明文工程才拿得到，成片只能靠目测）。

    实测（丙医生交接包 draft_content.json）能拿到：
      fill=[1,1,1] → #FFFFFF；size=12；strokes=[{color:[0.02,0.03,0.06],width:0.092}]
      styles[1].fill=[1,0.8314,0] → #FFD400 + range=[1,3]（关键词变黄选哪几个字）
    这些正好是成片看不准、以前要人逐帧目视对齐的部分。
    """
    out = {"text_color": "", "border_color": "", "border_width": None,
           "font_size": None, "highlight_color": "", "highlight_ratio": None,
           "highlight_mode": "", "color_usage": [], "style_variants": [],
           "fonts": [], "animations": [], "filters": []}
    texts = _pick_subtitle_texts(materials, tracks)
    # 取「全轨最常见的那套样式」，不能挑「styles 最多的那句」——
    # 实测组员样板：字幕每句只有 1 个 style，而某条花字带 2 个 style，
    # 按「最多」会把花字样式当字幕读，字号颜色全错。
    from collections import Counter
    sig_cnt = Counter()
    sig_styles = {}
    for t in texts:
        try:
            c = json.loads(t.get("content") or "{}")
        except Exception:  # noqa: BLE001
            continue
        sts = c.get("styles") or []
        if not sts:
            continue
        b = sts[0]
        stk = (b.get("strokes") or [{}])[0]
        sig = (tuple(((b.get("fill") or {}).get("content") or {})
                     .get("solid", {}).get("color") or []),
               tuple((stk.get("content") or {}).get("solid", {}).get("color") or []),
               round(float(stk.get("width") or 0), 4),
               float(b.get("size") or 0), len(sts))
        sig_cnt[sig] += 1
        sig_styles.setdefault(sig, sts)
    picked = sig_styles[sig_cnt.most_common(1)[0][0]] if sig_cnt else None
    # 把「样式有几种、各占几句」一起报出来。
    # 真人剪辑常是「钩子句红描边加粗、正文朴素」，只报众数会丢掉这个特征；
    # 只报特例会误导。两个都给，让人/AI 自己判断用哪套。
    variants = []
    for sig, cnt in sig_cnt.most_common(6):
        variants.append({
            "segments": cnt,
            "font_size": sig[3] or None,
            "text_color": _rgb(sig[0]),
            "border_color": _rgb(sig[1]),
            "border_width": sig[2] or None,
            "style_count": sig[4],
        })
    if picked:
        base = picked[0]
        out["text_color"] = _rgb(((base.get("fill") or {}).get("content") or {})
                                 .get("solid", {}).get("color") or [])
        out["font_size"] = base.get("size")
        st = (base.get("strokes") or [{}])[0]
        out["border_color"] = _rgb((st.get("content") or {}).get("solid", {}).get("color") or [])
        out["border_width"] = st.get("width")
    out["style_variants"] = variants

    # ---- 全片色彩盘点：把**每个 style** 都算进来，不只第一个 ----
    # 实测编导甲样板：字色 83 次黄 + 6 次红 + 17 次白；描边 14 次红 + 3 次黑。
    # 只统计 styles[0] 会得出「全黄」，把「红字/红描边交替」这个最关键的特征丢光。
    fill_all, stroke_all = Counter(), Counter()
    fill_main = Counter()          # 每句只看 styles[0]，用于置信度（一句一票）
    for t in texts:
        try:
            c = json.loads(t.get("content") or "{}")
        except Exception:  # noqa: BLE001
            continue
        _sts = c.get("styles") or []
        for _i, st in enumerate(_sts):
            f = _rgb(((st.get("fill") or {}).get("content") or {})
                     .get("solid", {}).get("color") or [])
            if f:
                fill_all[f] += 1
                if _i == 0:
                    fill_main[f] += 1
            for sk in (st.get("strokes") or []):
                sc = _rgb((sk.get("content") or {}).get("solid", {}).get("color") or [])
                w = round(float(sk.get("width") or 0), 3)
                if sc:
                    stroke_all[(sc, w)] += 1
    out["text_color_palette"] = [{"color": c, "style_hits": n}
                                 for c, n in fill_all.most_common(6)]
    out["border_palette"] = [{"color": c, "width": w, "style_hits": n}
                             for (c, w), n in stroke_all.most_common(6)]
    if len(fill_all) > 1 or stroke_all:
        _parts = []
        if len(fill_all) > 1:
            _parts.append("字色 " + " / ".join(
                f"{c}×{n}" for c, n in fill_all.most_common(4)))
        if stroke_all:
            _parts.append("描边 " + " / ".join(
                f"{c}@{w}×{n}" for (c, w), n in stroke_all.most_common(4)))
        out["style_mix_note"] = "这条样板不是单一配色，" + "；".join(_parts)

    # ---- 可信度：这个样板到底有没有「独立字幕轨」 ----
    # 实测五个组员样板：三个有独立字幕轨（12/12/8 号，几十句），
    # 两个没有——唐丽萍的是「忌过量」这类关键词卡片，文鹰干脆只有一句标题，
    # 说明他们的字幕是烧死在画面里的。这种情况必须如实说「读不到」，
    # 硬报一个数字会让人以为读到了，转头剪出来字幕全不对。
    # 分母是「这条字幕轨一共多少句」，不是「最多那种样式几句」——
    # 后者永远等于主样式句数，算出来恒为 100%，掩盖了「钩子句换了样式」这件事。
    # 判据看**字色集中度**，不看「完整样式签名」——
    # 签名把「白字黑描边」和「白字红描边」算成两种，李夏雨 15 句白字会被判成 low，
    # 但她的主体色其实非常明确（白 79%）。风格多样 ≠ 读错了。
    _max_seg = len(texts)
    _top_color_hits = fill_main.most_common(1)[0][1] if fill_main else 0
    _color_ratio = min(_top_color_hits / _max_seg, 1.0) if _max_seg else 0.0
    if _max_seg >= 10 and _color_ratio >= 0.5:
        out["confidence"] = "high"
        out["confidence_basis"] = (f"字幕轨 {_max_seg} 句，主体字色占 {_color_ratio:.0%}"
                                   f"（{fill_main.most_common(1)[0][0]}）")
    elif _max_seg >= 10 or (_max_seg >= 5 and _color_ratio >= 0.5):
        out["confidence"] = "medium"
        out["confidence_basis"] = (f"字幕轨 {_max_seg} 句，主体字色占 {_color_ratio:.0%}")
    else:
        out["confidence"] = "low"
        out["confidence_basis"] = f"文本段最多只有 {_max_seg} 句，不足以判断字幕样式"
        out["warning"] = ("这条样板可能没有独立字幕轨（字幕烧在画面里，或只做了关键词卡片）。"
                          "字号/描边读出来的值不可信，建议换一条带字幕轨的样板，或人工确认。")
    # ---- 颜色用法统计：单色（整句）vs 多段（关键词局部） ----
    # 不能只取 styles[1] 当高亮色：实测有片子是「整句变黄」，只有一个 style，
    # 硬取第二个会读成白色，把「整句强调」误报成「没有强调」。
    from collections import Counter
    usage = Counter()
    for t in texts:
        try:
            c = json.loads(t.get("content") or "{}")
        except Exception:  # noqa: BLE001
            continue
        sts = c.get("styles") or []
        txt_len = len(str(c.get("text") or ""))
        if not sts:
            continue
        base = _rgb(((sts[0].get("fill") or {}).get("content") or {})
                    .get("solid", {}).get("color") or [])
        if len(sts) == 1:
            usage[("single", base)] += 1
        else:
            hi = _rgb(((sts[1].get("fill") or {}).get("content") or {})
                      .get("solid", {}).get("color") or [])
            rng = sts[1].get("range")
            ratio = None
            if isinstance(rng, list) and len(rng) == 2 and txt_len:
                ratio = round((rng[1] - rng[0]) / txt_len, 3)
            usage[("keyword", base, hi, ratio)] += 1
    if usage:
        # 只要**存在**关键词局部强调用法就优先报它——哪怕单色句更多。
        # 实测乙医生工程：27 句单色 + 5 句关键词黄，按「最多的」会报成「无高亮」，
        # 把真正想学的「关键词变黄」结论丢掉。
        kw = [(k, v) for k, v in usage.items() if k[0] == "keyword" and k[2] != k[1]]
        if kw:
            k, cnt = max(kw, key=lambda kv: kv[1])
            out["highlight_mode"] = "keyword"
            out["highlight_color"] = k[2]
            out["highlight_ratio"] = k[3]
            n_single = sum(v for kk, v in usage.items() if kk[0] == "single")
            out["note"] = (f"关键词局部强调（{cnt} 句），正文 {k[1]} → 强调 {k[2]}；"
                           f"另有 {n_single} 句整句单色")
        else:
            top, cnt = usage.most_common(1)[0]
            out["highlight_mode"] = "single"
            out["highlight_color"] = top[1]
            out["highlight_ratio"] = None
            out["note"] = f"整句单色（{cnt} 句用这个色），没有局部强调"
        out["color_usage"] = [
            ({"mode": k[0], "colors": [x for x in k[1:] if isinstance(x, str)],
              "segment_count": v}) for k, v in usage.most_common(5)]
    # 动效：type + 名称（如 text_animation / 弹跳）
    for a in (materials.get("material_animations") or []):
        for one in (a.get("animations") or []):
            nm = one.get("name") or one.get("resource_name") or ""
            if nm and nm not in out["animations"]:
                out["animations"].append(nm)
        if len(out["animations"]) >= 8:
            break
    # 滤镜（figure 是美颜，filter 才是滤镜）
    for e in (materials.get("effects") or []):
        if e.get("type") == "filter":
            out["filters"].append({"name": e.get("name"), "value": e.get("value")})
    return out


def _try_decrypt_draft(source: Path) -> tuple:
    """加密草稿 → 明文。解到 `<工程目录>/_明文/`，**存在就直接复用，只解一次**。

    为什么内置而不是让用户先跑一步：用户 2026-11-26
    「能不能将第一步直接放入skill里面，不要让组员提两次问，太麻烦」。
    所以 `extract_style` 读到密文自己解，用户无感。

    返回 (data | None, 说明)。失败时说明里写清楚原因，交给调用方降级。
    """
    import subprocess
    import sys as _sys
    cache = source.parent / "_明文"
    plain = cache / "draft_content.json"
    if plain.is_file():
        try:
            return json.loads(plain.read_text(encoding="utf-8")), "复用已解明文"
        except (ValueError, OSError):
            pass  # 缓存坏了，重解
    script = Path(__file__).resolve().parent / "jy_draft_decrypt.py"
    if not script.is_file():
        return None, "缺 jy_draft_decrypt.py"
    try:
        cache.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(
            [_sys.executable, str(script), "--project", str(source.parent),
             "--out", str(cache), "--keep"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=180,
        )
        if plain.is_file():
            return json.loads(plain.read_text(encoding="utf-8")), "已自动解密"
        return None, (f"解密失败 rc={r.returncode}：{(r.stdout or r.stderr or '')[-160:]}")
    except Exception as exc:  # noqa: BLE001
        return None, f"解密异常 {type(exc).__name__}: {exc}"


def from_draft(source: Path) -> dict:
    from style_profile import build_profile
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError, OSError) as exc:
        # 剪映原生保存的草稿全部加密（draft_content.json / Timelines / .backup 都是密文）。
        # 2026-11-19 那版这里直接降级，因为当时没解密能力；2026-11-26 起技能已封装
        # jy_draft_decrypt.py（调剪映自带 videoeditor.dll），所以**先自动解一次**：
        # 解到 `<工程目录>/_明文/`，之后永久复用，不再重复解。
        data, why = _try_decrypt_draft(source)
        if data is None:
            return {"ok": False, "source_type": "reference_project",
                    "error": f"参考工程是加密草稿，自动解密也没成功（{why}）",
                    "next": "确认离线依赖包里有 decrypt/11.1.0.14287；或改用成品 mp4",
                    "detail": str(exc)}
    prof = build_profile(data, source)
    canvas = prof.get("canvas", {}) or {}
    w = canvas.get("width") or BASELINE["canvas"]["width"]
    h = canvas.get("height") or BASELINE["canvas"]["height"]
    fps = canvas.get("fps") or BASELINE["canvas"]["fps"]
    subs = [t for t in prof.get("tracks", [])
            if t.get("type") in ("text", "字幕") or "字幕" in str(t.get("name", ""))]
    return {
        "ok": True,
        "source_type": "reference_project",
        "canvas": {"width": int(w), "height": int(h), "fps": int(fps),
                   "aspect": aspect(int(w), int(h))},
        "duration_seconds": prof.get("duration_seconds"),
        "avg_shot_seconds": prof.get("avg_shot_seconds"),
        "video_segment_count": prof.get("video_segment_count"),
        "subtitle": {
            "font_size": prof.get("observed_font_size", []),
            "transform_y": prof.get("observed_transform_y", []),
            "samples": [t.get("text_samples", []) for t in subs][:3],
        },
        # 明文工程才拿得到的精确样式（成片只能靠目测）
        # 用**原始** data["tracks"]（segments 是数组），不能用 prof["tracks"]——
        # 那里 segments 已被 build_profile 统计成数字，取不到 material_id
        "subtitle_style": extract_subtitle_style(prof.get("_materials") or {},
                                                 data.get("tracks") or []),
        # 顶标题：**先判有没有**，再看样式与时段。有人剪给标题、有人不给，
        # 一律套固定样式就是「参考样片指定了不起作用」。
        "title": extract_title_style(prof.get("_materials") or {},
                                     data.get("tracks") or []),
        "raw_profile": prof,
        # 字幕样式（颜色/描边/字号/关键词色/动效名）已经从工程里精确抠到了，
        # 不再要求人工目视对齐；只剩滤镜与转场要人确认（它们的取值在不同版本里字段不一）。
        "needs_visual_review": ["filter_name", "transition_type"],
        "gaps": [],
    }


def from_video(source: Path, do_shots: bool, do_loud: bool) -> dict:
    info = probe_video(source)
    if not info.get("ok"):
        return {"ok": False, "source_type": "sample_video", **{k: v for k, v in info.items() if k != "ok"}}
    w, h = info.get("width"), info.get("height")
    dur = info.get("duration")
    avg = None
    shots = detect_shots(source) if do_shots else None
    if shots is not None and dur:
        avg = round(dur / max(1, len(shots) + 1), 2)
    loudness = measure_loudness(source) if do_loud else None
    gaps = []
    if avg is None:
        gaps.append("未开启 --detect-shots，单镜时长未知，暂用公司基线 1.9s")
    if loudness is None:
        gaps.append("未开启 --loudness，BGM/原声音量比未知，按公司基线（BGM 6-19%）")
    return {
        "ok": True,
        "source_type": "sample_video",
        "canvas": {"width": w, "height": h,
                   "fps": info.get("fps") or BASELINE["canvas"]["fps"], "aspect": aspect(w, h)},
        "duration_seconds": dur,
        "avg_shot_seconds": avg,
        "has_audio": info.get("has_audio"),
        "loudness_lufs": loudness,
        "measured": {"canvas": True, "fps": True, "duration": dur is not None,
                     "avg_shot": avg is not None, "loudness": loudness is not None},
        # 样片只有视频、没有工程时，标题「有没有 / 什么颜色 / 铺多久」是看不出来的——
        # 必须抽帧目视。这里显式点名，别让人以为已经照做了。
        "needs_visual_review": list(VISUAL_ONLY) + ["title_style"],
        "title": {"exists": None, "note": "样片只有视频：请抽 1–2 帧看顶部有没有标题、"
                                         "什么颜色描边、出现在第几秒到第几秒，再写进任务单 top_title"},
        "gaps": gaps,
    }


def baseline() -> dict:
    return {
        "ok": True,
        "source_type": "company_baseline",
        "canvas": dict(BASELINE["canvas"]),
        "duration_seconds": None,
        "avg_shot_seconds": None,
        "needs_visual_review": ["全部风格参数（无参考件，按公司基线）"],
        "gaps": ["未提供参考工程或成片，按公司基线 1080x1920 / 30fps / 单镜 1.9s"],
    }


def _decrypt_then_read(cand: Path):
    """剪映原生草稿是加密的，读不了就**自动调解密**，再读明文。

    为什么要自动：用户的实际用法是「跑的时候读自己的样片工程」，
    那工程是他在剪映里手动剪的，必然加密。让他先手动解密再读，等于多记一套命令。
    这里解密到临时目录、读完即删，不碰原工程，也不留明文副本。

    依赖同目录的 jy_draft_decrypt.py；本机没有可用的剪映版本时如实返回错误，
    不静默降级——降级成「读成片」会让人以为样式读到了。
    """
    try:
        import jy_draft_decrypt as jdd
    except Exception:  # noqa: BLE001
        return None
    try:
        install = jdd._find_install_dir()
        if not install or not (install / "videoeditor.dll").is_file():
            return {"ok": False, "source_type": "reference_project",
                    "error": "参考工程是加密草稿，且本机找不到可用的剪映安装（含 videoeditor.dll）",
                    "next": "装一个 10.x–11.1 版剪映，或让编导截图字幕面板"}
        dec = jdd.DraftDecryptor(install)
        try:
            plain = dec.decrypt_bytes(cand.read_bytes())
        finally:
            dec.close()
        data = json.loads(plain.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "source_type": "reference_project",
                "error": f"加密草稿自动解密失败：{str(exc)[:120]}",
                "next": "换一个能解的剪映版本，或让编导截图字幕面板"}
    # 复用 from_draft 的解析逻辑：写临时文件再读，避免复制两份解析代码
    import tempfile
    with tempfile.TemporaryDirectory(prefix="jydraft_") as td:
        tmp = Path(td) / "draft_content.json"
        tmp.write_bytes(json.dumps(data, ensure_ascii=False).encode("utf-8"))
        r = from_draft(tmp)
    if r.get("ok"):
        r["decrypted_from"] = str(cand)
        r["note"] = "原工程为剪映加密草稿，已用本机剪映 dll 自动解密后读取（临时明文已删）"
    return r


def try_reference(ref: Path, do_shots: bool, do_loud: bool):
    """返回 (结果, 是否已成功)。"""
    if ref.is_file() and ref.suffix.lower() == ".json":
        r = from_draft(ref)
        if not r.get("ok"):
            auto = _decrypt_then_read(ref)
            if auto is not None:
                return auto, bool(auto.get("ok"))
        return r, bool(r.get("ok"))
    if ref.is_file() and ref.suffix.lower() in VIDEO_EXT:
        r = from_video(ref, do_shots, do_loud)
        return r, bool(r.get("ok"))
    if ref.is_dir():
        _draft_err = None
        for name in DRAFT_FILES:
            cand = ref / name
            if cand.is_file():
                r = from_draft(cand)
                if r.get("ok"):
                    return r, True
                auto = _decrypt_then_read(cand)     # 加密草稿：自动解密再读
                if auto is not None and auto.get("ok"):
                    return auto, True
                # 读不出（加密/损坏）就继续往下找成品视频，不要 break ——
                # 剪映原生草稿全加密，但同目录往往也放着成品 mp4，
                # break 会让「既给工程又给成片」的目录白瞎一个可用来源。
                _draft_err = r
        # 目录里没有工程，或工程读不了：退回成品视频
        vids = sorted([p for p in ref.iterdir()
                       if p.is_file() and p.suffix.lower() in VIDEO_EXT])
        if vids:
            r = from_video(vids[0], do_shots, do_loud)
            return r, bool(r.get("ok"))
        return {"ok": False, "source_type": "reference_project",
                "error": "参考工程目录里既没有可读明文草稿，也没有成片",
                "gaps": ["reference_unreadable"]}, False
    return {"ok": False, "error": f"参考件不存在或类型不支持：{ref}",
            "gaps": ["reference_unreadable"]}, False


def resolve(reference: str, sample: str, do_shots: bool, do_loud: bool) -> dict:
    if reference:
        ref = Path(reference).expanduser().resolve()
        if not ref.exists():
            result = {"ok": False, "error": f"参考件不存在：{ref}"}
        else:
            result, ok = try_reference(ref, do_shots, do_loud)
            if ok:
                result.update(rule_id="STYLE_REPLICA_V1", source=str(ref))
                # 工程 + 成片都给了：工程出精确样式参数，成片补**工程里没有的东西**
                # （实测响度、实测时长），并交叉核对画布/时长是否一致。
                # 只给工程也够用，所以成片读失败只记 warn、不影响主结果。
                if sample:
                    smp = Path(sample).expanduser().resolve()
                    if smp.exists():
                        rv, okv = try_reference(smp, do_shots, do_loud)
                        if okv:
                            # 用户明确说过：**样片和样片工程不一定对应**——
                            # 可能是另一个医生的、或另一条片子的。
                            # 所以**不做交叉核对**（数值不同属正常，硬判冲突会误导），
                            # 只把成片能提供、工程没有的东西补进来，并标明各自来源。
                            result["sample_video"] = {
                                "path": str(smp),
                                "source_type": rv.get("source_type"),
                                "loudness": rv.get("loudness"),
                                "duration_seconds": rv.get("duration_seconds"),
                                "avg_shot_seconds": rv.get("avg_shot_seconds"),
                                "note": ("样片与样片工程可能不是同一条片子，数值不同属正常；"
                                         "样式参数取自工程（精确），响度/时长取自样片（实测）"),
                            }
                        elif not okv:
                            result.setdefault("gaps", [])
                            if isinstance(result.get("gaps"), list):
                                result["gaps"].append(
                                    f"成片样片读取失败，已只用工程：{rv.get('error', '')}"[:120])
                return result
        # 参考件不可用时，退成片
        if sample:
            smp = Path(sample).expanduser().resolve()
            if smp.exists():
                # 样片可能是一个目录（含工程/成片），不能直接喂 from_video
                r, _ok = try_reference(smp, do_shots, do_loud)
                if r.get("ok"):
                    r.update(rule_id="STYLE_REPLICA_V1", source=str(smp),
                             degraded_from=str(ref),
                             note="参考工程不可读，已降级为「以成片为唯一风格模板」")
                    return r
                result = r
        result.setdefault("rule_id", "STYLE_REPLICA_V1")
        result.setdefault("gaps", ["reference_unreadable"])
        result["hint"] = ("剪映工程常加密；请给样片 --sample <成片mp4>，"
                          "或用 --sample-lib <样片库根> --sample-doctor <医生名> 自动取样片")
        return result

    if sample:
        smp = Path(sample).expanduser().resolve()
        _r, _ok = try_reference(smp, do_shots, do_loud) if smp.exists() else ({}, False)
        if _ok:
            _r.update(rule_id="STYLE_REPLICA_V1", source=str(smp))
            return _r
        if not smp.exists():
            return {"ok": False, "error": f"成片不存在：{smp}"}
        r = from_video(smp, do_shots, do_loud)
        r.update(rule_id="STYLE_REPLICA_V1", source=str(smp))
        return r

    r = baseline()
    r.update(rule_id="STYLE_REPLICA_V1", source=None)
    return r


def main() -> int:
    ap = argparse.ArgumentParser(description="参考风格提取（STYLE_REPLICA_V1）")
    ap.add_argument("--reference", default="", help="参考工程目录 / 明文 draft.json / 成片 mp4")
    ap.add_argument("--sample", default="", help="成片 mp4，或样片库/医生目录（自动按类型取）")
    ap.add_argument("--sample-type", default="auto", choices=["auto", "oral", "live"],
                    help="原片类型：口播 oral / 实拍 live / 自动 auto（默认）")
    ap.add_argument("--sample-lib", default="", help="样片库根目录（配合 --sample-doctor）")
    ap.add_argument("--sample-doctor", default="", help="医生名（样片库根下多医生时必填）")
    ap.add_argument("--sample-cover", default="", help="封面参考图 / 封面工程目录（可选）")
    ap.add_argument("--batch-dir", default="",
                    help="批次目录；里面若有 _样板工程/ 就自动用它当样片（推荐的用法）")
    ap.add_argument("--drafts-dir", default="",
                    help="剪映草稿根目录；配合 --sample-doctor 时，自动在里面找该医生的样板工程")
    ap.add_argument("--out", default="", help="风格卡 JSON 输出路径（可省略）")
    ap.add_argument("--detect-shots", action="store_true", help="用 ffmpeg 场景切分估算单镜时长（较慢）")
    ap.add_argument("--loudness", action="store_true", help="用 ffmpeg ebur128 测响度（较慢）")
    args = ap.parse_args()

    # 样片库解析：目录 / 库根 + 医生 → 具体某一条样片文件
    sample_path = args.sample
    sample_meta = None
    # 优先级 2：批次目录下的 _样板工程/（一人 30 多个医生，命名又不规范，
    # 所以不按医生名找，改成「一批配一个样板文件夹」）
    if not (args.sample or args.sample_lib) and args.batch_dir and find_batch_sample:
        _bs = find_batch_sample(args.batch_dir)
        if _bs.get("ok"):
            sample_path = _bs["sample"]
            sample_meta = {"chosen": _bs["sample"], "picked_by": _bs["picked_by"]}
        else:
            return emit({"ok": False, "rule_id": "STYLE_REPLICA_V1",
                         "error": _bs.get("error", "批次样板不可用"),
                         "hint": _bs.get("hint", "")}, 2)

    # 优先级 3（兜底）：只给 --sample-doctor 时，去剪映草稿目录里按名字找。
    # 这样提示词就只剩「医生=乙医生」，不用写路径、不用记样板名字。
    if args.sample_doctor and not (args.sample or args.sample_lib):
        _pd = pick_from_drafts(args.sample_doctor, args.drafts_dir) if pick_from_drafts else None
        if _pd and _pd.get("ok"):
            sample_path = _pd["sample"]
            sample_meta = {"chosen": _pd["sample"], "picked_by": _pd["picked_by"],
                           "drafts_dir": _pd.get("drafts_dir"),
                           "candidates": _pd.get("candidates")}
        else:
            return emit({"ok": False, "rule_id": "STYLE_REPLICA_V1",
                         "error": (_pd or {}).get("error", "找不到样板工程"),
                         "candidates": (_pd or {}).get("candidates", []),
                         "hint": (_pd or {}).get("hint", "")}, 2)

    target = args.sample_lib or args.sample
    # 目录里直接躺着剪映工程时，绕开样片库解析，直接交给 resolve 读工程——
    # 这是「拿自己剪过的工程当样片」的主用法（自己生成的工程是明文，能精确抠样式）。
    _t = Path(str(target)).expanduser() if target else None
    _direct_draft = bool(_t and _t.is_dir()
                         and any((_t / n).is_file() for n in DRAFT_FILES))
    if _direct_draft:
        sample_path = str(_t)
        target = ""
    if target:
        if pick_sample is None:
            sample_meta = {"error": "pick_sample.py 不在同目录，无法解析样片库；请直接给 --sample <成片mp4>"}
        else:
            ps = pick_sample(target, args.sample_doctor, args.sample_type, args.sample_cover)
            if not ps.get("ok"):
                return emit({"ok": False, "rule_id": "STYLE_REPLICA_V1",
                             "error": ps.get("error", "样片解析失败")}, 2)
            sample_meta = {
                "chosen": ps.get("sample"),
                "sample_type": ps.get("sample_type"),
                "type_source": ps.get("type_source"),
                "cover": ps.get("cover"),
                "cover_source": ps.get("cover_source"),
                "picked_by": ps.get("picked_by"),
                "degraded_from": ps.get("degraded_from"),
                "gaps": ps.get("gaps", []),
            }
            if ps.get("hint"):
                sample_meta["hint"] = ps["hint"]
            sample_path = ps.get("sample") or ""

    result = resolve(args.reference, sample_path, args.detect_shots, args.loudness)
    if sample_meta is not None:
        result["sample_library"] = sample_meta
        if not sample_meta.get("chosen"):
            result.setdefault("gaps", [])
            if isinstance(result["gaps"], list):
                result["gaps"].append("样片库未取到样片，已退公司基线")
    if args.out:
        out = Path(args.out).expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        result["out"] = str(out)
    return emit(result, 0 if result.get("ok") else 2)


if __name__ == "__main__":
    raise SystemExit(main())
