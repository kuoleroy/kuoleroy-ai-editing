#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""导出 pyJianYingDraft 静态表里的转场 / 滤镜 / 特效清单（可直接点名的名字表）。

为什么需要它
------------
`assets/素材库.json` 是从剪映面板缓存抓的，给的是 `resource_id` + 名字；
但写进草稿要的是**静态表里的完整 meta**（转场/特效还多一个短 `effect_id` 和 `md5`，
面板缓存里没有）。所以「能写进工程的」= 静态表里有的那批；静态表名字可以直接
写进任务单（`transition.name` / `filter.type`），面板独有的新素材暂时只能看不能用。

用法
----
  python list_jianying_effects.py                       # 转场 + 滤镜 + 特效 三份
  python list_jianying_effects.py --kind transition     # 只导转场
  python list_jianying_effects.py --kind filter  # 导滤镜（含会员素材，团队全员有剪映 VIP）
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ASSETS = Path(__file__).resolve().parent.parent / "assets"

KIND_MAP = {
    "transition": ("TransitionType", "转场库.json", "转场"),
    "filter": ("FilterType", "滤镜库_静态表.json", "滤镜"),
    "effect": ("VideoSceneEffectType", "特效库_静态表.json", "特效"),
}


def load_library_ids() -> dict[str, set]:
    """面板素材库里每个面板有哪些 resource_id，用来标「库里也有」。"""
    out: dict[str, set] = {}
    try:
        raw = json.loads((ASSETS / "素材库.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return out
    for x in raw.get("items") or []:
        out.setdefault(x.get("panel") or "", set()).add(str(x.get("resource_id") or ""))
    return out


def dump(kind: str) -> dict:
    import pyJianYingDraft as jy

    attr, out_name, panel = KIND_MAP[kind]
    enum = getattr(jy, attr, None)
    if enum is None:
        raise SystemExit(f"pyJianYingDraft 里没有 {attr}")
    lib = load_library_ids().get(panel, set())

    rows = []
    for name, m in vars(enum).items():
        if name.startswith("_"):
            continue
        v = getattr(m, "value", None)
        if v is None:
            continue
        try:
            rid = str(v.resource_id)
            row = {
                "name": getattr(v, "name", name),
                "enum_name": name,
                "resource_id": rid,
                "effect_id": str(getattr(v, "effect_id", "")),
                "is_vip": bool(getattr(v, "is_vip", False)),
                "in_panel_library": rid in lib,
            }
            if kind == "transition":
                row["default_duration_us"] = int(getattr(v, "default_duration", 0) or 0)
                row["is_overlap"] = bool(getattr(v, "is_overlap", False))
            rows.append(row)
        except Exception:  # noqa: BLE001
            continue

    rows.sort(key=lambda x: (not x["in_panel_library"], x["name"]))
    hit = sum(1 for x in rows if x["in_panel_library"])
    payload = {
        "version": "JY_STATIC_TABLE_V1",
        "kind": kind,
        "panel": panel,
        "captured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": f"pyJianYingDraft.{attr}（剪映 11.7 静态表，含写草稿必需的短 effect_id）",
        "note": "这些名字可直接写进任务单；in_panel_library=true 表示剪映面板缓存里也有同 id，"
                "好看封面/看分类时去 assets/素材库.json 查",
        "count": len(rows),
        "in_panel_library": hit,
        "items": rows,
    }
    dest = ASSETS / out_name
    dest.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{panel}：{len(rows)} 个（面板库里也有 {hit} 个）→ {dest.name}")
    if rows:
        print("  样例：" + "，".join(f"{x['name']}({x['resource_id'][:6]}…)" for x in rows[:5]))
    return payload


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", default="", choices=["", "transition", "filter", "effect"],
                    help="不填则三份都导")
    args = ap.parse_args()
    kinds = [args.kind] if args.kind else list(KIND_MAP)
    for k in kinds:
        dump(k)
    return 0


if __name__ == "__main__":
    sys.exit(main())
