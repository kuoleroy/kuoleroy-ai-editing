#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""穿帮话检测（`OFFSCRIPT_DETECT_V1`）—— 找出「文案里没有的话」，分成自动剪和待确认两档。

为什么需要这个脚本
------------------
`company-standard.md §8.1` 早就定了规则：只删「逐字稿上没有」的话，文案一字不动。
但**规则只写在文档里，代码一行没有**，执行侧只能靠人逐句听、手工划切点。
实际结果是：活儿一多就跳过，穿帮话和跟摄影师的对话全留在成片里。

而且文档明令**禁止 difflib 全局比对**——实测会产生上百个假额外词（ASR 错字 +
整句重说会让对齐整体错位），还会把正文当废话删掉。

这个脚本换一个思路：**不全局对齐，按停顿切成语段，逐段到文案里查**。
一句话在文案里找不到 → 才可疑；顺序颠倒、重说都不会影响别的语段。

两档输出
--------
- `auto`：高置信度（≥8 字、文案完全查不到、前后都有停顿）→ 可直接进 cuts
- `confirm`：低置信度（短句、或只匹配上一半）→ 列进清单，人扫一眼打勾

引流话术（「关注点赞」「送我一朵小花花」）单独标 `keep`，默认不删——§8.1 反面清单里记过，
第一次就是误删这段被用户打回。
"""
import argparse
import json
import re
import sys
from difflib import SequenceMatcher
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

PUNCT_RE = re.compile(r"[，。！？；：、,.!?;:\"'“”‘’（）()【】\[\]{}<>《》—…·~\s]+")
# 引流话术特征：出现这些就不当穿帮话删（§8.1 反面清单）
AD_WORDS = ("关注", "点赞", "收藏", "转发", "小花花", "送我一朵", "占用大家",
            "科普前", "评论区", "双击", "小红心", "加个关注")


def load_words(path: str) -> list:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    items = raw.get("words") or raw.get("items") or [] if isinstance(raw, dict) else raw
    out = []
    for w in items:
        if not isinstance(w, dict):
            continue
        try:
            st, en = float(w.get("start")), float(w.get("end"))
        except (TypeError, ValueError):
            continue
        out.append({"word": str(w.get("word") or "").strip(), "start": st, "end": en})
    return out


def split_by_pause(words: list, gap: float = 0.45) -> list:
    """按停顿把词序列切成语段。停顿是「跟别人说话」最明显的物理信号。"""
    segs, cur = [], []
    for w in words:
        if cur and w["start"] - cur[-1]["end"] >= gap:
            segs.append(cur)
            cur = []
        cur.append(w)
    if cur:
        segs.append(cur)
    out = []
    for seg in segs:
        text = "".join(x["word"] for x in seg)
        clean = PUNCT_RE.sub("", text)
        if not clean:
            continue
        out.append({"text": text, "clean": clean,
                    "start": round(seg[0]["start"], 3), "end": round(seg[-1]["end"], 3),
                    "gap_before": round(seg[0]["start"] - (segs[segs.index(seg) - 1][-1]["end"]
                                                           if segs.index(seg) > 0 else seg[0]["start"]), 3)
                    if segs.index(seg) > 0 else None,
                    "gap_after": None})
    for i in range(len(out) - 1):
        out[i]["gap_after"] = round(out[i + 1]["start"] - out[i]["end"], 3)
    return out


def detect_auto_cuts(words: list, script_raw: str, pause: float = 0.45,
                     auto_min_chars: int = 8, similar: float = 0.55,
                     with_pending: bool = False) -> tuple:
    """给 apply_trim 用的入口：只返回「高置信度」可直接剪的 cuts。

    保守边界（宁可不剪）：
      - 文案里精确查得到 → 正常台词
      - 含引流话术词 → 保留
      - 与文案最佳局部相似度 ≥ similar → 可能只是错字，不剪
      - 字数 < auto_min_chars 或前后都没停顿 → 只进待确认清单
    """
    script = PUNCT_RE.sub("", script_raw or "")
    cuts, detail, pending = [], [], []
    for seg in split_by_pause(words, pause):
        text = seg["clean"]
        if text and text in script:
            continue
        if any(k in text for k in AD_WORDS):
            continue
        best = 0.0
        n = len(text)
        if n and script:
            for i in range(0, max(1, len(script) - n + 1), max(1, n // 4)):
                m = SequenceMatcher(None, text, script[i:i + n]).ratio()
                if m > best:
                    best = m
                    if best >= similar:
                        break
        if best >= similar:
            continue
        has_pause = ((seg["gap_before"] or 0) >= 0.3) or ((seg["gap_after"] or 0) >= 0.3)
        if n >= auto_min_chars and has_pause:
            cuts.append({"start": seg["start"], "end": seg["end"], "reason": "穿帮话",
                         "kind": "offscript", "piece_indexes": []})
            detail.append(seg)
        else:
            # 够不上自动剪的门槛（字数不足 / 前后没停顿），但确实是文案里查不到的。
            # 2026-12-08：这类以前完全不出声——报告里只写「穿帮话 0 处」，
            # 看的人会以为「一句都没偏离文案」，其实有 2 处可疑（多半是 ASR 错字）。
            pending.append(seg)
    if with_pending:
        return cuts, detail, pending
    return cuts, detail


def main() -> int:
    ap = argparse.ArgumentParser(description="穿帮话检测：文案里没有的话（分自动剪/待确认两档）")
    ap.add_argument("--words", required=True, help="词级时间戳 json")
    ap.add_argument("--script", required=True, help="逐字稿/文案 txt（标准答案）")
    ap.add_argument("--out", required=True, help="输出目录")
    ap.add_argument("--pause", type=float, default=0.45, help="切段停顿阈值，默认 0.45s")
    ap.add_argument("--auto-min-chars", type=int, default=8,
                    help="自动剪的最短字数，默认 8（短句易误判，只列待确认）")
    ap.add_argument("--similar", type=float, default=0.55,
                    help="与文案的最佳相似度低于此值才算「查不到」，默认 0.55")
    args = ap.parse_args()

    words = load_words(args.words)
    if not words:
        print(json.dumps({"ok": False, "error": "词级时间戳为空或格式不对"}, ensure_ascii=False))
        return 2
    try:
        script_raw = Path(args.script).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(json.dumps({"ok": False, "error": f"读不到文案：{exc}"}, ensure_ascii=False))
        return 2
    script = PUNCT_RE.sub("", script_raw)

    segs = split_by_pause(words, args.pause)
    auto, confirm, keep = [], [], []
    for seg in segs:
        text = seg["clean"]
        # ① 精确子串：文案里有这段 → 正常台词
        if text and text in script:
            continue
        # ② 引流话术：默认保留（§8.1 反面清单）
        if any(k in text for k in AD_WORDS):
            keep.append({**seg, "why": "引流话术，§8.1 明确不算穿帮，默认保留"})
            continue
        # ③ 局部相似度：只看这一段对文案整体的最佳局部匹配，不做全局对齐
        best = 0.0
        n = len(text)
        if n and script:
            for i in range(0, max(1, len(script) - n + 1), max(1, n // 4)):
                m = SequenceMatcher(None, text, script[i:i + n]).ratio()
                if m > best:
                    best = m
                    if best >= args.similar:
                        break
        if best >= args.similar:
            continue                       # 大体能对上，可能只是错字
        has_pause = ((seg["gap_before"] or 0) >= 0.3) or ((seg["gap_after"] or 0) >= 0.3)
        rec = {**seg, "best_similar": round(best, 2),
               "why": f"文案里查不到（相似度 {best:.2f}）"
                      + (f"，前后有停顿 {seg['gap_before']}/{seg['gap_after']}s" if has_pause else "")}
        if n >= args.auto_min_chars and has_pause:
            auto.append({**rec, "tier": "auto"})
        else:
            confirm.append({**rec, "tier": "confirm"})

    out = Path(args.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": "OFFSCRIPT_DETECT_V1",
        "policy": "只删文案里没有的话；文案一字不动；引流话术默认保留",
        "segments_total": len(segs),
        "auto": auto, "confirm": confirm, "keep": keep,
        "auto_cuts": [{"start": x["start"], "end": x["end"], "reason": "穿帮话",
                       "kind": "offscript", "piece_indexes": []} for x in auto],
    }
    (out / "穿帮话候选.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    md = ["# 穿帮话候选", "",
          f"共切 {len(segs)} 段；自动剪 {len(auto)} 段 / 待确认 {len(confirm)} 段 / 保留 {len(keep)} 段", ""]
    if auto:
        md += ["## 自动剪（高置信度：文案查不到 + ≥8 字 + 前后有停顿）", "",
               "| 时间 | 内容 | 理由 |", "|---|---|---|"]
        md += [f"| {x['start']:.1f}–{x['end']:.1f}s | {x['text'][:30]} | {x['why']} |" for x in auto]
        md.append("")
    if confirm:
        md += ["## 待确认（短句或只对上一半，删前看一眼）", "",
               "| 时间 | 内容 | 相似度 |", "|---|---|---|"]
        md += [f"| {x['start']:.1f}–{x['end']:.1f}s | {x['text'][:30]} | {x['best_similar']} |"
               for x in confirm]
        md.append("")
    if keep:
        md += ["## 保留（引流话术，§8.1 明确不算穿帮）", ""]
        md += [f"- {x['start']:.1f}s：{x['text'][:40]}" for x in keep]
        md.append("")
    (out / "穿帮话候选.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    print(json.dumps({"ok": True, "out": str(out), "segments": len(segs),
                      "auto": len(auto), "confirm": len(confirm), "keep": len(keep),
                      "auto_seconds": round(sum(x["end"] - x["start"] for x in auto), 2)},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
