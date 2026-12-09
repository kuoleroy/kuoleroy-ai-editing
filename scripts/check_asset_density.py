#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""素材密度体检（`ASSET_DENSITY_V1`）——开跑前先看素材够不够。

团队口径（2026-11-20 定稿）
--------------------------
**每 30 秒：3–4 张图片 + 2–3 个视频片段。**

等价于每分钟 6–8 图 + 4–6 视频。按 30 秒算更准——抖音口播片子多是 40–60 秒，
用「每分钟」会在半分钟档位上取整取偏。

低于这个密度，配片不够分，结果就是：同一条里反复用同一张图、或者干脆少插（画面变呆）。
素材不够时**不要硬跑**——跑完才发现每条只有 1 个插入点，等于白跑一轮。

用法
----
    # 按条数算（每条按 1 分钟估）
    python <SKILL_DIR>/scripts/check_asset_density.py \\
        --images D:/work/素材/乙医生 --videos D:/work/素材/乙医生 --episodes 15

    # 按总时长算（更准，能给就直接给）
    python <SKILL_DIR>/scripts/check_asset_density.py \\
        --images <图> --videos <视频> --minutes 12.5

    # 直接从批次目录数条数（找 匹配汇总.csv / 子目录）
    python <SKILL_DIR>/scripts/check_asset_density.py --root <批次目录> \\
        --images <图> --videos <视频>

口径唯一来源
------------
    assets/asset-density.json（每 30 秒 3–4 图 + 2–3 视频 = 每分钟 6–8 图 + 4–6 视频）
    命令行只做临时覆盖：--img-per-30s 3-4 --vid-per-30s 2-3（或旧口径 --img-per-min）

判定
----
按**下限**判「够不够」，按下限+上限给区间。低于下限判 FAIL（会硬拦），
在区间内 PASS，超过上限给一句「素材很充裕」。
"""
import argparse
import csv
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SKILL = Path(__file__).resolve().parent.parent
RULE_FILE = SKILL / "assets" / "asset-density.json"
_FALLBACK_RULE = {"rule_id": "ASSET_DENSITY_V1",
                  "img_per_30s": [3, 4], "vid_per_30s": [2, 3],
                  "img_per_min": [6, 8], "vid_per_min": [4, 6]}

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm"}


def load_rule() -> dict:
    """素材密度口径：只认 `assets/asset-density.json`。

    以前这里写死 3-4/2-3、`batch_run` 写死 ×5/×3、SKILL.md 写 5–7/3–5，
    三处互相矛盾 —— 单跑体检判 FAIL 的素材，batch_run 直接放行。
    现在两边都读同一份；读不到才退回内置默认并打一行 warning（不崩）。
    """
    try:
        d = json.loads(RULE_FILE.read_text(encoding="utf-8"))
        if d.get("img_per_30s") and d.get("vid_per_30s"):
            return d
        raise ValueError("缺 img_per_30s / vid_per_30s")
    except (OSError, ValueError) as exc:
        print(f"[warning] 读不到 {RULE_FILE.name}（{type(exc).__name__}），"
              f"退回内置口径 3-4 图 / 2-3 视频", file=sys.stderr)
        return dict(_FALLBACK_RULE)


def _rng_text(pair) -> str:
    lo, hi = pair
    return f"{lo:g}-{hi:g}"


def count_assets(root: str) -> dict:
    """数一个目录里的图片/视频（递归，按扩展名）。"""
    if not root:
        return {"images": 0, "videos": 0, "root": ""}
    p = Path(root).expanduser()
    if not p.exists():
        return {"images": 0, "videos": 0, "root": str(p), "error": "路径不存在"}
    files = [p] if p.is_file() else [x for x in p.rglob("*") if x.is_file()]
    ni = sum(1 for f in files if f.suffix.lower() in IMAGE_EXT)
    nv = sum(1 for f in files if f.suffix.lower() in VIDEO_EXT)
    return {"images": ni, "videos": nv, "root": str(p)}


def count_episodes(root: str) -> int:
    """从批次目录数条数：优先读 匹配汇总.csv，否则数含文案的子目录。"""
    p = Path(root).expanduser()
    if not p.is_dir():
        return 0
    for name in ("匹配汇总.csv", "提取清单.csv"):
        f = p / name
        if f.is_file():
            try:
                with f.open(encoding="utf-8-sig", newline="") as fh:
                    rows = list(csv.DictReader(fh))
                if rows:
                    return len(rows)
            except OSError:
                pass
    # 退化为数「有 txt/docx 的子目录」
    n = 0
    for d in p.iterdir():
        if not d.is_dir() or d.name.startswith(("_", ".")):
            continue
        if any(d.glob("*.txt")) or any(d.glob("*.docx")):
            n += 1
    return n


def main() -> int:
    rule = load_rule()
    _im, _vm = rule["img_per_min"], rule["vid_per_min"]
    _i30, _v30 = rule["img_per_30s"], rule["vid_per_30s"]
    ap = argparse.ArgumentParser(
        description=(f"素材密度体检：每分钟 {_im[0]:g}–{_im[1]:g} 图 + "
                     f"{_vm[0]:g}–{_vm[1]:g} 视频"
                     f"（每 30 秒 {_i30[0]:g}–{_i30[1]:g} 图 + "
                     f"{_v30[0]:g}–{_v30[1]:g} 视频）"))
    ap.add_argument("--images", default="", help="图片素材目录（可与视频同一个目录）")
    ap.add_argument("--videos", default="", help="视频素材目录（可与图片同一个目录）")
    ap.add_argument("--root", default="", help="批次目录（用来数条数）")
    ap.add_argument("--episodes", type=int, default=0, help="条数；不给就从 --root 数")
    ap.add_argument("--minutes", type=float, default=0.0, help="总时长（分钟）；优先于条数")
    ap.add_argument("--img-per-30s", default=_rng_text(_i30),
                    help=f"每 30 秒图片需求，默认 {_rng_text(_i30)}（来自 asset-density.json）")
    ap.add_argument("--vid-per-30s", default=_rng_text(_v30),
                    help=f"每 30 秒视频需求，默认 {_rng_text(_v30)}（来自 asset-density.json）")
    ap.add_argument("--img-per-min", default="", help="（旧口径）每分钟图片需求，给了就以它为准")
    ap.add_argument("--vid-per-min", default="", help="（旧口径）每分钟视频需求")
    ap.add_argument("--sec-per-episode", type=float, default=60.0,
                    help="没给 --minutes 时，每条的估算时长（秒），默认 60")
    args = ap.parse_args()

    def _range(s: str, dflt: tuple) -> tuple:
        """解析 `3-4`；写坏了就用调用方给的默认（来自 asset-density.json），不猜。"""
        try:
            lo, _, hi = s.partition("-")
            a, b = float(lo), float(hi or lo)
            return (min(a, b), max(a, b))
        except ValueError:
            return dflt

    # 口径：优先旧的每分钟参数（兼容），否则按每 30 秒换算成每分钟
    if args.img_per_min:
        img_rng = _range(args.img_per_min, (float(_im[0]), float(_im[1])))
    else:
        lo, hi = _range(args.img_per_30s, (float(_i30[0]), float(_i30[1])))
        img_rng = (lo * 2, hi * 2)
    if args.vid_per_min:
        vid_rng = _range(args.vid_per_min, (float(_vm[0]), float(_vm[1])))
    else:
        lo, hi = _range(args.vid_per_30s, (float(_v30[0]), float(_v30[1])))
        vid_rng = (lo * 2, hi * 2)

    ing = count_assets(args.images)
    vng = count_assets(args.videos)
    # 两个路径可能同一个目录：别重复计
    if args.images and args.videos and Path(args.images).expanduser().resolve() == \
            Path(args.videos).expanduser().resolve():
        merged = ing
    else:
        merged = {"images": ing["images"], "videos": vng["videos"]}

    episodes = args.episodes or (count_episodes(args.root) if args.root else 0)
    if args.minutes > 0:
        minutes = args.minutes
    elif episodes > 0:
        minutes = episodes * args.sec_per_episode / 60.0
    else:
        print(json.dumps({
            "ok": False,
            "error": "既没给 --minutes 也没给 --episodes/--root，算不出需求",
            "hint": "给 --root <批次目录> 让脚本自己数条数，或直接给 --episodes 15",
        }, ensure_ascii=False, indent=2))
        return 2

    need_img = (round(minutes * img_rng[0], 1), round(minutes * img_rng[1], 1))
    need_vid = (round(minutes * vid_rng[0], 1), round(minutes * vid_rng[1], 1))

    img_ok = merged["images"] >= need_img[0]
    vid_ok = merged["videos"] >= need_vid[0]

    gaps = []
    if not img_ok:
        gaps.append(f"图片缺 {int(need_img[0] - merged['images'])} 张"
                    f"（有 {merged['images']}，下限 {int(need_img[0])}）")
    if not vid_ok:
        gaps.append(f"视频缺 {int(need_vid[0] - merged['videos'])} 个"
                    f"（有 {merged['videos']}，下限 {int(need_vid[0])}）")

    payload = {
        "ok": img_ok and vid_ok,
        "rule_id": rule.get("rule_id") or "ASSET_DENSITY_V1",
        "total_minutes": round(minutes, 2),
        "episodes": episodes or None,
        "have": {"images": merged["images"], "videos": merged["videos"]},
        "need": {"images": [int(x) if x == int(x) else x for x in need_img],
                 "videos": [int(x) if x == int(x) else x for x in need_vid]},
        "rule": {"img_per_30s": [x / 2 for x in img_rng],
                 "vid_per_30s": [x / 2 for x in vid_rng],
                 "img_per_min": list(img_rng), "vid_per_min": list(vid_rng)},
        "gaps": gaps,
        "paths": {"images": ing.get("root") or None, "videos": vng.get("root") or None},
    }
    if not payload["ok"]:
        payload["next"] = ("补素材后再跑。素材不够硬跑的结果是每条只有 1–2 个插入点、"
                           "画面僵住，跑完还得重来一轮。口径：每 30 秒 3–4 图 + 2–3 视频。")
    elif merged["images"] >= need_img[1] and merged["videos"] >= need_vid[1]:
        payload["note"] = "素材很充裕，可以放心跑；跨条复用压力小"
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
