#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交付前路径审计（`PATH_PORTABILITY_V1`）——挡住「本机能用、同事机器必丢」的工程。

背景（2026-11-20 用户投诉）
--------------------------
音效写成 `D:\\work\\素材\\音效\\sfx_xxx.mp3`（我这台机器的绝对路径），
同事机器上没有这个目录 → **音效轨整条变空**。用户原话：

> 这种出现的本地绝对路径 以后优化技能的时候要绝对禁止，这导致了同事出现了各种问题，
> 我要做的是同事环境通用啊

所以交付前必须审：工程里引用的每个文件，**同事机器上拿不到就不许交付**。

怎么判「同事拿不到」
--------------------
分三类，判定逻辑不同：

| 素材类型 | 该怎么引用 | 判定 |
|---|---|---|
| 用户自己的图片/视频 | 绝对路径（剪映格式所限），但由**当次批次**提供 | 只要在当次 `--images/--videos` 目录内 → 可移植 |
| 剪映云端资源（音效/BGM/贴纸） | **`resource_id`**，剪映按 id 从云端下 | 有 `resource_id` → 可移植；只有本地路径 → **不可移植** |
| 技能自带公共资源（音效库/BGM 库） | 不该进工程 | 一律 **FAIL** |

用法
----
    python <SKILL_DIR>/scripts/audit_path_portability.py \\
        --draft <工程目录> --images <当次图片目录> --videos <当次视频目录>

    # 只看不判（调试）
    python <SKILL_DIR>/scripts/audit_path_portability.py --draft <工程目录> --report-only

输出 JSON：`ok` + `fail`（不可移植，必须改）+ `warn`（可疑），每条带文件与原因。
"""
import argparse
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

DRAFT_FILES = ("draft_content.json", "draft_info.json", "draft.json")
# 技能自带公共资源库的特征（这些绝不能出现在工程里）
SKILL_LIB_HINTS = ("\\素材\\音效\\", "/素材/音效/", "\\素材\\BGM\\", "/素材/BGM/",
                   "\\素材\\贴纸", "/素材/贴纸", "\\素材\\broll", "/素材/broll")
# 音频类材质：只认 path 的就是不可移植
AUDIO_KEYS = ("audios",)


def _load(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _in_dirs(p: str, dirs: list) -> bool:
    if not p:
        return False
    try:
        rp = Path(p).resolve()
    except (OSError, ValueError):
        return False
    for d in dirs:
        if not d:
            continue
        try:
            rd = Path(d).resolve()
        except (OSError, ValueError):
            continue
        if rp == rd or rd in rp.parents:
            return True
    return False


def audit(draft: Path, images: str = "", videos: str = "",
          extra: list | None = None) -> dict:
    f = next((draft / n for n in DRAFT_FILES if (draft / n).is_file()), None)
    if f is None:
        return {"ok": False, "error": f"{draft} 下没有 draft_content.json"}
    data = _load(f)
    if data is None:
        return {"ok": False,
                "error": f"{f.name} 不是明文 JSON（加密工程需先解密才能审）"}

    mats = data.get("materials") or {}
    # 当次素材根 + 批次素材库等，「同事拿得到」的所有目录
    user_dirs = [d for d in ([images, videos] + list(extra or [])) if d]
    fail, warn = [], []

    # ① 技能自带公共资源出现在工程里 → 一律 FAIL
    all_blobs = []
    for key, arr in mats.items():
        if not isinstance(arr, list):
            continue
        for m in arr:
            if not isinstance(m, dict):
                continue
            for field in ("path", "file_Path", "local_material_path"):
                v = m.get(field)
                if isinstance(v, str) and v:
                    all_blobs.append((key, m, field, v))

    for key, m, field, v in all_blobs:
        norm = v.replace("/", "\\")
        if any(h.replace("/", "\\") in norm for h in SKILL_LIB_HINTS):
            fail.append({
                "material": m.get("name") or m.get("id"),
                "kind": key, "path": v,
                "why": ("引用了技能自带公共素材库（音效/BGM/贴纸）的本机路径，"
                        "同事机器上没有这个目录"),
                "fix": "改用剪映云端资源（type=sound + resource_id），"
                       "或把文件随批次一起交付",
            })

    # ② 音频材质：只有 path、没有 resource_id → 不可移植
    for key in AUDIO_KEYS:
        for m in (mats.get(key) or []):
            if not isinstance(m, dict):
                continue
            p = m.get("path") or m.get("file_Path") or ""
            rid = str(m.get("resource_id") or "").strip()
            typ = str(m.get("type") or "")
            if not p:
                continue
            if rid:
                continue                       # 有云端 id，剪映会自己下
            if _in_dirs(p, user_dirs):
                continue                       # 当次批次的素材，可移植
            sev = fail if typ in ("sound", "music") else warn
            sev.append({
                "material": m.get("name") or m.get("id"),
                "kind": key, "type": typ, "path": p,
                "why": f"音频（type={typ or '?'}）只有本地路径、没有 resource_id，"
                       f"且不在当次素材目录内",
                "fix": "音效/音乐请用剪映库资源（带 resource_id）；"
                       "或把音频文件放到批次素材目录里一起给同事",
            })

    # ②b 全路径兜底：任何指向**技能库/本机固定目录**的路径都报。
    #     为什么还要这一层：逐类型判断会漏（BGM、本地贴纸 PNG、未来新增的材质类型），
    #     用户已经因为「我随便一嘴就暴露同类问题」批评过一次，这里改成宁多报不漏报。
    _LIB_SIGNS = ("\\素材\\音效", "/素材/音效", "\\素材\\BGM", "/素材/BGM",
                  "\\素材\\broll", "/素材/broll", "\\素材\\贴纸_windows",
                  "/素材/贴纸_windows")
    _seen = {(x.get("path"), x.get("kind")) for x in fail}
    for key, arr in mats.items():
        if not isinstance(arr, list):
            continue
        for m in arr:
            if not isinstance(m, dict):
                continue
            v = m.get("path") or m.get("file_Path") or ""
            if not isinstance(v, str) or not v:
                continue
            if (v, key) in _seen:
                continue
            norm = v.replace("/", "\\")
            if any(sig.replace("/", "\\") in norm for sig in _LIB_SIGNS):
                fail.append({
                    "material": m.get("name") or m.get("id"),
                    "kind": key, "path": v,
                    "why": "路径指向技能/本机的固定素材目录，同事机器上不存在",
                    "fix": "复制进 <批次>/_素材库/ 并改写路径；或改用云端 resource_id",
                })

    # ③ 视频/图片：路径不在当次素材目录内 → 只警告（可能是别的来源）
    for key in ("videos", "images"):
        for m in (mats.get(key) or []):
            if not isinstance(m, dict):
                continue
            p = m.get("path") or m.get("file_Path") or ""
            if not p or _in_dirs(p, user_dirs):
                continue
            if not Path(p).exists():
                fail.append({
                    "material": m.get("name") or m.get("id"),
                    "kind": key, "path": p,
                    "why": "路径在本机就不存在",
                    "fix": "检查素材是否被移动/删除",
                })
            else:
                warn.append({
                    "material": m.get("name") or m.get("id"),
                    "kind": key, "path": p,
                    "why": "不在当次 --images/--videos 目录内（可能来自别处，"
                           "同事机器上未必有）",
                    "fix": "确认这个素材是否也要一并交付",
                })

    return {
        "ok": not fail,
        "rule_id": "PATH_PORTABILITY_V1",
        "draft": str(draft),
        "failed": len(fail),
        "warned": len(warn),
        "fail": fail[:30],
        "warn": warn[:30],
        "note": ("工程里有同事机器拿不到的路径，交付后音效/素材会丢"
                 if fail else "路径可移植性检查通过"),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="交付前路径可移植性审计")
    ap.add_argument("--draft", required=True, help="工程目录（含明文 draft_content.json）")
    ap.add_argument("--images", default="", help="当次批次的图片素材目录")
    ap.add_argument("--videos", default="", help="当次批次的视频素材目录")
    ap.add_argument("--lib", action="append", default=[],
                    help="额外的可移植目录（批次素材库等），可重复")
    ap.add_argument("--report-only", action="store_true", help="只报不判（始终 exit 0）")
    args = ap.parse_args()
    r = audit(Path(args.draft).expanduser(), args.images, args.videos, args.lib)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    if args.report_only:
        return 0
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
