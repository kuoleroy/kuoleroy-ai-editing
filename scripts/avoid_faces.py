#!/usr/bin/env python3
"""AVOID_FACES_V1 —— 贴纸落点避让人脸。

背景：贴纸坐标原来是一条固定规则（左右交替 + transform_y 0.46/0.55），
对着真人素材就必然出事——竖屏人物视频里脸通常就在画面上中部，
正好是贴纸默认落点。结果就是「贴纸糊在人脸上」，观感直接掉档。

做法不是猜，是**看画面**：
  1. 在每个贴纸的显示窗口里抽 2–3 帧（YuNet 正面人脸检测，CPU 20ms/帧）；
  2. 检出的人脸框向外扩 1.32 倍（盖住发际线、下巴、耳朵）；
  3. 在候选锚点里挑一个「不碰脸、不碰顶标题、不碰字幕、不压别的贴纸」的位置，
     挑不出来就缩小贴纸再试，还不行就**宁可不放**（压脸比少一个贴纸严重得多）。

坐标系：内部一律用归一化画面坐标（左上原点，x/y ∈ [0,1]）。
剪映 transform 的换算（pyJianYingDraft 定义，单位为半个画布宽/高）：
    transform_x = (nx - 0.5) * 2
    transform_y = (0.5 - ny) * 2      # 剪映 y 轴向上为正

用法（独立跑）：
    python scripts/avoid_faces.py --video 原片.mp4 --stickers 贴纸.json \\
        -o 贴纸_避让后.json --report 避让报告.txt

构建器内集成：`build_full_draft.py --avoid-faces auto`（默认）会自动调用。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SEC = 1_000_000
HERE = Path(__file__).resolve().parent
SKILL_DIR = HERE.parent
MODEL = SKILL_DIR / "assets" / "models" / "face_detection_yunet_2023mar.onnx"
def _cache_path() -> Path:
    """人脸检测缓存。`JY_LOCAL_DIR` 可覆盖（自测/多机复用时指到临时目录）。"""
    env = os.environ.get("JY_LOCAL_DIR")
    base = Path(env).expanduser() if env else (SKILL_DIR / "assets" / "_local")
    return base / "face_cache.json"

# 人脸框外扩倍数：只框住五官不够，额头/下巴/耳朵也得算进「人」
FACE_PAD = 1.32
# 检测阈值
CONF = 0.70
# 最小人脸宽度（占画面宽比例）：小于这个的多半是手、图案、屏幕里的小图
MIN_FACE_W = 0.055

# 贴纸可落的安全区（归一化）：上方留顶标题，下方留字幕两行
SAFE_X0, SAFE_X1 = 0.10, 0.90
# 贴纸允许落位的纵向安全带（归一化，0=顶部 1=底部）。
# 上沿从 0.085 抬到 0.22：竖屏口播人脸基本占 0.10–0.45，原来整段都在安全区里，
# 网格扫描就在脸上找位置，「挪开了」其实没挪出脸。抬到 0.22 后，
# 上半张脸不再参与候选，贴纸只能落在脸下/脸侧。
SAFE_Y0, SAFE_Y1 = 0.22, 0.700
# 贴纸与任何禁区之间再留一点呼吸
GAP = 0.012
# 最近一次实际用到的检测后端：yunet（opencv+模型）/ skin（纯 Pillow 肤色）/ none
LAST_ENGINE = "none"


# ---------------------------------------------------------------- 坐标换算
def tx_to_nx(tx: float) -> float:
    return 0.5 + float(tx) / 2.0


def ty_to_ny(ty: float) -> float:
    return 0.5 - float(ty) / 2.0


def nx_to_tx(nx: float) -> float:
    return round((float(nx) - 0.5) * 2.0, 4)


def ny_to_ty(ny: float) -> float:
    return round((0.5 - float(ny)) * 2.0, 4)


def sticker_half_extent(scale: float) -> float:
    """贴纸占位半宽（归一化）。

    原生贴纸的素材原始尺寸不可知（剪映按自己的规则归一化），
    所以这里用「经验占位」：0.55 * scale，且不小于 0.06。
    scale 0.16 → 0.088（1080 画布上约 190px 见方），比实际显示偏大一点，
    宁可少给位置，也不要让贴纸边缘蹭到脸。
    """
    return max(0.060, 0.55 * float(scale or 0.16))


# ---------------------------------------------------------------- 人脸检测
def _load_model():
    import cv2
    if not MODEL.is_file():
        return None
    try:
        return cv2.FaceDetectorYN_create(str(MODEL), "", (320, 320), CONF, 0.3, 5000)
    except Exception:  # noqa: BLE001 - 模型/opencv 版本不匹配时降级，不阻断构建
        return None


def _probe_size(video: Path):
    try:
        import fflocate
        exe = fflocate.find("ffprobe")
        out = subprocess.run(
            [exe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0", str(video)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20)
        w, h = out.stdout.strip().split(",")[:2]
        return int(w), int(h)
    except Exception:  # noqa: BLE001
        return 0, 0


def _boxes_from_frame(cv2, model, img, W, H):
    """一张图 → 归一化人脸框 [(cx, cy, hw, hh)]，已过滤小误检。"""
    import numpy as np  # noqa: F401 - cv2 依赖
    model.setInputSize((W, H))
    _, faces = model.detect(img)
    if faces is None or len(faces) == 0:
        return []
    cand = []
    for f in faces:
        x, y, w, h = (float(v) for v in f[:4])
        score = float(f[-1])
        if score < CONF or w <= 0 or h <= 0:
            continue
        rw = w / W
        if rw < MIN_FACE_W:
            continue
        ratio = h / w
        if not (0.68 <= ratio <= 2.4):     # 太扁/太瘦都不是正脸
            continue
        cand.append((rw, score, x, y, w, h))
    if not cand:
        return []
    # 同一张脸可能被重复检出：按横向距离去重，保留分高的
    cand.sort(key=lambda t: (-t[0] * t[1]))
    kept = []
    for rw, score, x, y, w, h in cand:
        cx, cy = x + w / 2, y + h / 2
        dup = False
        for _, kx, ky, kw, kh in kept:
            if abs(cx - kx) < 0.55 * max(w, kw) and abs(cy - ky) < 0.55 * max(h, kh):
                dup = True
                break
        if not dup:
            kept.append((score, cx, cy, w, h))
    out = []
    for score, cx, cy, w, h in kept:
        hw = (w / W) * FACE_PAD / 2.0
        hh = (h / H) * FACE_PAD / 2.0
        out.append((cx / W, cy / H, hw, hh))
    return out


def _frames_cv2(video: Path, times, W, H):
    """按时间点取帧（cv2 自带解码，无进程开销）。失败返回 None。"""
    import cv2
    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        return None
    got = {}
    try:
        for t in times:
            cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, float(t)) * 1000.0)
            ok, img = cap.read()
            if not ok or img is None:
                continue
            ih, iw = img.shape[:2]
            if iw != W or ih != H:
                img = cv2.resize(img, (W, H))
            got[round(float(t), 2)] = img
    finally:
        cap.release()
    return got


def _frames_ffmpeg(video: Path, times, W, H):
    """cv2 解不开（HEVC/怪封装）时兜底：ffmpeg 抽帧到临时目录。"""
    try:
        import cv2
        import fflocate
        exe = fflocate.find("ffmpeg")
    except Exception:  # noqa: BLE001
        return {}
    got = {}
    with tempfile.TemporaryDirectory(prefix="face_") as td:
        for i, t in enumerate(times):
            p = Path(td) / f"{i}.png"
            try:
                subprocess.run([exe, "-hide_banner", "-loglevel", "error", "-y",
                                "-ss", f"{max(0.0, float(t)):.3f}", "-i", str(video),
                                "-frames:v", "1", str(p)],
                               capture_output=True, timeout=40)
            except Exception:  # noqa: BLE001
                continue
            if p.is_file():
                img = cv2.imread(str(p))
                if img is not None:
                    ih, iw = img.shape[:2]
                    if iw != W or ih != H:
                        img = cv2.resize(img, (W, H))
                    got[round(float(t), 2)] = img
    return got


def _frames_pil(video: Path, times):
    """没有 opencv 时用 ffmpeg + Pillow 抽帧（同事机器多数没装 opencv）。"""
    try:
        from PIL import Image
        import fflocate
        exe = fflocate.find("ffmpeg")
    except Exception:  # noqa: BLE001
        return {}
    got = {}
    with tempfile.TemporaryDirectory(prefix="face_") as td:
        for i, t in enumerate(times):
            p = Path(td) / f"{i}.png"
            try:
                subprocess.run([exe, "-hide_banner", "-loglevel", "error", "-y",
                                "-ss", f"{max(0.0, float(t)):.3f}", "-i", str(video),
                                "-frames:v", "1", "-vf", "scale=540:-2", str(p)],
                               capture_output=True, timeout=40)
            except Exception:  # noqa: BLE001
                continue
            if p.is_file():
                try:
                    got[round(float(t), 2)] = Image.open(p).convert("RGB")
                except Exception:  # noqa: BLE001
                    continue
    return got


def _boxes_skin(img) -> list:
    """纯 Pillow 兜底：复发封面那套肤色连通域（make_cover._skin_mask_small）。

    精度不如 YuNet，但**零新增依赖**——同事是双击跑脚本的，多装一个 60MB 的
    opencv wheel 就会有人装不上，而「装不上 → 静默不检测 → 贴纸照样糊脸」
    比精度低危险得多。这里刻意放开封面的面积上限：特写大脸（占画面 30%）正是
    最该避开的情况，封面那套判据会把它当「白大褂」拒掉。
    """
    try:
        import make_cover as mc
    except Exception:  # noqa: BLE001
        return []
    try:
        mask, (w, h) = mc._skin_mask_small(img, width=160)
        blobs = mc._blobs(mask, w, h, max(30, int(w * h * 0.006)))
    except Exception:  # noqa: BLE001
        return []
    total, cand = w * h, []
    for n, x0, y0, x1, y1 in blobs:
        area = n / total
        bw, bh = x1 - x0 + 1, y1 - y0 + 1
        if area < 0.015 or bw <= 0 or bh <= 0:
            continue
        if not (0.35 <= bw / bh <= 2.2):      # 手是横条、桌面是长条
            continue
        cx, cy = (x0 + x1) / 2.0 / w, (y0 + y1) / 2.0 / h
        if not (0.08 <= cx <= 0.92):
            continue
        if cy > 0.66:                          # 脸不会跑到画面下部（那儿多半是手/衣服）
            continue
        cand.append((area, cx, cy, bw / w / 2.0 * FACE_PAD, bh / h / 2.0 * FACE_PAD))
    cand.sort(key=lambda x: -x[0])
    if not cand:
        return []
    # 只把**最大**的那一块当人：肤色兜底分不清脸和手/暖色衣服，一次收多个块
    # 会把整片画面判成禁区，贴纸全丢——那比漏一两个更伤。
    area, cx, cy, hw, hh = cand[0]
    if area > 0.30:
        # 脸、手、毛衣连成一整片时，取这块的上半部分：脸一定在块的上缘。
        top = cy - hh
        cy, hh = top + hh * 0.55, hh * 0.55
    return [(cx, cy, hw, hh)]


def _cache_load() -> dict:
    try:
        return json.loads(_cache_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _cache_save(d: dict) -> None:
    try:
        _cache_path().parent.mkdir(parents=True, exist_ok=True)
        _cache_path().write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001 - 缓存写不进去不影响结果
        pass


def detect_at(video, times, use_cache: bool = True) -> dict:
    """返回 {秒: [(cx, cy, hw, hh), ...]}，同一部片多轮构建复用缓存。"""
    video = Path(video)
    if not video.is_file():
        return {}
    times = sorted({round(float(t), 2) for t in times if t is not None})
    if not times:
        return {}
    W, H = _probe_size(video)
    if not (W and H):
        return {}

    # 先定后端再查缓存：两种后端的精度差很远，缓存必须按引擎分开存，
    # 否则「先跑了没有 opencv 的机器，后来装上 opencv」还会读到低保真结果。
    model = _load_model()
    engine = "yunet" if model is not None else "skin"
    key0 = (f"{video.resolve().as_posix()}|{int(video.stat().st_mtime)}"
            f"|{W}x{H}|{engine}")
    cache = _cache_load() if use_cache else {}
    result, todo = {}, []
    for t in times:
        k = f"{key0}|{t}"
        if use_cache and k in cache:
            result[t] = [tuple(b) for b in cache[k]]
        else:
            todo.append(t)
    global LAST_ENGINE
    if not todo:
        LAST_ENGINE = engine
        return result

    if model is not None:
        import cv2
        frames = _frames_cv2(video, todo, W, H)
        if not frames or len(frames) < max(1, len(todo) // 3):
            frames = _frames_ffmpeg(video, todo, W, H) or frames or {}
        boxes_fn = lambda im: _boxes_from_frame(cv2, model, im, W, H)  # noqa: E731
    else:
        frames = _frames_pil(video, todo)
        boxes_fn = _boxes_skin
    LAST_ENGINE = engine if frames else "none"
    if not frames:
        return result

    for t, img in frames.items():
        boxes = boxes_fn(img)
        result[round(float(t), 2)] = boxes
        if use_cache:
            cache[f"{key0}|{round(float(t), 2)}"] = [list(b) for b in boxes]
    for t in todo:                      # 取不到的帧按「无人脸」处理，不阻断
        result.setdefault(t, [])
    if use_cache:
        _cache_save(cache)
    return result


# ---------------------------------------------------------------- 落点求解
def _hit(nx, ny, r, box, rh=None) -> bool:
    cx, cy, hw, hh = box
    rh = r if rh is None else rh
    return (abs(nx - cx) < hw + r + GAP) and (abs(ny - cy) < hh + rh + GAP)


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _candidates(anchor_nx, anchor_ny, r, rh, step: float = 0.02):
    """在安全区里扫一张细网格，外加原位置本身。

    以前用固定锚点列表（左右上下各几档），遇到「人脸占掉大半个画面、只剩左侧一条
    窄缝」的真人特写就会漏掉那条缝，误判成「无处可放」而白丢一个贴纸。
    网格扫描步长 2%，最窄也能找到约 3 个候选点，30ms 量级，不值得为省这点时间漏位置。
    """
    out, seen = [], set()

    def add(nx, ny):
        nx = _clamp(nx, SAFE_X0 + r, SAFE_X1 - r)
        ny = _clamp(ny, SAFE_Y0 + rh, SAFE_Y1 - rh)
        k = (round(nx, 4), round(ny, 4))
        if k not in seen:
            seen.add(k)
            out.append((nx, ny))

    add(anchor_nx, anchor_ny)           # 原位置排第一，安全就原地不动
    x0, x1 = SAFE_X0 + r, SAFE_X1 - r
    y0, y1 = SAFE_Y0 + rh, SAFE_Y1 - rh
    if x1 > x0 and y1 > y0:
        nxp = max(1, int(round((x1 - x0) / step)))
        nyp = max(1, int(round((y1 - y0) / step)))
        for i in range(nxp + 1):
            nx = x0 + (x1 - x0) * i / nxp
            for j in range(nyp + 1):
                add(nx, y0 + (y1 - y0) * j / nyp)
    return out


def _score(nx, ny, r, rh, faces, blocks, anchor):
    """越小越好。>= 100 表示压脸（不可接受）。"""
    pen = 0.0
    for b in faces:
        if _hit(nx, ny, r, b, rh):
            cx, cy, hw, hh = b
            overlap = min(hw + r + GAP - abs(nx - cx), hh + rh + GAP - abs(ny - cy))
            pen += 100.0 + max(0.0, overlap) * 900
    for b in blocks:
        if _hit(nx, ny, r, b, rh):
            pen += 12.0
    # 轻微偏好：留在原侧、贴近原高度、靠边（人物多在中间）
    ax, ay = anchor
    pen += abs(nx - ax) * 5.0 + abs(ny - ay) * 3.0
    pen += max(0.0, 0.42 - abs(nx - 0.5)) * 0.0
    return pen


def _farthest(nx0, ny0, r, faces) -> tuple:
    """安全区里离所有人脸/禁区最远的点（没有可用空位时的最后退路）。"""
    best, bd = (nx0, ny0), -1e9
    for nx, ny in _candidates(nx0, ny0, r, r, step=0.03):
        d = min([max(abs(nx - b[0]) - b[2], abs(ny - b[1]) - b[3]) for b in faces] or [1.0])
        if d > bd:
            best, bd = (nx, ny), d
    return best


def plan_one(st: dict, faces: list, blocks: list, anchor_side: str,
             soft: bool = False) -> dict:
    """给一个贴纸定位置。返回 {nx, ny, scale, reason, dropped, hit_faces}

    soft=True 用于「检测精度不够」的后端（纯肤色）：此时不判死，只挑最远的位置，
    宁可贴纸离人近一点，也不要整片贴纸凭空消失——那是另一种形式的坏结果。
    """
    scale = float(st.get("scale") or 0.16)
    an_x = tx_to_nx(st.get("transform_x", -0.58))
    an_y = ty_to_ny(st.get("transform_y", 0.55))
    # 原位置优先按 side 字段，没有就用现有 transform 反推
    if anchor_side == "right" and an_x < 0.5:
        an_x = 1.0 - an_x
    if anchor_side == "left" and an_x > 0.5:
        an_x = 1.0 - an_x

    hit_orig = any(_hit(an_x, an_y, sticker_half_extent(scale), b,
                        sticker_half_extent(scale)) for b in faces)

    # 没有人脸、也没有要避让的块 → 原位置安全，一个像素都不挪。
    # 必须在这里返回：SAFE_Y0 抬到 0.22 之后，下面的候选扫描会把贴纸 clamp
    # 进安全带，画面里根本没人也会被挪位置（自测 138「没脸不动」就是这么挂的）。
    if not faces and not blocks:
        return {"nx": round(an_x, 4), "ny": round(an_y, 4), "scale": scale,
                "reason": "原位置安全", "dropped": False, "hit_faces": False}

    for shrink in (1.0, 0.88, 0.76, 0.65, 0.55):
        sc = round(scale * shrink, 4)
        r = sticker_half_extent(sc)
        best, best_pen = None, 1e9
        for nx, ny in _candidates(an_x, an_y, r, r):
            pen = _score(nx, ny, r, r, faces, blocks, (an_x, an_y))
            if pen < best_pen:
                best, best_pen = (nx, ny), pen
        if best and best_pen < 100.0:
            moved = abs(best[0] - an_x) > 0.02 or abs(best[1] - an_y) > 0.02
            if shrink == 1.0 and not moved:
                reason = "原位置安全"
            else:
                bits = []
                if shrink != 1.0:
                    bits.append(f"缩小到原大小 {int(round(shrink * 100))}%")
                if moved:
                    bits.append("平移到空位")
                reason = "避让人脸：" + " + ".join(bits)
            return {"nx": best[0], "ny": best[1], "scale": sc,
                    "reason": reason, "dropped": False, "hit_faces": hit_orig}
    # 实在没地方：宁可不放。压脸比少一个贴纸难看得多。
    if soft and faces:
        nx, ny = _farthest(an_x, an_y, sticker_half_extent(scale), faces)
        return {"nx": nx, "ny": ny, "scale": scale,
                "reason": "附近都有人：放到离人最远处（肤色兜底精度有限，建议看一眼）",
                "dropped": False, "hit_faces": True}
    return {"nx": an_x, "ny": an_y, "scale": scale,
            "reason": "四周都是人脸，不放更干净", "dropped": True, "hit_faces": hit_orig}


def avoid(stickers: list, face_map: dict, blocks_by_t: dict | None = None,
          soft: bool = False) -> dict:
    """对整份贴纸表做避让。face_map 的键是秒，值是人脸框列表。"""
    blocks_by_t = blocks_by_t or {}
    times = sorted(face_map.keys())
    out, log = [], []
    dropped = adjusted = 0
    for st in stickers:
        try:
            t = float(st.get("t") or 0)
            dur = float(st.get("duration") or 1.4)
        except (TypeError, ValueError):
            out.append(st)
            continue
        # 取显示窗口内所有已检测时刻的人脸（含前后各一帧的余量）
        faces = []
        for ft in times:
            if t - 0.05 <= ft <= t + dur + 0.05:
                faces.extend(face_map[ft])
        blocks = []
        for ft in times:
            if t - 0.05 <= ft <= t + dur + 0.05:
                blocks.extend(blocks_by_t.get(ft, []))

        # 没检测到人脸、也没有要避让的块 → 原样保留，一个像素都不挪。
        # SAFE_Y0 抬到 0.22 之后，plan_one 的候选扫描会把贴纸 clamp 进安全带，
        # 即使画面里根本没人也会被挪位置（自测 138「没脸不动」就是这么挂的）。
        if not faces and not blocks:
            out.append(st)
            continue
        side = str(st.get("side") or ("right" if tx_to_nx(st.get("transform_x", 0)) > 0.5 else "left"))
        res = plan_one(st, faces, blocks, side, soft=soft)
        if res["dropped"]:
            dropped += 1
            log.append({"t": round(t, 2), "name": st.get("name", ""),
                        "from": [round(st.get("transform_x", 0), 3), round(st.get("transform_y", 0), 3)],
                        "to": None, "dropped": True, "reason": res["reason"],
                        "hit_faces": res["hit_faces"], "faces": len(faces)})
            continue
        new = dict(st)
        nx, ny = res["nx"], res["ny"]
        old_tx, old_ty = st.get("transform_x", 0), st.get("transform_y", 0)
        new["transform_x"] = nx_to_tx(nx)
        new["transform_y"] = ny_to_ty(ny)
        new["scale"] = res["scale"]
        new["face_avoid"] = {"from_tx": old_tx, "from_ty": old_ty,
                             "nx": round(nx, 4), "ny": round(ny, 4)}
        if abs(new["transform_x"] - old_tx) > 0.02 or abs(new["transform_y"] - old_ty) > 0.02:
            adjusted += 1
        out.append(new)
        log.append({"t": round(t, 2), "name": st.get("name", ""),
                    "from": [round(old_tx, 3), round(old_ty, 3)],
                    "to": [new["transform_x"], new["transform_y"]],
                    "scale": res["scale"], "dropped": False,
                    "reason": res["reason"], "hit_faces": res["hit_faces"],
                    "faces": len(faces)})
    return {"stickers": out, "log": log, "adjusted": adjusted, "dropped": dropped,
            "hit_faces_before": sum(1 for x in log if x["hit_faces"]),
            "checked": len(log), "soft": soft}


def report_text(rep: dict, title: str = "贴纸避让人脸") -> str:
    n, hit, adj, drop = rep["checked"], rep["hit_faces_before"], rep["adjusted"], rep["dropped"]
    lines = [f"{title}：检查 {n} 个贴纸，原本会压脸 {hit} 个。"]
    if rep.get("soft"):
        lines.append("  （本机没装 opencv：人脸用肤色兜底，精度有限——只把人挪到最远处，"
                     "不会丢贴纸；装 opencv 后判别更准）")
    if hit == 0:
        lines.append("  没有贴纸压在人脸上，本轮全部原样保留。")
        return "\n".join(lines)
    lines.append(f"  已挪开 {adj} 个" + (f"，放弃 {drop} 个（四周都是人脸）" if drop else "") + "。")
    lines.append("")
    for x in rep["log"]:
        if not x["hit_faces"]:
            continue
        fr = f"({x['from'][0]:+.2f},{x['from'][1]:+.2f})"
        to = "不放" if x["dropped"] else f"({x['to'][0]:+.2f},{x['to'][1]:+.2f})"
        lines.append(f"  {x['t']:>6.2f}s  {x['name'] or '(无名)'[:16]:<16} {fr} → {to}   {x['reason']}")
    return "\n".join(lines)


# ---------------------------------------------------------------- 成片时间 → 原片时间
def target_to_source(target_us: int, trim_segs: list | None, video_us: int) -> int:
    """成片时间换算回原片时间。trim_segs 是 [(src_in_us, dur_us, tgt_in_us)]。"""
    t = max(0, int(target_us))
    if trim_segs:
        for si, du, ti in trim_segs:
            if ti <= t < ti + du:
                return int(si + (t - ti))
        last_si, last_du, last_ti = trim_segs[-1]
        return int(min(last_si + last_du, last_si + max(0, t - last_ti)))
    return int(min(t, max(0, video_us)))


# ---------------------------------------------------------------- CLI
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="贴纸避让人脸（AVOID_FACES_V1）")
    ap.add_argument("--video", required=True, help="原片（主视频）")
    ap.add_argument("--stickers", required=True, help="贴纸配置 json（plan_stickers 输出或任务单里的 stickers）")
    ap.add_argument("-o", "--out", default="", help="输出 json；默认 <输入>_avoided.json")
    ap.add_argument("--report", default="", help="另存人读报告 txt")
    ap.add_argument("--no-cache", action="store_true", help="不用检测缓存")
    ap.add_argument("--keep-all", action="store_true",
                    help="没空位时也保留（放到最远处），默认是丢弃")
    ap.add_argument("--dry-run", action="store_true", help="只报告，不写文件")
    args = ap.parse_args(argv)

    src = Path(args.stickers)
    data = json.loads(src.read_text(encoding="utf-8"))
    stickers = data.get("stickers") if isinstance(data, dict) else data
    if not isinstance(stickers, list) or not stickers:
        print("贴纸表是空的，没什么可避让的。")
        return 0

    times = []
    for st in stickers:
        t = float(st.get("t") or 0)
        dur = float(st.get("duration") or 1.4)
        times += [t + 0.15, t + dur * 0.5, t + dur - 0.12]
    face_map = detect_at(args.video, times, use_cache=not args.no_cache)
    if not face_map:
        print("⚠ 抽不到帧（视频读不出或没装 opencv），贴纸位置保持原样。")
        return 3

    rep = avoid(stickers, face_map, soft=(LAST_ENGINE == "skin"))
    if args.keep_all and rep["dropped"]:
        # 保留版：把被判丢弃的抬回来，放到离脸最远的位置
        rep = _keep_all(stickers, face_map)

    text = report_text(rep)
    print(text)
    if args.dry_run:
        return 0
    out = Path(args.out) if args.out else src.with_name(src.stem + "_avoided.json")
    if isinstance(data, dict):
        data = dict(data)
        data["stickers"] = rep["stickers"]
        data["face_avoid_report"] = {k: rep[k] for k in
                                     ("checked", "hit_faces_before", "adjusted", "dropped")}
    else:
        data = rep["stickers"]
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已写出 {out}")
    if args.report:
        Path(args.report).write_text(text + "\n", encoding="utf-8")
    return 0


def _keep_all(stickers, face_map):
    times = sorted(face_map.keys())
    blocks_by_t = {}
    rep = avoid(stickers, face_map, blocks_by_t)
    out, log = [], []
    fi = {x["t"]: x for x in rep["log"]}
    for st in stickers:
        t = float(st.get("t") or 0)
        dur = float(st.get("duration") or 1.4)
        faces = []
        for ft in times:
            if t - 0.05 <= ft <= t + dur + 0.05:
                faces.extend(face_map[ft])
        side = str(st.get("side") or "left")
        res = plan_one(st, faces, [], side)
        if res["dropped"]:
            # 找离所有人脸最远的点
            r = sticker_half_extent(st.get("scale") or 0.16)
            best, bd = (0.2, 0.3), -1
            for nx in [0.1 + r + i * 0.04 for i in range(int((0.8 - 2 * r) / 0.04) + 1)]:
                for ny in [SAFE_Y0 + r + j * 0.04 for j in range(int((SAFE_Y1 - SAFE_Y0 - 2 * r) / 0.04) + 1)]:
                    d = min([max(abs(nx - b[0]) - b[2], abs(ny - b[1]) - b[3]) for b in faces] or [1])
                    if d > bd:
                        best, bd = (nx, ny), d
            res = {"nx": best[0], "ny": best[1], "scale": st.get("scale") or 0.16,
                   "reason": "没空位，放到离脸最远处（可能仍偏近）", "dropped": False,
                   "hit_faces": True}
        new = dict(st)
        new["transform_x"] = nx_to_tx(res["nx"])
        new["transform_y"] = ny_to_ty(res["ny"])
        new["scale"] = res["scale"]
        out.append(new)
        e = dict(fi.get(round(t, 2)) or {})
        e.update({"t": round(t, 2), "name": st.get("name", ""), "dropped": False,
                  "to": [new["transform_x"], new["transform_y"]], "reason": res["reason"],
                  "hit_faces": e.get("hit_faces", res["hit_faces"])})
        log.append(e)
    return {"stickers": out, "log": log,
            "adjusted": sum(1 for x in log if abs(x["to"][0] - x["from"][0]) > 0.02
                            or abs(x["to"][1] - x["from"][1]) > 0.02),
            "dropped": 0,
            "hit_faces_before": sum(1 for x in log if x.get("hit_faces")),
            "checked": len(log)}


if __name__ == "__main__":
    sys.exit(main())
