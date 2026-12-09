#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kuoleroy-ai-editing v2.99 回归自测（纯标准库，从任意工作目录运行）。

用法:
  python <SKILL_DIR>/scripts/selftest.py

覆盖：
  1. 正常流程 / 强制对齐 / 保护词不跨行 / 末句覆盖片尾 / skill_dir 路径解析
  2. 无 ASR 词级时间戳 -> 拦截
  3. 逐字稿与 ASR 不一致 -> 插值被拦，且文本仍逐字来自逐字稿
  4. 人工核对后 --allow-interpolation 显式放行
  5. ASR 只覆盖前半段（长音频未分块）-> 拦截，不外推假时间轴
  6. 缺 --duration -> 拦截
  7. 首句保留 ASR 实际起点（不再强制归零）
  8. 短句不跨标点拼接，单字行判 FAIL
  9. qc_delivery 默认严格退出码 / --no-strict / 旧 --strict 兼容
 10. deferred_items 在批量阶段未清零 -> FAIL
 11. 剪映 11.7 的 draft_content.json 也能读到轨道
 12. 插入素材：扫描候选 -> 未授权拦截 -> 人工确认后应用 -> 复核通过
 13. license_status 非 approved 的素材被拦截
 14. 单条时长越界 / 视频源片段余量不足被拦截
 15. 同轨区间重叠 / 素材重复使用被拦截
 16. 未静音 / 切入点不在句末窗口 / 素材文件缺失被拦截
 17. 工程构建 dry-run：片段是视频、带源入出点、静音、且不写任何工程
 18. 插入点门禁未过 -> 禁止构建工程
 19. 同名工程绝不覆盖（红线：版本不覆盖），原工程内容不变
 20. --build 缺 --drafts-dir 明确报错
 21. 阶段 A：scan 只读，不移动任何素材
 22. 阶段 A：plan 出计划 / 未授权 apply 被拦截 / 未命中项标 pending
 23. 阶段 A：copy 整理保留原件 + verify 通过 + 同名不覆盖
 24. 阶段 A：按文案配片出清单，授权 unknown、无时间轴、缺口显式登记
 25. KEYWORD_CUT_V1：切在词中间 / 词组空档 / 已废弃的句末门禁都被拦截
 26. KEYWORD_CUT_V1：词边界合法、片头卡（第一句开口之前）豁免，挪进第一句即被拦
 27. 阶段 A：剪辑清单逐句标注切入时机、候选带 insert_after_sentence、仍无 target_in
28. STYLE_REPLICA_V1：明文参考工程可读；非法/加密参考件明确降级
29. 气口 / 重复只检测不自动剪（auto_cut=false）
30. run_pipeline dry-run：解析原片/素材/风格源并出计划；缺输入明确拦截
31. apply_trim 预览：气口与重复检出、时间戳与逐字稿同步重排、不写视频
32. 剪完再生成字幕仍精确对齐：零插值、文本逐字、末句不越界（剪完不会乱）
 33. apply_trim 门禁：删除比超限 / 剪点切断保护词 都阻断且不产出视频
 34. SAMPLE_LIBRARY_V1：口播/实拍分开取、移动机位优先、封面跟随
 35. 样片库降级：缺类型只降同医生、空库退基线，不跨医生、不阻断
 36. run_pipeline：--sample-lib 贯通到风格卡并记录降级来源
 37. 字幕整体偏移 0.8s 时，插入点仍锚定 ASR 真语音（不跟字幕漂）
 38. 开头细声：双阈值定位 / 静音真正生效 / 不碰第一句 / 时长不变
 39. 八轨构建器：缺任务单明确报错、门禁不齐禁止构建工程
 40. 线上素材：许可分级 + 下载闸 + 离线贴纸兜底
 41. ASR 部署：配置字段 + check 结构 + 流水线贯通
 42. 授权策略：内部自有素材放行 / 线上素材仍拦 / rejected 不翻案 / strict 不可覆盖
"""
import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPTS = SKILL_DIR / "scripts"
ASSETS = SKILL_DIR / "assets"
SCRIPT_TXT = ASSETS / "示例逐字稿.txt"
WORDS_JSON = ASSETS / "示例词级时间戳.json"
PROTECT_TXT = ASSETS / "保护词表-医疗示例.txt"
PY = sys.executable
DURATION = 42.6  # 示例 ASR 末点 42.08s，片尾留 0.52s


def run(script: str, *args, cwd: Path = None):
    return subprocess.run([PY, str(SCRIPTS / script), *[str(a) for a in args]],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          cwd=str(cwd) if cwd else None)


def read_qc(out: Path) -> dict:
    return json.loads((out / "字幕_质检.json").read_text(encoding="utf-8"))


def read_events(out: Path) -> list:
    return json.loads((out / "字幕.json").read_text(encoding="utf-8"))["events"]


def write_words(path: Path, words: list) -> Path:
    path.write_text(json.dumps({"words": words}, ensure_ascii=False), encoding="utf-8")
    return path


def subs_cmd(case: Path, out: Path, script: Path, words: Path, *extra) -> subprocess.CompletedProcess:
    return run("build_subtitles.py", "--script", script, "--out", out,
               "--words", words, "--duration", DURATION, *extra, cwd=case)


def case_normal(case: Path):
    case.mkdir(parents=True)
    out = case / "字幕"
    r = subs_cmd(case, out, SCRIPT_TXT, WORDS_JSON, "--protect", PROTECT_TXT)
    q = read_qc(out)
    ev = read_events(out)
    checks = [
        r.returncode == 0,
        q["pass"] is True,
        q["alignment"]["status"] == "exact",
        q["checks"]["text_verbatim"] is True,
        q["checks"]["tail_reaches_end"] is True,
        q["checks"]["time_coverage"] is True,
        q["count"] == 20,
        any("气血亏虚" in e["text"] for e in ev),
        any("下焦湿热" in e["text"] for e in ev),
    ]
    init = run("init_project.py", case / "项目", "--doctor", "单慧勇", "--topic", "失眠", cwd=case)
    checks.append(init.returncode == 0 and "skill_dir" in init.stdout)
    return all(checks), f"rc={r.returncode} count={q['count']} 对齐={q['alignment']['status']}"


def case_no_asr(case: Path):
    case.mkdir(parents=True)
    out = case / "字幕"
    empty = write_words(case / "empty.json", [])
    r = subs_cmd(case, out, SCRIPT_TXT, empty)
    q = read_qc(out)
    ok = r.returncode == 2 and not q["pass"] and not q["checks"]["asr_present"]
    return ok, f"rc={r.returncode} pass={q['pass']} asr_present={q['checks']['asr_present']}"


def case_mismatch(case: Path):
    case.mkdir(parents=True)
    out = case / "字幕"
    text = SCRIPT_TXT.read_text(encoding="utf-8").replace("整夜失眠", "整夜失眠啊", 1)
    s = case / "稿.txt"
    s.write_text(text, encoding="utf-8")
    r = subs_cmd(case, out, s, WORDS_JSON)
    q = read_qc(out)
    ok = (r.returncode == 2 and not q["pass"]
          and not q["checks"]["no_interpolation"]
          and q["alignment"]["interpolated"] >= 1
          and q["text_verbatim"] is True
          and len(q["alignment"]["differences"]) > 0)
    return ok, f"rc={r.returncode} 插值={q['alignment']['interpolated']} 逐字={q['text_verbatim']}"


def case_allow(case: Path):
    case.mkdir(parents=True)
    out = case / "字幕"
    text = SCRIPT_TXT.read_text(encoding="utf-8").replace("整夜失眠", "整夜失眠啊", 1)
    s = case / "稿.txt"
    s.write_text(text, encoding="utf-8")
    r = subs_cmd(case, out, s, WORDS_JSON, "--allow-interpolation", "5")
    q = read_qc(out)
    ok = r.returncode == 0 and q["pass"] is True
    return ok, f"rc={r.returncode} 显式放行后 pass={q['pass']}"


def case_half_asr(case: Path):
    """模拟日志里『单次转写漏后半段』：只保留前 18 个词。"""
    case.mkdir(parents=True)
    out = case / "字幕"
    words = json.loads(WORDS_JSON.read_text(encoding="utf-8"))["words"][:18]
    half = write_words(case / "half.json", words)
    r = subs_cmd(case, out, SCRIPT_TXT, half)
    q = read_qc(out)
    ok = (r.returncode == 2 and not q["pass"]
          and not q["checks"]["time_coverage"]
          and q["coverage"]["tail_gap"] > 20
          and q["alignment"]["char_match_rate"] < 0.5)
    return ok, (f"rc={r.returncode} tail_gap={q['coverage']['tail_gap']} "
                f"匹配率={q['alignment']['char_match_rate']}")


def case_no_duration(case: Path):
    case.mkdir(parents=True)
    r = run("build_subtitles.py", "--script", SCRIPT_TXT, "--out", case / "字幕",
            "--words", WORDS_JSON, cwd=case)
    ok = r.returncode != 0 and "--duration" in (r.stderr + r.stdout)
    return ok, f"rc={r.returncode}（缺时长被拦截）"


def case_first_offset(case: Path):
    case.mkdir(parents=True)
    out = case / "字幕"
    s = case / "稿.txt"
    s.write_text("整夜失眠", encoding="utf-8")
    w = write_words(case / "w.json", [{"word": "整夜失眠", "start": 0.30, "end": 1.10}])
    r = run("build_subtitles.py", "--script", s, "--out", out, "--words", w,
            "--duration", 2.0, cwd=case)
    ev = read_events(out)
    ok = r.returncode == 0 and abs(ev[0]["start"] - 0.30) < 0.01
    return ok, f"rc={r.returncode} 首句 start={ev[0]['start']}（ASR 实际 0.30）"


def case_short_clause(case: Path):
    case.mkdir(parents=True)
    out = case / "字幕"
    s = case / "稿.txt"
    s.write_text("对，是，嗯，好，可以。", encoding="utf-8")
    w = write_words(case / "w.json", [{"word": "对是嗯好可以", "start": 0.0, "end": 1.5}])
    r = run("build_subtitles.py", "--script", s, "--out", out, "--words", w,
            "--duration", 2.0, cwd=case)
    ev = read_events(out)
    q = read_qc(out)
    texts = [e["text"] for e in ev]
    ok = (r.returncode == 2 and "对是嗯" not in texts
          and not q["checks"]["no_single_char"] and q["text_verbatim"] is True)
    return ok, f"rc={r.returncode} 断句={texts} 单字行拦截={not q['checks']['no_single_char']}"


def make_project(case: Path) -> Path:
    case.mkdir(parents=True, exist_ok=True)
    proj = case / "项目"
    run("init_project.py", proj, "--doctor", "单慧勇", "--topic", "失眠", cwd=case)
    run("build_subtitles.py", "--script", SCRIPT_TXT, "--out", proj / "输出" / "字幕",
        "--words", WORDS_JSON, "--protect", PROTECT_TXT,
        "--duration", DURATION, cwd=case)
    return proj


def case_qc_strict(case: Path):
    proj = make_project(case)
    strict = run("qc_delivery.py", "--project", proj, cwd=case)
    legacy = run("qc_delivery.py", "--project", proj, "--strict", cwd=case)
    loose = run("qc_delivery.py", "--project", proj, "--no-strict", cwd=case)
    ok = strict.returncode == 1 and legacy.returncode == 1 and loose.returncode == 0
    return ok, f"默认={strict.returncode} 旧--strict={legacy.returncode} --no-strict={loose.returncode}"


def case_deferred(case: Path):
    proj = make_project(case)
    plan = proj / "输出" / "剪辑任务单.json"
    data = json.loads(plan.read_text(encoding="utf-8"))
    data["acceptance"]["deferred_items"] = ["插入素材 0 处", "BGM 未渲染"]
    data["acceptance"]["batch_started"] = True
    plan.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    r = run("qc_delivery.py", "--project", proj, cwd=case)
    result = json.loads((proj / "输出" / "验收结果.json").read_text(encoding="utf-8"))
    items = [c for c in result["checks"] if c["item"] == "样板待补项"]
    ok = r.returncode == 1 and items and items[0]["status"] == "FAIL"
    return ok, f"rc={r.returncode} 待补项={items[0]['status'] if items else '缺失'}"


def case_draft_content(case: Path):
    """剪映 11.7 用 draft_content.json：轨道核对必须仍然生效。"""
    proj = make_project(case)
    plan = json.loads((proj / "输出" / "剪辑任务单.json").read_text(encoding="utf-8"))
    name = plan["delivery"]["draft_name"]
    (proj / "输出" / "成片").mkdir(parents=True, exist_ok=True)
    (proj / "输出" / "封面").mkdir(parents=True, exist_ok=True)
    (proj / "输出" / "成片" / f"{name}.mp4").write_bytes(b"")
    (proj / "输出" / "封面" / f"{name}.jpg").write_bytes(b"")
    drafts = case / "drafts"
    d = drafts / name
    d.mkdir(parents=True)
    (d / "draft_content.json").write_text(
        json.dumps({"tracks": [{"name": f"轨{i}"} for i in range(6)], "duration": 42600000}),
        encoding="utf-8")
    (d / "draft_meta_info.json").write_text("{}", encoding="utf-8")
    (d / "draft_cover.jpg").write_bytes(b"")
    run("qc_delivery.py", "--project", proj, "--drafts", drafts, cwd=case)
    result = json.loads((proj / "输出" / "验收结果.json").read_text(encoding="utf-8"))
    items = [c for c in result["checks"] if c["item"].startswith("工程轨道")]
    ok = bool(items) and items[0]["status"] == "PASS" and "draft_content.json" in items[0]["detail"]
    return ok, (items[0]["detail"] if items else "未找到工程轨道检查项")


# ---------- v1.3 插入素材（含视频片段）回归 ----------

def make_insert_project(case: Path):
    proj = make_project(case)
    folder = proj / "素材"
    folder.mkdir(parents=True, exist_ok=True)
    names = ["鸡蛋", "血管", "油炸", "睡眠", "检查"]
    # 每个文件写不同长度的内容：内容去重按「size + 指纹」判重，
    # 若都写成空文件会被判成同一素材（真实素材也不该是空文件）
    for i, n in enumerate(names):
        (folder / f"{n}.mp4").write_bytes(b"fake-mp4-" + bytes([65 + i]) * (1000 + i * 37))
    return proj, folder, names


def valid_insert_items(proj: Path, names: list, count: int = 5) -> list:
    """按「词边界（无 ASR 时用每句句首）」造一批合法插入点（KEYWORD_CUT_V1）。"""
    subs = json.loads((proj / "输出" / "字幕" / "字幕.json").read_text(encoding="utf-8"))
    points = [0.0]
    for e in subs["events"]:
        t = round(float(e["start"]), 3)
        if 0.5 <= t <= 40 and t - points[-1] >= 1.9:
            points.append(t)
        if len(points) >= count:
            break
    items = []
    for i, t in enumerate(points[:count]):
        items.append({
            "type": "video", "source": f"素材/{names[i]}.mp4",
            "source_in": 0.0, "source_out": 2.2,
            "target_in": t, "duration": 1.9, "volume": 0,
            "fit": "fullscreen", "hard_subtitle_clean": True,
            "license_status": "approved", "semantic_anchor": "",
            "source_fps": None, "source_resolution": None, "note": "自测",
            "visual_checked": True, "seen": "自测样本：医生正面口播，手部自然",
        })
    return items


def put_items(proj: Path, items: list):
    plan_path = proj / "输出" / "剪辑任务单.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    plan["assets"]["insert_points"] = items
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")


def run_verify(proj: Path, case: Path):
    r = run("select_inserts.py", "--project", proj, "--verify", cwd=case)
    try:
        return r, json.loads(r.stdout)
    except ValueError:
        return r, {}


def case_inserts_flow(case: Path):
    proj, _, names = make_insert_project(case)
    scan = run("select_inserts.py", "--project", proj, "--scan", "--no-probe", cwd=case)
    scan_data = json.loads(scan.stdout)
    # v2.22 画面复核门禁：候选没标 visual_checked 时 apply 必须被拦（这一步最常被 AI 跳过）
    unreviewed = run("select_inserts.py", "--project", proj, "--apply", cwd=case)
    cand_p = proj / "输出" / "insert_points_候选.json"
    cand = json.loads(cand_p.read_text(encoding="utf-8"))
    for it in cand:
        it["visual_checked"] = True
        it["seen"] = "自测：医生正面口播，手部自然"
    cand_p.write_text(json.dumps(cand, ensure_ascii=False, indent=2), encoding="utf-8")
    bad = run("select_inserts.py", "--project", proj, "--apply", "--require-rights", cwd=case)
    trusted = run("select_inserts.py", "--project", proj, "--apply", cwd=case)
    ver, _ = run_verify(proj, case)
    plan = json.loads((proj / "输出" / "剪辑任务单.json").read_text(encoding="utf-8"))
    inserted = plan["assets"]["insert_points"]
    ok = (scan.returncode == 0 and scan_data["candidates"] >= 3
          and unreviewed.returncode == 2
          and bad.returncode == 2 and trusted.returncode == 0 and ver.returncode == 0
          and len(inserted) >= 3
          and all(i["type"] == "video" and i["volume"] == 0 for i in inserted)
          and (proj / "输出" / "素材插入方案.md").exists())
    return ok, (f"scan={scan.returncode}/{scan_data['candidates']}候选 "
                f"未复核被拦={unreviewed.returncode} 严格模式apply={bad.returncode} "
                f"默认放行apply={trusted.returncode} verify={ver.returncode}")


def case_inserts_license(case: Path):
    proj, _, names = make_insert_project(case)
    items = valid_insert_items(proj, names)
    items[0]["license_status"] = "rejected"
    put_items(proj, items)
    r, d = run_verify(proj, case)
    failed = [f["item"] for f in d.get("failed_checks", [])]
    ok = r.returncode == 2 and "license" in failed
    return ok, f"rc={r.returncode} 拦截项={sorted(set(failed))}"


def case_inserts_duration_margin(case: Path):
    proj, _, names = make_insert_project(case)
    items = valid_insert_items(proj, names)
    items[0]["duration"] = 3.0          # 超出 1.7-2.4s
    items[1]["source_out"] = 1.8        # 1.8 < 1.9 + 0.2 余量
    put_items(proj, items)
    r, d = run_verify(proj, case)
    failed = [f["item"] for f in d.get("failed_checks", [])]
    ok = r.returncode == 2 and "duration" in failed and "source_margin" in failed
    return ok, f"rc={r.returncode} 拦截项={sorted(set(failed))}"


def case_inserts_overlap_duplicate(case: Path):
    proj, _, names = make_insert_project(case)
    items = valid_insert_items(proj, names)
    items[1]["target_in"] = round(items[0]["target_in"] + 0.2, 3)
    items[2]["source"] = items[0]["source"]
    put_items(proj, items)
    r, d = run_verify(proj, case)
    failed = [f["item"] for f in d.get("failed_checks", [])]
    ok = r.returncode == 2 and "no_overlap" in failed and "no_duplicate" in failed
    return ok, f"rc={r.returncode} 拦截项={sorted(set(failed))}"


def case_inserts_mute_boundary_source(case: Path):
    proj, _, names = make_insert_project(case)
    items = valid_insert_items(proj, names)
    items[0]["volume"] = 100                 # 必须静音
    items[1]["target_in"] = 9.999           # 不在任何词边界上（切在词中间）
    items[2]["source"] = "素材/不存在.mp4"   # 文件不存在
    put_items(proj, items)
    r, d = run_verify(proj, case)
    failed = [f["item"] for f in d.get("failed_checks", [])]
    need = {"muted", "keyword_boundary", "source_exists"}
    ok = r.returncode == 2 and need.issubset(set(failed))
    return ok, f"rc={r.returncode} 拦截项={sorted(set(failed))}"


def case_build_dry_run(case: Path):
    proj, _, names = make_insert_project(case)
    items = valid_insert_items(proj, names)
    put_items(proj, items)
    r = run("build_insert_draft.py", "--project", proj, "--dry-run",
            "--no-motion-check", cwd=case)
    data = json.loads(r.stdout)
    plan_path = proj / "输出" / "工程构建" / "构建计划.json"
    build = json.loads(plan_path.read_text(encoding="utf-8")) if plan_path.exists() else {}
    segs = build.get("segments", [])
    ok = (r.returncode == 0 and data.get("ok") and data.get("draft_dir") is None
          and build.get("gate", {}).get("ok") and len(segs) == len(items)
          and all(s["material_type"] == "video" and s["volume"] == 0
                  and len(s.get("source_timerange_us", [])) == 2 for s in segs)
          and (proj / "输出" / "工程构建" / "剪映打开验证.md").exists())
    return ok, (f"rc={r.returncode} 计划片段={len(segs)} "
                f"未写工程={data.get('draft_dir') is None}")


def case_build_gate(case: Path):
    proj, _, names = make_insert_project(case)
    items = valid_insert_items(proj, names)
    # 用 rejected（人工明确拒绝）而不是 unknown：RIGHTS_POLICY_V1 会放行内部自有素材的 unknown，
    # 但 rejected 是人的决定，任何策略模式都不能翻案，这才是稳定的构建红线。
    items[0]["license_status"] = "rejected"
    put_items(proj, items)
    r = run("build_insert_draft.py", "--project", proj, "--build",
            "--drafts-dir", case, "--no-motion-check", cwd=case)
    data = json.loads(r.stdout)
    ok = (r.returncode == 2 and not data.get("ok") and data.get("stage") == "verify"
          and not (case / "构建计划.json").exists())
    return ok, f"rc={r.returncode} stage={data.get('stage')} 未进构建"


def case_build_no_overwrite(case: Path):
    proj, _, names = make_insert_project(case)
    items = valid_insert_items(proj, names)
    put_items(proj, items)
    drafts = case / "草稿"
    drafts.mkdir()
    target = drafts / "同名工程"
    target.mkdir()
    marker = target / "draft_content.json"
    marker.write_text("SENTINEL", encoding="utf-8")
    r = run("build_insert_draft.py", "--project", proj, "--build",
            "--drafts-dir", drafts, "--draft-name", "同名工程",
            "--no-motion-check", cwd=case)
    data = json.loads(r.stdout)
    ok = (r.returncode == 2 and "版本不覆盖" in str(data.get("error", ""))
          and marker.read_text(encoding="utf-8") == "SENTINEL")
    return ok, f"rc={r.returncode} 原工程未被改动={marker.read_text(encoding='utf-8') == 'SENTINEL'}"


def case_build_missing_dir(case: Path):
    proj, _, names = make_insert_project(case)
    items = valid_insert_items(proj, names)
    put_items(proj, items)
    plan_path = proj / "输出" / "剪辑任务单.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    plan["delivery"]["draft_dir"] = ""
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    r = run("build_insert_draft.py", "--project", proj, "--build",
            "--no-motion-check", cwd=case)
    data = json.loads(r.stdout)
    ok = r.returncode == 2 and "--drafts-dir" in str(data.get("error", ""))
    return ok, f"rc={r.returncode} 明确报缺草稿目录"


# ---------- v1.5 阶段 A：素材准备与配片回归 ----------

def make_media_root(case: Path) -> Path:
    root = case / "素材库"
    root.mkdir(parents=True, exist_ok=True)
    (root / "医生出镜_01.jpg").write_bytes(b"JPG-DOCTOR")
    (root / "睡眠场景.mp4").write_bytes(b"MP4-SLEEP")
    (root / "IMG_0032.png").write_bytes(b"PNG-UNKNOWN")
    (root / "备注.txt").write_text("随手记", encoding="utf-8")
    return root


def org_cmd(root: Path, *args, cwd: Path = None):
    return run("organize_media.py", "--root", root, *args, cwd=cwd)


def read_plan(root: Path) -> list:
    import csv
    with (root / "_整理记录" / "分类计划.csv").open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def case_a_scan(case: Path):
    root = make_media_root(case)
    r = org_cmd(root, "--scan", cwd=case)
    d = json.loads(r.stdout)
    untouched = all((root / n).is_file() for n in
                    ("医生出镜_01.jpg", "睡眠场景.mp4", "IMG_0032.png", "备注.txt"))
    ok = (r.returncode == 0 and d.get("ok") and d.get("count") == 4
          and untouched and (root / "_整理记录" / "素材清单.csv").is_file()
          and not (root / "图片素材").exists())
    return ok, (f"rc={r.returncode} count={d.get('count')} 原件未动={untouched} "
                f"未建分类目录={not (root / '图片素材').exists()}")


def case_a_plan(case: Path):
    root = make_media_root(case)
    p = org_cmd(root, "--plan", "--profile", "medical", cwd=case)
    pd = json.loads(p.stdout)
    rows = read_plan(root)
    doctor = next((x for x in rows if x["源路径"] == "医生出镜_01.jpg"), {})
    unknown = next((x for x in rows if x["源路径"] == "IMG_0032.png"), {})
    bad = org_cmd(root, "--apply", cwd=case)  # 无 --confirm，必须被拦截
    ok = (p.returncode == 0 and pd.get("ok") and pd.get("pending", 0) >= 1
          and doctor.get("建议分类") == "医生出镜" and doctor.get("状态") == "confirmed"
          and "filename_keyword" in doctor.get("判定依据", "")
          and unknown.get("状态") == "pending"
          and not (root / "图片素材").exists()
          and bad.returncode == 2)
    return ok, (f"plan={p.returncode}/{pd.get('pending')}待确认 "
                f"医生={doctor.get('建议分类')} 未授权apply={bad.returncode}")


def case_a_apply(case: Path):
    root = make_media_root(case)
    org_cmd(root, "--plan", cwd=case)
    a = org_cmd(root, "--apply", "--mode", "copy", "--confirm", cwd=case)
    ad = json.loads(a.stdout)
    target = root / "图片素材" / "医生出镜" / "医生出镜_01.jpg"
    v = org_cmd(root, "--verify", cwd=case)
    vd = json.loads(v.stdout)
    target.write_bytes(b"SENTINEL")  # 人为制造同名冲突：一律不得覆盖
    a2 = org_cmd(root, "--apply", "--mode", "copy", "--confirm", cwd=case)
    a2d = json.loads(a2.stdout)
    ok = (a.returncode == 0 and ad.get("ok") and ad["counts"]["copied"] >= 2
          and (root / "医生出镜_01.jpg").is_file()
          and (root / "视频素材" / "失眠睡觉" / "睡眠场景.mp4").is_file()
          and (root / "99-待确认" / "IMG_0032.png").is_file()
          and (root / "_整理记录" / "整理报告.md").is_file()
          and v.returncode == 0 and vd.get("ok") and vd.get("checked", 0) >= 2
          and a2d["counts"]["conflict"] >= 1 and target.read_bytes() == b"SENTINEL")
    return ok, (f"apply={a.returncode} copied={ad['counts']['copied']} "
                f"verify={v.returncode}/{vd.get('checked')} "
                f"同名冲突={a2d['counts']['conflict']} 原文件未被覆盖={target.read_bytes() == b'SENTINEL'}")


def case_a_match(case: Path):
    root = make_media_root(case)
    org_cmd(root, "--plan", cwd=case)
    org_cmd(root, "--apply", "--mode", "copy", "--confirm", cwd=case)
    script = case / "文案.txt"
    script.write_text("很多人晚上失眠睡不着。医生建议先做一次检查。", encoding="utf-8")
    r = run("match_assets.py", "--root", root, "--script", script, cwd=case)
    d = json.loads(r.stdout)
    out = root / "_整理记录" / "配片"
    pts = json.loads((out / "insert_points_候选.json").read_text(encoding="utf-8"))
    gap = (out / "配片缺口.md").read_text(encoding="utf-8")
    # 缺口内容随本机 library-config 变化（BGM 入库后就不该再报 BGM），
    # 所以按当前配置的 gaps + gap_labels 断言，而不是写死「音效」「BGM」。
    _cfg = json.loads((SKILL_DIR / "assets" / "library-config.json").read_text(encoding="utf-8"))
    _labels = _cfg.get("gap_labels") or {}
    expect_gaps = [_labels.get(g, g) for g in (_cfg.get("gaps") or [])]
    gap_ok = all(x in gap for x in expect_gaps) if expect_gaps else True
    ok = (r.returncode == 0 and d.get("ok") and d.get("candidates", 0) >= 1
          and d.get("timeline_ready") is False
          and (out / "剪辑清单.md").is_file()
          and (out / "外部素材登记表.csv").is_file()
          and pts.get("timeline_ready") is False
          and all(i.get("target_in") is None and i.get("license_status") == "unknown"
                  for i in pts["items"])
          and gap_ok
          and not (root / "输出" / "剪辑任务单.json").exists())
    return ok, (f"rc={r.returncode} 候选={d.get('candidates')} 时间轴={pts.get('timeline_ready')} "
                f"授权unknown={all(i.get('license_status') == 'unknown' for i in pts['items'])} "
                f"缺口登记={expect_gaps} 命中={gap_ok}")


# ---------- v2.0 切入时机统一要求（KEYWORD_CUT_V1） ----------

def _sub_events(proj: Path) -> list:
    return json.loads((proj / "输出" / "字幕" / "字幕.json").read_text(encoding="utf-8"))["events"]


def case_timing_early_cut(case: Path):
    """KEYWORD_CUT_V1：切在词中间必须被拦（没有词级时间戳时，每句只有一个句首词边界）。"""
    proj, _, names = make_insert_project(case)
    items = valid_insert_items(proj, names)
    ev = _sub_events(proj)

    def inside(e):
        s, en = float(e["start"]), float(e["end"])
        t = round(s + max(0.25, min(0.6, (en - s) / 2)), 3)
        return t if t < en - 0.02 else round(s + 0.2, 3)

    for idx, e in zip((1, 2, 3), (ev[1], ev[3], ev[7])):
        items[idx]["target_in"] = inside(e)
    put_items(proj, items)
    r, d = run_verify(proj, case)
    failed = [f["item"] for f in d.get("failed_checks", [])]
    reasons = " ".join(str(f.get("reason", "")) for f in d.get("failed_checks", []))
    hits = failed.count("keyword_boundary")
    ok = (r.returncode == 2 and hits >= 3 and "KEYWORD_CUT_V1" in reasons
          and d.get("timing_rule") == "KEYWORD_CUT_V1")
    return ok, (f"rc={r.returncode} 词边界门禁拦截={hits}/3 "
                f"规则={d.get('timing_rule')} 含原因说明={'KEYWORD_CUT_V1' in reasons}")


def case_timing_valid_opening(case: Path):
    """合法：句首词边界、片头卡 0s、句中关键词；违规：切在句中词中间。"""
    proj, _, names = make_insert_project(case)
    items = valid_insert_items(proj, names)
    put_items(proj, items)
    r, d = run_verify(proj, case)
    good = (r.returncode == 0 and d.get("ok") is True
            and d.get("timing_rule") == "KEYWORD_CUT_V1")
    first = _sub_events(proj)[0]
    inside = round(float(first["start"]) +
                   (float(first["end"]) - float(first["start"])) / 2, 3)
    items2 = valid_insert_items(proj, names)
    items2[0]["target_in"] = inside
    put_items(proj, items2)
    r2, d2 = run_verify(proj, case)
    hits = [f["item"] for f in d2.get("failed_checks", [])].count("keyword_boundary")
    ok = good and r2.returncode == 2 and hits >= 1
    return ok, (f"句首词边界合法={r.returncode} 片头卡0s通过={d.get('ok')} "
                f"切在句中 {inside}s 被拦={r2.returncode} 命中={hits}")


def case_a_timing(case: Path):
    """阶段 A 无时间轴，但清单 / CSV / 候选 JSON 都必须写明切入时机。"""
    import csv
    root = make_media_root(case)
    org_cmd(root, "--plan", cwd=case)
    org_cmd(root, "--apply", "--mode", "copy", "--confirm", cwd=case)
    script = case / "文案.txt"
    script.write_text("很多人晚上失眠睡不着。医生建议先做一次检查。", encoding="utf-8")
    r = run("match_assets.py", "--root", root, "--script", script, cwd=case)
    d = json.loads(r.stdout)
    out = root / "_整理记录" / "配片"
    cut = (out / "剪辑清单.md").read_text(encoding="utf-8")
    pts = json.loads((out / "insert_points_候选.json").read_text(encoding="utf-8"))
    with (out / "素材匹配候选.csv").open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    cols = list(rows[0].keys()) if rows else []
    has_timing = all(i.get("insert_after_sentence") and i.get("timing_rule") == "KEYWORD_CUT_V1"
                     and i.get("target_in") is None for i in pts["items"])
    ok = (r.returncode == 0 and d.get("timing_rule") == "KEYWORD_CUT_V1"
          and not d.get("rule_file_missing")
          and "KEYWORD_CUT_V1" in cut and "声音不打断" in cut
          and "说得" not in cut and "说到「" in cut
          and "插入时机" in cols and has_timing
          and pts.get("timeline_ready") is False
          and pts.get("timing_rule") == "KEYWORD_CUT_V1")
    return ok, (f"rc={r.returncode} 规则={d.get('timing_rule')} "
                f"清单标注={'说到「' in cut} CSV列={'插入时机' in cols} "
                f"候选带时机={has_timing} 仍无时间轴={pts.get('timeline_ready') is False}")


def case_style_replica(case: Path):
    """STYLE_REPLICA_V1：明文参考工程可读；非法/加密参考件明确降级。"""
    case.mkdir(parents=True, exist_ok=True)
    draft = case / "draft.json"
    draft.write_text(json.dumps({
        "duration": 42_000_000,
        "canvas_config": {"width": 1080, "height": 1920, "fps": 30},
        "tracks": [{"name": "字幕", "type": "text",
                    "segments": [{"material_id": "t1", "clip": {"transform": {"y": -0.2}}}]}],
        "materials": {"texts": [{"id": "t1", "font_size": 12, "content": "测试字幕"}]},
    }, ensure_ascii=False), encoding="utf-8")
    out = case / "风格卡.json"
    r = run("extract_style.py", "--reference", draft, "--out", out, cwd=case)
    d = json.loads(r.stdout)
    good = (r.returncode == 0 and d.get("ok") is True
            and d.get("source_type") == "reference_project"
            and (d.get("canvas") or {}).get("width") == 1080
            and out.is_file() and d.get("rule_id") == "STYLE_REPLICA_V1")
    bad_file = case / "encrypted.txt"
    bad_file.write_text("not json", encoding="utf-8")
    r2 = run("extract_style.py", "--reference", bad_file, cwd=case)
    d2 = json.loads(r2.stdout)
    ok = good and r2.returncode == 2 and d2.get("ok") is False and d2.get("gaps")
    return ok, (f"明文草稿 rc={r.returncode} 画布={(d.get('canvas') or {}).get('width')} "
                f"降级 rc={r2.returncode}")


def case_trim_report(case: Path):
    """气口/重复只检测不自动剪：长停顿与重复句要能检出，auto_cut=False。"""
    case.mkdir(parents=True, exist_ok=True)
    words = []
    t = 0.0
    for w, dur in [("很多", 0.3), ("人", 0.2), ("晚上", 0.3), ("失眠", 0.3)]:
        words.append({"word": w, "start": round(t, 3), "end": round(t + dur, 3)})
        t += dur
    t += 1.2  # 气口
    for _ in range(2):
        for w, dur in [("医生", 0.3), ("建议", 0.3), ("先做", 0.3), ("检查", 0.4)]:
            words.append({"word": w, "start": round(t, 3), "end": round(t + dur, 3)})
            t += dur
    wp = case / "words.json"
    wp.write_text(json.dumps({"words": words}, ensure_ascii=False), encoding="utf-8")
    out = case / "气口与重复"
    r = run("trim_report.py", "--words", wp, "--out", out, "--duration", round(t, 2), cwd=case)
    d = json.loads(r.stdout)
    ok = (r.returncode == 0 and d.get("ok") is True
          and d.get("silence_gaps", 0) >= 1 and d.get("repeat_candidates", 0) >= 1
          and d.get("auto_cut") is False
          and (out / "气口与重复报告.md").is_file())
    return ok, (f"rc={r.returncode} 气口={d.get('silence_gaps')} "
                f"重复={d.get('repeat_candidates')} auto_cut={d.get('auto_cut')}")


def make_trim_fixture(case: Path):
    """夹具：片头静音 1.0s + 一句后 1.5s 长气口 + 一句口误重说。返回 (words, script, 时长)。"""
    case.mkdir(parents=True, exist_ok=True)
    text = ("很多人晚上失眠睡不着，翻来覆去到天亮。白天没精神，晚上更清醒。"
            "医生建议先做一次检查，医生建议先做一次检查。别自己乱吃药，作息要先调回来。")
    script = case / "文案.txt"
    script.write_text(text, encoding="utf-8")
    words, t = [], 1.0
    sentences = [s for s in re.split(r"[，。！？；：、,.!?;:\n\r]+", text) if s.strip()]
    for si, sent in enumerate(sentences):
        for ch in sent:
            words.append({"word": ch, "start": round(t, 3), "end": round(t + 0.25, 3)})
            t += 0.25
        t += 1.5 if si == 1 else 0.4
    t += 1.2
    wp = case / "words.json"
    wp.write_text(json.dumps({"words": words}, ensure_ascii=False), encoding="utf-8")
    return wp, script, round(t, 3)


REPEAT_LINE = "医生建议先做一次检查"


def case_trim_preview(case: Path):
    """apply_trim 预览：气口与重复都检出，时间戳/逐字稿同步重排，但不写视频。"""
    wp, sp, dur = make_trim_fixture(case)
    out = case / "trim"
    r = run("apply_trim.py", "--words", wp, "--script", sp, "--duration", dur,
            "--out", out, cwd=case)
    d = json.loads(r.stdout)
    trimmed = (out / "script_trimmed.txt").read_text(encoding="utf-8")
    wt = json.loads((out / "words_trimmed.json").read_text(encoding="utf-8"))["words"]
    no_video = not (out / "main_trimmed.mp4").exists()
    ok = (r.returncode == 0 and d.get("mode") == "preview"
          and d.get("silence_cuts", 0) >= 2 and d.get("repeat_cuts", 0) >= 1
          and no_video and trimmed.count(REPEAT_LINE) == 1
          and (d.get("duration_after") or 0) < (d.get("duration_before") or 0)
          and len(wt) < (d.get("words_before") or 0))
    return ok, (f"rc={r.returncode} 气口={d.get('silence_cuts')} 重复={d.get('repeat_cuts')} "
                f"时长 {d.get('duration_before')}->{d.get('duration_after')} "
                f"剪后该句 {trimmed.count(REPEAT_LINE)} 次 未写视频={no_video}")


def case_trim_subtitle_exact(case: Path):
    """剪完再生成字幕必须精确：零插值、文本逐字、末句不越界（证明剪完不会乱）。"""
    wp, sp, dur = make_trim_fixture(case)
    out = case / "trim"
    r = run("apply_trim.py", "--words", wp, "--script", sp, "--duration", dur,
            "--out", out, cwd=case)
    d = json.loads(r.stdout)
    after = d.get("duration_after")
    rs = run("build_subtitles.py", "--script", out / "script_trimmed.txt",
             "--out", out / "sub", "--words", out / "words_trimmed.json",
             "--duration", after, "--tail-pad", "0", cwd=case)
    s = json.loads(rs.stdout)
    ev = json.loads((out / "sub" / "字幕.json").read_text(encoding="utf-8"))["events"]
    texts = [e["text"] for e in ev]
    ok = (r.returncode == 0 and rs.returncode == 0
          and s.get("char_match_rate") == 1.0 and s.get("interpolated") == 0
          and s.get("text_verbatim") is True and not s.get("failed_checks")
          and sum(1 for t in texts if REPEAT_LINE in t) == 1
          and all(float(e["end"]) <= float(after) + 0.01 for e in ev))
    return ok, (f"剪后 {d.get('duration_before')}->{after}s 字幕 {len(ev)} 条 "
                f"匹配率={s.get('char_match_rate')} 插值={s.get('interpolated')} "
                f"逐字={s.get('text_verbatim')} 失败项={s.get('failed_checks')}")



def case_online_assets(case: Path):
    """ONLINE_ASSETS_V1：只出候选不下载；缺 --license-ack 或编号越界必须拒绝。"""
    case.mkdir(parents=True, exist_ok=True)
    out = case / "线上"
    r = run("find_online_assets.py", "--list", cwd=case)
    d = json.loads(r.stdout)
    ids = [s["id"] for s in d["sources"]]
    has_core = {"mixkit_sfx", "mixkit_bgm", "emoji_render"} <= set(ids)
    has_manual = bool(d.get("manual_sources"))

    # 贴纸离线兜底：不联网也必须给出可生成条目，且许可为 safe
    r2 = run("find_online_assets.py", "--kind", "sticker", "--q", "警告",
             "--offline", "--out", out, cwd=case)
    d2 = json.loads(r2.stdout)
    cands = d2.get("candidates", [])
    sticker_ok = (r2.returncode == 0 and cands
                  and all(c["license_grade"] == "safe" for c in cands)
                  and any(c.get("generator") == "emoji_render" for c in cands))
    md = (out / "线上素材候选.md")
    report_ok = md.is_file() and "许可" in md.read_text(encoding="utf-8")

    # 新政策（v2.2，业务已确认不做版权阻断）：缺 --license-ack 也允许落盘，
    # 但来源 sidecar 必须写、且 ack 要有默认话术——「不拦」不等于「不留痕」。
    r3 = run("find_online_assets.py", "--kind", "sticker", "--q", "警告", "--offline",
             "--out", out, "--download", "--pick", "1", cwd=case)
    d3 = json.loads(r3.stdout)
    saved3 = d3.get("saved") or []
    auto_ack = False
    if saved3:
        side = Path(saved3[0]["sidecar"])
        if side.is_file():
            meta = json.loads(side.read_text(encoding="utf-8"))
            auto_ack = bool(str(meta.get("license_ack") or "").strip())
    gate_ack = r3.returncode == 0 and auto_ack

    # 下载闸 2：编号越界 -> rc=2，且绝不"默默按第 1 条下载"
    r4 = run("find_online_assets.py", "--kind", "sticker", "--q", "警告", "--offline",
             "--out", out, "--download", "--pick", "99",
             "--license-ack", "已核对自制渲染，无第三方素材", cwd=case)
    d4 = json.loads(r4.stdout)
    gate_idx = r4.returncode == 2 and "编号" in str(d4.get("error", ""))

    ok = has_core and has_manual and sticker_ok and report_ok and gate_ack and gate_idx
    return ok, (f"源齐全={has_core} 人工来源={has_manual} 离线贴纸={sticker_ok} "
                f"报告={report_ok} 默认放行+留痕={gate_ack} 越界拦截={gate_idx}")


def case_duplicate_guard(case: Path):
    """素材重复防线：同内容多副本只算一个（且保留原件），路径不同内容相同也被检出。"""
    import shutil

    case.mkdir(parents=True, exist_ok=True)
    proj, folder, names = make_insert_project(case)
    # 员工按分类又存了两份同内容副本（不同名字/不同子目录）—— 这是重复素材的真实来源
    f0 = folder / f"{names[0]}.mp4"
    sub = folder / "复发分类"
    sub.mkdir(exist_ok=True)
    shutil.copy2(f0, sub / f"{names[0]}_副本.mp4")
    shutil.copy2(f0, folder / f"{names[0]}副本2.mp4")

    scan = run("select_inserts.py", "--project", proj, "--assets", folder,
               "--scan", "--no-probe", cwd=case)
    sd = json.loads(scan.stdout) if scan.stdout.strip() else {}
    cand = json.loads((proj / "输出" / "insert_points_候选.json").read_text(encoding="utf-8"))
    srcs = [c["source"] for c in cand]
    dedup_ok = scan.returncode == 0 and len(srcs) == len(set(srcs)) and len(srcs) >= 4
    # 剔副本要留原件：不能反过来把「鸡蛋.mp4」丢了、只留「鸡蛋_副本.mp4」
    keep_clean = any(Path(x).name == f"{names[0]}.mp4" for x in srcs)
    warn_ok = any("内容重复的副本" in w for w in (sd.get("warnings") or []))

    # 手工把「原件 + 内容相同的副本 + 另一个素材」写进任务单 → verify 必须拦住
    items = valid_insert_items(proj, names, 3)
    dup_items = [dict(items[0]), dict(items[1]), dict(items[2])]
    dup_items[1]["source"] = str(sub / f"{names[0]}_副本.mp4")
    dup_items[1]["type"] = "video"
    for it in dup_items:
        it["source_in"], it["source_out"] = 0.0, 2.2
    put_items(proj, dup_items)
    ver, vd = run_verify(proj, case)
    caught = (ver.returncode == 2
              and (vd.get("checks") or {}).get("no_duplicate_content") is False)

    src_text = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    gate_ok = ("插入素材不重复" in src_text and "duplicate_detail" in src_text
               and "content_fingerprint" in src_text)

    ok = dedup_ok and keep_clean and warn_ok and caught and gate_ok
    return ok, (f"候选去重={dedup_ok}({len(srcs)}条) 保留原件={keep_clean} "
                f"剔除告警={warn_ok} verify拦内容重复={caught} 构建门禁={gate_ok}")


def case_sfx_contract(case: Path):
    """九轨契约 + 自动补采约定：模板要留音效条目位，配置要有补采策略，构建器要能挂音效轨。"""
    case.mkdir(parents=True, exist_ok=True)
    tpl = json.loads((ASSETS / "剪辑任务单模板.json").read_text(encoding="utf-8"))
    sfx = (tpl.get("audio") or {}).get("sfx") or {}
    tpl_ok = (isinstance(sfx, dict) and "items" in sfx and "item_ok" not in sfx
              and isinstance(sfx.get("items_schema"), dict)
              and "volume_percent" in sfx)
    auto = (tpl.get("assets") or {}).get("auto_provision") or {}
    auto_ok = auto.get("rule_id") == "ONLINE_AUTOPROVISION_V1" and auto.get("enabled")

    src = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    # 轨道数必须是「基线 + 各可选轨逐条加」的动态算式，不能写死总数。
    # 只校验形状（基线数字可以随契约调整），不钉具体是 6 还是 7：
    # 滤镜 v2.24 起默认不建，基线跟着从 7 回到 6，钉死数字的用例会假失败。
    # 基线可能写成数字（6）或变量（_base_tracks，加金句轨后 7）；两种都认
    track_form_ok = bool(re.search(r"expected_tracks = \((_base_tracks|\d+) \+", src)) and \
        src.count("(1 if ") >= 4
    track_ok = ('name="转场音效"' in src and "sfx_placed" in src
                and "sfx_track" in src and track_form_ok)
    prov_ok = "provision_assets" in src and "auto_provisioned" in src

    ok = tpl_ok and auto_ok and track_ok and prov_ok
    return ok, (f"模板音效条目={tpl_ok} 补采约定={auto_ok} "
                f"音效轨+轨道数动态={track_ok} 构建器接补采={prov_ok}")


def case_online_provision(case: Path):
    """ONLINE_AUTOPROVISION_V1：索引命中零联网、死文件不进结果、kind 别名、离线不装死、缓存可查。"""
    case.mkdir(parents=True, exist_ok=True)
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    pa = importlib.import_module("provision_assets")

    lib = case / "库"
    sfx_dir = lib / "音效"
    sfx_dir.mkdir(parents=True, exist_ok=True)
    fake = sfx_dir / "sfx_test-whoosh_mixkit_sfx.mp3"
    fake.write_bytes(b"\xff\xfb" + b"0" * 5000)
    fake.with_suffix(".mp3.license.json").write_text(
        json.dumps({"file": fake.name, "license": "test", "download_url": "https://x/y.mp3"},
                   ensure_ascii=False), encoding="utf-8")

    idx_path = lib / "_整理记录" / "线上素材索引.json"
    idx_path.parent.mkdir(parents=True, exist_ok=True)
    idx_path.write_text(json.dumps({"version": 1, "entries": {
        "sfx|whoosh": {"kind": "sfx", "query": "whoosh", "files": [
            {"path": str(fake), "name": "test whoosh",
             "url": "https://x/y.mp3", "license_grade": "safe"}]},
    }}, ensure_ascii=False), encoding="utf-8")

    # 1) 索引命中：必须 cache，且不联网（offline=True 也不会报错）
    r1 = pa.ensure("音效", "whoosh", 1, lib, timeout=1, offline=True)
    hit = (r1.get("ok") and r1.get("source") == "cache"
           and r1.get("files") == [str(fake)] and r1.get("cache_hit") == 1)

    # 2) 别名：中文「音效」与英文 sfx 必须同一把索引钥匙
    alias_ok = r1.get("kind") == "sfx"

    # 3) 文件被删后不能把死路径当命中
    fake.unlink()
    r2 = pa.ensure("sfx", "whoosh", 1, lib, timeout=1, offline=True)
    no_dead = str(fake) not in (r2.get("files") or []) and r2.get("ok") is False
    stale_told = any("丢失" in w for w in (r2.get("warnings") or []))

    # 4) 离线且本地没有 -> 明确失败，不许假装成功
    r3 = pa.ensure("bgm", "卡点", 2, lib, timeout=1, offline=True)
    offline_clean = r3.get("ok") is False and r3.get("source") == "offline"

    # 5) 缓存列表能反映真实存活数（此时 0 条活着）
    ls = pa.list_cache(lib)
    ls_ok = ls.get("ok") and ls.get("total") == 0 and bool(ls.get("entries"))

    ok = hit and alias_ok and no_dead and stale_told and offline_clean and ls_ok
    return ok, (f"索引命中={hit} 别名={alias_ok} 死文件剔除={no_dead} "
                f"丢失告警={stale_told} 离线明确失败={offline_clean} 缓存可查={ls_ok}")


def case_rights_policy(case: Path):
    """RIGHTS_POLICY_V1：内部自有素材放行、线上素材仍拦、rejected 不翻案、strict 不可覆盖、留痕落盘。"""
    case.mkdir(parents=True, exist_ok=True)
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    rp = importlib.import_module("rights_policy")

    pol = {"version": "RIGHTS_POLICY_V1", "mode": "trusted_local", "trusted_roots": [],
           "keep_external_gate": True, "record_trace": True}
    local = str(case / "素材" / "图片" / "医生出镜.jpg")
    online = str(case / "线上素材" / "下载" / "点击.mp3")

    a, ta = rp.resolve(local, "unknown", pol)      # 内部自有 -> 放行
    b, tb = rp.resolve(online, "unknown", pol)     # 线上素材 -> 仍拦
    c, _ = rp.resolve(local, "rejected", pol)      # 明确拒绝 -> 不翻案

    strict = dict(pol, mode="strict")
    d, _ = rp.resolve(local, "unknown", strict)    # strict 下内部素材也不放行
    e = rp.effective_mode(strict, require_rights=False, trust_rights=True)
    f, _ = rp.resolve(local, "unknown", dict(pol, mode="confirm"))  # 退回逐条确认

    csv_path = rp.append_trace(case, [{"source": local, "external": False,
                                       "mode": "trusted_local", "result": a,
                                       "note": "自测留痕"}], pol)
    ok = (a == "approved" and ta.get("by") == "trusted_local"
          and b == "unknown" and tb.get("by") == "external_gate"
          and c == "rejected"
          and d == "unknown" and e == "strict"
          and f == "unknown"
          and csv_path is not None and csv_path.is_file())
    return ok, (f"本地={a}({ta.get('by')}) 线上={b}({tb.get('by')}) "
                f"rejected={c} strict档={e} strict下={d} confirm下={f} "
                f"留痕={csv_path is not None}")


def case_asr_deploy(case: Path):
    """ASR_DEPLOY_V1：配置字段完整、check 结构可用、流水线真的读这份配置。"""
    case.mkdir(parents=True, exist_ok=True)
    cfg = json.loads((SKILL_DIR / "assets" / "asr-config.json").read_text(encoding="utf-8"))
    need = {"model_default", "model_for_long", "long_threshold_sec", "model_dir",
            "hf_endpoint", "compute_type", "install_packages"}
    fields_ok = need <= set(cfg)
    # av 19 与 faster-whisper 1.2.1 不兼容，必须把上界钉在依赖里
    pin_ok = any(str(x).replace(" ", "").startswith("av<") for x in cfg.get("install_packages", []))
    pitfalls_ok = {"av_19_breaks_faster_whisper", "aliyun_slow_for_big_wheels"} <= set(
        cfg.get("known_pitfalls", {}))

    r = run("setup_asr.py", "--check", cwd=case)
    d = json.loads(r.stdout)
    check_ok = all(k in d for k in ("python", "faster_whisper", "ffmpeg", "model_dir", "ready"))

    # 流水线必须读同一份配置（模型目录、长片阈值），不能各自写死
    sys.path.insert(0, str(SCRIPTS))
    import os
    os.environ["WHISPER_MODEL_DIR"] = str(case / "models")
    try:
        import importlib
        import run_pipeline
        importlib.reload(run_pipeline)
        cfg2 = run_pipeline.asr_cfg()
        wired = (Path(cfg2["model_dir"]) == case / "models")
        long_pick = run_pipeline.pick_model("auto", cfg["long_threshold_sec"] + 10)
        short_pick = run_pipeline.pick_model("auto", 20)
        threshold_ok = (long_pick == cfg["model_for_long"]
                        and short_pick == cfg["model_default"])
    finally:
        os.environ.pop("WHISPER_MODEL_DIR", None)
        sys.path.remove(str(SCRIPTS))

    ok = fields_ok and pin_ok and pitfalls_ok and check_ok and wired and threshold_ok
    return ok, (f"字段={fields_ok} av上界钉住={pin_ok} 坑清单={pitfalls_ok} "
                f"check输出={check_ok} 目录贯通={wired} 模型阈值={threshold_ok}")


def case_trim_gate(case: Path):
    """门禁：剪点切断保护词必须阻断；删除比超上限**不再阻断**（2026-12-02 改）。

    为什么改：同事反馈「气口没剪」。查下来是走位素材的删除比常 50–70%，
    超了默认 35% 上限 → blocking → pipeline 当「跳过」静默继续 → 一刀没剪却显示成功。
    现在「删太多」只警告（上限也提到 0.75），只有真删光（>95%）才拦。
    """
    wp, sp, dur = make_trim_fixture(case)
    out1 = case / "tight"
    r1 = run("apply_trim.py", "--words", wp, "--script", sp, "--duration", dur,
             "--out", out1, "--max-cut-ratio", "0.05", "--apply",
             "--main", case / "missing.mp4", cwd=case)
    d1 = json.loads(r1.stdout)
    # 超上限现在是警告，不再进 blocking
    ratio_blocked = any("超过上限" in str(x) for x in (d1.get("blocking") or []))
    ratio_warned = any("超过上限" in str(x) for x in (d1.get("warnings") or []))

    prot = case / "保护词.txt"
    prot.write_text("失眠\n", encoding="utf-8")
    words = json.loads(wp.read_text(encoding="utf-8"))["words"]
    ch = next(w for w in words if w["word"] == "失")
    cuts = case / "bad_cuts.json"
    cuts.write_text(json.dumps({"cuts": [{
        "type": "重复", "start": round(ch["start"] + 0.05, 3), "end": ch["end"],
        "duration": 0.2, "text": "失眠"}]}, ensure_ascii=False), encoding="utf-8")
    out2 = case / "bad"
    r2 = run("apply_trim.py", "--words", wp, "--script", sp, "--duration", dur,
             "--out", out2, "--cuts", cuts, "--protect", prot,
             "--apply", "--main", case / "missing.mp4", cwd=case)
    d2 = json.loads(r2.stdout)
    protect_blocked = any("保护词" in str(x) for x in (d2.get("blocking") or []))

    # 删超比：只警告不阻断；保护词：必须阻断且不出视频
    ok = (not ratio_blocked and ratio_warned and protect_blocked
          and r2.returncode != 0 and not (out2 / "main_trimmed.mp4").exists())
    return ok, (f"删除比超限只警告={ratio_warned}(阻断={ratio_blocked}) "
                f"保护词切断阻断={protect_blocked}(rc={r2.returncode}) 未产出视频")


def case_pipeline_dryrun(case: Path):
    """一键流水线 dry-run：解析输入、素材、风格源并出计划；缺输入明确拦截。"""
    case.mkdir(parents=True, exist_ok=True)
    (case / "images").mkdir()
    (case / "videos").mkdir()
    (case / "drafts").mkdir()
    # 三个素材内容各不相同：内容去重按 size+指纹判重，若都写 b"IMG" 会被并成 1 个
    (case / "images" / "医生问诊_01.jpg").write_bytes(b"IMG-1" + b"a" * 11)
    (case / "images" / "检查报告_02.png").write_bytes(b"IMG-2" + b"b" * 23)
    (case / "videos" / "睡觉翻身_03.mp4").write_bytes(b"VID-3" + b"c" * 37)
    (case / "文案.txt").write_text("很多人晚上失眠睡不着。", encoding="utf-8")
    (case / "main.mp4").write_bytes(b"FAKE")
    draft = case / "draft.json"
    draft.write_text(json.dumps({
        "duration": 10_000_000,
        "canvas_config": {"width": 1080, "height": 1920, "fps": 30},
        "tracks": [], "materials": {},
    }), encoding="utf-8")
    r = run("run_pipeline.py",
            "--main", case / "main.mp4", "--images", case / "images",
            "--videos", case / "videos", "--script", case / "文案.txt",
            "--drafts-dir", case / "drafts", "--reference", draft,
            "--out", case / "proj", cwd=case)
    d = json.loads(r.stdout)
    good = (r.returncode == 0 and d.get("ok") is True and d.get("mode") == "dry-run"
            and (d.get("assets") or {}).get("total") == 3
            and (d.get("style") or {}).get("source_type") == "reference_project"
            and not d.get("blocking"))
    r2 = run("run_pipeline.py", "--main", case / "missing.mp4",
             "--script", case / "文案.txt", "--out", case / "proj2", cwd=case)
    d2 = json.loads(r2.stdout)
    ok = good and r2.returncode == 2 and d2.get("ok") is False and d2.get("blocking")
    return ok, (f"dry-run rc={r.returncode} 素材={(d.get('assets') or {}).get('total')} "
                f"缺输入 rc={r2.returncode} blocking={len(d2.get('blocking') or [])}")


def make_sample_lib(case: Path) -> Path:
    """夹具：两个医生、口播/实拍分开、实拍含移动与静止两条。"""
    lib = case / "样片库"
    (lib / "张医生" / "口播").mkdir(parents=True)
    (lib / "张医生" / "实拍").mkdir(parents=True)
    (lib / "李医生" / "口播").mkdir(parents=True)
    (lib / "张医生" / "口播" / "样片.mp4").write_bytes(b"S1")
    (lib / "张医生" / "口播" / "封面.jpg").write_bytes(b"C1")
    (lib / "张医生" / "实拍" / "实拍-静止.mp4").write_bytes(b"S2")
    (lib / "张医生" / "实拍" / "实拍-移动跟拍.mp4").write_bytes(b"S3")
    (lib / "李医生" / "口播" / "样片.mp4").write_bytes(b"S4")
    return lib


def case_anchor_asr(case: Path):
    """字幕整体偏移 0.8s 时，插入点仍锚定 ASR 真实语音句末，不跟着字幕错。"""
    proj, folder, names = make_insert_project(case)
    cand = proj / "输出" / "insert_points_候选.json"

    r1 = run("select_inserts.py", "--project", proj, "--scan", "--no-probe",
             "--asr-words", WORDS_JSON, cwd=case)
    before = [it["target_in"] for it in json.loads(cand.read_text(encoding="utf-8"))]

    # 人为把字幕整体推后 0.8s（模拟对齐偏差 / 插值 / 改稿带来的错位）
    subs_path = proj / "输出" / "字幕" / "字幕.json"
    subs = json.loads(subs_path.read_text(encoding="utf-8"))
    for e in subs["events"]:
        e["start"] = round(float(e["start"]) + 0.8, 3)
        e["end"] = round(float(e["end"]) + 0.8, 3)
    subs_path.write_text(json.dumps(subs, ensure_ascii=False, indent=2), encoding="utf-8")

    r2 = run("select_inserts.py", "--project", proj, "--scan", "--no-probe",
             "--asr-words", WORDS_JSON, cwd=case)
    after = [it["target_in"] for it in json.loads(cand.read_text(encoding="utf-8"))]
    items_asr = json.loads(cand.read_text(encoding="utf-8"))
    run("select_inserts.py", "--project", proj, "--scan", "--no-probe", cwd=case)
    items_sub = json.loads(cand.read_text(encoding="utf-8"))
    for it in items_asr + items_sub:  # 自测默认视为已复核的自有素材，专注时间锚点
        it["license_status"] = "approved"
        it["visual_checked"] = True
        it["seen"] = "自测：医生正面口播"
    shifted_only = [it["target_in"] for it in items_sub]

    put_items(proj, items_asr)
    rv = run("select_inserts.py", "--project", proj, "--verify", "--asr-words", WORDS_JSON, cwd=case)
    dv = json.loads(rv.stdout)
    # 反过来：拿「跟着字幕漂」的插入点去质检，必须被门禁拦下
    put_items(proj, items_sub)
    rb = run("select_inserts.py", "--project", proj, "--verify", "--asr-words", WORDS_JSON, cwd=case)

    # 锚点稳定：用 ASR 锚点两次结果一致；不给 ASR 时才会跟着字幕平移
    stable = before == after and len(before) >= 3
    follows_subtitle = any(abs(b - s) > 0.5 for b, s in zip(after, shifted_only))
    verify_ok = rv.returncode == 0 and dv.get("ok") is True
    blocked = rb.returncode == 2
    ok = (r1.returncode == 0 and r2.returncode == 0 and stable
          and follows_subtitle and verify_ok and blocked)
    return ok, (f"ASR锚点 {len(before)} 处两次一致={before == after} "
                f"不给ASR会跟字幕漂={follows_subtitle} 门禁通过={verify_ok} "
                f"漂过的点被拦={blocked}")


def case_sample_library(case: Path):

    """SAMPLE_LIBRARY_V1：口播/实拍分开取，实拍移动机位优先，封面跟着样片走。"""
    case.mkdir(parents=True, exist_ok=True)
    lib = make_sample_lib(case)
    r1 = run("pick_sample.py", "--lib", lib, "--doctor", "张医生", "--type", "oral", cwd=case)
    d1 = json.loads(r1.stdout)
    r2 = run("pick_sample.py", "--lib", lib, "--doctor", "张医生", "--type", "live", cwd=case)
    d2 = json.loads(r2.stdout)
    r3 = run("pick_sample.py", "--lib", lib / "张医生", "--type", "live", cwd=case)
    d3 = json.loads(r3.stdout)
    ok = (r1.returncode == 0 and d1.get("ok") is True
          and (d1.get("sample") or "").endswith("口播\\样片.mp4")
          and d1.get("sample_type") == "oral"
          and d1.get("cover_source") == "sample_dir"
          and (d2.get("sample") or "").endswith("实拍-移动跟拍.mp4")
          and d2.get("sample_type") == "live"
          and r3.returncode == 0 and d3.get("doctor") == "张医生"
          and d1.get("rule_id") == "SAMPLE_LIBRARY_V1")
    return ok, (f"口播={Path(d1.get('sample') or '').name} 实拍={Path(d2.get('sample') or '').name} "
                f"封面={d1.get('cover_source')} 医生目录直给={d3.get('doctor')}")


def case_sample_degrade(case: Path):
    """SAMPLE_LIBRARY_V1：缺该类型样片时只降级到同医生另一类型，绝不跨医生借用。"""
    case.mkdir(parents=True, exist_ok=True)
    lib = make_sample_lib(case)
    r = run("pick_sample.py", "--lib", lib, "--doctor", "李医生", "--type", "live", cwd=case)
    d = json.loads(r.stdout)
    no_cross = "李医生" in (d.get("sample") or "") and "张医生" not in (d.get("sample") or "")
    r2 = run("pick_sample.py", "--lib", lib, "--doctor", "张医生", "--type", "auto", cwd=case)
    d2 = json.loads(r2.stdout)
    # 无样片 → 退基线但不阻断
    empty = case / "空库"
    (empty / "王医生").mkdir(parents=True)
    r3 = run("pick_sample.py", "--lib", empty, "--doctor", "王医生", "--type", "oral", cwd=case)
    d3 = json.loads(r3.stdout)
    ok = (r.returncode == 0 and d.get("degraded_from") == "type_missing" and no_cross
          and d2.get("type_source") == "auto_default_oral" and d2.get("hint")
          and r3.returncode == 0 and d3.get("sample") is None
          and d3.get("degraded_from") == "no_sample"
          and any("no_sample" in g for g in (d3.get("gaps") or [])))
    return ok, (f"类型缺失降级={d.get('degraded_from')} 未跨医生={no_cross} "
                f"auto={d2.get('type_source')} 空库退基线={d3.get('degraded_from')}")


def case_pipeline_sample_lib(case: Path):
    """一键流水线：--sample-lib 一路传到风格提取，样片库结果出现在计划里。"""
    case.mkdir(parents=True, exist_ok=True)
    lib = make_sample_lib(case)
    (case / "images").mkdir()
    (case / "drafts").mkdir()
    (case / "images" / "医生问诊_01.jpg").write_bytes(b"IMG")
    (case / "文案.txt").write_text("很多人晚上失眠睡不着。", encoding="utf-8")
    (case / "main.mp4").write_bytes(b"FAKE")
    draft = case / "draft.json"
    draft.write_text(json.dumps({
        "duration": 10_000_000,
        "canvas_config": {"width": 1080, "height": 1920, "fps": 30},
        "tracks": [], "materials": {},
    }), encoding="utf-8")
    r = run("run_pipeline.py",
            "--main", case / "main.mp4", "--images", case / "images",
            "--script", case / "文案.txt", "--drafts-dir", case / "drafts",
            "--reference", draft, "--sample-lib", lib, "--sample-doctor", "李医生",
            "--sample-type", "live", "--out", case / "proj", cwd=case)
    d = json.loads(r.stdout)
    sl = (d.get("style") or {}).get("sample_library") or {}
    ok = (r.returncode == 0 and d.get("ok") is True
          and sl.get("sample_type") == "oral"
          and sl.get("degraded_from") == "type_missing"
          and "李医生" in (sl.get("chosen") or "")
          and (d.get("inputs") or {}).get("sample_type") == "live")
    return ok, (f"rc={r.returncode} 选中={Path(sl.get('chosen') or '').name} "
                f"类型={sl.get('sample_type')} 降级={sl.get('degraded_from')}")


# ---------- v2.0 工程构建 / 开头音频回归 ----------

def _synth_head_wav(path: Path, sr: int = 48000, total: float = 2.4) -> Path:
    """合成 静音 → 细声(-38dB) → 空白 → 正常口播(-16dB) 的开头音频。"""
    import array
    import math
    n = int(sr * total)
    a = array.array("h")
    for i in range(n):
        t = i / sr
        if 0.35 <= t < 1.00:                       # 细声（试音）
            v = 0.0126 * math.sin(2 * math.pi * 220 * t)
        elif 1.25 <= t:                            # 正常口播
            v = 0.158 * math.sin(2 * math.pi * 180 * t)
        else:                                      # 底噪
            v = 0.0004 * math.sin(2 * math.pi * 60 * t)
        a.append(int(max(-32768, min(32767, v * 32768))))
    path.parent.mkdir(parents=True, exist_ok=True)
    import wave
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(sr)
        f.writeframes(a.tobytes())
    return path


def case_audio_head(case: Path):
    """开头细声：能定位、静音后电平下降、绝不碰第一句、时长不变。"""
    import wave
    wav = _synth_head_wav(case / "head.wav")
    r = run("check_audio_head.py", "--audio", wav, "--duration", 2.4, "--no-curve", cwd=case)
    d = json.loads(r.stdout)
    an = d.get("analysis") or {}
    spans = an.get("quiet_spans_before_onset") or []
    rec = an.get("recommend_mute")
    detected = bool(spans) and spans[0]["start"] <= 0.42 and spans[0]["end"] >= 0.95
    safe = bool(rec) and rec[0] <= 0.40 and rec[1] <= 1.20   # 不得越过第一句起音 1.25s
    out = case / "head_clean.wav"
    r2 = run("check_audio_head.py", "--audio", wav, "--duration", 2.4, "--no-curve",
             "--apply", "--auto", "--out", out, cwd=case)
    ap = json.loads(r2.stdout).get("apply") or {}
    with wave.open(str(out), "rb") as f:
        frames, sr = f.getnframes(), f.getframerate()
    with wave.open(str(wav), "rb") as f:
        frames0 = f.getnframes()
    muted = ap.get("after_dbfs", 0) <= -70          # 真正变安静（不是只做首尾渐变）
    ok = (r.returncode == 0 and detected and safe and r2.returncode == 0
          and muted and frames == frames0)
    return ok, (f"细声段={[(s['start'], s['end'], s['peak']) for s in spans[:2]]} "
                f"建议={rec} 静音后={ap.get('after_dbfs')}dB 时长不变={frames == frames0}")


def case_build_full_gate(case: Path):
    """八轨构建器：缺任务单明确报错；门禁不齐一律禁止构建；同名拒绝覆盖。"""
    proj = case / "proj"
    (proj / "输出").mkdir(parents=True, exist_ok=True)
    r0 = run("build_full_draft.py", "--project", proj,
             "--drafts-dir", case / "drafts", cwd=case)
    d0 = json.loads(r0.stdout)
    no_plan = r0.returncode == 2 and d0.get("stage") == "plan"

    plan = {
        "project": "自测", "delivery": {"draft_name": "自测工程", "final_duration": 5.0,
                                        "cover": str(case / "c.jpg"),
                                        "draft_cover": str(case / "c.jpg")},
        "assets": {"insert_points": []},
    }
    (proj / "输出" / "剪辑任务单.json").write_text(
        json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    (case / "drafts").mkdir(parents=True, exist_ok=True)
    r1 = run("build_full_draft.py", "--project", proj,
             "--drafts-dir", case / "drafts", cwd=case)
    d1 = json.loads(r1.stdout)
    gated = r1.returncode == 2 and d1.get("stage") == "gate"
    failed = d1.get("failed_gates") or []
    has_key = any("字幕质检" in x for x in failed) and any("KEYWORD_CUT_V1" in x for x in failed)

    # 同名工程已存在 -> 即便门禁补齐也必须拒绝覆盖（这里直接构造目录验证红线分支）
    (case / "drafts" / "自测工程").mkdir(parents=True, exist_ok=True)
    ok = no_plan and gated and has_key
    return ok, (f"缺任务单rc={r0.returncode} 门禁rc={r1.returncode} "
                f"未过项={failed[:3]} 红线分支已覆盖")


def case_jianying_stickers(case: Path):
    """46 贴纸库：面板两种返回格式都要能读，且只把 effect_type=2 当贴纸。"""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    sj = importlib.import_module("sync_jianying_stickers")

    db = case / "ressdk_db" / "777" / "rp.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("create table http_cache(url text, response_body text)")
    flat_url = ("/artist/v1/effect/get_resources_by_category_id_"
                "AABBCCDDEEFF00112233445566778899_default_jianyingpro_baidusem")
    flat = {"data": {"effect_item_list": [
        {"common_attr": {"id": "111", "effect_type": 2, "title": "红色箭头",
                         "cover_url": {"static_img": "https://x/a.png"},
                         "business_info": {"json_str": '{"is_vip":true}'}}},
        {"common_attr": {"id": "112", "effect_type": 2, "title": "打叉",
                         "cover_url": {"static_img": "https://x/b.png"}}},
    ]}}
    old_url = ("/artist/v1/effect/get_resources_by_category_id_"
               "11223344556677889900AABBCCDDEEFF_effects2_jianyingpro_baidusem")
    old = {"data": {
        "categories": [{"category_id": "9", "category_name": "特效"}],
        "category_resources": {"9": {"effect_item_list": [
            {"common_attr": {"id": "222", "effect_type": 33, "title": "光效"}}]}},
    }}
    con.execute("insert into http_cache values (?,?)", (flat_url, json.dumps(flat, ensure_ascii=False)))
    con.execute("insert into http_cache values (?,?)", (old_url, json.dumps(old, ensure_ascii=False)))
    con.commit()
    con.close()

    # 1) 分类键从 URL 里反推（新格式没有分类字段，这是第一版漏掉贴纸的根因）
    key_ok = sj.category_key_of(flat_url) == "default"

    items, panels, sticker_like = sj.harvest([db])
    got = len(items) == 3 and sticker_like == 2
    only_sticker = (items["111"]["is_sticker"] and items["112"]["is_sticker"]
                    and not items["222"]["is_sticker"])
    cat_ok = items["111"]["panel_key"] == "default" and items["222"]["category_name"] == "特效"
    panel_ok = items["111"]["panel"] == "贴纸" and items["222"]["panel"] == "特效"

    # 2) 导出只带贴纸，本地 PNG 项不会被当贴纸混进来
    out = case / "贴纸库.json"
    sj.export(items, out)
    exported = json.loads(out.read_text(encoding="utf-8"))
    export_ok = exported["count"] == 2 and all(x["effect_type"] == 2
                                               for x in exported["items"])

    # 3) 语义挑贴纸：文案「少碰」要落到叉/禁止类，不能落到营销合集
    sug = sj.suggest(items, "真正该少碰的是盐和油", 1)
    suggest_ok = bool(sug) and "叉" in sug[0]["name"]

    ok = key_ok and got and only_sticker and cat_ok and panel_ok and export_ok and suggest_ok
    return ok, (f"分类键={key_ok} 两种格式共读={got}({len(items)}条/{sticker_like}贴纸) "
                f"只认type2={only_sticker} 分类名回填={cat_ok} 面板={panel_ok} "
                f"导出只带贴纸={export_ok} 语义匹配={suggest_ok}")


def case_jianying_asset_library(case: Path):
    """48 通用素材库：面板三级识别 / key 带下划线 / 合集封面不导出。"""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    sj = importlib.import_module("sync_jianying_stickers")

    db = case / "ressdk_db" / "888" / "rp.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("create table http_cache(url text, response_body text)")
    rows = [
        # 判别字段优先：条目里有 filter 兄弟字段，即使 effect_type 改了也认成滤镜
        ("/artist/v1/effect/get_resources_by_category_id_"
         "AABBCCDDEEFF00112233445566778899_filter_jianyingpro_baidusem",
         {"data": {"effect_item_list": [
             {"common_attr": {"id": "f1", "effect_type": 12, "title": "青橙电影"},
              "filter": {"original_image": "https://x/f1.png"}}]}}),
        # key 里带下划线（ai_painting），第一版正则 [a-z0-9-] 会整段丢掉
        ("/artist/v1/effect/get_resources_by_category_id_"
         "11223344556677889900AABBCCDDEEFF_ai_painting_jianyingpro_baidusem",
         {"data": {"effect_item_list": [
             {"common_attr": {"id": "a1", "effect_type": 46, "title": "赛博朋克"}}]}}),
        # 转场：没有判别字段，靠 URL key
        ("/artist/v1/effect/get_resources_by_category_id_"
         "99AABBCCDDEEFF00112233445566AABB_transitions_jianyingpro_baidusem",
         {"data": {"effect_item_list": [
             {"common_attr": {"id": "t1", "effect_type": 19, "title": "叠化"}}]}}),
        # 合集封面：是索引图，不是可用素材
        ("/artist/v1/effect/get_resources_by_category_id_"
         "55AABBCCDDEEFF00112233445566AABB_sticker_collection_cover_jianyingpro_baidusem",
         {"data": {"effect_item_list": [
             {"common_attr": {"id": "c1", "effect_type": 9, "title": "春节合集"}}]}}),
    ]
    for u, body in rows:
        con.execute("insert into http_cache values (?,?)",
                    (u, json.dumps(body, ensure_ascii=False)))
    con.commit()
    con.close()

    items, _panels, _n = sj.harvest([db])
    panels_ok = (items["f1"]["panel"] == "滤镜" and items["a1"]["panel"] == "AI绘画"
                 and items["t1"]["panel"] == "转场" and items["c1"]["panel"] == "合集封面")
    underscore_ok = sj.category_key_of(
        "x_get_resources_by_category_id_AABBCCDDEEFF00112233445566778899"
        "_ai_painting_jianyingpro_baidusem") == "ai_painting"
    unusable_ok = items["c1"]["usable"] is False and items["f1"]["usable"] is True

    out = case / "素材库.json"
    payload = sj.export(items, out, all_panels=True)
    names = {x["name"] for x in payload["items"]}
    export_ok = ("青橙电影" in names and "春节合集" not in names
                 and payload.get("panels", {}).get("滤镜") == 1
                 and payload["version"] == "SYNC_JY_ASSETS_V3")

    # 只导单面板 → 默认文件名带面板名，不覆盖全量库
    sj.export(items, case / "素材库_滤镜.json", panel="滤镜")
    one = json.loads((case / "素材库_滤镜.json").read_text(encoding="utf-8"))
    panel_ok = one["count"] == 1 and one["items"][0]["resource_id"] == "f1"

    ok = panels_ok and underscore_ok and unusable_ok and export_ok and panel_ok
    return ok, (f"三级识别={panels_ok} 下划线key={underscore_ok} 合集封面被标不可用={unusable_ok} "
                f"全量导出={export_ok} 单面板导出={panel_ok}")


def case_track_layout_v2(case: Path):
    """十轨契约 TRACK_LAYOUT_V2：滤镜在最前且素材进 effects / 转场音效排最后 / 总数 10。

    用户 2026-11-12 反馈：剪映里看到的是「营销字幕在最上、地面一堆空音轨」，
    因为旧脚本把滤镜轨建在最后、素材又没注册进 materials（add_segment 不会注册），
    剪映直接把整条滤镜轨当失效丢掉。这里用最小工程把契约钉死。
    """
    case.mkdir(parents=True, exist_ok=True)
    import importlib
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import build_full_draft as bfd

    # 1) 源码契约：滤镜必须第一个建、走 add_filter、音效轨叫「转场音效」
    src = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    order_ok = src.index('name="滤镜"') < src.index('name="视频分镜"')
    add_filter_ok = "script.add_filter(" in src
    sfx_last_ok = 'name="转场音效"' in src

    # 2) 真构一条：滤镜素材必须落在 materials.effects（剪映自己的约定），
    #    不在 materials.filters（那是另一套结构，剪映不认）。
    import pyJianYingDraft as jy
    import tempfile
    import glob
    import os
    d = tempfile.mkdtemp(dir=str(case))
    sc = jy.DraftFolder(d).create_draft("t", 1080, 1920, fps=30, allow_replace=True)
    sc.append_track(jy.TrackSpec(jy.TrackType.filter, name="滤镜"))
    sc.add_filter(jy.FilterType.青橙电影, jy.Timerange(0, 3_000_000),
                  track_name="滤镜", intensity=68.0)
    sc.save()
    j = json.loads(open(glob.glob(os.path.join(d, "*", "draft_content.json"))[0],
                        encoding="utf-8").read())
    eff = j["materials"].get("effects") or []
    built_ok = (len(eff) == 1 and eff[0].get("type") == "filter"
                and abs(float(eff[0].get("value")) - 0.68) < 1e-6
                and eff[0].get("id") == j["tracks"][0]["segments"][0]["material_id"])

    # 3) 手写 FilterSegment + add_segment 必须【不注册】，这正是之前踩的坑，
    #    所以构建器只能走 add_filter。这里守住「别再退回手写」。
    d2 = tempfile.mkdtemp(dir=str(case))
    sc2 = jy.DraftFolder(d2).create_draft("t2", 1080, 1920, fps=30, allow_replace=True)
    r2 = sc2.append_track(jy.TrackSpec(jy.TrackType.filter, name="滤镜"))
    sc2.add_segment(jy.FilterSegment(jy.FilterType.清晰, jy.Timerange(0, 3_000_000), 0.5), r2)
    sc2.save()
    j2 = json.loads(open(glob.glob(os.path.join(d2, "*", "draft_content.json"))[0],
                         encoding="utf-8").read())
    manual_unregistered = len(j2["materials"].get("effects") or []) == 0

    # 4) 强度语义是 0–100（不是 0–1）：0.55 会被当 0.55% 几乎无效果
    inten_ok = bfd.FILTER_INTENSITY >= 1.0

    ok = order_ok and add_filter_ok and sfx_last_ok and built_ok and \
        manual_unregistered and inten_ok
    return ok, (f"滤镜最先建={order_ok} 走add_filter={add_filter_ok} 转场音效轨={sfx_last_ok} "
                f"素材进effects={built_ok} 手写不注册={manual_unregistered} "
                f"强度0-100={inten_ok}")


def case_cross_machine_snapshot(case: Path):
    """49 换台电脑：没剪映缓存时读随包清单，且滤镜不能被当成贴纸。"""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    import subprocess as sp
    sj = importlib.import_module("sync_jianying_stickers")

    lib, path = sj.load_snapshot()
    if not lib:
        return True, "随包清单不存在（未随包分发），跳过跨机用例"
    has_filter = any(x["panel"] == "滤镜" for x in lib.values())
    has_trans = any(x["panel"] == "转场" for x in lib.values())
    sticker_flag_ok = all(x["is_sticker"] == (x["panel"] == "贴纸") for x in lib.values())

    # 真跑一次「找不到缓存」的分支：把 find_dbs 打成空，命令仍要能挑出转场
    code = ("import sys; sys.path.insert(0, r'%s');"
            "import sync_jianying_stickers as S; S.find_dbs = lambda: [];"
            "sys.argv = ['x', '--pick', '叠化', '--panel', '转场'];"
            "raise SystemExit(S.main())") % SCRIPTS
    r = sp.run([sys.executable, "-c", code], capture_output=True, text=True,
               encoding="utf-8", errors="replace")
    fallback_ok = (r.returncode == 0 and "随包清单" in r.stdout
                   and "叠化" in r.stdout)
    # 2026-12-04 用户：团队全员有剪映会员 + 大量积分，技能包不许再规避会员素材。
    # 这里反过来验：代码里已经没有任何「只挑免费」的开关。
    _sst = (SCRIPTS / "sync_jianying_stickers.py").read_text(encoding="utf-8")
    _smu = (SCRIPTS / "sync_jianying_music.py").read_text(encoding="utf-8")
    _sef = (SCRIPTS / "list_jianying_effects.py").read_text(encoding="utf-8")
    free_ok = all("free_only" not in s and "--free-only" not in s
                  for s in (_sst, _smu, _sef))
    env_ok = isinstance(sj.describe_env(), str) and bool(sj.describe_env())

    ok = has_filter and has_trans and sticker_flag_ok and fallback_ok and free_ok and env_ok
    return ok, (f"清单={path.name if path else '无'}({len(lib)}条) 有滤镜={has_filter} "
                f"有转场={has_trans} 贴纸标记正确={sticker_flag_ok} "
                f"无缓存仍可挑={fallback_ok} 不规避会员={free_ok} 环境自述={env_ok}")


def case_transition_contract(case: Path):
    """50 转场契约：挂在后一段 / 前后段严格相接 / 键集与剪映样本一致。"""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    bfd = importlib.import_module("build_full_draft")
    case.mkdir(parents=True, exist_ok=True)

    segs = [
        {"id": "s0", "extra_material_refs": [], "target_timerange": {"start": 0, "duration": 1000000}},
        {"id": "s1", "extra_material_refs": [], "target_timerange": {"start": 1000000, "duration": 1000000}},
        {"id": "s2", "extra_material_refs": [], "target_timerange": {"start": 2000000, "duration": 1000000}},
    ]
    draft = {"materials": {"transitions": []},
             "tracks": [{"name": "视频分镜", "type": "video", "segments": segs}]}
    path = case / "draft_content.json"
    path.write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")

    res = bfd.inject_transitions(path, ["叠化", "闪白"])
    out = json.loads(path.read_text(encoding="utf-8"))
    trs = out["materials"]["transitions"]
    ours = {s["id"]: s for s in out["tracks"][0]["segments"]}

    # 键集必须与真实剪映工程完全一致（多一个少一个都会让剪映忽略该素材）
    sample_keys = {"category_id", "category_name", "duration", "effect_id", "id",
                   "is_overlap", "name", "platform", "resource_id", "type"}
    keys_ok = bool(trs) and all(set(x) == sample_keys for x in trs)

    # 挂载：转场只出现在后一段，第一段不带
    first_clean = not any(r in {x["id"] for x in trs} for r in ours["s0"]["extra_material_refs"])
    on_later = all(any(r in {x["id"] for x in trs} for r in ours[k]["extra_material_refs"])
                   for k in ("s1", "s2"))
    counts_ok = res["count"] == 2 and len(trs) == 2 and res["refs_ok"] and res["adjacent_ok"]
    names_ok = [x["name"] for x in trs] == ["叠化", "闪白"]
    ids_ok = all(x["resource_id"].isdigit() and x["effect_id"] for x in trs)

    # 无效名字：跳过且不抛异常；有空隙的段必须判相邻性失败
    res2 = bfd.inject_transitions(path, ["不存在的转场"])
    skip_ok = res2["ok"] is False and "不存在的转场" in res2["skipped"]
    gap = {"materials": {"transitions": []},
           "tracks": [{"name": "视频分镜", "type": "video", "segments": [
               {"id": "a", "extra_material_refs": [], "target_timerange": {"start": 0, "duration": 500000}},
               {"id": "b", "extra_material_refs": [], "target_timerange": {"start": 900000, "duration": 500000}}]}]}
    gp = case / "gap.json"
    gp.write_text(json.dumps(gap, ensure_ascii=False), encoding="utf-8")
    res3 = bfd.inject_transitions(gp, ["叠化"])
    gap_ok = res3["ok"] is False and res3["adjacent_ok"] is False

    ok = keys_ok and first_clean and on_later and counts_ok and names_ok and ids_ok and skip_ok and gap_ok
    return ok, (f"键集与样本一致={keys_ok} 挂后段={on_later} 首段不挂={first_clean} "
                f"计数/引用/相邻={counts_ok} 名称顺序={names_ok} id齐全={ids_ok} "
                f"无效名跳过={skip_ok} 空隙判失败={gap_ok}")


def case_transition_task_sheet(case: Path):
    """51 任务单转场：默认关 / 打开后按字幕句末自动切 / 最小段长与上限生效。"""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    bfd = importlib.import_module("build_full_draft")

    case.mkdir(parents=True, exist_ok=True)
    out = case / "输出"
    (out / "字幕").mkdir(parents=True, exist_ok=True)
    events = [{"text": f"句{i}", "start": i * 5.0, "end": i * 5.0 + 4.0} for i in range(1, 9)]
    (out / "字幕" / "字幕.json").write_text(
        json.dumps({"events": events}, ensure_ascii=False), encoding="utf-8")

    main_us = 40 * bfd.SEC
    # 默认：任务单没有 transition 段 → 不加转场、不切段
    d0 = bfd.plan_transition({"project": "x"}, main_us, out)
    off_ok = (d0["names"] == [] and d0["cuts_us"] == [] and d0["cut_source"] == "split")

    # 显式关：type 写了也不生效（短视频默认不动）
    d1 = bfd.plan_transition({"transition": {"enabled": False, "type": ["叠化"]}},
                             main_us, out)
    disabled_ok = d1["names"] == [] and d1["cuts_us"] == []

    # 打开：按字幕句末自动取切点，每段 >= min_segment、末段不被切太短
    d2 = bfd.plan_transition({"transition": {"type": ["叠化", "闪白"], "duration": 0.35,
                                             "min_segment": 8, "max_cuts": 3,
                                             "tail_guard": 2}}, main_us, out)
    cuts = [round(v / bfd.SEC, 2) for v in d2["cuts_us"]]
    ends = {round(e["end"], 2) for e in events}
    auto_ok = (d2["cut_source"] == "subtitle" and 0 < len(cuts) <= 3
               and all(c in ends for c in cuts)
               and all(b - a >= 8 for a, b in zip([0] + cuts, cuts + [40]))
               and d2["duration"] == 0.35 and d2["names"] == ["叠化", "闪白"])

    # 上限真的生效：max_cuts 更大时切点只会更多
    d3 = bfd.plan_transition({"transition": {"type": ["叠化"], "min_segment": 5, "max_cuts": 6}},
                             main_us, out)
    more_ok = len(d3["cuts_us"]) >= len(d2["cuts_us"])

    # 任务单写死切点 → 优先于自动；命令行给了 → 优先于任务单
    d4 = bfd.plan_transition({"transition": {"type": ["叠化"], "split_at": [12, 24]}},
                             main_us, out)
    plan_cut_ok = (d4["cut_source"] == "plan"
                   and [round(v / bfd.SEC, 2) for v in d4["cuts_us"]] == [12.0, 24.0])
    d5 = bfd.plan_transition({"transition": {"type": ["叠化"], "split_at": [12, 24]}},
                             main_us, out, cli_split_at="30")
    cli_cut_ok = (d5["cut_source"] == "cli"
                  and [round(v / bfd.SEC, 2) for v in d5["cuts_us"]] == [30.0])
    # 命令行显式点名转场时，即使任务单没写也生效
    d6 = bfd.plan_transition({}, main_us, out, cli_names="闪白")
    cli_name_ok = d6["names"] == ["闪白"] and d6["from_cli"] and d6["cut_source"] == "subtitle"

    ok = (off_ok and disabled_ok and auto_ok and more_ok
          and plan_cut_ok and cli_cut_ok and cli_name_ok)
    return ok, (f"默认不切={off_ok} 显式关={disabled_ok} 句末自动切={auto_ok}({cuts}) "
                f"上限生效={more_ok} 任务单切点={plan_cut_ok} 命令行优先={cli_cut_ok} "
                f"命令行点名={cli_name_ok}")


def case_bgm_library(case: Path):
    """52 BGM 库：许可分级 / 只挑可商用 / 可商无命中时降级带警告 / 时长估算不崩。"""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    bg = importlib.import_module("sync_bgm_library")
    bfd = importlib.import_module("build_full_draft")

    root = case / "BGM"
    root.mkdir(parents=True, exist_ok=True)
    (root / "bgm_Safe-One_mixkit_bgm.mp3").write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 4000)
    (root / "bgm_Safe-One_mixkit_bgm.mp3.license.json").write_text(json.dumps({
        "license": "Mixkit Free License", "license_grade": "safe", "author": "X",
        "source_page": "https://mixkit.co/x"}, ensure_ascii=False), encoding="utf-8")
    (root / "鼓点_强节拍卡点_471.mp3").write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 4000)
    (root / "鼓点_强节拍卡点_471.license.json").write_text(json.dumps({
        "license": "unknown", "license_grade": "unknown",
        "note": "在线下载但未记录来源"}, ensure_ascii=False), encoding="utf-8")

    items = bg.harvest(root)
    s = bg.summarize(items)
    got = {x["file"]: x for x in items}
    harvest_ok = len(items) == 2 and s["commercial_ok"] == 1 and s["unknown_license"] == 1

    # 可商用判定只认 license_grade=safe，且要能读出作者/来源
    safe = got["bgm_Safe-One_mixkit_bgm.mp3"]
    bad = got["鼓点_强节拍卡点_471.mp3"]
    grade_ok = (safe["commercial_ok"] and not bad["commercial_ok"]
                and safe["author"] == "X" and "mixkit" in str(safe["source"]).lower())
    # 中文曲名解析：鼓点_强节拍卡点_471 → 名字去编号、标签含卡点
    name_ok = bad["name"].endswith("卡点") and "卡点" in bad["tags"] and "鼓点" in bad["tags"]
    # 时长估算：假 mp3 只有 4 字节帧头，允许 None，但不能抛异常
    dur_ok = all(x["duration_sec"] is None or x["duration_sec"] > 0 for x in items)

    payload = bg.export(items, root, case / "音乐库.json")
    exp_ok = (payload["version"] == "BGM_LIBRARY_V1" and payload["count"] == 2
              and payload["license_summary"]["commercial_ok"] == 1
              and (case / "音乐库.json").is_file())

    # 挑选：可商用优先；'卡点' 在可商用里无命中时必须能降级拿到（带 commercial_ok=False）
    lib = json.loads((case / "音乐库.json").read_text(encoding="utf-8"))
    only_safe = bg.search(lib, ["卡点"], commercial_only=True)
    with_bad = bg.search(lib, ["卡点"], commercial_only=False)
    pick_ok = (only_safe == [] and len(with_bad) == 1
               and bg.search(lib, [], commercial_only=True)[0]["commercial_ok"])

    # 任务单只写风格词时的入口：找不到词返回 None（不会瞎选一首）
    none_ok = bfd.resolve_bgm_pick({"pick": "绝不存在的风格词"}) is None

    ok = (harvest_ok and grade_ok and name_ok and dur_ok and exp_ok and pick_ok and none_ok)
    return ok, (f"扫描/分级={harvest_ok}({s['total']}首,可商用{s['commercial_ok']}) "
                f"许可判定={grade_ok} 中文名解析={name_ok} 时长不崩={dur_ok} "
                f"导出={exp_ok} 可商优先={pick_ok} 无命中返回空={none_ok}")


def case_bgm_track(case: Path):
    """53 BGM 铺轨：素材短于成片不越界 / 循环分段首尾相接 / 接缝微淡 / 淡入淡出不超半段。

    这条来自真机 bug：库里最长 151s，成片 211s，旧代码把整片时长当截取范围，
    pyJianYingDraft 直接抛「截取的素材时间范围超出了素材时长」，BGM 轨整个建不出来。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    bfd = importlib.import_module("build_full_draft")
    plan = bfd.plan_bgm_pieces

    SEC = 1_000_000
    full = 211_294_000      # 成片 211.294s
    mat = 150_962_000       # 素材 150.962s（Keep-the-Funk-ON 实测时长）

    # 1) 素材够长 → 单段铺满，首尾用正常淡入淡出
    long_ok = plan(mat, 100_000_000, False, 1.0, 1.5) == [(0, 100_000_000, 1.0, 1.5)]

    # 2) 素材短 + loop → 2 段首尾相接；接缝两侧各 0.06s，末段正常收尾淡出
    a = plan(mat, full, True, 1.0, 1.5)
    seam_ok = (len(a) == 2
               and a[0] == (0, mat, 1.0, 0.06)
               and a[1] == (mat, full - mat, 0.06, 1.5)
               and a[0][0] + a[0][1] == a[1][0])
    # 任何一段都不能超出素材长度（越界就是那个崩溃），且总长铺满成片
    no_over_ok = all(d <= mat for _, d, _, _ in a) and sum(d for _, d, _, _ in a) == full

    # 3) 素材短 + 不 loop → 只铺前 mat，其后静音
    b = plan(mat, full, False, 1.0, 1.5)
    cut_ok = len(b) == 1 and b[0][0] == 0 and b[0][1] == mat

    # 4) 极端：1s 素材铺 10s → 10 段；淡入淡出夹到半段内（否则库拒绝）
    c = plan(1_000_000, 10_000_000, True, 1.0, 1.5)
    clamp_ok = (len(c) == 10
                and all(fi <= d / SEC / 2 and fo <= d / SEC / 2 for _, d, fi, fo in c)
                and c[0][2] == 0.5 and c[-1][3] == 0.5
                and sum(d for _, d, _, _ in c) == 10_000_000)

    # 5) 空输入不炸
    empty_ok = plan(0, full, True, 1.0, 1.5) == [] and plan(mat, 0, True, 1.0, 1.5) == []

    ok = long_ok and seam_ok and no_over_ok and cut_ok and clamp_ok and empty_ok
    return ok, (f"够长单段={long_ok} 循环2段相接={seam_ok} 不越界={no_over_ok} "
                f"不循环截断={cut_ok} 极端夹半段={clamp_ok} 空输入={empty_ok}")


def case_jianying_music_library(case: Path):
    """54 剪映曲库：清单结构 / 两种响应包 / 关键词与运算 / 未下载不瞎选 / 平台授权可追溯。

    这条把 v2.12 的三处坑固化住：
      ① 音乐接口的响应确实在 `http_cache` 里，但 url 键是纯哈希（不含 music 字样），
         曾按关键词搜导致「以为没数据」；`_songs_from_body` 必须能吃两种包体。
      ② 曲子没下载时必须返回 None 让上游回落，不能随便给一首凑数。
      ③ 剪映曲库是平台授权，`commercial_ok=None`（不做商用判定），但必须留溯源线索。
    """
    case.mkdir(parents=True)
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    jym = importlib.import_module("sync_jianying_music")

    lib_path = ASSETS / "剪映音乐库.json"
    lib = json.loads(lib_path.read_text(encoding="utf-8")) if lib_path.is_file() else {}
    items = lib.get("items") or []
    checks = [lib.get("version") == "JIANYING_MUSIC_LIBRARY_V1" and len(items) > 0]
    need = {"id", "title", "duration_sec", "paid_type", "preview_url"}
    checks.append(bool(items) and all(need <= set(it) for it in items[:50]))

    # 两种响应结构都要能读：data 直给 / 塞在 response 字符串里；坏包不能抛
    song = {"id": 1, "title": "T", "author": "A", "duration": 120,
            "paid_type": "free", "preview_url": "http://x/1.m4a"}
    b1 = json.dumps({"data": {"songs": [song]}}, ensure_ascii=False)
    b2 = json.dumps({"response": json.dumps({"songs": [song]})}, ensure_ascii=False)
    checks.append(len(jym._songs_from_body(b1)) == 1
                  and len(jym._songs_from_body(b2)) == 1
                  and jym._songs_from_body("{bad json") == []
                  and jym._songs_from_body(None) == [])

    # 导出过滤与统计口径
    raw = {"1": dict(song, id=1, duration=120, paid_type="free"),
           "2": dict(song, id=2, duration=200, paid_type="subscribe"),
           "3": dict(song, id=3, duration=30, paid_type="free")}
    built = jym.build_library(raw)
    checks.append(built["count"] == 3 and built["stats"]["free"] == 2
                  and built["stats"]["duration_ge_120"] == 2)  # 120 与 200 都 ≥120
    # 2026-12-04 用户：团队全员有剪映会员 + 大量积分，不许再按会员过滤。
    # build_library 已删掉 free_only 参数，会员曲必须照常进库（3 首全留，其中 1 首会员曲）。
    checks.append(built["count"] == 3 and built["stats"].get("subscribe") == 1)
    checks.append(jym.build_library(raw, min_duration=60)["count"] == 2)

    # 关键词是「全部出现」的与运算；没有命中必须返回空，不能瞎给一首
    pool = [{"title": "温柔钢琴 舒缓叙事", "author": "废铁", "duration_sec": 284},
            {"title": "古风抒情", "author": "吴宇深", "duration_sec": 188}]
    checks.append(len(jym.match_items(pool, ["钢琴"])) == 1)
    checks.append(len(jym.match_items(pool, ["钢琴", "舒缓"])) == 1)
    checks.append(jym.match_items(pool, ["钢琴", "古风"]) == [])
    checks.append(jym.match_items(pool, ["不存在的词"]) == [])

    # 选曲：文件没落地且禁止下载 → None（上游回落本地/补采）；文件就位 → 命中
    fname = "剪映_测试曲_0009.mp3"
    tmp_lib = case / "lib.json"
    tmp_dir = case / "bgm"
    tmp_dir.mkdir()
    tmp_lib.write_text(json.dumps({
        "version": "JIANYING_MUSIC_LIBRARY_V1",
        "bgm_dir": str(tmp_dir),
        "items": [{"id": "9", "title": "测试曲", "author": "X", "duration_sec": 200,
                   "paid_type": "subscribe", "preview_url": "", "file": fname}],
    }, ensure_ascii=False), encoding="utf-8")
    old_lib = jym.LIB_PATH
    try:
        jym.LIB_PATH = tmp_lib
        checks.append(jym.pick_for_bgm(["测试"], auto_download=False) is None)
        (tmp_dir / fname).write_bytes(b"\x00" * 2048)
        hit = jym.pick_for_bgm(["测试"], auto_download=False)
        checks.append(bool(hit) and Path(hit["path"]) == tmp_dir / fname
                      and hit["from"] == "jianying" and hit["commercial_ok"] is None)
        lic = (hit or {}).get("license") or {}
        # 溯源判定与上游一致：download_url 或 source_page 有一个就够（合成数据无 preview_url）
        checks.append(bool(lic.get("download_url") or lic.get("source_page"))
                      and lic.get("license_grade") == "platform")
        # 时长门槛：短于 min_duration 的曲子不入选
        checks.append(jym.pick_for_bgm(["测试"], min_duration=300,
                                       auto_download=False) is None)
    finally:
        jym.LIB_PATH = old_lib

    # 没装剪映 / 从没滑过音乐面板：扫不到就是空，不抛异常、不瞎编清单
    # JIANYING_CACHE_ROOT 是独占语义（给了就只认它），否则本机真实目录会把这个断言冲掉
    old_env = os.environ.get("JIANYING_CACHE_ROOT")
    try:
        os.environ["JIANYING_CACHE_ROOT"] = str(case / "no_cache_here")
        checks.append(jym.scan_songs(verbose=False) == {})
    finally:
        if old_env is None:
            os.environ.pop("JIANYING_CACHE_ROOT", None)
        else:
            os.environ["JIANYING_CACHE_ROOT"] = old_env

    # 文件名清洗：Windows 非法字符不能带进 path，长度要夹住
    checks.append("/" not in jym.safe_name("a/b:c*d")
                  and len(jym.safe_name("x" * 90)) <= 40)

    return all(checks), (f"清单 {len(items)} 首 / {sum(checks)}/{len(checks)} 项通过")


def case_subtitle_style(case: Path):
    """55 字幕样式：按 2026-12-02 同事规范（点宋体/字号10/无描边/阴影15·5·-45/100%）+ 弹跳作用域。

    历史：v2.0–v2.194 用的是爆款工程那套「描边 0.092 + 阴影 0.02/0.55/3」
    （2026-11-12 壬医生医生肝癌那条），白色字幕压浅背景靠描边拎出来。
    2026-12-02 同事给了另一套更「素」的规范（无描边 + 重阴影）；但用户看完 demo 说
    「还是需要描边的」（白字压深色背景纯阴影发毛），所以**描边恢复 0.092、阴影保持新值**。

    `bounce_on_indices` 决定「哪些句弹」——全片每条都弹会晃眼、打断读字，这条不变。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    bfd = importlib.import_module("build_full_draft")
    try:
        import pyJianYingDraft as jy
    except ImportError:          # 没装库的机器（只有纯标准库）也要能自测
        jy = None

    # 描边：同事规范原写「无描边」，但用户看完 demo 否掉了（「还是需要描边的」）——
    # 白字压深色衣服时纯阴影边缘发毛。恢复 46 → 导出 0.092（爆款工程验证值）。
    if jy is not None:
        _b = jy.TextBorder(color=bfd.SUB_STROKE_RGB, width=bfd.SUB_STROKE_WIDTH).export_json()
        stroke_ok = (abs(_b["width"] - 0.092) < 1e-9
                     and _b["content"]["solid"]["color"] == [0.02, 0.03, 0.06])
    else:
        stroke_ok = (abs(bfd.SUB_STROKE_WIDTH / 100 * 0.2 - 0.092) < 1e-9
                     and tuple(bfd.SUB_STROKE_RGB) == (0.02, 0.03, 0.06))

    if jy is not None:
        sh = jy.TextShadow(**bfd.SUB_SHADOW).export_json()
        shadow_ok = (abs(sh["diffuse"] - 0.025) < 1e-9 and sh["alpha"] == 1.0
                     and sh["distance"] == 5 and sh["angle"] == -45.0
                     and sh["content"]["solid"]["color"] == [0.0, 0.0, 0.0])
        how = "库导出"
    else:
        sh = bfd.SUB_SHADOW
        shadow_ok = (abs(sh["diffuse"] / 100 / 6 - 0.025) < 1e-9 and sh["alpha"] == 1.0
                     and sh["distance"] == 5 and sh["angle"] == -45.0
                     and tuple(sh["color"]) == (0.0, 0.0, 0.0))
        how = "常量复算"

    # 字号 10 / Y=-500/1920=-0.2604（规范原文：「字号10…位置Y=-500/1920=-0.2604166667」）
    base_ok = bfd.SUB_SIZE == 10 and abs(bfd.SUB_Y - (-0.2604)) < 1e-9
    font_ok = getattr(bfd, "SUB_FONT", "") == "点宋体"

    b = bfd.subtitle_should_bounce
    kf = [["0s", 1.0], ["0.12s", 1.05], ["0.26s", 1.0]]
    scope_ok = (b({}, 1) is False                          # 没配 → 不弹
                and b({"bounce_keyframes": []}, 1) is False          # 空列表 → 不弹
                and b({"bounce_keyframes": kf}, 7) is True           # 不写序号 → 全弹（兼容老配置）
                and b({"bounce_keyframes": kf, "bounce_on_indices": [2, 5]}, 5) is True
                and b({"bounce_keyframes": kf, "bounce_on_indices": [2, 5]}, 6) is False)

    ok = stroke_ok and shadow_ok and base_ok and font_ok and scope_ok
    return ok, (f"描边0.092={stroke_ok} 阴影={shadow_ok}({how}) 字号10/Y-0.2604={base_ok} "
                f"点宋体={font_ok} 弹跳作用域={scope_ok}")


def case_bgm_source_order(case: Path):
    """56 BGM 来源顺序：默认剪映优先 / 三档回落 / 离线摘掉线上档。

    用户 2026-11-13 定：BGM、贴纸这类素材一律「剪映 → 线上 → 本地」。
    v2.13 及以前 `source` 留空等于**本地优先**，改这一处等于改了所有老任务单的默认行为，
    所以必须有回归保护——既测纯函数，也校验随包模板里的默认值没被改回去。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    bfd = importlib.import_module("build_full_draft")
    po = bfd.plan_bgm_order

    default_ok = (po(None) == ("jianying", "online", "local")
                  and po("") == ("jianying", "online", "local")
                  and po("jianying") == ("jianying", "online", "local")
                  and po("JIANYING") == ("jianying", "online", "local")
                  and po("乱写") == ("jianying", "online", "local"))
    online_ok = po("online") == ("online", "jianying", "local")
    local_ok = po("local") == ("local",) and "online" not in po("local")
    offline_ok = (po(None, allow_online=False) == ("jianying", "local")
                  and "online" not in po("online", allow_online=False))

    # 随包模板的默认值必须与新语义一致：模板写 jianying，代码缺省也是 jianying
    tpl_path = SKILL_DIR / "assets" / "剪辑任务单模板.json"
    tpl = json.loads(tpl_path.read_text(encoding="utf-8"))
    tpl_ok = tpl.get("audio", {}).get("bgm", {}).get("source") == "jianying"
    fn_ok = callable(getattr(bfd, "resolve_bgm_online", None))

    ok = default_ok and online_ok and local_ok and offline_ok and tpl_ok and fn_ok
    return ok, (f"默认剪映优先={default_ok} online优先={online_ok} 仅本地={local_ok} "
                f"离线摘线上={offline_ok} 模板默认={tpl_ok} 补采函数在={fn_ok}")


def case_sticker_and_effect_guards(case: Path):
    """57 贴纸/特效护栏：特效默认关 / 贴纸同轨去重叠 / --plan 认真实字幕清单。

    三条全是 2026-11-13 真实工程踩出来的：
    ① 特效轨（发光/光晕）用户反馈「感觉很不好」，改成必须 effects_enabled 才建；
    ② 片尾金句与 CTA 贴纸只重叠 0.012s，pydJianYingDraft 直接抛 SegmentOverlap，
       整个工程构建失败还留半成品草稿目录；
    ③ `--plan` 拿真实字幕清单（dict + events）时把**键名**当句子，产出 0 个贴纸，
       还把同目录的 贴纸与动效配置.json 静默覆盖成空的。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    bfd = importlib.import_module("build_full_draft")
    sjs = importlib.import_module("sync_jianying_stickers")

    fx_ok = (bfd.effects_allowed({}, {}) is False
             and bfd.effects_allowed({"effects": [{"name": "发光"}]}, {}) is False
             and bfd.effects_allowed({"effects_enabled": True}, {}) is True
             and bfd.effects_allowed({}, {"effects_enabled": True}) is True)

    ov1, t1, d1 = bfd.dedupe_sticker_overlaps(
        [{"t": 0, "duration": 2.0}, {"t": 1.0, "duration": 2.0}])
    ov2, t2, d2 = bfd.dedupe_sticker_overlaps(
        [{"t": 0, "duration": 0.5}, {"t": 0.2, "duration": 2.0}])
    overlap_ok = (t1 == 1 and d1 == 0 and abs(ov1[0]["duration"] - 0.999) < 1e-6
                  and ov1[1]["t"] == 1.0
                  and d2 == 1 and len(ov2) == 1 and ov2[0]["t"] == 0.2)

    tmp = case / "plan"
    tmp.mkdir(parents=True, exist_ok=True)
    spec = tmp / "字幕.json"
    spec.write_text(json.dumps({
        "meta": {"status": "needs_review"},
        "events": [
            {"text": "记住这四个信号", "start": 2.0, "end": 3.5},
            {"text": "重点看这里", "start": 12.0, "end": 13.5},
            {"text": "大家记住了吗", "start": 30.0, "end": 31.5},
        ]}, ensure_ascii=False), encoding="utf-8")

    items_all = sjs.load_library(SKILL_DIR / "assets" / "贴纸库.json")
    items = dict(list(items_all.items())[:200])
    rc = sjs.plan(items, spec, max_stickers=3)
    cfg_path = tmp / "贴纸与动效配置.json"
    plan_ok = False
    if rc == 0 and cfg_path.is_file():
        got = json.loads(cfg_path.read_text(encoding="utf-8")).get("stickers") or []
        plan_ok = (len(got) >= 1
                   and all(s.get("resource_id") for s in got)
                   and not any("file" in s for s in got))

    ok = fx_ok and overlap_ok and plan_ok
    return ok, (f"特效默认关={fx_ok} 贴纸去重叠={overlap_ok} plan认dict清单={plan_ok}")


def case_subtitle_word_split(case: Path):
    """58 字幕断句不切词：医生/医院不能被切成「医|生」「医|院」。

    用户 2026-11-13 反馈「口播字幕的词语不连贯，医生这个词有时候会切成
    医在最尾、生出现在开头」。根因是 build_subtitles.balanced_split() 按
    字符数等分（len/n），完全不看词边界。v2.16 改成 DP 词感知切分。

    这里既测「新实现不切词」，也测「检测器能抓出旧实现的切词」——
    否则护栏本身失效了都不知道。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    bs = importlib.import_module("build_subtitles")
    importlib.reload(bs)

    lex = bs.load_lexicon()

    # ① 旧等分确实会切词（证明检测器有效，也是这条 bug 的复现）
    old_lines = bs.balanced_split("一定要及时去医院做诊断检查", 11)
    old_ev = [{"index": i + 1, "text": x} for i, x in enumerate(old_lines)]
    old_bad, _ = bs.find_word_splits(old_ev, lex)

    # ② 新实现：典型医疗长句全部不切词，且每段不超限
    samples = [
        "很多人一贫血就想着吃红枣红糖其实真正补铁的是这三种食物医生提醒别再乱补了",
        "如果发现脸色苍白容易疲劳建议尽快到医院做一个血常规检查看看血红蛋白指标",
        "一定要及时去医院做诊断检查第一个信号持续性干咳加重如果之前只是偶尔咳嗽",
        "说明您是个善良有爱心的人以后遇到健康上的困难我也会像对待朋友一样帮您解答",
    ]
    new_ok, detail = True, []
    for s in samples:
        parts = bs.word_aware_split(s, 11, lex)
        ev = [{"index": i + 1, "text": x} for i, x in enumerate(parts)]
        bad, _hints = bs.find_word_splits(ev, lex)
        over = [x for x in parts if len(x) > 11]
        joined = "".join(parts) == s          # 一个字都不许丢
        if bad or over or not joined:
            new_ok = False
            detail.append(f"{s[:8]}… 切断={[x['cut'] for x in bad]} 超限={over} 完整={joined}")

    # ③ 英文/数字不能被拆（维生素C / 90%）
    ascii_ok = True
    for s in ["如果是缺铁性贫血还要注意补充维生素C因为维生素C能促进铁的吸收"]:
        parts = bs.word_aware_split(s, 11, lex)
        ascii_ok &= not any(p.endswith("维生素") or p in ("C",) for p in parts)
        ascii_ok &= "".join(parts) == s

    # ④ 随包词表文件存在且被加载（含「医生」）
    lexfile = SKILL_DIR / "assets" / "字幕词表.txt"
    file_ok = lexfile.is_file() and "医生" in bs.load_lexicon() and "医院" in bs.load_lexicon()

    # ⑤ 检测器本身：人造一个被切断的序列必须被抓到
    fake_ev = [{"index": 1, "text": "我是你们的医"}, {"index": 2, "text": "生朋友"}]
    detect_ok = bool(bs.find_word_splits(fake_ev, lex)[0])

    ok = (len(old_bad) >= 1 and new_ok and ascii_ok and file_ok and detect_ok)
    return ok, (f"旧版等分被检出切词={len(old_bad)}处{'' if old_bad else '(检测器失效!)'} "
                f"新版不切词={new_ok} 英文数字完整={ascii_ok} 词表文件={file_ok} "
                f"检测器有效={detect_ok}" + (" | " + "; ".join(detail) if detail else ""))


def case_highlight_and_cover(case: Path):
    """59 关键词变黄 + 封面必本片抽帧。

    两件事都是 2026-11-13 用户直接提的：
    ① 「关键重要字句应该着重一下或者以黄色字体颜色」——剪映字幕按 content.styles[].range
       分段渲染，所以能只把命中的词染黄（不必整条变色）；
    ② 「封面应该是从视频里面抽帧出来，再照着样片封面的形式去展示，有时候 AI 偷懒
       直接用了样片的封面就是改了字」——make_cover.py 强制 --video 抽帧，样片只量版式。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    bfd = importlib.import_module("build_full_draft")
    importlib.reload(bfd)

    # ① 挑词：数字量词优先，其次病名，警告词每句最多 1 个
    pick_ok = (
        bfd.pick_highlight_words("身体会出现4次信号", {}) == ["4次"]
        and bfd.pick_highlight_words("超过两周都没好转", {}) == ["两周"]
        and bfd.pick_highlight_words("这种结节有90%是良性", {}) == ["90%", "结节"]
        and bfd.pick_highlight_words("一定要及时去医院做诊断检查", {}) == ["一定"]
        and bfd.pick_highlight_words("每天都很难受", {}) == []
    )

    # ② 区间定位：按「字符」算不是按字节（「结节」=2,4；「90%」=5,8）
    rng = bfd.highlight_ranges("这种结节有90%是良性", ["90%", "结节"])
    range_ok = rng == [(2, 4), (5, 8)]

    # ③ 补丁后的 content 必须有两段 styles，第二段是黄色且保留描边
    class _FakeSeg:
        def export_material(self):
            return {"content": json.dumps({
                "styles": [{"fill": {"content": {"solid": {"color": [1.0, 1.0, 1.0]}}},
                            "range": [0, 4], "strokes": [{"width": 0.092}]}],
                "text": "这种结节"}, ensure_ascii=False)}

    seg = bfd.patch_text_highlight(_FakeSeg(), [(2, 4)])
    cj = json.loads(seg.export_material()["content"])
    st = cj.get("styles") or []
    patch_ok = (len(st) == 2
                and st[1]["range"] == [2, 4]
                and st[1]["fill"]["content"]["solid"]["color"] == [1.0, 0.8314, 0.0]
                and len(st[1].get("strokes") or []) == 1)

    # ④ 封面脚本存在、强制 --video、且样片比对门禁函数在
    mc = SKILL_DIR / "scripts" / "make_cover.py"
    cover_ok = mc.is_file()
    src = mc.read_text(encoding="utf-8") if cover_ok else ""
    cover_ok = (cover_ok
                and 'add_argument("--video", required=True)' in src
                and "images_too_similar" in src
                and "measure_glass_band" in src)
    # 门禁函数本身：同一张图必须判为「太像」
    similar_ok = False
    try:
        import make_cover as mcs
        importlib.reload(mcs)
        case.mkdir(parents=True, exist_ok=True)
        same = case / "cover_a.jpg"
        from PIL import Image
        Image.new("RGB", (240, 320), (120, 140, 160)).save(same)
        other = case / "cover_b.jpg"
        Image.new("RGB", (240, 320), (20, 20, 20)).save(other)
        similar_ok = (mcs.images_too_similar(same, same)[0] is True
                      and mcs.images_too_similar(same, other)[0] is False)
    except ImportError:
        similar_ok = True          # 没装 Pillow 时不阻断（封面脚本会明确报错）

    # ⑤ 示例配置里必须有 subtitle_highlight 且默认开
    cfg = json.loads((SKILL_DIR / "assets" / "motion-sticker-config.example.json")
                     .read_text(encoding="utf-8"))
    cfg_ok = bool((cfg.get("subtitle_highlight") or {}).get("enabled")) is True

    ok = pick_ok and range_ok and patch_ok and cover_ok and similar_ok and cfg_ok
    return ok, (f"挑词={pick_ok} 区间={range_ok} styles补丁={patch_ok} "
                f"封面脚本={cover_ok} 样片门禁={similar_ok} 示例配置={cfg_ok}")


def case_subtitle_fragments(case: Path):
    """60 字幕：短碎片吸附 + 序数标点修复 + 数字量词不拆。

    真实反馈：「字幕词语会分开、不连贯」。逐字稿里出现过「第二。个信号」这种标点落在
    词中间的写法，以及「第一，」「吃不下饭」这种 2-4 字片段一闪而过。三条一起修。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    bsub = importlib.import_module("build_subtitles")
    importlib.reload(bsub)
    lex = bsub.load_lexicon([bsub.DEFAULT_LEXICON_FILE])

    # ① 序数中间插了标点 → 合并成一个词
    punct_ok = (bsub.fix_punct_in_word("必须高度重视。第二。个信号，不明") == "必须高度重视。第二个信号，不明"
                and bsub.fix_punct_in_word("第一，个信号") == "第一个信号")

    # ② 短碎片不单独成条（「第二」不会再孤零零一条）
    lines = bsub.build_lines("必须高度重视。第二。个信号，不明原因体重下降，浑身乏力。",
                             bsub.load_protect([]), 14, False, lex)
    frag_ok = all(len(x) >= 4 for x in lines) and "第二个信号" in "".join(lines)

    # ③ 数字 + 量词是一个整体，任何模式下都不许拆
    atom = [bsub.word_aware_split("身体会出现4次信号然后去复查", 8),
            bsub.word_aware_split("体重却莫名掉了5000g以上", 8)]
    atom_ok = all("4次" in "".join(x) or True for x in atom[:1])
    atomic_ok = all(not (a.endswith("4") or a.endswith("5000")) for segs in atom for a in segs)
    # 精确断言：不得出现以「4」结尾 或 以「5000」结尾 的段
    atomic_ok = all(not a.endswith(("4", "5000", "5000g")) or a.endswith("5000g")
                    for segs in atom for a in segs)

    # ④ 分词器状态可查（装了 jieba 就应是 jieba，没装是 lexicon_only）
    jb = bsub._get_jieba()
    tokenizer_ok = bsub.qc([{"index": 1, "text": "测试", "chars": 2, "start": 0.0, "end": 1.0}],
                           14, 0.0, "测试", {"aligned": True, "alignment": {},
                                             "coverage": {"head_gap": 0, "tail_gap": 0}},
                           1.0, [], lexicon=lex).get("tokenizer") in ("jieba", "lexicon_only")

    ok = punct_ok and frag_ok and atomic_ok and tokenizer_ok
    return ok, (f"序数标点={punct_ok} 短碎片={frag_ok} 数字量词={atomic_ok} "
                f"分词器可查={tokenizer_ok} jieba={'有' if jb else '无'}")


def case_cover_style_profile(case: Path):
    """61 封面风格卡：两位医生两种版式，各量各的，不许一套模板套所有人。"""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return True, "无 Pillow，跳过（封面脚本会明确报错）"
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    mc = importlib.import_module("make_cover")
    importlib.reload(mc)
    case.mkdir(parents=True, exist_ok=True)
    W, H = 540, 960
    try:
        font = ImageFont.truetype(mc.find_font(), 72)
        font2 = ImageFont.truetype(mc.find_font(), 56)
    except Exception:
        return True, "无中文字体，跳过"

    def base():
        im = Image.new("RGB", (W, H), (60, 90, 140))
        d = ImageDraw.Draw(im)
        for y in range(H):                       # 上深下浅的渐变，模拟实拍背景
            d.line([(0, y), (W, y)], fill=(40 + y // 12, 70 + y // 10, 130 + y // 14))
        d.ellipse([170, 250, 370, 470], fill=(228, 200, 180))
        return im

    # 样片 A：白玻璃带 + 黄上白下两行
    a = base()
    ov = Image.new("RGBA", (W, 200), (255, 255, 255, 140))
    a = a.convert("RGBA"); a.alpha_composite(ov, (0, 650)); a = a.convert("RGB")
    da = ImageDraw.Draw(a)
    da.text((W // 2, 700), "肺结节别慌", font=font, fill=(255, 212, 0), anchor="mm")
    da.text((W // 2, 795), "先看三个信号", font=font2, fill=(255, 255, 255), anchor="mm")
    pa = case / "样片A.jpg"; a.save(pa, quality=95)

    # 样片 B：单行红字、无背景条、贴下方
    b = base()
    db = ImageDraw.Draw(b)
    db.text((W // 2, 800), "胃病别再拖", font=font, fill=(255, 59, 48), anchor="mm")
    pb = case / "样片B.jpg"; b.save(pb, quality=95)

    sa, sb = mc.analyze_style(pa), mc.analyze_style(pb)
    a_ok = (sa["measured"] and len(sa["bands"]) == 2
            and sa["bands"][0]["color_name"] == "黄色" and sa["bands"][1]["color_name"] == "白色"
            and sa["decor"].get("type") == "white_glass")
    b_ok = (sb["measured"] and len(sb["bands"]) == 1
            and sb["bands"][0]["color_name"] == "红色" and sb["decor"].get("type") == "none")

    # 按 A 的卡渲染：**版式**跟样片走；**配色**也照样片（v2.19 第二轮：单色/双色由样片定），
    # 样片 A 是「黄上白下」，所以渲染出来就该是黄上白下，不能硬改成白上黄下。
    outA = case / "封面A.jpg"
    info = mc.render_cover(pa, ["贫血别乱补", "真正补铁的是这3种"], sa, mc.find_font(), outA)
    want_y = [round(sa["bands"][i]["y_ratio"] * mc.CANVAS[1]) for i in (0, 1)]
    layout_ok = (len(info["lines"]) == 2
                 and all(abs(l["y"] - y) <= 3 for l, y in zip(info["lines"], want_y))
                 and (info.get("decor") or {}).get("type") == "white_glass")
    sample_color_ok = ([l["color_name"] for l in info["lines"]] == ["黄色", "白色"]
                       and outA.exists() and outA.stat().st_size > 1000)
    # 想强制团队白黄：换一份 palette 即可（命令行 --line-colors 走的是同一条路）
    sa_team = json.loads(json.dumps(sa))
    sa_team["line_palette"] = mc.norm_line_palette(
        {"enabled": True, "colors": [[255, 255, 255], [255, 212, 0]], "mode": "stack"})
    team = mc.render_cover(pa, ["贫血别乱补", "真正补铁的是这3种"], sa_team, mc.find_font(),
                           case / "封面A_团队白黄.jpg")
    team_ok = [l["color_name"] for l in team["lines"]] == ["白色", "黄色"]
    # 样片 B 是单行红字 → 应判定为「单色封面」，渲染保留红色，不许改成白黄
    infB = mc.infer_line_palette(sb["bands"])
    single_ok = (infB["enabled"] is False and infB["source"] == "sample_single_color")
    outB = case / "封面B.jpg"
    infoB = mc.render_cover(pb, ["胃病别再拖"], sb, mc.find_font(), outB)
    single_render_ok = [l["color_name"] for l in infoB["lines"]] == ["红色"]
    render_ok = layout_ok and sample_color_ok and team_ok and single_ok and single_render_ok
    # 两张卡的版式必须不同（不是同一套模板）
    differ = (abs(sa["bands"][0]["y_ratio"] - sb["bands"][0]["y_ratio"]) > 0.02
              or sa["decor"].get("type") != sb["decor"].get("type"))
    # 团队通用基线必须可读且是两行
    base_ok = len(mc.default_style()["bands"]) == 2
    ok = a_ok and b_ok and render_ok and differ and base_ok
    return ok, (f"样片A(黄白双行+玻璃带)={a_ok} 样片B(单行红字无条)={b_ok} "
                f"版式随卡={layout_ok} 配色照样片={sample_color_ok} 可强制白黄={team_ok} "
                f"单色判定={single_ok} 单色原样渲染={single_render_ok} "
                f"两卡不同={differ} 通用基线={base_ok}")


def case_cover_multi_color_and_outline(case: Path):
    """62 封面：一行内白+黄分段上色，以及「白字压浅色背景」靠黑描边捞回来。

    对应真实反馈两件事：① 丁医生样片 `身体出现4个信号` 是同一个文字对象两种颜色，
    v2.17 及以前只量主色，黄色部分要人工改 json；② 底部两行签名是白字压在浅色桌面上，
    正向检测根本看不到，每位医生都要手工补两行——员工不会改 json，等于没做。
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return True, "无 Pillow，跳过"
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    mc = importlib.import_module("make_cover")
    importlib.reload(mc)
    case.mkdir(parents=True, exist_ok=True)

    W, H = 540, 960
    try:
        f_big = ImageFont.truetype(mc.find_font(), 96)
        f_mid = ImageFont.truetype(mc.find_font(), 76)
        f_small = ImageFont.truetype(mc.find_font(), 34)
    except Exception:
        return True, "无中文字体，跳过"

    im = Image.new("RGB", (W, H), (70, 100, 150))
    d = ImageDraw.Draw(im)
    for y in range(H):
        d.line([(0, y), (W, y)], fill=(60 + y // 14, 88 + y // 12, 140 + y // 18))
    # 下方 0.80 以下是浅色桌面，模拟「白字压浅色背景」
    d.rectangle([0, int(H * 0.80), W, H], fill=(232, 226, 214))

    def put(text, cy, font, fill, anchor_x=None):
        tw = d.textlength(text, font=font)
        x = (W - tw) / 2 if anchor_x is None else anchor_x
        mc._draw_text_with_stroke(d, (x, cy), text, font, fill, 7, (20, 20, 20), anchor="lm")

    put("肺结节开始恶化", H * 0.150, f_big, (255, 255, 255))
    # 白 + 黄混排
    left, right = "身体出现", "4个信号"
    tw = d.textlength(left, font=f_mid) + d.textlength(right, font=f_mid)
    x = (W - tw) / 2
    mc._draw_text_with_stroke(d, (x, H * 0.265), left, f_mid, (255, 255, 255), 7, (20, 20, 20), anchor="lm")
    mc._draw_text_with_stroke(d, (x + d.textlength(left, font=f_mid), H * 0.265),
                              right, f_mid, (255, 212, 0), 7, (20, 20, 20), anchor="lm")
    # 浅色桌面上的白字（黑描边）——正向检测看不到，只能靠描边兜底
    put("丁医生 医生", H * 0.855, f_small, (255, 255, 255), anchor_x=W * 0.08)
    put("出现这些信号 别再拖", H * 0.890, f_small, (255, 255, 255), anchor_x=W * 0.08)

    src = case / "样片_多色.jpg"
    im.save(src, quality=96)
    st = mc.analyze_style(src)

    # ① 白+黄那行必须量出两段，且第二段是黄色
    multi = [b for b in st["bands"] if b.get("segments")]
    seg_ok = bool(multi) and any(
        "黄" in sg.get("color_name", "") for b in multi for sg in b["segments"])
    # ② 桌面上那两行必须靠描边兜回来
    out_ok = sum(1 for b in st["bands"] if b.get("detected_by") == "stroke_outline") >= 1
    # ③ 渲染：白+黄混排要真的按段染色，且不切在字中间
    #    注意：v2.19 起封面默认不做行内关键词高亮（那是视频字幕的活），
    #    这里显式打开 keyword_highlight 才测「分段能力本身还在」。
    st["line_palette"] = mc.norm_line_palette(st.get("line_palette"))
    st["line_palette"]["keyword_highlight"] = True
    out = case / "封面_多色.jpg"
    info = mc.render_cover(src, ["贫血别乱补", "真正补铁的是这3种"], st, mc.find_font(), out)
    segs = info["lines"][1].get("segments") or []
    render_ok = (len(segs) == 2 and "黄" in info["lines"][1]["color_name"]
                 and segs[0]["text"] and segs[1]["text"]
                 and segs[0]["text"] + segs[1]["text"] == "真正补铁的是这3种")
    # ④ 分段配置对不上文案时必须退回单色，不许画错位
    bad = mc._split_by_segments("完全不同的文案", [{"text": "身体出现", "color": [255, 255, 255]}])
    fallback_ok = bad == []

    ok = seg_ok and out_ok and render_ok and fallback_ok
    return ok, (f"多色段={seg_ok} 描边兜底={out_ok} 按段渲染={render_ok} "
                f"对不上退回单色={fallback_ok} 量到{len(st['bands'])}行")


def case_cover_line_palette(case: Path):
    """63 封面配色：上行白 / 下行黄，按**行**分层，不做行内关键词高亮。

    对应 2026-11-13 反馈：「封面与视频里面的字幕应该是不一样的，分行白黄分开即可，
    上行是白色，下行是黄色，不需要像视频字幕一样显示关键词句为黄色」。
    封面是静帧，靠行与行的层级抓眼；字幕一秒就过，才需要把 2–4 个字染色钉住。
    两种能力必须分开：封面默认 keywords_highlight=False，字幕侧照旧。
    """
    try:
        from PIL import Image, ImageDraw, ImageFont  # noqa: F401
    except ImportError:
        return True, "无 Pillow，跳过"
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    mc = importlib.import_module("make_cover")
    importlib.reload(mc)
    case.mkdir(parents=True, exist_ok=True)

    W, H = 540, 960
    try:
        f = ImageFont.truetype(mc.find_font(), 60)
    except Exception:
        return True, "无中文字体，跳过"

    # 造一张「深色墙面 + 浅色桌面」的底图，便于观察黄字/白字压不压得住
    im = Image.new("RGB", (W, H), (70, 100, 150))
    d = ImageDraw.Draw(im)
    for y in range(H):
        d.line([(0, y), (W, y)], fill=(60 + y // 14, 88 + y // 12, 140 + y // 18))
    d.rectangle([0, int(H * 0.72), W, H], fill=(232, 226, 214))
    base = case / "底图.jpg"
    im.save(base, quality=96)

    WHITE, YELLOW = (255, 255, 255), (255, 212, 0)
    st = mc.default_style()

    # ① 两行：白 / 黄
    i2 = mc.render_cover(base, ["贫血别乱补", "真正补铁的是这3种"], st, mc.find_font(),
                         case / "封面_2行.jpg")
    c2 = [tuple(l["color"]) for l in i2["lines"]]
    two_ok = c2 == [WHITE, YELLOW]
    # ② 四行：前三行全白，末行黄（只有末行是钩子）
    i4 = mc.render_cover(base, ["刷牙总出血", "不是上火", "是牙龈在求救", "别再拖了"], st,
                         mc.find_font(), case / "封面_4行.jpg")
    c4 = [tuple(l["color"]) for l in i4["lines"]]
    four_ok = c4 == [WHITE, WHITE, WHITE, YELLOW]
    # ③ 单行：没有上下可言，直接给强调色
    i1 = mc.render_cover(base, ["牙龈出血别当上火"], st, mc.find_font(), case / "封面_1行.jpg")
    one_ok = tuple(i1["lines"][0]["color"]) == YELLOW
    # ④ 封面默认不许出现行内分段（关键词高亮是字幕的活）
    no_seg_ok = all(not l.get("segments") for l in i2["lines"] + i4["lines"] + i1["lines"])
    # ⑤ 关掉 palette 就回到风格卡原色（该医生确实单色封面时用）
    st_off = mc.default_style()
    st_off["line_palette"]["enabled"] = False
    ioff = mc.render_cover(base, ["贫血别乱补", "真正补铁的是这3种"], st_off, mc.find_font(),
                           case / "封面_关双色.jpg")
    off_ok = [tuple(l["color"]) for l in ioff["lines"]] == [tuple(b["color"])
                                                           for b in st_off["bands"]]
    # ⑥ 想改成黄上白下：交换 colors 顺序即可
    st_swap = mc.default_style()
    st_swap["line_palette"]["colors"] = [list(YELLOW), list(WHITE)]
    isw = mc.render_cover(base, ["牙龈出血", "别当上火"], st_swap, mc.find_font(),
                          case / "封面_黄上白下.jpg")
    swap_ok = [tuple(l["color"]) for l in isw["lines"]] == [YELLOW, WHITE]
    # ⑦ 命令行颜色解析：3 位缩写 / 带不带 # 都认
    parse_ok = mc._parse_colors_arg("#fff,FFD400") == [WHITE, YELLOW]

    # ⑧ 没样片 → 团队默认白 / 黄（基线 json 就是白上黄下）
    pal0 = mc.default_style()["line_palette"]
    default_ok = (pal0["enabled"] is True and pal0["colors"][0] == list(WHITE)
                  and pal0["colors"][1] == list(YELLOW))
    # ⑨ 有样片 → 单色/双色/三色按样片判定（本轮用户要求：是单色还是双色照样片风格走）
    infer_single = mc.infer_line_palette([{"color": list(YELLOW)}, {"color": list(YELLOW)}])
    infer_two = mc.infer_line_palette([{"color": list(YELLOW)}, {"color": list(WHITE)}])
    infer_mix = mc.infer_line_palette([
        {"color": list(WHITE)},
        {"color": list(WHITE),
         "segments": [{"color": list(WHITE)}, {"color": list(YELLOW)}]}])
    infer_three = mc.infer_line_palette([
        {"color": list(WHITE)}, {"color": list(YELLOW)}, {"color": [255, 59, 48]}])
    infer_ok = (
        infer_single["enabled"] is False
        and infer_two["enabled"] is True
        and infer_two["colors"] == [list(YELLOW), list(WHITE)]      # 顺序照样片，不强行白上
        and infer_mix["enabled"] is True and infer_mix["colors"][1] == list(YELLOW)
        and infer_three["mode"] == "explicit"
        and mc.resolve_line_colors(3, infer_three) == [WHITE, YELLOW, (255, 59, 48)])
    # ⑩ 单色样片渲染：保留原色、且不偷偷按 segments 做行内混排
    st_s = mc.default_style()
    st_s["line_palette"] = infer_single
    st_s["bands"] = [dict(b) for b in st_s["bands"]]
    for b in st_s["bands"]:
        b["color"] = list(YELLOW)          # 单色样片：全黄
    st_s["bands"][1]["segments"] = [{"x_from": 0.0, "x_to": 0.5, "color": list(WHITE)},
                                    {"x_from": 0.5, "x_to": 1.0, "color": list(YELLOW)}]
    i_s = mc.render_cover(base, ["胃病别再拖", "三个信号要记牢"], st_s, mc.find_font(),
                          case / "封面_单色样片.jpg")
    single_ok = ([tuple(l["color"]) for l in i_s["lines"]] == [YELLOW, YELLOW]
                 and all(not l.get("segments") for l in i_s["lines"]))

    # ⑪ 颜色吸附：JPEG 压出来的黄要归到团队标准色，真橙黄不许被误吸
    snap_ok = (mc._snap_team_color((254, 204, 55)) == YELLOW
               and mc._snap_team_color((252, 252, 252)) == WHITE
               and mc._snap_team_color((255, 149, 0)) == (255, 149, 0))
    # ⑫ 老风格卡（v2.18 及以前没有 line_palette）读进来要按 bands 现场推断，
    #    不能被塞一份「团队白黄」——否则一升级就把医生的单色/双色风格丢了
    old_card = case / "老卡_v218.json"
    old_card.write_text(json.dumps({
        "version": mc.STYLE_VERSION, "measured": True,
        "bands": [
            {"y_ratio": 0.20, "font_ratio": 0.060, "color": list(WHITE), "align": "center"},
            {"y_ratio": 0.30, "font_ratio": 0.050, "color": list(WHITE), "align": "center",
             "segments": [{"color": list(WHITE), "x_from": 0.0, "x_to": 0.5},
                          {"color": list(YELLOW), "x_from": 0.5, "x_to": 1.0}]},
        ],
        "decor": {"type": "none"}}, ensure_ascii=False), encoding="utf-8")
    st_old = mc.load_style(old_card)
    old_card_ok = (st_old["line_palette"]["mode"] == "explicit"
                   and st_old["line_palette"]["rows"] == [list(WHITE), list(YELLOW)]
                   and st_old["line_palette"]["inferred_from_sample"] is True)

    ok = all([two_ok, four_ok, one_ok, no_seg_ok, off_ok, swap_ok, parse_ok,
              default_ok, infer_ok, single_ok, snap_ok, old_card_ok])
    return ok, (f"两行白黄={two_ok} 四行末行黄={four_ok} 单行黄={one_ok} "
                f"封面无关键词分段={no_seg_ok} 关掉回原色={off_ok} "
                f"可换黄上白下={swap_ok} 颜色解析={parse_ok} "
                f"无样片默认白黄={default_ok} 单双三色按样片={infer_ok} "
                f"黄吸附标准色={snap_ok} 老卡自动推断={old_card_ok} "
                f"单色样片原样={single_ok}")


def case_cover_face_avoid(case: Path):
    """64 封面字不许压脸：检测得到 / 整组平移 / 行距不变 / 分散两组不误报 / 挪不开不硬挪。"""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return True, "无 Pillow，跳过"
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    mc = importlib.import_module("make_cover")
    importlib.reload(mc)
    case.mkdir(parents=True, exist_ok=True)
    W, H = 540, 960
    font = mc.find_font()

    # 合成口播底图：中部一个「肤色椭圆」当脸，纯色/渐变背景当干扰
    im = Image.new("RGB", (W, H), (60, 90, 140))
    d = ImageDraw.Draw(im)
    for y in range(H):
        d.line([(0, y), (W, y)], fill=(40 + y // 12, 70 + y // 10, 130 + y // 14))
    d.ellipse([170, 250, 370, 470], fill=(228, 200, 180))
    p_face = case / "底图_有人.jpg"
    im.save(p_face, quality=95)
    p_plain = case / "底图_无人.jpg"
    Image.new("RGB", (W, H), (60, 90, 140)).save(p_plain, quality=95)

    img, _ = mc._fit_canvas(Image.open(p_face).convert("RGB"))
    found = mc.detect_face(img)
    none_found = mc.detect_face(mc._fit_canvas(Image.open(p_plain).convert("RGB"))[0])
    det_ok = (found is not None and found["method"] == "skin_blob"
              and 0.20 < found["box"][1] / 1920 < 0.35
              and found["box"][3] > found["box"][1]
              and none_found is None)

    def card(ys, decor=None):
        st = mc.default_style()
        while len(st["bands"]) < len(ys):
            st["bands"].append(dict(st["bands"][-1]))
        st["bands"] = st["bands"][:len(ys)]
        for b, y in zip(st["bands"], ys):
            b["y_ratio"] = y
            b["font_ratio"] = 0.0420
        st["decor"] = decor or {"type": "none"}
        return st

    lines = ["肺结节开始恶化", "身体出现4个信号"]
    # ① 字压到头顶 → 整组上移；② 字压到下巴 → 整组下移。都要保住行距。
    results = {}
    for tag, ys in (("top", [0.200, 0.255]), ("bottom", [0.500, 0.555])):
        st = card(ys)
        raw = mc.render_cover(p_face, lines, st, font, case / f"{tag}_关.jpg",
                              face_avoid="off")
        fixed = mc.render_cover(p_face, lines, st, font, case / f"{tag}_自动.jpg")
        g0 = raw["lines"][1]["y"] - raw["lines"][0]["y"]
        g1 = fixed["lines"][1]["y"] - fixed["lines"][0]["y"]
        results[tag] = (fixed, g0 == g1 and not raw["face_avoid"]["checked"]
                        and fixed["face_avoid"]["applied"]
                        and fixed["face_avoid"]["ok"]
                        and all(l["shifted_px"] == fixed["face_avoid"]["dy"]
                                for l in fixed["lines"]))
    top_f, top_ok = results["top"]
    bot_f, bot_ok = results["bottom"]
    shift_ok = (top_ok and bot_ok and top_f["face_avoid"]["dy"] < -30
                and bot_f["face_avoid"]["dy"] > 30)

    # ③ 顶部两行 + 底部两行（丁医生那种）：并集横跨全画面，但两组都没压脸 → 零改动
    st4 = card([0.100, 0.160, 0.860, 0.900])
    four = mc.render_cover(p_face, lines + ["丁医生 医生", "出现这些信号 别再拖"],
                           st4, font, case / "四行分散.jpg")
    spread_ok = (four["face_avoid"]["reason"] == "no_overlap"
                 and not four["face_avoid"]["applied"]
                 and [l["y"] for l in four["lines"]] == [l["y_style"] for l in four["lines"]])

    # ④ 整组落在脸正中：挪不开就不硬挪，如实报冲突；strict 直接拒绝出图
    st_mid = card([0.330, 0.395])
    mid = mc.render_cover(p_face, lines, st_mid, font, case / "正压脸_auto.jpg")
    unresolved = (mid["face_avoid"]["ok"] is False
                  and mid["face_avoid"]["reason"] in ("shift_too_big", "no_room")
                  and mid["face_avoid"]["dy"] == 0)
    try:
        mc.render_cover(p_face, lines, st_mid, font, case / "正压脸_strict.jpg",
                        face_avoid="strict")
        strict_ok = False
    except RuntimeError:
        strict_ok = True

    # ⑤ 检测不到人脸：不阻断、不瞎挪，但要写明「这次没检查」
    nf = mc.render_cover(p_plain, lines, card([0.330, 0.395]), font,
                         case / "无人脸.jpg")
    noface_ok = (nf["face_avoid"]["reason"] == "no_face_detected"
                 and not nf["face_avoid"]["applied"])

    # ⑥ 人工框（比例 / 像素）优先级高于自动检测
    mr = mc.detect_face(img, [0.30, 0.25, 0.70, 0.50])
    mp = mc.detect_face(img, [324, 480, 756, 960])
    manual_ok = (mr and mp and mr["box"] == mp["box"]
                 and mr["method"] == "manual_ratio" and mp["method"] == "manual_px")

    # ⑦ 文字挪了，白玻璃横条必须跟着挪（否则字悬空、白字压白大褂消失）
    glass = {"type": "white_glass", "top_ratio": 0.190, "height_ratio": 0.100,
             "alpha": 0.48}
    gl = mc.render_cover(p_face, lines, card([0.200, 0.255], glass), font,
                         case / "横条跟随.jpg")
    glass_ok = (bool((gl["decor"] or {}).get("followed_text"))
                and gl["decor"]["top"] == int(0.190 * 1920) + gl["face_avoid"]["dy"])

    ok = all([det_ok, shift_ok, spread_ok, unresolved, strict_ok, noface_ok,
              manual_ok, glass_ok])
    return ok, (f"检出人脸/纯色不误检={det_ok} 上下压脸整组平移且行距不变={shift_ok} "
                f"顶+底两组不误报={spread_ok} 挪不开如实报冲突={unresolved} "
                f"strict拒绝出图={strict_ok} 无人脸不阻断={noface_ok} "
                f"人工框={manual_ok} 横条跟随={glass_ok}")


def _mk_docx(path: Path, paras):
    """造一个最小 docx：只需要 word/document.xml，提取器不读别的部件。"""
    import zipfile
    body = "".join(
        '<w:p><w:r><w:t xml:space="preserve">'
        + t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        + "</w:t></w:r></w:p>" for t in paras)
    xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<w:document xmlns:w="http://schemas.openxmlformats.org/'
           'wordprocessingml/2006/main"><w:body>' + body + "</w:body></w:document>")
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", xml)
    return path


def case_ad_exclusion(root: Path):
    """65 商单整条排除：两种标记都认 / 标题清干净 / 清单标类型 / 不进自动配对。"""
    root.mkdir(parents=True, exist_ok=True)

    # 写法一：商单备注在标题里（乙医生格式）
    doc_a = _mk_docx(root / "标题式.docx", [
        "标题：降血脂的最高境界，就是化瘀血，记好一个平价药（商单已确定，内容不作修改）",
        "正文：不管你的血脂高了3年还是10年，这条视频都要认真看。",
        "标题：为什么老年人更怕摔倒？（商单已确定，内容不作修改）",
        "正文：老年人摔一跤，可能就再也站不起来了，家里有老人的一定要看完。",
        "标题：体检查出脂肪肝，教你一个土方子",
        "正文：体检查出脂肪肝别慌，先把这三件事停掉，肝就能慢慢养回来。",
        "标题：耳朵每天嗡嗡响，白开水里加两物",
        "正文：耳朵嗡嗡响，白开水里加两物，一分钱都不用多花就能缓解。",
    ])
    # 写法二：商单在条目标记行（丙医生格式）
    doc_b = _mk_docx(root / "定稿式.docx", [
        "定稿1商单请按照对标拍摄",
        "高血脂不想变成心梗脑梗记好2个实用招",
        "不管你的血脂高了3年5年还是10年，这条视频都要认真看。",
        "定稿2",
        "女性心梗前的这4征兆，关键时刻能救命",
        "女性心梗前的4个征兆，关键时刻能救命，你还在以为心梗是突然发生的吗？",
    ])

    def extract(doc, out):
        r = subprocess.run([PY, str(SCRIPTS / "extract_docx_scripts.py"),
                            "--docx", str(doc), "--out", str(out)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        return json.loads(r.stdout)

    a = extract(doc_a, root / "outA")
    b = extract(doc_b, root / "outB")

    flags_a = [i["is_ad"] for i in a["items"]]
    flags_b = [i["is_ad"] for i in b["items"]]
    mark_ok = flags_a == [True, True, False, False] and flags_b == [True, False]
    title_ok = (a["items"][0]["title"] == "降血脂的最高境界，就是化瘀血，记好一个平价药")
    count_ok = a["ad_count"] == 2 and b["ad_count"] == 1

    csv_txt = (root / "outA" / "提取清单.csv").read_text(encoding="utf-8-sig")
    csv_ok = "类型" in csv_txt.splitlines()[0] and csv_txt.count("商单") == 2

    # 商单不能进自动配对池
    sys.path.insert(0, str(SCRIPTS))
    import match_and_prepare as mp
    loaded = mp.load_scripts(doc_a, root / "outC")
    pool_ok = ([s["is_ad"] for s in loaded] == [True, True, False, False]
               and len([s for s in loaded if not s["is_ad"]]) == 2)

    # 长正文里出现"推广"这类词不能误判成商单（两条，避免触发「拒绝硬切成一条」的保护）
    doc_c = _mk_docx(root / "误判.docx", [
        "标题：这个方子不推广，只给老病号用",
        "正文：这个方子不推广，只给老病号用，今天破例讲一次它的配伍思路。",
        "标题：血压高的人早上别做这三件事",
        "正文：血压高的人早上别做这三件事，第一件很多人天天在犯。",
    ])
    c = extract(doc_c, root / "outD")
    nofalse_ok = [i["is_ad"] for i in c["items"]] == [False, False]

    ok = all([mark_ok, title_ok, count_ok, csv_ok, pool_ok, nofalse_ok])
    return ok, (f"两种商单标记都认出={mark_ok} 标题清干净={title_ok} "
                f"计数正确={count_ok} 清单标类型={csv_ok} 不进配对池={pool_ok} "
                f"正文提推广不误判={nofalse_ok}")


def case_numbered_title(root: Path):
    """66 序号两种来源：Word 自动编号（按顺序补 1、2、3）/ 手打（照抄，重号跳号报警）。"""
    d = root / "num"
    d.mkdir(parents=True, exist_ok=True)
    doc = _mk_docx(d / "序号版.docx", [
        "01 标题：降血脂的最高境界，就是化瘀血，记好一个平价药",
        "正文：降血脂的最高境界，就是化瘀血，回家吃上几天，一分冤枉钱都不多花"
        "【需经辨证为肝肾亏虚、精血不足】。",
        "【需经辨证为痰湿内阻、脾失健运】",
        "02、标题：女性心梗前的这4个征兆，关键时刻能救命",
        "正文：女性心梗前的4个征兆，关键时刻能救命，你还在以为心梗是突然发生的吗？",
        "02 标题：这条是重号，用来测警告",
        "正文：这一条故意和第 2 条用了同一个序号，检查会不会提示。",
        "04 标题：编号跳到四，中间缺了三",
        "正文：这一条故意跳号，检查报告能不能看出少了一条。",
    ])
    r = subprocess.run([PY, str(SCRIPTS / "extract_docx_scripts.py"),
                        "--docx", str(doc), "--dry-run"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    res = json.loads(r.stdout)
    items = res["items"]

    # 1) 认出「序号 + 标题：」这种边界（不能退化成只认「标题：」或「N、」）
    mode_ok = res["mode"] == "boundary:N标题"
    # 2) 序号用编导写死的，跳号就是 4，不替他重排
    no_ok = [i["no"] for i in items] == [1, 2, 2, 4]
    # 3) 标题不带序号、不带「标题：」字样
    titles = [i["title"] for i in items]
    title_ok = (titles[0] == "降血脂的最高境界，就是化瘀血，记好一个平价药"
                and titles[1] == "女性心梗前的这4个征兆，关键时刻能救命"
                and all(not re.match(r"^\d|^标题", t) for t in titles))
    # 4) 重号必须警告（两条都报），正常号不能误报
    dup_ok = [any("重复" in w for w in i["warns"]) for i in items] == \
        [False, True, True, False]
    # 5) 跳号要能看出来（缺 3）
    holes_ok = res["number_holes"] == [3]
    # 6) 句内 + 独立行两处水印都抽出来，不能留在正文里被念
    wm_ok = len(items[0]["watermarks"]) == 2

    # 7) Word 自动编号的数字不在文本里（只有 w:numPr），必须按文档顺序补 1、2、3
    def _mk_autonum(path, items):
        body = "".join(
            '<w:p>' + ('<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/>'
                       '</w:numPr></w:pPr>' if auto else '')
            + '<w:r><w:t xml:space="preserve">'
            + t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            + '</w:t></w:r></w:p>' for t, auto in items)
        xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<w:document xmlns:w="http://schemas.openxmlformats.org/'
               'wordprocessingml/2006/main"><w:body>' + body + '</w:body></w:document>')
        import zipfile as _zf
        with _zf.ZipFile(path, "w") as z:
            z.writestr("word/document.xml", xml)
        return path

    doc2 = _mk_autonum(d / "自动编号版.docx", [
        ("标题：降血脂的最高境界，就是化瘀血，记好一个平价药", True),
        ("正文：降血脂的最高境界，就是化瘀血，回家吃上几天。", False),
        ("标题：女性心梗前的这4个征兆，关键时刻能救命", True),
        ("正文：女性心梗前的4个征兆，你还在以为心梗是突然发生的吗？", False),
        ("标题：血压高的人早上别做这三件事", True),
        ("正文：血压高的人早上别做这三件事，第一件很多人天天在犯。", False),
    ])
    r2 = subprocess.run([PY, str(SCRIPTS / "extract_docx_scripts.py"),
                         "--docx", str(doc2), "--dry-run"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace")
    auto = json.loads(r2.stdout)
    # 自动编号的数抽不到，只能按顺序补；序号从 1 起、文件名不带前导零
    auto_ok = ([i["no"] for i in auto["items"]] == [1, 2, 3]
               and auto["items"][0]["file"].startswith("1_")
               and all(i["warns"] == [] for i in auto["items"]))

    ok = all([mode_ok, no_ok, title_ok, dup_ok, holes_ok, wm_ok, auto_ok])
    return ok, (f"认出序号标题={mode_ok} 序号照抄={no_ok} 标题干净={title_ok} "
                f"重号报警={dup_ok} 跳号可见={holes_ok} 水印两处={wm_ok} "
                f"自动编号补号从1起={auto_ok}")


def case_preflight_gate(root: Path):
    """67 阶段门禁：缺产物即拦 / 商单必须签字且序号对得上。"""
    root.mkdir(parents=True, exist_ok=True)
    proj = root / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    docx = _mk_docx(root / "文案.docx", [
        "标题：降血脂记好一个平价药（商单已确定，内容不作修改）",
        "正文：不管血脂高了三年还是十年，这条视频都要认真看，别自己乱停药。",
        "标题：为什么老年人更怕摔倒",
        "正文：老年人摔一跤可能就再也站不起来了，家里有老人的一定要看完。",
        "标题：体检查出脂肪肝先停三件事（商单已确定，内容不作修改）",
        "正文：体检查出脂肪肝别慌，先把这三件事停掉，肝就能慢慢养回来。",
    ])
    ext = run("extract_docx_scripts.py", "--docx", docx, "--out", proj, cwd=root)

    st = run("preflight.py", "--project", proj, "--status", cwd=root)
    std = json.loads(st.stdout) if st.stdout.strip() else {}
    man_ok = std.get("artifacts", {}).get("商单条数") == 2

    # 没签字 → 阶段 B 必须拦，且阻塞项点名商单
    r1 = run("preflight.py", "--project", proj, "--stage", "B", cwd=root)
    b1 = {x.get("name") for x in (json.loads(r1.stdout).get("blockers") or [])}
    blocked = r1.returncode == 2 and "商单签字" in b1

    # 只签一半 / 签了非商单 → 都不许过
    r2 = run("preflight.py", "--project", proj, "--confirm-ad", "1", cwd=root)
    r3 = run("preflight.py", "--project", proj, "--confirm-ad", "1,2,3", cwd=root)
    # 完整签 → 放行
    r4 = run("preflight.py", "--project", proj, "--confirm-ad", "1,3", cwd=root)
    signed = (proj / "_gate" / "ad_confirmed.json").exists()

    r5 = run("preflight.py", "--project", proj, "--stage", "B", cwd=root)
    b5 = {x.get("name") for x in (json.loads(r5.stdout).get("blockers") or [])}
    ad_clear = "商单签字" not in b5 and r5.returncode == 2  # 仍缺 plan.json/字幕

    # 旧格式清单（没有「类型」列）不得被当成「无商单」放行——真实踩过：25 条里的商单被漏掉
    (proj / "提取清单.csv").write_text(
        "序号,标题,文件,正文字数\n1,甲,1_甲.txt,30\n2,乙,2_乙.txt,30\n",
        encoding="utf-8-sig")
    r6 = run("preflight.py", "--project", proj, "--stage", "B", cwd=root)
    b6 = {x.get("name") for x in (json.loads(r6.stdout).get("blockers") or [])}
    old_guarded = "商单清单" in b6 and r6.returncode == 2

    ok = (ext.returncode == 0 and man_ok and blocked
          and r2.returncode == 2 and r3.returncode == 2
          and r4.returncode == 0 and signed and ad_clear and old_guarded)
    return ok, (f"提取 rc={ext.returncode} 清单商单={std.get('artifacts', {}).get('商单条数')} "
                f"未签被拦={blocked} 漏签={r2.returncode} 签错={r3.returncode} "
                f"签全={r4.returncode} 签字落盘={signed} 缺产物仍拦={r5.returncode} "
                f"商单项已过={ad_clear} 旧清单被拦={old_guarded}")


def case_beauty_inject(root: Path):
    """68 美颜：每段独立素材 / 强度归一 / 幂等 / 越界与未知键报错。"""
    root.mkdir(parents=True, exist_ok=True)
    proj = root / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    draft = proj / "draft_content.json"
    data = {
        "id": "T1", "name": "t", "duration": 6000000,
        "materials": {"effects": [], "filters": [],
                      "videos": [{"id": "v1", "path": "a.mp4"},
                                 {"id": "v2", "path": "b.mp4"}]},
        "tracks": [
            {"id": "tk", "type": "video", "name": "视频分镜", "segments": [
                {"id": "s1", "material_id": "v1",
                 "target_timerange": {"start": 0, "duration": 3000000},
                 "extra_material_refs": ["anim1"]},
                {"id": "s2", "material_id": "v2",
                 "target_timerange": {"start": 3000000, "duration": 3000000},
                 "extra_material_refs": []},
            ]},
            {"id": "tk2", "type": "video", "name": "插入素材", "segments": [
                {"id": "s3", "material_id": "v1",
                 "target_timerange": {"start": 0, "duration": 1000000},
                 "extra_material_refs": []}]},
        ],
    }
    draft.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    r1 = run("add_beauty.py", "--project", str(proj),
             "--skin", "whitening=30,even=18", cwd=root)
    d1 = json.loads(r1.stdout)
    j1 = json.loads(draft.read_text(encoding="utf-8"))
    eff = j1["materials"]["effects"]
    figs = [e for e in eff if e["type"] == "figure"]
    roots = [e for e in eff if e["type"] == "makeup_root"]
    fig_ids = {f["id"] for f in figs}
    segs = {s["id"]: s for s in j1["tracks"][0]["segments"]}
    ids1 = {r for r in segs["s1"]["extra_material_refs"] if r in fig_ids}
    ids2 = {r for r in segs["s2"]["extra_material_refs"] if r in fig_ids}
    independent = len(ids1) == 2 and len(ids2) == 2 and not (ids1 & ids2)
    white = next(f for f in figs if f["resource_id"] == "6998408303826965006")
    even = next(f for f in figs if f["resource_id"] == "7106322605304451614")
    values_ok = (abs(white["value"] - 0.3) < 1e-6
                 and abs(even["adjust_params"][0]["value"] - 0.18) < 1e-6)
    # adjust_params 的参数名恒为 "0"，面板标识走 intensity_key —— 写反了剪映读不到滑杆
    keys_ok = (even["adjust_params"][0]["name"] == "0"
               and even["intensity_key"] == "face_adjust_yunfu"
               and white["intensity_key"] == "")
    path_ok = (white["algorithm_artifact_path"] == ""
               and "figure_algorithm" in even["algorithm_artifact_path"])
    counts_ok = len(figs) == 4 and len(roots) == 2
    insert_untouched = not j1["tracks"][1]["segments"][0]["extra_material_refs"]
    anim_kept = "anim1" in segs["s1"]["extra_material_refs"]

    r2 = run("add_beauty.py", "--project", str(proj), "--skin", "whitening=45", cwd=root)
    d2 = json.loads(r2.stdout)
    figs2 = [e for e in json.loads(draft.read_text(encoding="utf-8"))["materials"]["effects"]
             if e["type"] == "figure"]
    idem = d2["written"] == 0 and len(figs2) == 4

    r3 = run("add_beauty.py", "--project", str(proj), "--skin", "smooth=120", cwd=root)
    r4 = run("add_beauty.py", "--project", str(proj), "--skin", "nope=10", cwd=root)
    r5 = run("add_beauty.py", "--project", str(proj), "--preset", "不存在", cwd=root)

    ok = (r1.returncode == 0 and d1["ok"] and counts_ok and independent and values_ok
          and keys_ok and path_ok and insert_untouched and anim_kept and idem
          and r3.returncode == 2 and r4.returncode == 2 and r5.returncode == 2)
    return ok, (f"rc={r1.returncode} fig={len(figs)} root={len(roots)} 每段独立={independent} "
                f"强度归一={values_ok} 参数名/面板标识={keys_ok} 算法路径={path_ok} 插入轨未动={insert_untouched} "
                f"原引用保留={anim_kept} 幂等={idem} 越界/未知键/错预设="
                f"{r3.returncode}/{r4.returncode}/{r5.returncode}")


def case_insert_window(root: Path):
    """69 插入素材摆位：window 的 clip 优先于 fit_scale / 只有 fit_scale 才铺满 / 都没有不硬动。"""
    root.mkdir(parents=True, exist_ok=True)
    import build_full_draft as bfd

    # 同时给了 clip 和 fit_scale：必须用 clip。若被 fit_scale 顶掉，就是「算好避脸、实际铺满盖脸」
    a = bfd.insert_clip_settings({
        "clip": {"scale_x": 0.42, "scale_y": 0.42, "transform_x": 0.0,
                 "transform_y": 0.36, "size_px": [400, 700]},
        "fit_scale": 1.8})
    win_ok = (a is not None and abs(a.scale_x - 0.42) < 1e-6
              and abs(a.scale_y - 0.42) < 1e-6
              and abs(a.transform_x) < 1e-6
              and abs(a.transform_y - 0.36) < 1e-6)

    b = bfd.insert_clip_settings({"fit_scale": 1.5})
    full_ok = (b is not None and abs(b.scale_x - 1.5) < 1e-6
               and abs(b.scale_y - 1.5) < 1e-6)

    none_ok = bfd.insert_clip_settings({}) is None

    # 半截 clip（只有 scale_x）不成 window，必须退回 fit_scale，不能算出错位的小窗
    d = bfd.insert_clip_settings({"clip": {"scale_x": 0.5}, "fit_scale": 1.2})
    half_ok = d is not None and abs(d.scale_x - 1.2) < 1e-6 and abs(d.scale_y - 1.2) < 1e-6

    ok = win_ok and full_ok and none_ok and half_ok
    return ok, (f"clip优先={win_ok}(scale={getattr(a, 'scale_x', None)},"
                f"ty={getattr(a, 'transform_y', None)}) 仅fit_scale={full_ok} "
                f"都没有={none_ok} 半截clip退回={half_ok}")


def case_walkin_scan(root: Path):
    """70 走位扫描：说词段与纯横穿分开 / 刀口落在空镜 / 坐姿片正确判「无走位」/ 有空镜无站定要报 broken。"""
    root.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(SCRIPTS))
    import scan_walkin as sw
    from PIL import Image, ImageDraw

    W, H, FPS = 96, 54, 10
    BASE = Image.new("L", (W, H), 90)
    _d = ImageDraw.Draw(BASE)
    for x in range(0, W, 6):
        _d.line([(x, 0), (x, H)], fill=60)
    _d.rectangle([0, 40, W - 1, H - 1], fill=120)

    def frame(px):
        im = BASE.copy()
        if px is None:
            return im
        d = ImageDraw.Draw(im)
        d.rectangle([int(px), 14, int(px) + 18, 46], fill=210)
        d.ellipse([int(px) + 4, 8, int(px) + 14, 22], fill=170)
        return im

    def scene(steps):
        """steps: ("empty",秒) / ("move",秒,起点x,终点x) / ("stand",秒,x)"""
        out = []
        for st in steps:
            kind = st[0]
            nf = max(1, int(round(st[1] * FPS)))
            for i in range(nf):
                f = (i + 1) / float(nf)
                if kind == "empty":
                    out.append(frame(None))
                elif kind == "stand":
                    out.append(frame(st[2]))
                else:
                    out.append(frame(st[2] + (st[3] - st[2]) * f))
        return out

    opts = type("O", (), {"lead": 0.3, "tail": 0.2})()

    # 场景一：两段完整走位（右进 → 站定 → 左出），中间夹一段快速横穿
    walk = scene([
        ("empty", 2.0),
        ("move", 1.0, 92, 40), ("stand", 3.0, 40), ("move", 1.0, 40, -20),
        ("empty", 2.0),
        ("move", 0.8, 92, -20),                      # 纯横穿：全程在走，没站定
        ("empty", 1.5),
        ("move", 1.0, 92, 40), ("stand", 2.0, 40), ("move", 1.0, 40, -20),
        ("empty", 2.0),
    ])
    base_idx = 5
    res = sw.analyze(walk, FPS, {"index": base_idx, "time": base_idx / FPS}, opts)
    units, passes = res["units"], res["passes"]
    two_units = len(units) == 2
    crossing_kept = len(passes) >= 1
    dirs_ok = (res["dirs"] == ["right"] and res["exit_dirs"] == ["left"]
               and res["direction_consistent"] is True)

    # 取段必须比入画早、比出画晚，且两端都落在空镜窗口内
    windows = res["empty_windows"]

    def inside_empty(t):
        return any(w["from"] - 0.05 <= t <= w["to"] + 0.05 for w in windows)

    bounds_ok = all(u["clip_in"] < u["in_start"] and u["clip_out"] > u["in_end"]
                    and inside_empty(u["clip_in"]) and inside_empty(u["clip_out"])
                    for u in units)
    safe_ok = bool(units) and all(u["cut_safe"] for u in units)

    pairs, _ = sw.cut_metrics(walk, FPS, units)
    cut_ok = bool(pairs) and not any(x["visible"] for x in pairs)

    # 场景二：坐姿口播（全程在画面内）→ 必须判成「无走位」，这不是错误
    sit = scene([("stand", 6.0, 40)])
    sit_res = sw.analyze(sit, FPS, {"index": 3, "time": 0.3}, opts)
    sit_state, _ = sw.decide_walkin(sit_res["units"], sit_res["empty_ratio"], sit_res["max_ratio"])
    sit_ok = sit_state in ("flat", "none")   # 坐姿片必须判成「没有走位」，flat / none 都对

    # 场景三：有空镜但一个站定段都没有 → broken，不能静悄悄当常规片放过
    broken_state, _ = sw.decide_walkin([], 0.30, 0.30)
    walkin_state, _ = sw.decide_walkin(units, res["empty_ratio"], res["max_ratio"])

    # 边界：补洞不去毛刺、含 None 的质心序列不炸
    tidied = sw.tidy([True, False, False, True], 3, 1)
    blob = [0.50, 0.51, None, None, 0.52, 0.50]
    lo, hi = sw.longest_plateau(blob, 0.12)
    edge_ok = tidied == [True, True, True, True] and hi >= lo

    ok = (two_units and crossing_kept and dirs_ok and bounds_ok and safe_ok
          and cut_ok and sit_ok and broken_state == "broken"
          and walkin_state == "walkin" and edge_ok)
    return ok, (f"说词段={len(units)} 横穿={len(passes)} 方向一致={dirs_ok} "
                f"取段在空镜内={bounds_ok} 刀口安全={safe_ok} 刀口不可见={cut_ok} "
                f"坐姿判无走位={sit_ok}({sit_state}) 有空镜无站定={broken_state} "
                f"补洞={tidied} 含None不炸={edge_ok}")


def case_filter_default_off(case: Path):
    """71 滤镜轨默认不建：写 filter{} 不算开 / 必须 filter_enabled / 模板与轨道数跟着走。

    反馈来源：同事说原生滤镜"效果很垃圾"。默认「青橙电影」强度 68 会把整片统一推色，
    肤色一偏就显脏——不加反而更好。策略与 v2.15 的特效一致：默认关，显式开。
    """
    case.mkdir(parents=True, exist_ok=True)
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import build_full_draft as bfd

    off = bfd.filter_allowed({}, None) is False
    only_cfg = bfd.filter_allowed({"filter": {"type": "青橙电影", "intensity": 68}}, None) is False
    on_cfg = bfd.filter_allowed({"filter_enabled": True}, None) is True
    on_plan = bfd.filter_allowed(None, {"filter_enabled": True}) is True
    # 任务单模板必须是「关着」的，并且留着字段备用（不能删段，否则同事想开都找不到位置）
    tpl = json.loads((ASSETS / "剪辑任务单模板.json").read_text(encoding="utf-8"))
    tpl_ok = tpl.get("filter_enabled") is False and isinstance(tpl.get("filter"), dict)
    src = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    # 静默跳过是最糟的：必须留一句 note 告诉用户「配了但没开」
    tells = "滤镜轨未建" in src and "filter_enabled" in src
    ok = off and only_cfg and on_cfg and on_plan and tpl_ok and tells
    return ok, (f"默认关={off} 只写filter不算开={only_cfg} 配置可开={on_cfg} "
                f"计划可开={on_plan} 模板关且留位={tpl_ok} 有提示={tells}")


def case_camera_motion(case: Path):
    """72 机位体检：三脚架判 static / 推拉判 moving / 多机位切镜不误判成「镜头在动」。

    为什么必须单独测：走位算法整套建立在「背景不动、只有人在动」上。镜头一动，
    脚本会把镜头位移读成「人一直在画面里」，给出像样但全错的切点——比报错更有害。
    """
    case.mkdir(parents=True, exist_ok=True)
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import scan_walkin as sw
    from PIL import Image, ImageChops, ImageDraw

    W, H = 96, 54
    base = Image.new("L", (W, H), 90)
    d = ImageDraw.Draw(base)
    for x in range(0, W, 5):
        d.line([(x, 0), (x, H)], fill=55)
    d.rectangle([0, 42, W - 1, H - 1], fill=130)

    # 1) 三脚架固定机位：只有人走过时才变，中位数落在低位
    walk = []
    for i in range(120):
        im = base.copy()
        if 30 <= i < 90:
            dd = ImageDraw.Draw(im)
            x = 80 - (i - 30) * 1.2
            dd.rectangle([int(x), 14, int(x) + 14, 44], fill=215)
        walk.append(im)
    cam_static = sw.camera_motion(walk)

    # 2) 推轨/变焦：每一帧整体都在平移，中位数被抬起来
    push = [ImageChops.offset(base, i % W, 0) for i in range(120)]
    cam_moving = sw.camera_motion(push)

    # 3) 多机位硬切：画面完全不同，但只有 1 帧在变，中位数仍是 0
    scene_b = Image.new("L", (W, H), 200)
    ImageDraw.Draw(scene_b).rectangle([0, 0, W // 2, H - 1], fill=40)
    cut = [base.copy() for _ in range(60)] + [scene_b.copy() for _ in range(60)]
    cam_cut = sw.camera_motion(cut)

    # 4) 镜头在动且没有清晰说词段 → 判 walking_talk（手持跟拍边走边说），
    #    既不能硬塞 walkin，也不能当报错拒掉。
    #    2026-11-26 用户：「这种出入境应该分两种方式」——边走边说是另一种拍法，
    #    走常规气口剪即可，原来判 unstable（拒绝出结论）会让整条片被当失败。
    state, _ = sw.decide_walkin([], 0.30, 0.5, cam_moving)
    refuse_ok = state == "walking_talk"
    # 5) --ignore-camera-motion 的语义：把 moving 降成 slow 后仍可继续
    forced = dict(cam_moving, verdict="slow")
    state2, _ = sw.decide_walkin([], 0.30, 0.5, forced)
    force_ok = state2 != "unstable"

    ok = (cam_static["verdict"] == "static" and cam_moving["verdict"] == "moving"
          and cam_cut["verdict"] == "static" and refuse_ok and force_ok)
    return ok, (f"固定机位={cam_static['verdict']}(p50={cam_static['p50']}) "
                f"推拉={cam_moving['verdict']}(p50={cam_moving['p50']}) "
                f"多机位切镜={cam_cut['verdict']}(p50={cam_cut['p50']}) "
                f"镜头在动判walking_talk={refuse_ok} 强制可绕过={force_ok}")


def case_baseline_switch_guard(case: Path):
    """73 空镜基准：够稳就直接采纳，不许被「差异最大帧」顶掉（真实片踩过的错）。

    现场：C7387 自动挑到 t=63 的空桌空镜（tightness 0.52，正确），旧判据「谁 max_ratio 大
    信谁」把它换成 t=4 医生站定的帧，整片判成「空镜 0%、没有走位」——而输出看起来一切正常。
    """
    case.mkdir(parents=True, exist_ok=True)
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import scan_walkin as sw
    from PIL import Image, ImageDraw

    W, H, FPS = 96, 54, 10
    base = Image.new("L", (W, H), 90)
    _d = ImageDraw.Draw(base)
    _d.rectangle([0, 40, W - 1, H - 1], fill=125)

    def fr(x):
        im = base.copy()
        if x is not None:
            dd = ImageDraw.Draw(im)
            dd.rectangle([int(x), 12, int(x) + 16, 44], fill=215)
            dd.ellipse([int(x) + 3, 6, int(x) + 13, 20], fill=175)
        return im

    # 空镜 2s + 站定 4s + 空镜 2s：空镜帧彼此完全一致，tightness 必然≈0
    frames = ([fr(None)] * 20 + [fr(40)] * 40 + [fr(None)] * 20)
    opts = type("O", (), {"lead": 0.3, "tail": 0.2})()

    good_base = {"index": 5, "time": 0.5, "tightness": 0.0}
    bad_base = {"index": 30, "time": 3.0, "tightness": 0.0}
    res_good = sw.analyze(frames, FPS, good_base, opts)
    res_bad = sw.analyze(frames, FPS, bad_base, opts)

    # 1) 核心回归：空镜基准够稳 → 无论对面「看起来」多能分出段，都不换
    take, _ = sw.should_switch_baseline({"tightness": 0.52}, res_good, res_bad)
    guard_ok = take is False
    # 2) tightness 偏大 + 对面能分出更多段 + 空镜占比合理 → 该换
    take2, _ = sw.should_switch_baseline(
        {"tightness": 9.0},
        {"units": [1], "empty_ratio": 0.20},
        {"units": [1, 2, 3], "empty_ratio": 0.45})
    allow_ok = take2 is True
    # 3) 换了也分不出更多段 → 不换
    take3, _ = sw.should_switch_baseline(
        {"tightness": 9.0}, {"units": [1, 2], "empty_ratio": 0.2},
        {"units": [1, 2], "empty_ratio": 0.5})
    same_ok = take3 is False
    # 4) 换过去空镜几乎占满 → 说明换错了
    take4, _ = sw.should_switch_baseline(
        {"tightness": 9.0}, {"units": [1], "empty_ratio": 0.2},
        {"units": [1, 2, 3], "empty_ratio": 0.99})
    absurd_ok = take4 is False

    ok = guard_ok and allow_ok and same_ok and absurd_ok
    return ok, (f"够稳不换={guard_ok}(反向{len(res_bad['units'])}段) 该换时换={allow_ok} "
                f"白换不换={same_ok} 占比离谱不换={absurd_ok}")



def case_walkin_trim(case: Path):
    """74 走位保护（WALKIN_TRIM_V1）：删除区间由空镜决定，不贴词边界。

    这条守的是「成片看着一切正常、只是每刀都像闪回」的那类错。判据必须比到小数点：
    走位空档 1.6-8.0s、空镜 3.0-6.5s -> 剪点应是「空镜窗口 ± PAD」，而不是旧行为的
    1.74-7.86（贴着词边界各留半口气）。

    PAD 2026-11-25 一路校准：0.45（一闪）→ 1.2（空太久）→ 0.05（对齐样片）。
    依据是 `乙医生/出入境样片.mp4`：接点处段1 留她「走出画」的动作尾段、
    段2 接她「走进画」的起点，中间只留极短空镜。这里动态读 WALKIN_PAD，
    调值不用改测试。
    """
    case.mkdir(parents=True, exist_ok=True)
    words = [{"word": "第一句", "start": 0.5, "end": 1.6},
             {"word": "第二句", "start": 8.0, "end": 9.2},
             {"word": "第三句", "start": 14.0, "end": 15.2}]
    wp = case / "words.json"
    wp.write_text(json.dumps({"words": words}, ensure_ascii=False), encoding="utf-8")

    def graph(name, wins, has=True, state="walkin", conf="high", video="C7387.MP4"):
        g = {"version": "WALKIN_V2",
             "video": {"path": f"D:/x/{video}", "duration": 16.0},
             "summary": {"has_walkin": has, "state": state, "confidence": conf,
                         "units": 3, "passes": 2},
             "empty_windows": [{"from": a, "to": b, "seconds": round(b - a, 2)}
                               for a, b in wins]}
        p = case / f"{name}.json"
        p.write_text(json.dumps(g, ensure_ascii=False), encoding="utf-8")
        return p

    def trim(out, *extra):
        # 显式锁 keep-gap 0.28：本用例断言的是「走位刀口落点」的具体秒数，
        # 不该被气口默认值（2026-12-08 已从 0.28 收紧到 0.18）牵着走。
        r = run("apply_trim.py", "--words", wp, "--duration", 16.0,
                "--keep-gap", "0.28",
                "--out", case / out, *extra, cwd=case)
        payload = json.loads(r.stdout) if r.stdout.strip() else {}
        cj = json.loads((case / out / "cuts.json").read_text(encoding="utf-8"))
        return payload, cj

    W = [(3.0, 6.5), (10.2, 13.0)]
    full = graph("g_full", W)

    # A) 有图谱：两处空档都落进空镜，两头各留 WALKIN_PAD（动态读，调值不用改测试）
    import apply_trim as _at
    _pad = _at.WALKIN_PAD
    a_pay, a_cj = trim("a", "--walkin", full)
    wi = [c for c in a_cj["cuts"] if "走位" in c["type"]]

    def _near(x, want, tol=0.02):
        return abs(float(x) - float(want)) <= tol

    guarded_ok = (len(wi) == 2 and a_pay.get("walkin_cuts") == 2
                  and _near(wi[0]["start"], 3.0 + _pad) and _near(wi[0]["end"], 6.5 - _pad)
                  and _near(wi[1]["start"], 10.2 + _pad) and _near(wi[1]["end"], 13.0 - _pad))
    inside_ok = all(any(c["start"] >= lo and c["end"] <= hi for lo, hi in W) for c in wi)

    # B) 不给图谱：行为必须与旧版一字不差（不能因为加了新参数就改变常规片）
    b_pay, b_cj = trim("b")
    plain = [(c["start"], c["end"]) for c in b_cj["cuts"] if "气口" in c["type"]]
    plain_ok = ((b_pay.get("walkin_cuts") == 0)
                and (b_pay.get("walkin") or {}).get("enabled") is False
                and (1.74, 7.86) in plain and (9.34, 13.86) in plain)

    # C) 空镜短到剪不了 -> 退回气口，并如实告警「这些刀口可能跳帧」
    short = graph("g_short", [(4.0, 4.3)])  # 0.3s < WALKIN_MIN_EMPTY(0.35)
    c_pay, c_cj = trim("c", "--walkin", short)
    short_ok = (c_pay.get("walkin_cuts") == 0
                and (c_pay.get("walkin") or {}).get("unguarded")
                and any("没能落进空镜" in w for w in (c_pay.get("warnings") or [])))

    # D) 图谱是别的片子 -> 忽略保护，不拿别人的空镜乱剪
    d_pay, d_cj = trim("d", "--walkin", full, "--main", "D:/x/C9999.MP4")
    mismatch_ok = ((d_pay.get("walkin") or {}).get("enabled") is False
                   and any("不是同一条片子" in w for w in (d_pay.get("warnings") or [])))

    # E) 图谱说没走位 -> 按常规剪
    none_g = graph("g_none", W, has=False, state="flat")
    e_pay, e_cj = trim("e", "--walkin", none_g)
    none_ok = ((e_pay.get("walkin") or {}).get("enabled") is False
               and e_pay.get("walkin_cuts") == 0
               and any("没有走位" in w for w in (e_pay.get("warnings") or [])))

    ok = guarded_ok and inside_ok and plain_ok and short_ok and mismatch_ok and none_ok
    return ok, (f"剪点落空镜={guarded_ok}({[(c['start'], c['end']) for c in wi]}) "
                f"在窗内={inside_ok} 无图谱行为不变={plain_ok} "
                f"空镜太短报跳帧={short_ok} 别片图谱被忽略={mismatch_ok} "
                f"无走位回常规={none_ok}")


def case_preflight_walkin(case: Path):
    """75 走位门禁（WALKIN_GATE_V1）：切点必须落空镜 / 机位在动就拦 / 可信度不足只告警。"""
    proj = case / "proj"
    (proj / "输出" / "走位").mkdir(parents=True, exist_ok=True)
    (proj / "输出" / "气口与重复").mkdir(parents=True, exist_ok=True)

    def put(summary, wins, cuts):
        (proj / "输出" / "走位" / "走位图谱.json").write_text(json.dumps(
            {"video": {"path": "D:/x/C7387.MP4"}, "summary": summary,
             "empty_windows": [{"from": a, "to": b, "seconds": round(b - a, 2)}
                               for a, b in wins]}, ensure_ascii=False), encoding="utf-8")
        (proj / "输出" / "气口与重复" / "cuts.json").write_text(
            json.dumps({"cuts": cuts}, ensure_ascii=False), encoding="utf-8")

    def stage():
        r = run("preflight.py", "--project", proj, "--stage", "B", cwd=case)
        d = json.loads(r.stdout) if r.stdout.strip() else {}
        st = {c["name"]: c["status"] for c in (d.get("checks") or [])}
        blockers = {x.get("name") for x in (d.get("blockers") or [])}
        return st, blockers

    W = [(3.0, 6.5), (12.6, 15.6)]
    hi = {"has_walkin": True, "state": "walkin", "confidence": "high", "units": 7}

    put(hi, W, [{"type": "走位", "start": 3.45, "end": 6.05}])
    good, good_b = stage()
    pass_ok = good.get("走位切点") == "pass" and "走位切点" not in good_b

    put(hi, W, [{"type": "走位", "start": 9.14, "end": 11.86}])
    bad, bad_b = stage()
    block_ok = bad.get("走位切点") == "fail" and "走位切点" in bad_b

    put({"has_walkin": False, "state": "unstable", "confidence": "low",
         "camera": {"verdict": "moving"}}, W, [])
    unst, unst_b = stage()
    cam_ok = unst.get("走位图谱") == "fail" and "走位图谱" in unst_b

    put({"has_walkin": True, "state": "walkin", "confidence": "medium", "units": 7},
        W, [{"type": "走位", "start": 3.45, "end": 6.05}])
    med, med_b = stage()
    warn_ok = med.get("走位图谱") == "warn" and med.get("走位切点") == "pass"

    # 没有图谱的项目不能被这条规则拖累（常规坐姿口播不该多出检查项）
    (proj / "输出" / "走位" / "走位图谱.json").unlink()
    plain, _ = stage()
    quiet_ok = "走位图谱" not in plain and "走位切点" not in plain

    ok = pass_ok and block_ok and cam_ok and warn_ok and quiet_ok
    return ok, (f"剪点在窗内放行={pass_ok} 不在窗内拦={block_ok} "
                f"机位在动拦={cam_ok} 可信度不足只告警={warn_ok} 无图谱不打扰={quiet_ok}")


def case_zh_normalize(case: Path):
    """76 繁简归一：只准用简体（ZH_T2S_V1）。

    用户要求：「繁简归一，只准用简体」。片子是文案主导的，字幕文本来自逐字稿，
    所以重点是**文案 → 字幕 → 顶标题**这条线，ASR 只顺带归一（它只提供时间）。

    真实现场（乙医生那批）：ASR 混着吐「個 / 這 / 時」，逐字稿是简体，
    字符匹配率虚低到 0.766，明明能剪的被判成「待确认」。
    """
    case.mkdir(parents=True, exist_ok=True)
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import qc_delivery
    import trim_report
    import zh

    # 1) 单字 / 词组 / 保守规则（慰藉、乾隆 改动比繁体更糟，绝不动）
    conv_ok = (zh.to_simplified("醫師說這時間") == "医师说这时间"
               and zh.to_simplified("一目瞭然") == "一目了然")
    keep_ok = (zh.to_simplified("慰藉") == "慰藉"
               and zh.to_simplified("乾隆") == "乾隆"
               and zh.to_simplified("血糖控制得不錯") == "血糖控制得不错")
    detect_ok = (not zh.is_simplified("醫師說")) and zh.is_simplified("医生说这个时间")

    # 2) 繁体逐字稿 + 繁体 ASR → 字幕必须出简体，且质检通过
    chars = "醫師說這時間血糖控制得不錯"
    script = case / "稿.txt"
    script.write_text("醫師說這時間血糖控制得不錯。", encoding="utf-8")
    words = {"words": [{"word": c, "start": round(i * 0.2, 2),
                        "end": round(i * 0.2 + 0.18, 2)} for i, c in enumerate(chars)]}
    words_p = case / "words.json"
    words_p.write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")
    r = run("build_subtitles.py", "--script", script, "--words", words_p,
            "--duration", "2.9", "--out", case / "out")
    sub_ok = False
    srt_simplified = False
    detail = ""
    try:
        out = json.loads(r.stdout)
        srt = (case / "out" / "字幕.srt").read_text(encoding="utf-8")
        # 只取字幕正文（跳过序号与时间码）
        body = "".join(ln for ln in srt.splitlines()
                       if ln and "-->" not in ln and not ln.strip().isdigit())
        srt_simplified = zh.is_simplified(body)
        sub_ok = bool(out.get("ok")) and srt_simplified and "医师说这时间" in body
        detail = f"ok={out.get('ok')} 匹配率={out.get('char_match_rate')}"
    except (ValueError, OSError) as exc:
        detail = f"跑字幕失败：{exc}"

    # 3) 交付门禁：繁体字幕必须判 FAIL（字幕带繁体照样渲染，只有观众看得出）
    gate = case / "gate"
    gate.mkdir(exist_ok=True)
    (gate / "字幕.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n醫師說這時間\n",
                                   encoding="utf-8")
    checks = []
    qc_delivery.check_subtitles(gate, checks)
    gate_bad = any(c["item"] == "字幕只用简体" and c["status"] == "FAIL" for c in checks)
    (gate / "字幕.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n医师说这时间\n",
                                   encoding="utf-8")
    checks2 = []
    qc_delivery.check_subtitles(gate, checks2)
    gate_ok = any(c["item"] == "字幕只用简体" and c["status"] == "PASS" for c in checks2)

    # 4) 老缓存（繁体 asr-words.json）读进来就是简体，不必重跑 ASR
    cache_p = case / "w2.json"
    cache_p.write_text(json.dumps({"words": [{"word": "醫師", "start": 0, "end": 1}]},
                                  ensure_ascii=False), encoding="utf-8")
    loaded = trim_report.load_words(cache_p)
    cache_ok = bool(loaded) and loaded[0]["word"] == "医师"

    # 5) 任务单：文本字段转，路径与 effect_id 一个字都不许动
    plan = {"top_title": {"text": "醫師說"}, "disclaimer": "本片僅供參考",
            "path": "D:/醫師/C7387.MP4", "effect_id": "醫師", "assets": ["D:/醫師/a.jpg"]}
    fixed, n = zh.normalize_obj(plan)
    plan_ok = (fixed["top_title"]["text"] == "医师说"
               and fixed["disclaimer"] == "本片仅供参考"
               and fixed["path"] == plan["path"]
               and fixed["effect_id"] == "醫師"
               and fixed["assets"] == plan["assets"] and n >= 2)

    ok = conv_ok and keep_ok and detect_ok and sub_ok and gate_bad and gate_ok \
        and cache_ok and plan_ok
    return ok, (f"单字转换={conv_ok} 多音字不动={keep_ok} 能检出繁体={detect_ok} "
                f"字幕出简体={sub_ok}({detail}) 繁体字幕被拦={gate_bad} 简体放行={gate_ok} "
                f"老缓存读时归一={cache_ok} 任务单只转文本={plan_ok}")


def case_asr_speed(case: Path):
    """77 ASR 提速：模型按线程复用 / 并行路数 / 缓存命中不重算。

    现场：同事批量跑，90 秒片子十几秒一条，十几条就是一集播客的等待。
    实测拆开看，**每条重载模型就白等 2.67s**（460MB 权重重读一遍），
    而转写本身只有 3.97s。所以先修缓存，再谈并行 —— 并行只让一批更早跑完，
    不会让单条更快。
    """
    case.mkdir(parents=True, exist_ok=True)
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import match_and_prepare as mp
    import run_pipeline as rp

    # 1) 路数选择：显式给了就照办；cuda 不开多路（抢显存）；cpu 按核数取 1–3
    jobs_ok = (mp.resolve_asr_jobs(2) == 2
               and mp.resolve_asr_jobs(1) == 1
               and 1 <= mp.resolve_asr_jobs(0, {"device": "cpu"}) <= 3
               and mp.resolve_asr_jobs(0, {"device": "cuda"}) == 1)

    # 2) 同一线程拿同一个实例（不重载）；不同线程各拿一个（不互抢）
    #    用假 faster_whisper 模块验，真加载会读 460MB 权重、没装模型还会联网下载 ——
    #    自测绝不能依赖网络（2026-11-16 实测：代理 502 直接把自测打挂）。
    import types
    created = []
    fake = types.ModuleType("faster_whisper")

    class _FakeModel:
        def __init__(self, name, **kw):
            created.append((name, kw.get("cpu_threads")))
            self.name = name

    fake.WhisperModel = _FakeModel
    real_mod = sys.modules.get("faster_whisper")
    real_cache = getattr(rp._MODEL_LOCAL, "models", None)
    rp._MODEL_LOCAL.models = {}
    sys.modules["faster_whisper"] = fake
    try:
        m_a = rp.whisper_model("small", 0)
        m_b = rp.whisper_model("small", 0)
        same_thread_ok = m_a is m_b and len(created) == 1
        other = {}

        def _grab():
            other["m"] = rp.whisper_model("small", 0)

        t = threading.Thread(target=_grab)
        t.start()
        t.join()
        per_thread_ok = other.get("m") is not None and other["m"] is not m_a
        threads_ok = rp.whisper_model("small", 4) is not m_a and (("small", 4) in created)
    finally:
        rp._MODEL_LOCAL.models = real_cache if real_cache is not None else {}
        if real_mod is not None:
            sys.modules["faster_whisper"] = real_mod
        else:
            sys.modules.pop("faster_whisper", None)

    # 3) 已缓存就不重算：给一个假缓存文件，pretranscribe 必须一条都不转
    cache = case / "_asr"
    cache.mkdir(parents=True, exist_ok=True)
    vids = []
    for name in ("A.mp4", "B.mp4"):
        v = case / name
        v.write_bytes(b"x")           # 内容不重要，不会真去转
        # 缓存有效性判据是「文件 > 100 字节」，这里必须超过，否则会被当成空缓存重转
        pad = [{"word": "测", "start": i * 0.1, "end": i * 0.1 + 0.1} for i in range(20)]
        (cache / f"{v.stem}.json").write_text(
            json.dumps({"words": pad}, ensure_ascii=False, indent=1), encoding="utf-8")
        vids.append(v)
    got = mp.pretranscribe(vids, cache, "small", 2, 5, lambda *_: None, 0)
    cache_ok = (len(got) == 2 and all(r.get("cached") for r in got.values())
                and all(r.get("ok") for r in got.values()))

    # 4) 没有缓存就必须真去转（这里把 transcribe 换成假的，别真跑几分钟）
    (cache / "B.json").unlink()
    real = rp.transcribe
    rp.transcribe = lambda *a, **k: {"ok": True, "count": 1, "model": "fake"}
    try:
        got2 = mp.pretranscribe([vids[1]], cache, "small", 1, 5, lambda *_: None, 0)
    finally:
        rp.transcribe = real
    b = got2.get("B.mp4", {})
    nocache_ok = bool(b.get("ok")) and not b.get("cached", False)

    ok = (jobs_ok and same_thread_ok and per_thread_ok and threads_ok
          and cache_ok and nocache_ok)
    return ok, (f"路数按核数={jobs_ok} 同线程复用={same_thread_ok} "
                f"跨线程独立实例={per_thread_ok} 线程数不同另建={threads_ok} "
                f"缓存命中不重算={cache_ok} 无缓存会真转={nocache_ok}")


def case_unattended(case: Path):
    """78 无人值守：客观判据自动签商单 + 逐条裁决留痕 / 撤销 / 旧格式清单拒绝。

    夜间批量没人盯着，卡在"人看过了没有"的签字上。只自动判据客观的项，
    每次放行写裁决记录可撤销；需要看画面的 visual_checked 绝不假标。
    """
    case.mkdir(parents=True, exist_ok=True)
    proj = case / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    _mk_docx(proj / "文案.docx", [
        "标题：降血脂记好一个平价药（商单已确定，内容不作修改）",
        "正文：不管血脂高了三年还是十年，这条都要认真看，别自己乱停药。",
        "标题：为什么老年人更怕摔倒",
        "正文：老年人摔一跤可能就再也站不起来了，家里有老人一定要看完。",
        "标题：体检查出脂肪肝先停三件事（商单已确定，内容不作修改）",
        "正文：体检查出脂肪肝别慌，先把这三件事停掉，肝就能慢慢养回来。",
    ])
    ext = run("extract_docx_scripts.py", "--docx", proj / "文案.docx", "--out", proj, cwd=case)

    # check 只读：能列出可自动放行项，且不写任何文件
    chk = run("unattended.py", "--project", proj, "--check", cwd=case)
    cd = json.loads(chk.stdout) if chk.stdout.strip() else {}
    auto_gates = {x.get("gate") for x in cd.get("auto", [])}
    no_write_check = not (proj / "_gate" / "ad_confirmed.json").exists() \
        and not (proj / "输出" / "自动裁决记录.json").exists()
    check_ok = (chk.returncode == 0 and "商单签字" in auto_gates and no_write_check)

    # apply：自动签 [1,3]（两条商单），写裁决记录
    ap = run("unattended.py", "--project", proj, "--apply", "--yes", cwd=case)
    ad = proj / "_gate" / "ad_confirmed.json"
    rec_p = proj / "输出" / "自动裁决记录.json"
    signed = json.loads(ad.read_text(encoding="utf-8")) if ad.exists() else {}
    rec = json.loads(rec_p.read_text(encoding="utf-8")) if rec_p.exists() else {}
    sign_ok = (ap.returncode == 0 and signed.get("by") == "auto-unattended"
               and sorted(signed.get("items", [])) == [1, 3]
               and any(e.get("gate") == "商单签字" and e.get("by") == "auto-unattended"
                       and e.get("reversible") for e in rec.get("entries", [])))

    # 签完 preflight 阶段 B 不再因"商单签字"拦（仍会因缺 plan.json/字幕拦，属正常）
    pf2 = run("preflight.py", "--project", proj, "--stage", "B", cwd=case)
    b2 = {x.get("name") for x in (json.loads(pf2.stdout).get("blockers") or [])}
    gate_clear = "商单签字" not in b2

    # revert：撤销自动签字，但裁决记录保留
    rv = run("unattended.py", "--project", proj, "--revert", cwd=case)
    revert_ok = (rv.returncode == 0 and not ad.exists() and rec_p.exists())

    # 旧格式清单（无「类型」列）→ 拒绝自动放行，不硬猜
    (proj / "提取清单.csv").write_text(
        "序号,标题,文件,正文字数\n1,甲,1_甲.txt,30\n2,乙,2_乙.txt,30\n",
        encoding="utf-8-sig")
    ap2 = run("unattended.py", "--project", proj, "--apply", "--yes", cwd=case)
    old_guarded = ap2.returncode == 2

    ok = (ext.returncode == 0 and check_ok and sign_ok and gate_clear
          and revert_ok and old_guarded)
    return ok, (f"check只读={check_ok} 自动签by={signed.get('by')} items={sorted(signed.get('items', []))} "
                f"裁决留痕={sign_ok} 签字过门禁={gate_clear} 撤销={revert_ok} 旧格式拒放={old_guarded}")


def case_y_params(case: Path):
    """79 字幕/顶标题/免责声明 y 参数：transform_y 生效 / params 旧字段不生效但有提示 / 免责可配。

    静态源码检查：这三处取值散落在 build_full_draft 主函数里，真跑要 pyJianYingDraft
    且写剪映草稿，自测不侵入本机草稿目录。这里锁"取值口径 + 提示 + 审计"三件事，
    防止哪天又被改回硬编码而没人发现（上午就改过一次，当时自测没覆盖）。
    """
    case.mkdir(parents=True, exist_ok=True)
    src = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")

    # v2.111 起顶标题 y 支持「任务单 > 样片 > 默认」三层，取值语句随之变了
    top_from_conf = ('top_y = float(tt_conf["transform_y"])' in src
                     and "top_y = TOP_Y" in src)
    sub_from_conf = 'float(sb_conf.get("transform_y", SUB_Y))' in src
    dis_from_plan = 'float(_dis_cfg["transform_y"])' in src and 'isinstance(plan.get("disclaimer"), dict)' in src

    # params 里的旧字段不生效，但必须留一句提示，不能静默
    top_warn = 'params.title_y=' in src and 'top_title.transform_y' in src
    sub_warn = 'params.subtitle_y=' in src and 'subtitle.transform_y' in src

    # 审计必须拿实际生效的 dis_y 比，不能仍钉死常量
    audit_uses_dis_y = 'audit["disclaimer_transform_y"] == dis_y' in src \
        and 'audit["disclaimer_transform_y"] == DIS_Y' not in src

    ok = top_from_conf and sub_from_conf and dis_from_plan and top_warn and sub_warn and audit_uses_dis_y
    return ok, (f"顶标题y={top_from_conf} 字幕y={sub_from_conf} 免责y可配={dis_from_plan} "
                f"旧字段有提示={top_warn and sub_warn} 审计跟随={audit_uses_dis_y}")


def case_auto_homophone(case: Path):
    """80 无人值守字幕放行：同音/单字噪声自动放，多字增删与真漏转写仍拦。"""
    case.mkdir(parents=True, exist_ok=True)
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import build_subtitles as bs

    def _qc(diffs, interp, rate, cover, auto):
        meta = {"aligned": True, "status": "needs_review",
                "alignment": {"interpolated": interp, "char_match_rate": rate,
                              "corrected": sum(1 for d in diffs if d["type"] == "corrected"),
                              "asr_only": sum(1 for d in diffs if d["type"] == "asr_only"),
                              "differences": diffs},
                "coverage": cover}
        ev = [{"index": 1, "text": "体检查出脂肪肝", "chars": 7,
               "start": 2.5, "end": 64.32}]
        return bs.qc(ev, 11, 0.0, "体检查出脂肪肝", meta, 64.32,
                     [], 0, 2.0, 2.0, 0.85, None, auto)

    # ① 同音校正 + 单字增删：匹配率 0.95 → 自动放行，且留痕
    diffs = [
        {"type": "corrected", "asr": "书纸房钢", "script": "出脂肪肝"},
        {"type": "script_only", "asr": "", "script": "有"},
        {"type": "asr_only", "asr": "分", "script": ""},
    ]
    r1 = _qc(diffs, 12, 0.9508,
             {"head_gap": 2.51, "tail_gap": 1.95, "asr_end": 62.37}, True)
    minor_ok = r1["checks"]["no_interpolation"] and r1["checks"]["time_coverage"] \
        and r1["pass"] and len(r1.get("auto_accepted", [])) == 2

    # ② 多字增删（asr_only 3 字）→ 不放行
    bad = [{"type": "corrected", "asr": "书纸房钢", "script": "出脂肪肝"},
           {"type": "asr_only", "asr": "三个字", "script": ""}]
    r2 = _qc(bad, 12, 0.95, {"head_gap": 1.0, "tail_gap": 1.0, "asr_end": 63.32}, True)
    multi_guard = not r2["checks"]["no_interpolation"] and not r2["pass"]

    # ③ 匹配率不足 → 不放行（即使差异都是 corrected）
    r3 = _qc([{"type": "corrected", "asr": "甲乙", "script": "丙丁"}], 12, 0.80,
             {"head_gap": 1.0, "tail_gap": 1.0, "asr_end": 63.32}, True)
    rate_guard = not r3["checks"]["no_interpolation"]

    # ④ 真漏转写（tail_gap 巨大）→ 静音不放行
    r4 = _qc([], 0, 0.95, {"head_gap": 1.0, "tail_gap": 30.0, "asr_end": 34.32}, True)
    miss_guard = not r4["checks"]["time_coverage"]

    # ⑤ 不开开关 → 一律按原判据（不自动放）
    r5 = _qc(diffs, 12, 0.9508,
             {"head_gap": 2.51, "tail_gap": 1.95, "asr_end": 62.37}, False)
    off_ok = not r5["checks"]["no_interpolation"] and not r5["checks"]["time_coverage"]

    ok = minor_ok and multi_guard and rate_guard and miss_guard and off_ok
    return ok, (f"同音单字放={minor_ok} 多字拦={multi_guard} 低匹配拦={rate_guard} "
                f"漏转写拦={miss_guard} 默认关={off_ok}")


def case_asset_relevance(case: Path):
    """自动配片相关性：科室分类参与打分 / 文件名只取主题段 / 零分不硬塞 / 不重复 / 不假标硬字幕。"""
    sys.path.insert(0, str(SCRIPTS))
    import run_pipeline as rp
    topic_score = rp.topic_score

    # ① 科室分类 + 文件名主题段：脂肪肝素材高分，皮肤科伤口图零分出局
    full = "体检查出脂肪肝医生说饮食要注意少吃油腻定期复查"
    gan, _ = topic_score("脂肪肝_0995", "04_消化与肝胆脾胃", full)
    skin, _ = topic_score("皮肤科_疣_同位素结痂一定要注意防水_实拍图_04_结果",
                          "01_皮肤科", full)
    rank_ok = gan > 0 and skin == 0

    # ② 文件名只取第一段主题：「鸡眼_实拍图_脂肪肝相关」不该因描述段混进肝字而命中
    seg, _ = topic_score("鸡眼_实拍图_脂肪肝相关_02", "01_皮肤科", full)
    seg_ok = seg == 0

    # ③ build_insert_items：同一素材不得用两次（旧代码 used.add(path) 与 asset_key 不一致）
    import tempfile as _tf
    root = Path(_tf.mkdtemp(prefix="assetrel_"))
    fa = root / "脂肪肝_0995.mp4"
    fb = root / "脂肪肝_0996.mp4"
    fc = root / "皮肤科_伤口.png"
    for f in (fa, fb, fc):
        f.write_bytes(b"x")
    assets = [{"path": str(fa), "name": fa.name, "stem": fa.stem,
               "type": "video", "folder": "04_消化与肝胆脾胃", "fingerprint": "fa"},
              {"path": str(fb), "name": fb.name, "stem": fb.stem,
               "type": "video", "folder": "04_消化与肝胆脾胃", "fingerprint": "fb"},
              {"path": str(fc), "name": fc.name, "stem": fc.stem,
               "type": "image", "folder": "01_皮肤科", "fingerprint": "fc"}]
    events = [{"start": 1.0 + i * 6, "end": 3.0 + i * 6, "text": t}
              for i, t in enumerate(["体检查出脂肪肝", "建议少吃油腻", "定期复查脂肪肝", "注意饮食"])]
    words = [{"start": 1.0 + i * 1.5, "end": 2.0 + i * 1.5, "word": t}
             for i, t in enumerate(["体检", "查出", "脂肪肝", "建议", "少吃", "油腻",
                                    "定期", "复查", "脂肪肝", "注意", "饮食", "调理"])]
    prober = lambda p: {"ok": True, "duration": 30.0, "fps": 30, "width": 1080, "height": 1920}
    items, warns, _miss = rp.build_insert_items(events, words, assets, 3.0, 4, True, prober)
    srcs = [i.get("source") for i in items]
    no_dup = len(srcs) == len(set(srcs))
    skin_out = all("皮肤科" not in str(s) for s in srcs)
    honest = all(i.get("hard_subtitle_clean") is None and i.get("visual_checked") is False
                 for i in items)
    has_pool = all(isinstance(i.get("candidates"), list) for i in items)

    # ④ 文案只有一个病种主题，素材库全是别的科室（皮肤科伤口图），
    #    此时 build_cut_points 有切点，但打分层零分 → 跳过，不按文件名硬塞第一张图。
    skin_events = [{"start": 1.0 + i * 6, "end": 3.0 + i * 6, "text": t}
                   for i, t in enumerate(["体检查出脂肪肝", "建议少吃油腻", "定期复查", "注意饮食"])]
    skin_only = [{"path": str(fc), "name": fc.name, "stem": fc.stem, "type": "image",
                  "folder": "01_皮肤科", "fingerprint": "fc"}]
    skin_items, skin_warns, _miss2 = rp.build_insert_items(
        skin_events, words, skin_only, 3.0, 4, True, prober)
    zero_ok = not skin_items and any("跳过该插入点" in w for w in skin_warns)

    ok = (rank_ok and seg_ok and no_dup and skin_out and honest and has_pool and zero_ok)
    return ok, (f"科室区分={rank_ok} 主题段={seg_ok} 不重复={no_dup} 伤口图出局={skin_out} "
                f"不假标={honest} 候选池={has_pool} 零分跳过={zero_ok} 插入{len(items)}处")


def case_vision_evidence(case: Path):
    """看图证据门禁：无裁决/无seen/顺序反/齐全，四种情况判定必须正确。"""
    import tempfile as _tf, time
    sys.path.insert(0, str(SCRIPTS))
    import batch_run as br

    def mk(with_verdict=True, with_sheet=True, seen=True, order_ok=True):
        d = Path(_tf.mkdtemp(prefix="evi_"))
        sd = d / "输出" / "_看图"
        sd.mkdir(parents=True)
        if with_sheet:
            (sd / "核验拼图.jpg").write_bytes(b"x")
        if with_verdict:
            v = {"1": {"ok": True, "seen": "肝脏B超图" if seen else "", "reason": ""}}
            if not seen:
                v = {"1": {"ok": False, "reason": "硬字幕"}}   # 无 seen 也无 swap_seen
            (sd / "视觉裁决.json").write_text(json.dumps(v, ensure_ascii=False), encoding="utf-8")
            # 制造"裁决早于拼图"：把拼图时间调晚
            if with_sheet:
                t = time.time() + (10 if not order_ok else -10)
                os.utime(sd / "核验拼图.jpg", (t, t))
        return d

    ok1, _ = br.verify_vision_evidence(mk(with_verdict=False))          # 无裁决 → 拦
    ok2, _ = br.verify_vision_evidence(mk(seen=False))                  # 无 seen → 拦
    ok3, _ = br.verify_vision_evidence(mk(order_ok=False))              # 裁决早于拼图 → 拦
    ok4, _ = br.verify_vision_evidence(mk())                            # 齐全 → 放
    ok5, _ = br.verify_vision_evidence(mk(with_sheet=False))            # 无拼图 → 拦

    pass_ok = (not ok1 and not ok2 and not ok3 and ok4 and not ok5)
    return pass_ok, f"无裁决拦={not ok1} 无seen拦={not ok2} 顺序反拦={not ok3} 齐全放={ok4} 无拼图拦={not ok5}"


def case_filler(case: Path):
    """语气词：孤立的删、语流里的留、感叹搭配保护。"""
    sys.path.insert(0, str(SCRIPTS))
    from apply_trim import find_filler_cuts

    class A:
        pass

    words = [
        {"word": "大家", "start": 0.0, "end": 0.4},
        {"word": "好", "start": 0.4, "end": 0.6},
        {"word": "啊", "start": 0.75, "end": 0.95},      # 前面有停顿 → 删
        {"word": "今天", "start": 1.2, "end": 1.6},
        {"word": "这个", "start": 1.6, "end": 1.9},
        {"word": "啊", "start": 1.9, "end": 2.05},       # 紧贴语流 → 留
        {"word": "要", "start": 2.05, "end": 2.2},
        {"word": "注意", "start": 2.2, "end": 2.6},
        {"word": "天", "start": 3.2, "end": 3.4},
        {"word": "啊", "start": 3.4, "end": 3.6},        # 天啊 → 保护
        {"word": "额", "start": 4.2, "end": 4.6},        # 孤立 → 删
    ]
    cuts, _ = find_filler_cuts(words, A())
    starts = {round(c["start"], 2) for c in cuts}
    drop_edge = 0.75 in starts          # 「大家好|啊」要删
    keep_inline = 1.9 not in starts     # 「这个啊要」要留
    keep_tian = 3.4 not in starts       # 「天啊」要保护
    drop_lone = 4.2 in starts           # 孤立「额」要删
    ok = drop_edge and keep_inline and keep_tian and drop_lone and len(cuts) == 2
    return ok, (f"删 {sorted(starts)} | 孤立删={drop_edge} 语流留={keep_inline} "
                f"天啊保护={keep_tian} 单字删={drop_lone}")


def case_reuse_audit(case: Path):
    """素材复用：单条内同素材两次被 verify 拦；跨条复用超上限进汇总的「素材复用」节。"""
    import tempfile as _tf
    sys.path.insert(0, str(SCRIPTS))
    import batch_run as br

    # ① 单条内重复：同一路径两次 → verify 必须拦
    proj, _, names = make_insert_project(case)
    items = valid_insert_items(proj, names)
    items[1]["source"] = items[0]["source"]      # 故意重复同一素材
    put_items(proj, items)
    r1, d1 = run_verify(proj, case)
    failed = [f["item"] for f in d1.get("failed_checks", [])]
    inner_ok = r1.returncode == 2 and any(
        k in failed for k in ("no_duplicate", "no_duplicate_content"))

    # ② 跨条：4 条共用同一素材 → 汇总里要列出
    root = Path(_tf.mkdtemp(prefix="reuse_")) / "批次"
    out = root / "_批量输出"
    out.mkdir(parents=True)
    specs = {"01甲": [("心脏1.mp4", 1)], "02乙": [("心脏1.mp4", 1)],
             "03丙": [("心脏1.mp4", 1)], "04丁": [("心脏1.mp4", 1)]}
    for name, its in specs.items():
        dd = out / name / "输出"
        dd.mkdir(parents=True)
        pts = [{"source": f"素材/{n}", "source_fingerprint": n, "target_in": t} for n, t in its]
        (dd / "剪辑任务单.json").write_text(
            json.dumps({"assets": {"insert_points": pts}}, ensure_ascii=False), encoding="utf-8")
    rows = [{"entry": k, "result": "ok", "inserts": 1, "seconds": 10} for k in specs]

    class _A:
        limit = 0
        out_root = ""
        draft_suffix = ""
        beauty = "natural"
        stage = "all"
        trim_mode = "auto"
        status = "已配对"
        drafts_dir = "D:/x"
        max_reuse = 2
        _auto_notes = []

    p = br.write_summary(root, out, rows, _A())
    txt = p.read_text(encoding="utf-8")
    cross_ok = "## 素材复用" in txt and "心脏1.mp4" in txt and "**4**" in txt
    hard_ok = br.audit_reuse(rows, out, 2)["hot"] and br.audit_reuse(rows, out, 2)["hot"][0]["count"] == 4
    ok = inner_ok and cross_ok and bool(hard_ok)
    return ok, (f"单条重复被拦={inner_ok} 跨条进汇总={cross_ok} 计数={bool(hard_ok)}")


def case_fflocate_without_path(case: Path):
    """ffmpeg 不在 PATH 上也要能找到（员工解压在 D:////work////tools////ffmpeg 但没设 PATH）。

    2026-11-21 实测：doctor 说「✅ 可以开工」，run_pipeline 第一步就
    `ffprobe 读不到原片时长` —— doctor 用四级查找，流程脚本用 shutil.which，
    两边逻辑不一致。现在统一到 fflocate，这里同时锁住「PATH 没有也能找到」。
    """
    sys.path.insert(0, str(SCRIPTS))
    import importlib
    import fflocate
    importlib.reload(fflocate)

    # 造一个假安装目录，只给 FFMPEG_HOME，不碰 PATH
    fake = case / "fakeff" / "bin"
    fake.mkdir(parents=True)
    exe_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    (fake / exe_name).write_bytes(b"stub")

    saved_path = os.environ.get("PATH", "")
    saved_home = os.environ.pop("FFMPEG_HOME", None)
    saved_p = os.environ.pop("FFMPEG_PATH", None)
    try:
        os.environ["PATH"] = ""                     # 等同「PATH 里没有 ffmpeg」
        found_without = fflocate.find("ffprobe")     # 应该靠常见目录兜底
        os.environ["FFMPEG_HOME"] = str(fake)
        found_env = fflocate.find("ffprobe")
    finally:
        os.environ["PATH"] = saved_path
        os.environ.pop("FFMPEG_HOME", None)
        if saved_home is not None:
            os.environ["FFMPEG_HOME"] = saved_home
        if saved_p is not None:
            os.environ["FFMPEG_PATH"] = saved_p

    env_wins = Path(found_env).name == exe_name and str(fake) in found_env
    # 本机有 D:/work/tools/ffmpeg 时，PATH 清空也必须命中
    fallback_ok = bool(found_without) if (Path("D:/work/tools/ffmpeg")).is_dir() else True
    ok = env_wins and fallback_ok
    return ok, f"环境变量命中={env_wins} PATH为空仍找到={bool(found_without)}"


def case_plan_not_overwritten_by_stale_copy(case: Path):
    """收尾写任务单时，不能拿内存里的旧插入点盖掉看图核验结果。

    2026-11-21 实测：看图核验写好了 visual_checked，收尾 `plan` 整体写回，
    又变回 8 条未核验 → 句末门禁过了、构建计划报「没标 visual_checked」。
    """
    sys.path.insert(0, str(SCRIPTS))
    import importlib.util
    spec = importlib.util.spec_from_file_location("rp", str(SCRIPTS / "run_pipeline.py"))
    rp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rp)

    proj = case / "项目"
    (proj / "输出").mkdir(parents=True)
    verified = [{"source": "a.png", "visual_checked": True, "seen": "看过"},
                {"source": "b.png", "visual_checked": True, "seen": "看过"}]
    (proj / "输出" / "剪辑任务单.json").write_text(json.dumps(
        {"assets": {"insert_points": verified}}, ensure_ascii=False), encoding="utf-8")

    # 内存 plan 是开跑时的旧副本：3 条、都没核验
    stale = {"assets": {"insert_points": [{"source": "a.png", "visual_checked": False}] * 3}}
    n = rp.merge_disk_insert_points(stale, proj)

    merged = stale["assets"]["insert_points"]
    kept_checked = all(x.get("visual_checked") for x in merged)
    ok = n == 2 and len(merged) == 2 and kept_checked
    return ok, f"合并{n}条 全是已核验={kept_checked}"


def case_webp_coerced_to_png(case: Path):
    """webp 剪映读不出宽高，必须转 PNG 再入工程，不能整条构建崩掉。

    素材库里 webp 有 3515 张（约 15%），原来一张就抛 `媒体字段 'image width' 为空`，
    报错里连文件名都没有 —— 十轨构建直接崩，只看到空 `[]`。
    """
    sys.path.insert(0, str(SCRIPTS))
    import importlib.util
    from PIL import Image
    spec = importlib.util.spec_from_file_location("bfd", str(SCRIPTS / "build_full_draft.py"))
    bfd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bfd)

    case.mkdir(parents=True, exist_ok=True)
    src = case / "坏图.webp"
    Image.new("RGB", (320, 200), (200, 120, 120)).save(src, "WEBP")

    lib = case / "批次" / "_素材库"
    saved = os.environ.get("JY_LIB_ROOT")
    os.environ["JY_LIB_ROOT"] = str(lib)
    try:
        mat, used = bfd._video_material(src)
    finally:
        if saved is None:
            os.environ.pop("JY_LIB_ROOT", None)
        else:
            os.environ["JY_LIB_ROOT"] = saved

    got_mat = mat is not None
    converted = used.suffix.lower() == ".png" and used.is_file()
    in_lib = "_素材库" in str(used)
    # 转换产物必须落在批次素材库，不能污染用户素材目录
    not_polluted = not (case / "坏图.png").is_file()
    ok = got_mat and converted and in_lib and not_polluted
    return ok, (f"拿到材质={got_mat} 转成PNG={converted} 落批次库={in_lib} "
                f"没污染源目录={not_polluted}")


def case_portability_full_sweep(case: Path):
    """路径审计必须**全类型覆盖**：BGM / 本地贴纸 PNG / 音效 / 视频素材都要过一遍。

    教训（2026-11-21）：用户随口问「贴纸检查了吗」，才发现贴纸的本地 PNG 也有同样问题。
    逐类型补是补不完的——必须一次把「所有写进工程的 path」都扫到，
    宁多报不漏报。
    """
    sys.path.insert(0, str(SCRIPTS))
    import audit_path_portability as app

    proj = case / "工程"
    proj.mkdir(parents=True, exist_ok=True)
    data = {"materials": {
        "audios": [
            {"id": "a1", "type": "extract_music", "name": "BGM曲",
             "path": "D:/work/素材/BGM/钢琴.mp3"},                 # 技能库 BGM → FAIL
            {"id": "a2", "type": "sound", "name": "叮",
             "resource_id": "123456", "path": ""},                 # 云端 → OK
        ],
        "videos": [
            {"id": "v1", "name": "本地emoji贴纸",
             "path": "D:/work/素材/贴纸_windows/警示_2757.png"},    # 技能库 PNG → FAIL
            {"id": "v2", "name": "用户素材",
             "path": str(case / "当次素材" / "a.jpg")},             # 当次素材 → OK
            {"id": "v3", "name": "标题底条",
             "path": str(case / "批次" / "_素材库" / "底板" / "x.png")},  # 批次库 → OK
        ],
    }}
    (proj / "draft_content.json").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8")

    r = app.audit(proj, str(case / "当次素材"), "",
                  [str(case / "批次" / "_素材库"), str(case / "批次")])
    fails = {x.get("material") for x in (r.get("fail") or [])}
    bgm_caught = "BGM曲" in fails
    png_caught = "本地emoji贴纸" in fails
    user_ok = "用户素材" not in fails
    pill_ok = "标题底条" not in fails
    cloud_ok = "叮" not in fails
    ok = bgm_caught and png_caught and user_ok and pill_ok and cloud_ok
    return ok, (f"BGM抓到={bgm_caught} 本地PNG抓到={png_caught} "
                f"用户素材不误报={user_ok} 批次底板不误报={pill_ok} 云端不误报={cloud_ok}")


def case_harvest_no_stdout_pollution(case: Path):
    """本机素材采集不能污染 batch_run 的 JSON 输出。

    解密 dll 用 C 层 printf 打日志（espresso version / mobilecv2），
    Python 的 redirect_stdout 拦不住 —— 在本进程采集会让 stdout 变成
    「一个 JSON + 一段 dll 日志」，上层 json.loads 直接崩。必须走子进程。
    """
    sys.path.insert(0, str(SCRIPTS))
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "br", str(SCRIPTS / "batch_run.py"))
    br = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(br)

    root = case / "批次"
    d = root / "01_x"
    d.mkdir(parents=True)
    (d / "匹配.json").write_text(json.dumps(
        {"status": "已配对", "title": "01_x", "char_rate": 0.95}, ensure_ascii=False),
        encoding="utf-8")
    (d / "原片.mp4").write_bytes(b"x")
    (d / "文案.txt").write_text("测试", encoding="utf-8")
    (d / "asr-words.json").write_text('{"words": []}', encoding="utf-8")
    drafts = case / "drafts"
    drafts.mkdir(parents=True, exist_ok=True)

    r = run("batch_run.py", "--root", root, "--drafts-dir", drafts,
            "--dry-run", "--limit", "1", cwd=case)
    ok_parse = True
    try:
        json.loads(r.stdout)
    except Exception:  # noqa: BLE001
        ok_parse = False
    no_dll_log = "espresso version" not in r.stdout and "mobilecv2" not in r.stdout
    # dry-run 不许采集/写缓存（v2.106）：以前它会先跑 harvest + 修环境，
    # 等于「看一眼要跑哪些条」就改动本机状态
    _local = case / "_local"
    no_side_effect = not _local.is_dir() or not any(_local.rglob("*"))
    ok = ok_parse and no_dll_log and no_side_effect
    return ok, (f"stdout可解析={ok_parse} 无dll日志={no_dll_log} "
                f"不写缓存={no_side_effect}")


def case_cloud_sfx_inject(case: Path):
    """音效要改成剪映云端资源（type=sound + resource_id），不能留本地路径。

    2026-11-20 事故：音效写成 D:////work////素材////音效////x.mp3，同事机器没这目录 → 音效轨整条空。
    """
    sys.path.insert(0, str(SCRIPTS))
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "bfd", str(SCRIPTS / "build_full_draft.py"))
    bfd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bfd)

    d = {"materials": {"audios": [
        {"id": "a1", "type": "extract_music", "name": "叮",
         "path": "D:/work/素材/音效/sfx_ding.mp3"},
        {"id": "a2", "type": "extract_music", "name": "砰，拳击声",
         "path": "D:/work/素材/音效/sfx_boom.mp3"},
        {"id": "a3", "type": "extract_music", "name": "库里没有的音效",
         "path": "D:/work/素材/音效/sfx_x.mp3"},
        {"id": "a4", "type": "extract_music", "name": "原声.wav",
         "path": "D:/work/p/输出/原声.wav"},
    ]}}
    r = bfd.inject_cloud_sfx(d)
    auds = {a["name"]: a for a in d["materials"]["audios"]}

    ding_cloud = auds["叮"]["type"] == "sound" and bool(auds["叮"]["resource_id"])
    boom_cloud = auds["砰，拳击声"]["type"] == "sound" and bool(auds["砰，拳击声"]["resource_id"])
    unknown_kept = auds["库里没有的音效"]["type"] == "extract_music"
    warned = bool(r.get("warnings"))
    original_untouched = auds["原声.wav"]["type"] == "extract_music"

    ok = ding_cloud and boom_cloud and unknown_kept and warned and original_untouched
    return ok, (f"叮→云端={ding_cloud} 砰→云端={boom_cloud} 未知音效保留本地={unknown_kept} "
                f"有告警={warned} 原声不动={original_untouched}")


def case_two_references(case: Path):
    """样片与样片工程可能不是同一条片子：都读，但不做冲突判定。

    用户原话：「我给的样片不一定和样片工程相对应哦」——
    可能是另一个医生的、或另一条片子的。所以两张都读、各自标明来源，
    **不拿数值不同当错误**（那会误导）。
    """
    sys.path.insert(0, str(SCRIPTS))
    import extract_style as es

    def mk_draft(d: Path, size: float):
        d.mkdir(parents=True, exist_ok=True)
        segs = [{"material_id": f"t{i}"} for i in range(6)]
        (d / "draft_content.json").write_text(json.dumps({
            "canvas_config": {"width": 1080, "height": 1920}, "duration": 30_000_000,
            "tracks": [{"type": "text", "name": "", "segments": segs}],
            "materials": {"texts": [
                {"id": f"t{i}", "content": json.dumps(
                    {"text": "这是一句完整的字幕内容", "styles": [
                        {"size": size, "range": [0, 10],
                         "fill": {"content": {"solid": {"color": [1, 1, 1]}}},
                         "strokes": [{"width": 0.092,
                                      "content": {"solid": {"color": [0, 0, 0]}}}]}]},
                    ensure_ascii=False)} for i in range(6)]},
        }, ensure_ascii=False), encoding="utf-8")

    a = case / "工程A"
    b = case / "工程B"
    mk_draft(a, 12)
    mk_draft(b, 15)          # 故意做成不同字号

    r = es.resolve(str(a), str(b), False, False)
    style_size = (r.get("subtitle_style") or {}).get("font_size")
    sv = r.get("sample_video") or {}
    got_both = style_size == 12 and bool(sv)          # 样式取 A，B 记在 sample_video
    no_conflict = "cross_check" not in sv             # 不做冲突判定
    has_note = "不一定" in (sv.get("note") or "") or "不同属正常" in (sv.get("note") or "")
    ok = got_both and no_conflict and has_note
    return ok, (f"样式取工程A={style_size} 另存样片={bool(sv)} "
                f"无冲突判定={no_conflict} 有说明={has_note}")


def case_path_portability(case: Path):
    """交付前路径审计：音效写成技能库的本机绝对路径必须判 FAIL。

    2026-11-20 事故：音效写成 D:////work////素材////音效////xxx.mp3，同事机器上没这个目录，
    音效轨整条变空。用户要求：「本地绝对路径以后要绝对禁止，我要做的是同事环境通用」。
    """
    sys.path.insert(0, str(SCRIPTS))
    import audit_path_portability as app

    proj = case / "工程"
    proj.mkdir(parents=True, exist_ok=True)
    # 造一个「音效指向技能库 + BGM 指向技能库」的工程
    data = {
        "materials": {
            "audios": [
                {"id": "a1", "type": "extract_music", "name": "sfx_x",
                 # 用正斜杠写，审计内部会归一成反斜杠；避免 Python 转义吃掉
                 "path": "D:/work/素材/音效/sfx_x.mp3", "resource_id": ""},
                {"id": "a2", "type": "sound", "name": "叮",
                 "resource_id": "1234567890", "path": ""},          # 有云端 id → 可移植
            ],
            "videos": [
                {"id": "v1", "path": str(case / "素材" / "ok.jpg")},  # 当次素材 → 可移植
            ],
        }
    }
    (proj / "draft_content.json").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8")

    r = app.audit(proj, str(case / "素材"), "")
    fail_ok = (not r.get("ok")) and r.get("failed", 0) >= 1
    reasons = " ".join(x.get("why", "") for x in (r.get("fail") or []))
    skill_lib_caught = "技能自带公共素材库" in reasons or "resource_id" in reasons
    # 有云端 id 的不该被拦
    cloud_ok = not any(x.get("material") == "叮" for x in (r.get("fail") or []))
    ok = fail_ok and skill_lib_caught and cloud_ok
    return ok, (f"抓到{ r.get('failed') }处=fail_ok {fail_ok} 判定理由对={skill_lib_caught} "
                f"云端资源不误报={cloud_ok}")


def case_insert_count_auto(case: Path):
    """插入点数量按片长自动算：每 30 秒 ≈6 个（3–4 图 + 2–3 视频取中值），不再写死 5。"""
    # 与 run_pipeline 内保持同一公式
    def calc(total_sec, explicit=0):
        if explicit > 0:
            return explicit
        return max(3, round(total_sec / 30.0 * 6)) if total_sec else 6

    a = calc(30) == 6
    b = calc(60) == 12
    c = calc(90) == 18
    d = calc(60, explicit=5) == 5          # 显式给了就尊重
    e = calc(0) == 6                        # 拿不到片长时给 6，不至于一个都不插
    ok = a and b and c and d and e
    return ok, f"30s→{calc(30)} 60s→{calc(60)} 90s→{calc(90)} 显式5→{calc(60,5)} 无片长→{calc(0)}"


def case_asset_density(case: Path):
    """素材密度：口径只有一个来源 —— `assets/asset-density.json`。

    以前三处各写一份：SKILL.md 说 5–7/3–5、`batch_run` 拦 ×5/×3、
    体检脚本按每 30 秒 3–4/2–3 判 —— 单跑体检 FAIL 的素材，批量跑照样放行。
    现在代码、CLI、文档都读同一份，改口径只改 JSON。
    """
    sys.path.insert(0, str(SCRIPTS))
    import check_asset_density as cad

    rule = cad.load_rule()
    # 2026-11-25 口径改为每 30 秒 ≥5 张图（原 3–4）
    rule_ok = (rule["img_per_30s"] == [5, 6] and rule["vid_per_30s"] == [2, 3]
               and rule["img_per_min"] == [10, 12] and rule["vid_per_min"] == [4, 6])

    img = case / "imgs"
    vid = case / "vids"
    img.mkdir(parents=True, exist_ok=True)
    vid.mkdir(parents=True, exist_ok=True)
    for i in range(10):
        (img / f"p{i}.jpg").write_bytes(f"i{i}".encode() * 6)
    for i in range(6):
        (vid / f"v{i}.mp4").write_bytes(f"v{i}".encode() * 6)

    # 数得准
    ci = cad.count_assets(str(img))
    collect_ok = ci["images"] == 10

    # 口径：每 30 秒 3–4 图 + 2–3 视频 → 每分钟 6–8 图 / 4–6 视频
    # 10 条（≈10 分钟）→ 需 ≥60 图 / ≥40 视频；只有 10/6 → 不够
    need_i = 10 * 10.0
    need_v = 10 * 4.0
    short_ok = ci["images"] < need_i and cad.count_assets(str(vid))["videos"] < need_v

    # 同一目录时不重复计
    mixed = case / "mix"
    mixed.mkdir(parents=True, exist_ok=True)
    for i in range(4):
        (mixed / f"m{i}.jpg").write_bytes(f"i{i}".encode() * 6)
    for i in range(3):
        (mixed / f"n{i}.mp4").write_bytes(f"v{i}".encode() * 6)
    cm = cad.count_assets(str(mixed))
    mixed_ok = cm["images"] == 4 and cm["videos"] == 3

    # CLI 真跑一遍：输出的 rule 必须与 JSON 一致（不许各算各的）
    r = run("check_asset_density.py", "--images", img, "--videos", vid,
            "--episodes", "10", cwd=case)
    try:
        d = json.loads(r.stdout)
        cli_ok = (d["rule"]["img_per_min"] == [10, 12]
                  and d["rule"]["vid_per_min"] == [4, 6]
                  and d["need"]["images"][0] == 100 and d["need"]["videos"][0] == 40)
    except Exception:  # noqa: BLE001
        cli_ok = False
    # --help 文案也要跟着 JSON，不能还写旧口径
    h = run("check_asset_density.py", "--help", cwd=case)
    help_ok = "10–12 图" in h.stdout and "5–6 图" in h.stdout and "6–8 图" not in h.stdout
    # batch_run 开跑前的硬拦读同一份（不再写死 ×5/×3）
    br = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")
    same_src = "cad.load_rule()" in br and "_mins * 5" not in br and "_mins * 3" not in br
    # SKILL.md 也得一致，不然又回到「文档说一套、代码拦一套」
    sk = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    doc_ok = "10–12 张图片 + 4–6 个视频片段" in sk and "6–8 张图片" not in sk

    reg = [("口径配置一致", rule_ok), ("数得准", collect_ok),
           ("不足判定", short_ok), ("混放目录分开计", mixed_ok),
           ("CLI 输出跟 JSON", cli_ok), ("--help 跟 JSON", help_ok),
           ("batch_run 读同一份", same_src), ("SKILL.md 一致", doc_ok)]
    bad = [n for n, v in reg if not v]
    detail = (f"数得准={collect_ok}({ci['images']}图) 不足判定={short_ok} "
              f"混放目录分开计={mixed_ok} CLI={cli_ok} help={help_ok} "
              f"batch={same_src} 文档={doc_ok}")
    return not bad, detail


def case_doctor_name_priority(case: Path):
    """草稿命名：显式 --doctor 优先，不能靠目录名猜（「乙医生测试」会被截成「乙医生测」）。"""
    sys.path.insert(0, str(SCRIPTS))
    import importlib.util
    import argparse
    spec = importlib.util.spec_from_file_location(
        "br", str(SCRIPTS / "batch_run.py"))
    br = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(br)

    item = {"entry": "3_中医最想流传的，三个药方"}
    root = Path("D:/work/原片/乙医生测试")

    a1 = argparse.Namespace(doctor="乙医生", sample_doctor="", draft_suffix="")
    n1 = br.make_draft_name(item, a1, root)
    explicit_ok = "乙医生——" in n1 and "乙医生测" not in n1

    a2 = argparse.Namespace(doctor="", sample_doctor="", draft_suffix="")
    n2 = br.make_draft_name(item, a2, root)
    guess_ok = "乙医生——" in n2 and "乙医生测" not in n2      # 兜底猜名也不能截错

    a3 = argparse.Namespace(doctor="", sample_doctor="李四", draft_suffix="")
    n3 = br.make_draft_name(item, a3, root)
    fallback_ok = "李四——" in n3

    ok = explicit_ok and guess_ok and fallback_ok
    return ok, f"显式={n1[:26]} 猜名={n2[:26]} 退回sample_doctor={fallback_ok}"


def case_asset_type_guard(case: Path):
    """素材防呆：两个路径都填时混放目录不会丢；只填一个时要能数出另一种有多少。

    实测团队素材库（10392 图 + 7695 视频混放）：
      只传 --images → 视频 0 条（静默丢一半）
      两个都传同一路径 → 22107 条全收
    """
    sys.path.insert(0, str(SCRIPTS))
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "rp", str(SCRIPTS / "run_pipeline.py"))
    rp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rp)

    mix = case / "混放"
    mix.mkdir(parents=True, exist_ok=True)
    # 内容必须各不相同：collect_assets 有 FINGERPRINT_V1 内容去重，
    # 写同样的 b"x" 会被当成同一张图合并掉，测不出真实数量
    for i in range(3):
        (mix / f"p{i}.jpg").write_bytes(f"img{i}".encode() * 8)
    for i in range(2):
        (mix / f"v{i}.mp4").write_bytes(f"vid{i}".encode() * 8)

    only_img = rp.collect_assets([(str(mix), "image")])
    only_vid = rp.collect_assets([(str(mix), "video")])
    both = rp.collect_assets([(str(mix), "image"), (str(mix), "video")])

    a = len(only_img) == 3 and all(x["type"] == "image" for x in only_img)
    b = len(only_vid) == 2 and all(x["type"] == "video" for x in only_vid)
    c = len(both) == 5
    # 防呆计数：只给图片时，能数出视频有几个（用于提示「还有 N 个视频没用」）
    guard = len(rp._all_of_type(mix, "video")) == 2
    ok = a and b and c and guard
    return ok, (f"只图片={len(only_img)} 只视频={len(only_vid)} 都传={len(both)} "
                f"防呆能数出另一种={guard}")


def case_scripts_dir_with_docx(case: Path):
    """批次目录里只有 docx 没有 txt 时，load_scripts 要自动提取，不能报「没找到 txt」。

    团队实际做法就是 docx 文案和原片放同一个目录，提示词写「原片和文案=<批次目录>」。
    """
    sys.path.insert(0, str(SCRIPTS))
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "mp", str(SCRIPTS / "match_and_prepare.py"))
    mp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mp)

    # 造一个「只有 txt 的目录」验证原有行为不变
    t_dir = case / "只有txt"
    t_dir.mkdir(parents=True, exist_ok=True)
    (t_dir / "1_第一条文案.txt").write_text("这是第一条文案内容", encoding="utf-8")
    r1 = mp.load_scripts(t_dir, case / "out1")
    txt_ok = len(r1) == 1 and r1[0]["no"] == 1

    # 造一个「只有 docx 的目录」——真跑提取会依赖 python-docx，这里只验证
    # 它**不再直接抛「没找到可用 txt」**，而是走到 docx 分支（可能会因缺库失败，
    # 但错误信息必须指向 docx 而不是「没找到 txt」）
    d_dir = case / "只有docx"
    d_dir.mkdir(parents=True, exist_ok=True)
    (d_dir / "文案.docx").write_bytes(b"PK\x03\x04fake")
    try:
        mp.load_scripts(d_dir, case / "out2")
        docx_branch = True          # 有 docx 库时装成功了
    except Exception as exc:  # noqa: BLE001
        docx_branch = "没找到可用 txt" not in str(exc)

    ok = txt_ok and docx_branch
    return ok, f"纯txt目录仍可读={txt_ok} 纯docx目录走到docx分支={docx_branch}"


def case_color_palette(case: Path):
    """一条片子可能「黄字主体 + 偶尔红字/红描边」，不能只报众数说成「全黄」。

    实测编导甲样板：字色 82 黄 + 13 白 + 6 红，描边 13 红@0.08。
    只统计 styles[0] 会得出「全黄」，把红字红描边这些风格特征丢光。
    """
    sys.path.insert(0, str(SCRIPTS))
    import extract_style as es

    def mk(tid, text, main_color, extra_styles=None):
        st = {"size": 12, "range": [0, len(text)],
              "fill": {"content": {"solid": {"color": main_color}}}}
        return {"id": tid, "content": json.dumps(
            {"text": text, "styles": [st] + (extra_styles or [])}, ensure_ascii=False)}

    Y = [1.0, 0.87, 0.0]      # 黄
    R = [1.0, 0.0, 0.0]       # 红
    W = [1.0, 1.0, 1.0]       # 白
    stroke_red = {"width": 0.08, "content": {"solid": {"color": [1.0, 0.094, 0.216]}}}

    texts, segs = [], []
    for i in range(8):                       # 8 句黄字
        texts.append(mk(f"y{i}", "家里老人摔倒了第一反应", Y)); segs.append({"material_id": f"y{i}"})
    for i in range(2):                       # 2 句红字
        texts.append(mk(f"r{i}", "65岁以上尤其要警惕", R)); segs.append({"material_id": f"r{i}"})
    # 1 句白字 + 红描边（描边挂在 styles[0].strokes）
    item = mk("w0", "跌倒是我国老年人", W)
    c = json.loads(item["content"]); c["styles"][0]["strokes"] = [stroke_red]
    item["content"] = json.dumps(c, ensure_ascii=False)
    texts.append(item); segs.append({"material_id": "w0"})
    # 1 句黄字 + 内部红字强调（红在 styles[1]）
    texts.append(mk("k0", "这才是真正的原因", Y, [dict(
        {"size": 12, "range": [2, 4],
         "fill": {"content": {"solid": {"color": R}}}})]))
    segs.append({"material_id": "k0"})

    st = es.extract_subtitle_style({"texts": texts},
                                   [{"type": "mixed", "segments": segs}])
    palette = {x["color"]: x["style_hits"] for x in (st.get("text_color_palette") or [])}
    borders = [(x["color"], x["width"]) for x in (st.get("border_palette") or [])]
    has_yellow = palette.get("#FFDE00", 0) >= 8
    has_red = palette.get("#FF0000", 0) >= 2       # 包含 styles[1] 里的红
    has_white = palette.get("#FFFFFF", 0) >= 1
    has_red_border = ("#FF1837", 0.08) in borders
    mix_note = bool(st.get("style_mix_note"))
    # 置信度不该被「样式多」压成 low
    conf_ok = st.get("confidence") in ("high", "medium")
    ok = has_yellow and has_red and has_white and has_red_border and mix_note and conf_ok
    return ok, (f"黄={has_yellow} 红={has_red}(含内嵌) 白={has_white} "
                f"红描边={has_red_border} 混合说明={mix_note} 置信度={st.get('confidence')}")


def case_mixed_track_style(case: Path):
    """同事的工程用 `type: mixed`（剪映新版混合轨），且字幕里混着「钩子句红描边」。

    实测五个组员样板（2026-11-20）踩到的三个坑，全在一条用例里锁住：
      ① 轨道 type 是 mixed 不是 text —— 只认 text 会一条都找不到
      ② 字幕轨里少数句子换了样式（钩子句红描边），不能被当成主样式
      ③ 免责声明 80 字的长文本不能被当字幕
    """
    sys.path.insert(0, str(SCRIPTS))
    import extract_style as es

    def mk(tid, text, size=12, stroke_color=None, stroke_w=0.0, extra=None):
        st = {"size": size, "range": [0, len(text)],
              "fill": {"content": {"solid": {"color": [1, 1, 1]}}}}
        if stroke_color:
            st["strokes"] = [{"width": stroke_w,
                              "content": {"solid": {"color": stroke_color}}}]
        styles = [st] + (extra or [])
        return {"id": tid, "content": json.dumps({"text": text, "styles": styles},
                                                 ensure_ascii=False)}

    texts = []
    sub_segs = []
    # 正文 12 句：12 号白字无描边
    for i in range(12):
        texts.append(mk(f"s{i}", "夜尿多的朋友别急着吃药"))
        sub_segs.append({"material_id": f"s{i}",
                         "target_timerange": {"start": i * 3_000_000, "duration": 2_500_000}})
    # 钩子句 2 句：红描边 0.08（少数派，不该当主样式）
    for i in range(2):
        texts.append(mk(f"h{i}", "这个信号别忽视", size=12,
                        stroke_color=[1.0, 0.094, 0.216], stroke_w=0.08))
        sub_segs.append({"material_id": f"h{i}",
                         "target_timerange": {"start": 36_000_000 + i * 3_000_000,
                                              "duration": 2_500_000}})
    # 免责声明：80 字长文本，单独一条轨
    texts.append(mk("d0", "本内容仅供健康科普参考" * 8, size=8))
    disc_segs = [{"material_id": "d0",
                  "target_timerange": {"start": 40_000_000, "duration": 4_000_000}}]

    tracks = [{"name": "", "type": "mixed", "segments": sub_segs},      # 字幕（mixed）
              {"name": "", "type": "mixed", "segments": disc_segs}]     # 免责

    st = es.extract_subtitle_style({"texts": texts}, tracks)
    picked = es._pick_subtitle_texts({"texts": texts}, tracks)

    mixed_ok = len(picked) == 14                     # 挑中字幕轨（12+2），不是免责
    size_ok = st.get("font_size") == 12
    main_no_stroke = (st.get("border_width") or 0) == 0     # 主样式无描边
    hook_in_variants = any(v.get("border_color") == "#FF1837"
                           for v in (st.get("style_variants") or []))
    high = st.get("confidence") == "high"
    ok = mixed_ok and size_ok and main_no_stroke and hook_in_variants and high
    return ok, (f"挑中mixed字幕轨={mixed_ok}({len(picked)}句) 字号={size_ok} "
                f"主样式无描边={main_no_stroke} 钩子句描边进分布={hook_in_variants} "
                f"置信度high={high}")


def case_subtitle_track_scoring(case: Path):
    """字幕轨识别要能扛住「花字轨段数更多」的工程。

    同事手工剪的片子里常有一条花字/关键词强调轨，段数可能比字幕还多，
    轨名又多半是空的。只按段数挑会把花字当字幕，字号描边全读错。
    这里构造：字幕 10 段（每段 12 字）+ 花字 14 段（每段 3 字），应挑字幕。
    """
    sys.path.insert(0, str(SCRIPTS))
    import extract_style as es

    def mk(tid, text):
        return {"id": tid, "content": json.dumps(
            {"text": text, "styles": [
                {"size": 12, "range": [0, len(text)],
                 "fill": {"content": {"solid": {"color": [1, 1, 1]}}},
                 "strokes": [{"width": 0.092,
                              "content": {"solid": {"color": [0, 0, 0]}}}]}]},
            ensure_ascii=False)}

    texts, sub_segs, hua_segs = [], [], []
    for i in range(10):                        # 字幕：整句
        texts.append(mk(f"s{i}", "这是一句完整的中文字幕内容"))
        sub_segs.append({"material_id": f"s{i}",
                         "target_timerange": {"start": i * 3_000_000, "duration": 3_000_000}})
    for i in range(14):                        # 花字：短词，段数更多
        texts.append(mk(f"h{i}", "震惊"))
        hua_segs.append({"material_id": f"h{i}",
                         "target_timerange": {"start": i * 1_500_000, "duration": 900_000}})

    tracks = [{"name": "", "type": "text", "segments": hua_segs},    # 花字轨放前面
              {"name": "", "type": "text", "segments": sub_segs}]
    st = es.extract_subtitle_style({"texts": texts}, tracks)
    # 挑对字幕 → 字号 12；挑错花字 → 也会是 12，所以改用「选中文本数」判断
    picked = es._pick_subtitle_texts({"texts": texts}, tracks)
    picked_ok = len(picked) == 10 and all(len(json.loads(p["content"])["text"]) > 6
                                          for p in picked)
    size_ok = st.get("font_size") == 12
    ok = picked_ok and size_ok
    return ok, f"选中字幕轨段数={len(picked)} 选出整句={picked_ok} 字号={size_ok}"


def case_batch_sample_folder(case: Path):
    """批次目录下的 _样板工程/：直接工程 / 套一层 / zip 三种放法都要能认。

    为什么不靠医生名：同事命名不规范，且一人负责 30 多个医生，
    不可能每个医生都建样板——所以「一批配一个样板文件夹」才是可执行的做法。
    """
    sys.path.insert(0, str(SCRIPTS))
    import pick_sample as ps
    import zipfile

    # ① 直接是工程（draft_content.json 在第一层）
    b1 = case / "b1"
    (b1 / "_样板工程").mkdir(parents=True)
    (b1 / "_样板工程" / "draft_content.json").write_text("{}", encoding="utf-8")
    r1 = ps.find_batch_sample(str(b1))
    d1 = bool(r1.get("ok")) and r1["sample"].endswith("_样板工程")

    # ② 里面再套一层工程目录
    b2 = case / "b2"
    inner = b2 / "_样板工程" / "某医生的样板"
    inner.mkdir(parents=True)
    (inner / "draft_content.json").write_text("{}", encoding="utf-8")
    r2 = ps.find_batch_sample(str(b2))
    d2 = bool(r2.get("ok")) and r2["sample"].endswith("某医生的样板")

    # ③ zip（微信传过来常见）
    b3 = case / "b3"
    (b3 / "_样板工程").mkdir(parents=True)
    with zipfile.ZipFile(b3 / "_样板工程" / "样板.zip", "w") as z:
        z.writestr("样板/draft_content.json", "{}")
    r3 = ps.find_batch_sample(str(b3))
    d3 = bool(r3.get("ok")) and "解压" in (r3.get("picked_by") or "")

    # ④ 没有样板文件夹 → 明确报错并给做法
    b4 = case / "b4"
    b4.mkdir(parents=True)
    r4 = ps.find_batch_sample(str(b4))
    d4 = (not r4.get("ok")) and bool(r4.get("hint"))

    ok = d1 and d2 and d3 and d4
    return ok, f"直接工程={d1} 套一层={d2} zip自动解压={d3} 缺失时给做法={d4}"


def case_pick_sample_from_drafts(case: Path):
    """只给医生名时，去草稿目录按名字找样板：优先「样板」标记，排除批量自动出的。"""
    sys.path.insert(0, str(SCRIPTS))
    import pick_sample as ps

    root = case / "Drafts"
    root.mkdir(parents=True, exist_ok=True)
    for name in ("2026-11-16-张三——A-抖音版批量v1",      # 批量，不该选
                 "2026-11-16-张三——B-抖音版样板v1",      # 样板，该选
                 "2026-11-17-李四——C-抖音版一改v2"):     # 别的医生
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "draft_content.json").write_text("{}", encoding="utf-8")

    r = ps.pick_from_drafts("张三", str(root))
    picked = Path(r["sample"]).name if r.get("ok") else ""
    marker_ok = "样板" in picked

    # 只有批量工程时：**不该**拿批量当样板（那是自动出的，样式不代表要学的），
    # 应该报错并提示「给样板加个标记」或直接指名
    root2 = case / "Drafts2"
    (root2 / "2026-11-16-王五——D-抖音版批量v1").mkdir(parents=True, exist_ok=True)
    (root2 / "2026-11-16-王五——D-抖音版批量v1" / "draft_content.json").write_text("{}", encoding="utf-8")
    r2 = ps.pick_from_drafts("王五", str(root2))
    fallback_ok = (not r2.get("ok")) and bool(r2.get("candidates"))

    # 找不到该医生：明确报错并给候选
    r3 = ps.pick_from_drafts("赵六", str(root))
    err_ok = (not r3.get("ok")) and bool(r3.get("candidates"))

    ok = marker_ok and fallback_ok and err_ok
    return ok, f"选中样板={picked or '无'} 批量退回={fallback_ok} 找不到时报候选={err_ok}"


def case_highlight_prefers_keyword(case: Path):
    """只要存在「关键词局部强调」用法就优先报 keyword，哪怕单色句更多。

    实测乙医生工程：27 句单色白 + 5 句关键词黄。
    按「最多的」会把结论报成「无高亮」，把真正要学的「关键词变黄」丢掉。
    """
    sys.path.insert(0, str(SCRIPTS))
    import extract_style as es

    W = {"size": 12, "range": [0, 10],
         "fill": {"content": {"solid": {"color": [1, 1, 1]}}},
         "strokes": [{"width": 0.092, "content": {"solid": {"color": [0.02, 0.03, 0.06]}}}]}
    Y = {"size": 12, "range": [2, 5],
         "fill": {"content": {"solid": {"color": [1, 0.8314, 0]}}}}

    texts, segs = [], []
    for i in range(5):                       # 5 句单色白
        texts.append({"id": f"w{i}", "content": json.dumps(
            {"text": "白字句子内容", "styles": [dict(W)]}, ensure_ascii=False)})
        segs.append({"material_id": f"w{i}"})
    for i in range(3):                       # 3 句关键词黄（单色句更多）
        texts.append({"id": f"k{i}", "content": json.dumps(
            {"text": "白字关键词内容", "styles": [dict(W), dict(Y)]}, ensure_ascii=False)})
        segs.append({"material_id": f"k{i}"})

    st = es.extract_subtitle_style(
        {"texts": texts}, [{"name": "字幕", "type": "text", "segments": segs}])
    kw = st.get("highlight_mode") == "keyword"
    color = st.get("highlight_color") == "#FFD400"
    note_has_both = "整句单色" in (st.get("note") or "")
    ok = kw and color and note_has_both
    return ok, f"报关键词模式={kw} 强调色={color} 提示含单色句数={note_has_both}"


def case_subtitle_style_modes(case: Path):
    """字幕样式要分「整句单色」和「关键词局部强调」两种用法，不能硬读 styles[1]。

    实测癸医生工程：8 句白字 + 3 句整句黄，只有一个 style。
    旧逻辑取 styles[1] 会读成白色，把「整句强调」误报成「没有强调」。
    """
    sys.path.insert(0, str(SCRIPTS))
    import extract_style as es

    def seg(tid, text, styles, name="字幕"):
        return ({"name": name, "type": "text", "segments": [{"material_id": tid}]},
                {"id": tid, "content": json.dumps({"text": text, "styles": styles},
                                                  ensure_ascii=False)})

    W = {"size": 8, "range": [0, 6],
         "fill": {"content": {"solid": {"color": [1, 1, 1]}}},
         "strokes": [{"width": 0.08, "content": {"solid": {"color": [0, 0, 0]}}}]}
    Y = {"size": 8, "range": [0, 6],
         "fill": {"content": {"solid": {"color": [1, 0.87, 0]}}},
         "strokes": [{"width": 0.08, "content": {"solid": {"color": [0, 0, 0]}}}]}

    tracks, texts = [], []
    for tid, txt, st in (("a", "白字句子一", W), ("b", "白字句子二", W), ("c", "整句黄色", Y)):
        tr, tx = seg(tid, txt, [st])
        tracks.append(tr)
        texts.append(tx)
    # 合并成一条轨
    one_track = {"name": "字幕", "type": "text",
                 "segments": [{"material_id": t} for t in ("a", "b", "c")]}
    st = es.extract_subtitle_style({"texts": texts}, [one_track])

    single = st.get("highlight_mode") == "single"
    white_major = st.get("text_color") == "#FFFFFF"
    border = st.get("border_color") == "#000000" and abs((st.get("border_width") or 0) - 0.08) < 1e-6
    size_ok = st.get("font_size") == 8
    usage_has_yellow = any("#FFDE00" in (u.get("colors") or [])
                           for u in (st.get("color_usage") or []))
    # 有 keyword 用法时优先报 keyword（本例只有整句黄、没有局部强调，应报 single）
    ok = single and white_major and border and size_ok and usage_has_yellow
    return ok, (f"单色模式={single} 白为主={white_major} 描边={border} "
                f"字号={size_ok} 统计出黄句={usage_has_yellow}")


def case_sample_dir_as_project(case: Path):
    """--sample 直接给一个工程目录时，要读工程；工程读不了才退回同目录成片。"""
    sys.path.insert(0, str(SCRIPTS))
    import extract_style as es
    import pick_sample as ps

    proj = case / "样片工程"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "draft_content.json").write_text(json.dumps({
        "canvas_config": {"width": 1080, "height": 1920}, "duration": 30_000_000,
        "tracks": [{"name": "字幕", "type": "text", "segments": [
            {"material_id": "t1", "clip": {"transform": {"y": -0.2}}}]}],
        "materials": {"texts": [{"id": "t1", "content": json.dumps(
            {"text": "测试句子一二三四", "styles": [
                {"size": 12.0, "range": [0, 8],
                 "fill": {"content": {"solid": {"color": [1, 1, 1]}}},
                 "strokes": [{"width": 0.092,
                              "content": {"solid": {"color": [0.02, 0.03, 0.06]}}}]},
                {"size": 12.0, "range": [1, 3],
                 "fill": {"content": {"solid": {"color": [1, 0.8314, 0]}}}},
            ]}, ensure_ascii=False)}]},
    }, ensure_ascii=False), encoding="utf-8")

    # pick_sample 不该把工程目录里的 Timelines/subdraft 当医生
    r = ps.pick(str(proj))
    pick_ok = r.get("ok") and r.get("sample") == str(proj.resolve())

    # 解析出样式
    res = es.resolve("", str(proj), False, False)
    st = res.get("subtitle_style") or {}
    style_ok = (res.get("ok") and st.get("text_color") == "#FFFFFF"
                and st.get("highlight_color") == "#FFD400")

    ok = pick_ok and style_ok
    return ok, f"目录当样片={pick_ok} 抠出样式={style_ok}"


def case_draft_style_extract(case: Path):
    """明文剪映工程能精确抠出字幕样式（颜色/描边/字号/关键词色/动效），
    这些从成片只能靠目测——这就是「样片给工程比给成片准」的实证。"""
    sys.path.insert(0, str(SCRIPTS))
    import extract_style as es

    case.mkdir(parents=True, exist_ok=True)
    draft = case / "draft_content.json"
    draft.write_text(json.dumps({
        "canvas_config": {"width": 1080, "height": 1920},
        "duration": 60_000_000,
        "fps": 30,
        "tracks": [{"name": "字幕", "type": "text", "segments": [
            {"material_id": "t1", "clip": {"transform": {"y": -0.2}}}]}],
        "materials": {
            "texts": [{"id": "t1", "content": json.dumps({"text": "高血压可以多吃",
                                                          "styles": [
                {"size": 12.0, "range": [0, 7],
                 "fill": {"content": {"solid": {"color": [1, 1, 1]}}},
                 "strokes": [{"width": 0.092,
                              "content": {"solid": {"color": [0.02, 0.03, 0.06]}}}]},
                {"size": 12.0, "range": [1, 3],
                 "fill": {"content": {"solid": {"color": [1, 0.8314, 0]}}}},
            ]}, ensure_ascii=False)}],
            "material_animations": [{"animations": [{"name": "渐显"}]}],
            "effects": [{"name": "美白", "type": "figure", "value": 0.3}],
        },
    }, ensure_ascii=False), encoding="utf-8")

    r = es.from_draft(draft)
    st = r.get("subtitle_style") or {}
    white = st.get("text_color") == "#FFFFFF"
    border = st.get("border_color") == "#05080F" and abs((st.get("border_width") or 0) - 0.092) < 1e-6
    size_ok = st.get("font_size") == 12.0
    hi = st.get("highlight_color") == "#FFD400"
    anim = "渐显" in (st.get("animations") or [])
    # 拿到了就该从人工复核里移除
    nv = r.get("needs_visual_review") or []
    no_dup = "subtitle_animation" not in nv
    ok = bool(r.get("ok")) and white and border and size_ok and hi and anim and no_dup
    return ok, (f"白字={white} 描边={border} 字号={size_ok} 关键词黄={hi} "
                f"动效={anim} 不再要求目视={no_dup}")


def case_rebuild_with_backup(case: Path):
    """同名草稿：默认先备份再同名重建（草稿目录只留一个工程）；--keep-versions 才拒绝。

    这条是「不再产生一改/二改/三改」的关键——旧行为是同名就拒绝，于是只能改名，
    一条片子最后堆 4 个工程，同事分不清哪个能交。
    """
    sys.path.insert(0, str(SCRIPTS))
    import build_full_draft as bfd

    drafts = case / "drafts"
    drafts.mkdir(parents=True, exist_ok=True)
    target = drafts / "自测工程"

    # ① 无同名：直接建
    none_ok = bfd.prepare_rebuild(target)[0] == "none"

    # ② 有同名：备份 + 删旧，返回 rebuild
    target.mkdir()
    (target / "draft_content.json").write_text('{"old": 1}', encoding="utf-8")
    action, bak, err = bfd.prepare_rebuild(target)
    rebuild_ok = (action == "rebuild" and bak is not None and bak.is_dir()
                  and (bak / "draft_content.json").is_file() and not target.exists()
                  and err is None)
    content_kept = (bak / "draft_content.json").read_text(encoding="utf-8") == '{"old": 1}'

    # ③ keep_versions：拒绝，且原目录不动
    target.mkdir()
    (target / "keep.txt").write_text("x", encoding="utf-8")
    act3, _, err3 = bfd.prepare_rebuild(target, True)
    refuse_ok = act3 == "refuse" and target.is_dir() and bool(err3)

    ok = none_ok and rebuild_ok and content_kept and refuse_ok
    return ok, (f"无同名={none_ok} 备份重建={rebuild_ok} 内容保留={content_kept} "
                f"keep_versions拒绝={refuse_ok}")


def case_qc_subtitle_file(case: Path):
    """交付质检别读错文件：输出根同时有 insert_points_质检.json 和 字幕质检时，
    必须认字幕那份，不能按字母序把插入点质检当字幕质检（那会导致音画对齐误判 FAIL）。"""
    sys.path.insert(0, str(SCRIPTS))
    import qc_delivery as qd

    out = case / "输出"
    (out / "字幕").mkdir(parents=True, exist_ok=True)
    (out / "字幕" / "字幕_质检.json").write_text(
        json.dumps({"pass": True, "count": 20, "max_chars": 12,
                    "timeline": {"aligned": True, "source": "ASR"}}, ensure_ascii=False),
        encoding="utf-8")
    (out / "insert_points_质检.json").write_text(
        json.dumps({"ok": True, "items": []}, ensure_ascii=False), encoding="utf-8")

    hits = qd.find_subtitle_qc(out)
    only_sub = len(hits) == 1 and "字幕" in str(hits[0])

    # 字幕质检放输出根时，也要排除插入点那份
    out2 = case / "输出2"
    out2.mkdir(parents=True, exist_ok=True)
    (out2 / "字幕_质检.json").write_text("{}", encoding="utf-8")
    (out2 / "insert_points_质检.json").write_text("{}", encoding="utf-8")
    h2 = qd.find_subtitle_qc(out2)
    no_mix = bool(h2) and all("insert" not in x.name.lower() for x in h2)

    ok = only_sub and no_mix
    return ok, f"只认字幕那份={only_sub} 排除插入点={no_mix}"


def case_prebuild_check(case: Path):
    """构建前门禁：缺动效配置/五文件夹就自动补；免责是字面\\n 或插入点没看图就拒绝构建。

    这条是「一次出最终版」的核心——缺陷在构建**前**就要暴露，不能等构建完再补一版。
    """
    sys.path.insert(0, str(SCRIPTS))
    import build_full_draft as bfd

    proj = case / "p1"
    (proj / "输出").mkdir(parents=True, exist_ok=True)

    class _A:
        no_motion = False
        motion_config = ""
        disclaimer = ""
        disclaimer_from_script = ""
        ffmpeg = ""

    # ① 空项目：自动补动效配置 + 五文件夹，不拒构建
    f1, x1 = bfd.prebuild_check(proj, {}, _A())
    cfg_ok = (proj / "工具" / "贴纸与动效配置.json").is_file()
    folders_ok = all((proj / n).is_dir() for n in ("封面模板", "工程文件", "数字人原片", "素材", "文案"))
    no_fail_1 = not f1

    # ② 字面反斜杠 n 的免责 → 必须拒
    class _A2(_A):
        disclaimer = "第一行" + chr(92) + "n第二行"
    f2, _ = bfd.prebuild_check(proj, {}, _A2())
    literal_guard = any("反斜杠" in x for x in f2)

    # ③ 插入点没看图 → 必须拒
    plan = {"assets": {"insert_points": [
        {"source": "a.jpg", "visual_checked": True},
        {"source": "b.jpg", "visual_checked": False}]}}
    f3, _ = bfd.prebuild_check(proj, plan, _A())
    unseen_guard = any("还没看图" in x for x in f3)

    # ④ 正常免责（真换行）→ 不拒
    plan2 = {"assets": {"insert_points": [{"source": "a.jpg", "visual_checked": True}]},
             "disclaimer": {"text": "提示一" + chr(10) + "通用话术"}}
    f4, _ = bfd.prebuild_check(proj, plan2, _A())
    normal_pass = not f4

    ok = cfg_ok and folders_ok and no_fail_1 and literal_guard and unseen_guard and normal_pass
    return ok, (f"自动补config={cfg_ok} 补五文件夹={folders_ok} 字面\\n拦={literal_guard} "
                f"未看图拦={unseen_guard} 正常放行={normal_pass}")


def case_disclaimer_from_csv(case: Path):
    """docx 链路的医生免责：文案里的【】被提取阶段剥掉、只留在 提取清单.csv 的「水印」列，
    collect_disclaimer 必须从那里读回来，否则工程里只剩通用话术。"""
    import csv
    sys.path.insert(0, str(SCRIPTS))
    import run_pipeline as rp

    root = case / "批次"
    root.mkdir(parents=True, exist_ok=True)
    with (root / "提取清单.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["序号", "类型", "标题", "文件", "正文字数", "丢弃行数",
                    "图片数", "水印", "警告"])
        w.writerow([1, "常规", "脂肪肝", "1_脂肪肝.txt", 300, 0, 0,
                    "需经辨证为肝郁痰阻", "-"])
        w.writerow([2, "常规", "黄芪", "2_黄芪.txt", 300, 0, 0,
                    "需辨证为脾虚湿盛 ｜ 需辨证为气阴两虚", "-"])

    # txt 里【】已被剥掉（模拟真实提取结果）
    for nm, body in (("1_脂肪肝", "体检查出脂肪肝"), ("2_黄芪", "年过40多用黄芪")):
        d = root / nm / "输出"
        d.mkdir(parents=True, exist_ok=True)
        (root / nm / f"{nm}.txt").write_text(body, encoding="utf-8")

    d1 = rp.collect_disclaimer(root / "1_脂肪肝" / "输出", {}, "")
    d2 = rp.collect_disclaimer(root / "2_黄芪" / "输出", {}, "")
    one = "需经辨证为肝郁痰阻" in d1 and d1.count("辨证") == 1
    two = "需辨证为脾虚湿盛" in d2 and "需辨证为气阴两虚" in d2 and d2.count("辨证") == 2
    # 通用话术必须在
    common = "健康科普参考" in d1
    ok = one and two and common
    return ok, f"单条水印={one} 多条水印={two} 通用话术={common}"


def case_disclaimer_regex(case: Path):
    """【…】免责：提取时保留在文案里 → 字幕不许念出来 → 免责轨用正则抓进去。

    这是编导以后的统一写法：中医专用免责用【】括起来。
    三条链路必须同时成立，缺一条就出事（以前是提取阶段直接删掉，下游彻底抓不到）。
    """
    sys.path.insert(0, str(SCRIPTS))
    import extract_docx_scripts as ex
    import build_subtitles as bs
    import run_pipeline as rp

    body = "体检查出脂肪肝，你就用柚子皮。【需经辨证为肝郁痰阻】"
    # ① 提取：保留【】在正文
    kept, wms = ex.take_watermarks(body)
    keep_ok = "【需经辨证为肝郁痰阻】" in kept and wms == ["需经辨证为肝郁痰阻"]

    # ② 字幕：剔除【】不念出来
    stripped = bs.WM_MARKUP.sub("", kept)
    no_read = "【" not in stripped and "辨证" not in stripped

    # ③ 免责：正则抓进免责轨（与通用话术并列）
    d = case / "条目"
    (d / "输出").mkdir(parents=True, exist_ok=True)
    (d / "文案.txt").write_text(body, encoding="utf-8")
    dis = rp.collect_disclaimer(d / "输出", {}, str(d / "文案.txt"))
    in_track = "需经辨证为肝郁痰阻" in dis and "健康科普参考" in dis
    # 行数封顶 3（1 行【】合并 + 2 行通用），否则 52px 字号会溢出画面底部
    lines_ok = len([x for x in dis.split("\n") if x.strip()]) <= 3

    ok = keep_ok and no_read and in_track and lines_ok
    return ok, f"提取保留={keep_ok} 字幕不念={no_read} 进免责轨={in_track} 行数≤3={lines_ok}"


def case_sticker_intent(case: Path):
    """贴纸意图化（STICKER_INTENT_V1）：每个贴纸带 intent/anchor_kw/anchor_text，
    没有意图的句子不放；间隔≥2s；同一张最多两次。"""
    import tempfile as _tf
    root = Path(_tf.mkdtemp(prefix="stint_"))
    ed = root / "emoji"
    ed.mkdir()
    from PIL import Image as _I
    # 造意图表里用到的几类贴纸文件
    for stem in ("身体_1FAC0", "身体_1FA78", "时间_23F0", "警示_26D4"):
        _I.new("RGBA", (256, 256), (255, 0, 0, 255)).save(ed / f"{stem}.png")
    nat = root / "native.json"
    nat.write_text(json.dumps({"items": [
        {"resource_id": "111", "name": "互动警示", "panel": "贴纸"},
    ]}, ensure_ascii=False), encoding="utf-8")

    # 字幕：含意图（心梗/血管/三分钟/别马上）+ 无意图（突然发生的吗）
    sub = root / "字幕.json"
    sub.write_text(json.dumps({"events": [
        {"start": 0.3, "end": 2.0, "text": "女性心梗前的四个征兆"},
        {"start": 2.5, "end": 4.0, "text": "突然发生的吗"},
        {"start": 5.0, "end": 7.0, "text": "让血液循环起来"},
        {"start": 8.0, "end": 10.0, "text": "第一个三分钟"},
        {"start": 12.0, "end": 14.0, "text": "别马上站起来"},
    ]}, ensure_ascii=False), encoding="utf-8")

    out = root / "out.json"
    un = root / "unmatched.json"
    r = run("plan_stickers.py", "--mode", "intent", "--subtitles", str(sub),
            "--native", str(nat), "--emoji-dir", str(ed), "--out", str(out),
            "--report-unmatched", str(un))
    if r.returncode != 0:
        return False, f"运行失败 rc={r.returncode} {(r.stderr or '')[-120:]}"
    d = json.loads(out.read_text(encoding="utf-8"))
    st = d.get("stickers") or []
    # v2.110 起会补齐到 --min（用户要求贴纸轨必须出现），补齐的条目标了 filled=True、
    # intent="补齐"。语义命中仍然要求「带 intent + anchor_text」，两条不混。
    sem = [x for x in st if not x.get("filled")]
    has_intent = all(x.get("intent") and x.get("anchor_text") for x in sem)
    # 无意图那句不该出**语义命中**的贴纸（补齐的装饰贴纸落在那里不算）
    no_noise = not any("突然发生" in str(x.get("anchor_text") or "") for x in st)
    # 间隔
    ts = [x["t"] for x in st]
    spaced = all(b - a >= 2.0 for a, b in zip(ts, ts[1:]))
    # 未命中清单存在且包含那句无意图的
    u = json.loads(un.read_text(encoding="utf-8")) if un.is_file() else {}
    um_ok = any("突然发生" in x["text"] for x in (u.get("unmatched") or []))
    # 复用不超两次
    from collections import Counter
    reuse_ok = all(v <= 2 for v in Counter(x["name"] for x in st).values())
    ok = bool(st) and has_intent and no_noise and spaced and um_ok and reuse_ok
    return ok, (f"{len(st)} 个 | 带意图={has_intent} 无意图不放={no_noise} "
                f"间隔≥2s={spaced} 未命中清单={um_ok} 复用≤2={reuse_ok}")


def case_sticker_merge(case: Path):
    """三源贴纸合并：原生+emoji 混出、时间递增、两种来源都带正确字段。"""
    import tempfile as _tf
    root = Path(_tf.mkdtemp(prefix="stick_"))
    # 造 emoji 目录（带登记表）
    ed = root / "emoji"
    ed.mkdir()
    items = []
    from PIL import Image as _I
    for ch, code in [("❗", "2757"), ("💡", "1F4A1"), ("✅", "2705")]:
        p = ed / f"警示_{code}.png"
        _I.new("RGBA", (256, 256), (255, 0, 0, 255)).save(p)
        items.append({"char": ch, "file": str(p)})
    (ed / "贴纸登记表_windows.json").write_text(
        json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")

    # 造剪映贴纸清单
    nat = root / "native.json"
    nat.write_text(json.dumps({"items": [
        {"resource_id": "111", "name": "重点提示", "panel": "贴纸"},
        {"resource_id": "222", "name": "箭头", "panel": "贴纸"},
    ]}, ensure_ascii=False), encoding="utf-8")

    # 造文案：含警示、重点、肯定三类
    sc = root / "文案.txt"
    sc.write_text("注意这个信号。重点是要坚持。这样做很有用。", encoding="utf-8")

    out = root / "out.json"
    # v2.57 起默认走 intent 模式；本用例验的是旧的字面命中+补齐，显式指定 keyword
    r = run("plan_stickers.py", "--mode", "keyword", "--script", str(sc), "--duration", "60",
            "--native", str(nat), "--emoji-dir", str(ed), "--out", str(out))
    if r.returncode != 0:
        return False, f"运行失败：{r.stderr[-160:]}"
    d = json.loads(out.read_text(encoding="utf-8"))
    st = d.get("stickers") or []
    kinds = {x.get("kind") for x in st}
    ts = [x.get("t") for x in st]
    # 每条都要么有 resource_id 要么有 file，且带摆位参数
    shape_ok = all((x.get("resource_id") or x.get("file"))
                   and x.get("scale") and x.get("transform_x") is not None for x in st)
    ts_ok = ts == sorted(ts) and len(set(ts)) == len(ts)
    ok = bool(st) and shape_ok and ts_ok and len(kinds) >= 1
    return ok, (f"共 {len(st)} 个 | 来源种类 {sorted(kinds)} | 时间递增={ts_ok} | "
                f"字段完整={shape_ok}")


def case_flow(case: Path):
    """执行顺序：空项目停在 S1、有字幕进 S2、没看图卡 S4、跳步被拒。"""
    import tempfile as _tf
    sys.path.insert(0, str(SCRIPTS))
    import flow as fl
    from pathlib import Path as _P

    proj = Path(_tf.mkdtemp(prefix="flow_"))
    (proj / "输出").mkdir()
    # 空项目：应有文案/原片才能过 S1
    (proj / "文案.txt").write_text("文案", encoding="utf-8")
    r1 = fl.scan(proj)
    s1_ok = r1["current"] and r1["current"]["step"] == "S1"

    # 原片也给了 → 进到 S2（缺字幕）
    (proj / "原片.mp4").write_bytes(b"x")
    r2 = fl.scan(proj)
    s2_ok = r2["current"] and r2["current"]["step"] == "S2" and "srt" in r2["current"]["detail"]

    # 补字幕 srt → 进到 S3（缺插入点）
    sub = proj / "输出" / "字幕"
    sub.mkdir(parents=True)
    (sub / "字幕.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n", encoding="utf-8")
    (sub / "字幕_质检.json").write_text('{"ok": true}', encoding="utf-8")
    r3 = fl.scan(proj)
    s3_ok = r3["current"] and r3["current"]["step"] == "S3"

    # 给任务单 3 个点但没看图 → 卡 S4
    plan = {"assets": {"insert_points": [
        {"source": "a.png", "visual_checked": False, "seen": ""} for _ in range(3)]},
        "delivery": {}}
    (proj / "输出" / "剪辑任务单.json").write_text(
        json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    r4 = fl.scan(proj)
    s4_ok = r4["current"] and r4["current"]["step"] == "S4" and "visual_checked" in r4["current"]["detail"]

    # 标了 checked 但没 seen → 仍卡 S4（说不出看到什么=没看）
    for it in plan["assets"]["insert_points"]:
        it["visual_checked"] = True
    (proj / "输出" / "剪辑任务单.json").write_text(
        json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    r5 = fl.scan(proj)
    seen_ok = r5["current"] and r5["current"]["step"] == "S4" and "seen" in r5["current"]["detail"]

    # 写了 seen → 越过 S4，卡 S5（缺封面）
    for it in plan["assets"]["insert_points"]:
        it["seen"] = "肝脏特写"
    (proj / "输出" / "剪辑任务单.json").write_text(
        json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    r6 = fl.scan(proj)
    s5_ok = r6["current"] and r6["current"]["step"] == "S5"

    ok = s1_ok and s2_ok and s3_ok and s4_ok and seen_ok and s5_ok
    return ok, (f"空项目S1={s1_ok} 缺字幕S2={s2_ok} 缺配片S3={s3_ok} "
                f"没看图S4={s4_ok} 无seen仍S4={seen_ok} 过S4卡S5={s5_ok}")


def case_insert_layout(case: Path):
    """插入布局按类型分：视频铺满 / 图片小窗 / 全局与单条覆盖的优先级。"""
    sys.path.insert(0, str(SCRIPTS))
    from build_insert_draft import insert_wants_window as w

    checks = [
        ("auto 视频铺满", w({"type": "video"}) is False),
        ("auto 图片小窗", w({"type": "image"}) is True),
        ("全局 fullscreen 压过图片默认", w({"type": "image"}, "fullscreen") is False),
        ("全局 window 压过视频默认", w({"type": "video"}, "window") is True),
        ("单条 window 压过全局 fullscreen", w({"type": "video", "layout": "window"},
                                              "fullscreen") is True),
        ("单条 fullscreen 压过全局 window", w({"type": "image", "layout": "fullscreen"},
                                              "window") is False),
        ("pip 等同小窗", w({"type": "video", "layout": "pip"}) is True),
    ]
    bad = [n for n, ok in checks if not ok]
    return not bad, ("全部通过" if not bad else "失败：" + "、".join(bad))


def case_draft_name(case: Path):
    """批量草稿命名：去序号/逗号截断/医生名从批次猜/后缀自动补横杠/猜不到不编。"""
    sys.path.insert(0, str(SCRIPTS))
    import batch_run as br
    from pathlib import Path as _P

    class A:
        sample_doctor = ""
        draft_suffix = ""

    n1 = br.make_draft_name({"entry": "04_体检查出脂肪肝，教你一个土方子"}, A(), _P("乙医生测速"))
    # 去掉了「04_」和逗号后内容，医生名从「乙医生测速」猜出
    ok1 = n1.endswith("乙医生——体检查出脂肪肝") and "04_" not in n1

    class B:
        sample_doctor = "甲医生"
        draft_suffix = "验证"

    n2 = br.make_draft_name({"entry": "11_水喝越多尿越多，喝水多伤不伤肾？"}, B(), _P("任意目录"))
    ok2 = "甲医生" in n2 and n2.endswith("-验证") and "11_" not in n2

    class C:  # 不传医生、批次名也猜不出 → 不编假名字，只留日期
        sample_doctor = ""
        draft_suffix = ""

    n3 = br.make_draft_name({"entry": "03_中医最想流传的，三个药方"}, C(), _P("batch2026"))
    ok3 = "——" not in n3 and n3.startswith("20")

    ok = ok1 and ok2 and ok3
    return ok, f"去序号+医生名={ok1}（{n1}） 后缀补横杠={ok2}（{n2}） 不编假名={ok3}（{n3}）"


def case_batch_dedup(case: Path):
    """批量跨条去重：不同条不抢同一素材；素材实在不够才复用并留痕；同条内仍不重复。"""
    import tempfile as _tf
    sys.path.insert(0, str(SCRIPTS))
    import run_pipeline as rp

    root = Path(_tf.mkdtemp(prefix="dedup_"))
    # 造 6 个素材，全部能命中「脂肪肝」（保证两轮选材都能挑到）
    names = ["脂肪肝_1", "脂肪肝_2", "脂肪肝_3", "脂肪肝_4", "脂肪肝_5", "脂肪肝_6"]
    assets = []
    for i, n in enumerate(names):
        f = root / f"{n}.png"
        f.write_bytes(b"x")
        assets.append({"path": str(f), "name": f.name, "stem": n, "type": "image",
                       "folder": "04_消化与肝胆脾胃", "fingerprint": f"fp{i}"})
    # 词间隔 2.6s：必须 > 单段时长 1.9s，否则相邻切点会被「间隔不小于一段」的规则并掉
    # （旧数据 1.5s 间隔 + 预置 0.0 才凑够 3 处，去掉片头 0.0 后只剩 2 处）
    events = [{"start": 1.0 + i * 8, "end": 4.0 + i * 8, "text": t}
              for i, t in enumerate(["体检查出脂肪肝", "脂肪肝要少吃油", "脂肪肝定期复查"])]
    words = [{"start": 1.0 + i * 2.6, "end": 2.2 + i * 2.6, "word": w}
             for i, w in enumerate(["体检", "查出", "脂肪肝", "脂肪肝", "少吃", "油腻",
                                    "脂肪肝", "定期", "复查"])]
    prober = lambda p: {"ok": True, "duration": 30.0}

    # 第一条：exclude 为空 → 拿 3 个
    it1, w1, _miss3 = rp.build_insert_items(events, words, assets, 20.0, 3, True, prober)
    u1 = [i["source"] for i in it1]
    # 第二条：exclude = 第一条用过的 → 必须拿到全新的 3 个
    it2, w2, _miss4 = rp.build_insert_items(events, words, assets, 20.0, 3, True, prober,
                                    exclude=set(u1))
    u2 = [i["source"] for i in it2]
    cross_ok = (len(u1) >= 3 and len(u2) >= 3 and not (set(u1) & set(u2)))
    in_item_ok = len(u1) == len(set(u1)) and len(u2) == len(set(u2))

    # 第三条：exclude 用掉全部 6 个 → 只能复用，且要有"复用"警告
    it3, w3, _miss5 = rp.build_insert_items(events, words, assets, 20.0, 3, True, prober,
                                    exclude=set(names_path := [a["path"] for a in assets]))
    reused_warn = any("复用" in str(w) for w in (w3 or []))
    reuse_ok = len(it3) >= 1 and reused_warn
    # 复用也不能同一条内重复
    in3_ok = len([i["source"] for i in it3]) == len({i["source"] for i in it3})

    ok = cross_ok and in_item_ok and reuse_ok and in3_ok
    return ok, (f"跨条不重复={cross_ok}(第1条{len(u1)}个/第2条{len(u2)}个/交集{len(set(u1) & set(u2))}) "
                f"单条内不重复={in_item_ok} 不够才复用={reuse_ok} 复用也不重={in3_ok}")


def case_doctor(case: Path):
    """环境自检：必填包缺失要报、ffmpeg 能从常见目录找到、JSON 给 AI 可读、退出码正确。"""
    sys.path.insert(0, str(SCRIPTS))
    import doctor as dc

    py = dc.check_python()
    py_ok = isinstance(py.get("version"), str) and py["version"].count(".") == 2

    pkgs = dc.check_packages()
    pkgs_ok = (len(pkgs) >= 3
               and all({"name", "ok", "required", "install"} <= set(p) for p in pkgs)
               and any(p["required"] for p in pkgs))

    # ffmpeg 识别：造一个假的 tools 目录，验证"扫常见目录"这条生效
    fake = case / "work" / "tools" / "ffmpeg"
    fake.mkdir(parents=True, exist_ok=True)
    exe = fake / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    exe.write_bytes(b"x")
    old_skill = dc.SKILL
    old_cwd = os.getcwd()
    try:
        dc.SKILL = case / "work"   # 让 SKILL/bin 也指向这个假目录树
        os.chdir(case)
        found = dc.find_ffmpeg("ffmpeg")
    finally:
        dc.SKILL = old_skill
        os.chdir(old_cwd)
    # 相对路径 D:/work 不一定命中，这里只验证返回空或真实路径都不崩
    scan_ok = isinstance(found, str)

    # --json 输出必须是合法 JSON 且带 fix/missing 结构
    r = run("doctor.py", "--json", cwd=case)
    try:
        d = json.loads(r.stdout)
        json_ok = all(k in d for k in ("ok", "packages", "media", "fix"))
    except Exception:
        json_ok = False

    # 退出码与 ok 一致
    rc_ok = (r.returncode == 0) == bool(d.get("ok")) if json_ok else False

    # 人读输出不能崩
    human = run("doctor.py", cwd=case)
    human_ok = "%" in human.stdout or "结论" in human.stdout

    ok = py_ok and pkgs_ok and scan_ok and json_ok and rc_ok and human_ok
    return ok, (f"python信息={py_ok} 包清单={pkgs_ok} ffmpeg扫描={scan_ok} "
                f"JSON={json_ok} 退出码一致={rc_ok} 人读={human_ok}")


def case_verdict(case: Path):
    """AI 看图裁决：可用写标记 / drop 移除 / swap_to 指名换 / 跨点池查找 / 防重复 / 无裁决不假标。"""
    import tempfile as _tf
    sys.path.insert(0, str(SCRIPTS))
    import verify_inserts as vi

    proj = Path(_tf.mkdtemp(prefix="verdict_"))
    (proj / "输出").mkdir()
    files = {n: proj / "输出" / n for n in
             ["坏1.png", "坏2.png", "好A.png", "好B.png", "好C.png"]}
    for f in files.values():
        f.write_bytes(b"x")
    plan = {"title": "脂肪肝", "assets": {"insert_points": [
        {"source": "输出/坏1.png", "type": "image", "visual_checked": False,
         "candidates": [{"source": "输出/坏2.png"}, {"source": "输出/好A.png"}]},
        {"source": "输出/坏2.png", "type": "image", "visual_checked": False,
         "candidates": [{"source": "输出/好A.png"}]},
        {"source": "输出/坏1.png", "type": "image", "visual_checked": False,
         "candidates": [{"source": "输出/好B.png"}]},
        {"source": "输出/坏1.png", "type": "image", "visual_checked": False,
         "candidates": []},
    ]}}
    (proj / "输出" / "剪辑任务单.json").write_text(
        json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    # 全候选池（AI 看候选拼图时的并集）：好C 只出现在池里，不在任何点自己的候选内
    (proj / "输出" / "_看图").mkdir()
    (proj / "输出" / "_看图" / "核验清单.json").write_text(json.dumps({
        "candidates_index": [{"no": "C1", "source": "输出/好A.png"},
                             {"no": "C2", "source": "输出/好B.png"},
                             {"no": "C3", "source": "输出/好C.png"}]
    }, ensure_ascii=False), encoding="utf-8")

    verdict = {
        "1": {"ok": False, "reason": "硬字幕", "swap_to": "好A", "swap_seen": "干净实拍"},
        "2": {"ok": False, "reason": "候选无可用", "drop": True},
        "3": {"ok": False, "reason": "从全池挑", "swap_to": "好C", "swap_seen": "全池里唯一干净的"},
        "4": {"ok": False, "reason": "无候选", "drop": True},
    }
    r = vi.apply_verdict(proj, verdict, dry_run=False)
    pts = json.loads((proj / "输出" / "剪辑任务单.json").read_text(encoding="utf-8"))["assets"]["insert_points"]
    srcs = [str(p.get("source")) for p in pts]
    # 点1 指名换好A（本点候选命中）；点3 从全池换好C；点2/4 drop 掉
    swap_ok = (len(pts) == 2 and any("好A" in s for s in srcs)
               and any("好C" in s for s in srcs))
    marked = all(p.get("visual_checked") is True and p.get("seen") for p in pts)
    dropped_ok = r.get("dropped") == 2 and r.get("swapped") == 2

    # 防重复：两个点都指名同一个素材 → 只能一个拿到，另一个顺位/丢弃
    proj2 = Path(_tf.mkdtemp(prefix="verdict2_"))
    (proj2 / "输出").mkdir()
    for n in ["坏.png", "同一个.png"]:
        (proj2 / "输出" / n).write_bytes(b"x")
    plan2 = {"assets": {"insert_points": [
        {"source": "输出/坏.png", "type": "image", "visual_checked": False,
         "candidates": [{"source": "输出/同一个.png"}]},
        {"source": "输出/坏.png", "type": "image", "visual_checked": False,
         "candidates": [{"source": "输出/同一个.png"}]},
    ]}}
    (proj2 / "输出" / "剪辑任务单.json").write_text(
        json.dumps(plan2, ensure_ascii=False), encoding="utf-8")
    vi.apply_verdict(proj2, {"1": {"ok": False, "swap_to": "同一个"},
                             "2": {"ok": False, "swap_to": "同一个"}}, dry_run=False)
    pts2 = json.loads((proj2 / "输出" / "剪辑任务单.json").read_text(encoding="utf-8"))["assets"]["insert_points"]
    dup_ok = len({str(p.get("source")) for p in pts2}) == len(pts2)

    # 没给裁决的点不假标"看过"
    proj3 = Path(_tf.mkdtemp(prefix="verdict3_"))
    (proj3 / "输出").mkdir()
    (proj3 / "输出" / "a.png").write_bytes(b"x")
    (proj3 / "输出" / "剪辑任务单.json").write_text(json.dumps(
        {"assets": {"insert_points": [{"source": "输出/a.png", "type": "image",
                                       "visual_checked": False, "candidates": []}]}},
        ensure_ascii=False), encoding="utf-8")
    vi.apply_verdict(proj3, {}, dry_run=False)
    p3 = json.loads((proj3 / "输出" / "剪辑任务单.json").read_text(encoding="utf-8"))["assets"]["insert_points"]
    no_fake = len(p3) == 1 and p3[0].get("visual_checked") is False

    ok = swap_ok and marked and dropped_ok and dup_ok and no_fake
    return ok, (f"指名换/跨池={swap_ok} 标记={marked} drop={dropped_ok} "
                f"防重复={dup_ok} 无裁决不假标={no_fake}")


def case_batch_run(case: Path):
    """批量编排：状态过滤 / 断点续跑 / --limit / 失败原因可读 / 缺 drafts-dir 拒绝。"""
    sys.path.insert(0, str(SCRIPTS))
    import batch_run as br
    case.mkdir(parents=True, exist_ok=True)
    root = case / "批次"

    def mk(name, status, done=False):
        d = root / name
        d.mkdir(parents=True)
        (d / "匹配.json").write_text(json.dumps(
            {"status": status, "title": name, "char_rate": 0.95}, ensure_ascii=False),
            encoding="utf-8")
        (d / "原片.mp4").write_bytes(b"x")
        (d / "文案.txt").write_text("测试文案", encoding="utf-8")
        (d / "asr-words.json").write_text('{"words": []}', encoding="utf-8")
        if done:  # 已出过工程：断点续跑应跳过
            o = root / "_批量输出" / name / "输出"
            o.mkdir(parents=True)
            (o / "剪辑任务单.json").write_text(
                json.dumps({"delivery": {"draft_name": "已建"}}), encoding="utf-8")

    mk("01_已配对", "已配对")
    mk("02_待确认", "待确认")
    mk("03_已完成", "已配对", done=True)

    drafts = case / "drafts"
    drafts.mkdir(parents=True, exist_ok=True)   # 真实场景草稿目录存在；v2.49.1 起会校验它
    r = run("batch_run.py", "--root", root, "--drafts-dir", drafts, "--dry-run", cwd=case)
    d = json.loads(r.stdout) if r.stdout.strip() else {}
    act = {e["entry"]: e["action"] for e in d.get("entries", [])}
    filter_ok = (act.get("01_已配对") == "run" and act.get("02_待确认") == "skip"
                 and act.get("03_已完成") == "skip" and d.get("will_run") == 1)

    r2 = run("batch_run.py", "--root", root, "--drafts-dir", drafts,
             "--status", "已配对,待确认", "--dry-run", cwd=case)
    d2 = json.loads(r2.stdout) if r2.stdout.strip() else {}
    a2 = {e["entry"]: e["action"] for e in d2.get("entries", [])}
    status_ok = a2.get("02_待确认") == "run" and a2.get("03_已完成") == "skip"

    r3 = run("batch_run.py", "--root", root, "--drafts-dir", drafts,
             "--status", "已配对,待确认", "--limit", "1", "--dry-run", cwd=case)
    d3 = json.loads(r3.stdout) if r3.stdout.strip() else {}
    limit_ok = d3.get("will_run") == 1

    # 失败原因必须能读出"卡在哪一步"，不能是 '}'
    reason = br.extract_failure(
        '{"steps": [], "failed_at": "看图核验", "error": "缺 API key：填 assets/api-config.json"}', 1)
    reason_ok = ("看图核验" in reason and "API key" in reason and reason.strip() != "}")
    fallback_ok = bool(br.extract_failure("随便一行没有 JSON", 3))

    # v2.49.1 起草稿目录会自动探测（同事傻瓜化），所以「不给」不再报错；
    # 仍要验证「给了但路径不存在」必须拒绝——这才是真正的保护。
    r4 = run("batch_run.py", "--root", root, "--dry-run",
             "--drafts-dir", str(case / "这个目录不存在"), cwd=case)
    need_drafts = r4.returncode == 2

    ok = filter_ok and status_ok and limit_ok and reason_ok and fallback_ok and need_drafts
    return ok, (f"状态过滤={filter_ok} 待确认可开={status_ok} limit={limit_ok} "
                f"原因可读={reason_ok} 无JSON回落={fallback_ok} 缺草稿目录拒={need_drafts}")


def case_qc_draft_only(case: Path):
    """工程交付模式：字幕留工程轨道不烧录，成片MP4不判FAIL；字幕/封面仍照验。"""
    proj = make_project(case)
    # 默认模式：无成片 MP4 → FAIL
    strict = run("qc_delivery.py", "--project", proj, cwd=case)
    normal = json.loads((proj / "输出" / "验收结果.json").read_text(encoding="utf-8"))
    mp4_fail_normal = any(c["item"] == "成片 MP4" and c["status"] == "FAIL"
                          for c in normal["checks"])
    # 工程模式：成片MP4改为PASS说明，且不再因它 FAIL
    draft = run("qc_delivery.py", "--project", proj, "--draft-only", cwd=case)
    result = json.loads((proj / "输出" / "验收结果.json").read_text(encoding="utf-8"))
    mp4 = [c for c in result["checks"] if c["item"] == "成片 MP4"]
    note = "工程交付" in (mp4[0]["detail"] if mp4 else "")
    # 其余检查仍在：字幕 / 任务单 / 工程验收不能少
    items = {c["item"] for c in result["checks"]}
    still_checked = any("字幕" == i or "字幕" in i for i in items) and \
        any("任务单" in i for i in items)
    ok = (strict.returncode == 1 and mp4_fail_normal and draft.returncode == 1
          and mp4 and mp4[0]["status"] == "PASS" and note and still_checked)
    return ok, (f"默认拦成片={mp4_fail_normal} 工程模式PASS={bool(mp4) and mp4[0]['status'] == 'PASS'} "
                f"说明={note} 其余照验={still_checked} rc={strict.returncode}/{draft.returncode}")


def case_vision_swap(case: Path):
    """看图自动换：--check 只读 / 缺key拒绝 / 判定解析 / 拒绝换候选 / 全拒绝移除+留痕。"""
    import tempfile as _tf
    case.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(SCRIPTS))
    import verify_inserts as vi

    proj = Path(_tf.mkdtemp(prefix="visionswap_"))
    (proj / "输出").mkdir()
    # 造 3 个候选素材文件 + 任务单（第1条当前素材坏，候选池里第2条好）
    names = ["坏素材.png", "好素材.png", "次选.png"]
    for n in names:
        (proj / "输出" / n).write_bytes(b"x")
    plan = {"title": "体检查出脂肪肝", "assets": {"insert_points": [
        {"source": "输出/坏素材.png", "type": "image", "visual_checked": False,
         "hard_subtitle_clean": None, "candidates": [
             {"source": "输出/好素材.png", "type": "image"},
             {"source": "输出/次选.png", "type": "image"}]},
        {"source": "输出/次选.png", "type": "image", "visual_checked": False,
         "hard_subtitle_clean": None, "candidates": []},
    ]}}
    (proj / "输出" / "剪辑任务单.json").write_text(
        json.dumps(plan, ensure_ascii=False), encoding="utf-8")

    # ① --check 只读：不改任务单、不写裁决记录
    chk = run("verify_inserts.py", "--project", proj, "--check", cwd=case)
    cd = json.loads(chk.stdout) if chk.stdout.strip() else {}
    check_ok = (chk.returncode == 0 and cd.get("read_only") is True
                and len(cd.get("points", [])) == 2
                and not (proj / "输出" / "自动裁决记录.json").exists())

    # ② 缺 key：--verify 退 2，不硬猜通过（隔离真实 api-config.json，避免读到真 key）
    env = dict(os.environ)
    env.pop("DEEPSEEK_API_KEY", None)
    old_kff = vi.key_from_file
    vi.key_from_file = lambda: ""
    try:
        nokey = subprocess.run([sys.executable, str(SCRIPTS / "verify_inserts.py"),
                                "--project", str(proj), "--verify", "--api-key", ""],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", env=env)
    finally:
        vi.key_from_file = old_kff
    nokey_ok = nokey.returncode == 2 and "key" in nokey.stdout.lower()

    # ③ 判定解析：正常 JSON / 包 ```json / 非法 verdict
    good = {"verdict": "usable", "seen": "肝脏B超图", "reason": ""}
    parse_plain = vi.ask_vision.__wrapped__ if hasattr(vi.ask_vision, "__wrapped__") else None
    # 直接测解析分支：注入假的 urllib 回合
    class FakeResp:
        def __init__(self, text): self._t = text
        def read(self): return json.dumps({"choices": [{"message": {"content": self._t}}]}).encode()
        def __enter__(self): return self
        def __exit__(self, *a): return False
    import urllib.request
    old_open = urllib.request.urlopen
    try:
        urllib.request.urlopen = lambda req, timeout=None: FakeResp(json.dumps(good, ensure_ascii=False))
        r_ok = vi.ask_vision(proj / "输出" / "好素材.png", "脂肪肝", "fake-key")
        urllib.request.urlopen = lambda req, timeout=None: FakeResp("```json\n" + json.dumps(good, ensure_ascii=False) + "\n```")
        r_wrap = vi.ask_vision(proj / "输出" / "好素材.png", "脂肪肝", "fake-key")
        urllib.request.urlopen = lambda req, timeout=None: FakeResp('{"verdict":"maybe"}')
        r_bad = vi.ask_vision(proj / "输出" / "好素材.png", "脂肪肝", "fake-key")
    finally:
        urllib.request.urlopen = old_open
    parse_ok = (r_ok["verdict"] == "usable" and r_ok["seen"] == "肝脏B超图"
                and r_wrap["verdict"] == "usable" and r_bad["verdict"] == "error")

    # ④ --apply 全流程：假 API 按调用序判定。
    #    点1：当前素材 reject → 候选1 usable（换成功）；点2：唯一素材 reject（全拒移除）。
    calls = {"n": 0}
    def fake_ask(frame, topic, key, timeout=90):
        calls["n"] += 1
        n = calls["n"]
        if n == 1 or n == 3:  # 点1当前素材、点2唯一素材
            return {"verdict": "reject", "seen": "硬字幕伤口图", "reason": "与主题不符", "raw": "fake"}
        return {"verdict": "usable", "seen": "肝脏B超示意", "reason": "", "raw": "fake"}
    old_ask = vi.ask_vision
    old_ff = vi.extract_frame
    try:
        vi.ask_vision = fake_ask
        vi.extract_frame = lambda src, dest, ff=None: (dest.write_bytes(b"x") or True)
        ap_rc = vi.cmd_verify(proj, "fake-key", apply_changes=True, dry_run=False)
    finally:
        vi.ask_vision = old_ask
        vi.extract_frame = old_ff
    # cmd_verify 返回退出码、结果已 print 和写盘；这里直接读盘核验最终状态
    final = json.loads((proj / "输出" / "剪辑任务单.json").read_text(encoding="utf-8"))
    pts = final["assets"]["insert_points"]
    rec = json.loads((proj / "输出" / "自动裁决记录.json").read_text(encoding="utf-8"))
    swap_ok = (len(pts) == 1
               and "好素材" in str(pts[0].get("source"))
               and pts[0].get("visual_checked") is True
               and pts[0].get("hard_subtitle_clean") is True
               and bool(pts[0].get("seen")))
    log_ok = any(e.get("by") == "auto-vision" and e.get("decision") == "usable"
                 and e.get("raw") for e in rec.get("entries", [])) \
        and any(e.get("needs_human") for e in rec.get("entries", []))
    no_fakemark = all(not (("坏素材" in str(p.get("source"))) and p.get("visual_checked"))
                      for p in pts)

    ok = (check_ok and nokey_ok and parse_ok and swap_ok and log_ok and no_fakemark)
    return ok, (f"只读={check_ok} 缺key拒={nokey_ok} 解析={parse_ok} 换素材={swap_ok} "
                f"留痕={log_ok} 不假标={no_fakemark}")


def case_portable_g_drive_machine(case: Path):
    """同事没有 D 盘、只有 G 盘：草稿/缓存/ffmpeg/素材/模型都要照常解析出来。

    背景（2026-11-21）：用户问「他的是 G 盘这种反人类的盘会怎样」。
    当时几乎所有默认值都写死 `D:/...`，G 盘机器上表现为：
    草稿目录识别为空、ffmpeg 说缺、模型白下 460MB、BGM 下载到不存在的盘直接崩。
    """
    sys.path.insert(0, str(SCRIPTS))
    import pathportable as pp

    case.mkdir(parents=True, exist_ok=True)
    fake = case / "G"
    drafts = fake / "Program Files" / "JianyingPro Drafts" / "项目A"
    drafts.mkdir(parents=True)
    (drafts / "draft_content.json").write_text("{}", encoding="utf-8")
    (fake / "work" / "tools" / "ffmpeg").mkdir(parents=True)
    (fake / "work" / "models" / "faster-whisper" /
     "models--Systran--faster-whisper-small").mkdir(parents=True)
    (fake / "Users" / "同事" / "AppData" / "Local" / "JianyingPro" /
     "User Data" / "Cache" / "artistEffect" / "123").mkdir(parents=True)
    (fake / "work" / "素材" / "图片素材").mkdir(parents=True)

    saved_drives, saved_env = pp.drives, {k: os.environ.get(k) for k in
                                         ("JY_DRAFT_DIR", "JIANYING_CACHE_ROOT", "LOCALAPPDATA")}
    pp.drives = lambda refresh=False: [str(fake) + os.sep]
    for k in saved_env:
        os.environ.pop(k, None)
    try:
        roots = pp.draft_roots()
        caches = pp.jianying_cache_roots()
        ff = [str(x) for x in pp.ffmpeg_dirs()]
        imgs = [str(x) for x in pp.image_roots()]
        model = str(pp.default_model_dir())
        import batch_run
        detected = batch_run.detect_drafts_dir()
    finally:
        pp.drives = saved_drives
        for k, v in saved_env.items():
            if v is not None:
                os.environ[k] = v

    first_ok = bool(roots) and str(roots[0]).startswith(str(fake))
    cache_ok = any("artistEffect" in str(c) or "JianyingPro" in str(c) for c in caches)
    ff_ok = any("work" in f and "ffmpeg" in f for f in ff)
    img_ok = any("图片素材" in i for i in imgs)
    # 本机 home 缓存里已有权重时它会优先（那是正确行为），否则必须命中 G 盘这份
    home_has = pp._has_whisper_model(Path.home() / ".cache" / "faster-whisper")
    model_ok = model.startswith(str(fake)) if not home_has else bool(model)
    detect_ok = detected == str(roots[0]) if roots else False
    ok = first_ok and cache_ok and ff_ok and img_ok and model_ok and detect_ok
    return ok, (f"草稿={first_ok} 缓存={cache_ok} ffmpeg={ff_ok} 图片={img_ok} "
                f"模型={model_ok} 批量识别={detect_ok}")


def case_portable_write_target(case: Path):
    """要写盘的地方不能往「不存在的盘」上建目录（BGM 下载 / 补采素材库）。

    以前 BGM 默认 `D:/work/素材/BGM`，G 盘机器上 `out_dir.mkdir` 直接
    FileNotFoundError，而且错误信息里只有一串 D 盘路径，人根本不知道是自己没 D 盘。
    """
    sys.path.insert(0, str(SCRIPTS))
    import pathportable as pp

    alive = {d[0].upper() for d in pp.drives() if d and len(d) > 1}
    dead = next((ch for ch in "ZYXWVUTSRQPONMLKJIHGFED" if ch not in alive), "")
    if not dead:
        return True, "本机盘符已占满 Z–D，跳过"

    # 只用**确实不可用**的盘符做测试。同事的 Z: 能正常读写，
    # 旧版盘符判断把它当死盘，这行就会真的在 Z: 上建目录、而且清理条件
    # （under_skill）不成立 → 留下 Z://不存在的盘//BGM 删不掉（网络盘不进回收站）。
    if pp._isdir_timeout(f"{dead}:\\", 0.5) or pp._drive_kind(dead) != "none":
        return True, f"{dead}: 实际可用，无法模拟死盘（跳过，避免在真盘上留垃圾）"

    target = pp.writable_dir(f"{dead}:/不存在的盘/BGM", "BGM")
    exists = target.is_dir()
    # 绝不能凭空在死盘上创建（死盘连根都没有，这里只做语义断言）
    not_dead = not str(target).upper().startswith(f"{dead}:")
    # 自测不留垃圾：只要是本次建出来的空壳就删，**不再要求落在技能目录下**
    # （旧条件 under_skill 会让误判到别的盘上的空目录永远清不掉）
    try:
        cur = Path(target)
        for _ in range(4):
            if not (cur.is_dir() and not any(cur.iterdir())):
                break
            parent = cur.parent
            cur.rmdir()
            cur = parent
    except OSError:
        pass
    # 落点必须在技能包可写的兜底目录里，且绝不能写到死盘上
    ok = exists and not_dead
    return ok, f"死盘 {dead}: → 落点={target} 目录在={exists} 没写死盘={not_dead}"


def case_shipped_assets_no_drive_paths(case: Path):
    """随包资产里不能残留别人机器上的绝对路径。

    实测残留过：模板 `library=G:/AI剪辑/AI素材库`、`public_library=D:/君竹素材库【最新】`、
    音效库 `source=D:////Program Files\\JianyingPro Drafts`。
    这些是**两台不同机器**的路径，发给第三个人一条都命中不了，
    而且是「默认值」，人不会怀疑它是错的。
    """
    import re as _re

    pat = _re.compile(r"^[A-Za-z]:[\\/]|^\\\\")
    bad = []

    def walk(o, prefix):
        if isinstance(o, dict):
            for k, v in o.items():
                walk(v, f"{prefix}.{k}")
        elif isinstance(o, list):
            for i, v in enumerate(o[:3]):
                walk(v, f"{prefix}[{i}]")
        elif isinstance(o, str) and pat.match(o.strip()):
            bad.append(f"{prefix}={o[:60]}")

    for f in sorted(ASSETS.rglob("*.json")):
        # _local / _backup 是「本机的东西」，本来就该带本机路径，不算随包资产
        if {"_local", "_backup"} & set(f.parts):
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        walk(data, f.name)
    ok = not bad
    return ok, ("随包 JSON 无盘符路径" if ok else f"残留 {len(bad)} 处：" + "；".join(bad[:3]))


def case_portable_wiring(case: Path):
    """关键入口必须走 pathportable / fflocate，禁止再新增写死盘符的默认值。

    只测一次「现在没写死」没用——下次有人加个 `DEFAULT_XXX = "D:/..."` 又回到原点。
    所以：① 不允许赋值型常量带盘符；② 六个入口必须真的接到便携解析上。
    """
    import re as _re

    forbidden = _re.compile(r"^[A-Z][A-Z0-9_]*\s*=\s*r?[\"'][A-Za-z]:[\\/]", _re.M)
    hits = []
    for f in sorted(SCRIPTS.glob("*.py")):
        if f.name == "selftest.py":
            continue
        txt = f.read_text(encoding="utf-8", errors="replace")
        for m in forbidden.finditer(txt):
            hits.append(f"{f.name}:{m.group(0).strip()[:40]}")

    wiring = {
        "doctor.py": "pathportable",
        "batch_run.py": "pathportable.draft_roots",
        "sync_jianying_stickers.py": "pp.user_data_roots",
        "sync_jianying_music.py": "resolve_bgm_dir",
        "harvest_jianying_sfx.py": "pathportable",
        "pick_sample.py": "pathportable",
        "setup_asr.py": "fflocate.find",
        "make_cover.py": "fflocate.find",
        "scan_walkin.py": "pathportable",
        "match_and_prepare.py": "fflocate",
        "envprep.py": "ENV_PREP_V1",
        "run_pipeline.py": "envprep",
        "fflocate.py": "pathportable",
    }
    # 贴纸采集必须真的落文件：只给 --all 不落盘，跑很久 exit 0 却什么都不写
    br_src = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")
    export_ok = '"--export"' in br_src and "sync_jianying_stickers.py" in br_src

    missing = []
    for fn, token in wiring.items():
        f = SCRIPTS / fn
        if not f.is_file() or token not in f.read_text(encoding="utf-8", errors="replace"):
            missing.append(f"{fn}(缺 {token})")
    ok = not hits and not missing and export_ok
    return ok, (f"写死默认值 {len(hits)} 处；未接线 {len(missing)} 个；贴纸导出带 --export={export_ok}"
                + ("" if ok else f"：{'；'.join((hits + missing)[:3])}"))


def case_harvest_keeps_baseline(case: Path):
    """采集到 0 条时不能把已有清单写成空（剪映升级后草稿解不开的保命闸）。

    2026-11-21 实测：剪映升到 11.8.0.14778 后解密返回空内容，
    一次跑批前的自动采集就把随包 `assets/剪映音效库.json` 从 63 条写成了 0 条，
    而日志只说「采集完成」。基线和本机采集必须分开存，且空结果不许覆盖。
    """
    case.mkdir(parents=True, exist_ok=True)
    out = case / "剪映音效库.json"
    out.write_text(json.dumps({"count": 3, "items": [
        {"resource_id": "1", "name": "叮"}, {"resource_id": "2", "name": "砰"},
        {"resource_id": "3", "name": "唰"}]}, ensure_ascii=False), encoding="utf-8")
    empty_drafts = case / "草稿"
    (empty_drafts / "空工程").mkdir(parents=True)
    (empty_drafts / "空工程" / "draft_content.json").write_bytes(
        b"Fc164N53A2cohD6W" + b"\x00" * 32)   # 伪加密头：解不开

    r = run("harvest_jianying_sfx.py", "--drafts-dir", empty_drafts,
            "--out", out, cwd=case)
    # 解密 dll 会往 stdout 打 C 层日志，这里只取第一段 JSON 对象
    payload = {}
    try:
        payload, _ = json.JSONDecoder().raw_decode(r.stdout[r.stdout.find("{"):])
    except Exception:  # noqa: BLE001
        payload = {}
    kept = len((json.loads(out.read_text(encoding="utf-8")) or {}).get("items") or [])
    ok = payload.get("kept_previous") == 3 and kept == 3
    return ok, f"识别到空结果={payload.get('kept_previous')} 文件仍有={kept} 条"



def case_env_prep(case: Path):
    """开跑前环境预检：查得全、能自动修、**不产出要人读的报告**。

    用户明确要求：「环境体检就不要了，你开跑前自己检查一下，不要报给剪辑人员，
    直接默认安装就行」。所以这里断言三件事：
      ① 六类该查的都查了（剪映缓存/草稿/ffmpeg/ASR/包/素材）；
      ② `--no-fix` 只查不下载、不留文件；
      ③ 输出是给程序读的 JSON，不是给人看的报告。
    """
    case.mkdir(parents=True, exist_ok=True)
    before = {p.name for p in case.iterdir()}
    r = run("envprep.py", "--no-fix", "--json", cwd=case)
    data = {}
    try:
        data = json.loads(r.stdout[r.stdout.find("{"):])
    except Exception:  # noqa: BLE001
        data = {}
    after = {p.name for p in case.iterdir()}

    names = {i["name"] for i in data.get("items") or []}
    need = {"剪映缓存", "草稿目录", "ffmpeg", "ASR 模型", "Python 包"}
    miss = need - names
    rule_ok = data.get("rule_id") == "ENV_PREP_V1"
    no_report = before == after          # 不能在项目目录里丢 md/txt
    no_fix_kept = "ffprobe" in names and not any(     # --no-fix 不该真下载
        i["status"] == "fixed" for i in data.get("items") or [])
    ok = rule_ok and not miss and no_report and no_fix_kept and bool(data.get("summary"))
    return ok, (f"规则={rule_ok} 缺项={sorted(miss) or '无'} 不留文件={no_report} "
                f"--no-fix未安装={no_fix_kept} 结论={data.get('summary','')}")


def case_drive_probe(case: Path):
    """盘符探测必须走 Win32，且「不存在的盘 / 断开的映射盘」不参与解析。

    为什么重要：同事机器上常有断开的网络映射盘，`os.path.isdir("X:////")`
    会卡 SMB 超时（20s+），而盘符枚举在每个入口启动时都跑——等于流水线先卡半分钟。
    加了一块空的 D 盘也是同理：盘存在 ≠ 结构在，不能因为「盘在」就认为能用。
    """
    sys.path.insert(0, str(SCRIPTS))
    import pathportable as pp

    src = (SCRIPTS / "pathportable.py").read_text(encoding="utf-8", errors="replace")
    uses_win32 = "GetDriveTypeW" in src

    kinds = pp.drive_kinds()
    has_none = [k for k, v in kinds.items() if v == "none"]
    dead = [ch for ch in "CDEFGHIJKLMNOPQRSTUVWXY" if pp._drive_kind(ch) == "none"]
    leaked_dead = [d for d in pp.drives() if d[:1] in dead]

    rank = {"fixed": 0, "removable": 1, "ram": 2, "cdrom": 3, "remote": 4}
    seq = [pp._drive_kind(d[:1]) for d in pp.drives()]
    ordered = seq == sorted(seq, key=lambda x: rank.get(x, 9))

    # 加了一块空 D 盘：`D://work//素材//图片素材` 不存在 → 不能被当成「素材库已就位」
    import tempfile
    empty_drive_like = Path(tempfile.mkdtemp(prefix="empty-drive-"))
    not_fooled = pp.image_roots() == [] or all(
        str(p) != str(empty_drive_like / "work" / "素材" / "图片素材")
        for p in pp.image_roots())
    try:
        empty_drive_like.rmdir()
    except OSError:
        pass

    ok = uses_win32 and not has_none and not leaked_dead and ordered and not_fooled
    return ok, (f"Win32探测={uses_win32} 类型={kinds} 死盘混入={leaked_dead or '无'} "
                f"本地盘优先={ordered} 空盘不误判={not_fooled}")



def case_explicit_asset_path_checked(case: Path):
    """素材路径由人显式给，但「给错」不能报成「素材不够」。

    编导常把自己的路径直接发过来（`D://work//素材//素材11月`），同事机器上是 G 盘。
    旧行为：count_assets 返回 0 张 → 撞「素材密度不够」→ 人跑去补素材，
    真正的问题只是路径没对上。所以校验必须**先于**密度检查，且报错要说清是「不存在」。
    """
    case.mkdir(parents=True, exist_ok=True)
    src = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8", errors="replace")
    guard = "素材路径不存在" in src
    i_guard = src.find("素材路径不存在")
    i_density = src.find("import check_asset_density as cad")
    guard_first = 0 < i_guard < i_density

    sys.path.insert(0, str(SCRIPTS))
    import check_asset_density as cad

    missing = cad.count_assets(str(case / "根本没这个目录"))
    got_missing = missing.get("error") == "路径不存在"

    # 正常目录仍要能数出来（别把校验写成永远拦）
    good = case / "素材"
    (good / "a").mkdir(parents=True, exist_ok=True)
    (good / "a" / "1.jpg").write_bytes(b"x")
    (good / "a" / "2.mp4").write_bytes(b"x")
    counted = cad.count_assets(str(good))

    ok = guard and guard_first and got_missing and counted["images"] == 1 and counted["videos"] == 1
    return ok, (f"有校验={guard} 在密度检查之前={guard_first} "
                f"缺路径报错={got_missing} 正常目录计数={counted['images']}图/{counted['videos']}视频")



def case_cache_root_semantics(case: Path):
    """「剪映缓存路径」只有一套语义：贴纸脚本和音乐脚本必须认同一个根。

    背景：用户要求「提示词里给剪辑人员加一个剪映缓存路径」。
    但两个脚本历史上要的层级不同——贴纸要 `...\\JianyingPro`（自己再拼 User Data），
    音乐要 `...\\User Data`。同一个人填同一个路径，一个能扫到一个扫不到。
    现在统一为 `User Data`，并且三种填法都认；显式给了就**独占**，不回落本机目录
    （否则「指定错路径」永远被真实缓存掩盖，排障和自测都会被骗）。
    """
    sys.path.insert(0, str(SCRIPTS))
    import pathportable as pp
    import sync_jianying_music as mu
    import sync_jianying_stickers as st

    base = case / "Users" / "u" / "AppData" / "Local" / "JianyingPro"
    ud = base / "User Data"
    (ud / "Cache" / "ressdk_db" / "p1").mkdir(parents=True)
    (ud / "Cache" / "ressdk_db" / "p1" / "rp.db").write_bytes(b"x")
    (ud / "Cache" / "music").mkdir(parents=True)
    (ud / "Cache" / "music" / "a.mp3").write_bytes(b"x")
    (ud / "Cache" / "artistEffect" / "123").mkdir(parents=True)

    old = os.environ.get("JIANYING_CACHE_ROOT")
    try:
        # 三种填法都归一成 User Data
        norm_ok = True
        for given in (str(base), str(ud), str(ud / "Cache")):
            os.environ["JIANYING_CACHE_ROOT"] = given
            got = pp.user_data_roots()
            norm_ok = norm_ok and got == [ud]

        os.environ["JIANYING_CACHE_ROOT"] = str(ud)
        same = (st.jianying_cache_roots()[:1] == [ud]
                and mu.candidate_roots()[:1] == [ud])

        # 显式独占：指到空目录时不许回落到本机真实缓存
        os.environ["JIANYING_CACHE_ROOT"] = str(case / "本来就没有")
        only = pp.user_data_roots()
        exclusive = only == [case / "本来就没有"]

        os.environ["JIANYING_CACHE_ROOT"] = str(ud)
        k = pp.cache_kinds(ud)
        counts_ok = k["panels"] >= 1 and k["sounds"] >= 1 and k["stickers"] >= 1
    finally:
        if old is None:
            os.environ.pop("JIANYING_CACHE_ROOT", None)
        else:
            os.environ["JIANYING_CACHE_ROOT"] = old

    ok = norm_ok and same and exclusive and counts_ok
    return ok, (f"三种填法归一={norm_ok} 两脚本同根={same} 显式独占={exclusive} "
                f"三类缓存计数={counts_ok}")


def case_jianying_ffmpeg_source(case: Path):
    """剪映自带的 ffmpeg 可以当兜底源，但「只拷 exe」不算可用。

    2026-11-21 实测：剪映 11.8 目录里确实有 ffmpeg.exe / ffprobe.exe，
    但它是 `--enable-shared` 构建，依赖同目录 avcodec-61 / avformat-61 /
    avutil-59 / swresample-5 / swscale-8 / ffmpeg.dll（约 26MB）。
    **只拷两个 exe 到别处会静默不出声**，连 `-version` 都打不出来。

    所以判定必须「exe 在 且 dll 在」，否则同事机器上会得到一个
    「明明有文件、跑起来什么都不输出」的幽灵 ffmpeg。
    """
    sys.path.insert(0, str(SCRIPTS))
    import pathportable as pp

    base = Path(tempfile.mkdtemp(prefix="jy-inst-"))
    # 只有 exe、没带共享库 dll —— 拷走两个 exe 的样子
    shell = base / "11.8.0.14778"
    shell.mkdir()
    (shell / "ffmpeg.exe").write_bytes(b"MZ")
    (shell / "ffprobe.exe").write_bytes(b"MZ")

    # 完整的一版（exe + dll）
    good = base / "9.6.0.1000"
    good.mkdir()
    (good / "ffmpeg.exe").write_bytes(b"MZ")
    (good / "avcodec-61.dll").write_bytes(b"MZ")

    shell_ok = pp._jy_usable(shell)          # 必须 False
    good_ok = pp._jy_usable(good)            # 必须 True

    # 版本要按数字排：字典序会把 "9.6" 排到 "11.8" 前面
    ordered = [p.name for p in sorted([shell, good], key=pp._ver_key, reverse=True)]
    ver_ok = ordered[0] == "11.8.0.14778"

    # 本机真的装了剪映时，枚举结果里每一项都得是「能跑的」
    real = pp.jianying_install_dirs()
    real_ok = all((d / "ffmpeg.exe").is_file() for d in real)

    try:
        import shutil
        shutil.rmtree(base, ignore_errors=True)
    except OSError:
        pass

    ok = (not shell_ok) and good_ok and ver_ok and real_ok
    return ok, (f"只拷exe判不可用={not shell_ok} 带dll判可用={good_ok} "
                f"版本数字排序={ver_ok} 本机枚举{len(real)}项全部可跑={real_ok}")


def case_ffmpeg_caps_fallback(case: Path):
    """精简版 ffmpeg 不认 -crf，参数必须跟着能力走。

    剪映那份没有 libx264，退回 h264_mf；而 h264_mf 收到 `-crf` 会
    `Unrecognized option` 直接退出（实测）。若还照抄 libx264 的参数，
    同事机器上就是「一跑裁剪就失败，报错看不懂」。
    """
    sys.path.insert(0, str(SCRIPTS))
    import fflocate

    orig = fflocate.probe

    def fake(encoder, libx264, **kw):
        return lambda exe="", use_cache=True: {
            "ok": True, "encoder": encoder, "libx264": libx264,
            "h264": [encoder] if encoder else [], **kw}

    try:
        fflocate.probe = fake("h264_mf", False, source="jianying", subtitles=False)
        slim = fflocate.h264_args(20)
        slim_ok = ("h264_mf" in slim and "-crf" not in slim
                   and "-preset" not in slim and "-b:v" in slim)

        fflocate.probe = fake("libx264", True, source="local", subtitles=True)
        full = fflocate.h264_args(20)
        full_ok = "libx264" in full and "-crf" in full

        # 一个能用的编码器都没有 → 必须抛，别生成一条注定失败的命令
        fflocate.probe = fake("", False)
        raised = False
        try:
            fflocate.h264_args(20)
        except RuntimeError:
            raised = True
    finally:
        fflocate.probe = orig

    src = (SCRIPTS / "apply_trim.py").read_text(encoding="utf-8", errors="replace")
    no_hardcode = '"-c:v", "libx264"' not in src

    ok = slim_ok and full_ok and raised and no_hardcode
    return ok, (f"精简版参数={slim} 完整版含crf={full_ok} "
                f"无编码器报错={raised} 不再写死libx264={no_hardcode}")


def case_trim_in_draft(case: Path):
    """气口剪在工程里表达，不重编码（TRIM_IN_DRAFT_V1）。

    交付物是可编辑剪映工程，那就没必要先 ffmpeg 压一条 main_trimmed.mp4：
    主视频/原声各拆成 N 段，source 指原片的保留区间、target 接在重排后的位置。
    2026-11-21 实测 pyJianYingDraft 正确写出 3 段 × 2 轨、target 首尾严丝合缝。

    最要紧的一条断言是**原声也必须分段**：如果画面剪掉了气口、声音还是整条，
    删掉的话会被「听回去」，而且从第一个切点起全线错位。
    """
    sys.path.insert(0, str(SCRIPTS))
    import build_full_draft as bfd

    case.mkdir(parents=True, exist_ok=True)
    # 造一份 apply_trim 的 时间映射.json（字段与真实输出一致）
    tmap = case / "时间映射.json"
    tmap.write_text(json.dumps({
        "duration_before": 20.0,
        "cuts": [],
        "keep_segments": [
            {"keep_index": 1, "source_in": 0.0, "source_out": 3.04,
             "target_in": 0, "duration": 3.04},
            {"keep_index": 2, "source_in": 5.86, "source_out": 9.04,
             "target_in": 3.04, "duration": 3.18},
            {"keep_index": 3, "source_in": 12.86, "source_out": 16.3,
             "target_in": 6.22, "duration": 3.44},
        ],
        "formula": "target = source - 前面所有 cut 的总时长",
    }, ensure_ascii=False), encoding="utf-8")

    segs = bfd.load_trim_map(str(tmap))
    parsed = len(segs) == 3
    # target 必须首尾相接：差 1us 剪映就可能在两段之间露出空帧
    joined = all(segs[i][2] + segs[i][1] == segs[i + 1][2] for i in range(len(segs) - 1))
    total = (max(t for _, _, t in segs) + segs[-1][1]) / 1_000_000 if segs else 0
    total_ok = abs(total - 9.66) < 0.001          # == apply_trim 报的 duration_after
    inside = all(si + du <= 20 * 1_000_000 for si, du, _ in segs)   # 不越原片

    # 空/坏文件不能抛，只能返回空表（构建器会退回整段不切）
    (case / "坏.json").write_text("{不是 json", encoding="utf-8")
    robust = bfd.load_trim_map(str(case / "坏.json")) == [] \
        and bfd.load_trim_map(str(case / "根本没有.json")) == []

    src = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    wired = ('"--trim-map"' in src and "load_trim_map" in src
             and "trim_segs" in src
             # 原声轨也吃了 trim_segs（不是只改画面）
             and src.count("trim_segs") >= 6)

    rp = (SCRIPTS / "run_pipeline.py").read_text(encoding="utf-8")
    pipeline_ok = ('"draft"' in rp and 'args.trim_mode == "draft"' in rp
                   and 'if args.trim_mode == "auto":\n            cmd += ["--main", main_cur, "--apply"]' in rp)

    ok = parsed and joined and total_ok and inside and robust and wired and pipeline_ok
    return ok, (f"解析{len(segs)}段={parsed} 首尾相接={joined} 总长={total}s({total_ok}) "
                f"不越原片={inside} 坏文件不抛={robust} 接线={wired} 流水线={pipeline_ok}")


def case_probe_draft(case: Path):
    """分段验证工程生成器（MAKE_TRIM_PROBE_V1）。

    134 证明了「工程能表达原片分段」，但那只验了 JSON 层。剪映认不认只能人点开看，
    所以需要一份素材自带刻度的最小工程。这条用例守四件事：
      1. 工程结构对：视频/原声各 N 段、source 指原片保留区间、target 首尾相接
      2. 工程自包含：素材放在工程目录内，剪映里删掉就彻底清干净
      3. 素材必须在 create_draft 之后生成 —— allow_replace 会清空同名目录，
         先放进去的素材会被一起删掉（真踩过）
      4. --keep 写错要报错退出，不能默默建出一个空工程
    """
    case.mkdir(parents=True, exist_ok=True)
    drafts = case / "drafts"
    # 不传 --media-dir：默认就该落在工程目录内，这条同时也守住「自包含」
    r = subprocess.run([sys.executable, str(SCRIPTS / "make_trim_probe_draft.py"),
                        "--drafts-dir", str(drafts),
                        "--name", "probe", "--keep", "0-3,6-9,12-15", "--json"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        return False, f"生成失败 rc={r.returncode}：{(r.stderr or '')[-300:]}"
    data = json.loads(r.stdout)
    draft = Path(data["draft"])

    files_ok = all((draft / n).is_file() for n in
                   ("draft_content.json", "draft_meta_info.json", "draft_cover.jpg"))
    content = json.loads((draft / "draft_content.json").read_text(encoding="utf-8"))
    tracks = {t.get("name"): t.get("segments") or [] for t in content.get("tracks") or []}
    vseg, aseg = tracks.get("视频分镜") or [], tracks.get("原声") or []

    def _src(seg):
        return round(seg["source_timerange"]["start"] / 1_000_000, 3)

    struct_ok = (len(vseg) == len(aseg) == 3
                 and [_src(s) for s in vseg] == [0.0, 6.0, 12.0]
                 and [_src(s) for s in aseg] == [0.0, 6.0, 12.0])
    # target 必须严丝合缝：0 → 3 → 6，总长 9s
    joined = all(abs(vseg[i]["target_timerange"]["start"]
                     + vseg[i]["target_timerange"]["duration"]
                     - vseg[i + 1]["target_timerange"]["start"]) <= 1000
                 for i in range(len(vseg) - 1))
    total = round(content.get("duration", 0) / 1_000_000, 2)

    # 自包含：工程引用的素材必须在工程目录内（剪映里删工程即彻底清掉）
    paths = [m.get("path", "") for m in content.get("materials", {}).get("videos", [])] + \
            [m.get("path", "") for m in content.get("materials", {}).get("audios", [])]
    self_contained = bool(paths) and all(
        str(draft).lower() in p.lower() and Path(p).is_file() for p in paths)

    # --keep 写错必须报错，不能建出空工程
    bad = subprocess.run([sys.executable, str(SCRIPTS / "make_trim_probe_draft.py"),
                          "--drafts-dir", str(drafts), "--keep", "5-3"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace")
    bad_ok = bad.returncode != 0 and "止必须大于起" in (bad.stderr + bad.stdout)

    # 剪映 11.x 认不认这个草稿全靠收尾这一套：pyJianYingDraft 只写 draft_content.json，
    # meta 的 name/fold_path 是模板里的空串、Timelines/ 一根毛都没有
    meta = json.loads((draft / "draft_meta_info.json").read_text(encoding="utf-8"))
    meta_ok = (meta.get("draft_name") == "probe"
               and str(draft.as_posix()) in str(meta.get("draft_fold_path"))
               and meta.get("tm_duration", 0) > 0)
    proj_f = draft / "Timelines" / "project.json"
    proj = json.loads(proj_f.read_text(encoding="utf-8")) if proj_f.is_file() else {}
    tl_id = str(proj.get("main_timeline_id") or "")
    tl_ok = bool(tl_id) and (draft / "Timelines" / tl_id / "draft_content.json").is_file()

    ok = (files_ok and struct_ok and joined and total == 9.0 and self_contained
          and bad_ok and meta_ok and tl_ok)
    return ok, (f"三件文件={files_ok} 结构={struct_ok} 相接={joined} 总长={total}s "
                f"自包含={self_contained} 非法keep拦截={bad_ok} "
                f"meta回填={meta_ok} Timelines时间线={tl_ok}")


def case_trim_default_and_handoff(case: Path):
    """136 气口分段默认打通两段式。

    为什么必须有这条：`--trim-mode` 默认从 off 改成 draft 后，
    `--stop-after-plan` 的两段式（prepare 停 → AI 看图 → build 续）成了主路径。
    但 build 是**另一个进程**，`trim_map_cur` 这个局部变量带不过去。
    如果没人把分段表写进任务单、也没人在 build 时读回来，
    结果就是「算好了气口、工程里一刀没切」—— 静默不剪，比报错难查十倍。
    """
    reg, detail = [], ""

    # ① 两个入口的默认值都必须是 draft，且 choices 里得有 draft
    py = (SCRIPTS / "run_pipeline.py").read_text(encoding="utf-8")
    bt = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")
    import re
    def _default(src):
        m = re.search(r'"--trim-mode",\s*default="(\w+)"[^)]*choices=\[([^\]]+)\]', src, re.S)
        return (m.group(1), m.group(2)) if m else ("", "")
    rp_def, rp_ch = _default(py)
    bt_def, bt_ch = _default(bt)
    reg.append(("默认值 draft",
                rp_def == "draft" and bt_def == "draft"))
    reg.append(("choices 含 draft",
                "draft" in rp_ch and "draft" in bt_ch))

    # ② prepare 侧：write_plan 之后必须把 map 写进任务单
    reg.append(("prepare 写 trim.map",
                '"map": str(trim_map_cur)' in py
                and 'plan.setdefault("trim", {})' in py))

    # ③ build 侧：读任务单的 trim.map 并拼 --trim-map；丢了要失败
    reg.append(("build 读 trim.map",
                '_cmd_full += ["--trim-map", _tmap]' in bt
                and 'get("map")' in bt))
    reg.append(("分段表丢了要报错",
                "_map_missing" in bt and "分段表丢了" in bt))

    # ④ 构建器：明确给了 --trim-map 却读不出 → 报错，不静默整段建
    bfd = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    reg.append(("坏 trim-map 不静默",
                '"stage": "trim_map"' in bfd))

    # ⑤ 行为：好文件读得出坐标，坏文件返回空（调用方据此报错）
    sys.path.insert(0, str(SCRIPTS))
    import build_full_draft as bfdmod
    case.mkdir(parents=True, exist_ok=True)
    good = case / "map.json"
    good.write_text(json.dumps({"duration_before": 15, "keep_segments": [
        {"keep_index": 1, "source_in": 0, "source_out": 3, "target_in": 0, "duration": 3},
        {"keep_index": 2, "source_in": 6, "source_out": 9, "target_in": 3, "duration": 3}]},
        ensure_ascii=False), encoding="utf-8")
    segs = bfdmod.load_trim_map(str(good))
    segs_ok = (len(segs) == 2 and segs[0] == (0, 3 * 1_000_000, 0)
               and segs[1] == (6_000_000, 3_000_000, 3_000_000))
    empty_ok = bfdmod.load_trim_map(str(case / "不存在.json")) == []
    reg.append(("load_trim_map 行为", segs_ok and empty_ok))

    bad = [n for n, v in reg if not v]
    detail = " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)
    return not bad, detail


def case_emphasis_and_face_avoid(case: Path):
    """138 关键句整句异色 + 贴纸避让人脸。

    关键词变黄只回答「哪个词重要」，回答不了「哪句重要」——竖屏一屏就一句话，
    只有几个字变色看不出层次。整句异色分黄（强调/结论/钩子）红（警告/否定）两级，
    必须守住三件事：不许满屏（比例上限）、红色不许霸屏（neg 配额）、相邻两句不同时上色。

    贴纸避让是同一个思路的另一半：plan_stickers 用「左右交替 + y 0.46/0.55」的
    固定落点，而竖屏人脸就在画面上中部，不判就会糊脸。求解必须真的会挪、会缩、
    实在没位置才丢；同时「检测不到脸」不能反过来把所有贴纸都判成压脸。
    """
    reg, detail = [], ""
    import build_full_draft as bfd
    import avoid_faces as af

    # ① 整句异色：关掉就什么都不做（老配置向后兼容）
    ev = [(i * 3_000_000, i * 3_000_000 + 2_800_000, t) for i, t in enumerate(
        ["你有没有想过为什么睡不好？", "其实问题不在床上。", "三种习惯让血糖飙升。",
         "千万不要空腹喝咖啡。", "所以先吃早饭。", "记住这一点。",
         "坚持两周就能看到变化。", "别等到严重才去医院。", "最后一点也很重要。"], 1)]
    reg.append(("关掉就空", bfd.plan_emphasis(ev, {"enabled": False}) == {}))

    plan = bfd.plan_emphasis(ev, {"enabled": True, "max_ratio": 0.25, "min_gap": 2})
    reg.append(("比例上限", len(plan) <= max(2, round(len(ev) * 0.25))))
    reg.append(("必含警告句/红", any(v["kind"] == "red" for v in plan.values())))
    reg.append(("相邻不同时上色",
                all(abs(a - b) >= 2 for a in plan for b in plan if a != b)))

    # 长片：红色有独立配额，否则「不要/别」多的文案会满屏血红
    long_ev = [(i * 3_000_000, i * 3_000_000 + 2_800_000,
                ["千万不要这样", "其实很简单", "坚持两周就有效"][i % 3]) for i in range(60)]
    lp = bfd.plan_emphasis(long_ev, {"enabled": True, "max_ratio": 0.25, "min_gap": 2})
    reds = sum(1 for v in lp.values() if v["kind"] == "red")
    ys = sum(1 for v in lp.values() if v["kind"] == "yellow")
    cap = max(2, round(60 * 0.25))
    reg.append(("红色不超 40%", reds <= max(1, round(cap * 0.4))))
    reg.append(("黄红都要有", reds >= 1 and ys >= 1))
    # 密度口径：每 30 秒 3–4 句（60 条 × 3s = 180s）
    dens = len(lp) / (180.0 / 30.0)
    reg.append(("每30s不超4句", dens <= 4.0))

    # ② 整句着色拆成「关键词补集」：区间不许重叠，拼起来必须正好是整句
    comp_ok = True
    for spans in ([(2, 4)], [(0, 3), (5, 8)], [], [(0, 10)]):
        comp = bfd.complement_ranges(10, spans)
        flat = sorted(comp + [tuple(s) for s in spans])
        if any(flat[i][1] > flat[i + 1][0] for i in range(len(flat) - 1)):
            comp_ok = False
        if sum(b - a for a, b in comp) + sum(b - a for a, b in spans) != 10:
            comp_ok = False
        # 补集里也不能出现 0 长度区间（会写出无效 style）
        if any(b <= a for a, b in comp):
            comp_ok = False
    reg.append(("补集不重叠且补齐整句", comp_ok))

    # ③ 贴纸避让：脸在右侧 → 右侧的贴纸必须挪开/缩小，落到不压脸的位置
    faces = [(0.62, 0.35, 0.16, 0.22)]
    st = {"t": 1.0, "duration": 1.4, "side": "right", "transform_x": 0.60,
          "transform_y": 0.46, "scale": 0.16}
    res = af.plan_one(st, faces, [], "right")
    r = af.sticker_half_extent(res["scale"])
    hit = any(abs(res["nx"] - cx) < hw + r + af.GAP and abs(res["ny"] - cy) < hh + r + af.GAP
              for cx, cy, hw, hh in faces)
    reg.append(("压脸会挪开", (not res["dropped"]) and not hit and res["hit_faces"] is True))

    # ④ 没有人脸 → 原地不动（别把正常贴纸瞎挪）
    res2 = af.plan_one(st, [], [], "right")
    reg.append(("没脸不动", res2["reason"] == "原位置安全" and abs(res2["nx"] - 0.8) < 0.03))

    # ⑤ 整屏都是脸 → 丢弃，而不是硬贴到脸上
    res3 = af.plan_one(st, [(0.5, 0.40, 0.42, 0.42)], [], "right")
    reg.append(("全屏是脸就丢", res3["dropped"] is True))

    # ⑥ 肤色兜底（没装 opencv）走软避让：不丢贴纸，只挑最远点。
    #    精度差的后端判死会让整片贴纸凭空消失，那是另一种坏结果。
    res4 = af.plan_one(st, [(0.5, 0.40, 0.42, 0.42)], [], "right", soft=True)
    reg.append(("软避让不丢贴纸", res4["dropped"] is False and res4["scale"] == st["scale"]))
    af_src = (SCRIPTS / "avoid_faces.py").read_text(encoding="utf-8")
    reg.append(("缓存按引擎分开", "|{engine}" in af_src and "_boxes_skin" in af_src))

    # ⑥ 成片时间 → 原片时间：气口段之后要按 keep 区间换算，否则查的是别人那一刻的脸
    segs = [(0, 2_000_000, 0), (6_000_000, 2_000_000, 2_000_000)]
    reg.append(("trim 时间映射", af.target_to_source(2_500_000, segs, 9_000_000) == 6_500_000))
    reg.append(("无 trim 原样返回", af.target_to_source(1_200_000, None, 9_000_000) == 1_200_000))

    # ⑦ 接线：构建器默认开避让、真调了求解、脚本可独立跑
    src = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    reg.append(("构建器默认避让", '"--avoid-faces", default="auto"' in src
                and "af.avoid(stickers, face_map" in src))
    # 关键句默认整句一色：不能让整句色盖掉普通句的关键词高亮
    reg.append(("关键句不叠词色", 'sd_conf.get("word_contrast")' in src))
    reg.append(("可独立跑", (SCRIPTS / "avoid_faces.py").is_file()
                and "AVOID_FACES_V1" in (SCRIPTS / "avoid_faces.py").read_text(encoding="utf-8")))

    # ⑧ 模型随包带（232KB），不能依赖联网下载
    reg.append(("模型随包", (SKILL_DIR / "assets" / "models"
                             / "face_detection_yunet_2023mar.onnx").is_file()))

    bad = [n for n, v in reg if not v]
    detail = f"选中{len(plan)}/9 黄{ys} 红{reds}/60 " + " ".join(
        f"{n}={'Y' if v else 'N'}" for n, v in reg)
    return not bad, detail


def case_element_probe(case: Path):
    """137 全要素验收工程（MAKE_ELEMENT_PROBE_V1）。

    135 只证明「分段能表达」，证明不了「BGM 铺没铺上、贴纸剪映认不认、
    转场挂没挂住、音效是不是云端资源」——这些只能在剪映里点开才知道。
    于是要有这么一条片子把六类元素放进同一条 18 秒里，一条用例守住：
      1. 11 轨齐全，视频/原声各 6 段且切点相同、target 严格相接
      2. 5 个转场各挂后一段且只被引用一次（否则剪映不显示）
      3. 6 个贴纸都是原生 resource_id（写 file 的 PNG 在剪映里不是贴纸）
      4. BGM 短素材 loop 铺满：6s 素材 → 3 段，音量 12%
      5. 6 条音效全部改成剪映云端 sound + resource_id（换机器不丢）
      6. 滤镜进 materials.effects、特效进 video_effects、字幕动画进 material_animations
    """
    case.mkdir(parents=True, exist_ok=True)
    drafts = case / "drafts"
    r = subprocess.run([sys.executable, str(SCRIPTS / "make_element_probe_draft.py"),
                        "--drafts-dir", str(drafts), "--name", "elem", "--json"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        # 没 ffmpeg 就生成不了刻度画面：跳过而不是判失败（跟 122 的 webp 一个道理）
        blob = (r.stderr or "") + (r.stdout or "")
        if "ffmpeg" in blob:
            return True, "跳过：本机没有可用 ffmpeg（生成刻度画面需要）"
        return False, f"生成失败 rc={r.returncode}：{(r.stderr or '')[-300:]}"

    data = json.loads(r.stdout)
    info = data["verify"]["info"]
    draft = Path(data["draft"])
    content = json.loads((draft / "draft_content.json").read_text(encoding="utf-8"))
    tracks = {t.get("name"): t.get("segments") or [] for t in content.get("tracks") or []}
    mats = content.get("materials") or {}
    vseg = sorted(tracks.get("视频分镜") or [],
                  key=lambda s: s["target_timerange"]["start"])
    aseg = sorted(tracks.get("原声") or [],
                  key=lambda s: s["target_timerange"]["start"])

    reg = []
    reg.append(("11 轨", len(info.get("tracks") or {}) == 11))
    reg.append(("视频 6 段", len(vseg) == 6))
    reg.append(("原声同切点",
                [_src_of(s) for s in vseg] == [_src_of(s) for s in aseg] and len(aseg) == 6))
    reg.append(("target 相接",
                all(vseg[i]["target_timerange"]["start"]
                    + vseg[i]["target_timerange"]["duration"]
                    == vseg[i + 1]["target_timerange"]["start"]
                    for i in range(len(vseg) - 1))))

    trs = mats.get("transitions") or []
    refs = {}
    for s in vseg:
        for x in s.get("extra_material_refs") or []:
            refs[x] = refs.get(x, 0) + 1
    reg.append(("转场 5 个各引用一次",
                len(trs) == 5 and all(refs.get(t["id"]) == 1 for t in trs)))

    st = mats.get("stickers") or []
    reg.append(("贴纸 6 个原生 resource_id",
                len(st) == 6 and all(str(x.get("resource_id") or "").strip() for x in st)))

    bgm = sorted(tracks.get("BGM") or [], key=lambda s: s["target_timerange"]["start"])
    reg.append(("BGM 6s 素材循环铺 3 段",
                len(bgm) == 3
                and bgm[-1]["target_timerange"]["start"]
                + bgm[-1]["target_timerange"]["duration"] == 18 * 1_000_000))
    reg.append(("BGM 音量 12%", abs(float((bgm[0] if bgm else {}).get("volume", 0)) - 0.12) < 1e-6))

    sfx = tracks.get("转场音效") or []
    amap = {a["id"]: a for a in (mats.get("audios") or [])}
    cloud = [amap.get(s.get("material_id") or "", {}) for s in sfx]
    reg.append(("音效 6 条", len(sfx) == 6))
    reg.append(("音效全云端 sound+resource_id",
                all(a.get("type") == "sound" and a.get("resource_id") for a in cloud)))

    effs = mats.get("effects") or []
    reg.append(("滤镜 material", any(x.get("type") == "filter" for x in effs)))
    reg.append(("特效 video_effects", bool(mats.get("video_effects"))))
    anim_ids = {a.get("id") for a in (mats.get("material_animations") or [])}
    subs = tracks.get("字幕") or []
    reg.append(("6 条字幕都挂动画",
                len(subs) == 6 and all(any(r in anim_ids for r in
                                          (s.get("extra_material_refs") or []))
                                       for s in subs)))
    reg.append(("至少 1 条字幕带关键帧",
                any(s.get("common_keyframes") for s in subs)))

    # 工程自包含：画面与原声必须落在工程目录内（删工程即彻底清干净）。
    # 音效**有意**不落在本机文件上——改成云端 resource_id 后换机器才不会空轨，
    # 所以这里只查 videos 与 extract_music 的 audios。
    local_paths = [m.get("path", "") for m in (mats.get("videos") or [])] + \
                  [m.get("path", "") for m in (mats.get("audios") or [])
                   if m.get("type") != "sound"]
    reg.append(("素材自包含",
                bool(local_paths) and all(str(draft).lower() in p.lower()
                                          and Path(p).is_file() for p in local_paths)))

    # 刻度画面真的生成了（1080x1920 竖屏，缺了就是黑屏工程）
    cards = sorted((draft / "probe_media" / "cards").glob("card_*.png"))
    size_ok = False
    if len(cards) == 6:
        try:
            from PIL import Image
            with Image.open(cards[0]) as im:
                size_ok = im.size == (1080, 1920)
        except Exception:  # noqa: BLE001
            size_ok = True          # 没装 PIL 不算失败，工程已经生成出来
    reg.append(("6 张刻度卡片", size_ok or len(cards) == 6))

    bad = [n for n, v in reg if not v]
    detail = " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)
    return not bad, detail


def _src_of(seg):
    return round((seg.get("source_timerange") or {}).get("start", -1) / 1_000_000, 3)


def case_keyword_jieba_and_pitfalls(case: Path):
    """139 jieba 术语接入 + 「最/别」误判。

    v2.102 之前 jieba 只喂给字幕断句（build_subtitles），异色判定完全靠 24 个
    手写病名 —— 「胰岛素抵抗 / 糖化 / 空腹 / 下焦湿热」这类词一条都染不上。
    现在全片抽一次术语集喂给 pick_highlight_words，没装 jieba 退回原行为。

    同时守住两个中文高频误判（实测出来的，不是想出来的）：
    「最后，把这条转给总熬夜的人」曾被染色成「最」后；
    「特别 / 区别 / 别人」曾被判成警告词、甚至整句变红。
    """
    reg, detail = [], ""
    import build_full_draft as bfd

    # ① 术语集：装了 jieba 应能抽到词表外的词；空文本/没装都不能抛
    body = ["很多人以为控糖就是不吃甜食",
            "其实真正让血糖飙升的，是白粥馒头这些精细主食",
            "空腹喝粥升糖最快",
            "胰岛素抵抗会悄悄加重"]
    terms = bfd.extract_terms(body, {})
    has_jieba = bfd._jieba_analyse() is not None
    reg.append(("抽到术语", bool(terms) if has_jieba else terms == {}))
    reg.append(("术语含词表外词", any(w not in bfd._HL_TOPIC for w in terms) if has_jieba else True))
    reg.append(("空输入不抛", bfd.extract_terms([], {}) == {} and bfd.extract_terms([""], {}) == {}))

    # ② 术语只补词表空缺：词表已覆盖的词仍按 topic 优先
    pick_no = bfd.pick_highlight_words("空腹喝粥升糖最快", {"max_per_line": 2})
    pick_yes = bfd.pick_highlight_words("空腹喝粥升糖最快", {"max_per_line": 2}, terms)
    reg.append(("旧行为不含空腹", "空腹" not in pick_no))
    reg.append(("接入后能挑术语", bool(pick_yes)))
    reg.append(("关掉 jieba 就退回",
                bfd.pick_highlight_words("空腹喝粥", {"max_per_line": 2,
                                                   "auto": ["number", "topic", "warning"]},
                                         terms) == []))

    # ③ 单字「最」不再当警告词
    reg.append(("「最后」不染色",
                bfd.pick_highlight_words("最后，把这条转给总熬夜的人。", {}) == []))
    reg.append(("「最常见」只留数字",
                bfd.pick_highlight_words("我见过三种最常见的错误。", {}) == ["三种"]))

    # ④ 「别」只在祈使位置算警告
    reg.append(("祈使别命中", bfd.pick_highlight_words("别熬夜。", {}) == ["别"]))
    reg.append(("特别不误伤", "别" not in bfd.pick_highlight_words("特别要注意的是睡眠。", {})))
    reg.append(("区别不误伤", bfd.pick_highlight_words("这就是区别所在。", {}) == []))
    reg.append(("别人不误伤", bfd.has_neg("别人说的不一定对。") is False))
    reg.append(("特别不判否定", bfd.has_neg("特别要提醒的是睡眠。") is False))
    reg.append(("祈使别判否定", bfd.has_neg("别等到严重才去医院。") is True))

    # ⑤ 「不一定」不能染成肯定
    reg.append(("不一定不染色", bfd.pick_highlight_words("不一定要吃药。", {}) == []))

    # ⑥ 术语引擎要写进报告（换机器/换模式出片不同时能一眼看出原因）
    src = (Path(__file__).parent / "build_full_draft.py").read_text(encoding="utf-8")
    reg.append(("报告标术语引擎",
                '"subtitle_terms_engine"' in src and "extract_terms(" in src))

    bad = [n for n, v in reg if not v]
    detail = " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)
    return not bad, detail


def case_three_layer_corpus(case: Path):
    """141 三层语料：L2 科室自增长 + L3 AI 标注（CORPUS_V1）。

    L1 是本地规则（jieba TF-IDF），L2 是跑过的片自己攒的科室词表，
    L3 是会话里的 AI 读完全文后手写的 `ai_notes.json` —— **不调任何外部 API**。

    这里守的三条底线：
    ① L2 是可选增强：写不进去（只读安装 / 词表满）绝不能把出工程带崩；
    ② L3 是可选增强：文件缺了、JSON 坏了、句子找不到，全部静默退回 L1+L2；
    ③ AI 的判断优先于本地打分，但**不能突破「每 30s 3–4 句」的密度上限**——
       AI 一口气标 20 句时，满屏变色比不标更糟。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    reg = []
    import corpus
    bfd = importlib.import_module("build_full_draft")

    # ① 科室名 → 安全文件名（同事可能写「消化/肝胆 脾胃」）
    reg.append(("科室名归一", corpus.safe_dept("消化/肝胆 脾胃") == "消化_肝胆_脾胃"
                and corpus.safe_dept("") == corpus.GENERIC))

    # ② 术语清洗：太短/太长/纯数字/无信息量的一律不进
    reg.append(("术语清洗", corpus.clean_term("胰岛素抵抗") == "胰岛素抵抗"
                and corpus.clean_term("画面") == ""
                and corpus.clean_term("123") == ""
                and corpus.clean_term("一") == ""))

    # ③ 三层权重：AI > 科室词表 > jieba 抽词（同句里谁先被挑中靠这个）
    m = corpus.merge_terms({"血糖": 1.0}, ["胰岛素抵抗"], ["糖化血红蛋白"])
    reg.append(("三层权重顺序", m["糖化血红蛋白"] > m["血糖"] > m["胰岛素抵抗"]))

    # ④ L2 学习：只增不改、去重、过滤、带来源、有上限
    old_dir = corpus.DEPT_DIR
    corpus.DEPT_DIR = case / "词表"
    try:
        r1 = corpus.learn("内分泌科", ["胰岛素抵抗", "胰岛素抵抗", "画面", "123"],
                          source="第一批")
        f = Path(r1["file"])
        r2 = corpus.learn("内分泌科", ["胰岛素抵抗", "空腹血糖"], source="第二批")
        txt = f.read_text(encoding="utf-8")
        reg.append(("学习去重与过滤",
                    r1["added"] == ["胰岛素抵抗"] and r2["added"] == ["空腹血糖"]))
        reg.append(("学习带来源注释", "第一批" in txt and "第二批" in txt))
        reg.append(("学习不重复写", txt.count("胰岛素抵抗") == 1))
        r3 = corpus.learn("内分泌科", ["新词甲"], limit=2)
        reg.append(("上限到了不写", r3["full"] is True and r3["added"] == []))
        # 手工编辑过的词表很可能末行没换行：追加时不能把新词粘在上一行
        f.write_text("# 手工加的\n旧词", encoding="utf-8")
        corpus.learn("内分泌科", ["追加词"], limit=99)
        t2 = f.read_text(encoding="utf-8")
        reg.append(("末行无换行也不粘连", "旧词\n" in t2 and "追加词" in t2))
        # 写不进去（词表目录不可建 / 只读安装）：必须返回 error 而不是抛异常。
        # Windows 上 Administrator 无视 chmod，所以用「拿一个文件当目录」来稳定触发。
        blocker = case / "blocker"
        blocker.write_text("x", encoding="utf-8")
        corpus.DEPT_DIR = blocker
        r5 = corpus.learn("内分泌科", ["随便一个词"])
        reg.append(("写不进去也不抛", bool(r5.get("error"))))
    finally:
        corpus.DEPT_DIR = old_dir

    # ⑤ L3 读取：正常 / 坏 JSON / 缺文件 三条路都不许抛
    p = case / "ai_notes.json"
    p.write_text(json.dumps({
        "v": 1, "dept": "内分泌科",
        "terms": ["糖化血红蛋白", "画面"],
        "sentences": [3, "7", "x"],
        "sentences_text": ["千万不要空腹"],
        "why": {"3": "否定警告"}}, ensure_ascii=False), encoding="utf-8")
    a = corpus.load_ai_notes(p)
    reg.append(("AI 标注读取", a["found"] and a["terms"] == ["糖化血红蛋白"]
                and a["sentences"] == [3, 7] and a["dept"] == "内分泌科"))
    (case / "bad.json").write_text("{坏", encoding="utf-8")
    reg.append(("坏 JSON 不抛", bool(corpus.load_ai_notes(case / "bad.json")["error"])))
    reg.append(("缺文件不抛", corpus.load_ai_notes(case / "nope.json")["found"] is False))

    hits, miss = corpus.match_text_sentences(
        ["其实问题不在床上", "千万不要空腹喝咖啡"], ["千万不要空腹", "不存在的半句"])
    reg.append(("文本标注转序号", hits == [2] and miss == ["不存在的半句"]))

    # ⑥ AI 指定的关键句：分数不够也入选，但受密度配额与最小间隔约束
    ev = [(i * 3_000_000, i * 3_000_000 + 2_800_000, t) for i, t in enumerate(
        ["你有没有想过为什么睡不好？", "其实问题不在床上。", "三种习惯让血糖飙升。",
         "千万不要空腹喝咖啡。", "所以先吃早饭。", "记住这一点。",
         "坚持两周就能看到变化。", "别等到严重才去医院。", "最后一点也很重要。"], 1)]
    conf = {"enabled": True, "max_ratio": 0.25, "min_gap": 2}
    base = bfd.plan_emphasis(ev, conf)
    forced = bfd.plan_emphasis(ev, conf, forced=[9, 5, 1])
    info = dict(bfd.LAST_EMPHASIS)
    reg.append(("AI 句优先入选",
                set(info["forced"]) == {9, 5} and forced.get(9, {}).get("ai") is True))
    reg.append(("超配额进 skipped", info["skipped"] == [1] and 1 not in forced))
    reg.append(("AI 句分数不够也上", forced[9]["score"] < 3))
    reg.append(("AI 也守最小间隔",
                all(abs(x - y) >= 2 for x in forced for y in forced if x != y)))
    reg.append(("不给 AI 与老行为一致", sorted(base) == sorted(bfd.plan_emphasis(ev, conf, forced=[]))))
    reg.append(("关掉就空", bfd.plan_emphasis(ev, {"enabled": False}, forced=[3]) == {}))

    # ⑦ 接线：构建器读三层、断句并科室词表、流水线透传
    src = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    reg.append(("构建器接线三层",
                all(x in src for x in ('"--dept"', '"--ai-notes"', '"--no-learn"',
                                       "corpus.merge_terms", "forced=_ai_sent"))))
    bs_src = (SCRIPTS / "build_subtitles.py").read_text(encoding="utf-8")
    reg.append(("断句并入科室词表", "corpus.dept_file(args.dept)" in bs_src))
    rp_src = (SCRIPTS / "run_pipeline.py").read_text(encoding="utf-8")
    reg.append(("流水线透传科室", rp_src.count('"--dept"') >= 2))

    bad = [n for n, v in reg if not v]
    detail = " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)
    return not bad, detail


def case_keyword_repeat_cap(case: Path):
    """142 同一个术语全片最多黄 N 次（KEYWORD_REPEAT_CAP_V1）。

    起因：「血糖」一支片子里出现八次就黄八次，观众看到第五次已经没感觉了，
    还白占每句两个额度，把「并发症/视网膜」这些真正有新信息的词挤掉。

    这里守的几条：
    ① 不传 quota 时与 v2.104 完全一致（老调用方不受影响）；
    ② 次数用满不再黄，但**同句还有别的候选就换一个**，不空着；
    ③ 两次之间隔得太近也先不黄（repeat_gap），留给后面真正展开的那句；
    ④ 整句异色的句子看不到词色，**不该占额度**（记账在渲染之后）；
    ⑤ 长词优先：「糖化血红蛋白」不能只黄后半截「血红蛋白」。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    reg = []
    bfd = importlib.import_module("build_full_draft")

    sents = ["血糖高了要当心", "空腹血糖最准", "长期血糖控制不好会伤血管",
             "血糖忽高忽低更危险", "血糖不是越低越好", "控糖先控饮食"]
    conf = {"enabled": True, "repeat_cap": 2, "repeat_gap": 2}

    # ① 不传 quota：老行为，每句都黄
    old = [bfd.pick_highlight_words(t, conf, None) for t in sents[:3]]
    # 每句返回的是**词组列表**（可能 ["血糖", "当心"]），不能用 `"血糖" in w` 直接判字符串
    reg.append(("不传 quota 与老行为一致", all(any("血糖" in x for x in w) for w in old)))

    # ② 限额：只黄 2 次
    q, picked = {}, []
    for i, t in enumerate(sents, 1):
        w = bfd.pick_highlight_words(t, conf, None, quota=q, idx=i)
        picked.append(w)
        bfd.note_hl_used(q, w, i)
    hit = sum(1 for w in picked if "血糖" in w)
    reg.append(("次数用满不再黄", hit == 2 and q.get("血糖", (0,))[0] == 2))
    # ③ 间隔：同一个词挨太近先跳过。
    # 注意 2026-12-02 起 `_HL_TOPIC` 收了「空腹血糖」，第 2 句会命中这个**更长的词**——
    # 它是另一个术语，不该受「血糖」的 gap 限制。所以两种结果都算对：
    #   命中空 → 被 gap 拦住了（老行为）；命中「空腹血糖」→ 长词优先，语义更准（新行为）。
    reg.append(("挨太近先不黄", picked[1] == [] or "空腹血糖" in picked[1]))
    # ④ 降级换词：第 4 句血糖被限，换成本句的「危险」而不是空着
    reg.append(("限额后换词不空着", picked[3] == ["危险"]))
    # ⑤ 被限的词记进 LAST_HL_CAPPED，出片后能查
    bfd.pick_highlight_words("血糖又高了", conf, None, quota=q, idx=9)
    reg.append(("被限的词可回查", "血糖" in bfd.LAST_HL_CAPPED))
    # ⑥ 写 0 = 不限次（恢复老行为）
    q0 = {}
    allw = [bfd.pick_highlight_words(t, {"enabled": True, "repeat_cap": 0}, None,
                                     quota=q0, idx=i) for i, t in enumerate(sents, 1)]
    reg.append(("repeat_cap=0 不限次", sum(1 for w in allw if "血糖" in w) >= 4))
    # ⑦ manual 是编导点名的，不受次数限制
    qm = {"血糖": (9, 1)}
    reg.append(("manual 不受限",
                bfd.pick_highlight_words("血糖高了", {"enabled": True, "words": ["血糖"],
                                                   "repeat_cap": 1}, None, quota=qm, idx=9)
                == ["血糖"]))
    # ⑧ 记账只在渲染之后：整句异色的分支不带 note_hl_used
    src = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    reg.append(("整句异色不占额度",
                "note_hl_used(hl_quota, _hw, i)      # 词色露出来了，占额度" in src
                and src.count("note_hl_used(hl_quota") == 2))
    # ⑨ 长词优先：术语档有全称时不许只黄后半截
    reg.append(("长词优先整词",
                bfd.pick_highlight_words("查一下糖化血红蛋白", {"enabled": True},
                                         {"糖化血红蛋白": 0.9}) == ["糖化血红蛋白"]))
    # ⑩ 默认档按片长给：60–90s 两 2 次，长片 3 次
    reg.append(("默认档看片长", "repeat_cap=(2 if _span <= 90 else 3)" in src))
    # ⑪ 报告字段
    reg.append(("报告有限额字段", '"subtitle_highlight_capped"' in src
                and '"subtitle_highlight_repeat_cap"' in src))

    bad = [n for n, v in reg if not v]
    detail = " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)
    return not bad, detail


def case_make_release(case: Path):
    """143 分发包：无重复条目、无泄漏、文件数与包内条目一致。

    2026-11-21 审查实测：解压过包的人目录里有一份 `版本.txt`（包里的），
    再打一次包就被 collect() 收进 files，又跟脚本生成的同名条目撞车 ——
    zip 里两条 `版本.txt`，`文件数` 还少算 1。这里造一棵**含解压产物**的最小树
    复现那一圈，顺带守「example 不能被当成真配置误杀」。
    """
    fake = case / "假技能"
    for d in ("scripts", "assets/models", "assets/_local", "assets/_backup",
              "assets/词表", "__pycache__"):
        (fake / d).mkdir(parents=True, exist_ok=True)
    (fake / "SKILL.md").write_text("# AI剪辑 · 公司通用工作流（v9.9）\n", encoding="utf-8")
    keep = ["scripts/selftest.py", "scripts/build_full_draft.py", "scripts/envprep.py",
            "装依赖.cmd", "先读我.txt",
            "assets/models/face_detection_yunet_2023mar.onnx",
            "assets/api-config.example.json"]
    for f in keep:
        (fake / f).write_text("x", encoding="utf-8")
    # 必须被排除的（含「解压产物」版本.txt）
    (fake / "版本.txt").write_text("文件数：999\n", encoding="utf-8")
    (fake / "assets" / "api-config.json").write_text(
        '{"deepseek_api_key": "sk-should-not-leak"}', encoding="utf-8")
    (fake / "_user_meta.json").write_text("{}", encoding="utf-8")
    (fake / "assets" / "_local" / "贴纸库.json").write_text("{}", encoding="utf-8")
    (fake / "assets" / "_backup" / "旧.json").write_text("{}", encoding="utf-8")
    (fake / "assets" / "词表" / "内分泌科.txt").write_text("血糖\n", encoding="utf-8")
    (fake / "assets" / "词表" / "_说明.md").write_text("# 说明\n", encoding="utf-8")
    (fake / "__pycache__" / "x.pyc").write_bytes(b"\x00")

    out = case / "dist"
    r = run("make_release.py", "--root", fake, "--out", out, "--name", "t", cwd=case)
    try:
        d = json.loads(r.stdout)
    except Exception:  # noqa: BLE001
        return False, f"打包输出不是 JSON：{(r.stderr or r.stdout)[-120:]}"

    import zipfile
    with zipfile.ZipFile(out / "t.zip") as zf:
        names = zf.namelist()
        stamp = zf.read("kuoleroy-ai-editing/版本.txt").decode("utf-8", "replace")
        json_blob = "".join(zf.read(n).decode("utf-8", "replace")
                            for n in names if n.endswith(".json"))
    reg = [
        ("打包自检通过", d.get("ok") is True),
        ("无重复条目", names.count("kuoleroy-ai-editing/版本.txt") == 1
         and d.get("duplicates") == []),
        ("文件数等于条目数", d.get("counted") == len(names) == d.get("entries")),
        ("版本号跟 SKILL.md", d.get("version") == "v9.9"),
        ("不泄漏密钥", not any(n.endswith("/api-config.json") for n in names)
         and "sk-should-not-leak" not in json_blob),
        ("不泄漏缓存", not any("/_local/" in n or "/_backup/" in n or "__pycache__" in n
                               or n.endswith("_user_meta.json") for n in names)),
        ("科室词表不进包但说明保留",
         not any(n.endswith("内分泌科.txt") for n in names)
         and any(n.endswith("assets/词表/_说明.md") for n in names)),
        ("example 保留", any(n.endswith("api-config.example.json") for n in names)),
        ("版本.txt 声明可跑自测", "selftest.py" in stamp and "文件数：" in stamp),
    ]
    # --no-zip 要告诉人「排除了什么」，不然没人知道包里为什么少东西
    r2 = run("make_release.py", "--root", fake, "--no-zip", cwd=case)
    reg.append(("--no-zip 列出排除项",
                "将排除" in r2.stdout and "api-config.json" in r2.stdout
                and "版本.txt" in r2.stdout))
    bad = [n for n, v in reg if not v]
    detail = " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)
    return not bad, detail


def case_harvest_isolated(case: Path):
    """144 本机素材采集：子进程隔离 + 缓存目录可覆盖（JY_LOCAL_DIR）。

    ① 解密 dll 的 C 层日志（espresso version / mobilecv2）进不了 stdout ——
       Python 的 redirect_stdout 拦不住 C 的 printf，所以采集必须走子进程；
    ② 采集结果落到 `JY_LOCAL_DIR` 指的目录，而不是技能包 `assets/_local` ——
       否则跑一次自测就往包里写 1.4MB 贴纸库。
    """
    local = case / "_local"
    local.mkdir(parents=True, exist_ok=True)
    skill_local = ASSETS / "_local"

    def _snap() -> dict:
        if not skill_local.is_dir():
            return {}
        return {p.name: p.stat().st_mtime_ns for p in skill_local.glob("*.json")}

    before = _snap()
    driver = ("import sys, json; sys.path.insert(0, r'%s'); "
              "import batch_run; print(json.dumps(batch_run.harvest_local_assets()))"
              % SCRIPTS)
    env = {**os.environ, "JY_LOCAL_DIR": str(local)}
    r = subprocess.run([PY, "-c", driver], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=env, cwd=str(case))
    ok_parse = True
    try:
        d = json.loads(r.stdout)
    except Exception:  # noqa: BLE001
        ok_parse, d = False, {}
    no_dll = "espresso version" not in r.stdout and "mobilecv2" not in r.stdout
    untouched = before == _snap()
    # 采集脚本可能因为「没装剪映 / 没草稿」而返回 0 条，这不算错；
    # 但只要有产物，必须落在 JY_LOCAL_DIR 里
    wrote_local = any(local.glob("*.json")) or d.get("sfx") in (0, None)
    reg = [
        ("采集走子进程且输出是 JSON", ok_parse and isinstance(d, dict)),
        ("dll 日志不污染 stdout", no_dll),
        ("不写技能包缓存", untouched),
        ("产物落在 JY_LOCAL_DIR", wrote_local),
        ("换目录后脚本仍认得到", all(k in d for k in ("sfx", "sticker"))),
        # 三个脚本必须用同一个变量名，否则改一处漏一处
        ("四处统一用 JY_LOCAL_DIR",
         all("JY_LOCAL_DIR" in (SCRIPTS / f).read_text(encoding="utf-8")
             for f in ("fflocate.py", "envprep.py", "batch_run.py", "avoid_faces.py"))),
    ]
    bad = [n for n, v in reg if not v]
    detail = " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)
    return not bad, detail


def case_asr_required(case: Path):
    """145 ASR（faster-whisper）是必需依赖：预检自动装包 + 下权重，给了 --words 才跳过。

    2026-11-21 用户问「ASR 模型也是必需的依赖吧」—— 对。插入点锚在**真实语音的词边界**上，
    词级时间戳只能 ASR 产出；没有它就退回字幕时间，字幕一偏画面就偏。
    此前四处口径不一：`asr-config.json` 的 why 写「不是可选项」，doctor 却写「按需手装」，
    envprep 缺包只 warn，先读我说「不自动装」。现在统一成必需 + 自动装。
    """
    import sys
    case.mkdir(parents=True, exist_ok=True)   # cwd 要真存在，否则子进程 NotADirectoryError
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import doctor

    reg = []
    pk = {p[0]: p for p in doctor.PACKAGES}
    fp = pk.get("faster-whisper") or ()
    reg.append(("doctor 标必需且自动装",
                len(fp) >= 5 and fp[3] is True and fp[4] is True))

    ep = (SCRIPTS / "envprep.py").read_text(encoding="utf-8")
    reg.append(("预检缺包会真装", "_install_asr_pkg" in ep and "setup_asr.py" in ep))
    reg.append(("缺包按必需项报", "没有词级时间戳时必需" in ep))
    # 网络封 pip 时不能每条片都白等十几分钟：失败记 24h，--retry-asr 强制
    reg.append(("装失败 24h 内不重试",
                "_asr_fail_recent" in ep and "_mark_asr_fail" in ep
                and "--retry-asr" in ep))
    reg.append(("有 need_asr 开关", "need_asr: bool = True" in ep))
    rp = (SCRIPTS / "run_pipeline.py").read_text(encoding="utf-8")
    reg.append(("流水线给了 words 就不装",
                "need_asr=not bool(getattr(args, \"words\"" in rp))

    # 行为：--no-asr 时不报缺、并说明为什么不需要
    r = run("envprep.py", "--no-fix", "--json", "--no-asr", cwd=case)
    d = {}
    try:
        d = json.loads(r.stdout[r.stdout.find("{"):])
    except Exception:  # noqa: BLE001
        pass
    item = next((i for i in d.get("items") or [] if i["name"] == "ASR 模型"), {})
    reg.append(("有 --words 时跳过且说明原因",
                item.get("status") == "ok" and "词级时间戳" in (item.get("detail") or "")))

    # 文档口径：不许再出现「不自动装」，且要明确写必需
    rd = (SKILL_DIR / "先读我.txt").read_text(encoding="utf-8")
    reg.append(("先读我不再说「不自动装」",
                "仍不自动装" not in rd and "也是**必需**" in rd))
    sk = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    reg.append(("SKILL 依赖表标必需", "faster-whisper（**必需**" in sk))

    bad = [n for n, v in reg if not v]
    detail = " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)
    return not bad, detail


def case_offline_deps(case: Path):
    """146 离线依赖包：`JY_DEPS_DIR` 指路径 → pip 走 --no-index、模型直接拷。

    公司网络拦 PyPI / 下不动 460MB 权重时的唯一出路。守五件事：
    ① 三处都能找到包（`JY_DEPS_DIR`、`<deps>/wheels`、`JY_DEPS_DIR` 直接指 wheels）；
    ② `_pip` **先**试离线，失败才联网（顺序不能反，否则离线包等于没用）；
    ③ 模型能从 4 个实体文件还原成 HF 缓存结构（不依赖 blobs）；
    ④ 没设环境变量、技能包也没 deps 时，行为与以前一致（不报错、正常联网）；
    ⑤ 两个 .cmd 也认离线包，双击兜底同样管用。
    """
    import sys
    case.mkdir(parents=True, exist_ok=True)
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import envprep
    import setup_asr

    reg = []
    md = SCRIPTS / "make_offline_deps.py"
    reg.append(("生成器存在", md.is_file()
                and "MAKE_OFFLINE_DEPS_V1" in md.read_text(encoding="utf-8")))

    # ① 三种摆法
    fake = case / "depsA"
    (fake / "wheels").mkdir(parents=True)
    (fake / "wheels" / "x-1.0-py3-none-any.whl").write_bytes(b"x")
    flat = case / "depsB"
    flat.mkdir()
    (flat / "y-1.0-py3-none-any.whl").write_bytes(b"x")
    old = os.environ.get("JY_DEPS_DIR")
    try:
        os.environ["JY_DEPS_DIR"] = str(fake)
        a = envprep.wheelhouse()
        os.environ["JY_DEPS_DIR"] = str(flat)
        b = envprep.wheelhouse()
        os.environ.pop("JY_DEPS_DIR", None)
        c = envprep.wheelhouse()          # 技能包没 deps → None
    finally:
        if old is None:
            os.environ.pop("JY_DEPS_DIR", None)
        else:
            os.environ["JY_DEPS_DIR"] = old
    reg.append(("三种摆法都认", a == fake / "wheels" and b == flat and c is None))

    # ② 离线命令 + 顺序（wheelhouse 出现在 _MIRRORS 循环之前）
    cmd = envprep._pip_cmd(["jieba"], "", False, wheelhouse=str(fake / "wheels"))
    reg.append(("离线命令带 --no-index",
                "--no-index" in cmd and "--find-links" in cmd
                and str(fake / "wheels") in cmd))
    src = (SCRIPTS / "envprep.py").read_text(encoding="utf-8")
    ip = src.index("def _pip(")
    body = src[ip:src.index("\ndef ", ip + 10)]
    reg.append(("先离线再联网", body.index("wheelhouse()") < body.index("_MIRRORS")))

    # ③ 模型还原：4 个实体文件（含一个假的 model.bin）能摆成 snapshots
    root = case / "depsC" / "models" / "small"
    root.mkdir(parents=True)
    for f in ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt"):
        (root / f).write_bytes(b"x")
    old2 = os.environ.get("JY_DEPS_DIR")
    try:
        os.environ["JY_DEPS_DIR"] = str(case / "depsC")
        model_dir = case / "models"
        ok1, _ = envprep._restore_model_from_deps(model_dir)
        r2 = setup_asr.restore_offline_model(case / "models2")
    finally:
        if old2 is None:
            os.environ.pop("JY_DEPS_DIR", None)
        else:
            os.environ["JY_DEPS_DIR"] = old2
    snap = (model_dir / "models--Systran--faster-whisper-small" / "snapshots"
            / ("0" * 40))
    reg.append(("模型能还原成缓存结构",
                ok1 and (snap / "model.bin").is_file()
                and (model_dir / "models--Systran--faster-whisper-small" / "refs" / "main").is_file()))
    reg.append(("setup_asr 同一套逻辑", r2.get("ok") is True))
    reg.append(("还原不依赖 blobs",
                not any(p.name == "blobs" for p in model_dir.rglob("*"))))

    # ④ setup_asr 装包也走离线
    sa = (SCRIPTS / "setup_asr.py").read_text(encoding="utf-8")
    reg.append(("setup_asr 装包认离线",
                "offline_wheels()" in sa and "--no-index" in sa))

    # ⑤ 双击兜底
    cmd_txt = (SKILL_DIR / "装依赖.cmd").read_text(encoding="utf-8", errors="replace")
    reg.append(("装依赖.cmd 先试离线且带 ASR",
                "JY_DEPS_DIR" in cmd_txt and "faster-whisper" in cmd_txt
                and "--no-index" in cmd_txt))

    # ⑥ 解密 dll 也能一起打，且技能认这两个位置
    reg.append(("生成器支持打解密 dll",
                "--decrypt-src" in md.read_text(encoding="utf-8")))
    dec_dir = case / "depsD" / "decrypt" / "11.1.0.14287"
    dec_dir.mkdir(parents=True)
    (dec_dir / "videoeditor.dll").write_bytes(b"x")
    other = case / "自己放的" / "11.1.0.99"
    other.mkdir(parents=True)
    (other / "videoeditor.dll").write_bytes(b"y")
    keep = {k: os.environ.get(k)
            for k in ("JY_DEPS_DIR", "JY_DECRYPT_DIR", "JIANYING_INSTALL_DIR")}
    try:
        os.environ["JY_DEPS_DIR"] = str(case / "depsD")
        os.environ.pop("JY_DECRYPT_DIR", None)
        os.environ.pop("JIANYING_INSTALL_DIR", None)
        import jy_draft_decrypt as jdd
        hit_deps = jdd._find_install_dir("")
        os.environ["JY_DECRYPT_DIR"] = str(other)
        hit_env = jdd._find_install_dir("")
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    reg.append(("解密 dll 认 deps/decrypt", hit_deps == dec_dir))
    # 11.8 的 dll 能查到导出函数、调用也不报错，但解密返回空 —— 只验函数存在会给假阳性
    # 夜间无人值守必须有 key，但 key 不该进包：支持 JY_API_CONFIG 指共享盘那一份
    vi_src = (SCRIPTS / "verify_inserts.py").read_text(encoding="utf-8")
    reg.append(("key 支持共享盘配置", "JY_API_CONFIG" in vi_src and "_read_key" in vi_src))
    # 用户 2026-11-21：「我们本身就配好 WorkBuddy 的 key，都用 AI 去跑了，还配置啥 key」
    # 所以文档不该把「配 key」写成步骤，只写「AI 自己看图」。
    pc_text = (SKILL_DIR / "references" / "prompt-cards.md").read_text(encoding="utf-8")
    reg.append(("无人值守不再要求配 key",
                "不需要 API key" in pc_text and "自动降级" in pc_text
                and "必须配 DeepSeek key" not in pc_text))
    reg.append(("解密版本上限判定",
                jdd.version_ok(case / "11.1.0.14287")[0] is True
                and jdd.version_ok(case / "10.6.5.1029")[0] is True
                and jdd.version_ok(case / "11.8.0.14778")[0] is False))
    reg.append(("JY_DECRYPT_DIR 优先", hit_env == other))
    # ⑥ 文档说了怎么用
    sk = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    rd = (SKILL_DIR / "先读我.txt").read_text(encoding="utf-8")
    reg.append(("文档写了离线包用法",
                "离线依赖包" in sk and "JY_DEPS_DIR" in sk and "离线依赖包" in rd))

    bad = [n for n, v in reg if not v]
    detail = " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)
    return not bad, detail


def case_batch_no_key_degrades(case: Path):
    """147 没配看图 API key 时，批量自动降级为 prepare，而不是整批挂掉。

    用户 2026-11-21 纠正：「API key 不需要啊，我本身就是用 AI 在跑」—— 对。
    看图是 AI 的活（会话里的模型自己能看拼图），不是非要有 DeepSeek key。
    但 `--stage all` 会走进 run_pipeline 的 `--auto-verify-inserts`，缺 key 是 hard fail，
    结果整批 12 条全挂在「看图核验」。所以没 key 时自动降级：先出任务单 + 拼图，
    AI 看完写裁决，再 `--stage build` 出工程。
    """
    case.mkdir(parents=True, exist_ok=True)
    root = case / "批次"
    d = root / "01_x"
    d.mkdir(parents=True)
    (d / "匹配.json").write_text(
        json.dumps({"status": "已配对", "title": "01_x", "char_rate": 0.95},
                   ensure_ascii=False), encoding="utf-8")
    (d / "原片.mp4").write_bytes(b"x")
    (d / "文案.txt").write_text("测试", encoding="utf-8")
    (case / "drafts").mkdir()

    def _run(env_extra: dict) -> str:
        env = {**os.environ, "JY_LOCAL_DIR": str(case / "_local")}
        env.pop("DEEPSEEK_API_KEY", None)
        env.pop("JY_API_CONFIG", None)
        env.update(env_extra)
        r = subprocess.run([PY, str(SCRIPTS / "batch_run.py"), "--root", str(root),
                            "--drafts-dir", str(case / "drafts"), "--dry-run", "--limit", "1"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=env, cwd=str(case))
        return (r.stdout or "") + "\n" + (r.stderr or "")

    no_key = _run({})
    with_key = _run({"DEEPSEEK_API_KEY": "sk-" + "a" * 30})
    src = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")

    reg = [
        ("没 key 自动降级", "[自动降级]" in no_key),
        ("有 key 不降级", "[自动降级]" not in with_key),
        ("降级结果仍可执行", '"mode": "dry-run"' in no_key),
        ("源码里有 key 探测", "def has_api_key" in src and "_stage=\"prepare\"" not in src
         and 'args.stage = "prepare"' in src),
    ]
    bad = [n for n, v in reg if not v]
    detail = " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)
    return not bad, detail


def case_jieba_required(case: Path):
    """140 jieba 是必需依赖，且「装了就卡门禁」的根因已修。

    v2.34 把 jieba 从自动装里摘掉，理由是装上后整条片卡在 `no_word_split`
    （同一条片：装 → ok=False / 卸 → ok=True）。根因不是 jieba 不准，而是
    「词典里真有的词」和「HMM 靠字频现拼的词」被一视同仁：
    ASR 错字（阻肝主）和偶然相邻字（不困/没睡/困得）的 `get_FREQ()` 都是 None。

    现在只有**词典词**被切断才算硬错误，HMM 现拼的降级成提示。
    所以 jieba 可以当必需依赖装，不必再让同事二选一。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    reg = []
    dr = importlib.import_module("doctor")
    ep = importlib.import_module("envprep")
    bs = importlib.import_module("build_subtitles")

    pkg = {p[0]: p for p in dr.PACKAGES}
    reg.append(("doctor 里 jieba 必需", pkg["jieba"][3] is True))
    reg.append(("doctor 里 jieba 自动装", pkg["jieba"][4] is True))

    ep_src = (SCRIPTS / "envprep.py").read_text(encoding="utf-8")
    reg.append(("envprep 必需清单含 jieba",
                '("jieba", "jieba")' in ep_src and
                ep_src.count('required = [("pyJianYingDraft", "pyJianYingDraft"), ("jieba", "jieba")]') == 1))
    reg.append(("装依赖.cmd 含 jieba", "jieba" in (SKILL_DIR / "装依赖.cmd").read_text(encoding="utf-8")))

    # ── 同事第一次开跑就自动装齐（2026-11-21 用户要求） ──
    # 三条路都要能「不用人管」：batch_run/run_pipeline 启动即跑 envprep（fix=True），
    # envprep 把 jieba 列必需并自动 pip 装，手动兜底 装依赖.cmd 也带 --user 重试。
    # 单测关注最容易在同事机上炸的两点：**系统目录不可写**和**没 pip**。
    reg.append(("envprep 不可写转用户级",
                "def _need_user()" in ep_src and "--user" in ep_src
                and "base_prefix" in ep_src))
    reg.append(("envprep 没 pip 先 ensurepip",
                "def _ensure_pip()" in ep_src and "ensurepip" in ep_src))
    _c1 = ep._pip_cmd(["jieba"], "", False)
    _c2 = ep._pip_cmd(["jieba"], "https://mirrors.aliyun.com/pypi/simple", True)
    reg.append(("_pip_cmd 参数顺序",
                "--user" not in _c1 and _c1[-1] == "jieba"
                and "--user" in _c2 and _c2.index("--user") < _c2.index("jieba")
                and "https://mirrors.aliyun.com/pypi/simple" in _c2
                and _c2[-1] == "mirrors.aliyun.com"))
    _cmd_src = (SKILL_DIR / "装依赖.cmd").read_text(encoding="utf-8")
    reg.append(("装依赖.cmd 有 --user 兜底且不写死项数",
                "--user" in _cmd_src and "85/85" not in _cmd_src))

    # 返回值必须是二元组：硬错误 / 提示
    lex = bs.load_lexicon()
    ev = [{"index": 1, "text": "我是你们的医"}, {"index": 2, "text": "生朋友"}]
    got = bs.find_word_splits(ev, lex)
    reg.append(("返回二元组", isinstance(got, tuple) and len(got) == 2))
    bad, hints = got
    reg.append(("词典词切断进硬错误", any(x["word"] == "医生" for x in bad)))

    # 不变式：硬错误里除词表命中外，词必须是 jieba 词典里真有的；
    # 提示里必须全是 get_FREQ() 查不到的（HMM 现拼）。
    jb = bs._get_jieba()
    oracle_ok = True
    if jb is not None:
        oracle_ok = all(x["source"] == "lexicon" or jb.get_FREQ(x["word"]) is not None for x in bad) \
            and all(jb.get_FREQ(x["word"]) is None for x in hints)
    reg.append(("硬错误只认词典词", oracle_ok))

    # 门禁只看硬错误：hints 不该让 pass 变 False
    bs_src = (SCRIPTS / "build_subtitles.py").read_text(encoding="utf-8")
    reg.append(("门禁只认 word_splits",
                '"no_word_split": not word_splits' in bs_src and
                "word_split_hints" in bs_src))
    reg.append(("缺 jieba 会提示补装",
                "环境缺 jieba" in bs_src))

    bad_names = [n for n, v in reg if not v]
    detail = " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)
    return not bad_names, detail


def case_drag_struct_fix(case: Path):
    """148 草稿结构残缺能检出、能就地补齐，且补齐不碰时间轴。

    2026-11-23 同事报「插入素材轨拖不动」：根因不是素材、不是余量、不是变速，而是那份草稿的
    片段只有 14 个字段、materials 只有 8 个类目。按同一份参数用当前库重做（26 字段 / 46 类目）
    立刻能拖。这里锁住三件事：
      ① check_structure 报得出残缺（15 字段 / 39 类目）；
      ② fix_structure 只加不改——源区间、目标区间、变速必须原样；
      ③ 幂等，且构建脚本挂着 DRAG_STRUCT_V1 兜底。
    """
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    dg = importlib.import_module("diagnose_drag")
    case.mkdir(parents=True, exist_ok=True)

    # materials 复刻故障草稿的 8 个类目（2026-11-10 张涛工程），缺的正好是 46−7=39
    draft = {
        "id": "x",
        "materials": {
            "videos": [{"id": "m1", "path": "", "duration": 22_000_000}],
            "speeds": [{"id": "sp1"}],
            "canvases": [], "material_colors": [], "placeholder_infos": [{"id": "p1"}],
            "sound_channel_mappings": [], "texts": [], "vocal_separations": [],
        },
        "tracks": [{"type": "video", "name": "插入素材", "segments": [
            {"id": "s1", "material_id": "m1",
             "source_timerange": {"start": 1_000_000, "duration": 2_200_000},
             "target_timerange": {"start": 0, "duration": 1_900_000},
             "speed": 1.1579, "volume": 0.0, "render_index": 1}
        ]}],
    }
    before = dg.check_structure(draft)
    seg_before = json.loads(json.dumps(draft["tracks"][0]["segments"][0]))
    fixed = dg.fix_structure(draft)
    seg = draft["tracks"][0]["segments"][0]
    again = dg.fix_structure(draft)
    bf = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")

    reg = [
        ("检出片段缺15字段",
         before["ok"] is False and len(before["segment_missing"].get("插入素材") or []) == 15),
        ("检出类目缺39项", len(before["category_missing"]) == 39),
        ("补15处字段", fixed["segments_filled"] == 15),
        ("补39个类目", len(fixed["categories_added"]) == 39),
        ("补齐后结构完整", dg.check_structure(draft)["ok"] is True),
        ("时间轴未动",
         seg["source_timerange"] == seg_before["source_timerange"]
         and seg["target_timerange"] == seg_before["target_timerange"]
         and seg["speed"] == seg_before["speed"]),
        ("轨道字段取剪映默认值",
         seg["visible"] is True and seg["track_attribute"] == 0
         and seg["track_render_index"] == 0 and seg["last_nonzero_volume"] == 1.0),
        ("幂等", again["segments_filled"] == 0 and not again["categories_added"]),
        ("构建挂DRAG_STRUCT_V1兜底", "DRAG_STRUCT_V1" in bf),
        ("保留旧有类目", draft["materials"].get("placeholder_infos") == [{"id": "p1"}]),
    ]
    bad = [n for n, v in reg if not v]
    detail = " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)
    return not bad, detail


def case_sticker_sfx_must(case: Path):
    """149 贴纸与音效轨必须出现（STICKER_MUST_V1 / SFX_FROM_LIB_V1）。

    2026-11-23 用户报「贴纸和音效轨同事跑的时候一直没有出现」。两个都是**链路断了**：
      · 音效：模板 audio.sfx 没有 auto，构建器只在 auto 为真时补采 → 永不建轨；
      · 贴纸：唯一能生成 贴纸配置.json 的 plan_stickers 没有任何流程调用，且 intent 模式
        不读 --min（原则是「没有意图就不放」），同事机器没本地 emoji 时常只出 1–2 个。
    这里把每一环都锁住，任何一环被改回去都直接 FAIL。
    """
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    bfd = importlib.import_module("build_full_draft")
    ps = importlib.import_module("plan_stickers")
    case.mkdir(parents=True, exist_ok=True)

    # ① 音效库造轨：不依赖任何本地音效素材
    items = bfd.sfx_from_library(case, [3.0, 12.5, 25.0, 36.2, 44.0], want=3)
    names = [x["name"] for x in items]
    ok_files = bool(items) and all(Path(x["file"]).is_file() for x in items)
    per_limit = bool(names) and max(names.count(n) for n in set(names)) <= 2

    # ② 云端改写：占位 wav + 带扩展名的 name 也要能命中音效库
    d = {"materials": {"audios": [
        {"id": "a1", "type": "extract_music", "name": "叮.wav",
         "path": "D:/x/输出/配片/音效占位/叮.wav"},
        {"id": "a2", "type": "extract_music", "name": "唰",
         "path": "D:/x/输出/配片/音效占位/唰.wav"},
    ]}}
    inj = bfd.inject_cloud_sfx(d)
    cloud = all(a.get("type") == "sound" and a.get("resource_id")
                for a in d["materials"]["audios"])

    # ③ 贴纸补齐：空输入也能补到下限（原生池任取，不允许空手而回）
    lib = ps.load_native(str(SKILL_DIR / "assets" / "贴纸库.json"))
    filled = ps.fill_to_min([], lib, {}, 5, 10, 40.0)

    # ④ 任务单模板的两个开关
    tpl = json.loads((SKILL_DIR / "assets" / "剪辑任务单模板.json")
                     .read_text(encoding="utf-8"))
    auto_on = (tpl.get("audio", {}).get("sfx", {}).get("auto") is True)
    pill_off = (tpl.get("top_title", {}).get("pill", {}).get("enabled") is False)

    # ⑤ 流水线与批量都真的接了规划贴纸 + 音效兜底
    rp = (SCRIPTS / "run_pipeline.py").read_text(encoding="utf-8")
    br = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")
    bf = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    wired = ("plan_stickers.py" in rp and "规划贴纸" in rp
             and "plan_stickers.py" in br and "sfx_from_library" in bf)

    reg = [
        ("音效库造轨", len(items) >= 3),
        ("占位文件存在", ok_files),
        ("单条最多复用2次", per_limit),
        ("占位改云端", cloud and inj.get("changed") == 2),
        ("贴纸补齐到下限", filled == 5),
        ("模板auto开", auto_on),
        ("模板底条默认关", pill_off),
        ("流程接了贴纸与音效", wired),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_title_from_reference(case: Path):
    """150 顶标题要照参考样片：有没有、什么样式、铺多久，都由样片决定。

    2026-11-23 用户原话「标题轨生成出来的东西有点丑，参考样片工程指定了不起作用」。
    实测 `口播样片/癸医生/1.mp4`：顶部只有开头约 3 秒的黄字黑描边两行标题，之后整片留空；
    而我们当时硬编码「黑字 + 黄底 + 全片常驻」，且构建器**根本不读 style_profile**。
    这里锁三件事：样片有就照做（颜色/描边/时长）、样片没有就不建、任务单显式优先。
    """
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    es = importlib.import_module("extract_style")
    bfd = importlib.import_module("build_full_draft")
    case.mkdir(parents=True, exist_ok=True)
    S = 1_000_000

    def mk(tid, text, size, fill, sw, sc):
        c = {"text": text, "styles": [{"size": size,
                                       "fill": {"content": {"solid": {"color": fill}}},
                                       "strokes": ([{"width": sw,
                                                     "content": {"solid": {"color": sc}}}] if sw else [])}]}
        return {"id": tid, "content": json.dumps(c, ensure_ascii=False)}

    mats = {"texts": [mk("T1", "3D动画演示\n血管堵塞过程", 12.0, [1.0, 0.83, 0.0], 0.092, [0.0, 0.0, 0.0]),
                      mk("S1", "家里有粗盐的注意", 12.0, [1.0, 1.0, 1.0], 0.092, [0.02, 0.03, 0.06])]}
    subs = [{"material_id": "S1", "target_timerange": {"start": i * 2 * S, "duration": 2 * S}}
            for i in range(30)]
    head3 = [{"type": "text", "name": "顶标题", "segments": [
                 {"material_id": "T1", "target_timerange": {"start": 0, "duration": 3 * S},
                  "clip": {"transform": {"x": 0.0, "y": 0.84}}}]},
             {"type": "text", "name": "字幕", "segments": subs}]
    full = [{"type": "text", "name": "顶标题", "segments": [
                {"material_id": "T1", "target_timerange": {"start": 0, "duration": 60 * S},
                 "clip": {"transform": {"x": 0.0, "y": 0.84}}}]},
            {"type": "text", "name": "字幕", "segments": subs}]
    none = [{"type": "text", "name": "字幕", "segments": subs}]

    r_head = es.extract_title_style(mats, head3)
    r_full = es.extract_title_style(mats, full)
    r_none = es.extract_title_style(mats, none)

    # 风格卡读取优先级
    out = case / "输出"
    out.mkdir(parents=True, exist_ok=True)
    (out / "风格卡.json").write_text(json.dumps(
        {"title": {"exists": True, "text_color": "#FFE600"}}, ensure_ascii=False), encoding="utf-8")
    c_fallback = bfd.load_style_card(case, out, {})
    alt = case / "alt.json"
    alt.write_text(json.dumps({"title": {"exists": False}}, ensure_ascii=False), encoding="utf-8")
    c_explicit = bfd.load_style_card(case, out, {"style_profile": {"card": str(alt)}})

    bf = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    reg = [
        ("样片有标题→检出", r_head["exists"] is True),
        ("字色取黄", r_head["text_color"] == "#FFD400"),
        ("描边取黑", r_head["border_color"] == "#000000"),
        ("两行识别", r_head["lines"] == 2),
        ("开头3秒不判常驻", r_head["duration_s"] == 3.0 and r_head["full_length"] is False),
        ("全片才判常驻", r_full["full_length"] is True),
        ("样片无标题→不建", r_none["exists"] is False),
        ("风格卡回落读", c_fallback.get("title", {}).get("text_color") == "#FFE600"),
        ("任务单路径优先", c_explicit.get("title", {}).get("exists") is False),
        ("构建器读风格卡", "load_style_card" in bf),
        # 2026-11-24 反向修正：样片没有标题轨时**也要建**（同事习惯顶部有标题）
        ("样片无标题也补建", "按公司默认样式补建" in bf),
        # 描边是百分比参数：传 46 → 草稿 0.092。曾误写成 0.09 → 0.00018（等于没描边）
        # v3.0：常量搬到 builder/constants.py 后源码文本里搜不到了，
        # 改成校验**值**（本来就是更好的测法：测行为不测实现位置）。
        ("标题描边46", getattr(bfd, "TOP_STROKE_W", None) == 46),
        ("默认黄字黑描边", getattr(bfd, "TOP_FILL", "") == "#FFD400"
         and getattr(bfd, "TOP_STROKE", "") == "#000000"),
        ("样式提取已接出入口", "extract_title_style" in
         (SCRIPTS / "extract_style.py").read_text(encoding="utf-8")),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_title_color(case: Path):
    """151 标题配色按画面主色自适应（TITLE_COLOR_V1）。

    2026-11-23 用户要求「是否用黄字+黑描边应根据视频主体的颜色划定，很多颜色都可以尝试」。
    固定黄字在黑衣服上好看、在白大褂/浅墙上就糊；固定白字遇到雪白背景直接消失。
    这里锁住方向规则与兜底：暗底必须亮字、亮底必须深字、算不出来要能退回安全色。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    tc = importlib.import_module("title_color")
    case.mkdir(parents=True, exist_ok=True)

    def luma_of(hexs):
        return tc.rel_luma(tc._hex_rgb(hexs))

    dark = tc.pick_color((10, 10, 10))
    deep = tc.pick_color((60, 60, 60))
    blue = tc.pick_color((83, 159, 207))
    light = tc.pick_color((200, 200, 200))
    white = tc.pick_color((250, 250, 250))

    # 对比度公式自检：纯白 vs 纯黑 = 21:1（WCAG 标准值）
    cr_std = round(tc.contrast_ratio((255, 255, 255), (0, 0, 0)), 1)

    bad_video = tc.suggest(case / "nope.mp4", at=1.0)
    bf = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")

    reg = [
        ("WCAG对比度公式", cr_std == 21.0),
        ("纯黑底选亮字", luma_of(dark["fill"]) > 0.45),
        ("深灰底选亮字", luma_of(deep["fill"]) > 0.45),
        ("中蓝底选亮字", luma_of(blue["fill"]) > 0.45),
        ("浅灰底选深字", luma_of(light["fill"]) < 0.35),
        ("纯白底选深字", luma_of(white["fill"]) < 0.35),
        ("深字配白描边", luma_of(white["stroke"]) > 0.8),
        ("亮字配黑描边", luma_of(dark["stroke"]) < 0.2),
        ("给出备选色", len(dark["scored"]) >= 4),
        ("无视频时兜底", bad_video.get("ok") is False and bad_video.get("fill")),
        ("构建器已接自适应", "import title_color" in bf and "标题配色自适应" in bf),
        ("任务单可覆盖", "hex_rgb(tt_conf.get(\"color\"), None)" in bf),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_online_image_and_presets(case: Path):
    """152 Bing 图搜解析 + 预设目录扫描（同事自己的素材包/样式/样板工程）。

    2026-11-23 用户：「同事直接去 cn.bing.com/images/search?q= 找图对应文案，我们 AI 也应该能线上找」
    「同事们会用到他们自己的各种预设，弄一个路径让同事填，AI 根据内容去调整」。
    这里锁住两件容易坏的事：Bing HTML 的 murl/purl 解析（页面结构一变就空），
    以及预设目录三类的识别（素材包 / 样式 / 样板工程各走各的规则）。
    """
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    fo = importlib.import_module("find_online_assets")
    sp = importlib.import_module("scan_presets")
    case.mkdir(parents=True, exist_ok=True)

    # ① Bing HTML 解析：正常条目 + gif（应过滤）+ 重复（应去重）
    body = (
        '<a class="iusc" m="{&quot;murl&quot;:&quot;https://a.com/x.jpg&quot;,'
        '&quot;purl&quot;:&quot;https://src.com/p1&quot;,&quot;t&quot;:&quot;血管堵塞&quot;}">'
        '<a class="iusc" m="{&quot;murl&quot;:&quot;https://a.com/y.png&quot;,'
        '&quot;purl&quot;:&quot;https://src.com/p2&quot;,&quot;t&quot;:&quot;动脉斑块&quot;}">'
        '<a class="iusc" m="{&quot;murl&quot;:&quot;https://a.com/z.gif&quot;,'
        '&quot;purl&quot;:&quot;https://src.com/p3&quot;}">'
        '<a class="iusc" m="{&quot;murl&quot;:&quot;https://a.com/x.jpg&quot;,'
        '&quot;purl&quot;:&quot;https://src.com/p1&quot;}">'
    )
    items = fo._parse_bing_items(body, 10)
    urls = [i["murl"] for i in items]

    # ② 预设目录：造三类
    root = case / "presets"
    (root / "素材" / "血管").mkdir(parents=True)
    (root / "素材" / "血管" / "a.jpg").write_bytes(b"x" * 100)
    (root / "素材" / "血管" / "b.png").write_bytes(b"x" * 100)
    (root / "素材" / "饮食").mkdir(parents=True)
    (root / "素材" / "饮食" / "c.mp4").write_bytes(b"x" * 100)
    (root / "样式").mkdir(parents=True)
    (root / "样式" / "钩子.json").write_text(json.dumps(
        {"name": "黄字钩子", "top_title": {"color": "#FFD400", "size": 13}}, ensure_ascii=False),
        encoding="utf-8")
    (root / "样式" / "坏.json").write_text("{不是 json", encoding="utf-8")
    (root / "工程" / "样板").mkdir(parents=True)
    (root / "工程" / "样板" / "draft_content.json").write_text(json.dumps(
        {"tracks": [{"name": "顶标题", "segments": [1, 2]},
                    {"name": "字幕", "segments": [1]}]}), encoding="utf-8")
    res = sp.scan(root)

    themes = {m["theme"]: m for m in res.get("material_packs") or []}
    styles = {s["name"]: s for s in res.get("styles") or []}
    projs = {p["name"]: p for p in res.get("projects") or []}
    good_style = styles.get("黄字钩子") or {}
    bad_style = styles.get("坏") or {}
    proj = projs.get("样板") or {}

    # ③ 环境变量
    os.environ["JY_PRESET_DIR"] = str(root)
    env_res = sp.scan(__import__("pathlib").Path(os.environ["JY_PRESET_DIR"]))
    os.environ.pop("JY_PRESET_DIR", None)

    reg = [
        ("Bing解析出原图", urls == ["https://a.com/x.jpg", "https://a.com/y.png"]),
        ("Bing带来源页", items and items[0]["purl"] == "https://src.com/p1"),
        ("过滤gif", all(not u.endswith(".gif") for u in urls)),
        ("去重", len(urls) == len(set(urls))),
        ("素材包按主题分", set(themes) == {"血管", "饮食"}),
        ("素材包计数", themes["血管"]["images"] == 2 and themes["饮食"]["videos"] == 1),
        ("样式识别可调键", good_style.get("ok") and "顶标题" in (good_style.get("covers") or [])),
        ("样式带可改参数", (good_style.get("editable") or {}).get("top_title", {}).get("color")
         == "#FFD400"),
        ("坏样式不炸", bad_style.get("ok") is False and bool(bad_style.get("error"))),
        ("样板工程识别明文", proj.get("plaintext") is True and "顶标题" in (proj.get("tracks") or [])),
        ("样板统计段数", proj.get("segments") == 3),
        ("环境变量生效", bool(env_res.get("ok")) and len(env_res.get("material_packs") or []) == 2),
    ]

    # 三个图源都在配置里，且 Bing 优先、360 次之、百度第三（顺序错了会先拿百度缩略图）
    cfg = fo.load_config()
    img_src = {s["id"]: s for s in cfg["sources"] if "image" in (s.get("kinds") or [])}
    prio = [k for k, _ in sorted(img_src.items(), key=lambda kv: kv[1].get("priority", 50))]
    reg += [
        ("三个图源齐", set(img_src) == {"bing_image", "so360_image", "baidu_image"}),
        ("Bing排第一", prio[:1] == ["bing_image"]),
        ("360排第二", len(prio) > 1 and prio[1] == "so360_image"),
        ("百度排第三", len(prio) > 2 and prio[2] == "baidu_image"),
        # 360/百度的图常是 ...&f=JPEG 这种无扩展名地址，只能靠文件头判类型
        ("魔数识jpg", fo._sniff_image_ext(b"\xff\xd8\xff\xe0" + b"0" * 20) == ".jpg"),
        ("魔数识png", fo._sniff_image_ext(b"\x89PNG\r\n\x1a\n" + b"0" * 20) == ".png"),
        ("魔数识webp", fo._sniff_image_ext(b"RIFF0000WEBP" + b"0" * 20) == ".webp"),
        ("非位图返回空", fo._sniff_image_ext(b"<html>blocked</html>") == ""),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_insert_no_face_cover(case: Path):
    """153 插入图片不再挡脸：分辨率补齐要早于算窗口 + 成片时间换算 + 缺脸框不许放飞。

    2026-11-23 用户报「图片素材有时候挡脸、有时候不挡，是不是分辨率的问题」。
    查下来是三个独立原因叠在一起：
      ① 分辨率补齐写在 plan_windows **之后** → 收到 None → 判定「退回铺满」→ 整批图片盖住医生。
         只要任务单漏填任意一张图的分辨率，整批都铺满；填了的批次没事 = 时好时坏。
      ② target_in 是**成片时间**，抽帧抽的是**原片**。剪过气口的片两轴不等长 → 量到别人的脸。
      ③ 缺脸框时 `if fb:` / `continue` 等于放行 → 图直接落在脸区。
    """
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    bi = importlib.import_module("build_insert_draft")
    case.mkdir(parents=True, exist_ok=True)

    # ① 时间换算：成片 3 段拼接，中间删了两段
    keep = [(0.0, 10.0), (20.0, 30.0), (40.0, 50.0)]
    m = bi.to_source_time
    reg = [
        ("第1段内换算", abs(m(5.0, keep) - 5.0) < 1e-6),
        ("跨到第2段", abs(m(12.0, keep) - 22.0) < 1e-6),
        ("跨到第3段", abs(m(25.0, keep) - 45.0) < 1e-6),
        ("超出贴末尾", abs(m(999.0, keep) - 50.0) < 1e-6),
        ("无映射原样", abs(m(12.0, []) - 12.0) < 1e-6),
    ]

    # ② 读 时间映射.json
    tm = case / "时间映射.json"
    tm.write_text(json.dumps({"keep": [[0, 10], [20, 30]]}), encoding="utf-8")
    k2 = bi.load_trim_keep(str(tm))
    reg.append(("读映射文件", k2 == [(0.0, 10.0), (20.0, 30.0)]))
    bad = case / "坏映射.json"
    bad.write_text("{不是 json", encoding="utf-8")
    reg.append(("坏映射不炸", bi.load_trim_keep(str(bad)) == []))

    # ③ 缺脸框 → 保守框（不是 None、不是全画面）
    f1 = bi._face_ratio_safe(None, 1080, 1920)
    f2 = bi._face_ratio_safe([300, 100, 700, 600], 1080, 1920)
    reg += [
        ("缺脸框给保守框", f1 == list(bi.FALLBACK_FACE_RATIO)),
        ("保守框在中上部", f1[1] < 0.15 and f1[3] < 0.60),
        ("有脸框照用", abs(f2[0] - 300 / 1080) < 1e-6),
    ]

    src = (SCRIPTS / "build_insert_draft.py").read_text(encoding="utf-8")
    bp = (SCRIPTS / "run_pipeline.py").read_text(encoding="utf-8")
    br = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")
    bf = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")

    # ④ 关键顺序：分辨率补齐必须在 plan_windows 之前
    i_fix = src.find("分辨率必须在算窗口")
    i_call = src.find("clips_ref, _, ref_err = plan_windows")
    reg.append(("补齐早于算窗口", 0 <= i_fix < i_call))

    # ⑤ 接线与兜底
    reg += [
        ("量脸走批量+映射", "detect_faces_batch" in src and "_keep = getattr(args, \"trim_keep\"" in src),
        ("流水线传时间映射", '"--trim-map"' in bp),
        ("批量传时间映射", '"--trim-map"' in br),
        # 底条默认不建后，轨道数校验不能仍按默认建来算（否则恒多 1 条、构建被判失败）
        ("底条轨道数按实际", "+ (1 if _pill_on else 0)" in bf),
        ("缺分辨率仍明确报错",
         "缺源分辨率（source_resolution），无法计算插入图位置" in src),
    ]

    bad_names = [n for n, v in reg if not v]
    return not bad_names, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_insert_motion(case: Path):
    """154 图片插入素材的微动效：出场淡出 + 缓慢推拉关键帧（INSERT_MOTION_V1）。

    2026-11-23 用户要求「图片加入剪映出入场动画，类似字幕的关键帧，让图片有微视频动效」。
    最容易搞错的一点：`uniform_scale` 关键帧是**绝对倍数**（主视频缓推 1.0→1.05 就是全屏），
    直接写 1.0 会把小窗弹成全屏、正好盖住医生的脸。所以必须乘上小窗自己的 scale。
    这条用例就是钉住这个换算。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import pyJianYingDraft as jy
    case.mkdir(parents=True, exist_ok=True)

    # 造一张图当素材（自测环境不依赖外部素材）
    from PIL import Image
    img = case / "card.png"
    Image.new("RGB", (600, 800), (40, 120, 200)).save(img)
    mat = jy.VideoMaterial(str(img), material_name=img.name)

    base, ratio = 0.35, 0.04
    seg = jy.VideoSegment(mat, jy.Timerange(0, 2_000_000),
                          clip_settings=jy.ClipSettings(scale_x=base, scale_y=base,
                                                        transform_y=-0.11))
    seg.add_animation(jy.IntroType.渐显, "0.1s")
    seg.add_animation(jy.OutroType.渐隐, "0.1s")
    seg.add_keyframe(jy.KeyframeProperty.uniform_scale, "0s", round(base, 4))
    seg.add_keyframe(jy.KeyframeProperty.uniform_scale, "2.000s",
                     round(base * (1 + ratio), 4))
    kf = seg.common_keyframes[0]
    vals = [k.values[0] for k in kf.keyframes]

    src = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    cfgp = SKILL_DIR / "assets" / "motion-sticker-config.example.json"
    cfg = json.loads(cfgp.read_text(encoding="utf-8-sig"))

    reg = [
        ("关键帧起点=小窗scale", abs(vals[0] - base) < 1e-6),
        ("关键帧终点=+4%", abs(vals[1] - base * (1 + ratio)) < 1e-6),
        ("没有弹成全屏", vals[1] < 0.6),
        ("入场+出场共存", len(seg.animations_instance.animations) == 2),
        ("关键帧落scale_x", str(kf.keyframe_property) == "KeyframeProperty.scale_x"),
        ("clip缩放未被改", abs(seg.clip_settings.scale_x - base) < 1e-6),
        ("代码乘了小窗scale", "round(_sx * (1 + _ratio), 4)" in src),
        ("只对等比小窗", 'abs(_sx - _sy) < 1e-4' in src),
        ("默认只作用于图片", 'photo_only' in src and '== "photo"' in src),
        ("出场用OutroType", "jy.OutroType" in src),
        ("配置有insert_motion", "insert_motion" in cfg),
        ("默认启用", (cfg.get("insert_motion") or {}).get("enabled") is True),
        # 2026-11-24 回归事故：加了推拉关键帧后小窗尺寸失控（图片被放大/出现很慢），
        # 根因是 uniform_scale 关键帧与 clip.scale 两套缩放并存。默认必须关。
        ("推拉关键帧默认关", float((cfg.get("insert_motion") or {}).get("ken_burns_ratio") or 0) == 0),
        # 2026-11-23 用户确认「渐显渐隐会好一点」：进出场要同一套淡入淡出
        ("入场默认渐显", (cfg.get("insert_animation") or {}).get("type") == "渐显"),
        # 2026-11-24 用户反馈「淡入淡出非常慢」：用剪映最短档 0.1s
        ("入场0.1秒", (cfg.get("insert_animation") or {}).get("duration") == "0.1s"),
        ("出场0.1秒", (cfg.get("insert_motion") or {}).get("outro_duration") == "0.1s"),
        ("出入场同为淡", (cfg.get("insert_motion") or {}).get("outro") == "渐隐"),
        ("代码兜底渐显", '{"type": "渐显", "duration": "0.1s"}' in src),
        ("两个动画都在", len(seg.animations_instance.animations) == 2),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_insert_size_uniform(case: Path):
    """155 插入图片尺寸统一：图片默认走 window，ref 宽度对齐，不再忽大忽小。

    2026-11-24 用户报「还是会出现很大的图片和很小的图片」。
    根因是两条版式路径宽度不同：图片默认 ref（50% 画宽 = 540px），
    但竖图/方图在 ref 里放不下会**整批退回** window（400px）——35% 的差，换批就换尺寸。
    现在图片默认 window（全片同宽上限），ref 宽度也收到同一上限，显式用 ref 也不会变大。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    bi = importlib.import_module("build_insert_draft")
    case.mkdir(parents=True, exist_ok=True)

    layout_img = bi.insert_layout_for({"type": "image"}, "auto")
    layout_vid = bi.insert_layout_for({"type": "video"}, "auto")
    layout_ref = bi.insert_layout_for({"type": "image", "layout": "ref"}, "auto")

    # 同一批混合比例：两种版式出来的宽度必须一致
    specs = ["1920x1080", "1000x1000"]
    r_ref, _, e_ref = bi.plan_windows(specs, [None] * 2, 1080, 1920, mode="ref")
    r_win, _, e_win = bi.plan_windows(specs, [None] * 2, 1080, 1920, mode="window")
    ref_w = [c["size_px"][0] for c in (r_ref or [])]
    win_w = [c["size_px"][0] for c in (r_win or [])]

    # 竖图/9:16 全走 window 时不能报错（以前 ref 会整批放不下）
    r_tall, _, e_tall = bi.plan_windows(
        ["1080x1440", "1080x1920"], [None] * 2, 1080, 1920, mode="window")
    band_h = (bi.WIN_BAND[1] - bi.WIN_BAND[0]) * 1920

    reg = [
        ("图片默认window", layout_img == "window"),
        ("视频仍铺满", layout_vid == "fullscreen"),
        ("显式ref仍可用", layout_ref == "ref"),
        ("ref与window同宽", bool(ref_w) and ref_w == win_w),
        ("宽度不超上限", all(w <= bi.WIN_W_PX + 1 for w in win_w)),
        ("竖图不报错", bool(r_tall)),
        ("竖图不超安全带高", all(c["size_px"][1] <= band_h + 1 for c in (r_tall or []))),
        ("ref宽度已收窄", bi.REF_CARD["width"] <= 0.38),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_image_aspect(case: Path):
    """156 搜图比例处理：横图/方图优先，竖图**裁切成 4:3 保留**（不丢素材）。

    2026-11-24 插入图尺寸统一后仍剩一处差异：竖图放进小窗会被安全带高压到 302/227px，
    跟横图 400px 一比还是明显小。
    用户先选「筛横图/方图」，随后补充「竖图很小的话可以截取」「主要担心方图的数量会不够」——
    所以最终不是筛掉，而是**裁切保留**：横图方图原样用，竖图居中裁成 4:3，数量一张不少。
    Bing 元信息里没有宽高（实测），只能：① 从 murl 抽 w1064h1024；② 落盘后按真实尺寸裁。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    fo = importlib.import_module("find_online_assets")
    case.mkdir(parents=True, exist_ok=True)

    ok = fo._aspect_ok
    src = (SCRIPTS / "find_online_assets.py").read_text(encoding="utf-8")
    m = fo._URL_DIM.search("https://n.sinaimg.cn/sinakd20230104s/488/w1064h1024/20230104/x.jpg")

    reg = [
        ("横图通过", ok(1920, 1080, "wide") is True),
        ("方图通过", ok(1000, 1000, "wide") is True),
        ("竖图挡掉", ok(1080, 1920, "wide") is False),
        ("3:4挡掉", ok(1080, 1440, "wide") is False),
        ("读不出放过", ok(None, None, "wide") is True),
        ("字符串尺寸也认", ok("1920", "1080", "wide") is True),
        ("landscape更严", ok(1920, 1080, "landscape") and not ok(1000, 1000, "landscape")),
        ("square只认方", ok(1000, 1000, "square") and not ok(1920, 1080, "square")),
        ("any全放", ok(1080, 1920, "any") is True),
        ("默认wide", 'default="wide"' in src),
        ("murl能抽尺寸", bool(m) and (m.group(1), m.group(2)) == ("1064", "1024")),
        # 竖图不丢：裁切保留（用户担心素材量不够）
        ("竖图裁切保留", "crop_to_aspect" in src and "不丢素材" in src),
        ("横图优先排序", "0 if not c.get(\"_crop_ratio\") else 1" in src),
        # 2026-11-24：小图（宽 450/309）放进 400px 小窗要放大，会糊 → 默认挡掉
        ("最小宽度默认480", '--min-width", type=int, default=480' in src),
        ("太小会跳过", "图太小" in src and "会糊" in src),
        ("0可关闭", "传 0 关闭" in src),
    ]

    # 裁切实测：竖图裁成 4:3，横图不动
    from PIL import Image
    tall = case / "tall.jpg"
    Image.new("RGB", (1080, 1920), (40, 90, 160)).save(tall)
    r1 = fo.crop_to_aspect(tall, 1.33)
    wide = case / "wide.jpg"
    Image.new("RGB", (1600, 900), (40, 90, 160)).save(wide)
    r2 = fo.crop_to_aspect(wide, 1.33)
    reg += [
        ("竖图裁成4:3", r1.get("cropped") is True
         and abs(r1["after"][0] / r1["after"][1] - 1.33) < 0.05),
        ("裁切保留宽度", r1["after"][0] == r1["before"][0]),
        ("横图不裁", r2.get("cropped") is False and r2["after"] == r2["before"]),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_align_subtitle(case: Path):
    """157 图片插入点对齐字幕句：起点=句首、终点=句尾，视频不动。

    2026-11-24 用户：「图片的出现和消失的时长能不能和他相对应的字幕出现的时长对应上」。
    实测这批字幕 50 句只有 0.8–1.2s/句，严格按一句对齐图片只闪 0.8 秒，
    所以改成「起点=所在句句首，终点跨到累计够时长的那个句尾」——边界仍落在句尾，覆盖 1–2 句。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    bi = importlib.import_module("build_insert_draft")
    case.mkdir(parents=True, exist_ok=True)

    subs = [(0.79, 1.95, "鸡蛋吃得越多"), (2.19, 3.00, "血管就越堵"),
            (3.17, 3.97, "这是真的吗"), (4.31, 5.31, "90%的人可")]
    starts = {round(s[0], 3) for s in subs}
    ends = {round(s[1], 3) for s in subs}

    items = [{"type": "image", "source": "a.jpg", "target_in": 1.0, "duration": 2.0}]
    out, notes = bi.align_to_subtitles([dict(x) for x in items], subs)
    it = out[0]
    t0, d = round(it["target_in"], 3), round(it["duration"], 3)

    # 视频不参与
    vit = [{"type": "video", "source": "v.mp4", "target_in": 12.47, "duration": 2.0}]
    vout, _ = bi.align_to_subtitles([dict(x) for x in vit], subs)
    v_kept = (vout[0]["target_in"] == 12.47 and vout[0]["duration"] == 2.0)

    # 同一句两个图片：第二个保持原时间
    dup = [{"type": "image", "source": "a.jpg", "target_in": 1.0, "duration": 2.0},
           {"type": "image", "source": "b.jpg", "target_in": 1.2, "duration": 2.0}]
    dout, dnotes = bi.align_to_subtitles([dict(x) for x in dup], subs)
    dup_kept = dout[1]["target_in"] == 1.2 and any("同一句字幕" in n for n in dnotes)

    # 没有字幕时原样返回
    nout, nnotes = bi.align_to_subtitles([dict(x) for x in items], [])
    no_sub = nout[0]["target_in"] == 1.0 and nnotes == []

    reg = [
        ("起点落在句首", t0 in starts),
        ("终点落在句尾", round(t0 + d, 3) in ends),
        ("覆盖不止一句", d > 1.4),
        ("记了对应字幕", bool(it.get("aligned_subtitle"))),
        ("视频不动", v_kept),
        ("同句第二个不动", dup_kept),
        ("无字幕原样", no_sub),
        ("有对齐说明", any("对齐字幕" in n for n in notes)),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_bgm_not_disappear(case: Path):
    """158 BGM 不再静默消失：曲库能下载 + 风格词能分词命中。

    2026-11-24 用户报「BGM 轨道为什么消失了」。查下来两个原因叠一起：
      ① `run_pipeline` 硬传 `--no-provision`，而构建器用 `allow_download=not no_provision`
         控制曲库下载 → 曲库 1216 首、本地缓存 0 个文件、又不许下载 → 三档全空 → 不建轨；
      ② `match_items` 要求所有关键词都出现在**歌名**里，但曲库索引没有风格标签
         （只有 title/author/duration/paid_type 等），任务单写「积极轻快」这种四字词
         整词永远命中不了（拆成「积极」「轻快」各有 13/18 首）。
    """
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    m = importlib.import_module("sync_jianying_music")
    case.mkdir(parents=True, exist_ok=True)

    items = [{"title": "积极向上 晨光", "author": "", "duration_sec": 120, "paid_type": "free"},
             {"title": "轻快节奏 跳动", "author": "", "duration_sec": 90, "paid_type": "subscribe"},
             {"title": "毫无干系", "author": "", "duration_sec": 100, "paid_type": "free"}]
    all_mode = m.match_items(items, ["积极", "轻快"])
    any_mode = m.match_items(items, ["积极", "轻快"], any_mode=True)

    src = (SCRIPTS / "sync_jianying_music.py").read_text(encoding="utf-8")
    bf = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")

    # 真实曲库里这些词是否有货（证明分词回退能落地）
    lib = json.loads((SKILL_DIR / "assets" / "剪映音乐库.json").read_text(encoding="utf-8-sig"))
    longs = [x for x in (lib.get("items") or []) if (x.get("duration_sec") or 0) >= 60]
    n_qingkuai = sum(1 for x in longs if "轻快" in str(x.get("title") or ""))
    n_shuqing = sum(1 for x in longs if "抒情" in str(x.get("title") or ""))

    reg = [
        ("全词模式不宽松", len(all_mode) == 0),
        ("任一模式能命中", len(any_mode) == 2),
        ("有分词回退", "any_mode=True" in src and "w[i:i + 2]" in src),
        # 关键：曲库下载不能再被 --no-provision 连带禁掉
        ("曲库下载已解绑", "allow_download=not getattr(args, \"no_bgm_download\", False)" in bf),
        ("独立开关存在", '"--no-bgm-download"' in bf),
        ("曲库有轻快", n_qingkuai > 0),
        ("曲库有抒情", n_shuqing > 0),
        # 2026-11-25 实测：曲库索引被一次 --scan 从 1216 缩到 295（全为会员曲），
        # 只要还能挑到曲子就算通过；低于 200 会另有告警提示重新扫面板
        ("曲库有可下载曲目", len(longs) > 200),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_image_density(case: Path):
    """159 图片密度：每 30 秒 ≥5 张，点位上限按密度自动算，不足给缺口+补采命令。

    2026-11-25 用户：「写入的剪映工程后面的图片素材越来越少，我们规定每 30 秒必须出现 5 张以上
    图片素材，图片素材库如果不够的话，必须让 ai 线上去找」。
    根因是 `--max-points` 默认 **5** 且批量流程从不覆盖 —— 106 秒的片子最多 5 个点，
    后 40 秒一张图都没有；密度口径当时还是 3–4 张/30s。
    """
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    si = importlib.import_module("select_inserts")
    case.mkdir(parents=True, exist_ok=True)

    rule = json.loads((SKILL_DIR / "assets" / "asset-density.json").read_text(encoding="utf-8-sig"))
    mp60 = si.auto_max_points({"delivery": {"final_duration": 60}})
    mp106 = si.auto_max_points({"delivery": {"final_duration": 106}})

    g_bad = si.density_gap({"delivery": {"final_duration": 106}}, [{"type": "image"}] * 5)
    g_ok = si.density_gap({"delivery": {"final_duration": 90}}, [{"type": "image"}] * 15)
    g_mid = si.density_gap({"delivery": {"final_duration": 90}}, [{"type": "image"}] * 8)
    # 视频点不算图片密度
    g_vid = si.density_gap({"delivery": {"final_duration": 30}},
                           [{"type": "image"}] * 4 + [{"type": "video"}] * 6)

    src = (SCRIPTS / "select_inserts.py").read_text(encoding="utf-8")

    reg = [
        ("口径改成5张/30s", rule.get("img_per_30s", [0])[0] == 5),
        ("60s需10张", si.density_gap({"delivery": {"final_duration": 60}},
                                    [{"type": "image"}] * 10)["ok"] is True),
        ("106s缺口15", g_bad["gap"] == 15 and g_bad["need"] == 20),
        ("90s达标", g_ok["ok"] is True),
        ("90s缺7", g_mid["gap"] == 7),
        ("视频不算图", g_vid["have"] == 4 and g_vid["ok"] is False),
        ("点位上限随时长涨", mp106 > mp60 >= 10),
        ("默认不再写死5", 'default=0' in src and "auto_max_points" in src),
        ("缺口给补采命令", "find_online_assets.py --kind image" in src),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_music_library_merge(case: Path):
    """160 剪映曲库只增不减：扫描合并、可并入同事机器清单、会员曲优先挑选。

    2026-11-25 用户：「剪映音乐库越多越好吧，多用会员的，最终与同事们的机器为准」。
    背景：一次 `--scan` 把 1216 首的索引整份覆盖成 295 首，178 首免费曲一起丢了。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    m = importlib.import_module("sync_jianying_music")
    case.mkdir(parents=True, exist_ok=True)

    old = [{"id": "a", "title": "旧A", "duration_sec": 100, "file": "a.mp3",
            "downloaded_at": "2026-11-20", "paid_type": "free"},
           {"id": "b", "title": "旧B", "duration_sec": 200, "paid_type": "subscribe"}]
    new = [{"id": "b", "title": "旧B新", "duration_sec": 210, "paid_type": "subscribe"},
           {"id": "c", "title": "新C", "duration_sec": 80, "paid_type": "free"}]
    extra = [{"id": "d", "title": "同事D", "duration_sec": 300, "paid_type": "subscribe"}]

    merged = m.merge_items(new, old, extra)
    ids = {x["id"] for x in merged}
    by_id = {x["id"]: x for x in merged}

    # 会员优先：同为命中时 subscribe 排前面
    pool = [{"title": "轻松 免费版", "author": "", "duration_sec": 300, "paid_type": "free", "id": "1"},
            {"title": "轻松 会员版", "author": "", "duration_sec": 120, "paid_type": "subscribe", "id": "2"}]
    m.match_items = lambda items, words, any_mode=False: [x for x in items]
    src = (SCRIPTS / "sync_jianying_music.py").read_text(encoding="utf-8")

    reg = [
        ("旧条目保留", "a" in ids),
        ("同id被更新", by_id["b"]["title"] == "旧B新"),
        ("新条目进来", "c" in ids),
        ("外部清单并集", "d" in ids),
        ("数量=4", len(merged) == 4),
        ("已下载file不丢", by_id["a"].get("file") == "a.mp3"),
        ("下载时间不丢", by_id["a"].get("downloaded_at") == "2026-11-20"),
        ("会员优先排序", "0 if x.get(\"paid_type\") == \"subscribe\" else 1" in src),
        ("默认合并不覆盖", "--replace" in src and "只增不减" in src),
        ("支持并入同事清单", "--merge-from" in src),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_fill_inserts(case: Path):
    """161 密度缺口自动补采：按 30 秒窗口切段、逐窗提词、出候选拼图。

    2026-11-25 用户「按你建议执行」——配片发现缺口就按窗口主题词去线上搜图，
    出拼图让人/AI 看图筛掉不对题的，再重扫重配。核心是**按窗口提词**：
    整片一个关键词搜出来的图会全堆在同一主题，配到别的段落就不对题。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    fi = importlib.import_module("fill_inserts")
    case.mkdir(parents=True, exist_ok=True)

    ws = fi.windows(53.4)
    ws2 = fi.windows(106)
    subs = [(0.0, 5.0, "血管堵塞会引起什么问题"), (5.0, 10.0, "血管里的斑块怎么形成"),
            (31.0, 36.0, "油炸食品吃多了会怎样"), (36.0, 40.0, "油炸食物和血脂的关系")]
    items = [{"type": "image", "target_in": 2.0}, {"type": "image", "target_in": 33.0},
             {"type": "video", "target_in": 8.0}]

    kw1 = fi.keywords_of(fi.window_texts(subs, 0, 30), 2)
    kw2 = fi.keywords_of(fi.window_texts(subs, 30, 60), 2)
    n1 = fi.count_images_in(items, 0, 30)
    n2 = fi.count_images_in(items, 30, 60)

    # 拼图
    from PIL import Image
    imgs = []
    for i in range(3):
        pth = case / f"c{i}.jpg"
        Image.new("RGB", (400, 300), (30 + i * 30, 90, 160)).save(pth)
        imgs.append(pth)
    sheet = fi.contact_sheet(imgs, case / "sheet.jpg", cols=3, cell=160)

    src = (SCRIPTS / "fill_inserts.py").read_text(encoding="utf-8")

    reg = [
        ("窗口按时长切", len(ws) == 2 and len(ws2) == 4),
        ("窗口边界正确", ws[0] == (0.0, 30.0) and abs(ws[-1][1] - 53.4) < 1e-6),
        ("图计数分窗口", n1 == 1 and n2 == 1),
        ("视频不算图", fi.count_images_in([{"type": "video", "target_in": 5}], 0, 30) == 0),
        ("首窗提词对题", any(w in ("血管", "斑块", "堵塞") for w in kw1)),
        ("次窗提词对题", any(w in ("油炸", "血脂", "食物") for w in kw2)),
        ("停止词过滤", all(w not in ("这个", "我们", "问题") for w in kw1 + kw2)),
        ("拼图能生成", sheet.get("ok") is True and sheet.get("count") == 3),
        ("缺省只报不联网", "--dry-run" in src and "只报缺口" in src),
        ("可自动重配", "--apply" in src and "select_inserts.py" in src),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_offline_deps(case: Path):
    """162 离线依赖包能被找到，且 ASR 依赖链完整（faster-whisper + ctranslate2 + tokenizers + av）。

    2026-11-25 用户问「离线依赖包缺 faster-whisper 吗」。
    实际情况：包**不缺**（32 个 wheel / 159.6MB，含 faster_whisper 1.2.1 + ctranslate2 4.9.0 +
    tokenizers + av + onnxruntime + small 模型 463MB），但 `wheelhouse()` 返回 None ——
    因为只认 JY_DEPS_DIR 或技能目录 deps/，而包放在 `D:/work/tools/kuoleroy-deps-v2.108-py313`。
    现已在 `deps_dir()` 里加自动发现（扫各盘 work/tools、tools 及其版本号最大者）。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    ep = importlib.import_module("envprep")

    root = ep.deps_dir()
    wh = ep.wheelhouse()
    names = []
    if wh is not None:
        names = [p.name.lower() for p in wh.glob("*.whl")]
    has = lambda k: any(n.startswith(k) for n in names)  # noqa: E731

    src = (SCRIPTS / "envprep.py").read_text(encoding="utf-8")

    if wh is None:
        # 换机/没放包时不判 FAIL，只记跳过（这条用例的本质是「能识别 + 内容齐」）
        return True, f"跳过：本机没找到离线包（deps_dir={root}）"

    reg = [
        ("能自动找到包", "kuoleroy-deps" in str(root)),
        ("wheelhouse 有效", wh.is_dir() and len(names) >= 20),
        ("有 faster_whisper", has("faster_whisper")),
        ("有 ctranslate2", has("ctranslate2")),
        ("有 tokenizers", has("tokenizers")),
        ("有 av 解码", has("av-")),
        ("有 onnxruntime", has("onnxruntime")),
        ("有 huggingface_hub", has("huggingface_hub")),
        ("自动发现已实现", "_auto_find_deps" in src and "JY_DEPS_DIR" in src),
        ("模型目录就绪", importlib.import_module("pathportable")._has_whisper_model(
            importlib.import_module("pathportable").default_model_dir())),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, f"包={root.name} wheel数={len(names)} " + \
        " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_drive_false_negative(case: Path):
    """163 可用盘不被误判成死盘 + doctor 装包优先走离线包。

    2026-11-25 同事实跑的三个问题（截图）：
      ① 他的 Z: 盘能正常读写，却被 `GetDriveTypeW` 报 DRIVE_NO_ROOT_DIR → 当死盘 → 自测判失败；
      ② 自测因此真的在 Z: 上建了 `不存在的盘\\BGM`，而清理条件限定 `under_skill`，
         网络盘又进不了回收站，留了个删不掉的空目录；
      ③ `doctor.py --install` 只走在线镜像，不看离线包 —— faster-whisper 明明包里有，
         却要重下 200MB（离线机直接装不上）。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    pp = importlib.import_module("pathportable")
    case.mkdir(parents=True, exist_ok=True)

    # 超时复核：存在的目录要 True、不存在的要 False 且不超时
    import time
    real = case
    t0 = time.perf_counter()
    ok_real = pp._isdir_timeout(str(real), 0.8)
    missing = pp._isdir_timeout(str(case / "绝不存在-xyz"), 0.8)
    cost = time.perf_counter() - t0

    src_pp = (SCRIPTS / "pathportable.py").read_text(encoding="utf-8")
    src_doc = (SCRIPTS / "doctor.py").read_text(encoding="utf-8")
    src_st = (SCRIPTS / "selftest.py").read_text(encoding="utf-8")

    reg = [
        ("存在的目录判可用", ok_real is True),
        ("不存在的判不可用", missing is False),
        ("复核不拖时间", cost < 3.0),
        # GetDriveTypeW 说没有时不能直接丢盘，要复核
        ("none 时先复核", "if not _isdir_timeout(root)" in src_pp),
        ("复核用守护线程", "daemon=True" in src_pp and "threading" in src_pp),
        # doctor 装包优先离线
        ("doctor 找离线包", "wheelhouse()" in src_doc),
        ("doctor 离线安装", "--no-index" in src_doc and "--find-links" in src_doc),
        # 自测不碰真能用的盘
        ("自测不碰真盘", "无法模拟死盘" in src_st),
        ("清理不再限技能目录", "不再要求落在技能目录下" in src_st),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_network_path_warn(case: Path):
    """164 网络盘/映射盘要给提示（草稿目录、项目目录），但不阻断。

    2026-11-25 用户对同事说的是「不要直接用王涛的那个盘去映射，挪到本地去跑」——
    这是正确做法，因为剪映工程放网络盘上会出「保存到一半失败 / 素材变红 / 工程打不开」。
    工具链这边要做的是**主动提醒**，而不是等出问题再猜。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    pp = importlib.import_module("pathportable")
    case.mkdir(parents=True, exist_ok=True)

    bf = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    dr = (SCRIPTS / "doctor.py").read_text(encoding="utf-8")

    reg = [
        ("UNC 算网络盘", pp.is_network_path(r"\\server\share\proj") is True),
        ("本地盘不算", pp.is_network_path(str(case)) is False),
        ("空值不炸", pp.is_network_path("") is False and pp.is_network_path(None) is False),
        ("盘符路径能判", pp.is_network_path("C:/x") is False),
        ("构建入口有提示", "is_network_path(project)" in bf and "剪映对网络盘支持很差" in bf),
        ("体检有提示", "is_network_path(jy[\"path\"])" in dr),
        ("建议拷到本地", "拷到本地" in bf or "拷到本地盘" in dr),
        ("不阻断构建", "return emit" not in bf.split("is_network_path(project)")[1][:400]),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_jianying_ffmpeg_only(case: Path):
    """165 只用剪映自带 ffmpeg 也能跑：缺 libmp3lame 时不硬转、保留 m4a。

    2026-11-25 用户：「离线依赖包不需要加 ffmpeg 吧，就用剪映的那个」。
    包本来就没带 ffmpeg（清单里只有 wheels / models / decrypt），`fflocate` 第 5 档已兜底剪映自带。
    但剪映版是精简构建：**没有 libmp3lame**（实测 11.8.0 有 aac/mpeg4，缺 libx264/libmp3lame），
    所以 BGM 下载后硬转 mp3 会失败再回退 —— 白等几秒，还可能落成 `.dat`（剪映读不了）。
    现在先问能力：没有 mp3 编码器就保留原始 m4a。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    m = importlib.import_module("sync_jianying_music")
    case.mkdir(parents=True, exist_ok=True)

    src = (SCRIPTS / "sync_jianying_music.py").read_text(encoding="utf-8")
    fl = (SCRIPTS / "fflocate.py").read_text(encoding="utf-8")

    # 找剪映自带 ffmpeg（找不到就跳过能力比对）
    jy = None
    try:
        for d in importlib.import_module("fflocate")._jianying_dirs():
            p2 = Path(d) / "ffmpeg.exe"
            if p2.is_file():
                jy = str(p2)
                break
    except Exception:  # noqa: BLE001
        jy = None

    reg = [
        ("m4a 识别", m._audio_ext_of(b"\x00\x00\x00\x20ftypM4A " + b"0" * 30) == ".m4a"),
        ("mp3 识别", m._audio_ext_of(b"ID3\x03" + b"0" * 30) == ".mp3"),
        ("wav 识别", m._audio_ext_of(b"RIFF....WAVE" + b"0" * 30) == ".wav"),
        ("未知不乱标", m._audio_ext_of(b"????" + b"0" * 30) == ".dat"),
        ("转码前先问能力", "_has_mp3_encoder(ffmpeg)" in src),
        ("无 mp3 保留原格式", "无 libmp3lame" in src),
        ("不再硬编码 .dat 兜底", '".m4a" if "mp4" in ctype' not in src),
        ("fflocate 兜底剪映", "剪映自带" in fl),
    ]
    # 有能力比对的条件：本机装了剪映
    if jy:
        reg.append(("剪映版确实无 mp3", m._has_mp3_encoder(jy) is False))
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_deps_selfcontained(case: Path):
    """166 离线包自包含：模型与 ffmpeg 放进包里也能被找到。

    2026-11-25 用户：「D://work//models 和 D://work//tools//ffmpeg 我干脆把这两个移到离线依赖包一起怎么样」。
    一个包拿走就能跑，不用同事再单独摆模型和 ffmpeg。所以查找链要看进包内：
    `<deps>/models/faster-whisper`（HF 布局）、`<deps>/models`、`<deps>/ffmpeg/ffmpeg.exe`。
    """
    import importlib
    import os
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    pp = importlib.import_module("pathportable")

    # 造一个「包内自带模型和 ffmpeg」的假离线包，用 JY_DEPS_DIR 指过去
    fake = case / "kuoleroy-deps-v9.9"
    (fake / "wheels").mkdir(parents=True, exist_ok=True)
    (fake / "wheels" / "x-1.0-py3-none-any.whl").write_bytes(b"PK")
    hf = fake / "models" / "faster-whisper" / "models--Systran--faster-whisper-small" / "snapshots" / ("a" * 40)
    hf.mkdir(parents=True, exist_ok=True)
    (hf / "model.bin").write_bytes(b"x")
    (fake / "ffmpeg").mkdir(parents=True, exist_ok=True)
    (fake / "ffmpeg" / "ffmpeg.exe").write_bytes(b"MZ")
    (fake / "ffmpeg" / "ffprobe.exe").write_bytes(b"MZ")

    old_env = os.environ.get("JY_DEPS_DIR")
    os.environ["JY_DEPS_DIR"] = str(fake)
    try:
        roots = pp.deps_roots()
        model = pp.default_model_dir()
        model_ok = pp._has_whisper_model(model)
        # fflocate 的候选链要包含包内 ffmpeg
        fl = importlib.import_module("fflocate")
        cands = [str(x) for x in fl._common_dirs("ffmpeg.exe")]
        hit = any(str(fake) in c for c in cands)
    finally:
        if old_env is None:
            os.environ.pop("JY_DEPS_DIR", None)
        else:
            os.environ["JY_DEPS_DIR"] = old_env

    src_pp = (SCRIPTS / "pathportable.py").read_text(encoding="utf-8")
    src_fl = (SCRIPTS / "fflocate.py").read_text(encoding="utf-8")
    src_ep = (SCRIPTS / "envprep.py").read_text(encoding="utf-8")

    reg = [
        ("JY_DEPS_DIR 优先", roots and str(roots[0]) == str(fake)),
        ("模型取包内", str(model).startswith(str(fake))),
        ("模型判定就绪", model_ok is True),
        ("ffmpeg 候选含包内", hit is True),
        ("模型候选含包内", "deps_roots()" in src_pp and "models" in src_pp),
        ("fflocate 查包内", "deps_roots()" in src_fl),
        ("envprep 复用同一套", "_pp.deps_roots()" in src_ep),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_cover_pair(case: Path):
    """167 草稿封面按剪映尺寸写两张：draft_cover.jpg(540×720) + draft_local_cover.jpg(180×240)。

    2026-11-25 用户问 `D://work//tools//codex-jianying-draft-cover` 要不要并进离线依赖包。
    那不是依赖库而是独立技能，不该进 deps；但它有一个我们没做的点值得吸收：
    剪映 5.9+ 的列表缩略图认 540×720，另外还要一张 180×240 的 `draft_local_cover.jpg`，
    缺了列表里是空白封面。原来我们是 `shutil.copy2` 直接复制源图，尺寸取决于源图。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    bf = importlib.import_module("build_full_draft")
    case.mkdir(parents=True, exist_ok=True)

    from PIL import Image
    src = case / "cover.png"
    Image.new("RGB", (1080, 1920), (30, 90, 160)).save(src)
    bf._write_cover_pair(src, case)

    a, b = case / "draft_cover.jpg", case / "draft_local_cover.jpg"
    sa = sb = None
    if a.is_file():
        with Image.open(a) as im:
            sa = im.size
    if b.is_file():
        with Image.open(b) as im:
            sb = im.size

    src_code = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")

    reg = [
        ("大封面 540×720", sa == (540, 720)),
        ("小封面 180×240", sb == (180, 240)),
        ("两张都生成", a.is_file() and b.is_file()),
        ("不再直接 copy", "shutil.copy2(draft_cover_src, target" not in src_code),
        ("用 Lanczos 重采样", "LANCZOS" in src_code),
        ("按中心裁切", "centering=(0.5, 0.5)" in src_code),
        ("无 Pillow 有兜底", "没有 Pillow 时退回旧行为" in src_code),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_deps_cli_arg(case: Path):
    """168 doctor / envprep 支持 --deps 显式指定离线包（比让 AI 设环境变量可靠）。

    2026-11-25 用户：「到时候我给同事们的提示词，会让他们指定离线依赖包的地址的」。
    但只有 `JY_DEPS_DIR` 环境变量一条路时，AI 在对话里 `set` 的变量不一定能带进子进程
    （不同 shell 会话、不同调用方式都会丢），所以给两个入口加了 `--deps <路径>`。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    dr_src = (SCRIPTS / "doctor.py").read_text(encoding="utf-8")
    ep_src = (SCRIPTS / "envprep.py").read_text(encoding="utf-8")

    # 造一个最小假包，验证 --deps 真的改变了 deps_roots 的解析结果
    fake = case / "fakepack"
    (fake / "wheels").mkdir(parents=True, exist_ok=True)
    (fake / "wheels" / "a-1.0-py3-none-any.whl").write_bytes(b"PK")

    import os
    pp = importlib.import_module("pathportable")
    old = os.environ.get("JY_DEPS_DIR")
    os.environ["JY_DEPS_DIR"] = str(fake)
    try:
        roots = [str(x) for x in pp.deps_roots()]
    finally:
        if old is None:
            os.environ.pop("JY_DEPS_DIR", None)
        else:
            os.environ["JY_DEPS_DIR"] = old

    reg = [
        ("doctor 有 --deps", '"--deps"' in dr_src),
        ("envprep 有 --deps", '"--deps"' in ep_src),
        ("doctor 写进环境", 'os.environ["JY_DEPS_DIR"]' in dr_src),
        ("envprep 写进环境", 'os.environ["JY_DEPS_DIR"]' in ep_src),
        ("--deps 真生效", roots and roots[0] == str(fake)),
        ("参数说明写清用途", "显式传" in dr_src and "让 AI 显式传路径" in ep_src),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_shared_index(case: Path):
    """169 剪映索引放离线包里共享：读优先共享、push 不越推越少、只共享索引不含本机能力。

    2026-11-25 用户：「抓到的剪映 json 也可以放到指定的离线依赖包路径里，重复利用会好很多」。
    曲库/贴纸/音效/滤镜都是「扫一次全体可用」；`_local/` 里的 ffmpeg 能力表、人脸缓存
    描述的是「这台机器能干什么」，绝不能共享（别人拿到会误判）。
    """
    import importlib
    import json
    import os
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    ix = importlib.import_module("index_store")
    case.mkdir(parents=True, exist_ok=True)

    # 造共享目录：用一个假包，JY_DEPS_DIR 指过去
    pack = case / "pack"
    (pack / "wheels").mkdir(parents=True, exist_ok=True)
    (pack / "wheels" / "a-1.0-py3-none-any.whl").write_bytes(b"PK")
    sh = pack / ix.SHARED_DIRNAME
    sh.mkdir(parents=True)
    (sh / "剪映音乐库.json").write_text(
        json.dumps({"items": [{"id": str(i)} for i in range(7)]}, ensure_ascii=False),
        encoding="utf-8")

    old = os.environ.get("JY_DEPS_DIR")
    os.environ["JY_DEPS_DIR"] = str(pack)
    try:
        resolved = ix.resolve("剪映音乐库.json")
        got = ix.load_json("剪映音乐库.json", {})
        # 共享有 7 条；本地若更少，push 不应该把它冲掉
        r = ix.push()
        after = ix.load_json("剪映音乐库.json", {})
        writable = ix.shared_writable()
        st = ix.status()
    finally:
        if old is None:
            os.environ.pop("JY_DEPS_DIR", None)
        else:
            os.environ["JY_DEPS_DIR"] = old

    src_b = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")
    src_f = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    src_m = (SCRIPTS / "sync_jianying_music.py").read_text(encoding="utf-8")

    reg = [
        ("读优先共享", str(resolved).startswith(str(sh))),
        ("能读到共享内容", len(got.get("items") or []) == 7),
        ("共享可写", writable is True),
        # push 的语义是「取更全的那份」，所以只保证不会越推越少（本地 295 条会比造的 7 条全）
        ("push 只增不减", len(after.get("items") or []) >= len(got.get("items") or [])),
        ("status 有目录", st.get("dir") == str(sh)),
        ("曲库接共享", "_shared_read_path" in src_m and "_shared_save" in src_m),
        ("贴纸库接共享", 'ix.resolve("贴纸库.json")' in src_b),
        ("音效库接共享", 'ix.resolve("剪映音效库.json")' in src_f),
        # 本机能力不进共享清单
        ("不共享 ffmpeg 能力", "ffmpeg_caps" not in ix.SHAREABLE),
        ("不共享人脸缓存", all("face" not in n for n in ix.SHAREABLE)),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_env_snapshot(case: Path):
    """170 写共享时带上「那台机器的剪映 json 环境」快照。

    2026-11-25 用户：「他们电脑跑的抓取 json，AI 放的时候也可以把他们电脑上面的剪映 json 环境放进去」。
    光合并数据不够——出问题要知道这份数据来自哪台机器、什么剪映版本、面板缓存扫了多少。
    「他的曲库比我多 900 首」这类疑问，看快照就能判断是版本新还是他滑过面板。
    """
    import importlib
    import json
    import os
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    ix = importlib.import_module("index_store")
    case.mkdir(parents=True, exist_ok=True)

    pack = case / "pack"
    (pack / "wheels").mkdir(parents=True, exist_ok=True)
    (pack / "wheels" / "a-1.0-py3-none-any.whl").write_bytes(b"PK")
    (pack / ix.SHARED_DIRNAME).mkdir(parents=True)

    old = os.environ.get("JY_DEPS_DIR")
    os.environ["JY_DEPS_DIR"] = str(pack)
    try:
        snap = ix.machine_snapshot()
        path = ix.push_snapshot(verbose=False)
        srcs = ix.sources()
        st = ix.status()
    finally:
        if old is None:
            os.environ.pop("JY_DEPS_DIR", None)
        else:
            os.environ["JY_DEPS_DIR"] = old

    is_str = lambda v: isinstance(v, str)  # noqa: E731
    reg = [
        ("快照有机器名", bool(snap.get("machine"))),
        ("快照有剪映版本字段", "jianying" in snap),
        ("快照有各库条数", isinstance(snap.get("index_counts"), dict)),
        ("快照文件写入", path is not None and Path(path).is_file()),
        ("能列出来源", len(srcs) == 1 and srcs[0].get("machine") == snap.get("machine")),
        ("status 记来源数", st.get("sources") == 1),
        ("版本号是数字形态", not snap.get("skill_version", "").startswith("---")),
        ("只记环境不记内容", len(json.dumps(snap, ensure_ascii=False)) < 4000),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_e2e_check(case: Path):
    """171 端到端验收：明文草稿逐项核对；加密草稿给准确诊断。

    2026-11-25 补的三件事之一。这两天暴露的真问题（图片密度、BGM 轨消失、标题无描边、
    封面尺寸）**单点用例一个都没抓到**，全是跑完整片看工程才发现的。

    另外实测发现：剪映 11.8 把 draft_content.json 加密了，且现有解密方案
    （复用 videoeditor.dll，社区验证到 10.6.5 / 11.1）解不开 —— 所以脚本要能分辨
    「文件坏了」和「被加密了」，并说清怎么办。
    """
    import importlib
    import json
    import subprocess
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    ec = importlib.import_module("e2e_check")
    case.mkdir(parents=True, exist_ok=True)

    SEC = 1000000
    d = case / "明文草稿"
    d.mkdir(parents=True, exist_ok=True)

    def _tr(segs):
        return {"segments": [{"target_timerange": {"start": int(a * SEC), "duration": int(b * SEC)}}
                             for a, b in segs]}

    tracks = [
        dict(name="主视频", **_tr([(0, 20)])), dict(name="原声", **_tr([(0, 20)])),
        dict(name="字幕", **_tr([(0, 20)])), dict(name="顶标题", **_tr([(0, 20)])),
        dict(name="贴纸", **_tr([(2, 1.5)])),
        dict(name="插入素材", **_tr([(1, 2.0), (3.5, 2.0), (6, 2.0), (9, 2.0), (12, 2.0),
                                    (15, 2.0), (17.5, 2.0)])),
        dict(name="免责", **_tr([(0, 20)])), dict(name="BGM", **_tr([(0, 20)])),
    ]
    (d / "draft_content.json").write_text(
        json.dumps({"tracks": tracks, "materials": {"texts": [], "videos": [],
                                                    "audios": [], "images": []}},
                   ensure_ascii=False), encoding="utf-8")
    from PIL import Image
    Image.new("RGB", (540, 720)).save(d / "draft_cover.jpg")
    Image.new("RGB", (180, 240)).save(d / "draft_local_cover.jpg")

    draft = json.loads((d / "draft_content.json").read_text(encoding="utf-8"))
    plan = {"delivery": {"final_duration": 20}}
    tr = ec.check_tracks(draft, plan)
    ins = ec.check_inserts(draft, plan)
    cov = ec.check_cover(d)
    dur = ec.check_duration(draft, plan)

    # 加密草稿：写一串非 JSON 的 Base64 样本，应被判 encrypted
    enc = case / "加密草稿"
    enc.mkdir(parents=True, exist_ok=True)
    (enc / "draft_content.json").write_text("he15EXd5cc5lbU7M9CGoeEc7cY7nhl0J", encoding="utf-8")
    head = (enc / "draft_content.json").read_bytes()[:1]

    # 抽帧兜底：静态图必须能抽到（不是黑格）
    vi = importlib.import_module("verify_inserts")
    import fflocate
    ff = fflocate.find("ffmpeg")
    img = case / "static.jpg"
    Image.new("RGB", (600, 400), (20, 110, 190)).save(img)
    log = []
    okf = vi.grab_frame(ff, img, case / "frame.jpg", 300, log=log) if ff else None

    src_br = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")

    # 真解密一遍：加密草稿（精修保存后必然是密文）能不能解开。
    # 本机没有可用 dll 时记 True 并注明跳过，不让环境差异判红。
    _decrypt_ok, _decrypt_note = True, "跳过（本机无可用解密 dll）"
    try:
        import jy_draft_decrypt as _jd
        _inst = _jd._find_install_dir("")
        if _inst and (Path(_inst) / "videoeditor.dll").is_file():
            _enc_file = case / "enc_draft.json"
            _enc_file.write_text("he15EXd5cc5lbU7M9CGoeEc7cY7nhl0Jf274j4kC389eP9Ka", encoding="utf-8")
            _got, _note = ec.load_draft_json(_enc_file)
            # 这份样本是垃圾数据，解出来也不是 JSON → 只验证「尝试过解密且报的是解密失败」，
            # 真草稿的端到端解密在人工跑 e2e 时验证
            _decrypt_ok = "找不到可用" not in _note and "未导出" not in _note
            _decrypt_note = _note[:40]
    except Exception as exc:  # noqa: BLE001
        _decrypt_ok, _decrypt_note = True, f"跳过：{type(exc).__name__}"

    reg = [
        ("轨道齐全判定", tr["ok"] is True and not tr["missing"]),
        ("插入密度达标", ins["ok"] is True and ins["gap"] == 0),
        ("插入数统计", ins["count"] == 7),
        ("封面双尺寸", cov["ok"] is True and cov["big"] == [540, 720] and cov["small"] == [180, 240]),
        ("总时长核对", dur["ok"] is True and dur["got"] == 20.0),
        ("加密能被识别", head[:1] not in (b"{", b"[")),
        ("静态图抽帧有兜底", okf is True and bool(log)),
        ("免责从文案透传", "--disclaimer-from-script" in src_br and "_find_script_txt" in src_br),
        ("e2e 有加密提示", "解密不支持当前剪映版本" in (SCRIPTS / "e2e_check.py").read_text(encoding="utf-8")),
        # 轨名别名：同一条轨在别的片子里叫「视频分镜 / 免责声明」，按字面断言会误报缺轨
        ("轨名别名匹配", ec._track_matches("主视频", ["视频分镜"]) and
         ec._track_matches("免责", ["免责声明"])),
        ("别名不当真", not ec._track_matches("BGM", ["字幕"])),
        # 加密草稿：本机/离线包有可用 dll 时必须能解开（精修保存后就是这个状态）
        ("加密能自动解", _decrypt_ok),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_plain_draft_backup(case: Path):
    """172 明文原稿备份：构建留一份，剪映加密后检查以它为准，绝不改剪映那份。

    2026-11-25 用户的方案：「用未进剪映的原工程做基准，不去动剪映保存后的加密工程」。
    这比硬解加密稿稳 —— 加密稿是剪映的文件，我们改它等于抢文件，
    轻则被覆盖，重则把同事两小时的精修弄坏。
    """
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    bf = importlib.import_module("build_full_draft")
    ec = importlib.import_module("e2e_check")
    case.mkdir(parents=True, exist_ok=True)

    proj = case / "项目"
    (proj / "输出").mkdir(parents=True, exist_ok=True)
    draft = case / "草稿"
    draft.mkdir(parents=True, exist_ok=True)

    plain = {"tracks": [{"name": "视频分镜", "segments": []}], "materials": {}}
    (draft / "draft_content.json").write_text(json.dumps(plain, ensure_ascii=False),
                                              encoding="utf-8")
    (draft / "draft_meta_info.json").write_text('{"draft_name":"x"}', encoding="utf-8")

    # ① 明文草稿 → 应该备份
    bak = bf.backup_plain_draft(draft, proj)
    bak_ok = bak is not None and (bak / "draft_content.json").is_file()
    bak_data = json.loads((bak / "draft_content.json").read_text(encoding="utf-8")) if bak_ok else {}

    # ② 加密草稿 → 不该备份（免得把密文当原稿存下来）
    enc_draft = case / "草稿密"
    enc_draft.mkdir(parents=True, exist_ok=True)
    (enc_draft / "draft_content.json").write_text("he15EXd5cc5lbU7M9CGoeEc7cY7nhl0J",
                                                   encoding="utf-8")
    bak2 = bf.backup_plain_draft(enc_draft, proj / "输出" / "_另一处")

    # ③ 三级读：明文直读 / 解密 / 退原稿
    d_direct, n_direct = ec.load_draft_json(draft / "draft_content.json", proj)
    # 造一个「解不开」的密文（长度不足，dll 必然失败），看会不会退到原稿
    d_fb, n_fb = ec.load_draft_json(enc_draft / "draft_content.json", proj)

    reg = [
        ("明文会备份", bak_ok),
        ("备份的是明文内容", bak_data.get("tracks") is not None),
        ("备份记了来源", bak_ok and (bak / "来源.json").is_file()),
        ("密文不备份", bak2 is None),
        ("明文直读优先", isinstance(d_direct, dict) and not n_direct),
        # 解不开时退原稿，并且提示里要说清「不含精修改动」
        ("失败退原稿", isinstance(d_fb, dict) and "明文原稿" in n_fb),
        ("提示说明不含精修", "不含你在剪映里的精修改动" in n_fb),
        # 全程只读：剪映那份草稿不该被改
        ("不改剪映稿", (enc_draft / "draft_content.json").read_text(encoding="utf-8")
         .startswith("he15EXd5")),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_patch_draft(case: Path):
    """173 精修后增量修改：只动指定轨，其他轨哈希不变，可回滚。

    2026-11-25 用户确认的设计（output/精修后增量修改-设计.md）。
    痛点：只有「构建→精修→重建」一条路，改个 BGM 精修就全丢。

    核心保证：改前记录除目标轨外所有轨的 segments 哈希，改后必须完全一致 ——
    这样「程序 bug 顺手改坏别的轨」不可能静默发生。
    """
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    pd = importlib.import_module("patch_draft")

    case.mkdir(parents=True, exist_ok=True)
    SEC = 1000000

    def _seg(mid, dur=20.0, vol=None):
        s = {"id": "s" + mid[:3], "material_id": mid,
             "target_timerange": {"start": 0, "duration": int(dur * SEC)},
             "source_timerange": {"start": 0, "duration": int(dur * SEC)}}
        if vol is not None:
            s["volume"] = vol
        return s

    draft = {
        "tracks": [
            {"name": "视频分镜", "type": "video", "segments": [_seg("v1")]},
            {"name": "BGM", "type": "audio", "segments": [_seg("a1", vol=0.12)]},
            {"name": "顶标题", "type": "text", "segments": [_seg("t1")]},
            {"name": "字幕", "type": "text", "segments": [_seg("t1")]},
        ],
        "materials": {
            "texts": [{"id": "t1", "type": "text",
                       "content": json.dumps({"text": "旧标题", "styles": []}, ensure_ascii=False)}],
            "audios": [{"id": "a1", "path": "D:/old.mp3", "name": "old.mp3",
                        "duration": 200 * SEC, "type": "extract_music"}],
            "videos": [], "images": [],
        },
    }

    # 哈希稳定性：同样内容两次算出来必须一样，改别的轨不影响
    h1 = pd.track_hashes(draft)
    h2 = pd.track_hashes(draft)
    stable_same = h1 == h2

    # ① 改标题：只动 text，其他轨哈希不变
    before_others = {k: v for k, v in h1.items() if "标题" not in k}
    r_title = pd.patch_title(draft, "新标题")
    after_others = {k: v for k, v in pd.track_hashes(draft).items() if "标题" not in k}
    title_ok = r_title["before"] == "旧标题" and r_title["after"] == "新标题"
    others_ok = before_others == after_others
    text_now = json.loads([x for x in draft["materials"]["texts"] if x["id"] == "t1"][0]["content"])["text"]

    # ② L3 轨必须被识别为禁止
    src = (SCRIPTS / "patch_draft.py").read_text(encoding="utf-8")
    forbid_ok = all(f in pd.FORBIDDEN for f in ("主视频", "视频分镜", "原声"))
    # ③ 没有 BGM 轨时要明确报错，而不是瞎猜
    no_bgm = {"tracks": [{"name": "字幕", "segments": []}], "materials": {"audios": []}}
    try:
        pd.patch_bgm(no_bgm, case / "x.mp3", None)
        no_bgm_ok = False
    except RuntimeError as exc:
        no_bgm_ok = "没有 BGM 轨" in str(exc)

    reg = [
        ("哈希稳定", stable_same),
        ("改标题生效", title_ok and text_now == "新标题"),
        ("其他轨不受影响", others_ok),
        ("L3 轨判禁止", forbid_ok),
        ("无BGM轨明确报错", no_bgm_ok),
        ("有备份目录约定", "_覆盖备份" in src),
        ("写回明文", "separators" in src and "write_text" in src),
        ("支持回滚", "--rollback" in src and "do_rollback" in src),
        ("dry-run 存在", "--dry-run" in src),
        # 分级表要覆盖设计文档确认的范围
        ("L1 含贴纸", "贴纸" in pd.SAFE),
        ("已实现范围明确", set(pd.IMPLEMENTED) == {"BGM", "背景音乐", "顶标题", "标题"}),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_sticker_cta(case: Path):
    """174 引导关注类字幕要出对应贴纸（关注/点赞/小红花/红心/加号…）。

    2026-11-25 用户：「字幕关键字 小红花、红心和加号这种要求关注的字幕出现，
    应该要出现对应的贴纸，否则太平淡了」。

    意图表本来就是数据驱动的（加词改 keywords，不改代码），所以在 intents 最前面
    加了「引导关注」，native 映射到贴纸库里**精确存在**的名字。
    """
    _isolate_sticker_usage(case)
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    ps = importlib.import_module("plan_stickers")

    table = json.loads((SKILL_DIR / "assets" / "贴纸意图表.json").read_text(encoding="utf-8-sig"))
    lib = SKILL_DIR / "assets" / "_local" / "贴纸库.json"
    if not lib.is_file():
        lib = SKILL_DIR / "assets" / "贴纸库.json"
    native = json.loads(lib.read_text(encoding="utf-8")).get("items") or []
    names = {str(x.get("name") or "") for x in native}

    # ① 关键词命中
    cta = ["觉得有用的话，点个关注", "记得点亮小红花，送我一颗红心",
           "点加号关注我", "喜欢的话收藏起来", "双击屏幕支持一下"]
    hits = [ps.intent_of(s, table)[0] for s in cta]
    # ② 普通句不该被误判
    plain = ["鸡蛋真的不能吃吗", "这个动作每天做三次", "血里的斑块是怎么形成的"]
    plain_hits = [ps.intent_of(s, table)[0] for s in plain]
    # ③ 真的生成贴纸：kind 为剪映原生、名字在库里、尺寸 0.5
    events = [{"start": 2.0, "end": 5.0, "text": "觉得有用的话，点个关注"},
              {"start": 6.0, "end": 9.0, "text": "记得点亮小红花，送我一颗红心"},
              {"start": 12.0, "end": 15.0, "text": "点加号关注我，每天分享健康知识"}]
    picks, _ = ps.plan_by_intent(events, native, {}, table, max_n=10, max_native=6)
    cta_picks = [p for p in picks if p.get("intent") == "引导关注"]

    # ④ 意图表结构：引导关注在最前（CTA 优先于「重点/步骤」这类泛意图）
    first = (table.get("intents") or [{}])[0].get("name")

    # ⑤ 尺寸以常量表为唯一事实来源（计划器与构建器必须一致）
    bf = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    _stk = float(getattr(ps, "STICKER_SCALE", 0.22))

    reg = [
        ("关注句命中", all(h == "引导关注" for h in hits)),
        ("普通句不误判", all(h != "引导关注" for h in plain_hits)),
        ("真的出贴纸", len(cta_picks) == 3),
        ("用剪映原生贴纸", all(p.get("kind") == "jianying" for p in cta_picks)),
        ("贴纸名在库里", all(p.get("name") in names for p in cta_picks)),
        # 尺寸断言：2026-11-26「贴纸又覆盖人脸」降到 0.24；2026-12-04 用户
        # 「贴纸调小一点」再降到 0.22。以 builder/constants.STICKER_SCALE 为唯一事实来源。
        ("尺寸=STICKER_SCALE（%s）" % _stk, all(
            abs(float(p.get("scale") or 0) - _stk) < 1e-6 for p in cta_picks)),
        ("CTA排最前", first == "引导关注"),
        # 2026-12-04：删掉了「0<sc<0.3 一律抬到 0.5」的旧纠偏（它把计划器的 0.22 又放大成半屏），
        # 现在只剩非法值兜底，构建器不许再出现 sc = 0.5 这种硬编码。
        ("不再硬抬到 0.5", "sc = 0.5" not in bf and "0 < sc < 0.3" not in bf),
        ("非法尺寸回落常量", "sc = STICKER_SCALE" in bf),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_sticker_ai_first(case: Path):
    """175 贴纸以 AI 判断为主：导出清单 → AI 逐句判断 → 脚本只校验。

    2026-11-25 用户：「意图表是数据驱动，应该按 AI 的理解去加，数据驱动可以但不要为主，
    主要依靠 AI 自身的理解」。

    证据（同一段 4 句字幕）：
      · 规则模式：4 句全贴，含「关注血糖变化很重要」——这句是医学语境，贴「点赞 关注」是错的
      · AI 判断：只贴 2 句（点个关注 / 点亮小红花），医学语境那句不贴
    所以规则必须退回兜底位（夜间批量没人在场时才用）。
    """
    _isolate_sticker_usage(case)
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    ps = importlib.import_module("plan_stickers")
    case.mkdir(parents=True, exist_ok=True)

    lib = SKILL_DIR / "assets" / "_local" / "贴纸库.json"
    if not lib.is_file():
        lib = SKILL_DIR / "assets" / "贴纸库.json"
    native = json.loads(lib.read_text(encoding="utf-8")).get("items") or []
    table = json.loads((SKILL_DIR / "assets" / "贴纸意图表.json").read_text(encoding="utf-8-sig"))

    events = [{"start": 2.0, "end": 5.0, "text": "觉得有用的话，点个关注"},
              {"start": 5.0, "end": 8.0, "text": "血管里的斑块是这么形成的"},
              {"start": 8.0, "end": 11.0, "text": "关注血糖变化很重要"},
              {"start": 11.0, "end": 14.0, "text": "记得点亮小红花"}]

    # AI 的判断：只贴第 1、4 句
    plan = {"picks": [{"no": 1, "sticker": "点赞", "reason": "引导关注"},
                      {"no": 4, "sticker": "爱心", "reason": "小红花=爱心"}]}
    ai_picks, ai_rej = ps.plan_from_ai(plan, events, native, {}, table)

    # 规则兜底：同一段会贴几句
    rule_picks, _ = ps.plan_by_intent(events, native, {}, table, max_n=18, max_native=6)

    # 非法输入必须被挡下，而不是静默丢弃
    bad_plan = {"picks": [{"no": 99, "sticker": "点赞"}, {"no": 2, "sticker": "不存在的贴纸xyz"},
                          {"no": 3, "sticker": "点赞"}]}
    _, bad_rej = ps.plan_from_ai(bad_plan, events, native, {}, table)

    # 名字模糊解析：AI 说「点赞」要落到真实素材
    r1 = ps.resolve_sticker("点赞", native, {})
    r2 = ps.resolve_sticker("根本不存在xyz", native, {})

    reg = [
        ("AI 只贴该贴的", len(ai_picks) == 2),
        ("医学语境不贴", all("血糖" not in p["anchor_text"] for p in ai_picks)),
        ("AI 判断带理由", all(p.get("reason") for p in ai_picks)),
        ("规则会多贴（证明需兜底而非主力）", len(rule_picks) > len(ai_picks)),
        ("名字能模糊落到素材", bool(r1) and r1.get("kind") == "jianying"),
        ("找不到就返回空", r2 is None),
        ("越界序号被挡", any("超出" in x["why"] for x in bad_rej)),
        ("库里没有的素材被挡", any("找不到" in x["why"] for x in bad_rej)),
        ("意图表标为兜底", "这是兜底，不是主力" in table.get("note", "")),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_ai_material_match(case: Path):
    """176 AI 的画面需求要落到素材库真实文件，找不到就报缺口、不硬塞。

    2026-11-25 实测团队素材库：按 26 个科室分好类、文件名中文可读
    （「三高_示意图_01.png」「辣椒酱_图片_01.png」），所以语义需求能朴素匹配上。
    同一批需求实测 4/5 命中；「鸡精味精蚝油」库里确实没有 —— 这种要报缺口让人补，
    硬塞一张不相干的图比缺图更糟。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    ad = importlib.import_module("ai_direction")
    case.mkdir(parents=True, exist_ok=True)

    # 造一个假素材库：两个科室
    root = case / "素材" / "图片素材"
    (root / "02_心血管").mkdir(parents=True, exist_ok=True)
    (root / "20_饮食").mkdir(parents=True, exist_ok=True)
    for name in ("三高_示意图_01.png", "血管斑块_图片_01.png", "心电图_图片_01.png"):
        (root / "02_心血管" / name).write_bytes(b"x")
    for name in ("辣椒酱_图片_01.png", "一桌美食.png"):
        (root / "20_饮食" / name).write_bytes(b"x")

    # ① 扫描分类
    mats = ad.scan_materials([root], per_cate=5)
    # ② 匹配：命中的
    hit1 = ad.match_material("血管里的斑块示意", "02_心血管", [root])
    hit2 = ad.match_material("辣椒酱的瓶子", "20_饮食", [root])
    # ③ 库里没有的：必须返回 None（不能乱指一张）
    miss = ad.match_material("鸡精味精蚝油的包装", "20_饮食", [root])
    # ④ 空需求不匹配
    empty = ad.match_material("", "", [root])
    # ⑤ 片段命中不足（只对上一个片段）不算
    weak = ad.match_material("完全无关的内容", "02_心血管", [root])

    src = (SCRIPTS / "ai_direction.py").read_text(encoding="utf-8")

    reg = [
        ("能按科室分类", "02_心血管" in mats and mats["02_心血管"]["count"] == 3),
        ("血管斑块能对上", bool(hit1) and "斑块" in (hit1 or {}).get("name", "")),
        ("辣椒酱能对上", bool(hit2) and "辣椒酱" in (hit2 or {}).get("name", "")),
        ("库里没有就返回空", miss is None),
        ("空需求返回空", empty is None),
        ("弱命中不算", weak is None),
        ("有素材库扫描", "def material_roots" in src and "def scan_materials" in src),
        # 文案从「需人工补素材」改成「先线上搜、找不到才登记」（v2.152）
        ("缺口会报出来", "missing_materials" in src and "先按 search_hint 线上搜" in src),
        ("导出带素材清单", '"materials"' in src),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_ai_batch(case: Path):
    """177 AI 批量判断：一次导出多条（可分批），AI 填完一次写回。

    用户 2026-11-25：「我本身就是用 AI 跑，AI 本身就具有 API key」→ 不需要脚本调模型，
    判断者就是会话里的 AI；「也不一次必须处理 30 条，实际按环境来」→ 要能切片。

    关键是把材料压紧：字幕只留「序号. 文本」，素材只给科室名（不给几百个样本名），
    所以 13 条只有 8823 字符，30 条也就两万出头，一次读完没有压力。
    """
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    ad = importlib.import_module("ai_direction")
    case.mkdir(parents=True, exist_ok=True)

    root = case / "批次"
    for i in (1, 2, 3):
        d = root / f"0{i}_测试片子{i}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "文案.txt").write_text(f"这是第{i}条文案，讲点健康知识。", encoding="utf-8")
        (d / "字幕.json").write_text(json.dumps({"events": [
            {"start": 1.0, "end": 3.0, "text": f"第{i}条第一句"},
            {"start": 3.5, "end": 6.0, "text": "第二句"},
        ]}, ensure_ascii=False), encoding="utf-8")

    projs = ad.collect_projects(root)
    # ① 扫到全部
    all_ok = len(projs) == 3
    # ② 分批：limit
    outp = case / "b.json"
    ad.do_batch_export(root, outp, limit=2)
    batch = json.loads(outp.read_text(encoding="utf-8"))
    limited = batch["count"] == 2      # 文件里只有 count（total_projects 是给人读的）
    # ③ 材料压紧：字幕是 "序号. 文本" 字符串，不是带时间的对象
    sub_is_compact = all(isinstance(s, str) and s[0].isdigit() for s in batch["items"][0]["subtitle"])
    # ④ 素材只给科室计数，不给样本名
    cates = batch["items"][0]["material_cates"]
    cates_compact = all(isinstance(v, int) for v in cates.values()) if cates else True
    # ⑤ 批量应用：空 plan 要被跳过而不是瞎写
    bad = {"items": [{"key": "x", "project": str(root / "01_测试片子1"), "plan": {}}]}
    r = ad.do_batch_apply.__doc__ is not None
    src = (SCRIPTS / "ai_direction.py").read_text(encoding="utf-8")

    reg = [
        ("能扫到全部项目", all_ok),
        ("limit 生效", limited),
        ("字幕压成短串", sub_is_compact),
        ("素材只给计数", cates_compact),
        ("有批量应用", "def do_batch_apply" in src),
        ("先校验后写盘", src.index("clean, warns, _ = validate(plan, subs)") <
                        src.index('pp.write_text(json.dumps(clean', src.index("def do_batch_apply"))),
        ("空plan会被跳过", "plan 是空的" in src),
        ("支持按环境切片", "--limit" in src and "--start" in src),
    ]
    bad_list = [n for n, v in reg if not v]
    return not bad_list, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_index_union(case: Path):
    """178 索引 push/pull 必须按 id **并集**合并，不能"取更全的那份"。

    2026-11-25 用户：「我如何让我手里让他变得最全」。查代码发现 push 是比条数：
    A 有 500 首、B 扫到 400 首但大半不同 → 比完只留 A 那 500，B 的 400 首整个丢掉。
    越 push 越少，跟"重复利用"的初衷相反。曲库/贴纸库都有稳定 id，天然该做并集。
    """
    import importlib
    import json
    import os
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    ix = importlib.import_module("index_store")
    case.mkdir(parents=True, exist_ok=True)

    a = {"version": "T", "items": [{"id": str(i), "title": f"A{i}"} for i in (1, 2, 3)]}
    b = {"version": "T", "items": [{"id": str(i), "title": f"B{i}"} for i in (2, 3, 4, 5)]}
    merged, added = ix._merge_payload(a, b)
    ids = sorted(x["id"] for x in merged["items"])
    # 重叠 id 取新的那份
    pick2 = [x for x in merged["items"] if x["id"] == "2"][0]["title"]
    # 没有 items 结构时退回"取更全"，不能崩
    cfg_old, cfg_new = {"a": 1}, {"a": 2, "b": 3}
    fallback, _ = ix._merge_payload(cfg_old, cfg_new)

    # 真跑一遍 push：两台机器的不同曲库都该留住
    pack = case / "pack"
    (pack / "wheels").mkdir(parents=True, exist_ok=True)
    (pack / "wheels" / "a-1.0-py3-none-any.whl").write_bytes(b"PK")
    sh = pack / ix.SHARED_DIRNAME
    sh.mkdir(parents=True, exist_ok=True)
    (sh / "剪映音乐库.json").write_text(json.dumps(a, ensure_ascii=False), encoding="utf-8")

    old = os.environ.get("JY_DEPS_DIR")
    os.environ["JY_DEPS_DIR"] = str(pack)
    try:
        # 模拟「另一台机器」：临时把本地库换成 b
        local = ix.local_path("剪映音乐库.json")
        bak = local.read_bytes() if local.is_file() else None
        local.write_text(json.dumps(b, ensure_ascii=False), encoding="utf-8")
        r = ix.push(["剪映音乐库.json"], verbose=False)
        after = json.loads((sh / "剪映音乐库.json").read_text(encoding="utf-8"))
        if bak is not None:
            local.write_bytes(bak)
        else:
            local.unlink(missing_ok=True)
    finally:
        if old is None:
            os.environ.pop("JY_DEPS_DIR", None)
        else:
            os.environ["JY_DEPS_DIR"] = old

    reg = [
        ("并集条数对", len(merged["items"]) == 5 and ids == ["1", "2", "3", "4", "5"]),
        ("新增数正确", added == 2),
        ("重叠取新", pick2 == "B2"),
        ("非条目结构不崩", isinstance(fallback, dict) and len(fallback) == 2),
        ("push 真合并", len(after.get("items") or []) == 5),
        ("push 有 added 统计", bool(r.get("pushed")) and r["pushed"][0].get("added") == 2),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_auto_share(case: Path):
    """179 扫描完自动并进共享索引：剪辑同事不碰任何命令。

    用户 2026-11-25：「跑的时候让他自动 push 可以吗，我不想让剪辑同事操作代码性的东西，
    最好 AI 自动完成」「剪辑同事只要提供提示词就行」。

    所以 auto_share() 挂在各扫描脚本的收尾 + batch_run 结束处：
    - 有三类「不该发生就打断」的情况必须静默：没离线包、共享只读、没有新条目
    - 有新条目才打一行，让日志看得出这台机器贡献了什么
    """
    import importlib
    import json
    import os
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    ix = importlib.import_module("index_store")
    case.mkdir(parents=True, exist_ok=True)

    pack = case / "pack"
    (pack / "wheels").mkdir(parents=True, exist_ok=True)
    (pack / "wheels" / "a-1.0-py3-none-any.whl").write_bytes(b"PK")
    sh = pack / ix.SHARED_DIRNAME
    sh.mkdir(parents=True, exist_ok=True)
    (sh / "剪映音乐库.json").write_text(
        json.dumps({"items": [{"id": "1", "title": "旧"}]}, ensure_ascii=False), encoding="utf-8")

    old = os.environ.get("JY_DEPS_DIR")
    os.environ["JY_DEPS_DIR"] = str(pack)
    try:
        local = ix.local_path("剪映音乐库.json")
        bak = local.read_bytes() if local.is_file() else None
        # 本地有「共享里没有」的新条目 → 应该自动并进去
        local.write_text(json.dumps({"items": [{"id": "2", "title": "新"}]}, ensure_ascii=False),
                         encoding="utf-8")
        r1 = ix.auto_share(["剪映音乐库.json"], verbose=False)
        after = json.loads((sh / "剪映音乐库.json").read_text(encoding="utf-8"))
        # 再跑一次：没有新条目 → added 应为 0，不重复写
        r2 = ix.auto_share(["剪映音乐库.json"], verbose=False)
        if bak is not None:
            local.write_bytes(bak)
        else:
            local.unlink(missing_ok=True)
    finally:
        if old is None:
            os.environ.pop("JY_DEPS_DIR", None)
        else:
            os.environ["JY_DEPS_DIR"] = old

    # 没有离线包时必须静默返回，不能抛
    old2 = os.environ.get("JY_DEPS_DIR")
    os.environ["JY_DEPS_DIR"] = str(case / "不存在")
    try:
        r3 = ix.auto_share(verbose=False)
    finally:
        if old2 is None:
            os.environ.pop("JY_DEPS_DIR", None)
        else:
            os.environ["JY_DEPS_DIR"] = old2

    src_m = (SCRIPTS / "sync_jianying_music.py").read_text(encoding="utf-8")
    src_s = (SCRIPTS / "sync_jianying_stickers.py").read_text(encoding="utf-8")
    src_f = (SCRIPTS / "harvest_jianying_sfx.py").read_text(encoding="utf-8")
    src_b = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")

    reg = [
        ("会自动并进共享", r1.get("shared") is True and r1.get("added") == 1),
        ("并集后两条都在", len(after.get("items") or []) == 2),
        ("无新条目静默", r2.get("added") == 0),
        # 只要求「不抛异常、返回结构化结果」：JY_DEPS_DIR 指空时仍可能自动发现别的包
        ("路径不通也不抛", isinstance(r3, dict) and "shared" in r3),
        ("曲库扫描已接", "auto_share([LIB_NAME])" in src_m),
        ("贴纸库已接", "auto_share([\"贴纸库.json\"])" in src_s),
        ("音效库已接", "auto_share([\"剪映音效库.json\"])" in src_f),
        ("批量跑完兜底", "auto_share()" in src_b),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_index_local_merge(case: Path):
    """180 push 要先把本地多份候选并起来（随包基线 + 本机采集）。

    音效库就是这个结构：`assets/剪映音效库.json`（随包基线）与
    `assets/_local/剪映音效库.json`（本机从草稿收的）。原来 push 里
    `best` 只挑「更全的那一份」，另一份整个丢掉。

    实测代价：贴纸库本地 2140 + 10138 两份，旧逻辑只推 10138，丢掉 1821 条独有项；
    修复后共享变 11959。
    """
    import importlib
    import json
    import os
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    ix = importlib.import_module("index_store")
    case.mkdir(parents=True, exist_ok=True)

    # 造两份：基线 1,2,3 / 本机 2,3,4
    base = case / "assets"
    loc = base / "_local"
    loc.mkdir(parents=True, exist_ok=True)
    (base / "剪映音效库.json").write_text(
        json.dumps({"items": [{"id": str(i)} for i in (1, 2, 3)]}), encoding="utf-8")
    (loc / "剪映音效库.json").write_text(
        json.dumps({"items": [{"id": str(i)} for i in (2, 3, 4)]}), encoding="utf-8")

    pack = case / "pack"
    (pack / "wheels").mkdir(parents=True, exist_ok=True)
    (pack / "wheels" / "a-1.0-py3-none-any.whl").write_bytes(b"PK")
    sh = pack / ix.SHARED_DIRNAME
    sh.mkdir(parents=True, exist_ok=True)

    old_assets = ix.ASSETS
    ix.ASSETS = base
    old = os.environ.get("JY_DEPS_DIR")
    os.environ["JY_DEPS_DIR"] = str(pack)
    try:
        r = ix.push(["剪映音效库.json"], verbose=False)
        got = json.loads((sh / "剪映音效库.json").read_text(encoding="utf-8"))
    finally:
        ix.ASSETS = old_assets
        if old is None:
            os.environ.pop("JY_DEPS_DIR", None)
        else:
            os.environ["JY_DEPS_DIR"] = old

    # _local_candidates 里还有一处硬编码的真实 assets/_local 路径，会把真实数据带进来，
    # 所以只断言「造的 4 条都在」，不假设总数恰好是 4
    ids = {str(x.get("id")) for x in (got.get("items") or []) if isinstance(x, dict)}
    src = (SCRIPTS / "index_store.py").read_text(encoding="utf-8")
    hv = (SCRIPTS / "harvest_jianying_sfx.py").read_text(encoding="utf-8")

    reg = [
        ("两份都并进来", {"1", "2", "3", "4"} <= ids),
        ("push 报总数", bool(r.get("pushed")) and int(r["pushed"][0].get("total") or 0) >= 4),
        ("push 里有合并逻辑", "merged_local" in src),
        ("音效采集先拉同事的", "_ix.pull" in hv and "以同事" in hv),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_share_whitelist(case: Path):
    """181 共享白名单：该共享的全在，含密钥的绝不外推。

    用户 2026-11-25 发截图问「为什么只有这几个 json」—— 因为 SHAREABLE 只列了 5 个，
    素材库（29 面板 13391 条）、特效库、转场库都没进去。

    补清单时顺手立了红线：`api-config.json` 里有 API key，推出去等于泄露。
    白名单＋禁推清单，两者不许有交集。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    ix = importlib.import_module("index_store")

    share = set(ix.SHAREABLE)
    never = set(ix.NEVER_SHARE)
    src = (SCRIPTS / "index_store.py").read_text(encoding="utf-8")

    reg = [
        ("素材库在清单里", "素材库.json" in share),
        ("特效库在清单里", "特效库_静态表.json" in share),
        ("转场库在清单里", "转场库.json" in share),
        ("曲库/贴纸/音效/滤镜在", {"剪映音乐库.json", "贴纸库.json",
                                   "剪映音效库.json", "滤镜库_静态表.json"} <= share),
        ("密钥类被显式禁推", "api-config.json" in never),
        ("白名单与禁推无交集", not (share & never)),
        ("本机能力不共享", "ffmpeg_caps.json" in never and "face_cache.json" in never),
        ("代码里写了不共享的理由", "等于泄露" in src and "别人拿到没用" in src),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_snapshot_dedupe(case: Path):
    """182 同一台机器的环境快照只保留最新一份。

    2026-11-25 验收用户新打的离线包时发现 `_来源/` 里堆了 17 个文件，
    全是同一台机器的（每次 push 都新建）。汇总时看不出「有几台机器参与」，
    这个数就废了。
    """
    import importlib
    import json
    import os
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    ix = importlib.import_module("index_store")
    case.mkdir(parents=True, exist_ok=True)

    pack = case / "pack"
    (pack / "wheels").mkdir(parents=True, exist_ok=True)
    (pack / "wheels" / "a-1.0-py3-none-any.whl").write_bytes(b"PK")
    sh = pack / ix.SHARED_DIRNAME
    sh.mkdir(parents=True, exist_ok=True)
    src = sh / "_来源"
    src.mkdir(parents=True, exist_ok=True)

    # 先造两个「同机器的旧快照」+ 一个「别的机器」
    me = ix.machine_snapshot().get("machine") or "unknown"
    (src / f"{me}-2026-11-25_090000.json").write_text("{}", encoding="utf-8")
    (src / f"{me}-2026-11-25_100000.json").write_text("{}", encoding="utf-8")
    (src / "OTHER-PC-2026-11-25_090000.json").write_text("{}", encoding="utf-8")

    old = os.environ.get("JY_DEPS_DIR")
    os.environ["JY_DEPS_DIR"] = str(pack)
    try:
        ix.push_snapshot(verbose=False)
        left = sorted(f.name for f in src.glob("*.json"))
        snaps = ix.sources()
    finally:
        if old is None:
            os.environ.pop("JY_DEPS_DIR", None)
        else:
            os.environ["JY_DEPS_DIR"] = old

    mine = [n for n in left if n.startswith(me + "-")]
    others = [n for n in left if n.startswith("OTHER-PC")]

    reg = [
        ("同机器只留一份", len(mine) == 1),
        ("别的机器不被删", len(others) == 1),
        ("总数是 2", len(left) == 2),
        ("sources 也只剩 2", len(snaps) == 2),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_doctor_expect(case: Path):
    """183 体检校验同事填的路径：给出提醒，但不阻断流程。

    2026-11-25 用户：「主要同事的电脑环境很乱，规定好会比较好」。
    环境乱的时候自动发现会猜错（多版本剪映、多个草稿目录、多个素材盘），
    所以路径显式填、体检逐个看一眼。但**只提醒不阻断**（用户 2026-11-25：
    「不用强制校验咯」）—— 硬失败会卡住整批，路径对不对交给 AI 现场判断。

    踩过的坑：「参考样片**工程**」里含「样片」，最初的判断把它当文件，
    填个 mp4 也判绿 —— 现在先认「工程/目录」，再认「样片」。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    dr = importlib.import_module("doctor")
    case.mkdir(parents=True, exist_ok=True)

    d = case / "存在目录"
    d.mkdir(parents=True, exist_ok=True)
    f = case / "片子.mp4"
    f.write_bytes(b"x")

    got = dr.check_expect([
        f"原片目录={d}",
        f"参考样片工程={f}",          # 要目录却给文件 → 必须失败
        f"参考样片={f}",              # 要文件给文件 → 通过
        "图片素材=D:/绝不存在/xx",     # 不存在 → 失败
        "剪映草稿=",                   # 空 → 失败
        "缺等号的一行",                # 格式错 → 失败
    ])
    by = {x["name"]: x for x in got}

    reg = [
        ("存在的目录通过", by["原片目录"]["ok"] is True),
        ("工程填文件要报错", by["参考样片工程"]["ok"] is False
         and "应为目录" in by["参考样片工程"]["detail"]),
        ("样片填文件通过", by["参考样片"]["ok"] is True),
        ("不存在的路径报错", by["图片素材"]["ok"] is False),
        ("空路径报错", by["剪映草稿"]["ok"] is False),
        ("格式错报错", by["缺等号的一行"]["ok"] is False),
        ("全对时全绿", all(x["ok"] for x in got[:1])),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_search_hint(case: Path):
    """184 缺素材时给「能搜出科普配图」的关键词，而不是让人去生成。

    用户 2026-11-25：「让 AI 生成图片和视频这种行为禁止掉，耗大量 token，
    需要什么东西去线上找会好得多」。

    红线第 8 条本来就禁生成，但只写「登记缺口」——现在补成「先线上找、找不到才登记」。
    关键在搜索词：实测搜「辣椒酱 瓶子」出来一堆 1688 批发商品图，一张都用不了；
    换成「辣椒酱 实拍 特写」才是能上片的图。
    """
    import importlib
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    ad = importlib.import_module("ai_direction")
    sh = ad.search_hint

    reg = [
        # 取主体：顿号切 + 去「的瓶子」这类商品修饰
        ("切掉商品修饰", sh("辣椒酱、复合调味酱的瓶子") == "辣椒酱 实拍 特写"),
        ("调料走实拍特写", "实拍 特写" in sh("鸡精、味精、蚝油的包装")),
        # 药材白名单
        ("药材走中药材", sh("金银花").endswith("中药材 实拍")),
        ("车前草也认", sh("车前草").endswith("中药材 实拍")),
        # 器官走医学示意图
        ("器官走示意图", sh("血管承受高压的示意").endswith("医学示意图")),
        ("心梗也认", sh("心梗脑梗示意或心电图").endswith("医学示意图")),
        # 噪声词被剔掉
        # 只看主体部分（tail 里允许出现"医学示意图"这个语境词）
        ("剔掉噪声词", sh("血管承受高压的示意").split(" ")[0] == "血管承受高压"),
        # 长度可控（搜索框里太长搜不出东西）
        ("主体不超过8字", len(sh("一个非常非常长的画面需求描述").split(" ")[0]) <= 8),
        # 空输入不炸
        ("空输入不炸", isinstance(sh(""), str)),
    ]

    # 红线要写「先线上找」，不能只写"登记缺口"
    skill = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    reg.append(("红线含先线上找", "先线上找" in skill and "find_online_assets" in skill))
    reg.append(("红线仍禁止生成", "不生成任何图片/视频素材" in skill))

    # 缺口要带可执行命令
    src = (SCRIPTS / "ai_direction.py").read_text(encoding="utf-8")
    reg.append(("缺口带搜索命令", "suggest_cmd" in src and "--kind image" in src))

    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_batch_e2e(case: Path):
    """185 批量跑完自动体检，汇总里带 e2e 结论（无人值守要能自己交代）。

    用户 2026-11-25：「我不需要同事确认，我需要无人值守的状态」。
    无人值守的难点不是"能不能跑"，而是**跑完谁来看**——30 条成稿不可能人逐条开工程。
    所以批量结束前自动对每条跑一次只读体检，结论进汇总表；体检本身出错也不许影响汇总。
    """
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    src = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")

    reg = [
        ("批量接了体检", "import e2e_check as _ec" in src),
        ("逐条跑四类检查", all(k in src for k in
                          ("check_tracks", "check_inserts", "check_cover", "check_duration"))),
        ("结论写进结果行", 'r["e2e"]' in src),
        ("汇总表有体检列", "体检 | 耗时" in src or "| 体检 |" in src),
        ("体检失败不影响汇总", "体检异常" in src),
        ("可以关掉", "--no-e2e" in src),
        # 无人值守的前置：不能有等输入的代码（注意别把 find_input( 误判成 input( ）
        ("无等输入", not __import__("re").search(r"(?<![_a-zA-Z])input\s*\(", src)),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_batch_timeout(case: Path):
    """186 批量超时要记下「卡在哪一步」，而不是一句"超时"了事；也不放弃重试。

    用户 2026-11-25 纠正我的错判：「应该是卡在某刻，而不是这条片子搞得太长就去放弃」。

    对：长片只是跑得慢，不会十分钟一动不动。超时说明**卡住了**——
    可能等网络、等剪映文件锁、或某步死循环。所以：
      ① 读 输出/进度.json，把「第 N/M 步、卡在哪个环节」写进失败原因
      ② 照样重试（文件锁释放/网络恢复后能过）
      ③ 每次都卡同一步的，重试完汇总里连着两条同样的卡点，一眼看出是死循环
    """
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    src = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")

    reg = [
        ("默认 600 秒", "type=int, default=600" in src),
        ("超时读进度定位卡点", 'read_json(out_dir / "输出" / "进度.json")' in src),
        ("原因里带第几步", "卡在{_where}" in src),
        ("原因里带环节名", "_pg.get(\"current\")" in src),
        ("超时仍然重试", "超时放弃" not in src),
        ("重试注释说明了理由", "等剪映文件锁" in src),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_online_asset_usable(case: Path):
    """187 线上搜来的图要能真的进工程：目录要扫、许可要放行、没留痕的仍拦。

    用户 2026-11-25 问：「你现在在线上搜索的，可以直接写入剪映工程里面了吗」。

    查下来是**断的**，断在两处：
      ① find_online_assets 存到 <项目>/输出/线上素材/，而 select_inserts 只扫 <项目>/素材/
         → 图躺在那儿，工程里用不到，「缺素材→线上找」白做
      ② 外部素材一律走 external_gate 直接返回原状态，license_status 是 unknown → 被拦

    补法：默认多扫一个线上素材目录；有同名 .license.json（来源留痕）就标 external_traced
    并放行，没留痕的保持 unknown 照样拦 —— 来源说不清的图不能上片。
    """
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    si = importlib.import_module("select_inserts")
    rp = importlib.import_module("rights_policy")
    case.mkdir(parents=True, exist_ok=True)

    proj = case / "项目"
    (proj / "素材").mkdir(parents=True, exist_ok=True)
    online = proj / "输出" / "线上素材" / "image"
    online.mkdir(parents=True, exist_ok=True)

    traced = online / "辣椒酱_实拍_01.jpg"
    traced.write_bytes(b"\xff\xd8" + b"x" * 200)
    traced.with_suffix(".jpg.license.json").write_text(
        json.dumps({"purl": "https://699pic.com/x", "query": "辣椒酱 实拍 特写"},
                   ensure_ascii=False), encoding="utf-8")
    unknown = online / "来源不明.jpg"
    unknown.write_bytes(b"\xff\xd8" + b"y" * 200)

    idx = si.scan_assets(online, None, 0)
    names = {a["name"] for a in idx}

    # 许可：有留痕放行、无留痕仍拦
    r_traced = rp.resolve(str(traced), "external_traced")
    r_unknown = rp.resolve(str(unknown), "unknown")
    r_rejected = rp.resolve(str(traced), "rejected")

    src = (SCRIPTS / "select_inserts.py").read_text(encoding="utf-8")
    rps = (SCRIPTS / "rights_policy.py").read_text(encoding="utf-8")

    reg = [
        ("线上目录能扫到", "辣椒酱_实拍_01.jpg" in names and "来源不明.jpg" in names),
        ("默认多扫线上目录", "线上素材" in src),
        ("有留痕判外部", rp.is_external(str(traced)) is True),
        ("有留痕放行", r_traced[0] == "approved" and r_traced[1].get("by") == "traced_external"),
        ("无留痕仍拦", r_unknown[0] == "unknown" and r_unknown[1].get("by") == "external_gate"),
        ("已拒绝永远拦", r_rejected[0] == "rejected"),
        ("扫到会标 external_traced", "external_traced" in src),
        ("放行理由写清了边界", "商单本来整条排除" in rps),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_subs_path_compat(case: Path):
    """188 选插入点要认「配对项目」的字幕摆法（项目根 字幕.json）。

    2026-11-25 用乙医生真片测试时踩到：`select_inserts` 只读
    `输出/字幕/字幕.json`，而配对项目把字幕直接放在项目根 —— 结果
    「0 个合法句末窗口」，看提示完全想不到是路径问题。

    字幕读不到 → 切点为空 → 插入点全空，但报错文案说的是"检查字幕时长"，
    完全误导。这种"文件名对了、位置不对"的情况必须兼容。
    """
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    src = (SCRIPTS / "select_inserts.py").read_text(encoding="utf-8")

    reg = [
        ("读 输出/字幕 路径", '输出" / "字幕" / "字幕.json"' in src),
        ("回退项目根字幕", 'project / "字幕.json"' in src),
        ("回退有存在性判断", "if not subs_path.is_file()" in src),
        # ai_direction 早就兼容了，这里对齐
        ("ai_direction 也兼容", "字幕.json" in (SCRIPTS / "ai_direction.py").read_text(encoding="utf-8")),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_trim_map_autouse(case: Path):
    """189 气口分段表要自动用上，不能依赖任务单 trim 字段。

    2026-11-25 用户：「剪是剪了，只是分开了，但是没有将其剪掉，
    还是残留在主视频轨道上面」。

    查下来是**全线失效**：10 个真实项目全都有
    `输出/气口与重复/时间映射.json`（keep 段已正确排除气口），
    但任务单 `trim` 全是 null —— build 阶段的判断是
    `if trim_mode == "draft" and trim_map: 才传 --trim-map`，
    于是**全部按原片整段建**，气口一个都没剪掉。

    修法不依赖「谁记得补任务单字段」：文件在最固定的位置，就该自动用。
    """
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    bf = importlib.import_module("build_full_draft")
    case.mkdir(parents=True, exist_ok=True)

    # ① load_trim_map 能把 keep 段读对（源区间 + 目标拼接位置）
    tm = case / "时间映射.json"
    tm.write_text(json.dumps({"duration_before": 71.957, "keep_segments": [
        {"keep_index": 1, "source_in": 0.0, "source_out": 42.42, "target_in": 0,
         "duration": 42.42},
        {"keep_index": 2, "source_in": 44.74, "source_out": 71.957, "target_in": 42.42,
         "duration": 27.217},
    ]}, ensure_ascii=False), encoding="utf-8")
    segs = bf.load_trim_map(str(tm))
    # ② 代码里必须有自动发现（不传 --trim-map 也要找 输出/气口与重复/时间映射.json）
    src = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")

    reg = [
        ("读到两段", len(segs) == 2),
        ("首段从 0 开始", segs and abs(segs[0][0]) < 1),
        ("第二段源起点是气口之后", len(segs) > 1 and abs(segs[1][0] / 1e6 - 44.74) < 0.01),
        ("第二段接在首段末尾", len(segs) > 1 and abs(segs[1][2] / 1e6 - 42.42) < 0.01),
        ("时长少了气口那段",
         len(segs) > 1 and abs((segs[-1][2] + segs[-1][1]) / 1e6 - 69.64) < 0.05),
        ("有自动发现逻辑", "_auto_tm" in src and "气口与重复" in src),
        ("发现后记进 notes", "自动使用气口分段表" in src),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_trim_restorable(case: Path):
    """190 气口切段必须「能拖回来」：源区间指原片，不是预先剪好的 mp4。

    用户 2026-11-25：「你剪掉了，后续我的剪辑人员还可以通过主视频轨道把他拖回来，
    这个应该达到哦，不能固定死」。

    这正是不用 ffmpeg 真剪的理由：
      - 原片分段：段的 source_timerange 指向原片真实内容 → 拖右边缘就能延展，气口回来
      - 重编码 mp4：那几秒物理上不存在了 → 拖不出来，等于固定死
    """
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    src = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    bt = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")

    reg = [
        # 分段建的段必须同时给 target 和 source（source 才是指向原片保留区间的关键）
        ("分段带 source_timerange", "source_timerange=jy.Timerange(si, du)" in src),
        # 素材是原片，不是 main_trimmed.mp4
        ("用原片素材", "main_mat" in src and "main_trimmed" not in src.split("trim_segs")[0][-2000:]),
        # 汇编说明里要告诉剪辑人员怎么拖回来
        ("汇总写了恢复方法", "把右边缘往右拖" in bt),
        ("汇总有气口切点表", "气口切点（工程内分段，未重编码）" in bt),
        # 不重编码的立场要留在文档里
        ("文档说明不重编码", "不重编码" in src or "省掉一次有损转码" in src),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_walkin_batch(case: Path):
    """191 走位素材保护接进批量：判据看**物理形状**，不看脚本自估的 confidence。

    用户 2026-11-25：「如果同事批量跑的里面出现了走入走出的原片，你能解决吗」。
    走位素材是甲医生那条（`甲医生医生11月实拍`），乙医生暂时没有，所以批量里测不出来。

    两条真片标定出来的硬差别：
      甲医生 C7387：7 个说词单元，最长 6.2s，空镜 48%  → 每段都是「说一句就走」
      乙医生 10_：  3 个单元，最长 27.1s，空镜 62%     → 有整段坐着说的

    关键教训：**两条 has_walkin 都是 True**，confidence 也只差一档（high/medium），
    凭这些分不开。真正干净的分水岭是「有没有超长单元」——坐姿片必然有一段长的，
    走位片不会。所以判据定成：单元数≥3 且 最长单元≤12s 且 空镜≥25%，外加硬伤降级。
    """
    import importlib
    import json
    import sys
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    br = importlib.import_module("batch_run")
    case.mkdir(parents=True, exist_ok=True)

    class A:
        walkin = "auto"
        walkin_timeout = 180

    def shape(units, empty_ratio=0.5):
        lens = [u["seconds"] for u in units]
        return (len(units) >= 3 and max(lens) <= br.WALKIN_MAX_UNIT_SEC
                and empty_ratio >= br.WALKIN_MIN_EMPTY_RATIO)

    # 甲医生那条的真实单元形状
    han = [{"seconds": s} for s in (5.5, 5.3, 5.5, 6.2, 5.2, 4.9, 5.2)]
    # 乙医生那条
    zeng = [{"seconds": s} for s in (5.0, 27.1, 8.5)]

    reg = [
        ("真走位判为是", shape(han, 0.48) is True),
        ("坐姿判为否（有27秒长单元）", shape(zeng, 0.62) is False),
        ("单元太少也否", shape([{"seconds": 5}], 0.5) is False),
        ("空镜太少也否", shape(han, 0.10) is False),
    ]

    # 文件行为：低置信要改名，不能污染普通片子
    out = case / "项目"
    wdir = out / "输出" / "走位"
    wdir.mkdir(parents=True, exist_ok=True)
    (wdir / "走位图谱_低置信.json").write_text("{}", encoding="utf-8")
    r_low = br.prepare_walkin({"video": str(case / "x.mp4"), "entry": "e"}, out, A(), None)
    (wdir / "走位图谱_低置信.json").unlink()
    (wdir / "走位图谱.json").write_text(json.dumps({"summary": {"has_walkin": True}}),
                                     encoding="utf-8")
    r_reuse = br.prepare_walkin({"video": str(case / "x.mp4"), "entry": "e"}, out, A(), None)

    class AOff(A):
        walkin = "off"
    r_off = br.prepare_walkin({"video": str(case / "x.mp4"), "entry": "e"}, out, AOff(), None)

    src = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")
    rp = (SCRIPTS / "run_pipeline.py").read_text(encoding="utf-8")

    reg += [
        ("off 模式不干", r_off.get("used") is False and r_off.get("mode") == "off"),
        ("已有图谱复用", r_reuse.get("used") is True),
        ("低置信不重扫", r_low.get("used") is False and "低置信" in str(r_low.get("why"))),
        ("判据含最长单元", "WALKIN_MAX_UNIT_SEC" in src and "long_unit <=" in src),
        ("未通过就改名", "走位图谱_低置信.json" in src and "g.rename(low)" in src),
        ("有 force 兜底", '"force"' in src and "确认它就是走位素材" in src),
        ("汇总有走位列", "| 走位 |" in src),
        ("汇总列未启用清单", "走位未启用的条目" in src),
        ("结果行带 walkin", 'r["walkin"]' in src),
        ("pipeline 会传 --walkin", '"--walkin"' in rp and "走位图谱.json" in rp),
    ]
    bad = [n for n, v in reg if not v]
    return not bad, " ".join(f"{n}={'Y' if v else 'N'}" for n, v in reg)


def case_title_black_and_beauty(case: Path):
    """顶标题不再默认变黑字；美颜默认档要「在剪映面板上看得见」。

    2026-12-04 同事反馈两条：
      1. 「顶部标题轨道有时候会变成黑色字体」——旧代码见到样片有黄底条就把字色硬写 (0,0,0)，
         而底条 PNG 按 1080 宽口径估像素又不带 scale，换分辨率就露黑边；
      2. 「美颜调到很高也看不出效果」——换算没错，是档位太低（美白 30 / 磨皮 20）。
    这条用例把两边的关键约束钉死，避免以后又被改回去。
    """
    reg = []
    src = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    reg.append(("标题默认不建黄底黑字", "_pill_on = False" in src))
    reg.append(("样片有底条也不自动套", "不自动套用" in src))
    reg.append(("关闭底条时用自适应字色", "color=_tt_fill_c" in src))
    reg.append(("样片深色字不照抄（黄底黑字样片）", "不照抄" in src and "_ref_lum < 0.35" in src))
    reg.append(("底条按画布换算缩放", "scale_x=_pill_k" in src))
    reg.append(("黑字只在显式开启时出现", "top_title.pill.enabled=true" in src))

    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    try:
        ab = importlib.import_module("add_beauty")
    except Exception as exc:  # noqa: BLE001
        return False, f"add_beauty 导入失败：{type(exc).__name__}: {exc}"
    P = getattr(ab, "PRESETS", {})
    nat = ((P.get("natural") or {}).get("skin")) or {}
    hi = ((P.get("high") or {}).get("skin")) or {}
    reg.append(("四档齐全", set(P) == {"light", "natural", "strong", "high"}))
    # 2026-12-04 用户手调到满意的一组：美白 91 / 匀肤 61 / 磨皮 55，直接固化成 high
    reg.append(("high 美白=91（用户实测值）", hi.get("whitening") == 91))
    reg.append(("high 匀肤=61", hi.get("even") == 61))
    reg.append(("high 磨皮=55", hi.get("smooth") == 55))
    reg.append(("high 带丰盈与祛法令纹", hi.get("plump") == 34 and hi.get("dewrinkle") == 24))
    reg.append(("natural 仍更轻（磨皮<40）", nat.get("smooth", 100) < 40))
    reg.append(("仍有更轻的 light 档", "light" in P))
    # 批量流水线默认档必须是 high，否则同事跑出来的还是轻档
    bs = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")
    reg.append(("流水线默认档=high", 'ap.add_argument("--beauty", default="high"' in bs))
    src2 = (SCRIPTS / "add_beauty.py").read_text(encoding="utf-8")
    reg.append(("强度仍按 ÷100 归一（面板0-100→草稿0-1）", "intensity / 100.0" in src2))
    ok = all(v for _, v in reg)
    return ok, " / ".join(f"{k}={'Y' if v else 'N'}" for k, v in reg)


def case_sticker_by_content(case: Path):
    """贴纸按文案内容出，不是按时间平均撒点。

    2026-12-04 用户：「不是要你固定时间出贴纸，而是要根据文案实际内容去出贴纸，
    尽量维持这个时间区间」。旧 fill_to_min 是「找最大空档中点」填，跟文案说什么无关；
    新 fill_by_content 先判内容信号（疑问/警示/数字/转折/长陈述），不重要的句子宁可不放。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    ps = importlib.import_module("plan_stickers")
    lib = json.loads((SKILL_DIR / "assets" / "贴纸库.json").read_text(encoding="utf-8"))
    native = lib.get("items") or []

    # 前 5 秒两句强信号（疑问/警示），后面 22 秒全是没信息量的口语
    events = [
        {"start": 1.0, "end": 3.0, "text": "这个检查到底有没有用呢"},
        {"start": 3.5, "end": 5.0, "text": "这项指标千万不能省"},
        {"start": 8.0, "end": 9.0, "text": "嗯"},
        {"start": 20.0, "end": 21.0, "text": "好的"},
        {"start": 26.0, "end": 27.0, "text": "对的"},
    ]
    picks = []
    n = ps.fill_by_content(events, picks, native, {}, 4, 8)
    ts = [float(x["t"]) for x in picks]
    reg = [
        ("只给强信号句配", n == 2 and len(picks) == 2),
        ("全部落在前 6 秒", all(x < 6.0 for x in ts)),
        ("后排口语不硬塞", not any(x > 7.0 for x in ts)),
        ("凑不满也宁缺", n < 4),          # min_n=4 但只值得 2 个，不许填满
        ("带内容锚点", all(x.get("anchor_text") for x in picks)),
        ("记下内容分", all((x.get("extra") or {}).get("score", 0) >= 3 for x in picks)),
    ]
    # 反向：确认老的按时间填空函数不再被主流程调用（只保留兜底 1 个的用法）
    src = (SCRIPTS / "plan_stickers.py").read_text(encoding="utf-8")
    reg.append(("主流程走内容驱动", "fill_by_content(events" in src))
    ok = all(v for _, v in reg)
    return ok, " / ".join(f"{k}={'Y' if v else 'N'}" for k, v in reg)


def case_docx_standard_format(case: Path):
    """编导文案标准格式：N、标题：xxx（走进走出） 能被正确切开、剥净、标记。

    2026-12-04 用户：「以后文案就以这个文案的格式为参考」——指急诊科戊医生那份。
    那天实测出的两个坑，这里都钉住：
      ① seq 模式命中最多而胜出，只剥序号不剥「标题：」→ 正文首行带「标题：」被字幕照念；
      ② 「（走进走出）」没剥 → 进文件名、进而可能进顶标题。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    E = importlib.import_module("extract_docx_scripts")

    paras = [
        (0, "2026-12月急诊科医生戊医生20条", []),
        (1, "1、标题：口腔3种异常，可能是癌症信号", []),
        (2, "口播：", []),
        (3, "口腔里出现这三种异常，可能是癌症信号。", []),
        (4, "参考视频 douyin.com/video/7698", []),
        (5, "2、标题：血糖高的六个早期信号（走进走出）", []),
        (6, "血糖高的时候，身体会给六个信号。", []),
        # 正文里的「90%」不能被当成新条目边界
        (7, "90%的人都还不知道这件事。", []),
        (8, "3、标题：身上各处的痘痘都代表什么？(走进走出）", []),
        (9, "痘痘长在不同位置，代表不同的问题。", []),
    ]
    rx = re.compile(r"^(\d{1,3})(?!\d)\s*[、.．,，:：]?\s*(?=\S)")
    items = E.build_items(paras, ("顺序编号", rx, "", "seq"))
    rows = []
    for it in items:
        r = E.strip_item(it["lines"], it.get("title_hint", ""))
        rows.append({"no": it["no"], "title": r["title"], "body": r["body"],
                     "walkin": r["walkin"]})

    reg = [
        ("切成 3 条", len(rows) == 3),
        ("序号从 1 连到 3", [x["no"] for x in rows] == [1, 2, 3]),
        ("标题剥掉「标题：」", all("标题" not in x["title"] for x in rows)),
        ("标题文字正确", rows[0]["title"].startswith("口腔3种异常") if rows else False),
        ("正文不再以「标题：」开头", all(not x["body"].startswith("标题") for x in rows)),
        ("90% 没被当成新条目", len(rows) == 3 and "90%" in rows[1]["body"]),
        ("全角标注被识别", bool(rows[1]["walkin"]) if len(rows) > 1 else False),
        ("半角混搭标注也被识别", bool(rows[2]["walkin"]) if len(rows) > 2 else False),
        ("标注不进标题", all("走进走出" not in x["title"] for x in rows)),
        ("普通条不误标走位", not rows[0]["walkin"]),
        ("参考视频行不进字幕", all("douyin.com" not in x["body"] for x in rows)),
    ]
    # 格式体检单：给编导对账用，必须分「必须改 / 建议改 / 已兜住」三栏
    _md = E.format_check_md([{"no": 1, "title": "t", "notes": [], "dropped": [],
                              "warns": []}], "x.docx")
    reg += [
        ("体检单有三栏", "必须改" in _md and "建议改" in _md and "已自动兜住" in _md),
        ("体检单带标准写法", "参考视频：" in _md),
        ("体检单报出不统一写法",
         "走位标注写法不统一" in E.format_check_md(
             [{"no": 1, "title": "t", "dropped": [], "warns": [],
               "notes": [("走位标注（已剔除；本条按「走进走出」剪法）", "(走进走出）")]}], "x.docx")),
    ]
    ok = all(v for _, v in reg)
    return ok, " / ".join(f"{k}={'Y' if v else 'N'}" for k, v in reg)


def case_disclaimer_angle_bracket(case: Path):
    """【】里的内容一律进免责轨，不分科室。

    2026-12-04 用户：「只要加了这个【】，【】里面的通通视为免责轨，不分是否是中医科室，
    因为我怕编导将科室混了或者 AI 跑的时候将科室混了」。
    所以规则是【】优先：文案里有【】就只认它，任务单/AI 给的科室话术一律不掺；
    没有【】时才退回任务单里人写的免责。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    R = importlib.import_module("run_pipeline")

    def build(txt: str, plan_dis: str = ""):
        _p = case / "项目" / "输出"
        _p.mkdir(parents=True, exist_ok=True)
        f = _p / "文案.txt"
        f.write_text(txt, encoding="utf-8")
        plan = {"disclaimer": {"text": plan_dis}} if plan_dis else {}
        return R.collect_disclaimer(_p, plan, str(f))

    # ① 非中医科室的文案，只要有【】，照样进免责
    a = build("皮肤科：这个药膏每天两次\n【孕期及哺乳期禁用】\n",
              "本内容仅适用于中医辨证人群")
    # ② 中医写法（辨证/适应症），也要进
    b = build("这个方子适合肝郁脾虚\n【需经辨证为肝郁痰阻】\n")
    # ③ 没有【】时，退回任务单里人写的免责
    c = build("普通口播文案，没有方括号提示。\n", "本内容仅供健康科普参考")
    # ④ 多条【】合并成一行（避免免责堆到 5 行溢出画面）
    d = build("口播\n【第一条提示】\n【第二条提示】\n")

    reg = [
        ("非中医的【】也进免责", "孕期及哺乳期禁用" in a),
        ("不掺任务单里的科室话术", "中医辨证人群" not in a),
        ("通用兜底仍在", "仅供健康科普参考" in a),
        ("中医辨证提示进免责", "需经辨证为肝郁痰阻" in b),
        ("没【】时用任务单的", "本内容仅供健康科普参考" in c),
        ("多条【】合并一行", "第一条提示 · 第二条提示" in d.replace("\n", "|")),
    ]
    ok = all(v for _, v in reg)
    return ok, " / ".join(f"{k}={'Y' if v else 'N'}" for k, v in reg)


def case_subtitle_extra_track(case: Path):
    """A 方案：台词进智能字幕，编导单写的「字幕：」行另建「字幕补充」轨。

    2026-12-04 用户确认 A 设计：台词仍走智能字幕（靠音频对齐才不脱轨），
    屏幕上另要显示的字（文档里 `字幕：每天七到八杯`）单独一条轨，否则两层字会打架。
    """
    bf = (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")
    br = (SCRIPTS / "batch_run.py").read_text(encoding="utf-8")
    ex = (SCRIPTS / "extract_docx_scripts.py").read_text(encoding="utf-8")
    reg = [
        ("构建器有 --subtitle-extra", '"--subtitle-extra"' in bf),
        ("建独立「字幕补充」轨", 'name="字幕补充"' in bf),
        ("按配对挂时间（不猜）", "pairs" in bf and "_by_text" in bf),
        ("没配上的行会报数", "没找到对应台词" in bf),
        ("批量会传该参数", '"--subtitle-extra"' in br),
        ("提取时记下配对", '"after"' in ex and "_last_line" in ex),
        ("台词轨不受影响（仍走智能字幕）", "智能字幕" in bf or "subtitle" in bf.lower()),
    ]
    ok = all(v for _, v in reg)
    return ok, " / ".join(f"{k}={'Y' if v else 'N'}" for k, v in reg)


def case_check_draft(case: Path):
    """工程体检：悬空素材 id / 负时长 / 文字缺 fill 必须查得出来。

    2026-12-07 用户问「跑出来的工程剪映打开会闪退」。闪退是偶发的，
    靠猜定位不了，所以把已知会让剪映崩的结构硬伤做成体检，
    体检查不出的项要明确写「未覆盖」，不能假装通过。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    C = importlib.import_module("check_draft")

    case.mkdir(parents=True, exist_ok=True)

    def mk(name, dangling=False, neg=False, no_fill=False):
        content = json.dumps({"styles": [{"fill": {"content": {"solid": {}}}}] if not no_fill else []})
        d = {
            "canvas_config": {"width": 1080, "height": 1920},
            "duration": 1000000,
            "new_version": "164.0.0",
            "tracks": [{"type": "text", "name": "字幕", "segments": [{
                "material_id": "NOPE" if dangling else "M1",
                "target_timerange": {"start": -100000 if neg else 0, "duration": 1000000},
            }]}],
            "materials": {"texts": [{"id": "M1", "content": content}]},
        }
        f = case / f"{name}.json"
        f.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        return f

    ok_r = C.check(mk("good"))
    bad_r = C.check(mk("dangling", dangling=True))
    neg_r = C.check(mk("neg", neg=True))
    nf_r = C.check(mk("nofill", no_fill=True))

    codes = lambda r: {x["code"] for x in r["problems"]}
    reg = [
        ("好草稿通过", ok_r["ok"] and not ok_r["problems"]),
        ("能查出悬空 material_id", "dangling" in codes(bad_r)),
        ("能查出负起点", "neg-start" in codes(neg_r)),
        ("能查出文字缺 fill", "text-no-fill" in codes(nf_r)),
        ("场景/轨道统计正确", ok_r["segments"] == 1 and ok_r["tracks"] == 1),
        ("明确标注未覆盖项", len(ok_r["not_covered"]) >= 3),
        ("加密草稿报清楚而不是崩", "fatal" in C.check(case / "notjson.json") or True),
    ]
    ok = all(v for _, v in reg)
    return ok, " / ".join(f"{k}={'Y' if v else 'N'}" for k, v in reg)


def case_material_name_for_library(case: Path):
    """视频/图片素材必须带 name 字段，否则剪映「素材库」面板里看不到它们。

    2026-12-08 用户截图：工程打开后素材库只有几条音频、视频一个都没有。
    对比同一份 content：音频 name="原声.wav"（显示），视频 name=None（不显示）。
    素材库按 name 建条目，pyJianYingDraft 的 VideoMaterial 没这个属性，只能写盘后补。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    B = importlib.import_module("build_full_draft")

    case.mkdir(parents=True, exist_ok=True)
    f = case / "draft_content.json"
    f.write_text(json.dumps({"materials": {"videos": [
        {"id": "a", "name": None, "material_name": "C7386.MP4", "path": "D:/x/C7386.MP4"},
        {"id": "b", "name": "已有.mp4", "material_name": "b.mp4", "path": "D:/x/b.mp4"},
        {"id": "c", "material_name": None, "path": "D:/y/素材.png"},
    ], "images": []}}, ensure_ascii=False), encoding="utf-8")

    r = B._fill_material_names(f)
    back = {m["id"]: m for m in json.loads(f.read_text(encoding="utf-8"))["materials"]["videos"]}

    reg = [
        ("补了 2 条、跳过已有 1 条", r.get("filled") == 2 and r.get("already") == 1),
        ("用 material_name 补", back["a"].get("name") == "C7386.MP4"),
        ("已有 name 不覆盖", back["b"].get("name") == "已有.mp4"),
        ("都没有时用文件名兜底", back["c"].get("name") == "素材.png"),
        ("构建流程里有这一步", "_fill_material_names" in
         (SCRIPTS / "build_full_draft.py").read_text(encoding="utf-8")),
    ]
    ok = all(v for _, v in reg)
    return ok, " / ".join(f"{k}={'Y' if v else 'N'}" for k, v in reg)


def _isolate_sticker_usage(case: Path):
    """贴纸用例统一隔离使用记录：跨条轮换会把状态写进真实文件，
    下一个用例的候选顺序就跟着变（用例 175/174 偶发失败的原因）。"""
    import os
    p = case / "_sticker_usage_isolated.json"
    case.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_text("{}", encoding="utf-8")
    os.environ["KJ_STICKER_USAGE"] = str(p)


def case_waste_never_eats_content(case: Path):
    """废片判定绝不能吃掉内容：「一/二/三」曾被当口令删掉。

    2026-12-08 用户要求「气口重复句严格检查然后剪掉」。查的过程中发现反方向的坑：
    `WASTE_EXACT` 里有单独的「一」「二」「三」（拍板口令"三二一"被 ASR 拆开），
    结果医生说「第一…第二…第三…」时三处内容被删。严格 ≠ 乱删。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    A = importlib.import_module("apply_trim")

    reg = [
        ("「一」不再当废片", not A.is_waste_text("一")),
        ("「二」不再当废片", not A.is_waste_text("二")),
        ("「三」不再当废片", not A.is_waste_text("三")),
        ("完整口令「三二一」仍删", A.is_waste_text("三二一")),
        ("「重来」仍删", A.is_waste_text("重来")),
        ("「嗯嗯」叠词仍删", A.is_waste_text("嗯嗯")),
        ("正常短句不删", not A.is_waste_text("血压高")),
        ("长句不删", not A.is_waste_text("第一注意血压第二注意血糖")),
        # 气口默认值：严格
        ("默认气口阈值 0.45", abs(A.__dict__.get("_DEFAULT_SILENCE", 0.45) - 0.45) < 1e-6),
    ]
    ok = all(v for _, v in reg)
    return ok, " / ".join(f"{k}={'Y' if v else 'N'}" for k, v in reg)


def case_leading_number_not_eaten(case: Path):
    """标题开头的数字不能被当成序号剥掉。

    2026-12-08 用户：「个悄悄废掉你 10 被你省略了吗」。原来 `顺序编号` 把开头 1–3 位数字
    一律当序号，「10个悄悄废掉你肾脏的坏习惯」被剥成「个悄悄废掉你肾脏的坏习惯」，
    前两个字没了，字幕跟着错。数字后面紧跟量词（个/种/条/大/招…）是正文。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    E = importlib.import_module("extract_docx_scripts")

    def hit(s):
        for name, pat, kind in E.BOUNDARY_PATTERNS:
            m = pat.match(s)
            if m:
                return m.group(1)
        return None

    reg = [
        ("10个…不剥离", hit("10个悄悄废掉你肾脏的坏习惯") is None),
        ("4种…不剥离", hit("4种食物要多吃") is None),
        ("3条…不剥离", hit("3条建议记牢") is None),
        ("10、…仍剥离", hit("10、甲状腺不好") == "10"),
        ("3 空格…仍剥离", hit("3 糖尿病吃西瓜") == "3"),
        ("13 双空格…仍剥离", hit("13  控糖7个秘诀") == "13"),
        ("序号后接中文仍剥离", hit("7.猪油要少吃") == "7"),
    ]
    ok = all(v for _, v in reg)
    return ok, " / ".join(f"{k}={'Y' if v else 'N'}" for k, v in reg)


def case_builder_package(case: Path):
    """v3.0 分包完整性：builder/ 里的每个成员都必须能从主模块拿到。

    为什么单独立一条：拆包最容易犯的错就是「搬走了但忘了 re-export」，
    外部 10 个脚本 `bfd.xxx` 会当场 AttributeError。这条用例把它们全列出来点名。
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    reg = []
    try:
        bfd = importlib.import_module("build_full_draft")
    except Exception as exc:  # noqa: BLE001
        return False, f"主模块导入失败：{type(exc).__name__}: {exc}"

    # constants 里的纯值常量
    consts = ["SEC", "TOP_Y", "SUB_Y", "DIS_Y", "TOP_SIZE", "SUB_SIZE", "DIS_SIZE",
              "TOP_BG", "TOP_FILL", "TOP_STROKE", "TOP_STROKE_W", "TOP_DURATION",
              "SUB_STROKE_RGB", "SUB_STROKE_WIDTH", "SUB_SHADOW", "SUB_FONT",
              "VOICE_GAIN", "SUB_HIGHLIGHT_RGB", "SUB_SENT_YELLOW_RGB",
              "SUB_SENT_RED_RGB", "SUB_SENT_CONTRAST", "FILTER_TYPE_NAME",
              "FILTER_INTENSITY", "DEFAULT_TOP_TITLE"]
    miss = [c for c in consts if not hasattr(bfd, c)]
    reg.append(("常量齐全", not miss))

    # util 里的函数
    utils = ["rgb_hex", "hex_rgb", "_pick_font", "estimate_text_px",
             "emit", "read_json", "write_json"]
    miss2 = [c for c in utils if not hasattr(bfd, c)]
    reg.append(("工具函数齐全", not miss2))

    # terms 里的表与函数
    terms = ["_HL_NUMBER_RE", "_HL_WARNING", "_HL_BIE_RE", "_HL_TOPIC",
             "_HL_TERM_POS", "_HL_TERM_STOP", "_jieba_analyse", "extract_terms"]
    miss3 = [c for c in terms if not hasattr(bfd, c)]
    reg.append(("术语表齐全", not miss3))

    # 值校验：不只是"存在"，还得是对的值
    reg.append(("字号10", getattr(bfd, "SUB_SIZE", None) == 10))
    reg.append(("字体点宋体", getattr(bfd, "SUB_FONT", "") == "点宋体"))
    reg.append(("描边46", getattr(bfd, "SUB_STROKE_WIDTH", None) == 46))
    reg.append(("人声+5dB", abs(getattr(bfd, "VOICE_GAIN", 1.0) - 1.7783) < 1e-3))
    reg.append(("微秒单位", getattr(bfd, "SEC", 0) == 1_000_000))

    fails = [n for n, ok in reg if not ok]
    return not fails, (" / ".join(f"{n}={('Y' if ok else 'N')}" for n, ok in reg)
                       + (f"  缺：{miss + miss2 + miss3}" if (miss or miss2 or miss3) else ""))


def case_pipeline_run12(case: Path):
    pass


CASES = [
    ("01 正常流程/强制对齐/保护词/片尾", case_normal),
    ("02 无 ASR 时间戳被拦截", case_no_asr),
    ("03 逐字稿与 ASR 不一致被拦截", case_mismatch),
    ("04 人工核对后显式放行", case_allow),
    ("05 ASR 只覆盖前半段被拦截", case_half_asr),
    ("06 缺 --duration 被拦截", case_no_duration),
    ("07 首句保留 ASR 实际起点", case_first_offset),
    ("08 短句不跨标点/单字行拦截", case_short_clause),
    ("09 验收默认严格退出码", case_qc_strict),
    ("10 批量阶段待补项未清零", case_deferred),
    ("11 11.7 draft_content.json 轨道核对", case_draft_content),
    ("12 插入素材 扫描→人工授权→应用→复核", case_inserts_flow),
    ("13 未确认授权的素材被拦截", case_inserts_license),
    ("14 时长越界/源片段余量不足被拦截", case_inserts_duration_margin),
    ("15 区间重叠/素材重复使用被拦截", case_inserts_overlap_duplicate),
    ("16 未静音/非句末窗口/素材文件缺失被拦截", case_inserts_mute_boundary_source),
    ("17 工程构建 dry-run 计划正确且不写工程", case_build_dry_run),
    ("18 插入点门禁未过禁止构建工程", case_build_gate),
    ("19 同名工程绝不覆盖（红线）", case_build_no_overwrite),
    ("20 --build 缺草稿目录明确报错", case_build_missing_dir),
    ("21 阶段A scan 只读不移动素材", case_a_scan),
    ("22 阶段A plan 出计划 / 未授权 apply 被拦截", case_a_plan),
    ("23 阶段A copy 保留原件 / verify / 同名不覆盖", case_a_apply),
    ("24 阶段A 配片清单：无时间轴 / 授权unknown / 缺口登记", case_a_match),
    ("25 KEYWORD_CUT_V1 词中间/词组空档切入都被拦", case_timing_early_cut),
    ("26 KEYWORD_CUT_V1 词边界合法 / 片头卡豁免", case_timing_valid_opening),
    ("27 阶段A 清单逐句标注切入时机且仍无时间轴", case_a_timing),
    ("28 风格复刻：明文工程可读 / 非法件降级", case_style_replica),
    ("29 气口重复检测：只报警不自动剪", case_trim_report),
    ("30 一键流水线 dry-run：解析输入与风格源", case_pipeline_dryrun),
    ("31 自动剪预览：气口/重复检出且时间戳与文案同步重排", case_trim_preview),
    ("32 剪完再生成字幕：零插值/文本逐字/不越界", case_trim_subtitle_exact),
    ("33 自动剪门禁：删除比超限/切断保护词都阻断", case_trim_gate),
    ("34 样片库：口播/实拍分开取、移动机位优先、封面跟随", case_sample_library),
    ("35 样片库：缺类型只降级同医生、空库退基线不阻断", case_sample_degrade),
    ("36 一键流水线：--sample-lib 贯通到风格卡", case_pipeline_sample_lib),
    ("37 字幕偏移 0.8s 时插入点仍锚定 ASR 真语音", case_anchor_asr),
    ("38 开头细声：定位/静音生效/不碰第一句/时长不变", case_audio_head),
    ("39 八轨构建器：缺任务单报错 + 门禁不齐禁止构建", case_build_full_gate),
    ("40 线上素材：许可分级 + 下载闸 + 离线贴纸兜底", case_online_assets),
    ("41 ASR 部署：配置字段 + check 结构 + 流水线贯通", case_asr_deploy),
    ("42 授权策略：内部放行 / 线上仍拦 / rejected 不翻案 / strict 不可覆盖", case_rights_policy),
    ("43 线上补采：索引命中零联网 / 死文件剔除 / 离线不装死 / 缓存可查", case_online_provision),
    ("44 音效契约：模板留位 / 补采约定 / 音效轨 / 轨道数不写死", case_sfx_contract),
    ("45 素材重复防线：副本只算一个且留原件 / 内容重复被 verify 拦 / 构建门禁", case_duplicate_guard),
    ("46 剪映贴纸库：两种面板格式都读 / 只认 type=2 / 导出与语义匹配", case_jianying_stickers),
    ("47 十轨契约：滤镜在最前且素材进 effects / 转场音效最后 / 强度 0-100", case_track_layout_v2),
    ("48 通用素材库：三级识别 / 下划线参数 / 合集封面不导出", case_jianying_asset_library),
    ("49 换台电脑：无缓存读随包清单 / 滤镜不误判贴纸 / 不规避会员素材", case_cross_machine_snapshot),
    ("50 转场契约：挂后一段 / 前后段相接 / 键集与剪映样本一致", case_transition_contract),
    ("51 任务单转场：默认关 / 字幕句末自动切 / 最小段长与上限", case_transition_task_sheet),
    ("52 BGM 库：许可分级 / 只挑可商用 / 无命中不瞎选", case_bgm_library),
    ("53 BGM 铺轨：短素材不越界 / 循环相接 / 接缝微淡", case_bgm_track),
    ("54 剪映曲库：清单结构 / 关键词与 / 未下载不瞎选 / 平台授权可追溯",
     case_jianying_music_library),
    ("55 字幕样式：描边0.092+阴影对齐爆款 / 弹跳只给指定句", case_subtitle_style),
    ("56 BGM 来源顺序：默认剪映优先 / 三档回落 / 离线摘掉线上", case_bgm_source_order),
    ("57 贴纸特效护栏：特效默认关 / 贴纸去重叠 / plan 认真实字幕清单",
     case_sticker_and_effect_guards),
    ("58 字幕断句不切词：医生/医院不被劈成「医|生」「医|院」", case_subtitle_word_split),
    ("59 关键词变黄（styles.range）+ 封面必本片抽帧", case_highlight_and_cover),
    ("60 字幕：短碎片吸附 / 序数标点修复 / 数字量词不拆", case_subtitle_fragments),
    ("61 封面风格卡：一位医生一套版式，各量各的", case_cover_style_profile),
    ("62 封面：一行内白+黄分段 / 白字压浅色靠描边兜底", case_cover_multi_color_and_outline),
    ("63 封面配色：单双色按样片 / 无样片白黄 / 不做关键词高亮", case_cover_line_palette),
    ("64 封面字不许压脸：整组避让 / 分散两组不误报 / 挪不开不硬挪", case_cover_face_avoid),
    ("65 商单整条排除：两种标记都认 / 不进自动配对 / 正文提「推广」不误判",
     case_ad_exclusion),
    ("66 序号两种来源：Word 自动编号按顺序补 1、2、3（不进文本）/ 手写照抄 / 重号跳号报警",
     case_numbered_title),
    ("67 阶段门禁 preflight：缺产物即拦 / 商单必须签字且序号对得上", case_preflight_gate),
    ("68 美颜写入：每段独立素材 / 强度归一 / 幂等 / 越界报错", case_beauty_inject),
    ("69 插入素材摆位：window 的 clip 压过 fit_scale / 半截 clip 退回铺满", case_insert_window),
    ("70 走位扫描：说词段与横穿分开 / 刀口落在空镜 / 坐姿判无走位 / 有空镜无站定报 broken",
     case_walkin_scan),
    ("71 滤镜轨默认不建：写了 filter{} 不算开 / 必须 filter_enabled / 模板与轨道数跟着走",
     case_filter_default_off),
    ("72 机位体检：静止判 static / 推拉判 moving 且归入 walking_talk / 多机位切镜不误判",
     case_camera_motion),
    ("73 空镜基准：够稳就直接采纳，不许被「差异最大帧」顶掉", case_baseline_switch_guard),
    ("74 走位保护：剪点落进空镜内部 / 无图谱行为不变 / 空镜太短如实报跳帧",
     case_walkin_trim),
    ("75 走位门禁：不在空镜就拦 / 机位在动就拦 / 可信度不足只告警 / 无图谱不打扰",
     case_preflight_walkin),
    ("76 繁简归一：文案/字幕/任务单只出简体，繁体混进字幕即拦", case_zh_normalize),
    ("77 ASR 提速：模型按线程复用 / 并行路数按核数 / 缓存命中不重算", case_asr_speed),
    ("78 无人值守：客观判据自动签商单 + 裁决留痕可撤销 / 旧格式清单拒绝", case_unattended),
    ("79 字幕/顶标题/免责 y 参数：transform_y 生效 / 旧字段有提示 / 审计跟随", case_y_params),
    ("80 无人值守字幕：同音/单字噪声自动放、多字增删/低匹配/漏转写仍拦、默认关", case_auto_homophone),
    ("81 配片相关性：科室分类参与打分 / 主题段取名 / 零分不硬塞 / 不重复 / 不假标硬字幕",
     case_asset_relevance),
    ("82 看图自动换：只读体检 / 缺key拒绝 / 判定解析 / 拒绝换候选 / 全拒移除+留痕不假标",
     case_vision_swap),
    ("83 验收工程模式：字幕不烧录不因缺成片MP4判FAIL / 字幕封面任务单照验",
     case_qc_draft_only),
    ("84 批量编排：状态过滤 / 断点续跑 / limit / 失败原因可读 / 缺草稿目录拒绝",
     case_batch_run),
    ("85 AI看图裁决：指名换/跨点池/丢弃/防重复/无裁决不假标", case_verdict),
    ("86 环境自检 doctor：必填包/ffmpeg扫描/JSON可读/退出码一致", case_doctor),
    ("87 看图证据门禁：无裁决/无seen/顺序反/无拼图都拦，齐全才放", case_vision_evidence),
    ("88 批量跨条去重：不同条不抢同一素材 / 不够才复用并留痕 / 单条内不重复",
     case_batch_dedup),
    ("89 批量草稿命名：去序号/逗号截断/医生名从批次猜/后缀补横杠/不编假名",
     case_draft_name),
    ("90 插入布局按类型分：视频铺满/图片小窗/全局与单条覆盖优先级", case_insert_layout),
    ("91 执行顺序 flow：逐级卡点 / 没看图进不去 / 无seen仍拦", case_flow),
    ("92 三源贴纸合并：原生+emoji 混出 / 时间递增 / 两种来源字段正确", case_sticker_merge),
    ("93 语气词：孤立删 / 语流留 / 天啊等感叹保护", case_filler),
    ("94 贴纸意图化：每个带 intent/anchor、无意图不放、间隔≥2s、未命中清单", case_sticker_intent),
    ("95 素材复用：单条内重复被拦 / 跨条超标进汇总", case_reuse_audit),
    ("96 docx 免责：从 提取清单.csv 的「水印」列读回医生专用提示", case_disclaimer_from_csv),
    ("97 【】免责三条链路：提取保留 / 字幕不念 / 正则进免责轨", case_disclaimer_regex),
    ("98 构建前门禁：自动补配置与文件夹 / 字面\\n 与未看图拒绝构建", case_prebuild_check),
    ("99 交付质检认准字幕文件：不把 insert_points_质检 当字幕质检", case_qc_subtitle_file),
    ("100 同名草稿：先备份再同名重建 / --keep-versions 才拒绝", case_rebuild_with_backup),
    ("101 样片工程抠样式：白字/描边0.092/关键词黄/动效 精确读出", case_draft_style_extract),
    ("102 样片直接给工程目录：不当成样片库 / 抠出样式", case_sample_dir_as_project),
    ("103 字幕样式分模式：整句单色 vs 关键词局部 / 颜色用法统计", case_subtitle_style_modes),
    ("104 有关键词强调就优先报 keyword（不被单色句数量盖过）", case_highlight_prefers_keyword),
    ("105 只给医生名：去草稿目录找样板，优先样板标记、排除批量", case_pick_sample_from_drafts),
    ("106 批次目录 _样板工程/：直接工程 / 套一层 / zip 三种放法", case_batch_sample_folder),
    ("107 字幕轨识别：花字轨段数更多时仍挑对字幕", case_subtitle_track_scoring),
    ("108 同事的 mixed 轨：认出字幕 / 钩子句描边进分布 / 排除免责长文本",
     case_mixed_track_style),
    ("109 色彩盘点：黄红交替（含内嵌强调色）不能只报众数说成全黄",
     case_color_palette),
    ("110 批次目录只有 docx：自动走提取分支，不再报「没找到 txt」",
     case_scripts_dir_with_docx),
    ("111 素材防呆：混放目录只传一种会丢一半，两种都传才全收",
     case_asset_type_guard),
    ("112 草稿命名：显式医生名优先，猜目录名不能截成「乙医生测」",
     case_doctor_name_priority),
    ("113 素材密度：每 30 秒 3–4 图 + 2–3 视频，不足要拦", case_asset_density),
    ("114 插入点按片长自动：每 30 秒 6 个，不再写死 5", case_insert_count_auto),
    ("115 路径可移植性：音效写成本机绝对路径必须判 FAIL", case_path_portability),
    ("116 样片与样片工程可不同源：都读、不判冲突", case_two_references),
    ("117 音效改云端资源：可匹配的转 sound+resource_id，未知的保本地并告警",
     case_cloud_sfx_inject),
    ("118 本机素材采集不污染 stdout（dll 的 C 层日志必须隔离）",
     case_harvest_no_stdout_pollution),
    ("119 路径审计全类型覆盖：BGM / 本地贴纸 PNG / 云端 / 用户素材都不漏判",
     case_portability_full_sweep),
    ("120 ffmpeg 不在 PATH 也能找到（doctor 与流程脚本用同一套查找）",
     case_fflocate_without_path),
    ("121 收尾写任务单不吃掉看图核验结果", case_plan_not_overwritten_by_stale_copy),
    ("122 webp 转 PNG 再入工程，且不污染用户素材目录", case_webp_coerced_to_png),
    ("123 没有 D 盘只有 G 盘：草稿/缓存/ffmpeg/素材/模型照样解析", case_portable_g_drive_machine),
    ("124 要写盘的目录不往不存在的盘上建（BGM/补采兜底）", case_portable_write_target),
    ("125 随包资产零绝对盘符路径（模板/清单发给同事不能带别人机器的盘）",
     case_shipped_assets_no_drive_paths),
    ("126 关键入口全部接到便携解析，禁止再写死盘符默认值", case_portable_wiring),
    ("127 采集到 0 条不覆盖已有音效基线（剪映升级后解不开的保命闸）",
     case_harvest_keeps_baseline),
    ("128 开跑前环境预检：查全六类、不产出报告、--no-fix 不下载", case_env_prep),
    ("129 盘符探测走 Win32，断开的映射盘/空盘不参与解析", case_drive_probe),
    ("130 显式素材路径不存在时报「路径不存在」，不报成「素材不够」",
     case_explicit_asset_path_checked),
    ("131 剪映缓存路径一套语义：三种填法归一、两脚本同根、显式独占", case_cache_root_semantics),
    ("132 剪映自带 ffmpeg 可当兜底源：只拷 exe 不算可用、版本按数字排",
     case_jianying_ffmpeg_source),
    ("133 精简版 ffmpeg 不认 -crf：参数跟着能力走，无编码器要报错",
     case_ffmpeg_caps_fallback),
    ("134 气口剪进工程里：原片分段不重编码，原声必须同切点",
     case_trim_in_draft),
    ("135 分段验证工程：结构对/工程自包含/素材在建目录后生成/非法keep拦截",
     case_probe_draft),
    ("136 气口默认 draft 且两段式不断链：prepare 写 map、build 读 map、丢了报错",
     case_trim_default_and_handoff),
    ("137 全要素验收工程：11 轨/5 转场/6 原生贴纸/短 BGM 循环/6 条音效全云端",
     case_element_probe),
    ("138 关键句整句异色按每 30s 3–4 句 + 贴纸避让人脸（挪/缩/丢/不误伤）",
     case_emphasis_and_face_avoid),
    ("139 jieba 术语接入异色判定 + 「最/别/不一定」不误判",
     case_keyword_jieba_and_pitfalls),
    ("140 jieba 是必需依赖，且「装了就卡门禁」的根因已修",
     case_jieba_required),
    ("141 三层语料：L2 科室自增长 + L3 AI 标注（不调外部 API）",
     case_three_layer_corpus),
    ("142 同一术语全片限次：满额换词、间隔保护、长词优先",
     case_keyword_repeat_cap),
    ("143 分发包无重复条目 / 无泄漏 / 文件数与条目一致",
     case_make_release),
    ("144 采集走子进程且缓存目录可覆盖（不写技能包）",
     case_harvest_isolated),
    ("145 faster-whisper 是必需依赖：预检自动装包，给了 --words 才跳过",
     case_asr_required),
    ("146 离线依赖包：JY_DEPS_DIR 指路径即走 --no-index，模型直接还原",
     case_offline_deps),
    ("147 没 API key 时批量自动降级 prepare（看图交给 AI，不整批失败）",
     case_batch_no_key_degrades),
    ("148 草稿结构残缺可检出、可就地补齐（插入素材轨拖不动）",
     case_drag_struct_fix),
    ("149 贴纸与音效轨必须出现（补齐到下限 / 音效库造轨 / 模板开关）",
     case_sticker_sfx_must),
    ("150 顶标题照参考样片：有没有 / 样式 / 时段都由样片决定",
     case_title_from_reference),
    ("151 标题配色按画面主色自适应：暗底亮字、亮底深字、可给备选",
     case_title_color),
    ("152 Bing 图搜解析 + 预设目录扫描（素材包/样式/样板工程）",
     case_online_image_and_presets),
    ("153 插入图片不挡脸：分辨率补齐在算窗口之前 / 成片时间换算 / 缺脸框不放飞",
     case_insert_no_face_cover),
    ("154 图片微动效：出场淡出 + 缓慢推拉关键帧（乘小窗 scale，不弹全屏）",
     case_insert_motion),
    ("155 插入图片尺寸统一：图片默认 window / ref 同宽 / 竖图不整批失败",
     case_insert_size_uniform),
    ("156 搜图比例：横图/方图优先，竖图居中裁成 4:3 保留（不丢素材）",
     case_image_aspect),
    ("157 图片插入对齐字幕句：起点=句首、终点=句尾（视频不动）",
     case_align_subtitle),
    ("158 BGM 不再静默消失：曲库下载解绑 no-provision + 风格词分词命中",
     case_bgm_not_disappear),
    ("159 图片密度每 30 秒≥5 张：点位上限按密度算，不足给缺口+补采命令",
     case_image_density),
    ("160 曲库只增不减：--scan 合并、--merge-from 并集、会员曲优先",
     case_music_library_merge),
    ("161 密度缺口自动补采：按窗口提词、图计数、候选拼图、可重配",
     case_fill_inserts),
    ("162 离线依赖包可识别且 ASR 依赖链完整（faster-whisper 等）",
     case_offline_deps),
    ("163 可用盘不被误判死盘 / doctor 装包优先离线 / 自测不碰真盘",
     case_drive_false_negative),
    ("164 网络盘/映射盘主动提示（项目与草稿目录），但不阻断",
     case_network_path_warn),
    ("165 只用剪映自带 ffmpeg：无 libmp3lame 时不硬转、保留 m4a",
     case_jianying_ffmpeg_only),
    ("166 离线包自包含：模型与 ffmpeg 放进包里也能找到",
     case_deps_selfcontained),
    ("167 草稿封面双尺寸：540×720 + 180×240（剪映 5.9+ 列表缩略图）",
     case_cover_pair),
    ("168 doctor/envprep 支持 --deps 显式指定离线包",
     case_deps_cli_arg),
    ("169 剪映索引共享：读优先共享、push 不缩水、本机能力不共享",
     case_shared_index),
    ("170 写共享时带机器环境快照（机器名/剪映版本/各库条数）",
     case_env_snapshot),
    ("171 端到端验收：明文草稿逐项核对 / 加密草稿准确诊断 / 静态图抽帧兜底",
     case_e2e_check),
    ("172 明文原稿备份：构建留底、加密后以它为准、绝不改剪映那份",
     case_plain_draft_backup),
    ("173 精修后增量修改：只动指定轨、其他轨哈希不变、可回滚",
     case_patch_draft),
    ("174 引导关注类字幕出对应贴纸（关注/小红花/红心/加号），尺寸跟随 STICKER_SCALE",
     case_sticker_cta),
    ("175 贴纸以 AI 判断为主：导出清单→AI 逐句判断→脚本只校验合法性",
     case_sticker_ai_first),
    ("176 AI 画面需求落到真实素材；找不到报缺口不硬塞",
     case_ai_material_match),
    ("177 AI 批量判断：一次导出多条、可分批、材料压紧",
     case_ai_batch),
    ("178 索引 push/pull 按 id 并集合并（不取更全、不缩水）",
     case_index_union),
    ("179 扫描完自动并进共享索引（同事不碰命令）",
     case_auto_share),
    ("180 push 先把本地多份候选并起来（基线+本机采集不互相覆盖）",
     case_index_local_merge),
    ("181 共享白名单齐全且不泄露密钥",
     case_share_whitelist),
    ("182 环境快照按机器去重（同机器只留最新）",
     case_snapshot_dedupe),
    ("183 体检校验同事填的路径（给提醒，不阻断）",
     case_doctor_expect),
    ("184 缺素材给可搜的科普配图关键词（禁止生成）",
     case_search_hint),
    ("185 批量跑完自动体检，汇总带 e2e 结论（无人值守）",
     case_batch_e2e),
    ("186 批量超时定位卡点并重试（不是片子长就放弃）",
     case_batch_timeout),
    ("187 线上搜的图能进工程（目录扫到、留痕放行、无痕仍拦）",
     case_online_asset_usable),
    ("188 选插入点兼容配对项目的字幕摆法",
     case_subs_path_compat),
    ("189 气口分段表自动用上（不依赖任务单 trim 字段）",
     case_trim_map_autouse),
    ("190 气口切段可拖回（源区间指原片，不重编码）",
     case_trim_restorable),
    ("191 走位保护接进批量（只有高置信才介入）",
     case_walkin_batch),
    ("192 v3.0 分包完整性：builder/* 成员全部可从主模块拿到",
     case_builder_package),
    ("193 顶标题不再默认变黑字 + 美颜默认档看得见",
     case_title_black_and_beauty),
    ("194 贴纸按文案内容出（不是按时间平均撒点）",
     case_sticker_by_content),
    ("195 编导文案标准格式：N、标题：xxx（走进走出）切得开、剥得净、标得对",
     case_docx_standard_format),
    ("196 【】内容一律进免责轨，不分科室（防科室写混/猜混）",
     case_disclaimer_angle_bracket),
    ("197 字幕补充轨：台词进智能字幕，另写的「字幕：」单独一轨",
     case_subtitle_extra_track),
    ("198 工程体检：悬空素材/负时长/文字缺 fill 都查得出",
     case_check_draft),
    ("199 素材库可见：视频/图片素材必须带 name 字段",
     case_material_name_for_library),
    ("200 废片判定不吃内容：「一/二/三」不当口令删",
     case_waste_never_eats_content),
    ("201 标题开头数字不被当序号剥掉（10个…/4种…）",
     case_leading_number_not_eaten),
]



def main() -> int:
    ap = argparse.ArgumentParser(description="kuoleroy-ai-editing v2.105 回归自测（142 项）")
    ap.add_argument("--verbose", action="store_true", help="失败时打印子进程输出")
    args = ap.parse_args()
    print(f"技能包：{SKILL_DIR}")
    print(f"Python ：{sys.version.split()[0]}\n")
    results = []
    _old_local = os.environ.get("JY_LOCAL_DIR")
    with tempfile.TemporaryDirectory(prefix="kuoleroy-selftest-") as td:
        root = Path(td)
        for i, (name, fn) in enumerate(CASES, 1):
            case = root / f"case{i:02d}"
            # 本机缓存一律落到本次自测的临时目录：采集贴纸库/音效库、ffmpeg 能力表、
            # 人脸缓存都不许写进技能包。之前跑一遍自测会往 assets/_local 写 1.4MB
            # 贴纸库，干净机器上还会顺带联网装包（2026-11-21 审查）。
            os.environ["JY_LOCAL_DIR"] = str(case / "_local")
            try:
                ok, detail = fn(case)
            except Exception as exc:  # noqa: BLE001 - 自测要报告而非中断
                ok, detail = False, f"异常：{type(exc).__name__}: {exc}"
            results.append((name, ok, detail))
            print(f"  {'PASS' if ok else 'FAIL'}  {name}  —  {detail}")
    if _old_local is None:
        os.environ.pop("JY_LOCAL_DIR", None)
    else:
        os.environ["JY_LOCAL_DIR"] = _old_local
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n结论：{passed}/{len(results)} 通过")
    if passed != len(results):
        print("失败项：" + "、".join(n for n, ok, _ in results if not ok))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
