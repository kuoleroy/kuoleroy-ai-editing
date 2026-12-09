#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""造一个「全要素验收」测试工程：BGM / 贴纸 / 转场 / 音效 / 滤镜 / 特效 / 文字动效，
点开剪映就能一项一项对着看。

为什么还要再造一个（上一个 `make_trim_probe_draft.py` 只验分段）：
分段探针只能证明「切点对不对」，证明不了「BGM 铺没铺上、贴纸剪映认不认、
转场挂没挂住、音效是不是云端资源」。这些恰恰是**只能在剪映里点开才知道**的部分，
所以本工程把六类元素放进同一条 18 秒片子里，一段验一类：

  SEG A 0-3s   红   转场「叠化」  贴纸①三色箭头   音效「唰」卡切点
  SEG B 3-6s   橙   转场「闪白」  贴纸②绿色对号   音效「叮」
  SEG C 6-9s   绿   转场「向右」  贴纸③红圈重点   + 视频特效「五彩纸屑」
  SEG D 9-12s  蓝   转场「闪黑」  贴纸④重点来了   音效「啵」
  SEG E 12-15s 紫   转场「叠化」  贴纸⑤加载进度   音效「砰」
  SEG F 15-18s 青   收尾：BGM 淡出 1.5s

三个「一听就知」的设计：
  1. 原声每段只在**开头 1.2 秒**响一个音调（440/554/659/880/1109/1319Hz），
     后 1.8 秒留白 —— 这样才听得清 BGM 和音效，否则纯音会把它们盖住。
  2. BGM 只做 6 秒，loop 铺 3 遍 —— 正好验证「短 BGM 循环铺满」和接缝 0.06s 微淡。
  3. 音效本地只放占位 wav，名字按剪映音效库命名（`sfx_唰.wav`），
     构建后由 `build_full_draft.inject_cloud_sfx` 换成云端 `resource_id`，
     所以工程里那 6 条音效应该显示成**剪映素材库音效**、换机器也不丢。

用法：
    python scripts/make_element_probe_draft.py                 # 造到默认草稿目录
    python scripts/make_element_probe_draft.py --json          # 机器可读
    python scripts/make_element_probe_draft.py --keep-media    # 保留素材便于改
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCRIPTS = Path(__file__).resolve().parent
SKILL_DIR = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import fflocate  # noqa: E402
import pathportable as pp  # noqa: E402

SEC = 1_000_000
W, H, FPS = 1080, 1920, 30
SEG_DUR = 3.0
SR = 48000
DEFAULT_NAME = "_测试_全要素验收_可删"

# 字体从 SystemRoot 解析，不写死系统盘（同事的系统盘不一定是 C:）
_WINDIR = (os.environ.get("SystemRoot") or os.environ.get("WINDIR") or "").rstrip("/\\")
_FONT_DIR = Path(_WINDIR) / "Fonts" if _WINDIR else Path("Fonts")
FONT_CN = str(_FONT_DIR / "msyh.ttc")
FONT_CN_BD = str(_FONT_DIR / "msyhbd.ttc")
FONT_NUM = str(_FONT_DIR / "arialbd.ttf")
# ffmpeg 的 drawtext 里，Windows 盘符冒号必须转义
FF_FONT = FONT_CN.replace(":", "\\:")

BGM_SECONDS = 6.0          # 故意短于成片，用来验 loop 铺轨
BGM_LOOP = True
BGM_VOLUME = 0.12          # 公司基线 6%-19%
SFX_VOLUME = 0.55
VOICE_VOLUME = 0.80

# 六段：色 / 音调 / 转场 / 贴纸（resource_id, 名字）/ 本段验证项
SEGMENTS = [
    {"no": 1, "label": "A", "color": (192, 57, 43), "freq": 440.0,
     "trans": "闪白", "sfx": "唰",
     "sticker": ("7442246909865053479", "引导重点-三色向下箭头符号"),
     "checks": ["转场「闪白」：切换瞬间整屏白一下",
                "贴纸①：左侧三色箭头弹入"]},
    {"no": 2, "label": "B", "color": (230, 126, 34), "freq": 554.0,
     "trans": "叠化", "sfx": "叮",
     "sticker": ("7442247149083036939", "互动引导-正确绿色对号打勾"),
     "checks": ["转场「叠化」：橙绿两色渐变融合",
                "贴纸②：右侧绿色对号"]},
    {"no": 3, "label": "C", "color": (39, 174, 96), "freq": 659.0,
     "trans": "向右", "sfx": "综艺叮声",
     "sticker": ("7669710472370801945", "红色圈重点"),
     "checks": ["转场「向右」：整屏向右滑走",
                "特效「五彩纸屑」覆盖本段 6.0-8.5s"]},
    {"no": 4, "label": "D", "color": (41, 128, 185), "freq": 880.0,
     "trans": "闪黑", "sfx": "啵一声",
     "sticker": ("7525717754679414078", "综艺情绪-重点来了"),
     "checks": ["转场「闪黑」：切换瞬间黑一下",
                "字幕④挂缩放弹跳关键帧"]},
    {"no": 5, "label": "E", "color": (142, 68, 173), "freq": 1109.0,
     "trans": "叠化", "sfx": "砰，拳击声",
     "sticker": ("7451807218552360201", "Loading进度条提示"),
     "checks": ["转场复用「叠化」，BGM 进入第 3 遍",
                "贴纸⑤：加载进度条"]},
    {"no": 6, "label": "F", "color": (22, 160, 133), "freq": 1319.0,
     "trans": "", "sfx": "",
     "sticker": ("7451806976591351066", "Wow 哇哦 爆炸框"),
     "checks": ["收尾：BGM 最后 1.5s 淡出",
                "贴纸⑥：Wow 爆炸框"]},
]

TOTAL = SEG_DUR * len(SEGMENTS)

# 音效布点：卡切点前 0.10s（耳朵听到「唰」时画面刚好切走）+ 一条开场系统音
SFX_PLAN = [
    {"t": 0.20, "name": "综艺开始 系统音", "dur": 0.60, "kind": "start"},
    {"t": 2.90, "name": "唰", "dur": 0.50, "kind": "swoosh"},
    {"t": 5.90, "name": "叮", "dur": 0.80, "kind": "ding"},
    {"t": 8.90, "name": "综艺叮声", "dur": 0.90, "kind": "chime"},
    {"t": 11.90, "name": "啵一声", "dur": 0.40, "kind": "pop"},
    {"t": 14.90, "name": "砰，拳击声", "dur": 0.37, "kind": "punch"},
]

SUB_LINES = [
    "① 叠化：切点处两段画面交叠",
    "② 闪白：切换瞬间整屏发白",
    "③ 向右：画面整体向右滑走",
    "④ 闪黑：切换瞬间整屏变黑",
    "⑤ 叠化：第五个切点再叠一次",
    "⑥ BGM：最后 1.5 秒慢慢淡出",
]

# 关键句整句异色的两条演示（正式片由 build_full_draft.plan_emphasis 自动挑，每 30s 3–4 句）
SENT_DEMO = {3: "yellow", 5: "red"}


def log(msg: str) -> None:
    print(f"[造工程] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 音频合成
def write_wav(path: Path, samples: list, sr: int = SR) -> None:
    """单声道 float(-1..1) → 16bit PCM wav。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = bytearray()
    for x in samples:
        v = int(max(-1.0, min(1.0, x)) * 32000)
        frames += int(v).to_bytes(2, "little", signed=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(bytes(frames))


def make_voice(path: Path) -> Path:
    """原声：每段开头 1.2s 一个音调，其余留白（给 BGM / 音效让耳）。"""
    total = int(TOTAL * SR)
    buf = [0.0] * total
    for i, seg in enumerate(SEGMENTS):
        st = int(i * SEG_DUR * SR)
        n = int(1.2 * SR)
        for k in range(n):
            t = k / SR
            env = min(1.0, t / 0.012)
            if t > 0.80:
                env *= max(0.0, (1.2 - t) / 0.40)
            buf[st + k] += 0.24 * env * math.sin(2 * math.pi * seg["freq"] * t)
    write_wav(path, buf)
    return path


CHORDS = [(261.63, 329.63, 392.00),   # C
          (220.00, 261.63, 329.63),   # Am
          (174.61, 220.00, 261.63)]   # F


def make_bgm(path: Path) -> Path:
    """6 秒柔和三和弦（C-Am-F 各 2s），首尾 0.08s 微淡，便于循环。"""
    seg = int(2.0 * SR)
    buf = [0.0] * (seg * len(CHORDS))
    for ci, chord in enumerate(CHORDS):
        st = ci * seg
        for k in range(seg):
            t = k / SR
            env = min(1.0, t / 0.07) * min(1.0, (2.0 - t) / 0.30)
            v = 0.0
            for i, f in enumerate(chord):
                v += math.sin(2 * math.pi * f * t + i * 0.9)
                v += 0.22 * math.sin(2 * math.pi * f * 2 * t + i * 1.7)   # 一点泛音
            buf[st + k] += 0.050 * env * v
    fade = int(0.08 * SR)
    for k in range(fade):
        buf[k] *= k / fade
        buf[-1 - k] *= k / fade
    write_wav(path, buf)
    return path


def make_sfx_file(path: Path, kind: str, dur: float) -> Path:
    """本地占位音效：音色做像一点，万一云端化失败也能听出是哪一条。"""
    n = int(dur * SR)
    buf = [0.0] * n
    rnd = 12345
    for k in range(n):
        t = k / SR
        rnd = (1103515245 * rnd + 12345) & 0x7FFFFFFF
        noise = (rnd / 0x7FFFFFFF) * 2 - 1
        if kind == "swoosh":
            v = 0.55 * noise * math.exp(-6.0 * t) * (0.4 + 0.6 * min(1.0, t / 0.08))
        elif kind == "ding":
            v = 0.65 * math.sin(2 * math.pi * 1800 * t) * math.exp(-9.0 * t)
        elif kind == "chime":
            v = (0.5 * math.sin(2 * math.pi * 1568 * t)
                 + 0.28 * math.sin(2 * math.pi * 2093 * t)) * math.exp(-6.0 * t)
        elif kind == "pop":
            v = 0.7 * math.sin(2 * math.pi * 190 * t) * math.exp(-26.0 * t)
        elif kind == "punch":
            v = (0.75 * math.sin(2 * math.pi * 72 * t) * math.exp(-13.0 * t)
                 + 0.35 * noise * math.exp(-30.0 * t))
        elif kind == "start":
            v = 0.0
            for i, f in enumerate((523.25, 659.25, 783.99)):
                on = 1.0 if t >= i * 0.11 else 0.0
                v += 0.22 * on * math.sin(2 * math.pi * f * t)
            v *= math.exp(-2.6 * max(0.0, t - 0.22))
        else:
            v = 0.4 * math.sin(2 * math.pi * 440 * t) * math.exp(-8.0 * t)
        buf[k] = max(-1.0, min(1.0, v))
    write_wav(path, buf)
    return path


# ---------------------------------------------------------------- 画面底图
def _fit_text(draw, text: str, font_path: str, max_w: int, start: int) -> object:
    from PIL import ImageFont
    size = start
    while size > 20:
        f = ImageFont.truetype(font_path, size)
        if draw.textlength(text, font=f) <= max_w:
            return f
        size -= 2
    return ImageFont.truetype(font_path, 20)


def make_card(path: Path, seg: dict, idx: int, total: int, first_t: float) -> Path:
    """一张 1080x1920 的段底图：渐变 + 网格 + 巨大段号 + 验证项 + 底部刻度尺。

    刻度尺画的是**整条片子的时间轴**（0..18s），当前段用亮色块标出，
    所以一眼就能确认「这一段在整片里的位置对不对」。
    """
    from PIL import Image, ImageDraw, ImageFont

    top = (17, 21, 27)
    c = seg["color"]
    img = Image.new("RGB", (W, H), top)
    d = ImageDraw.Draw(img)

    # 垂直渐变：深灰 → 主题色(压暗) → 近黑
    mid = tuple(int(x * 0.62) for x in c)
    for y in range(H):
        r = y / (H - 1)
        if r < 0.62:
            k = r / 0.62
            col = tuple(int(top[i] + (mid[i] - top[i]) * k) for i in range(3))
        else:
            k = (r - 0.62) / 0.38
            col = tuple(int(mid[i] * (1 - k) + (10 + i) * k) for i in range(3))
        d.line([(0, y), (W, y)], fill=col)

    # 细网格（只做质感，不能抢中央信息）
    for x in range(0, W, 90):
        d.line([(x, 0), (x, H)], fill=(255, 255, 255, 8), width=1)
    for y in range(0, H, 90):
        d.line([(0, y), (W, y)], fill=(255, 255, 255, 8), width=1)

    # 内描边
    d.rectangle([26, 26, W - 26, H - 26], outline=(255, 255, 255, 60), width=3)

    # 顶部栏
    f_top = ImageFont.truetype(FONT_CN, 34)
    d.text((72, 78), "全要素验收 · ELEMENT PROBE", font=f_top, fill=(235, 238, 242))
    f_seg = ImageFont.truetype(FONT_NUM, 34)
    seg_txt = f"{seg['no']:02d} / {total:02d}"
    tw = d.textlength(seg_txt, font=f_seg)
    d.text((W - 72 - tw, 78), seg_txt, font=f_seg, fill=(255, 255, 255))
    d.line([(72, 132), (W - 72, 132)], fill=(255, 255, 255, 70), width=2)

    # 中央巨大段号
    f_big = ImageFont.truetype(FONT_NUM, 430)
    num = f"{seg['no']:02d}"
    nw = d.textlength(num, font=f_big)
    d.text(((W - nw) / 2, 470), num, font=f_big, fill=(255, 255, 255))

    # 时间区间
    f_t = ImageFont.truetype(FONT_CN, 62)
    rng = f"{first_t:.0f} – {first_t + SEG_DUR:.0f} 秒"
    tw2 = d.textlength(rng, font=f_t)
    d.text(((W - tw2) / 2, 930), rng, font=f_t, fill=(255, 255, 255))

    # 段标签 + 验证项
    f_lab = ImageFont.truetype(FONT_CN_BD, 46)
    lab = f"SEG {seg['label']}"
    lw = d.textlength(lab, font=f_lab)
    d.text(((W - lw) / 2, 1030), lab, font=f_lab, fill=(255, 224, 102))

    y = 1150
    for line in seg["checks"]:
        f_line = _fit_text(d, line, FONT_CN, W - 240, 42)
        lw2 = d.textlength(line, font=f_line)
        d.text(((W - lw2) / 2, y), line, font=f_line, fill=(236, 240, 245))
        y += 72
    x0, x1 = 90, W - 90
    y0 = 1700
    per = (x1 - x0) / TOTAL
    d.line([(x0, y0), (x1, y0)], fill=(255, 255, 255, 90), width=3)
    s_start = (seg["no"] - 1) * SEG_DUR
    d.rectangle([x0 + s_start * per, y0 - 16, x0 + (s_start + SEG_DUR) * per, y0 + 16],
                fill=(255, 224, 102))
    f_tick = ImageFont.truetype(FONT_NUM, 28)
    for s in range(0, int(TOTAL) + 1):
        X = x0 + s * per
        long_tick = (s % 3 == 0)
        d.line([(X, y0 - (30 if long_tick else 12)), (X, y0 + (30 if long_tick else 12))],
               fill=(255, 255, 255), width=3 if long_tick else 1)
        if long_tick:
            t = f"{s}"
            tw3 = d.textlength(t, font=f_tick)
            d.text((X - tw3 / 2, y0 + 40), t, font=f_tick, fill=(210, 215, 222))

    # 贴纸不画框也不画标线：剪映会把贴纸真渲染出来，画框只会挡住中央信息
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "PNG")
    return path


def compose_video(cards: list[Path], voice: Path, out: Path) -> Path:
    """把 6 张底图串成 18 秒视频（每段叠一个动态真实秒数），音轨用原声。"""
    ffmpeg = fflocate.find_or_raise("ffmpeg")
    inputs: list[str] = []
    for c in cards:
        inputs += ["-loop", "1", "-framerate", str(FPS), "-t", f"{SEG_DUR}", "-i", str(c)]
    inputs += ["-i", str(voice)]

    chains = []
    for i, seg in enumerate(SEGMENTS):
        base = int(round((seg["no"] - 1) * SEG_DUR))
        # 右上角动态真实秒数：t 是本段内时间，加段基准 → 显示原片真实秒
        expr = (f"drawtext=fontfile='{FF_FONT}':"
                f"text='T\\=%{{eif\\:trunc(t)+{base}\\:d}}s':"
                f"fontsize=40:fontcolor=white@0.85:"
                f"x=w-tw-72:y=150")
        chains.append(f"[{i}:v]{expr},setsar=1[v{i}]")
    chains.append("".join(f"[v{i}]" for i in range(len(SEGMENTS)))
                  + f"concat=n={len(SEGMENTS)}:v=1:a=0[v]")

    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *inputs,
           "-filter_complex", ";".join(chains),
           "-map", "[v]", "-map", f"{len(cards)}:a",
           "-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
           "-pix_fmt", "yuv420p", "-r", str(FPS),
           "-c:a", "aac", "-b:a", "160k", "-t", f"{TOTAL}", str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0 or not out.is_file():
        raise SystemExit(f"刻度视频生成失败：{(r.stderr or '').strip()[:800]}")
    return out


def build_media(media: Path) -> dict:
    cards = [make_card(media / "cards" / f"card_{s['no']:02d}.png", s, i, len(SEGMENTS),
                       (s["no"] - 1) * SEG_DUR)
             for i, s in enumerate(SEGMENTS)]
    voice = make_voice(media / "probe_voice.wav")
    bgm = make_bgm(media / "BGM" / "bgm_loop.wav")
    sfx = []
    for it in SFX_PLAN:
        p = make_sfx_file(media / "音效" / f"sfx_{it['name']}.wav", it["kind"], it["dur"])
        sfx.append(p)
    video = compose_video(cards, voice, media / "probe_source.mp4")
    log(f"素材就绪：{video.name} / {voice.name} / {bgm.name} / {len(sfx)} 条音效")
    return {"video": video, "voice": voice, "bgm": bgm, "sfx": sfx,
            "cards": cards}


# ---------------------------------------------------------------- 建草稿
def build_draft(drafts: Path, name: str) -> tuple[Path, dict]:
    """建 10 轨。素材在 create_draft **之后**生成——allow_replace=True 会清空目录。"""
    import pyJianYingDraft as jy

    drafts.mkdir(parents=True, exist_ok=True)
    folder = jy.DraftFolder(str(drafts))
    script = folder.create_draft(name, W, H, fps=FPS, allow_replace=True)
    # 探针脚本会在剪映草稿目录里留一个工程；不说一句，同事会以为是自己的片子
    print(f"[探针] 已在 {drafts} 创建草稿「{name}」，看完可手动删除",
          file=sys.stderr, flush=True)
    target = drafts / name
    media = target / "probe_media"
    media.mkdir(parents=True, exist_ok=True)
    assets = build_media(media)

    full_us = int(round(TOTAL * SEC))
    vmat = jy.VideoMaterial(str(assets["video"]), material_name=assets["video"].name)
    amat = jy.AudioMaterial(str(assets["voice"]), material_name="probe_voice.wav")

    # ── ① 滤镜轨：必须第一个建（剪映 UI 同组按创建顺序排，滤镜要压在最上）
    import build_full_draft as bfd
    script.append_track(jy.TrackSpec(jy.TrackType.filter, name="滤镜"))
    script.add_filter(jy.FilterType.青橙电影, jy.Timerange(0, full_us),
                      track_name="滤镜", intensity=22)

    # ── ② 顶标题（黄底胶囊 PNG + 黑字，双色）
    top_title = "全要素验收 · 剪映里逐项对照"
    top_ref = script.append_track(jy.TrackSpec(jy.TrackType.text, name="顶标题"))
    tseg = jy.TextSegment(
        top_title, jy.Timerange(0, full_us), font=jy.FontType.文轩体,
        style=jy.TextStyle(size=12, bold=True, color=(0, 0, 0), align=1,
                           auto_wrapping=False),
        clip_settings=jy.ClipSettings(transform_y=0.84))
    bfd.patch_text_highlight(tseg, [(6, len(top_title))], (0.86, 0.19, 0.16))
    tseg.add_animation(jy.TextIntro.向上滑动, "0.30s")
    script.add_segment(tseg, top_ref)
    _tw, _th = bfd.estimate_text_px(top_title, 12)
    pill = bfd.make_pill_png(target / "probe_media" / "标题底条.png",
                             int(_tw + 88), int(_th + 52), "#FFD400", 0.5)
    pill_ref = script.append_track(jy.TrackSpec(jy.TrackType.video, name="标题底条"))
    script.add_segment(jy.VideoSegment(jy.VideoMaterial(str(pill), material_name=pill.name),
                                       jy.Timerange(0, full_us), volume=0.0,
                                       clip_settings=jy.ClipSettings(transform_y=0.84)),
                       pill_ref)

    # ── ③ 字幕：六条，关键词变黄；④挂弹跳、②挂循环动画
    #    另挑第 3、5 条演示「关键句整句异色」（黄句红词 / 红句黄词），
    #    这是正式片里区分「重点句」和「别做句」的写法。
    sub_ref = script.append_track(jy.TrackSpec(jy.TrackType.text, name="字幕"))
    hl_rgb = (1.0, 0.8314, 0.0)
    for i, (seg, text) in enumerate(zip(SEGMENTS, SUB_LINES)):
        st = int(round((seg["no"] - 1) * SEG_DUR * SEC))
        du = int(round(SEG_DUR * SEC))
        s = jy.TextSegment(
            text, jy.Timerange(st, du), font=jy.FontType.文轩体,
            style=jy.TextStyle(size=12, bold=True, color=(1, 1, 1), align=1,
                               auto_wrapping=False),
            border=jy.TextBorder(color=(0.05, 0.06, 0.08), width=0.092),
            shadow=jy.TextShadow(color=(0, 0, 0), alpha=0.55, distance=3,
                                 diffuse=8, angle=-45),
            clip_settings=jy.ClipSettings(transform_y=-0.20))
        rng = bfd.highlight_ranges(text, ["叠化", "闪白", "向右", "闪黑", "BGM"])
        demo = SENT_DEMO.get(seg["no"])
        if demo:
            bfd.patch_text_highlight(
                s, [(0, len(text))],
                bfd.SUB_SENT_YELLOW_RGB if demo == "yellow" else bfd.SUB_SENT_RED_RGB)
        elif rng:
            bfd.patch_text_highlight(s, rng, hl_rgb)
        s.add_animation(jy.TextIntro.渐显, "0.18s")
        s.add_animation(jy.TextOutro.渐隐, "0.12s")
        if seg["no"] == 2:
            s.add_animation(jy.TextLoopAnim.字体变换)      # 循环动画单独验一条
        if seg["no"] == 4:
            for off, val in (("0s", 0.88), ("0.12s", 1.05), ("0.26s", 1.0)):
                s.add_keyframe(jy.KeyframeProperty.uniform_scale, off, val)
        script.add_segment(s, sub_ref)

    # ── ⑤ 免责声明
    dis_ref = script.append_track(jy.TrackSpec(jy.TrackType.text, name="免责声明"))
    dis = jy.TextSegment(
        "测试工程｜画面与声音均由脚本生成，无版权素材，看完可直接删除",
        jy.Timerange(0, full_us), font=jy.FontType.文轩体,
        style=jy.TextStyle(size=7, bold=False, color=(0.92, 0.93, 0.95), align=1,
                           auto_wrapping=False),
        border=jy.TextBorder(color=(0, 0, 0), width=0.05),
        clip_settings=jy.ClipSettings(transform_y=-0.91))
    script.add_segment(dis, dis_ref)

    # ── ⑥ 贴纸：6 个剪映原生 resource_id（剪映打开时自己下载渲染，可双击换）
    st_ref = script.append_track(jy.TrackSpec(jy.TrackType.sticker, name="贴纸"))
    for i, seg in enumerate(SEGMENTS):
        rid, sname = seg["sticker"]
        t = (seg["no"] - 1) * SEG_DUR + 0.45
        du = 2.15
        left = (seg["no"] % 2 == 1)
        cs = jy.ClipSettings(scale_x=0.40, scale_y=0.40,
                             transform_x=-0.30 if left else 0.30,
                             transform_y=0.26 if left else -0.06)
        sseg = jy.StickerSegment(rid, jy.Timerange(int(round(t * SEC)), int(round(du * SEC))),
                                 clip_settings=cs)
        # 弹跳缩放（绝对值，不是倍率）
        for off, val in (("0s", 0.232), ("0.15s", 0.472), ("0.30s", 0.40)):
            sseg.add_keyframe(jy.KeyframeProperty.uniform_scale, off, val)
        script.add_segment(sseg, st_ref)

    # ── ⑦ 视频分镜：6 段，源时间连续（0-3 / 3-6 …），target 首尾严格相接
    vref = script.append_track(jy.TrackSpec(jy.TrackType.video, name="视频分镜"))
    aref = script.append_track(jy.TrackSpec(jy.TrackType.audio, name="原声"))
    pos, seg_positions = 0, []
    for seg in SEGMENTS:
        du = int(round(SEG_DUR * SEC))
        si = int(round((seg["no"] - 1) * SEG_DUR * SEC))
        script.add_segment(
            jy.VideoSegment(vmat, jy.Timerange(pos, du),
                            source_timerange=jy.Timerange(si, du), volume=0.0), vref)
        script.add_segment(
            jy.AudioSegment(amat, jy.Timerange(pos, du),
                            source_timerange=jy.Timerange(si, du),
                            volume=VOICE_VOLUME), aref)
        seg_positions.append((pos, du))
        pos += du

    # ── ⑧ BGM：6s 素材 loop 铺满 18s（3 段），音量 12%，淡入 1s / 淡出 1.5s
    bgm_mat = jy.AudioMaterial(str(assets["bgm"]), material_name=assets["bgm"].name)
    mat_us = int(getattr(bgm_mat, "duration", 0) or 0) or int(BGM_SECONDS * SEC)
    pieces = bfd.plan_bgm_pieces(mat_us, full_us, BGM_LOOP, 1.0, 1.5, 0.06)
    bgm_ref = script.append_track(jy.TrackSpec(jy.TrackType.audio, name="BGM"))
    for t0, du, _fi, _fo in pieces:
        script.add_segment(
            jy.AudioSegment(bgm_mat, jy.Timerange(t0, du),
                            source_timerange=jy.Timerange(0, du), volume=BGM_VOLUME),
            bgm_ref)

    # ── ⑨ 转场音效：6 条，本地占位 wav（构建后换成剪映云端 resource_id）
    sfx_ref = script.append_track(jy.TrackSpec(jy.TrackType.audio, name="转场音效"))
    for it, p in zip(SFX_PLAN, assets["sfx"]):
        du = int(round(min(it["dur"], TOTAL - it["t"]) * SEC))
        # 素材名去掉 sfx_ 前缀：剪映里显示的就是「唰」「叮」这种干净名字，
        # 也让 inject_cloud_sfx 能按名字直接命中音效库。
        clean = p.stem[4:] if p.stem.lower().startswith("sfx_") else p.stem
        script.add_segment(
            jy.AudioSegment(jy.AudioMaterial(str(p), material_name=clean),
                            jy.Timerange(int(round(it["t"] * SEC)), du),
                            source_timerange=jy.Timerange(0, du), volume=SFX_VOLUME),
            sfx_ref)

    # ── ⑩ 视频特效：只覆盖 C 段（6-8.5s），一眼能看出有 / 没有
    fx_ref = script.append_track(jy.TrackSpec(jy.TrackType.effect, name="特效"))
    script.add_effect(jy.VideoSceneEffectType.五彩纸屑,
                      jy.Timerange(int(6.0 * SEC), int(2.5 * SEC)), track_name="特效")

    script.save()
    log(f"工程已写出：{target}（10 轨 / {TOTAL:.0f}s）")
    return target, assets


# ---------------------------------------------------------------- 收尾
def finish(target: Path, drafts: Path, name: str, assets: dict) -> dict:
    """转场 / 音效云端化 / meta / Timelines / 封面，全部复用生产函数。"""
    import build_full_draft as bfd
    import make_trim_probe_draft as mtp

    content = target / "draft_content.json"
    steps = {}

    # 转场：挂在后一段，前段 end 必须严格等于后段 start。
    # duration_us=0 → 每个转场用**资源自己的默认时长**（剪映 UI 里刚加转场时的值）。
    # 以前统一写 0.35s，是凭空的数；闪白这类「一闪而过」的转场在真实工程里只有 140–180ms，
    # 而叠化 220–400ms —— 不同转场本来就该有不同时长，统一值既不像人剪的，也更容易被剪映判为异常。
    names = [s["trans"] for s in SEGMENTS if s["trans"]]
    tr = bfd.inject_transitions(content, names, duration_us=0)
    steps["transition"] = tr

    # 音效 → 剪映云端资源（type=sound + resource_id）
    data = json.loads(content.read_text(encoding="utf-8"))
    sfxr = bfd.inject_cloud_sfx(data)
    content.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                       encoding="utf-8")
    steps["sfx"] = sfxr

    # 封面（草稿列表缩略图；没有就是灰卡）
    cover = mtp.make_cover(assets["video"], target / "draft_cover.jpg")
    steps["cover"] = cover

    full_us = int(round(TOTAL * SEC))
    steps["finalize"] = mtp.finalize(target, drafts, name, full_us)
    return steps


def verify(target: Path) -> dict:
    """回读 draft_content.json，逐项核对「剪映里应该看到的东西」是否都写进去了。"""
    f = target / "draft_content.json"
    if not f.is_file():
        return {"ok": False, "problems": ["draft_content.json 不存在"]}
    data = json.loads(f.read_text(encoding="utf-8"))
    tracks = {t.get("name"): t for t in (data.get("tracks") or [])}
    mats = data.get("materials") or {}
    probs: list[str] = []
    info: dict = {}

    def segs(name):
        return (tracks.get(name) or {}).get("segments") or []

    # 轨道齐全
    want_tracks = ["滤镜", "顶标题", "标题底条", "字幕", "免责声明", "贴纸",
                   "视频分镜", "原声", "BGM", "转场音效", "特效"]
    missing = [t for t in want_tracks if t not in tracks]
    if missing:
        probs.append("缺轨：" + "、".join(missing))
    info["tracks"] = {k: len(v.get("segments") or []) for k, v in tracks.items()}

    # 视频分镜 6 段且首尾相接
    vs = sorted(segs("视频分镜"), key=lambda s: s["target_timerange"]["start"])
    info["video_segments"] = len(vs)
    if len(vs) != len(SEGMENTS):
        probs.append(f"视频分镜 {len(vs)} 段 ≠ 期望 {len(SEGMENTS)}")
    expect = 0
    for i, s in enumerate(vs):
        if s["target_timerange"]["start"] != expect:
            probs.append(f"视频分镜第 {i + 1} 段起点 {s['target_timerange']['start']} "
                         f"≠ {expect}（不相接 → 转场不显示）")
        expect = s["target_timerange"]["start"] + s["target_timerange"]["duration"]
    # 原声同切点
    aus = sorted(segs("原声"), key=lambda s: s["target_timerange"]["start"])
    if [x["source_timerange"]["start"] for x in aus] != \
       [x["source_timerange"]["start"] for x in vs]:
        probs.append("原声切点与画面不一致")

    # 转场 5 个、各被引用一次
    trs = mats.get("transitions") or []
    info["transitions"] = [f"{t.get('name')}  {round((t.get('duration') or 0) / 1000)}ms"
                           for t in trs]
    info["transition_raw"] = [{"name": t.get("name"), "duration": t.get("duration")}
                              for t in trs]
    if len(trs) != len(SEGMENTS) - 1:
        probs.append(f"转场 {len(trs)} 个 ≠ 期望 {len(SEGMENTS) - 1}")
    refs: dict = {}
    for s in vs:
        for r in s.get("extra_material_refs") or []:
            refs[r] = refs.get(r, 0) + 1
    if any(refs.get(t["id"]) != 1 for t in trs):
        probs.append("有转场没被引用或多段共用")

    # 贴纸：6 个原生 resource_id
    st = segs("贴纸")
    info["stickers"] = len(st)
    if len(st) != len(SEGMENTS):
        probs.append(f"贴纸 {len(st)} 个 ≠ 期望 {len(SEGMENTS)}")
    st_ids = {x.get("resource_id") for x in (mats.get("stickers") or []) if x.get("resource_id")}
    info["sticker_materials"] = len(st_ids)
    if len(st_ids) < len(SEGMENTS):
        probs.append(f"贴纸素材只有 {len(st_ids)} 个带 resource_id（剪映里会显示不出来）")

    # BGM：3 段 / 音量 12%
    bgm = sorted(segs("BGM"), key=lambda s: s["target_timerange"]["start"])
    info["bgm_segments"] = len(bgm)
    info["bgm_volume"] = round(float(bgm[0].get("volume", 0)), 3) if bgm else None
    if not bgm:
        probs.append("BGM 轨为空")
    else:
        if bgm[0]["target_timerange"]["start"] != 0:
            probs.append("BGM 没从 0 秒开始")
        last = bgm[-1]["target_timerange"]
        if last["start"] + last["duration"] != int(round(TOTAL * SEC)):
            probs.append("BGM 没铺到最后（尽头有静音）")
        if abs(float(bgm[0].get("volume", 0)) - BGM_VOLUME) > 1e-3:
            probs.append(f"BGM 音量 {bgm[0].get('volume')} ≠ {BGM_VOLUME}")

    # 音效：6 条且都云端化（type=sound + resource_id）
    sfx = segs("转场音效")
    info["sfx_segments"] = len(sfx)
    amap = {a["id"]: a for a in (mats.get("audios") or [])}
    cloud, local = 0, []
    for s in sfx:
        a = amap.get((s.get("material_id") or ""), {})
        if a.get("type") == "sound" and a.get("resource_id"):
            cloud += 1
        else:
            local.append(a.get("name") or a.get("path") or "?")
    info["sfx_cloud"] = cloud
    if len(sfx) != len(SFX_PLAN):
        probs.append(f"音效 {len(sfx)} 条 ≠ 期望 {len(SFX_PLAN)}")
    if cloud != len(sfx):
        probs.append(f"{len(sfx) - cloud} 条音效没云端化（换机器会丢）：" + "、".join(local[:4]))

    # 滤镜 / 特效素材
    effs = mats.get("effects") or []
    info["filter"] = [x.get("name") for x in effs if x.get("type") == "filter"]
    if not info["filter"]:
        probs.append("滤镜素材没进 materials.effects")
    fx = mats.get("video_effects") or []
    info["effects"] = [x.get("name") for x in fx]
    if not fx:
        probs.append("特效素材没进 materials.video_effects")

    subs = segs("字幕")
    info["subtitles"] = len(subs)
    if len(subs) != len(SUB_LINES):
        probs.append(f"字幕 {len(subs)} 条 ≠ 期望 {len(SUB_LINES)}")

    # 文字动画：pyJianYingDraft 把动画写进 materials.material_animations，
    # 再由 segment.extra_material_refs 引用 —— 不看 materials 会误判成「没挂动画」
    anim_ids = {a.get("id") for a in (mats.get("material_animations") or [])}
    sub_anim = sum(1 for s in subs
                   if any(r in anim_ids for r in (s.get("extra_material_refs") or [])))
    uniq = sum(1 for s in subs if (s.get("common_keyframes") or []))
    info["material_animations"] = len(anim_ids)
    info["subtitle_with_anim"] = sub_anim
    info["subtitle_with_keyframe"] = uniq
    if sub_anim < len(subs):
        probs.append(f"只有 {sub_anim}/{len(subs)} 条字幕挂上动画（剪映里不会渐显）")

    # 整句异色：styles 里除基样式外的区间拼起来正好覆盖整条文本（黄句/红句）
    emph = 0
    for t in (mats.get("texts") or []):
        try:
            cj = json.loads(t.get("content") or "{}")
        except (TypeError, ValueError):
            continue
        sts = cj.get("styles") or []
        total = len(cj.get("text") or "")
        if len(sts) < 2 or total <= 0:
            continue
        spans = sorted((int((x.get("range") or [0, 0])[0]),
                        int((x.get("range") or [0, 0])[1])) for x in sts[1:])
        merged: list = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        if len(merged) == 1 and merged[0][0] == 0 and merged[0][1] == total:
            emph += 1
    info["subtitle_emphasis"] = emph
    if emph < len(SENT_DEMO):
        probs.append(f"整句异色只有 {emph} 条，期望 {len(SENT_DEMO)} 条（第 3、5 条）")
    if uniq < 1:
        probs.append("没有字幕挂缩放关键帧（第 4 条应弹一下）")
    top_anim = any(r in anim_ids for r in
                   (((tracks.get("顶标题") or {}).get("segments") or [{}])[0]
                    .get("extra_material_refs") or []))
    info["top_title_anim"] = top_anim
    if not top_anim:
        probs.append("顶标题没挂入场动画")

    # 剪映 11.x 认稿：meta + Timelines
    meta_f = target / "draft_meta_info.json"
    meta = json.loads(meta_f.read_text(encoding="utf-8")) if meta_f.is_file() else {}
    info["meta_filled"] = bool(meta.get("draft_name")) and bool(meta.get("draft_fold_path"))
    info["timelines"] = (target / "Timelines" / "project.json").is_file()
    if not info["meta_filled"]:
        probs.append("draft_meta_info.json 关键字段为空（剪映列表里可能不显示）")
    if not info["timelines"]:
        probs.append("缺 Timelines/project.json")

    return {"ok": not probs, "problems": probs, "info": info}


def write_checklist(target: Path, chk: dict, steps: dict) -> Path:
    """写一份人读的验收清单，放在工程目录里（剪映不读它，纯给人对照）。"""
    d = chk["info"]
    lines = [
        "全要素验收清单（在剪映里点开本工程，从上往下逐项对照）",
        "=" * 52,
        "",
        "一、轨道（时间线左侧应看到这些轨，名称一字不差）",
    ]
    for k, v in (d.get("tracks") or {}).items():
        lines.append(f"  · {k}：{v} 段")
    tr_raw = d.get("transition_raw") or []
    tr_items = []
    for i, t in enumerate(tr_raw):
        tr_items.append(f"{SEG_DUR * (i + 1)}s：{t.get('name')} "
                        f"{round((t.get('duration') or 0) / 1000)}ms")
    tr_line = "\n".join("  " + x for x in tr_items) if tr_items else "  无"
    lines += [
        "",
        "二、转场（视频分镜的 5 个切点，每个切点上方应有一个小方块图标）",
        tr_line,
        "  逐个判断：点图标 → 面板里显示的名字/时长应与上面一致",
        "  图标在、播放却看不到效果 → 转场没渲染（资源或渲染层问题，请反馈）",
        "  图标不在 → 剪映没接受这个转场（请反馈，并注明是哪个切点）",
        "",
        "三、BGM（点 BGM 轨任一段，右侧「音量」应是 12；三段首尾相接铺满 18s）",
        f"  段数 {d.get('bgm_segments')}　音量 {d.get('bgm_volume')}",
        "  听：整片有一层很轻的和弦；第 6s / 12s 是循环接缝，应只有几乎听不出的微淡",
        "",
        "四、转场音效（6 条；点开任一段应显示为剪映素材库音效，而不是本地文件名）",
        f"  段数 {d.get('sfx_segments')}　已云端化 {d.get('sfx_cloud')} 条",
        "  听：0.2s「综艺开始」→ 2.9s 唰 → 5.9s 叮 → 8.9s 综艺叮 → 11.9s 啵 → 14.9s 砰",
        "  每条都应比画面切点早约 0.1 秒响，耳朵听到的瞬间画面刚好切走",
        "",
        "五、贴纸（6 个原生贴纸，左右交替，每个都带弹入缩放）",
        f"  段数 {d.get('stickers')}　带 resource_id 的素材 {d.get('sticker_materials')}",
        "  若某个位置是空白：说明该 resource_id 已下架 → 双击那个空段换一个贴纸即可",
        "",
        "六、字幕与文字动效",
        f"  字幕 {d.get('subtitles')} 条，带动画 {d.get('subtitle_with_anim')} 条，"
        f"带缩放关键帧 {d.get('subtitle_with_keyframe')} 条",
        "  看：关键词（叠化/闪白/向右/闪黑/BGM）应变黄；第 2 条挂循环「字体变换」",
        "  第 4 条应在 0-0.26s 内弹一下（0.88 → 1.05 → 1.0 倍）",
        f"  整句异色 {d.get('subtitle_emphasis')} 条：第 3 条整句黄、第 5 条整句红",
        "  这两条整句一色、句内不再叠词色；其余 4 条仍是白字 + 黄关键词。",
        "  正式片密度：每 30 秒 3~4 句，多了会盖住关键词高亮",
        "",
        "七、滤镜与特效",
        f"  滤镜：{'、'.join(d.get('filter') or []) or '无'}（整片偏青橙 = 生效；删掉滤镜轨即恢复原色）",
        f"  特效：{'、'.join(d.get('effects') or []) or '无'}（只在 6.0-8.5s 的绿色段出现纸屑）",
        "",
        "八、声音总检（原声每段只在开头 1.2s 响一个音调）",
        "  440 → 554 → 659 → 880 → 1109 → 1319 Hz，音调跳变处应正好是画面换色处",
        "  若声音连续不断而画面在切 → 原声轨没跟着切（bug，请反馈）",
        "",
        "九、结论怎么给",
        "  全部符合 → 说明构建器写入的 BGM/贴纸/转场/音效/滤镜/特效剪映全认，可以放心用在正式片上",
        "  某项不符 → 记下「第几项 + 现象」，直接反馈，不用自己调",
        "",
        f"生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
    ]
    if steps.get("sfx", {}).get("warnings"):
        lines += ["", "构建时提示（不影响打开）："] + \
                 [f"  ! {w}" for w in steps["sfx"]["warnings"]]
    p = target / "验收清单.txt"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\r\n")
    return p


def main() -> int:
    ap = argparse.ArgumentParser(
        description="造一个全要素验收工程（BGM/贴纸/转场/音效/滤镜/特效/文字动效）")
    ap.add_argument("--name", default=DEFAULT_NAME, help=f"工程名（默认 {DEFAULT_NAME}）")
    ap.add_argument("--drafts-dir", default="", help="剪映草稿目录；默认自动解析")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    if args.drafts_dir:
        drafts = Path(args.drafts_dir)
    else:
        roots = pp.draft_roots()
        if not roots:
            raise SystemExit("找不到剪映草稿目录，用 --drafts-dir 指定")
        drafts = roots[0]

    target, assets = build_draft(drafts, args.name)
    steps = finish(target, drafts, args.name, assets)
    chk = verify(target)
    if not steps["transition"].get("ok"):
        chk["problems"].append("转场写入自检失败：" + str(steps["transition"].get("error")))
        chk["ok"] = False
    cl = write_checklist(target, chk, steps)

    payload = {"ok": chk["ok"], "draft": str(target), "checklist": str(cl),
               "total_seconds": TOTAL, "verify": chk,
               "transition": steps["transition"], "sfx": steps["sfx"],
               "cover": steps["cover"]}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        d = chk["info"]
        print(f"工程：{target}")
        print(f"总长：{TOTAL:.0f}s / {len(SEGMENTS)} 段 / "
              f"{len(d.get('tracks') or {})} 轨")
        print(f"音效：{d.get('sfx_segments')} 条，已云端化 {d.get('sfx_cloud')} 条")
        print(f"贴纸：{d.get('stickers')} 个（resource_id {d.get('sticker_materials')} 个）")
        print(f"转场：{'、'.join(d.get('transitions') or []) or '无'}")
        print(f"BGM：{d.get('bgm_segments')} 段 / 音量 {d.get('bgm_volume')}")
        print(f"封面：{'已补' if steps['cover'] else '未补（列表里是灰卡）'}")
        print(f"验收清单：{cl}")
        if chk["problems"]:
            print("自检问题：")
            for p in chk["problems"]:
                print("  -", p)
        else:
            print("自检：11 轨齐全，切点相接，音效全云端，转场各引用一次")
    return 0 if chk["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
