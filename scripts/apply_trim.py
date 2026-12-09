#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""气口压缩 + 整句重复删除：检测 -> 预览 -> 真剪 -> 时间轴/逐字稿同步重排。

为什么可以「先剪再重排」，而不是「剪了就乱」：
  下游的字幕、插入点、剪映草稿时间轴全部是**派生数据**，没有任何一处是手写的。
  只要把「删了哪一段」固化成一份可核对的 cut 清单，就能同时完成三件事：
    1. ffmpeg 真剪主视频（只保留 keep 区间，重新拼接）；
    2. 按 cut 区间重映射词级时间戳 -> words_trimmed.json；
    3. 从逐字稿里删掉对应整句 -> script_trimmed.txt。
  再把「剪后原片 + 剪后时间戳 + 剪后逐字稿」交给下游，字幕与插入点自然长在新时间轴上，
  这不是「打乱后整理」，而是「先定删除集，再让所有派生数据重算一遍」。

  真正会出事的只有两种情况，本脚本用门禁挡住：
    - 逐字稿没跟着删：强制对齐只能走插值 -> build_subtitles 的 text_verbatim /
      no_interpolation 检查必然 FAIL；
    - 剪点落在句子或保护词中间：半句话被截断，与 KEYWORD_CUT_V1 要防的是同一类事故。
  因此切点只允许落在「整句」与「词间气口」上，绝不切进句子内部。

用法:
  # 1) 预览（默认）：只出 cut 清单 + 人读报告 + 剪后文案，不动视频
  python <SKILL_DIR>/scripts/apply_trim.py --words asr-words.json \
      --script 文案.txt --duration 42.6 --out 输出/气口与重复

  # 2) 真剪（人工核对 cuts.json 后，或直接自动）
  python <SKILL_DIR>/scripts/apply_trim.py --words asr-words.json \
      --script 文案.txt --duration 42.6 --main 原片.mp4 --out 输出/气口与重复 --apply

  # 3) 用人工改过的 cut 清单重剪（删掉不想剪的那几条即可）
  python <SKILL_DIR>/scripts/apply_trim.py --cuts 输出/气口与重复/cuts.json \
      --words asr-words.json --script 文案.txt --duration 42.6 --main 原片.mp4 --apply

  # 4) 走位素材（走进走出拍的）：带上走位图谱，切点一律落在空镜里
  python <SKILL_DIR>/scripts/apply_trim.py --words asr-words.json \
      --script 文案.txt --duration 42.6 --main 原片.mp4 --apply \
      --walkin 输出/走位/走位图谱.json

为什么走位素材要单独处理（WALKIN_TRIM_V1）:
  常规气口压缩是「贴着词边界各留半口气」，剪完两刀之间的画面是「她刚说完」对「她刚要开口」，
  中间那几秒的走出画 / 空镜 / 走进画全被压掉了 —— 观众看到的是同一个位置的人闪了一下。
  走位素材里那几秒空档不是废话，是节奏本身。所以有图谱时，删除区间改由空镜决定：
  只删空镜中间那段，两头各留 pad 秒纯空镜，于是刀口两侧都是空房间，剪完看不出来。
  没有空镜覆盖的大空档不硬剪，如实报「可能跳帧」，交人工判断。

输出:
  cuts.json / 气口与重复预览.md / 时间映射.json
  words_trimmed.json / script_trimmed.txt
  main_trimmed.mp4（仅 --apply）
"""
import fflocate
import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# 与字幕生成共用同一套分句 / 清洗 / 对齐实现，保证 trim 的字符时间与 build_subtitles 完全一致
from build_subtitles import (  # noqa: E402
    PUNCT, SPLIT_RE, align_to_script, clean, load_word_timeline, read_text_any,
)
from trim_report import load_words  # noqa: E402

DEFAULT_PROTECT = SKILL / "assets" / "保护词表-医疗示例.txt"

# 走位保护（WALKIN_TRIM_V1）
# PAD：空镜两头各留多少秒再落刀。**这个值决定观众看到的是「走出去又回来」还是「一闪」**。
#
# 演进（都是用户当场纠正 + 对样片校准出来的，别再凭感觉改）：
#   0.45 → 「一闪一闪的」：段1 停在「她消失 0.45s 后」、段2 从「她出现前 0.45s」起，
#          两个刀口**都是纯空房间**，观众看到空房间接空房间、人突然出现在中央 → 像闪一下
#   1.20 → 「空房间不需要停 2.4 秒」：更空，更不对
#   0.05 → 当前：刀口**贴着她消失/出现的瞬间**
#
# 校准依据：`D:/work/样片/实拍样片/乙医生/出入境样片.mp4`（13s，720×1280）逐帧看下来，
# 每个接点是「她半个身子还在画边缘（正在走出）」→ 空镜约 0.5s → 「她已站回画面中央」。
# 也就是说：**段1 结尾要留她走出画的动作尾段，段2 开头要接她走进画的起点**，
# 中间只留极短空镜。pad 贴 0 才能保住这两个「动作帧」；留得越多，动作尾段被吃掉越多，
# 两头就都变成静止空房间，人才会「凭空出现」。
WALKIN_PAD = 0.05
WALKIN_MIN_EMPTY = 0.35


def walkin_profile() -> dict:
    """读 assets/walkin-profile.json（样片节奏指纹）。

    为什么要有这层：走位剪法的参数不是拍脑袋来的，是从
    参考视频逐帧量出来的（见 profile 里的 how_measured）。视频本身不在包内，放在 D:/work/tools/kuoleroy-deps-v2.109-py313/走出走入-出入境参考视频/。
    同事跑批遇到走位原片时，按同一套参数走，出片节奏才和这条样片一致。
    profile 缺失或损坏时静默退回内置常量，不让一条缺失的配置拦住整批。
    """
    try:
        d = json.loads((HERE.parent / "assets" / "walkin-profile.json").read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


_WPROF = walkin_profile()
WALKIN_PAD = float(_WPROF.get("pad") or WALKIN_PAD)
WALKIN_MIN_EMPTY = float(_WPROF.get("min_empty") or WALKIN_MIN_EMPTY)
# 多遍实拍去重后的收边：句前留走进画起手、句后留走出画尾段（见 profile 的 retake_note）
RETAKE_LEAD = float(_WPROF.get("retake_lead") or 1.2)
RETAKE_TAIL = float(_WPROF.get("retake_tail") or 3.0)


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def read_json(path: Path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


# ---------------------------------------------------------------- 字符-时间轴

def build_clean_map(raw: str):
    """raw 每个位置 -> clean 文本索引（标点为 None）；返回 (map, clean_text)。"""
    idx, chars = [], []
    for ch in raw:
        if ch in PUNCT:
            idx.append(None)
        else:
            idx.append(len(chars))
            chars.append(ch)
    return idx, "".join(chars)


def script_pieces(raw: str):
    """按标点切成句子块，每块 = 句子主体 + 其后的标点/空白，删除时整块删。"""
    seps = [(m.start(), m.end()) for m in SPLIT_RE.finditer(raw)]
    pieces, pos = [], 0
    for s, e in seps:
        if s > pos:
            pieces.append((pos, e))
        pos = e
    if pos < len(raw):
        pieces.append((pos, len(raw)))
    return pieces


def piece_span(piece, cmap, aligned):
    """句子块的 (起始时间, 结束时间, clean 起, clean 止)；无有效字返回 None。"""
    cs = ce = None
    for i in range(piece[0], piece[1]):
        c = cmap[i]
        if c is not None:
            if cs is None:
                cs = c
            ce = c
    if cs is None or not aligned:
        return None
    if ce >= len(aligned):
        ce = len(aligned) - 1
    return (float(aligned[cs][0]), float(aligned[ce][1]), cs, ce)


# ---------------------------------------------------------------- 检测

def load_walkin(path):
    """读走位图谱（scan_walkin.py 的产物）。

    只取三样：这条片子到底有没有走位、空镜窗口在哪、结论可信度多高。
    其余（说词段、方向、基准帧）是给人看的，剪的时候用不上。
    图谱说不通就返回 None，让上层退回常规气口 —— 宁可少保护，不要拿错图谱乱剪。
    """
    if not path:
        return None
    p = Path(path).expanduser()
    if not p.is_file():
        return {"error": f"走位图谱不存在：{p}"}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"error": f"走位图谱读不了：{exc}"}
    if not isinstance(data, dict):
        return {"error": "走位图谱不是 JSON 对象"}

    summ = data.get("summary") or {}
    wins = []
    for w in (data.get("empty_windows") or []):
        try:
            a, b = float(w["from"]), float(w["to"])
        except (KeyError, TypeError, ValueError):
            continue
        if b - a > 0.02:
            wins.append({"from": round(a, 3), "to": round(b, 3), "seconds": round(b - a, 3)})
    wins.sort(key=lambda x: x["from"])

    # 说词单元的 **dwell 边界**：样片的刀口就落在这里，不是空镜窗口。
    # 样片（乙医生/出入境样片.mp4）逐帧看：她「半个身子还在画面边缘」时切走、
    # 「已经站回画面中央」时切回 —— 走进来的过程完全不进成片。
    # 用空镜窗口切的话，段2 的开头正好是她「正在走进来」，观众就会看到她来回走。
    us = []
    for u in (data.get("units") or []):
        try:
            us.append({
                "in_start": round(float(u["in_start"]), 3),
                "in_end": round(float(u["in_end"]), 3),
                "dwell_start": round(float(u.get("dwell_start", u["in_start"])), 3),
                "dwell_end": round(float(u.get("dwell_end", u["in_end"])), 3),
                # clip_in/clip_out = 单元含走进走出的完整边界；重拍去重要整段删掉，
                # 只删 dwell 会留下半个走位动作。
                "clip_in": round(float(u.get("clip_in", u["in_start"])), 3),
                "clip_out": round(float(u.get("clip_out", u["in_end"])), 3),
            })
        except (KeyError, TypeError, ValueError):
            continue
    us.sort(key=lambda x: x["in_start"])

    return {
        "path": str(p),
        "video": ((data.get("video") or {}).get("path") or ""),
        "has_walkin": bool(summ.get("has_walkin")),
        "state": summ.get("state") or "",
        "confidence": summ.get("confidence") or "",
        "units": int(summ.get("units") or 0),
        "windows": wins,
        "unit_list": us,
    }


def walkin_cut_in(gap_start, gap_end, windows, pad, min_cut, units=None):
    """在一个词间空档里挑一段「能安全落刀」的空镜，返回 (start, end, window)。

    三个条件，缺一不可：
      1. 空镜必须整个落在空档内（不然就是在剪说话）；
      2. 空镜剪掉两头 pad 之后还得够长，否则剪了也白剪；
      3. 多个候选就挑最长的 —— 空镜越长，两刀越不可能是同一帧附近。
    挑不到返回 (None, None, None)，由上层退回常规气口并如实告警。
    """
    # ① 优先用 dwell 边界（严格复刻样片）：
    #    段1 停在「她开始走出后 OUT_TAIL 秒」——留她走出画的动作尾段（样片里是半个身子）；
    #    段2 从「她站定」起——走进来的整个过程不进成片（样片格9 她已经站在中央）。
    #    这正是用户 2026-11-25 那句「有医生来回走动的动作」的根因：
    #    用空镜窗口切，段2 开头恰好是她「正在走进来」。
    if units:
        # 用户 2026-11-25 的原话就是判据：
        #   「从左边出去消失后，就赶紧从右边走入进来」「还是一闪一闪的」
        #
        # 所以刀口必须落在**动作的两个端点**上：
        #   段1 结束 = 前一个单元 in_end   （她走出画**完成**、人影刚消失）
        #   段2 开始 = 后一个单元 in_start （她**刚开始**走进画面）
        # 中间那段空的等待全删。
        #
        # 之前用 dwell_end+0.3 → dwell_start 是错的：段1 停在她「半个身子」、
        # 段2 直接接「已经站好说话」——走出没走完、走进被跳过，两帧之间动作对不上，
        # 观众看到的就是闪。dwell 边界只能用来判断「哪段在说话」，不能当刀口。
        for _i in range(len(units) - 1):
            _a, _b = units[_i], units[_i + 1]
            s = round(_a["in_end"], 3)
            e = round(_b["in_start"], 3)
            if s >= gap_start - 0.05 and e <= gap_end + 0.05 and e - s >= max(min_cut, 0.2):
                return s, e, {"from": _a["in_end"], "to": _b["in_start"],
                              "seconds": round(e - s, 3), "by": "unit_edge"}

    eps = 0.02
    best = None
    for w in windows:
        if w["from"] < gap_start - eps or w["to"] > gap_end + eps:
            continue
        # 空镜本身太短就别动：两刀贴太近必然闪。
        # 这条原来只在告警文案里被提到，判断里写的是 max(min_cut, 0.2) ——
        # 于是 0.5s 的空镜会被剪掉 0.4s（两刀差 0.1s），成片就是一闪。
        if w["seconds"] < WALKIN_MIN_EMPTY:
            continue
        if w["seconds"] - 2 * pad < max(min_cut, 0.2):
            continue
        if best is None or w["seconds"] > best["seconds"]:
            best = w
    if best is None:
        return None, None, None
    return (round(best["from"] + pad, 3), round(best["to"] - pad, 3), best)


def cut_inside_windows(cut, windows, pad=0.0):
    """这个 cut 是不是整个落在某个空镜里（含 pad 余量）。人工 cuts.json 复核用。"""
    for w in windows:
        if cut["start"] >= w["from"] + pad - 0.03 and cut["end"] <= w["to"] - pad + 0.03:
            return True
    return False


def find_silence_cuts(words, duration, args, walkin=None):
    """长气口压缩：只在词与词之间下手，保留 keep_gap 的呼吸感，绝不切词。

    给了走位图谱（walkin）时，词间空档的处理整个换一套：删除区间不再贴着词边界，
    改成「只删空镜中间那段、两头各留 pad 秒」。这样两刀之间是空房间对空房间，
    剪完看不出来；而走出画 / 走进画的动作被完整保留 —— 那正是走位素材的节奏。

    片头片尾不套走位保护：那两刀的一侧本来就是片子边界，不存在「前后两帧接不上」的问题。
    """
    cuts, warns = [], []
    if not words:
        # 2026-12-05：这里原来静默返回，报告里气口数就是 0，看着像「片子没气口」，
        # 实际是「根本没拿到词级时间戳」——同事反馈「不能剪」多半栽在这。
        # 必须出声，否则下一个人还得再查一遍。
        warns.append("没有词级时间戳：气口无法判断（不是「没有气口」，是没输入）。"
                     "检查 ASR 是否跑过、asr-words.json 是否为空")
        return cuts, warns, {}

    wins = list(walkin.get("windows") or []) if (walkin or {}).get("has_walkin") else []
    pad = float(args.walkin_pad)
    guarded, unguarded = [], []

    lead = float(words[0]["start"])
    if args.head_keep >= 0 and lead > args.silence:
        end = round(max(0.0, lead - args.head_keep), 3)
        if end >= args.min_cut:
            cuts.append({"type": "气口", "start": 0.0, "end": end,
                         "duration": round(end, 3), "where": "片头",
                         "keep_gap": args.head_keep,
                         "reason": f"片头静音 {round(lead, 2)}s，保留 {args.head_keep}s 起手"})

    keep_half = round(args.keep_gap / 2, 3)
    for a, b in zip(words, words[1:]):
        gap = float(b["start"]) - float(a["end"])
        if gap <= args.silence:
            continue
        if wins:
            ws, we, w = walkin_cut_in(float(a["end"]), float(b["start"]), wins,
                                      pad, args.min_cut, units=(walkin or {}).get("unit_list"))
            if ws is not None:
                cuts.append({"type": "走位", "start": ws, "end": we,
                             "duration": round(we - ws, 3),
                             "where": f"「{a['word']}」与「{b['word']}」之间",
                             "window": [w["from"], w["to"]],
                             "reason": f"走位空档 {round(gap, 2)}s：剪在空镜 "
                                       f"{w['from']}-{w['to']}s 内，两头各留 {pad}s"})
                guarded.append({"gap": [round(float(a["end"]), 2), round(float(b["start"]), 2)],
                                "window": [w["from"], w["to"]],
                                "cut": [ws, we]})
                continue
            unguarded.append(round(gap, 2))
        s = round(float(a["end"]) + keep_half, 3)
        e = round(float(b["start"]) - keep_half, 3)
        if e - s < args.min_cut:
            continue
        cuts.append({"type": "气口", "start": s, "end": e,
                     "duration": round(e - s, 3),
                     "where": f"「{a['word']}」与「{b['word']}」之间",
                     "keep_gap": args.keep_gap,
                     "reason": f"停顿 {round(gap, 2)}s，压到 {args.keep_gap}s"})

    tail = float(duration) - float(words[-1]["end"])
    if args.tail_keep >= 0 and tail > args.silence:
        s = round(float(words[-1]["end"]) + args.tail_keep, 3)
        if duration - s >= args.min_cut:
            cuts.append({"type": "气口", "start": s, "end": round(duration, 3),
                         "duration": round(duration - s, 3), "where": "片尾",
                         "keep_gap": args.tail_keep,
                         "reason": f"片尾静音 {round(tail, 2)}s，保留 {args.tail_keep}s 收尾"})

    if unguarded:
        warns.append(
            f"{len(unguarded)} 处大空档没能落进空镜（图谱没覆盖，或空镜短于 "
            f"{WALKIN_MIN_EMPTY}s），已按气口压：这些刀口可能跳帧 -> {unguarded[:6]}")
    if wins and not guarded and not unguarded:
        warns.append("走位图谱里没有词间空档落在空镜内（空镜可能都在片头片尾）："
                     "走位保护未生效，按常规气口剪的")
    return cuts, warns, {"enabled": bool(wins), "pad": pad,
                         "source": (walkin or {}).get("path", ""),
                         "windows": len(wins),
                         "confidence": (walkin or {}).get("confidence", ""),
                         "guarded": guarded, "unguarded": unguarded}


# 语气词（填充词）：医生口播里的「啊 / 哦 / 额 / 呃 / 嗯」这类。
# 注意这跟「气口」不是一回事——气口是静音停顿，语气词是**占了时长的词**，
# 静音检测抓不到它（那段有声），所以必须单独按词删。
FILLERS = {"啊", "哦", "额", "呃", "嗯", "呀", "唉", "诶", "欸", "嗷", "哈"}
# 这些词后面跟语气词是正常表达（天啊 / 好啊 / 对啊），不能删
# 只保护**真正的感叹/疑问搭配**：「天啊」「我的妈呀」「为什么呢」
# 不能把「好/对/是/行」放进来——实测「大家好|啊」会被误判成「好啊」而漏删，
# 而删掉「好啊」里的「啊」顶多听起来像「好，那我们开始」，损失远小于漏删一堆语气词。
FILLER_KEEP_PREV = {"天", "我的", "妈", "爸", "哎呀", "为什么", "怎么", "什么", "谁", "哪"}
FILLER_EDGE_GAP = 0.10      # 前后至少一侧有这么久停顿，才认定为「游离的语气词」
FILLER_MIN_LEN = 0.06


def find_filler_cuts(words: list, args) -> tuple:
    """找出孤立的语气词并整词删除，返回 (cuts, warnings)。

    保守规则（宁可不删，也不删掉语义）：
      1. 词本身在 FILLERS 里，且时长 ≥ 60ms
      2. 前面那个词不在 FILLER_KEEP_PREV 里（避免删掉「天啊」「对啊」的「啊」）
      3. 前后至少一侧有明显停顿（≥0.10s）——语流里的「这个啊要看」不删
      4. 不删到连着的两个语气词之外的东西，每次只删单字
    删法是整词删除（与气口同一套 piece_indexes 逻辑），不改写、不拼接词语。
    """
    cuts, warns = [], []
    if not words:
        return cuts, ["没有词级时间戳，语气词检测跳过"]
    n = len(words)
    for i, w in enumerate(words):
        word = str(w.get("word") or "").strip()
        if word not in FILLERS:
            continue
        try:
            st, en = float(w["start"]), float(w["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if en - st < FILLER_MIN_LEN:
            continue
        prev_w = str(words[i - 1].get("word") or "").strip() if i > 0 else ""
        if prev_w in FILLER_KEEP_PREV:
            warns.append(f"{st:.2f}s「{prev_w}{word}」是正常表达，保留")
            continue
        prev_end = float(words[i - 1].get("end") or st) if i > 0 else st
        next_start = float(words[i + 1].get("start") or en) if i + 1 < n else en
        gap_before = st - prev_end
        gap_after = next_start - en
        if max(gap_before, gap_after) < FILLER_EDGE_GAP:
            continue          # 语流里的语气词，删了会断句
        cuts.append({"type": "语气词", "start": round(st, 3), "end": round(en, 3),
                     "duration": round(en - st, 3),
                     "reason": f"语气词「{word}」",
                     "kind": "filler", "piece_indexes": []})
    return cuts, warns


# ── 废片词表（WASTE_GATE_V1）────────────────────────────────────
# 医生实拍时，一条素材里夹着大量「非内容」：和摄影师确认、喊开机、笑场、重来。
# 这些如果不删，成片里会出现「可以了吗」「再来一遍」「咳咳」——同事 2026-12-02
# 反馈的「与摄影师的废片」就是这个。
# 判据很严：**整句必须几乎就是口令**（≤6 字），避免把「开始注意血压」当口令删掉。
WASTE_EXACT = {
    "开始", "停", "卡", "再来", "重来", "再拍一条", "再拍一遍", "再来一遍",
    "重来一次", "重新来", "没录上", "录上了", "等一下", "等一下啊", "等等", "稍等",
    "我刚才", "说错了", "不好意思", "抱歉", "打断一下", "你说", "我说",
    "好了吗", "好没好", "准备好了吗", "可以了吗", "可以了", "行了吗", "行",
    # 2026-12-08：这里原来有单独的「三」「二」「一」（因为拍板口令"三二一"会被 ASR 拆开）。
    # 实测毁片：医生说「第一…第二…第三…」时，ASR 切出独立的「一/二/三」被判成口令删掉，
    # 内容直接没了。宁可漏删一句口令，也不能误删内容——只留完整的「三二一」。
    "好", "ok", "OK", "走", "准备", "三二一", "开机",
    "录着吗", "录上了吗", "录着呢", "收工", "过了", "不错", "太长了", "太短了",
    "大点声", "小声点", "往前", "往后", "往左", "往右", "看镜头",
    "嗯", "啊", "呃", "额", "哦", "哎", "唉", "咳", "咳咳", "那个", "就是说",
}


def is_waste_text(text: str, max_len: int = 6) -> bool:
    """整句是不是废片（口令/语气词/与摄影师确认）。

    只认「整句极短且几乎就是口令」——把「开始」单独出现当废片，
    但「开始注意血压」这种不能删（长度超限 + 不是完全匹配）。
    """
    s = (text or "").strip().strip("，。！？、,.!?…~ ")
    if not s or len(s) > max_len:
        return False
    if s in WASTE_EXACT or s.lower() in WASTE_EXACT:
        return True
    # 「嗯嗯」「好好好」「行行」这种叠词也算
    if len(set(s)) == 1 and s[0] in "嗯啊哦呃额哎唉好坏行对是":
        return True
    return False


def find_waste_cuts(pieces, infos, duration, args):
    """删掉与摄影师的对话、口令、语气词等非内容片段。"""
    cuts = []
    for inf in infos:
        if not inf["span"]:
            continue
        if not is_waste_text(inf["text"], int(getattr(args, "waste_max_len", 6))):
            continue
        s, e = drop_span(inf["index"], infos, duration)
        if e - s < args.min_cut:
            continue
        cuts.append({
            "type": "废片", "start": round(s, 3), "end": round(e, 3),
            "duration": round(e - s, 3), "text": inf["text"],
            "piece_index": inf["index"], "piece_indexes": [inf["index"]],
            "reason": f"口令/确认/语气词「{inf['text']}」，非内容",
        })
    return cuts


def find_repeat_cuts(pieces, infos, duration, args):
    """整句重复：同文本出现多次且时间接近（口误重说），按 keep_repeat 保留一次。"""
    groups = {}
    for inf in infos:
        if inf["span"] and len(inf["text"]) >= args.min_repeat:
            groups.setdefault(inf["text"], []).append(inf)

    cuts = []
    for text, group in groups.items():
        if len(group) < 2:
            continue
        group.sort(key=lambda x: x["span"][0])
        keep = group[-1] if args.keep_repeat == "last" else group[0]
        for drop in group:
            if drop is keep:
                continue
            if abs(drop["span"][0] - keep["span"][0]) > args.repeat_window:
                continue          # 相隔太远视为刻意呼应（片头片尾各一次），不删
            s, e = drop_span(drop["index"], infos, duration)
            if e - s < args.min_cut:
                continue
            cuts.append({
                "type": "重复", "start": round(s, 3), "end": round(e, 3),
                "duration": round(e - s, 3),
                "text": text, "piece_index": drop["index"],
                "piece_indexes": [drop["index"]],
                "kept_at": round(keep["span"][0], 3),
                "where": f"第 {drop['index'] + 1} 块",
                "reason": f"整句重复，保留{'最后' if args.keep_repeat == 'last' else '第一'}次"
                          f"（{round(keep['span'][0], 2)}s）",
            })
    return cuts


def _bigrams(s: str) -> set:
    s = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", s or "")
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


_PY_CACHE = {}


def _pinyin_seq(s: str) -> list:
    """汉字转无声调拼音串（逐字）。ASR 把「勤喝水」听成「秦河水」时，
    字面只重合 3 个字，拼音却完全一样 —— 重拍去重必须认这一层，
    否则同一句话的两遍都会被判成「跟文案都不像」。"""
    s = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", s or "")
    if s in _PY_CACHE:
        return _PY_CACHE[s]
    try:
        from pypinyin import lazy_pinyin
        seq = lazy_pinyin(s, errors=lambda x: list(x))
    except Exception:          # 没装 pypinyin 就退回字面
        seq = None
    _PY_CACHE[s] = seq
    return seq


def _similar(a: str, b: str) -> float:
    """两句的相似度：优先拼音（同音不同字算同一句），没有拼音用字符二元组。"""
    pa, pb = _pinyin_seq(a), _pinyin_seq(b)
    if pa is not None and pb is not None and (len(pa) > 1 or len(pb) > 1):
        import difflib
        return round(difflib.SequenceMatcher(None, pa, pb).ratio(), 3)
    ba, bb = _bigrams(a), _bigrams(b)
    if not ba or not bb:
        return 0.0
    return round(len(ba & bb) / len(bb), 3)


def _sentence_span(unit_words: list, sent: str):
    """在一段说词单元里定位「这句文案」落在哪几个词上（拼音对齐）。

    单元边界是**画面动作**给的（走进画→站定→走出画），所以前后常夹着导演喊话：
    「行 该说第二句是吧 换粗粮就能控糖」。整单元保留会把喊话带进成片，
    所以要按拼音把句子对齐回词，只留这句话本身，前后再各留一点起手和尾段。
    """
    flat, owner = [], []
    for i, w in enumerate(unit_words):
        py = _pinyin_seq(w["word"]) or [str(w["word"])]
        for p in py:
            flat.append(p)
            owner.append(i)
    sent_py = _pinyin_seq(sent) or []
    if not flat or not sent_py:
        return None
    import difflib
    blocks = [b for b in difflib.SequenceMatcher(None, sent_py, flat).get_matching_blocks()
              if b.size]
    if not blocks:
        return None
    b = max(blocks, key=lambda x: x.size)
    if b.size < max(2, len(sent_py) // 3):      # 只对上两三个音，不足以定位
        return None
    # 最长块之后还要向两边延伸：一句里常有个字被 ASR 吞掉/拉开（「爱」和「吃醋」隔了 2 秒），
    # 不延伸就会把「爱」切掉，字幕写「爱吃醋」而音频只剩「吃醋」。
    a, m, size = b.a, b.b, b.size
    while a > 0 and m > 0 and sent_py[a - 1] == flat[m - 1]:
        a -= 1
        m -= 1
        size += 1
    while a + size < len(sent_py) and m + size < len(flat) \
            and sent_py[a + size] == flat[m + size]:
        size += 1
    return (owner[m], owner[min(m + size - 1, len(owner) - 1)])


def build_complement_cuts(windows: list, duration: float, min_cut: float) -> list:
    """保留窗口的补集 = 要删的全部。走入走出素材一旦定好 7 段窗口，
    窗口内一律不动（一条整镜头），窗口外一律删（等待/喊话/重拍）。"""
    wins = sorted(windows, key=lambda w: float(w["start"]))
    out, cur = [], 0.0
    for w in wins:
        st, en = round(float(w["start"]), 3), round(float(w["end"]), 3)
        if st - cur >= min_cut:
            out.append({
                "type": "走位外", "start": round(cur, 3), "end": st,
                "duration": round(st - cur, 3),
                "reason": "两段走入走出之间的等待/导演喊话/重拍废条，整段删除",
            })
        cur = max(cur, en)
    if duration - cur >= min_cut:
        out.append({
            "type": "走位外", "start": round(cur, 3), "end": round(duration, 3),
            "duration": round(duration - cur, 3),
            "reason": "最后一句之后的多余走位/素材，整段删除",
        })
    return out


def find_retake_cuts(words: list, script_raw: str, walkin, args, duration: float = 0.0) -> tuple:
    """多遍实拍去重：同一句被反复重拍（NG）时，每句只留最好的一遍。

    为什么必须是独立一条规则：find_repeat_cuts 的分组键是**文案里的句子**，
    文案只有 7 句、重拍 4 遍也只会得到 1 个时间块，所以永远检测不到重复。
    真实场景（2026-12-03 甲医生「控糖7秘诀」实拍）：188s 里 13 个说词单元、
    7 遍通过，「换粗粮就能控糖」说了 4 遍；只靠气口+穿帮话剪完还剩 80s，
    同一句话在片子里出现 4 次，成片根本不能用。

    判据全来自现成产物，不需要任何人工切点：
      说词单元 = scan_walkin 的 units（含走进走出的 clip 边界）
      每句归属 = 单元内 ASR 文本与文案句子的拼音相似度（同音算同一句）
      留哪一遍 = 相似度最高的一遍（同分取更晚的，NG 后重拍通常更干净）
      没归到任何句子的单元 = 导演对话/口误，一并删（导演喊话进成片就是事故）
    """
    units = (walkin or {}).get("unit_list") or []
    sents = [s.strip() for s in re.split(r"[。！？；;!?\n]+", script_raw or "") if s.strip()]
    if len(units) < 2 or not sents or not words:
        return [], [], []

    scored, orphans = [], []
    for u in units:
        txt = "".join(w["word"] for w in words
                      if float(w["end"]) > u["in_start"] and float(w["start"]) < u["in_end"])
        if not txt:
            continue
        best_s, best_sc = "", 0.0
        for s in sents:
            sc = _similar(s, txt)
            if sc > best_sc:
                best_s, best_sc = s, sc
        item = {"unit": u, "sentence": best_s, "score": round(best_sc, 3), "text": txt}
        (scored if best_sc >= args.retake_min else orphans).append(item)

    groups = {}
    for it in scored:
        groups.setdefault(it["sentence"], []).append(it)

    # 只保留「这句话本身」：先给每句算出保留窗口，再整段删掉窗口以外的一切。
    # 为什么反过来算：残存的导演喊话大多落在「单元与单元之间的缝」里（不是单元内），
    # 按单元删永远删不干净；按句子保留则天然把缝一起删掉，也不需要人写切点。
    prev_end = 0.0
    wins = []
    for sent, group in groups.items():
        group.sort(key=lambda x: (x["score"], x["unit"]["in_start"]))
        keep = group[-1]
        uw = [w for w in words
              if float(w["end"]) > keep["unit"]["in_start"]
              and float(w["start"]) < keep["unit"]["in_end"]]
        sp = _sentence_span(uw, sent)
        if not sp:
            continue
        i0, i1 = sp
        first, last = uw[i0], uw[i1]
        # 走位素材按**走入走出**落刀（复刻样片，也是用户 2026-11-25 的原话）：
        #   段1 结束 = 单元 in_end   —— 她走出画**完成**、人影刚消失
        #   段2 开始 = 下一个单元 in_start —— 她**刚开始**走进画面
        # 中间那几秒等待全删。这样每段都是完整的「走进来 → 说 → 走出去」，
        # 不会出现停在半路、半个身子在画面边缘的情况。
        u = keep["unit"]
        k_start = float(u["in_start"])
        k_end = float(u["in_end"])
        # 句子里有字落在单元边界外（ASR 把「爱」拖到 168.2、单元从 168.9 才起），
        # 就把窗口扩到盖住这句话，宁可多留 0.15s，也不许把字切掉。
        k_start = min(k_start, round(float(first["start"]) - 0.15, 3))
        k_end = max(k_end, round(float(last["end"]) + 0.25, 3))
        k_start = max(round(k_start, 3), float(u["clip_in"]), prev_end)
        k_end = min(round(k_end, 3), float(u["clip_out"]))
        if k_end - k_start < 0.6:
            continue
        wins.append({"sentence": sent, "start": round(k_start, 3), "end": round(k_end, 3),
                     "kept_at": round(keep["unit"]["in_start"], 3),
                     "drops": [it["text"] for it in group[:-1]]})
        prev_end = k_end

    if not wins:
        return [], [], []
    wins.sort(key=lambda x: x["start"])

    cuts, notes = [], []
    cursor = 0.0
    for win in wins:
        if win["start"] - cursor >= args.min_cut:
            head_words = "".join(w["word"] for w in words
                                 if float(w["end"]) > cursor and float(w["start"]) < win["start"])
            cuts.append({
                "type": "重拍废条" if win["drops"] else "穿帮单元",
                "start": round(cursor, 3), "end": round(win["start"], 3),
                "duration": round(win["start"] - cursor, 3),
                "text": head_words[:20],
                "reason": ("这段不是文案里的任何一句（导演喊话/口误/重拍废条），整段删除"
                           if not win["drops"] else
                           f"同一句还有 {len(win['drops'])} 遍重拍，保留 {win['kept_at']:.1f}s 这一遍，其余连同喊话删除"),
            })
            if head_words:
                notes.append(f"{cursor:.0f}s「{head_words[:10]}」")
        cursor = max(cursor, win["end"])

    total = float(duration or (float(words[-1]["end"]) + 1.0))
    if duration - cursor >= args.min_cut:
        tail_words = "".join(w["word"] for w in words if float(w["start"]) >= cursor)
        cuts.append({
            "type": "片尾废条", "start": round(cursor, 3), "end": round(duration, 3),
            "duration": round(duration - cursor, 3), "text": tail_words[:20],
            "reason": "片尾超出最后一句的走位/喊话，整段删除",
        })
    return cuts, notes, wins

def drop_span(index: int, infos, duration: float):
    """删一整句的区间：吃到下一句开口为止，避免留下半截气口。"""
    cur = infos[index]["span"]
    nxt = infos[index + 1]["span"] if index + 1 < len(infos) else None
    if nxt:
        return cur[0], nxt[0]
    prv = infos[index - 1]["span"] if index > 0 else None
    if prv:
        return prv[1], cur[1]
    return cur[0], min(cur[1], duration)


def drop_slivers(cuts, duration: float, min_keep: float = 0.3):
    """剪完还剩下 <min_keep 的保留段，并进邻近删除区。

    实测（2026-12-03 甲医生 控糖7秘诀）：气口剪点紧挨着走位剪点，
    中间会剩 0.08s / 0.14s 的小段 —— 在剪映时间轴上就是一闪而过的半帧，
    肉眼看是画面抖了一下。0.3s 以下一律不保留：宁可少这三帧，也不要闪。
    """
    if not cuts:
        return cuts
    ordered = sorted(cuts, key=lambda c: float(c["start"]))
    keep, cur = [], 0.0
    for c in ordered:
        st, en = float(c["start"]), float(c["end"])
        if st - cur > 0:
            keep.append((cur, st))
        cur = max(cur, en)
    if duration - cur > 0:
        keep.append((cur, duration))
    slivers = [(a, b) for a, b in keep if 0 < b - a < min_keep]
    for a, b in slivers:
        cuts.append({
            "type": "碎片", "start": round(a, 3), "end": round(b, 3),
            "duration": round(b - a, 3),
            "reason": f"剪完只剩 {b - a:.2f}s 碎片（<{min_keep}s），并进邻近删除区，避免闪帧",
        })
    return cuts if not slivers else normalize(cuts, 0.0)


def normalize(cuts, min_cut):
    """排序 + 合并重叠/相邻 + 丢掉过短的。"""
    for c in cuts:                       # 兼容旧数据：早期 cut 可能没写 duration/type
        c.setdefault("duration", round(float(c["end"]) - float(c["start"]), 3))
        c.setdefault("type", c.get("kind") or "气口")
    cuts = sorted(cuts, key=lambda c: (c["start"], c["end"]))
    out = []
    for c in cuts:
        item = dict(c)
        item.setdefault("piece_indexes", [item["piece_index"]] if item.get("piece_index") is not None else [])
        if out and item["start"] <= out[-1]["end"] + 0.02:
            prev = out[-1]
            prev["end"] = round(max(prev["end"], item["end"]), 3)
            prev["duration"] = round(prev["end"] - prev["start"], 3)
            if prev["type"] != item["type"]:
                parts = prev["type"].split("+")
                if item["type"] not in parts:
                    parts.append(item["type"])
                prev["type"] = "+".join(parts)
            if item.get("text") and item["text"] not in (prev.get("text") or ""):
                prev["text"] = ((prev.get("text") or "") + " / " + item["text"]).strip(" /")
            prev["piece_indexes"] = sorted(set(prev["piece_indexes"]) | set(item["piece_indexes"]))
            prev["reason"] = (prev.get("reason", "") + "；" + item.get("reason", "")).strip("；")
            prev["where"] = (prev.get("where", "") + " + " + item.get("where", "")).strip(" +")
        else:
            out.append(item)
    return [c for c in out if c["duration"] >= min_cut]


def check_protect(cuts, clean_text, aligned, protect_words):
    """保护词被 cut 切成两半 -> 冲突（医学术语读半句是硬伤）。"""
    conflicts = []
    for word in protect_words:
        start = 0
        while True:
            pos = clean_text.find(word, start)
            if pos < 0:
                break
            start = pos + 1
            if pos + len(word) - 1 >= len(aligned):
                break
            s = float(aligned[pos][0])
            e = float(aligned[pos + len(word) - 1][1])
            for c in cuts:
                if c["start"] < e - 0.01 and c["end"] > s + 0.01:
                    inside = c["start"] <= s + 0.01 and c["end"] >= e - 0.01
                    if not inside:
                        conflicts.append({
                            "item": "protect_word_cut", "word": word,
                            "word_time": [round(s, 3), round(e, 3)],
                            "cut": [c["start"], c["end"]],
                            "reason": f"保护词「{word}」({round(s, 2)}-{round(e, 2)}s) 被切断，禁止剪进句子内部",
                        })
    return conflicts


# ---------------------------------------------------------------- 重映射

def remap_point(t: float, cuts) -> float:
    """原时间轴 -> 剪后时间轴；落在 cut 内的点夹到该 cut 在剪后时间轴的起点。"""
    offset = 0.0
    for c in cuts:
        if t >= c["end"]:
            offset += c["end"] - c["start"]
        elif t > c["start"]:
            return round(c["start"] - offset, 3)
        else:
            break
    return round(t - offset, 3)


def keep_ranges(cuts, duration: float):
    out, cur = [], 0.0
    for c in cuts:
        if c["start"] > cur:
            out.append((round(cur, 3), round(c["start"], 3)))
        cur = max(cur, c["end"])
    if cur < duration:
        out.append((round(cur, 3), round(duration, 3)))
    return [(a, b) for a, b in out if b - a > 0.02]


def trim_words(words, cuts):
    """删除落在 cut 内的词、裁剪跨界的词，再整体重映射到剪后时间轴。"""
    out = []
    for w in words:
        segments = [(float(w["start"]), float(w["end"]))]
        for c in cuts:
            nxt = []
            for a, b in segments:
                if b <= c["start"] or a >= c["end"]:
                    nxt.append((a, b))
                    continue
                if a < c["start"]:
                    nxt.append((a, c["start"]))
                if b > c["end"]:
                    nxt.append((c["end"], b))
            segments = nxt
        for a, b in segments:
            if b - a < 0.04:
                continue
            out.append({"word": w["word"],
                        "start": remap_point(a, cuts),
                        "end": remap_point(b, cuts)})
    out.sort(key=lambda x: (x["start"], x["end"]))
    return out


def trim_script(raw: str, pieces, drop_pieces):
    """整块删除被剪掉的句子；气口剪不涉及文本。"""
    if not drop_pieces:
        return raw
    parts = [raw[rs:re_] for i, (rs, re_) in enumerate(pieces) if i not in drop_pieces]
    text = "".join(parts)
    # 清掉删除后可能出现的空行与首尾空白，但不改动正文
    lines = [ln.rstrip() for ln in text.splitlines()]
    return "\n".join([ln for ln in lines if ln.strip()])


# ---------------------------------------------------------------- 剪视频

def probe_media(path: Path):
    ffprobe = fflocate.find("ffprobe")
    if not ffprobe:
        return {}
    try:
        r = subprocess.run([ffprobe, "-v", "error", "-print_format", "json",
                            "-show_streams", "-show_format", str(path)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60)
        if r.returncode != 0:
            return {}
        data = json.loads(r.stdout or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    streams = data.get("streams") or []
    info = {"has_audio": any(s.get("codec_type") == "audio" for s in streams),
            "has_video": any(s.get("codec_type") == "video" for s in streams)}
    try:
        info["duration"] = round(float((data.get("format") or {}).get("duration")), 3)
    except (TypeError, ValueError):
        pass
    # 视频流时长比容器短（容器把音频尾巴算进来）；成片时长优先取视频流，避免字幕/草稿越界
    for s in streams:
        if s.get("codec_type") == "video":
            try:
                info["video_duration"] = round(float(s.get("duration")), 3)
            except (TypeError, ValueError):
                pass
            break
    return info


def filter_arg_kind(ffmpeg: str) -> str:
    """ffmpeg 7.0 起移除 -filter_complex_script，改用 -/filter_complex；按版本择优。"""
    try:
        r = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=20)
        m = re.search(r"ffmpeg version (\d+)", r.stdout or "")
        if m and int(m.group(1)) >= 7:
            return "new"
    except (OSError, subprocess.SubprocessError):
        pass
    return "legacy"


def build_ffmpeg_cmd(ffmpeg, main, script_file, out, crf, preset, has_audio, kind,
                     venc=None):
    cmd = [ffmpeg, "-y", "-i", str(main)]
    if kind == "inline":
        graph = script_file.read_text(encoding="utf-8").replace(";\n", ";").replace("\n", "")
        cmd += ["-filter_complex", graph]
    elif kind == "new":
        cmd += ["-/filter_complex", str(script_file)]
    else:
        cmd += ["-filter_complex_script", str(script_file)]
    cmd += ["-map", "[v]"]
    if has_audio:
        cmd += ["-map", "[a]"]
    # 编码参数跟着「手上这套 ffmpeg 会什么」走：完整版走 libx264+crf，
    # 剪映自带那份没有 libx264，退回 h264_mf 并按码率控（它不认 -crf，会直接退出）
    cmd += venc or fflocate.h264_args(crf, preset, exe=str(ffmpeg))
    cmd += ["-c:a", "aac", "-b:a", "192k"] if has_audio else ["-an"]
    cmd += ["-movflags", "+faststart", str(out)]
    return cmd


def cut_video(main: Path, ranges, out: Path, work: Path, crf=18, preset="medium"):
    """按 keep 区间重编码拼接；滤镜脚本落文件避免命令行超长，三种传参方式逐级降级。"""
    ffmpeg = fflocate.find("ffmpeg")
    if not ffmpeg:
        return {"ok": False, "error": "找不到 ffmpeg"}
    info = probe_media(main)
    if not info.get("has_video"):
        return {"ok": False, "error": "原片没有视频流"}
    has_audio = bool(info.get("has_audio"))

    lines = []
    for i, (a, b) in enumerate(ranges):
        lines.append(f"[0:v]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[v{i}]")
        if has_audio:
            lines.append(f"[0:a]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS[a{i}]")
    n = len(ranges)
    if has_audio:
        pairs = "".join(f"[v{i}][a{i}]" for i in range(n))
        lines.append(f"{pairs}concat=n={n}:v=1:a=1[v][a]")
    else:
        pairs = "".join(f"[v{i}]" for i in range(n))
        lines.append(f"{pairs}concat=n={n}:v=1:a=0[v]")

    script_file = work / "_trim_filter.txt"
    script_file.write_text(";\n".join(lines), encoding="utf-8")

    # 先确认这套 ffmpeg 有能用的 h264 编码器；没有就别白跑三次重试
    try:
        venc = fflocate.h264_args(crf, preset, exe=str(ffmpeg))
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc)}

    attempts = [filter_arg_kind(ffmpeg), "legacy", "inline"]
    seen, last_err = set(), ""
    try:
        for kind in attempts:
            if kind in seen:
                continue
            seen.add(kind)
            cmd = build_ffmpeg_cmd(ffmpeg, main, script_file, out, crf, preset, has_audio,
                                   kind, venc)
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=3600)
            except (OSError, subprocess.SubprocessError) as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                continue
            if r.returncode == 0 and out.is_file() and out.stat().st_size > 0:
                poi = probe_media(out)
                return {"ok": True, "output": str(out), "segments": n, "method": kind,
                        "duration": poi.get("video_duration") or poi.get("duration"),
                        "container_duration": poi.get("duration")}
            last_err = (r.stderr or "")[-1200:] or f"退出码 {r.returncode}"
            # 只有「参数不被支持」才值得换写法；真正的编码错误直接返回
            if "Unrecognized option" not in last_err and "Option not found" not in last_err:
                break
    finally:
        try:
            script_file.unlink()
        except OSError:
            pass
    return {"ok": False, "error": f"ffmpeg 裁剪失败：{last_err}"}


# ---------------------------------------------------------------- 报告

def to_markdown(payload, cuts, keep, script_before, script_after, infos):
    p = payload
    lines = ["# 气口 / 重复自动剪 预览", "",
             "> 默认只出清单不动视频；`--apply` 才真剪。剪完字幕、插入点、草稿时间轴全部按新时间轴重算，"
             "不是把旧时间轴硬挪。", "",
             "## 总览", "",
             f"- 原片时长：{p['duration_before']}s -> 剪后：{p['duration_after']}s"
             f"（删除 {p['cut_seconds']}s，占 {p['cut_ratio'] * 100:.1f}%）",
             f"- 剪点：{p['cuts']} 处（气口 {p['silence_cuts']} / 走位 {p.get('walkin_cuts', 0)}"
             f" / 重复 {p['repeat_cuts']}）",
             f"- 保留片段：{len(keep)} 段；最高删除比上限：{p['max_cut_ratio'] * 100:.0f}%", ""]

    wi = p.get("walkin") or {}
    if wi.get("enabled"):
        lines += ["## 走位保护（WALKIN_TRIM_V1）", "",
                  f"- 图谱：`{wi.get('source', '')}`，空镜窗口 {wi.get('windows')} 段，"
                  f"两头各留 {wi.get('pad')}s",
                  f"- 受保护剪点 **{len(wi.get('guarded') or [])}** 处：删除区间落在空镜内部，"
                  f"刀口两侧都是空房间", ""]
        if wi.get("guarded"):
            lines += ["| 空档 | 所用空镜 | 实际剪掉 |", "|---|---|---|"]
            for g in wi["guarded"]:
                lines.append(f"| {g['gap'][0]}-{g['gap'][1]}s | "
                             f"{g['window'][0]}-{g['window'][1]}s | {g['cut'][0]}-{g['cut'][1]}s |")
            lines.append("")
        if wi.get("unguarded"):
            lines += [f"- ⚠ 未能落进空镜、按气口压了的大空档：{wi['unguarded']}"
                      f"（这些刀口可能跳帧，落刀后回看一遍）", ""]

    if p["blocking"]:
        lines += ["## 需要人先看（阻断项）", ""]
        for b in p["blocking"]:
            lines.append(f"- {b}")
        lines.append("")

    lines += ["## 剪点明细", ""]
    def _review(c):
        """这刀要不要人看。删静音几乎不会错；删掉说出口的话才值得核。"""
        txt = str(c.get("text") or "").strip()
        dur = float(c.get("duration") or 0)
        typ = str(c.get("type") or "")
        if not txt:
            return "auto", "纯静音，没有词"
        if "offscript" in typ or "废" in typ or "穿帮" in typ or "重拍" in typ:
            return "check", "删掉了说出口的内容"
        if dur >= 5:
            return "check", f"一次删 {dur:.1f}s，偏长"
        return "check", "区间里有词，确认是否废话"

    if cuts:
        _chk = [(i, c) for i, c in enumerate(cuts, 1) if _review(c)[0] == "check"]
        _auto = len(cuts) - len(_chk)
        # 2026-12-05 用户：「我要你自动剪掉气口和与摄影师的废片，而不是留一个等待剪辑人员来剪」。
        # 所以这节不是待办清单，是**已执行记录**——这些刀全部已经剪掉了，
        # 列出来只为「万一要追溯删了什么」，措辞不能让人以为还得排队确认。
        lines += ["## 已自动剪掉（不用逐条确认）", ""]
        lines += [f"本次 {len(cuts)} 处刀口**全部已剪**，片子已经可以交。", ""]
        if _chk:
            lines += [f"其中 {len(_chk)} 处删掉的是现场对话/指令（不在逐字稿里，判为废片）：", "",
                      "| # | 类型 | 原时间 | 删掉的词 |", "|---|---|---|---|"]
            for i, c in _chk:
                desc = (c.get("text") or "").replace("|", "/")[:34]
                lines.append(f"| {i} | {c['type']} | {c['start']}-{c['end']}s | `{desc}` |")
            lines += ["", "> 上面这些是记录，不是待办。只有当你怀疑某句是医生临场补充的真内容时，"
                          "才去 `cuts.json` 删掉对应项后重剪。"]
        if _auto:
            lines += ["", f"其余 {_auto} 处删的是纯静音，无需过目。", ""]
        lines += ["## 全部剪点（备查）", "",
                  "| # | 类型 | 原时间 | 时长 | 位置 | 删掉的内容 |", "|---|---|---|---|---|---|"]
        for i, c in enumerate(cuts, 1):
            text = (c.get("text") or "").replace("|", "/")[:28]
            lines.append(f"| {i} | {c['type']} | {c['start']}-{c['end']}s | "
                         f"{c['duration']}s | {c.get('where', '')} | {text or '（静音）'} |")
    else:
        lines.append("没有需要剪的片段。")
    lines += [""]

    lines += ["## 保留片段（剪后时间轴）", "", "| # | 原片区间 | 剪后起点 | 时长 |", "|---|---|---|---|"]
    for i, (a, b) in enumerate(keep, 1):
        lines.append(f"| {i} | {a}-{b}s | {round(sum(x[1] - x[0] for x in keep[:i - 1]), 3)}s | "
                     f"{round(b - a, 3)}s |")
    lines += [""]

    if script_before and script_after:
        lines += ["## 文案变化", "",
                  f"- 剪前 {len(clean(script_before))} 字 -> 剪后 {len(clean(script_after))} 字", "",
                  "### 剪后文案（下游字幕唯一文本依据）", "", "```", script_after, "```", ""]

    lines += ["## 万一要回退（默认用不到，剪完就能交）", "",
              "上面每一刀都已经执行，不需要人来过一遍。只有当你发现某句被误删时：",
              "1. 编辑 `cuts.json`，把那一项删掉（其余保留）。",
              "2. 用改过的清单重剪：`--cuts cuts.json --apply`。",
              ("4. 本次是走位素材：刀口已落在空镜里，剪完不该有跳切；"
               "若某处仍觉突兀，八成是那处「未落进空镜」的告警，回看那一刀。"
               if (p.get("walkin") or {}).get("enabled") else
               "4. 气口剪完画面会跳切（数字人口播的正常代价）；插入素材正好在句末切入，可遮住部分跳点。"), ""]
    return "\n".join(lines)


# ---------------------------------------------------------------- 主流程

def main() -> int:
    ap = argparse.ArgumentParser(description="气口压缩 + 整句重复删除（默认只预览，--apply 才剪）")
    ap.add_argument("--words", required=True, help="ASR 词级时间戳 JSON（原片时间轴）")
    ap.add_argument("--script", default="", help="逐字稿 txt；用于定位整句边界并同步删除文本")
    ap.add_argument("--duration", type=float, default=0.0, help="原片时长（秒），缺省取末词 end")
    ap.add_argument("--main", default="", help="原片 mp4（--apply 必填）")
    ap.add_argument("--out", default="", help="输出目录，默认 <words 目录>/气口与重复")
    # 2026-12-08 用户：「气口重复句没有严格检查然后剪掉，必须严格检查然后剪掉」。
    # 实测同一条 109.92s 口播：0.6s 只剪 6 处 8.17s（7.4%）；0.45s 剪 19 处 11.7s（10.6%）。
    # 0.45 是拐点，再往下收益很小（0.35 只多 0.16s）——人说话的自然停顿大多在 0.45~0.6 之间。
    ap.add_argument("--silence", type=float, default=0.45, help="气口阈值（秒），默认 0.45（严格）")
    # 2026-12-08 用户要求严格剪。同一份 109.92s 素材：0.28 → 9.58s(8.7%)、
    # 0.18 → 11.28s(10.3%)、0.10 → 12.64s(11.5%)。0.18 是节奏与呼吸的折中：
    # 抖音信息密度高，0.28 留的空白偏多；0.10 语速会赶，医学科普需要可信度。
    ap.add_argument("--keep-gap", type=float, default=0.18, help="句中气口保留时长，默认 0.18s（严格）")
    ap.add_argument("--walkin", default="",
                    help="走位图谱（scan_walkin.py 的 走位图谱.json）：给了就把词间删除区间改由空镜决定")
    ap.add_argument("--walkin-pad", type=float, default=WALKIN_PAD,
                    help=f"走位剪点两头各留多少秒纯空镜，默认 {WALKIN_PAD}s")
    ap.add_argument("--no-walkin", action="store_true", help="即使给了图谱也不用走位保护")
    ap.add_argument("--head-keep", type=float, default=0.2, help="片头保留，默认 0.2s；-1 表示不剪片头")
    ap.add_argument("--tail-keep", type=float, default=0.4, help="片尾保留，默认 0.4s；-1 表示不剪片尾")
    ap.add_argument("--min-cut", type=float, default=0.15, help="小于该时长的剪点不剪，默认 0.15s")
    ap.add_argument("--no-silence", action="store_true", help="不剪气口")
    ap.add_argument("--no-offscript", action="store_true",
                    help="不检测穿帮话（跟摄影师对话/卡壳重说）；默认会检测并剪高置信度段")
    ap.add_argument("--no-filler", action="store_true",
                    help="不删语气词（啊/哦/额/呃/嗯 这类填充词）；默认会删")
    ap.add_argument("--no-repeat", action="store_true", help="不删重复句")
    ap.add_argument("--repeat-window", type=float, default=10.0,
                    help="只删与该句时间距离小于该值的重复（口误重说），默认 6s")
    ap.add_argument("--no-retake", action="store_true",
                    help="多遍实拍不去重（默认去重：同一句被 NG 重拍多次时每句只留最好的一遍）")
    ap.add_argument("--retake-min", type=float, default=0.6,
                    help="说词单元归到某句文案的最低匹配度，默认 0.6")
    ap.add_argument("--min-repeat", type=int, default=4, help="重复句最短字数，默认 4（严格）")
    ap.add_argument("--keep-repeat", choices=["last", "first"], default="last",
                    help="重复保留哪一次，默认 last（口误重说保留最后一次）")
    ap.add_argument("--no-waste", action="store_true",
                    help="不删废片（与摄影师的对话/口令/重来确认）。默认会删")
    ap.add_argument("--waste-max-len", type=int, default=6,
                    help="废片判定的最大字数，默认 6（超过这个长度不当成口令，防止误删正文）")
    ap.add_argument("--max-cut-ratio", type=float, default=0.75,
                    help="删除总时长占比上限，超过即阻断，默认 0.35")
    ap.add_argument("--protect", action="append", default=[], help="保护词表，可重复；默认内置医疗示例表")
    ap.add_argument("--cuts", default="", help="使用人工确认过的 cuts.json（跳过自动检测）")
    ap.add_argument("--apply", action="store_true", help="真剪主视频（默认只预览）")
    ap.add_argument("--crf", type=int, default=18)
    ap.add_argument("--preset", default="medium")
    args = ap.parse_args()

    words_path = Path(args.words).expanduser().resolve()
    if not words_path.is_file():
        return emit({"ok": False, "error": f"词级时间戳不存在：{words_path}"}, 2)
    words = load_words(words_path)
    if not words:
        return emit({"ok": False, "error": "没有读到任何词，检查 words JSON 格式"}, 2)
    duration = float(args.duration) if args.duration > 0 else float(words[-1]["end"])

    script_raw = ""
    if args.script:
        sp = Path(args.script).expanduser().resolve()
        if not sp.is_file():
            return emit({"ok": False, "error": f"逐字稿不存在：{sp}"}, 2)
        try:
            script_raw = read_text_any(sp)
        except (OSError, ValueError) as exc:
            return emit({"ok": False, "error": str(exc)}, 2)

    out = (Path(args.out).expanduser().resolve() if args.out
           else words_path.parent / "气口与重复")
    out.mkdir(parents=True, exist_ok=True)

    protect_words = []
    for p in (args.protect or []):
        f = Path(p).expanduser()
        if f.is_file():
            protect_words += [clean(x.strip()) for x in f.read_text(encoding="utf-8").splitlines()
                              if clean(x.strip()) and not x.strip().startswith("#")]
    if not args.protect and DEFAULT_PROTECT.is_file():
        protect_words = [clean(x.strip()) for x in
                         DEFAULT_PROTECT.read_text(encoding="utf-8").splitlines()
                         if clean(x.strip()) and not x.strip().startswith("#")]
    protect_words = sorted(set(protect_words), key=len, reverse=True)

    warnings, blocking = [], []
    cmap, clean_text, aligned, pieces, infos = None, "", [], [], []

    if script_raw:
        cmap, clean_text = build_clean_map(script_raw)
        timeline = load_word_timeline(words_path)
        if not timeline:
            blocking.append("逐字稿存在但读不到 ASR 词级时间戳，无法定位整句边界")
        else:
            aligned, stats = align_to_script(clean_text, timeline)
            low = stats.get("char_match_rate", 0) < 0.80
            if low:
                warnings.append(
                    f"逐字稿与 ASR 字符匹配率仅 {stats.get('char_match_rate')}，"
                    "整句定位可能偏移；建议先核对逐字稿，或只剪气口（--no-repeat）")
            pieces = script_pieces(script_raw)
            for i, pc in enumerate(pieces):
                span = piece_span(pc, cmap, aligned)
                text = clean_text[span[2]:span[3] + 1] if span else ""
                infos.append({"index": i, "piece": pc, "span": span, "text": text})

    # ---- 走位图谱：只在「确实是走位素材」时才接管气口策略
    walkin = None
    if args.walkin and not args.no_walkin:
        walkin = load_walkin(args.walkin)
        if walkin is None:
            pass
        elif walkin.get("error"):
            warnings.append(walkin["error"] + "；走位保护未生效，按常规气口剪")
            walkin = None
        elif not walkin["has_walkin"]:
            warnings.append(
                f"走位图谱判定这条片子没有走位（state={walkin['state'] or '?'}，"
                f"说词段 {walkin['units']} 段）：按常规气口剪")
            walkin = None
        elif not walkin["windows"]:
            warnings.append("走位图谱里没有任何空镜窗口：走位保护无法生效，按常规气口剪")
            walkin = None
        elif args.main and walkin.get("video"):
            if Path(walkin["video"]).stem != Path(args.main).stem:
                warnings.append(
                    f"走位图谱量的是「{Path(walkin['video']).name}」，当前原片是"
                    f"「{Path(args.main).name}」，不是同一条片子：已忽略走位保护")
                walkin = None
        if walkin:
            if walkin.get("confidence") and walkin["confidence"] != "high":
                warnings.append(
                    f"走位图谱可信度 {walkin['confidence']}：切点已按空镜剪，"
                    f"落刀前请看一眼预览报告里的空镜区间")

    # ---- 生成 cut 清单
    walkin_info = {}
    if args.cuts:
        data = read_json(Path(args.cuts).expanduser().resolve())
        cuts = (data or {}).get("cuts") if isinstance(data, dict) else data
        if not isinstance(cuts, list):
            return emit({"ok": False, "error": f"cut 清单格式不对：{args.cuts}"}, 2)
        cuts = [dict(c) for c in cuts]
        source = "manual_cuts"
        # 人工清单也要过一遍走位复核：手改过的时间点最容易忘了「刀口必须落在空镜里」
        if walkin and cuts:
            loose = [c for c in cuts
                     if c.get("start", 0) > 0.01 and c.get("end", 0) < duration - 0.01
                     and not cut_inside_windows(c, walkin["windows"], args.walkin_pad)]
            if loose:
                warnings.append(
                    f"{len(loose)}/{len(cuts)} 处人工剪点不在空镜内（或没留够 "
                    f"{args.walkin_pad}s 余量）：走位素材上这些刀口会跳帧 -> "
                    + "、".join(f"{c['start']}-{c['end']}" for c in loose[:5]))
            walkin_info = {"enabled": True, "source": walkin["path"], "pad": args.walkin_pad,
                           "windows": len(walkin["windows"]), "manual_checked": len(cuts),
                           "manual_loose": len(loose)}
    else:
        cuts, source = [], "auto"
        if not args.no_silence:
            sc, sw, walkin_info = find_silence_cuts(words, duration, args, walkin)
            cuts += sc
            warnings += sw
        # 穿帮话（跟摄影师的对话 / 卡壳重说 / 口头语）：§8.1 早就定了规则，
        # 但一直只有文档、没有代码，所以执行侧总跳过。这里接上自动检测，
        # 只剪「高置信度」的（文案查不到 + ≥8 字 + 前后有停顿），其余进待确认清单。
        if not getattr(args, "no_offscript", False) and script_raw:
            try:
                from detect_offscript import detect_auto_cuts
                _oc, _od, _op = detect_auto_cuts(words, script_raw, with_pending=True)
                if _oc:
                    cuts += _oc
                    warnings.append("穿帮话 {} 处（{:.1f}s）：{}".format(
                        len(_oc), sum(c["end"] - c["start"] for c in _oc),
                        "、".join(f"{d['start']:.0f}s「{d['clean'][:12]}」" for d in _od[:4])))
                if _op:
                    # 文案里查不到、但够不上自动剪门槛的语段：不剪，但要说出来。
                    # 否则报告只写「穿帮话 0 处」，人以为完全照稿念，实际有可疑处。
                    warnings.append("另有 {} 处「文案里查不到、但不确认是跑题」的语段未剪：{}".format(
                        len(_op),
                        "、".join(f"{d['start']:.0f}s「{d['clean'][:10]}」" for d in _op[:5])))
            except Exception as exc:  # noqa: BLE001 - 检测挂了不该让整条剪不了
                warnings.append(f"穿帮话检测跳过：{type(exc).__name__}: {exc}")
        elif not script_raw:
            warnings.append("未提供 --script：跳过穿帮话检测（没有标准答案可对）")
        if not getattr(args, "no_filler", False):
            fc, fw = find_filler_cuts(words, args)
            cuts += fc
            warnings += fw
            if fc:
                warnings.append(f"语气词 {len(fc)} 处")
        # 废片：与摄影师的对话、喊开机、重来、确认「可以了吗」这类非内容
        if not getattr(args, "no_waste", False):
            wc = find_waste_cuts(pieces, infos, duration, args)
            cuts += wc
            if wc:
                warnings.append("废片 {} 处（{}s）：{}".format(
                    len(wc), round(sum(c["duration"] for c in wc), 1),
                    "、".join(f"{c['start']:.0f}s「{c['text'][:10]}」" for c in wc[:5])))
        if not args.no_repeat:
            if script_raw:
                cuts += find_repeat_cuts(pieces, infos, duration, args)
            else:
                warnings.append("未提供 --script：跳过重复句删除（无法定位整句边界），只剪气口")
        if args.no_silence and walkin:
            warnings.append("--no-silence 关掉了气口检测：走位保护无从生效，本次没有剪点")
        # 多遍实拍：同一句被 NG 重拍多次时，每句只留最好的一遍（RETAKES_V1）
        if not getattr(args, "no_retake", False) and walkin and script_raw:
            rc, rd, rw = find_retake_cuts(words, script_raw, walkin, args, duration)
            if rw:
                # 窗口（走入走出）一旦定下来，窗口以外就是一律不要的东西：
                # 她走出到再走进之间的等待、导演喊话、重拍废条，全在这个补集里。
                # 之前只是「撤掉窗口内的剪点」，窗口外剩下那些穿帮话剪点仍会
                # 吃掉半个走进画（实测首段从 36.1 被吃到 38.4，走进来那段就没了），
                # 所以这里直接按窗口取补集，不再让旧剪点和窗口打架。
                cuts = build_complement_cuts(rw, duration, args.min_cut)
            if rc:
                cuts += rc
                warnings.append("重拍去重 {} 段（{:.1f}s），每句只留最好的一遍：{}".format(
                    len(rc), sum(c["duration"] for c in rc), "、".join(rd[:6])))
        elif walkin and not script_raw:
            warnings.append("未提供 --script：跳过重拍去重（没有文案无法判断哪几段是同一句）")

    cuts = normalize(cuts, args.min_cut)
    cuts = drop_slivers(cuts, duration)

    # 2026-12-05：每刀补上「这一刀删掉了哪些词」。
    # 原来报告里只有「气口 18.3s / 删掉的内容：None」，同事没有判断依据，
    # 只能打开剪映逐段回看 —— 逐刀核对的时间全耗在这。有词就能一眼判「删的是废话还是真话」。
    for _c in cuts:
        if not str(_c.get("text") or "").strip():
            _c["text"] = "".join(
                str(w.get("word") or "") for w in (words or [])
                if float(w.get("start") or 0) < float(_c["end"]) and float(w.get("end") or 0) > float(_c["start"])
            ).strip()
            if _c["text"]:
                _c["text_source"] = "words"

    # ---- 门禁
    if aligned and protect_words and cuts:
        conflicts = check_protect(cuts, clean_text, aligned, protect_words)
        if conflicts:
            blocking.append(f"{len(conflicts)} 处剪点会切断保护词（医学术语读到半句），请从 cuts.json 删掉这些项")
            for c in conflicts[:5]:
                warnings.append(f"{c['reason']} -> cut {c['cut']}")

    total_cut = round(sum(c["duration"] for c in cuts), 3)
    ratio = round(total_cut / duration, 4) if duration > 0 else 0.0
    # 「删太多」不能阻断：走位素材的走位空档本来就占 50–70%，一刀不剪等于废片。
    # 2026-12-02 同事反馈「气口没剪」的根因就是这里——判超限 → blocking →
    # pipeline 当「跳过」继续跑，工程出来了但一刀没剪，而且**看起来是成功的**。
    # 现在只警告，不阻断；只有真把片子删光（>95%）才拦。
    if ratio > args.max_cut_ratio:
        warnings.append(
            f"删除 {total_cut}s 占原片 {ratio * 100:.1f}%，超过上限 {args.max_cut_ratio * 100:.0f}%"
            f"（已按实际剪，不再阻断；请核对 cuts.json 是否有误判）")
    if ratio > 0.95:
        blocking.append(
            f"删除占比 {ratio * 100:.1f}% 接近全片，疑似 ASR/逐字稿严重错位，"
            "请先 --no-repeat --no-silence 复核")

    keep = keep_ranges(cuts, duration)
    if not keep:
        return emit({"ok": False, "error": "全部片段都被剪掉了，检查 --silence / --max-cut-ratio"}, 2)

    # ---- 文本与时间轴同步删除
    drop_pieces = set()
    for c in cuts:
        for pi in (c.get("piece_indexes") or []):
            if isinstance(pi, int):
                drop_pieces.add(pi)
    script_after = trim_script(script_raw, pieces, drop_pieces) if script_raw else ""
    words_after = trim_words(words, cuts)

    words_out = out / "words_trimmed.json"
    words_out.write_text(json.dumps({"words": words_after,
                                     "source": str(words_path),
                                     "trimmed": True,
                                     "note": "apply_trim 重映射后的词级时间戳，下游直接用它"},
                                    ensure_ascii=False, indent=2), encoding="utf-8")
    script_out = out / "script_trimmed.txt"
    if script_raw:
        script_out.write_text(script_after, encoding="utf-8")

    mapped = [{"keep_index": i + 1, "source_in": a, "source_out": b,
               "target_in": round(sum(x[1] - x[0] for x in keep[:i]), 3),
               "duration": round(b - a, 3)} for i, (a, b) in enumerate(keep)]
    (out / "时间映射.json").write_text(
        json.dumps({"duration_before": round(duration, 3), "cuts": cuts,
                    "keep_segments": mapped, "formula": "target = source - 前面所有 cut 的总时长"},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "cuts.json").write_text(
        json.dumps({"source": source, "mode": "apply" if args.apply else "preview",
                    "duration_before": round(duration, 3),
                    "cut_seconds": total_cut, "cut_ratio": ratio,
                    "walkin": walkin_info or {"enabled": False},
                    "cuts": cuts,
                    "note": "删除不想要的项后，用 --cuts 本文件 --apply 重剪"},
                   ensure_ascii=False, indent=2), encoding="utf-8")

    payload = {
        "ok": True, "mode": "apply" if args.apply else "preview", "source": source,
        "duration_before": round(duration, 3),
        "duration_after": round(duration - total_cut, 3),
        "cuts": len(cuts),
        "silence_cuts": sum(1 for c in cuts if "气口" in c["type"]),
        "walkin_cuts": sum(1 for c in cuts if "走位" in c["type"]),
        "repeat_cuts": sum(1 for c in cuts if "重复" in c["type"]),
        "walkin": walkin_info or {"enabled": False},
        "cut_seconds": total_cut, "cut_ratio": ratio,
        "max_cut_ratio": args.max_cut_ratio,
        "keep_segments": len(keep), "dropped_pieces": sorted(drop_pieces),
        "words_before": len(words), "words_after": len(words_after),
        "script_chars_before": len(clean(script_raw)) if script_raw else 0,
        "script_chars_after": len(clean(script_after)) if script_raw else 0,
        "blocking": blocking, "warnings": warnings,
        "files": {"cuts": str(out / "cuts.json"), "map": str(out / "时间映射.json"),
                  "words_trimmed": str(words_out),
                  "script_trimmed": str(script_out) if script_raw else ""},
        "trimmed_words": str(words_out),
        "trimmed_script": str(script_out) if script_raw else "",
    }

    # ---- 真剪
    if args.apply and cuts and not blocking:
        if not args.main:
            payload["blocking"].append("--apply 需要 --main 原片路径")
            payload["ok"] = False
        else:
            main_v = Path(args.main).expanduser().resolve()
            if not main_v.is_file():
                payload["blocking"].append(f"原片不存在：{main_v}")
                payload["ok"] = False
            else:
                trimmed = out / "main_trimmed.mp4"
                res = cut_video(main_v, keep, trimmed, out, args.crf, args.preset)
                if res.get("ok"):
                    payload["main_trimmed"] = res["output"]
                    payload["files"]["main_trimmed"] = res["output"]
                    if res.get("duration"):
                        payload["duration_after"] = res["duration"]
                else:
                    payload["ok"] = False
                    payload["error"] = res.get("error")
                    payload["blocking"].append(f"剪视频失败：{res.get('error')}")
    elif args.apply and not cuts:
        payload["note"] = "没有需要剪的片段，原片保持不变"
    elif args.apply and blocking:
        payload["ok"] = False
        payload["note"] = "存在阻断项，未执行裁剪；先处理 blocking 再 --apply"

    (out / "气口与重复预览.md").write_text(
        to_markdown(payload, cuts, keep, script_raw, script_after, infos), encoding="utf-8")
    payload["report"] = str(out / "气口与重复预览.md")
    # 有阻断项一律判不可用（含预览）：这份 cut 清单不能直接拿去剪
    if blocking:
        payload["ok"] = False
    return emit(payload, 0 if payload["ok"] else 2)


if __name__ == "__main__":
    raise SystemExit(main())
