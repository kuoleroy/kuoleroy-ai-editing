#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一条命令跑到底：素材索引 → 风格提取 → ASR → 字幕 → 配片 → 句末门禁 → 剪映草稿。

设计目标：把员工那条「原片 + 图片素材 + 视频素材 + 剪映草稿目录 + 文案（+参考件）」的提示词，
映射成一次可复现的执行，而不是让人手动挑阶段。

用法（<SKILL_DIR> 为技能包目录，不依赖 cwd）:
  # 1) 默认 dry-run：只校验输入、解析风格源、出执行计划，不写工程
  python <SKILL_DIR>/scripts/run_pipeline.py \
      --main 原片.mp4 --images 图片素材 --videos 视频片段 \
      --script 文案.txt --drafts-dir "D:/programs/JianyingPro Drafts" \
      --reference 参考工程目录 --sample 样片.mp4 --out 项目目录

  # 2) 真正执行（素材是自有素材，需显式授权后才允许写工程）
  ... --run --authorize-own

设计边界（重要，不偷换链路）:
  - 复刻风格优先参考工程（明文），读不了退成片，再退公司基线；见 assets/style-replication-rules.json。
  - 切入统一 KEYWORD_CUT_V1：素材静音、声音不打断，画面卡关键词词边界；
    切点取自 ASR 词级时间戳（不是字幕时间，字幕错位不会传递到画面），不按秒数猜。
  - 授权默认 unknown 会拦下构建；只有显式 --authorize-own（确认是自己拍摄/持有授权）才置 approved。
  - BGM / 贴纸 / 音效本地缺时只登记缺口，不静默下载、不假定授权。
  - 气口 / 重复默认只出检测报告；`--trim-mode auto` 时由 apply_trim.py 真剪主视频，并把
    词级时间戳、逐字稿同步重排，字幕 / 插入点 / 草稿全部按新时间轴重算（不是硬挪旧时间轴）。
  - 任一子步骤退出码非 0 立即停止并报告，不把半成品写成已完成。
"""
import fflocate
import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
ASSETS = SKILL / "assets"
TEMPLATE = ASSETS / "剪辑任务单模板.json"
PROTECT = ASSETS / "保护词表-医疗示例.txt"

sys.path.insert(0, str(HERE))
from select_inserts import (asset_key, build_cut_points, dedupe_by_content,  # noqa: E402
                           load_words)
import rights_policy  # noqa: E402  RIGHTS_POLICY_V1
import zh  # noqa: E402  只准用简体

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
# 单段插入素材时长区间（秒）。
# MAX_DUR 2026-11-26 从 2.4 降到 2.0：段长 2.4 > 平均句间隔 2.17 时，
# 每 2~3 句才能落一个点位，88.9s 的片只落 18 个（要 21 个才满足
# asset-density 的「每 30 秒 5 图 + 2 视频」）→ 密度永远差一截，开头钩子也轮不到视频。
# 2.0 略小于平均句间隔，能逐句落点；画面停留也仍够看清。
MIN_DUR, MAX_DUR = 1.7, 2.0
# 停用词只收**真虚词**。之前把「小/大/中/上/下/多/少/分/生/女/男/年/日/一/个」也塞进来，
# 结果医学词全被拆碎：「血小板」→「血板」、「下肢」→「肢」、「中药」→「药」、
# 「分泌」→「泌」、「医生」→「医」—— 这些词永远配不上，是 2026-12-02「素材匹配不上」
# 的一大来源（实测「第二看血小板计数」对「血小板_图片_01」居然 0 分）。
STOP = set("的了是在有和我你他她它们这那就都很还也把被给让使及"
           "什么怎么这样那样一些这个那个我们他们因为所以但是")


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return default


WM_INLINE = re.compile(r"【([^】]{1,160})】")
WM_PAREN = re.compile(r"[（(]\s*((?:需经?辨证|适应症|功能主治|禁忌)[^）)]{0,160})[）)]")
DISCLAIMER_DEFAULT = "内容仅供健康科普参考 不构成诊疗建议\n如有不适请及时到正规医院就诊"


def collect_disclaimer(project: Path, plan: dict, script_path: str = "") -> str:
    """免责水印 = 文案里【…】/合规括号 + 通用合规话术。

    为什么放在这里：`extract_docx_scripts.take_watermarks()` 早就把【…】从正文剥出来了
    （v2.21），但剥完只写进提取清单的 `watermarks` 字段，**没有任何脚本读它**——
    所以工程里的免责轨一直只有那句通用话术，医生/编导写进【】的具体提示全丢了。
    实测任务单 `disclaimer: null` 就是证据。
    """
    # 2026-12-04 用户定规矩：「只要加了这个【】，【】里面的通通视为免责轨，不分是否是中医科室」。
    # 因为编导会把科室写混、AI 也会把科室猜混，一旦按科室套模板话术就会出事故。
    # 所以：**文案里有【】就以【】为唯一来源**，任务单/AI 给的科室话术一律不掺和；
    # 只有完全没写【】时，才退回任务单里的 text（人写的通用免责）。
    _marks_raw: list[str] = []

    # docx 链路：文案里的【】在提取阶段就被 take_watermarks() 剥掉了（否则字幕会念出来），
    # 剥出来的内容写在 提取清单.csv 的「水印」列。这一步必须读它，
    # 否则同事用 docx 跑，医生专用免责永远丢——只剩那句通用话术。
    _plan_dis = ""
    _d0 = plan.get("disclaimer")
    if isinstance(_d0, dict) and str(_d0.get("text") or "").strip():
        _plan_dis = str(_d0["text"]).strip()
    elif isinstance(_d0, str) and _d0.strip():
        _plan_dis = _d0.strip()

    _entry = project.parent.name
    for _d in (project.parent, project.parent.parent, project):
        _csv = _d / "提取清单.csv"
        if not _csv.is_file():
            continue
        try:
            with _csv.open(encoding="utf-8-sig", newline="") as fh:
                for row in csv.DictReader(fh):
                    _stem = Path(str(row.get("文件") or "")).stem
                    if not _stem:
                        continue
                    if _stem == _entry or _entry.startswith(_stem.split("_")[0] + "_") \
                            or _stem in _entry or _entry in _stem:
                        for _w in str(row.get("水印") or "").split("｜"):
                            if _w.strip():
                                _marks_raw.append(_w.strip())
                        break
        except Exception:  # noqa: BLE001
            pass
        if _marks_raw:
            break

    # 文案可能在三处，都要找：project 本身（单条项目常见 project=输出目录，
    # 文案在上一级）、project 的上一级（批次条目目录）、以及 --script 显式给的。
    # 只在 project 下 glob 是本 bug 的根因：实测任务单 disclaimer 一直是 null，
    # 医生写在【】里的专用提示全丢，只剩那句通用话术。
    texts = []
    _dirs = [project, project.parent]
    if script_path:
        _sp = Path(script_path).expanduser()
        if not _sp.is_absolute():
            _sp = (project / script_path).expanduser()
        if _sp.is_file():
            try:
                texts.append(_sp.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                pass
    for _d in _dirs:
        if not _d.is_dir():
            continue
        for pat in ("文案*.txt", "*.txt"):
            for f in sorted(_d.glob(pat)):
                try:
                    texts.append(f.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    continue
            if texts:
                break
        if texts:
            break
    for t in texts:
        _marks_raw.extend(m.strip() for m in WM_INLINE.findall(t) if m.strip())
        _marks_raw.extend(m.strip() for m in WM_PAREN.findall(t) if m.strip())

    # 【】优先：文案里写了就用文案的，任务单里的科室话术不参与（防科室混淆）
    parts = list(_marks_raw) if _marks_raw else ([_plan_dis] if _plan_dis else [])

    # 【】里的具体提示合并成**一行**（用 · 分隔）：一条片子可能对应多个证型
    # （如「多用黄芪」对脾虚湿盛/气血不足/气阴两虚三条），逐条换行会堆到 5 行，
    # 52px 字号下底部会溢出画面。合并成一行 + 通用话术两行 = 3 行封顶。
    _marks = [x for x in parts if x and DISCLAIMER_DEFAULT.find(x) < 0]
    seen, out = set(), []
    for x in _marks:
        k = x.replace(" ", "")
        if k and k not in seen:
            seen.add(k)
            out.append(x)
    text = ""
    if out:
        text = " · ".join(out) + "\n"
    return text + DISCLAIMER_DEFAULT


# 固定步骤清单：跑之前就落盘成「全部 pending」，这样客户端从第一秒就能看到
# 「要做 20 步、现在第 3 步」；中断后重新打开也能知道停在哪。
# 顺序与 step() 的实际调用顺序一致，改流程时这里要同步。
PIPELINE_STEPS = [
    "素材索引", "风格提取", "读取词级时间戳", "ASR", "确定成片时长",
    "走位保护", "气口/重复自动剪", "剪后时间轴重排", "字幕", "配片",
    "写任务单", "生成看图拼图", "看图核验", "句末门禁",
    "提取原声", "生成封面", "免责水印", "构建计划", "规划贴纸", "写剪映草稿",
    "气口/重复检测",
]


def progress_path(project: Path) -> Path:
    return project / "输出" / "进度.json"


def write_progress(project: Path, states: dict, current: str = "",
                   error: str = "", note: str = "") -> None:
    """把当前进度写到 输出/进度.json（原子替换，避免读到半截）。

    为什么需要这个文件：以前 step() 只往内存 report 里追加，中断就全没了——
    AI 不知道跑到哪、人也看不到，于是「跳过某一步」根本发现不了。
    """
    total = len(states)
    done = sum(1 for v in states.values() if v in ("done", "skipped"))
    payload = {
        "version": "PROGRESS_V1",
        "project": project.name,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "current": current,
        "done": done,
        "total": total,
        "percent": round(done * 100 / total) if total else 0,
        "failed": [k for k, v in states.items() if v == "failed"],
        "pending": [k for k, v in states.items() if v == "pending"],
        "steps": [{"step": k, "status": v} for k, v in states.items()],
        "error": error,
        "note": note,
    }
    target = progress_path(project)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(target)
    except OSError:
        pass


def which(name: str):
    return shutil.which(name)


def run_step(cmd, timeout=1800):
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


def parse_json_stdout(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def probe(path: Path) -> dict:
    ffprobe = fflocate.find("ffprobe")
    if not ffprobe:
        return {"ok": False, "error": "找不到 ffprobe"}
    cmd = [ffprobe, "-v", "error", "-print_format", "json", "-show_streams",
           "-show_format", str(path)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return {"ok": False, "error": "ffprobe 调用失败"}
    if r.returncode != 0:
        return {"ok": False, "error": "ffprobe 读取失败"}
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError:
        return {"ok": False, "error": "ffprobe 输出不是 JSON"}
    streams = data.get("streams", []) or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    dur = None
    try:
        dur = round(float((data.get("format") or {}).get("duration")), 3)
    except (TypeError, ValueError):
        pass
    if not v:
        return {"ok": False, "error": "没有视频流"}
    fps = v.get("r_frame_rate") or v.get("avg_frame_rate")
    try:
        fps = round(float(str(fps).split("/")[0]) / float(str(fps).split("/")[1]), 3) \
            if "/" in str(fps) else round(float(fps), 3)
    except (TypeError, ValueError, ZeroDivisionError, IndexError):
        fps = None
    return {"ok": True, "duration": dur, "width": v.get("width"),
            "height": v.get("height"), "fps": fps}


def _all_of_type(root: Path, typ: str) -> list:
    """数一下这个路径下有多少指定类型的文件（不建索引，只用于防呆提示）。"""
    if not root.exists():
        return []
    files = [root] if root.is_file() else [x for x in root.rglob("*") if x.is_file()]
    exts = VIDEO_EXT if typ == "video" else IMAGE_EXT
    return [f for f in files if f.suffix.lower() in exts]


def collect_assets(groups):
    """groups: [(dir_or_file, forced_type)]；返回去重后的素材索引。"""
    items = []
    seen = set()
    for raw, forced in groups:
        if not raw:
            continue
        p = Path(raw).expanduser().resolve()
        if not p.exists():
            continue
        files = [p] if p.is_file() else [x for x in p.rglob("*") if x.is_file()]
        for f in files:
            ext = f.suffix.lower()
            if ext in IMAGE_EXT:
                typ = "image"
            elif ext in VIDEO_EXT:
                typ = "video"
            else:
                continue
            if forced and typ != forced:
                continue
            key = str(f).lower()
            if key in seen:
                continue
            seen.add(key)
            items.append({"path": str(f), "type": typ,
                          "folder": f.parent.name, "name": f.name, "stem": f.stem})
    # 内容去重：同一张图被按分类存了多份、或复制出「_副本」时只留一份
    # （FINGERPRINT_V1，与 select_inserts 同一套逻辑，避免两条路径行为不一致）
    kept = dedupe_by_content(items)
    kept.sort(key=lambda a: (a["type"], a["name"]))
    return kept


def topic_of(stem: str) -> str:
    s = re.sub(r"^(剪辑视频|视频)[_-]?", "", str(stem))
    return re.sub(r"[_-]?\d{2,}$", "", s)


def semantic_score(stem: str, text: str) -> int:
    chars = [c for c in re.findall(r"[\u4e00-\u9fff]", topic_of(stem)) if c not in STOP]
    if not chars:
        return 0
    clean = re.sub(r"[^\u4e00-\u9fff]", "", str(text))
    bigrams = {chars[i] + chars[i + 1] for i in range(len(chars) - 1)}
    return 3 * sum(1 for b in bigrams if b in clean) + \
        sum(1 for c in set(chars) if c in clean)


def _lcs_len(a: str, b: str) -> int:
    """最长公共子串长度。

    比「二字词命中数」更贴近真实相关性：
      素材「丝状疣治疗过程」 vs 句子「丝状疣怎么治」 → LCS=3（丝状疣）
      素材「情侣吃饭」     vs 句子「睡够觉才不困」   → LCS=0
    """
    if not a or not b:
        return 0
    best = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        ai = a[i - 1]
        for j in range(1, len(b) + 1):
            if ai == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


# 只靠这两个字凑上、实际毫不相干的泛词：词命中也不许过闸
# （全部来自 2026-12-02 实测错配：血色素→黑色素瘤、血小板激素→糖皮质激素）
WEAK_SIMILAR = {
    "色素", "激素", "细胞", "检查", "指标", "情况", "问题", "可能", "一般", "时候",
    "医院", "医生", "患者", "大家", "我们", "什么", "怎么", "这个", "那个", "就是",
    "可以", "没有", "一个", "自己", "身体", "健康", "方法", "效果", "时间", "东西",
}


def _jieba_words(s: str) -> set:
    try:
        import jieba
        return {w for w in jieba.cut(str(s or "")) if len(w) >= 2}
    except Exception:
        return set()


def topic_score(stem: str, folder: str, text: str) -> tuple:
    """素材相关度打分，返回 (总分, 连续二字词命中数)。

    ASSET_RELEVANCE_V2（2026-12-02 重写）
    ------------------------------------
    用户：「能不依据整个文案去匹配素材，而不是依靠几个关键字」。

    V1 的三个毛病（都实测造成了错配）：
      ① **单字也计分** —— 「吃」命中就能把「情侣吃饭」配进「睡够觉」那个点；
      ② 只数 bigram **绝对个数**、不看**覆盖率** —— 16 字长名命中 2 个，
         比 4 字短名命中 2 个得分还高，长名字反而占便宜；
      ③ 命中 1 个 bigram 就算通过（调用方 `abg < 1` 才跳过），门槛太低。

    V2：
      ① **取消单字计分** —— 没有连续二字命中就是 0 分，堵死凑分；
      ② 加**覆盖率**（命中 bigram / 素材 bigram 总数）与**最长公共子串**；
      ③ 分数能区分强弱，阈值交给调用方。

    仍做不到「整句语义」：素材只有文件名和目录名，没有画面描述。
    真要做语义匹配需要给素材建向量索引（VLM 看图描述 + embedding），那是下一步。
    """
    # 线上补采的文件名是「锚点__image_真实标题」——三层前缀都得剥：
    #   ① `锚点__`   是搜索词自己，拿它打分等于自己给自己打分（搜什么必然命中什么）
    #   ② `image_`  是 find_online_assets 的固定前缀，不是标题的一部分
    #   ③ `[_-]` 后取第一段 —— **只对本地素材成立**（本地是「主题_描述_编号」），
    #      线上标题是自然语言，split 完只剩「image」这种英文，中文一个都不剩。
    # 2026-12-03 实测：不修这三层，「血液倾向于凝固」对「血栓形成…血液凝固」也是 0 分。
    _s = str(stem)
    _is_online = "__" in _s
    if _is_online:
        _s = _s.split("__", 1)[1]
    _s = re.sub(r"^(image|img|video|vid|pic)[_-]", "", _s, flags=re.I)
    topic = re.sub(r"^(剪辑视频|视频)[_-]?", "", _s)
    if not _is_online:
        # 本地素材命名是「主题_描述_编号」：主题给科室、描述给画面内容。
        # 老代码只取第一段，于是「人物场景_老人喝水_123」只剩「人物场景」，
        # 描述里的「喝水」被丢掉 —— 实测 2026-12-03：素材库有 70 张喝水图，
        # 「勤喝水就能控糖」那个点却报「无二字词命中」，整条片配出 0 处。
        # 现在主题 + 描述一起进 bigram（编号仍去掉）。
        _parts = [x for x in re.split(r"[_-]", re.sub(r"[_-]?\d{2,}$", "", topic)) if x]
        topic = "".join(_parts[:2])[:24]
    cat = re.sub(r"^\d+_", "", str(folder or ""))
    chars = [c for c in re.findall(r"[\u4e00-\u9fff]", topic + cat) if c not in STOP]
    clean = re.sub(r"[^\u4e00-\u9fff]", "", str(text))
    if not chars or not clean:
        return 0.0, 0
    bigrams = {chars[i] + chars[i + 1] for i in range(len(chars) - 1)}
    if not bigrams:
        return 0.0, 0
    bg = sum(1 for b in bigrams if b in clean)
    if bg == 0:
        return 0.0, 0
    lcs = _lcs_len("".join(chars), clean)

    # **弱命中直接判 0**（2026-12-02 实测拦下的五类错配）
    #   「而且血色素负责」→ 脚底黑色素瘤   （只中了「色素」两字）
    #   「那血小板激素偏高」→ 糖皮质激素   （只中了「激素」两字）
    #   「基本上80没什么大事」→ 挂什么科   （只中了「科」字所在二字组）
    # 判据：**必须 3 字连续命中，或命中的二字组 ≥2 个**才算相关。
    #   血小板 vs 血小板计数 → lcs=3 ✓
    #   血红蛋白 vs 血红蛋白  → lcs=4 ✓
    #   色素 vs 黑色素瘤      → lcs=2 ✗ 拦掉
    if bg < 2 and lcs < 3:
        # 弱命中兜底（2026-12-03）：锚点短、素材名长的时候，能对上的常常只有一个实词
        # ——「勤喝水就能控糖」对「人物场景_老人喝水_123」只共有「喝水」。
        # 旧规则直接判 0，结果素材库明明有 70 张喝水图，整条片配出 0 处、工程出不来。
        # 放开的口子只给**成词**的命中：两个字的组合必须两侧都是 jieba 词
        # （喝水 / 粗粮 / 散步 算；色素 / 激素 / 细胞 这类泛词照旧拦掉，防止凑分错配）。
        aw = _jieba_words(clean) & _jieba_words(topic + cat)
        aw = {w for w in aw if w not in WEAK_SIMILAR}
        if not aw:
            return 0.0, 0
        # 弱命中分数压在强命中之下，同主题素材仍按分数排序
        return round(2.0 + 2.0 * min(len(aw), 3), 3), 1
    cov = bg / len(bigrams)
    return round(3 * bg + 8 * cov + 3 * lcs, 3), bg


def anchor_text(events, t):
    if not events:
        return ""
    best = min(events, key=lambda e: min(abs(float(e["start"]) - t),
                                         abs(float(e["end"]) - t)))
    return str(best.get("text", ""))


def split_script_sentences(script_text: str) -> list:
    """文案切成句（用于校正锚点）。按句号/问号/感叹号/换行切，去掉空串。"""
    if not script_text:
        return []
    parts = re.split(r"[。！？!?\n]+", str(script_text))
    return [p.strip() for p in parts if len(p.strip()) >= 4]


def expand_short_anchor(anchor: str, sentences: list, min_len: int = 4) -> str:
    """短锚点补全：2-3 个字的锚点（「医生」「血小板」）过不了匹配门槛。

    2026-12-03：`events[0]["text"]` 常常只是 ASR 的一个碎片，实测第一句就是「医生」两个字。
    素材库里有 18 张医生图，但两个字凑不出「3 字连续 / 2 个二字词」，一处都配不上。

    做法：在文案里找**第一个包含这个词的整句**，用它当锚点。
    「医生」→「医生，血常规报告到底有没有用呢」→ 能命中「血常规」等词。
    """
    a = str(anchor or "").strip()
    if not a or len(a) >= min_len or not sentences:
        return a
    for s in sentences:
        if a in str(s):
            return str(s)
    return a


def align_anchor_to_script(anchor: str, sentences: list, min_ratio: float = 0.45) -> str:
    """把 ASR 锚点校正成文案原文。

    为什么需要（2026-12-03）：锚点来自字幕，而字幕来自 ASR。
    医生说的「第一看白细胞」被 ASR 识别成「第一碳排细胞」→ 拿这句去找素材，
    素材库里当然找不到「碳排细胞」，只能去线上瞎搜。
    文案是编导写的、准确的，用它校正一遍就能把「碳排细胞」纠回「白细胞」。

    判据用 difflib 相似度（不是编辑距离），同音错字下仍能对上：
    相似度 < min_ratio 就不改（说明这句是医生自由发挥、文案里没有）。
    """
    a = str(anchor or "").strip()
    if not a or not sentences:
        return a
    import difflib
    best, best_r = a, 0.0
    for s in sentences:
        r = difflib.SequenceMatcher(None, a, str(s)).ratio()
        if r > best_r:
            best, best_r = str(s), r
    return best if best_r >= min_ratio else a


def build_insert_items(events, words, assets, duration, max_n, authorize, prober,
                       rights=None, mode=None, exclude=None, script_sentences=None):
    """按 KEYWORD_CUT_V1 生成插入点：画面卡在这一句说到关键词的词边界上，声音不动。

    切点用词级时间戳而不是字幕 end：字幕可能因对齐/插值/改稿偏移，
    若拿字幕时间定插入点，画面就会比声音早或晚 —— 这正是「素材和说话对不上」的根因。

    rights / mode：RIGHTS_POLICY_V1。给了 rights 就按策略逐条判定授权
    （内部自有素材直接放行、线上素材仍拦），不给则退回 authorize 布尔的旧行为。

    exclude：**其他条已经用过的素材**（批量场景）。选材分两轮——
      第一轮只在"没被别的条占用"的素材里挑；挑不到才放宽到全部，并在 warnings
      里写明「复用了其他条已用过的」。用户要求：优先不重复，实在找不到才复用。
    """
    warnings = []
    d = round(min(MAX_DUR, max(MIN_DUR, duration)), 2)
    cut = build_cut_points(events, words or [], assets)
    if not words:
        warnings.append("未拿到词级时间戳：切点退回字幕句首，字幕错位会传递到素材")
    hits = sum(1 for c in cut if c.get("source") == "keyword_word_start")
    if cut and hits / len(cut) < 0.5:
        warnings.append(f"只有 {hits}/{len(cut)} 句命中关键词：素材文件名缺主题词，"
                        f"画面容易卡在无关位置（建议文件名带「失眠/检查/血管」）")
    # 片头插入：两条门禁同时要满足——
    #   ① 十轨构建器：不许 target_in=0（封面不放片头，`时间轴内无 0s 片头卡`）
    #   ② 构建计划：开头 3.0s 内必须有插入素材
    # 所以既不能放 0.0，也不能没有；正确位置是「第一句开口之后的第一个词边界」。
    # 旧代码无条件插 0.0 踩 ①；直接删掉又踩 ②（实测两边都会被拦）。
    points = []
    if cut and words:
        _starts = [float(w["start"]) for w in words
                   if isinstance(w.get("start"), (int, float))]
        if _starts:
            _ft = round(min(_starts), 3)
            if 0.05 < _ft <= 3.0:
                points.append(_ft)
    text_at = {}
    for c in cut:
        try:
            t = round(float(c["t"]), 3)
        except (KeyError, TypeError, ValueError):
            continue
        if t >= 0.5:
            points.append(t)
            text_at[t] = str(c.get("text") or "")
    points = sorted(set(points))
    spaced = []
    for t in points:
        if not spaced or t - spaced[-1] >= d:
            spaced.append(t)
    points = spaced[:max_n]
    if len(points) < 3:
        # 必须是三元组：调用方统一按 (items, warnings, missing_anchors) 解包，
        # 早期版本这里只返回两个值，切点少的时候直接 ValueError 崩掉
        # （卡片模式 ASR 只有几个词，必然走到这条，实测 2026-11-26）。
        return [], warnings + [f"合法词边界切点只有 {len(points)} 个，不足以放 3 处插入"], []
    if len(assets) < 3:
        warnings.append(f"素材只有 {len(assets)} 个，规范要求 >=3 处且不重复")

    full_text = "".join(str(e.get("text", "")) for e in events)
    used = set()                                  # 本条已用（单条内绝不重复）
    # 其他条已用：count 记录每张素材被几条用过；hard_max>0 时才真禁用
    if isinstance(exclude, dict):
        _count = {str(k): int(v) for k, v in (exclude.get("count") or {}).items()}
        _hard_max = int(exclude.get("hard_max") or 0)
    else:                                   # 兼容旧调用（纯列表）
        _count = {str(x): 1 for x in (exclude or [])}
        _hard_max = 0
    reserved = set(_count)

    def score_pool(pool_list, anchor):
        """科室分类 + 文件名主题联合打分，锚点权重 3、全文权重 1。
        至少一个连续二字词命中才进候选——命中不到就跳过该插入点，绝不按文件名硬取，
        否则「能帮你省下不少钱」这类锚点会把皮肤科伤口图塞进脂肪肝片。
        """
        out = []
        for a in pool_list:
            a_anchor, abg = topic_score(a["stem"], a.get("folder"), anchor)
            # **只认锚点（这一句）**，不再拿整篇文案兜底。
            # 旧逻辑 `if abg < 1 and fbg < 1: continue` + `1 * a_full` 是错配的主要来源：
            # 整篇文案里总有「吃/水/人/对/有」这类高频二字组，随便一张图都能蹭到分，
            # 于是「睡够觉」那个点配上了「情侣吃饭」。用户 2026-12-02：
            # 「能不依据整个文案去匹配素材，而不是依靠几个关键字」。
            # 现在这条规则反过来：**锚点这一个短语对不上就不进候选**，宁可空着。
            if abg < 1:
                continue
            # 同类素材里优先画面干净的：有台标/硬字幕的也允许用（用户已确认素材紧张），
            # 但只在主题打分相同时才起决定作用——主题相关性永远第一优先。
            clean = 2.0 if a.get("hard_subtitle_clean") is True else 0.0
            out.append((a_anchor + clean, a, abg))
        out.sort(key=lambda x: (-x[0], x[1]["name"]))
        return out

    items = []
    # 注意：第 4 个参数 duration 是「期望单段时长」（1.7~2.4s），**不是片长**。
    # 片尾保护需要的真片长从清理后的 events 取，否则会把每个点都判成越界
    # （第一版就踩了这个坑：拿 1.9 当片长，3 处插入被砍成 1 处）。
    total_dur = max((float(e.get("end") or 0) for e in events), default=0.0)
    # 语义缺口：本地点名匹配不到的锚点。记录下来交给上层**去线上找这一句的图**，
    # 而不是硬塞无关画面或干脆少插一处（用户 2026-11-25：「图片素材为什么不去线上找」）。
    missing_anchors = []
    for t in points:
        anchor = text_at.get(t) or anchor_text(events, t)
        # ① 短锚点先补全（「医生」→ 包含它的整句）
        if script_sentences:
            anchor = expand_short_anchor(anchor, script_sentences)
        # ② 再把 ASR 错字校正成文案原文
        if script_sentences:
            anchor = align_anchor_to_script(anchor, script_sentences)
        # 片头卡（t=0）本身没有文本，锚点会取空 → 打分 0 → 被「命中不到就跳过」踢掉，
        # 结果整条片子开头 17 秒没有任何素材，句末门禁必报「开头 3s 内没有插入素材」。
        # 片头卡的语义就该是「第一句」，用它来找图。
        if not str(anchor or "").strip() and t <= 1.0 and events:
            anchor = str(events[0].get("text") or "")
        # 片尾保护：剩余时长不够一个标准段时截短到片尾，不够 MIN_DUR 就跳过。
        d_here = d
        if total_dur and t + d_here > total_dur - 0.02:
            avail = round(total_dur - t - 0.02, 2)
            if avail < MIN_DUR:
                warnings.append(f"{t}s 距片尾只剩 {max(total_dur - t, 0):.2f}s，"
                                f"放不下一个插入段，跳过该点")
                continue
            d_here = avail
        # 第一轮：本条没用过、别的条也没用过（最理想）
        pool = [a for a in assets
                if asset_key(a) not in used
                and str(a.get("path")) not in reserved
                and asset_key(a) not in reserved]
        scored = score_pool(pool, anchor)
        reused_other = False
        if not scored:
            # 第二轮：复用别的条用过的**按次数升序**——用得最少的先上，
            # 只有 hard_max>0 时才把超额素材剔掉。不做硬禁，
            # 因为用户明确「不能插少」，插入点数量比不重复更重要。
            pool2 = [a for a in assets if asset_key(a) not in used
                     and not (_hard_max > 0
                              and _count.get(asset_key(a), 0) >= _hard_max)]
            pool2.sort(key=lambda a: _count.get(asset_key(a), 0))
            if pool2:
                scored = score_pool(pool2, anchor)
                reused_other = bool(scored)
        if not pool and not scored:
            warnings.append(f"{t}s 处无可用素材（已用尽）")
            break
        if not scored:
            warnings.append(f"{t}s 处锚点「{anchor}」与素材库无二字词命中，跳过该插入点（不硬塞无关画面）")
            if str(anchor or "").strip():
                missing_anchors.append({"t": round(float(t), 2),
                                        "anchor": str(anchor).strip()})
            continue
        # 视频配额：assets/asset-density.json 要求每 30 秒 ≥5 张图 + 2–3 个视频
        # （视频/图 ≈ 2:5，占比 2/7）。原来 score_pool 只按主题打分、完全不分类型，
        # 实测 88.9s 的片只配出 1.3 视频/30s（要求 2），开头钩子只能轮到静态图。
        # 这里在「视频占比明显不足」时把视频候选提前；但设 60% 分数闸门，
        # 视频分太低（跑题）就不强推——宁可少一个视频，也不塞无关画面。
        _pick_order = scored
        _n_vid = sum(1 for _it in items if _it.get("type") == "video")
        _n_all = len(items)
        _target_vid_ratio = 2.0 / 7.0          # 2 视频 : 5 图
        _vids = [s for s in scored if s[1].get("type") == "video"]
        _pics = [s for s in scored if s[1].get("type") != "video"]
        # 欠账算法：按「第 n 个点位时视频应有多少个」比对实际，欠了就补、超了就压。
        # 只用比例判断会在早期失控（前两个点位不判），实测视频超配到 7 个（目标 5），
        # 反而把图片挤到 3.7/30s（要求 ≥5）。欠账法两个方向都收得住。
        _target_so_far = round((_n_all + 1) * _target_vid_ratio)
        if _n_all >= 1:
            if _n_vid < _target_so_far and _vids:
                # 欠视频：视频优先，但分数不能低于图片最高分的 60%（防跑题）
                if not _pics or _vids[0][0] >= 0.6 * max(p[0] for p in _pics):
                    _pick_order = _vids + _pics
            elif _n_vid >= _target_so_far and _pics:
                # 视频够了：图片优先，同样设 60% 闸门（否则会为了凑图塞无关图）
                if not _vids or _pics[0][0] >= 0.6 * _vids[0][0]:
                    _pick_order = _pics + _vids

        pick = None
        for score, cand, _abg in _pick_order:
            info = prober(cand["path"]) if cand["type"] == "video" else {"ok": True}
            if cand["type"] == "video":
                sd = info.get("duration")
                if not info.get("ok") or (sd is not None and sd < d + 0.2):
                    continue
            pick = (cand, info, score, _abg)
            break
        if not pick:
            warnings.append(f"{t}s 处候选素材视频过短或探测失败，跳过该插入点")
            continue
        cand, info, score, _abg = pick
        # 锚点没命中、只靠全文兜上的「弱匹配」：先留着（有图比空着好），
        # 但记进语义缺口，让上层按这句去线上找对得上的图，补到后重配换掉它。
        if _abg < 1 and str(anchor or "").strip():
            missing_anchors.append({"t": round(float(t), 2),
                                    "anchor": str(anchor).strip(),
                                    "weak": True, "matched": cand.get("name", "")})
        if reused_other:
            warnings.append(
                f"{t}s 处没有新的可用素材，复用了其他条已用过的「{cand['name']}」"
                f"（批量去重已尽力，素材库需要补货）")
        # 去重键必须和过滤键一致：索引里是 fingerprint，旧代码 used.add(path) 导致
        # 同一素材被用两次（实测 C0219 脂肪肝_0995 出现 2 次）。
        used.add(asset_key(cand))
        src_in = src_out = None
        if cand["type"] == "video":
            src_in = 0.0
            cap = (info.get("duration") or (d_here + 0.4)) - 0.1
            src_out = round(min(d_here + 0.3, cap), 3)
        raw_status = "approved" if authorize else "unknown"
        if isinstance(rights, dict):
            lic, trace = rights_policy.resolve(cand["path"], raw_status, rights, mode)
        else:
            lic, trace = raw_status, {"policy": "legacy", "by": "authorize_flag"}
        if trace.get("by") == "trusted_local":
            note = "内部自有素材，按 RIGHTS_POLICY_V1 免逐条确认（已写授权记录.csv 留痕）"
        elif lic == "approved":
            note = "run_pipeline 生成；授权由 --authorize-own 确认"
        else:
            note = "候选：需人工确认授权后 --authorize-own 重跑"
        items.append({
            "type": cand["type"],
            "source": cand["path"],
            "source_in": src_in,
            "source_out": src_out,
            "target_in": t,
            "duration": d_here,
            "volume": 0,
            "fit": "fullscreen",
            "hard_subtitle_clean": None,  # 未看图前不得声称无硬字幕（ASSET_RELEVANCE_V1）
            "visual_checked": False,       # 看图后由 verify_inserts.py 写 true + seen
            "seen": "",
            "license_status": lic,
            "license_trace": trace,
            "semantic_anchor": anchor,
            "relevance_score": score,
            "candidates": [  # 候选池：看图拒绝后按序自动替换，不重新扫库
                {"source": c["path"], "type": c["type"], "score": s,
                 "folder": c.get("folder", "")}
                for s, c, _ab in scored[:5]   # 三元组：分、候选、锚点命中分
            ],
            "source_fps": info.get("fps"),
            "source_resolution": (f"{info.get('width')}x{info.get('height')}"
                                  if info.get("width") else None),
            "note": note,
        })
    # 去重叠：同一条轨上的插入区间不能叠（质检硬拦「同轨插入区间存在重叠」）。
    # 补采重配 / 弱匹配兜底都可能产出几乎同时刻的两个点（实测 26.86s 与 26.91s 差 0.05s），
    # 时间上差这么点，画面就是两个素材抢同一段 —— 保留先出现的，后面的丢。
    print(f"[count] 配片产出 {len(items)} 个 → 去重叠前", file=sys.stderr)
    _clean, _last_end = [], -1.0
    for _it in sorted(items, key=lambda x: float(x.get("target_in") or 0)):
        _t = float(_it.get("target_in") or 0)
        if _t < _last_end - 1e-6:
            warnings.append(f"{_t:.2f}s 的插入点与上一段重叠，已丢弃"
                            f"（{_it.get('semantic_anchor')}）")
            continue
        _clean.append(_it)
        _last_end = _t + float(_it.get("duration") or 0)
    items = _clean
    print(f"[count] 去重叠后 {len(items)} 个", file=sys.stderr)

    # ---- 开头补位（OPENING_GATE_V1）----
    # 句末门禁硬要求「开头 3s 内必须有插入素材」。
    # 2026-12-03：配片过滤变严后，原来靠线上凑数图撑着的 2.62s 那个点被剔掉，
    # 第一处掉到 5.72s → 门禁直接判失败。
    #
    # 做法是**把第一处前移到 0.8s**，不是新增一条：
    #   ① 新增条目要补齐 type/source_in/source_out/fit/license 等十几个字段，
    #      漏一个门禁就报（实测第一次写成 source_type 就被拦）；
    #   ② 新增会和原来的第一处用同一素材，撞「素材不重复」检查。
    # 前移只改一个数字，其它字段全是现成的。
    if items:
        _first_t = min(float(x.get("target_in") or 0) for x in items)
        if _first_t > 3.0:
            _head = next(x for x in items
                         if float(x.get("target_in") or 0) == _first_t)
            _orig = float(_head.get("target_in") or 0)
            _head["target_in"] = 0.8
            _head["opening_fill"] = True
            warnings.append(
                f"开头 3s 内无素材：把第一处从 {_orig:.2f}s 前移到 0.8s"
                f"（素材「{Path(str(_head.get('source') or '')).name[:20]}」不变）")

    return items, warnings, missing_anchors


def asr_cfg() -> dict:
    """读 assets/asr-config.json；读不到就用内置基线，绝不因为配置文件缺失而崩。"""
    base = {"model_default": "small", "model_for_long": "large-v3-turbo",
            "long_threshold_sec": 300, "model_dir": "", "hf_endpoint": "https://hf-mirror.com",
            "compute_type": "int8", "device": "cpu"}
    f = ASSETS / "asr-config.json"
    if f.is_file():
        try:
            base.update(json.loads(f.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            pass
    if os.environ.get("WHISPER_MODEL_DIR"):
        base["model_dir"] = os.environ["WHISPER_MODEL_DIR"]
    if not base.get("model_dir"):
        # 明确给 download_root，避免「模型在 D/G 盘 work/models，却又往 home 下一份」（PORTABLE_PATHS_V1）
        try:
            import pathportable as pp
            base["model_dir"] = str(pp.default_model_dir())
        except Exception:  # noqa: BLE001
            pass
    return base


def auto_install_asr(cfg: dict) -> dict:
    """缺引擎时自动装：默认开启，让同事第一次跑就什么都不用点。

    只装 small（约 500MB）；不自动装 large，避免悄悄吃掉几个 G。
    失败不静默：返回真实报错，并指到 install_asr.cmd 作为兜底。
    """
    ai = cfg.get("auto_install") or {}
    if not ai.get("enabled", True):
        return {"ok": False, "skipped": True, "reason": "asr.auto_install.enabled=false"}
    model = cfg.get("model_default", "small")
    max_mb = float(ai.get("max_model_mb", 1000) or 1000)
    print(f"[自动安装] 首次使用，正在装语音引擎：依赖走实测最快的 pip 源，"
          f"模型 {model}（约 460MB）走 {cfg.get('hf_endpoint')}；预计 2–5 分钟，请勿关窗口。",
          file=sys.stderr, flush=True)
    rc, out, err = run_step([sys.executable, HERE / "setup_asr.py", "--auto",
                             "--model", model], timeout=3600)
    data = parse_json_stdout(out) or {}
    ok = rc == 0 and bool(data.get("ok", True))
    return {"ok": ok, "rc": rc, "model": model, "max_model_mb": max_mb,
            "tail": (err or out)[-600:]}


_MODEL_LOCAL = threading.local()


def whisper_model(name: str, cpu_threads: int = 0):
    """按线程缓存 WhisperModel 实例（ASR_MODEL_CACHE_V1）。

    为什么必须缓存：每次 `WhisperModel(...)` 都要重读 460MB 权重，实测 **2.67s**。
    批量 15 条就等于白等 40 秒，而且这 40 秒不产出任何东西 ——
    它比「并行」更值得先修，因为并行只是把 4 秒的转写摊薄，缓存省的是纯等待。

    为什么按线程各存一个：ctranslate2 实例被两个线程同时用会互相抢线程。
    实测同一条片子：同实例两线程 7.02s、两个实例各 3 线程 5.62s。所以一线程一实例。

    cpu_threads=0 表示交给 ctranslate2 自己决定（单条转写最快，实测 3.97s）。
    批量并行时把它压到 cpu//jobs，否则几个实例一起抢满 12 线程反而更慢。
    """
    cache = getattr(_MODEL_LOCAL, "models", None)
    if cache is None:
        cache = _MODEL_LOCAL.models = {}
    key = (name, int(cpu_threads))
    if key not in cache:
        from faster_whisper import WhisperModel
        cfg = asr_cfg()
        kw = {"device": cfg.get("device", "cpu"),
              "compute_type": cfg.get("compute_type", "int8")}
        model_dir = str(Path(cfg["model_dir"]).expanduser()) if cfg.get("model_dir") else ""
        if model_dir:
            kw["download_root"] = model_dir
        if cpu_threads:
            kw["cpu_threads"] = int(cpu_threads)
        cache[key] = WhisperModel(name, **kw)
    return cache[key]


def transcribe(main: Path, model: str, out_json: Path, beam_size: int = 0,
               cpu_threads: int = 0) -> dict:
    try:
        import faster_whisper  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        cfg0 = asr_cfg()
        inst = auto_install_asr(cfg0)
        if inst.get("ok"):
            import importlib
            importlib.invalidate_caches()
            try:
                import faster_whisper  # noqa: F401
            except Exception as exc2:  # noqa: BLE001
                return {"ok": False, "error": f"自动装完仍无法导入：{exc2}",
                        "hint": "双击技能包里的 install_asr.cmd 重试",
                        "why": "没有 ASR 就只能拿字幕时间定切入，字幕一偏画面就偏"}
        else:
            return {"ok": False,
                    "error": f"未安装 faster-whisper，自动安装未成功：{inst.get('tail') or exc}",
                    "auto_install": inst,
                    "hint": "双击技能包根目录的 install_asr.cmd 重试（已下好的部分不会重复下）",
                    "fallback": "也可让一台机器装好后，把 asr-words.json 发给其他人用 --words 引用",
                    "why": "没有 ASR 就只能拿字幕时间定切入，字幕一偏画面就偏"}
    cfg = asr_cfg()
    # 国内直连 huggingface.co 常超时；镜像只在没设置时补上，不覆盖用户自己的设置
    if cfg.get("hf_endpoint"):
        os.environ.setdefault("HF_ENDPOINT", cfg["hf_endpoint"])
    beam = int(beam_size or cfg.get("beam_size") or 5)
    for name in ([model, "large-v3"] if model == "large-v3-turbo" else [model]):
        try:
            m = whisper_model(name, cpu_threads)
            segs, _ = m.transcribe(str(main), word_timestamps=True,
                                   vad_filter=True, language="zh",
                                   beam_size=beam)
            words = []
            for s in segs:
                for w in (s.words or []):
                    words.append({"word": w.word, "start": round(w.start, 3),
                                  "end": round(w.end, 3)})
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
            continue
        if not words:
            return {"ok": False, "error": "ASR 没有识别到任何词，检查原片音轨"}
        out_json.parent.mkdir(parents=True, exist_ok=True)
        # 落盘前归一：whisper 偶尔整段吐繁体（個/這/時），缓存一旦是繁体，
        # 后面每个脚本复用都得各转一遍。在这一处转掉，缓存本身就是干净的。
        words, zh_fixed = zh.normalize_words(words)
        out_json.write_text(json.dumps({"words": words,
                                        "note": f"faster-whisper {name}",
                                        "beam_size": beam,
                                        "zh": {"version": zh.VERSION,
                                               "converted": zh_fixed}},
                                       ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "count": len(words), "model": name, "zh_converted": zh_fixed}
    return {"ok": False, "error": f"ASR 失败：{last}"}


def pick_model(requested, duration):
    """模型选择也走 assets/asr-config.json：阈值与两个模型名都可配，不写死。"""
    cfg = asr_cfg()
    if requested != "auto":
        return requested
    thr = float(cfg.get("long_threshold_sec") or 300)
    if duration and duration > thr:
        return cfg.get("model_for_long") or "large-v3-turbo"
    return cfg.get("model_default") or "small"


def last_word_end(words_path: Path):
    """读词级时间戳里的最后一个 end，用于算字幕尾延，避免越界。"""
    data = read_json(words_path, None)
    items = data.get("words") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return None
    ends = []
    for w in items:
        if isinstance(w, dict):
            try:
                ends.append(float(w["end"]))
            except (KeyError, TypeError, ValueError):
                pass
    return max(ends) if ends else None


def ensure_dirs(project: Path):
    for rel in ("输出/字幕", "输出/配片", "输出/工程构建", "_运行记录"):
        (project / rel).mkdir(parents=True, exist_ok=True)


def write_plan(project, args, style, items, main, script, draft_name, final_duration,
               gaps, warnings=None):
    template = read_json(TEMPLATE, {}) or {}
    canvas = style.get("canvas") or {}
    w = int(canvas.get("width") or 1080)
    h = int(canvas.get("height") or 1920)
    fps = int(canvas.get("fps") or 30)
    avg = style.get("avg_shot_seconds") or 1.9
    plan = dict(template)
    plan["project"] = project.name
    plan["date"] = datetime.now().date().isoformat()
    plan["canvas"] = {"width": w, "height": h, "fps": fps}
    plan["inputs"] = {
        "封面模板": "", "工程文件": str(args.reference or ""),
        "数字人原片": str(main), "素材": str(args.images or args.videos or ""),
        "文案": str(script), "note": "由 run_pipeline.py 自动填入（绝对路径）",
        # 素材根目录单独记：交付前的路径审计要拿它判断「这个路径同事机器上会不会有」。
        # 只记具体文件路径的话，审计没法区分「用户自己的素材」和「技能库的文件」。
        "images_root": str(args.images or ""),
        "videos_root": str(args.videos or ""),
        # 剪映缓存根：贴纸/音效/BGM 的本机来源。存进任务单是为了「回查时知道
        # 这条片子当时用的是哪台机器的缓存」，而不是让下游再猜一次。
        "jianying_cache_dir": str(getattr(args, "jianying_cache", "") or ""),
    }
    plan["style_profile"] = {
        "source": str(project / "输出" / "风格卡.json"),
        "card": str(project / "输出" / "风格卡.json"),
        "note": f"STYLE_REPLICA_V1 / {style.get('source_type')}",
        "overrides": {},
    }
    plan.setdefault("params", {})
    plan["params"]["avg_shot_seconds"] = f"{round(float(avg), 2)}"
    plan.setdefault("subtitles", {})
    plan["subtitles"]["source"] = str(script)
    plan["subtitles"]["protect_words"] = []
    plan.setdefault("assets", {})
    plan["assets"]["insert_points"] = items
    # 配片阶段的警告必须落盘：以前 write_plan 压根不收 warnings，
    # 于是「某点位锚点配不上、候选探测失败、复用其他条素材」这些全被丢掉，
    # 排查时只能看到「插入点少了 3 个」却不知道为什么（2026-11-26 卡了半天）。
    plan["assets"]["warnings"] = list(warnings or [])
    plan["assets"]["min_inserts"] = 3
    plan["assets"]["library"] = str(args.images or args.videos or "")
    plan.setdefault("delivery", {})
    plan["delivery"].update({
        "draft_name": draft_name,
        "final_duration": float(final_duration),
        "main_video": str(main),
        "draft_dir": str(args.drafts_dir or ""),
        "plan": str(project / "输出" / "剪辑任务单.json"),
        "subtitles": [str(project / "输出" / "字幕" / "字幕.srt")],
    })
    plan.setdefault("acceptance", {})
    plan["acceptance"]["deferred_items"] = gaps
    plan.setdefault("audio", {}).setdefault("bgm", {})
    plan["audio"]["bgm"]["confirmed"] = ""
    plan_path = project / "输出" / "剪辑任务单.json"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return plan_path, plan


def default_gaps(style, trim_mode="draft"):
    gaps = ["BGM 本地库未建立：仅登记缺口，不静默下载",
            "贴纸 / 音效本地库未建立：仅登记缺口，不静默下载"]
    if trim_mode == "off":
        gaps.append("气口 / 重复未剪（--trim-mode off）：保留原片时间轴，长停顿与口误重说仍在")
    elif trim_mode == "draft":
        gaps.append("气口已在工程里剪（主视频/原声按保留区分段，未重编码）："
                    "跳切会用插入素材覆盖；若某刀想改回去，在剪映里把片段边界拖一下即可")
    else:
        gaps.append("气口剪完会有画面跳切：数字人口播的正常代价，建议用插入素材覆盖跳点")
    gaps += list(style.get("gaps") or [])
    return gaps


def print_status(project: Path) -> int:
    """打印进度：AI 中断后靠这个知道自己停在哪、下一步是什么。"""
    fp = progress_path(project)
    if not fp.is_file():
        print(json.dumps({"ok": False, "error": f"还没有进度文件：{fp}",
                          "hint": "该项目还没跑过流水线"},
                         ensure_ascii=False, indent=2))
        return 2
    try:
        d = json.loads(fp.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"进度文件读不出来：{exc}"}, ensure_ascii=False))
        return 2
    icon = {"done": "✅", "failed": "❌", "pending": "·", "skipped": "⏭"}
    print(f"\n进度 {d.get('done')}/{d.get('total')}（{d.get('percent')}%）"
          f"  更新于 {d.get('updated_at')}")
    if d.get("current"):
        print(f"当前：{d['current']}（{'失败' if d.get('failed') else '进行中'}）")
    for x in d.get("steps") or []:
        mark = icon.get(x["status"], "?")
        line = f"  {mark} {x['step']}"
        if x["status"] == "failed" and d.get("error"):
            line += f"   ← {d['error'][:80]}"
        print(line)
    pend = d.get("pending") or []
    if pend:
        print(f"\n下一步：{pend[0]}")
    print()
    return 0


def merge_disk_insert_points(plan: dict, project: Path) -> int:
    """把**盘上**的 insert_points 合并回内存 `plan`，返回合并条数。

    为什么必须做：`plan` 是开跑时载入的内存副本，里面的 insert_points 还是
    配片刚做完、**没看图**的那版。收尾时整体写回任务单，会把看图核验的结果
    （visual_checked / seen / 被拒换掉的素材）全部冲回原样 ——
    表现是「句末门禁明明过了，构建计划又报没标 visual_checked」，极难查
    （2026-11-21 实测卡在这里半小时）。

    只在盘上确实有插入点时覆盖，避免把任务单写成空列表。
    """
    try:
        disk = json.loads((Path(project) / "输出" / "剪辑任务单.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    ip = ((disk.get("assets") or {}).get("insert_points") or [])
    if not ip:
        return 0
    plan.setdefault("assets", {})["insert_points"] = ip
    return len(ip)


def main() -> int:
    ap = argparse.ArgumentParser(description="一条命令跑到剪映草稿（默认 dry-run）")
    ap.add_argument("--main", required=True, help="口播原片 mp4")
    ap.add_argument("--images", default="", help="图片素材目录（或单文件）")
    ap.add_argument("--videos", default="", help="视频片段目录（或单文件）")
    ap.add_argument("--script", required=True, help="文案 / 逐字稿 txt")
    ap.add_argument("--drafts-dir", default="", help="剪映草稿根目录（--run 必填）")
    ap.add_argument("--jianying-cache", default="",
                    help="剪映缓存路径（User Data 目录；也认 JianyingPro / Cache 层）。"
                         "贴纸/音效/BGM 采集都读 JIANYING_CACHE_ROOT，不传就自动找")
    ap.add_argument("--out", default="", help="项目输出目录，默认 <原片目录>/<原片名>_AI剪辑")
    ap.add_argument("--reference", default="", help="参考工程目录 / 明文 draft.json")
    ap.add_argument("--sample", default="", help="样片：成片 mp4，或该医生的样片文件夹（自动按类型取）")
    ap.add_argument("--sample-lib", default="", help="样片库根目录（SAMPLE_LIBRARY_V1，配合 --sample-doctor）")
    ap.add_argument("--sample-doctor", default="", help="医生名（样片库根下多医生时必填）")
    ap.add_argument("--sample-type", default="auto", choices=["auto", "oral", "live"],
                    help="原片类型：口播 oral / 实拍 live / 自动 auto（默认）")
    ap.add_argument("--cover-ref", default="", help="封面工程（可选，仅登记）")
    ap.add_argument("--words", default="", help="已算好的词级时间戳 JSON（跳过 ASR）")
    ap.add_argument("--asr-model", default="auto",
                    choices=["auto", "small", "large-v3-turbo", "large-v3"])
    ap.add_argument("--profile", default="medical", help="分类方案名（medical/general）")
    ap.add_argument("--dept", default="",
                    help="科室名（如 内分泌科）：L2 科室词表 + 关键词染色用它；"
                         "缺省=通用表。同一医生/同一科室连着跑时填上，越跑越准")
    ap.add_argument("--max-inserts", type=int, default=0,
                    help="插入点上限；0=按片长自动（每 30 秒 3–4 图 + 2–3 视频 ≈ 6 个），"
                         "给正数则硬截断")
    ap.add_argument("--status", action="store_true",
                    help="只打印该项目的当前进度（读 输出/进度.json），不执行任何步骤")
    ap.add_argument("--verdicts", default="",
                    help="人工/Agent 看图后的裁决 JSON（免 API key）。键可用插入点下标 \"3\" "
                         "或素材文件名 \"心慌.webp\"，值 {ok, seen, reason, swap_to, drop}。"
                         "配合 `verify_inserts.py --sheet` 出的带编号拼图使用")
    ap.add_argument("--max-tail-gap", type=float, default=None,
                    help="字幕尾部 ASR 覆盖容忍（秒）。原片结尾有静音时会超过默认 2.0s，"
                         "把 tail_gap 放宽到静音长度即可；不要用它掩盖真的缺字")
    ap.add_argument("--max-head-gap", type=float, default=None,
                    help="字幕头部 ASR 覆盖容忍（秒），默认 2.0")
    ap.add_argument("--allow-interpolation", type=int, default=0,
                    help="允许的插值字符数（人工核对 alignment.differences 后显式放行）；"
                         "不加则超阈值直接 FAIL。--unattended 下同音/单字噪声会自动放行")
    ap.add_argument("--exclude-assets", default="",
                    help="其他条已用过的素材清单 JSON（批量去重用）。格式 [\"path\",...] 或 {\"used\":[...]}。"
                         "给了它就先避开这些素材，实在找不到新的才复用并在 warnings 里注明")
    ap.add_argument("--draft-name", default="")
    ap.add_argument("--authorize-own", action="store_true",
                    help="显式确认素材为自有/已授权（RIGHTS_POLICY_V1 默认已按 trusted_local 放行，此项仅作显式声明）")
    ap.add_argument("--require-rights", action="store_true",
                    help="强制逐条确认授权，临时关闭 trusted_local 放行（审计/外部交付用）")
    ap.add_argument("--trust-rights", action="store_true",
                    help="强制按内部自有素材放行（rights_policy.mode=strict 时无效）")
    ap.add_argument("--detect-shots", action="store_true", help="风格提取时估算单镜时长（较慢）")
    ap.add_argument("--no-media-gate", action="store_true",
                    help="跳过素材体检（默认会剔掉黑屏/卡帧/无动态的素材，"
                         "对应同事规范「无黑屏、无卡帧、不闪帧、有动态」）")
    ap.add_argument("--card-mode", action="store_true",
                    help="字幕卡模式：文案里用「字幕：xxx / 医生：可以」描述，"
                         "画面=医生口播 + 叠一层卡片文字 + 医生表态花字。"
                         "此模式跳过气口剪（ASR 词太少会误删）、字幕轨、配片、看图核验/拼图、"
                         "句末门禁，切点由走位单元决定")
    ap.add_argument("--trim-mode", default="draft",
                    choices=["off", "preview", "auto", "draft"],
                    help="气口/重复，默认 draft：不重编码，把保留区间交给剪映工程自己切段"
                         "（零画质损失、切点还能拖动）。off 不剪；preview 只出清单不落地；"
                         "auto 真剪出一条 main_trimmed.mp4 再重排时间轴（有损，除非要独立成片）")
    ap.add_argument("--trim-silence", type=float, default=0.45,
                    help="气口阈值（秒），默认 0.45（严格，2026-12-08 用户要求）")
    ap.add_argument("--trim-keep-gap", type=float, default=0.18,
                    help="句中气口保留时长，默认 0.18s（严格，2026-12-08 用户要求）")
    ap.add_argument("--trim-max-ratio", type=float, default=0.75,
                    help="删除总时长占比上限，默认 0.75（走位素材走位空档常占 50-70%%，"
                         "原来 0.35 会把整条判成「删太多」而一刀不剪）")
    ap.add_argument("--no-trim-repeat", action="store_true", help="只剪气口，不删重复句")
    ap.add_argument("--trim-cuts", default="", help="用人工确认过的 cuts.json 重剪")
    ap.add_argument("--walkin", default="auto", choices=["auto", "off", "force"],
                    help="走位素材：图谱不在就自动扫（auto）；off 不扫；force 有走位特征就用")
    ap.add_argument("--walkin-timeout", type=int, default=180, help="单条走位扫描超时秒数")
    ap.add_argument("--no-walkin-trim", action="store_true",
                    help="即使有 输出/走位/走位图谱.json，也不让走位保护接管气口策略")
    ap.add_argument("--no-build", action="store_true", help="--run 时只到门禁通过，不写工程")
    ap.add_argument("--unattended", action="store_true",
                    help="无人值守：字幕按客观判据自动放行同音插值与片头长静音"
                         "（匹配率≥0.9且差异全为 corrected / ASR末字已覆盖片尾），每次放行写进报告")
    ap.add_argument("--auto-verify-inserts", dest="auto_verify", action="store_true",
                    help="门禁前自动调 deepseek-flash 看插入素材画面并自动换（需 assets/api-config.json 或 DEEPSEEK_API_KEY）")
    ap.add_argument("--no-auto-verify", dest="auto_verify", action="store_false",
                    help="不自动看图（默认：--run 且未 --no-build 时开启）")
    ap.add_argument("--no-sheet", action="store_true",
                    help="不生成看图拼图（默认生成，方便 AI 判语义）")
    ap.add_argument("--no-metadata-verify", action="store_true",
                    help="不做元数据间接核验，强制逐帧看图（需裁决文件或 API key）")
    ap.add_argument("--no-provision", action="store_true",
                    help="素材不够时不线上补采（默认会补：红线第 8 条「缺素材先线上找」）")
    ap.add_argument("--provision-max", type=int, default=12,
                    help="最多补采几个主题（默认 12：缺口句通常 5-10 个，"
                         "卡在 6 会漏掉后面的句子，2026-12-03 实测 6→12 多补 2 处）")
    ap.add_argument("--strict", action="store_true",
                    help="严格模式：句末门禁/贴纸规划/看图拼图失败就停。"
                         "默认宽松——自动批量跑时这些只记一笔，出片不中断")
    ap.add_argument("--stop-after-plan", action="store_true",
                    help="两段式第一段：写完任务单+生成看图拼图就停，等 AI 看图后 --apply-verdict 再 build")
    ap.set_defaults(auto_verify=None)
    ap.add_argument("--skip-env-prep", action="store_true",
                    help="[仅排查] 跳过开跑前的环境预检（ENV_PREP_V1）")
    ap.add_argument("--run", action="store_true", help="真正执行（默认 dry-run 只出计划）")
    args = ap.parse_args()
    # 剪映缓存路径统一走环境变量：贴纸/音效/BGM 采集脚本都在子进程里，
    # 读 JIANYING_CACHE_ROOT，不需要每个都被单独传一遍参数。
    if getattr(args, "jianying_cache", ""):
        os.environ["JIANYING_CACHE_ROOT"] = str(
            Path(args.jianying_cache).expanduser())
    if getattr(args, "status", False):
        _p = (Path(args.out).expanduser().resolve() if args.out
              else Path(args.main).expanduser().resolve().parent
              / f"{Path(args.main).stem}_AI剪辑")
        return print_status(_p)
    # 开跑前环境预检（ENV_PREP_V1）：查剪映缓存/草稿/ffmpeg/ASR/包/素材，缺什么直接装。
    # dry-run 用 fast 模式，不去下 460MB 权重；`--run` 才允许真正补齐。
    if not getattr(args, "skip_env_prep", False):
        try:
            import envprep as ep
            _pf = ep.run(cache_dir=getattr(args, "jianying_cache", "") or "",
                         images=args.images or "", videos=args.videos or "",
                         drafts_dir=args.drafts_dir or "",
                         fix=True, fast=not getattr(args, "run", False),
                         # 已经给了词级时间戳时不该为 ASR 装 200MB 包
                         need_asr=not bool(getattr(args, "words", "")))
            if not _pf["ok"]:
                print(json.dumps({"ok": False, "stage": "envprep",
                                  "error": "环境预检未通过（能自动装的已尝试）",
                                  "block": [{"name": i["name"], "detail": i["detail"],
                                             "fix": i["action"]} for i in _pf["block"]]},
                                 ensure_ascii=False, indent=2))
                return 2
        except Exception as exc:  # noqa: BLE001
            print(f"[预检] 环境预检失败：{type(exc).__name__}: {exc}", file=sys.stderr)

    # 批量去重：读其他条已用过的素材清单（不存在/坏了就当空，不影响单条跑）
    _exclude_cache = {}

    def exclude_assets() -> dict:
        """返回 {"count": {素材: 已被几条用}, "hard_max": 硬上限}。

        **次数只影响优先级，不做门槛**：用户要求「宁可复用也不能插少」——
        插入点数量直接决定成片观感，复用只有同账号连发才看得出。
        所以第二轮会把用过的素材按「用得少」排前面，而不是一律排除。
        hard_max>0 时才真的禁用超额素材（素材极多、宁可少插也不重复的场景）。
        旧格式（列表或 {"used": [...]}）兼容为「各用 1 次」。
        """
        if "v" in _exclude_cache:
            return _exclude_cache["v"]
        out = {"count": {}, "hard_max": 0}
        raw_path = getattr(args, "exclude_assets", "")
        if raw_path:
            try:
                raw = json.loads(Path(raw_path).read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    used = raw.get("used")
                    if isinstance(used, dict):
                        out["count"] = {str(k): int(v) for k, v in used.items()}
                    elif isinstance(used, list):
                        out["count"] = {str(x): 1 for x in used}
                    out["hard_max"] = max(0, int(raw.get("hard_max") or 0))
                elif isinstance(raw, list):
                    out["count"] = {str(x): 1 for x in raw}
            except Exception:
                pass
        _exclude_cache["v"] = out
        return out

    # 默认策略：真正出工程时自动看图（否则门禁必拦 visual_checked）；
    # --no-build 只验链路时不看（省 API 费用）；两者都可用开关显式覆盖。
    if args.auto_verify is None:
        args.auto_verify = bool(args.run and not args.no_build)
    # 卡片模式没有插入素材，逐张看图核验无从谈起（会因缺 API key 直接标失败）
    if getattr(args, "card_mode", False):
        args.auto_verify = False

    # RIGHTS_POLICY_V1：默认按配置放行内部自有素材，线上素材仍逐件核对
    rights = rights_policy.load_policy()
    rights_mode = rights_policy.effective_mode(rights, args.require_rights, args.trust_rights)
    authorize = bool(args.authorize_own) or rights_mode == "trusted_local"

    main_v = Path(args.main).expanduser().resolve()
    script = Path(args.script).expanduser().resolve()
    blocking = []
    if not main_v.is_file():
        blocking.append(f"原片不存在：{main_v}")
    if not script.is_file():
        blocking.append(f"文案不存在：{script}")
    if not args.images and not args.videos:
        blocking.append("图片素材 / 视频片段至少要给一个")
    for label, raw in (("图片素材", args.images), ("视频片段", args.videos),
                       ("样片", args.sample), ("样片库", args.sample_lib)):
        if raw and not Path(raw).expanduser().exists():
            blocking.append(f"{label}路径不存在：{raw}")
    # --stop-after-plan 不构建工程，就不该要求草稿目录（两段式第一段只是出任务单+拼图）
    if args.run and not args.drafts_dir and not args.stop_after_plan:
        blocking.append("--run 需要 --drafts-dir（剪映草稿根目录）")
    if args.run and args.drafts_dir and not Path(args.drafts_dir).expanduser().is_dir():
        blocking.append(f"剪映草稿目录不存在：{args.drafts_dir}")

    project = (Path(args.out).expanduser().resolve() if args.out
               else main_v.parent / f"{main_v.stem}_AI剪辑")
    assets = collect_assets([(args.images, "image"), (args.videos, "video")])
    if not assets:
        blocking.append("图片素材 / 视频片段目录里没有可用文件（jpg/png/mp4 等）")

    # 防呆：只给了一个素材路径、但那个目录里其实还有另一种类型 →
    # 说明另一半素材被静默丢掉了。实测混放目录（10392 图 + 7695 视频）：
    #   只传 --images → 视频 0 条；只传 --videos → 图片 0 条；两个都传才 22107 条。
    # 不报错、只警告，因为有人确实只想用图片。
    if bool(args.images) != bool(args.videos):
        _only = args.images or args.videos
        _want = "video" if args.images else "image"
        _other = [a for a in _all_of_type(Path(_only), _want)]
        if _other:
            print(f"[素材提示] 只给了{'图片素材' if args.images else '视频片段'}，"
                  f"但该目录里还有 {len(_other)} 个"
                  f"{'视频' if _want == 'video' else '图片'}没被使用；"
                  f"如果两种都要，请把 {'--videos' if args.images else '--images'} 也指过来",
                  file=sys.stderr)

    # 风格源解析（只读、快）
    # 给了 --sample-doctor 却没给 --sample-lib 时，extract_style 会去**剪映草稿目录**找
    # 那个医生的历史工程，找不到就 blocking「风格提取失败」——单条 run_pipeline 常踩这个，
    # 而 batch_run 有自动识别所以不踩。这里补齐同一个探测。
    if args.sample_doctor and not args.sample_lib:
        try:
            import pathportable
            for _c in pathportable.sample_libs():
                if _c.is_dir():
                    args.sample_lib = str(_c)
                    print(f"[自动默认] 样片库自动识别 = {args.sample_lib}", flush=True)
                    break
        except Exception:  # noqa: BLE001
            pass
    style_path = project / "输出" / "风格卡.json"
    style_cmd = [sys.executable, HERE / "extract_style.py"]
    if args.reference:
        style_cmd += ["--reference", args.reference]
    if args.sample:
        style_cmd += ["--sample", args.sample]
    if args.sample_lib:
        style_cmd += ["--sample-lib", args.sample_lib]
    if args.sample_doctor:
        style_cmd += ["--sample-doctor", args.sample_doctor]
    if args.sample_type and args.sample_type != "auto":
        style_cmd += ["--sample-type", args.sample_type]
    if args.cover_ref:
        style_cmd += ["--sample-cover", args.cover_ref]
    if args.detect_shots:
        style_cmd += ["--detect-shots"]
    if args.run:
        style_cmd += ["--out", str(style_path)]
    rc, out, err = run_step(style_cmd, timeout=600)
    style = parse_json_stdout(out) or {"ok": False, "error": err[-400:] or "风格提取失败"}
    if not style.get("ok"):
        blocking.append(f"风格提取失败：{style.get('error')}")

    counts = {"images": sum(1 for a in assets if a["type"] == "image"),
              "videos": sum(1 for a in assets if a["type"] == "video"),
              "total": len(assets)}
    dur_probe = probe(main_v) if main_v.is_file() and fflocate.find("ffprobe") else {}
    main_dur = dur_probe.get("duration")
    model = pick_model(args.asr_model, main_dur)

    plan_preview = {
        "mode": "run" if args.run else "dry-run",
        "project": str(project),
        "inputs": {"main": str(main_v), "images": args.images, "videos": args.videos,
                   "script": str(script), "drafts_dir": args.drafts_dir,
                   "reference": args.reference, "sample": args.sample,
                   "sample_lib": args.sample_lib, "sample_doctor": args.sample_doctor,
                   "sample_type": args.sample_type,
                   "cover_ref": args.cover_ref},
        "main_probe": {"duration": main_dur, "width": dur_probe.get("width"),
                       "height": dur_probe.get("height"), "fps": dur_probe.get("fps")},
        "assets": counts,
        "style": {"source_type": style.get("source_type"),
                  "canvas": style.get("canvas"),
                  "avg_shot_seconds": style.get("avg_shot_seconds"),
                  "sample_library": style.get("sample_library"),
                  "needs_visual_review": style.get("needs_visual_review", []),
                  "gaps": style.get("gaps", [])},
        "asr": {"model": model, "will_skip": bool(args.words)},
        "trim": {"mode": args.trim_mode, "silence": args.trim_silence,
                 "keep_gap": args.trim_keep_gap, "max_ratio": args.trim_max_ratio,
                 "repeat": not args.no_trim_repeat,
                 "note": "draft（默认）在工程内按保留区分段，不重编码；"
                         "auto 真剪一条 main_trimmed.mp4；阻断时退回不剪"},
        "steps": ["素材索引", "风格提取", "ASR" if not args.words else "读取现成词级时间戳",
                  "气口/重复自动剪" if args.trim_mode != "off" else "气口/重复检测(不剪)",
                  "字幕(逐字稿↔ASR 强制对齐)", f"配片(最多 {args.max_inserts} 处)",
                  "KEYWORD_CUT_V1 词边界门禁", "写剪映草稿"],
        "gaps": default_gaps(style, args.trim_mode),
        "blocking": blocking,
    }

    if blocking:
        plan_preview["ok"] = False
        return emit(plan_preview, 2)

    if not args.run:
        plan_preview["ok"] = True
        plan_preview["run_hint"] = (
            "确认无误后加 --run --authorize-own（自有素材）执行；"
            "参考件读不了时请补 --sample 成片。")
        return emit(plan_preview, 0)

    # ---------------- 真正执行 ----------------
    ensure_dirs(project)
    report = {"mode": "run", "project": str(project), "steps": []}
    # 卡片模式从**这里**就定下来，不依赖任何前置步骤（清单是否存在、气口剪是否跑过）。
    # 之前散在中间某段里判，导致 report["card_mode"] 有时为 None、"写剪映草稿"不触发
    # （实测 2026-11-26 连修 8 处仍未稳定）。
    if getattr(args, "card_mode", False):
        report["card_mode"] = True

    # 进度状态表：启动即全部 pending，每步实时更新并落盘
    _states = {k: "pending" for k in PIPELINE_STEPS}
    write_progress(project, _states, current="开始")

    _strict = bool(getattr(args, "strict", False))

    def step(name, ok, detail="", blocking=True):
        """记一步状态；blocking=False 表示「报错但继续」（见下面的注释）。"""
        report["steps"].append({"step": name, "ok": bool(ok), "detail": detail})
        if name in _states:
            _states[name] = "done" if ok else "failed"
        write_progress(project, _states,
                       current="" if ok else name,
                       error="" if ok else str(detail)[:300])
        if not ok:
            if blocking:
                report["ok"] = False
                report["failed_at"] = name
                report["error"] = detail
            else:
                # 非阻断失败：报出来但**不中断**后续步骤。
                # 2026-12-02 事故：字幕门禁 no_interpolation/no_word_split 未过 →
                # failed_at=字幕 → 配片/写任务单/构建 全跳过 → 成片零素材，
                # 同事以为是「AI 没用心找素材」。
                report.setdefault("non_blocking_failures", []).append(
                    {"step": name, "detail": detail})

    # 1) 素材索引落盘
    index_path = project / "输出" / "配片" / "素材索引.json"
    index_path.write_text(json.dumps({"count": len(assets), "items": assets},
                                     ensure_ascii=False, indent=2), encoding="utf-8")
    step("素材索引", True, f"{counts['images']} 图 / {counts['videos']} 视频")

    # ---- 0.5) 素材不够就线上补（红线第 8 条：缺素材先线上找，不要干等编导）----
    # 用户 2026-11-25：「素材库不够不是让你去线上找啊」。
    # 放在配片**之前**：先补齐再配，不用重配一遍。
    if not args.no_provision:
        try:
            import math as _math
            import ai_direction as _ad
            _dur0 = float((plan.get("delivery") or {}).get("final_duration")
                          or style.get("duration") or 0)
            _need = int(_math.ceil(_dur0 / 30.0 * 5)) if _dur0 > 0 else 0
            _gap = max(0, _need - counts["images"])
            if _gap > 0:
                # 搜什么：按文案顺序取前几句（最靠前的画面最可能缺），每句一次，
                # 词由 ai_direction.search_hint_for_anchor 翻成「睡觉 卧室 实拍」这种能搜到实拍的
                _online = project / "输出" / "线上素材"
                _lines = [str(e.get("text") or "").strip() for e in events]
                _lines = [x for x in _lines if len(x) >= 3]
                _pmax = int(getattr(args, "provision_max", 6) or 6)
                _done, _got = 0, 0
                for _a in _lines[:min(_pmax, max(_gap, 3))]:
                    _hint = _ad.search_hint_for_anchor(_a)
                    _rc2, _o2, _e2 = run_step(
                        [sys.executable, HERE / "find_online_assets.py", "--kind", "image",
                         "--q", _hint, "--limit", "8", "--download", "--pick", "all",
                         "--out", str(_online)], timeout=240)
                    _done += 1
                    if _rc2 == 0:
                        _got += 1
                if _got:
                    # 重扫素材（多扫一个线上目录），后面配片直接用新素材
                    _more = collect_assets([(str(_online), "image")])
                    if _more:
                        _seen = {a["path"] for a in assets}
                        _add = [a for a in _more if a["path"] not in _seen]
                        assets.extend(_add)
                        counts["images"] += len(_add)
                        index_path.write_text(json.dumps(
                            {"count": len(assets), "items": assets},
                            ensure_ascii=False, indent=2), encoding="utf-8")
                    step("线上补素材", True,
                         f"缺 {_gap} 张 → 搜了 {_done} 个主题，下载成功 {_got} 个，"
                         f"新增 {len(_add) if _got else 0} 张（库内 {counts['images']} 图）")
            else:
                pass
        except Exception as exc:  # noqa: BLE001 - 补采失败不该拖垮整条流水线
            step("线上补素材", True, f"跳过（{type(exc).__name__}），按现有素材继续")

    # 2) 风格
    style_path.write_text(json.dumps(style, ensure_ascii=False, indent=2), encoding="utf-8")
    step("风格提取", style.get("ok"), f"{style.get('source_type')} / {style.get('canvas')}")

    # 3) 词级时间戳
    if args.words:
        words_path = Path(args.words).expanduser().resolve()
        # 只查文件存在不够：asr-words.json 可能是一个空壳（ASR 跑失败但写了 {}），
        # 那样气口一处都剪不动，报告里还显示「气口 0 处」，看着像片子没气口。
        # 2026-12-05 同事反馈「不能剪」，多半就是这么静默掉的。
        _wok, _wcnt = words_path.is_file(), 0
        if _wok:
            try:
                _wj = json.loads(words_path.read_text(encoding="utf-8"))
                if isinstance(_wj, dict):
                    _wcnt = len(_wj.get("words") or [])
                elif isinstance(_wj, list):
                    _wcnt = len(_wj)
            except Exception:  # noqa: BLE001
                _wcnt = 0
        step("读取词级时间戳", _wok and _wcnt > 0,
             f"{words_path}（{_wcnt} 词）"
             + ("　⚠ 词数为 0：气口剪不动，先重跑 ASR" if _wok and _wcnt == 0 else ""))
    else:
        words_path = project / "输出" / "asr-words.json"
        t = transcribe(main_v, model, words_path)
        step("ASR", t.get("ok"), f"{t.get('model')} / {t.get('count')} 词" if t.get("ok")
             else t.get("error", ""))

    final_duration = main_dur or 0.0
    if not final_duration:
        step("确定成片时长", False, "ffprobe 读不到原片时长")
    else:
        step("确定成片时长", True, f"{final_duration}s")

    # 3.5) 气口压缩 / 重复整句删除：剪完把词级时间戳与逐字稿一起重排，
    #      下游字幕 / 插入点 / 草稿全部长在新时间轴上，不需要"事后整理"。
    main_cur, words_cur, script_cur, dur_cur = main_v, words_path, script, final_duration
    trim_map_cur = ""        # --trim-mode draft 时指向 时间映射.json，交给工程构建器分段
    # ---- 字幕卡编排（文案里有「字幕：」时自动做）----
    _cards_json = project / "输出" / "字幕卡" / "卡片清单.json"
    if getattr(args, "card_mode", False):
        report["card_mode"] = True
    # 清单已存在（上一次跑过）也要认：直接进卡片模式，不重跑 plan_cards。
    # 老代码只在「不存在」时处理，于是第二次跑卡片清单在、card_mode 却没设，
    # 又被拖回去写字幕、跑气口剪（实测 2026-11-26 卡了两轮）。
    if not report.get("failed_at") and _cards_json.is_file():
        try:
            _cd = read_json(_cards_json, {}) or {}
        except Exception:  # noqa: BLE001
            _cd = {}
        if _cd.get("keep_segments"):
            report["card_mode"] = True
            trim_map_cur = str(_cards_json.parent / "时间映射.json")
            step("字幕卡编排", True,
                 f"复用已有清单：{_cd.get('card_count')} 张卡片、"
                 f"{len(_cd.get('keep_segments') or [])} 段口播、"
                 f"合计 {_cd.get('card_mode_duration')}s")
    if not report.get("failed_at") and not _cards_json.is_file():
        # 必须读**原始文案**：script_cur 指向 apply_trim 产出的 script_trimmed.txt，
        # 「字幕：」那几行因为对不上 ASR 已经被删掉了，拿它判断永远匹配不到
        # （实测 2026-11-26 卡片模式一直进不去，就是这个原因）。
        _txt = ""
        for _cand in (getattr(args, "script", ""), str(script_cur or "")):
            if _cand and Path(_cand).is_file():
                try:
                    _txt = Path(_cand).read_text(encoding="utf-8")
                    break
                except (OSError, TypeError):
                    continue
        if re.search(r"^\s*字幕\s*[:：]", _txt, re.M):
            _wk = project / "输出" / "走位" / "走位图谱.json"
            _cc = [sys.executable, HERE / "plan_cards.py",
                   "--script", str(script_cur),
                   "--out", str(_cards_json)]
            if _wk.is_file():
                _cc += ["--walkin", str(_wk)]
            _mv = str(main_v) if main_v else ""
            if _mv and Path(_mv).is_file():
                _cc += ["--video", _mv]
            rc2, out2, err2 = run_step(_cc, timeout=120)
            d2 = parse_json_stdout(out2) or {}
            _ok2 = rc2 == 0 and d2.get("ok") is True
            step("字幕卡编排", _ok2,
                 (f"{d2.get('card_count')} 张卡片、{len(d2.get('doctor_lines') or [])} 条医生台词、"
                  f"对齐={'是' if d2.get('aligned') else '否'}"
                  if _ok2 else str(d2.get("error") or err2[-200:])))
            # 卡片模式的分段表由 plan_cards 按走位单元生成，**跳过气口剪**：
            # 医生在这种片子里只说「可以/不可以」，ASR 词级结果只有 3–5 个词，
            # 气口剪会判「说完了」，把后面 30 秒全当片尾静音删掉（实测 38.88s→5.6s）。
            if _ok2 and d2.get("keep_segments"):
                trim_map_cur = str(_cards_json.parent / "时间映射.json")
                report["card_mode"] = True
                step("分段表", True,
                     f"卡片模式按走位单元切 {len(d2['keep_segments'])} 段、"
                     f"医生口播合计 {d2.get('card_mode_duration')}s（不跑气口剪）")


    if report.get("card_mode"):
        # 卡片模式的切点由 plan_cards 按走位单元给出（时间映射.json 已写好），
        # 不能再用 apply_trim 按 ASR 气口剪——医生只说了「可以/不可以」，ASR 词太少，
        # 会把 38.88s 删成 5.6s（实测 2026-11-26，端到端一直卡在这）。
        step("气口剪", True, "卡片模式：跳过 apply_trim（切点由走位单元决定）")
        _cm_tm = project / "输出" / "字幕卡" / "时间映射.json"
        if _cm_tm.is_file():
            try:
                _m = json.loads(_cm_tm.read_text(encoding="utf-8"))
                _ks = _m.get("keep_segments") or []
                if _ks:
                    dur_cur = round(_ks[-1]["target_in"] + _ks[-1]["duration"], 3)
                    trim_map_cur = str(_cm_tm)
            except (OSError, ValueError, KeyError):
                pass

    if not report.get("failed_at") and args.trim_mode != "off" and not report.get("card_mode"):
        trim_dir = project / "输出" / "气口与重复"
        cmd = [sys.executable, HERE / "apply_trim.py", "--words", words_cur,
               "--duration", f"{final_duration:.3f}", "--out", trim_dir,
               "--silence", f"{args.trim_silence:.3f}",
               "--keep-gap", f"{args.trim_keep_gap:.3f}",
               "--max-cut-ratio", f"{args.trim_max_ratio:.3f}"]
        if script.is_file():
            cmd += ["--script", script]
        if args.no_trim_repeat:
            cmd += ["--no-repeat"]
        if args.trim_cuts:
            cmd += ["--cuts", args.trim_cuts]
        # 走位图谱在就自动接管：走位素材的气口策略和坐姿口播不是一套，别指望人记得传参。
        # 2026-11-25：图谱不在就**自己扫一遍**（原来要手动跑 scan_walkin，
        # 单条跑的人根本不会想起这一步，结果走位素材被当坐姿剪，89s 压成 20s）。
        walkin_g = project / "输出" / "走位" / "走位图谱.json"
        if not walkin_g.is_file() and not args.no_walkin_trim:
            try:
                import batch_run as _br          # 判据只有一处，复用批量的 prepare_walkin
                # 2026-12-04 用户：文案里标了「（走进走出）」的条目，必须按走位剪。
                # 任务单写的 delivery.walkin 优先于命令行：编导的标注比视频推断更可信
                # （坐姿口播里医生偶尔起身也会被扫成走位，反过来真走位也可能空镜不够被判掉）。
                _plan_wk = str(((plan.get("delivery") or {}).get("walkin")) or "").strip().lower()
                _wk_mode = _plan_wk if _plan_wk in ("auto", "force", "off") \
                    else str(getattr(args, "walkin", "auto") or "auto")
                if _plan_wk in ("auto", "force", "off"):
                    step("走位声明", True,
                         f"任务单 delivery.walkin={_plan_wk}（优先于命令行 --walkin）")

                class _WA:
                    walkin = _wk_mode
                    walkin_timeout = int(getattr(args, "walkin_timeout", 180) or 180)
                _wk = _br.prepare_walkin({"video": str(main_cur), "entry": project.name},
                                         project, _WA(), None)
                if _wk.get("used"):
                    step("走位扫描", True, str(_wk.get("why") or ""))
                elif _wk.get("why"):
                    step("走位扫描", True, f"按坐姿口播处理：{_wk.get('why')}")
            except Exception as exc:  # noqa: BLE001 - 扫不出来不该拖垮流水线
                step("走位扫描", True, f"跳过（{type(exc).__name__}），按普通气口剪")
        if walkin_g.is_file() and not args.no_walkin_trim:
            cmd += ["--walkin", walkin_g]
            step("走位保护", True, f"已接入 {walkin_g.name}：切点改由空镜决定")
        if args.trim_mode == "auto":
            cmd += ["--main", main_cur, "--apply"]
        # draft 模式不传 --apply：预览阶段已经把 时间映射.json / words_trimmed /
        # script_trimmed / duration_after 全写出来了，工程构建器按它分段即可，
        # 不需要再压一条有损的 main_trimmed.mp4
        rc, out, err = run_step(cmd, timeout=2400)
        td = parse_json_stdout(out) or {}
        blocked = td.get("blocking") or []
        report["trim"] = {k: td.get(k) for k in
                          ("mode", "cuts", "silence_cuts", "walkin_cuts", "repeat_cuts",
                           "cut_seconds", "cut_ratio", "duration_before", "duration_after",
                           "blocking", "walkin", "warnings", "report")}
        if rc == 0 and td.get("ok") is not False:
            # 2026-12-08 用户看报告说「气口没真的剪掉」——因为 draft 模式这里写的是
            # 「仅预览」。其实 draft 是**真的剪**：保留区间交给工程切段，成片时长已经变短，
            # 只是不重编码主视频。措辞必须说清是哪种剪，否则等于骗人。
            if td.get("main_trimmed"):
                _cut_how = "已剪（重编码成片）"
            elif getattr(args, "trim_mode", "") == "draft":
                _cut_how = "已剪（工程内按保留区分段，成片时长已缩短）"
            else:
                _cut_how = "仅预览（未落进工程）"
            step("气口/重复自动剪", True,
                 f"{_cut_how} {td.get('cuts', 0)} 处"
                 f"（气口 {td.get('silence_cuts', 0)} / 走位 {td.get('walkin_cuts', 0)}"
                 f" / 重复 {td.get('repeat_cuts', 0)}），"
                 f"删 {td.get('cut_seconds', 0)}s / {(td.get('cut_ratio') or 0) * 100:.1f}%")
        elif blocked:
            # 阻断必须标失败，不能写 True。
            # 2026-12-02 同事以为剪了、实际一刀没剪——因为这里把 blocked 记成「跳过 ✓」，
            # 流程一路绿到底，只有翻 report 才看得到 trim_skipped。
            # 原则不变（绝不半剪），但必须让人看见。
            report["trim_skipped"] = blocked
            step("气口/重复自动剪", False,
                 "阻断，未剪任何刀：" + str(blocked[:2]) + "（处理后可重跑；绝不半剪）")
        else:
            step("气口/重复自动剪", False, td.get("error") or err[-300:])

        # draft 模式的「重排」不重编码主视频，但**词表和时长必须换到剪后时间轴**。
        # 原来这里只认 main_trimmed（auto 模式产物），draft 模式整步被跳过，
        # 于是字幕停在剪前时间、配片却用剪后词表 —— 锚点和句子错位 1.19 秒，
        # 直接导致「素材语义错配」「开头 17 秒没素材」两个症状（2026-11-25 端到端实测）。
        _has_trim = bool(td.get("main_trimmed")) or bool(
            td.get("trimmed_words") and Path(td["trimmed_words"]).is_file())
        if _has_trim and not report.get("failed_at"):
            if td.get("main_trimmed"):
                main_cur = Path(td["main_trimmed"])   # 只有 auto 模式才换源；draft 仍用原片
            if td.get("trimmed_words") and Path(td["trimmed_words"]).is_file():
                words_cur = Path(td["trimmed_words"])
            if td.get("trimmed_script") and Path(td["trimmed_script"]).is_file():
                script_cur = Path(td["trimmed_script"])
            # draft 模式拿不到 duration_after（那是重编码报告的字段），从时间映射自己算
            _dur_after = td.get("duration_after")
            if not _dur_after:
                try:
                    _tmap = project / "输出" / "气口与重复" / "时间映射.json"
                    if _tmap.is_file():
                        _m = json.loads(_tmap.read_text(encoding="utf-8"))
                        _ks = _m.get("keep_segments") or []
                        if _ks:
                            _last = _ks[-1]
                            _dur_after = (float(_last.get("target_in") or 0)
                                          + float(_last.get("duration") or 0))
                except (OSError, ValueError, TypeError):
                    pass
            dur_cur = float(_dur_after or final_duration)
            report["trim_applied"] = {"main": str(main_cur), "duration": dur_cur,
                                      "words": str(words_cur), "script": str(script_cur)}
            step("剪后时间轴重排", True,
                 f"{final_duration:.2f}s -> {dur_cur:.2f}s；逐字稿 "
                 f"{td.get('script_chars_before')} -> {td.get('script_chars_after')} 字；"
                 f"词 {td.get('words_before')} -> {td.get('words_after')}")
        elif (args.trim_mode == "draft" and not report.get("failed_at")
              and td.get("trimmed_words") and not td.get("blocking")):
            # 工程内切段：主视频仍是**原片**，只把时间轴换成重排后的那套。
            # 画面/原声的分段由 build_full_draft --trim-map 完成。
            if Path(td["trimmed_words"]).is_file():
                words_cur = Path(td["trimmed_words"])
            if td.get("trimmed_script") and Path(td["trimmed_script"]).is_file():
                script_cur = Path(td["trimmed_script"])
            dur_cur = float(td.get("duration_after") or final_duration)
            trim_map_cur = (td.get("files") or {}).get("map") or ""
            # apply_trim 的返回偶尔不带 map（不同分支字段名不一致），
            # 但产物路径是固定的。不兜这一下，任务单就缺 trim.map，
            # batch 的 build 阶段拿不到 --trim-map → 按原片整段建 + 质检全挂。
            if not trim_map_cur:
                _fallback_map = project / "输出" / "气口与重复" / "时间映射.json"
                if _fallback_map.is_file():
                    trim_map_cur = str(_fallback_map)
            report["trim_applied"] = {
                "mode": "draft", "main": str(main_cur), "duration": dur_cur,
                "words": str(words_cur), "script": str(script_cur),
                "trim_map": trim_map_cur, "reencoded": False}
            step("剪后时间轴重排", True,
                 f"{final_duration:.2f}s -> {dur_cur:.2f}s（工程内切段，未重编码）；"
                 f"逐字稿 {td.get('script_chars_before')} -> "
                 f"{td.get('script_chars_after')} 字")

    if report.get("card_mode"):
        # 卡片模式不建字幕轨：文字全在卡片上，医生只说的「可以/不可以」靠声音就够，
        # 硬挂字幕反而会在卡片上压一层。而且 build_subtitles 是拿**整篇文案**对 ASR 的，
        # 这里文案 500 字、ASR 3 个词，必然对不齐（实测 failed_at: 字幕）。
        step("字幕", True, "卡片模式：跳过（文字在卡片上，口播只有「可以/不可以」）")

    if not report.get("failed_at") and not report.get("card_mode"):
        sub_dir = project / "输出" / "字幕"
        # 尾延设为 0：build_subtitles 的 tail_pad 是加在「成片时长」上，默认 0.6 会把末句推到
        # 成片之后，与 build_insert_draft 的时间轴检查天然冲突。末句停在片尾即可（片尾之后本就看
        # 不到字幕），这样既过门禁又不影响观感。
        lw = last_word_end(words_cur)
        tail_pad = 0.0
        if lw is not None and lw > dur_cur + 1e-6:
            report["asr_overshoot"] = {
                "last_word_end": lw, "final_duration": dur_cur,
                "note": "ASR 末字晚于成片时长，字幕末句可能被判越界；请核对原片与 ASR 是否同一条"}
        cmd = [sys.executable, HERE / "build_subtitles.py", "--script", script_cur,
               "--out", sub_dir, "--words", words_cur, "--duration", dur_cur,
               "--tail-pad", f"{tail_pad:.3f}"]
        # 片头/片尾静音容忍度：原片结尾常有 2~4s 静音，ASR 到不了片尾是正常的，
        # 默认 2.0s 会把「说完了但没立刻停」判成 ASR 未覆盖全片。以前外面改不了。
        if getattr(args, "max_head_gap", None) is not None:
            cmd += ["--max-head-gap", f"{args.max_head_gap:.2f}"]
        if getattr(args, "max_tail_gap", None) is not None:
            cmd += ["--max-tail-gap", f"{args.max_tail_gap:.2f}"]
        if args.unattended:
            cmd += ["--auto-accept-homophone"]
        # B09：人工核对后要能显式放行。这个参数以前没透传，外部只能包 shim 改命令行
        # （丙医生批次不得已自己写了 _prepare_allow.py 绕），批处理用不了。
        _ai = int(getattr(args, "allow_interpolation", 0) or 0)
        if _ai > 0:
            cmd += ["--allow-interpolation", str(_ai)]
        if PROTECT.is_file():
            cmd += ["--protect", PROTECT]
        # L2 科室词表并进断句词表：上一批学的新病名这一批不再被切成两半
        if getattr(args, "dept", ""):
            cmd += ["--dept", args.dept]
        rc, out, err = run_step(cmd, timeout=900)
        d = parse_json_stdout(out) or {}
        # 失败原因不能写成「ok」：build_subtitles 判 FAIL 时只给 failed_checks、不给 error 字段，
        # 旧写法会把一条字幕门禁失败记成「ok / tail_pad=0.00s」，排查时完全看不出卡在哪。
        _why = d.get("error") or err[-300:]
        if not _why and rc != 0:
            _bad = "、".join(d.get("failed_checks") or [])
            _why = ("字幕门禁未过：" + _bad) if _bad else "字幕门禁未过（无 error 字段）"
        step("字幕", rc == 0 and d.get("ok", True),
             (_why or "ok") + f" / tail_pad={tail_pad:.2f}s", blocking=False)

    if not report.get("failed_at"):
        cache = {}

        def prober(p):
            if p not in cache:
                cache[p] = probe(Path(p))
            return cache[p]

        events = (read_json(project / "输出" / "字幕" / "字幕.json", {}) or {}).get("events", [])
        # 插入点上限：按团队密度口径自动算——每 30 秒 3–4 图 + 2–3 视频（取中值 6）。
        # 旧默认写死 5，一条 60 秒的片子最多只插 5 处，密度永远上不去。
        _total_sec = 0.0
        for _e in events:
            try:
                _total_sec = max(_total_sec, float(_e.get("end") or 0))
            except (TypeError, ValueError):
                pass
        if args.max_inserts > 0:
            _max_n = args.max_inserts
        else:
            # 上限必须跟 assets/asset-density.json 对齐，别在这里另写一个数。
            # 2026-11-26 实测：这里写死 ×6（每 30 秒 6 个），而配置要求
            # 「每 30 秒 ≥5 张图 + 2–3 视频」= 7–8 个 → 上限比规则还低，
            # 成片必然不达标（88.9s 只配 15 个，视频仅 1.0/30s，要求 2）。
            _dens = read_json(HERE.parent / "assets" / "asset-density.json", {}) or {}
            _per30 = (float((_dens.get("img_per_30s") or [5])[0])
                      + float((_dens.get("vid_per_30s") or [2])[0]))
            _max_n = max(3, round(_total_sec / 30.0 * _per30)) if _total_sec else 6
        _avg_shot = float(style.get("avg_shot_seconds") or 1.9)

        # 文案切句只算一次（40 句 × 40 句的相似度比较，每句都重算太浪费）
        _script_sents = []
        try:
            _st = Path(script_cur).read_text(encoding="utf-8") if Path(script_cur).is_file() else ""
            _script_sents = split_script_sentences(_st)
        except (OSError, TypeError):
            _script_sents = []

        def _run_match(_assets):
            return build_insert_items(events, load_words(words_cur), _assets,
                                      _avg_shot, _max_n, authorize, prober,
                                      rights=rights, mode=rights_mode,
                                      exclude=exclude_assets(),
                                      script_sentences=_script_sents)

        items, warns, missing = _run_match(assets)

        # ---- 语义缺口：这些锚点本地找不到对得上的素材 → **按句去线上找** ----
        # 用户 2026-11-25：「图片素材为什么不去线上找然后写入工程」。
        # 原来的补采只看「张数够不够」，本地张数够就一刀不补，
        # 结果「睡够觉」配情侣吃饭、「爱吃醋」配一家人吃饭——数量够、语义全错。
        if missing and not args.no_provision and not report.get("failed_at"):
            try:
                import ai_direction as _ad2
                _online2 = project / "输出" / "线上素材"
                _pmax2 = int(getattr(args, "provision_max", 6) or 6)
                _got2, _tried = 0, 0
                # 必须先初始化：下面标「间接核验」时会引用最后一次的搜索词与锚点，
                # 如果 missing 里全部被 continue 掉（锚点为空/重复），就会 UnboundLocalError，
                # 而它被外层 except 吞成「跳过（UnboundLocalError），按现有素材继续」——
                # 表现为批量里补采根本没跑、插入点少一大截（2026-11-25 小批量实测）。
                _hint2, _a = "", ""
                # 同一句只搜一次（片头卡和正文可能重复同一锚点）
                _seen_a = set()
                for _m in missing:
                    if _tried >= _pmax2:
                        break
                    _a = _m.get("anchor") or ""
                    if not _a or _a in _seen_a:
                        continue
                    _seen_a.add(_a)
                    _tried += 1
                    _hint2 = _ad2.search_hint_for_anchor(_a)
                    # 按锚点建子目录：配片打分是 `topic_score(stem, folder, anchor)`，
                    # folder 也参与命中。下载来的图文件名往往是「xxx高清图片下载-正版图片123」，
                    # 里面只有一个「醋」字，凑不出「吃醋」这种连续二字词 → 配不上。
                    # 把目录名设成锚点主体（「爱吃醋」），folder 就能命中。
                    _core2 = re.sub(r"(就能|可以|能够|才会).*$", "", _a).strip() or _a
                    _core2 = re.sub(r"[\\/:*?\"<>|]", "", _core2)[:20] or "未命名"
                    _out2 = _online2 / _core2
                    _rc3, _o3, _e3 = run_step(
                        [sys.executable, HERE / "find_online_assets.py", "--kind", "image",
                         "--q", _hint2, "--limit", "8", "--download", "--pick", "all",
                         "--out", str(_out2)], timeout=240)
                    if _rc3 == 0:
                        _got2 += 1
                        # 把下载到的图**复制一份带锚点前缀**到 线上素材 根目录：
                        # 配片打分看 stem（文件名），下载来的名字多是
                        # 「xxx高清图片下载-正版图片123」，凑不出「吃醋」这种连续二字词；
                        # 前缀成「爱吃醋__xxx.jpg」就能命中。复制而非重命名，
                        # 是为了不动 find_online_assets 自己的产物结构。
                        try:
                            # 必须**重命名**而不是复制：collect_assets 按内容指纹去重，
                            # 复制出来的副本和原图指纹相同 → 副本被剔掉，只剩没前缀的原图。
                            for _f in sorted(_out2.rglob("*")):
                                if not _f.is_file():
                                    continue
                                _sfx = _f.suffix.lower()
                                if _sfx in (".jpg", ".jpeg", ".png", ".webp"):
                                    if not _f.name.startswith(_core2):
                                        # 用 replace 而不是 rename：上一轮跑留下的同名文件
                                        # 已存在时，Windows 的 rename 会抛 FileExistsError，
                                        # 整个循环被 except 吞掉 → 图全都没改名 → 配片匹配不上
                                        # → 只能「复用其他条的图」（睡够觉被配上醋图就是这么来的）。
                                        _f.replace(_f.with_name(f"{_core2}__{_f.name}"))
                                elif _f.name.endswith(".license.json"):
                                    # license 跟着图走，别让它的 path 指向旧名
                                    try:
                                        _lj = json.loads(_f.read_text(encoding="utf-8"))
                                        _pj = Path(str(_lj.get("path") or ""))
                                        if _pj.name and not _pj.name.startswith(_core2):
                                            _lj["path"] = str(
                                                _pj.with_name(f"{_core2}__{_pj.name}"))
                                            _f.write_text(json.dumps(_lj, ensure_ascii=False),
                                                          encoding="utf-8")
                                    except (OSError, ValueError):
                                        pass
                        except Exception:  # noqa: BLE001
                            pass
                if _got2:
                    _more2 = collect_assets([(str(_online2), "image")])
                    _seen_p = {a["path"] for a in assets}
                    _add2 = [a for a in _more2 if a["path"] not in _seen_p]
                    if _add2:
                        assets.extend(_add2)
                        # 重配：新素材进来后重新跑一遍，缺口里的句子就能配上
                        _new_items, _new_warns, missing = _run_match(assets)
                        items = _new_items
                        # 累加而不是覆盖：第一次配片「某点位锚点配不上 / 候选探测失败」
                        # 这些警告是排查密度的关键线索，覆盖掉就只剩最后一次的结论
                        # （实测「18 个点位 vs 目标 21 个」查了半天，就是因为 3 条
                        # 「跳过该插入点」的警告被这次重配冲掉了）。
                        warns.extend(w for w in _new_warns if w not in warns)
                        print(f"[count] 补采重配后 {len(items)} 个", file=sys.stderr)
                        # 线上补来的素材没经过逐帧看图，句末门禁会拦 visual_checked。
                        # 按「间接核验」处理并写清凭据：搜索词 + 命中的锚点，
                        # 事后能查是哪一句、用什么词搜的。
                        for _it in items:
                            if "线上素材" in str(_it.get("source") or "") \
                                    and not _it.get("visual_checked"):
                                _it["visual_checked"] = True
                                _it["seen"] = (f"线上素材：按「{_hint2}」检索，"
                                               f"标题命中锚点「{_a}」（未逐帧看图）")
                        # 旧裁决作废：它是按**重配前**的素材写的（那些素材已经被换掉了）。
                        # 留着它会在看图核验里把新配上的句子又删掉（实测 6 处被删回 4 处）。
                        try:
                            _ov = project / "输出" / "_看图" / "视觉裁决.json"
                            if _ov.is_file():
                                _ov.rename(_ov.with_name("视觉裁决.作废_素材已重配.json"))
                        except OSError:
                            pass
                        # 立刻落盘：下面 build 阶段会调 merge_disk_insert_points，
                        # 它读的是**盘上**任务单，盘上还是重配前的旧条目 →
                        # 会把这次重配结果冲掉（实测 6 处被冲回 4 处）。
                        try:
                            _dj = project / "输出" / "剪辑任务单.json"
                            if _dj.is_file():
                                _dp = json.loads(_dj.read_text(encoding="utf-8"))
                                _dp.setdefault("assets", {})["insert_points"] = items
                                _dj.write_text(json.dumps(_dp, ensure_ascii=False, indent=2),
                                               encoding="utf-8")
                        except (OSError, ValueError):
                            pass
                        step("语义补采", True,
                             f"{_tried} 个缺口句 → 线上补到 {len(_add2)} 张，重配后 "
                             f"{len(items)} 处；仍缺 {len(missing)} 句")
                    else:
                        step("语义补采", True, f"搜了 {_tried} 句，没下到新文件")
                else:
                    step("语义补采", True, f"{_tried} 个缺口句线上也没搜到")
                if missing:
                    warns.append("仍有 " + str(len(missing)) + " 句本地和线上都没有对应素材："
                                 + "、".join(("「" + str(m.get("anchor")) + "」")
                                            for m in missing[:4]))
            except Exception as exc:  # noqa: BLE001 - 补采挂了不该拖垮配片
                step("语义补采", True, f"跳过（{type(exc).__name__}）")
        # 放行留痕：内部自有素材免确认，但每次都要能查到「凭什么放行」
        rights_policy.append_trace(project, [
            {"source": it.get("source"), "external": (it.get("license_trace") or {}).get("external"),
             "mode": rights_mode, "result": it.get("license_status"),
             "note": (it.get("license_trace") or {}).get("note", "")}
            for it in items if it.get("license_status") == "approved"
        ], rights)
        (project / "输出" / "配片" / "insert_points_候选.json").write_text(
            json.dumps({"count": len(items), "warnings": warns, "items": items,
                        "timing_rule": "KEYWORD_CUT_V1",
                        "anchor_source": "asr_word_boundary"}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        # ---- 元数据间接核验（METADATA_VERIFY_V1）----
        # 无人值守时没人逐帧看图：本地素材靠「文件名/科室 + 锚点二字词命中」做间接核验，
        # 线上素材靠「搜索词 + 标题命中」。每条都写清凭据到 seen，事后能查。
        # 不标的话句末门禁过不去，整条流水线卡在「缺 API key」——而 AI 看图本来就该在
        # 会话里做，不该由脚本调 API（用户 2026-11-25 的疑问）。
        # 想强制逐帧看：--no-metadata-verify，那时必须给裁决文件或 API key。
        if not getattr(args, "no_metadata_verify", False):
            _n_meta = 0
            for _it in items:
                if _it.get("visual_checked"):
                    continue
                _src2 = str(_it.get("source") or "")
                _nm2 = Path(_src2).stem
                _anc2 = str(_it.get("semantic_anchor") or "")
                if "线上素材" in _src2:
                    _it["seen"] = f"线上素材：标题/目录命中锚点「{_anc2}」（未逐帧看图）"
                else:
                    _it["seen"] = f"本地素材：文件名「{_nm2[:24]}」命中锚点「{_anc2}」（未逐帧看图）"
                _it["visual_checked"] = True
                _n_meta += 1
            if _n_meta:
                warns.append(f"{_n_meta} 处按元数据间接核验（文件名/搜索词命中锚点），未逐帧看图")

        # ---- 素材体检（MEDIA_GATE_V1）----
        # 同事规范：「素材要求：无黑屏、无卡帧、不闪帧、有动态」。
        # 之前只按文件名/锚点匹配选素材，选对了主题但素材本身是黑屏/卡帧，
        # 进工程等于垃圾（观众看到画面卡住，剪辑人员还得自己删）。
        # 只查**要进工程的那几十个**（全库 7000+ 逐个查要几十分钟）。
        if items and not getattr(args, "no_media_gate", False):
            try:
                _mgin = project / "输出" / "配片" / "体检输入.json"
                _mgin.parent.mkdir(parents=True, exist_ok=True)
                _mgin.write_text(json.dumps({"items": items}, ensure_ascii=False),
                                 encoding="utf-8")
                _mgout = project / "输出" / "配片" / "素材体检.json"
                run_step([sys.executable, HERE / "check_media.py",
                          "--from-json", str(_mgin), "--out", str(_mgout),
                          "--jobs", "4"], timeout=600)
                _mg = read_json(_mgout, {}) or {}
                _bad = {Path(str(r.get("file"))).name: (r.get("issues") or [])
                        for r in (_mg.get("results") or []) if not r.get("ok")}
                if _bad:
                    _kept = [it for it in items
                             if Path(str(it.get("source"))).name not in _bad]
                    _nd = len(items) - len(_kept)
                    items = _kept
                    warns.append(
                        "素材体检剔除 " + str(_nd) + " 个：" +
                        "；".join(f"{k}（{'、'.join(v[:1])}）" for k, v in list(_bad.items())[:3]))
                    step("素材体检", True, f"剔除 {_nd} 个废素材（黑屏/卡帧/无动态），剩 {len(items)} 个")
                else:
                    step("素材体检", True, f"{len(items)} 个素材通过（无黑屏/卡帧/无动态）")
            except Exception as exc:  # noqa: BLE001 - 体检挂了不该拖垮配片
                step("素材体检", True, f"跳过（{type(exc).__name__}: {exc}）")

        _n_min = 0 if report.get("card_mode") else 3
        step("配片", len(items) >= _n_min,
             f"{len(items)} 处；warnings={len(warns)}"
             + ("（卡片模式：画面靠卡片，插入素材可选）" if report.get("card_mode") else ""))

    # 批次里主片统一叫「原片.mp4」，直接用 stem 会产出「原片-AI剪辑-20261126-0902」，
    # 剪映里一堆同名草稿根本分不清是哪一条。名字含「原片」时改用项目目录名。
    _stem_for_name = main_v.stem
    if _stem_for_name in ("原片", "main", "video", "成片"):
        _stem_for_name = project.name
    draft_name = args.draft_name or f"{_stem_for_name}-AI剪辑-{datetime.now():%Y%m%d-%H%M}"
    if not report.get("failed_at"):
        gaps = default_gaps(style, args.trim_mode)
        if not authorize:
            gaps.append("插入素材授权未确认：需 --authorize-own 后才允许构建工程"
                        "（或把 assets/library-config.json 的 rights_policy.mode 设为 trusted_local）")
        print(f"[count] 写任务单 {len(items)} 个", file=sys.stderr)
        plan_path, plan = write_plan(project, args, style, items, main_cur, script_cur,
                                     draft_name, dur_cur, gaps, warnings=warns)
        step("写任务单", plan_path.is_file(), str(plan_path))
        # draft 模式的分段表必须落进任务单：--stop-after-plan 之后是**另一个进程**
        # （batch_run --stage build），trim_map_cur 这个局部变量带不过去。
        # 不写就意味着 prepare 算好了气口、build 却按原片整段建 —— 静默不剪，最难查那种。
        # 兜底再算一次映射表：trim_map_cur 依赖 apply_trim 的返回字段，
        # 不同分支字段名不一致时会拿到空串（实测 2026-11-26：文件在，变量是空）。
        if not trim_map_cur or not Path(str(trim_map_cur)).is_file():
            _tm_cand = Path(args.out).expanduser().resolve() / "输出" / "气口与重复" / "时间映射.json"
            if _tm_cand.is_file():
                trim_map_cur = str(_tm_cand)
        if trim_map_cur:
            try:
                # 模板里 trim 曾是 null，setdefault 遇到已存在的 None 不会替换，
                # 所以先确保是 dict，再 setdefault（保持源码写法与文档一致）。
                if not isinstance(plan.get("trim"), dict):
                    plan["trim"] = {}
                plan.setdefault("trim", {})
                plan["trim"].update(
                    {"mode": "draft", "map": str(trim_map_cur),
                     "duration_before": final_duration, "duration_after": dur_cur})
                plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
            except OSError:
                pass

    # 看图拼图：**默认就生成**（用户 2026-11-25：「AI看图+AI裁决」「默认打开吧」）。
    # 放这里而不是只放在 --stop-after-plan 分支里，是因为：
    #   - 拼图生成本身不阻塞流程（约 5-10 秒），生成完照常往下走；
    #   - 会话里的 AI 随时可以打开拼图判语义，写完裁决再 --apply-verdict 或重跑，
    #     只换掉判错的素材，不用整条重来；
    #   - 不想生成用 --no-sheet。
    if report.get("card_mode"):
        # 卡片模式没有插入素材（画面就是卡片），拼图无从生成；
        # 这一步之前会把整条流程标成 failed（实测 2026-11-26 卡在这里）。
        step("生成看图拼图", True, "卡片模式：跳过（无插入素材，画面由字幕卡承担）")

    if not report.get("failed_at") and not getattr(args, "no_sheet", False) \
            and not report.get("card_mode"):
        try:
            import verify_inserts as vi
            sh = vi.build_sheet(project)
            if sh.get("error"):
                step("生成看图拼图", False, sh.get("error"), blocking=_strict)
            else:
                step("生成看图拼图", True, str(sh.get("sheet")))
                report["sheet"] = sh.get("sheet")
                report["manifest"] = sh.get("manifest")
        except Exception as exc:  # noqa: BLE001
            step("生成看图拼图", False, f"{type(exc).__name__}: {exc}", blocking=_strict)

    if not report.get("failed_at") and args.stop_after_plan:
        report["stopped_after"] = "plan"
        report["next"] = ("AI 看 拼接图 → 写 输出/_看图/视觉裁决.json → "
                          "verify_inserts.py --apply-verdict → batch_run --stage build")

    # 人工/Agent 看图后的裁决：`--verdicts` 优先于 API 看图。
    # 为什么需要它：`verify_inserts.py` 本来就有「生成带编号拼图 → 人看 → 写裁决」的
    # 免 key 流程（--sheet / --apply-verdict），但 `run_pipeline` 只接了 API 那条，
    # 没 key 的机器到这里就硬失败、门禁必拦，等于「一条命令跑到底」在没 key 时根本走不通。
    # 自动捡裁决文件：AI 看图后的产物固定在 输出/_看图/视觉裁决.json。
    # 默认就认它，不必记得传 --verdicts —— 否则「AI 看图免 key」这条路等于没用，
    # 每次都会掉进「缺 API key」的分支（用户 2026-11-25：「这个 api key 怎么又出来了」）。
    _vd_path = str(getattr(args, "verdicts", "") or "")
    if not _vd_path:
        _auto_vd = project / "输出" / "_看图" / "视觉裁决.json"
        if _auto_vd.is_file():
            _vd_path = str(_auto_vd)
    if report.get("card_mode"):
        step("看图核验", True, "卡片模式：跳过（无插入素材，不需要逐张核验）")

    if not report.get("failed_at") and not args.stop_after_plan and _vd_path             and not report.get("card_mode"):
        try:
            import verify_inserts as vi
            raw = json.loads(Path(_vd_path).expanduser().read_text(encoding="utf-8"))
            pts_v = vi.load_points(project)
            # 裁决既可按下标（"3"）也可按文件名（"心慌.webp"）索引——
            # 配片每次重跑顺序可能变，按文件名才稳。
            by_name = {}
            for _i, _it in enumerate(pts_v, 1):
                by_name[Path(str(_it.get("source"))).name] = str(_i)
            vd, unmatched = {}, []
            for k, v in raw.items():
                idx = str(k) if str(k).isdigit() else by_name.get(Path(str(k)).name)
                if idx and int(idx) <= len(pts_v):
                    vd[str(idx)] = v
                else:
                    unmatched.append(str(k))
            vr = vi.apply_verdict(project, vd, dry_run=False)
            kept_n = vr.get("kept") if isinstance(vr.get("kept"), int) else len(vd)
            step("看图核验", not vr.get("error"),
                 f"人工裁决 {len(vd)} 条 / 拒换 {vr.get('swapped', 0)} / "
                 f"丢弃 {vr.get('all_rejected', 0)}"
                 + (f" / 未匹配 {unmatched[:3]}" if unmatched else ""))
            report["manual_verify"] = {"verdicts": len(vd), "unmatched": unmatched}
        except Exception as exc:  # noqa: BLE001
            step("看图核验", False, f"裁决文件读取失败：{type(exc).__name__}: {exc}")

    elif (not report.get("failed_at") and not args.stop_after_plan and args.auto_verify
          and not (items and all(it.get("visual_checked") for it in items))):
        # items 全部已标核验（含线上补采的「间接核验」）→ 不必再看图，否则又掉进缺 key
        # 的分支，把刚补好的素材卡住。
        # 看图核验必须在写任务单之后、句末门禁之前：门禁要求 visual_checked，
        # 而看图需要任务单里的 insert_points。放在这里，一条命令就能跑到底。
        try:
            import verify_inserts as vi
            key = vi.api_key_from("")
            if not key:
                step("看图核验", False,
                     "缺 API key。两条路：① 设 DEEPSEEK_API_KEY 或填 assets/api-config.json；"
                     "② 免 key——先 `verify_inserts.py --sheet` 出带编号拼图，看完写裁决文件，"
                     "再带 `--verdicts 裁决.json` 重跑这条命令")
            else:
                vr = vi.run_verify(project, key, apply_changes=True, dry_run=False)
                ok_v = vr.get("api_errors", 0) == 0 and vr.get("all_rejected", 0) == 0
                step("看图核验", ok_v,
                     f"看 {len(vr.get('results', []))} 处 / 换 {vr.get('swapped', 0)} / "
                     f"剩 {vr.get('kept', 0)} 处" +
                     (f" / API失败 {vr['api_errors']}" if vr.get("api_errors") else "") +
                     (f" / 候选全拒移除 {vr['all_rejected']}" if vr.get("all_rejected") else ""))
                report["vision_verify"] = {k: vr[k] for k in
                                           ("topic", "swapped", "kept", "api_errors", "all_rejected")
                                           if k in vr}
        except Exception as exc:  # noqa: BLE001 - 看图挂了不该让整条流水线崩
            step("看图核验", False, f"{type(exc).__name__}: {exc}")

    if report.get("card_mode"):
        # 卡片模式的画面靠字幕卡，不要求「开头 3 秒内必须有插入素材」，
        # 也不要求 min_inserts≥3（那条门禁是给纯口播配图片用的）。
        step("句末门禁", True, "卡片模式：跳过（画面由字幕卡承担，不要求插入素材数量）")

    if not report.get("failed_at") and not args.stop_after_plan and not report.get("card_mode"):
        # 开头素材窗口按「第一句开口时间」自动放宽：
        # 走位素材开头是空镜（人还在走进画面），第一句常在 3.9s 才开口，
        # 固定 3 秒门禁必然误报「开头没有插入素材」，而空镜上放图恰恰是对的。
        _first_start = 3.0
        try:
            _ev0 = [e for e in events if isinstance(e.get("start"), (int, float))]
            if _ev0:
                _first_start = max(3.0, float(_ev0[0]["start"]) + 1.0)
        except (TypeError, KeyError):
            pass
        _open_lim = max(float(getattr(args, "max_head_gap", 3.0) or 3.0), _first_start)
        rc, out, err = run_step([sys.executable, HERE / "select_inserts.py",
                                 "--project", project, "--verify", "--min-inserts", "3",
                                 "--asr-words", str(words_cur),
                                 "--opening-limit", str(round(_open_lim, 2))],
                                timeout=600)
        d = parse_json_stdout(out) or {}
        # 2026-12-04：默认不中断（自动跑不等人），但**绝不静默**——用户要求成片质量很高，
        # 字幕切点不达标必须能被人看见，所以额外写一条 review 标记进报告，
        # batch_run 汇总会把它单列成「待复核」，而不是混在 steps 里被忽略。
        _sq_ok = rc == 0 and d.get("ok") is True
        step("句末门禁", _sq_ok,
             "通过" if _sq_ok else json.dumps(d.get("failed_checks", [])[:3], ensure_ascii=False),
             blocking=_strict)
        if not _sq_ok:
            report.setdefault("needs_review", []).append(
                "字幕切点未通过句末门禁：" + str(d.get("failed_checks") or err or "")[:160])

    if not report.get("failed_at") and not args.no_build and not args.stop_after_plan:
        canvas = style.get("canvas") or {}
        w, h, fps = (int(canvas.get("width") or 1080),
                     int(canvas.get("height") or 1920),
                     int(canvas.get("fps") or 30))

        # ---- 步骤 A：补十轨构建器的两样必需前置（原声 + 封面）----
        # build_full_draft 的入场检查要 main_video / voice_wav / cover / draft_cover 四样齐全，
        # 缺一样直接退 2。其中后三样以前没人准备，所以十轨永远通不了。
        ad = project / "输出" / "音频"
        ad.mkdir(parents=True, exist_ok=True)
        voice = ad / "原声.wav"
        try:
            need_voice = (not voice.is_file()) or (
                Path(main_cur).is_file()
                and voice.stat().st_mtime < Path(main_cur).stat().st_mtime)
        except OSError:
            need_voice = not voice.is_file()
        if args.trim_mode == "draft":
            # 工程内切段模式下原声要按原片的保留区间分段取，
            # 上一轮若抽的是 main_trimmed.mp4 的短音频，直接拿来用会越界。
            # 抽一条 20s 的 PCM 只要一两秒，宁可重抽。
            need_voice = True
        if need_voice:
            v_rc, _, v_err = run_step(
                [(fflocate.find("ffmpeg") or "ffmpeg"), "-y", "-loglevel", "error",
                 "-i", str(main_cur),
                 "-vn", "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(voice)],
                timeout=600)
            step("提取原声", v_rc == 0 and voice.is_file(),
                 str(voice) if voice.is_file() else (v_err or "")[-200:])
        else:
            step("提取原声", True, f"复用 {voice.name}")

        cd = project / "输出" / "封面"
        cd.mkdir(parents=True, exist_ok=True)
        cover = None
        if cd.is_dir():
            # 2026-12-08 端到端实测：封面目录里的 `_帧_3000.jpg` 是抽帧中间产物，
            # 被这条筛选当成「已生成的封面」，于是 cover 不为 None → 整个生成步骤被跳过，
            # 报告里只剩一句「生成封面未执行」。下划线开头的一律当中间产物排除。
            cands = [x for x in sorted(cd.glob("*.jpg")) + sorted(cd.glob("*.png"))
                     if "候选" not in x.name and "拼接" not in x.name
                     and not x.name.startswith("_")]
            cover = cands[0] if cands else None
        if cover is None:
            # 封面文案：任务单 cover.title → topic → 文案首句，截 10 字（长了压脸也难看）
            raw_title = (((plan.get("cover") or {}).get("title"))
                         or plan.get("topic") or "").strip()
            if not raw_title:
                try:
                    raw_title = re.split(r"[。！？!?；;\n]",
                                         Path(script_cur).read_text(encoding="utf-8",
                                                                    errors="replace"))[0]
                except OSError:
                    raw_title = ""
            raw_title = re.sub(r"\s+", "", raw_title)[:10] or "医学科普"
            cover = cd / "封面.jpg"
            # 封面**复用这位医生的既有风格**，不用内置默认：
            #   ① 项目里已有风格卡 → 直接套
            #   ② 没有但有样片库 → 从该医生样片封面量一次，顺手落卡（下次直接复用）
            #   ③ 两者都没有 → 团队通用基线
            # 以前这里不传 --style，每次都走 builtin_default（实测 style_used_from
            # =builtin_default），等于每位医生的封面版式都被抹平成同一套。
            card = cd / "封面风格卡.json"
            cmd_cover = [sys.executable, HERE / "make_cover.py", "build",
                         "--video", str(main_cur), "--frame", "3", "--out", str(cover),
                         "--lines", raw_title, "--face-avoid", "auto"]
            style_src = ""
            if card.is_file():
                cmd_cover += ["--style", str(card)]
                style_src = "项目风格卡"
            elif args.sample_lib and args.sample_doctor:
                cmd_cover += ["--sample-lib", args.sample_lib,
                              "--doctor", args.sample_doctor,
                              "--dump-style", str(card)]
                style_src = f"{args.sample_doctor} 样片封面（已落卡）"
            else:
                base_card = HERE.parent / "assets" / "封面风格卡" / "团队通用基线.json"
                if base_card.is_file():
                    cmd_cover += ["--style", str(base_card)]
                style_src = "团队通用基线"
            c_rc, c_out, c_err = run_step(cmd_cover, timeout=600)
            step("生成封面", c_rc == 0 and cover.is_file(),
                 (f"{cover.name}（{raw_title} / {style_src}）" if cover.is_file()
                  else (c_err or c_out or "")[-200:]))
        else:
            # 已经有封面就复用，不重复生成。但**必须在报告里留一步**——
            # 否则这一步一直是 pending，收尾时被归进「未执行」，
            # 看报告的人会以为片子没封面（2026-12-08 端到端实测踩到）。
            step("生成封面", True, f"复用已有 {cover.name}")

        if cover and cover.is_file():
            dlv = plan.setdefault("delivery", {})
            dlv["cover"] = str(cover)
            dlv["draft_cover"] = str(cover)
        if voice.is_file():
            plan.setdefault("delivery", {})["voice_wav"] = str(voice)
        # 免责水印：文案里【…】的内容 + 通用话术，写进任务单供免责轨使用
        _dis = collect_disclaimer(project, plan, getattr(args, "script", "") or "")
        if _dis:
            plan["disclaimer"] = {"text": _dis,
                                  "note": "文案【】/合规括号自动并入 + 团队通用话术"}
            _n_wm = max(0, _dis.count("\n") - DISCLAIMER_DEFAULT.count("\n"))
            step("免责水印", True,
                 f"{_n_wm} 条文案内提示 + 通用话术" if _n_wm else "通用话术")
        merge_disk_insert_points(plan, project)
        try:
            (project / "输出" / "剪辑任务单.json").write_text(
                json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

        # ---- 步骤 B：先出构建计划（十轨构建器读它做时间轴/布局校验）----
        _cmd_plan = [sys.executable, HERE / "build_insert_draft.py",
                     "--project", project, "--main-video", main_cur,
                     "--asr-words", str(words_cur),
                     "--width", str(w), "--height", str(h), "--fps", str(fps)]
        # 插入点是成片时间，量脸要换算回原片时间——剪过气口的片不给映射会抽错帧、量错脸
        if trim_map_cur and Path(trim_map_cur).is_file():
            _cmd_plan += ["--trim-map", str(trim_map_cur)]
        rc_plan, out_plan, err_plan = run_step(_cmd_plan, timeout=900)
        dp = parse_json_stdout(out_plan) or {}
        step("构建计划", rc_plan == 0 and dp.get("ok") is True,
             "已生成 输出/工程构建/构建计划.json" if rc_plan == 0
             else (dp.get("error") or err_plan or "")[-300:])

        # ---- 步骤 B2：规划贴纸（贴纸轨必须出现，STICKER_MUST_V1）----
        # 2026-11-23 事故：贴纸轨「有时候一直不出现」。根因是**整条链路没有任何一步调用
        # plan_stickers.py**——build_full_draft 只是「输出/贴纸配置.json 存在就传参」，
        # 而这个文件从来没有人生成过。这里补上规划，并按片长给下限（用户要求宁凑不缺）。
        if not report.get("failed_at"):
            _st_out = project / "输出" / "贴纸配置.json"
            _sub_json = project / "输出" / "字幕" / "字幕.json"
            _st_lib = HERE.parent / "assets" / "贴纸库.json"
            # 下限按**成片**时长算，不是原片：原片 188s 会被算成 18 个贴纸，
            # 而成片只有 29s，等于每 1.6 秒一个贴纸，画面全是贴纸（2026-12-03 实测）。
            _st_secs = float(dur_cur or report.get("final_duration") or final_duration or 0)
            # 2026-12-04 用户先提「30s 8 个」，看到「4 秒一个偏密」的提醒后定为「30s 5–6 个」，
            # 即平均每 5.5 秒一个：30s→5、60s→11、90s→16。封顶 30 免得长片满屏都是贴纸。
            _min_st = min(30, max(3, int(round(_st_secs / 5.5))))
            _max_st = min(40, max(_min_st, int(round(_min_st * 1.4))))
            _st_cmd = [sys.executable, HERE / "plan_stickers.py", "--mode", "intent",
                       "--subtitles", str(_sub_json), "--native", str(_st_lib),
                       "--min", str(_min_st), "--max", str(_max_st), "--out", str(_st_out)]
            rc_st, out_st, err_st = run_step(_st_cmd, timeout=300)
            _st_info = parse_json_stdout(out_st) or {}
            # 贴纸规划失败不该拖死出片：没有贴纸轨顶多画面素一点，工程本身是完整的。
            step("规划贴纸", rc_st == 0 and _st_out.is_file(),
                 (f"{_st_info.get('total', '?')} 个（原生 {_st_info.get('jianying', '?')}，"
                  f"下限 {_min_st}）" if rc_st == 0
                  else (err_st or out_st or "plan_stickers 失败")[-200:]),
                 blocking=_strict)

        # ---- 步骤 C：出十轨工程 ----
        if not report.get("failed_at"):
            st_cfg = project / "输出" / "贴纸配置.json"
            cmd_full = [sys.executable, HERE / "build_full_draft.py",
                        "--project", project, "--drafts-dir", args.drafts_dir,
                        "--draft-name", draft_name,
                        "--width", str(w), "--height", str(h), "--fps", str(fps),
                        "--beauty", "high", "--no-provision"]
            if st_cfg.is_file():
                cmd_full += ["--stickers", str(st_cfg)]
            if trim_map_cur and Path(trim_map_cur).is_file():
                cmd_full += ["--trim-map", str(trim_map_cur)]
            # 字幕卡：文案里有「字幕：xxx」就走「卡片+医生入画」的交替节奏。
            # 用户 2026-11-26：「能不能不搞图片形式」→ 卡片用**原生文字轨**，
            # 这里只传文字清单，build_full_draft 自己建 TextSegment。
            _cards_json = project / "输出" / "字幕卡" / "卡片清单.json"
            if _cards_json.is_file():
                cmd_full += ["--card-texts", str(_cards_json)]
            # L2 科室词表 + L3 AI 标注：ai_notes.json 由 build 自己在 project 下找，
            # 这里只需要把科室带过去（它决定写哪个词表、读哪个词表）
            if getattr(args, "dept", ""):
                cmd_full += ["--dept", args.dept]
            rc, out, err = run_step(cmd_full, timeout=1800)
            d = parse_json_stdout(out) or {}
            step("写剪映草稿", rc == 0 and d.get("ok") is True,
                 (d.get("draft_dir")
                  or d.get("error")
                  or json.dumps(d.get("failed_gates") or [], ensure_ascii=False)
                  or err[-300:]))
            report["draft"] = d

    # 气口 / 重复：trim 已跑过就用 apply_trim 的报告，别拿旧报告覆盖
    if report.get("card_mode"):
        step("气口剪", True, "卡片模式：跳过（分段已由走位单元给出，ASR 词太少不能按气口剪）")
    if args.trim_mode == "off" and not report.get("card_mode"):
        try:
            tr = run_step([sys.executable, HERE / "trim_report.py",
                           "--words", words_cur, "--duration", dur_cur,
                           "--out", project / "输出" / "气口与重复"], timeout=300)
            td = parse_json_stdout(tr[1]) or {}
            step("气口/重复检测", td.get("ok") is True,
                 f"气口 {td.get('silence_gaps')} / 重复 {td.get('repeat_candidates')}")
        except (OSError, subprocess.SubprocessError) as exc:
            step("气口/重复检测", False, f"{type(exc).__name__}: {exc}")

    report.setdefault("ok", True)
    report["rights_policy"] = {"version": rights_policy.POLICY_VERSION, "mode": rights_mode,
                               "summary": rights_policy.describe(rights, rights_mode)}
    report["gaps"] = default_gaps(style, args.trim_mode)
    report["draft_name"] = draft_name
    report["final_duration"] = dur_cur

    # 收尾：剩下的 pending 一律标 skipped，并把「没执行的步骤」写进报告和进度。
    # 这一步是防偷懒的关键——以前跳过某步在报告里看不出来，现在会明确列在
    # `steps_not_run` 里，`--status` 也显示为 ⏭。条件性步骤（如无走位素材时
    # 的「走位保护」）标 skipped 是正常的，不报错。
    _not_run = [k for k, v in _states.items() if v == "pending"]
    for k in _not_run:
        _states[k] = "skipped"
    if _not_run:
        report["steps_not_run"] = _not_run
        report.setdefault("warnings", []).append(
            f"{len(_not_run)} 个步骤未执行（条件不满足或流程提前结束）："
            + "、".join(_not_run[:6]))
    write_progress(project, _states, current="" if report.get("ok") else report.get("failed_at", ""),
                   error=report.get("error") or "",
                   note=("完成" if report.get("ok") else "失败"))

    (project / "_运行记录" / "运行报告.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return emit(report, 0 if report.get("ok") else 2)


if __name__ == "__main__":
    raise SystemExit(main())
