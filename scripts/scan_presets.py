#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""预设目录扫描（`PRESET_SCAN_V1`）——把同事自己的素材包 / 样式 / 样板工程列入清单。

为什么需要
----------
2026-11-23 用户：「同事们会用到他们自己的各种预设……可以弄一个路径让同事填入预设的地址，
然后 AI 根据内容去调整预设」。三种东西混在一起放，AI 直接 ls 分不清哪个是素材包、
哪个是样式参数、哪个是能当模板的工程，所以先扫成一份清单。

目录约定（不强制，认得出就列，认不出进 unknown）
------------------------------------------------
    <预设根>/
      素材/<主题>/*.jpg|png|webp|mp4|mov     按主题分组的素材包
      样式/*.json                            剪映样式参数（顶标题/字幕/转场/滤镜…）
      工程/<名称>/draft_content.json          可当模板复用的剪映工程
      预设清单.json                          本脚本生成，别手改

环境变量 `JY_PRESET_DIR` 指到预设根，各脚本不必每次传路径。

用法
----
    python <SKILL_DIR>/scripts/scan_presets.py --root "D:/work/我的预设"
    python <SKILL_DIR>/scripts/scan_presets.py            # 读 JY_PRESET_DIR
    python <SKILL_DIR>/scripts/scan_presets.py --root ... --out 输出/预设清单.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VID_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}

# 样式 JSON 里出现这些键，说明它是一份「可调参数」的预设，不是素材清单
STYLE_KEYS = {
    "top_title": "顶标题",
    "subtitle": "字幕",
    "disclaimer": "免责",
    "transition": "转场",
    "filter": "滤镜",
    "beauty": "美颜",
    "stickers": "贴纸",
    "audio": "音频",
    "cover": "封面",
    "params": "布局",
}


def _count_kinds(files: list) -> dict:
    imgs = [f for f in files if f.suffix.lower() in IMG_EXT]
    vids = [f for f in files if f.suffix.lower() in VID_EXT]
    return {"images": len(imgs), "videos": len(vids),
            "other": len(files) - len(imgs) - len(vids),
            "samples": [f.name for f in (imgs + vids)[:5]]}


def scan_material(root: Path) -> list:
    """素材包：`素材/<主题>/` 每个子目录算一包；直接放的文件算「默认」包。"""
    base = root / "素材"
    out = []
    if not base.is_dir():
        return out
    loose = [p for p in base.iterdir() if p.is_file()]
    if loose:
        out.append({"theme": "默认", "dir": str(base), **_count_kinds(loose)})
    for d in sorted(p for p in base.iterdir() if p.is_dir()):
        files = [p for p in d.rglob("*") if p.is_file()]
        if files:
            out.append({"theme": d.name, "dir": str(d), **_count_kinds(files)})
    return out


def scan_styles(root: Path) -> list:
    """样式：读 JSON 顶层键，命中 STYLE_KEYS 的才当预设列出来。"""
    base = root / "样式"
    out = []
    if not base.is_dir():
        return out
    for f in sorted(base.glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            out.append({"file": str(f), "name": f.stem, "ok": False,
                        "error": f"{type(exc).__name__}: {exc}"})
            continue
        if not isinstance(d, dict):
            out.append({"file": str(f), "name": f.stem, "ok": False,
                        "error": "顶层不是对象"})
            continue
        hit = [STYLE_KEYS[k] for k in d if k in STYLE_KEYS]
        out.append({
            "file": str(f), "name": str(d.get("name") or f.stem), "ok": True,
            "covers": hit or ["未识别"],
            "keys": sorted(d.keys())[:12],
            # 把能直接改的值带出来，AI 调参时不用再读一遍文件
            "editable": {k: d.get(k) for k in ("top_title", "subtitle", "transition", "filter")
                         if k in d},
        })
    return out


def scan_projects(root: Path) -> list:
    """样板工程：有 draft_content.json 的目录。明文才列轨道名，加密只报存在。"""
    base = root / "工程"
    out = []
    if not base.is_dir():
        return out
    for d in sorted(p for p in base.iterdir() if p.is_dir()):
        dc = d / "draft_content.json"
        if not dc.is_file():
            continue
        item = {"name": d.name, "dir": str(d), "plaintext": False, "tracks": [],
                "segments": None, "note": ""}
        try:
            head = dc.read_bytes()[:64].lstrip()
            if head[:1] == b"{":
                data = json.loads(dc.read_text(encoding="utf-8-sig"))
                item["plaintext"] = True
                item["tracks"] = [str(t.get("name") or t.get("type"))
                                  for t in (data.get("tracks") or [])]
                item["segments"] = sum(len(t.get("segments") or [])
                                       for t in (data.get("tracks") or []))
            else:
                item["note"] = "工程是加密的：轨道/样式读不出来，只能当整体模板拷走"
        except Exception as exc:  # noqa: BLE001
            item["note"] = f"读取失败：{type(exc).__name__}: {exc}"
        out.append(item)
    return out


def scan(root: Path) -> dict:
    mats = scan_material(root)
    styles = scan_styles(root)
    projs = scan_projects(root)
    notes = []
    if not root.is_dir():
        return {"ok": False, "error": f"预设目录不存在：{root}"}
    if not (mats or styles or projs):
        notes.append("三类都没扫到。检查目录名是否为「素材」「样式」「工程」，或直接把文件放进「素材/」下")
    else:
        if mats:
            notes.append(f"素材包 {len(mats)} 个（共 {sum(m['images'] for m in mats)} 图 / "
                         f"{sum(m['videos'] for m in mats)} 视频）")
        if styles:
            ok = [s for s in styles if s.get("ok")]
            notes.append(f"样式 {len(ok)}/{len(styles)} 份可用")
        if projs:
            plain = [p for p in projs if p["plaintext"]]
            notes.append(f"样板工程 {len(projs)} 个（明文 {len(plain)} 个可读样式）")
        enc = [p["name"] for p in projs if not p["plaintext"]]
        if enc:
            notes.append("加密工程只能当整体模板：" + "、".join(enc[:5]))
    return {
        "ok": True,
        "version": "PRESET_SCAN_V1",
        "root": str(root),
        "material_packs": mats,
        "styles": styles,
        "projects": projs,
        "notes": notes,
        "how_to_use": [
            "配片缺图：先看 material_packs 里哪个主题对得上，把该包目录加进素材索引",
            "样式要改：读 styles[].editable，按文案内容调值后写进任务单（如 top_title.color / duration）",
            "当模板：projects 里明文工程可直接 extract_style 提样式；加密工程只能整份拷走用",
        ],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="扫描同事的预设目录，生成给 AI 读的清单")
    ap.add_argument("--root", default="", help="预设根目录；缺省读 JY_PRESET_DIR")
    ap.add_argument("--out", default="", help="清单输出路径，默认 <root>/预设清单.json")
    ap.add_argument("--json", action="store_true", help="只打印 JSON（默认也打印）")
    args = ap.parse_args()

    root = Path(args.root or os.environ.get("JY_PRESET_DIR") or "").expanduser()
    if not str(root) or str(root) == ".":
        msg = "没给 --root，也没设 JY_PRESET_DIR。让同事把预设目录填进环境变量，或直接传 --root"
        print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
        return 2

    res = scan(root)
    if res.get("ok") and args.out:
        outp = Path(args.out).expanduser()
    elif res.get("ok"):
        outp = root / "预设清单.json"
    else:
        outp = None
    if outp:
        try:
            outp.parent.mkdir(parents=True, exist_ok=True)
            outp.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
            res["out"] = str(outp)
        except OSError as exc:
            res["out_error"] = f"清单写入失败：{exc}"

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
