#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按图片密度缺口自动补采（FILL_INSERTS_V1）。

什么时候用
----------
配片之后发现「每 30 秒 ≥5 张图」没达标（`select_inserts` 会在 warnings 里报缺口），
本脚本按**缺口所在的时间窗口**去线上搜图、下载、出候选拼图，供 AI/人看图筛掉不对题的，
通过后再重扫索引重配。

为什么按「窗口」而不是整片一个大关键词
--------------------------------------
106 秒的片子跨了好几个话题（致病机制 → 饮食 → 建议）。整片用一个词搜出来的图会全堆在
同一个主题上，配到别的段落就不对题。所以切成 30 秒窗口，每窗用**该窗字幕**提词。

为什么搜完不直接重配
--------------------
线上图搜的召回不稳定（同一句「血管堵塞」能搜出解剖图、体检报告、广告海报）。
直接进工程等于把不对题的图交给观众。所以中间必须有一道看图：
脚本出 `输出/_补采/候选拼图.jpg`，AI 看完写 `视觉裁决.json`，再 `--apply` 重配。

用法
----
    # 1) 看缺口 + 搜图 + 出拼图（不重配）
    python <SKILL_DIR>/scripts/fill_inserts.py --project <项目>

    # 2) 看完拼图后重扫索引、重配（会保留原有点）
    python <SKILL_DIR>/scripts/fill_inserts.py --project <项目> --apply

    # 3) 只想看缺口，不联网
    python <SKILL_DIR>/scripts/fill_inserts.py --project <项目> --dry-run
"""
from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

HERE = Path(__file__).resolve().parent
SKILL_DIR = HERE.parent
ASSETS = SKILL_DIR / "assets"

# jieba 提取时放弃的词：口播里高频但没检索价值的词
STOPWORDS = {
    "这个", "那个", "我们", "你们", "他们", "自己", "就是", "但是", "因为", "所以",
    "可能", "很多", "非常", "真的", "其实", "然后", "现在", "时候", "问题", "情况",
    "医生", "大家", "今天", "这些", "那些", "什么", "怎么", "为什么", "可以", "需要",
    "如果", "已经", "还是", "而且", "或者", "不要", "没有", "一个", "有些", "这样",
}


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def load_subs(project: Path) -> list:
    """字幕时间轴 [(start, end, text)]。"""
    for rel in ("输出/字幕/字幕.json", "输出/字幕/字幕.srt"):
        p = project / rel
        if not p.is_file():
            continue
        if p.suffix == ".json":
            d = read_json(p, {}) or {}
            out = []
            for e in (d.get("events") or d.get("segments") or []):
                try:
                    out.append((float(e["start"]), float(e["end"]), str(e.get("text") or "")))
                except (KeyError, TypeError, ValueError):
                    continue
            if out:
                return sorted(out)
    return []


def windows(dur: float, size: float = 30.0) -> list:
    n = max(1, int(math.ceil(dur / size)))
    return [(i * size, min(dur, (i + 1) * size)) for i in range(n)]


def count_images_in(items: list, a: float, b: float) -> int:
    n = 0
    for it in items:
        if str(it.get("type")) == "video":
            continue
        try:
            t = float(it.get("target_in") or 0)
        except (TypeError, ValueError):
            continue
        if a <= t < b:
            n += 1
    return n


def window_texts(subs: list, a: float, b: float) -> list:
    return [s[2] for s in subs if s[1] > a and s[0] < b and s[2].strip()]


def keywords_of(texts: list, k: int = 2) -> list:
    """从字幕提检索词：优先 jieba 关键词，没有 jieba 就退高频二字词。"""
    text = " ".join(texts)
    if not text.strip():
        return []
    try:
        import jieba
        import jieba.analyse
        jieba.setLogLevel(60)      # 关掉「Building prefix dict」这类日志，stdout 只能有 JSON
        tags = jieba.analyse.extract_tags(text, topK=k * 4)
    except Exception:  # noqa: BLE001
        tags = []
    out = [w for w in tags if len(w) >= 2 and w not in STOPWORDS]
    if not out:
        # 退化：二维中文词频
        from collections import Counter
        import re as _re
        cnt = Counter()
        for w in _re.findall(r"[\u4e00-\u9fa5]{2,4}", text):
            if w not in STOPWORDS:
                cnt[w] += 1
        out = [w for w, _ in cnt.most_common(k)]
    return out[:k]


def search_images(query: str, lib_dir: Path, limit: int, timeout: float = 180.0) -> dict:
    """调 find_online_assets 搜图落盘。返回它输出的 JSON。"""
    cmd = [sys.executable, str(HERE / "find_online_assets.py"),
           "--kind", "image", "--q", query,
           "--limit", str(max(1, limit)),
           "--out", str(lib_dir / "_候选报告"),
           "--download", "--pick", "all", "--lib-dir", str(lib_dir)]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
        d = json.loads(r.stdout or "{}")
        return d if isinstance(d, dict) else {}
    except (subprocess.SubprocessError, ValueError, OSError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def contact_sheet(images: list, out_path: Path, cols: int = 5, cell: int = 320) -> dict:
    """把候选图拼成一张对照图，供 AI/人一眼看过不过题。"""
    try:
        from PIL import Image, ImageDraw
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"没有 Pillow：{exc}"}
    if not images:
        return {"ok": False, "error": "没有候选图"}
    rows = int(math.ceil(len(images) / cols))
    sheet = Image.new("RGB", (cols * cell, rows * (cell + 24)), (18, 18, 20))
    draw = ImageDraw.Draw(sheet)
    for i, p in enumerate(images):
        try:
            with Image.open(p) as im:
                im = im.convert("RGB")
                im.thumbnail((cell - 8, cell - 8))
                x = (i % cols) * cell + (cell - im.width) // 2
                y = (i // cols) * (cell + 24) + 4
                sheet.paste(im, (x, y))
            draw.text(((i % cols) * cell + 6, (i // cols) * (cell + 24) + cell + 2),
                      f"#{i + 1} {p.name[:22]}", fill=(220, 220, 220))
        except Exception:  # noqa: BLE001
            draw.text(((i % cols) * cell + 6, (i // cols) * (cell + 24) + cell // 2),
                      f"#{i + 1} 读不出", fill=(200, 120, 120))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, quality=88)
    return {"ok": True, "path": str(out_path), "count": len(images)}


def main() -> int:
    ap = argparse.ArgumentParser(description="按图片密度缺口自动线上补采（出候选拼图，不自动重配）")
    ap.add_argument("--project", required=True)
    ap.add_argument("--assets", default="", help="素材落盘目录，默认 <项目>/素材")
    ap.add_argument("--per-30s", type=float, default=0,
                    help="每 30 秒要几张图；缺省读 assets/asset-density.json")
    ap.add_argument("--max-per-window", type=int, default=6, help="单窗口最多补几张（默认 6）")
    ap.add_argument("--dry-run", action="store_true", help="只报缺口，不联网")
    ap.add_argument("--apply", action="store_true",
                    help="补采完成后重扫索引并重配（会保留原有点）")
    ap.add_argument("--timeout", type=float, default=180.0)
    args = ap.parse_args()

    project = Path(args.project).expanduser().resolve()
    plan = read_json(project / "输出" / "剪辑任务单.json", {}) or {}
    if not plan:
        return emit({"ok": False, "error": f"缺任务单：{project / '输出' / '剪辑任务单.json'}"}, 2)

    dur = float((plan.get("delivery") or {}).get("final_duration") or 0)
    if dur <= 0:
        return emit({"ok": False, "error": "任务单没填 delivery.final_duration，无法按窗口算密度"}, 2)

    per30 = args.per_30s
    if per30 <= 0:
        rule = read_json(ASSETS / "asset-density.json", {}) or {}
        per30 = float((rule.get("img_per_30s") or [5, 6])[0])

    items = (plan.get("assets") or {}).get("insert_points") or []
    subs = load_subs(project)
    assets_dir = Path(args.assets).expanduser().resolve() if args.assets else (project / "素材")

    wins = windows(dur, 30.0)
    gaps = []
    for a, b in wins:
        have = count_images_in(items, a, b)
        need = int(round(per30))
        if have < need:
            gaps.append({"window": [round(a, 1), round(b, 1)], "have": have,
                         "need": need, "gap": need - have,
                         "keywords": keywords_of(window_texts(subs, a, b), 2)})

    total_gap = sum(g["gap"] for g in gaps)
    report = {"ok": True, "duration": dur, "per_30s": per30, "windows": len(wins),
              "have_images": sum(count_images_in(items, a, b) for a, b in wins),
              "need_images": len(wins) * int(round(per30)),
              "gap": total_gap, "gaps": gaps, "subs_loaded": len(subs)}

    if not gaps:
        report["note"] = "密度已达标，不需要补采"
        return emit(report, 0)
    if not subs:
        report["warning"] = "没读到字幕，无法按窗口提词；补采会退回用项目名做关键词"

    if args.dry_run:
        report["note"] = "dry-run：只报缺口，未联网"
        return emit(report, 0)

    # 逐窗口搜图
    lib = project / "素材"
    lib.mkdir(parents=True, exist_ok=True)
    fetched, fails = [], []
    for g in gaps:
        kws = g["keywords"] or [project.name.split("-")[-1][:12]]
        want = min(int(args.max_per_window), g["gap"])
        got_any = 0
        for kw in kws:
            if got_any >= want:
                break
            r = search_images(kw, lib, want - got_any, timeout=args.timeout)
            saved = r.get("saved") or []
            for s in saved:
                fetched.append({"window": g["window"], "keyword": kw,
                                "file": s.get("file"), "name": s.get("candidate", {}).get("name")})
                got_any += 1
            if not r.get("ok") and not saved:
                fails.append({"window": g["window"], "keyword": kw,
                              "error": r.get("error") or r.get("warning") or "无结果"})
    report["fetched"] = len(fetched)
    report["fetched_items"] = fetched[:40]
    if fails:
        report["fetch_failures"] = fails[:10]

    # 出对照图
    files = [Path(f["file"]) for f in fetched if f.get("file") and Path(f["file"]).is_file()]
    if files:
        sheet = contact_sheet(files, project / "输出" / "_补采" / "候选拼图.jpg")
        report["contact_sheet"] = sheet
        report["next"] = [
            "看图筛掉不对题的（拼图在 输出/_补采/候选拼图.jpg）",
            "筛完把留下的文件名写进 输出/_补采/保留清单.txt（一行一个），"
            "删掉或移走不要的图，然后加 --apply 重跑本脚本",
        ]

    if args.apply:
        # 重扫 + 重配
        cmd = [sys.executable, str(HERE / "select_inserts.py"),
               "--project", str(project), "--assets", str(lib), "--scan", "--apply"]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=600,
                               encoding="utf-8", errors="replace")
            report["reapply"] = {"ok": r.returncode == 0,
                                 "stdout_tail": (r.stdout or "")[-800:],
                                 "stderr_tail": (r.stderr or "")[-400:]}
        except (subprocess.SubprocessError, OSError) as exc:
            report["reapply"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    return emit(report, 0 if (fetched or args.apply) else 2)


if __name__ == "__main__":
    sys.exit(main())
