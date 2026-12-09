#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批量编排：把 B0 配对好的一批条目，一条命令全部跑成剪映工程（BATCH_RUN_V1）。

为什么需要
----------
B0（match_and_prepare）会把一批原片配成「一条一个目录」，但出工程仍要一条一条手工跑
run_pipeline —— 15 条就是 15 次命令 + 15 次盯屏，夜间没人就卡住。这个脚本把这一层
编排起来：扫描 → 过滤 → 逐条跑 → 记录 → 汇总，失败不阻塞整批，断点可续跑。

设计取舍
--------
- **串行不并发**：剪映草稿登记会写 root_meta_info.json，并发写会互相覆盖；素材库共享且
  ASR 已在单条内部多线程并行，整批并发只会抢 CPU 反而更慢。
- **失败不断批**：单条退出码非 0 只记进结果表，继续跑下一条；最后汇总里单独列出。
- **断点续跑默认开**：输出目录已有工程/任务单的条目直接跳过，重跑不会覆盖已出的片。
- **不猜状态**：只跑匹配.json 里 status 符合条件的条目；待确认默认不跑（要跑显式加）。

命令
----
  python batch_run.py --root <批次目录> --images <图片素材> --videos <视频素材> \\
      --drafts-dir <剪映草稿根> [--limit 1] [--dry-run]
  python batch_run.py ... --status 已配对,待确认      # 连待确认一起跑
  python batch_run.py ... --no-build                  # 只到门禁，不写工程
  python batch_run.py ... --ffmpeg D:/work/tools/ffmpeg

退出码：0=全成功或全跳过；1=有条目失败（详见汇总）；2=参数/环境问题。
------------------------------------------------------------------------------
"""
import fflocate
import pathportable
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
PIPELINE = HERE / "run_pipeline.py"
SKIP_PREFIX = "_"          # 批次目录下 _asr / _文案提取 / _批量输出 都不当条目
VIDEO_EXT = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"}


def out(payload, code=0):
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def find_input(entry: Path, names: list, exts: set = None) -> Path:
    """在条目目录里找输入文件：先按固定名，再按扩展名兜底。"""
    for n in names:
        p = entry / n
        if p.is_file():
            return p
    if exts:
        for p in sorted(entry.iterdir()):
            if p.is_file() and p.suffix.lower() in exts:
                return p
    return None


def scan_entries(root: Path) -> list:
    """扫描批次目录下的一级子目录，读出配对状态与输入。"""
    items = []
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith(SKIP_PREFIX):
            continue
        meta = read_json(d / "匹配.json") or {}
        video = find_input(d, ["原片.mp4"], VIDEO_EXT)
        script = find_input(d, ["文案.txt"], {".txt"})
        # 优先用**剪后**词表：插入点是剪后时间轴（气口已剪、时间映射已应用），
        # 拿原片 asr-words.json 去校验，10 个切点里有 7 个「不在词边界」——
        # 两套时间轴对不上（2026-11-26 实测：3.340s 在原片词表里根本不存在）。
        # 剪后词表由 apply_trim 产出，路径固定；没有才退回原片词表。
        words = (d / "输出" / "气口与重复" / "words_trimmed.json")
        if not words.is_file():
            words = find_input(d, ["asr-words.json"], set())
        items.append({
            "entry": d.name, "dir": str(d),
            "status": str(meta.get("status") or "").strip(),
            "title": str(meta.get("title") or d.name),
            "char_rate": meta.get("char_rate"),
            "video": str(video) if video else "",
            "script": str(script) if script else "",
            "words": str(words) if words else "",
        })
    return items


RESERVE_NAME = "_批次素材占用.json"


def load_reserve(out_root: Path) -> dict:
    """批次级素材占用表：{素材路径: 用它的条目名}。

    为什么按批次算而不是全局：每个同事的素材库是各自本地的，跨人不会撞；
    真正会撞的是「同一个人一次跑十几条」——那十几条如果都用同一个素材，成片会像复制粘贴。
    """
    p = out_root / RESERVE_NAME
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("used", {})
    except Exception:
        return {}


def save_reserve(out_root: Path, used: dict) -> None:
    try:
        out_root.mkdir(parents=True, exist_ok=True)
        (out_root / RESERVE_NAME).write_text(
            json.dumps({"used": used}, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def collect_insert_count(out_dir: Path) -> int:
    """这条最终放了几个插入点（<3 就是素材不足，跑完要单独报）。"""
    plan = read_json(out_dir / "输出" / "剪辑任务单.json") or {}
    return len(((plan.get("assets") or {}).get("insert_points")) or [])


def collect_used_assets(out_dir: Path) -> list:
    """从任务单读这条实际用了哪些素材，**优先返回内容指纹**，没有指纹才回落路径。

    为什么必须按指纹：跨条去重以前按路径记，员工素材库里的「心脏1_副本.mp4」
    和「心脏1.mp4」内容相同但路径不同，占用表认不出是同一个，于是同一画面
    在两条成片里各出现一次。单条内早就按指纹判了，跨条没跟上。
    """
    plan = read_json(out_dir / "输出" / "剪辑任务单.json") or {}
    pts = ((plan.get("assets") or {}).get("insert_points") or [])
    out = []
    for p in pts:
        key = str(p.get("source_fingerprint") or "").strip()
        if not key:
            key = str(p.get("source") or "").strip()
        if key:
            out.append(key)
    return out

def count_reuse(reserve: dict, key: str) -> int:
    """这个素材已经被几条片用过（reserve 里 key 可能带次数后缀）。"""
    n = 0
    for k, v in (reserve or {}).items():
        if k == key or k.startswith(key + "#"):
            try:
                n = max(n, int(str(v).rsplit("#", 1)[-1])) if "#" in str(v) else n + 1
            except ValueError:
                n += 1
    return n


def root_of(out_dir: Path) -> Path:
    """out_dir 是 <out_root>/<条目>，批次根 = out_dir.parent.parent（out_root 默认在批次下）。"""
    return out_dir.parent.parent if out_dir.parent.parent else out_dir


def guess_doctor(root_name: str) -> str:
    """从批次目录名猜医生名：'乙医生测速' → '乙医生'。

    为什么需要：剪映首页几十个草稿全靠名字区分，叫「原片-AI剪辑-1059」等于没名字。
    命名规范是「日期-医生——主题」，医生名从这里来；猜不出就留空（不会编一个假名字）。
    """
    s = re.sub(r"[0-9０-９]+月?|[_\-\s]", "", root_name)
    # 实测漏了「测试」：「乙医生测试」被截成「乙医生测」写进草稿名。
    # 从目录名猜永远不如显式给医生名靠谱，这里只是兜底。
    for junk in ("测试", "测速", "实拍", "项目", "批量", "一期", "待剪", "素材", "样片"):
        s = s.replace(junk, "")
    m = re.match(r"^([\u4e00-\u9fa5]{2,4})", s)
    return m.group(1) if m else ""


def make_draft_name(item: dict, args, root: Path) -> str:
    """生成可辨认的草稿名：日期-医生——主题（+验证后缀）。

    旧行为是从原片文件名取 stem，而批量场景原片都叫「原片.mp4」，
    结果每条都成了「原片-AI剪辑-时间」，写进剪映首页后完全分不清。
    """
    topic = re.sub(r"^[0-9]+[_\-.、\s]*", "", item["entry"])
    topic = re.split(r"[，,。！？；;（(]", topic)[0].strip()
    topic = re.sub(r"\s+", "", topic)[:10] or "未命名"
    # 医生名优先级：显式 --doctor > --sample-doctor > 从目录名猜
    # 提示词里「医生：名字」对应 --doctor；目录名不规范时不能靠猜
    doctor = (getattr(args, "doctor", "")
              or getattr(args, "sample_doctor", "")
              or guess_doctor(root.name))
    date = datetime.now().strftime("%Y-%m-%d")
    suffix = str(getattr(args, "draft_suffix", "") or "").strip()
    if suffix and not suffix.startswith("-"):
        suffix = "-" + suffix
    head = f"{date}-{doctor}——" if doctor else f"{date}-"
    return f"{head}{topic}{suffix}"


def already_done(out_dir: Path, stage: str = "all") -> tuple:
    """判断这条在当前阶段是否已完成。"""
    task = out_dir / "输出" / "剪辑任务单.json"
    if not task.is_file():
        return False, ""
    if stage == "prepare":
        return True, "已有任务单（prepare 完成）"
    plan = read_json(task) or {}
    built = ((plan.get("delivery") or {}).get("draft_name")
             or (plan.get("build") or {}).get("draft_name"))
    report = out_dir / "输出" / "验收报告.md"
    if built or report.is_file():
        return True, "已有任务单/工程"
    return False, ""


def extract_failure(text: str, rc: int) -> str:
    """从流水线输出里提炼一句人能看懂的失败原因。

    流水线最后会打一整块 report JSON，里面有 failed_at（卡在哪一步）和 error（为什么）。
    之前只取最后一行非 JSON 文本，会抓到 '}'，夜间看汇总根本不知道卡在哪。
    """
    i = text.find("{")
    while i >= 0:
        try:
            d, _ = json.JSONDecoder().raw_decode(text[i:])
        except Exception:
            i = text.find("{", i + 1)
            continue
        if isinstance(d, dict):
            fa, err = d.get("failed_at"), d.get("error")
            if fa or err:
                msg = str(err or "").strip()
                # error 有时是 JSON 数组（blocking 列表 / 逐条检查），压成一句
                if msg.startswith("["):
                    try:
                        arr = json.loads(msg)
                        msg = "；".join(str(x.get("reason") or x) for x in arr[:2])
                    except Exception:
                        pass
                msg = msg.replace("\n", " ")[:100]
                head = f"卡在「{fa}」" if fa else "无法开始"
                return head + (f"：{msg}" if msg else "")
            break
        i = text.find("{", i + 1)
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    return (lines[-1][:120] if lines else f"退出码 {rc}")


# 走位判据：**从样片指纹读**，不在这里硬编码。
# 依据是出入境参考视频逐帧量出来的（见 assets/walkin-profile.json；视频在包外依赖目录），
# 同事跑批时按同一套判据走，才不会有人判是走位、有人判不是。
def _walkin_judge() -> dict:
    try:
        d = json.loads((HERE.parent / "assets" / "walkin-profile.json").read_text(encoding="utf-8"))
        return (d.get("judge") or {}) if isinstance(d, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


_WJ = _walkin_judge()
WALKIN_MAX_UNIT_SEC = float(_WJ.get("max_unit_seconds") or 12.0)
WALKIN_MIN_EMPTY_RATIO = float(_WJ.get("min_empty_ratio") or 0.25)
WALKIN_MIN_UNITS = int(_WJ.get("min_units") or 3)


def prepare_walkin(item: dict, out_dir: Path, args, env) -> dict:
    """跑批前给这条片子做走位扫描，只有**高置信**才让 apply_trim 用上。

    用户 2026-11-25：「走进走出的镜头我们之前剪得还不错，现在放到批量的场景里面，
    我希望也能达到很好的效果」。走位素材（入画→站定说词→走出画）的刀口必须落在
    空镜上，否则每次切换都像画面闪回；但**不是所有片子都是走位素材**，
    坐姿口播硬套走位保护反而会把正常气口剪坏。

    所以这里只做一件事：扫一遍，看得分。
      - confidence=high 且没有任何 limits → 保留 走位图谱.json（run_pipeline 会自动传给 apply_trim）
      - 其余（medium/low/有限制） → 改名成 走位图谱_低置信.json，**不干预**这条片子，
        图谱还在，人要复核时能看

    成本：实测 22s/条（89s 原片），30 条约 11 分钟，相对整批 1.5–2 小时可接受。
    """
    mode = str(getattr(args, "walkin", "auto") or "auto")
    if mode == "off" or not item.get("video"):
        return {"mode": mode, "used": False}
    g = out_dir / "输出" / "走位" / "走位图谱.json"
    low = out_dir / "输出" / "走位" / "走位图谱_低置信.json"
    if g.is_file():
        return {"mode": mode, "used": True, "why": "已有图谱，直接复用"}
    if low.is_file() and mode != "force":
        return {"mode": mode, "used": False, "why": "已有低置信图谱，跳过重扫"}
    try:
        r = subprocess.run(
            [sys.executable, str(HERE / "scan_walkin.py"),
             "--video", str(item["video"]), "--project", str(out_dir)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=int(getattr(args, "walkin_timeout", 180) or 180), env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"mode": mode, "used": False, "why": f"扫描失败：{type(exc).__name__}"}
    if not g.is_file():
        return {"mode": mode, "used": False, "why": "没生成图谱（可能不是走位素材）"}
    try:
        d = json.loads(g.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"mode": mode, "used": False, "why": "图谱读不出"}
    s = d.get("summary") or {}
    conf = str(s.get("confidence") or "")
    limits = list(s.get("limits") or [])
    units = d.get("units") or []
    lens = [float(u.get("seconds") or 0) for u in units]
    long_unit = max(lens) if lens else 0.0
    empty_ratio = float(s.get("empty_ratio") or 0)

    # 判据看**物理形状**，不看 confidence（那是脚本自估的，两条真片都给 has_walkin=True，
    # 光靠它分不开）。实测两条片子的差别非常干脆：
    #   甲医生（真走位）：7 个单元，最长 6.2s —— 每段都是「说一句就走」
    #   乙医生（坐姿）：  3 个单元，最长 27.1s —— 有整段坐着说的
    # 所以「有没有超长单元」才是分水岭：坐姿片必然有一段长的，走位片不会。
    shape_ok = (len(units) >= WALKIN_MIN_UNITS and long_unit <= WALKIN_MAX_UNIT_SEC
                and empty_ratio >= WALKIN_MIN_EMPTY_RATIO)
    # 硬伤：这些是前提不成立，不是"差点意思"，必须降级
    hard = [x for x in limits if x.startswith(("镜头本身", "空镜基准", "入画方向"))]
    ok = bool(s.get("has_walkin")) and shape_ok and not hard
    if mode == "force":
        ok = bool(s.get("has_walkin"))
    if not ok:
        # 不干预：改名保住图谱，apply_trim 就不会捡到它
        try:
            g.rename(low)
        except OSError:
            pass
        _why_why = []
        if len(units) < 3:
            _why_why.append(f"只有 {len(units)} 个说词单元")
        if long_unit > WALKIN_MAX_UNIT_SEC:
            _why_why.append(f"有 {long_unit:.0f}s 超长单元（像坐着说，不是走进走出）")
        if empty_ratio < WALKIN_MIN_EMPTY_RATIO:
            _why_why.append(f"空镜只占 {empty_ratio * 100:.0f}%")
        if hard:
            _why_why.append("、".join(hard[:2]))
        # 手持跟拍·边走边说：这是**另一种拍法**，不是「不像走位素材」。
        # 用户 2026-11-26 要求把出入境分成两种，所以这里单独给 mode，
        # 日志里能一眼看出走的是哪条路，不再统一报「不像走位素材」。
        if str(s.get("state") or "") == "walking_talk":
            return {"mode": "walking_talk", "used": False,
                    "why": f"手持跟拍·边走边说（{'；'.join(_why_why)}）"
                           f"→ 走常规气口剪，不用空镜切点"}
        return {"mode": mode, "used": False,
                "why": f"不像走位素材（{'；'.join(_why_why) or '形状不符'}），"
                       f"按普通气口剪；图谱存为 走位图谱_低置信.json。"
                       f"若确认它就是走位素材，用 --walkin force 重跑"}
    return {"mode": mode, "used": True,
            "why": f"走位素材（{len(units)} 个说词单元、最长 {long_unit:.1f}s、"
                   f"空镜 {empty_ratio * 100:.0f}%），切点交给空镜"}


def run_one(item: dict, out_dir: Path, args, env) -> dict:
    """跑一条。返回 {entry, result, rc, seconds, reason}。"""
    if not item["video"]:
        return {"entry": item["entry"], "result": "skip", "reason": "缺原片"}
    if not item["script"]:
        return {"entry": item["entry"], "result": "skip", "reason": "缺文案"}
    if args.stage == "build":
        return build_one(item, out_dir, args, env)
    # 走位：先扫一遍，高置信才介入（低置信改名，不污染普通片子）
    _wk = {"used": False}
    if args.stage in ("all", "prepare"):
        _wk = prepare_walkin(item, out_dir, args, env)
        if _wk.get("used"):
            print(f"    ⇢ 走位保护：{_wk.get('why', '')}", flush=True)
        elif _wk.get("why"):
            print(f"    · 走位未启用：{_wk.get('why', '')}", flush=True)

    cmd = [sys.executable, str(PIPELINE),
           "--main", item["video"], "--script", item["script"], "--out", str(out_dir),
           "--trim-mode", args.trim_mode]
    if item["words"]:
        cmd += ["--words", item["words"]]      # 复用 B0 已算好的词表，不重跑 ASR
    if args.images:
        cmd += ["--images", args.images]
    if args.videos:
        cmd += ["--videos", args.videos]
    if getattr(args, "jianying_cache", ""):
        # 剪映缓存路径要在子进程里也生效：贴纸/音效/BGM 采集都读 JIANYING_CACHE_ROOT
        cmd += ["--jianying-cache", args.jianying_cache]
    if args.drafts_dir:
        cmd += ["--drafts-dir", args.drafts_dir]
    if args.sample_lib:
        cmd += ["--sample-lib", args.sample_lib]
    if args.sample_doctor:
        cmd += ["--sample-doctor", args.sample_doctor]
    if args.max_inserts:
        cmd += ["--max-inserts", str(args.max_inserts)]
    if getattr(args, "dept", ""):
        cmd += ["--dept", args.dept]
    if int(getattr(args, "allow_interpolation", 0) or 0) > 0:
        cmd += ["--allow-interpolation", str(int(args.allow_interpolation))]
    # 批量去重：把其他条已用过的素材传给流水线，让它优先避开
    reserved = load_reserve(out_dir.parent)
    if reserved:
        excl = out_dir.parent / f"_exclude_{abs(hash(item['entry'])) % 100000}.json"
        try:
            excl.parent.mkdir(parents=True, exist_ok=True)
            # 传「素材 → 已被几条用」，由选材侧按次数**排序**而不是硬禁：
            # 用户明确要求「宁可复用也不能插少」——插入点数量影响成片观感，
            # 复用只是同账号连发才看得出。所以次数只做优先级，不做门槛。
            _count = {}
            for k, v in reserved.items():
                try:
                    _n = int(str(v).rsplit("#", 1)[-1]) if "#" in str(v) else 1
                except ValueError:
                    _n = 1
                _count[k] = _n
            excl.write_text(json.dumps({
                "used": _count,
                "hard_max": max(0, int(getattr(args, "hard_max_reuse", 0) or 0)),
            }, ensure_ascii=False), encoding="utf-8")
            cmd += ["--exclude-assets", str(excl)]
        except OSError:
            pass
    if args.unattended:
        cmd.append("--unattended")
    # 草稿名必须能分辨是哪条片（原片都叫「原片.mp4」，不传就会全叫「原片-AI剪辑」）
    cmd += ["--draft-name", make_draft_name(item, args, root_of(out_dir))]
    if args.stage == "prepare":
        # 第一段：出任务单 + 拼图就停，不写工程（等 AI 看图）
        cmd.append("--stop-after-plan")
    else:
        if not args.no_build:
            cmd.append("--authorize-own")
        else:
            cmd.append("--no-build")
    cmd.append("--run")

    started = time.time()
    log_dir = out_dir.parent / "_日志"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{item['entry']}.log"
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=args.timeout, env=env)
        log_path.write_text((p.stdout or "") + "\n--- stderr ---\n" + (p.stderr or ""),
                            encoding="utf-8")
        rc = p.returncode
        reason = ""
        if rc != 0:
            reason = extract_failure(p.stdout or "", rc)
    except subprocess.TimeoutExpired:
        # 超时 = **卡在某一步**，不是「片子太长跑不完」（长片只是慢，不会一直不动）。
        # 所以别只说"超时"：读 输出/进度.json，把卡在第几步、卡在哪个环节写出来，
        # 人一看就知道是等网络、等剪映锁，还是某步死循环。
        rc, reason = -1, f"超时（>{args.timeout}s）"
        try:
            _pg = read_json(out_dir / "输出" / "进度.json")
            _pg = _pg or {}
            _cur = _pg.get("current") or ""
            _d, _t = _pg.get("done"), _pg.get("total")
            if _cur or _d is not None:
                _where = f"第 {_d}/{_t} 步" + (f"「{_cur}」" if _cur else "")
                reason = f"卡在{_where}，>{args.timeout}s 无进展"
        except Exception:  # noqa: BLE001
            pass
        log_path.write_text("超时未完成\n", encoding="utf-8")

    beauty_info = ""
    # 美颜：每个成片都要加（2026-11-17 用户定为硬要求），默认 natural 预设。
    # 但只在 build 阶段做——prepare 阶段根本没有工程可加，且 `draft` 只在 build_one 里定义，
    # 之前少了这个判断导致 prepare 成功即抛 NameError（实测丙医生批次整批中断）。
    preset = str(getattr(args, "beauty", "high") or "").strip()
    if rc == 0 and preset and str(getattr(args, "stage", "")) == "build":
        draft_dir = ""
        try:
            txt = p.stdout or ""
            k = txt.find("{")
            if k >= 0:
                draft_dir = str(json.loads(txt[k:]).get("draft_dir") or "")
        except Exception:
            draft_dir = ""
        if not draft_dir:
            try:
                draft_dir = str(Path(args.drafts_dir) / draft)
            except NameError:
                beauty_info = "跳过：拿不到 draft 名"
        try:
            bp = subprocess.run([sys.executable, str(HERE / "add_beauty.py"),
                                 "--project", draft_dir, "--preset", preset],
                                capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=300, env=env)
            beauty_info = "美颜已加" if bp.returncode == 0 else "美颜失败"
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"\n--- 美颜({preset}) ---\n" + (bp.stdout or "") +
                         "\n" + (bp.stderr or ""))
            if bp.returncode != 0 and not reason:
                reason = f"美颜未加上（preset={preset}）"
        except Exception as exc:  # noqa: BLE001 - 美颜失败不该让整条算失败
            beauty_info = f"美颜异常：{type(exc).__name__}"
    return {"entry": item["entry"], "result": "ok" if rc == 0 else "fail", "rc": rc,
            "seconds": round(time.time() - started, 1), "reason": reason,
            "beauty": beauty_info, "log": str(log_path)}


def verify_vision_evidence(out_dir: Path) -> tuple:
    """检查「真的看图了」的证据，返回 (ok, 原因)。

    为什么不能只看 visual_checked 字段：AI 完全可以跳过看图、直接把这个字段写 true，
    门禁就形同虚设。这里查三件事，把"跳过看图"这条路堵住：
      1. 输出/_看图/视觉裁决.json 必须存在（看图后才会写）
      2. 裁决里每个点都要有 seen 描述（说不出看到什么 = 没真看）
      3. 拼图的修改时间要早于裁决文件（先出图、后判定，顺序不能反）
    不能 100% 防伪造，但能让"根本没打开过图"这件事暴露出来。
    """
    sheet_dir = out_dir / "输出" / "_看图"
    verdict = sheet_dir / "视觉裁决.json"
    sheet = sheet_dir / "核验拼图.jpg"
    if not verdict.is_file():
        return False, "缺 视觉裁决.json：没有 AI 看图记录，不许出工程"
    if not sheet.is_file():
        return False, "缺 核验拼图.jpg：没有生成过看图拼图"
    try:
        if sheet.stat().st_mtime > verdict.stat().st_mtime:
            return False, "裁决早于拼图生成：顺序不对，说明没先看图"
    except OSError:
        pass
    data = read_json(verdict) or {}
    if not isinstance(data, dict) or not data:
        return False, "视觉裁决.json 是空的或格式不对"
    no_seen = []
    for k, v in data.items():
        if not isinstance(v, dict):
            continue
        seen = str(v.get("seen") or v.get("swap_seen") or "").strip()
        if not seen:
            no_seen.append(str(k))
    if no_seen:
        return False, f"这些点没写 seen（说不出看到什么，等于没看图）：{','.join(no_seen[:5])}"
    return True, ""


def has_api_key() -> bool:
    """能不能调看图 API（DeepSeek）。没 key 不代表不能看图 —— 会话里的 AI 自己能看。"""
    if str(os.environ.get("DEEPSEEK_API_KEY") or "").strip():
        return True
    try:
        import verify_inserts as vi
        return bool(vi.key_from_file())
    except Exception:  # noqa: BLE001
        return False


def _find_script_txt(project: Path) -> Path | None:
    """找这条片子的文案文本（免责的【】提示就在里面）。

    常见位置：项目根 `文案.txt`、`输出/文案.txt`、`文案/*.txt`。
    找到多个就取第一个（同一项目只会有一条片子的文案）。
    """
    cands = [project / "文案.txt", project / "输出" / "文案.txt"]
    try:
        cands += sorted((project / "文案").glob("*.txt"))
        cands += sorted(project.glob("*/文案.txt"))
    except OSError:
        pass
    for c in cands:
        try:
            if c.is_file() and c.stat().st_size > 0:
                return c
        except OSError:
            continue
    return None


def build_one(item: dict, out_dir: Path, args, env) -> dict:
    """第二段：从已有任务单直接构建剪映工程（跳过字幕/配片，不覆盖已有任务单）。"""
    task = out_dir / "输出" / "剪辑任务单.json"
    if not task.is_file():
        return {"entry": item["entry"], "result": "skip", "reason": "没有任务单，先跑 --stage prepare"}
    # 看图证据：没看过就不许出工程（--skip-vision-check 仅供排查）
    if not getattr(args, "skip_vision_check", False):
        ok_v, why = verify_vision_evidence(out_dir)
        if not ok_v:
            return {"entry": item["entry"], "result": "fail", "reason": f"看图证据不足：{why}"}
    plan = read_json(task) or {}
    draft = str(((plan.get("delivery") or {}).get("draft_name")
                 or (plan.get("build") or {}).get("draft_name") or ""))
    if not draft:
        draft = f"{Path(item['video']).stem}-AI剪辑-{datetime.now():%Y%m%d-%H%M}"
    canvas = (plan.get("style") or {}).get("canvas") or {}
    w, h, fps = (int(canvas.get("width") or 1080),
                 int(canvas.get("height") or 1920),
                 int(canvas.get("fps") or 30))
    started = time.time()
    log_dir = out_dir.parent / "_日志"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{item['entry']}.build.log"
    logs, rc, reason, beauty_info = [], 0, "", ""

    def _run(cmd, timeout=None):
        """跑一步并记日志；返回 (rc, stdout, stderr)。"""
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout or args.timeout, env=env)
            logs.append(f"$ {' '.join(str(c) for c in cmd)}\n{r.stdout or ''}\n"
                        f"--- stderr ---\n{r.stderr or ''}")
            return r.returncode, r.stdout or "", r.stderr or ""
        except subprocess.TimeoutExpired:
            logs.append(f"$ {' '.join(str(c) for c in cmd)}\n超时\n")
            return -1, "", f"超时（>{timeout or args.timeout}s）"

    # 以前这里只调 build_insert_draft --build，产出的是「阶段2适配层」两三条轨，
    # 字幕/顶标题/免责/BGM/贴纸/美颜全没有（丙医生批次 B02，批量交付不合格的根因）。
    # 现在按十轨构建器的入场要求补齐前置，再串三步。
    out_sub = out_dir / "输出"
    main_v = Path(item["video"])

    # ① 原声：十轨的原声轨要独立 wav，缺了 build_full_draft 直接退 2
    audio_dir = out_sub / "音频"
    audio_dir.mkdir(parents=True, exist_ok=True)
    voice = audio_dir / "原声.wav"
    need_voice = not voice.is_file()
    if not need_voice and main_v.is_file():
        try:
            need_voice = voice.stat().st_mtime < main_v.stat().st_mtime
        except OSError:
            need_voice = False
    if need_voice:
        _run([(fflocate.find("ffmpeg") or "ffmpeg"), "-y", "-loglevel", "error",
              "-i", str(main_v), "-vn", "-ac", "1", "-ar", "48000",
              "-c:a", "pcm_s16le", str(voice)], timeout=600)

    # ② 封面：优先复用已有图；没有就从主视频抽帧（文案取 cover.title/topic/标题）
    cover_dir = out_sub / "封面"
    cover_dir.mkdir(parents=True, exist_ok=True)
    cover = None
    _cands = [x for x in sorted(cover_dir.glob("*.jpg")) + sorted(cover_dir.glob("*.png"))
              if "候选" not in x.name and "拼接" not in x.name]
    if _cands:
        cover = _cands[0]
    else:
        _title = (((plan.get("cover") or {}).get("title")) or plan.get("topic") or "").strip()
        if not _title:
            _sc = next(iter(sorted(out_dir.glob("文案*.txt"))), None)
            if _sc:
                try:
                    _title = re.split(r"[。！？!?；;\n]",
                                      _sc.read_text(encoding="utf-8", errors="replace"))[0]
                except OSError:
                    _title = ""
        _title = re.sub(r"\s+", "", _title)[:10] or "医学科普"
        cover = cover_dir / "封面.jpg"
        _cmdc = [sys.executable, str(HERE / "make_cover.py"), "build",
                 "--video", str(main_v), "--frame", "3", "--out", str(cover),
                 "--lines", _title, "--face-avoid", "auto"]
        _card = cover_dir / "封面风格卡.json"
        if _card.is_file():
            _cmdc += ["--style", str(_card)]
        _run(_cmdc, timeout=600)

    # ③ 写回任务单（否则十轨构建器看不到 voice_wav / cover）
    _dlv = plan.setdefault("delivery", {})
    if voice.is_file():
        _dlv["voice_wav"] = str(voice)
    if cover and cover.is_file():
        _dlv["cover"] = str(cover)
        _dlv["draft_cover"] = str(cover)
    try:
        task.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass

    # ④ 出构建计划（不加 --build，只写 输出/工程构建/构建计划.json）
    _cmd_plan = [sys.executable, str(HERE / "build_insert_draft.py"),
                 "--project", str(out_dir), "--main-video", str(main_v),
                 "--width", str(w), "--height", str(h), "--fps", str(fps)]
    _tm0 = str(((plan.get("trim") or {}).get("map") or ""))
    _words_plan = item["words"]
    if _tm0 and Path(_tm0).is_file():
        _cmd_plan += ["--trim-map", _tm0]
        # 用了气口剪的时间映射，就必须用**剪后**的词时间戳来算词边界：
        # 插入点 target_in 是剪后时间轴上的值，拿剪前的词表去比，边界整体漂移，
        # 整批会以「KEYWORD_CUT_V1 未通过」被拦（实测第 11 条第 3 点 9.70s vs 边界 9.18/9.92）。
        _tmw = out_sub / "气口与重复" / "words_trimmed.json"
        if _tmw.is_file():
            _words_plan = str(_tmw)
    if _words_plan:
        _cmd_plan = [x for x in _cmd_plan]        # 保持顺序
        _cmd_plan += ["--asr-words", _words_plan]
    rc, out_p, err_p = _run(_cmd_plan, timeout=900)
    if rc != 0:
        reason = extract_failure(out_p, rc)

    # ④b 规划贴纸（贴纸轨必须出现，STICKER_MUST_V1）
    # 2026-11-23：贴纸轨「有时一直不出现」的根因是**流程里没有任何一步调用 plan_stickers**，
    # build_full_draft 只是「输出/贴纸配置.json 存在就传参」，而这个文件从来没人生成。
    # 这里补上，按片长给下限（宁凑不缺）；失败只记日志，不阻断出稿。
    if rc == 0:
        _st_out = out_sub / "贴纸配置.json"
        _st_sub = out_sub / "字幕" / "字幕.json"
        # 贴纸库优先读共享索引（离线包 jianying-index/）：一台机器扫一次，全体复用
        try:
            import index_store as _ix
            _st_lib = _ix.resolve("贴纸库.json")
        except Exception:  # noqa: BLE001
            _st_lib = HERE.parent / "assets" / "贴纸库.json"
        _dur_st = 0.0
        try:
            for _e in (json.loads(_st_sub.read_text(encoding="utf-8")).get("events") or []):
                _dur_st = max(_dur_st, float(_e.get("end") or 0))
        except Exception:  # noqa: BLE001 - 字幕缺失不该让整批停
            pass
        _min_st = min(18, max(3, int(round(_dur_st / 8.0)) or 8))
        _cmd_st = [sys.executable, str(HERE / "plan_stickers.py"), "--mode", "intent",
                   "--subtitles", str(_st_sub), "--native", str(_st_lib),
                   "--min", str(_min_st), "--max", str(min(18, _min_st * 2)),
                   "--out", str(_st_out)]
        _rc_st, _out_st, _err_st = _run(_cmd_st, timeout=300)
        _st_note = "ok" if _rc_st == 0 and _st_out.is_file() else "失败"
        logs.append(f"[规划贴纸] {_st_note} 下限{_min_st} "
                    f"{(_out_st or _err_st or '')[-160:]}")

    # ④.5 重算插入点质检（只算不建工程）
    # 为什么必须做：build_full_draft 的门禁读 输出/insert_points_质检.json 这个**文件**，
    # 不重算就会拿到上一次的旧结论（任务单/字幕对齐改过时间以后，旧结论一律是 false）——
    # 表现是「插入点质检未通过，禁止构建工程」，而手动先跑一遍 insert 再 build 就过。
    if rc == 0:
        _cmd_v = [sys.executable, str(HERE / "build_insert_draft.py"),
                  "--project", str(out_dir), "--main-video", str(main_v),
                  "--width", str(w), "--height", str(h), "--fps", str(fps)]
        _tmap_v = str((((plan.get("trim") or {}).get("map")) or ""))
        if _tmap_v:
            _cmd_v += ["--trim-map", _tmap_v]
        if item.get("words") and Path(str(item["words"])).is_file():
            _cmd_v += ["--asr-words", str(item["words"])]
        rc_v, out_v, err_v = _run(_cmd_v, timeout=600)
        # 失败不在这里拦：交给 build_full_draft 自己的门禁给准确理由
        if rc_v != 0:
            print(f"    · 插入点质检重算未通过（{rc_v}），交给构建门禁判断", flush=True)

    # ⑤ 出十轨工程（美颜内置在 --beauty，不用之后再补）
    if rc == 0:
        preset_build = str(getattr(args, "beauty", "high") or "").strip()
        _cmd_full = [sys.executable, str(HERE / "build_full_draft.py"),
                     "--project", str(out_dir), "--drafts-dir", args.drafts_dir,
                     "--draft-name", draft, "--width", str(w), "--height", str(h),
                     "--fps", str(fps), "--no-provision"]
        # draft 模式：分段表由 prepare 阶段写进任务单，这里要接着用。
        # 否则 prepare 算好的气口在 build 阶段会被丢掉，工程按原片整段建、静默不剪。
        _tmode = str(((plan.get("trim") or {}).get("mode") or ""))
        _tmap = str(((plan.get("trim") or {}).get("map") or ""))
        _map_missing = _tmode == "draft" and bool(_tmap) and not Path(_tmap).is_file()
        if _tmode == "draft" and _tmap and not _map_missing:
            _cmd_full += ["--trim-map", _tmap]
        if preset_build:
            _cmd_full += ["--beauty", preset_build]
        _st = out_sub / "贴纸配置.json"
        if _st.is_file():
            _cmd_full += ["--stickers", str(_st)]
        # L2/L3 语料：科室决定读写哪张词表；ai_notes.json 缺省由 build 在工程目录找
        _dept = str(getattr(args, "dept", "") or plan.get("dept") or "").strip()
        if _dept:
            _cmd_full += ["--dept", _dept]
        # 免责从文案里取：编导写在【…】里的辨证提示（如【需经辨证为肝郁痰阻】）
        # 只有从这里传进去才会写进免责轨；不传就只剩「仅供健康科普参考」那句通用话术。
        # 2026-11-25：本批 4 条中医文案全踩到，工程里看不到编导写的提示。
        if not str(getattr(args, "disclaimer", "") or "").strip():
            _script_txt = _find_script_txt(project)
            if _script_txt is not None:
                _cmd_full += ["--disclaimer-from-script", str(_script_txt)]
                # A 方案：编导单写的「字幕：」行 → 另建「字幕补充」轨（台词仍走智能字幕）
                _subs_json = Path(str(_script_txt)).with_name(
                    Path(str(_script_txt)).stem + ".字幕.json")
                if _subs_json.is_file():
                    _cmd_full += ["--subtitle-extra", str(_subs_json)]
        if _map_missing:
            # 说了要剪却找不到分段表：宁可失败，也不要交一条「没剪却写着剪了」的工程
            rc = 2
            reason = f"任务单要求按 draft 分段，但分段表丢了：{_tmap}"
        else:
            rc, out_f, err_f = _run(_cmd_full, timeout=1800)
            if rc != 0:
                reason = extract_failure(out_f, rc) or err_f[-200:]
        # 美颜由 build_full_draft --beauty 直接写进工程，不再后置补
        beauty_info = f"内置 {preset_build}" if (rc == 0 and preset_build) else ""

    try:
        log_path.write_text("\n\n".join(logs), encoding="utf-8")
    except OSError:
        pass
    return {"entry": item["entry"], "result": "ok" if rc == 0 else "fail", "rc": rc,
            "seconds": round(time.time() - started, 1), "reason": reason,
            "beauty": beauty_info, "log": str(log_path)}


def detect_drafts_dir() -> str:
    """自动找剪映草稿根目录（同事不会传 --drafts-dir）。

    不写死盘符：草稿可能在 D 盘、G 盘、或用户目录在别的盘（PORTABLE_PATHS_V1）。
    """
    for c in pathportable.draft_roots():
        try:
            if c.is_dir():
                return str(c)
        except OSError:
            continue
    return ""


def detect_ffmpeg_dir() -> str:
    """自动找 ffmpeg 所在目录（PATH → 常见放置位置，盘符不写死）。"""
    w = fflocate.find("ffmpeg")
    if w:
        return str(Path(w).parent)
    for c in pathportable.ffmpeg_dirs():
        try:
            if (c / "ffmpeg.exe").is_file() or (c / "ffmpeg").is_file():
                return str(c)
        except OSError:
            continue
    return ""


def detect_sample_lib() -> str:
    """自动找样片库根（用于封面风格卡；找不到就走团队基线，不阻断）。"""
    for c in pathportable.sample_libs():
        try:
            if c.is_dir():
                return str(c)
        except OSError:
            continue
    return ""


def apply_auto_defaults(args) -> list:
    """把该自动推断的选项补上，返回补了哪些（写进汇总，便于复盘）。

    同事只给 7 行提示词里的路径，其余全靠这里兜底。
    不做静默兜底的事情：每补一项都记一条，出问题时能看出用了什么。
    """
    filled = []
    if not getattr(args, "drafts_dir", ""):
        d = detect_drafts_dir()
        if d:
            args.drafts_dir = d
            filled.append(f"草稿目录自动识别 = {d}")
    if not getattr(args, "ffmpeg", ""):
        d = detect_ffmpeg_dir()
        if d:
            args.ffmpeg = d
            filled.append(f"ffmpeg 自动识别 = {d}")
    # 素材目录：提示词里一般会给；没给就按团队相对结构在各盘找（盘符不写死）
    if not getattr(args, "images", ""):
        for c in pathportable.image_roots():
            if Path(c).is_dir():
                args.images = str(c)
                filled.append(f"图片素材自动识别 = {c}")
                break
    if not getattr(args, "videos", ""):
        for c in pathportable.video_roots():
            if Path(c).is_dir():
                args.videos = str(c)
                filled.append(f"视频素材自动识别 = {c}")
                break
    if not getattr(args, "sample_lib", "") and detect_sample_lib():
        args.sample_lib = detect_sample_lib()
        filled.append(f"样片库自动识别 = {args.sample_lib}")
    if not getattr(args, "beauty", ""):
        args.beauty = "natural"
        filled.append("美颜默认 natural")
    if getattr(args, "stage", "") not in ("all", "prepare", "build"):
        args.stage = "all"
        filled.append("阶段默认 all（一次跑完）")
    return filled


def audit_reuse(rows: list, out_root: Path, limit: int = 2) -> dict:
    """全批素材复用体检：哪张图/哪段视频被几条片子用了、单条内有没有重复。

    为什么单列这一节：单条去重和跨条占用表都在选材阶段起作用，但**没人能看到全局**。
    跑完 20 条，只有人肉翻每条的剪辑任务单才知道「心脏1.mp4 被 7 条用了」。
    抖音同账号连着发同一张图的切片，观众一眼就看出来，这个必须摆到汇总里。
    """
    owners = {}          # 指纹或路径 → {条目名}
    inner_dup = []       # [(条目, 素材, 次数)]
    for r in rows:
        if r.get("result") not in ("ok", "fail"):
            continue
        task = out_root / r["entry"] / "输出" / "剪辑任务单.json"
        try:
            plan = json.loads(task.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        pts = ((plan.get("assets") or {}).get("insert_points") or [])
        seen, cnt = set(), {}
        for it in pts:
            key = str(it.get("source_fingerprint") or "").strip() or str(it.get("source") or "").strip()
            if not key:
                continue
            name = Path(str(it.get("source") or key)).name
            owners.setdefault(key, {"name": name, "entries": set()})
            owners[key]["entries"].add(r["entry"])
            cnt[name] = cnt.get(name, 0) + 1
            seen.add(key)
        for nm, c in cnt.items():
            if c > 1:
                inner_dup.append((r["entry"], nm, c))

    hot = []
    for k, v in owners.items():
        n = len(v["entries"])
        if n > limit:
            hot.append({"name": v["name"], "count": n,
                        "entries": sorted(v["entries"])[:6]})
    hot.sort(key=lambda x: -x["count"])
    # 带台标/硬字幕的素材用了多少次（用户确认素材紧张，允许用，但要让人知道）

    dirty_n = 0
    for r in rows:
        if r.get("result") not in ("ok", "fail"):
            continue
        try:
            plan = json.loads((out_root / r["entry"] / "输出" / "剪辑任务单.json")
                              .read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        for it in ((plan.get("assets") or {}).get("insert_points") or []):
            if it.get("hard_subtitle_clean") is False:
                dirty_n += 1
    return {"assets": len(owners), "inner_dup": inner_dup, "hot": hot,
            "limit": limit, "with_subtitle": dirty_n}


def write_summary(root: Path, out_root: Path, rows: list, args) -> Path:
    ok = [r for r in rows if r["result"] == "ok"]
    fail = [r for r in rows if r["result"] == "fail"]
    skip = [r for r in rows if r["result"] == "skip"]
    lines = ["# 批量执行汇总", "",
             f"- 时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
             f"- 自动默认：{' ｜ '.join(getattr(args, '_auto_notes', []) or []) or '无'}",
             f"- 批次：`{root}`",
             f"- 结果：成功 {len(ok)} / 失败 {len(fail)} / 跳过 {len(skip)}",
             f"- 合计耗时：{round(sum(r.get('seconds', 0) for r in rows), 1)}s", "",
             "| 条目 | 结果 | 进度 | 插入处数 | 美颜 | 体检 | 走位 | 耗时 | 说明 | 日志 |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        mark = {"ok": "✅ 成功", "fail": "❌ 失败", "skip": "⏭ 跳过"}.get(r["result"], r["result"])
        n = r.get("inserts")
        cnt = ("—" if n is None else (f"⚠️ {n}" if n < 3 else str(n)))
        # 进度：读该条的 输出/进度.json，显示「跑到第几步/共几步」——
        # 中断或失败时一眼能看出停在哪，不用翻日志
        _pg = out_root / r["entry"] / "输出" / "进度.json"
        try:
            _pj = json.loads(_pg.read_text(encoding="utf-8")) if _pg.is_file() else {}
        except Exception:  # noqa: BLE001
            _pj = {}
        _ptxt = (f"{_pj.get('done')}/{_pj.get('total')}" if _pj else "—")
        if _pj.get("current"):
            _ptxt += f" @{_pj['current'][:6]}"
        _e2e = r.get("e2e") or "—"
        _e2e_cell = "✅" if _e2e == "ok" else ("—" if _e2e == "—" else f"⚠️ {_e2e}")
        _wk = r.get("walkin") or {}
        if _wk.get("used"):
            _wk_cell = "✅ 空镜切"
        elif _wk.get("why"):
            _wk_cell = "⚠️ 未启用"     # 可能漏判：汇总里必须能看见，否则就静默了
        else:
            _wk_cell = "—"
        lines.append(f"| {r['entry']} | {mark} | {_ptxt} | {cnt} | {r.get('beauty') or '-'} | "
                     f"{_e2e_cell} | {_wk_cell} | {r.get('seconds', '-')}s | "
                     f"{r.get('reason', '') or '-'} | {Path(r.get('log', '')).name or '-'} |")

    # ---- 待复核条目：片子出得来，但有质量项没过（句末门禁等）----
    # 2026-12-04：门禁默认不中断（自动跑不等人），但用户要求成片质量很高，
    # 所以这些「带病出片」的条目必须单独列出来，不能混在 steps 里被忽略。
    _nr_rows = []
    for r in rows:
        if r.get("result") != "ok":
            continue
        _rp = out_root / r["entry"] / "_运行记录" / "运行报告.json"
        if not _rp.is_file():
            continue
        try:
            _rj = json.loads(_rp.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        _nr = _rj.get("needs_review") or []
        if _nr:
            _nr_rows.append((r["entry"], "；".join(str(x) for x in _nr)[:200]))
    if _nr_rows:
        lines += ["", "## 待复核条目（已出片，但有质量项未通过）", "",
                  "这些片子照样出工程了，但下面的问题会影响成片质量，**发之前必须人工过一遍**：", "",
                  "| 条目 | 待复核项 |", "|---|---|"]
        for e, why in _nr_rows:
            lines.append(f"| {e} | {why} |")

    # ---- 走位复核提示：被判"不是走位素材"的，逐条写原因，方便人一眼扫 ----
    _wk_rows = [(r["entry"], (r.get("walkin") or {})) for r in rows
                if r["result"] == "ok" and r.get("walkin") and not r["walkin"].get("used")]
    if _wk_rows:
        lines += ["", "## 走位未启用的条目（请抽查）", "",
                  "这些片子扫出了走位特征，但形状不像「走进走出」（有多段短单元 + 大量空镜），"
                  "所以按普通气口剪。**如果其中有真走位素材，用 `--walkin force` 重跑那几条**：", "",
                  "| 条目 | 原因 |", "|---|---|"]
        for e, w in _wk_rows:
            lines.append(f"| {e} | {w.get('why', '')} |")

    # ---- 气口切点提示（工程里切了段，剪辑人员要知道哪几刀是气口、怎么恢复）----
    try:
        _trim_rows = []
        for r in rows:
            if r["result"] != "ok":
                continue
            _tm = out_root / r["entry"] / "输出" / "气口与重复" / "时间映射.json"
            _pv = out_root / r["entry"] / "输出" / "气口与重复" / "气口与重复预览.md"
            if not _tm.is_file():
                continue
            try:
                _d = json.loads(_tm.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            _n = len(_d.get("keep_segments") or [])
            _b = _d.get("duration_before")
            _rows_trim = _d.get("keep_segments") or []
            _after = None
            if _rows_trim:
                _last = _rows_trim[-1]
                try:
                    _after = round(float(_last.get("target_in") or 0) + float(_last.get("duration") or 0), 2)
                except (TypeError, ValueError):
                    _after = None
            _cut = round((_b or 0) - (_after or 0), 2) if _b and _after else None
            _trim_rows.append((r["entry"], _n, _b, _after, _cut, _pv.is_file()))
        if _trim_rows:
            lines += ["", "## 气口切点（工程内分段，未重编码）", "",
                      "主视频轨已按保留区间拆段，剪掉的区间不在轨上。"
                      "**想恢复某段气口：选中该段左侧那一段，把右边缘往右拖**——"
                      "源区间指向原片，拖出来就是被剪掉的内容。", "",
                      "| 条目 | 保留段数 | 剪前 | 剪后 | 剪掉 | 剪点明细 |",
                      "|---|---|---|---|---|---|"]
            for e, n, b, a, c, has_pv in _trim_rows:
                lines.append(f"| {e} | {n} | {b or '-'}s | {a or '-'}s | {c or '-'}s | "
                             f"{'气口与重复预览.md' if has_pv else '-'} |")
    except Exception:  # noqa: BLE001
        pass

    # ---- 素材复用体检（图片/视频被反复用，发到抖音会像复制粘贴）----
    try:
        _ru = audit_reuse(rows, out_root, int(getattr(args, "max_reuse", 2) or 2))
    except Exception:  # noqa: BLE001
        _ru = {}
    if _ru:
        lines += ["", "## 素材复用", "",
                  f"本条批次共用到 {_ru['assets']} 个素材；"
                  f"单条内重复 {len(_ru['inner_dup'])} 处；"
                  f"被超过 {_ru['limit']} 条片子共用的 {len(_ru['hot'])} 个", ""]
        if _ru["inner_dup"]:
            lines += ["**单条内重复**（同一张图/同一段视频出现多次，必须改）：", ""]
            lines += [f"- {e}：`{n}` × {c}" for e, n, c in _ru["inner_dup"][:10]]
            lines.append("")
        if _ru["hot"]:
            lines += ["**跨条复用超标**（同账号连着发会被看出来，建议补素材或换图）：", "",
                      "| 素材 | 用到几条 | 涉及条目 |", "|---|---|---|"]
            for h in _ru["hot"][:10]:
                lines.append(f"| `{h['name']}` | **{h['count']}** | {', '.join(h['entries'])} |")
            lines.append("")
        if _ru.get("with_subtitle"):
            lines += [f"> 其中 **{_ru['with_subtitle']} 处**用了带硬字幕/台标的素材"
                      f"（素材紧张时允许，补到干净素材后建议替换）。", ""]
        if not _ru["inner_dup"] and not _ru["hot"]:
            lines += ["> 没有单条重复，也没有素材被超过上限反复用。", ""]

    # ---- 无人值守的收尾：失败条目按「卡在哪一步」分组，直接给可复制的补跑命令 ----
    _fails = [r for r in rows if r["result"] == "fail"]
    if _fails:
        def _num(entry: str) -> str:
            head = str(entry).split("_")[0]
            return head if head.isdigit() else str(entry)

        g_prepare, g_build, g_vision, g_other = [], [], [], []
        for r in _fails:
            why = str(r.get("reason") or "")
            if any(k in why for k in ("配片", "插入点", "素材不足", "素材只有")):
                g_prepare.append(_num(r["entry"]))
            elif any(k in why for k in ("看图", "视觉", "裁决", "visual_checked")):
                g_vision.append(_num(r["entry"]))
            elif any(k in why for k in ("构建", "草稿", "门禁", "工程", "轨道")):
                g_build.append(_num(r["entry"]))
            else:
                g_other.append(_num(r["entry"]))

        _py = "python"
        _br = str(HERE.parent)     # 技能根，运行时算，不写死
        lines += ["", "## 下一步（复制即用）", ""]
        if g_prepare:
            _ids = ",".join(g_prepare)
            lines.append(f"**{len(g_prepare)} 条卡在配片**（素材不足或没命中词边界）：")
            lines.append("```bash")
            lines.append(f'{_py} "{_br}/scripts/batch_run.py" --root "{root}" '
                         f'--stage prepare --no-resume --only {_ids}')
            lines.append("```")
            lines.append("> 建议先补素材再跑；没素材就这几条先交人工。")
        if g_build:
            _ids = ",".join(g_build)
            lines.append(f"**{len(g_build)} 条卡在构建**（工程没写出来）：")
            lines.append("```bash")
            lines.append(f'{_py} "{_br}/scripts/batch_run.py" --root "{root}" '
                         f'--stage build --no-resume --only {_ids}')
            lines.append("```")
        if g_vision:
            lines.append(f"**{len(g_vision)} 条卡在看图**（AI 必须先看画面）：")
            lines.append("```bash")
            lines.append(f'{_py} "{_br}/scripts/verify_inserts.py" '
                         f'--project "<该条项目目录>" --sheet')
            lines.append("# 打开 输出/_看图/核验拼图.jpg 看，写 视觉裁决.json 后 --apply-verdict")
            lines.append("```")
        if g_other:
            lines.append(f"**{len(g_other)} 条其他原因**：见上表「说明」列，或看 `_日志/<条目>.log`。")
        lines.append("")
        lines.append("> 补跑只跑失败的这几条，已成功的不会重做（靠 `--only` + 断点续跑）。")

    # 素材不足单独列：跑完一次性看，不用中途问
    short = [r for r in rows if r["result"] == "ok" and isinstance(r.get("inserts"), int)
             and r["inserts"] < 3]
    if short:
        lines += ["", "## ⚠️ 素材不足（插入 <3 处，需要补素材后重跑）", ""]
        for r in short:
            lines.append(f"- **{r['entry']}**：只插了 {r['inserts']} 处")
        lines.append("")
        lines.append("补素材后重跑这几条：加 `--no-resume`，其余条目不受影响。")
    if fail:
        lines += ["", "## 失败明细", ""]
        for r in fail:
            _att = f"（重试 {r['attempts']} 次）" if r.get("attempts", 1) > 1 else ""
            lines.append(f"- **{r['entry']}**{_att}：{r.get('reason') or '未给出原因'}"
                         f"  · 日志 `_日志/{r['entry']}.log`")
    p = out_root / "批量汇总.md"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def harvest_local_assets(quiet: bool = False) -> dict:
    """跑批前从**本机剪映**采集音效/贴纸 id（LOCAL_ASSET_HARVEST_V1）。

    为什么要在跑批前采：每个同事机器上的剪映缓存是他自己点过的素材，
    只有采本机的清单，工程里写的 resource_id 才是他打开时能命中的。

    **必须走子进程**：解密 dll 用 C 层 printf 往 stdout 打日志
    （`espresso version` / `mobilecv2`），Python 的 redirect_stdout 拦不住，
    直接在本进程跑会把 batch_run 的 JSON 输出污染成「两个 JSON」，
    上层 json.loads 直接崩（2026-11-20 实测）。

    失败一律不阻断跑批——采不到就退回随包清单，只是命中率低一些。
    """
    out = {"sfx": None, "sticker": None}
    here = Path(__file__).resolve().parent
    assets = here.parent / "assets"
    # 本机缓存目录：`JY_LOCAL_DIR` 可覆盖（自测指到临时目录，免得往技能包里写）
    local_root = Path(os.environ.get("JY_LOCAL_DIR") or (assets / "_local"))

    # ① 音效：扫本机草稿（不依赖面板缓存，最稳）
    #    写 _local 而不是随包基线：本机采到几条不能覆盖团队基线，
    #    更不能把「只采到 0 条」写进要发给所有人的 assets/剪映音效库.json（2026-11-21 实测过）。
    try:
        local_assets = local_root
        local_assets.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(
            [sys.executable, str(here / "harvest_jianying_sfx.py"),
             "--out", str(local_assets / "剪映音效库.json")],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
        if r.returncode == 0:
            # 不解析 stdout：解密 dll 的 C 层日志会掺进来（json.loads 直接崩），
            # 直接读采集脚本写出的文件，稳。
            try:
                j = json.loads((local_assets / "剪映音效库.json").read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                j = json.loads(r.stdout[r.stdout.find("{"):]) if "{" in r.stdout else {}
            out["sfx"] = j.get("count") or 0
            if j.get("kept_previous"):
                out["sfx_kept_previous"] = j["kept_previous"]
        else:
            out["sfx_error"] = (r.stderr or r.stdout or "")[-160:]
    except Exception as exc:  # noqa: BLE001
        out["sfx_error"] = f"{type(exc).__name__}: {exc}"

    # ② 贴纸：扫剪映面板缓存（同事在剪映里滑过贴纸面板才有数据）
    try:
        local_dir = local_root
        local_dir.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(
            # 必须带 --export：只给 --all 时脚本只打印面板清单、不落文件
            # （2026-11-21 实测：跑了很久、exit 0，其实一个文件都没写）
            [sys.executable, str(here / "sync_jianying_stickers.py"),
             "--export", "--all", "--slim", "--out", str(local_dir / "贴纸库.json")],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        fp = local_dir / "贴纸库.json"
        if fp.is_file():
            d = json.loads(fp.read_text(encoding="utf-8"))
            out["sticker"] = len(d.get("items") or [])
    except Exception as exc:  # noqa: BLE001
        out["sticker_error"] = f"{type(exc).__name__}: {exc}"
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="批量编排：一批条目全跑成剪映工程（BATCH_RUN_V1）")
    ap.add_argument("--root", required=True, help="批次目录（B0 产出的、一条一个子目录）")
    ap.add_argument("--images", default="", help="图片素材目录")
    ap.add_argument("--videos", default="", help="视频素材目录")
    ap.add_argument("--drafts-dir", default="", help="剪映草稿根目录（出工程必填）")
    ap.add_argument("--out-root", default="", help="输出根，默认 <批次>/_批量输出")
    ap.add_argument("--status", default="已配对",
                    help="只跑这些状态（逗号分隔），默认「已配对」；要连待确认写「已配对,待确认」")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 条（试机用）")
    ap.add_argument("--stage", default="all", choices=["all", "prepare", "build"],
                    help="all=一条命令跑完（需 API key 自动看图）；prepare=只出任务单+拼图；"
                         "build=从任务单出工程（AI 看图写完裁决后用）")
    ap.add_argument("--beauty", default="high",
                    help="每条的成片都加美颜，预设 light/natural/strong/high（默认 high）；传空字符串关闭")
    ap.add_argument("--dept", default="",
                    help="科室名（如 内分泌科）：整批共用的 L2 词表；"
                         "任务单里写了 dept 则以任务单为准（一条一科室时用任务单）")
    ap.add_argument("--draft-suffix", default="",
                    help="草稿名后缀，如「验证」。注意：值不要以 - 开头（argparse 会当成选项），"
                         "写 --draft-suffix 验证 即可，脚本自动补「-」；验证时用真实剪映目录务必加上")
    ap.add_argument("--skip-vision-check", action="store_true",
                    help="[仅排查] 跳过「看图证据」检查，生产禁用")
    ap.add_argument("--jianying-cache", default="",
                    help="剪映缓存路径（User Data 目录；也认 JianyingPro / Cache 层）。"
                         "不传就自动找，找到后贴纸/音效/BGM 采集都用它")
    ap.add_argument("--fast-env", action="store_true",
                    help="预检时跳过 ASR 权重 / ffmpeg 两个大下载（网络差、赶时间用）")
    ap.add_argument("--skip-doctor", action="store_true",
                    help="[仅排查] 跳过开跑前的环境预检，生产禁用")
    ap.add_argument("--dry-run", action="store_true", help="只列计划，不真跑")
    ap.add_argument("--no-resume", action="store_true", help="不跳过已完成条目（会重跑覆盖）")
    ap.add_argument("--no-build", action="store_true", help="只到门禁，不写剪映工程")
    ap.add_argument("--unattended", action="store_true", default=True,
                    help="无人值守（默认开）：客观判据自动放行")
    ap.add_argument("--trim-mode", default="draft",
                    choices=["off", "preview", "auto", "draft"],
                    help="气口/重复，默认 draft：不重编码，交给工程自己切段。"
                         "off 不剪；preview 只出清单；auto 真剪一条 main_trimmed.mp4（有损）")
    ap.add_argument("--max-inserts", type=int, default=0)
    ap.add_argument("--allow-interpolation", type=int, default=0,
                    help="允许的插值字符数（人工核对过差异后显式放行）；"
                         "无人值守默认靠 auto-accept-homophone 自动放行同音/单字噪声，一般不用给")
    ap.add_argument("--sample-lib", default="", help="样片库根目录")
    ap.add_argument("--skip-harvest", action="store_true",
                    help="跳过「跑批前从本机剪映采音效/贴纸 id」（默认采，"
                         "采到的 id 才能在你自己的机器上命中）")
    ap.add_argument("--allow-thin-assets", action="store_true",
                    help="素材密度不达标也照跑（默认拦，因为跑完每条只 1–2 个插入点等于白跑）")
    ap.add_argument("--episodes", type=int, default=0,
                    help="条数；不给就从 匹配汇总.csv 数（素材密度体检用）")
    ap.add_argument("--doctor", default="",
                    help="医生姓名（不含「医生」后缀）；用于草稿命名与免责归属。"
                         "不传时先从 --sample-doctor 取，再退化为从批次目录名猜")
    ap.add_argument("--sample-doctor", default="", help="医生名（样片库用）")
    ap.add_argument("--ffmpeg", default="", help="ffmpeg 所在目录（不在 PATH 时给）")
    ap.add_argument("--timeout", type=int, default=600,
                    help="单条超时秒数，默认 600（实测单条约 3 分钟，10 分钟是给长片留的余量）")
    ap.add_argument("--max-reuse", type=int, default=2,
                    help="汇总里超过这个次数就标「复用超标」提醒补素材（默认 2）；**只报警不阻断**，"
                         "因为用户要求宁可复用也不能插少")
    ap.add_argument("--hard-max-reuse", type=int, default=0,
                    help="真硬上限：同一素材超过 N 条就不再分配（默认 0=不限）。"
                         "只在素材极多、宁可少插也不重复时用")
    ap.add_argument("--retries", type=int, default=1,
                    help="失败自动重试次数，默认 1（无人值守用；设 0 关闭）")
    ap.add_argument("--walkin", default="auto", choices=["auto", "off", "force"],
                    help="走位素材保护：auto 扫一遍、只有高置信才用（默认）；"
                         "off 不扫（省 22s/条）；force 有走位特征就用")
    ap.add_argument("--walkin-timeout", type=int, default=180, help="单条走位扫描超时秒数")
    ap.add_argument("--no-e2e", action="store_true",
                    help="跳过批量末尾的自动体检（默认开启：无人值守要靠它自己交代清楚）")
    ap.add_argument("--only", default="",
                    help="只跑指定条目，逗号分隔（条目名或开头编号，如 03,07 或 03_失眠）")
    args = ap.parse_args()
    # 傻瓜化：同事只给路径，草稿目录/ffmpeg/样片库/美颜全自动补
    _auto_notes = apply_auto_defaults(args)
    args._auto_notes = _auto_notes
    if _auto_notes:
        # 走 stderr：stdout 必须是纯 JSON（测试和上层编排都直接 json.loads）
        print("[自动默认] " + " ｜ ".join(_auto_notes), file=sys.stderr, flush=True)

    root = Path(args.root).expanduser().resolve()
    if not root.is_dir():
        return out({"ok": False, "error": f"批次目录不存在：{root}"}, 2)
    if not PIPELINE.is_file():
        return out({"ok": False, "error": f"找不到 run_pipeline.py：{PIPELINE}"}, 2)
    out_root = Path(args.out_root).expanduser().resolve() if args.out_root else root / "_批量输出"
    # 参数齐全性按「用户想做什么」判，**必须放在降级之前**：
    # 说了要出工程（all/build）却没给草稿目录，要当场报错；
    # 降级只改变「这一跑做到哪一步」，不能把参数校验也一起跳过（否则报错被吞掉）。
    _want_build = args.stage in ("all", "build") and not args.no_build
    # 没配看图 API key 时 `--stage all` 会走进 run_pipeline 的自动看图，
    # 而它缺 key 是 hard fail —— 整批 12 条全挂在「看图核验」。
    # 但看图本来就是 AI 的活（会话里的模型自己能看拼图，WorkBuddy 自带），
    # 不该因为没单独配 API key 就白跑：自动降级成 prepare（出任务单 + 拼图），
    # AI 看完写裁决后再 --stage build。
    if args.stage == "all" and not args.no_build and not has_api_key():
        args.stage = "prepare"
        print("[自动降级] 先出任务单和拼图（--stage prepare），AI 看完图写裁决后再 --stage build。"
              "（这一步由 AI 自己看图，不需要额外配 API key）", file=sys.stderr, flush=True)
    if _want_build:
        # 自动探测失败又没给 → 拒绝；给了但不存在的路径也拒绝（防止写进空气里）
        if not args.drafts_dir:
            return out({"ok": False,
                        "error": "要出工程必须给 --drafts-dir（本机也没自动识别到剪映草稿目录）；"
                                 "只想验到门禁就加 --no-build"}, 2)
        if not Path(args.drafts_dir).expanduser().is_dir():
            return out({"ok": False,
                        "error": f"草稿目录不存在：{args.drafts_dir}；"
                                 f"用 --drafts-dir 指定真实目录（如 D:/Program Files/JianyingPro Drafts）"}, 2)

    env = dict(os.environ)

    # 先从**本机剪映**采音效/贴纸 id：同事各自机器上的缓存才是他能命中的素材。
    # 采不到不阻断，退回随包清单。
    # dry-run 不采：采集会往 assets/_local 写两份 1MB+ 的清单，
    # 「只看一眼要跑哪些条」不该改动机器状态（自测同理，见 2026-11-21 审查）。
    if not args.dry_run and not getattr(args, "skip_harvest", False):
        try:
            _hv = harvest_local_assets()
            if _hv.get("sfx"):
                print(f"[本机素材] 从剪映草稿采到 {_hv['sfx']} 条音效 id"
                      f"（写 assets/_local/剪映音效库.json，工程里按 id 引用）",
                      file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass

    # 开跑前的环境预检（ENV_PREP_V1）：查剪映缓存/草稿/ffmpeg/ASR/包/素材，
    # 缺什么**直接装**，不打扰剪辑人员，也不生成要人读的报告。
    # 以前这里只做静态检查并让人「先跑 doctor --install」——批量一开跑就没人管了。
    #
    # dry-run 例外：只查不修、不下载（fix=False, fast=True），且**缺口不拦 dry-run**。
    # 2026-11-21 审查发现：dry-run 分支在下面 1100 多行才 return，而这里先跑了修环境，
    # 等于 `--dry-run` 在干净机器上先联网装包/下 ffmpeg/下 460MB ASR 权重 ——
    # 「只是看看会跑哪些条」变成了一次真实部署。自测也因此不可离线。
    _env_block: list = []
    if not args.skip_doctor:
        try:
            import envprep as ep
            _pf = ep.run(cache_dir=getattr(args, "jianying_cache", "") or "",
                         images=args.images or "", videos=args.videos or "",
                         drafts_dir=getattr(args, "drafts_dir", "") or "",
                         fix=not args.dry_run,
                         fast=True if args.dry_run else getattr(args, "fast_env", False))
            if not _pf["ok"]:
                if not args.dry_run:
                    return out({"ok": False, "stage": "envprep",
                                "error": "环境预检未通过（能自动装的已尝试）",
                                "block": [{"name": i["name"], "detail": i["detail"],
                                           "fix": i["action"]} for i in _pf["block"]],
                                "how": "按 block 里的 fix 处理；排障时可用 "
                                       "python scripts/envprep.py --no-fix 看明细"}, 2)
                _env_block = [{"name": i["name"], "detail": i["detail"],
                               "fix": i["action"]} for i in _pf["block"]]
                print(f"[预检] dry-run 只查不修，发现 {len(_env_block)} 处缺口"
                      f"（正式跑会自动装）", file=sys.stderr)
            elif _pf["fixed"] or _pf["warn"]:
                print(f"[预检] {_pf['summary']}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - 自检本身挂了不该静默放行
            return out({"ok": False, "stage": "envprep",
                        "error": f"环境预检失败：{type(exc).__name__}: {exc}"}, 2)
    # 素材密度体检：每分钟 6–8 图 + 4–6 视频（=每 30 秒 3–4 图 + 2–3 视频，
    # 口径唯一来源 assets/asset-density.json，2026-11-20 定稿）。
    # 素材不够硬跑的结果是每条只有 1–2 个插入点、画面僵住，跑完还得重来一轮，
    # 所以开跑前就拦。--allow-thin-assets 可显式放行（真的想先看效果时）。
    if args.images or args.videos:
        # 显式给的路径先验「在不在」：素材路径是编导/任务单指定的，但指定的常常是
        # **别人机器上的**路径（编导发 `D:\work\素材\素材11月`，同事是 G 盘）。
        # 不先验存在性的话，下面 count_assets 返回 0 张 → 报「素材密度不够」，
        # 人会去补素材，其实只是路径没对上。这类误导比直接报错浪费得多。
        _bad = []
        for _label, _val in (("--images", args.images), ("--videos", args.videos)):
            if _val and not Path(_val).expanduser().exists():
                _bad.append(f"{_label} {_val}")
        if _bad:
            return out({"ok": False, "stage": "assets",
                        "error": "素材路径不存在：" + "；".join(_bad)
                                 + "。路径可能是别人机器上的（盘符不同），"
                                   "请确认这台电脑上真实存在的素材目录。"}, 2)
        try:
            import check_asset_density as cad
            _ing = cad.count_assets(args.images)
            _vng = cad.count_assets(args.videos)
            _same = (args.images and args.videos
                     and Path(args.images).expanduser().resolve()
                     == Path(args.videos).expanduser().resolve())
            # 两个路径可能同一个目录：别重复计
            _have_i = _ing["images"] if args.images else 0
            _have_v = _ing["videos"] if _same else (_vng["videos"] if args.videos else 0)
            _eps = args.episodes if getattr(args, "episodes", 0) else 0
            if not _eps:
                try:
                    import csv as _csv
                    _mf = root / "匹配汇总.csv"
                    if _mf.is_file():
                        with _mf.open(encoding="utf-8-sig", newline="") as _fh:
                            _eps = len(list(_csv.DictReader(_fh)))
                except Exception:  # noqa: BLE001
                    _eps = 0
            if _eps:
                _mins = _eps * 1.0          # 每条按 1 分钟估（抖音口播常见 40–60s）
                # 口径唯一来源 assets/asset-density.json（和 check_asset_density 读同一份）。
                # 以前这里写死 ×5/×3，而体检脚本按每 30 秒 3–4/2–3 判 ——
                # 单跑体检 FAIL 的素材，批量跑照样放行（2026-11-21 审查）。
                _rule = cad.load_rule()
                _need_i = _mins * _rule["img_per_min"][0]
                _need_v = _mins * _rule["vid_per_min"][0]
                _gaps = []
                if _have_i < _need_i:
                    _gaps.append(f"图片缺 {int(_need_i - _have_i)} 张"
                                 f"（有 {_have_i}，{_eps} 条需 ≥{int(_need_i)}）")
                if _have_v < _need_v:
                    _gaps.append(f"视频缺 {int(_need_v - _have_v)} 个"
                                 f"（有 {_have_v}，{_eps} 条需 ≥{int(_need_v)}）")
                if _gaps and not getattr(args, "allow_thin_assets", False):
                    return out({"ok": False, "stage": "asset_density",
                                "error": (f"素材密度不够（每分钟 "
                                          f"{_rule['img_per_min'][0]:g}–"
                                          f"{_rule['img_per_min'][1]:g} 图 + "
                                          f"{_rule['vid_per_min'][0]:g}–"
                                          f"{_rule['vid_per_min'][1]:g} 视频）"),
                                "gaps": _gaps,
                                "have": {"images": _have_i, "videos": _have_v},
                                "need": {"images": int(_need_i), "videos": int(_need_v)},
                                "next": "先补素材；要强行跑加 --allow-thin-assets",
                                "how": "python scripts/check_asset_density.py "
                                       f"--images <图> --videos <视频> --root <批次>"}, 2)
        except Exception:  # noqa: BLE001 - 体检挂了不该挡路，交给下游逐条报
            pass

    if args.ffmpeg:
        env["PATH"] = str(Path(args.ffmpeg)) + os.pathsep + env.get("PATH", "")

    entries = scan_entries(root)
    allow = {s.strip() for s in args.status.split(",") if s.strip()}

    plan = []
    for it in entries:
        out_dir = out_root / it["entry"]
        st = it["status"]
        if st not in allow:
            plan.append({**it, "action": "skip", "why": f"状态「{st or '空'}」不在允许范围"})
            continue
        if not args.no_resume:
            done, why = already_done(out_dir, args.stage)
            if done:
                plan.append({**it, "action": "skip", "why": why})
                continue
        plan.append({**it, "action": "run", "why": "", "out_dir": str(out_dir)})

    todo = [p for p in plan if p["action"] == "run"]
    # --only：只跑指定条目（补跑失败条用；accepts 03 / 03_失眠 / 完整条目名）
    _only = [x.strip() for x in str(getattr(args, "only", "") or "").split(",") if x.strip()]
    if _only:
        def _match(entry: str) -> bool:
            return any(entry == o or entry.startswith(o) for o in _only)
        for p in plan:
            if p["action"] == "run" and not _match(p["entry"]):
                p["action"], p["why"] = "skip", f"--only 未选中（{args.only}）"
        todo = [p for p in todo if _match(p["entry"])]
    if args.limit:
        for p in todo[args.limit:]:
            p["action"], p["why"] = "skip", f"--limit {args.limit} 截断"
        todo = todo[:args.limit]

    if args.dry_run:
        return out({"ok": True, "mode": "dry-run", "root": str(root),
                    "out_root": str(out_root), "allow_status": sorted(allow),
                    "total": len(plan), "will_run": len(todo),
                    # dry-run 不修环境，但把缺口带回去：「会跑哪些条」和
                    # 「跑之前还缺什么」一起给人看，比静默跳过有用
                    "env_block": _env_block,
                    "entries": [{"entry": p["entry"], "status": p["status"],
                                 "action": p["action"], "why": p["why"],
                                 "char_rate": p["char_rate"]} for p in plan]})

    out_root.mkdir(parents=True, exist_ok=True)
    rows = []
    for i, p in enumerate(plan, 1):
        if p["action"] == "skip":
            rows.append({"entry": p["entry"], "result": "skip", "reason": p["why"]})
            continue
        print(f"[{i}/{len(plan)}] 跑 {p['entry']} ...", flush=True)
        # 无人值守：单条异常绝不能掀翻整批；失败按 --retries 自动重试
        tries = max(0, int(getattr(args, "retries", 1) or 0))
        r = {"entry": p["entry"], "result": "fail", "reason": "未执行"}
        for attempt in range(tries + 1):
            try:
                r = run_one(p, Path(p["out_dir"]), args, env)
            except Exception as exc:  # noqa: BLE001 - 批量最怕一条炸掉全批
                r = {"entry": p["entry"], "result": "fail",
                     "reason": f"{type(exc).__name__}: {exc}"[:200]}
            if r["result"] != "fail":
                break
            _reason = str(r.get("reason") or "")
            # 超时照样重试：卡住多是等网络/等剪映文件锁，释放后重跑能过；
            # 真正每次都卡同一步的，重试完在汇总里会连着出现同样的卡点，一眼看得出是死循环。
            if attempt < tries:
                print(f"    ↻ 第 {attempt + 1} 次重试（{_reason[:60]}）", flush=True)
                time.sleep(2)
        if r.get("retried") or tries:
            r["attempts"] = attempt + 1
        # 注意：`_wk` 是 run_one 里的局部量，这里在 main 循环里取不到。
        # 正确来源是结果行 r 里由 run_one 带出来的 walkin 结论。
        _wkr = r.get("walkin") or {}
        if _wkr.get("mode") != "off":
            # 走位结论带进结果行：汇总里要能看出这条是按空镜切的、还是没启用
            r["walkin"] = {"used": bool(_wkr.get("used")), "why": str(_wkr.get("why") or "")}
        if r["result"] == "ok":
            r["inserts"] = collect_insert_count(Path(p["out_dir"]))
        # 跑完把这条用到的素材登记进批次占用表，后面的条会自动避开
        if r["result"] == "ok" and args.stage in ("all", "prepare"):
            used_now = collect_used_assets(Path(p["out_dir"]))
            if used_now:
                reserve = load_reserve(out_root)
                for src in used_now:
                    # 同一素材允许被复用，但要记次数：值写成「条目名#次数」，
                    # 下次超过上限（--max-reuse，默认 2）就不再分配给新条目
                    cur = reserve.get(src)
                    if cur is None:
                        reserve[src] = f"{p['entry']}#1"
                    else:
                        _e, _, _n = str(cur).partition("#")
                        reserve[src] = f"{_e}#{int(_n or 1) + 1}"
                save_reserve(out_root, reserve)
                r["reserved"] = len(used_now)
        rows.append(r)
        print(f"    → {r['result']} {r.get('seconds', '-')}s {r.get('reason', '')}", flush=True)

    # 无人值守的关键一条：**跑完要能自己交代清楚**。
    # 用户 2026-11-25：「我不需要同事确认，需要无人值守的状态」——
    # 那就不能靠人逐条看工程，批量结束前自动对每条成稿跑一次只读体检。
    if not getattr(args, "no_e2e", False):
        try:
            import e2e_check as _ec
            for r in rows:
                if r["result"] != "ok":
                    continue
                proj = out_root / r["entry"]
                try:
                    dd = _ec.find_draft(proj, "", "")
                    if dd is None:
                        continue
                    content = dd / "draft_content.json"
                    if not content.is_file():
                        content = dd / "draft_info.json"
                    draft, _note = _ec.load_draft_json(content, proj)
                    if not isinstance(draft, dict):
                        continue
                    plan = read_json(proj / "输出" / "剪辑任务单.json", {}) or {}
                    tr = _ec.check_tracks(draft, plan)
                    ins = _ec.check_inserts(draft, plan)
                    cov = _ec.check_cover(dd)
                    dur = _ec.check_duration(draft, plan)
                    fails = []
                    if not tr["ok"]:
                        fails.append("缺轨:" + "、".join(tr["missing"]))
                    if not ins["ok"]:
                        fails.append(f"插入{ins['count']}/需{ins['need_images']}")
                    if not cov["ok"]:
                        fails.append("封面")
                    if not dur["ok"]:
                        fails.append("时长")
                    r["e2e"] = "ok" if not fails else "；".join(fails)
                except Exception as exc:  # noqa: BLE001 —— 体检失败不该影响汇总
                    r["e2e"] = f"体检异常:{type(exc).__name__}"
        except Exception:  # noqa: BLE001
            pass

    summary = write_summary(root, out_root, rows, args)
    n_ok = sum(1 for r in rows if r["result"] == "ok")
    n_fail = sum(1 for r in rows if r["result"] == "fail")
    n_skip = sum(1 for r in rows if r["result"] == "skip")
    # 整批跑完兜底合并一次索引：这一批里扫到/生成的新曲目、贴纸、音效都并进共享，
    # 剪辑同事全程不用碰命令（用户 2026-11-25：只要给提示词，AI 自动完成）。
    try:
        import index_store as _ix
        _shared = _ix.auto_share()
        if _shared.get("added"):
            print(f"  ⇅ 本批索引已并入共享：新增 {_shared['added']} 条", file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass

    result = {"ok": n_fail == 0,
              "root": str(root), "out_root": str(out_root),
              "succeeded": n_ok, "failed": n_fail, "skipped": n_skip,
              "summary": str(summary), "rows": rows}
    return out(result, 0 if result["ok"] else 1)


if __name__ == "__main__":
    sys.exit(main())
