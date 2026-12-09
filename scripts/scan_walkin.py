#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""走位扫描 scan_walkin —— kuoleroy-ai-editing v2.24（WALKIN_V2）。

解决什么问题：医生出镜常是「入画 → 站定说词 → 走出画」的循环拍摄，一条文案可能用一段，
也可能要拼好几段。这类素材的刀口**必须落在无人空镜上**，否则每次切换都像「画面闪回」。
靠眼睛挑切点不可靠：实测同一段 90 秒原片，肉眼估的三个切点全部落在她站定说话的中段
（前景占比 31%），真正的空镜窗口在别处。所以先量，再剪。

做什么：抽帧 → 选空镜基准 → 逐帧算前景占比与质心 → 分出「说词单元」和「纯横穿」→
给出每段的入画/站定/出画边界、可用空镜窗口、建议切点、场景指纹。输出可核对的数字，不是感觉。

用法（<SKILL_DIR> 为技能包目录，不依赖当前工作目录）：
  # 先看有哪些空镜候选（挑基准用）
  python <SKILL_DIR>/scripts/scan_walkin.py --video "原片.MP4" --list-empty

  # 正式扫描，结果落 <项目>/输出/走位/
  python <SKILL_DIR>/scripts/scan_walkin.py --video "原片.MP4" --project <项目目录>

  # 基准帧选错了（自动挑的不对）时，手动指定一个空镜时刻
  python <SKILL_DIR>/scripts/scan_walkin.py --video "原片.MP4" --project <项目> --baseline-at 13.0

  # 只看结论不写文件
  python <SKILL_DIR>/scripts/scan_walkin.py --video "原片.MP4" --dry-run

退出码：0 = 结论可用（可能 has_walkin=false，表示这是常规坐姿口播）；2 = 分析不成立，必须人工处理。

依赖：ffmpeg / ffprobe + Pillow。刻意不用 opencv/numpy——同事机器双击即用，装不上的等于没有。
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import deque
from pathlib import Path

from PIL import Image, ImageChops

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
VERSION = "WALKIN_V2"

# 缩略图在长边方向的像素数：够看清「有没有人」与「人在左还是右」，又不至于慢
THUMB_LONG_SIDE = 96
SAMPLE_FPS = 10.0        # 分析帧率；25/50fps 原片降到 10fps 已足够，切点精度 0.1s
FG_LEVEL = 22            # 灰度差 > 22 记为前景（实测：空镜 0-3，有人 20-33）
PRESENT_RATIO = 0.02     # 前景占比 > 2% 视为画面里有人
MIN_FG_PIXELS = 20       # 质心有效所需的最少前景像素
CLOSE_GAP_FRAMES = 3     # 3 帧（0.3s）以内的小洞补上：抬手放下造成的瞬时漏检
DROP_BLIP_FRAMES = 2     # 2 帧以内的孤立检出丢掉：噪点
X_TOL = 0.12             # 站定判定：质心横向摆动不超过画宽的 12%
MIN_DWELL = 1.2          # 站定至少 1.2s 才算「说词段」，短于此是横穿
MIN_EMPTY = 0.5          # 空镜窗口短于 0.5s 不足以落刀
# 刀口会不会被看出来：实测空镜对空镜的平均差分为 2-4（H.264 压缩噪声，均匀铺满全画面），
# 而画面里有人时是 20-33。阈值取 8，安全落在两者之间。
CUT_VISIBLE_DIFF = 8.0

# 机位稳不稳：只看「相邻帧全帧平均差」的中位数，跟空镜基准无关，基准选错也污染不到。
# 实测静止三脚架口播片（C7387，898 帧）：p50=1.29 / p75=6.34 / p90=12.13——
# 一半以上的帧只差压缩噪声，人走过时才抬到 6 以上，所以中位数天然落在低位。
# 手持、推拉、变焦会让「每一帧」都在动，中位数整体抬起来，这时任何走位结论都得打折。
CAM_STATIC_P50 = 2.0     # 低于此：机位稳
CAM_MOVING_P50 = 4.0     # 高于此：镜头本身在动
CAM_SHAKY_JITTER = 0.35  # 相邻帧差分的「变异系数」高 → 时快时慢的手持，不是匀速推轨

# 空镜基准可不可信：pick_baseline 的 tightness = 「该帧与最像它的那批帧的平均灰度差」。
# 实测真空镜簇 0.5（C7387 空桌），画面里有人在的帧彼此差 10 以上。
# 低于此阈值说明这一簇画面真的几乎不动，直接采纳，不再换基准。
BASELINE_TRUST_TIGHTNESS = 2.5


# ---------------------------------------------------------------- 工具

def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def find_ffmpeg(name: str = "ffmpeg"):
    """PATH 优先，其次若干常见位置。返回 None 表示没装。"""
    hit = shutil.which(name)
    if hit:
        return hit
    exe = name + (".exe" if os.name == "nt" else "")
    env = os.environ.get("FFMPEG_PATH") or os.environ.get("FFMPEG_HOME")
    cands = []
    if env:
        p = Path(env)
        cands += [p / exe, p / "bin" / exe]
    try:                      # 各盘符 + 统一相对结构，盘符不写死（PORTABLE_PATHS_V1）
        import pathportable as pp
        cands += [d / exe for d in pp.ffmpeg_dirs()]
    except Exception:  # noqa: BLE001
        pass
    cands += [
        Path("C:/ffmpeg/bin") / exe,
        SKILL / "_bin" / exe,
        SKILL / "bin" / exe,
        Path("/usr/bin/" + name),
        Path("/usr/local/bin/" + name),
    ]
    for c in cands:
        try:
            if c.is_file():
                return str(c)
        except OSError:
            continue
    return None


def probe(ffprobe, video: Path) -> dict:
    """读时长/分辨率/帧率。ffprobe 缺失时退回解析 ffmpeg 输出。"""
    out = {"duration": None, "width": None, "height": None, "fps": None, "source": None}
    if ffprobe:
        try:
            r = subprocess.run(
                [ffprobe, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height,r_frame_rate:format=duration",
                 "-of", "json", str(video)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
            if r.returncode == 0:
                d = json.loads(r.stdout or "{}")
                st = (d.get("streams") or [{}])[0]
                out["width"] = int(st.get("width") or 0) or None
                out["height"] = int(st.get("height") or 0) or None
                num, _, den = str(st.get("r_frame_rate") or "0/0").partition("/")
                try:
                    fps = float(num) / float(den or 1)
                    out["fps"] = round(fps, 3) if fps > 0 else None
                except (ValueError, ZeroDivisionError):
                    pass
                try:
                    out["duration"] = round(float(d.get("format", {}).get("duration")), 3)
                except (TypeError, ValueError):
                    pass
                out["source"] = "ffprobe"
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return out


def thumb_size(w: int, h: int):
    """按长边 96 保比例缩放，总像素约 5 千；横竖屏都能用。"""
    if not w or not h:
        return THUMB_LONG_SIDE, int(THUMB_LONG_SIDE * 9 / 16)
    if w >= h:
        return THUMB_LONG_SIDE, max(1, round(THUMB_LONG_SIDE * h / w))
    return max(1, round(THUMB_LONG_SIDE * w / h)), THUMB_LONG_SIDE


def extract_frames(ffmpeg, video: Path, fps: float, size) -> list:
    """抽成灰度小图列表。走 rawvideo 管道，比逐帧存 png 快一个数量级。"""
    w, h = size
    cmd = [ffmpeg, "-v", "error", "-nostdin", "-i", str(video),
           "-vf", f"fps={fps},scale={w}:{h},format=gray",
           "-f", "rawvideo", "-"]
    r = subprocess.run(cmd, capture_output=True, timeout=1800)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or b"").decode("utf-8", "replace")[:400] or "ffmpeg 抽帧失败")
    fb = w * h
    data = r.stdout or b""
    n = len(data) // fb
    return [Image.frombytes("L", (w, h), data[i * fb:(i + 1) * fb]) for i in range(n)]


LUT = bytes(255 if v > FG_LEVEL else 0 for v in range(256))


def frame_stats(frame: Image.Image, ref: Image.Image) -> tuple:
    """返回 (前景占比, 前景质心x[0..1] 或 None, 前景像素数)。全部走 PIL 的 C 层。"""
    mask = ImageChops.difference(frame, ref).point(LUT)
    hist = mask.histogram()
    fg = hist[255] if len(hist) > 255 else sum(hist[FG_LEVEL + 1:])
    total = frame.size[0] * frame.size[1]
    ratio = fg / float(total) if total else 0.0
    if fg < MIN_FG_PIXELS:
        return ratio, None, fg
    # 竖向压成 1 像素高：每列取平均，得到「每一列有多少前景」，再算加权质心
    cols = list(mask.resize((frame.size[0], 1), Image.BOX).tobytes())
    s = sum(cols)
    if not s:
        return ratio, None, fg
    cx = sum(i * c for i, c in enumerate(cols)) / float(s)
    return ratio, cx / float(frame.size[0]), fg


def mean_abs_diff(a: Image.Image, b: Image.Image) -> float:
    """两张同尺寸灰度图的平均绝对差。用直方图算，别逐像素。"""
    hist = ImageChops.difference(a, b).histogram()
    n = sum(hist) or 1
    return sum(i * c for i, c in enumerate(hist)) / float(n)


def camera_motion(frames: list) -> dict:
    """判定「机位本身动没动」——所有走位结论的前提。

    为什么必须先判：整套算法默认「背景不动，动的只有人」。三脚架固定机位成立，
    手持 / 推拉 / 变焦 / 摇镜都不成立——那时整帧都在变，脚本会把镜头位移读成
    「有人一直在画面里横穿」，给出看起来很像样、其实全错的切点。

    判据只用相邻帧全帧平均差（跟空镜基准无关，基准选错也污染不到它）：
      p50 低 → 绝大多数帧只差压缩噪声，机位稳
      p50 高 → 每一帧都在动，镜头在走
      p50 居中但抖动大 → 手持微晃，不是匀速推轨
    切镜（多机位）不会干扰：切点只有几帧、占比不到 2%，影响不到中位数。
    """
    n = len(frames)
    if n < 3:
        return {"verdict": "unknown", "p50": None, "p90": None, "cv": None,
                "moving_ratio": None, "note": "帧数太少，判不出机位"}
    ds = [mean_abs_diff(frames[i - 1], frames[i]) for i in range(1, n)]
    s = sorted(ds)
    m = len(s)
    p50 = s[m // 2]
    p90 = s[min(m - 1, int(m * 0.90))]
    mean = sum(ds) / m
    var = sum((d - mean) ** 2 for d in ds) / m
    cv = (var ** 0.5 / mean) if mean > 1e-6 else 0.0
    moving_ratio = sum(1 for d in ds if d > CAM_STATIC_P50) / float(m)
    if p50 <= CAM_STATIC_P50:
        verdict, note = "static", "机位稳（相邻帧差分中位数 %.1f）" % p50
    elif p50 <= CAM_MOVING_P50:
        verdict = "shaky" if cv >= CAM_SHAKY_JITTER else "slow"
        note = ("手持微晃（中位数 %.1f，抖动 %.0f%%）：结论可用，切点建议人工过目"
                % (p50, cv * 100) if verdict == "shaky" else
                "镜头有缓慢移动（中位数 %.1f）：结论可用，切点建议人工过目" % p50)
    else:
        verdict, note = "moving", ("镜头本身在动（相邻帧差分中位数 %.1f，%.0f%% 的帧都在变）："
                                   "这套走位结论不成立" % (p50, moving_ratio * 100))
    return {"verdict": verdict, "p50": round(p50, 2), "p90": round(p90, 2),
            "cv": round(cv, 2), "moving_ratio": round(moving_ratio, 2), "note": note}


# ---------------------------------------------------------------- 基准帧

def pick_baseline(frames: list, sample_step: int = 10) -> dict:
    """挑出最像「无人背景」的一帧。

    做法：1 秒取 1 帧算两两距离；每帧取「最近的 30% 距离」的均值——
    空镜之间几乎一模一样（距离 ~1），而有人在的帧彼此差得远，
    所以得分最低的一帧必然是空镜。这样不依赖「开头一定是空镜」这种假设。
    """
    if not frames:
        return {"index": 0, "tightness": None, "candidates": []}
    idx = list(range(0, len(frames), max(1, sample_step)))
    m = len(idx)
    if m < 3:
        return {"index": idx[0] if idx else 0, "tightness": None, "candidates": []}
    k = max(3, int(m * 0.30))
    scores = []
    for i, a in enumerate(idx):
        ds = sorted(mean_abs_diff(frames[a], frames[b]) for b in idx)
        scores.append((sum(ds[:k]) / k, a))
    scores.sort()
    cands = [{"time": round(a / SAMPLE_FPS, 2), "tightness": round(s, 3)} for s, a in scores[:8]]
    return {"index": scores[0][1], "tightness": round(scores[0][0], 3), "candidates": cands}


def pick_dispersion(frames: list, sample_step: int = 10) -> dict:
    """挑「与全片差异最大」的一帧，仅在基准可信度不足时备用。

    用途收窄过（v2.24）：**不要**用它的 max_ratio 去和正常基准比高低。基准选到有人时，
    空镜帧反而差得更多、ratio 更大，于是「谁高信谁」会把错的基准选上来——真实片实测
    就是这么把一张空桌换成医生站定帧、整片判成「没有走位」的。
    现在只有 pick_baseline 的 tightness 偏大时才调用它，且换不换由「能否分出说词段」定。
    """
    idx = list(range(0, len(frames), max(1, sample_step)))
    if len(idx) < 3:
        return {"index": idx[0] if idx else 0, "spread": None}
    best, best_v = idx[0], -1.0
    for a in idx:
        v = sum(mean_abs_diff(frames[a], frames[b]) for b in idx) / len(idx)
        if v > best_v:
            best, best_v = a, v
    return {"index": best, "spread": round(best_v, 3)}


# ---------------------------------------------------------------- 分段

def tidy(flags: list, close: int, drop: int) -> list:
    """补小洞、去毛刺。都是原地改的短区间，帧数小，线性扫。"""
    a = list(flags)
    i = 0
    while i < len(a):
        if a[i]:
            i += 1
            continue
        j = i
        while j < len(a) and not a[j]:
            j += 1
        if i > 0 and j < len(a) and (j - i) <= close:
            for t in range(i, j):
                a[t] = True
        i = j
    i = 0
    while i < len(a):
        if not a[i]:
            i += 1
            continue
        j = i
        while j < len(a) and a[j]:
            j += 1
        if (j - i) <= drop:
            for t in range(i, j):
                a[t] = False
        i = j
    return a


def runs_of(flags: list, want: bool) -> list:
    out, i = [], 0
    while i < len(flags):
        if flags[i] == want:
            j = i
            while j < len(flags) and flags[j] == want:
                j += 1
            out.append((i, j - 1))
            i = j
        else:
            i += 1
    return out


def longest_plateau(xs: list, tol: float) -> tuple:
    """找质心最稳定的连续区间（说词时人是站着的）。

    单调队列求「最大值-最小值 <= tol」的最长区间，O(n)。
    质心为 None 的帧（前景像素太少，算不出质心）跳过，但要保留原始下标，
    因为调用方要用下标换算回时间。
    """
    seq = [(i, x) for i, x in enumerate(xs) if x is not None]
    if not seq:
        return (0, -1)
    dq_max, dq_min = deque(), deque()
    best = (seq[0][0], seq[0][0] - 1)   # 初始为空区间
    lo = 0
    for hi, (_, v) in enumerate(seq):
        while dq_max and seq[dq_max[-1]][1] <= v:
            dq_max.pop()
        dq_max.append(hi)
        while dq_min and seq[dq_min[-1]][1] >= v:
            dq_min.pop()
        dq_min.append(hi)
        while seq[dq_max[0]][1] - seq[dq_min[0]][1] > tol:
            lo += 1
            while dq_max and dq_max[0] < lo:
                dq_max.popleft()
            while dq_min and dq_min[0] < lo:
                dq_min.popleft()
        if (seq[hi][0] - seq[lo][0]) > (best[1] - best[0]):
            best = (seq[lo][0], seq[hi][0])
    return best


# ---------------------------------------------------------------- 主分析

def analyze(frames: list, fps: float, baseline: dict, opts, cam: dict = None) -> dict:
    ref = frames[baseline["index"]]
    stats = [frame_stats(f, ref) for f in frames]
    ratios = [s[0] for s in stats]
    cxs = [s[1] for s in stats]
    n = len(frames)

    flags = tidy([r > PRESENT_RATIO for r in ratios], CLOSE_GAP_FRAMES, DROP_BLIP_FRAMES)
    present_runs = runs_of(flags, True)
    empty_runs = runs_of(flags, False)

    units, passes = [], []
    no = 0
    for a, b in present_runs:
        dur = (b - a + 1) / fps
        xs = cxs[a:b + 1]
        valid = [x for x in xs if x is not None]
        if not valid:
            continue
        lo, hi = longest_plateau(xs, X_TOL)
        dwell = (hi - lo + 1) / fps if hi >= lo else 0.0
        # 站定区间前后的质心走向，用来判定入画/出画方向
        x_in = next((x for x in xs if x is not None), None)
        x_dwell = next((x for x in xs[lo:hi + 1] if x is not None), None)
        x_out = next((x for x in reversed(xs) if x is not None), None)
        if x_in is not None and x_dwell is not None:
            dir_in = "right" if (x_in > x_dwell + 0.08) else ("left" if x_in < x_dwell - 0.08 else None)
        else:
            dir_in = None
        if x_out is not None and x_dwell is not None:
            dir_out = "left" if (x_out < x_dwell - 0.08) else ("right" if x_out > x_dwell + 0.08 else None)
        else:
            dir_out = None
        item = {
            "in_start": round(a / fps, 2),
            "in_end": round(b / fps, 2),
            "seconds": round(dur, 2),
            "dwell_start": round((a + lo) / fps, 2),
            "dwell_end": round((a + hi) / fps, 2),
            "dwell_seconds": round(dwell, 2),
            "dir_in": dir_in,
            "dir_out": dir_out,
        }
        if dwell >= MIN_DWELL:
            no += 1
            item["no"] = no
            item["kind"] = "talk"
            units.append(item)
        else:
            item["kind"] = "pass"
            passes.append(item)

    # 每个说词单元的可用空镜与建议切点
    windows = [{"from": round(a / fps, 2), "to": round(b / fps, 2),
                "seconds": round((b - a + 1) / fps, 2)} for a, b in empty_runs]
    for u in units:
        a = int(round(u["in_start"] * fps))
        b = int(round(u["in_end"] * fps))
        before = [w for w in windows if w["to"] <= u["in_start"] + 0.01]
        after = [w for w in windows if w["from"] >= u["in_end"] - 0.01]
        wb = before[-1] if before else None
        wa = after[0] if after else None
        clip_in = round(max(wb["from"] if wb else 0.0, u["in_start"] - opts.lead), 2)
        clip_out = round(min(wa["to"] if wa else u["in_end"] + opts.tail, u["in_end"] + opts.tail), 2)
        u["clip_in"] = clip_in
        u["clip_out"] = clip_out
        u["clip_seconds"] = round(clip_out - clip_in, 2)
        u["empty_before"] = wb
        u["empty_after"] = wa
        # 刀口两侧都得是空镜，否则再怎么剪都会跳
        u["cut_safe"] = bool(wb and wb["seconds"] >= MIN_EMPTY and wa and wa["seconds"] >= MIN_EMPTY)

    empty_seconds = sum((b - a + 1) / fps for a, b in empty_runs)
    dirs = [u["dir_in"] for u in units if u["dir_in"]]
    exit_dirs = [u["dir_out"] for u in units if u["dir_out"]]
    consistent = len(set(dirs)) <= 1 if dirs else None

    return {
        "ratios": ratios,
        "units": units,
        "passes": passes,
        "empty_windows": windows,
        "empty_seconds": round(empty_seconds, 1),
        "empty_ratio": round(empty_seconds / (n / fps), 3) if n else 0.0,
        "dirs": sorted(set(dirs)),
        "exit_dirs": sorted(set(exit_dirs)),
        "direction_consistent": consistent,
        "max_ratio": round(max(ratios), 3) if ratios else 0.0,
        "frames": n,
        "cam": cam if cam is not None else camera_motion(frames),
    }


def scene_fingerprint(ffmpeg, video: Path, at: float, size) -> dict:
    """取基准时刻的彩色缩略图，算亮度/色彩指纹，用于判断多条走位能不能拼。"""
    w, h = size
    cmd = [ffmpeg, "-v", "error", "-nostdin", "-ss", f"{max(at, 0):.3f}", "-i", str(video),
           "-frames:v", "1", "-vf", f"scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=120)
        if r.returncode != 0 or len(r.stdout) < w * h * 3:
            return {}
        data = r.stdout[:w * h * 3]
        px = list(zip(data[0::3], data[1::3], data[2::3]))
        n = len(px) or 1
        rgb = [round(sum(p[i] for p in px) / n, 1) for i in range(3)]
        luma = round(0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2], 1)
        spread = round(max(p[0] for p in px) - min(p[0] for p in px), 1)
        return {"rgb": rgb, "luma": luma, "r_spread": spread}
    except (OSError, subprocess.SubprocessError):
        return {}


# ---------------------------------------------------------------- 报告

def decide_walkin(units: list, empty_ratio: float, max_ratio: float = 1.0,
                  cam: dict = None) -> tuple:
    """判定这条素材算不算「走位素材」。

    返回 (状态, 结论文字)，状态五种：
      walkin   = 有走位，可以按刀口剪
      none     = 有明显走动但医生没离开画面，按常规坐姿口播处理
      flat     = 整片几乎没有前景变化：医生从头到尾都在画面里（正常结论）
      broken   = 有空镜却找不到站定段 —— 多半是空镜基准选错，必须人工确认
      unstable = 镜头本身在动（手持/推拉/变焦），算法前提不成立

    为什么要 flat 看 max_ratio：坐姿口播里医生一直在画面内，所有帧互相只差手脚的小动作，
    前景占比始终很低；而基准误选到有人的画面时，「空镜」会被当成有人，对比度反而很大。
    两者空镜占比都高，只能靠对比度分开。

    为什么 unstable 排在最前：机位在动时，上面这套「背景不动、只有人在动」的前提没了，
    这时候硬给结论比不给更糟——会被当成可信结果直接落刀。
    """
    v = (cam or {}).get("verdict")
    if v == "moving":
        if len(units) >= 2 and empty_ratio >= 0.10:
            return "walkin", "说词段 %d 段，但镜头在动，切点必须人工确认" % len(units)
        # 手持跟拍、边走边说（医院走廊那种 vlog 口播）：画面一直在动、几乎没有空镜。
        # 这不是「走位分析失败」，是**另一种拍法**，用户 2026-11-26 明确要求分成两种：
        #   ① 固定机位走进走出 → 刀口必须落空镜（walkin）
        #   ② 手持跟拍边走边说 → 画面一直在动，切点不需要落空镜，走常规气口剪
        # 归成 walking_talk 之后，上层按常规口播处理，不会再把「镜头在动」当报错。
        return "walking_talk", ("手持跟拍（%.0f%% 的帧在变、空镜仅 %.0f%%）："
                                "属于「边走边说」，走常规气口剪，不用空镜切点"
                                % ((cam or {}).get("moving_ratio", 0) * 100, empty_ratio * 100))
    if max_ratio < 0.10 and empty_ratio >= 0.70:
        return "flat", "整片几乎没有前景变化（最大前景占比 %.0f%%）：医生全程在画面里" % (
            max_ratio * 100)
    if empty_ratio < 0.05:
        return "none", "医生全程在画面内（空镜占 %.0f%%），没有走位" % (empty_ratio * 100)
    if len(units) < 2:
        return "broken", "有空镜（占 %.0f%%）但找不到站定说词段：%d 段" % (empty_ratio * 100, len(units))
    return "walkin", "说词段 %d 段" % len(units)


def should_switch_baseline(baseline: dict, res: dict, alt_res: dict) -> tuple:
    """要不要把自动挑的空镜基准换成「差异最大帧」。返回 (换不换, 原因)。

    抽成函数是为了能被自测钉住——这段判据错过一次（方向反了），代价是整片误判成
    「没有走位」，而且结果显示得很正常，只有肉眼比对才知道错。

    三条：
      1. tightness 小 = 这一簇画面真的几乎不动 = 就是空镜 → 直接采纳，不给换。
         这是最硬的证据，比任何 ratio 都可靠。
      2. 换了分不出更多说词段 → 白换。
      3. 换了空镜占比离谱（几乎没有或几乎全片） → 说明换错了。
    """
    trust = baseline.get("tightness")
    if trust is not None and trust <= BASELINE_TRUST_TIGHTNESS:
        return False, "空镜帧簇够稳（tightness %.2f ≤ %.1f），直接采纳" % (
            trust, BASELINE_TRUST_TIGHTNESS)
    if len(alt_res.get("units") or []) <= len(res.get("units") or []):
        return False, "换过去分不出更多说词段（%d ≤ %d）" % (
            len(alt_res.get("units") or []), len(res.get("units") or []))
    er = alt_res.get("empty_ratio", 0.0)
    if not (0.05 <= er <= 0.90):
        return False, "换过去空镜占比不合理（%.0f%%）" % (er * 100)
    return True, "原基准不够稳（tightness %.2f），换差异最大帧后更能分出说词段" % (trust or 0)


def judge_confidence(cam: dict, baseline: dict, res: dict, units: list) -> tuple:
    """给这份结论标可信度，并列出打折的具体原因。

    为什么要有：脚本跑出来的数字看起来一样权威，但「三脚架固定机位 + 前后都有空镜」
    和「手持 + 基准是猜的 + 只有单侧空镜」不是一回事。下游要知道哪些能自动落刀、
    哪些必须人工看一眼——只给 ok/fail 是把判断责任推给人，等于没做。
    """
    limits = []
    v = (cam or {}).get("verdict")
    if v == "moving":
        limits.append("镜头本身在动：整套走位结论的前提不成立")
    elif v == "shaky":
        limits.append("手持微晃：切点位置可能有几帧误差")
    elif v == "slow":
        limits.append("镜头在缓慢移动：刀口两侧的背景会有位移")
    if baseline.get("switched"):
        limits.append("空镜基准是「差异最大帧」倒推的，没经过人工确认")
    if units and any(not u["cut_safe"] for u in units):
        limits.append("有段落的刀口一侧空镜不足 %.1fs" % MIN_EMPTY)
    if units and res.get("direction_consistent") is False:
        limits.append("入画方向不一致，拼起来会左右乱跳")
    if res.get("empty_ratio", 1.0) < 0.08:
        limits.append("可用空镜只占 %.0f%%，能拼的段数有限" % (res.get("empty_ratio", 0) * 100))

    hard = sum(1 for x in limits if x.startswith(("镜头本身", "空镜基准")))
    if hard or len(limits) >= 3:
        return "low", limits
    if limits:
        return "medium", limits
    return "high", limits


def cut_metrics(frames: list, fps: float, units: list) -> tuple:
    """量「刀口两侧两帧到底差多少」。

    这是「刀口看不看得见」的唯一依据：两段拼起来时，前一段的末帧与后一段的首帧
    会紧挨在一起；它们都是空镜，所以差异只剩压缩噪声。
    顺带给出整张矩阵，剪辑师挑非相邻段组合时也能查。
    """
    if len(units) < 2:
        return [], []
    last = len(frames) - 1

    def at(sec):
        return frames[max(0, min(last, int(round(sec * fps))))]

    idx_out = [at(u["clip_out"]) for u in units]
    idx_in = [at(u["clip_in"]) for u in units]
    matrix = [[round(mean_abs_diff(idx_out[i], idx_in[j]), 2) for j in range(len(units))]
              for i in range(len(units))]
    pairs = []
    for i in range(len(units) - 1):
        d = matrix[i][i + 1]
        pairs.append({"from": units[i]["no"], "to": units[i + 1]["no"],
                      "at": [units[i]["clip_out"], units[i + 1]["clip_in"]],
                      "diff": d, "visible": d > CUT_VISIBLE_DIFF})
    return pairs, matrix


ROLE = {"talk": "说词段", "pass": "纯横穿（不用）"}
DIR_CN = {"right": "右侧", "left": "左侧", None: "已在画面内"}


def build_md(res: dict, video: Path, baseline: dict) -> str:
    s = res["summary"]
    L = []
    L.append("# 走位图谱（%s）" % VERSION)
    L.append("")
    L.append("- 原片：`%s`" % video)
    L.append("- 时长 %.2fs，分析帧率 %.1ffps，空镜基准 t=%.2fs"
             % (res["video"]["duration"] or 0, SAMPLE_FPS, baseline["time"]))
    cam = s.get("camera") or {}
    if cam:
        L.append("- 机位：%s" % (cam.get("note") or cam.get("verdict")))
    if s.get("confidence"):
        L.append("- 结论可信度：**%s**%s"
                 % ({"high": "高（可自动落刀）", "medium": "中（切点建议过一眼）",
                     "low": "低（必须人工确认）"}.get(s["confidence"], s["confidence"]),
                    ("；打折原因：" + "；".join(s.get("limits") or [])) if s.get("limits") else ""))
    L.append("")
    if not s["has_walkin"]:
        L.append("## 结论：没有检测到走位")
        L.append("")
        L.append(s["reason"])
        L.append("")
        L.append("按常规坐姿口播处理即可，不需要走位刀口。")
        return "\n".join(L) + "\n"

    L.append("## 结论")
    L.append("")
    L.append("- 说词段 **%d** 段，纯横穿 %d 段（横穿没有台词，不要当说词段用）"
             % (s["units"], s["passes"]))
    L.append("- 空镜共 %.1fs，占全片 %.0f%%——**刀口全部落在这些窗口里**"
             % (s["empty_seconds"], s["empty_ratio"] * 100))
    dirs, exits = s.get("entry_dirs") or [], s.get("exit_dirs") or []
    L.append("- 入画方向：%s；出画方向：%s%s"
             % ("、".join(DIR_CN.get(d, str(d)) for d in dirs) or "无法判定",
                "、".join(DIR_CN.get(d, str(d)) for d in exits) or "无法判定",
                "" if s.get("direction_consistent") else "。**方向不一致，拼接前必须人工确认**"))
    L.append("")
    L.append("## 说词段")
    L.append("")
    L.append("| # | 入画 | 站定说词 | 出画 | 说词时长 | 建议取段 | 刀口安全 |")
    L.append("|---|---|---|---|---|---|---|")
    for u in res["units"]:
        L.append("| %d | %.2f→%.2f | %.2f→%.2f | →%.2f | %.2fs | **%.2f → %.2f**（%.2fs） | %s |"
                 % (u["no"], u["in_start"], u["dwell_start"], u["dwell_start"], u["dwell_end"],
                    u["in_end"], u["dwell_seconds"],
                    u["clip_in"], u["clip_out"], u["clip_seconds"],
                    "✅" if u["cut_safe"] else "⚠️"))
    L.append("")
    cp = res.get("cut_pairs") or []
    if cp:
        L.append("## 刀口对账（拼起来到底跳不跳）")
        L.append("")
        L.append("两段接在一起时，前一段末帧和后一段首帧会紧挨着。两帧都是空镜，"
                 "所以差异只剩压缩噪声。实测：空镜对空镜 2–4，画面里有人 20–33，"
                 "阈值取 %.0f。" % CUT_VISIBLE_DIFF)
        L.append("")
        L.append("| 拼接 | 两侧时刻 | 平均差分 | 结论 |")
        L.append("|---|---|---|---|")
        for x in cp:
            L.append("| 第 %d → 第 %d 段 | %.2f ↔ %.2f | %.2f | %s |"
                     % (x["from"], x["to"], x["at"][0], x["at"][1], x["diff"],
                        "⚠️ 会看出来，改叠化" if x["visible"] else "✅ 看不见"))
        L.append("")
    L.append("## 怎么用")
    L.append("")
    L.append("1. **每一段都带完整的走进与走出**。入画和出画不是废片，是节奏；剪掉就变成「原地闪现」。")
    L.append("2. **取段的头尾都在空镜里**，所以段与段之间拼接时，前一段的末帧和后一段的首帧"
             "都是同一块背景，刀口看不见。这是这类素材唯一不跳的剪法。")
    L.append("3. **不要用纯横穿段**：它们只有走位没有台词，插进成片会变成没人说话的空白。")
    L.append("4. **转场用叠化，不要闪白**。闪白会把「换了位置」放大成「闪回」。")
    L.append("")
    if res.get("warnings"):
        L.append("## 要注意")
        L.append("")
        for w in res["warnings"]:
            L.append("- " + w)
        L.append("")
    L.append("## 空镜窗口（可落刀区）")
    L.append("")
    L.append("| 起 | 止 | 时长 |")
    L.append("|---|---|---|")
    for w in res["empty_windows"]:
        L.append("| %.2f | %.2f | %.2fs |" % (w["from"], w["to"], w["seconds"]))
    L.append("")
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- 入口

def main() -> int:
    ap = argparse.ArgumentParser(description="走位扫描 WALKIN_V1：量出空镜窗口与可用切点")
    ap.add_argument("--video", required=True, help="原片路径（未剪的口播素材）")
    ap.add_argument("--project", help="项目目录；结果落到 <项目>/输出/走位/")
    ap.add_argument("--out", help="直接指定输出目录（优先于 --project）")
    ap.add_argument("--fps", type=float, default=SAMPLE_FPS, help="分析帧率，默认 10")
    ap.add_argument("--baseline-at", type=float, default=None,
                    help="手动指定空镜基准时刻（秒）；不给就自动挑")
    ap.add_argument("--min-dwell", type=float, default=MIN_DWELL,
                    help="站定多久才算说词段，默认 1.2s")
    ap.add_argument("--lead", type=float, default=0.3, help="取段比入画提前多少秒，默认 0.3")
    ap.add_argument("--tail", type=float, default=0.2, help="取段比出画延后多少秒，默认 0.2")
    ap.add_argument("--list-empty", action="store_true", help="只打印空镜候选，供挑基准")
    ap.add_argument("--ignore-camera-motion", action="store_true",
                    help="机位在动也硬算（只用于已知是固定机位、但画面里有大面积动态背景时）")
    ap.add_argument("--dry-run", action="store_true", help="只输出结论，不写文件")
    args = ap.parse_args()

    video = Path(args.video)
    if not video.is_file():
        return emit({"ok": False, "error": "找不到原片：%s" % video,
                     "fix": "确认路径；含中文与空格的路径要用引号包住"}, 2)

    ffmpeg = find_ffmpeg("ffmpeg")
    ffprobe = find_ffmpeg("ffprobe")
    if not ffmpeg:
        return emit({"ok": False, "error": "找不到 ffmpeg",
                     "fix": "把 ffmpeg 放进 PATH，或设环境变量 FFMPEG_PATH 指向 ffmpeg.exe 所在目录",
                     "searched": "PATH、C:/ffmpeg/bin、D:/ffmpeg/bin、D:/work/AI剪辑/_bin、技能包 _bin"}, 2)

    meta = probe(ffprobe, video)
    size = thumb_size(meta.get("width") or 0, meta.get("height") or 0)
    fps = float(args.fps or SAMPLE_FPS)

    try:
        frames = extract_frames(ffmpeg, video, fps, size)
    except RuntimeError as e:
        return emit({"ok": False, "error": "抽帧失败：%s" % e,
                     "fix": "先用 ffmpeg -i 手动试一次，确认文件没坏"}, 2)
    if len(frames) < int(fps * 3):
        return emit({"ok": False, "error": "有效帧太少（%d 帧），无法分析" % len(frames),
                     "fix": "确认原片是不是只有几秒，或换用未剪的原始素材"}, 2)

    # 机位判定排在一切之前：它是「背景不动、只有人在动」这个前提的体检。
    # 只算一次，后面两轮交叉验证共用，省一遍全片直方图差分。
    cam = camera_motion(frames)
    if args.ignore_camera_motion and cam["verdict"] == "moving":
        cam["forced"] = True
        cam["verdict"] = "slow"
        cam["note"] += "（已按 --ignore-camera-motion 强制继续，结论自负）"

    baseline = pick_baseline(frames, sample_step=max(1, int(round(fps))))

    if args.baseline_at is not None:
        bi = int(round(args.baseline_at * fps))
        if not (0 <= bi < len(frames)):
            return emit({"ok": False, "error": "--baseline-at %.2f 超出片长" % args.baseline_at,
                         "fix": "用 --list-empty 看候选时刻"}, 2)
        baseline["index"] = bi
        baseline["time"] = round(bi / fps, 2)
        baseline["manual"] = True
    else:
        baseline["time"] = round(baseline["index"] / fps, 2)

    if args.list_empty:
        st = [frame_stats(f, frames[baseline["index"]]) for f in frames]
        flags = tidy([s[0] > PRESENT_RATIO for s in st], CLOSE_GAP_FRAMES, DROP_BLIP_FRAMES)
        wins = [{"from": round(a / fps, 2), "to": round(b / fps, 2),
                 "seconds": round((b - a + 1) / fps, 2)} for a, b in runs_of(flags, False)]
        wins = [w for w in wins if w["seconds"] >= 0.3]
        return emit({"ok": True, "mode": "list-empty",
                     "baseline_auto": baseline["time"],
                     "baseline_auto_tightness": baseline.get("tightness"),
                     "camera": cam,
                     "top_candidates": [(w["from"], w["to"], w["seconds"]) for w in wins[:20]],
                     "note": "挑一段最长的空镜，取中间时刻传给 --baseline-at"
                             + ("；注意镜头在动，这里的窗口本身也不可靠"
                                if cam["verdict"] == "moving" else "")}, 0)

    # 机位判定排在一切之前：它是「背景不动、只有人在动」这个前提的体检。
    # 只算一次，后面两轮交叉验证共用，省一遍全片直方图差分。
    res = analyze(frames, fps, baseline, args, cam)
    units = res["units"]

    # 基准交叉验证。这里原来有个方向搞反的 bug（v2.24 修，真实片实测暴露）：
    # 判据是「谁 max_ratio 大就信谁」，但基准选到**有人**的帧时，空镜帧与它差一整个人，
    # ratio 反而更大——于是正确基准（空桌空镜，tightness 0.52）被换成了医生站定的那一帧，
    # 整片被判成「空镜 0%、没有走位」。max_ratio 根本不是判断基准对错的指标。
    #
    # 正确的证据是 tightness：它是「该帧与最像它的那批帧的平均差」。
    # 空镜之间只差压缩噪声（实测 0.5–2），有人在的帧彼此差 10 以上。
    # tightness 很小 = 这一簇画面真的几乎不动 = 这就是空镜，直接采纳，不用换。
    # 只有 tightness 偏大（片子可能压根没有干净空镜）才值得换一帧重算。
    if args.baseline_at is None:
        alt = pick_dispersion(frames, sample_step=max(1, int(round(fps))))
        if alt["index"] != baseline["index"]:
            alt_res = analyze(frames, fps, alt, args, cam)
            take, why = should_switch_baseline(baseline, res, alt_res)
            if take:
                baseline = {"index": alt["index"], "time": round(alt["index"] / fps, 2),
                            "manual": False, "tightness": None, "switched": True,
                            "tightness_was": baseline.get("tightness"), "switch_reason": why}
                res = alt_res
                units = res["units"]

    warnings = []
    if cam["verdict"] in ("moving", "shaky"):
        warnings.append("%s；%s" % (cam["note"],
                                    "结论不可用，必须人工重看原片" if cam["verdict"] == "moving"
                                    else "切点请人工过目"))
    if baseline.get("switched"):
        warnings.append("自动挑的空镜帧簇不够稳（tightness %.2f > %.1f），已改用差异最大的帧 "
                        "t=%.2fs 重算；落刀前请看一眼 _空镜基准.png 确认画面里确实没人"
                        % (baseline.get("tightness_was") or 0, BASELINE_TRUST_TIGHTNESS,
                           baseline["time"]))
    if units and res["direction_consistent"] is False:
        warnings.append("入画方向不一致（%s）：拼在一起会左右乱跳，必须人工确认这几段是不是同一场景"
                        % "、".join(DIR_CN.get(d, str(d)) for d in res["dirs"]))
    tight = [u["no"] for u in units if not u["cut_safe"]]
    if tight:
        warnings.append("第 %s 段的刀口一侧空镜不足 %.1fs，落刀前请人工看一眼"
                        % ("、".join(map(str, tight)), MIN_EMPTY))
    if units and res["empty_ratio"] < 0.08:
        warnings.append("空镜只占 %.0f%%，可落刀的窗口很少，能拼的段数有限"
                        % (res["empty_ratio"] * 100))

    state, reason = decide_walkin(units, res["empty_ratio"], res["max_ratio"], cam)
    confidence, limits = judge_confidence(cam, baseline, res, units)
    has_walkin = state == "walkin" and confidence != "none"
    if not has_walkin:
        if state in ("broken", "unstable"):
            return emit({"ok": False, "error": reason,
                         "detail": {"units": len(units), "passes": len(res["passes"]),
                                    "camera": cam},
                         "fix": ("这条素材的机位在动，走位分析不成立：要么换用固定机位的原片，"
                                 "要么直接用原片按常规口播剪（不要按刀口拼）"
                                 if state == "unstable" else
                                 "可能全片都是快速横穿、或空镜基准选错；用 --list-empty 挑一段空镜，"
                                 "再 --baseline-at 指定后重跑")}, 2)
        summary = {"has_walkin": False, "state": state, "units": len(units),
                   "passes": len(res["passes"]), "reason": reason,
                   "camera": cam, "confidence": confidence, "limits": limits}
        payload = {"ok": True, "version": VERSION, "video": {
            "path": str(video), "duration": meta.get("duration"),
            "width": meta.get("width"), "height": meta.get("height"), "fps": meta.get("fps")},
            "summary": summary,
            "note": ("手持跟拍、边走边说：走常规气口剪，不用空镜切点。"
                     "这是**另一种拍法**，不是走位分析失败。" if state == "walking_talk" else
                     "按常规坐姿口播处理，不需要走位刀口。" if state in ("none", "flat") else
                     "全片几乎没有前景变化，脚本无法证明「有没有空镜」。"
                     "如果这条确实是走位素材，请用 --list-empty 挑一段确认无人的画面，"
                     "再用 --baseline-at 指定后重跑；如果本来就是坐姿口播，这个结论就是对的")}
        if not args.dry_run:
            outdir = Path(args.out) if args.out else (Path(args.project) / "输出" / "走位" if args.project else None)
            if outdir:
                outdir.mkdir(parents=True, exist_ok=True)
                (outdir / "走位图谱.json").write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                (outdir / "走位图谱.md").write_text(
                    build_md({"video": payload["video"], "summary": summary,
                              "empty_seconds": 0, "empty_ratio": res["empty_ratio"],
                              "dirs": [], "exit_dirs": [], "direction_consistent": None,
                              "units": [], "passes": [], "empty_windows": []},
                             video, baseline), encoding="utf-8")
                payload["written"] = str(outdir)
        return emit(payload, 0)

    cut_pairs, cut_matrix = cut_metrics(frames, fps, units)
    bad_pairs = [p for p in cut_pairs if p["visible"]]
    if bad_pairs:
        warnings.append(
            "第 %s 处刀口两侧差 %.1f（阈值 %.0f），接起来会有可见跳变：建议改用叠化、或换一组取段"
            % ("、".join("%d→%d" % (p["from"], p["to"]) for p in bad_pairs),
               max(p["diff"] for p in bad_pairs), CUT_VISIBLE_DIFF))

    fp = scene_fingerprint(ffmpeg, video, baseline["time"], size)
    summary = {
        "has_walkin": True,
        "state": "walkin",
        "units": len(units),
        "passes": len(res["passes"]),
        "empty_seconds": res["empty_seconds"],
        "empty_ratio": res["empty_ratio"],
        "entry_dirs": res["dirs"],
        "exit_dirs": res["exit_dirs"],
        "direction_consistent": res["direction_consistent"],
        "talk_total_seconds": round(sum(u["dwell_seconds"] for u in units), 1),
        "camera": cam,
        "confidence": confidence,
        "limits": limits,
        "auto_cuttable": confidence == "high",
    }
    payload = {
        "ok": True,
        "version": VERSION,
        "video": {"path": str(video), "duration": meta.get("duration"),
                  "width": meta.get("width"), "height": meta.get("height"), "fps": meta.get("fps")},
        "analysis": {"sample_fps": fps, "thumb": "%dx%d" % size, "frames": len(frames),
                     "ffmpeg": ffmpeg},
        "baseline": {"time": baseline["time"], "tightness": baseline.get("tightness"),
                     "manual": bool(baseline.get("manual"))},
        "scene": fp,
        "summary": summary,
        "units": units,
        "passes": res["passes"],
        "empty_windows": res["empty_windows"],
        "cut_pairs": cut_pairs,
        "boundary_diff_matrix": cut_matrix,
        "warnings": warnings,
    }

    if not args.dry_run:
        outdir = Path(args.out) if args.out else (Path(args.project) / "输出" / "走位" if args.project else None)
        if outdir is None:
            return emit(dict(payload, error="没给 --project 或 --out，不知道往哪写",
                             fix="加 --project <项目目录> 或 --out <目录>，或加 --dry-run 只看结论"), 2)
        outdir.mkdir(parents=True, exist_ok=True)
        (outdir / "走位图谱.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        (outdir / "走位图谱.md").write_text(build_md(payload, video, baseline), encoding="utf-8")
        # 留一张基准帧，人工能一眼确认「这张确实没人」
        try:
            cmd = [ffmpeg, "-v", "error", "-nostdin", "-ss", f"{baseline['time']:.3f}",
                   "-i", str(video), "-frames:v", "1", "-vf", "scale=320:-2",
                   "-y", str(outdir / "_空镜基准.png")]
            subprocess.run(cmd, capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            pass
        payload["written"] = str(outdir)

    return emit(payload, 0)


if __name__ == "__main__":
    sys.exit(main())
