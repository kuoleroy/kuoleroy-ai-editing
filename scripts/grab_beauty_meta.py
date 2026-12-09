#!/usr/bin/env python3
"""从真实剪映草稿里采集美颜滑杆（type=figure）的 resource_id 与字段结构。

为什么要有这个工具：`add_beauty.py` 的 SKIN/SHAPE/BODY 三张表来自开源项目
capcut-mate 的 beauty_meta.py，那是**人工核对**出来的，剪映每加一个滑杆
（比如「祛斑祛痘」「清晰」）都得等上游更新，我们这边就缺项、改不了。

正确做法是自己从草稿里采：让同事在剪映里把目标滑杆拉起来（非 0）保存一次，
草稿的 `materials.effects` 里就会出现一条 `type=figure`，resource_id、
category_id、sub_type、强度落点全在里面 —— 这就是剪映自己写的，绝对权威。

用法：
  python scripts/grab_beauty_meta.py --project "D:/.../草稿目录"
  python scripts/grab_beauty_meta.py --project "..." --diff   # 只列本表还没有的
  python scripts/grab_beauty_meta.py --project "..." --emit   # 直接打印可粘贴的表行
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def find_drafts(root: Path) -> list[Path]:
    if root.is_file():
        return [root]
    hits = [root / "draft_content.json"]
    hits += sorted(root.glob("*/draft_content.json"))
    hits += sorted(root.glob("*/*/draft_content.json"))
    return [p for p in hits if p.is_file()]


def mode_of(e: dict) -> str:
    if (e.get("adjust_params") or []):
        return "adjust_param"
    if (e.get("face_adjust_params") or []):
        return "face_adjust"
    return "value"


def strength_of(e: dict) -> float:
    """返回 0-100 的面板值，用于判断这个滑杆「有没有被拉过」。"""
    if e.get("value"):
        return round(float(e["value"]) * 100, 1)
    ap = e.get("adjust_params") or []
    if ap:
        return round(float(ap[0].get("value") or 0) * 100, 1)
    fa = e.get("face_adjust_params") or []
    if fa:
        for p in (fa[0].get("adjust_params") or []):
            return round(float(p.get("value") or 0) * 100, 1)
    return 0.0


def collect(paths: list[Path]) -> dict:
    """按 resource_id 去重收集；同名滑杆可能来自 skin/body 两组，用 category_id 区分。"""
    found: dict[str, dict] = {}
    for p in paths:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        for e in (d.get("materials", {}).get("effects") or []):
            if e.get("type") != "figure":
                continue
            rid = str(e.get("resource_id") or "")
            if not rid:
                continue
            if rid in found:
                continue
            found[rid] = {
                "name": e.get("name") or "",
                "resource_id": rid,
                "category_id": e.get("category_id") or "",
                "sub_type": e.get("sub_type") or "",
                "mode": mode_of(e),
                "intensity_key": e.get("intensity_key") or "",
                "needs_path": bool(e.get("algorithm_artifact_path")),
                "strength": strength_of(e),
                "draft": p.parent.name,
            }
    return found


def group_of(cat: str) -> str:
    return {"auto-beauty2": "skin", "auto-beauty": "shape", "auto-beauty3": "body"}.get(cat, "?")


def main() -> int:
    ap = argparse.ArgumentParser(description="采集剪映草稿里的美颜滑杆元数据")
    ap.add_argument("--project", required=True, help="草稿目录、工程目录，或直接给 draft_content.json")
    ap.add_argument("--diff", action="store_true", help="只显示 add_beauty.py 里还没有的")
    ap.add_argument("--emit", action="store_true", help="打印可直接粘贴进 SKIN/SHAPE/BODY 的行")
    a = ap.parse_args()

    paths = find_drafts(Path(a.project))
    if not paths:
        print(json.dumps({"ok": False, "error": f"没找到 draft_content.json：{a.project}"},
                         ensure_ascii=False, indent=2))
        return 2

    found = collect(paths)
    if not found:
        print(json.dumps({"ok": False, "error": "草稿里没有美颜素材（materials.effects 里 type=figure 为空）",
                          "hint": "在剪映里把目标滑杆拉起来（值不为 0）后保存，再看一次"},
                         ensure_ascii=False, indent=2))
        return 2

    known: set[str] = set()
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import add_beauty  # noqa: PLC0415

        for table in (add_beauty.SKIN, add_beauty.SHAPE, add_beauty.BODY):
            for v in table.values():
                known.add(v[1])
    except Exception:  # noqa: BLE001
        known = set()

    rows = sorted(found.values(), key=lambda x: (x["category_id"], x["name"]))
    if a.diff:
        rows = [r for r in rows if r["resource_id"] not in known]

    out = []
    for r in rows:
        out.append({
            "滑杆": r["name"],
            "面板强度": r["strength"],
            "分组": group_of(r["category_id"]),
            "category_id": r["category_id"],
            "sub_type": r["sub_type"],
            "强度落点": r["mode"],
            "intensity_key": r["intensity_key"],
            "要算法路径": r["needs_path"],
            "resource_id": r["resource_id"],
            "来自草稿": r["draft"],
            "表里已有": r["resource_id"] in known,
        })

    payload = {"ok": True, "drafts": [str(p) for p in paths],
               "figure 素材数": len(found), "列出": len(out), "rows": out}

    if a.emit:
        print("# 粘进 add_beauty.py 对应表；键名自己起（英文小写），mode 按「强度落点」填")
        for r in out:
            if r["分组"] == "body":
                print(f'    # "{r["滑杆"]}": ("{r["滑杆"]}", "{r["resource_id"]}"),')
            elif r["分组"] == "shape":
                print(f'    # "{r["滑杆"]}": ("{r["滑杆"]}", "{r["resource_id"]}", '
                      f'"{r["intensity_key"]}"),')
            else:
                print(f'    # "{r["滑杆"]}": ("{r["滑杆"]}", "{r["resource_id"]}", '
                      f'"{r["强度落点"].replace("adjust_param","adjust_param")}", '
                      f'"{r["intensity_key"]}", {r["needs_path"]}),')

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
