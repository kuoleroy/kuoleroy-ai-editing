#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""执行顺序（FLOW_V1）—— 一条片从原片到十轨工程，只有这一个正确顺序。

为什么要有它
------------
SKILL.md 写了一堆规则，但"先做什么、后做什么"要靠 AI 自己从 200 行里拼。
实测后果：跳过看图直接构建、跳过封面直接出工程、三轨当十轨交付——
每一步单独看都"做了"，串起来是错的。

这里把顺序固定成 8 步，每步的判据都**从产物推断**（不是让 AI 自己声明），
所以跳过哪步一眼能看出来：文件不在就是没做，赖不掉。

用法
----
  python scripts/flow.py --project <项目> --status    # 我在哪一步、下一步做什么
  python scripts/flow.py --project <项目> --json      # 给 AI 读
  python scripts/flow.py --project <项目> --check S4  # 能不能进入 S4

退出码：0=可继续；2=当前步未完成（不能跳到后面）
"""
import argparse
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent


def read_json(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


# ---------- 各步判据：只读产物，不问 AI ----------

def _out(project: Path) -> Path:
    return project / "输出"


def check_s0(project: Path):
    """环境自检：依赖齐不齐（不重复跑 doctor，只看关键包能否导入）。"""
    import importlib.util as u
    need = [("pyJianYingDraft", "pyJianYingDraft"), ("PIL", "Pillow")]
    missing = [n for imp, n in need if u.find_spec(imp) is None]
    if missing:
        return False, f"缺 Python 包：{'、'.join(missing)}（跑 doctor.py --install）"
    return True, "依赖齐全"


def check_s1(project: Path):
    """项目就位：任务单已生成，或至少原片+文案在。"""
    plan = _out(project) / "剪辑任务单.json"
    if plan.is_file():
        return True, "任务单已生成"
    has_script = any(project.glob("文案*.txt")) or any(project.glob("*.txt"))
    has_video = any(project.glob("*.mp4")) or any(project.glob("*.mov"))
    if has_script and has_video:
        return True, "原片+文案就位"
    miss = []
    if not has_script:
        miss.append("文案")
    if not has_video:
        miss.append("原片")
    return False, f"缺 {'、'.join(miss)}"


def check_s2(project: Path):
    """字幕：srt 必须存在（十轨构建器只认 srt），且质检不是 FAIL。"""
    sub = _out(project) / "字幕"
    srt = sub / "字幕.srt"
    if not srt.is_file():
        return False, "缺 输出/字幕/字幕.srt（build_subtitles 产出）"
    qc = read_json(sub / "字幕_质检.json")
    if qc and qc.get("ok") is False:
        return False, "字幕质检未通过（看 字幕_质检.json 的 failed_checks）"
    return True, "字幕就绪"


def check_s3(project: Path):
    """配片：任务单要有插入点。"""
    plan = read_json(_out(project) / "剪辑任务单.json")
    pts = ((plan.get("assets") or {}).get("insert_points")) or []
    if not pts:
        return False, "任务单没有 insert_points（配片没跑或全被 drop）"
    return True, f"{len(pts)} 个插入点"


def check_s4(project: Path):
    """看图：每条都要 visual_checked + seen。"""
    plan = read_json(_out(project) / "剪辑任务单.json")
    pts = ((plan.get("assets") or {}).get("insert_points")) or []
    if not pts:
        return False, "没有插入点，先做 S3"
    unchecked = [i + 1 for i, p in enumerate(pts) if not p.get("visual_checked")]
    no_seen = [i + 1 for i, p in enumerate(pts) if not str(p.get("seen") or "").strip()]
    if unchecked:
        return False, f"第 {unchecked} 条没看图（缺 visual_checked）"
    if no_seen:
        return False, f"第 {no_seen} 条没写 seen（说不出看到什么=没看）"
    return True, f"{len(pts)} 条都看过图"


def check_s5(project: Path):
    """封面：必须有图（十轨构建器把它当必需输入）。"""
    cover = _out(project) / "封面"
    imgs = sorted(cover.glob("*.jpg")) + sorted(cover.glob("*.png")) if cover.is_dir() else []
    imgs = [p for p in imgs if "候选" not in p.name and "拼接" not in p.name]
    if not imgs:
        return False, "缺封面（make_cover.py build 产出到 输出/封面/）"
    plan = read_json(_out(project) / "剪辑任务单.json")
    d = plan.get("delivery") or {}
    if not d.get("cover"):
        return False, f"封面图有（{imgs[0].name}）但没写进任务单 delivery.cover"
    return True, imgs[0].name


def check_s6(project: Path):
    """构建：任务单声明的草稿要真存在，且轨道数达基线（6 条）。"""
    plan = read_json(_out(project) / "剪辑任务单.json")
    d = plan.get("delivery") or {}
    name = str(d.get("draft_name") or "")
    drafts = Path(str(d.get("draft_dir") or ""))
    if not name or not drafts.is_dir():
        return False, "任务单没写 delivery.draft_name / draft_dir（工程还没建）"
    target = None
    for c in drafts.iterdir() if drafts.is_dir() else []:
        if c.is_dir() and name in c.name:
            target = c
            break
    if target is None:
        return False, f"草稿目录里找不到含「{name}」的工程"
    content = target / "draft_content.json"
    if not content.is_file():
        return False, f"工程 {target.name} 缺 draft_content.json"
    try:
        data = json.loads(content.read_text(encoding="utf-8"))
    except Exception:
        # 剪映新版会加密，退回未知但不拦（人工打开确认）
        return True, f"工程 {target.name} 存在（内容加密，轨道需人工核）"
    n = len(data.get("tracks") or [])
    if n < 6:
        return False, f"工程只有 {n} 条轨，基线要 6 条（缺原声/顶标题/免责之一）"
    return True, f"{n} 条轨"


def check_s7(project: Path):
    """验收：报告存在且没有 FAIL。"""
    rep = _out(project) / "验收报告.md"
    if not rep.is_file():
        return False, "缺 输出/验收报告.md（qc_delivery 产出）"
    text = rep.read_text(encoding="utf-8", errors="replace")
    if "FAIL" in text and "- FAIL：0" not in text:
        return False, "验收有 FAIL 项（报告里搜 FAIL）"
    return True, "验收通过"


# 步号 / 名称 / 判据 / 下一步命令（{p}=项目，{d}=草稿目录占位）
STEPS = [
    ("S0", "环境自检", check_s0,
     "python <SKILL_DIR>/scripts/doctor.py --install"),
    ("S1", "项目就位（原片+文案）", check_s1,
     "python <SKILL_DIR>/scripts/preflight.py --project {p} --stage B0"),
    ("S2", "出字幕", check_s2,
     "python <SKILL_DIR>/scripts/build_subtitles.py --script {p}/文案.txt "
     "--out {p}/输出/字幕 --words {p}/输出/气口与重复/words_trimmed.json --duration <成片秒>"),
    ("S3", "配片（出插入点）", check_s3,
     "python <SKILL_DIR>/scripts/select_inserts.py --project {p} --scan"),
    ("S4", "看图（逐条确认画面）", check_s4,
     "python <SKILL_DIR>/scripts/verify_inserts.py --project {p} --sheet "
     "→ 看图写 视觉裁决.json → --apply-verdict"),
    ("S5", "封面（本片抽帧）", check_s5,
     "python <SKILL_DIR>/scripts/make_cover.py build --video <主视频> --frame 3 "
     "--lines \"标题|副标题\" --out {p}/输出/封面/封面.jpg"),
    ("S6", "构建工程（十轨）", check_s6,
     "python <SKILL_DIR>/scripts/build_insert_draft.py --project {p}  "
     "然后 python <SKILL_DIR>/scripts/build_full_draft.py --project {p} --drafts-dir <草稿目录>"),
    ("S7", "验收", check_s7,
     "python <SKILL_DIR>/scripts/qc_delivery.py --project {p} --drafts <草稿目录> --draft-only"),
]


def scan(project: Path) -> dict:
    done, current, detail = [], None, ""
    for sid, name, fn, cmd in STEPS:
        try:
            ok, why = fn(project)
        except Exception as exc:  # noqa: BLE001 - 判据自身异常不能当"已完成"
            ok, why = False, f"判据异常：{type(exc).__name__}: {exc}"
        if ok:
            done.append({"step": sid, "name": name, "detail": why})
        else:
            current = {"step": sid, "name": name, "detail": why,
                       "cmd": cmd.replace("{p}", str(project))}
            detail = why
            break
    return {"project": str(project), "done": done,
            "current": current, "all_done": current is None}


def main() -> int:
    ap = argparse.ArgumentParser(description="执行顺序（FLOW_V1）：按固定 8 步走，不许跳")
    ap.add_argument("--project", required=True)
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    ap.add_argument("--status", action="store_true", help="看进度与下一步（默认行为）")
    ap.add_argument("--check", default="", help="检查能否进入某一步，如 S4")
    args = ap.parse_args()

    project = Path(args.project).expanduser().resolve()
    if not project.is_dir():
        print(json.dumps({"ok": False, "error": f"项目目录不存在：{project}"},
                         ensure_ascii=False, indent=2))
        return 2

    r = scan(project)
    r["ok"] = r["all_done"]

    if args.check:
        order = [s[0] for s in STEPS]
        if args.check not in order:
            print(json.dumps({"ok": False, "error": f"未知步骤 {args.check}"},
                             ensure_ascii=False, indent=2))
            return 2
        idx = order.index(args.check)
        behind = [d for d in order[:idx]]
        done_ids = {d["step"] for d in r["done"]}
        missing = [b for b in behind if b not in done_ids]
        ok = not missing
        out = {"ok": ok, "target": args.check,
               "missing_before": missing,
               "detail": "前置齐了可以进" if ok else f"先完成 {missing}"}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if ok else 2

    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if r["all_done"] else 2

    print("=" * 58)
    print(f" 执行顺序检查   {project.name}")
    print("=" * 58)
    print(f" 已完成 {len(r['done'])}/{len(STEPS)} 步")
    for d in r["done"]:
        print(f"   ✅ {d['step']} {d['name']} — {d['detail']}")
    if r["current"]:
        c = r["current"]
        print(f"   ▶ 下一步 {c['step']} {c['name']}")
        print(f"     卡在：{c['detail']}")
        print(f"     命令：{c['cmd']}")
        print("\n  做完这一步再跑一次本命令；不许跳到后面的步骤。")
    else:
        print("   ✅ 八步全通，可以交付。")
    print("=" * 58)
    return 0 if r["all_done"] else 2


if __name__ == "__main__":
    sys.exit(main())
