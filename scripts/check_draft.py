#!/usr/bin/env python3
"""剪映草稿体检：找出会让剪映「打开就闪退 / 素材变红 / 打不开」的硬伤。

为什么要独立一个脚本：2026-12-07 用户问「有时候跑出来的工程，剪映打开会闪退」。
闪退是偶发的，靠回忆和猜定位不了，只能把「已知会让剪映崩的结构问题」逐条查一遍。
查不出来的就不硬编原因——体检报告最后会明确写「以下项未覆盖」。

**只读明文草稿**：剪映打开过的工程会被加密，本脚本读不了，也不该去解密绕。
要体检请用构建器留的明文备份：`<项目>/输出/工程构建/draft_content_完整工程_明文备份.json`，
或是还没被剪映打开过的草稿目录。

用法：
  python scripts/check_draft.py --draft "D:/.../草稿目录"
  python scripts/check_draft.py --draft "..../draft_content_完整工程_明文备份.json"
  python scripts/check_draft.py --draft "..." --json      # 机器可读
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 2026-12-08 更正：之前以为 `C:/Users/<用户>/...` 是"占位符，剪映按 resource_id 自己解析"。
# 实测是**错的**——剪映只读 path，读到 "<用户>" 三个字找不到文件，就弹「媒体丢失，请重新链接」。
# 所以它现在是硬伤，不是预期。
PLACEHOLDER_MARKS = ("<用户>", "<user>")
CLOUD_TYPES = {"sound", "sticker", "text", "filter", "effect", "transition"}


def load_draft(p: Path) -> tuple[dict, Path]:
    if p.is_file():
        return json.loads(p.read_text(encoding="utf-8")), p
    for name in ("draft_content.json", "draft_content_完整工程_明文备份.json"):
        f = p / name
        if f.is_file():
            return json.loads(f.read_text(encoding="utf-8")), f
    raise FileNotFoundError(f"没找到 draft_content.json：{p}")


def check(p: Path, local_jianying_ver: str = "") -> dict:
    probs: list[dict] = []
    warns: list[dict] = []

    def bad(level, code, msg, where=""):
        (probs if level == "fail" else warns).append({"code": code, "msg": msg, "where": where})

    try:
        d, used = load_draft(p)
    except json.JSONDecodeError as e:
        return {"ok": False, "fatal": f"草稿不是合法 JSON（多半已被剪映加密）：{e}",
                "problems": [], "warnings": []}
    except FileNotFoundError as e:
        return {"ok": False, "fatal": str(e), "problems": [], "warnings": []}

    # ① 画布
    cv = d.get("canvas_config") or {}
    w, h = int(cv.get("width") or 0), int(cv.get("height") or 0)
    if w <= 0 or h <= 0:
        bad("fail", "canvas", f"画布尺寸非法：{w}x{h}")
    elif w % 2 or h % 2:
        bad("warn", "canvas-odd", f"画布尺寸是奇数（{w}x{h}），部分编码器会拒绝")

    # ② 版本闸：草稿 new_version 高于本机剪映会直接拒绝编辑（历史踩过：193 vs 11.1）
    nv = str(d.get("new_version") or "")
    if nv and local_jianying_ver:
        try:
            nvmaj = int(nv.split(".")[0])
            lvmaj = int(re.sub(r"[^\d.]", "", local_jianying_ver).split(".")[0])
            # 剪映的 new_version 是「193 对应 11.8」这类映射，不是直接等于版本号；
            # 这里只在明显高出一大截时提醒，避免误报。
            if nvmaj > lvmaj * 15:
                bad("warn", "version-gate",
                    f"草稿 new_version={nv} 可能高于本机剪映 {local_jianying_ver}，低版本会拒绝打开")
        except (ValueError, IndexError):
            pass

    tracks = d.get("tracks") or []
    mats = d.get("materials") or {}
    if not tracks:
        bad("fail", "no-tracks", "没有任何轨道")

    # ③ material_id 悬空：段指向一个不存在的素材，剪映必崩
    id2cat, dup = {}, Counter()
    for cat, lst in mats.items():
        if not isinstance(lst, list):
            continue
        for m in lst:
            if isinstance(m, dict) and m.get("id"):
                dup[m["id"]] += 1
                id2cat.setdefault(m["id"], cat)
    for mid, n in dup.items():
        if n > 1:
            bad("warn", "dup-id", f"素材 id 重复 {n} 次：{mid}")

    seg_total, leaf_names = 0, set()
    for t in tracks:
        tname = str(t.get("name") or t.get("type") or "?")
        leaf_names.add(tname)
        segs = t.get("segments") or []
        if not segs:
            bad("warn", "empty-track", f"轨道「{tname}」没有任何片段（剪映一般能容忍，但容易在切轨时崩）")
        prev_end = -1
        for i, s in enumerate(segs, 1):
            seg_total += 1
            mid = s.get("material_id")
            if mid not in id2cat:
                bad("fail", "dangling", f"轨道「{tname}」第 {i} 段的 material_id 找不到对应素材：{mid}")
            tr = s.get("target_timerange") or {}
            st, du = tr.get("start"), tr.get("duration")
            if st is None or du is None:
                bad("fail", "no-timerange", f"轨道「{tname}」第 {i} 段缺 target_timerange")
                continue
            if du <= 0:
                bad("fail", "zero-dur", f"轨道「{tname}」第 {i} 段时长 <= 0（{du}）")
            if st < 0:
                bad("fail", "neg-start", f"轨道「{tname}」第 {i} 段起点为负（{st}）")
            if st < prev_end - 1000:
                bad("fail", "overlap",
                    f"轨道「{tname}」第 {i} 段与上一段重叠（上一段止于 {prev_end}，本段起于 {st}）")
            prev_end = max(prev_end, st + (du or 0))
            # source_timerange 越界（引用了素材里不存在的区间）
            src = s.get("source_timerange") or {}
            if src and src.get("duration", 0) < 0:
                bad("fail", "neg-src", f"轨道「{tname}」第 {i} 段素材区间为负")

    # ④ 总时长：content.duration 应等于所有轨道的最大结束点
    declared = int(d.get("duration") or 0)
    ends = []
    for t in tracks:
        for s in t.get("segments") or []:
            tr = s.get("target_timerange") or {}
            if tr.get("start") is not None and tr.get("duration") is not None:
                ends.append(int(tr["start"]) + int(tr["duration"]))
    if declared and ends:
        diff = abs(max(ends) - declared)
        if diff > 500_000:     # 0.5s
            bad("warn", "duration-mismatch",
                f"草稿声明时长 {declared/1e6:.2f}s，实际内容到 {max(ends)/1e6:.2f}s（差 {diff/1e6:.2f}s）")

    # ⑤ meta 与 content 的时长不一致
    meta_f = (used.parent / "draft_meta_info.json") if used.parent.is_dir() else None
    if meta_f and meta_f.is_file():
        try:
            meta = json.loads(meta_f.read_text(encoding="utf-8"))
            tm = meta.get("tm_duration") or meta.get("duration")
            if tm and declared and abs(int(tm) - declared) > 500_000:
                bad("warn", "meta-mismatch",
                    f"draft_meta_info 的时长 {int(tm)/1e6:.2f}s 与 content 声明 {declared/1e6:.2f}s 不一致")
        except Exception:  # noqa: BLE001
            bad("warn", "meta-unreadable", "draft_meta_info.json 读不了（可能已加密）")

    # ⑥ 本地素材缺失：只查真·本地路径，云端占位符不算
    missing, local_cnt = [], 0
    for cat in ("videos", "audios", "stickers", "images"):
        for m in mats.get(cat) or []:
            if not isinstance(m, dict):
                continue
            path = m.get("path") or m.get("file_Path") or ""
            if not isinstance(path, str) or not path:
                continue
            if any(k in path for k in PLACEHOLDER_MARKS):
                bad("fail", "placeholder-path",
                    f"素材路径里是字面占位符，剪映会报「媒体丢失，请重新链接」：{path[:80]}")
                continue
            if not re.match(r"^([A-Za-z]:[\\/]|\\\\)", path):
                continue
            local_cnt += 1
            if not os.path.exists(path):
                missing.append({"cat": cat, "path": path, "name": m.get("material_name") or ""})
    if missing:
        bad("fail", "missing-file",
            f"{len(missing)} 个本地素材文件不存在（剪映打开会变红，多数情况直接崩）")
        for x in missing[:8]:
            warns.append({"code": "missing-file-item",
                          "msg": f"[{x['cat']}] {x['name'] or '(无名)'} → {x['path'][:80]}",
                          "where": ""})

    # ⑦ 云素材 resource_id 形态：19 位纯数字，格式不对剪映会加载失败
    bad_rid = []
    for cat in ("stickers", "video_effects", "effects"):
        for m in mats.get(cat) or []:
            rid = str((m or {}).get("resource_id") or "")
            if rid and not re.fullmatch(r"\d{15,22}", rid):
                bad_rid.append(f"{cat}:{rid[:24]}")
    if bad_rid:
        bad("warn", "rid-format", f"{len(bad_rid)} 个 resource_id 形态异常（非纯数字）",
            "、".join(bad_rid[:5]))

    # ⑧ 文本段落没有 fill（渲染时取不到样式会崩）
    texts = {m.get("id"): m for m in (mats.get("texts") or []) if isinstance(m, dict)}
    no_fill = 0
    for t in tracks:
        if t.get("type") != "text":
            continue
        for s in t.get("segments") or []:
            m = texts.get(s.get("material_id"))
            if not m:
                continue
            try:
                c = json.loads(m.get("content") or "{}") if isinstance(m.get("content"), str) else (m.get("content") or {})
                styles = c.get("styles") or []
                if not styles or not (styles[0].get("fill")):
                    no_fill += 1
            except Exception:  # noqa: BLE001
                no_fill += 1
    if no_fill:
        bad("fail", "text-no-fill", f"{no_fill} 段文字的样式里没有 fill（剪映渲染时会取空样式）")

    return {
        "ok": not probs,
        "draft": str(used),
        "segments": seg_total,
        "tracks": len(tracks),
        "local_assets": local_cnt,
        "problems": probs,
        "warnings": warns,
        # 诚实标注边界：体检不是万能的
        "not_covered": [
            "解码层问题（素材编码/分辨率剪映不支持）",
            "云端素材未下载（音效/贴纸/滤镜需要剪映联网缓存一次）",
            "剪映自身版本 bug 与显存不足",
            "工程放在网络盘 / 杀软拦截文件读",
        ],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="剪映草稿体检（只读，不改文件）")
    ap.add_argument("--draft", required=True, help="草稿目录，或明文 draft_content.json")
    ap.add_argument("--jianying-ver", default="", help="本机剪映版本，如 11.9.3（用于版本闸判断）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    a = ap.parse_args()

    r = check(Path(a.draft).expanduser(), a.jianying_ver)
    if a.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if r.get("ok") else 3

    if r.get("fatal"):
        print(f"✗ {r['fatal']}")
        print("  提示：剪映打开过的草稿会加密。用 <项目>/输出/工程构建/draft_content_完整工程_明文备份.json 体检。")
        return 2

    print(f"体检：{r['draft']}")
    print(f"  轨道 {r['tracks']} 条 / 片段 {r['segments']} 段 / 本地素材 {r['local_assets']} 个")
    if r["problems"]:
        print(f"\n✗ 硬伤 {len(r['problems'])} 项（会导致打不开 / 闪退）：")
        for x in r["problems"]:
            print(f"  · [{x['code']}] {x['msg']}")
    else:
        print("\n✓ 没有发现结构性硬伤。")
    if r["warnings"]:
        print(f"\n⚠ 可疑 {len(r['warnings'])} 项：")
        for x in r["warnings"]:
            print(f"  · [{x['code']}] {x['msg']}")
    print("\n未覆盖（体检查不出，需人判断）：")
    for x in r["not_covered"]:
        print(f"  - {x}")
    return 0 if r["ok"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
