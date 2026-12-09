#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""样片库选样（SAMPLE_LIBRARY_V1）。

给「样片库根目录 / 医生目录 / 单个样片文件」+ 原片类型，返回这次该用哪条样片、
哪个封面，以及选它的依据。参考只认成片与封面，不要求剪映工程。

用法：
  python pick_sample.py --lib <样片库根> --doctor 姚家喜 --type oral
  python pick_sample.py --lib <样片库根>/姚家喜 --type live
  python pick_sample.py --lib <样片库根>/姚家喜/口播/样片.mp4
  python pick_sample.py --lib <样片库根> --list

退出码：0 解析成功（含 sample=null 退基线）；2 路径不存在或参数不足以定位。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

RULE_ID = "SAMPLE_LIBRARY_V1"
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".flv", ".wmv"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

TYPE_KEYWORDS = {
    "oral": ["口播", "对镜", "出镜", "坐播", "正播"],
    "live": ["实拍", "外拍", "场景", "探院", "生活", "跟拍"],
}
TYPE_LABEL = {"oral": "口播", "live": "实拍"}

MOVE_KEYWORDS = ["移动", "运镜", "跟拍", "走位", "推拉", "手持"]
STATIC_KEYWORDS = ["静止", "固定", "三脚架", "架子", "定格"]


def emit(payload: dict, code: int = 0) -> int:
    payload.setdefault("rule_id", RULE_ID)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def videos_in(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(
        (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXT),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def images_in(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(
        (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXT),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def match_type_dir(base: Path, stype: str) -> Path | None:
    """在 base 下找该类型的目录。先精确名（口播 / 实拍），再关键词包含。"""
    if not base.is_dir():
        return None
    exact = {"oral": ["口播"], "live": ["实拍"]}[stype]
    for name in exact:
        cand = base / name
        if cand.is_dir():
            return cand
    for child in sorted(base.iterdir()):
        if not child.is_dir():
            continue
        name = child.name
        if any(k in name for k in TYPE_KEYWORDS[stype]):
            return child
    return None


def rank_live(path: Path) -> tuple[int, float]:
    name = path.stem
    if any(k in name for k in MOVE_KEYWORDS):
        return (0, -path.stat().st_mtime)
    if any(k in name for k in STATIC_KEYWORDS):
        return (1, -path.stat().st_mtime)
    return (2, -path.stat().st_mtime)


def pick_from_type_dir(folder: Path, stype: str) -> tuple[Path | None, str]:
    vids = videos_in(folder)
    if not vids:
        return None, "empty"
    if stype == "oral":
        named = [v for v in vids if "样片" in v.stem]
        pool = named or vids
        chosen = pool[0]
        why = "口播：优先文件名含「样片」，多条取最新" if named else "口播：目录内最新一条"
        return chosen, why
    ranked = sorted(vids, key=rank_live)
    chosen = ranked[0]
    tier = rank_live(chosen)[0]
    why = {
        0: "实拍：移动机位（文件名含移动/运镜/跟拍等）优先",
        1: "实拍：未找到移动机位，退回静止机位",
        2: "实拍：文件名未标注机位，按最新一条（建议改名加「移动/静止」）",
    }[tier]
    return chosen, why


def find_cover(sample: Path | None, doctor_dir: Path | None, cover_ref: str) -> tuple[Path | None, str]:
    if sample is not None:
        same = images_in(sample.parent)
        named = [p for p in same if p.stem.lower().startswith(("封面", "cover"))]
        if named:
            return named[0], "sample_dir"
        if same:
            return same[0], "sample_dir"
    if doctor_dir is not None:
        for sub in [doctor_dir] + sorted(p for p in doctor_dir.iterdir() if p.is_dir()):
            imgs = images_in(sub)
            named = [p for p in imgs if p.stem.lower().startswith(("封面", "cover"))]
            if named:
                return named[0], "doctor_dir"
            if sub == doctor_dir and imgs:
                return imgs[0], "doctor_dir"
    if cover_ref:
        ref = Path(cover_ref).expanduser().resolve()
        if ref.is_file() and ref.suffix.lower() in IMAGE_EXT:
            return ref, "cover_ref"
        if ref.is_dir():
            imgs = images_in(ref)
            if imgs:
                return imgs[0], "cover_ref"
            for sub in sorted(p for p in ref.iterdir() if p.is_dir()):
                imgs = images_in(sub)
                if imgs:
                    return imgs[0], "cover_ref"
    return None, "none"


def resolve_doctor_dir(lib: Path, doctor: str) -> tuple[Path | None, str]:
    """lib 可能是库根、医生目录，或单个样片文件。"""
    if lib.is_file():
        return lib.parent.parent if lib.parent.name in ("口播", "实拍") else lib.parent, ""
    if not lib.is_dir():
        return None, f"样片库不存在：{lib}"
    # 传进来的可能**就是一个具体样片目录**（含剪映工程或成品视频），不是库根。
    # 不先判断会把工程目录里的 Timelines/subdraft 当成「医生」列出来报「多个医生」。
    if any((lib / n).is_file() for n in ("draft_content.json", "draft_info.json", "draft.json")):
        return lib, lib.name
    if any(p.is_file() and p.suffix.lower() in (".mp4", ".mov", ".mkv", ".avi")
           for p in lib.iterdir()):
        return lib, lib.name
    for stype in ("oral", "live"):
        if match_type_dir(lib, stype) is not None:
            return lib, lib.name
    if doctor:
        cand = lib / doctor
        if cand.is_dir():
            return cand, doctor
        for child in sorted(p for p in lib.iterdir() if p.is_dir()):
            if doctor in child.name or child.name in doctor:
                return child, child.name
        return None, f"样片库里找不到医生「{doctor}」：{lib}"
    doctors = [p for p in sorted(lib.iterdir()) if p.is_dir()]
    if len(doctors) == 1:
        return doctors[0], doctors[0].name
    names = [p.name for p in doctors]
    return None, f"样片库下有多个医生，请给 --doctor。现有：{'、'.join(names[:12]) or '无'}"


def list_library(lib: Path) -> dict:
    rows = []
    for doc in sorted(p for p in lib.iterdir() if p.is_dir()):
        row = {"doctor": doc.name, "oral": [], "live": [], "cover": None}
        for stype in ("oral", "live"):
            d = match_type_dir(doc, stype)
            if d:
                row[stype] = [{"name": v.name, "picked": i == 0}
                              for i, v in enumerate(
                                  sorted(videos_in(d), key=rank_live) if stype == "live" else videos_in(d))]
        cover, src = find_cover(None, doc, "")
        row["cover"] = {"path": str(cover) if cover else None, "source": src}
        rows.append(row)
    return {"ok": True, "lib": str(lib), "doctors": rows}


# 样片工程的「标记词」：草稿名字里带这些的，就是医生自己精剪的样板
SAMPLE_MARKERS = ("样板", "样片", "参考", "模板", "示范")
# 批量自动出的工程，永远不当样板
BATCH_MARKERS = ("批量", "自动", "AI生成", "批量v")


# 批次目录下的样板工程约定位置（同事把剪映工程目录或 zip 扔进来就行）
SAMPLE_FOLDER_NAMES = ("_样板工程", "_样片工程", "_参考样片", "_样板")


def find_batch_sample(batch_dir: str) -> dict:
    """在**批次目录**下找 `_样板工程/`，这是给同事的唯一约定。

    为什么不靠医生名：同事命名不规范，且一人负责 30 多个医生，
    不可能每个医生都建样板。所以改成「一批片子配一个样板文件夹」。

    支持的放法：
      <批次>/_样板工程/                       ← 直接是工程目录（含 draft_content.json）
      <批次>/_样板工程/<某个工程名>/           ← 里面再套一层
      <批次>/_样板工程/xxx.zip                ← 微信传过来的压缩包（自动解压到临时目录）
    """
    import tempfile
    import zipfile
    root = Path(batch_dir).expanduser()
    if not root.is_dir():
        return {"ok": False, "error": f"批次目录不存在：{root}"}
    folder = next((root / n for n in SAMPLE_FOLDER_NAMES if (root / n).is_dir()), None)
    if folder is None:
        return {"ok": False, "error": f"批次目录下没有样板文件夹（找过 {', '.join(SAMPLE_FOLDER_NAMES)}）",
                "hint": "把剪映工程目录（或整个 zip）放进 <批次目录>/_样板工程/ 即可"}

    # 直接是工程
    if (folder / "draft_content.json").is_file():
        return {"ok": True, "sample": str(folder), "picked_by": f"批次目录/{folder.name}"}

    # 里面再套一层工程目录
    subs = [d for d in folder.iterdir()
            if d.is_dir() and (d / "draft_content.json").is_file()]
    if subs:
        subs.sort(key=lambda d: d.stat().st_mtime)
        return {"ok": True, "sample": str(subs[-1]),
                "picked_by": f"批次目录/{folder.name}/{subs[-1].name}"}

    # zip：解压到临时目录再找（明文临时副本，用完不自动删，方便排查）
    zips = sorted(folder.glob("*.zip"))
    if zips:
        tmp = Path(tempfile.mkdtemp(prefix="sample_zip_"))
        try:
            with zipfile.ZipFile(zips[-1]) as z:
                z.extractall(tmp)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"样板 zip 解压失败：{exc}"}
        if (tmp / "draft_content.json").is_file():
            return {"ok": True, "sample": str(tmp), "picked_by": f"解压 {zips[-1].name}"}
        cands = [d for d in tmp.rglob("draft_content.json")]
        if cands:
            return {"ok": True, "sample": str(cands[0].parent),
                    "picked_by": f"解压 {zips[-1].name} → {cands[0].parent.name}"}
        return {"ok": False, "error": f"样板 zip 里没有 draft_content.json：{zips[-1].name}"}

    return {"ok": False,
            "error": f"{folder} 里既没有工程目录也没有 zip",
            "hint": "把剪映草稿目录（含 draft_content.json 的那个文件夹）整个拷进 _样板工程/"}


def find_draft_dirs(drafts_dir: str = "") -> list:
    """定位剪映草稿根目录：显式 > JY_DRAFT_DIR > 常见位置。"""
    cands = []
    if drafts_dir:
        cands.append(Path(drafts_dir))
    env = os.environ.get("JY_DRAFT_DIR", "")
    if env:
        cands.append(Path(env))
    # 盘符不写死：同事的剪映可能在 G 盘 / 用户目录不在 C 盘（PORTABLE_PATHS_V1）
    try:
        import pathportable as pp
        cands += pp.draft_roots()
    except Exception:  # noqa: BLE001
        cands += [Path(r"D:/Program Files/JianyingPro Drafts"),
                  Path(r"D:/programs/JianyingPro Drafts"),
                  Path.home() / "AppData/Local/JianyingPro/User Data/Projects/com.lveditor.draft"]
    for p in cands:
        if p.is_dir() and any((d / "draft_content.json").is_file()
                              for d in p.iterdir() if d.is_dir()):
            return [p]
        if p.is_dir():
            return [p]
    return []


def pick_from_drafts(doctor: str, drafts_dir: str = "") -> dict:
    """在**剪映草稿目录**里按医生名找他自己剪的样板工程。

    为什么要这个：同事在乎的是「用我自己的样片风格」，但他不会写路径、
    也不知道样板叫什么。让 AI 自己去草稿目录里按名字找，提示词就只剩「医生=xxx」。

    匹配优先级：
      ① 名字含医生 + 含样板标记（样板/样片/参考/模板/示范）
      ② 名字含医生，且不是批量自动出的
      ③ 以上都没有 → 报错并列出候选，让人指名
    """
    roots = find_draft_dirs(drafts_dir)
    if not roots:
        return {"ok": False, "error": "找不到剪映草稿目录（可用 JY_DRAFT_DIR 或 --drafts-dir 指定）"}
    root = roots[0]
    all_dirs = [d for d in root.iterdir()
                if d.is_dir() and (d / "draft_content.json").is_file()]
    mine = [d for d in all_dirs if doctor and doctor in d.name]
    marked = [d for d in mine if any(m in d.name for m in SAMPLE_MARKERS)]
    clean = [d for d in mine if not any(b in d.name for b in BATCH_MARKERS)]
    if marked:
        chosen, why = marked, "名字含样板标记"
    elif clean:
        chosen, why = clean, "名字含医生且非批量自动"
    else:
        return {"ok": False,
                "error": f"草稿目录里没找到「{doctor}」的工程：{root}",
                "candidates": sorted(d.name for d in all_dirs)[:12],
                "hint": "让同事在剪映里把样板工程名字带上「样板」，或直接给 --sample <工程目录>"}
    chosen = sorted(chosen, key=lambda d: d.stat().st_mtime)
    return {"ok": True, "sample": str(chosen[-1]), "doctor": doctor,
            "drafts_dir": str(root), "picked_by": why,
            "candidates": [d.name for d in chosen]}


def pick(lib: str, doctor: str = "", stype: str = "auto",
         cover_ref: str = "") -> dict:
    raw = Path(lib).expanduser().resolve()
    gaps: list[str] = []
    result = {
        "ok": True, "lib": str(raw), "doctor": doctor or None,
        "requested_type": stype, "sample": None, "sample_type": None,
        "type_source": None, "cover": None, "cover_source": "none",
        "picked_by": None, "candidates": [], "degraded_from": None, "gaps": gaps,
    }

    # 直接给单个样片文件：不再纠结目录
    if raw.is_file():
        if raw.suffix.lower() not in VIDEO_EXT:
            result.update(ok=False, error=f"不是视频文件：{raw}")
            return result
        result.update(sample=str(raw), sample_type="explicit_file",
                      type_source="explicit_file", picked_by="直接指定样片文件")
        cover, src = find_cover(raw, None, cover_ref)
        result.update(cover=str(cover) if cover else None, cover_source=src)
        if cover is None:
            gaps.append("cover_missing")
        return result

    # 目录本身就是一条样片（含剪映工程 或 成品视频）——直接当样片用，
    # 不要再去它下面找 oral/live 子目录（工程目录里的 Timelines/subdraft 会被误当医生）。
    _is_draft = any((raw / n).is_file()
                    for n in ("draft_content.json", "draft_info.json", "draft.json"))
    _vids = sorted(p for p in raw.iterdir()
                   if p.is_file() and p.suffix.lower() in VIDEO_EXT) if raw.is_dir() else []
    if _is_draft:
        result.update(sample=str(raw), sample_type="reference_project",
                      type_source="explicit_dir", picked_by="目录含剪映工程",
                      doctor_dir=str(raw))
        cover, src = find_cover(raw, None, cover_ref)
        result.update(cover=str(cover) if cover else None, cover_source=src)
        if cover is None:
            gaps.append("cover_missing")
        return result
    if _vids and not any(p.is_dir() for p in raw.iterdir()):
        # 纯成片目录（只有视频没有子目录）：直接取第一条
        result.update(sample=str(_vids[0]), sample_type="explicit_dir",
                      type_source="explicit_dir", picked_by="目录含成片",
                      doctor_dir=str(raw))
        cover, src = find_cover(_vids[0], None, cover_ref)
        result.update(cover=str(cover) if cover else None, cover_source=src)
        if cover is None:
            gaps.append("cover_missing")
        return result

    doctor_dir, note = resolve_doctor_dir(raw, doctor)
    if doctor_dir is None:
        result.update(ok=False, error=note)
        return result
    result["doctor"] = result["doctor"] or doctor_dir.name
    result["doctor_dir"] = str(doctor_dir)

    oral_dir = match_type_dir(doctor_dir, "oral")
    live_dir = match_type_dir(doctor_dir, "live")

    order: list[str]
    if stype in ("oral", "live"):
        order = [stype] + [t for t in ("oral", "live") if t != stype]
        result["type_source"] = "explicit"
    else:  # auto
        order = (["oral", "live"] if oral_dir else ["live", "oral"])
        result["type_source"] = "auto_default_oral" if oral_dir else "auto_default_live"

    for idx, t in enumerate(order):
        folder = oral_dir if t == "oral" else live_dir
        if folder is None:
            continue
        chosen, why = pick_from_type_dir(folder, t)
        if chosen is None:
            continue
        result.update(sample=str(chosen), sample_type=t, picked_by=why)
        if idx > 0:
            result["degraded_from"] = "type_missing"
            gaps.append(f"{TYPE_LABEL[order[0]]}样片缺失，已用{TYPE_LABEL[t]}样片")
        break
    else:
        result.update(degraded_from="no_sample")
        gaps.append("no_sample：退公司基线（1080×1920 / 30fps / 单镜 1.9s）")

    if result["type_source"] == "auto_default_oral":
        result["hint"] = "auto 按「有口播样片就先用口播」处理；若这条原片是实拍，请显式 --sample-type live"

    for t, folder in (("oral", oral_dir), ("live", live_dir)):
        if folder:
            for v in videos_in(folder):
                result["candidates"].append({"type": t, "name": v.name, "path": str(v),
                                             "picked": str(v) == result["sample"]})

    cover, src = find_cover(Path(result["sample"]) if result["sample"] else None,
                            doctor_dir, cover_ref)
    result.update(cover=str(cover) if cover else None, cover_source=src)
    if cover is None:
        gaps.append("cover_missing：按 assets/封面生成提示词.md 走模板/抽帧")
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="样片库选样（SAMPLE_LIBRARY_V1）")
    ap.add_argument("--lib", required=True, help="样片库根目录 / 医生目录 / 单个样片 mp4")
    ap.add_argument("--doctor", default="", help="医生名（样片库根下多医生时必填）")
    ap.add_argument("--type", default="auto", choices=["auto", "oral", "live"],
                    help="原片类型：口播 oral / 实拍 live / 自动 auto")
    ap.add_argument("--cover-ref", default="", help="封面参考图或封面工程目录（可选）")
    ap.add_argument("--list", action="store_true", help="只列出库里各医生的样片与封面")
    args = ap.parse_args()

    raw = Path(args.lib).expanduser().resolve()
    if not raw.exists():
        return emit({"ok": False, "error": f"路径不存在：{raw}"}, 2)
    if args.list:
        if not raw.is_dir():
            return emit({"ok": False, "error": "--list 需要给目录"}, 2)
        return emit(list_library(raw), 0)

    result = pick(args.lib, args.doctor, args.type, args.cover_ref)
    return emit(result, 0 if result.get("ok") else 2)


if __name__ == "__main__":
    raise SystemExit(main())
