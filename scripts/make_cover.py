#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""封面生成（COVER_FROM_THIS_VIDEO_V1 + COVER_STYLE_PROFILE_V1）——
底图必须来自本片抽帧，版式必须跟着**该医生自己的样片封面**走。

两条铁律（2026-11-13 用户两次反馈逼出来的）：
  ① 底图 = 本片抽帧。旧流程把「沿用账号封面模板（只换文案）」排第一，结果 AI 直接拿
     样片封面当底图只改字，还把 300×400 的 3:4 硬拉成 9:16，人像拦腰截断。
  ② 版式 = 该医生样片封面量出来的风格卡，**不是一套模板套所有医生**。同一个部门里
     每位医生各自有封面风格（行数、颜色、字号、有没有玻璃带/色块、要不要下划线都不同），
     2026-11-13 用户原话：「封面主要还是应该以样片封面的风格为主，因为每个同事负责的
     医生不同，他们的封面风格也大不相同」。

所以本脚本分两步：
  analyze：从某位医生的样片封面量出「风格卡」（行数 / 每行颜色 / 字号 / 位置 / 对齐 /
           描边 / 下划线 / 背景条），落成 json，可人工微调后长期复用；
  build  ：按风格卡把本片抽帧渲染成封面。

用法：
  # 1) 先给这位医生量一张风格卡（一个医生只做一次，之后一直复用）
  python make_cover.py analyze --sample-cover 样片/巩树研/口播/封面.jpg \
      --doctor 巩树研 --out 样片/巩树研/封面风格.json

  # 2) 出接触表挑帧
  python make_cover.py contact --video 成片.mp4 --out 输出/封面

  # 3) 按风格卡出图（--style 或 --sample-lib/--doctor 二选一）
  python make_cover.py build --video 成片.mp4 --frame 15.0 \
      --lines "贫血别乱补|真正补铁的是这3种" \
      --style 样片/巩树研/封面风格.json --out 输出/封面/封面.jpg

  # 3') 不想单独存卡：直接把样片封面丢进来，现场量
  python make_cover.py build --video 成片.mp4 --frame 15.0 \
      --lines "贫血别乱补|真正补铁的是这3种" \
      --sample-cover 样片/巩树研/口播/封面.jpg --out 输出/封面/封面.jpg
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover
    print(json.dumps({"ok": False, "error": "需要 Pillow：pip install pillow"}, ensure_ascii=False))
    sys.exit(3)

STYLE_VERSION = "cover_style_profile_v1"

CANVAS = (1080, 1920)
WHITE = (255, 255, 255)
YELLOW = (255, 212, 0)          # #FFD400，团队主色
RED = (255, 59, 48)
INK = (26, 26, 26)
FONT_BAND = 0.975              # 字形带高 / 字号（雅黑粗体实测 0.964–0.988，取 0.975）
FONT_BAND_STROKED = 1.155      # 有 9px 级描边时，带高 ≈ 1.155em（描边上下各占 0.09em）
FACE_SAFE_PX = 45               # 文字与脸之间至少留这么多净空（1080 宽画面上约 4%）
ANALYZE_WIDTH = 540             # 量测时降采样宽度（够准，快 4 倍）

# ---------------------------------------------------------------- 人脸避让（字不许压脸）
#
# 需求（2026-11-13 用户）：「封面的字体不能把人脸遮住」。脸是封面最重要的信息，
# 压住就白做了。口播的人脸位置很稳，但换帧、起身、走近镜头都会挪，所以每次出图
# 都要重新确认一遍，不能只信风格卡。
FACE_AVOID_MODES = ("auto", "off", "strict")
FACE_DETECT_WIDTH = 180         # 检测用的缩略图宽度（纯 Python 连通域，快了 30 倍）
FACE_MIN_CONF = 0.46            # 低于这个把握就不动——宁可漏检，不要瞎挪
# 肤色 Cr 下界。135 是教科书值，但口播医生常用米黄/暖灰背景：实测暖墙 Cr≈134~141、
# 脸 Cr≈148~157，用 135 会把「墙 + 脸 + 头」连成一整片（占画面 35.6%），脸直接漏检。
# 提到 140 后暖墙被剔掉，新图检出 0.864；老帧 0.603 / 老样片 0.688 仍在阈值上。
# 不能提到 145——老帧那位医生肤色偏淡，会掉到 None。140 是三张实测图共同的安全边界。
SKIN_CR_MIN = 140
FACE_MARGIN_TOP = 0.030         # 文字块不许顶到画面上沿（信息流会裁）
FACE_MARGIN_BOTTOM = 0.945      # 底下 5.5% 留给平台 UI
FACE_MAX_SHIFT = 0.100          # auto 模式最多整体挪 10% 画布高（约 192px ≈ 两行字块的高度），
                                # 再多就不是「同一套版式」了；挪不开该换帧
FACE_MARGIN_X = 0.020           # 水平避让时，字离画面左右边至少留 2%
FACE_MAX_SHIFT_X = 0.120        # 水平最多挪 12% 画布宽（约 130px），再多等于换版式

# ---------------------------------------------------------------- 封面配色（行级双色）
#
# 铁律：**封面标题的配色 ≠ 视频字幕的关键词高亮**。
#   视频字幕（剪映 styles.range 分段）是「一句话里把关键词变黄」，因为字幕一秒就过，
#   要靠颜色把注意力钉在那 2–4 个字上；
#   封面是静帧，一眼看全，靠的是**行与行之间的层级**——上行白（主体信息）、
#   下行黄（落点/钩子）。一整行都黄或者一行里半黄半白，缩到信息流 1/4 屏大小就糊了。
#   2026-11-13 用户原话：「封面与视频里面的字幕应该是不一样的，分行白黄分开即可，
#   上行是白色，下行是黄色，不需要像视频字幕一样显示关键词句为黄色」。
#
# 抖音信息流里能站住的封面，配色规律就三条：
#   ① 双色分层，且**只有一行是黄**——两行都黄等于没有重点，全是重点；
#   ② 黄在下——手机信息流从上往下扫，最后一行是眼球落点；上行白起「交代」，下行黄起「钩」；
#   ③ 黄必须在 #FFD400 附近（暖黄、亮、不偏橙不偏绿）+ 黑描边；纯黄 #FFFF00 在
#      缩略图上会发灰，橙黄 #FF9500 会显脏。描边是硬要求：封面底图是不可控的人像白大褂，
#      没有黑边，黄字压白大褂直接消失。
LINE_PALETTE = {
    "enabled": True,
    "mode": "stack",            # stack：按行顺序取色；explicit：逐行照样片；last_accent：末行强调
    "colors": [list(WHITE), list(YELLOW)],
    "accent_rows": "last",      # 三行及以上：白 / 白 / 黄（末行才是钩子）
    "keyword_highlight": False, # 封面默认**不**做行内关键词高亮（那是视频字幕的活）
    "source": "team_default",
    "note": "这是**没有该医生样片时**的团队默认：上行白、下行黄、只有末行黄。"
            "有样片时由 infer_line_palette() 按样片覆写（单色就单色、双色照样片顺序）。",
}

# 兜底风格：没有样片时用（版式近似团队基线，不是任何医生的真实风格）
DEFAULT_STYLE = {
    "version": STYLE_VERSION,
    "measured": False,
    "source": {"sample_cover": None, "kind": "builtin_default"},
    "line_palette": json.loads(json.dumps(LINE_PALETTE)),
    "bands": [
        {"y_ratio": 0.600, "font_ratio": 0.0500, "color": list(WHITE),
         "align": "center", "x_ratio": 0.5, "stroke_ratio": 0.090, "underline": None},
        {"y_ratio": 0.663, "font_ratio": 0.0438, "color": list(YELLOW),
         "align": "center", "x_ratio": 0.5, "stroke_ratio": 0.090,
         "underline": {"color": list(INK), "thickness_ratio": 0.0026, "gap_ratio": 0.027}},
    ],
    "decor": {"type": "white_glass", "top_ratio": 0.580, "height_ratio": 0.135, "alpha": 0.480},
}

FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyhbd.ttc",      # 微软雅黑 粗
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\Dengb.ttf",       # 等线 粗
    r"C:\Windows\Fonts\SimHei.ttf",
    "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
]

COLOR_NAMES = [
    ("黄色", YELLOW), ("白色", WHITE), ("红色", RED), ("黑色", INK),
    ("橙黄", (255, 149, 0)), ("宝蓝", (10, 123, 224)), ("天蓝", (22, 200, 240)),
]


def find_font() -> str:
    for f in FONT_CANDIDATES:
        if Path(f).exists():
            return f
    raise FileNotFoundError("找不到中文字体，请用 --font 指定")


def _ffmpeg() -> str:
    # 盘符不写死：各盘 tools/ffmpeg 由 fflocate 统一扫（PORTABLE_PATHS_V1）
    import fflocate
    p = fflocate.find("ffmpeg")
    if p:
        return p
    raise FileNotFoundError("找不到 ffmpeg（用 --ffmpeg 指定，或设 FFMPEG_HOME 指向 bin）")


def probe_duration(video: Path, ffmpeg_bin: str) -> float:
    ffprobe = str(Path(ffmpeg_bin).with_name("ffprobe.exe")) if ffmpeg_bin.endswith(".exe") else "ffprobe"
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(video)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, check=True).stdout.strip()
        return float(out)
    except Exception:
        return 0.0


def grab_frame(video: Path, at: float, out: Path, ffmpeg_bin: str, width: int = 1080) -> bool:
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg_bin, "-y", "-v", "error", "-ss", f"{at:.3f}", "-i", str(video),
           "-frames:v", "1", "-vf", f"scale={width}:-2", str(out)]
    try:
        subprocess.run(cmd, capture_output=True, timeout=120, check=True)
        return out.exists() and out.stat().st_size > 0
    except Exception:
        return False


def image_signature(path: Path, size: int = 32) -> bytes:
    """把图缩到 32x32 灰度，作为「是不是同一张图」的指纹。"""
    im = Image.open(path).convert("L").resize((size, size), Image.Resampling.BILINEAR)
    return im.tobytes()


def images_too_similar(a: Path, b: Path, tol: float = 3.0) -> tuple:
    """平均绝对像素差 < tol 就认为「底图其实是这张样片」。"""
    ia, ib = image_signature(a), image_signature(b)
    mad = sum(abs(x - y) for x, y in zip(ia, ib)) / len(ia)
    return mad < tol, round(mad, 2)


# ---------------------------------------------------------------- 量测：风格卡

def _load_small(path: Path, width: int = ANALYZE_WIDTH) -> Image.Image:
    im = Image.open(path).convert("RGB")
    w, h = im.size
    if w > width:
        im = im.resize((width, max(2, int(h * width / w))), Image.Resampling.LANCZOS)
    return im


def _row_gradient_scores(im: Image.Image) -> list:
    """逐行打分：梯度 + 行内色差。

    只用「水平梯度」会漏掉一种真实封面：**满幅无描边大字**。字大到一行里几乎全是
    同一种颜色，相邻像素差接近 0（实测黄字 72px 整行梯度只有 0.2），于是整行量不到。
    所以再加一路信号：行内像素与「该行中位色」的色差——文字行必然一半字色一半背景色。
    """
    rgb = im.load()
    g = im.convert("L").load()
    w, h = im.size
    step = 2
    n = max(1, len(range(0, w - 1, step)))
    xs = list(range(0, w, max(1, w // 90)))
    grad, contrast = [], []
    for y in range(h):
        s = 0
        for x in range(0, w - 1, step):
            d = g[x, y] - g[x + 1, y]
            s += d if d >= 0 else -d
        grad.append(s / n)
        cols = [rgb[x, y] for x in xs]
        ref = tuple(sorted(c[i] for c in cols)[len(cols) // 2] for i in range(3))
        contrast.append(sum(abs(c[0] - ref[0]) + abs(c[1] - ref[1]) + abs(c[2] - ref[2])
                            for c in cols) / max(1, len(cols)))
    raw = [gr + 0.05 * ct for gr, ct in zip(grad, contrast)]
    k = 2
    out = []
    for y in range(h):
        lo, hi = max(0, y - k), min(h, y + k + 1)
        out.append(sum(raw[lo:hi]) / (hi - lo))
    return out


def _quant(rgb, bits: int = 4) -> tuple:
    return (rgb[0] >> bits << bits, rgb[1] >> bits << bits, rgb[2] >> bits << bits)


def _lum(c) -> float:
    return c[0] * 0.299 + c[1] * 0.587 + c[2] * 0.114


def _drop_outline(groups: list, keep_ratio: float = 0.55, min_keep: float = 0.40) -> list:
    """从候选色簇里剔掉描边 / 阴影（比字身暗一大截的那些）。

    真实封面（丁医生样片）第二次踩到这个坑：`身体出现4个信号` 这行是白+黄，
    但 9px 黑描边加阴影的面积比字身还大，`_text_color` 老老实实量成了「黑色」，
    多色检测也因为「每列的主导色都是描边」而整行判成单色。

    判据：以最亮簇的亮度为基准，低于 55% 的一律当描边。只排除，不新增。
    两道保护：① 没更亮的簇时不动（整行深色字）；② 排完会削掉 60% 以上前景时不动
    （那是真正的深色字压在浅背景上，不是描边）。
    """
    if len(groups) < 2:
        return groups
    lmax = max(_lum(g["key"]) for g in groups)
    total = sum(g["n"] for g in groups)
    kept = [g for g in groups if _lum(g["key"]) >= lmax * keep_ratio]
    if not kept or sum(g["n"] for g in kept) < total * min_keep:
        return groups
    return kept


def _band_bg_ref(px, w, y0: int, y1: int, h: int) -> tuple:
    """字形带上下方的背景参考色（各通道中位数，抗住个别笔画）。"""
    pad = max(2, int(h * 0.035))
    ys = list(range(max(0, y0 - pad), y0)) + list(range(y1, min(h, y1 + pad)))
    pts = [px[x, y] for y in ys for x in range(0, w, 4)]
    if not pts:
        return (0, 0, 0)
    return tuple(sorted(p[i] for p in pts)[len(pts) // 2] for i in range(3))


def _text_color(px, w, y0: int, y1: int, bg_ref) -> tuple:
    """字形带内的字色：与背景差得最远的那个「大色块」。

    两个坑都踩过：
      ① 旧版取整行出现最多的颜色 —— 整行背景占比更大，红字量成宝蓝、白字量成宝蓝；
      ② 只按单簇取最大 —— 红字被抗锯齿拆成 4 个相近簇（0.13+0.06+0.04+0.02），
         反而输给颜色统一的黑描边（0.17），字色量成了黑色。
    所以先按「距离 < 60 视为同色」聚簇，再比聚合后的面积。
    """
    c = Counter()
    for y in range(y0, y1):
        for x in range(0, w, 2):
            c[_quant(px[x, y])] += 1
    if not c:
        return (255, 255, 255), 1.0, 0.0
    total = sum(c.values())

    groups = []
    for k, n in c.most_common(16):
        for g in groups:
            if sum(abs(a - b) for a, b in zip(k, g["key"])) < 60:
                g["n"] += n
                g["key"] = tuple((g["key"][i] * (g["n"] - n) + k[i] * n) // max(1, g["n"])
                                 for i in range(3))
                break
        else:
            groups.append({"key": k, "n": n})

    far = [g for g in groups if sum(abs(a - b) for a, b in zip(g["key"], bg_ref)) >= 90]
    if not far:
        return (255, 255, 255), 0.0, 0.0
    far = _drop_outline(far)
    far.sort(key=lambda g: -g["n"])
    best = far[0]
    # 精算该色（用聚合后的近似色重新扫一遍，取平均）
    sr = sg = sb = n = 0
    for y in range(y0, y1):
        for x in range(0, w, 2):
            r, g, b = px[x, y]
            if abs(r - best["key"][0]) + abs(g - best["key"][1]) + abs(b - best["key"][2]) < 70:
                sr += r
                sg += g
                sb += b
                n += 1
    color = (sr // n, sg // n, sb // n) if n else best["key"]
    return color, best["n"] / total, sum(g["n"] for g in far) / total


def _max_run(px, w, y0: int, y1: int, color, tol: int = 90) -> float:
    """该色像素在同一行里的最长连续游程 / 画布宽。

    文字笔画连续游程很短（单字宽度量级 ≈ 0.05–0.15w）；一块纯色（人像抠图、
    背景条、色块）会一路连到 0.3w 以上。这是区分「字」和「一块纯色」最便宜的判据。
    """
    worst = 0
    for y in range(y0, y1, 2):
        cur = 0
        for x in range(w):
            r, g, b = px[x, y]
            if abs(r - color[0]) + abs(g - color[1]) + abs(b - color[2]) < tol:
                cur += 1
                if cur > worst:
                    worst = cur
            else:
                cur = 0
    return worst / max(1, w)


def _color_name(rgb) -> str:
    best, dist = "其他", 10 ** 9
    for name, ref in COLOR_NAMES:
        d = sum((a - b) ** 2 for a, b in zip(rgb, ref))
        if d < dist:
            best, dist = name, d
    return best


def _text_extent(px, w, y0: int, y1: int, ink_rgb, tol: int = 60) -> tuple:
    """文字块的左右边界：该行里属于主色的列。"""
    left, right = w, -1
    for x in range(w):
        hit = 0
        for y in range(y0, y1, 2):
            r, g, b = px[x, y]
            if abs(r - ink_rgb[0]) + abs(g - ink_rgb[1]) + abs(b - ink_rgb[2]) < tol:
                hit += 1
        if hit >= max(1, (y1 - y0) // 12):
            left = min(left, x)
            right = max(right, x)
    if right < 0:
        return (0, w - 1)
    return (left, right)


def _row_near(px, x0: int, x1: int, y: int, ref, tol: int = 70) -> float:
    """某一行在文字宽度范围内，有多大比例接近参考色。"""
    tot = cnt = 0
    for x in range(x0, x1 + 1, 3):
        tot += 1
        if sum(abs(a - b) for a, b in zip(px[x, y], ref)) < tol:
            cnt += 1
    return cnt / max(1, tot)


def _solid_row(px, x0: int, x1: int, y: int, bg_ref, text_color) -> tuple:
    """某一行是否是一条「既不是背景、也不是字色」的纯色横条。返回 (颜色, 占比)。"""
    span = max(1, x1 - x0)
    c = Counter()
    for x in range(x0, x1 + 1):
        c[_quant(px[x, y])] += 1
    if not c:
        return None, 0.0
    key, cnt = c.most_common(1)[0]
    ok = (sum(abs(a - b) for a, b in zip(key, bg_ref)) >= 90
          and sum(abs(a - b) for a, b in zip(key, text_color)) >= 60)
    return (key if ok else None), cnt / span


def _find_underline(px, w, x0: int, x1: int, y0: int, y1: int, h: int,
                    bg_ref=(0, 0, 0), text_color=(255, 255, 255)) -> dict | None:
    """找下划线。两种形态都要认，实测样片里都出现过：

      A 紧贴型：线离字底只有几像素，梯度检测会把它并进字形带 → 只能在带内底部找，
        此时线正上方是「字底描边」，所以上方允许是背景**或**深墨色。
      B 分离型：线离字底几十像素（巩树研样片 52px）→ 线自成一个极细的带，
        会被 band 高度下限丢掉 → 要到带外下方 8% 画布高里找，且上下都必须回到背景。
    """
    if x1 - x0 < 8:
        return None
    ink_like = (26, 26, 26)

    # A 紧贴型：在带内自底向上扫
    y = y1 - 1
    limit = max(y0 + 2, y1 - int(h * 0.09))
    while y > limit:
        key, share = _solid_row(px, x0, x1, y, bg_ref, text_color)
        if key and share >= 0.80:
            top = y
            while top - 1 > limit:
                k2, s2 = _solid_row(px, x0, x1, top - 1, bg_ref, text_color)
                if k2 != key or s2 < 0.60:
                    break
                top -= 1
            thick = y - top + 1
            if thick <= max(2, int(h * 0.006)):
                above_ok = (_row_near(px, x0, x1, top - 2, bg_ref) >= 0.5
                            or _row_near(px, x0, x1, top - 2, ink_like) >= 0.5)
                if above_ok:
                    return {"color": list(key),
                            "thickness_ratio": round(thick / h, 4),
                            "gap_ratio": 0.0,
                            "kind": "hugging"}
        y -= 1

    # B 分离型：在带外下方找
    ymax = min(h - 2, y1 + int(h * 0.08))
    for y in range(y1 + 1, ymax):
        key, share = _solid_row(px, x0, x1, y, bg_ref, text_color)
        if not key or share < 0.80:
            continue
        thick = 0
        while thick < max(2, int(h * 0.008)):
            k2, s2 = _solid_row(px, x0, x1, y + thick, bg_ref, text_color)
            if k2 != key or s2 < 0.60:
                break
            thick += 1
        if thick < 1 or thick > max(2, int(h * 0.006)):
            continue
        if _row_near(px, x0, x1, y - 2, bg_ref) < 0.5:
            continue
        if _row_near(px, x0, x1, y + thick + 1, bg_ref) < 0.5:
            continue
        return {"color": list(key),
                "thickness_ratio": round(thick / h, 4),
                "gap_ratio": round((y - y1) / h, 4),
                "kind": "detached"}
    return None


def _find_backdrop(im: Image.Image, bands: list) -> dict:
    """找背景条：半透明白玻璃带 / 实色标题条 / 无。

    做法：逐行取中位色，和「上下 8%~16% 邻域的中位色」比，颜色突变且持续的就是条。
    比旧版「比全图亮」的判据通用——深色宝蓝标题条以前完全量不到。
    """
    w, h = im.size
    px = im.load()
    med = []
    for y in range(h):
        cols = sorted(px[x, y] for x in range(0, w, 4))
        med.append(cols[len(cols) // 2])

    def _ref(y: int) -> tuple:
        ys = (list(range(max(0, y - int(h * 0.16)), max(0, y - int(h * 0.08))))
              + list(range(min(h, y + int(h * 0.08)), min(h, y + int(h * 0.16)))))
        pts = [med[v] for v in ys]
        if not pts:
            return med[y]
        return tuple(sorted(p[i] for p in pts)[len(pts) // 2] for i in range(3))

    diff = [sum(abs(a - b) for a, b in zip(med[y], _ref(y))) for y in range(h)]

    # 连续「明显不同于上下邻域」的区间，取最长
    best, cur = None, None
    thr = 40
    for y, d in enumerate(diff):
        if d > thr and cur is None:
            cur = y
        elif d <= thr and cur is not None:
            if best is None or (y - cur) > (best[1] - best[0]):
                best = (cur, y)
            cur = None
    if cur is not None and (best is None or (h - cur) > (best[1] - best[0])):
        best = (cur, h)

    if not best or (best[1] - best[0]) < h * 0.04:
        return {"type": "none"}
    top, bottom = best
    # 必须盖住至少一行字，否则那是天空/白墙/大片同色背景，不是标题条
    if bands and not any(top - h * 0.01 <= b["y_ratio"] * h <= bottom + h * 0.01 for b in bands):
        return {"type": "none"}

    inside = [med[y] for y in range(top, bottom)]
    avg = tuple(sum(p[i] for p in inside) // len(inside) for i in range(3))
    outside_pts = [med[y] for y in list(range(0, top)) + list(range(bottom, h))]
    if not outside_pts:
        return {"type": "none"}
    out_avg = tuple(sum(p[i] for p in outside_pts) // len(outside_pts) for i in range(3))
    inside_l = sum(avg) / 3
    outside_l = sum(out_avg) / 3
    alpha = 0.0
    if outside_l > 1 and 255 - outside_l > 1:
        alpha = max(0.0, min(0.92, (inside_l - outside_l) / (255 - outside_l)))
    is_whiteish = min(avg) >= 170 and max(avg) - min(avg) <= 65
    return {
        "type": "white_glass" if is_whiteish else "solid",
        "top_ratio": round(top / h, 4),
        "height_ratio": round((bottom - top) / h, 4),
        "alpha": round(alpha if is_whiteish else 0.85, 3),
        "color": list(avg),
    }


def _row_multi_color_segments(px, w: int, y0: int, y1: int, bg_ref, main_color,
                              x_span=None, min_share: float = 0.12) -> list:
    """在字形带里找「横向分成几段不同颜色」，返回按 x 排序的 [{"x_from","x_to","color",...}]。

    真实样片里很常见：`身体出现` 白、`4个信号` 黄，是同一个文字对象两种颜色。
    旧版只取「这一行的主色」，黄色部分就丢了。

    **按列判断，不按色簇的 x 范围判断**。先试过「聚色簇 → 取每簇 x 的 5%~95% 分位」，
    实测会被少量散落像素拉偏：白色簇里混进 5% 的黄字抗锯齿，95 分位就跑到行尾，
    整行被算成「几乎全是白」。按列看更直接——某一列的字身像素是什么色，
    这一列就是什么色；再按相邻列同色合并成 run，颜色交界点自然落在字与字之间。
    """
    fg_px = [(px[x, y]) for y in range(y0, y1) for x in range(w)
             if sum(abs(a - b) for a, b in zip(px[x, y], bg_ref)) >= 90]
    if len(fg_px) < 40:
        return []
    lmax = max(_lum(c) for c in fg_px)
    lfloor = lmax * 0.55

    span_cols = []
    for x in range(w):
        cnt = {}
        for y in range(y0, y1):
            c = px[x, y]
            if (sum(abs(a - b) for a, b in zip(c, bg_ref)) >= 90
                    and _lum(c) >= lfloor):          # 描边/阴影不参与「这一列是什么色」
                cnt[_quant(c)] = cnt.get(_quant(c), 0) + 1
        if not cnt:
            span_cols.append(None)
            continue
        col = max(cnt.items(), key=lambda kv: kv[1])[0]
        span_cols.append(col if sum(cnt.values()) >= 2 else None)

    # 相邻同色列合并成 run；字与字之间的 1~3 列空洞不算断开
    runs = []
    cur = None
    gap = 0
    for x, col in enumerate(span_cols):
        if col is None:
            gap += 1
            if cur and gap > 3:
                runs.append(cur)
                cur = None
            continue
        if cur and sum(abs(a - b) for a, b in zip(col, cur["color"])) < 100:
            cur["x1"] = x
            cur["n"] += 1
            gap = 0
            continue
        if cur:
            runs.append(cur)
        cur = {"color": col, "x0": x, "x1": x, "n": 1}
        gap = 0
    if cur:
        runs.append(cur)

    # 太短的 run（< 字高 40%）是抗锯齿/描边残留，剔掉后按 x 重新归并
    min_w = max(3, int((y1 - y0) * 0.4))
    runs = [r for r in runs if (r["x1"] - r["x0"]) >= min_w]
    merged = []
    for r in runs:
        if merged and sum(abs(a - b) for a, b in zip(r["color"], merged[-1]["color"])) < 100:
            merged[-1]["x1"] = r["x1"]
            merged[-1]["n"] += r["n"]
            continue
        merged.append(dict(r))
    # 基准取「本行所有前景列的横向范围」，不能用主色文字的 x 范围：
    # 一行里黄字在最右时，主色（白）的外延只到白字右边界，会把黄段挤出 1.0。
    filled = [x for x, c in enumerate(span_cols) if c is not None]
    left, right = (min(filled), max(filled)) if filled else (0, w)
    span = max(1, right - left)

    # 宽度不足整行 10% 的段是背景杂物（丁医生样片左侧墙面就被当成过一段「红」），
    # 剔掉后按 x 重新归并，避免打断真正的两段。
    merged = [r for r in merged if (r["x1"] - r["x0"]) >= span * 0.10]
    again = []
    for r in merged:
        if again and sum(abs(a - b) for a, b in zip(r["color"], again[-1]["color"])) < 100:
            again[-1]["x1"] = r["x1"]
            again[-1]["n"] += r["n"]
            continue
        again.append(dict(r))
    merged = again
    if len(merged) < 2:
        return []

    # 两色必须差得够远，否则那是同一个字的不同明度（阴影/渐变），不是分段上色
    for i in range(len(merged) - 1):
        if sum(abs(a - b) for a, b in zip(merged[i]["color"], merged[i + 1]["color"])) < 100:
            return []

    # 段色精算：取段内「最亮的一半」像素平均。列众数用的是量化色（精度 16），
    # 直接拿来渲染会让黄色偏暗（实测 (224,176,64)，真实是 (255,216,0)）。
    for r in merged:
        pxs = [px[x, y] for y in range(y0, y1) for x in range(r["x0"], r["x1"] + 1)
               if sum(abs(a - b) for a, b in zip(px[x, y], bg_ref)) >= 90
               and _lum(px[x, y]) >= lfloor]
        if not pxs:
            continue
        pxs.sort(key=_lum, reverse=True)
        keep = pxs[:max(1, int(len(pxs) * 0.5))]
        r["color"] = tuple(sum(q[i] for q in keep) // len(keep) for i in range(3))
    raw = [(max(0.0, min(1.0, (r["x0"] - left) / span)),
            max(0.0, min(1.0, (r["x1"] - left) / span))) for r in merged]
    # 交界点取两段之间空隙的中点，并让「前段 x_to」与「后段 x_from」是**同一个值**——
    # 渲染端要求首尾严格相接，差 0.0001 就会判定配置不完整而退回单色。
    cuts = [0.0] + [round((raw[i][1] + raw[i + 1][0]) / 2, 4) for i in range(len(raw) - 1)] + [1.0]
    out = []
    for i, r in enumerate(merged):
        out.append({
            "color": list(r["color"]),
            "color_name": _color_name(tuple(r["color"])),
            "x_from": cuts[i],
            "x_to": cuts[i + 1],
        })
    return out


def _glyph_blobs(g, x0: int, x1: int, y0: int, y1: int, thresh: float, bh: int) -> list:
    """数这一段里有几个「像字」的亮色连通块。

    最后一道判据，也是唯一真正管用的一道。前面试过「暗像素分段数」「暗亮共现率」
    「垂直游程」，都分不开白大褂褶皱和文字——因为褶皱同样是「暗线 + 亮面」交错。
    但字形有个本质特征：**每个字是一个独立、封闭、近似方形的小色块**；
    白大褂的亮面是**一整片连通的大区域**，不会碎成若干个字大小的方块。

    所以只留「面积 20~6000、高度 ≥ 带高 45%、宽高比 ≤ 1.8」的连通块。
    文字行通常 4 个以上；褶皱行接近 0。

    返回块的 bbox 列表而不只是个数：**块的横向范围才是文字的横向范围**。
    原先用「暗像素分位」算，被右下角那张白纸上的黑字迹带偏（实测右边界量成 0.959）。
    """
    seen = set()
    cnt = []
    for y in range(y0, y1):
        for x in range(x0, x1 + 1):
            if g[x, y] <= thresh or (x, y) in seen:
                continue
            stack = [(x, y)]
            seen.add((x, y))
            area = 0
            minx = maxx = x
            miny = maxy = y
            while stack:
                cx, cy = stack.pop()
                area += 1
                if cx < minx:
                    minx = cx
                if cx > maxx:
                    maxx = cx
                if cy < miny:
                    miny = cy
                if cy > maxy:
                    maxy = cy
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx, ny = cx + dx, cy + dy
                    if (x0 <= nx <= x1 and y0 <= ny < y1
                            and (nx, ny) not in seen and g[nx, ny] > thresh):
                        seen.add((nx, ny))
                        stack.append((nx, ny))
            bw, bh2 = maxx - minx + 1, maxy - miny + 1
            if 20 <= area <= 6000 and bh2 >= bh * 0.45 and bw <= bh2 * 1.8:
                cnt.append({"x0": minx, "x1": maxx, "y0": miny, "y1": maxy, "area": area})
    return cnt


def _find_rows_by_outline(im, known_y_ratios: list) -> list:
    """用「黑描边」把「白字压浅色背景」的行捞回来。

    这是自动量测最后一类漏检，也是真实遇到的那一类：丁医生样片底部两行
    `丁医生 医生` / `出现这些信号 别再拖` 是白字压在浅色桌面上，
    字色与背景亮度差 < 90，前景判定直接把它们当背景，`_max_run` 又因为
    「整行白成一片」把它们判成色块。结果是每换一位医生都要手工补两行 json，
    员工根本不会改。

    但这两行**有 9px 黑描边**——描边在浅色背景上极其显眼。所以换一条路：
    找「暗像素稀疏分布在多个横向小段」的行，那就是文字轮廓。

    判据（三条都要满足，避免把头发、深色衣服、深色家具当成字）：
      ① 该行暗像素分成 ≥ 3 个横向小段——文字是「一个字一个轮廓」，
         头发/衣服是**一整块**，最长段会占掉半个画布；
      ② 带高在画布 1%~10% 之间；
      ③ 带内同时存在「暗（描边）」和「比它亮 60 以上（字身）」两类像素。
    """
    px = im.load()
    g = im.convert("L").load()
    w, h = im.size

    flag = []
    for y in range(h):
        xs = [x for x in range(w) if g[x, y] < 85]
        if len(xs) < w * 0.03:
            flag.append(0)
            continue
        segs, s0, prev = [], xs[0], xs[0]
        for x in xs[1:]:
            if x - prev > 3:
                segs.append((s0, prev))
                s0 = x
            prev = x
        segs.append((s0, prev))
        longest = max(b - a + 1 for a, b in segs)
        flag.append(len(segs) if longest < w * 0.35 else 0)

    rows, cur = [], None
    for y, v in enumerate(flag):
        if v >= 3 and cur is None:
            cur = y
        elif v < 3 and cur is not None:
            rows.append((cur, y))
            cur = None
    if cur is not None:
        rows.append((cur, h))

    out = []
    for y0, y1 in rows:
        bh = y1 - y0
        if bh < h * 0.01 or bh > h * 0.10:
            continue
        mid = (y0 + y1) / 2 / h
        # 已经被正常量测覆盖的行不要重复（重叠 > 半个带高就算同一行）
        if any(abs(mid - k) * h < bh * 0.5 for k in known_y_ratios):
            continue

        dark_ys = [(x, y) for y in range(y0, y1) for x in range(w) if g[x, y] < 85]
        if len(dark_ys) < 30:
            continue
        dark_lum = sum(g[x, y] for x, y in dark_ys) / len(dark_ys)
        bright = [(x, y) for y in range(y0, y1) for x in range(w) if g[x, y] > dark_lum + 60]
        if len(bright) < 30:
            continue

        # 最后一道判据：这一段里得有若干「像字」的独立色块（见 _glyph_blobs）。
        # 白大褂褶皱、麦克风线也满足前面几条，但它们是连续的大亮面，碎不出字块。
        xs_dark = [x for x, _ in dark_ys]
        blobs = _glyph_blobs(g, min(xs_dark), max(xs_dark), y0, y1, dark_lum + 60, bh)
        if len(blobs) < 3:
            continue

        # 横范围与字高都取自「字块」：桌面、纸张上的黑字迹也有暗像素，
        # 用暗像素算范围会把右边界量到 0.959（实测量过）。
        x0 = min(b["x0"] for b in blobs)
        x1 = max(b["x1"] for b in blobs)
        if x1 - x0 < w * 0.15:
            continue
        glyph_h = sorted(b["y1"] - b["y0"] + 1 for b in blobs)[len(blobs) // 2]

        # 字色取「最亮的那一半」像素平均，正好避开描边与抗锯齿
        bright.sort(key=lambda t: -g[t[0], t[1]])
        keep = bright[:max(1, len(bright) // 2)]
        n = len(keep)
        color = tuple(sum(px[x, y][i] for x, y in keep) // n for i in range(3))
        cx = (x0 + x1) / 2 / w
        out.append({
            "y_ratio": round(mid, 4),
            "font_ratio": round(glyph_h / h / FONT_BAND_STROKED, 4),
            "color": list(color),
            "color_name": _color_name(color),
            "align": "center" if abs(cx - 0.5) <= 0.06 else ("left" if cx < 0.5 else "right"),
            "x_ratio": round(cx, 4),
            "x_left_ratio": round(x0 / w, 4),
            "x_right_ratio": round(x1 / w, 4),
            "stroke_ratio": 0.090,
            "underline": None,
            "share": round(len(dark_ys) / max(1, (y1 - y0) * w), 3),
            "bg_ref": [0, 0, 0],
            "detected_by": "stroke_outline",
        })
    return out


def analyze_style(sample_cover: Path) -> dict:
    """从一张样片封面量出风格卡。量不准时返回 measured=False + warnings，交人工核。"""
    im = _load_small(sample_cover)
    w, h = im.size
    px = im.load()
    scores = _row_gradient_scores(im)

    mean = sum(scores) / len(scores)
    var = sum((s - mean) ** 2 for s in scores) / len(scores)
    std = var ** 0.5
    thr = mean + 0.55 * std

    # 连续区间 → 候选字形带
    raw, cur = [], None
    for y, v in enumerate(scores):
        if v > thr and cur is None:
            cur = y
        elif v <= thr and cur is not None:
            raw.append((cur, y))
            cur = None
    if cur is not None:
        raw.append((cur, h))

    # 合并邻近（同一行字被拆成两段）
    merged = []
    for seg in raw:
        if merged and seg[0] - merged[-1][1] < max(1, int(h * 0.004)):
            merged[-1] = (merged[-1][0], seg[1])
        else:
            merged.append((seg[0], seg[1]))

    bands, warnings, missed = [], [], []
    for y0, y1 in merged:
        bh = y1 - y0
        if bh < h * 0.010 or bh > h * 0.12:      # 太细=纹理，太高=整块色块（下限 1% 才能捞到封面底部的小字行）
            continue
        bg_ref = _band_bg_ref(px, w, y0, y1, h)
        color, share, coverage = _text_color(px, w, y0, y1, bg_ref)
        if coverage < 0.05 or share < 0.10:       # 换不出与背景不同的纯色 → 不是字
            continue
        run = _max_run(px, w, y0, y1, color)
        if run > 0.25:                            # 一整条连到底 = 色块不是字
            # 但「白字压在浅色桌面/白纸上」也会这样：字是真的，只是背后同色面积太大。
            # 不硬塞进结果（会把背景当字），而是明确提示「这里疑似漏了一行」。
            missed.append({"y_ratio": round((y0 + y1) / 2 / h, 4),
                           "height_ratio": round(bh / h, 4),
                           "reason": "long_run", "run": round(run, 2),
                           "color_name": _color_name(color)})
            continue
        # 行的横向范围要用「所有前景列」，不能用主色列：白+黄混排时主色（白）只占左半，
        # 用它算中心会把整行判成左对齐，渲染时位置整个跑偏。
        # 判「这一列有没有字」要同时要求两点：与背景差够大，且亮度接近主色。
        # 只要求前者的话，深色墙面/桌面阴影也会被算进来（实测丁医生样片整行范围
        # 直接铺满 0.000~0.998，于是每一行都被判成「居中、占满整宽」）。
        lmin = _lum(color) * 0.70
        fg_cols = [x for x in range(w)
                   if any(sum(abs(a - b) for a, b in zip(px[x, y], bg_ref)) >= 90
                          and _lum(px[x, y]) >= lmin
                          for y in range(y0, y1))]
        x0, x1 = (min(fg_cols), max(fg_cols)) if fg_cols else _text_extent(px, w, y0, y1, color, tol=90)
        if x1 - x0 < w * 0.05:
            continue
        cx = (x0 + x1) / 2 / w
        if cx < 0.10 or cx > 0.90:                # 贴边到画外，多半是边缘纹理
            continue
        align = "center" if abs(cx - 0.5) <= 0.06 else ("left" if cx < 0.5 else "right")
        # 描边：字身周围一圈比字更暗的像素（先判它，才能把描边高度从字号里扣掉）
        dark = tot = 0
        for y in range(y0, y1, 2):
            for x in range(0, w, 2):
                r, g, b = px[x, y]
                if (r + g + b) / 3 < 0.55 * (color[0] + color[1] + color[2]) / 3:
                    dark += 1
                tot += 1
        stroke = (dark / max(1, tot)) > 0.06
        xsegs = _row_multi_color_segments(px, w, y0, y1, bg_ref, color, (x0, x1))
        ul = _find_underline(px, w, x0, x1, y0, y1, h, bg_ref, color)
        bh_eff = bh - (int(round(ul["thickness_ratio"] * h)) if ul else 0)
        font_ratio = bh_eff / h / (FONT_BAND_STROKED if stroke else FONT_BAND)
        bands.append({
            "y_ratio": round((y0 + y1) / 2 / h, 4),
            "font_ratio": round(font_ratio, 4),
            "color": list(color),
            "color_name": _color_name(color),
            "align": align,
            "x_ratio": round(cx, 4),
            "x_left_ratio": round(x0 / w, 4),
            "x_right_ratio": round(x1 / w, 4),
            "stroke_ratio": 0.090 if stroke else 0.0,
            "underline": ul,
            "share": round(share, 3),
            "bg_ref": list(bg_ref),
            **({"segments": xsegs} if xsegs else {}),
        })

    bands.sort(key=lambda b: b["y_ratio"])
    decor = _find_backdrop(im, bands) if bands else {"type": "none"}

    # 兜底：白字压浅色背景的行，靠黑描边捞回来（丁医生样片底部两行签名就是这样）
    extra = _find_rows_by_outline(im, [b["y_ratio"] for b in bands])
    if extra:
        bands.extend(extra)
        bands.sort(key=lambda b: b["y_ratio"])
        for e in extra:
            warnings.append("y≈%.3f 这一行是靠「黑描边」找回来的（字色和背景太接近，"
                            "正向检测看不到）：版式参数请重点核对这一行。" % e["y_ratio"])

    for m in missed:
        warnings.append("y≈%.3f 处疑似有一行字但没量到（前景连成一片，像背景/纸张）："
                        "若确有字，请手工在 json 的 bands 里补一行。" % m["y_ratio"])
    if not bands:
        warnings.append("没量到文字行：样片封面可能本身不含字，或字压在花背景上。"
                        "请人工核对后手改 json，或换一张同医生的封面。")
    if len(bands) > 3:
        warnings.append("量到 %d 行，超过常见 1–3 行，可能是背景纹理误判，请人工删多余行。" % len(bands))
    for b in bands:
        if b["font_ratio"] < 0.012 or b["font_ratio"] > 0.16:
            warnings.append("y=%.3f 那行字号比例异常(%.3f)，请人工核对。" % (b["y_ratio"], b["font_ratio"]))
    if decor.get("type") == "solid":
        warnings.append("背景条判为实色（非白色半透明），请确认是标题条而非画面本身的大色块。")

    return {
        "version": STYLE_VERSION,
        "measured": bool(bands),
        "source": {
            "sample_cover": str(sample_cover),
            "kind": "measured",
            "size": list(Image.open(sample_cover).size),
        },
        "line_palette": infer_line_palette(bands),
        "bands": bands,
        "decor": decor,
        "warnings": warnings,
        "missed_bands": missed,
        "note": "版式比例按画布高度归一，可跨分辨率复用；bands 自上而下，行数=文案行数。"
                "配色由 line_palette 决定：样片单色就单色、双色就照样片顺序、三色以上逐行照样片，"
                "量不到颜色才用团队默认白/黄。bands 里的 color 是样片原色，留作对照；"
                "bands 里的 segments 是样片的关键词分段信息，封面默认不渲染。",
    }


# ---------------------------------------------------------------- 风格卡读写

BASELINE_STYLE_FILE = Path(__file__).resolve().parent.parent / "assets" / "封面风格卡" / "团队通用基线.json"


def default_style() -> dict:
    """团队通用基线：优先读 assets/封面风格卡/团队通用基线.json（可直接改，不用动代码）。"""
    try:
        if BASELINE_STYLE_FILE.exists():
            return load_style(BASELINE_STYLE_FILE)
    except Exception:
        pass
    return json.loads(json.dumps(DEFAULT_STYLE))


def _parse_colors_arg(spec: str) -> list:
    """`--line-colors "#FFFFFF,#FFD400"` → [(255,255,255), (255,212,0)]。"""
    out = []
    for raw in str(spec).replace("，", ",").replace(" ", ",").split(","):
        s = raw.strip().lstrip("#")
        if not s:
            continue
        if len(s) == 3:
            s = "".join(c * 2 for c in s)
        if len(s) != 6:
            raise ValueError(f"颜色写法不认识：{raw!r}（要 #RRGGBB）")
        out.append(tuple(int(s[i:i + 2], 16) for i in (0, 2, 4)))
    if not out:
        raise ValueError("--line-colors 一个颜色都没解析出来")
    return out


def norm_line_palette(pal) -> dict:
    """把风格卡里的 line_palette 补全成完整结构（老风格卡没有这个字段也能用）。"""
    base = json.loads(json.dumps(LINE_PALETTE))
    if isinstance(pal, dict):
        base.update(pal)
    cols = []
    for c in (base.get("colors") or []):
        if isinstance(c, (list, tuple)) and len(c) == 3:
            cols.append(tuple(int(v) for v in c))
    if not cols:
        cols = [WHITE, YELLOW]
    base["colors"] = [list(c) for c in cols]
    return base


def _same_rgb(a, b, tol: int = 110) -> bool:
    """两种颜色算不算「同一种」——量化色、抗锯齿会让白变成 254,254,250，不能精确比。"""
    return sum(abs(int(x) - int(y)) for x, y in zip(a, b)) <= tol


# 团队标准色：量出来的颜色离它们足够近就吸附过去。
# 不吸附的后果：每位医生样片的黄都是 JPEG 压过的，实测出现过 (226,176,64) / (254,204,55) /
# (255,216,0) 三种「黄」，同一个账号的封面黄一年比一年不一样，验收时没法比。
TEAM_COLORS = (WHITE, YELLOW, RED, INK, (255, 149, 0), (10, 123, 224), (22, 200, 240))


def _snap_team_color(c, tol: float = 60.0):
    """离团队标准色足够近（欧氏 ≤ tol）就归到标准色，否则原样返回。

    阈值 60 是量出来的：真黄 (254,204,55) 到 #FFD400 是 55.6，会被吸附；
    真正的橙黄 #FF9500 到 #FFD400 是 63，不会被误吸。
    """
    c = tuple(int(v) for v in c)
    best, bd = None, 1e9
    for t in TEAM_COLORS:
        d = sum((a - b) ** 2 for a, b in zip(c, t)) ** 0.5
        if d < bd:
            best, bd = t, d
    return best if bd <= tol else c


def infer_line_palette(bands) -> dict:
    """从量出来的样片行色**推断**这位医生是单色封面还是双色封面。

    2026-11-13 用户定调：「通用可以设置为白黄，是否是单色还是双色到时候还是按他的样片风格走」。
    所以规则是三层，不是一刀切：

      · 样片全片只有一种字色  → 单色（`enabled=false`，原色渲染，不改人家的风格）；
      · 样片有两种字色        → 双色，**顺序照样片**（人家黄上白下就黄上白下）；
      · 样片三种色以上        → 逐行照样片（`mode=explicit`）；
      · 没量到色 / 没样片     → 团队默认：上行白 / 下行黄。

    判定时把 `segments` 里的颜色也算进来：一行里白+黄混排的医生，
    本质就是「双色封面」，只是两色挤在同一行——这种要按双色处理，分行染才不碎。
    """
    rows = []
    for b in (bands or []):
        cols = []
        if b.get("color"):
            cols.append(_snap_team_color(b["color"]))
        for sg in (b.get("segments") or []):
            if sg.get("color"):
                cols.append(_snap_team_color(sg["color"]))
        uniq_row = []
        for c in cols:
            if not any(_same_rgb(c, u) for u in uniq_row):
                uniq_row.append(c)
        if uniq_row:
            rows.append(uniq_row)

    if not rows:
        pal = norm_line_palette(None)
        pal["source"] = "team_default"
        pal["inferred_from_sample"] = False
        pal["note"] = "样片没量到文字颜色，按团队默认：上行白 / 下行黄。"
        return pal

    # 整张样片出现过的颜色，按首次出现顺序（= 自上而下）
    seq = []
    for r in rows:
        for c in r:
            if not any(_same_rgb(c, u) for u in seq):
                seq.append(c)

    if len(seq) == 1:
        return {
            "enabled": False, "mode": "stack",
            "colors": [list(seq[0]), list(seq[0])],
            "accent_rows": "last", "keyword_highlight": False,
            "source": "sample_single_color", "inferred_from_sample": True,
            "note": "样片是单色封面（全片只有 %s），按样片原色渲染，不做白黄分行。"
                    % _color_name(seq[0]),
        }

    # 每行的「代表色」：优先取该行里出现的非首色（= 强调色），没有就用首色。
    # 这样「哪一行有黄，就哪一行黄」——丁医生样片是 白 / 白+黄 / 白 / 白，
    # 还原出来是「白白黄白」，黄留在第 2 行的大字钩子上，而不是被赶到末行的署名上。
    base = seq[0]
    per_row = []
    for r in rows:
        others = [c for c in r if not _same_rgb(c, base)]
        per_row.append(others[0] if others else base)

    if len(seq) == 2:
        hl = [i + 1 for i, c in enumerate(per_row) if not _same_rgb(c, base)]
        return {
            "enabled": True, "mode": "explicit",
            "rows": [list(c) for c in per_row],
            "colors": [list(seq[0]), list(seq[1])],
            "accent_rows": "last", "keyword_highlight": False,
            "source": "sample_two_color", "inferred_from_sample": True,
            "note": "样片是双色封面（%s + %s），%s 出现在第 %s 行，按行还原。"
                    % (_color_name(seq[0]), _color_name(seq[1]),
                       _color_name(seq[1]),
                       "、".join(str(i) for i in hl) if hl else "（未定位）"),
        }

    return {
        "enabled": True, "mode": "explicit",
        "rows": [list(c) for c in per_row],
        "colors": [list(seq[0]), list(seq[-1])],
        "accent_rows": "last", "keyword_highlight": False,
        "source": "sample_multi_color", "inferred_from_sample": True,
        "note": "样片用了 %d 种字色，逐行照样片渲染：%s。"
                % (len(seq), " / ".join(_color_name(c) for c in per_row)),
    }


def resolve_line_colors(n_lines: int, pal) -> list:
    """按行序分配颜色。返回长度 = n_lines 的 [(r,g,b)]；返回空 = 不启用（走 bands 原色）。

      · `mode=explicit`（样片 3 色以上）→ 逐行照样片，行数多了沿用末行；
      · 2 行  → 白 / 黄（或样片自己的两色顺序）
      · 3+ 行 → 前 n-1 行取首色、末行取次色（只有末行是强调色）
      · 1 行  → 强调色（没有「上下」可言，黄字跳出率高于白字）
      · `enabled=false`（样片单色）→ 空，原色渲染
    """
    p = norm_line_palette(pal)
    if not p.get("enabled", True) or n_lines <= 0:
        return []
    if p.get("mode") == "explicit" and p.get("rows"):
        rows = [tuple(c) for c in p["rows"]]
        return [rows[i] if i < len(rows) else rows[-1] for i in range(n_lines)]
    cols = [tuple(c) for c in p["colors"]]
    if n_lines == 1:
        return [cols[-1]]
    if len(cols) > 2:
        return [cols[i % len(cols)] for i in range(n_lines)]
    if str(p.get("accent_rows", "last")) == "last":
        return [cols[0]] * (n_lines - 1) + [cols[1]]
    return [cols[i % 2] for i in range(n_lines)]


def load_style(path: Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data.get("bands"), list) or not data["bands"]:
        raise ValueError(f"风格卡缺少 bands：{path}")
    data.setdefault("version", STYLE_VERSION)
    data.setdefault("decor", {"type": "none"})
    # v2.18 及以前的老卡没有 line_palette：现场按 bands 推断单色/双色，
    # 而不是塞一份「团队白黄」进去——否则老卡会被硬改成白黄分行，等于把样片风格丢了。
    if isinstance(data.get("line_palette"), dict) and data["line_palette"].get("source"):
        data["line_palette"] = norm_line_palette(data["line_palette"])
    else:
        data["line_palette"] = infer_line_palette(data["bands"])
    return data


def save_style(style: dict, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(style, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def find_doctor_cover(lib: Path, doctor: str, kind: str = "oral") -> Path | None:
    """样片库：<lib>/<医生>/<口播|实拍>/封面*.jpg，找不到再退到医生目录。"""
    d = Path(lib).expanduser() / doctor
    if not d.is_dir():
        return None
    order = [d / "口播", d / "实拍", d] if kind == "oral" else [d / "实拍", d / "口播", d]
    pats = ("封面", "cover", "COVER")
    for sub in order:
        if not sub.is_dir():
            continue
        imgs = sorted([p for p in sub.iterdir()
                       if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")])
        named = [p for p in imgs if p.stem.lower().startswith(tuple(x.lower() for x in pats))]
        if named:
            return named[0]
        if imgs and sub.name in ("口播", "实拍"):
            return imgs[0]
    # 兜底：医生目录根下的图片（样片库规范是「一条成片 + 一个封面」，根目录只该有封面，
    # 常见命名 1.jpeg / 封面.jpg）。实测乙医生目录是 1.jpeg，旧逻辑只认「封面/cover」前缀
    # 和 口播/实拍 子目录，于是返回 None、静默退团队基线。
    root_imgs = sorted([p for p in d.iterdir()
                        if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")])
    if root_imgs:
        return root_imgs[0]
    return None


# ---------------------------------------------------------------- 渲染

def _fit_canvas(img: Image.Image) -> tuple:
    """竖屏原样用；横屏居中裁切，绝不拉伸（旧版 3:4 拉成 9:16 是明确的事故）。"""
    cw, ch = CANVAS
    w, h = img.size
    if abs(w / h - cw / ch) < 0.01:
        return img.resize(CANVAS, Image.Resampling.LANCZOS), "native"
    scale = max(cw / w, ch / h)
    nw, nh = int(w * scale + 0.5), int(h * scale + 0.5)
    img = img.resize((nw, nh), Image.Resampling.LANCZOS)
    left, top = (nw - cw) // 2, (nh - ch) // 2
    return img.crop((left, top, left + cw, top + ch)), "crop_center"


def _draw_text_with_stroke(draw, xy, text, font, fill, stroke_px, stroke_fill, anchor="mm"):
    for dx in range(-stroke_px, stroke_px + 1):
        for dy in range(-stroke_px, stroke_px + 1):
            if dx * dx + dy * dy <= stroke_px * stroke_px:
                draw.text((xy[0] + dx, xy[1] + dy), text, font=font, fill=stroke_fill, anchor=anchor)
    draw.text(xy, text, font=font, fill=fill, anchor=anchor)


def _char_bounds(text: str, draw, font) -> list:
    """每个字符的累积 x 边界（含 0 和总宽），用于把「按比例给的段」吸附到字符边界。"""
    bounds, cur = [0.0], 0.0
    for ch in text:
        cur += draw.textlength(ch, font=font)
        bounds.append(cur)
    return bounds


def _split_by_segments(text: str, segments, draw=None, font=None) -> list:
    """把一行里的分段上色配置对齐到真实文字，返回 [(片段, 颜色)]。

    三种写法，全部按**字符**对齐，改文案不会错位：
      · 显式文本：`[{"text": "身体出现", "color": [白]}, {"text": "4个信号", "color": [黄]}]`
      · 字符区间：`[{"start": 0, "end": 4, "color": [白]}, {"start": 4, "end": 8, "color": [黄]}]`
      · 横向比例：`[{"x_from": 0.0, "x_to": 0.52, "color": [白]}, {"x_from": 0.52, "x_to": 1.0, "color": [黄]}]`
        —— 这种是 `analyze` 自动量出来的形态：样片上的颜色分界点在画面 x 的哪个比例处。
        渲染时会按当前字体的字符宽度**吸附到最近的字符边界**，所以换了字号、改了文案也不会切在字中间。

    拼起来必须等于整行文案，否则返回空列表（退回单色），绝不悄悄画出错位的颜色。
    """
    if not segments:
        return []
    segs = [sg for sg in segments if sg]
    if not segs:
        return []

    # 形态一：显式文本
    if all("text" in sg for sg in segs):
        if "".join(str(sg.get("text", "")) for sg in segs) != text:
            return []
        return [(str(sg["text"]), tuple(sg.get("color") or [255, 255, 255])) for sg in segs]

    # 形态三：横向比例（需要字体才能换算）
    if all(("x_from" in sg or "x_to" in sg) for sg in segs):
        if draw is None or font is None:
            return []
        bounds = _char_bounds(text, draw, font)
        total = bounds[-1] or 1.0
        cuts = []
        for sg in sorted(segs, key=lambda g: float(g.get("x_from", 0.0))):
            a = float(sg.get("x_from", 0.0)) * total
            b = float(sg.get("x_to", 1.0)) * total
            ia = min(range(len(bounds)), key=lambda i: abs(bounds[i] - a))
            ib = min(range(len(bounds)), key=lambda i: abs(bounds[i] - b))
            cuts.append((ia, ib, tuple(sg.get("color") or [255, 255, 255])))
        # 必须首尾相接、覆盖全文，否则不画
        pos = 0
        out = []
        for ia, ib, col in cuts:
            if ia != pos or ib <= ia or ib > len(text):
                return []
            out.append((text[ia:ib], col))
            pos = ib
        return out if pos == len(text) else []

    # 形态二：字符区间
    pos = 0
    out = []
    for sg in sorted(segs, key=lambda g: int(g.get("start", 0))):
        a, b = int(sg.get("start", 0)), int(sg.get("end", 0))
        if a != pos or b <= a or b > len(text):
            return []
        out.append((text[a:b], tuple(sg.get("color") or [255, 255, 255])))
        pos = b
    return out if pos == len(text) else []


def _fit_font(text: str, font_path: str, size: int, max_w: float) -> tuple:
    """文案过长就缩字号，绝不越出画布（也绝不自动换行，换行由文案自己定）。"""
    size = max(20, int(size))
    while size > 20:
        f = ImageFont.truetype(font_path, size)
        if f.getlength(text) <= max_w:
            return size, f
        size -= 2
    return size, ImageFont.truetype(font_path, size)


def _skin_mask_small(im: Image.Image, width: int = FACE_DETECT_WIDTH):
    """缩略图的肤色掩膜（YCrCb 判据）。返回 (mask, (w, h))，mask 是 list[list[bool]]。"""
    w0, h0 = im.size
    w = width
    h = max(2, int(round(width * h0 / max(1, w0))))
    # 用 tobytes 而不是 getdata()：后者在 Pillow 13 起会往 stderr 打 DeprecationWarning，
    # 而 build 的 stdout 是要被别的脚本当 JSON 解析的，多一行警告就整个解析失败。
    raw = im.convert("RGB").resize((w, h), Image.Resampling.BILINEAR).tobytes()
    mask = []
    for y in range(h):
        row = []
        base = y * w * 3
        for x in range(w):
            i = base + x * 3
            r, g, b = raw[i], raw[i + 1], raw[i + 2]
            yy = 0.299 * r + 0.587 * g + 0.114 * b
            cb = 128 - 0.168736 * r - 0.331264 * g + 0.5 * b
            cr = 128 + 0.5 * r - 0.418688 * g - 0.081312 * b
            row.append(55 < yy < 245 and 78 < cb < 130 and SKIN_CR_MIN < cr < 178
                       and r > g + 8 and g >= b - 4)
        mask.append(row)
    return mask, (w, h)


def _blobs(mask, w: int, h: int, min_px: int) -> list:
    """8 邻接连通域。返回 [(像素数, x0, y0, x1, y1)]。180px 缩略图上约 0.1 秒。"""
    seen = [[False] * w for _ in range(h)]
    out = []
    for y0 in range(h):
        mrow0 = mask[y0]
        for x0 in range(w):
            if not mrow0[x0] or seen[y0][x0]:
                continue
            stack = [(y0, x0)]
            seen[y0][x0] = True
            n = 0
            minx = maxx = x0
            miny = maxy = y0
            while stack:
                cy, cx = stack.pop()
                n += 1
                if cx < minx:
                    minx = cx
                elif cx > maxx:
                    maxx = cx
                if cy < miny:
                    miny = cy
                elif cy > maxy:
                    maxy = cy
                for dy in (-1, 0, 1):
                    ny = cy + dy
                    if ny < 0 or ny >= h:
                        continue
                    mrow = mask[ny]
                    srow = seen[ny]
                    for dx in (-1, 0, 1):
                        nx = cx + dx
                        if 0 <= nx < w and mrow[nx] and not srow[nx]:
                            srow[nx] = True
                            stack.append((ny, nx))
            if n >= min_px:
                out.append((n, minx, miny, maxx, maxy))
    return out


def detect_face(img: Image.Image, box=None) -> dict | None:
    """找人物脸框（画布像素坐标）。找不到返回 None——找不到就不动，绝不瞎挪。

    刻意不依赖 opencv / dlib / mediapipe：同事是双击跑的，多装一个 60MB 的 wheel
    就会有人装不上。口播画面里的脸有两个很稳的特征，纯 PIL 就够用：
      ① 它是画面中部偏上、近似方形的**肤色连通块**；
      ② 手也是同一个肤色，但宽高比 > 1.8 且位置更低；暖色墙/木柜/桌面是横向长条，
         宽高比远大于 1.8。三条形状判据一卡，脸和干扰就分开了。

    box 给了就直接用（人工框定，比例 0~1 或像素都认），跳过检测。
    """
    cw, ch = CANVAS
    if box:
        vals = [float(v) for v in box]
        if len(vals) != 4:
            return None
        if max(vals) > 1.5:                       # 当成像素坐标
            x0, y0, x1, y1 = [int(round(v)) for v in vals]
            method = "manual_px"
        else:
            x0, y0, x1, y1 = (round(cw * vals[0]), round(ch * vals[1]),
                              round(cw * vals[2]), round(ch * vals[3]))
            method = "manual_ratio"
        x0, x1 = sorted((max(0, x0), min(cw, x1)))
        y0, y1 = sorted((max(0, y0), min(ch, y1)))
        if x1 - x0 < 20 or y1 - y0 < 20:
            return None
        return {"box": [x0, y0, x1, y1], "method": method, "confidence": 1.0}

    mask, (w, h) = _skin_mask_small(img)
    total = w * h
    best = None
    for n, x0, y0, x1, y1 in _blobs(mask, w, h, max(40, int(total * 0.004))):
        bw, bh = x1 - x0 + 1, y1 - y0 + 1
        area = n / total
        ar = bw / bh
        cx = (x0 + x1) / 2.0 / w
        cy = (y0 + y1) / 2.0 / h
        if not 0.009 <= area <= 0.14:             # 太小的噪点、太大的白大褂/桌面
            continue
        if not 0.45 <= ar <= 1.75:                # 手（>1.8）、横条背景（>>1.8）
            continue
        if not 0.22 <= cx <= 0.78:                # 脸不会贴左右边
            continue
        if not 0.03 <= y0 / h <= 0.62:            # 贴顶或压底的不是脸
            continue
        if bw < 0.11 * w:                         # 太窄，不是脸
            continue
        score = (0.42 * min(1.0, (area - 0.009) / 0.055)
                 + 0.26 * max(0.0, 1 - abs(cx - 0.5) / 0.28)
                 + 0.22 * max(0.0, 1 - abs(ar - 1.0) / 0.85)
                 + 0.10 * max(0.0, 1 - cy / 0.8))
        # 额头常被头发切掉、下巴常和脖子连成一片，上下各补一点，宁可框大不可框小
        pad_top, pad_bot = int(bh * 0.10), int(bh * 0.14)
        cand = {
            "score": score, "area": area, "ar": ar,
            "box_small": [max(0, x0), max(0, y0 - pad_top),
                          min(w, x1), min(h, y1 + pad_bot)],
            "wh_small": (w, h),
        }
        if best is None or score > best["score"]:
            best = cand

    if best is None or best["score"] < FACE_MIN_CONF:
        return None
    bx0, by0, bx1, by1 = best["box_small"]
    sw, sh = best["wh_small"]
    return {
        "box": [int(cw * bx0 / sw), int(ch * by0 / sh),
                int(cw * bx1 / sw), int(ch * by1 / sh)],
        "method": "skin_blob",
        "confidence": round(best["score"], 3),
        "shape": {"area_ratio": round(best["area"], 4), "aspect": round(best["ar"], 2)},
    }


def _boxes_overlap(a, b) -> bool:
    return not (a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3])


def _plan_face_avoid(text_box, face_box, safe: int = FACE_SAFE_PX,
                     max_shift_ratio: float = FACE_MAX_SHIFT,
                     hit_boxes: list | None = None) -> dict:
    """文字块整体要挪多少才能不压脸。dy 为画布像素（负=上移），0 表示不用动或挪不了。

    hit_boxes 是**组内每一行实际墨迹的 bbox**，冲突判定必须逐行做，不能用组的 bbox 并集：
    抖音常见的「医｜疗 / 科｜普」四角大字，左字和右字同组，并集横跨全宽，中间明明是空的，
    却会把脸整个包进来 → 每张封面都误报压脸，还因为「上下都放不下」直接摆烂不挪。
    垂直位移仍按整组 bbox 算（组内所有行加同一个 dy，行距一字不改）。
    """
    cw, ch = CANVAS
    tx0, ty0, tx1, ty1 = text_box
    fx0, fy0, fx1, fy1 = face_box
    sx0, sy0 = fx0 - safe, fy0 - safe
    sx1, sy1 = fx1 + safe, fy1 + safe
    sbox = [sx0, sy0, sx1, sy1]
    probes = hit_boxes or [text_box]
    hits = [h for h in probes if _boxes_overlap(h, sbox)]
    if not hits:
        return {"dy": 0, "ok": True, "reason": "no_overlap", "overlap_px": 0,
                "safe_box": sbox}

    gap = int(safe * 0.08)                       # 安全框已经含 FACE_SAFE_PX 净空，这里只补一丁点
    up = (sy0 - gap) - ty1                       # 上移量（负）
    dn = (sy1 + gap) - ty0                       # 下移量（正）
    up_ok = ty0 + up >= int(ch * FACE_MARGIN_TOP)
    dn_ok = ty1 + dn <= int(ch * FACE_MARGIN_BOTTOM)
    opts = []
    if up_ok:
        opts.append(up)
    if dn_ok:
        opts.append(dn)
    ov = sum(max(0, min(h[2], sx1) - max(h[0], sx0))
             * max(0, min(h[3], sy1) - max(h[1], sy0)) for h in hits)
    opts_dump = {"up": int(up) if up_ok else None, "down": int(dn) if dn_ok else None}
    base = {"overlap_px": int(ov), "safe_box": sbox,
            "options_px": opts_dump, "hit_rows": len(hits)}
    if not opts:
        return {"dy": 0, "ok": False, "reason": "no_room", **base,
                "hint": "文字块上下都放不下（顶到画面上沿或底部安全区），换一帧或删一行文案"}
    dy = min(opts, key=abs)
    cap = int(ch * max_shift_ratio)
    if abs(dy) > cap:
        return {"dy": 0, "ok": False, "reason": "shift_too_big", **base,
                "needed_px": int(dy), "cap_px": cap,
                "hint": "这一帧人离脸太靠近文字区，挪开就毁版式了——换一帧（人坐回去）最省事"}
    return {"dy": int(dy), "ok": True, "reason": "shifted", **base}


def _plan_horizontal_avoid(rows: list, face_box, safe: int = FACE_SAFE_PX) -> dict:
    """垂直让不开时的兜底：把明显偏在脸一侧的字**往画面外侧**推。

    只适用于单侧对齐、字宽小于脸宽的行；居中横跨脸的大标题水平推不动（会推出画面），
    交给垂直避让或让员工换帧。返回 {"moves": {行索引: dx}, "reason": ...}。
    逐行推、各自算，不强行要求同组同一个 dx——左右分列版式本来就该各推各的。
    """
    cw, _ = CANVAS
    fx0, fy0, fx1, fy1 = face_box
    fcx = (fx0 + fx1) / 2.0
    fwidth = fx1 - fx0
    lox, hix = int(cw * FACE_MARGIN_X), int(cw * (1 - FACE_MARGIN_X))
    cap = int(cw * FACE_MAX_SHIFT_X)
    moves, skipped = {}, []
    for idx, (x0, y0, x1, y1) in rows:
        cx, bw = (x0 + x1) / 2.0, x1 - x0
        if bw > fwidth * 1.15 or abs(cx - fcx) < fwidth * 0.10:
            skipped.append(idx)                      # 横跨脸/正对脸，水平推不动
            continue
        dx = ((fx0 - safe) - x1) if cx < fcx else ((fx1 + safe) - x0)
        if abs(dx) > cap or x0 + dx < lox or x1 + dx > hix:
            skipped.append(idx)                      # 推不动或会推出画外
            continue
        moves[idx] = int(dx)
    return {"moves": moves, "skipped": skipped, "cap_px": cap,
            "reason": "shifted_horizontal" if moves else "no_horizontal_room"}


def render_cover(base: Path, lines: list, style: dict, font_path: str, out: Path,
                 face_avoid: str = "auto", face_box=None) -> dict:
    img = Image.open(base).convert("RGB")
    img, fit_mode = _fit_canvas(img)
    cw, ch = CANVAS

    draw = ImageDraw.Draw(img)
    bands = style["bands"]
    rendered = []

    # 行级配色：封面默认「上行白 / 下行黄」，按行序分配，不按关键词分段
    texts = [str(t) for t in lines if str(t).strip()]
    pal = norm_line_palette(style.get("line_palette"))
    pal_colors = resolve_line_colors(len(texts), pal)
    kw_hl = bool(pal.get("keyword_highlight"))

    # ① 先排版、只测量不落笔：行位置/字号/对齐/描边/下划线全定下来，
    #    算得出整个文字块的 bbox，才能判断会不会压到脸。测量和落笔必须分开——
    #    不先算清楚就画，等发现压脸时字已经画在脸上了，擦不掉。
    plans = []
    for i, text in enumerate(texts):
        b = bands[i] if i < len(bands) else bands[-1]
        y = int(ch * float(b.get("y_ratio", 0.6)))
        size = int(ch * float(b.get("font_ratio", 0.045)))
        align = b.get("align", "center")
        if align == "center":
            x, anchor, max_w = cw // 2, "mm", cw * 0.92
        elif align == "left":
            x, anchor = int(cw * float(b.get("x_left_ratio", 0.06))), "lm"
            max_w = cw * (1 - float(b.get("x_left_ratio", 0.06)) - 0.04)
        else:
            x, anchor = int(cw * float(b.get("x_right_ratio", 0.94))), "rm"
            max_w = cw * (float(b.get("x_right_ratio", 0.94)) - 0.04)
        size, font = _fit_font(text, font_path, size, max_w)
        if pal_colors:
            fill, color_source = pal_colors[i], "line_palette"
        else:
            fill, color_source = tuple(b.get("color") or WHITE), "band"
        sratio = float(b.get("stroke_ratio", 0.09))
        spx = int(round(size * sratio))

        # 一行里多色（样片常见：白底字 + 黄色强调词）。做法是「整行先描一遍边，
        # 再逐段盖填充色」——这样描边连续没有接缝，和剪映 styles.range 的效果一致。
        # 但封面默认不走这条路（keyword_highlight=False）：封面靠行级双色分层次，
        # 行内再切碎，缩到信息流缩略图尺寸就没人看得清。
        # 注意：这里只看 kw_hl，不看 line_palette 是否启用——样片单色时关闭 palette，
        # 仍然不该偷偷按 segments 染色，否则「单色样片」会被画出混排。
        pieces = _split_by_segments(text, b.get("segments"), draw, font) if kw_hl else []
        ul = b.get("underline")
        bb = draw.textbbox((x, y), text, font=font, anchor=anchor, stroke_width=spx)
        if ul:
            th = max(2, int(ch * float(ul.get("thickness_ratio", 0.0026))))
            ly = y + size * 0.5 + int(ch * float(ul.get("gap_ratio", 0.01)))
            bb = (bb[0], min(bb[1], ly), bb[2], max(bb[3], ly + th))
        plans.append({
            "i": i, "text": text, "y": y, "size": size, "font": font, "align": align,
            "x": x, "anchor": anchor, "fill": fill, "color_source": color_source,
            "spx": spx, "pieces": pieces, "ul": ul, "bbox": bb,
            "from_sample": i < len(bands),
        })

    # ② 人脸避让：字不许压脸。
    #    **按行分组**，不是把整个文字块当一个整体——封面文字常常是「顶部一组大标题 +
    #    底部一组署名」，两组的并集会横跨整个画面，把中间的脸包进来，于是每张封面都
    #    报"压脸"，那就等于这个功能废了。分组的规则是「行号相邻 + 行距够近」，一组
    #    内部整组平移（保持行距），组与组之间各自躲各自的。
    face, dy = None, 0
    line_dy = [0] * len(plans)
    line_dx = [0] * len(plans)
    avoid = {"mode": face_avoid, "checked": False, "applied": False, "dy": 0,
             "reason": "no_text" if not plans else "disabled"}
    if plans and face_avoid != "off":
        face = detect_face(img, face_box)
        if face is None:
            avoid = {"mode": face_avoid, "checked": True, "applied": False, "dy": 0,
                     "reason": "no_face_detected",
                     "hint": "没找到脸就不动。画面里确实有人但没测到，用 --face-box 手工框"}
        else:
            sx0, sy0 = face["box"][0] - FACE_SAFE_PX, face["box"][1] - FACE_SAFE_PX
            sx1, sy1 = face["box"][2] + FACE_SAFE_PX, face["box"][3] + FACE_SAFE_PX
            # 先按**行距**把文案分成自然组（「两行大标题」是一组，「底下两行署名」是另一组）。
            # 不能按「这一行是否压脸」来分组——那样只会把压到的那一行单独推走，
            # 行距当场被压扁，比压脸还难看（v2.20 自测抓到的第一种错法）。
            groups = [[0]]
            for i in range(1, len(plans)):
                prev, cur = plans[i - 1], plans[i]
                if cur["bbox"][1] - prev["bbox"][3] < 3.0 * max(prev["size"], cur["size"]):
                    groups[-1].append(i)
                else:
                    groups.append([i])
            hot, near = [], []
            fx0, fy0, fx1, fy1 = face["box"]
            for g in groups:
                gt = (min(plans[i]["bbox"][0] for i in g),
                      min(plans[i]["bbox"][1] for i in g),
                      max(plans[i]["bbox"][2] for i in g),
                      max(plans[i]["bbox"][3] for i in g))
                # 两级判据：
                #   **硬冲突** = 字与脸框本身相交，真的盖住脸了 → 必须让开；
                #   **软冲突** = 只是进了「脸 + 净空」这一圈 → 记一笔提醒，不动。
                # 只按软框判会让「本来就贴着下巴」的正常版式每次跑都被微调几像素，
                # 反而把医生原本的版式改歪了——那正是风格卡要避免的事。
                if not (gt[2] <= fx0 or gt[0] >= fx1 or gt[3] <= fy0 or gt[1] >= fy1):
                    hot.append((g, gt))
                elif not (gt[2] <= sx0 or gt[0] >= sx1 or gt[3] <= sy0 or gt[1] >= sy1):
                    near.append({"rows": [i + 1 for i in g], "text_box": [int(v) for v in gt]})
            if not hot:
                avoid = {"mode": face_avoid, "checked": True, "applied": False, "dy": 0,
                         "reason": "no_overlap", "safe_box": [sx0, sy0, sx1, sy1],
                         "near_face": near}
            else:
                results, first, first_n = [], None, -1
                for g, gt in hot:
                    r = _plan_face_avoid(gt, face["box"])
                    r["rows"] = [i + 1 for i in g]
                    r["text_box"] = [int(v) for v in gt]
                    results.append(r)
                    if r.get("dy"):
                        for i in g:
                            line_dy[i] = r["dy"]
                    if len(g) > first_n:
                        first_n, first = len(g), r
                dy = int(first.get("dy") or 0)
                bad = [r for r in results if not r.get("ok")]
                avoid = {"mode": face_avoid, "checked": True, "applied": any(line_dy),
                         "dy": dy, "groups": results,
                         "reason": results[0].get("reason") if len(results) == 1 else "mixed",
                         "ok": not bad,
                         "safe_box": [sx0, sy0, sx1, sy1]}
                if bad:
                    avoid["unresolved"] = bad
                    avoid["hint"] = bad[0].get("hint")
                if face_avoid == "strict" and bad:
                    raise RuntimeError(
                        "文字会压到人脸，自动避让也放不下（%s）%s"
                        % (bad[0].get("reason"),
                           ("：" + bad[0]["hint"]) if bad[0].get("hint") else ""))

    # ③ 背景装饰条。横条本来就是给这几行字做衬底的，字挪了它得跟着挪，
    #    否则字离开横条，白字压在白大褂上直接消失。
    decor = style.get("decor") or {"type": "none"}
    dtop = int(ch * float(decor.get("top_ratio", 0.58)))
    dh = int(ch * float(decor.get("height_ratio", 0.135)))
    dalpha = float(decor.get("alpha", 0.48))
    decor_shifted = False
    for r in (avoid.get("groups") or []):
        if not r.get("dy") or not r.get("text_box"):
            continue
        _x0, _y0, _x1, _y1 = r["text_box"]
        if dtop < _y1 and dtop + dh > _y0:       # 横条本来就是给这组字垫的底
            dtop += r["dy"]
            decor_shifted = True
            break
    decor_done = None
    if decor.get("type") == "white_glass" and dh > 0:
        dtop = max(0, min(ch - 1, dtop))
        dbottom = min(ch, max(1, dtop + dh))
        overlay = Image.new("RGBA", (cw, dbottom - dtop), (255, 255, 255, int(255 * dalpha)))
        img = img.convert("RGBA")
        img.alpha_composite(overlay, (0, dtop))
        img = img.convert("RGB")
        decor_done = {"type": "white_glass", "top": dtop, "bottom": dbottom,
                      "alpha": dalpha, "followed_text": decor_shifted}
    elif decor.get("type") == "solid" and dh > 0:
        col = tuple(decor.get("color") or [10, 123, 224])
        dtop = max(0, min(ch - 1, dtop))
        dbottom = min(ch, max(1, dtop + dh))
        overlay = Image.new("RGBA", (cw, dbottom - dtop), col + (int(255 * dalpha),))
        img = img.convert("RGBA")
        img.alpha_composite(overlay, (0, dtop))
        img = img.convert("RGB")
        decor_done = {"type": "solid", "color": list(col), "top": dtop,
                      "bottom": dbottom, "followed_text": decor_shifted}

    # ④ 落笔：位置 = 风格卡原位置 + 避让位移
    draw = ImageDraw.Draw(img)
    for p in plans:
        text, font, anchor, x = p["text"], p["font"], p["anchor"], p["x"]
        size, fill, spx, ul = p["size"], p["fill"], p["spx"], p["ul"]
        y = p["y"] + line_dy[p["i"]]
        pieces = p["pieces"]
        if pieces:
            total_w = draw.textlength(text, font=font)
            cur = {"mm": x - total_w / 2, "lm": x, "rm": x - total_w}[anchor]
            if spx > 0:
                for t, _col in pieces:
                    _draw_text_with_stroke(draw, (cur, y), t, font, INK, spx, INK, anchor="lm")
                    cur += draw.textlength(t, font=font)
                cur = {"mm": x - total_w / 2, "lm": x, "rm": x - total_w}[anchor]
            for t, col in pieces:
                draw.text((cur, y), t, font=font, fill=col, anchor="lm")
                cur += draw.textlength(t, font=font)
            seg_colors = [list(c) for _t, c in pieces]
        else:
            if spx > 0:
                _draw_text_with_stroke(draw, (x, y), text, font, fill, spx, INK, anchor=anchor)
            else:
                draw.text((x, y), text, font=font, fill=fill, anchor=anchor)
            seg_colors = None

        if ul:
            tw = draw.textlength(text, font=font)
            if anchor == "mm":
                lx0, lx1 = x - tw / 2, x + tw / 2
            elif anchor == "lm":
                lx0, lx1 = x, x + tw
            else:
                lx0, lx1 = x - tw, x
            ly = y + size * 0.5 + int(ch * float(ul.get("gap_ratio", 0.01)))
            th = max(2, int(ch * float(ul.get("thickness_ratio", 0.0026))))
            draw.rectangle([lx0, ly, lx1, ly + th], fill=tuple(ul.get("color") or [26, 26, 26]))

        rec = {
            "text": text, "y": y, "y_style": p["y"], "shifted_px": line_dy[p["i"]],
            "font_px": size, "color": list(fill),
            "color_name": _color_name(fill), "align": p["align"],
            "stroke_px": spx, "underline": bool(ul),
            "color_source": p["color_source"],
            "from_sample_line": p["from_sample"],
        }
        if seg_colors:
            rec["segments"] = [{"text": t, "color": list(c)} for t, c in pieces]
            rec["color_name"] = "+".join(_color_name(c) for c in
                                         dict.fromkeys(map(tuple, seg_colors)))
        rendered.append(rec)

    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, quality=94)
    return {
        "out": str(out),
        "fit_mode": fit_mode,
        "decor": decor_done,
        "lines": rendered,
        "line_palette": {
            "enabled": bool(pal.get("enabled", True)),
            "mode": pal.get("mode", "stack"),
            "colors": [list(c) for c in pal["colors"]],
            "rows": pal.get("rows"),
            "keyword_highlight": kw_hl,
            "applied": bool(pal_colors),
            "source": pal.get("source", "unknown"),
            "inferred_from_sample": bool(pal.get("inferred_from_sample")),
            "note": pal.get("note", ""),
            "rule": ("逐行照样片" if pal.get("mode") == "explicit" else
                     ("单行=强调色；2 行=上下两色；3 行及以上=前面全首色、末行次色"
                      if pal_colors else
                      "未启用行级配色：样片是单色封面，按 bands 原色渲染")),
        },
        "face_safe_px": FACE_SAFE_PX,
        "face": face,
        "face_avoid": avoid,
        "style_version": style.get("version", STYLE_VERSION),
        "style_measured": bool(style.get("measured")),
        "style_source": (style.get("source") or {}).get("sample_cover")
                        or (style.get("source") or {}).get("kind"),
    }


def build_cover(base: Path, title: str, subtitle: str, out: Path,
                style: dict, font_path: str, underline: bool = True) -> dict:
    """兼容旧签名：title/subtitle 两行 → 交给 render_cover。"""
    lines = [title] + ([subtitle] if subtitle else [])
    return render_cover(base, lines, style, font_path, out)


# ---------------------------------------------------------------- 兼容旧接口

def measure_glass_band(sample_cover: Path) -> dict:
    """旧接口保留（v2.16 及以前 build 用过）；新代码走 analyze_style。"""
    st = analyze_style(sample_cover)
    dec = st.get("decor") or {}
    if dec.get("type") == "none" or "top_ratio" not in dec:
        return {"measured": False}
    return {
        "measured": True,
        "top_ratio": dec["top_ratio"],
        "height_ratio": dec["height_ratio"],
        "alpha": dec.get("alpha", 0.48),
        "sample_size": st["source"]["size"],
    }


# ---------------------------------------------------------------- 子命令

def cmd_contact(args) -> int:
    ff = args.ffmpeg or _ffmpeg()
    video = Path(args.video).expanduser()
    if not video.is_file():
        print(json.dumps({"ok": False, "error": f"找不到视频: {video}"}, ensure_ascii=False))
        return 2
    dur = probe_duration(video, ff)
    if dur <= 0:
        print(json.dumps({"ok": False, "error": "读不到时长"}, ensure_ascii=False))
        return 2
    n = max(4, args.count)
    outdir = Path(args.out).expanduser()
    outdir.mkdir(parents=True, exist_ok=True)
    frames, step = [], dur / (n + 1)
    for i in range(1, n + 1):
        at = round(step * i, 2)
        p = outdir / f"候选_{i:02d}_{at}s.jpg"
        if grab_frame(video, at, p, ff, 540):
            frames.append({"index": i, "at": at, "file": str(p)})
    sheet = None
    if frames:
        cols, thumb = 4, (270, 480)
        rows = (len(frames) + cols - 1) // cols
        canvas = Image.new("RGB", (cols * thumb[0], rows * thumb[1]), (18, 18, 20))
        for k, f in enumerate(frames):
            im = Image.open(f["file"]).resize(thumb, Image.Resampling.LANCZOS)
            canvas.paste(im, ((k % cols) * thumb[0], (k // cols) * thumb[1]))
        sheet = outdir / "候选接触表.jpg"
        canvas.save(sheet, quality=90)
    print(json.dumps({
        "ok": True, "video": str(video), "duration": round(dur, 2),
        "frames": frames, "contact_sheet": str(sheet) if sheet else None,
        "next": "逐帧目视挑一张（睁眼正视 / 嘴闭合 / 构图居中），再跑 build --frame <秒>",
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_analyze(args) -> int:
    sc = Path(args.sample_cover).expanduser()
    if not sc.is_file():
        print(json.dumps({"ok": False, "error": f"找不到样片封面: {sc}"}, ensure_ascii=False))
        return 2
    style = analyze_style(sc)
    style["source"]["doctor"] = args.doctor or ""
    out = Path(args.out).expanduser()
    save_style(style, out)
    print(json.dumps({
        "ok": bool(style["measured"]),
        "style_file": str(out),
        "doctor": args.doctor or None,
        "lines": len(style["bands"]),
        "bands": [{k: b[k] for k in ("y_ratio", "font_ratio", "color_name", "align",
                                     "underline", "segments", "x_left_ratio",
                                     "x_right_ratio", "detected_by") if k in b}
                  for b in style["bands"]],
        "decor": style["decor"],
        "line_palette": style.get("line_palette"),
        "color_mode": ("单色（按样片原色）"
                       if not (style.get("line_palette") or {}).get("enabled", True)
                       else ("多色逐行照样片"
                             if (style.get("line_palette") or {}).get("mode") == "explicit"
                             else "双色照样片上下顺序")),
        "warnings": style["warnings"],
        "next": "打开 json 核一遍（行数/位置/字号），改完用 build --style 直接复用；"
                "一位医生只量一次。配色已按样片自动判定单色/双色（见 color_mode），"
                "想强制白黄分行就 build 时加 --line-colors \"#FFFFFF,#FFD400\"。",
    }, ensure_ascii=False, indent=2))
    return 0 if style["measured"] else 5


def cmd_build(args) -> int:
    ff = args.ffmpeg or _ffmpeg()
    video = Path(args.video).expanduser()
    out = Path(args.out).expanduser()
    if not video.is_file():
        print(json.dumps({"ok": False, "error": f"找不到视频: {video}"}, ensure_ascii=False))
        return 2

    # 文案行：--lines "A|B" 优先，其次 --title/--subtitle
    if args.lines:
        lines = [s.strip() for s in args.lines.replace("\n", "|").split("|") if s.strip()]
    else:
        lines = [args.title] + ([args.subtitle] if args.subtitle else [])
    if not lines or not lines[0]:
        print(json.dumps({"ok": False, "error": "必须给文案：--lines \"第一行|第二行\""},
                         ensure_ascii=False))
        return 2

    # 风格来源：--style > --sample-cover > --sample-lib/--doctor > 内置兜底
    style, style_src, sample_cover = None, None, None
    if args.style:
        try:
            style = load_style(Path(args.style).expanduser())
            style_src = "style_file"
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "error": f"风格卡读不了: {exc}"}, ensure_ascii=False))
            return 2
    if style is None and not args.sample_cover and args.sample_lib and args.doctor:
        got = find_doctor_cover(Path(args.sample_lib).expanduser(), args.doctor, args.type)
        if got:
            sample_cover = got
            style_src = "sample_lib"
    if style is None and sample_cover is None and args.sample_cover:
        sample_cover = Path(args.sample_cover).expanduser()
        style_src = "sample_cover"
    if sample_cover is not None:
        if not sample_cover.is_file():
            print(json.dumps({"ok": False, "error": f"找不到样片封面: {sample_cover}"},
                             ensure_ascii=False))
            return 2
        measured = analyze_style(sample_cover)
        if measured["measured"]:
            style, style_src = measured, style_src or "sample_cover"
        else:
            style, style_src = default_style(), "builtin_default(measure_failed)"
    if style is None:
        style, style_src = default_style(), "builtin_default"

    # 手工覆盖
    for key, val in (("top_ratio", args.glass_top), ("height_ratio", args.glass_height),
                     ("alpha", args.glass_alpha)):
        if val is not None:
            style.setdefault("decor", {})[key] = val

    # 封面配色：行级双色（上行白 / 下行黄），与视频字幕的关键词高亮是两回事
    pal = norm_line_palette(style.get("line_palette"))
    if args.no_line_palette:
        pal["enabled"] = False
    if args.line_colors:
        try:
            pal["colors"] = [list(c) for c in _parse_colors_arg(args.line_colors)]
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 2
        pal["enabled"] = True
    if args.keep_keyword_highlight:
        pal["keyword_highlight"] = True
    style["line_palette"] = pal

    # 人脸避让：命令行 > 风格卡 > 默认 auto。
    # 存在风格卡里是为了「这位医生的封面本来就把字压在肩上」时只需设一次。
    fa_mode = args.face_avoid or str(style.get("face_avoid") or "auto")
    if fa_mode not in FACE_AVOID_MODES:
        fa_mode = "auto"
    fbox = None
    if args.face_box:
        try:
            fbox = [float(v) for v in args.face_box.replace("，", ",").split(",") if v.strip()]
            if len(fbox) != 4:
                raise ValueError
        except ValueError:
            print(json.dumps({"ok": False, "error": "--face-box 要 4 个数：x0,y0,x1,y1"},
                             ensure_ascii=False))
            return 2
    if args.face_shift_max is not None:
        global FACE_MAX_SHIFT
        FACE_MAX_SHIFT = max(0.005, float(args.face_shift_max))

    tmp = out.parent / f"_帧_{int(args.frame * 1000)}.jpg"
    if not grab_frame(video, args.frame, tmp, ff, 1080):
        print(json.dumps({"ok": False, "error": "抽帧失败"}, ensure_ascii=False))
        return 2

    # 门禁：底图不许是样片封面
    if sample_cover is not None:
        too_close, mad = images_too_similar(tmp, sample_cover)
        if too_close:
            print(json.dumps({
                "ok": False,
                "error": "底图与样片封面几乎是同一张图（MAD=%.2f），禁止用样片顶替" % mad,
                "frame": args.frame,
            }, ensure_ascii=False, indent=2))
            return 4

    try:
        info = render_cover(tmp, lines, style, args.font or find_font(), out,
                            face_avoid=fa_mode, face_box=fbox)
    except RuntimeError as exc:
        print(json.dumps({
            "ok": False, "error": str(exc), "face_avoid": fa_mode,
            "frame": args.frame,
            "hint": "换一帧（人坐回去、不要凑近镜头），或用 --face-box 手工框人脸，"
                    "或改 --face-avoid auto 让它自己小位移让开",
        }, ensure_ascii=False, indent=2))
        return 5

    fa = info.get("face_avoid") or {}
    warnings = list(style.get("warnings", []))
    if not fa.get("ok", True):
        warnings.append("警告：字压到人脸且自动避让放不下（%s）。%s"
                        % (fa.get("reason"), fa.get("hint", "")))
    if fa.get("reason") == "no_face_detected":
        warnings.append("警告：这次没测到人脸，避让检查没生效，必须人工目视文字是否压脸")
    if fa.get("near_face"):
        warnings.append("提示：有文字贴脸较近但没盖住脸（%s），已按风格卡原版式保留"
                        % fa["near_face"])
    info.update({
        "ok": True,
        "warnings": warnings,
        "video": str(video),
        "frame_seconds": args.frame,
        "base_frame_md5": hashlib.md5(Image.open(tmp).convert("RGB").tobytes()).hexdigest()[:12],
        "base_is_sample_cover": False,
        "style_used_from": style_src,
        "sample_cover_used_as": "layout_only" if sample_cover else "none",
        "style_warnings": style.get("warnings", []),
        "next": "人工目视：配色是否符合这位医生一贯的风格（有样片就照样片，没样片用白黄分行）？"
                "**字有没有压到脸**（face_avoid.applied=false 时要自己看一眼）？"
                "背景条是否只覆盖一条横条、下方画面完整露出？",
    })
    if args.dump_style:
        p = save_style(style, Path(args.dump_style).expanduser())
        info["style_dumped"] = str(p)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="封面：本片抽帧 + 该医生样片封面的风格卡（底图不许用样片）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("contact", help="抽候选帧并拼接触表")
    c.add_argument("--video", required=True)
    c.add_argument("--out", required=True)
    c.add_argument("--count", type=int, default=12)
    c.add_argument("--ffmpeg", default="")
    c.set_defaults(func=cmd_contact)

    a = sub.add_parser("analyze", help="从样片封面量风格卡（一位医生一次）")
    a.add_argument("--sample-cover", required=True)
    a.add_argument("--out", required=True, help="风格卡 json 落地路径")
    a.add_argument("--doctor", default="", help="医生名，只写进 source 便于追溯")
    a.set_defaults(func=cmd_analyze)

    b = sub.add_parser("build", help="按风格卡把本片抽帧渲染成封面")
    b.add_argument("--video", required=True)
    b.add_argument("--frame", type=float, required=True, help="抽帧秒数")
    b.add_argument("--lines", default="", help='文案，多行用 | 分隔："第一行|第二行"')
    b.add_argument("--title", default="", help="（旧参数）第一行")
    b.add_argument("--subtitle", default="", help="（旧参数）第二行")
    b.add_argument("--out", required=True)
    b.add_argument("--style", default="", help="风格卡 json（analyze 产出，可人工微调）")
    b.add_argument("--sample-cover", default="", help="样片封面：只量风格，不进成图")
    b.add_argument("--sample-lib", default="", help="样片库根：配合 --doctor 自动找该医生封面")
    b.add_argument("--doctor", default="")
    b.add_argument("--type", default="oral", choices=["oral", "live"])
    b.add_argument("--glass-top", type=float, default=None, help="覆盖背景条顶边比例")
    b.add_argument("--glass-height", type=float, default=None)
    b.add_argument("--glass-alpha", type=float, default=None)
    b.add_argument("--line-colors", default="",
                   help='行级配色，逗号分隔十六进制：默认 "#FFFFFF,#FFD400"（上行白/下行黄）。'
                        '想换顺序就写 "#FFD400,#FFFFFF"')
    b.add_argument("--no-line-palette", action="store_true",
                   help="关掉行级双色，回到风格卡 bands 里量到的原色（该医生确实单色封面时用）")
    b.add_argument("--keep-keyword-highlight", action="store_true",
                   help="允许封面行内关键词分段上色（默认关：那是视频字幕的做法，封面不做）")
    b.add_argument("--face-avoid", default="", choices=["", "auto", "off", "strict"],
                   help="字不许压脸。auto（默认）小位移自动让开；strict 让不开就直接报错不出图；"
                        "off 不检测（该医生风格本来就是压在肩上/胸前的才用）")
    b.add_argument("--face-box", default="",
                   help="手工框人脸：'x0,y0,x1,y1'，比例(0~1)或像素都认。检测不到脸时用这个兜底")
    b.add_argument("--face-shift-max", type=float, default=None,
                   help="auto 模式最多整体挪多少（占画布高比例，默认 %.3f）" % FACE_MAX_SHIFT)
    b.add_argument("--dump-style", default="", help="把这次用的风格卡另存一份，方便微调")
    b.add_argument("--font", default="")
    b.add_argument("--ffmpeg", default="")
    b.set_defaults(func=cmd_build)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
