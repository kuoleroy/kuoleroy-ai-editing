#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把已通过质检的插入点写成剪映草稿工程 —— kuoleroy-ai-editing v1.4 阶段 2。

职责边界（重要）：
  - 只负责「把 assets.insert_points 里的视频/图片片段挂进剪映草稿的独立轨道」。
  - 不负责主视频剪辑、成片渲染、封面、导出；完整工程仍需现有 jy_tools.py 链路补齐。
  - 不改六条红线、不改 company-standard.md 参数基线；轨道层级可由 --main-video / --srt 组合，
    人工需在剪映确认「插入素材轨在视频分镜之上、字幕轨之下」，避免盖掉字幕。
  - 默认 dry-run 只出构建计划；--build 才真正写工程，且**绝不覆盖同名已有工程**。

用法（<SKILL_DIR> 为技能包目录，不依赖当前工作目录）：
  # 1) 先看计划（不写任何工程，不需要装 pyJianYingDraft）
  python <SKILL_DIR>/scripts/build_insert_draft.py --project <项目目录>
  # 2) 人工确认后构建到剪映草稿目录
  python <SKILL_DIR>/scripts/build_insert_draft.py --project <项目目录> --build \
      --drafts-dir "<剪映草稿目录>" --draft-name "<新工程名>"
  # 3) 可选：带主视频轨与字幕轨，生成能直接预览的较完整工程
  ... --build --drafts-dir ... --main-video <口播原片.mp4> --srt <字幕.srt>

依赖：pyJianYingDraft（仅 --build 需要）、ffmpeg/ffprobe（可选，动检与自适应缩放需要）。
退出码：0 成功 / 2 门禁或构建失败。自动化必须同时看 stdout 的 ok 字段与退出码。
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from select_inserts import read_json, verify, boundary_times, build_anchors, load_words  # noqa: E402

DEFAULT_W, DEFAULT_H, DEFAULT_FPS = 1080, 1920, 30
INSERT_TRACK = "插入素材"
MAIN_TRACK = "视频分镜"
SUBTITLE_TRACK = "字幕"


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def resolve_source(project: Path, value: str) -> Path:
    p = Path(str(value))
    return p if p.is_absolute() else project / p


def ffprobe_duration(path: Path, ffprobe: str):
    if not ffprobe:
        return None
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
        return round(float((r.stdout or "").strip()), 3) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def ffprobe_video_duration(path: Path, ffprobe: str):
    """视频流可解码时长（秒）。

    容器时长 format.duration 会把音频尾巴算进去，比视频流长几十毫秒
    （实测 15.390 vs 15.367）；直接拿它当 source_timerange 会被判「超出素材时长」。
    """
    if not ffprobe:
        return None
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=duration", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
        if r.returncode != 0:
            return None
        lines = [x.strip() for x in (r.stdout or "").splitlines() if x.strip()]
        return round(float(lines[0]), 3) if lines else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def probe_main_video(path: Path, ffprobe: str) -> dict:
    """读主视频（口播原片）的时长/分辨率/帧率/音轨；探测不到就如实留空，不猜数值。"""
    info = {"path": str(path), "name": path.name, "duration": None,
            "width": None, "height": None, "fps": None, "has_audio": None,
            "probe": "ok" if ffprobe else "unavailable"}
    if not ffprobe:
        return info
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries",
             "format=duration:stream=codec_type,width,height,avg_frame_rate,sample_rate,channels",
             "-of", "json", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if r.returncode != 0:
            info["probe"] = "failed"
            return info
        j = json.loads(r.stdout or "{}")
        info["duration"] = round(float(j.get("format", {}).get("duration") or 0), 3) or None
        for s in j.get("streams", []):
            if s.get("codec_type") == "video" and info["width"] is None:
                info["width"], info["height"] = s.get("width"), s.get("height")
                rate = str(s.get("avg_frame_rate") or "0/1")
                try:
                    num, den = rate.split("/")
                    info["fps"] = round(float(num) / float(den), 3) if float(den) else None
                except (ValueError, ZeroDivisionError):
                    info["fps"] = None
            elif s.get("codec_type") == "audio":
                info["has_audio"] = True
                info["sample_rate"] = s.get("sample_rate")
                info["channels"] = s.get("channels")
        if info["has_audio"] is None:
            info["has_audio"] = False
    except (OSError, subprocess.SubprocessError, ValueError):
        info["probe"] = "failed"
    return info


def srt_last_end(path: Path):
    """取 SRT 最后一条字幕的结束秒；解析不到返回 None（不静默当作 0）。"""
    if not path or not path.is_file():
        return None
    try:
        txt = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    stamp = re.compile(r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*"
                       r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})")
    ends = [int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000
            for _, _, _, _, h, m, s, ms in stamp.findall(txt)]
    return max(ends) if ends else None


def resolve_timeline(plan: dict, main: dict, items: list, args, events: list) -> dict:
    """决定工程最终时间轴，并校验字幕/插入点是否落在「片尾清理后」的轴上。

    历史故障：原片 73.728s，片尾清理后 71.94s；按容器时长铺主视频会让末句与
    插入点整体漂移。若还做过节奏压缩（time_map.json），所有时间轴必须整体重排，
    本脚本不接受未重排的字幕/插入点。
    """
    t = {"errors": [], "warnings": []}
    final = float(plan.get("delivery", {}).get("final_duration") or 0)
    raw = float(main.get("duration") or 0)
    t["raw_duration"] = raw or None
    t["declared_final_duration"] = final or None
    if not raw and not final:
        t["errors"].append("主视频时长与 plan.delivery.final_duration 都拿不到，拒绝按猜测铺时间轴")
        t["ok"] = False
        return t
    if final and raw and final > raw + 0.05:
        t["errors"].append(
            f"final_duration={final}s 超过原片容器时长 {raw}s，不可能靠裁切得到，"
            "请核对片尾清理结果或改填真实成片时长")
    if not final:
        final = raw
        t["warnings"].append("plan.delivery.final_duration 未填，暂按原片容器时长铺轨；"
                             "片尾清理后必须回填并重建工程")
    t["final_duration"] = round(final, 3)
    t["trim_tail"] = round(raw - final, 3) if raw and raw - final > 0.05 else 0.0
    if t["trim_tail"]:
        t["warnings"].append(
            f"主视频按片尾清理裁掉 {t['trim_tail']}s（{raw}→{final}s）；"
            "字幕/插入点必须基于清理后的时间轴，不能沿用原始 ASR 时间")

    over = [it for it in items
            if float(it.get("target_in", 0)) + float(it.get("duration", 0)) > final + 0.05]
    if over:
        t["errors"].append(f"{len(over)} 条插入素材超出最终时长 {final}s，"
                           "请先在剪辑时间轴上重排插入点")
    sub_end = max((float(e.get("end", 0)) for e in events), default=0.0)
    t["subtitle_last_end"] = round(sub_end, 3) or None
    if sub_end > final + 0.10:
        t["errors"].append(f"字幕末句 end={sub_end:.2f}s 超出最终时长 {final}s，"
                           "疑似用了未清理的原始时间轴")
    if args.srt:
        srt_end = srt_last_end(Path(str(args.srt)))
        t["srt_last_end"] = round(srt_end, 3) if srt_end is not None else None
        if srt_end is not None and srt_end > final + 0.10:
            t["errors"].append(f"SRT 末条 end={srt_end:.2f}s 超出最终时长 {final}s 过多")
        if srt_end is None:
            t["warnings"].append(f"SRT 未解析到时间轴，无法校验越界：{args.srt}")

    fps = main.get("fps")
    t["main_fps"] = fps
    if fps and abs(float(fps) - args.fps) > 0.05:
        t["warnings"].append(
            f"原片 {fps}fps 与工程 {args.fps}fps 不一致，可能出现 judder；"
            "阶段 0 的帧率规则尚未写入规范层，此处只登记不拦截")
    if main.get("width") and (main["width"], main["height"]) != (args.width, args.height):
        t["warnings"].append(f"原片 {main['width']}x{main['height']} 与画布 "
                             f"{args.width}x{args.height} 不一致，需在剪映确认铺满/裁切")
    t["has_audio"] = main.get("has_audio")
    if main.get("has_audio") is False:
        t["warnings"].append("主视频未探测到音轨：医生口播原片应保留原声，请核对素材")
    if main.get("probe") != "ok":
        t["warnings"].append("主视频 ffprobe 探测不完整，帧率/音轨/分辨率未能核实")
    t["ok"] = not t["errors"]
    return t


def frame_hash(ffmpeg: str, src: Path, t: float):
    """抽一帧算 framemd5；用于证明插进去的是会动的视频，而不是静帧图片。"""
    if not ffmpeg:
        return None
    try:
        r = subprocess.run(
            [ffmpeg, "-v", "error", "-ss", f"{max(t, 0):.3f}", "-i", str(src),
             "-frames:v", "1", "-f", "framemd5", "-"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if r.returncode != 0:
            return None
        rows = [x for x in (r.stdout or "").splitlines() if x.strip() and not x.startswith("#")]
        return rows[-1].split(",")[-1].strip() if rows else None
    except (OSError, subprocess.SubprocessError, IndexError):
        return None


def check_motion(ffmpeg: str, src: Path, src_in: float, duration: float) -> dict:
    a = frame_hash(ffmpeg, src, src_in + 0.05)
    b = frame_hash(ffmpeg, src, src_in + max(0.2, duration * 0.6))
    if not a or not b:
        return {"status": "unknown", "reason": "ffmpeg 抽帧失败或未安装，动态性未验证"}
    return {"status": "moving" if a != b else "static",
            "frame_a_md5": a, "frame_b_md5": b,
            "reason": "相邻两帧不同，确认为动态视频" if a != b
                      else "两帧完全相同：可能是静帧/纯色画面，需人工确认素材是否可用"}


def fit_scale(resolution: str, width: int, height: int):
    """按 cover 计算等比缩放倍率，避免方屏/横屏素材留黑边。"""
    try:
        w, h = (int(x) for x in str(resolution).lower().split("x"))
        if w <= 0 or h <= 0:
            return None
        return round(max(width / w, height / h), 4)
    except (ValueError, AttributeError):
        return None


# ---------------------------------------------------------------- 插入素材自动小窗
# AUTO_INSERT_WINDOW_V1
# 医生实拍口播时脸在画面中上部居中，插入素材若整屏铺满就正好盖脸，观感上像「换了个人讲话」。
# 这里不靠猜比例：先抽插入点那一帧、用肤色连通块量出真实脸框，再把
# 「顶标题带 / 字幕带 / 免责带 / 脸框」全部当禁区，在剩余空间里取最大矩形，
# 素材按原比例 contain 到该矩形内——不裁切、不变形，也不动口播画面。
SUB_BAND = (0.02, 0.545, 0.98, 0.665)     # 字幕带：字幕中心 0.605 画高，保守留整条
TOP_BAND = (0.0, 0.0, 1.0, 0.155)         # 顶标题带
DIS_BAND = (0.0, 0.885, 1.0, 1.0)         # 免责声明带
# 候选空位按左右分成两列：优先「整条片子统一放同一侧」，避免图一会儿左一会儿右地跳
# 候选位，按优先级排列（照参考样片 2.mp4 的贴法）：
# ① 下半屏居中大图 —— 样片就是这么贴的：字幕压在图的上沿，图从腰线铺到画面底，医生的脸全程露着；
# ② 字幕下方左右小窗 —— 大图放不下时才退到这里；
# ③ 上半部肩侧 —— 最后兜底（会压到手臂，只在画面异常时出现）。
ZONES = [
    ("center", (0.20, 0.500, 0.80, 0.878)),
    ("left",   (0.03, 0.680, 0.49, 0.882)),
    ("right",  (0.51, 0.680, 0.97, 0.882)),
    ("left",   (0.00, 0.155, 0.50, 0.545)),
    ("right",  (0.50, 0.155, 1.00, 0.545)),
]
# WIN_SAFE_BAND_V1（补遗 §1）：小窗必须落在「字幕之下、免责之上」。
# 旧 center 区是 0.500–0.878，而字幕带中心在 0.60（SUB_Y=-0.20），
# 图片上沿压着字幕、下沿贴着免责带——每条片子都这样，是最明显的视觉缺陷。
# 现在改为固定安全带：字幕带底 0.62 + 0.055 上留白 = 0.675；
# 免责带顶 0.945 − 0.060 下留白 = 0.885。
WIN_BAND = (0.675, 0.885)                  # 小窗安全带（画高比例，上、下边）
# 量不到脸时的保守假设：口播画面里医生脸基本落在中上部（横向 0.32–0.68、纵向 0.06–0.52）。
# 宁可图小一点、位置保守一点，也不能因为「没检测到」就放飞——那才是直接压脸的路径。
FALLBACK_FACE_RATIO = (0.32, 0.06, 0.68, 0.52)
WIN_W_PX = 400                             # 1080 画布下的显示宽（原 467–515 偏大）
WIN_MIN_W_PX = 240                         # 避脸缩到这么窄还不行就放弃该点
ZONE_MIN_AREA = 0.035                      # 低于这个面积就认为该位「放不下」，往后找
FACE_PAD = 0.03                            # 脸框外扩（比例），留呼吸
MIN_ZW, MIN_ZH = 0.16, 0.10                # 挖完脸之后剩余矩形的最小可用尺寸（比例）

# REF_CARD_V1 —— 逐像素量自参考样片 2.mp4（720×1280，4 段插入全部同规格）：
#   左右 179/539 → 宽 360 = 50.0% 画宽，水平居中（中心 359.5）
#   顶边 757 → 59.1% 画高；底边随素材比例（4:3 落 1029 = 80.4%）
#   **直角、无边框、无阴影、硬切进出**（放大 5 倍看边缘是干净直角，没有圆角也没有投影）
# 所以「复刻样片」= 固定画宽 + 固定顶边 + 不裁切比例，而不是「塞进某个最大空位」。
# width 从 0.50 收到 0.37（1080 下 400px），与 window 的 WIN_W_PX 对齐：
# 显式用 ref 时宽度不变大，避免同一批里出现 540 与 400 两种尺寸。
REF_CARD = {"width": 0.37, "top": 0.591, "bottom_max": 0.872}
REF_SHRINK = (1.0, 0.94, 0.88, 0.82, 0.76)  # 遮脸/压免责时逐档降宽，不挪位置（挪了全片就不齐）


def _area(b) -> float:
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _overlap(a, b) -> bool:
    return not (a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3])


def _carve(zone, hole, pad: float = FACE_PAD):
    """从 zone 里挖掉 hole（脸框），保留剩余的最大矩形；不相交就原样返回。"""
    if not hole or not _overlap(zone, hole):
        return zone
    x0, y0, x1, y1 = zone
    hx0, hy0, hx1, hy1 = hole[0] - pad, hole[1] - pad, hole[2] + pad, hole[3] + pad
    cands = [
        (x0, y0, min(x1, hx0), y1),      # 退到脸左侧
        (max(x0, hx1), y0, x1, y1),      # 退到脸右侧
        (x0, y0, x1, min(y1, hy0)),      # 退到脸上方
        (x0, max(y0, hy1), x1, y1),      # 退到脸下方
    ]
    cands = [c for c in cands if c[2] - c[0] >= MIN_ZW and c[3] - c[1] >= MIN_ZH]
    return max(cands, key=_area) if cands else None


def _face_ratio(fb, canvas_w: int, canvas_h: int):
    return [fb[0] / canvas_w, fb[1] / canvas_h, fb[2] / canvas_w, fb[3] / canvas_h] if fb else None


def _face_ratio_safe(fb, canvas_w: int, canvas_h: int):
    """量不到脸时给保守框，而不是放行。

    2026-11-23：「有时候挡脸」最常见的一种情形就是检测没出结果——
    旧代码 `if fb:` / `if not f: continue` 等于「没量到就当没脸」，图片照样落在脸区。
    口播片里插入那一刻医生一定在画面上，所以保守假设比放行安全。
    """
    return _face_ratio(fb, canvas_w, canvas_h) or list(FALLBACK_FACE_RATIO)


def _first_zone(face):
    """按优先级返回第一个「挖掉脸之后仍然够大」的矩形与侧名。"""
    for side, z in ZONES:
        r = _carve(z, face)
        if r and _area(r) >= ZONE_MIN_AREA:
            return r, side
    return None, None


def _parse_res(res):
    try:
        sw, sh = (int(v) for v in str(res).lower().split("x"))
        return (sw, sh) if sw > 0 and sh > 0 else None
    except (ValueError, AttributeError):
        return None


def auto_window_clip(resolution: str, canvas_w: int, canvas_h: int, face_box=None):
    """单张图的避脸布局（--build 单条路径用）。全片统一布局请用 plan_windows()。"""
    spec = _parse_res(resolution)
    if not spec:
        return None
    z, side = _first_zone(_face_ratio(face_box, canvas_w, canvas_h))
    if z is None:
        return None
    m = 0.018 * canvas_w
    bw = (z[2] - z[0]) * canvas_w - 2 * m
    bh = (z[3] - z[1]) * canvas_h - 2 * m
    if bw <= 0 or bh <= 0:
        return None
    k = min(bw / spec[0], bh / spec[1])       # contain：等比、不裁切
    return {
        "scale_x": round(k, 4), "scale_y": round(k, 4),
        "transform_x": round((((z[0] + z[2]) / 2) - 0.5) * 2, 4),
        "transform_y": round((0.5 - (z[1] + z[3]) / 2) * 2, 4),
        "zone": [round(v, 3) for v in z], "side": side,
        "size_px": [int(round(spec[0] * k)), int(round(spec[1] * k))],
        "face_box": [int(round(v)) for v in face_box] if face_box else None,
    }


def _plan_ref(specs, faces, canvas_w: int, canvas_h: int):
    """样片复刻版式：固定画宽居中、固定顶边、直角不裁切；遮脸时只降宽不挪位。"""
    top = REF_CARD["top"] * canvas_h
    base_w = REF_CARD["width"] * canvas_w
    chosen = None
    for k in REF_SHRINK:
        w = base_w * k
        ok = True
        for (sw, sh), fb in zip(specs, faces):
            dh = w * sh / sw
            if top + dh > REF_CARD["bottom_max"] * canvas_h:
                ok = False
                break
            fr = _face_ratio_safe(fb, canvas_w, canvas_h)
            box = ((canvas_w - w) / 2 / canvas_w, top / canvas_h,
                   (canvas_w + w) / 2 / canvas_w, (top + dh) / canvas_h)
            if _overlap(box, (fr[0] - FACE_PAD, fr[1] - FACE_PAD,
                             fr[2] + FACE_PAD, fr[3] + FACE_PAD)):
                ok = False
                break
        if ok:
            chosen = w
            break
    if chosen is None:
        return None, None, "样片版式放不下（会遮脸或压免责），请换素材，或改 --insert-layout auto"
    clips = []
    for sw, sh in specs:
        dh = chosen * sh / sw
        clips.append({
            "scale_x": round(chosen / sw, 4), "scale_y": round(chosen / sw, 4),
            "transform_x": 0.0,
            "transform_y": round((0.5 - (top + dh / 2) / canvas_h) * 2, 4),
            "zone": [round(v, 3) for v in ((canvas_w - chosen) / 2 / canvas_w, REF_CARD["top"],
                                           (canvas_w + chosen) / 2 / canvas_w,
                                           (top + dh) / canvas_h)],
            "side": "ref",
            "style": "ref",
            "size_px": [int(round(chosen)), int(round(dh))],
        })
    return clips, "ref", None


def insert_layout_for(it: dict, global_layout: str = "auto") -> str:
    """某条插入素材该用哪种布局（v2.40 按类型分 + 图片优先复刻样板）。

    优先级：单条 layout > 全局 --insert-layout > 按类型默认
      - auto（默认）：**视频 → fullscreen 铺满**；**图片/科普卡 → ref 样板版式**
      - 单条写了 window/fullscreen/ref 就照写

    为什么图片用 ref 而不是 window：window 是"在禁区之外找最大空位"，
    实测同一批素材算出来只有 307px 宽（28% 画宽），看着像贴纸；
    而样板实测是 50% 画宽（540px）。ref 就是照着样板放，视觉才到位。
    window 仍保留：ref 放不下（遮脸/压免责）时自动回退。
    """
    l = str(it.get("layout") or "").lower()
    if l in ("window", "pip", "fullscreen", "ref"):
        return "window" if l == "pip" else l
    g = str(global_layout or "auto").lower()
    if g in ("window", "fullscreen", "ref"):
        return g
    # 2026-11-24 用户报「图片忽大忽小」：图片默认改走 window。
    # 原来图片默认 ref（50% 画宽 = 540px），但竖图/方图在 ref 里放不下会**整批退回** window（400px），
    # 两条路径宽度差 35%，换一批素材就换一个尺寸，看着就是「很大的和很小的」。
    # 统一走 window 后全片同宽上限（400px），尺寸差异只来自素材比例本身。
    # 要样板版式就在任务单写 layout: "ref"（并确保那批全是横图，否则会整批退回）。
    return "fullscreen" if it.get("type") == "video" else "window"


def insert_wants_window(it: dict, global_layout: str = "auto") -> bool:
    """兼容旧调用：是否走"叠在医生画面上"的小窗（ref/window 都算小窗，铺满不算）。"""
    return insert_layout_for(it, global_layout) != "fullscreen"


def normalize_image_source(it: dict, project: Path, ffmpeg: str = "") -> tuple:
    """保证图片能拿到宽高，拿不到就转 PNG（补遗 §4 三坑）。

    为什么必须自动做：`pyJianYingDraft` 对 webp/部分 jpg 读不出尺寸，会直接报
    `媒体字段 'image width' 为空` 整条构建失败；员工素材库里 webp 很常见。
    旧行为只打一行 warning 让人「在剪映手动铺满」，等于把失败推给人工。

    返回 (新 source 相对路径, "WxH")；处理不了返回 (原 source, "")。
    """
    src = str(it.get("source") or "")
    if not src or it.get("type") != "image":
        return src, str(it.get("source_resolution") or "")

    def _read(p: Path):
        try:
            from PIL import Image
            with Image.open(p) as im:
                w, h = im.size
            return (f"{int(w)}x{int(h)}") if w and h else ""
        except Exception:  # noqa: BLE001
            return ""

    p_src = Path(src)
    if not p_src.is_absolute():
        p_src = (project / src)
    p_src = p_src.expanduser().resolve()
    if not p_src.is_file():
        return src, ""

    res = _read(p_src)                     # 1) PIL 直接读（快，覆盖绝大多数）
    if res:
        return src, res

    # 2) 转 PNG 落项目内（webp / CMYK jpg / 损坏头 走这条）
    try:
        from PIL import Image
        out_dir = project / "素材" / "_转PNG"
        out_dir.mkdir(parents=True, exist_ok=True)
        dst = out_dir / (p_src.stem + ".png")
        with Image.open(p_src) as im:
            im.convert("RGBA").save(dst, "PNG")
            w, h = im.size
        try:
            rel = dst.relative_to(project).as_posix()
        except ValueError:
            rel = dst.as_posix()
        return rel, f"{int(w)}x{int(h)}"
    except Exception:  # noqa: BLE001
        pass

    # 3) ffmpeg 兜底（PIL 装不上时）
    if ffmpeg:
        try:
            exe = Path(ffmpeg) / ("ffmpeg.exe" if (Path(ffmpeg) / "ffmpeg.exe").is_file() else "ffmpeg")
            out_dir = project / "素材" / "_转PNG"
            out_dir.mkdir(parents=True, exist_ok=True)
            dst = out_dir / (p_src.stem + ".png")
            r = subprocess.run([str(exe), "-y", "-i", str(p_src), str(dst)],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=60)
            if r.returncode == 0 and dst.is_file():
                res2 = _read(dst)
                try:
                    rel = dst.relative_to(project).as_posix()
                except ValueError:
                    rel = dst.as_posix()
                return rel, res2
        except Exception:  # noqa: BLE001
            pass
    return src, ""


def plan_windows(resolutions: list, faces: list, canvas_w: int, canvas_h: int,
                 margin: float = 0.018, mode: str = "auto"):
    """全片统一布局：所有插入图**同宽、同落点**，只有高度随素材比例变。

    为什么不能直接给同一 scale：剪映的缩放是「显示尺寸 / 素材像素」，
    同一 scale 用在 1080 宽和 500 宽的图上会出来一宽一窄（500 宽的那张看着小一半）。
    所以这里统一的是**显示像素宽度**，再回算每张图各自的 scale。
    """
    specs = [_parse_res(r) for r in resolutions]
    if any(s is None for s in specs):
        return None, None, "缺源分辨率（source_resolution），无法计算插入图位置"
    if str(mode).lower() == "ref":
        return _plan_ref(specs, faces, canvas_w, canvas_h)
    # ---- 安全带优先：所有小窗落进 WIN_BAND，垂直居中、水平居中、全片同宽 ----
    # 这张图放得下就不去挑 zone 了——zone 那套是「大图铺下半屏」的旧设计，
    # 会让图压住字幕。安全带是硬约束，放不下才降宽。
    band_top, band_bot = WIN_BAND
    band_h_px = (band_bot - band_top) * canvas_h
    _w = float(min(WIN_W_PX, canvas_w * 0.52))     # 画布不是 1080 时按比例
    band_ok = True
    for fb in faces:
        f = _face_ratio_safe(fb, canvas_w, canvas_h)
        fx0, fy0, fx1, fy1 = f
        while _w >= WIN_MIN_W_PX:
            half = (_w / canvas_w) / 2
            hh = (min(_w * sh / sw for sw, sh in specs) / canvas_h) / 2
            # 居中位置
            cy = (band_top + band_bot) / 2
            if not (fx0 < 0.5 + half and fx1 > 0.5 - half
                    and fy0 < cy + hh and fy1 > cy - hh):
                break                            # 不撞脸，这个宽度可用
            _w *= 0.95                           # 撞脸就缩 5% 再来
        if _w < WIN_MIN_W_PX:
            band_ok = False
            break
    if band_ok and _w >= WIN_MIN_W_PX:
        clips = []
        for sw, sh in specs:
            W = _w
            dh = W * sh / sw
            if dh > band_h_px:                   # 高图按带高压，宽度同步缩
                dh = band_h_px
                W = dh * sw / sh
            cy_px = (band_top + band_bot) / 2 * canvas_h
            clips.append({
                "scale_x": round(W / sw, 4), "scale_y": round(W / sw, 4),
                "transform_x": 0.0,              # 水平居中，左右对称
                "transform_y": round((0.5 - cy_px / canvas_h) * 2, 4),
                "zone": [round((0.5 - (W / canvas_w) / 2), 3), round(band_top, 3),
                         round((0.5 + (W / canvas_w) / 2), 3), round(band_bot, 3)],
                "side": "center_band",
                "size_px": [int(round(W)), int(round(dh))],
            })
        return clips, "center_band", None

    # 逐个候选取「每张图都放得下」的第一个，保证全片位置一致、不会忽左忽右忽大忽小
    zones, side = None, None
    for cand_side, cand in ZONES:
        got = []
        for fb in faces:
            r = _carve(cand, _face_ratio(fb, canvas_w, canvas_h))
            if not r or _area(r) < ZONE_MIN_AREA:
                got = None
                break
            got.append(r)
        if got:
            zones, side = got, cand_side
            break
    if zones is None:
        return None, None, "画面里找不到既不遮脸、也不压字的空位"
    x0, x1 = min(z[0] for z in zones), min(z[2] for z in zones)
    y0, y1 = min(z[1] for z in zones), min(z[3] for z in zones)
    m = margin * canvas_w
    avail_w = (x1 - x0) * canvas_w - 2 * m
    avail_h = (y1 - y0) * canvas_h - 2 * m
    if avail_w <= 0 or avail_h <= 0:
        return None, None, "共同空位太小"
    W = min(min(avail_w, avail_h * sw / sh) for sw, sh in specs)   # 全片等宽
    if W <= 0:
        return None, None, "共同空位太小"
    cx = (x0 + x1) / 2 * canvas_w
    top_px = y0 * canvas_h + m                      # 顶边对齐：横图不会被居中得悬在半空
    clips = []
    for sw, sh in specs:
        dh = W * sh / sw
        clips.append({
            "scale_x": round(W / sw, 4), "scale_y": round(W / sw, 4),
            "transform_x": round((cx / canvas_w - 0.5) * 2, 4),
            "transform_y": round((0.5 - (top_px + dh / 2) / canvas_h) * 2, 4),
            "zone": [round(v, 3) for v in (x0, y0, x1, y1)], "side": side,
            "size_px": [int(round(W)), int(round(dh))],
        })
    return clips, side, None


def load_subtitles(project: Path, explicit: str = "") -> list:
    """读字幕时间轴 [(start, end, text)]，供插入点对齐用。

    优先 `输出/字幕/字幕.json`（结构与 build_full_draft 一致：{"events":[...]}），
    退 `.srt`。都读不到返回空，调用方保持原时间不动。
    """
    cands = []
    if explicit:
        cands.append(Path(explicit))
    cands += [project / "输出" / "字幕" / "字幕.json",
              project / "输出" / "字幕" / "字幕.srt"]
    for p in cands:
        if not p.is_file():
            continue
        try:
            if p.suffix.lower() == ".json":
                d = json.loads(p.read_text(encoding="utf-8"))
                ev = d.get("events") or d.get("segments") or []
                out = []
                for e in ev:
                    a, b = e.get("start"), e.get("end")
                    if a is None or b is None:
                        continue
                    out.append((float(a), float(b), str(e.get("text") or "")))
                if out:
                    return sorted(out)
            else:
                out = []
                for line in p.read_text(encoding="utf-8").splitlines():
                    if "-->" not in line:
                        continue
                    l, r = line.split("-->")
                    def _sec(x):
                        x = x.strip().replace(",", ".").split()[0]
                        h, m, s = (x.split(":") + ["0", "0"])[:3]
                        return int(h) * 3600 + int(m) * 60 + float(s)
                    out.append((_sec(l), _sec(r), ""))
                if out:
                    return sorted(out)
        except Exception:  # noqa: BLE001
            continue
    return []


def align_to_subtitles(items: list, subs: list, min_dur: float = 1.7,
                       max_dur: float = 2.4, word_starts: list = None) -> tuple:
    """把**图片**插入点吸附到它所在那一句字幕上：起点=句首，时长=句长。

    2026-11-24 用户：「图片的出现和消失的时长能不能和他相对应的字幕出现的时长对应上」。
    这样图片和那句字幕同时出现、同时消失，读起来是一体的。

    只动图片（type != video）：视频插入改了时长会破坏 `source_out - source_in >= duration + 0.2`
    这条源余量约束，得连源区间一起改，风险大且用户没要求。

    约束：
      · 时长夹在 [min_dur, max_dur]：0.8 秒的短句一闪而过看不清，太长又会压住下一句。
        上下限必须与 assets/insert-timing-rules.json 的 1.7–2.4s 一致 ——
        旧默认 1.2/6.0 会算出 3.4s 的图片，紧接着被自己的 duration 门禁判死，
        整批 13 条全卡在「插入点质检未通过」。
      · 同一句有多个插入点时，第二个起保持原时间并记提示（不擅自均分，避免打乱节奏）
      · 与下一个插入点重叠时收在它前面 0.05s
    """
    if not subs:
        return items, []
    notes = []
    used = set()
    _first_sub = float(subs[0][0]) if subs else 0.0
    for n, it in enumerate(items, 1):
        if str(it.get("type")) == "video":
            continue
        t0 = float(it.get("target_in") or 0)
        # 片头卡（第一句开口之前、且不晚于 3s）不许被吸附：它就是要在开口前出现，
        # 一吸附就跑到第一句说了一半的位置，门禁会判「开头 3s 内没有插入素材」。
        if t0 <= 3.0 and t0 < _first_sub:
            notes.append(f"第{n}条是片头卡（{t0:.2f}s），保持原位不吸附字幕")
            continue
        idx = None
        for i, (a, b, _) in enumerate(subs):
            if a - 0.05 <= t0 < b:
                idx = i
                break
        if idx is None:
            idx = min(range(len(subs)), key=lambda i: abs(subs[i][0] - t0))
        if idx in used:
            notes.append(f"第{n}条与另一条图片落在同一句字幕（{subs[idx][2][:12]}），保持原时间")
            continue
        used.add(idx)
        a = subs[idx][0]
        # 起点往前挪了以后可能压到**前一个**插入点：同轨零重叠是硬门禁，
        # 这里只跟后面的点比过会漏（实测第 9 条就因为图片吸附回句首而报 no_overlap）。
        prev_end = 0.0
        for other in items:
            if other is it:
                continue
            o_t = float(other.get("target_in") or 0)
            o_end = o_t + float(other.get("duration") or 0)
            # 只看「起点在本次插入点之前」的那些：它们的结束时间就是必须先让开的位置。
            # 这里不能写 o_end <= a —— 前一个点结束时间晚于本次起点，正是要被让开的那个重叠。
            if o_t < a - 1e-6 and o_end > prev_end:
                prev_end = round(o_end, 3)
        if a < prev_end + 0.05:
            a = round(prev_end + 0.05, 3)
        # 吸附到最近的词起点：字幕条起点在气口剪后可能是插值时间（落在词中间），
        # 直接拿它当画面切点会撞 KEYWORD_CUT_V1（实测第 7 条 4 处因此被拦）。
        if word_starts:
            near = min(word_starts, key=lambda w: abs(w - a))
            if abs(near - a) <= 0.45:
                a = round(near, 3)
        # 起点=所在句句首；终点跨到「累计够原时长」的那个句尾。
        # 为什么不是严格一句话：实测这批字幕 50 句只有 0.8–1.2s/句，
        # 严格对齐会让图片只闪 0.8 秒。跨句后边界仍落在句尾，只是覆盖 1–2 句。
        _target = max(min_dur, min(max_dur, float(it.get("duration") or 1.8)))
        end = subs[idx][1]
        j = idx + 1
        while end - a < _target and j < len(subs):
            end = subs[j][1]
            j += 1
        dur = max(min_dur, min(max_dur, end - a))
        # 与后面插入点重叠就收住
        nxt = None
        for other in items:
            if other is it:
                continue
            o = float(other.get("target_in") or 0)
            if o > a and (nxt is None or o < nxt):
                nxt = o
        if nxt is not None and a + dur > nxt - 0.05:
            dur = max(min_dur, nxt - 0.05 - a)
        old = (round(t0, 3), round(float(it.get("duration") or 0), 3))
        it["target_in"] = round(a, 3)
        it["duration"] = round(dur, 3)
        it["aligned_subtitle"] = subs[idx][2]
        notes.append(f"第{n}条图片对齐字幕「{subs[idx][2][:14]}」："
                     f"{old[0]:.2f}s/{old[1]:.2f}s → {a:.2f}s/{dur:.2f}s")
    return items, notes


def load_trim_keep(path: str) -> list:
    """读 `时间映射.json` 的 keep 区间，返回 [(src_in, src_out)]，按原片顺序。

    为什么必须有它：`target_in` 是**成片时间轴**上的插入点，而抽帧要抽**原片**。
    片子剪过气口（中间删段）时两个时间轴不等长——成片 10s 可能对应原片 13s，
    直接拿 target_in 抽原片会抽到别的画面，量到的脸框也就不是插入那一刻的脸。
    这就是「有时候挡脸、有时候不挡」最直接的原因之一：没剪气口的片对得上，剪过的全错位。
    """
    if not path:
        return []
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    keep = d.get("keep") or d.get("keeps") or []
    out = []
    for it in keep:
        try:
            if isinstance(it, dict):
                a, b = float(it.get("start") or it.get("in") or 0), \
                    float(it.get("end") or it.get("out") or 0)
            else:
                a, b = float(it[0]), float(it[1])
        except (TypeError, ValueError, IndexError):
            continue
        if b > a:
            out.append((a, b))
    return out


def to_source_time(t: float, keep: list) -> float:
    """成片时间 → 原片时间。keep 为空说明没剪，原样返回。"""
    if not keep:
        return float(t)
    acc = 0.0
    for a, b in keep:
        d = b - a
        if t <= acc + d + 1e-6:
            return a + (t - acc)
        acc += d
    # 超出成片长度：贴到最后一个 keep 的末尾，别抽到不存在的帧
    return keep[-1][1]


def _pick_main_face(boxes: list, canvas_w: int, canvas_h: int):
    """从 [(cx,cy,hw,hh)] 取面积最大那张脸，转成像素 box；没有返回 None。"""
    best = None
    for b in boxes or []:
        try:
            cx, cy, hw, hh = (float(v) for v in b)
        except (TypeError, ValueError):
            continue
        if hw <= 0 or hh <= 0:
            continue
        area = hw * hh
        if best is None or area > best[0]:
            best = (area, cx, cy, hw, hh)
    if best is None:
        return None
    _, cx, cy, hw, hh = best
    return [max(0, int(round((cx - hw) * canvas_w))),
            max(0, int(round((cy - hh) * canvas_h))),
            min(canvas_w, int(round((cx + hw) * canvas_w))),
            min(canvas_h, int(round((cy + hh) * canvas_h)))]


def detect_faces_batch(video: Path, times: list, canvas_w: int, canvas_h: int) -> dict:
    """批量量脸框：返回 {秒: [x0,y0,x1,y1] 或 None}。

    优先走 `avoid_faces.detect_at`——它先用 YuNet（有模型时），退回肤色法，还带缓存；
    比 `make_cover.detect_face` 那套纯肤色稳得多（肤色墙、暖光、侧脸时肤色法经常漏检）。
    avoid_faces 不可用时逐条退回旧的 probe_face_box，不阻断。
    """
    out = {}
    times = [round(float(x), 2) for x in times]
    if not times:
        return out
    try:
        import avoid_faces as af
        got = af.detect_at(Path(video), times)
        for t in times:
            out[t] = _pick_main_face(got.get(t) or [], canvas_w, canvas_h)
        if any(out.values()):
            return out
    except Exception:  # noqa: BLE001 - 检测链挂了就退回老路
        pass
    ff = fflocate.find("ffmpeg")
    for t in times:
        if out.get(t) is None:
            out[t] = probe_face_box(ff, Path(video), t, canvas_w, canvas_h)
    return out


def probe_face_box(ffmpeg: str, video: Path, t: float, canvas_w: int, canvas_h: int):
    """抽插入点那一帧，量医生脸框（画布像素）。拿不到就返回 None——宁可退回固定空位，也不瞎挪。"""
    if not ffmpeg or not video or not Path(video).is_file():
        return None
    try:
        import tempfile
        from PIL import Image
        import make_cover as mc
    except Exception:
        return None
    tmp = Path(tempfile.gettempdir()) / f"_jy_face_{abs(hash((str(video), round(t, 2))))}.jpg"
    try:
        subprocess.run([ffmpeg, "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", str(video),
                        "-frames:v", "1", "-vf", f"scale={canvas_w}:{canvas_h}",
                        "-q:v", "3", str(tmp), "-y"], check=True, capture_output=True)
        mc.CANVAS = (canvas_w, canvas_h)
        face = mc.detect_face(Image.open(tmp).convert("RGB"))
    except Exception:
        return None
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return face.get("box") if face else None


def build_plan(project: Path, plan: dict, items: list, args, events: list) -> tuple:
    """生成与 pyJianYingDraft 无关的构建计划，dry-run 也可跑。"""
    ffmpeg = fflocate.find("ffmpeg")
    probes = []
    warnings = []
    # 先统一量一遍每处插入点的真实脸框：① 算小窗尺寸 ② 挑「全片统一侧向」，别让图忽左忽右
    # 量脸：批量 + 时间轴换算（2026-11-23 修）
    # ① target_in 是**成片时间**，抽帧要抽**原片**。剪过气口时两者不等长，
    #    直接拿 target_in 抽原片会抽到别的画面，脸框自然量错——这是「有时挡有时不挡」的另一半原因。
    # ② 逐条 probe_face_box 只走纯 PIL 肤色法，暖光/侧脸/肤色背景时经常漏检；
    #    改成走 avoid_faces.detect_at（YuNet 优先、带缓存），漏检率明显低。
    _keep = getattr(args, "trim_keep", []) or []
    faces = [None] * len(items)
    _need_face = []
    for _i, it in enumerate(items):
        _layout = str(it.get("layout") or args.insert_layout or "auto").lower()
        if _layout == "auto" and args.main_video and not args.no_auto_fit:
            _need_face.append(_i)
    if _need_face:
        _src_t = [to_source_time(float(items[_i]["target_in"]), _keep) for _i in _need_face]
        _boxes = detect_faces_batch(Path(args.main_video).resolve(), _src_t,
                                    args.width, args.height)
        for _i, _st in zip(_need_face, _src_t):
            faces[_i] = _boxes.get(round(_st, 2))
        _miss = [_i for _i in _need_face if faces[_i] is None]
        if _miss:
            warnings.append(
                "第" + "、".join(str(_i + 1) for _i in _miss) + "条没量到脸框："
                "这些图按「脸在中上部」的保守位置避让（不会放飞，但也可能偏保守）")
        if _keep:
            warnings.append(f"已按 时间映射 把 {len(_src_t)} 个插入点换算回原片时间再抽帧"
                            f"（剪过气口的片必须换算，否则量到的是别的画面）")
    # 全片只算一次：所有图同宽同落点（单张各自算会因素材像素不同而大小不一）
    #
    # v2.36 起 auto 按素材类型分（用户要求）：
    #   视频片段 → fullscreen 铺满：画面整体切走、声音继续，医生不在画面里，不存在盖脸
    #   图片/科普卡 → window 小窗：叠在医生画面一角，必须避脸、不压字幕
    # 任务单里写了 layout 的仍以任务单为准（window/fullscreen 都能覆盖）。
    win_pos = [i for i, it in enumerate(items)
               if insert_wants_window(it, str(args.insert_layout))]
    win_pos = [i for i in win_pos if insert_layout_for(items[i], str(args.insert_layout)) != "ref"]
    ref_pos = [i for i, it in enumerate(items)
               if insert_layout_for(it, str(args.insert_layout)) == "ref"]

    classic_win_pos = [i for i, it in enumerate(items)
                       if insert_layout_for(it, str(args.insert_layout)) in ("window", "pip")]
    win_pos = classic_win_pos
    clips_win, win_side, win_err = (None, None, None)
    clip_map = {}
    # ★ 分辨率必须在算窗口**之前**补齐。
    # 2026-11-23 用户报「图片有时挡脸有时不挡」，根因就在这里：
    # 原来补齐写在下面（算完窗口之后），于是 plan_windows 收到 source_resolution=None
    # → 直接返回 None（"缺源分辨率"）→ 代码判定「这些图已退回铺满」→ 图片整屏盖住医生。
    # 只要任务单漏填任意一张图的分辨率，**整批图片全部铺满挡脸**；填了的批次走小窗没事。
    # 这就是「有时候挡、有时候不挡」的由来，跟图片规格本身无关，是「漏填 → 全退铺满」。
    if not args.no_auto_fit:
        _need_res = sorted(set(ref_pos) | set(win_pos))
        for _i in _need_res:
            if items[_i].get("source_resolution"):
                continue
            _new_src, _res = normalize_image_source(
                items[_i], project, getattr(args, "ffmpeg", "") or ffmpeg or "")
            if _res:
                if _new_src and _new_src != items[_i].get("source"):
                    items[_i]["source"] = _new_src
                    warnings.append(f"第{_i + 1}条 已转 PNG 并回写分辨率 {_res}：{_new_src}")
                items[_i]["source_resolution"] = _res
                warnings.append(f"第{_i + 1}条 任务单缺分辨率，已按素材实际尺寸补为 {_res}")
            else:
                warnings.append(f"第{_i + 1}条 读不出素材宽高：将退回铺满，可能盖住医生脸，需人工确认")
    # 图片先试样板版式（ref，50% 画宽）；放不下（遮脸/压免责）再退回 window
    if not args.no_auto_fit and ref_pos:
        clips_ref, _, ref_err = plan_windows(
            [items[i].get("source_resolution") for i in ref_pos],
            [faces[i] for i in ref_pos], args.width, args.height, mode="ref")
        if clips_ref:
            clip_map = {i: clips_ref[k] for k, i in enumerate(ref_pos)}
            for i in ref_pos:
                clip_map[i]["layout_source"] = "ref_card"
        else:
            warnings.append(f"样板版式放不下（{ref_err}）：图片改走自动小窗")
            win_pos = sorted(win_pos + ref_pos)
    if (not args.no_auto_fit and win_pos
            and str(args.insert_layout).lower() != "fullscreen"):
        clips_win, win_side, win_err = plan_windows(
            [items[i].get("source_resolution") for i in win_pos],
            [faces[i] for i in win_pos], args.width, args.height,
            mode="window")
        if clips_win is None:
            warnings.append(f"自动小窗未成立（{win_err}）：这些图已退回铺满，交付前必须人工确认是否遮脸")
        else:
            clip_map.update({i: clips_win[k] for k, i in enumerate(win_pos)})
    for i, it in enumerate(items, 1):
        src = resolve_source(project, it.get("source", ""))
        row = {
            "index": i,
            "type": it.get("type"),
            "source": str(src),
            "material_type": "video" if it.get("type") == "video" else "photo",
            "target_timerange_us": [int(round(float(it["target_in"]) * 1_000_000)),
                                    int(round(float(it["duration"]) * 1_000_000))],
            "volume": 0,
            "track": INSERT_TRACK,
        }
        if it.get("type") == "video":
            sin, sout = float(it["source_in"]), float(it["source_out"])
            row["source_timerange_us"] = [int(round(sin * 1_000_000)),
                                          int(round((sout - sin) * 1_000_000))]
            if args.motion_check:
                row["motion"] = check_motion(ffmpeg, src, sin, float(it["duration"]))
                if row["motion"]["status"] == "static":
                    warnings.append(f"第{i}条 {src.name} 相邻两帧相同，疑似静帧，需人工确认")
            if it.get("source_fps") and abs(float(it["source_fps"]) - args.fps) > 0.05:
                warnings.append(
                    f"第{i}条 {src.name} 源帧率 {it['source_fps']}fps 与工程 {args.fps}fps 不一致，"
                    "可能出现 judder，需登记待补项（帧率规则尚未写入规范层）")

        # 布局：口播医生的脸不能被插入素材盖住。auto = 视频铺满、图片走小窗（v2.36）；
        # window = 不量脸、只避标题/字幕/免责；fullscreen = 整屏铺满
        if not args.no_auto_fit:
            # 补遗 §4：读不到宽高就自动转 PNG 并回写，绝不把「image width 为空」推给剪映
            if not it.get("source_resolution"):
                _new_src, _res = normalize_image_source(
                    it, project, getattr(args, "ffmpeg", "") or "")
                if _res:
                    if _new_src != it.get("source"):
                        it["source"] = _new_src
                        src = project / _new_src if not Path(_new_src).is_absolute() else Path(_new_src)
                        warnings.append(f"第{i}条 已转 PNG 并回写分辨率 {_res}：{_new_src}")
                    it["source_resolution"] = _res
            res = it.get("source_resolution")
            layout = insert_layout_for(it, str(args.insert_layout))
            if layout == "fullscreen" or (i - 1) not in clip_map:
                row["fit_scale"] = fit_scale(res, args.width, args.height)
                row["layout"] = "fullscreen"
                if row["fit_scale"] is None:
                    warnings.append(f"第{i}条 {src.name} 缺源分辨率，未计算自适应缩放，需在剪映手动铺满")
                if it.get("type") == "video":
                    # 字幕轨在最上层，铺满的视频会衬在字幕下面——字幕有描边能读，
                    # 但素材底部若本身有文字/关键信息会被压住，这里登记让人过一眼。
                    warnings.append(
                        f"第{i}条 {src.name} 视频铺满：字幕会叠在画面上，"
                        f"请确认素材底部没有关键信息被字幕压住")
            elif (i - 1) in clip_map:
                row["clip"] = clip_map[i - 1]
                row["clip"]["face_box"] = ([int(round(v)) for v in faces[i - 1]]
                                           if faces[i - 1] else None)
                row["layout"] = "window"
                if row["clip"]["size_px"][0] < 0.22 * args.width:
                    warnings.append(f"第{i}条 {src.name} 小窗宽 {row['clip']['size_px'][0]}px "
                                    f"不足画宽 22%，偏小，建议换更干净的素材或缩短时长")
            else:
                row["fit_scale"] = fit_scale(res, args.width, args.height)
                row["layout"] = "fullscreen"
                if row["fit_scale"] is None:
                    warnings.append(f"第{i}条 {src.name} 缺源分辨率，未计算自适应缩放，需在剪映手动铺满")
        probes.append(row)

    # 主视频（口播原片）协同：探测真实参数并决定最终时间轴
    main_info, timeline = None, None
    if args.main_video:
        main_path = Path(str(args.main_video)).resolve()
        if not main_path.is_file():
            return {"ok": False, "stage": "main_video",
                    "error": f"主视频不存在：{main_path}"}, [f"主视频不存在：{main_path}"]
        main_info = probe_main_video(main_path, fflocate.find("ffprobe"))
        timeline = resolve_timeline(plan, main_info, items, args, events)
        warnings.extend(timeline["warnings"])

    stage = []
    if args.main_video:
        stage.append({"track": MAIN_TRACK, "type": "video", "source": str(Path(args.main_video).resolve())})
    stage.append({"track": INSERT_TRACK, "type": "video/photo", "segments": len(items)})
    if args.srt:
        stage.append({"track": SUBTITLE_TRACK, "type": "srt", "source": str(Path(args.srt).resolve())})
    elif args.main_video:
        warnings.append("未提供 --srt：完整工程仍需字幕轨，当前仅主视频 + 插入素材两层")

    warnings.append("剪映 11.7 已实测会打开并加密保存本脚本产出的明文工程；换机仍需按"
                    " 剪映打开验证.md 人工确认一次")
    warnings.append("pyJianYingDraft 不生成 root_meta_info.json；若剪映首页看不到新工程，"
                    "需按 environment.md 的注册步骤处理或由剪映扫描目录发现")
    return {"ok": timeline is None or timeline["ok"],
            "mode": "dry-run" if not args.build else "build",
            "canvas": {"width": args.width, "height": args.height, "fps": args.fps},
            "draft_name": args.draft_name, "drafts_dir": str(args.drafts_dir or ""),
            "track_order_bottom_to_top": [s["track"] for s in stage],
            "main_video": main_info, "timeline": timeline,
            "segments": probes, "warnings": warnings}, warnings


# ffprobe / pyJianYingDraft 读不出宽高的图片格式。实测 webp 会报
# 「invalid TIFF header in EXIF data」→ `媒体字段 'image width' 为空` → 整条构建失败
# （丙医生批次 B05）。构建前统一转成 PNG，避免在第三方库里踩格式坑。
_NORMALIZE_EXT = {".webp", ".avif", ".heic", ".heif", ".jfif"}


def normalize_media(src: Path) -> Path:
    """webp/avif 等格式转 PNG（临时文件），已经是标准格式的原样返回。"""
    if src.suffix.lower() not in _NORMALIZE_EXT:
        return src
    try:
        from PIL import Image
    except ImportError:
        return src
    try:
        out = Path(tempfile.gettempdir()) / f"_norm_{abs(hash(str(src))):x}{src.stem[:12]}.png"
        if not out.is_file():
            Image.open(src).convert("RGBA").save(out)
        return out
    except Exception:  # noqa: BLE001 - 转不了就原样用，让上层报更明确的错
        return src


def do_build(project: Path, plan: dict, items: list, args, build: dict) -> tuple:
    # 先做不依赖第三方库的快速失败校验，避免「缺库」掩盖真正的路径/覆盖问题
    drafts_dir = Path(str(args.drafts_dir)).resolve()
    if not drafts_dir.is_dir():
        return {"ok": False, "error": f"剪映草稿目录不存在：{drafts_dir}",
                "hint": "用 --drafts-dir 指定真实草稿目录；本机实测为 D:/programs/JianyingPro Drafts"}, 2
    name = str(build["draft_name"])
    target = drafts_dir / name
    if target.exists() and not args.allow_replace:
        return {"ok": False, "error": f"同名工程已存在，按红线「版本不覆盖」拒绝写入：{target}",
                "hint": "换一个 --draft-name，或显式 --allow-replace（会先删除同名目录，谨慎）"}, 2

    try:
        import pyJianYingDraft as jy
    except ImportError as exc:
        return {"ok": False, "error": "缺少 pyJianYingDraft，无法构建剪映工程",
                "install": "python -m pip install pyJianYingDraft",
                "detail": str(exc)}, 2

    try:
        folder = jy.DraftFolder(str(drafts_dir))
        script = folder.create_draft(name, args.width, args.height, fps=args.fps,
                                     allow_replace=args.allow_replace)
        sec = jy.SEC
        notes = []

        # 1) 主视频轨（可选）：底层
        if args.main_video:
            main = Path(args.main_video).resolve()
            if not main.is_file():
                return {"ok": False, "error": f"主视频不存在：{main}"}, 2
            tl = build.get("timeline") or {}
            want = float(tl.get("final_duration") or 0)
            if want <= 0:  # 没有 timeline（例如未启用 ffprobe 的降级路径）时仍给明确兜底
                dur = ffprobe_duration(main, fflocate.find("ffprobe"))
                final = float(plan.get("delivery", {}).get("final_duration") or 0)
                want = min([x for x in (dur, final) if x and x > 0], default=0.0)
            if want <= 0:
                return {"ok": False,
                        "error": "无法确定主视频时长：请填 delivery.final_duration 或安装 ffprobe"}, 2
            # 按视频流上限夹紧：容器时长含音频尾巴，直接铺会被判越界
            vdur = ffprobe_video_duration(main, fflocate.find("ffprobe"))
            if vdur and vdur > 0 and vdur < want:
                safe = round(max(0.0, vdur - 0.002), 3)
                notes.append(f"主视频轨按视频流 {vdur}s 铺（声明 {want}s，"
                             f"音频尾巴 {round(want - vdur, 3)}s 不入轨）")
                want = safe
            main_ref = script.append_track(jy.TrackSpec(jy.TrackType.video, name=MAIN_TRACK))
            script.add_segment(
                jy.VideoSegment(jy.VideoMaterial(str(main), material_name=main.name),
                                jy.Timerange(0, int(round(want * sec))),
                                source_timerange=jy.Timerange(0, int(round(want * sec))),
                                volume=1.0),
                main_ref)
            notes.append(f"主视频轨 {want}s（{main.name}，片尾清理后时长）")
            if tl.get("trim_tail"):
                notes.append(f"按 plan.delivery.final_duration 裁掉片尾 {tl['trim_tail']}s")

        # 2) 插入素材轨：位于主视频之上
        insert_ref = script.append_track(jy.TrackSpec(jy.TrackType.video, name=INSERT_TRACK))
        built = []
        for i, it in enumerate(items, 1):
            src = resolve_source(project, it.get("source", ""))
            src = normalize_media(Path(src))
            mat = jy.VideoMaterial(str(src), material_name=src.name)
            target_tr = jy.Timerange(int(round(float(it["target_in"]) * sec)),
                                     int(round(float(it["duration"]) * sec)))
            kwargs = {"volume": 0.0}
            if it.get("type") == "video":
                sin = float(it["source_in"])
                kwargs["source_timerange"] = jy.Timerange(
                    int(round(sin * sec)),
                    int(round((float(it["source_out"]) - sin) * sec)))
            if not args.no_auto_fit:
                layout = str(it.get("layout") or args.insert_layout or "auto").lower()
                if layout != "fullscreen":
                    face = None
                    if layout == "auto" and args.main_video:
                        face = probe_face_box(fflocate.find("ffmpeg"), Path(args.main_video).resolve(),
                                              float(it["target_in"]), args.width, args.height)
                    clip = auto_window_clip(it.get("source_resolution"), args.width, args.height, face)
                    if clip:
                        kwargs["clip_settings"] = jy.ClipSettings(scale_x=clip["scale_x"],
                                                                  scale_y=clip["scale_y"],
                                                                  transform_x=clip["transform_x"],
                                                                  transform_y=clip["transform_y"])
                if "clip_settings" not in kwargs:      # fullscreen 或找不到空位
                    scale = fit_scale(it.get("source_resolution"), args.width, args.height)
                    if scale:
                        kwargs["clip_settings"] = jy.ClipSettings(scale_x=scale, scale_y=scale)
            script.add_segment(jy.VideoSegment(mat, target_tr, **kwargs), insert_ref)
            built.append({"index": i, "source": src.name, "type": it.get("type"),
                          "target_in": it["target_in"], "duration": it["duration"],
                          "volume": 0})
        notes.append(f"插入素材轨 {len(built)} 段（全部静音、独立轨）")

        # 3) 字幕轨（可选）：最上层，避免被插入素材盖住
        if args.srt:
            srt = Path(args.srt).resolve()
            if srt.is_file():
                script.import_srt(str(srt), SUBTITLE_TRACK)
                notes.append(f"字幕轨由 SRT 导入（{srt.name}）")
            else:
                notes.append(f"警告：SRT 不存在，已跳过字幕轨：{srt}")

        script.save()
    except Exception as exc:  # noqa: BLE001 - 构建失败必须给出明确原因而非堆栈
        return {"ok": False, "error": f"构建剪映工程失败：{type(exc).__name__}: {exc}",
                "hint": "常见原因：素材编解码无法探测、时间越界、同名工程冲突"}, 2

    content = target / "draft_content.json"
    report_dir = project / "输出" / "工程构建"
    report_dir.mkdir(parents=True, exist_ok=True)
    if content.exists():
        (report_dir / "draft_content_明文备份.json").write_bytes(content.read_bytes())

    # 回读校验：确认写进去的确实是视频素材 + 源入出点 + 静音
    audit = {"ok": False, "reason": "未生成 draft_content.json"}
    try:
        data = json.loads(content.read_text(encoding="utf-8"))
        tracks = data.get("tracks", [])
        videos = data.get("materials", {}).get("videos", [])
        segs = [s for t in tracks if t.get("name") == INSERT_TRACK for s in t.get("segments", [])]
        audit = {
            "ok": True,
            "tracks": [{"name": t.get("name"), "type": t.get("type"),
                        "segments": len(t.get("segments", []))} for t in tracks],
            "insert_segments": len(segs),
            "all_muted": all(s.get("volume") == 0 for s in segs),
            "all_have_source_timerange": all(bool(s.get("source_timerange")) for s in segs),
            "materials": [{"type": v.get("type"), "name": v.get("material_name")}
                          for v in videos],
            "note": "明文回读仅证明工程结构正确；剪映能否打开、是否可编辑仍需人工确认",
        }
    except (OSError, ValueError) as exc:
        audit = {"ok": False, "reason": str(exc)}

    return {"ok": True, "mode": "build", "draft_dir": str(target),
            "draft_content": str(content), "notes": notes, "audit": audit,
            "files": ["输出/工程构建/构建计划.json", "输出/工程构建/构建报告.json",
                      "输出/工程构建/draft_content_明文备份.json",
                      "输出/工程构建/剪映打开验证.md"]}, 0


def write_verify_md(path: Path, build: dict, report: dict) -> None:
    draft = report.get("draft_dir") or "<尚未构建>"
    lines = [
        "# 剪映工程打开验证（人工，必做）", "",
        "> 本脚本只保证「明文工程结构正确」，不保证剪映 11.7 能打开。",
        "> 现存工程是加密 `draft_content.json`，本脚本产出的是明文工程，两者兼容性需实测一次。", "",
        "## 工程位置", "", f"- `{draft}`", "",
        "## 验证步骤", "",
        "1. 完全退出剪映（运行中热改草稿索引会被覆盖）；",
        "2. 重新打开剪映，看首页是否出现该工程；看不到 → 检查 `root_meta_info.json` 注册或让剪映扫描草稿目录；",
        "3. 打开工程，确认时间线上有独立轨道：",
        "   " + " → ".join(build.get("track_order_bottom_to_top", []) or ["插入素材"]),
        "4. 逐个拖动播放插入点，确认**画面会动**（不是静帧）、已静音、没有盖住字幕与顶标题；",
        "5. 确认素材路径没有红色缺失提示；缩放铺满、无黑边、没有压住医生脸；",
        "6. 若剪映保存后把明文工程重新加密，属正常；回读验收按 environment.md 的双路径方案处理。", "",
        "## 若打不开", "",
        "- 先用剪映自带「导入草稿」或复制目录到草稿根路径重试；",
        "- 仍失败：说明 11.7 只接受加密工程，需要阶段 0 的「回读/写入双路径」方案，",
        "  即改由 `jy_tools.py` 适配层在加密前写入，或改用剪映界面手动导入 SRT/素材。",
        "- **不要**用本脚本去改写任何已有工程目录。", "",
        "## 本次构建警告", "",
    ]
    for w in build.get("warnings", []):
        lines.append(f"- {w}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="把插入点写成剪映草稿工程（阶段 2 适配层）")
    ap.add_argument("--project", required=True, help="项目目录（含 输出/剪辑任务单.json）")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只出构建计划（默认）")
    mode.add_argument("--build", action="store_true", help="真正写入剪映草稿目录")
    ap.add_argument("--drafts-dir", help="剪映草稿根目录；默认读 plan.json 的 delivery.draft_dir")
    ap.add_argument("--draft-name", help="新工程名；默认读 plan.json 的 delivery.draft_name")
    ap.add_argument("--main-video", help="可选：主视频（口播原片）路径，用于建底层视频轨")
    ap.add_argument("--srt", help="可选：字幕 SRT，用于建最上层字幕轨")
    ap.add_argument("--width", type=int, default=DEFAULT_W)
    ap.add_argument("--height", type=int, default=DEFAULT_H)
    ap.add_argument("--fps", type=int, default=DEFAULT_FPS)
    ap.add_argument("--no-auto-fit", action="store_true", help="不按源分辨率计算 cover 缩放")
    ap.add_argument("--no-align-subtitle", action="store_true",
                    help="不把图片插入对齐到所在字幕句（默认对齐：图与字幕同时出现、同时消失）")
    ap.add_argument("--subtitles", default="",
                    help="字幕文件（json 或 srt）；缺省自动找 输出/字幕/字幕.json")
    ap.add_argument("--trim-map", default="",
                    help="apply_trim 输出的 时间映射.json：插入点 target_in 是成片时间，"
                         "量脸要换算回原片时间；不给则假定没剪过气口")
    ap.add_argument("--insert-layout", choices=["auto", "window", "fullscreen", "ref"], default="auto",
                    help="插入素材布局：auto=抽帧量脸、自动缩到不遮脸不压字的空位（默认）；"
                         "ref=复刻参考样片（图宽 50%% 画宽、水平居中、顶边 59.1%%、直角硬切）；"
                         "window=只避标题/字幕/免责；fullscreen=整屏铺满（会盖住医生的脸）")
    ap.add_argument("--no-motion-check", action="store_true", help="跳过相邻帧动态性校验")
    ap.add_argument("--asr-words", default="",
                    help="词级时间戳 JSON；缺省自动找 输出/气口与重复/words_trimmed.json 或 输出/asr-words.json")
    ap.add_argument("--allow-replace", action="store_true",
                    help="允许覆盖同名工程（默认禁止，红线：版本不覆盖）")
    args = ap.parse_args()
    args.motion_check = not args.no_motion_check
    # 插入点是成片时间，量脸要换算回原片时间；没给映射就当作没剪过气口
    args.trim_keep = load_trim_keep(getattr(args, "trim_map", "") or "")

    project = Path(args.project).resolve()
    plan_path = project / "输出" / "剪辑任务单.json"
    try:
        plan = read_json(plan_path)
    except ValueError as exc:
        return emit({"ok": False, "error": str(exc)}, 2)
    if not isinstance(plan, dict):
        return emit({"ok": False, "error": f"缺任务单：{plan_path}"}, 2)

    # 复用阶段 1 门禁：授权/时长/静音/源余量/KEYWORD_CUT_V1 词边界切入/零重叠/不重复，任一不过即停
    subs = read_json(project / "输出" / "字幕" / "字幕.json", {}) or {}
    events = subs.get("events", []) or []
    # 门禁串联：字幕质检未通过时，其时间轴不可用于插入点选段与工程构建。
    # 真实项目实测：逐字稿 91.19% 匹配率会触发 needs_review，此前会被静默放行。
    sub_qc = read_json(project / "输出" / "字幕" / "字幕_质检.json", {}) or {}
    _qc_pass = bool(sub_qc.get("pass", False))
    _qc_status = str((sub_qc.get("alignment") or {}).get("status") or "").lower()
    qc_notes = []
    if not _qc_pass:
        # 区分「需要看一眼」和「真错」：
        #   needs_review = 逐字稿↔ASR 有若干处差异（同音/多字/漏字），时间轴已强制对齐，
        #                  字幕可用、只是个别字的时间靠插值 —— **不该禁止出工程**。
        #   fail         = 完全对不上（no asr / 覆盖率不足），这才是真错。
        # 2026-12-03 实测：一条 70s 片子 34 处插值（11.5%）被判 needs_review →
        # 整条不出工程，用户要的是「先出工程，字幕人工再调」。
        if _qc_status in ("needs_review", "needsreview", "review"):
            qc_notes.append(
                "字幕质检为 needs_review（插值/同音差异），已放行出工程；"
                "字幕文本与时间轴可用，个别字时间靠推算")
        else:
            return emit({"ok": False, "stage": "subtitle_qc",
                         "error": f"字幕质检未通过（{_qc_status or 'FAIL'}），"
                                  "禁止用未校准时间轴生成插入点与工程",
                         "hint": "先跑 build_subtitles.py 修正逐字稿↔ASR 差异；确需放行须人工逐条核对后"
                                 "用 --allow-interpolation N 重生成字幕"}, 2)
    if qc_notes:
        # 放行必须留痕（main 里既没有 warnings 也没有 report，只能打到 stderr）
        print("[字幕质检] " + "；".join(qc_notes), file=sys.stderr)
    # 锚点：优先用词级时间戳（真实语音句末），字幕只提供文本。
    # 字幕错位时插入点不再跟着错 —— 这是「画面和说话对不上」的根因修复。
    words_path = Path(args.asr_words).expanduser() if args.asr_words else None
    if words_path is None:
        for cand in (project / "输出" / "气口与重复" / "words_trimmed.json",
                     project / "输出" / "asr-words.json"):
            if cand.is_file():
                words_path = cand
                break
    words_anchor = load_words(words_path) if words_path else []
    if not words_anchor:
        # 传进来的词表是**空壳**时逐级换备用：
        # match_and_prepare 产的 asr-words.json 可能是 0 个词（实测乙医生批次就是空的），
        # load_words 返回 []，word_bounds 于是退化成「用字幕句首当边界」——
        # 而插入点来自剪后词表的真实词边界（3.34s），两边对不上，
        # 整批被判「KEYWORD_CUT_V1 未通过」不许建工程（2026-11-26 排查到此）。
        for _cand in (project / "输出" / "气口与重复" / "words_trimmed.json",
                      project / "输出" / "asr-words.json"):
            if not _cand.is_file() or _cand == words_path:
                continue
            words_anchor = load_words(_cand)
            if words_anchor:
                words_path = _cand
                break
    # 图片与字幕对齐（在门禁之前做，否则门禁校验的还是旧时间）
    # 注意：说明只能走 stderr —— stdout 是给调用方解析的 JSON，多打一行就整段解析失败
    # （自测 17–20 就是这么挂的）。
    align_notes = []
    _items_ref = plan.get("assets", {}).get("insert_points") or []
    if _items_ref and not getattr(args, "no_align_subtitle", False):
        _subs = load_subtitles(project, getattr(args, "subtitles", "") or "")
        if _subs:
            # 原地改 plan 里的对象：门禁读的是 plan，只有改plan它才看得到新时间
            align_to_subtitles(_items_ref, _subs, word_starts=[
                float(w.get("start")) for w in words_anchor
                if w.get("start") is not None])
            # 对齐会重写 target_in，带出两个副作用，必须在门禁前收口：
            #   ① 相邻两条被对齐到同一时刻 → 「同轨插入区间存在重叠」
            #   ② 落点不在词边界 → 「KEYWORD_CUT_V1 未通过」
            # 先吸附词边界（1 秒内），再去重叠（保留先出现的）。
            # 记下对齐前时间：对齐把人挤到一起时回退用（丢弃会少点位，见下面的注释）
            for _x in _items_ref:
                _x["_orig_target_in"] = float(_x.get("target_in") or 0)
            _bounds = sorted({round(float(w.get("start")), 3) for w in words_anchor
                              if w.get("start") is not None})
            if _bounds:
                for _x in _items_ref:
                    _t0 = float(_x.get("target_in") or 0)
                    if _t0 <= 0.01:      # 片头卡不吸（本来就在第一句之前）
                        continue
                    _near = min(_bounds, key=lambda b: abs(b - _t0))
                    if abs(_near - _t0) <= 1.0:
                        _x["target_in"] = round(_near, 3)
            _last_end = -1.0
            for _x in sorted(_items_ref, key=lambda y: float(y.get("target_in") or 0)):
                _tx = float(_x.get("target_in") or 0)
                _dur_x = float(_x.get("duration") or 0)
                if _tx < _last_end - 1e-6:
                    # 回退，不丢弃。丢弃会直接把点位数量砍掉（实测 21 → 18，
                    # 密度永远达不到 asset-density 的每 30 秒 5 图 + 2 视频），
                    # 而回退只是放弃这一次对齐，点位仍在、素材仍在。
                    _orig = float(_x.get("_orig_target_in") or _tx)
                    if _orig >= _last_end - 1e-6:
                        align_notes.append(
                            f"{_tx:.2f}s 对齐后与前一条重叠，回退到原时间 {_orig:.2f}s"
                            f"（{_x.get('semantic_anchor')}）")
                        _x["target_in"] = round(_orig, 3)
                        _tx = _orig
                    else:
                        align_notes.append(
                            f"{_tx:.2f}s 对齐后重叠且原时间也重叠，保持对齐时间"
                            f"（{_x.get('semantic_anchor')}），交给构建门禁判")
                _last_end = max(_last_end, _tx + _dur_x)
            for _x in _items_ref:
                _x.pop("_orig_target_in", None)
            _tm = {id(x) for x in _items_ref}
            for _it in _items_ref:
                if _it.get("aligned_subtitle"):
                    align_notes.append(
                        f"{str(_it.get('source'))[-24:]} 对齐字幕「"
                        f"{str(_it['aligned_subtitle'])[:14]}」→ "
                        f"{float(_it.get('target_in') or 0):.2f}s/"
                        f"{float(_it.get('duration') or 0):.2f}s")
            for _n in align_notes:
                print(f"  · {_n}", file=sys.stderr)
            # 对齐结果必须写回任务单：build_full_draft 的门禁读的是任务单里的插入点，
            # 只改内存里的 plan 会让它拿旧时间去校验，一律判「插入点质检未通过」。
            try:
                _card_p = project / "输出" / "剪辑任务单.json"
                if _card_p.is_file():
                    _card = read_json(_card_p) or {}
                    _by_src = {str(x.get("source")): x for x in _items_ref}
                    for _p in ((_card.get("assets") or {}).get("insert_points") or []):
                        _s = _by_src.get(str(_p.get("source")))
                        if _s:
                            _p["target_in"] = _s.get("target_in")
                            _p["duration"] = _s.get("duration")
                            if _s.get("aligned_subtitle"):
                                _p["aligned_subtitle"] = _s["aligned_subtitle"]
                    _card_p.write_text(json.dumps(_card, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
            except (OSError, ValueError) as _exc:      # noqa: BLE001 - 写不进去不该挡住出稿
                print(f"  · 对齐结果写回任务单失败：{_exc}", file=sys.stderr)
        else:
            align_notes = ["没读到字幕时间轴，图片插入点保持原时间"]
            print("  · " + align_notes[0], file=sys.stderr)

    gate = verify(project, plan, events, 3, words_anchor)
    # 质检结果落盘：build_full_draft 的门禁读的是 输出/insert_points_质检.json，
    # 这里只算不写的话，它拿到的是配片阶段的旧结果（对齐前后时间不同），
    # 于是「插入点质检 ok」永远 false —— 整批卡在这一格。
    try:
        (project / "输出" / "insert_points_质检.json").write_text(
            json.dumps(gate, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    if not gate["ok"]:        return emit({"ok": False, "stage": "verify",
                     "error": "插入点质检未通过，禁止构建工程（先跑 select_inserts.py --verify）",
                     "failed_checks": gate["failed_checks"]}, 2)
    items = _items_ref
    if not items:
        return emit({"ok": False, "error": "任务单里没有 insert_points，先跑 select_inserts.py --scan/--apply"}, 2)

    delivery = plan.get("delivery", {}) or {}
    args.drafts_dir = args.drafts_dir or delivery.get("draft_dir") or ""
    args.draft_name = args.draft_name or delivery.get("draft_name") \
        or f"{project.name}-插入片段"
    # 主视频可由任务单驱动（delivery.main_video），CLI 优先
    args.main_video = args.main_video or delivery.get("main_video") or None
    if not args.srt:
        auto_srt = project / "输出" / "字幕" / "字幕.srt"
        args.srt = str(auto_srt) if args.main_video and auto_srt.exists() else None

    out_dir = project / "输出" / "工程构建"
    out_dir.mkdir(parents=True, exist_ok=True)
    build, warnings = build_plan(project, plan, items, args, events)
    if not build.get("ok"):
        (out_dir / "构建计划.json").write_text(
            json.dumps(build, ensure_ascii=False, indent=2), encoding="utf-8")
        return emit({"ok": False, "stage": build.get("stage", "timeline"),
                     "error": build.get("error") or "原片与字幕/插入点时间轴不一致，禁止构建工程",
                     "timeline": build.get("timeline"),
                     "hint": "核对 delivery.final_duration 与片尾清理/节奏压缩后的时间轴；"
                             "计划已写入 输出/工程构建/构建计划.json"}, 2)
    build["gate"] = {"ok": True, "count": gate["count"], "checks": gate["checks"]}
    if align_notes:
        build["subtitle_alignment"] = align_notes
    build["sentence_boundaries"] = len(boundary_times(events))
    (out_dir / "构建计划.json").write_text(
        json.dumps(build, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.build and not args.drafts_dir:
        return emit({"ok": False, "error": "--build 需要 --drafts-dir（或任务单 delivery.draft_dir）",
                     "hint": "本机实测草稿目录：D:/programs/JianyingPro Drafts"}, 2)

    report, code = (do_build(project, plan, items, args, build) if args.build else
                    ({"ok": True, "mode": "dry-run", "draft_dir": None,
                      "notes": ["仅生成构建计划，未写任何工程"], "audit": None,
                      "files": ["输出/工程构建/构建计划.json", "输出/工程构建/剪映打开验证.md"]}, 0))
    build["report"] = report
    (out_dir / "构建计划.json").write_text(
        json.dumps(build, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "构建报告.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    write_verify_md(out_dir / "剪映打开验证.md", build, report)

    if not report.get("ok"):
        # do_build 的错误返回里没有 mode 字段，不能用 report["mode"]（否则会崩而不是返回退出码 2）
        summary = {"ok": False, "mode": "build" if args.build else "dry-run", **{
            k: v for k, v in report.items()
            if k in ("error", "install", "detail", "hint")}}
    else:
        summary = {"ok": True, "mode": report["mode"],
                   "draft_dir": report.get("draft_dir"),
                   "segments": len(items), "audit": report.get("audit"),
                   "warnings": warnings,
                   "files": report.get("files")}
    return emit(summary, code)


if __name__ == "__main__":
    raise SystemExit(main())
