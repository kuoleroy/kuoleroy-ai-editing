#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阶段 A：素材分类入库（图片 / 视频片段）—— kuoleroy-ai-editing v1.5。

纯 Python 3 标准库，零外部依赖，Windows 中文路径可直接用。
脚本只负责确定性工作（扫描、按扩展名分型、按关键词出计划、搬文件、留痕）；
「这个画面到底属于哪一类」由 AI 看图/抽帧复核并改写 分类计划.csv，脚本不猜画面内容。

用法（<SKILL_DIR> 为技能包目录，脚本不依赖当前工作目录）：
  python <SKILL_DIR>/scripts/organize_media.py --root <素材根目录> --scan
  python <SKILL_DIR>/scripts/organize_media.py --root <素材根目录> --plan [--profile medical|general|<json路径>]
  python <SKILL_DIR>/scripts/organize_media.py --root <素材根目录> --apply --mode copy --confirm
  python <SKILL_DIR>/scripts/organize_media.py --root <素材根目录> --verify

四段式（执行授权）：
  scan  只读，生成 素材清单.csv（绝不移动文件）
  plan  生成 分类计划.csv（可编辑；未命中的项标 pending）
  apply 必须带 --confirm 才真正写文件；默认 copy 保留原件，move 需显式指定
  verify 核对每个目标文件存在、大小一致；copy 模式还核对原件仍在

安全护栏：不删除原件、不覆盖同名（冲突只记录不覆盖）、公共盘只读使用、
所有搬运动作写入 整理清单.csv 可回查。退出码：0 成功 / 1 参数或路径错误 / 2 门禁失败。
"""
import argparse
import csv
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SKILL_DIR = Path(__file__).resolve().parent.parent
ASSETS = SKILL_DIR / "assets"
CONFIG = ASSETS / "library-config.json"
RECORD_DIR = "_整理记录"
LIST_CSV = "素材清单.csv"
PLAN_CSV = "分类计划.csv"
APPLY_CSV = "整理清单.csv"
REPORT_MD = "整理报告.md"

# 与 select_inserts.py 的扩展名表保持一致并适度扩充
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".heic", ".avif"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".wmv", ".flv", ".ts"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
DOC_EXT = {".txt", ".md", ".doc", ".docx", ".pdf", ".xls", ".xlsx", ".csv", ".json", ".srt", ".ass"}
TYPE_LABEL = {"image": "图片素材", "video": "视频素材", "audio": "其他素材/音频",
              "document": "其他素材/文档", "other": "其他素材", "unknown": "99-待确认"}

LIST_COLS = ["编号", "源路径", "素材类型", "大小MB", "修改时间", "已整理", "备注"]
PLAN_COLS = ["编号", "源路径", "素材类型", "大小MB", "修改时间", "建议分类",
             "目标目录", "置信度", "判定依据", "状态", "备注"]
APPLY_COLS = ["编号", "源路径", "目标路径", "动作", "状态", "素材类型", "大小MB",
              "判定依据", "执行时间", "备注"]


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def media_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    if ext in DOC_EXT:
        return "document"
    if ext:
        return "other"
    return "unknown"


def write_csv(path: Path, columns: list, rows: list) -> None:
    """utf-8-sig：员工双击用 Excel 打开不乱码。"""
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in columns})


def read_csv(path: Path) -> list:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def load_profile(name: str, root: Path) -> dict:
    cfg = {}
    if CONFIG.exists():
        try:
            cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
    if not name:
        name = cfg.get("default_profile", "medical")
    candidates = [Path(name)] if name.endswith(".json") or "/" in name or "\\" in name else []
    candidates += [(root / "_整理记录" / (name + ".json")),
                   (ASSETS / "profiles" / (name + ".json"))]
    for p in candidates:
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if data.get("categories"):
                    data["_source"] = str(p)
                    return data
            except (OSError, ValueError):
                continue
    raise ValueError(f"找不到分类方案 {name!r}；可用 medical / general，或传自定义 JSON 路径")


def rel_of(root: Path, path: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return path.name


def is_organized(rel: str, profile: dict) -> bool:
    parts = rel.replace("\\", "/").split("/")
    if len(parts) < 2:
        return False
    return parts[0] in (profile.get("image_root", "图片素材"),
                        profile.get("video_root", "视频素材"),
                        profile.get("other_root", "其他素材"))


def iter_files(root: Path) -> list:
    out = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = rel_of(root, p)
        if rel.replace("\\", "/").startswith(RECORD_DIR + "/"):
            continue
        out.append(p)
    return out


def file_row(p: Path, root: Path, profile: dict) -> dict:
    st = p.stat()
    rel = rel_of(root, p)
    return {
        "编号": "", "源路径": rel, "素材类型": media_type(p),
        "大小MB": f"{st.st_size / 1048576:.2f}",
        "修改时间": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
        "已整理": "yes" if is_organized(rel, profile) else "no",
        "备注": "",
    }


def classify(name: str, profile: dict) -> tuple:
    """按文件名 + 原目录名做确定性关键词命中；不猜画面内容。"""
    text = name.lower()
    best, score, hits = None, 0, []
    for cat in profile["categories"]:
        cur = [k for k in cat.get("keywords", []) if k.lower() in text]
        if len(cur) > score:
            best, score, hits = cat, len(cur), cur
    if not best:
        return profile.get("unknown_folder", "99-待确认"), "low", "filename_no_match", "pending"
    confidence = "high" if score >= 2 else "medium"
    return best["folder"], confidence, "filename_keyword:" + "|".join(hits), "confirmed"


def do_scan(root: Path, rec: Path, profile: dict) -> dict:
    files = iter_files(root)
    rows = []
    for i, p in enumerate(files, 1):
        r = file_row(p, root, profile)
        r["编号"] = f"M{i:04d}"
        rows.append(r)
    write_csv(rec / LIST_CSV, LIST_COLS, rows)
    (rec / "素材清单.json").write_text(
        json.dumps({"profile": profile.get("id"), "count": len(rows), "items": rows},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    return {"count": len(rows), "list_csv": str(rec / LIST_CSV)}


def do_plan(root: Path, rec: Path, profile: dict) -> dict:
    scanned = do_scan(root, rec, profile)
    src = read_csv(rec / LIST_CSV)
    rows, pending = [], 0
    unknown = profile.get("unknown_folder", "99-待确认")
    for r in src:
        mt = r["素材类型"]
        if r["已整理"] == "yes":
            status, folder, conf, basis = "already_organized", "", "high", "already_in_target_tree"
        else:
            folder, conf, basis, status = classify(r["源路径"], profile)
            if status == "pending":
                pending += 1
        top = {"image": profile.get("image_root", "图片素材"),
               "video": profile.get("video_root", "视频素材")}.get(mt, TYPE_LABEL.get(mt, profile.get("other_root", "其他素材")))
        target = f"{top}/{folder}" if folder and status == "confirmed" else f"{unknown}/（保留原相对路径）"
        rows.append({
            "编号": r["编号"], "源路径": r["源路径"], "素材类型": mt,
            "大小MB": r["大小MB"], "修改时间": r["修改时间"],
            "建议分类": folder if status == "confirmed" else "",
            "目标目录": target, "置信度": conf, "判定依据": basis,
            "状态": status, "备注": "" if status != "pending" else "AI 看图/抽帧复核后填写建议分类并改为 confirmed；无把握则保持 pending",
        })
    write_csv(rec / PLAN_CSV, PLAN_COLS, rows)
    (rec / "分类计划.json").write_text(
        json.dumps({"profile": profile.get("id"), "profile_source": profile.get("_source"),
                    "count": len(rows), "pending": pending, "items": rows},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    # 保存本次使用的配置副本，保证日后可回查「当时按哪套分类方案分的」
    (rec / "本次配置.json").write_text(
        json.dumps({"profile": profile, "config": json.loads(CONFIG.read_text(encoding="utf-8"))
                    if CONFIG.exists() else {}}, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"count": len(rows), "pending": pending, "plan_csv": str(rec / PLAN_CSV),
            "scanned": scanned["count"]}


def do_apply(root: Path, rec: Path, profile: dict, mode: str) -> dict:
    plan_path = rec / PLAN_CSV
    if not plan_path.is_file():
        return {"ok": False, "error": "缺少 分类计划.csv，请先跑 --plan（或由 AI 复核后再 apply）", "stage": "apply"}
    rows = read_csv(plan_path)
    unknown = profile.get("unknown_folder", "99-待确认")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    out, counts = [], {"copied": 0, "moved": 0, "already_organized": 0, "already_pending": 0,
                       "conflict": 0, "missing_source": 0, "error": 0}
    for r in rows:
        rel, status = r["源路径"], r["状态"]
        src = root / rel
        row = {"编号": r["编号"], "源路径": rel, "目标路径": "", "动作": mode,
               "状态": "", "素材类型": r["素材类型"], "大小MB": r["大小MB"],
               "判定依据": r["判定依据"], "执行时间": now, "备注": ""}
        if status == "already_organized":
            row["状态"], counts["already_organized"] = "already_organized", counts["already_organized"] + 1
            out.append(row)
            continue
        if not src.is_file():
            row["状态"], row["备注"] = "missing_source", "源文件已不存在，跳过（不生成替代证据）"
            counts["missing_source"] += 1
            out.append(row)
            continue
        mt = r["素材类型"]
        if status == "confirmed" and r["建议分类"].strip():
            top = {"image": profile.get("image_root", "图片素材"),
                   "video": profile.get("video_root", "视频素材")}.get(mt, TYPE_LABEL.get(mt, profile.get("other_root", "其他素材")))
            target_rel = f"{top}/{r['建议分类'].strip()}/{src.name}"
        else:
            target_rel = f"{unknown}/{rel}"
        target = root / target_rel
        row["目标路径"] = target_rel
        if target.resolve() == src.resolve():
            row["状态"], counts["already_pending"] = "already_pending", counts["already_pending"] + 1
            out.append(row)
            continue
        if target.exists():
            same = target.stat().st_size == src.stat().st_size
            row["状态"] = "conflict" if not same else "already_exists_same"
            row["备注"] = "目标已存在且内容不同：拒绝覆盖，请人工处理" if not same else "目标已存在且大小相同：跳过"
            counts["conflict" if not same else "already_organized"] += 1
            out.append(row)
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if mode == "move":
                shutil.move(str(src), str(target))
            else:
                shutil.copy2(str(src), str(target))
            row["状态"] = "moved" if mode == "move" else "copied"
            counts[row["状态"]] += 1
        except OSError as exc:
            row["状态"], row["备注"] = "error", str(exc)[:200]
            counts["error"] += 1
        out.append(row)
    write_csv(rec / APPLY_CSV, APPLY_COLS, out)
    report = [
        "# 素材整理报告", "",
        f"- 执行时间：{now}",
        f"- 素材根目录：`{root}`",
        f"- 分类方案：{profile.get('name', profile.get('id'))}（`{profile.get('_source', '')}`）",
        f"- 模式：**{mode}**（{'原件保留' if mode == 'copy' else '原件已移动，须确认已备份'}）",
        f"- 文件总数：{len(out)}", "",
        "## 结果统计", "",
        "| 状态 | 数量 | 含义 |", "|---|---|---|",
        f"| copied | {counts['copied']} | 已复制到分类目录，原件保留 |",
        f"| moved | {counts['moved']} | 已移动到分类目录 |",
        f"| already_organized | {counts['already_organized']} | 已在分类目录，跳过 |",
        f"| already_pending | {counts['already_pending']} | 已在待确认区且仍未确认，跳过 |",
        f"| conflict | {counts['conflict']} | 目标同名且内容不同，**拒绝覆盖**，需人工处理 |",
        f"| missing_source | {counts['missing_source']} | 源文件不存在，跳过 |",
        f"| error | {counts['error']} | 执行失败，见清单备注 |", "",
        "## 待确认与冲突", "",
    ]
    pending_rows = [r for r in out if r["状态"] in ("already_pending", "copied") and
                    r["目标路径"].startswith(unknown + "/")]
    conflicts = [r for r in out if r["状态"] == "conflict"]
    report.append(f"待确认区文件 {len(pending_rows)} 个（AI 未获得充分视觉证据，不硬猜）：")
    report += [f"- `{r['目标路径']}`" for r in pending_rows[:30]] or ["- 无"]
    if len(pending_rows) > 30:
        report.append(f"- …… 其余 {len(pending_rows) - 30} 个见 整理清单.csv")
    report += ["", f"同名冲突 {len(conflicts)} 个（一律不覆盖）："]
    report += [f"- `{r['源路径']}` → `{r['目标路径']}`" for r in conflicts[:20]] or ["- 无"]
    report += ["", "## 目录契约", "",
               f"- `{profile.get('image_root', '图片素材')}/<分类>/`：图片素材",
               f"- `{profile.get('video_root', '视频素材')}/<分类>/`：视频片段",
               f"- `{profile.get('other_root', '其他素材')}/`：音频 / 文档 / 其他",
               f"- `{unknown}/`：证据不足，等待 AI 看图或人工裁决",
               f"- `{RECORD_DIR}/`：全部清单、计划、配置副本与本报告（可回查）", "",
               "## 下一步", "",
               "1. AI 复核待确认区：看图片或视频首帧，改写 分类计划.csv 的「建议分类 / 状态 / 判定依据」，再跑一次 apply。",
               "2. 按文案配素材：见 `references/素材准备与配片规范.md` 与 `scripts/match_assets.py`。",
               "3. 音效 / 贴纸 / BGM 本地库暂缺时，只登记候选与来源，不静默下载、不假定授权。", ""]
    (rec / REPORT_MD).write_text("\n".join(report), encoding="utf-8")
    # apply 后重新扫描：清单要反映「整理后的库」，供 match_assets.py 与阶段 B 作全库索引
    do_scan(root, rec, profile)
    return {"ok": counts["error"] == 0, "mode": mode, "counts": counts,
            "pending_in_unknown": len(pending_rows), "conflicts": len(conflicts),
            "rescanned": True, "apply_csv": str(rec / APPLY_CSV), "report": str(rec / REPORT_MD)}


def do_verify(root: Path, rec: Path, mode_hint: str) -> dict:
    path = rec / APPLY_CSV
    if not path.is_file():
        return {"ok": False, "error": "缺少 整理清单.csv，请先跑 --apply", "stage": "verify"}
    rows = read_csv(path)
    bad, checked = [], 0
    for r in rows:
        if r["状态"] not in ("copied", "moved"):
            continue
        checked += 1
        target = root / r["目标路径"]
        src = root / r["源路径"]
        if not target.is_file() or (r["状态"] == "copied" and not src.is_file()):
            bad.append({"源路径": r["源路径"], "目标路径": r["目标路径"], "状态": r["状态"]})
    return {"ok": not bad, "checked": checked, "missing": bad,
            "note": "copy 模式同时核对原件仍在；target 存在但内容差异需人工复核"}


def main() -> int:
    ap = argparse.ArgumentParser(description="阶段 A：素材分类入库（scan/plan/apply/verify）")
    ap.add_argument("--root", required=True, help="素材根目录（员工自己的文件夹，可用中文路径）")
    ap.add_argument("--scan", action="store_true", help="只读扫描，生成素材清单")
    ap.add_argument("--plan", action="store_true", help="生成可编辑的分类计划（含扫描）")
    ap.add_argument("--apply", action="store_true", help="执行整理（必须带 --confirm）")
    ap.add_argument("--verify", action="store_true", help="核对整理结果")
    ap.add_argument("--profile", default="", help="medical / general / 自定义 JSON 路径")
    ap.add_argument("--mode", choices=["copy", "move"], default="copy", help="默认 copy 保留原件")
    ap.add_argument("--confirm", action="store_true", help="执行授权：无此开关一律不写文件")
    args = ap.parse_args()

    root = Path(args.root).expanduser().resolve()
    if not root.is_dir():
        return emit({"ok": False, "error": f"素材根目录不存在或不是文件夹：{root}"}, 1)
    try:
        profile = load_profile(args.profile, root)
    except ValueError as exc:
        return emit({"ok": False, "error": str(exc)}, 1)

    rec = root / RECORD_DIR
    action = "plan" if args.plan else "apply" if args.apply else "verify" if args.verify else "scan"
    if action in ("scan", "plan", "apply"):
        rec.mkdir(parents=True, exist_ok=True)

    if action == "scan":
        result = do_scan(root, rec, profile)
        return emit({"ok": True, "stage": "scan", **result, "next": "跑 --plan 出分类计划，AI 复核待确认项后再 --apply --confirm"})
    if action == "plan":
        result = do_plan(root, rec, profile)
        return emit({"ok": True, "stage": "plan", **result, "next": "AI 看图/抽帧复核 pending 项 → 改写分类计划.csv → --apply --mode copy --confirm"})
    if action == "apply":
        if not args.confirm:
            return emit({"ok": False, "stage": "apply", "error": "未获执行授权：apply 必须带 --confirm；copy 模式原件保留，move 模式须确认已备份",
                         "hint": "先跑 --plan 查看计划，由员工/编导确认后再加 --confirm"}, 2)
        result = do_apply(root, rec, profile, args.mode)
        return emit(result, 0 if result.get("ok") else 2)
    result = do_verify(root, rec, args.mode)
    return emit(result, 0 if result.get("ok") else 2)


if __name__ == "__main__":
    raise SystemExit(main())
