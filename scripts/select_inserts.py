#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""插入素材（含视频片段）选点与质检 —— kuoleroy-ai-editing v1.3 阶段 1。

纯 Python 3 标准库；ffprobe 为**可选**依赖，缺失时只记录、不猜测时长。
本脚本不写剪映工程（工程构建交给 build_insert_draft.py）、不渲染成片、不自动定稿：
AI 给候选，人工确认后 --apply。

用法（<SKILL_DIR> 为技能包目录，不依赖当前工作目录）：
  # 1) 扫描素材 + 按 ASR 词边界生成候选（不改 plan.json，切入时机见 KEYWORD_CUT_V1）
  python <SKILL_DIR>/scripts/select_inserts.py --project <项目目录> --scan
  # 2) 人工编辑 输出/insert_points_候选.json（语义、源入出点、授权状态）后写入任务单并校验
  python <SKILL_DIR>/scripts/select_inserts.py --project <项目目录> --apply
  # 3) 工程生成前 / 验收前只复核已有插入点
  python <SKILL_DIR>/scripts/select_inserts.py --project <项目目录> --verify

大素材库用法（默认即为两阶段，无需额外开关）：
  - 阶段 A 全库只扫文件名建索引（905 个实测 ~17ms），--include 可按主题关键词筛选；
  - 阶段 B 只对最终入选的 3–5 个素材调用 ffprobe 读时长/帧率/分辨率（~37ms/个）；
  - 因此上千素材也无需 --max-assets 限量；--no-probe 可彻底跳过探测，但源信息需人工填。

约定：
  - 候选默认 license_status=unknown，校验必 FAIL，强制人工确认授权（裁水印 != 取得授权）。
  - 视频片段 volume 必须为 0（静音≠删音轨），且必须带源入出点并留 >=0.2s 余量。
  - 切点必须落在词边界上（KEYWORD_CUT_V1，见 assets/insert-timing-rules.json）：
    声音不打断（素材 volume=0），画面卡这一句的关键词，允许句中、禁止切在词中间。
  - 校验不过返回退出码 2，自动化必须停止，不得继续批量或交付。
"""
import fflocate
import argparse
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import rights_policy  # noqa: E402  RIGHTS_POLICY_V1

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
MIN_DURATION = 1.7
MAX_DURATION = 2.4
SOURCE_MARGIN = 0.2
OPENING_LIMIT = 3.0   # 默认；走位素材开头是空镜，可用 --opening-limit 放宽
DEFAULT_DURATION = 1.9

# 切入时机的唯一事实来源：assets/insert-timing-rules.json（KEYWORD_CUT_V1）。
# 旧 SENTENCE_GATE_V1（画面必须等句末之后）把「声音不打断」误读成「画面等读完」，v2.0 废弃。
SKILL_DIR = Path(__file__).resolve().parent.parent
TIMING_RULE_FILE = SKILL_DIR / "assets" / "insert-timing-rules.json"
RULE_FALLBACK = {
    "rule_id": "KEYWORD_CUT_V1", "missing_rule_file": True,
    "stage_b": {"boundary_tolerance_sec": 0.12, "min_offset_sec": -0.12,
                "recommended_offset_sec": 0.0, "max_offset_sec": 0.12,
                "tail_protect_sec": 0.5},
}


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法解析 {path.name}：{exc}") from exc


def parse_rate(value: str):
    if not value:
        return None
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            return round(float(num) / float(den), 3) if float(den) else None
        return round(float(value), 3)
    except (TypeError, ValueError):
        return None


def probe_one(path: Path, ffprobe: str) -> dict:
    """读时长/帧率/分辨率/音轨。失败只记录，不猜数值。"""
    info = {"duration": None, "fps": None, "resolution": None,
            "has_audio": None, "probe": "skipped"}
    if not ffprobe:
        return info
    cmd = [ffprobe, "-v", "error", "-show_entries",
           "format=duration:stream=codec_type,width,height,avg_frame_rate",
           "-of", "json", str(path)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=15)
        if r.returncode != 0:
            info["probe"] = "failed"
            info["probe_error"] = (r.stderr or "").strip()[:200]
            return info
        data = json.loads(r.stdout or "{}")
        info["probe"] = "ok"
        try:
            info["duration"] = round(float(data.get("format", {}).get("duration")), 3)
        except (TypeError, ValueError):
            pass
        streams = data.get("streams", [])
        info["has_audio"] = any(s.get("codec_type") == "audio" for s in streams)
        for s in streams:
            if s.get("codec_type") == "video":
                w, h = s.get("width"), s.get("height")
                info["resolution"] = f"{w}x{h}" if w and h else None
                info["fps"] = parse_rate(s.get("avg_frame_rate"))
                break
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        info["probe"] = "failed"
        info["probe_error"] = str(exc)[:200]
    return info


def content_fingerprint(path: Path, size: int | None = None) -> str:
    """内容指纹（FINGERPRINT_V1）：只认内容，不认路径和文件名。

    为什么需要：员工习惯按分类建目录，同一张图会同时放进「失眠/」和「血管/」，
    或者复制出「xxx_副本.jpg」。旧逻辑按 path 去重，这些副本被当成不同素材，
    结果同一画面在成片里出现两三次 —— 这是「一个素材重复出现多次」的主因。

    - 小文件（<=32MB，涵盖几乎所有图片与短视频）：全文件 md5，精确判定
    - 大文件：size + 头尾各 1MB，副本/复制场景足够，且不必读完整条长视频
    读不了（权限/占用）时返回空串，调用方按「未知」处理，不误删。
    """
    try:
        st = path.stat()
        total = st.st_size if size is None else int(size)
        h = hashlib.md5()
        h.update(str(total).encode())
        if total <= 32 * 1024 * 1024:
            with path.open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
        else:
            with path.open("rb") as f:
                h.update(f.read(1 << 20))
                f.seek(max(0, total - (1 << 20)))
                h.update(f.read(1 << 20))
        return f"{total}:{h.hexdigest()[:16]}"
    except OSError:
        return ""


def asset_key(a: dict) -> str:
    """去重用键：优先内容指纹，索引里没有指纹时回落路径（老索引/外部传入）。"""
    return a.get("fingerprint") or a.get("path") or ""


DUP_NAME_HINTS = ("副本", "复制", "copy", "Copy", "_copy", "(1)", "（1）", "(2)", "（2）", "备份")


def dedupe_by_content(items: list, dups: list | None = None) -> list:
    """按内容指纹去重（FINGERPRINT_V1），同组只留「名字最干净」的那一条。

    为什么留干净的而不是先扫到的：员工复制时会生出「鸡蛋_副本.mp4」「鸡蛋(1).mp4」，
    按路径排序往往副本排在前面，结果成片引用的是副本、原件反被丢掉 —— 后面整理素材时
    会以为原件没被用过。挑代表时优先：无副本字样 > 名字短 > 层级浅。

    性能：只对「大小完全相同」的一组读盘算指纹；本库内尺寸唯一的文件直接跳过。
    空文件不参与合并（否则会把「下载失败/占位文件」这个问题掩盖掉），单独打 empty_file 标记。
    """
    if len(items) < 2:
        return items

    by_size = {}
    for a in items:
        try:
            by_size.setdefault(Path(a["path"]).stat().st_size, []).append(a)
        except OSError:
            continue

    groups, order = {}, []
    for a in items:
        try:
            size = Path(a["path"]).stat().st_size
        except OSError:
            fp = f"unknown:{a['path']}"
        else:
            if size <= 0:
                a["empty_file"] = True
                fp = f"empty:{a['path']}"
            elif len(by_size.get(size, [])) < 2:
                fp = f"{size}:unique"
            else:
                fp = content_fingerprint(Path(a["path"]), size) or f"unknown:{a['path']}"
        a["fingerprint"] = fp
        if fp not in groups:
            groups[fp] = []
            order.append(fp)
        groups[fp].append(a)

    def clean_rank(e):
        stem = Path(e["path"]).stem
        dirty = 1 if any(k in stem for k in DUP_NAME_HINTS) else 0
        return (dirty, len(stem), len(Path(e["path"]).parts), e["path"])

    kept = []
    for fp in order:
        grp = groups[fp]
        grp.sort(key=clean_rank)
        keeper = grp[0]
        kept.append(keeper)
        for extra in grp[1:]:
            extra["dup_of"] = keeper["path"]
            if dups is not None:
                dups.append(extra)
    return kept


def scan_assets(folder: Path, include=None, max_assets: int = 0,
                dedupe_content: bool = True, dups: list | None = None) -> list:
    """阶段 A：只扫文件名建索引，不调用 ffprobe（905 个文件实测约 17ms）。

    大素材库的正确用法：先按文件名关键词把全库索引建起来，语义排序后
    只对最终入选的 3–5 个文件做精确探测（见 probe_fn），避免上千次 ffprobe。
    """
    if not folder.is_dir():
        return []
    keywords = [k.strip() for k in (include or []) if k and k.strip()]
    found = []
    for p in sorted(folder.rglob("*")):
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        if ext in VIDEO_EXT:
            kind = "video"
        elif ext in IMAGE_EXT:
            kind = "image"
        else:
            continue
        if keywords and not any(k in p.name for k in keywords):
            continue
        found.append({"path": str(p), "name": p.name, "type": kind,
                      "stem": p.stem, "probe": "pending"})
        if max_assets and len(found) >= max_assets:
            break

    if not dedupe_content or len(found) < 2:
        return found
    return dedupe_by_content(found, dups)


def rel_source(project: Path, path: Path) -> str:
    try:
        return path.relative_to(project).as_posix()
    except ValueError:
        return path.as_posix()


def load_timing_rules() -> dict:
    """读切入时机规则；文件缺失/损坏时退回内置基线并标记，不静默放宽。"""
    if not TIMING_RULE_FILE.is_file():
        return dict(RULE_FALLBACK)
    try:
        data = json.loads(TIMING_RULE_FILE.read_text(encoding="utf-8"))
        if "max_offset_sec" not in data.get("stage_b", {}):
            return dict(RULE_FALLBACK)
        return data
    except (OSError, ValueError):
        return dict(RULE_FALLBACK)


def keyword_gate(t: float, bounds: list, rules: dict, first_start: float = 0.0) -> tuple:
    """KEYWORD_CUT_V1：画面切点必须落在词边界上，返回 (ok, reason)。

    声音不打断靠「插入素材 volume=0」保证（另有独立检查）；
    画面允许在句中切入，只要落在**词边界**上 —— 关键词边界优先。
    禁止切在词中间：半个词的音还没说完，画面与语义就对不上。
    唯一豁免：片头卡放在第一句开口之前，且 <= 3s。
    """
    sb = rules.get("stage_b", {})
    tol = float(sb.get("boundary_tolerance_sec", 0.12))
    if not bounds:
        return True, "无词边界，门禁跳过（必须人工按口播核对）"
    bounds = sorted(float(b) for b in bounds)
    if t <= first_start + 1e-6 and t <= OPENING_LIMIT:
        return True, "片头插入卡：第一句开口之前，无词被打断"
    if any(b - tol - 1e-6 <= t <= b + tol + 1e-6 for b in bounds):
        near = min(bounds, key=lambda b: abs(b - t))
        return True, f"落在词边界 {near:.3f}s 上（声音不打断，画面卡关键词）"
    prev = max([b for b in bounds if b < t], default=None)
    nxt = min([b for b in bounds if b > t], default=None)
    return False, (f"{t:.3f}s 不在任何词边界 ±{tol:.2f}s 内：切在词中间会让画面比声音早或晚；"
                   f"最近边界 前={prev if prev is not None else '-'} / 后={nxt if nxt is not None else '-'}")


def word_bounds(words: list, events: list = None) -> list:
    """词边界集合（真实语音）。没有词级时间戳时退字幕每句起点，并在报告里标 subtitle_only。"""
    if words:
        return sorted({round(float(w["start"]), 3) for w in words
                       if isinstance(w.get("start"), (int, float))})
    if events:
        return sorted({round(float(e["start"]), 3) for e in events
                       if isinstance(e.get("start"), (int, float))})
    return []


def build_cut_points(events: list, words: list, index: list, rules: dict = None) -> list:
    """KEYWORD_CUT_V1 候选切点：每句取「关键词第一个字」的 ASR start；无命中退句首。

    返回 [{t, text, keyword, source, event_index}]
      source=keyword_word_start    命中素材主题词，卡关键词
      source=sentence_first_word   该句没命中关键词，退句首词边界
      source=subtitle_start        没有词级时间戳，退字幕句首（需补 ASR）
    """
    rules = rules or load_timing_rules()
    if not words:
        return [{"t": round(float(e["start"]), 3), "text": str(e.get("text", "")),
                 "keyword": None, "source": "subtitle_start", "event_index": i}
                for i, e in enumerate(events)
                if isinstance(e.get("start"), (int, float))]

    chars, owner = [], []
    for wi, w in enumerate(words):
        for ch in CJK_KEEP.findall(str(w.get("word", ""))):
            chars.append(ch)
            owner.append(wi)

    topics = []
    for a in index:
        topic = "".join(CJK_KEEP.findall(topic_of(a.get("stem", ""))))
        if len(topic) >= 2:
            topics.append(topic)

    cursor = 0
    points = []
    for i, e in enumerate(events):
        text = "".join(CJK_KEEP.findall(str(e.get("text", ""))))
        if not text:
            continue
        matched, positions, j = 0, [], cursor
        for ch in text:
            k = j
            while k < len(chars) and chars[k] != ch:
                k += 1
            if k >= len(chars):
                break
            matched += 1
            positions.append(k)
            j = k + 1
        if not positions:
            # 逐字匹配失败就整句丢掉，代价太大：文案和 ASR 只要有一处同音错字
            # （实测「心梗」被识别成「心肝」），这一句后面就全断了 —— 88 秒的片
            # 41 句字幕最后只剩 3 个插入点（2026-11-25 小批量实测）。
            # 退用该句自己的起始时间：字幕本来就是剪后时间轴，插入点也用剪后时间，
            # 时间是对的，只是没能卡在关键词上。标注 quality=low 便于事后筛。
            try:
                _st = float(e.get("start") or 0)
            except (TypeError, ValueError):
                continue
            # 必须吸附到最近的词边界：质检要求切点落在词边界 ±0.12s 内，
            # 字幕句首时间直接拿来用会「切在词中间」→ 整条被门禁拦下不许建工程。
            _ws = [float(w.get("start") or 0) for w in words if w.get("start") is not None]
            if _ws:
                # 无条件吸附到最近词边界。原来的 0.6s 阈值不够用：
                # 字幕句首 3.34s 离最近边界 2.62s 差 0.72s 就不吸附 → 质检判「切在词中间」→
                # 整条不许建工程（2026-11-25 小批量实测）。插入点必须落在边界上，宁可偏一点。
                _st = min(_ws, key=lambda x: abs(x - _st))
            points.append({"t": round(_st, 3), "text": text, "keyword": None,
                           "source": "subtitle_start", "quality": "low",
                           "event_index": i})
            continue
        best = None
        for topic in topics:
            for n in (4, 3, 2):
                for s in range(0, max(1, len(topic) - n + 1)):
                    g = topic[s:s + n]
                    if len(g) != n:
                        continue
                    p = text.find(g)
                    if p < 0:
                        continue
                    if best is None or (p, -n) < (best[0], -len(best[1])):
                        best = (p, g)
        if best and best[0] < len(positions):
            kw, pos = best[1], positions[best[0]]
            source = "keyword_word_start"
        else:
            kw, pos = None, positions[0]
            source = "sentence_first_word"
        t = round(float(words[owner[pos]]["start"]), 3)
        points.append({"t": t, "text": text, "keyword": kw,
                       "source": source, "event_index": i})
        cursor = j
    return points


def load_words(path) -> list:
    """读词级时间戳：[{word,start,end}]，兼容 {"words":[...]} 与裸数组。"""
    if not path:
        return []
    p = Path(str(path)).expanduser()
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("words") if isinstance(data, dict) else data
    out = []
    for w in items or []:
        try:
            out.append({"word": str(w.get("word", "")),
                        "start": float(w["start"]), "end": float(w["end"])})
        except (KeyError, TypeError, ValueError):
            continue
    return out


CJK_KEEP = re.compile(r"[\u4e00-\u9fa5A-Za-z0-9]")


def build_anchors(events: list, words: list, max_drift: float = 1.0,
                  min_ratio: float = 0.6) -> list:
    """把「字幕事件」对齐到「ASR 词级时间戳」，得到真实语音的句末锚点。

    为什么必须这样做：字幕时间是派生数据（对齐 / 插值 / 人工改稿都可能带偏差），
    插入点若跟着字幕 end 走，字幕错 0.5s，素材就错 0.5s，于是「画面说的和字幕对不上」。
    真语音只有一个来源：ASR 词级时间戳。所以锚点一律取「该句最后一个字所属词的 end」。

    返回每项：{index,text,subtitle_end,asr_end,drift,anchor,source,ratio}
      source=asr_word_end            正常
      source=asr_word_end_drift_high 偏差 > max_drift（字幕明显错位，但锚点仍用 ASR）
      source=subtitle_fallback       该句在 ASR 里定位不到（覆盖率 < min_ratio），退回字幕 end
      source=subtitle_only           没给词级时间戳，全部退回字幕 end
    """
    if not words:
        return [{"index": i, "text": str(e.get("text", "")),
                 "subtitle_end": float(e["end"]), "asr_end": None, "drift": None,
                 "anchor": float(e["end"]), "source": "subtitle_only", "ratio": None}
                for i, e in enumerate(events)
                if isinstance(e.get("end"), (int, float))]

    chars, owner = [], []
    for wi, w in enumerate(words):
        for ch in CJK_KEEP.findall(str(w.get("word", ""))):
            chars.append(ch)
            owner.append(wi)

    cursor = 0
    anchors = []
    for i, e in enumerate(events):
        if not isinstance(e.get("end"), (int, float)):
            continue
        sub_end = float(e["end"])
        text = "".join(CJK_KEEP.findall(str(e.get("text", ""))))
        matched, last_pos, j = 0, None, cursor
        for ch in text:
            k = j
            while k < len(chars) and chars[k] != ch:
                k += 1
            if k >= len(chars):
                break
            matched += 1
            last_pos = k
            j = k + 1
        ratio = round(matched / len(text), 3) if text else 0.0
        if last_pos is None or ratio < min_ratio:
            anchors.append({"index": i, "text": text, "subtitle_end": sub_end,
                            "asr_end": None, "drift": None, "anchor": sub_end,
                            "source": "subtitle_fallback", "ratio": ratio})
            continue
        asr_end = round(float(words[owner[last_pos]]["end"]), 3)
        drift = round(asr_end - sub_end, 3)
        anchors.append({"index": i, "text": text, "subtitle_end": sub_end,
                        "asr_end": asr_end, "drift": drift, "anchor": asr_end,
                        "source": "asr_word_end" if abs(drift) <= max_drift
                                  else "asr_word_end_drift_high",
                        "ratio": ratio})
        cursor = j
    return anchors


def anchor_ends(anchors: list) -> list:
    """锚点时间列表（真实语音句末）。"""
    return sorted(float(a["anchor"]) for a in anchors if isinstance(a.get("anchor"), (int, float)))


def write_anchor_report(path: Path, anchors: list, rule_id: str) -> None:
    """锚点对照表：人可以直接看出字幕和语音差多少、插入点用的是哪个。"""
    lines = ["# 插入点锚点对照（ASR 为准）", "",
             f"- 规则：{rule_id}；锚点取「该句最后一个字所属 ASR 词的 end」，字幕 end 仅作对照。",
             f"- 共 {len(anchors)} 句；"
             f"用 ASR 锚点 {sum(1 for a in anchors if str(a.get('source','')).startswith('asr'))} 句，"
             f"退回字幕 {sum(1 for a in anchors if a.get('source') == 'subtitle_fallback')} 句。", "",
             "| # | 文本 | 字幕 end | ASR 句末 | 偏差 | 采用 | 来源 |",
             "|---|---|---|---|---|---|---|"]
    for a in anchors:
        drift = "" if a.get("drift") is None else f"{a['drift']:+.3f}s"
        lines.append(f"| {a.get('index')} | {a.get('text','')} | {a.get('subtitle_end')} | "
                     f"{a.get('asr_end') if a.get('asr_end') is not None else '-'} | {drift or '-'} | "
                     f"{a.get('anchor')} | {a.get('source')} |")
    lines += ["", "> 偏差 > 0.3s 说明字幕与语音不同步；插入点仍按 ASR 走，但字幕需要修（重跑 build_subtitles.py --verify）。"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def write_cut_report(path: Path, cut_points: list, rule_id: str) -> None:
    """切点对照表：每句卡在哪个词、是不是关键词，人一眼能核对。"""
    hits = sum(1 for c in cut_points if c.get("source") == "keyword_word_start")
    lines = ["# 画面切点对照（KEYWORD_CUT_V1）", "",
             f"- 规则：{rule_id}；切点取「关键词第一个字」的 ASR 起始，声音不动、画面换。",
             f"- 共 {len(cut_points)} 句；卡关键词 {hits} 句，退句首 {len(cut_points) - hits} 句。", "",
             "| # | 句子 | 切点 | 关键词 | 依据 |", "|---|---|---|---|---|"]
    for c in cut_points:
        lines.append(f"| {c.get('event_index')} | {c.get('text','')} | {c.get('t')}s | "
                     f"{c.get('keyword') or '-'} | {c.get('source')} |")
    lines += ["", "> 卡关键词 = 画面出现时正好说到这个词；退句首说明素材文件名没有主题词，建议改名补主题词。"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def boundary_times(events: list) -> list:
    """返回每句的 end 时间——仅供诊断报告统计，不参与切点判定（切点走 word_bounds）。"""
    return [float(e["end"]) for e in events
            if isinstance(e.get("end"), (int, float))]


# 全库只扫文件名时，必须压低「天/人/不/一」这类高频无意义单字，
# 否则「三伏天」「人多」会因单字交集挤掉真正相关的「失眠」。
STOP_CHARS = set(
    "一二三四五六七八九十不人了是在有和我你他她它们这那就都很还也把被给让使对与及等的"
    "个中之以上下多少天地大小年月日时分秒视频剪辑广告参考证明一句话男生女生年轻人"
)


def topic_of(stem: str) -> str:
    """从「剪辑视频_主题_编号」里取出主题，去掉统一前缀与尾部编号。"""
    s = re.sub(r"^(剪辑视频|视频)[_-]?", "", str(stem))
    s = re.sub(r"[_-]?\d{2,}$", "", s)
    return s


def semantic_score(stem: str, text: str) -> int:
    """文件名主题与字幕的 2-gram 匹配为主、有效单字为辅；仅用于排序候选。

    纯单字交集在大素材库会严重误命中（实测全库直扫 5 条里错 4 条），
    连续二字词命中给 3 分，非停用单字给 1 分。
    """
    chars = [c for c in re.findall(r"[\u4e00-\u9fff]", topic_of(stem))
             if c not in STOP_CHARS]
    if not chars:
        return 0
    clean = re.sub(r"[^\u4e00-\u9fff]", "", str(text))
    bigrams = {chars[i] + chars[i + 1] for i in range(len(chars) - 1)}
    return 3 * sum(1 for b in bigrams if b in clean) + \
        sum(1 for c in set(chars) if c in clean)


def anchor_text(events: list, t: float) -> str:
    if not events:
        return ""
    best = min(events, key=lambda e: min(abs(float(e["start"]) - t),
                                         abs(float(e["end"]) - t)))
    return str(best.get("text", ""))


def auto_max_points(plan: dict) -> int:
    """按成片时长 × 密度口径算插入点上限（每 30 秒 img_per_30s[0] 张）。

    2026-11-25：原来是 `--max-points` 默认 **5** 且批量流程从不覆盖它，
    于是 106 秒的片子最多只给 5 个点、后 40 秒一张图都没有（用户报的就是这个）。
    密度口径只读 assets/asset-density.json，与 check_asset_density 同源。
    """
    dur = float((plan.get("delivery") or {}).get("final_duration") or 0)
    try:
        d = json.loads((SKILL_DIR / "assets" / "asset-density.json").read_text(encoding="utf-8-sig"))
        per30 = float((d.get("img_per_30s") or [5, 6])[0])
    except (OSError, ValueError, TypeError):
        per30 = 5.0
    if dur <= 0:
        return 5
    slots = math.ceil(dur / 30.0)
    return max(5, int(round(slots * per30)))


_OPENING_LIMIT_RT = [None]


def _opening_limit() -> float:
    """开头素材窗口：默认 3s，命令行可放宽。

    走位素材（入画→站定说词→走出画）开头常有 2–4 秒空镜，人还没走到位，
    第一句 3.9s 才开口。这种情况下 3 秒门禁必然报「开头没有插入素材」，
    而客观上在空镜上放一张图恰恰是对的。
    """
    v = _OPENING_LIMIT_RT[0]
    return float(v) if v is not None else OPENING_LIMIT


def density_gap(plan: dict, items: list) -> dict:
    """成片图片密度体检：每 30 秒至少 `img_per_30s[0]` 张图。

    用户口径（2026-11-25）：「每 30 秒必须出现 5 张以上图片素材，图片素材库如果不够，
    必须让 AI 线上去找」。这里只算缺口并把补采命令给出来，不替人决定搜什么词
    （搜错题材的图比没图更糟）。
    """
    dur = float((plan.get("delivery") or {}).get("final_duration") or 0)
    try:
        d = json.loads((SKILL_DIR / "assets" / "asset-density.json").read_text(encoding="utf-8-sig"))
        per30 = float((d.get("img_per_30s") or [5, 6])[0])
    except (OSError, ValueError, TypeError):
        per30 = 5.0
    need = int(math.ceil(dur / 30.0) * per30) if dur > 0 else 0
    imgs = sum(1 for it in items if str(it.get("type")) != "video")
    return {"ok": imgs >= need, "duration": round(dur, 1), "need": need,
            "have": imgs, "gap": max(0, need - imgs), "per_30s": per30}


def build_candidates(project: Path, plan: dict, events: list, index: list,
                     default_duration: float, max_points: int, probe_fn=None,
                     words: list = None) -> tuple:
    rules = load_timing_rules()
    offset = float(rules.get("stage_b", {}).get("recommended_offset_sec", 0.0))
    tail = float(rules.get("stage_b", {}).get("tail_protect_sec", 0.5))
    warnings = []
    if rules.get("missing_rule_file"):
        warnings.append("未读到 assets/insert-timing-rules.json，已用内置 KEYWORD_CUT_V1 基线；请检查技能包是否完整")
    words = words or []
    cut = build_cut_points(events, words, index, rules)
    if not words:
        warnings.append("未给 --asr-words：切点退回字幕句首，字幕错位会直接传递给素材；生产必须传词级时间戳")
    hits = sum(1 for c in cut if c.get("source") == "keyword_word_start")
    if cut and hits / len(cut) < 0.5:
        warnings.append(f"只有 {hits}/{len(cut)} 句命中关键词：素材文件名缺少主题词，"
                        f"画面容易卡在无关位置（建议文件名带「失眠/检查/血管」这类主题词）")
    final = float(plan.get("delivery", {}).get("final_duration") or 0)
    last_end = max([float(c["t"]) for c in cut], default=0.0)
    if words:
        last_end = max(last_end, round(float(words[-1]["end"]), 3))
    limit = final if final > 0 else last_end
    if not final:
        warnings.append("任务单未填 delivery.final_duration，暂用最后一个切点定位窗口；交付前必须改成最终成片时长")
    if limit <= 0:
        return [], warnings + ["未拿到成片时长（delivery.final_duration）且没有可用切点，无法定位插入窗口"]

    # 合法切点（KEYWORD_CUT_V1）：片头卡 + 每句的关键词词边界；片尾 tail 秒内不插
    # points 带 cut 记录，语义锚文本直接用该句自己，避免字幕时间偏移时配到隔壁句
    points = []
    if cut:
        # 片头卡统一放 0s（第一句开口之前，声音先入、画面后切）。
        points.append((0.0, None))
    for c in cut:
        try:
            t = round(float(c["t"]) + offset, 3)
        except (KeyError, TypeError, ValueError):
            continue
        if 0.5 <= t <= limit - tail:
            points.append((t, c))
    points.sort(key=lambda p: p[0])
    dedup, seen = [], set()
    for p in points:
        if p[0] not in seen:
            seen.add(p[0])
            dedup.append(p)
    points = dedup

    # 同一轨零重叠：相邻点至少间隔 default_duration
    spaced = []
    for item in points:
        if not spaced or item[0] - spaced[-1][0] >= default_duration:
            spaced.append(item)
    # 分层取样：把成片时长切成 N 段、每段取最接近中点的合法点。
    # 旧写法 `spaced[:max_points]` 是按时间升序取前 N 个，等于永远选最早那几句——
    # 实测 60–76 秒的片 5 个插入全落在 0–15 秒，后面 40 秒一个素材都没有
    # （丙医生批次 B06，本批质量主因），叙事节奏完全塌掉。
    if len(spaced) > max_points and max_points > 0:
        _dur = float(limit)
        picked = []
        # 片头点必须保留：门禁 hard requirement 是「开头 3.0s 内必须有插入素材」，
        # 纯分层会把第一个点推到第一段中点（如 6s），直接踩门禁（实测自测 12 因此失败）。
        _head = [p for p in spaced if p[0] <= 3.0]
        if _head:
            picked.append(_head[0])
        for k in range(len(picked), max_points):
            target = _dur * (k + 0.5) / max_points
            rest = [p for p in spaced if p not in picked]
            if not rest:
                break
            picked.append(min(rest, key=lambda p: abs(p[0] - target)))
        # 补齐：分层取样段内可能没有合法点（或被配片阶段筛掉），
        # 数量不能因此低于原行为——用剩余点从中间向两边补，尽量保持分散。
        if len(picked) < max_points:
            rest = [p for p in spaced if p not in picked]
            rest.sort(key=lambda p: -abs(p[0] - _dur / 2.0))
            picked += rest[:max_points - len(picked)]
        picked.sort(key=lambda p: p[0])
        points = picked
        if points and points[-1][0] < _dur * 0.5:
            warnings.append(f"插入点仍偏前：最晚 {points[-1][0]:.1f}s / 成片 {_dur:.1f}s，"
                            f"词边界可能集中在前半段")
    else:
        points = spaced[:max_points]


    if len(index) < 3:
        warnings.append(f"素材只有 {len(index)} 个，规范要求 >=3 处且不重复，需补素材")
    if len(points) < 3:
        warnings.append(f"只找到 {len(points)} 个合法句末窗口，需检查字幕时长或成片时长")

    # 逐字稿全文作语义上下文，避免只看单句锚点（一句常只有 4–6 字，容易误命中）
    full_text = "".join(str(e.get("text", "")) for e in events)
    used = set()
    items = []
    for t, anch in points:
        anchor = str(anch.get("text") or "") if anch else anchor_text(events, t)
        pool = [a for a in index if asset_key(a) not in used]
        if not pool:
            warnings.append(f"{t}s 处无可用素材（素材已用尽），候选数不足")
            break
        pool.sort(key=lambda a: (-(2 * semantic_score(a["stem"], anchor) +
                                  semantic_score(a["stem"], full_text)), a["name"]))
        picked = pool[0]
        used.add(asset_key(picked))
        # 阶段 B：懒探测，只有真正入选的素材才读时长/帧率/分辨率
        if probe_fn:
            probe_fn(picked)

        src_in = src_out = None
        if picked["type"] == "video":
            src_in = 0.0
            src_out = round(default_duration + 0.3, 3)
            duration_src = picked.get("duration")
            if duration_src:
                src_out = round(min(src_out, max(duration_src - 0.1,
                                                  default_duration + SOURCE_MARGIN)), 3)
                if src_out - src_in < default_duration + SOURCE_MARGIN:
                    warnings.append(f"{picked['name']} 可截取时长不足，source_out 需人工改")
            if picked.get("probe") != "ok":
                warnings.append(f"{picked['name']} 未经 ffprobe 探测，源入出点为占位值，需人工核对")

        items.append({
            "type": picked["type"],
            "source": rel_source(project, Path(picked["path"])),
            "source_in": src_in,
            "source_out": src_out,
            "target_in": t,
            "duration": default_duration,
            "volume": 0,
            "fit": "fullscreen",
            # 不能默认 True：素材没看过就声称「无硬字幕」是撒谎，质检会形同虚设。
            # 用户已明确「有字幕台标的也插」——所以这里只表示「未核验」，
            # 由看图核验阶段如实填 True/False，成片报告里会统计带台标的用了几个。
            "hard_subtitle_clean": None,
            "license_status": "unknown",
            "semantic_anchor": anchor,
            # 内容指纹入任务单：跨条去重必须按内容判，按路径判会让「心脏1_副本.mp4」
            # 绕过占用表，同一画面在两条片子里各出现一次（用户反馈的素材重复）
            "source_fingerprint": picked.get("fingerprint") or "",
            "source_fps": picked.get("fps"),
            "source_resolution": picked.get("resolution"),
            "visual_checked": False,
            "seen": "",
            "note": "候选：需逐条看画面填 visual_checked:true + seen，并确认语义/源入出点/授权后 --apply",
        })
    return items, warnings


def write_plan_md(path: Path, items: list, warnings: list) -> None:
    lines = ["# 素材插入方案（候选，待人工确认）", "",
             "> 由 `select_inserts.py --scan` 生成。AI 只给候选，**不自动定稿**。",
             "> 请逐条核对语义、源入出点、授权状态，编辑 `insert_points_候选.json` 后再 `--apply`。",
             "> 授权默认 `unknown` 会被质检判 FAIL；裁掉水印不等于取得授权。", ""]
    if warnings:
        lines += ["## 待处理警告", ""] + [f"- {w}" for w in warnings] + [""]
    lines += ["| # | 目标时间 | 类型 | 素材 | 源入/出 | 时长 | 字幕锚点 | 授权 |",
              "|---|---|---|---|---|---|---|---|"]
    for i, it in enumerate(items, 1):
        src = f"{it['source_in']}–{it['source_out']}" if it["type"] == "video" else "—"
        lines.append(f"| {i} | {it['target_in']}s | {it['type']} | `{it['source']}` | "
                     f"{src} | {it['duration']}s | {it['semantic_anchor']} | "
                     f"{it['license_status']} |")
    lines += ["", "## 约束", "",
              f"- 每条 {MIN_DURATION}–{MAX_DURATION}s；同轨零重叠；素材不重复；开头 3s 内必须有插入",
              f"- 视频片段 `volume=0`（静音，不是删音轨）；源片段留 >= {SOURCE_MARGIN}s 余量",
              "- 切入时机统一走 KEYWORD_CUT_V1：画面卡在这一句说到关键词的词边界上（句中合法），禁止切在词中间；声音靠 volume=0 不被打断；片头卡放 0s（见 assets/insert-timing-rules.json）",
              "- 保护词不跨画面；素材覆盖期间口播继续属正常 B-roll；切回原片也尽量落在词边界",
              "- `fit=pip` 需额外声明 `safe_area=top12_bottom22` 并人工确认不压医生脸",
              "- 动态片段整屏替换优先；源帧率与工程 30fps 不一致时登记待补项", ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def verify(project: Path, plan: dict, events: list, min_inserts: int,
           words: list = None, rights: dict = None, rights_mode: str = None,
           visual_gate: bool = True) -> dict:
    items = plan.get("assets", {}).get("insert_points", []) or []
    rights = rights if isinstance(rights, dict) else rights_policy.load_policy()
    rights_mode = rights_mode or rights_policy.effective_mode(rights)
    checks = {}
    failed = []
    warnings = []
    rules = load_timing_rules()
    words = words or []
    bounds = word_bounds(words, events)  # 词边界（真实语音）
    anchors = build_anchors(events, words)  # 仅用于字幕/语音偏差诊断
    starts = sorted(float(e["start"]) for e in events
                    if isinstance(e.get("start"), (int, float)))
    first_start = starts[0] if starts else 0.0

    def add(name: str, ok: bool, reason: str = ""):
        checks[name] = bool(ok)
        if not ok:
            failed.append({"item": name, "reason": reason})

    add("count", len(items) >= min_inserts,
        f"插入 {len(items)} 处，要求 >= {min_inserts} 处")
    add("opening", any(float(it.get("target_in", 1e9)) <= _opening_limit() for it in items),
        f"开头 {OPENING_LIMIT}s 内没有插入素材")

    valid = True
    for i, it in enumerate(items, 1):
        tag = f"第{i}条 {it.get('source', '?')}"
        kind = it.get("type")
        if kind not in ("video", "image"):
            valid = False
            failed.append({"item": "type", "reason": f"{tag}: type 必须是 video/image"})
        dur = it.get("duration")
        try:
            dur = float(dur)
            if not (MIN_DURATION - 1e-6 <= dur <= MAX_DURATION + 1e-6):
                valid = False
                failed.append({"item": "duration",
                               "reason": f"{tag}: 时长 {dur}s 不在 {MIN_DURATION}–{MAX_DURATION}s"})
        except (TypeError, ValueError):
            valid = False
            failed.append({"item": "duration", "reason": f"{tag}: duration 不是数值"})
        if it.get("volume") != 0:
            valid = False
            failed.append({"item": "muted", "reason": f"{tag}: volume 必须为 0（静音≠删音轨）"})
        # RIGHTS_POLICY_V1：内部自有素材免逐条确认，线上素材与 rejected 仍拦
        raw_lic = it.get("license_status")
        lic, lic_trace = rights_policy.resolve(it.get("source"), raw_lic, rights, rights_mode)
        if lic != "approved":
            valid = False
            why = f"{tag}: 授权={raw_lic}，未确认授权不得使用"
            if lic_trace.get("external"):
                why += "（外部/线上素材不受 trusted_local 豁免，须核对许可）"
            failed.append({"item": "license", "reason": why})
        fit = it.get("fit", "fullscreen")
        if fit not in ("fullscreen", "pip"):
            valid = False
            failed.append({"item": "fit", "reason": f"{tag}: fit 只能是 fullscreen/pip"})
        if fit == "pip" and it.get("safe_area") != "top12_bottom22":
            valid = False
            failed.append({"item": "safe_area",
                           "reason": f"{tag}: 画中画须声明 safe_area=top12_bottom22 并人工确认不压脸"})
        src = Path(str(it.get("source", "")))
        full = src if src.is_absolute() else project / src
        if not str(it.get("source", "")).strip() or not full.exists():
            valid = False
            failed.append({"item": "source_exists", "reason": f"{tag}: 素材文件不存在"})
        if kind == "video":
            try:
                margin = float(it["source_out"]) - float(it["source_in"])
                need = float(dur) + SOURCE_MARGIN
                if margin + 1e-6 < need:
                    valid = False
                    failed.append({"item": "source_margin",
                                   "reason": f"{tag}: 可截取 {margin}s < 需要 {round(need, 3)}s（留 0.2s 余量）"})
            except (KeyError, TypeError, ValueError):
                valid = False
                failed.append({"item": "source_margin",
                               "reason": f"{tag}: 视频片段必须给 source_in/source_out 数值"})
        t = it.get("target_in")
        try:
            t = float(t)
            # KEYWORD_CUT_V1：画面切点必须落在词边界（关键词优先），声音靠 volume=0 不被打断
            gate_ok, why = keyword_gate(t, bounds, rules, first_start)
            if not gate_ok:
                valid = False
                failed.append({"item": "keyword_boundary",
                               "reason": f"{tag}: KEYWORD_CUT_V1 未通过 — {why}"})
        except (TypeError, ValueError):
            valid = False
            failed.append({"item": "keyword_boundary", "reason": f"{tag}: target_in 不是数值"})

        # v2.22 画面复核门禁：文件名词像不代表画面合适，AI 必须真看过才许入工程。
        # 没有这个字段就不放行——它是「AI 偷懒」最常发生的一步。
        if visual_gate:
            if not it.get("visual_checked"):
                valid = False
                failed.append({"item": "visual_checked",
                               "reason": f"{tag}: 没标 visual_checked:true（逐条看画面后再入工程）"})
            elif not str(it.get("seen") or "").strip():
                valid = False
                failed.append({"item": "visual_checked",
                               "reason": f"{tag}: visual_checked=true 但 seen 为空（写实际看到什么，如「医生伸手比划」）"})

    checks["per_item"] = valid

    spans = []
    for it in items:
        try:
            spans.append((float(it["target_in"]), float(it["target_in"]) + float(it["duration"])))
        except (KeyError, TypeError, ValueError):
            pass
    spans.sort()
    overlap = any(spans[i][1] > spans[i + 1][0] + 1e-6 for i in range(len(spans) - 1))
    add("no_overlap", not overlap, "同轨插入区间存在重叠")
    sources = [it.get("source") for it in items]
    dup = len(sources) != len(set(sources))
    add("no_duplicate", not dup, "同一素材被重复使用")

    # 路径不同、内容相同的副本也算重复：员工按分类各存一份时极易发生
    content_dup, fp_seen = [], {}
    for src in sources:
        if not src:
            continue
        p_src = Path(src)
        if not p_src.is_absolute():
            # 任务单里的 source 是相对项目根的（素材/xxx.mp4），不能按 cwd 解析，
            # 否则文件找不到会被静默跳过，这道检查就形同虚设
            p_src = project / src
        if not p_src.is_file():
            continue
        fp = content_fingerprint(p_src)
        if not fp:
            continue
        # 注意：不能写成 `fp_seen[fp] != src` 才报——那样「同一路径出现两次」
        # 会被当成正常（因为 src 相同），而它恰恰是最典型的重复使用。
        if fp in fp_seen:
            prev = fp_seen[fp]
            if prev == src:
                content_dup.append(f"{p_src.name} 被使用了不止一次")
            else:
                content_dup.append(f"{p_src.name} 与 {Path(prev).name} 内容相同")
        else:
            fp_seen[fp] = src
    add("no_duplicate_content", not content_dup,
        "同一素材的内容被重复插入（路径不同但文件相同）：" + "；".join(content_dup)
        if content_dup else "")
    if not events:
        warnings.append("未读到字幕事件，句末门禁已跳过（必须人工按口播核对）")
    if rules.get("missing_rule_file"):
        warnings.append("缺 assets/insert-timing-rules.json，已用内置 KEYWORD_CUT_V1 基线（词边界 ±0.12s）；请检查技能包完整性")
    src_count = {}
    for a in anchors:
        src_count[a.get("source")] = src_count.get(a.get("source"), 0) + 1
    if src_count.get("subtitle_only"):
        warnings.append("插入点锚定的是字幕时间（未给 --asr-words）；字幕错位会传递到素材，"
                        "交付前必须补词级时间戳重跑")
    if src_count.get("subtitle_fallback"):
        warnings.append(f"{src_count['subtitle_fallback']} 句退回字幕 end（ASR 定位不到），需人工核对该句")
    drifts = [abs(float(a["drift"])) for a in anchors if a.get("drift") is not None]
    if drifts and max(drifts) > 0.3:
        warnings.append(f"最大字幕/语音偏差 {max(drifts):.2f}s：插入点已按 ASR 修正，"
                        f"但字幕本身需要重修（build_subtitles.py）")

    return {"ok": not failed, "count": len(items), "checks": checks,
            "timing_rule": rules.get("rule_id", "KEYWORD_CUT_V1"),
            "word_boundary_count": len(bounds),
            "anchor_sources": src_count,
            "max_drift": round(max(drifts), 3) if drifts else None,
            "failed_checks": failed, "warnings": warnings}


def main() -> int:
    ap = argparse.ArgumentParser(description="插入素材（含视频片段）选点与质检")
    ap.add_argument("--project", required=True, help="项目目录（含 输出/剪辑任务单.json）")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--scan", action="store_true", help="扫描素材并生成候选（默认）")
    mode.add_argument("--apply", action="store_true", help="把候选写入任务单并校验")
    mode.add_argument("--verify", action="store_true", help="只校验任务单里已有的插入点")
    ap.add_argument("--assets", help="素材目录，默认 <项目>/素材")
    ap.add_argument("--no-probe", action="store_true", help="跳过 ffprobe（自测/手工填写源信息时用）")
    ap.add_argument("--duration", type=float, default=DEFAULT_DURATION, help="单条插入默认时长（秒）")
    ap.add_argument("--opening-limit", type=float, default=0,
                    help="开头多少秒内必须有插入素材，默认 3；走位素材可给 6–8")
    ap.add_argument("--max-points", type=int, default=0,
                    help="最多生成几个候选点；0（默认）= 按成片时长与 asset-density 口径自动算"
                         "（每 30 秒 img_per_30s[0] 张）。写死 5 会导致长片后半段没有素材")
    ap.add_argument("--min-inserts", type=int, default=3, help="最少插入处数")
    ap.add_argument("--include", action="append", default=[],
                    help="素材文件名关键词，可重复（大素材库先按主题筛选，避免全量 ffprobe）")
    ap.add_argument("--asr-words", default="",
                    help="词级时间戳 JSON：KEYWORD_CUT_V1 的词边界来源（缺了就退字幕起点并在报告标 subtitle_only）")
    ap.add_argument("--max-drift", type=float, default=1.0,
                    help="字幕与语音允许的最大偏差（秒），超过只标记不阻断；默认 1.0")
    ap.add_argument("--max-assets", type=int, default=0,
                    help="候选池上限，0=全库；只影响语义排序范围，不影响文件名扫描速度")
    ap.add_argument("--no-visual-gate", dest="visual_gate", action="store_false",
                    default=True, help="跳过 visual_checked 画面复核门禁（仅排查用，生产禁用）")
    ap.add_argument("--require-rights", action="store_true",
                    help="强制逐条确认授权，临时关闭 trusted_local 放行（审计/外部交付用）")
    ap.add_argument("--trust-rights", action="store_true",
                    help="强制按内部自有素材放行（rights_policy.mode=strict 时无效）")
    args = ap.parse_args()
    if getattr(args, "opening_limit", 0):
        _OPENING_LIMIT_RT[0] = float(args.opening_limit)

    # RIGHTS_POLICY_V1：默认放行内部自有素材；--require-rights 可强制回到逐条确认
    rights = rights_policy.load_policy()
    rights_mode = rights_policy.effective_mode(rights, args.require_rights, args.trust_rights)

    project = Path(args.project).resolve()
    plan_path = project / "输出" / "剪辑任务单.json"
    # 兼容两种摆法：跑过流水线在 输出/字幕/，配对项目常把字幕直接放项目根
    subs_path = project / "输出" / "字幕" / "字幕.json"
    if not subs_path.is_file() and (project / "字幕.json").is_file():
        subs_path = project / "字幕.json"
    out_dir = project / "输出"
    try:
        plan = read_json(plan_path)
        if not isinstance(plan, dict):
            return emit({"ok": False, "error": f"缺任务单：{plan_path}"}, 2)
        subs = read_json(subs_path, {}) or {}
        events = subs.get("events", []) or []
    except ValueError as exc:
        return emit({"ok": False, "error": str(exc)}, 2)

    action = "apply" if args.apply else ("verify" if args.verify else "scan")

    # 锚点：一律取「该句最后一个字所属 ASR 词的 end」。字幕只提供文本，不提供时间。
    words = load_words(args.asr_words)
    anchors = build_anchors(events, words, args.max_drift)
    if anchors:
        write_anchor_report(out_dir / "配片" / "锚点对照.md", anchors,
                            load_timing_rules().get("rule_id", "KEYWORD_CUT_V1"))

    if action == "verify":
        result = verify(project, plan, events, args.min_inserts, words, rights, rights_mode,
                          args.visual_gate)
        result["mode"] = "verify"
        (out_dir / "insert_points_质检.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return emit({"mode": action, "ok": result["ok"], "count": result["count"],
                     "timing_rule": result.get("timing_rule"),
                     "rights_policy": {"mode": rights_mode,
                                       "summary": rights_policy.describe(rights, rights_mode)},
                     "checks": result["checks"], "failed_checks": result["failed_checks"]},
                    0 if result["ok"] else 2)

    if action == "apply":
        cand = out_dir / "insert_points_候选.json"
        items = read_json(cand)
        if not isinstance(items, list):
            return emit({"ok": False, "error": f"缺候选文件：{cand}（先跑 --scan 并人工确认）"}, 2)
        plan.setdefault("assets", {})["insert_points"] = items
        plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
        result = verify(project, plan, events, args.min_inserts, words, rights, rights_mode,
                          args.visual_gate)
        result["mode"] = "apply"
        (out_dir / "insert_points_质检.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        rights_policy.append_trace(project, [
            {"source": it.get("source"),
             "external": (it.get("license_trace") or {}).get("external"),
             "mode": rights_mode, "result": it.get("license_status"),
             "note": (it.get("license_trace") or {}).get("note", "")}
            for it in items if it.get("license_status") == "approved"
        ], rights)
        return emit({"mode": action, "ok": result["ok"], "count": result["count"],
                     "timing_rule": result.get("timing_rule"),
                     "rights_policy": {"mode": rights_mode,
                                       "summary": rights_policy.describe(rights, rights_mode)},
                     "checks": result["checks"], "failed_checks": result["failed_checks"]},
                    0 if result["ok"] else 2)

    # scan
    assets_dir = Path(args.assets).resolve() if args.assets else project / "素材"
    # 线上找来的图放在 输出/线上素材/<kind>/ 下（带 .license.json 来源留痕）。
    # 不一起扫的话，「缺素材→线上找」就白做：图躺在那儿，工程里用不到。
    _scan_dirs = [assets_dir]
    _online = project / "输出" / "线上素材"
    if _online.is_dir() and _online != assets_dir:
        _scan_dirs.append(_online)
    ffprobe = "" if args.no_probe else fflocate.find("ffprobe")

    # 阶段 A：全库只扫文件名（905 个实测 17ms），不做任何逐文件探测
    t0 = time.perf_counter()
    dup_reports = []
    index = []
    for _d in _scan_dirs:
        index += scan_assets(_d, args.include, args.max_assets, dups=dup_reports)
    # 线上素材：有同名 .license.json（来源留痕）就标 external_traced，许可证才放行；
    # 没留痕的保持 unknown，照样被拦——来源说不清的图不能上片。
    for _a in index:
        _sp = Path(_a["path"])
        if ".license.json" in str(_sp.parent) or "_online_src" in _a:
            continue
        _lic = _sp.with_suffix(_sp.suffix + ".license.json")
        if _lic.is_file():
            _a["license_status"] = "external_traced"
            try:
                _j = json.loads(_lic.read_text(encoding="utf-8"))
                _a["source_page"] = _j.get("purl") or _j.get("page") or ""
                _a["search_query"] = _j.get("query") or ""
            except Exception:  # noqa: BLE001
                pass
    scan_ms = round((time.perf_counter() - t0) * 1000, 1)

    warnings = []
    _empties = [a["name"] for a in index if a.get("empty_file")]
    if _empties:
        warnings.append(f"有 {len(_empties)} 个 0 字节坏素材（下载失败或占位文件），已跳过内容判重但不应使用："
                        + "、".join(_empties[:5]) + ("…" if len(_empties) > 5 else ""))
    if dup_reports:
        sample = "、".join(f"{d['name']}（同 {Path(d['dup_of']).name}）" for d in dup_reports[:5])
        warnings.append(f"已剔除 {len(dup_reports)} 个内容重复的副本，避免同一素材在成片里反复出现："
                        f"{sample}{'…' if len(dup_reports) > 5 else ''}")
    if args.include:
        warnings.append("按文件名关键词筛选：" + "、".join(args.include))
    if args.max_assets:
        warnings.append(f"候选池上限 {args.max_assets} 个（仅影响语义排序范围，不影响扫描速度）")
    if str(assets_dir).startswith("\\\\"):
        warnings.append("素材目录是 UNC 路径，Git Bash 下探测可能不稳，必要时改用 PowerShell 先复制到本地")

    # 阶段 B：懒探测回调，只对真正入选的 3–5 个素材读时长/帧率/分辨率
    probe_fn = None
    if ffprobe:
        def probe_fn(entry):
            entry.update(probe_one(Path(entry["path"]), ffprobe))
    elif not args.no_probe:
        warnings.append("未找到 ffprobe，未读取时长/帧率；源入出点为占位值，需人工核对")

    t1 = time.perf_counter()
    _mp = int(args.max_points or 0)
    if _mp <= 0:
        _mp = auto_max_points(plan)
    items, gen_warn = build_candidates(project, plan, events, index,
                                       args.duration, _mp, probe_fn,
                                       words=words)
    probe_ms = round((time.perf_counter() - t1) * 1000, 1)
    warnings.extend(gen_warn)
    # 图片密度体检（每 30 秒 ≥ img_per_30s[0] 张）：不足要给缺口数 + 补采命令，
    # 不能只丢一句 warnings=1 —— 用户实测 106 秒的片子后 40 秒一张图都没有。
    _gap = density_gap(plan, items)
    if _gap["need"] and not _gap["ok"]:
        warnings.append(
            f"⚠ 图片密度不足：本片 {_gap['duration']:.0f}s 需 ≥{_gap['need']} 张图"
            f"（{_gap['per_30s']:g} 张/30s），实际只有 {_gap['have']} 张，缺 {_gap['gap']} 张")
        warnings.append(
            "  素材库不够时先线上去找（横图/方图优先，自动裁切+过滤小图）："
            "find_online_assets.py --kind image --q \"<本片主题词>\" --download --pick all "
            f"--lib-dir \"{assets_dir}\"，然后重跑本脚本 --scan --apply")
    elif _gap["need"]:
        warnings.append(f"图片密度达标：{_gap['have']} 张 ≥ 需 {_gap['need']} 张"
                        f"（{_gap['per_30s']:g} 张/30s，片长 {_gap['duration']:.0f}s）")
    probed = [a for a in index if a.get("probe") in ("ok", "failed")]
    if ffprobe:
        bad = [a["name"] for a in probed if a["probe"] == "failed"]
        if bad:
            warnings.append("入选素材 ffprobe 探测失败，源信息需人工填写：" + "、".join(bad[:5]))
        warnings.append(f"文件名索引 {len(index)} 个 / 精确探测仅 {len(probed)} 个入选素材"
                        f"（扫描 {scan_ms}ms + 探测 {probe_ms}ms）")
    elif args.no_probe:
        warnings.append("已按 --no-probe 跳过精确探测：source_out/fps 为占位值，交付前必须人工核对")

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "素材索引.json").write_text(
        json.dumps({"assets_dir": str(assets_dir), "index_mode": "filename_only",
                    "scan_ms": scan_ms, "probe_ms": probe_ms,
                    "ffprobe": bool(ffprobe), "count": len(index),
                    "probed_count": len(probed), "items": index}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    (out_dir / "insert_points_候选.json").write_text(
        json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        (out_dir / "图片密度.json").write_text(
            json.dumps(_gap, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    write_plan_md(out_dir / "素材插入方案.md", items, warnings)
    cut_points = build_cut_points(events, words, index, load_timing_rules())
    write_cut_report(out_dir / "配片" / "切点对照.md", cut_points,
                     load_timing_rules().get("rule_id", "KEYWORD_CUT_V1"))
    return emit({"mode": "scan", "ok": True, "assets": len(index),
                 "index_mode": "filename_only", "probed_count": len(probed),
                 "scan_ms": scan_ms, "probe_ms": probe_ms,
                 "candidates": len(items), "ffprobe": bool(ffprobe),
                 "files": ["输出/素材索引.json", "输出/insert_points_候选.json",
                           "输出/素材插入方案.md"],
                 "warnings": warnings,
                 "note": "全库只扫文件名，只对入选素材精确探测；候选未写入任务单，"
                         "人工确认后把 license_status 改 approved 并跑 --apply"})


if __name__ == "__main__":
    raise SystemExit(main())
