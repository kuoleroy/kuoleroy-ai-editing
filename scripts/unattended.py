#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""无人值守放行器 —— 夜间批量没人盯着时，把"有客观判据"的签字/确认自动做掉并逐条留痕。

为什么需要
----------
阶段门禁（preflight.py）里有一类闸门不是"判断对错"，而是"人看过没有"：
商单签字、配对待确认。它们判据是客观的（文档明写、匹配率数值），却要求人半夜
坐在电脑前点一下——无人值守批量就是卡死在这里。

这个脚本只自动这一类，每次放行都写 <项目>/输出/自动裁决记录.json，
写明"哪一项、依据什么、谁放的、怎么撤销"，白天可逐条复核。

三条铁律
--------
1. 只自动"客观判据"项：商单（文档明写「商单」二字）、配对待确认（char_match_rate 数值）。
   这两类的结论脚本本来就已经算出来了，签字只是补一个"我认可这个结论"。
2. 绝不替人做创意判断：样片风格、商单要不要套模板、外部素材许可——一律不碰。
3. 绝不假标"看过画面"：visual_checked 需要真看图，脚本没看图就不写 true。
   这类项只登记到裁决记录的 needs_human 里，等白天补，不谎报通过。

命令
----
  python unattended.py --project <项目> --check              # 只体检：列出会自动放行 / 需人工的项，不写任何文件
  python unattended.py --project <项目> --apply              # 执行自动放行，写签字 + 裁决记录
  python unattended.py --project <项目> --apply --yes        # 跳过交互确认（批量调用用）
  python unattended.py --project <项目> --summary            # 打印已有裁决记录
  python unattended.py --project <项目> --revert             # 撤销本次自动放行（删自动签的字，保留裁决记录）

退出码：0=成功/无待办；2=判据不足、拒绝自动放行（不硬猜）。
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import preflight as pf  # noqa: E402  复用签字读写，避免两套口径

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

RECORD_REL = Path("输出") / "自动裁决记录.json"
BY = "auto-unattended"


def out(payload, code=0):
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def _record_path(project):
    return Path(project) / RECORD_REL


def load_record(project):
    p = _record_path(project)
    if not p.is_file():
        return {"version": 1, "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "entries": [], "needs_human": []}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"version": 1, "entries": [], "needs_human": [],
                "warning": "原裁决记录解析失败，已重建"}


def save_record(project, rec):
    p = _record_path(project)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # 落盘之外再往 stdout 打一行摘要：无人值守跑完，人只想一眼看到"自动签了哪几条"，
    # 不想去翻 json（C5，不改判定逻辑，纯可追溯性）
    try:
        _auto = [e for e in rec.get("entries", []) if str(e.get("who") or "").startswith("auto")]
        if _auto:
            _labels = "、".join(str(e.get("item") or "?")[:20] for e in _auto[:8])
            print(f"[自动签字] 本次 {len(_auto)} 条：{_labels}"
                  + ("…" if len(_auto) > 8 else ""), flush=True)
    except Exception:  # noqa: BLE001 - 摘要打不出来不该影响主流程
        pass
    return p


def _entry(gate, item, decision, basis, reversible):
    return {
        "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "gate": gate,
        "item": item,
        "decision": decision,
        "basis": basis,
        "by": BY,
        "reversible": reversible,
    }


def check(project):
    """体检：不写文件，列出会自动放行与需人工的闸门。"""
    p = Path(project)
    checks = []

    # 1) 商单签字：判据 = 提取清单里「类型」列明写的商单
    man = pf.find_manifest(p)
    if not man:
        checks.append({"gate": "商单签字", "action": "无法判定",
                       "basis": "找不到提取清单.csv", "needs_human": True})
    else:
        rows, has_type = pf.read_manifest(man)
        if not has_type:
            checks.append({"gate": "商单签字", "action": "拒绝自动放行",
                           "basis": "清单是旧格式（无「类型」列），无法判断商单",
                           "needs_human": True})
        else:
            ads = sorted(r["no"] for r in rows if r["is_ad"])
            sign = pf.load_ad_sign(p)
            if not ads:
                checks.append({"gate": "商单签字", "action": "无需签字",
                               "basis": f"清单 {len(rows)} 条，无商单", "needs_human": False})
            elif sign and not (set(ads) - {int(x) for x in sign.get("items", [])}):
                checks.append({"gate": "商单签字", "action": "已签",
                               "basis": f"签字文件已覆盖 {ads}", "needs_human": False})
            else:
                checks.append({"gate": "商单签字", "action": "可自动放行",
                               "basis": f"文档明写「商单」的序号 {ads}；按规则不自动出片、交人工剪",
                               "items": ads, "needs_human": False})

    # 2) 配对待确认：判据 = char_match_rate（数值），且用户已授权按内容/顺序照收
    summary = p / "匹配汇总.md"
    pending = []
    if summary.is_file():
        for line in summary.read_text(encoding="utf-8").splitlines():
            if "|" in line and "待确认" in line:
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if cells and cells[0].upper().startswith("C0"):
                    pending.append({"video": cells[0], "rate": cells[3] if len(cells) > 3 else "?",
                                    "note": cells[5] if len(cells) > 5 else ""})
    if pending:
        checks.append({"gate": "配对待确认", "action": "可自动放行",
                       "basis": "匹配率数值已算出，用户授权按内容/顺序照收；逐条留 trace",
                       "items": pending, "needs_human": False})
    else:
        checks.append({"gate": "配对待确认", "action": "无待确认项",
                       "basis": "匹配汇总里没有待确认条目", "needs_human": False})

    # 3) 插入素材复核：需要真看图，脚本不看图就不标通过 —— 列进 needs_human
    plan_p = p / "输出" / "plan.json"
    if plan_p.is_file():
        try:
            plan = json.loads(plan_p.read_text(encoding="utf-8"))
            ips = ((plan.get("assets") or {}).get("insert_points") or [])
            unchecked = [i for i in ips if not i.get("visual_checked")]
            if unchecked:
                checks.append({"gate": "插入素材复核", "action": "不自动放行",
                               "basis": f"{len(unchecked)}/{len(ips)} 处没标 visual_checked；"
                                        "看图是视觉判断，脚本不假标",
                               "needs_human": True})
        except Exception as e:
            checks.append({"gate": "插入素材复核", "action": "无法判定",
                           "basis": f"plan.json 解析失败：{e}", "needs_human": True})

    auto = [c for c in checks if c["action"] in ("可自动放行", "无需签字", "已签", "无待确认项")]
    human = [c for c in checks if c.get("needs_human")]
    return out({"ok": True, "project": str(p), "auto": auto, "needs_human": human,
                "note": "check 只读不写；--apply 才落盘"}, 0)


def apply(project, yes=False):
    """执行自动放行：自动签商单 + 逐条裁决记录。视觉项不碰，只登记。"""
    p = Path(project)
    man = pf.find_manifest(p)
    if not man:
        return out({"ok": False, "error": "找不到提取清单.csv，无法自动签商单；不硬猜"}, 2)
    rows, has_type = pf.read_manifest(man)
    if not has_type:
        return out({"ok": False, "error": "清单是旧格式（无「类型」列），拒绝自动签商单",
                    "fix": "重跑 extract_docx_scripts.py"}, 2)

    ads = sorted(r["no"] for r in rows if r["is_ad"])
    rec = load_record(p)
    applied = []
    skipped = []

    # 商单签字：复用 preflight 的落盘函数，保证与人工签字完全同一份格式
    if ads:
        sign = pf.load_ad_sign(p)
        signed_now = sign and not (set(ads) - {int(x) for x in sign.get("items", [])})
        if signed_now:
            skipped.append({"gate": "商单签字", "reason": "已签，不重复"})
        else:
            gate = pf.gate_path(p)
            gate.mkdir(parents=True, exist_ok=True)
            payload = {
                "items": ads,
                "confirmed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "by": BY,
                "note": "无人值守自动签字：商单由文档明写「商单」二字检出；按规则不自动出片、交人工剪",
                "source": str(man),
                "ad_titles": {str(r["no"]): r["title"] for r in rows if r["is_ad"]},
            }
            (gate / pf.AD_FILE).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            rec["entries"].append(_entry(
                "商单签字", str(ads), "自动放行",
                "提取清单「类型」列明写「商单」；该判定脚本已算出，签字仅补认可；按规则不自动出片",
                "删除 _gate/ad_confirmed.json 即恢复人工签字"))
            applied.append({"gate": "商单签字", "items": ads})
    else:
        skipped.append({"gate": "商单签字", "reason": "清单无商单，无需签"})

    # 配对待确认：只登记"按什么照收"，不改写汇总状态（保持原判决可追溯）
    summary = p / "匹配汇总.md"
    pending = []
    if summary.is_file():
        for line in summary.read_text(encoding="utf-8").splitlines():
            if "|" in line and "待确认" in line:
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if cells and cells[0].upper().startswith("C0"):
                    pending.append({"video": cells[0], "rate": cells[3] if len(cells) > 3 else "?",
                                    "note": cells[5] if len(cells) > 5 else ""})
    if pending:
        rec["entries"].append(_entry(
            "配对待确认", ", ".join(x["video"] for x in pending), "按匹配结果照收",
            "char_match_rate 数值已算出；用户授权按内容/顺序照收；原待确认状态保留在匹配汇总.md",
            "改 匹配汇总.md 的状态列即可恢复待确认"))
        applied.append({"gate": "配对待确认", "items": pending})

    # 视觉项：不假标，登记到 needs_human
    plan_p = p / "输出" / "plan.json"
    if plan_p.is_file():
        try:
            plan = json.loads(plan_p.read_text(encoding="utf-8"))
            ips = ((plan.get("assets") or {}).get("insert_points") or [])
            unchecked = [i for i in ips if not i.get("visual_checked")]
            if unchecked:
                rec["needs_human"] = [
                    {"gate": "插入素材复核", "count": len(unchecked),
                     "reason": "需真看画面后写 visual_checked:true 与 seen 描述；脚本未看图，不假标"}
                ]
        except Exception:
            pass

    path = save_record(p, rec)
    return out({"ok": True, "applied": applied, "skipped": skipped,
                "needs_human": rec.get("needs_human", []),
                "record": str(path), "entries": len(rec["entries"])}, 0)


def summary(project):
    rec = load_record(project)
    return out({"ok": True, "project": str(project), "record": rec}, 0)


def revert(project):
    """撤销本次自动签字：只删自动签的字，保留裁决记录作为审计痕迹。"""
    p = Path(project)
    sign = pf.load_ad_sign(p)
    removed = []
    if sign and sign.get("by") == BY:
        (pf.gate_path(p) / pf.AD_FILE).unlink(missing_ok=True)
        removed.append("ad_confirmed.json")
        rec = load_record(p)
        rec["entries"].append(_entry("撤销", "自动签字", "已撤销",
                                     "白天人工复核后撤销；裁决记录保留", "—"))
        save_record(p, rec)
    return out({"ok": True, "removed": removed,
                "note": "裁决记录保留；如需人工签字重跑 preflight --confirm-ad"}, 0)


def main():
    ap = argparse.ArgumentParser(description="无人值守放行器（客观判据自动放行 + 逐条留痕）")
    ap.add_argument("--project", required=True)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true", help="只体检不写文件")
    g.add_argument("--apply", action="store_true", help="执行自动放行")
    g.add_argument("--summary", action="store_true", help="打印裁决记录")
    g.add_argument("--revert", action="store_true", help="撤销自动签字")
    ap.add_argument("--yes", action="store_true", help="跳过交互确认（批量调用）")
    args = ap.parse_args()

    if args.check:
        return check(args.project)
    if args.apply:
        if not args.yes:
            try:
                ans = input("自动放行会写签字和裁决记录，确认？[y/N] ").strip().lower()
            except EOFError:
                ans = "n"
            if ans != "y":
                return out({"ok": False, "error": "已取消"}, 2)
        return apply(args.project)
    if args.summary:
        return summary(args.project)
    return revert(args.project)


if __name__ == "__main__":
    sys.exit(main())
