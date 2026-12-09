#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""草稿可读性分析（DRAFT_PROBE_V1）——判断一个剪映草稿能不能被程序接手改。

为什么需要
----------
2026-11-26 实测：剪映 11.7 打开过的草稿会被**加密保存**，`draft_content.json`
读出来不是 JSON（`Extra data: line 1 column 2`），我们的 pyJianYingDraft 直接失效。
2026-11-27 豆包工作接入剪映官方插件，也能产出草稿——但产出的是明文还是密文、
结构稳不稳定，**决定了我们能不能「豆包粗剪 → 我们套规范」接力**。

这个脚本只回答三个问题：
1. 这个草稿的 draft_content.json 是明文 JSON 吗？
2. 如果是，里面有什么（轨道、素材、文字、时间轴）？
3. 我们的构建器要写哪些字段，这些字段存在吗？

用法
----
    python scripts/analyze_draft.py --draft "庚医生-卡片v13"
    python scripts/analyze_draft.py --draft-dir "D:/Program Files/JianyingPro Drafts/<名>"
    python scripts/analyze_draft.py --new-since "D:/work/成片/_probe/草稿快照_装插件前.json"
"""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

DEFAULT_DRAFTS = Path("D:/Program Files/JianyingPro Drafts")


def probe(draft_dir: Path) -> dict:
    """分析一个草稿目录。返回结构化结论。"""
    dc = draft_dir / "draft_content.json"
    res = {"draft": draft_dir.name, "dir": str(draft_dir),
           "has_content": dc.is_file(), "readable": False,
           "format": "missing", "error": "", "size": 0}
    if not dc.is_file():
        return res
    res["size"] = dc.stat().st_size
    raw = dc.read_bytes()

    # ① 明文判定：能整体 json.loads 才算可接手
    try:
        data = json.loads(raw.decode("utf-8"))
        res["readable"] = True
        res["format"] = "plain_json"
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        res["format"] = "encrypted_or_binary"
        res["error"] = f"{type(exc).__name__}: {str(exc)[:80]}"
        head = raw[:48]
        res["head_hex"] = head.hex()
        res["head_ascii"] = "".join(chr(b) if 32 <= b < 127 else "." for b in head)
        return res

    # ② 结构统计
    res["duration_s"] = round((data.get("duration") or 0) / 1e6, 3)
    tracks = data.get("tracks") or []
    res["tracks"] = [{"type": t.get("type"), "name": t.get("name") or "",
                      "segments": len(t.get("segments") or [])} for t in tracks]
    res["track_count"] = len(tracks)
    res["track_types"] = dict(Counter(t.get("type") for t in tracks))

    mats = data.get("materials") or {}
    res["materials"] = {k: len(v) for k, v in mats.items() if isinstance(v, list) and v}

    # ③ 我们写草稿依赖的关键字段（缺了就没法用 pyJianYingDraft 改）
    need = {
        "materials.texts": bool(mats.get("texts")),
        "materials.videos": bool(mats.get("videos")),
        "materials.audios": bool(mats.get("audios")),
        "canvas_config": bool(data.get("canvas_config")),
        "tracks[].segments": any(t.get("segments") for t in tracks),
    }
    res["required_fields"] = need
    res["all_required"] = all(need.values())

    # ④ 文字素材的样式字段（花字/字号要能写进去）
    t0 = (mats.get("texts") or [{}])[0]
    if t0:
        c = t0.get("content")
        try:
            obj = json.loads(c) if isinstance(c, str) else (c or {})
        except ValueError:
            obj = {}
        st = (obj.get("styles") or [{}])[0]
        res["text_sample"] = {
            "has_content_json": bool(obj),
            "keys_in_style": sorted(st.keys())[:10],
            "has_size": "size" in st,
            "text": str(obj.get("text") or "")[:20],
        }
    return res


def find_new(snap_path: Path) -> list:
    """跟快照比，找出新增/改动过的草稿。"""
    try:
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    old = {d["name"]: d.get("mtime", 0) for d in snap.get("drafts") or []}
    base = Path(snap.get("dir") or DEFAULT_DRAFTS)
    out = []
    if not base.is_dir():
        return []
    for d in sorted(base.iterdir()):
        if not d.is_dir():
            continue
        try:
            mt = int(d.stat().st_mtime)
        except OSError:
            continue
        if d.name not in old:
            out.append({"name": d.name, "kind": "new", "dir": d})
        elif mt > old[d.name] + 60:
            out.append({"name": d.name, "kind": "modified", "dir": d})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="草稿可读性分析 DRAFT_PROBE_V1")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--draft", default="", help="草稿名（在默认草稿目录下找）")
    g.add_argument("--draft-dir", default="", help="草稿目录绝对路径")
    g.add_argument("--new-since", default="", help="跟快照 json 比，分析新增/改动的草稿")
    ap.add_argument("--drafts-root", default=str(DEFAULT_DRAFTS))
    args = ap.parse_args()

    targets = []
    if args.draft:
        targets = [Path(args.drafts_root) / args.draft]
    elif args.draft_dir:
        targets = [Path(args.draft_dir)]
    else:
        targets = [x["dir"] for x in find_new(Path(args.new_since))]
        if not targets:
            print(json.dumps({"ok": False, "error": "跟快照比没有新增或改动的草稿"},
                             ensure_ascii=False, indent=2))
            return 2

    results = []
    for t in targets:
        if not t.is_dir():
            results.append({"draft": t.name, "error": f"目录不存在：{t}"})
            continue
        results.append(probe(t))

    ok = all(r.get("readable") for r in results)
    print(json.dumps({"ok": ok, "count": len(results), "results": results},
                     ensure_ascii=False, indent=2))

    # 人读小结
    print("\n—— 小结 ——", file=sys.stderr)
    for r in results:
        if r.get("readable"):
            print(f"  ✓ {r['draft']}：明文可读，{r['track_count']} 轨 / "
                  f"{r['duration_s']}s / 关键字段齐全={r['all_required']}", file=sys.stderr)
        elif r.get("format") == "encrypted_or_binary":
            print(f"  ✗ {r['draft']}：加密或二进制（{r.get('error','')}），程序无法接手",
                  file=sys.stderr)
        else:
            print(f"  ? {r['draft']}：{r.get('error') or '无 draft_content.json'}",
                  file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
