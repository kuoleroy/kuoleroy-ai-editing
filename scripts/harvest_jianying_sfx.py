#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从本机剪映草稿里提取**用过的音效**（`JY_SFX_HARVEST_V1`）。

为什么需要
----------
剪映音效在草稿里是 `type="sound"`，带 `resource_id`（云端 id）和 `path`
（`Cache/music/<md5>.mp3`）。**有 resource_id，同事打开时剪映会自己从云端下载**，
所以只要把这份「id ↔ 名字 ↔ md5」清单攒出来，就能在写工程时用云端资源，
而不是引用本机文件（后者跨机器必丢）。

面板清单（`ressdk_db/*.db` 的 `panel_*` 表）被清空时拿不到全量音效库，
但**草稿里用过的音效**还在——先收这部分，够用且一定准。

用法
----
    # 扫默认草稿目录
    python <SKILL_DIR>/scripts/harvest_jianying_sfx.py

    # 指定草稿目录 / 输出
    python <SKILL_DIR>/scripts/harvest_jianying_sfx.py \\
        --drafts-dir "D:/Program Files/JianyingPro Drafts" --out assets/剪映音效库.json

产出
----
`assets/剪映音效库.json`：`items=[{resource_id, name, md5, duration_us, category_name, seen_in}]`
按 resource_id 去重，保留出现的草稿名，便于追溯。
"""
import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
sys.path.insert(0, str(HERE))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _default_drafts() -> list[Path]:
    """剪映草稿根候选（盘符不写死：同事可能没有 D 盘）。"""
    import pathportable as pp
    return pp.draft_roots()


DEFAULT_DRAFTS = _default_drafts()


def load_draft_json(p: Path):
    """读草稿明文；加密的自动调解密脚本。"""
    raw = p.read_bytes()
    if raw[:1] in (b"{", b"["):
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None
    try:
        import jy_draft_decrypt as jd
        dec = jd.DraftDecryptor(jd._find_install_dir())
        try:
            out = dec.decrypt_bytes(raw)
        finally:
            dec.close()
        return json.loads(out.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def harvest(drafts_dir: Path) -> dict:
    items = {}
    drafts = [d for d in drafts_dir.iterdir()
              if d.is_dir() and (d / "draft_content.json").is_file()]
    for d in drafts:
        data = load_draft_json(d / "draft_content.json")
        if not isinstance(data, dict):
            continue
        for a in ((data.get("materials") or {}).get("audios") or []):
            if not isinstance(a, dict):
                continue
            if str(a.get("type")) != "sound":
                continue
            rid = str(a.get("resource_id") or "").strip()
            name = str(a.get("name") or "").strip()
            path = str(a.get("path") or "")
            md5 = Path(path).stem if path else ""
            if not rid and not md5:
                continue
            key = rid or f"md5:{md5}"
            it = items.setdefault(key, {
                "resource_id": rid,
                "name": name,
                "md5": md5,
                "duration_us": a.get("duration"),
                "category_name": a.get("category_name") or "",
                "seen_in": [],
            })
            if d.name not in it["seen_in"]:
                it["seen_in"].append(d.name)
            if not it["name"] and name:
                it["name"] = name
    return {
        "version": 1,
        "rule_id": "JY_SFX_HARVEST_V1",
        "source": str(drafts_dir),
        "note": ("从本机剪映草稿里收集「用过的音效」。带 resource_id 的可在工程里直接引用，"
                 "剪映会按 id 从云端下载，换机器不丢。"
                 "全量音效库仍需扫剪映音效面板（面板清单被清空时拿不到）。"),
        "drafts_scanned": len(drafts),
        "count": len(items),
        "items": sorted(items.values(), key=lambda x: -len(x["seen_in"])),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="从剪映草稿提取用过的音效清单")
    ap.add_argument("--drafts-dir", default="", help="剪映草稿根目录（默认自动找）")
    # 默认写 _local：本机采集结果不该覆盖要发给同事的团队基线
    # （要更新基线就显式 --out assets/剪映音效库.json）
    ap.add_argument("--out", default=str(SKILL / "assets" / "_local" / "剪映音效库.json"))
    ap.add_argument("--force", action="store_true",
                    help="本次采到 0 条也照样覆盖（默认保留原清单，防止把基线写成空）")
    args = ap.parse_args()

    root = Path(args.drafts_dir).expanduser() if args.drafts_dir else None
    if root is None or not root.is_dir():
        root = next((p for p in DEFAULT_DRAFTS if p.is_dir()), None)
    if root is None:
        print(json.dumps({"ok": False, "error": "找不到剪映草稿目录，用 --drafts-dir 指定"},
                         ensure_ascii=False, indent=2))
        return 2

    r = harvest(root)
    out = Path(args.out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)

    # 先拿同事的：音效库只能从「草稿里用过的」收，本机草稿用得少就只剩几十条。
    # 用户 2026-11-25：「剪映音效库到时候还得以同事们的为主」——所以先 pull 共享，
    # 再补本机扫到的，最后并回去。pull 失败不影响采集。
    try:
        import index_store as _ix
        _got = _ix.pull(verbose=False)
        _n = sum(int(x.get("added") or 0) for x in (_got.get("pulled") or []))
        if _n:
            print(f"  ⇅ 先从共享拿到同事的音效 {_n} 条", file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass

    # 采到 0 条不要覆盖已有清单：剪映一升级，草稿就解不开了（11.8.0 实测），
    # 这时静默写 0 会把团队基线清空，而人只看到「采集成功」。
    kept = 0
    if r["count"] == 0 and out.is_file() and not args.force:
        try:
            old = json.loads(out.read_text(encoding="utf-8"))
            kept = len(old.get("items") or [])
        except Exception:  # noqa: BLE001
            kept = 0
    if kept:
        print(json.dumps({
            "ok": True, "drafts_scanned": r["drafts_scanned"], "count": 0,
            "kept_previous": kept, "out": str(out),
            "warning": ("本次 0 条（多半是剪映版本升级后草稿解不开），已保留原清单；"
                        "确实要清空请加 --force"),
        }, ensure_ascii=False, indent=2))
        return 0

    out.write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    # 自动并入共享索引：剪辑同事只给提示词，命令全由 AI 代劳（失败静默）
    try:
        import index_store as _ix
        _ix.auto_share(["剪映音效库.json"])
    except Exception:  # noqa: BLE001
        pass
    print(json.dumps({
        "ok": True, "drafts_scanned": r["drafts_scanned"], "count": r["count"],
        "out": str(out),
        "with_resource_id": sum(1 for x in r["items"] if x["resource_id"]),
        "sample": [{"name": x["name"], "resource_id": x["resource_id"]} for x in r["items"][:5]],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
