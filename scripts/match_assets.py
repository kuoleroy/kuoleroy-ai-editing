#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阶段 A：按文案从本地素材库里找图片 / 视频片段，产出可执行的配片清单。

纯 Python 3 标准库。只做「语义候选」，不做时间轴、不写 plan.json、不构建工程：
当前团队没有词级 ASR 时间戳，任何 target_in 都是编造，必须留给阶段 B。

用法：
  python <SKILL_DIR>/scripts/match_assets.py --root <素材库> --script <文案.txt> [--top 3] [--out <输出目录>]

产出（默认 <素材库>/_整理记录/配片/）：
  素材匹配候选.csv      每个句子 × 候选素材，含匹配依据、置信来源、授权状态
  剪辑清单.md           人读版，剪辑员照着在剪辑器里插入
  配片缺口.md           未匹配句子 + 本地库缺口（音效 / 贴纸 / BGM）
  insert_points_候选.json  结构兼容 plan.json 的 insert_points，但 timeline_ready=false
  外部素材登记表.csv     从模板复制，供 AI 登记外部候选来源与许可

授权红线：候选一律 license_status=unknown；AI 不得自动改成 approved。
外部素材：本地库缺失时只登记候选与来源，不下载、不假定授权。
切入时机：全阶段统一 KEYWORD_CUT_V1 —— 声音不打断（素材静音铺画面），画面卡在这一句
说到关键词的词边界上；阶段 A 无时间轴，用「第 N 句（说到「关键词」时切入）」表达，不给秒数。
唯一事实来源：assets/insert-timing-rules.json。
"""
import argparse
import csv
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SKILL_DIR = Path(__file__).resolve().parent.parent
_SCRIPTS = SKILL_DIR / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))
import rights_policy  # noqa: E402  RIGHTS_POLICY_V1
ASSETS = SKILL_DIR / "assets"
CONFIG = ASSETS / "library-config.json"
TEMPLATE = ASSETS / "外部素材登记表模板.csv"
RECORD_DIR = "_整理记录"
CAND_CSV = "素材匹配候选.csv"
CUT_MD = "剪辑清单.md"
GAP_MD = "配片缺口.md"
POINTS_JSON = "insert_points_候选.json"
REGISTER_CSV = "外部素材登记表.csv"

CAND_COLS = ["句子序号", "文案句子", "语义锚点", "候选序号", "候选素材", "素材类型",
             "分类目录", "推荐时长秒", "插入时机", "匹配分", "匹配依据", "素材来源",
             "授权状态", "时间轴状态", "状态", "备注"]

# 切入时机唯一事实来源；缺文件时退回内置文案并标记，绝不静默省略这条要求。
TIMING_RULE_FILE = ASSETS / "insert-timing-rules.json"
FALLBACK_TIMING = {
    "rule_id": "KEYWORD_CUT_V1", "missing_rule_file": True,
    "stage_a": {
        "expression": "第 N 句（说到「<关键词>」时切入）",
        "cue": "听到句末停顿 / 该行字幕消失之后，再把素材切进去",
        "human_check": "闭眼只听声音播放一遍：素材出现的瞬间不应该有半个字被截断",
    },
}


def load_timing() -> dict:
    if TIMING_RULE_FILE.is_file():
        try:
            data = json.loads(TIMING_RULE_FILE.read_text(encoding="utf-8"))
            if data.get("stage_a"):
                return data
        except (OSError, ValueError):
            pass
    return dict(FALLBACK_TIMING)


STOP = set("的了是在有和就不也都与及对其这那之而或个我们你们他们可以什么怎么因为所以但是如果还很非常就吧啊呢着过被把让从向给并且一二三四五六七八九十这其中最更再又已将被把")


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def read_text(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gbk", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"无法识别文案编码：{path}")


def write_csv(path: Path, columns: list, rows: list) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in columns})


def read_csv(path: Path) -> list:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def split_sentences(text: str) -> list:
    return [s.strip() for s in re.split(r"[。！？!?；;\n]+", text) if s.strip()]


def grams(sentence: str) -> list:
    clean = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", sentence)
    return [clean[i:i + 2] for i in range(len(clean) - 1)
            if not any(ch in STOP for ch in clean[i:i + 2])]


def load_index(root: Path) -> list:
    """优先读整理后的清单；没有清单时现场扫 图片素材/ 与 视频素材/ 两个目录。"""
    list_csv = root / RECORD_DIR / "素材清单.csv"
    items = []
    if list_csv.is_file():
        for r in read_csv(list_csv):
            rel = r["源路径"].replace("\\", "/")
            mt = r["素材类型"]
            if mt in ("image", "video") and (rel.startswith("图片素材/") or rel.startswith("视频素材/")):
                parts = rel.split("/")
                items.append({"path": rel, "type": mt,
                              "folder": parts[1] if len(parts) > 2 else "",
                              "name": Path(rel).stem})
        if items:
            return items
    # 清单缺失或仍是整理前的旧清单：现场扫分类目录，不猜测、不编造路径
    for top, mt in (("图片素材", "image"), ("视频素材", "video")):
        folder = root / top
        if not folder.is_dir():
            continue
        for p in sorted(folder.rglob("*")):
            if p.is_file():
                rel = str(p.relative_to(root)).replace("\\", "/")
                parts = rel.split("/")
                items.append({"path": rel, "type": mt,
                              "folder": parts[1] if len(parts) > 2 else "", "name": p.stem})
    return items


def score(sentence: str, item: dict, gs: list) -> tuple:
    hay = (item["name"] + " " + item["folder"]).lower()
    hit = [g for g in gs if g in hay]
    folder_bonus = 3 if item["folder"] and item["folder"] in sentence else 0
    total = len(hit) * 2 + folder_bonus
    basis = ("2-gram命中:" + "|".join(hit[:6])) if hit else ""
    if folder_bonus:
        basis += ("；" if basis else "") + "分类命中:" + item["folder"]
    return total, basis


def main() -> int:
    ap = argparse.ArgumentParser(description="阶段 A：按文案配图片 / 视频片段候选")
    ap.add_argument("--root", required=True, help="已整理的素材库根目录")
    ap.add_argument("--script", required=True, help="文案 / 逐字稿 txt（阶段 A 不需要 ASR 时间戳）")
    ap.add_argument("--top", type=int, default=3, help="每句给几个候选，默认 3")
    ap.add_argument("--out", default="", help="输出目录，默认 <root>/_整理记录/配片")
    args = ap.parse_args()

    root = Path(args.root).expanduser().resolve()
    script = Path(args.script).expanduser().resolve()
    if not root.is_dir():
        return emit({"ok": False, "error": f"素材库目录不存在：{root}"}, 1)
    if not script.is_file():
        return emit({"ok": False, "error": f"文案文件不存在：{script}"}, 1)
    try:
        text = read_text(script)
    except ValueError as exc:
        return emit({"ok": False, "error": str(exc)}, 1)
    sentences = split_sentences(text)
    index = load_index(root)
    if not sentences:
        return emit({"ok": False, "error": "文案为空或未解析出句子"}, 2)

    out = Path(args.out).expanduser().resolve() if args.out else root / RECORD_DIR / "配片"
    out.mkdir(parents=True, exist_ok=True)
    cfg = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.is_file() else {}
    gaps = cfg.get("gaps", ["sfx", "sticker", "bgm"])
    gap_labels = cfg.get("gap_labels", {})
    timing = load_timing()
    rule_id = timing.get("rule_id", "KEYWORD_CUT_V1")
    sa = timing.get("stage_a", {})
    expr = sa.get("expression", "第 N 句（说到「<关键词>」时切入）")
    cue = sa.get("cue", "听到这一句说到关键词的瞬间把素材切进去；声音不动，素材静音铺画面")
    human_check = sa.get("human_check", "闭眼只听声音：口播必须连贯、没有被打断；再看画面：素材出现时正在说的就是它的内容")

    def hit_keyword(sent: str, item: dict) -> str:
        """素材文件名里与这句话共有的最长词，用来在清单里点明「说到哪个词时切」。"""
        clean = "".join(re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]", Path(item["path"]).stem))
        best = ""
        for n in (4, 3, 2):
            for i in range(max(1, len(clean) - n + 1)):
                g = clean[i:i + n]
                if len(g) == n and g in sent and len(g) > len(best):
                    best = g
        return best or "关键词"

    def after_sentence(si: int, kw: str = "关键词") -> str:
        return expr.replace("N", str(si)).replace("<关键词>", kw)

    rows, points, unmatched = [], [], []
    for si, sent in enumerate(sentences, 1):
        gs = grams(sent)
        scored = []
        for item in index:
            s, basis = score(sent, item, gs)
            if s > 0:
                scored.append((s, basis, item))
        scored.sort(key=lambda x: (-x[0], x[2]["path"]))
        best = scored[:max(1, args.top)]
        if not best:
            unmatched.append((si, sent))
        for rank, (s, basis, item) in enumerate(best, 1):
            _lic, _lt = rights_policy.resolve(item["path"], "unknown")
            _trusted = _lt.get("by") == "trusted_local"
            rows.append({
                "句子序号": si, "文案句子": sent, "语义锚点": sent[:20],
                "候选序号": rank, "候选素材": item["path"],
                "素材类型": "视频片段" if item["type"] == "video" else "图片素材",
                "分类目录": item["folder"], "推荐时长秒": "1.9",
                "插入时机": after_sentence(si, hit_keyword(sent, item)),
                "匹配分": s, "匹配依据": basis, "素材来源": "local_library",
                "授权状态": _lic, "时间轴状态": "no_asr_timeline",
                "状态": "suggested",
                "备注": ("内部自有素材，按 RIGHTS_POLICY_V1 免逐条确认；时长 1.9s 为基线建议值（1.7–2.4s），需人工确认"
                         if _trusted else
                         "时长 1.9s 为公司基线建议值（1.7–2.4s），需人工确认；外部/线上素材须核对许可后才可改 approved"),
            })
            points.append({
                "stage": "A", "timeline_ready": False,
                "sentence_index": si, "sentence": sent, "semantic_anchor": sent[:20],
                "type": "video" if item["type"] == "video" else "image",
                "source": item["path"],
                "source_in": None, "source_out": None, "target_in": None,
                "insert_after_sentence": si,
                "insert_at_keyword": hit_keyword(sent, item),
                "timing_rule": rule_id,
                "insert_timing_cue": after_sentence(si, hit_keyword(sent, item)) + "；" + cue,
                "duration": 1.9, "volume": 0, "fit": "fullscreen",
                "license_status": "unknown", "status": "suggested",
                "match_score": s, "match_basis": basis,
                "note": "无词级 ASR 时间戳，禁止写入 plan.json / 禁止构建工程；等阶段 B 用 select_inserts.py 重算时间轴",
            })
        if not best:
            rows.append({
                "句子序号": si, "文案句子": sent, "语义锚点": sent[:20],
                "候选序号": 0, "候选素材": "", "素材类型": "",                 "分类目录": "",
                "推荐时长秒": "", "插入时机": after_sentence(si),                "匹配分": 0, "匹配依据": "no_local_match",
                "素材来源": "none", "授权状态": "unknown",
                "时间轴状态": "no_asr_timeline", "状态": "gap",
                "备注": "本地库无语义命中：需人工补素材或登记外部候选，不得编造素材",
            })
    write_csv(out / CAND_CSV, CAND_COLS, rows)
    (out / POINTS_JSON).write_text(
        json.dumps({"stage": "A", "timeline_ready": False, "generated": datetime.now().isoformat(timespec="seconds"),
                    "script": str(script), "library": str(root), "count": len(points),
                    "timing_rule": rule_id,
                    "timing_note": "切入时机统一：声音不打断（素材静音铺画面），画面卡在该句说到关键词时；阶段 A 不给秒数，target_in 恒为 null",
                    "note": "语义候选，无时间轴；不得直接写入 plan.json 的 assets.insert_points",
                    "items": points}, ensure_ascii=False, indent=2), encoding="utf-8")

    # 剪辑员可直接执行的人读清单
    cut = ["# 剪辑清单（阶段 A · 语义候选）", "",
           f"- 文案：`{script}`", f"- 素材库：`{root}`",
           f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
           f"- 句子数：{len(sentences)}，有候选：{len(sentences) - len(unmatched)}，无候选：{len(unmatched)}", "",
           "> 本清单**不含时间轴**：AI 只给「这一句配什么素材」的候选。插入位置、时长、授权、是否采用，由剪辑员在剪辑器里确认。",
           "> 音效 / 贴纸 / BGM 本地库暂缺，AI 可另给外部候选并登记来源与许可，**不得静默下载或假定已授权**。", "",
           f"## ⏱ 统一要求 · {rule_id}（所有素材，无例外）", "",
           "> **声音不打断，画面卡关键词。**",
           f"> 时机判断：{cue}。",
           "> 素材一律静音铺画面（volume=0），口播原声全程不停、不被盖住；不要把素材自带声音放出来。",
           "> 画面切点要落在词边界上（说到关键词那一刻），不要切在词中间；也不必等整句读完才切。",
           "> 片头插入卡是唯一例外（放在第一句开口之前）。切回原片也尽量落在词边界。",
           f"> 自检：{human_check}。",
           f"> 阶段 A 没有秒数，所以清单用「{expr}」标注；不得按秒数猜插入点。阶段 B 条件齐备后由 `select_inserts.py` 用 ASR 词边界机器校验。", "",
           "## 逐句配片", ""]
    by_sentence = {}
    for r in rows:
        by_sentence.setdefault(r["句子序号"], []).append(r)
    for si, sent in enumerate(sentences, 1):
        cut += [f"### {si:02d} · {sent}", "",
                f"> ⏱ **切入时机：{after_sentence(si)}**（{cue}）。本句说到一半时不要切。", "",
                "| 优先 | 候选素材 | 类型 | 分类 | 建议时长 | 匹配依据 | 授权 | 采用 |",
                "|---|---|---|---|---|---|---|---|"]
        cand = [r for r in by_sentence.get(si, []) if r["状态"] == "suggested"]
        if not cand:
            cut.append("| — | ⚠ 本地库无命中，需补素材 / 外部候选 | — | — | — | — | — | ☐ |")
        for r in cand:
            cut.append(f"| {r['候选序号']} | `{r['候选素材']}` | {r['素材类型']} | {r['分类目录']} | "
                       f"{r['推荐时长秒']}s | {r['匹配依据']} | "
                       + ("内部自有（免确认）" if r["授权状态"] == "approved"
                          else f"{r['授权状态']}（待核对）") + " | ☐ |")
        cut.append("")
    cut += ["## 使用前必做", "",
            "1. 逐条看实际画面（图片打开看、视频片段看首帧与动态），确认语义匹配；文件名相似不等于画面合适。",
            "2. 确认授权与来源；`unknown` 一律不得改成 `approved`，除非有人核对过。",
            f"3. 按 {rule_id} 定切入时机：**声音不打断（素材静音铺画面），画面卡在这一句说到关键词的词边界上**；不按秒数猜、不切在词中间；确认时长，检查不盖住字幕、顶标题与人物脸。",
            "4. 需要时间轴 / 工程时，等词级 ASR 时间戳齐备后改走阶段 B 的 `select_inserts.py`。",
            f"5. 播放自检：{human_check}；有半句被截断就把切入点往后推到句末之后。", ""]
    (out / CUT_MD).write_text("\n".join(cut), encoding="utf-8")

    gap = ["# 配片缺口（显式登记，不编造、不静默补齐）", "",
           f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}", "",
           "## 1. 本地素材库缺口", ""]
    for g in gaps:
        gap.append(f"- **{gap_labels.get(g, g)}**：本地路径为空（`library-config.json` → `local_libraries.{g}`）→ 当前只能给外部候选 + 来源/许可登记")
    if not gaps:
        gap.append("- 无（本地库已齐备）")
    gap += ["", "外部素材政策：`mode=suggest_only`、`allow_auto_download=false`、",
            "`require_license_record=true`。AI 只能给候选名称 / 来源链接 / 许可信息，",
            "并写入 `外部素材登记表.csv`；许可不明一律 `unknown`。",
            "本地库以后补齐时，只需在 `library-config.json` 填路径并移出 `gaps`。", "",
            "## 2. 文案中本地库无命中的句子", ""]
    if unmatched:
        for si, sent in unmatched:
            gap.append(f"- 第 {si} 句：{sent}")
    else:
        gap.append("- 无（全部句子都有本地候选）")
    gap += ["", "## 3. 时间轴缺口", "",
            "- 当前无词级 ASR 时间戳 → 不含 `target_in`，不写 `plan.json`，不构建剪映工程。",
            f"- **切入时机不受影响**：{rule_id} 仍然生效，声音不打断、画面卡关键词；阶段 A 用「{expr}」表达，不按秒数猜。",
            f"- 阶段 A 的交付物是「清单」；等阶段 B 条件齐备，`select_inserts.py` 用 ASR 词边界机器校验切入点。", ""]
    (out / GAP_MD).write_text("\n".join(gap), encoding="utf-8")

    reg = out / REGISTER_CSV
    if not reg.is_file() and TEMPLATE.is_file():
        shutil.copy2(str(TEMPLATE), str(reg))

    return emit({"ok": True, "stage": "A", "sentences": len(sentences),
                 "local_assets": len(index), "candidates": len(points),
                 "unmatched_sentences": len(unmatched), "gaps": gaps,
                 "timeline_ready": False, "timing_rule": rule_id,
                 "rule_file_missing": bool(timing.get("missing_rule_file")),
                 "outputs": {"候选表": str(out / CAND_CSV), "剪辑清单": str(out / CUT_MD),
                             "缺口登记": str(out / GAP_MD), "候选JSON": str(out / POINTS_JSON),
                             "外部登记表": str(reg)},
                 "next": "AI 逐条看实际画面复核候选；人工确认语义 / 授权 / 插入位置后再执行；外部候选写入登记表"})


if __name__ == "__main__":
    raise SystemExit(main())
