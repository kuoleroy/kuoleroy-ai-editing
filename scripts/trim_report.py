#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""气口 / 重复检测（只检测、不自动剪）：产出报告与切断候选，交给人工核对。

需要真剪时用 `apply_trim.py`（v1.8，TRIM_REMAP_V1）：它会在剪的同时重排词级时间戳与逐字稿，
字幕与插入点按新时间轴重算。本脚本保持只读，供「先看报告不说话」的场景使用。

用法:
  python <SKILL_DIR>/scripts/trim_report.py --words asr-words.json \
      [--duration 42.6] [--out 输出/气口与重复] [--silence 0.6] [--min-repeat 6]

为什么本脚本不自动剪:
  - 单纯按静音切会切断真实停顿里的气声/呼吸，也可能把医学术语的换气当废片剪掉；
  - 剪主视频必须同时重排时间戳与逐字稿，否则字幕强制对齐会插值、质检必 FAIL。
  这两件事 `apply_trim.py` 已经做成一条链路并加了门禁，本脚本只负责检测。
"""
import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import zh  # noqa: E402  只准用简体

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def load_words(path: Path):
    data = json.loads(path.read_text(encoding="utf-8"))
    items = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        if isinstance(data.get("words"), list):
            items = data["words"]
        elif isinstance(data.get("segments"), list):
            for seg in data["segments"]:
                if isinstance(seg, dict) and isinstance(seg.get("words"), list):
                    items.extend(seg["words"])
    out = []
    for w in items:
        if not isinstance(w, dict):
            continue
        try:
            # 读的时候就归一：老项目里缓存的 asr-words.json 可能是繁体的，
            # 而这份缓存会被 apply_trim / 插入点 / 构建器反复复用 —— 在这里拦一次，
            # 下游三个脚本就不必各写一遍（也不必逼人重跑 ASR）。
            out.append({"word": zh.to_simplified(str(w.get("word", ""))),
                        "start": float(w["start"]), "end": float(w["end"])})
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda x: (x["start"], x["end"]))
    return out


def find_silences(words, threshold: float, duration):
    gaps = []
    if words:
        if words[0]["start"] >= threshold:
            gaps.append({"type": "气口", "start": 0.0, "end": round(words[0]["start"], 3),
                         "duration": round(words[0]["start"], 3), "where": "片头"})
        for a, b in zip(words, words[1:]):
            gap = b["start"] - a["end"]
            if gap >= threshold:
                gaps.append({"type": "气口", "start": round(a["end"], 3),
                             "end": round(b["start"], 3), "duration": round(gap, 3),
                             "where": f"「{a['word']}」与「{b['word']}」之间"})
        if duration and duration - words[-1]["end"] >= threshold:
            gaps.append({"type": "气口", "start": round(words[-1]["end"], 3),
                         "end": round(duration, 3), "duration": round(duration - words[-1]["end"], 3),
                         "where": "片尾"})
    return gaps


def char_time_map(words):
    """把连续字符偏移映射到时间，供重复片段定位使用。"""
    text = ""
    marks = []
    for w in words:
        marks.append((len(text), w["start"]))
        text += w["word"]
    return text, marks


def offset_to_time(offset: int, marks):
    if not marks:
        return None
    t = marks[0][1]
    for pos, start in marks:
        if pos <= offset:
            t = start
        else:
            break
    return round(t, 3)


def find_repeats(words, min_len: int):
    text, marks = char_time_map(words)
    clean_chars = []
    char_offsets = []
    for i, ch in enumerate(text):
        if re.match(r"[\u4e00-\u9fffA-Za-z0-9]", ch):
            clean_chars.append(ch)
            char_offsets.append(i)
    clean = "".join(clean_chars)
    if len(clean) < min_len * 2:
        return []
    found = []
    seen_spans = []
    # 从长到短找重复片段，命中后跳过其覆盖区间，避免碎片刷屏
    for n in range(min(12, len(clean) // 2), min_len - 1, -1):
        i = 0
        while i + n <= len(clean):
            sub = clean[i:i + n]
            count = clean.count(sub)
            if count >= 2:
                if not any(i < e and i + n > s for s, e in seen_spans):
                    first = clean.find(sub)
                    found.append({
                        "type": "重复",
                        "text": sub,
                        "count": count,
                        "first_offset": first,
                        "first_time": offset_to_time(char_offsets[first], marks),
                    })
                    seen_spans.append((i, i + n))
                i += n
            else:
                i += 1
    # 去重（同一文本只留一次），按出现次数降序
    uniq = {}
    for f in found:
        if f["text"] not in uniq:
            uniq[f["text"]] = f
    return sorted(uniq.values(), key=lambda x: (-x["count"], -len(x["text"])))[:20]


def to_markdown(gaps, repeats, meta):
    lines = ["# 气口 / 重复检测报告", "",
             "> 只检测、不自动剪。切断前请逐条人工核对，避免切掉真实停顿、气声或医学术语换气。", "",
             f"- 来源：`{meta['words']}`",
             f"- 词数：{meta['word_count']}；时长：{meta['duration']}s；气口阈值：{meta['silence']}s", ""]
    lines += ["## 1. 气口候选", ""]
    if gaps:
        lines += ["| # | 位置 | 起点 | 终点 | 时长 |", "|---|---|---|---|---|"]
        for i, g in enumerate(gaps, 1):
            lines.append(f"| {i} | {g['where']} | {g['start']}s | {g['end']}s | {g['duration']}s |")
    else:
        lines.append("未检测到超过阈值的气口。")
    lines += ["", "## 2. 重复语句候选", ""]
    if repeats:
        lines += ["| # | 文本 | 次数 | 首次出现 |", "|---|---|---|---|"]
        for i, r in enumerate(repeats, 1):
            lines.append(f"| {i} | {r['text']} | {r['count']} | {r['first_time']}s |")
    else:
        lines.append("未检测到明显重复片段。")
    lines += ["", "## 3. 处理建议", "",
              "1. 气口：只剪掉明显长停顿（>0.6s），保留换气与语气停顿；剪后字幕与插入点必须整体重排。",
              "2. 重复：整句重复直接删一次；口误重说保留最后一次；不要只删半句造成语义断裂。",
              "3. 当前流水线默认**不自动剪**；确认后可按 `references/参考复刻与一键流水线.md` 的专项说明处理。", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="气口 / 重复检测（只检测不自动剪）")
    ap.add_argument("--words", required=True, help="ASR 词级时间戳 JSON")
    ap.add_argument("--duration", type=float, default=0.0, help="成片时长（秒），用于片尾气口")
    ap.add_argument("--out", default="", help="输出目录，默认 <words 同目录>/气口与重复")
    ap.add_argument("--silence", type=float, default=0.6, help="气口阈值（秒），默认 0.6")
    ap.add_argument("--min-repeat", type=int, default=6, help="重复片段最短字符数，默认 6")
    args = ap.parse_args()

    words_path = Path(args.words).expanduser().resolve()
    if not words_path.is_file():
        return emit({"ok": False, "error": f"词级时间戳不存在：{words_path}"}, 2)
    words = load_words(words_path)
    if not words:
        return emit({"ok": False, "error": "没有读到任何词，检查 words JSON 格式"}, 2)

    duration = args.duration or words[-1]["end"]
    gaps = find_silences(words, args.silence, duration)
    repeats = find_repeats(words, args.min_repeat)

    out = Path(args.out).expanduser().resolve() if args.out else words_path.parent / "气口与重复"
    out.mkdir(parents=True, exist_ok=True)
    meta = {"words": str(words_path), "word_count": len(words),
            "duration": round(duration, 3), "silence": args.silence}
    (out / "气口与重复报告.md").write_text(to_markdown(gaps, repeats, meta), encoding="utf-8")
    payload = {"ok": True, "words": str(words_path), "word_count": len(words),
               "duration": round(duration, 3), "silence_gaps": len(gaps),
               "repeat_candidates": len(repeats), "auto_cut": False,
               "report": str(out / "气口与重复报告.md"),
               "candidates": {k: v for k, v in meta.items() if k != "words"}}
    (out / "cut_candidates.json").write_text(
        json.dumps({"gaps": gaps, "repeats": repeats, "meta": meta,
                    "auto_cut": False,
                    "note": "只检测不自动剪；切断会改变时间轴，必须重排字幕与插入点"},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    return emit(payload)


if __name__ == "__main__":
    raise SystemExit(main())
