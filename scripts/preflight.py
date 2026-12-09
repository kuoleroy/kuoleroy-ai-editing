#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阶段门禁 preflight —— kuoleroy-ai-editing v2.22（STAGE_GATE_V1）。

为什么要它：规范写在文档里靠自觉，跳过一步零代价；写成退出码就跳不过去。
进入每个阶段前跑一次，缺产物直接返回 2，让「跳过步骤」物理上做不到。

用法（<SKILL_DIR> 为技能包目录，不依赖当前工作目录）：
  # 阶段 A：素材整理 / 配片之前
  python <SKILL_DIR>/scripts/preflight.py --project <项目目录> --stage A [--root <素材根目录>]

  # 阶段 B0：编导 docx 批量配对之前
  python <SKILL_DIR>/scripts/preflight.py --project <项目目录> --stage B0 \
      --docx "编导文案.docx" --videos <原片目录>

  # 阶段 B：出工程之前
  python <SKILL_DIR>/scripts/preflight.py --project <项目目录> --stage B

  # 交付：qc_delivery 之后
  python <SKILL_DIR>/scripts/preflight.py --project <项目目录> --stage deliver

  # 商单人工确认签字（阶段 B0 检出商单后必须做，否则阶段 B 不放行）
  python <SKILL_DIR>/scripts/preflight.py --project <项目目录> \
      --confirm-ad 1,5,9 --note "已看过原片，这 3 条是商单，交人手剪"

  # 看当前项目走到哪一步
  python <SKILL_DIR>/scripts/preflight.py --project <项目目录> --status

退出码：0 = 可进入该阶段（可能带 warn）；2 = 有阻塞项，必须修完再进。
"""
import argparse
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
GATE_DIR = "_gate"
AD_FILE = "ad_confirmed.json"

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".MP4", ".MOV", ".M4V"}


def out(payload, code=0):
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def chk(name, status, detail, fix=""):
    """status: pass / warn / fail"""
    return {"name": name, "status": status, "detail": detail, "fix": fix}


def gate_path(project):
    return Path(project) / GATE_DIR


def load_ad_sign(project):
    p = gate_path(project) / AD_FILE
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def find_manifest(project):
    """找编导文案提取清单：项目根的 提取清单.csv 优先，其次 提取/ 子目录。"""
    root = Path(project)
    for c in (root / "提取清单.csv", root / "提取" / "提取清单.csv",
              root / "文案" / "提取清单.csv"):
        if c.exists():
            return c
    hits = sorted(root.glob("**/提取清单.csv"))
    return hits[0] if hits else None


def read_manifest(path):
    """读 提取清单.csv，返回 (rows, has_type_col)。

    has_type_col=False 表示这是旧版清单（没有「类型」列），无法判断商单——
    这种情况必须报出来让用户重跑提取，绝不能当成「无商单」放行。
    """
    import csv
    rows, has_type = [], False
    with Path(path).open("r", encoding="utf-8-sig", newline="") as f:
        rd = csv.DictReader(f)
        cols = rd.fieldnames or []
        has_type = "类型" in cols
        for r in rd:
            if not r:
                continue
            try:
                no = int(str(r.get("序号", "")).strip())
            except ValueError:
                continue
            rows.append({
                "no": no,
                "is_ad": has_type and "商单" in str(r.get("类型", "")),
                "title": str(r.get("标题", "")).strip(),
                "file": str(r.get("文件", "")).strip(),
            })
    return rows, has_type


def extract_items(docx):
    """跑抽取器 --dry-run，返回 (items, error)。items 与清单同构。"""
    ext = HERE / "extract_docx_scripts.py"
    try:
        r = subprocess.run([sys.executable, str(ext), "--docx", str(docx), "--dry-run"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=180)
        data = json.loads(r.stdout)
    except Exception as e:
        return None, f"抽取器没跑通：{e}"
    if not data.get("ok"):
        return None, f"认不出边界：{data.get('error', '')}"
    items = [{"no": i["no"], "is_ad": bool(i.get("is_ad")),
              "title": i.get("title", ""), "file": i.get("file", "")}
             for i in data.get("items", [])]
    return items, ""


def check_ad_sign(project, rows, stage_label, has_type=True):
    """商单签字门禁：清单里有商单，就必须有覆盖全部商单序号的签字文件。"""
    if not has_type:
        return [chk("商单清单", "fail",
                    "提取清单是旧格式（没有「类型」列），无法判断哪些是商单",
                    "重跑 extract_docx_scripts.py 生成新清单，别拿旧清单交付")]
    ads = [r for r in rows if r["is_ad"]]
    if not ads:
        return [chk("商单", "pass", f"清单 {len(rows)} 条，无商单")]
    need = {r["no"] for r in ads}
    sign = load_ad_sign(project)
    if not sign:
        return [chk("商单签字", "fail",
                    f"检出 {len(ads)} 条商单（序号 {sorted(need)}），但没有签字文件",
                    f"必须人工看过商单原片后执行：--confirm-ad {','.join(str(n) for n in sorted(need))}")]
    got = {int(x) for x in sign.get("items", [])}
    missing = sorted(need - got)
    extra = sorted(got - need)
    res = []
    if missing:
        res.append(chk("商单签字", "fail",
                       f"签字漏了商单序号 {missing}",
                       f"补签：--confirm-ad {','.join(str(n) for n in sorted(need))}"))
    if extra:
        res.append(chk("商单签字", "warn",
                       f"签了不在商单清单里的序号 {extra}（清单可能已变，重跑提取核对）"))
    if not missing and not extra:
        res.append(chk("商单签字", "pass",
                       f"{len(need)} 条商单已人工确认（{sign.get('confirmed_at','')}）"))
    return res


def stage_A(args):
    checks = []
    p = Path(args.project)
    if p.exists():
        checks.append(chk("项目目录", "pass", str(p)))
    else:
        checks.append(chk("项目目录", "fail", f"不存在：{p}", "先建目录，或确认路径口径"))
    cfg = SKILL / "assets" / "library-config.json"
    if cfg.exists():
        try:
            c = json.loads(cfg.read_text(encoding="utf-8"))
            checks.append(chk("library-config", "pass",
                              f"stage={c.get('stage','?')}，gaps={len(c.get('gaps', []) or [])} 项"))
        except Exception as e:
            checks.append(chk("library-config", "fail", f"解析失败：{e}", "修 JSON 再开工"))
    else:
        checks.append(chk("library-config", "fail", f"缺 {cfg}", "重装技能包"))
    if args.root:
        r = Path(args.root)
        if r.is_dir():
            n = sum(1 for _ in r.rglob("*") if _.is_file())
            checks.append(chk("素材根目录", "pass" if n else "warn",
                              f"{r}（{n} 个文件）" if n else f"{r} 是空目录"))
        else:
            checks.append(chk("素材根目录", "fail", f"不存在：{r}", "确认路径，别写示例路径"))
    return checks, "下一步：organize_media.py --scan → --plan"


def stage_B0(args):
    checks = []
    if not args.docx:
        checks.append(chk("docx", "fail", "阶段 B0 必须传 --docx", "指向编导给的 docx"))
        return checks, ""
    d = Path(args.docx)
    if not d.exists():
        checks.append(chk("docx", "fail", f"不存在：{d}"))
        return checks, ""
    if d.suffix.lower() == ".doc":
        checks.append(chk("docx", "fail", "这是旧版 .doc（OLE），读不了",
                          "让编导另存为 .docx"))
        return checks, ""
    checks.append(chk("docx", "pass", f"{d.name}（{d.stat().st_size//1024}KB）"))

    items, err = extract_items(d)
    if items is None:
        checks.append(chk("切条体检", "fail", err,
                          "先单独跑 --dry-run 看报错；认不出边界就请管理员补规则，别硬切"))
        return checks, ""
    checks.append(chk("切条体检", "pass" if items else "fail",
                      f"切出 {len(items)} 条"))
    ads = [i for i in items if i.get("is_ad")]
    if ads:
        checks.append(chk("商单检出", "warn",
                          f"{len(ads)} 条商单：序号 {[i['no'] for i in ads]}",
                          "这些不配对、不出片，但必须先人工确认签字"))

    if args.videos:
        v = Path(args.videos)
        if not v.is_dir():
            checks.append(chk("原片目录", "fail", f"不存在：{v}"))
        else:
            vids = [x for x in v.iterdir() if x.suffix in VIDEO_EXT]
            checks.append(chk("原片目录", "pass" if vids else "fail",
                              f"{len(vids)} 条视频" if vids else "目录里没有视频文件"))
    return checks, "下一步：match_and_prepare.py --dry-run 看配对"


def check_walkin(project):
    """走位素材的切点复核（WALKIN_GATE_V1）。

    为什么放在门禁里：走位素材剪错的样子太「像正常」了 —— 成片能出、时长对、字幕齐，
    只是每一刀都像闪回。这种错没有退出码就一定会漏过去。
    所以这里只做两件事：
      1. 图谱本身能不能用（机位在动 / 有空镜却找不到站定语段 -> 直接拦）；
      2. 真剪出来的 cuts.json 里，每一处走位剪点是不是真的落在空镜里。
    没有图谱就完全不管 —— 常规坐姿口播不该被这条规则拖慢。
    """
    checks = []
    p = Path(project)
    g = p / "输出" / "走位" / "走位图谱.json"
    if not g.is_file():
        return checks

    try:
        data = json.loads(g.read_text(encoding="utf-8"))
    except Exception as e:
        return [chk("走位图谱", "fail", f"解析失败：{e}", "重跑 scan_walkin.py")]
    if not isinstance(data, dict):
        return [chk("走位图谱", "fail", "不是 JSON 对象", "重跑 scan_walkin.py")]

    s = data.get("summary") or {}
    state = s.get("state") or ""
    has = bool(s.get("has_walkin"))
    conf = s.get("confidence") or ""
    wins = []
    for w in (data.get("empty_windows") or []):
        try:
            wins.append((float(w["from"]), float(w["to"])))
        except (KeyError, TypeError, ValueError):
            continue

    if state == "unstable":
        cam = s.get("camera") or {}
        checks.append(chk("走位图谱", "fail",
                          f"机位在动（{cam.get('verdict') or 'moving'}），量出来的位移是镜头不是人",
                          "换固定机位素材；确实要剪就人工剪，不要照这份图谱落刀"))
        return checks
    if state == "broken":
        checks.append(chk("走位图谱", "fail",
                          f"有空镜却找不到站定说词段（说词 {s.get('units')} 段）",
                          "多半是空镜基准选错：用 scan_walkin --list-empty 挑一段空镜，"
                          "再 --baseline-at 指定重跑"))
        return checks
    if not has:
        checks.append(chk("走位图谱", "pass",
                          f"判定无走位（state={state}）：按常规口播剪，不受这条约束"))
        return checks

    checks.append(chk("走位图谱", "pass" if conf == "high" else "warn",
                      f"有走位：说词 {s.get('units')} 段 / 空镜 {len(wins)} 段 / 可信度 {conf or '?'}",
                      "" if conf == "high" else
                      "可信度不足 high：可以继续，但落刀后必须回看刀口；"
                      "拿不准就用 --baseline-at 指定空镜重跑"))

    cuts_p = p / "输出" / "气口与重复" / "cuts.json"
    if not cuts_p.is_file():
        checks.append(chk("走位切点", "warn", "还没有 cuts.json（没剪，或 trim 没接走位保护）",
                          "apply_trim.py 加 --walkin 输出/走位/走位图谱.json"))
        return checks
    try:
        cj = json.loads(cuts_p.read_text(encoding="utf-8"))
    except Exception as e:
        checks.append(chk("走位切点", "fail", f"cuts.json 解析失败：{e}", "重跑 apply_trim.py"))
        return checks

    walkin_cuts = [c for c in (cj.get("cuts") or []) if "走位" in str(c.get("type") or "")]
    if not walkin_cuts:
        checks.append(chk("走位切点", "warn",
                          f"cuts.json 里 {len(cj.get('cuts') or [])} 处剪点没有一处是走位剪点",
                          "确认 trim 是否带上了 --walkin；没有空镜可用时会退回气口，看 warnings"))
        return checks

    bad = []
    for c in walkin_cuts:
        a, b = float(c.get("start", 0)), float(c.get("end", 0))
        if not any(a >= wa - 0.03 and b <= wb + 0.03 for wa, wb in wins):
            bad.append(f"{a}-{b}")
    checks.append(chk("走位切点", "pass" if not bad else "fail",
                      f"{len(walkin_cuts)} 处走位剪点全部落在空镜内" if not bad
                      else f"{len(bad)}/{len(walkin_cuts)} 处剪点不在空镜内：" + "、".join(bad[:5]),
                      "" if not bad else
                      "重跑 apply_trim.py --walkin <图谱>；这些刀口两侧有人影，成片会闪回"))
    return checks


def stage_B(args):
    checks = []
    p = Path(args.project)
    plan_p = p / "输出" / "plan.json"
    if not plan_p.exists():
        plan_p = p / "plan.json"
    plan = None
    if plan_p.exists():
        try:
            plan = json.loads(plan_p.read_text(encoding="utf-8"))
            checks.append(chk("plan.json", "pass", str(plan_p)))
        except Exception as e:
            checks.append(chk("plan.json", "fail", f"解析失败：{e}"))
    else:
        checks.append(chk("plan.json", "fail", f"找不到 {plan_p}",
                          "先跑 init_project.py 并填任务单"))

    if plan:
        fd = (plan.get("delivery") or {}).get("final_duration")
        checks.append(chk("final_duration", "pass" if fd else "fail",
                          f"{fd}s" if fd else "任务单缺 delivery.final_duration",
                          "填片尾清理后的最终时长，别填容器时长"))
        pol = plan.get("opening_card_policy") or (plan.get("cover") or {}).get("opening_card_policy")
        checks.append(chk("opening_card_policy", "pass" if pol else "fail",
                          f"{pol}" if pol else "没登记片头卡政策",
                          "团队默认不放片头卡，登记 opening_card_policy=no_opening_card"))

        ips = ((plan.get("assets") or {}).get("insert_points") or [])
        if not ips:
            checks.append(chk("插入素材", "fail", "insert_points 为空",
                              "先 select_inserts.py --scan → 人工编辑 → --apply"))
        else:
            unchecked = [i for i in ips if not i.get("visual_checked")]
            checks.append(chk("插入素材复核", "pass" if not unchecked else "fail",
                              f"{len(ips)} 处，全部已看画面" if not unchecked
                              else f"{len(unchecked)}/{len(ips)} 处没标 visual_checked",
                              "逐条看实际画面后给每条写 visual_checked:true 和 seen 描述"))

    sub = p / "输出" / "字幕" / "字幕.json"
    if not sub.exists():
        sub = p / "字幕" / "字幕.json"
    if sub.exists():
        try:
            meta = json.loads(sub.read_text(encoding="utf-8"))
            ok = meta.get("ok")
            rate = (meta.get("alignment") or {}).get("char_match_rate")
            st = "pass" if ok is not None and ok else "fail"
            checks.append(chk("字幕", st,
                              f"ok={ok}，char_match_rate={rate}",
                              "" if st == "pass" else "看质检报错，别绕过"))
        except Exception as e:
            checks.append(chk("字幕", "fail", f"字幕.json 解析失败：{e}"))
    else:
        checks.append(chk("字幕", "fail", f"找不到 {sub}", "先跑 build_subtitles.py"))

    # 商单以「现算」为准：清单可能是旧格式（无类型列），只信它会把商单漏成常规片
    if args.docx and Path(args.docx).exists():
        items, err = extract_items(args.docx)
        if items is None:
            checks.append(chk("商单清单", "fail", f"按 --docx 现算失败：{err}",
                              "先修好抽取再出工程"))
        else:
            checks += check_ad_sign(args.project, items, "B")
    else:
        man = find_manifest(args.project)
        if man:
            rows, has_type = read_manifest(man)
            checks += check_ad_sign(args.project, rows, "B", has_type)
        else:
            checks.append(chk("商单清单", "warn",
                              "没有 提取清单.csv，也没传 --docx，无法核对商单",
                              "传 --docx <编导文案.docx> 让门禁现算"))
    checks += check_walkin(args.project)
    return checks, "下一步：build_full_draft.py → register_draft.py → make_cover.py"


def stage_deliver(args):
    checks = []
    p = Path(args.project)
    rep = p / "输出" / "验收报告.md"
    if rep.exists():
        txt = rep.read_text(encoding="utf-8", errors="replace")
        fails = len(re.findall(r"\bFAIL\b", txt))
        checks.append(chk("验收报告", "pass" if fails == 0 else "fail",
                          f"{rep}（FAIL {fails} 处）",
                          "" if fails == 0 else "修完重跑 qc_delivery.py，--no-strict 不许用于交付"))
    else:
        checks.append(chk("验收报告", "fail", "没跑过 qc_delivery.py",
                          "python <SKILL_DIR>/scripts/qc_delivery.py --project <项目> --drafts <草稿目录>"))

    covers = [c for c in (p / "输出").rglob("*")
              if c.suffix.lower() in {".jpg", ".jpeg", ".png"} and "封面" in c.name] if (p / "输出").exists() else []
    checks.append(chk("封面", "pass" if covers else "warn",
                      f"{covers[0].name}" if covers else "输出/ 下没找到封面图",
                      "" if covers else "封面必须本片抽帧，make_cover.py build --video"))

    drafts = Path(args.drafts) if args.drafts else None
    if drafts:
        checks.append(chk("草稿目录", "pass" if drafts.is_dir() else "fail",
                          str(drafts) if drafts.is_dir() else f"不存在：{drafts}"))
    return checks, "下一步：按 qc 报告补漏，然后交付"


STAGES = {"A": stage_A, "B0": stage_B0, "B": stage_B, "deliver": stage_deliver}


def confirm_ad(args):
    p = Path(args.project)
    # 优先按 docx 现算：旧清单没有类型列，拿它签字等于瞎签
    if args.docx and Path(args.docx).exists():
        rows, err = extract_items(args.docx)
        if rows is None:
            return out({"ok": False, "error": f"按 --docx 现算失败：{err}"}, 2)
        has_type, man = True, args.docx
    else:
        man = args.manifest or find_manifest(args.project)
        if not man or not Path(man).exists():
            return out({"ok": False, "error": "找不到 提取清单.csv，无法核对商单序号",
                        "fix": "传 --docx <编导文案.docx> 或 --manifest <提取清单.csv>"}, 2)
        rows, has_type = read_manifest(man)
        if not has_type:
            return out({"ok": False,
                        "error": "提取清单是旧格式（没有「类型」列），无法确认哪些是商单",
                        "fix": "重跑 extract_docx_scripts.py，或直接传 --docx 让门禁现算"}, 2)
    ads = {r["no"] for r in rows if r["is_ad"]}
    if not ads:
        return out({"ok": False, "error": "清单里没有商单，不需要签字",
                    "hint": "检查提取器是否漏判；商单写在正文里会识别不到"}, 2)
    try:
        items = [int(x) for x in str(args.confirm_ad).replace("，", ",").split(",") if x.strip()]
    except ValueError:
        return out({"ok": False, "error": "--confirm-ad 只接受逗号分隔的序号，如 1,5,9"}, 2)
    missing = sorted(ads - set(items))
    bogus = sorted(set(items) - ads)
    if missing or bogus:
        return out({"ok": False, "error": "签字序号与商单清单不一致",
                    "ad_items": sorted(ads), "missing": missing, "not_ad": bogus,
                    "fix": f"按清单完整签：--confirm-ad {','.join(str(n) for n in sorted(ads))}"}, 2)
    gate_path(p).mkdir(parents=True, exist_ok=True)
    payload = {
        "items": items,
        "confirmed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "by": args.by or "human",
        "note": args.note or "",
        "source": str(man),
        "ad_titles": {str(r["no"]): r["title"] for r in rows if r["is_ad"]},
    }
    (gate_path(p) / AD_FILE).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out({"ok": True, "signed": items, "file": str(gate_path(p) / AD_FILE)},
               0)


def status(args):
    p = Path(args.project)
    plan_p = p / "输出" / "plan.json"
    sub = p / "输出" / "字幕" / "字幕.json"
    rep = p / "输出" / "验收报告.md"
    sign = load_ad_sign(args.project)
    man = find_manifest(args.project)
    rows, has_type = read_manifest(man) if man else ([], False)
    return out({
        "ok": True, "project": str(p),
        "artifacts": {
            "提取清单.csv": str(man) if man else None,
            "提取条数": len(rows),
            "商单条数": len([r for r in rows if r["is_ad"]]) if has_type else "未知（旧格式清单）",
            "商单签字": sign.get("confirmed_at") if sign else None,
            "plan.json": plan_p.exists(),
            "字幕.json": sub.exists(),
            "验收报告": rep.exists(),
        },
        "stages": {
            "A": "可进" if p.exists() else "缺项目目录",
            "B0": "可进" if man else "未提取文案",
            "B": "可进" if (plan_p.exists() and sub.exists()) else "缺任务单或字幕",
            "deliver": "可进" if rep.exists() else "未验收",
        },
    }, 0)


def main():
    ap = argparse.ArgumentParser(description="阶段门禁：缺产物直接退出码 2")
    ap.add_argument("--project", required=True, help="项目目录")
    ap.add_argument("--stage", choices=list(STAGES), help="要进入的阶段")
    ap.add_argument("--root", help="阶段 A：素材根目录")
    ap.add_argument("--docx", help="阶段 B0：编导 docx")
    ap.add_argument("--videos", help="阶段 B0：原片目录")
    ap.add_argument("--drafts", help="阶段 deliver：剪映草稿目录")
    ap.add_argument("--confirm-ad", help="商单人工确认签字，逗号分隔序号")
    ap.add_argument("--manifest", help="提取清单.csv 路径（默认自动找）")
    ap.add_argument("--note", help="签字备注")
    ap.add_argument("--by", help="签字人")
    ap.add_argument("--status", action="store_true", help="只看项目进度")
    a = ap.parse_args()

    if a.confirm_ad:
        return confirm_ad(a)
    if a.status or not a.stage:
        return status(a)

    checks, nxt = STAGES[a.stage](a)
    fails = [c for c in checks if c["status"] == "fail"]
    warns = [c for c in checks if c["status"] == "warn"]
    payload = {
        "ok": not fails,
        "stage": a.stage,
        "project": str(Path(a.project)),
        "checks": checks,
        "blockers": [{"name": c["name"], "detail": c["detail"], "fix": c["fix"]} for c in fails],
        "warnings": [{"name": c["name"], "detail": c["detail"]} for c in warns],
        "next": nxt,
    }
    if fails:
        payload["message"] = f"阶段 {a.stage} 不放行：{len(fails)} 项阻塞，修完重跑"
        return out(payload, 2)
    payload["message"] = f"阶段 {a.stage} 可进入" + (f"（{len(warns)} 项提醒）" if warns else "")
    return out(payload, 0)


if __name__ == "__main__":
    sys.exit(main())
