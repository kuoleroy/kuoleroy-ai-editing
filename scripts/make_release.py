#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""打包分发（MAKE_RELEASE_V1）——把技能目录打成同事能直接解压用的 zip。

为什么不用资源管理器右键压缩：
  1. 会把 `assets/_local`（本机缓存、贴纸库 1.5MB、人脸缓存）和 `assets/_backup` 打进去；
  2. 会把 `assets/api-config.json`（可能写着本机的 API key）发出去；
  3. 中文文件名在不同压缩工具下编码不一，解压可能乱码（pitfalls 里记过这条）。
所以用 zipfile 显式遍历 + 白名单式排除，统一 UTF-8 文件名。

用法：
    python scripts/make_release.py                # 版本号从 SKILL.md 读，输出到 dist/
    python scripts/make_release.py --out D:/dist  # 指定输出目录
    python scripts/make_release.py --no-zip       # 只打印将打进去的文件（dry-run）
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import fnmatch
import json
import re
import sys
import zipfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
PKG_NAME = "kuoleroy-ai-editing"      # 解压后的目录名必须与 SKILL.md 的 name 一致

# 目录级排除（任意层级命中即跳过）
SKIP_DIRS = {
    "__pycache__", ".git", ".idea", ".vscode", "dist", "node_modules",
    ".pytest_cache", "output", "outputs",
    # deps/ 是离线依赖包（opencv 46MB + numpy 12MB），单发一个 zip。
    # 塞进技能包会让每次分发从 2MB 变 60MB，同事装更新时白等。
    "deps",
}
# 相对根目录的精确排除：本机缓存 / 备份 / 含密钥的实配
SKIP_PATHS = {
    "assets/_local",
    "assets/_backup",
    "assets/api-config.json",     # 只发 example，别把本机 key 发出去
}
SKIP_GLOBS = {"assets/词表/*.txt"}   # 科室词表是本机攒的，发出去会互相覆盖；
                                     # 但目录里的 _说明.md 要带上（SKILL.md 有引用）
# 后缀 / 文件名排除
SKIP_SUFFIX = {".pyc", ".pyo", ".zip", ".tmp", ".log", ".bak", ".swp"}
# ① `_user_meta.json` 是 WorkBuddy 记的「什么时候装进来的」，发出去会把对方的记录写乱；
# ② `版本.txt` 是**本脚本生成在 zip 里的**。解压过包的人目录里就有这一份，
#    不排除的话它会被 collect() 收进 files，再跟 writestr 的同名条目撞车 ——
#    zip 里出现两条 `版本.txt`，`文件数` 还少算 1（2026-11-21 审查实测）。
SKIP_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini", "_user_meta.json", "版本.txt"}

MUST_HAVE = ("SKILL.md", "scripts/selftest.py", "scripts/build_full_draft.py",
             "scripts/envprep.py", "装依赖.cmd", "先读我.txt",
             "assets/models/face_detection_yunet_2023mar.onnx")


def skill_version(root: Path = None) -> str:
    """从 SKILL.md 标题里抠版本号（唯一的版本来源）。"""
    root = root or ROOT
    try:
        head = (root / "SKILL.md").read_text(encoding="utf-8", errors="replace")[:4000]
    except OSError:
        return "v0.0"
    m = re.search(r"公司通用工作流（(v[\d.]+)）", head) or re.search(r"(v\d+\.\d+)", head)
    return m.group(1) if m else "v0.0"


def excluded_summary() -> str:
    """`--no-zip` / 报错时给人看的一行排除清单。"""
    items = ["__pycache__", ".git", "dist"]
    items += sorted(SKIP_PATHS)
    items += ["assets/词表/*.txt（保留 _说明.md）", "_user_meta.json", "版本.txt"]
    return "、".join(items)


def collect(root: Path = None) -> tuple:
    """返回 (要打包的文件列表, 被排除的条数)。root 仅供自测造最小树用。"""
    root = root or ROOT
    keep, skipped = [], 0
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        parts = set(rel.split("/"))
        if parts & SKIP_DIRS:
            skipped += 1
            continue
        if any(rel == s or rel.startswith(s + "/") for s in SKIP_PATHS):
            skipped += 1
            continue
        if any(fnmatch.fnmatch(rel, g) for g in SKIP_GLOBS):
            skipped += 1
            continue
        if p.suffix.lower() in SKIP_SUFFIX or p.name in SKIP_NAMES:
            skipped += 1
            continue
        keep.append(p)
    return keep, skipped


def build_zip(root: Path, out_dir: Path, name: str) -> dict:
    """打一份 zip 并复检，返回结果字典（供 CLI 与自测共用）。"""
    ver = skill_version(root)
    files, skipped = collect(root)
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"{name}.zip"
    # 计数按**包内实际条目**算：files + 本脚本生成的 版本.txt
    packed = len(files) + 1

    stamp = (f"{PKG_NAME} {ver}\n"
             f"打包时间：{dt.datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
             f"文件数：{packed}\n"
             f"装好后请跑：python <SKILL_DIR>/scripts/selftest.py（要看到「结论：X/X 通过」）\n")

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in files:
            zf.write(p, f"{PKG_NAME}/{p.relative_to(root).as_posix()}")
        zf.writestr(f"{PKG_NAME}/版本.txt", stamp)

    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        stamp_txt = zf.read(f"{PKG_NAME}/版本.txt").decode("utf-8", "replace")

    missing = [m for m in MUST_HAVE if f"{PKG_NAME}/{m}" not in names]
    # 泄漏判定用 endswith/精确前缀：`api-config.example.json` 含 "api-config"
    # 但不能被当成真配置（子串判断会误报）
    leaks = [n for n in names
             if n.endswith("/api-config.json") or n.endswith("/_user_meta.json")
             or "/_local/" in n or "/_backup/" in n or "__pycache__" in n]
    dups = sorted(k for k, v in collections.Counter(names).items() if v > 1)
    m = re.search(r"文件数：(\d+)", stamp_txt)
    counted = int(m.group(1)) if m else -1
    ok = (not missing and not leaks and not dups
          and len(names) == packed and counted == len(names))

    return {
        "ok": ok, "version": ver, "zip": str(zip_path),
        "entries": len(names), "packed": packed, "counted": counted,
        "size_mb": round(zip_path.stat().st_size / 1048576, 2),
        "skipped": skipped, "missing": missing, "leaks": leaks[:5],
        "duplicates": dups,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="打包技能包为分发给同事的 zip")
    ap.add_argument("--out", default=str(ROOT / "dist"), help="输出目录")
    ap.add_argument("--name", default="", help="zip 文件名（不含扩展名）")
    ap.add_argument("--no-zip", action="store_true", help="只列文件，不打包")
    ap.add_argument("--root", default="", help="技能根目录（仅供自测造最小树用）")
    args = ap.parse_args()

    root = Path(args.root).expanduser().resolve() if args.root else ROOT
    ver = skill_version(root)
    files, skipped = collect(root)
    total = sum(p.stat().st_size for p in files)

    if args.no_zip:
        for p in files:
            print(p.relative_to(root).as_posix())
        print(f"\n[{ver}] 将打包 {len(files)} 个文件 / {total / 1048576:.1f} MB，"
              f"排除 {skipped} 个")
        print(f"将排除：{excluded_summary()}")
        return 0

    day = dt.date.today().strftime("%Y%m%d")
    res = build_zip(root, Path(args.out).expanduser(),
                    args.name or f"{PKG_NAME}-{ver}-{day}")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if not res["ok"]:
        print("打包结果不合格（缺文件 / 有重复 / 混进了不该发的 / 文件数对不上），先别发。",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
