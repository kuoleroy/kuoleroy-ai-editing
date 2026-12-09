#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从零生成一整套可编辑的剪映 11.7 多轨工程（八轨 + 可选动效/贴纸）。

为什么要这个脚本
----------------
`references/environment.md` 里的 `jy_tools.py` 链路在很多机器上缺失或不完整，
而 `build_insert_draft.py` 只负责把插入片段挂进工程，不补顶标题/字幕/免责声明。
本脚本是**唯一被验证能一次性产出「剪映 11.7 打开后 8 条轨道都能改」**的构建器。

设计依据
--------
1. `references/company-standard.md`：1080x1920/30fps；坐标 0.84 / -0.20 / -0.91；BGM 6%-19%。
2. `assets/insert-timing-rules.json`（KEYWORD_CUT_V1）：插入素材 volume=0，切点走词边界。
3. `references/工程构建与动效贴纸.md`：目录契约、双 id 契约、加密链、动效与贴纸写法。

硬红线
------
- 不读、不复制 `.recycle_bin` 里的任何旧工程；全部新建、全新 id、全新目录。
- 同名工程已存在直接拒绝（版本不覆盖），退出码 2。
- 串联字幕质检 / 插入点质检 / 构建计划 gate / 时间轴 gate / 封面政策，任一不过退出码 2。
- 不伪造剪映加密：明文交付 + 注册首页，由剪映打开后自行加密保存。

用法
----
  python build_full_draft.py --project <项目目录> --drafts-dir <剪映草稿目录>
  python build_full_draft.py --project <项目目录> --drafts-dir <草稿目录> --draft-name <新工程名>
  python build_full_draft.py ... --no-motion           # 不读动效配置，出静态工程
  python build_full_draft.py ... --top-title "..." --disclaimer "..."
"""
from __future__ import annotations

# v3.0：通用工具搬到 builder/util.py，这里 re-export 保持 bfd.xxx(...) 的调用方式不变。
from builder.util import (rgb_hex, hex_rgb, pick_font as _pick_font,
                           estimate_text_px, emit, read_json, write_json)
# v3.0：术语表与抽取也搬走了；这组是手写词表 + jieba 兜底，自包含。
from builder.terms import (_HL_NUMBER_RE, _HL_WARNING, _HL_BIE_RE, _HL_TOPIC,
                           _HL_TERM_POS, _HL_TERM_STOP, _jieba_analyse,
                           extract_terms)
# v3.0：尺寸/颜色/字号基线集中到 builder/constants.py（只放纯值，状态留主模块）。
from builder.constants import (SEC, TOP_Y, SUB_Y, DIS_Y, TOP_SIZE, SUB_SIZE, DIS_SIZE,
                               TOP_BG, TOP_FILL, TOP_STROKE, TOP_STROKE_W, TOP_DURATION,
                               SUB_STROKE_RGB, SUB_STROKE_WIDTH, SUB_SHADOW, SUB_FONT,
                               VOICE_GAIN, SUB_HIGHLIGHT_RGB, SUB_SENT_YELLOW_RGB,
                               SUB_SENT_RED_RGB, SUB_SENT_CONTRAST, FILTER_TYPE_NAME,
                               FILTER_INTENSITY, DEFAULT_TOP_TITLE,
                               STICKER_SCALE)
import fflocate

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
import rights_policy  # noqa: E402  RIGHTS_POLICY_V1
import zh  # noqa: E402  只准用简体
import corpus  # noqa: E402  CORPUS_V1  L2 科室词表 / L3 AI 标注
from select_inserts import content_fingerprint  # noqa: E402  FINGERPRINT_V1
import diagnose_drag  # noqa: E402  DRAG_STRUCT_V1 草稿结构完整性（片段拖不动）

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SEC = 1_000_000

DEFAULT_TOP_TITLE = "健康科普：先把结论说清楚"

# 2026-12-04 用户：「有时候门禁放松一点，我自动跑的时候，不想做决策」。
# 自动批量跑最怕中途停下等人判断，所以把「缺了也能出片、只是不够完美」的项
# 从 blocking 降为 warning：照样记进 notes 和报告，但不再拒绝构建。
# 真会毁片的（字幕与时间轴不一致、插入段对不上计划、草稿根目录不存在）仍然硬拦。
# 要恢复全拦：构建时加 --strict-gates。
# 云端音效是否写本地缓存路径。False = 只给 resource_id，让剪映自己下载（默认，2026-12-08 起）。
# 写死路径的代价：换机器/换用户名就对不上，剪映报「媒体丢失，请重新链接」。
# 对照测试可用环境变量临时打开：KJ_SFX_WRITE_PATH=1
SFX_WRITE_PATH = os.environ.get("KJ_SFX_WRITE_PATH", "") == "1"

SOFT_GATES = {
    # 只放行「不影响成片本身」的两项：封面是发布首图、缩略图只影响草稿列表显示。
    # 2026-12-04 用户：「我要求成片质量非常高」——凡是会进画面的项一律硬拦：
    #   · 插入素材不重复（同一素材出现两次，观众一眼看得出）
    #   · 贴纸文件齐全 / 原生贴纸带 resource_id（贴纸缺图或空白）
    #   · 动效配置版本（旧版配置动效会走样）
    #   · 片头卡授权（无授权记录的素材进画面，法务风险）
    "独立封面存在",
    "工程缩略图存在",
}


def derive_top_title(events) -> str:
    """从文案自动总结顶部大标题（用户 2026-11-25：「顶部大标题你是怎么总结的」）。

    原来没配置时直接用占位文案「健康科普：先把结论说清楚」，跟片子内容毫无关系。
    这里按文案自身的规律提炼：
      - **公共尾巴** → 主题词：7 句都以「就能控糖」结尾 → 主题 = 控糖
      - **并列句数** → 数量：7 句 → 「7 个」
    输出形如「控糖 7 个秘诀」，与 v7 样板的「7个秘诀」同构。
    提炼不出主题就退回第一句前 8 字，再不行返回空（宁可不建这条轨，也不放废话）。
    """
    from collections import Counter
    texts = [str(e[2] if isinstance(e, (list, tuple)) and len(e) > 2 else e).strip().rstrip("，。！？、")
             for e in (events or [])]
    texts = [x for x in texts if len(x) >= 4]
    if not texts:
        return ""
    tails = Counter()
    for x in texts:
        for n in (4, 3, 2):
            if len(x) > n:
                tails[x[-n:]] += 1
    need = max(2, len(texts) // 2)
    theme = ""
    for tail, cnt in tails.most_common(6):
        if cnt < need:
            continue
        cand = tail.lstrip("就都能才可还也")
        if len(cand) >= 2:
            theme = cand
            break
    n = len(texts)
    if theme:
        return f"{theme} {n} 个秘诀" if n >= 3 else theme
    head = texts[0][:8]
    return head if len(head) >= 4 else ""
DEFAULT_DISCLAIMER = "内容仅供健康科普参考 不构成诊疗建议\n如有不适请及时到正规医院就诊"

SRT_PAT = re.compile(r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*"
                     r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})")


# PILL_BG_V1 —— 文字底条（黄底胶囊 / 荧光条）一律画成 PNG，不用剪映的「文字背景」。
# 原因：剪映 background_width/height 的基准（文字框 or 画布）在草稿 JSON 里看不出来，
# 猜错就是整条黄带铺满画面或缩成一条细线，而且只有打开剪映才看得见。PNG 是像素级的，
# 预览怎么排、剪映就怎么显示，还能做成样片那种两头全圆的胶囊。
def make_pill_png(path: Path, w: int, h: int, color: str = "#FFD400", radius: float = 0.5):
    from PIL import Image, ImageDraw
    w, h = max(8, int(w)), max(8, int(h))
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    rgb = tuple(int(v * 255) for v in hex_rgb(color, (1.0, 0.83, 0.0)))
    d.rounded_rectangle([0, 0, w - 1, h - 1], radius=int(min(w, h) * max(0.0, min(1.0, radius))),
                        fill=rgb + (255,))
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path)
    return path


def insert_clip_settings(seg: dict):
    """构建计划的一段插入素材 → 剪映摆位。

    优先级：window 布局的 clip（已避开脸框 / 顶标题带 / 字幕带 / 免责带）> fit_scale（旧行为，cover 铺满）。
    只认 fit_scale 会让小窗退化成 scale=1 整屏铺满，正好盖住医生的脸——外观正常、验收全绿的那种错。
    返回 None 表示不做任何变换（交给剪映默认 scale=1）。
    """
    clip = seg.get("clip") or {}
    if clip.get("scale_x") and clip.get("scale_y"):
        import pyJianYingDraft as jy
        return jy.ClipSettings(
            scale_x=float(clip["scale_x"]), scale_y=float(clip["scale_y"]),
            transform_x=float(clip.get("transform_x") or 0.0),
            transform_y=float(clip.get("transform_y") or 0.0))
    scale = seg.get("fit_scale")
    if scale:
        import pyJianYingDraft as jy
        return jy.ClipSettings(scale_x=float(scale), scale_y=float(scale))
    return None


def find_motion_config(project: Path, out: Path, explicit: str = "") -> Path:
    """动效配置位置：显式指定 > 项目/工具 > 输出/字幕 > 输出 根（老工程放法不一致）。

    历史上贴纸配置被写在 `输出/字幕/` 下，默认只找 `工具/` 会导致「配了贴纸却不建贴纸轨」，
    轨道数悄悄少一条——所以这里按三种放法依次探，找不到再返回默认路径（read_json 会给空）。
    """
    if explicit:
        return Path(explicit)
    for p in (project / "工具" / "贴纸与动效配置.json",
              out / "字幕" / "贴纸与动效配置.json",
              out / "贴纸与动效配置.json"):
        if p.is_file():
            return p
    return project / "工具" / "贴纸与动效配置.json"


def resolve_bgm_cache(need_sec: float = 0.0) -> dict | None:
    """从**剪映本机音乐缓存**里挑一条 BGM（用户自己下过的曲子）。

    为什么加这一档：`assets/音乐库.json` 一直是空的（本地没人攒过 BGM 文件），
    `resolve_bgm_from_jianying` 又要走 CDN 下载（离线/受限就挂），结果 BGM 轨常年为空
    ——而 v7 样板有 BGM、听感差一大截（用户 2026-11-25：感觉很多东西没运用上）。

    实测本机 `%LOCALAPPDATA%/JianyingPro/User Data/Cache/music/` 里有 71 个 mp3，
    其中 7 条时长 ≥ 60s（0.47s/1.28s 那些是音效，不是 BGM）。

    筛选与挑选：
      - 时长 ≥ max(20, need_sec * 0.8)：太短铺不满，长一点可以循环接
      - 同一台机器上按 need_sec 取模稳定选一条，保证同一条片重复跑结果一致
    许可：这些是用户本机在剪映里下载过的曲子，**不再分发**（不进离线包），
    每台机器用自己的缓存；许可标注写清「剪映曲库缓存（本机）」。
    """
    import glob
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    mdir = Path(base) / "JianyingPro" / "User Data" / "Cache" / "music"
    if not mdir.is_dir():
        return None
    try:
        import fflocate
        ffprobe = fflocate.find("ffprobe")
    except Exception:  # noqa: BLE001
        ffprobe = "ffprobe"

    need = max(20.0, float(need_sec or 0) * 0.8)
    # 时长判定不依赖 ffprobe：构建进程里 fflocate 有时拿不到可执行文件，
    # 异常被吞掉就变成「一条都没有」。改用「文件大小 + 128kbps 粗估」：
    # 800KB ≈ 50s、1.2MB ≈ 75s，阈值按 need 换算，够用且零依赖。
    min_bytes = int(need * 128 * 1000 / 8)      # 128kbps 下的字节数
    picks = []
    for f in sorted(glob.glob(str(mdir / "*.mp3"))):
        try:
            sz = os.path.getsize(f)
        except OSError:
            continue
        if sz >= min_bytes:
            picks.append((round(sz / (128 * 1000 / 8), 1), f))   # 估时长
    if not picks:
        return None
    # 稳定挑：按需要时长取模，同一片长重复跑结果一致
    idx = int(need_sec or 0) % len(picks)
    dur, path = picks[idx]
    return {"path": path, "file": Path(path).name,
            "name": f"剪映缓存 {Path(path).stem[:8]}",
            "duration": round(dur, 1),
            # license 必须是 dict：下游读 bgm_license.get("license_grade")，
            # 给字符串会 AttributeError（就是这次「写剪映草稿失败」的真因）。
            "license": {"license_grade": "jianying_cache",
                        "source": "剪映音乐缓存（本机已下载）",
                        "commercial_ok": None,
                        "note": "用户在剪映客户端内下载过的曲子；仅在本机引用，不再分发"},
            "via": "cache",
            "note": "本机剪映音乐缓存，未再分发；换机器需那台机器自己下过曲子"}


def resolve_bgm_pick(bgm_conf: dict) -> dict | None:
    """任务单只写风格词（`audio.bgm.pick`）时，从 assets/音乐库.json 挑一首。

    为什么 BGM 要单独一套：草稿里本地导入的音频是 `type: "extract_music"`，只认 `path`；
    只有剪映音乐库的曲子才带服务端 resource_id。实测爆款工程用的就是本地 mp3，
    所以 BGM 的「库」是文件清单 + 许可状态（BGM_LIBRARY_V1），不是 id 清单。

    选曲规则：可商用优先；同许可等级里按时长降序（短视频常见 60s，宁长不短）；
    `allow_unlicensed=true` 才允许挑许可不明的，且返回里带 warning 由上层写进 notes。
    """
    lib_path = Path(__file__).resolve().parent.parent / "assets" / "音乐库.json"
    try:
        lib = json.loads(lib_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    words = bgm_conf.get("pick")
    if isinstance(words, str):
        words = [words]
    words = [str(w) for w in (words or []) if str(w).strip()]
    allow_bad = bool(bgm_conf.get("allow_unlicensed"))
    pool = [x for x in (lib.get("items") or []) if allow_bad or x.get("commercial_ok")]
    if words:
        pool = [x for x in pool if all(
            w.lower() in " ".join([x.get("name", ""), x.get("file", ""),
                                   " ".join(x.get("tags") or [])]).lower() for w in words)]
    if not pool:
        return None
    pool.sort(key=lambda x: (-(x.get("duration_sec") or 0), not x.get("commercial_ok")))
    hit = pool[0]
    roots = [str(bgm_conf.get("library") or "").replace("//", "/"), lib.get("root_hint") or ""]
    for r in roots:
        if not r:
            continue
        cand = Path(r) / hit["file"]
        if cand.is_file():
            return {"path": cand, "file": hit["file"], "name": hit.get("name") or hit["file"],
                    "license": hit.get("license"), "commercial_ok": bool(hit.get("commercial_ok")),
                    "duration_sec": hit.get("duration_sec")}
    return None


def _mood_words(mood: str) -> list:
    """把「温暖舒缓、带一点轻松」拆成能命中歌名的短词：温暖 / 舒缓 / 轻松。

    整串永远匹配不到（歌名是「古风宁静舒缓浪漫 - 盛夏」这种），所以要按语义单元拆：
    先去标点、去「带一点/稍微/比较」这类虚词，长段再交给 jieba 切。
    """
    import re as _re
    segs = [x for x in _re.split(r"[、，,／/\s]+", str(mood or "")) if x]
    out = []
    _PREFIX = _re.compile(r"^(带|有|一点|一些|稍微|比较|很|非常|偏|略|的)")
    for s in segs:
        prev = None
        while prev != s:            # 前缀可能叠两层：「带一点轻松」→「一点轻松」→「轻松」
            prev = s
            s = _PREFIX.sub("", s).strip()
        if not s:
            continue
        if len(s) <= 2:
            out.append(s)
            continue
        # 3 字以上一律交给 jieba：4 字词（温暖舒缓）也算长词，整串匹配不到歌名
        got = []
        try:
            import jieba
            jieba.setLogLevel(60)
            got = [w for w in jieba.cut(s) if len(w) >= 2]
        except Exception:  # noqa: BLE001
            got = []
        out += got or [s[:2], s[-2:]]
    seen, uniq = set(), []
    for w in out:
        w = w.strip()
        if w and w not in seen:
            seen.add(w)
            uniq.append(w)
    return uniq


def resolve_bgm_from_jianying(bgm_conf: dict, allow_download: bool = True) -> dict | None:
    """从**剪映音乐库**（`assets/剪映音乐库.json`）按风格词挑曲。

    和本地曲库的区别：剪映库是「清单 + 待落地」。草稿里的音频素材 `type="extract_music"`
    只认 `path`，所以挑中后若文件不在本地，会下载 `preview_url` 并转成 mp3 落盘——
    这正是剪映自己从曲库加歌时做的事（先下载成本地文件，再引用）。

    清单由 `sync_jianying_music.py --scan` 从本机剪映缓存导出；
    换机器没有清单时直接返回 None，不报错（回落本地曲库 / 联网补采）。
    """
    lib_path = Path(__file__).resolve().parent.parent / "assets" / "剪映音乐库.json"
    if not lib_path.is_file():
        return None
    try:
        import sync_jianying_music as jym
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        try:
            import sync_jianying_music as jym
        except ImportError:
            return None
    words = bgm_conf.get("pick")
    if isinstance(words, str):
        words = [words]
    words = [str(w) for w in (words or []) if str(w).strip()]
    # AI 判断的 BGM 情绪（ai_direction.py 写进 audio.bgm.mood）作为**补充**检索词：
    # 任务单没手填 pick 时靠它选曲。情绪词如"温暖舒缓、带一点轻松"整串匹配不到歌名，
    # 所以按标点切成短词再传，任一命中即可（pick_for_bgm 内部是 any 语义）。
    mood = str(bgm_conf.get("mood") or "").strip()
    if mood:
        words = list(words) + _mood_words(mood)
    # 去重保序
    _seen, _uniq = set(), []
    for w in words:
        if w not in _seen:
            _seen.add(w)
            _uniq.append(w)
    words = _uniq
    if not words:
        return None
    try:
        hit = jym.pick_for_bgm(
            words,
            library_dir=str(bgm_conf.get("library") or "") or None,
            min_duration=int(bgm_conf.get("min_duration") or 60),
            auto_download=allow_download,
        )
    except Exception:  # noqa: BLE001 - 曲库异常不该阻断整条构建
        return None
    return hit


# 挑曲来源的统一优先级（v2.14，用户 2026-11-13 定）：
#   剪映曲库 → 线上补采 → 本地曲库
# 剪映曲库最贴成片风格且会员可用；线上按风格词精确检索；本地是人工攒的兜底。
BGM_SOURCE_ORDERS = {
    "jianying": ("jianying", "online", "local"),
    "online": ("online", "jianying", "local"),
    "local": ("local",),
}


def inject_cloud_sfx(draft_json: dict, sfx_lib: dict | None = None) -> dict:
    """把音效材质改写成**剪映云端资源**（`type="sound"` + `resource_id`）。

    为什么必须改：`pyJianYingDraft` 的 `AudioMaterial` 只支持本地文件，
    写进工程就是 `D://work//素材//音效//xxx.mp3`——同事机器上没有这个目录，
    **音效轨整条变空**（2026-11-20 事故）。

    改成云端引用后，剪映按 `resource_id` 自己下载，换机器不丢。

    清单来自 `assets/剪映音效库.json`（`harvest_jianying_sfx.py` 从本机草稿里收的，
    带 resource_id 的才可用）。按名字匹配；匹配不上**保留原样并记 warning**，
    不静默改成错的 id。
    """
    if sfx_lib is None:
        sfx_lib = _load_sfx_lib()
        if not sfx_lib["items"]:
            return {"changed": 0, "warnings": ["没有 剪映音效库.json，音效只能保持本地引用"]}
    by_name = {}
    for it in (sfx_lib.get("items") or []):
        rid = str(it.get("resource_id") or "").strip()
        nm = str(it.get("name") or "").strip()
        if rid and nm:
            by_name[nm] = it
            by_name[nm.replace(" ", "")] = it

    audios = (draft_json.get("materials") or {}).get("audios") or []
    changed, kept, warn = 0, 0, []
    for a in audios:
        p = str(a.get("path") or "")
        if not p:
            continue
        if not any(k in p.replace("/", "\\") for k in ("音效", "sfx", "SFX")):
            continue                      # 不是音效（原声 / BGM）跳过
        if str(a.get("type")) == "sound" and a.get("resource_id"):
            continue
        nm = str(a.get("name") or Path(p).stem)
        # 带扩展名的 name 也要能命中：占位 wav / 本地 mp3 的 name 常是「叮.mp3」，库里只存「叮」
        nm_stem = Path(nm).stem if "." in nm else nm
        hit = (by_name.get(nm) or by_name.get(nm_stem)
               or by_name.get(nm.replace(" ", ""))
               or by_name.get(re.sub(r"^sfx_", "", nm_stem, flags=re.I)))
        if not hit:
            kept += 1
            warn.append(f"音效「{nm}」不在剪映音效库里，仍是本地路径（同事打开会丢）")
            continue
        a["type"] = "sound"
        a["resource_id"] = hit["resource_id"]
        a["category_name"] = hit.get("category_name") or a.get("category_name") or ""
        if hit.get("md5"):
            # 2026-12-08 实测：原来这里写的是字面占位符 `C:/Users/<用户>/...`。
            # 我以为剪映会按 resource_id 自己解析缓存路径，**实际它只读 path**——
            # 读到 "<用户>" 三个字找不到文件，就弹「检测到以下媒体丢失，请重新链接」，
            # 素材库同时一条音效都不显示。这个弹窗也是「有时打开就闪退」的头号嫌疑。
            # 改成真实用户名（同事机器上是他们自己的用户名）。
            # 2026-12-08 用户：「音效文件能不能直接调用剪映里面，别自己搞什么 path 了」。
            # 云端音效本来就该由剪映按 resource_id 自己下载缓存，我们写的 path 一旦
            # 和那台机器的缓存对不上，就变成「媒体丢失，请重新链接」。
            # 所以不再写死的缓存路径：path 留空，让剪映按 resource_id 填。
            # （留一个开关，万一某些版本必须给路径，改 SFX_WRITE_PATH=True 即可回退）
            if SFX_WRITE_PATH:
                _user = (os.environ.get("USERNAME")
                         or os.environ.get("USER")
                         or Path.home().name or "Administrator")
                a["path"] = (f"C:/Users/{_user}/AppData/Local/JianyingPro/User Data/"
                             f"Cache/music/{hit['md5']}.mp3")
            else:
                a["path"] = ""
        changed += 1
    return {"changed": changed, "kept_local": kept, "warnings": warn[:8]}


def _load_sfx_lib() -> dict:
    """读剪映音效库：随包基线 + 本机采集（同名覆盖，基线兜底）。

    分开存是刻意的——本机只采到几条（或 0 条）不能把随包基线冲掉。
    """
    base = Path(__file__).resolve().parent.parent / "assets"
    lib = {"items": []}
    # 共享索引（离线包用的那份）排在前面：多机复用时它最全
    _sfx_paths = [base / "剪映音效库.json", base / "_local" / "剪映音效库.json"]
    try:
        import index_store as _ix
        _shared = _ix.resolve("剪映音效库.json")
        if _shared.is_file():
            _sfx_paths.insert(0, _shared)
    except Exception:  # noqa: BLE001
        pass
    for f in _sfx_paths:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        by = {str(x.get("name") or ""): x for x in (lib.get("items") or [])}
        for it in (d.get("items") or []):
            by[str(it.get("name") or "")] = it
        lib["items"] = [v for k, v in by.items() if k]
    return lib


def _silence_wav(path: Path, seconds: float, rate: int = 8000) -> Path:
    """生成一段静音 wav，用作剪映音频材质的占位。

    为什么要占位：`pyJianYingDraft` 的 `AudioMaterial` 只接受本地文件路径，没文件就建不了段。
    占位只是为了「让段存在」，保存后会由 `inject_cloud_sfx` 改写成 `resource_id`，
    音频本体由剪映自己下载，所以这段静音永远不会真的被听到。
    """
    import wave

    path.parent.mkdir(parents=True, exist_ok=True)
    n = max(1, int(round(max(0.1, seconds) * rate)))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * n)
    return path


# 转场/提示类音效名优先：「嗖」「叮」这类点缀音，比「砰，拳击声」更适合挂在切点上
SFX_PREFER = ("叮", "嗖", "唰", "啵", "咔嚓", "转场", "提示", "呼唤", "弹出", "提示音")


def sfx_from_library(project: Path, cuts: list, want: int = 3) -> list:
    """用随包音效库造音效布点，不依赖任何本地音频文件（`SFX_FROM_LIB_V1`）。

    为什么需要这条路：`inject_cloud_sfx` 只能把**已有**音效改写成云端引用，不能凭空新建；
    而 provision 补采要联网，无人值守夜间跑经常失败 → 音效轨直接不建。这就是同事那边
    「贴纸和音效轨一直不出现」的音效那一半。
    这里反过来做：按库里带 `resource_id` 的条目生成**静音占位 wav** 建段，保存后
    `inject_cloud_sfx` 按名字改写成本地无关的云端引用，剪映打开时自己下载。

    返回 [{file, t, duration, name, anchor}]，`file` 指向占位 wav。
    """
    lib = _load_sfx_lib()
    good = [it for it in (lib.get("items") or [])
            if str(it.get("resource_id") or "").strip() and str(it.get("name") or "").strip()]
    if not good or not cuts:
        return []
    pref = [it for it in good if any(k in str(it["name"]) for k in SFX_PREFER)]
    # 短名字优先：长名字多是影视梗音效，挂在健康科普里会很出戏
    pref.sort(key=lambda it: len(str(it["name"])))
    picks = (pref or good)[:max(2, want)]
    pdir = project / "输出" / "配片" / "音效占位"
    out, used = [], {}
    for c in cuts:
        it = next((x for x in picks if used.get(x["name"], 0) < 2), None)
        if it is None:
            break                       # 单条最多复用 2 次，宁缺不重复铺同一声
        used[it["name"]] = used.get(it["name"], 0) + 1
        dur = min(1.2, max(0.4, float(it.get("duration_us") or 700000) / 1e6))
        wav = _silence_wav(pdir / f"{it['name']}.wav", dur)
        out.append({"file": str(wav), "t": round(max(0.0, float(c) - 0.1), 3),
                    "duration": round(dur, 3), "name": it["name"],
                    "anchor": "切点前 0.1s（随包音效库占位，剪映按 resource_id 下载）"})
    return out


def _coerce_image_to_png(src: Path) -> Path:
    """把剪映读不出宽高的图片（webp / jfif / 异常位深）转成 PNG，返回新路径。

    为什么必须做：`pyJianYingDraft` 读 webp 取不到 `image_tracks[0].width`，抛
    `ValueError: 媒体字段 'image width' 为空`。这句话里**连文件名都没有**，
    整条十轨构建直接崩，只看到一个空 `[]` 错误（2026-11-21 实测）。
    素材库里 webp 有 3515 张、约 15% —— 等于每跑几批必崩一次。

    转出来的 PNG 落进**批次素材库**（`JY_LIB_ROOT/插入素材/`），顺手解决可移植性。

    没设 `JY_LIB_ROOT` 时**绝不能写到原图旁边**——那是在用户的素材库里凭空多出
    一堆 .png，用户整理好的素材瞬间变脏（2026-11-21 实测过一次）。退到系统临时目录。
    """
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001 - 没装 Pillow 时只能放弃转换
        return src
    root = os.environ.get("JY_LIB_ROOT") or ""
    try:
        if root:
            out_dir = Path(root) / "插入素材"
        else:
            import tempfile
            out_dir = Path(tempfile.gettempdir()) / "jy_img_convert"
        out_dir.mkdir(parents=True, exist_ok=True)
        dst = out_dir / (src.stem + ".png")
        if dst.is_file() and dst.stat().st_size > 0:
            return dst
        with Image.open(src) as im:
            im = im.convert("RGBA")
            im.save(dst, "PNG")
        return dst if dst.is_file() and dst.stat().st_size > 0 else src
    except Exception:  # noqa: BLE001
        return src


def backup_plain_draft(draft_dir: Path, project: Path | None = None) -> Path | None:
    """把**刚写出来的明文草稿**备份一份，作为「未进剪映的原工程」。

    为什么需要（2026-11-25 用户定的方案）：
    同事在剪映里精修一保存，`draft_content.json` 就被加密了。如果这时我们还去改它，
    等于和剪映抢同一个文件——轻则改动被剪映覆盖，重则把精修稿弄坏。
    所以约定：**不碰剪映目录里的加密稿**，只在项目下留一份明文原稿当基准：
    检查、比对、追责都用它；要改也只改它，改完由人决定怎么回到剪映。

    落点：`<项目>/输出/_原工程/draft_content.json`（+ meta 与封面，便于完整比对）
    """
    src = draft_dir / "draft_content.json"
    if not src.is_file():
        return None
    if not src.read_bytes()[:1] in (b"{", b"["):     # 已经是密文就别备份
        return None
    base = (project / "输出" / "_原工程") if project else (draft_dir.parent / "_原工程")
    try:
        base.mkdir(parents=True, exist_ok=True)
        for name in ("draft_content.json", "draft_meta_info.json"):
            f = draft_dir / name
            if f.is_file():
                shutil.copy2(f, base / name)
        for name in ("draft_cover.jpg", "draft_local_cover.jpg"):
            f = draft_dir / name
            if f.is_file():
                shutil.copy2(f, base / name)
        (base / "来源.json").write_text(
            json.dumps({"draft_dir": str(draft_dir), "draft_name": draft_dir.name,
                        "backup_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "note": "构建时的明文草稿。剪映打开保存后目录里那份会变成密文，"
                                "检查以本目录为准，不改剪映那份。"
                        }, ensure_ascii=False, indent=1),
            encoding="utf-8", newline="\n")
        return base
    except OSError:
        return None


def _write_cover_pair(src: Path, target: Path) -> None:
    """按剪映要求的尺寸写两张封面：draft_cover.jpg(540×720) + draft_local_cover.jpg(180×240)。

    为什么不直接 copy 源图：草稿列表只认 540×720 那格，源图比例不对会被拉伸或留白；
    5.9 之后还会去读 `draft_local_cover.jpg`（小图），缺了列表里就是空白封面。
    Lanczos + quality 95 + 不抽样，肉眼差别明显（文字边缘）。
    """
    try:
        from PIL import Image, ImageOps
    except Exception:  # noqa: BLE001 - 没有 Pillow 时退回旧行为，不阻断出工程
        shutil.copy2(src, target / "draft_cover.jpg")
        return
    try:
        for name, size in (("draft_cover.jpg", (540, 720)),
                           ("draft_local_cover.jpg", (180, 240))):
            with Image.open(src) as im:
                out = ImageOps.fit(im.convert("RGB"), size,
                                   method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
            out.save(target / name, format="JPEG", quality=95, subsampling=0, optimize=True)
    except Exception:  # noqa: BLE001 - 裁切失败也要保证有封面文件
        try:
            shutil.copy2(src, target / "draft_cover.jpg")
        except OSError:
            pass


def _video_material(src: Path, name: str | None = None):
    """造 VideoMaterial，读不出尺寸时转 PNG 重试。返回 `(mat, 实际路径)` 或 `(None, src)`。

    失败要带**文件名**回报：原来的异常只有「媒体字段为空」，几十张图里根本定位不到。
    """
    # `jy` 是 main() 里的局部导入，模块级函数拿不到，必须自己导一次
    import pyJianYingDraft as jy
    try:
        return jy.VideoMaterial(str(src), material_name=(name or src.name)), src
    except Exception as exc:  # noqa: BLE001 - 各种解码失败统一走转换兜底
        msg = str(exc)
        if "width" not in msg and "height" not in msg and "为空" not in msg:
            return None, src
    fixed = _coerce_image_to_png(src)
    if fixed == src:
        return None, src
    try:
        return jy.VideoMaterial(str(fixed), material_name=(name or src.name)), fixed
    except Exception:  # noqa: BLE001
        return None, src


def _localize_file(path: Path, sub: str = "其它") -> Path:
    """把外部文件复制进**批次素材库**，返回副本路径。

    BGM / 本地贴纸 PNG 都一样：写绝对路径进工程，同事机器上就没有 →
    轨道静默变空。复制到 `<批次>/_素材库/<sub>/` 后，工程引用的是**批次内**路径，
    同事拿到批次就带着文件走。

    复制失败退回原路径（至少本机可用），由路径审计报出来。
    """
    src = Path(path)
    if not src.is_file():
        return src
    root = Path(os.environ.get("JY_LIB_ROOT") or "")
    if not root or str(root) in ("", "."):
        return src
    try:
        dst_dir = Path(root) / sub
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / src.name
        if not dst.is_file() or dst.stat().st_size != src.stat().st_size:
            shutil.copy2(src, dst)
        return dst
    except Exception:  # noqa: BLE001
        return src


def _localize_sticker_png(path: Path, lib_root: Path | None = None) -> Path:
    """把本地贴纸 PNG 复制进**批次素材库**，返回副本路径。

    为什么：本地 emoji PNG 原来直接写绝对路径（`D:/work/素材/贴纸_windows/xx.png`），
    同事机器上没有这目录 → 贴纸轨里那部分**静默消失**。
    和音效是同一个病（2026-11-20 事故），修法也一样：文件跟着批次走。

    复制目标：`<批次>/_素材库/贴纸/<原文件名>`（`JY_LIB_ROOT` 指向 `_素材库`）。
    复制失败就退回原路径（至少本机还能用），由路径审计报出来。
    """
    src = Path(path)
    if not src.is_file():
        return src
    root = lib_root or Path(os.environ.get("JY_LIB_ROOT") or "")
    if not root or str(root) in ("", "."):
        return src
    try:
        dst_dir = Path(root) / "贴纸"
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / src.name
        if not dst.is_file() or dst.stat().st_size != src.stat().st_size:
            shutil.copy2(src, dst)
        return dst
    except Exception:  # noqa: BLE001
        return src


def _lmid_hex() -> str:
    """生成 32 位 hex 的 local_material_id（与剪映自己写的一致：404af97e267d4e898503330f23b71006）。"""
    import uuid
    return uuid.uuid4().hex


def _apply_cloud_bgm(content_path: Path, bgm_path: str, resource_id: str) -> dict:
    """把 BGM 改写为**剪映曲库云端引用**（type=music + resource_id，path 留空）。

    2026-12-08 用户：「很多东西可以云化的给我云化，我们的电脑从不离线，都走云端」。
    原来 BGM 是 `extract_music` + 下载到本地的 mp3 路径，换机器就丢；
    剪映曲库的曲子本来有 19 位曲库 id，走 id 就和音效一样不绑路径。

    只改「路径正好是这首 BGM」的那一条素材，其余（原声）不动。
    """
    if not resource_id:
        return {"ok": False, "error": "没有曲库 id"}
    try:
        data = json.loads(content_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    target = str(bgm_path).replace("\\", "/").lower()
    hit = None
    for m in (data.get("materials") or {}).get("audios") or []:
        p = str(m.get("path") or "").replace("\\", "/").lower()
        if p and p == target:
            hit = m
            break
    if hit is None:
        return {"ok": False, "error": "没找到对应的 BGM 素材"}
    hit["type"] = "music"
    hit["resource_id"] = str(resource_id)
    hit["music_id"] = str(resource_id)
    hit["path"] = ""
    hit["category_name"] = hit.get("category_name") or "jianying_music"
    content_path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                            encoding="utf-8")
    return {"ok": True, "name": hit.get("name") or "", "alert": True}


def _register_materials(content_path: Path, meta_path: Path) -> dict:
    """把时间轴素材登记进 draft_meta_info.json 的素材库清单。

    2026-12-08 实测两次：光补 `local_material_id` 和 `name` 还不够——剪映「素材库」
    仍然只显示它自己缓存目录里的音频，外部路径（D://work//...）的视频/图片一个都不列。

    机制（社区逆向 + JianYingApi / video-shotcraft 两处实现一致）：
      · 时间轴素材在 `draft_materials[0].value` 里登记一条
      · 登记项的 `id` 必须等于 `draft_content.materials[..].local_material_id`
      · 字段：extra_info（显示名）/ file_Path / metetype（video|photo|music）/ id 等
    不登记 = 素材库看不见，但时间轴照常渲染（所以它跟闪退无关）。

    只碰第一组（type=0），这也是两个开源实现的做法；其余组的语义没有权威来源，不去动。
    """
    try:
        content = json.loads(content_path.read_text(encoding="utf-8"))
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    mats = content.get("materials") or {}
    groups = meta.get("draft_materials")
    if not isinstance(groups, list):
        return {"ok": False, "error": "meta 里没有 draft_materials"}

    target = None
    for g in groups:
        if isinstance(g, dict) and int(g.get("type", -1)) == 0:
            target = g
            break
    if target is None:
        target = {"type": 0, "value": []}
        groups.insert(0, target)
    lst = target.get("value")
    if not isinstance(lst, list):
        lst = target["value"] = []

    exists = {str(x.get("id")) for x in lst if isinstance(x, dict)}
    now_us = int(time.time() * 1_000_000)
    added = 0
    for cat in ("videos", "audios"):
        for m in mats.get(cat) or []:
            if not isinstance(m, dict):
                continue
            lmid = str(m.get("local_material_id") or "").strip()
            path = str(m.get("path") or "")
            if not lmid or not path or lmid in exists:
                continue
            if str(m.get("type")) == "photo":
                metetype = "photo"
            elif cat == "audios":
                metetype = "music"
            else:
                metetype = "video"
            lst.append({
                "create_time": now_us // 1_000_000,
                "duration": int(m.get("duration") or 0),
                "extra_info": str(m.get("material_name") or m.get("name")
                                  or Path(path).name),
                "file_Path": path,
                "height": int(m.get("height") or 0),
                "id": lmid,
                "import_time": now_us // 1_000_000,
                "import_time_ms": now_us,
                "item_source": 1,
                "md5": "",
                "metetype": metetype,
                "roughcut_time_range": {"duration": -1, "start": -1},
                "sub_time_range": {"duration": -1, "start": -1},
                "type": 0,
                "width": int(m.get("width") or 0),
            })
            exists.add(lmid)
            added += 1

    if added:
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                             encoding="utf-8")
    return {"ok": True, "added": added, "total": len(lst)}


def _fill_material_names(content_path: Path) -> dict:
    """给视频/图片素材补 `name` 字段，否则剪映左上角「素材库」里看不到它们。

    2026-12-08 用户截图反馈：工程打开后素材库只有几条音频，视频一个都没有。
    对比同一份 content 里两类素材的字段，差异只有一处——
      音频：name="原声.wav"     → 素材库显示
      视频：name=None，只有 material_name="C7386.MP4" → 素材库不显示
    素材库面板是按 `name` 建条目的，`name` 为空就当没有这个素材。
    pyJianYingDraft 的 VideoMaterial 类没有 `name` 属性（只有 material_name），
    所以只能在写盘后补。

    注意：这不影响时间轴渲染（时间轴按 material_id 找素材），所以它不是闪退原因，
    只影响「素材库看得见 / 能不能在剪映里换素材」。
    """
    try:
        data = json.loads(content_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    mats = data.get("materials") or {}
    filled, already, lmid = 0, 0, 0
    for cat in ("videos", "images", "audios"):
        for m in mats.get(cat) or []:
            if not isinstance(m, dict):
                continue
            nm = (str(m.get("name") or "").strip()
                  or str(m.get("material_name") or "").strip()
                  or Path(str(m.get("path") or "")).name)
            if cat in ("videos", "images"):
                if str(m.get("name") or "").strip():
                    already += 1
                elif nm:
                    m["name"] = nm
                    filled += 1
            # local_material_id：素材库靠它把时间轴素材指回 draft_materials 的登记项。
            # 实测音频有值（404af97e...）就显示在素材库，视频是 '' 就一条都不显示。
            # pyJianYingDraft 的 VideoMaterial 里写死 self.local_material_id = ""，只能补。
            if not str(m.get("local_material_id") or "").strip() and nm:
                m["local_material_id"] = _lmid_hex()
                lmid += 1

    if filled or lmid:
        content_path.write_text(
            json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return {"ok": True, "filled": filled, "already": already, "lmid": lmid}


def _apply_cloud_sfx(content_path: Path) -> dict:
    """读工程明文 → 注入云端音效 → 写回。返回统计。"""
    try:
        data = json.loads(content_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"changed": 0, "error": f"{type(exc).__name__}: {exc}"}
    r = inject_cloud_sfx(data)
    if r.get("changed"):
        content_path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                                encoding="utf-8")
    return r


def plan_bgm_order(source=None, allow_online: bool = True) -> tuple:
    """把 `audio.bgm.source` 翻译成挑曲尝试顺序（纯函数，便于自测）。

    缺省 / 空 / 未知值一律按 "jianying"（剪映优先）——这是 v2.14 起的新默认；
    v2.13 及以前留空是本地优先，改这一处就等于改了默认行为。
    `allow_online=False`（--no-provision 或离线）时把 online 摘掉，避免白等 15s 超时。
    """
    key = str(source or "").strip().lower()
    order = BGM_SOURCE_ORDERS.get(key, BGM_SOURCE_ORDERS["jianying"])
    if not allow_online:
        order = tuple(x for x in order if x != "online") or ("local",)
    return order


def resolve_bgm_online(bgm_conf: dict, timeout: float = 15.0) -> dict | None:
    """按风格词**联网补采**一首 BGM（ONLINE_AUTOPROVISION_V1），返回与其它挑曲同构的 hit。

    只是把 `provision_assets.ensure("bgm", ...)` 包一层：索引命中（source="cache"）与
    本次新下（"network"）都算命中——缓存命中一个字节都不下，等价于「上次已经找过了」。
    关键词优先级：`audio.bgm.query` > `pick` 首个风格词 > "卡点"。

    没命中 / 离线 / 任何异常一律返回 None，让调用方继续回落下一档来源；BGM 挑不到
    不该阻断整条工程（以前这里是 try/except 兜一圈，现在把兜底语义收进函数里）。
    """
    q = str(bgm_conf.get("query") or "").strip()
    if not q:
        picks = bgm_conf.get("pick")
        if isinstance(picks, str):
            picks = [picks]
        picks = [str(w).strip() for w in (picks or []) if str(w).strip()]
        q = picks[0] if picks else "卡点"
    try:
        import provision_assets as pa
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        try:
            import provision_assets as pa
        except ImportError:
            return None
    try:
        r = pa.ensure("bgm", q, 1, timeout=timeout)
    except Exception:  # noqa: BLE001 - 联网异常不该阻断构建
        return None
    files = r.get("files") or []
    if not (r.get("ok") and files):
        return None
    p = Path(files[0])
    return {
        "path": str(p),
        "file": p.name,
        "name": p.stem,
        "from": "online",
        "query": q,
        "downloaded": r.get("source") == "network",
        "provision_source": r.get("source"),
        "commercial_ok": None,          # 线上许可由 sidecar 记录，这里不替它下结论
        "license": "online-provisioned:" + str(r.get("source")),
    }


def effects_allowed(cfg: dict | None, plan: dict | None) -> bool:
    """特效轨要不要建（v2.15 起默认不建，必须显式开）。

    用户 2026-11-13 反馈：医疗科普里叠发光/光晕"感觉很不好"。特效是最容易一眼假的东西，
    观众注意力会从内容跑到特效上。所以光写 `effects[]` 不算数，必须 `effects_enabled=true`。
    """
    return bool((cfg or {}).get("effects_enabled")
                or (plan or {}).get("effects_enabled"))


def filter_allowed(cfg: dict | None, plan: dict | None) -> bool:
    """滤镜轨要不要建（v2.24 起默认不建，必须显式开）。

    用户 2026-11-16 反馈：同事说贴上的滤镜"效果很垃圾"。原因不是写错了，是原生滤镜
    （默认「青橙电影」强度 68）会把整片统一推色——医疗口播的肤色一偏，观众第一反应是
    "这视频不干净"，比不加滤镜更差。而原片本来就在诊室自然光下拍好了，滤镜是负资产。

    所以跟特效同一个策略：光写 `filter{...}` 不算数，必须 `filter_enabled=true`；
    真要调色就把 intensity 压到 30 以下（医美/皮肤科这类靠色泽说话的题材除外）。
    """
    return bool((cfg or {}).get("filter_enabled")
                or (plan or {}).get("filter_enabled"))


def dedupe_sticker_overlaps(stickers: list, min_dur: float = 0.4) -> tuple:
    """贴纸同轨去重叠，返回 (新列表, 裁短条数, 丢弃条数)。

    pyJianYingDraft 的同轨片段**任意**重叠都会抛 SegmentOverlap——片尾金句与 CTA
    只重叠 0.012s 就让整个工程构建失败，还会留下半成品草稿目录（2026-11-13 实测）。
    所以宁可少一个贴纸：把重叠的前一条裁到与后一条相接，裁到不足 min_dur 就丢掉。
    """
    fixed, trimmed, dropped = [], 0, 0
    for it in sorted(stickers, key=lambda x: float(x.get("t") or 0)):
        t = float(it.get("t") or 0)
        d = max(0.3, float(it.get("duration") or 2.0))
        cur = dict(it, t=t, duration=d)
        while fixed and t < (float(fixed[-1]["t"]) + float(fixed[-1]["duration"]) - 1e-6):
            prev = fixed[-1]
            new_d = t - float(prev["t"]) - 0.001
            if new_d >= min_dur:
                prev["duration"] = round(new_d, 3)
                trimmed += 1
                break
            fixed.pop()
            dropped += 1
        fixed.append(cur)
    return fixed, trimmed, dropped


LAST_HL_CAPPED: list = []      # 上一句里因「全片次数上限 / 间隔太近」被跳过的词


def pick_highlight_words(text: str, conf: dict, terms: dict | None = None,
                         quota: dict | None = None, idx: int | None = None) -> list:
    """从一条字幕里挑出要变黄的关键词（返回词组列表，按出现顺序去重）。

    优先级：手动 words（任务单显式指定）> 数字量词 > 病名词表 > jieba 术语 > 警告词。
    每句默认最多 2 处，避免整条字幕变黄反而没有重点。
    conf 取 subtitle_highlight：{words, auto, max_per_line, repeat_cap, repeat_gap}
    terms 是 extract_terms() 抽出的全片术语集 {词: 权重}；不给就等于没装 jieba。

    quota（v2.105）是**跨句共享**的限额账本 `{词: (已用次数, 上次句号)}`，由调用方建一次。
    这里只读不写 —— 记账交给 `note_hl_used()`，因为整句异色的句子根本看不到词色，
    不该占额度。不传 quota 就完全不限次（旧行为，自测与单句调用都走这条路）。
    """
    global LAST_HL_CAPPED
    LAST_HL_CAPPED = []
    text = str(text or "")
    if not text:
        return []
    conf = conf or {}
    max_n = int(conf.get("max_per_line", 2) or 2)
    if max_n <= 0:
        return []
    # 全片次数上限：同一个词（血糖/胰岛素）黄 8 次，观众看到第 5 次就没感觉了，
    # 还白占额度把别的关键词挤出去。0 = 不限次。
    repeat_cap = int(conf.get("repeat_cap", 2) or 0)
    repeat_gap = int(conf.get("repeat_gap", 2) or 0)
    auto = conf.get("auto")
    if auto is None:
        auto = ["manual", "number", "topic", "warning", "jieba"]

    hits = []          # (起始位置, 词, 类型, 权重)
    # ① 手动指定（任务单 subtitle_highlight.words，全局生效）
    if "manual" in auto or conf.get("words"):
        for w in (conf.get("words") or []):
            w = str(w).strip()
            if w and w in text:
                hits.append((text.find(w), w, "manual", 0.0))
    # ② 数字 + 量词（信息量最高，优先）
    if "number" in auto:
        for m in _HL_NUMBER_RE.finditer(text):
            hits.append((m.start(), m.group(0), "number", 0.0))
    # ③ 病名 / 关键名词（人工维护，可信度最高，排在 jieba 术语之前）
    if "topic" in auto:
        for w in _HL_TOPIC:
            i = text.find(w)
            if i >= 0:
                hits.append((i, w, "topic", 0.0))
    # ④ jieba 术语：词表覆盖不到的病名/术语（胰岛素抵抗、糖化、下焦湿热…）
    if "jieba" in auto and terms:
        for w, wt in terms.items():
            i = text.find(w)
            if i >= 0:
                hits.append((i, w, "term", float(wt)))
    # ⑤ 强警告词（最泛，放最后）
    if "warning" in auto:
        for w in _HL_WARNING:
            # 「不一定」是否定，染黄「一定」会把意思讲反 —— 跳过这一处
            i = text.find(w)
            while i >= 0 and w == "一定" and i > 0 and text[i - 1] == "不":
                i = text.find(w, i + 1)
            if i >= 0:
                hits.append((i, w, "warning", 0.0))
        # 祈使「别」单独处理：只认句首或标点后那个位置，避免「特别/区别」误伤
        for m in _HL_BIE_RE.finditer(text):
            hits.append((m.end() - 1, "别", "warning", 0.0))

    if not hits:
        return []
    # 长词优先：把「被更长的命中完全包住」的短命中剔掉。
    # 例：词表里有「血红蛋白」、jieba 术语档里有「糖化血红蛋白」，不剔就只黄后半截
    # （实测「查一下糖化血红蛋白」被染成「查一下糖化[血红蛋白]」）。manual 不动。
    hits = [h for h in hits
            if h[2] == "manual" or not any(
                len(o[1]) > len(h[1])
                and o[0] <= h[0] and o[0] + len(o[1]) >= h[0] + len(h[1])
                for o in hits)]
    # 类型优先（数字 > 病名词表 > jieba 术语 > 警告词）；
    # 术语之间按全片权重排（同句里先选更重要的那个），其余按出现位置。
    _rank = {"manual": 0, "number": 0, "topic": 1, "term": 2, "warning": 3}
    hits.sort(key=lambda x: (_rank.get(x[2], 9), -x[3] if x[2] == "term" else 0,
                             x[0], -len(x[1])))
    out, used, warn_n, capped = [], [], 0, []
    for pos, w, kind, _wt in hits:
        if len(out) >= max_n:
            break
        # 「一定/及时」这类警告词一堆，一黄就花，每句最多 1 个
        if kind == "warning" and warn_n >= 1:
            continue
        # 全片限额：手动指定的词是编导点名的，不受次数限制
        if quota is not None and repeat_cap > 0 and kind != "manual":
            n_used, last_i = quota.get(w) or (0, -99)
            if n_used >= repeat_cap:
                capped.append(w)
                continue        # 不 break：同句还有别的候选就换一个，宁可换词也别空着
            if idx is not None and idx - last_i < repeat_gap:
                capped.append(w)
                continue        # 挨太近，这一句先不黄，留给后面真正展开的那句
        if any(not (pos + len(w) <= a or pos >= b) for a, b in used):
            continue            # 与已选区间重叠
        out.append(w)
        used.append((pos, pos + len(w)))
        if kind == "warning":
            warn_n += 1
    LAST_HL_CAPPED = list(dict.fromkeys(capped))
    return out


def note_hl_used(quota: dict, words: list, idx: int) -> None:
    """词色**真的显示出来**之后才记账（整句异色的句子不记账）。"""
    for w in words or []:
        n_used, _last = quota.get(w) or (0, -99)
        quota[w] = (n_used + 1, idx)


def highlight_ranges(text: str, words: list) -> list:
    """把词组列表转成 [(start, end), ...] 字符区间，用于 styles.range。"""
    text = str(text or "")
    spans = []
    for w in words or []:
        w = str(w)
        if not w:
            continue
        start = 0
        while True:
            i = text.find(w, start)
            if i < 0:
                break
            spans.append((i, i + len(w)))
            start = i + len(w)
    return sorted(set(spans))


def complement_ranges(total: int, spans: list) -> list:
    """[0,total) 里去掉 spans 之后剩下的区间。

    关键句整句异色时，不能简单叠一条 [0,len] 再叠关键词——那会变成两个重叠 range，
    剪映怎么取舍不可控。把「整句」拆成「关键词之外的部分」，range 互不重叠，
    渲染结果就只取决于样式表本身，不依赖剪映对重叠区间的实现细节。
    """
    out, cur = [], 0
    for s, e in sorted((max(0, int(s)), min(int(total), int(e))) for s, e in spans):
        if e <= cur:
            continue
        if s > cur:
            out.append((cur, s))
        cur = e
    if cur < total:
        out.append((cur, total))
    return out


# 关键句判定：警告/否定句最该被看见，其次是结论句，再是开场钩子与反问
# 句级否定/警告词。同样**不含单字「别」**：「特别」「区别」「别人」会让
# 「特别要提醒的是……」这种纯过渡句整句变红。祈使「别」由 _HL_BIE_RE 判位置。
_SENT_NEG = ("千万别", "千万不要", "不能", "不要", "禁止", "戒掉", "危险",
             "致癌", "致命", "有毒", "中毒", "千万别再", "小心", "后果")
_SENT_CONCL = ("所以", "因此", "其实", "记住", "关键是", "最重要的", "一定要",
               "只要", "就能", "才会", "说明", "结论", "真相", "原因就在")


def has_neg(text: str) -> bool:
    """这句是不是否定/警告句：命中否定词表，或「别」出现在祈使位置。"""
    t = str(text or "")
    return any(w in t for w in _SENT_NEG) or bool(_HL_BIE_RE.search(t))


def score_sentence(text: str, idx: int) -> tuple:
    """给一条字幕打「值不值得整句异色」的分。返回 (分, 类型列表)。"""
    text = str(text or "")
    score, kinds = 0, []
    if idx == 1:
        score += 3
        kinds.append("hook")
    if has_neg(text):
        score += 4
        kinds.append("neg")
    if any(w in text for w in _SENT_CONCL):
        score += 3
        kinds.append("concl")
    if text.rstrip().endswith(("？", "?", "吗", "呢")):
        score += 2
        kinds.append("ask")
    if _HL_NUMBER_RE.search(text):
        score += 1
    if len(text) >= 14:
        score += 1
    return score, kinds


# 上一次 plan_emphasis 的诊断。不塞进返回值：那是一张纯 {序号: 样式} 表，
# 混进字符串键会让调用方的 len()/遍历全部变味。风格沿用 avoid_faces.LAST_ENGINE。
LAST_EMPHASIS = {"forced": [], "skipped": [], "cap": 0, "no_notes": True}


def plan_emphasis(events: list, conf: dict, forced=None) -> dict:
    """挑出要整句异色的字幕，返回 {序号: {"rgb":…, "kind":…}}。

    conf 取 subtitle_highlight.sentence：
      {enabled, color, neg_color, min_score, per_30s, max_ratio, max_neg_ratio, min_gap}

    配额主口径是**每 30 秒 3–4 句**（per_30s 默认 3.5），再与条数比例
    （max_ratio 默认 25%）取小。为什么不用单纯的条数比例：口播语速一变条数就变，
    快语速片里「25% 的句子」能变成满屏黄红，把关键词高亮彻底盖住。

    `forced` 是 L3 AI 标注指定的关键句序号（1 起）。AI 的判断优先于本地打分：
    **分数不够也入选**；但仍受配额（cap）与最小间隔（min_gap）约束 ——
    AI 一口气标 20 句时，满屏异色比不标更糟，超出的记进 LAST_EMPHASIS["skipped"]。
    """
    conf = conf or {}
    LAST_EMPHASIS.update({"forced": [], "skipped": [], "cap": 0, "no_notes": True})
    if not conf.get("enabled") or not events:
        return {}
    forced_idx = []
    for x in (forced or ()):
        try:
            n = int(x)
        except (TypeError, ValueError):
            continue
        if 1 <= n <= len(events) and n not in forced_idx:
            forced_idx.append(n)
    LAST_EMPHASIS["no_notes"] = not bool(forced_idx)
    yellow = tuple(conf.get("color") or SUB_SENT_YELLOW_RGB)
    red = tuple(conf.get("neg_color") or SUB_SENT_RED_RGB)
    min_score = int(conf.get("min_score", 3) or 3)
    ratio = float(conf.get("max_ratio", 0.25) or 0.25)
    gap = int(conf.get("min_gap", 2) or 2)
    # 配额按**时长密度**给，而不是按条数比例：口播语速一变，条数就跟着变，
    # 「25% 的句子」在快语速片里会变成满屏红黄。每 30s 3–4 句是实测出来的舒适区，
    # 既不喧宾夺主，也不会整片一句重点都没有。
    per30 = float(conf.get("per_30s", 3.5) or 3.5)
    if per30 <= 0:
        return {}
    t0 = min(s for s, _d, _t in events)
    t1 = max(s + d for s, d, _t in events)
    span_s = max(0.0, (t1 - t0) / SEC)
    cap_time = max(1, int(round(span_s / 30.0 * per30)))
    # 再和条数比例取小：极短片（20s 但只有 4 句）不能让 3 句都变色
    cap = max(1, min(cap_time, max(2, int(round(len(events) * ratio)))))
    LAST_EMPHASIS["cap"] = cap

    scored = [(i, *score_sentence(t, i)) for i, (_s, _e, t) in enumerate(events, 1)]
    cands = [(i, sc, kinds) for i, sc, kinds in scored if sc >= min_score]
    if not cands and not forced_idx:
        return {}
    # 红色（警告/否定）单独限额：它排得最前，若不设配额，一段全是「不要/别」的
    # 文案会出现满屏红字，血淋淋的反而压不住重点。默认红不超过选中数的 40%。
    cap_red = max(1, int(round(cap * float(conf.get("max_neg_ratio", 0.4) or 0.4))))
    # 分高的优先；同分取靠前的（开场与结论更该被看见）。
    # 排序时给「警告/否定」额外 2 分：红色句是这层里最该被看到的一类，
    # 不能让「结论句多给 3 分」把它挤出去。
    cands.sort(key=lambda x: (-(x[1] + (2 if "neg" in x[2] else 0)), x[0]))
    # L3 指定的句子排最前（按 AI 给的顺序），其余按本地分数补
    _forced_set = set(forced_idx)
    order = [(n, *score_sentence(events[n - 1][2], n), True) for n in forced_idx]
    order += [(i, sc, kinds, False) for i, sc, kinds in cands if i not in _forced_set]

    chosen, picked, red_n = {}, [], 0
    for i, sc, kinds, is_forced in order:
        if len(chosen) >= cap:
            if is_forced:
                LAST_EMPHASIS["skipped"].append(i)
            continue
        if any(abs(i - j) < gap for j in picked):
            # AI 标了两句紧挨着的只留前一句：连续两句整句变色，读起来像字幕在抖
            if is_forced:
                LAST_EMPHASIS["skipped"].append(i)
            continue
        is_neg = "neg" in kinds
        if is_neg and red_n >= cap_red:
            if is_forced:
                # 红色配额满了就降级成黄色，而不是整句丢掉：AI 认为它重要，
                # 「重要但换色」比「因为颜色配额而消失」更符合意图。
                chosen[i] = {"rgb": yellow, "kind": "yellow", "score": sc,
                             "ai": True, "demoted": True}
                picked.append(i)
                LAST_EMPHASIS["forced"].append(i)
            continue
        chosen[i] = {"rgb": red if is_neg else yellow,
                     "kind": "red" if is_neg else "yellow",
                     "score": sc, "ai": is_forced}
        picked.append(i)
        if is_neg:
            red_n += 1
        if is_forced:
            LAST_EMPHASIS["forced"].append(i)
    return chosen


def patch_text_highlight(tseg, ranges, rgb=None):
    """给已创建的字幕片段追加「按字符区间着色」的 styles 条目。
    `content.styles[0].range` 本来就是 `[0, len(text)]`，说明剪映按区间渲染。

    **已实测验证（2026-11-13，剪映 11.7，工程 `ZZ_关键词高亮_v1`）**：78 条字幕里
    23 条写了第二段 style（白 [0,7] + 黄 [0,3]），剪映打开后只有命中的几个字变黄，
    其余字仍是白色，描边与阴影自动继承、没有脱落。所以这条路可以放心依赖，
    不必退化成「整条变黄」。

    实现方式是包装实例的 export_material：先取父类结果，再往 content.styles
    追加一条同款样式（深拷贝 styles[0]，保留描边/阴影/字体），只把 range 和颜色换掉。
    """
    if not ranges:
        return tseg
    rgb = rgb or SUB_HIGHLIGHT_RGB
    _orig = tseg.export_material

    def _patched():
        ret = _orig()
        try:
            cj = json.loads(ret["content"])
            styles = cj.get("styles") or []
            if not styles:
                return ret
            base = json.loads(json.dumps(styles[0]))      # 深拷贝，保留描边/阴影/字体
            for (s, e) in ranges:
                st = json.loads(json.dumps(base))
                st["range"] = [int(s), int(e)]
                solid = st.setdefault("fill", {}).setdefault("content", {}).setdefault("solid", {})
                solid["color"] = list(rgb)
                styles.append(st)
            cj["styles"] = styles
            ret["content"] = json.dumps(cj, ensure_ascii=False)
        except Exception:
            return ret
        return ret

    tseg.export_material = _patched
    return tseg


def subtitle_should_bounce(sa: dict, idx: int) -> bool:
    """该条字幕是否挂「缩放弹跳」关键帧。

    `bounce_on_indices` 列了序号 → 只有这些句弹（半跟随样板：约两成核心句）；
    不写该键 → 全部句都弹（老配置的兼容行为）；`bounce_keyframes` 为空 → 一条都不弹。
    全片每条都弹会晃眼、打断读字，所以推荐显式列序号。
    """
    if not sa.get("bounce_keyframes"):
        return False
    idxs = set(sa.get("bounce_on_indices") or [])
    return not idxs or idx in idxs


def plan_bgm_pieces(mat_us: int, full_us: int, loop: bool,
                    fade_in: float, fade_out: float, seam: float = 0.06
                    ) -> list[tuple[int, int, float, float]]:
    """BGM 铺轨分段计划：[(target_start_us, dur_us, fade_in_s, fade_out_s), ...]。

    素材短于成片是常态（库里 88–151s，成片常见 200s+），**不能**把整片时长当
    截取范围，否则 pyJianYingDraft 直接抛「截取的素材时间范围超出素材时长」。
    真实剪映里短 BGM 是把素材重复拖到轨道上，所以：
      mat_us >= full_us → 单段铺满，首尾用正常淡入淡出
      loop=True         → 按素材长度切多段首尾相接；接缝两侧各 seam 微淡，
                          否则波形跳回开头会「咔」一声
      loop=False        → 只铺前 mat_us，其后静音（告警由调用方写）

    淡入淡出统一夹到「不超过半段」，否则短段会被库拒绝。
    """
    if full_us <= 0 or mat_us <= 0:
        return []
    raw: list[tuple[int, int, float, float]] = []
    if mat_us >= full_us:
        raw.append((0, full_us, fade_in, fade_out))
    elif not loop:
        raw.append((0, mat_us, fade_in, min(fade_out, mat_us / SEC)))
    else:
        t, i = 0, 0
        while t < full_us:
            dur = min(mat_us, full_us - t)
            raw.append((t, dur,
                        fade_in if i == 0 else seam,
                        fade_out if t + dur >= full_us else seam))
            t += dur
            i += 1
    out = []
    for t0, dur, fin, fout in raw:
        half = dur / SEC / 2
        out.append((t0, dur, min(fin, half), min(fout, half)))
    return out


def load_subtitle_events(out: Path) -> list[dict]:
    """读字幕事件（秒级 start/end）。优先 字幕/字幕.json，兼容老工程的清单与贴纸输入。"""
    for rel in ("字幕/字幕.json", "字幕/字幕_贴纸输入.json", "字幕/字幕清单.json"):
        d = read_json(out / rel)
        if not d:
            continue
        rows = d if isinstance(d, list) else (
            d.get("events") or d.get("items") or d.get("subtitles") or d.get("segments") or [])
        rows = [r for r in rows
                if isinstance(r, dict) and isinstance(r.get("end"), (int, float))]
        if rows:
            return rows
    return []


def auto_cuts_from_subtitles(events: list[dict], main_us: int, min_segment: float = 8.0,
                             max_cuts: int = 6, tail_guard: float = 2.0) -> list[float]:
    """字幕句末 → 转场切点（秒，升序）。取不到返回 []。

    只认句末：句子中间切会让半句话跨在转场上，观感最差。规则三条：
      1. 每段不短于 `min_segment`（含最后一段），也别切进片尾 `tail_guard` 以内；
      2. 候选多于 `max_cuts` 时按目标位置取最近的句末，让整片分布均匀；
      3. 取完后复核最小段长，太近的丢掉后一个，保证「不出现一晃而过的段」。
    """
    if not events or main_us <= 0:
        return []
    main_s = main_us / SEC
    guard = max(float(tail_guard), float(min_segment) / 2)
    ends = sorted({round(float(e["end"]), 3) for e in events})
    cand = [t for t in ends if float(min_segment) <= t <= main_s - guard]
    if not cand or max_cuts <= 0:
        return []
    if len(cand) <= max_cuts:
        picked = cand
    else:
        ideal = [main_s * (i + 1) / (max_cuts + 1) for i in range(max_cuts)]
        picked, seen = [], set()
        for target in ideal:
            best = min(cand, key=lambda t: abs(t - target))
            if best not in seen:
                seen.add(best)
                picked.append(best)
        picked.sort()
    kept: list[float] = []
    for t in picked:
        if not kept or t - kept[-1] >= float(min_segment):
            kept.append(t)
    if kept and main_s - kept[-1] < float(min_segment):
        kept.pop()
    return kept


def plan_transition(plan: dict, main_us: int, out: Path, cli_names: str = "",
                    cli_duration: float = 0.0, cli_split_at: str = "",
                    no_auto_cut: bool = False) -> dict:
    """解析任务单 `transition` 段 + 命令行覆盖，产出「切点 / 转场名 / 时长」。

    优先级：命令行切点 > 任务单 split_at > 字幕句末自动（auto_cut）> 等分。
    **默认关**：任务单不写 transition（或 enabled=false）就不加转场，视频分镜保持 1 段——
    60 秒口播短视频本来不需要转场，长视频/多镜头才在任务单里打开。
    """
    conf = (plan.get("transition") if plan else None) or {}
    if isinstance(conf, str):
        conf = {"type": conf}
    names = [x.strip() for x in (cli_names or "").replace("，", ",").split(",") if x.strip()]
    from_cli = bool(names)
    if not names:
        raw = conf.get("type") or ""
        if isinstance(raw, (list, tuple)):
            names = [str(x).strip() for x in raw if str(x).strip()]
        else:
            names = [x.strip() for x in str(raw).replace("，", ",").split(",") if x.strip()]
        if conf.get("enabled") is False:
            names = []
    res = {
        "names": names, "from_cli": from_cli,
        "duration": float(cli_duration or 0) or float(conf.get("duration") or 0),
        "auto_cut": (not no_auto_cut) and bool(conf.get("auto_cut", True)),
        "min_segment": float(conf.get("min_segment") or 8.0),
        "max_cuts": max(0, int(conf.get("max_cuts") if conf.get("max_cuts") is not None else 6)),
        "tail_guard": float(conf.get("tail_guard") or 2.0),
        "cut_source": "cli", "cuts_us": [], "subtitle_cuts": [],
    }
    if res["max_cuts"] <= 0:
        res["names"] = []
    raw_cuts = [x.strip() for x in (cli_split_at or "").split(",") if x.strip()]
    if not raw_cuts and conf.get("split_at"):
        raw_cuts = [str(x).strip() for x in conf["split_at"] if str(x).strip()]
        res["cut_source"] = "plan"
    if not raw_cuts and res["names"] and res["auto_cut"]:
        auto = auto_cuts_from_subtitles(load_subtitle_events(out), main_us,
                                        res["min_segment"], res["max_cuts"],
                                        res["tail_guard"])
        res["subtitle_cuts"] = auto
        if auto:
            raw_cuts = [f"{x:g}" for x in auto]
            res["cut_source"] = "subtitle"
    cuts = []
    for c in raw_cuts:
        try:
            v = int(round(float(str(c).replace("s", "")) * SEC))
        except ValueError:
            res["error"] = f"切点「{c}」不是秒数"
            return res
        if 0 < v < main_us:
            cuts.append(v)
    res["cuts_us"] = cuts
    if not cuts:
        res["cut_source"] = "split"
    return res


def inject_transitions(content_path: Path, names: list[str], track_name: str = "视频分镜",
                       duration_us=0, max_ratio: float = 0.4) -> dict:
    """把转场写进已生成的明文档：materials.transitions + 后一段的 extra_material_refs。

    字段抄自真实样本（2026-11-12 壬医生医生 v1，剪映 11.7 里手工加的 30 个转场）：
      {"category_id":"","category_name":"","duration":180000,"effect_id":"322575",
       "id":"<uuid32>","is_overlap":false,"name":"闪白","platform":"all",
       "resource_id":"6724845376098013708","type":"transition"}

    两条硬约束（样本里 30 个转场全部符合）：
      1. 转场挂在**后一段** video segment 的 extra_material_refs 里，不在前一段；
      2. 前段 end 必须严格等于后段 start，否则剪映不显示转场（段之间有空隙就不行）。
    pyJianYingDraft 没有转场 API，所以只能构建完再改明文档——改的是同一份 JSON，
    不伪造剪映加密。
    """
    import uuid as _uuid
    import pyJianYingDraft as jy

    def _meta_of(name: str):
        """按显示名或枚举名取转场 meta。

        `TransitionType` 的枚举名是合法标识符，但显示名可能是「云朵 II」这种带空格/
        罗马数字的，`getattr` 直接取不到——任务单里写的通常正是显示名，所以两个都认。
        """
        for n, m in vars(jy.TransitionType).items():
            if n.startswith("_"):
                continue
            v = getattr(m, "value", None)
            if v is None:
                continue
            if n == name or getattr(v, "name", "") == name:
                return v
        return None

    data = json.loads(content_path.read_text(encoding="utf-8"))
    mats = data.setdefault("materials", {})
    trs = mats.setdefault("transitions", [])
    track = next((t for t in data.get("tracks") or []
                  if t.get("name") == track_name and t.get("type") == "video"), None)
    if track is None:
        return {"ok": False, "error": f"找不到视频轨「{track_name}」"}
    segs = sorted(track.get("segments") or [],
                  key=lambda s: (s.get("target_timerange") or {}).get("start") or 0)
    if len(segs) < 2:
        return {"ok": False, "error": f"「{track_name}」只有 {len(segs)} 段，至少 2 段才能挂转场"
                                      f"（构建时加 --split 2）"}

    added, skipped = [], []
    for i in range(1, len(segs)):
        name = names[(i - 1) % len(names)]
        m = _meta_of(name)
        if m is None:
            skipped.append(name)
            continue
        # duration_us 三种用法：
        #   0        → 用**资源自己的默认时长**（剪映 UI 里刚加转场时的值，最不会被拒）
        #   int      → 所有转场统一这个时长
        #   {名字:us} → 逐个指定（「闪白」这类一闪而过的转场要短，叠化可以长）
        # 再按段长夹紧：剪映自己也不让转场吃掉一段的大半。
        want = duration_us
        if isinstance(duration_us, dict):
            want = duration_us.get(m.name) or duration_us.get(name) or 0
        if want:
            dur = int(round(float(want)))
        else:
            # default_duration 本身就是微秒（叠化/闪白 500000，向右 1000000）
            dur = int(getattr(m, "default_duration", 0) or 500_000)
        seg_len = int((segs[i].get("target_timerange") or {}).get("duration") or 0)
        if seg_len > 0:
            dur = min(dur, max(100_000, int(seg_len * max_ratio)))
        dur = max(100_000, dur)
        tid = _uuid.uuid4().hex
        trs.append({
            "category_id": "", "category_name": "",
            "duration": dur,
            "effect_id": str(m.effect_id),
            "id": tid,
            "is_overlap": bool(getattr(m, "is_overlap", False)),
            "name": m.name,
            "platform": "all",
            "resource_id": str(m.resource_id),
            "type": "transition",
        })
        segs[i].setdefault("extra_material_refs", []).append(tid)
        added.append({"at_seg": i, "name": m.name, "duration_us": dur,
                      "resource_id": str(m.resource_id)})

    content_path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                            encoding="utf-8")

    # 自检：每个转场都被且只被一段引用；被引用的段与前一段严格相接
    refs = {}
    for s in segs:
        for r in s.get("extra_material_refs") or []:
            refs[r] = refs.get(r, 0) + 1
    tid_set = {x["id"] for x in trs}
    refs_ok = all(refs.get(t) == 1 for t in tid_set) if tid_set else True
    adj_ok = True
    for s in segs:
        if not any((r in tid_set) for r in (s.get("extra_material_refs") or [])):
            continue
        idx = segs.index(s)
        if idx == 0:
            adj_ok = False
            break
        prev = segs[idx - 1]
        p_end = (prev["target_timerange"]["start"] + prev["target_timerange"]["duration"])
        if p_end != s["target_timerange"]["start"]:
            adj_ok = False
            break
    return {"ok": bool(added) and refs_ok and adj_ok,
            "added": added, "skipped": skipped,
            "count": len(added), "refs_ok": refs_ok, "adjacent_ok": adj_ok,
            "error": "" if added else "没有可用的转场名（检查 pyJianYingDraft.TransitionType）"}


def parse_srt(path: Path) -> list[tuple[int, int, str]]:
    raw = path.read_text(encoding="utf-8-sig")
    out = []

    def to_us(*parts):
        h, m, s, ms = (int(x) for x in parts)
        return ((h * 3600 + m * 60 + s) * 1000 + ms) * 1000

    for blk in re.split(r"\n\s*\n", raw.strip()):
        lines = [x for x in blk.splitlines() if x.strip()]
        m = None
        text_lines = []
        for i, ln in enumerate(lines):
            m = SRT_PAT.search(ln)
            if m:
                text_lines = lines[i + 1:]
                break
        if not m:
            continue
        g = m.groups()
        start, end = to_us(*g[:4]), to_us(*g[4:])
        text = "\n".join(text_lines).strip()
        if text:
            out.append((start, end, text))
    return out


def load_trim_map(path: str) -> list:
    """读 `apply_trim.py` 的 `时间映射.json`，返回 [(源起点us, 时长us, 目标起点us)]。

    为什么需要（TRIM_IN_DRAFT_V1）：交付物是**可编辑剪映工程**，不是 mp4。
    既然成片由剪辑人员在剪映里定稿，那剪掉的气口完全可以让工程自己表达 ——
    主视频轨拆成 N 段，每段 `source_timerange` 指原片的保留区间、
    `target_timerange` 接在重排后的位置，段与段首尾相接。

    这样就不必先 ffmpeg 重编码出一条 `main_trimmed.mp4`：
    省掉一次有损转码（剪映自带的 ffmpeg 只有 `h264_mf`，比 libx264 差）、
    省掉几分钟等待，而且剪辑人员还能把切点往两边拖回去 —— 重编码版本拖不动。
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    segs = []
    for s in data.get("keep_segments") or []:
        try:
            si = int(round(float(s["source_in"]) * SEC))
            du = int(round(float(s["duration"]) * SEC))
            ti = int(round(float(s["target_in"]) * SEC))
        except (KeyError, TypeError, ValueError):
            continue
        if du > 0 and si >= 0 and ti >= 0:
            segs.append((si, du, ti))
    return segs


def ffprobe_video_duration(path: Path):
    """视频流可解码时长（秒）。容器 format.duration 含音频尾巴，直接用会被判越界。"""
    try:
        r = subprocess.run(
            [fflocate.find("ffprobe") or "ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=duration", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if r.returncode != 0:
            return None
        rows = [x.strip() for x in (r.stdout or "").splitlines() if x.strip()]
        return round(float(rows[0]), 3) if rows else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def neutral_aux(draft: Path, timeline_id: str, now_s: int) -> dict:
    """写剪映 11.7 会读取的辅助配置；全部中性空值，不引入任何旧工程 id。"""
    files = {
        "draft_agency_config.json": {
            "is_auto_agency_enabled": False, "is_auto_agency_popup": False,
            "is_single_agency_mode": False, "marterials": None,
            "use_converter": False, "video_resolution": 720,
        },
        "draft_biz_config.json": {},
        "performance_opt_info.json": {
            "manual_cancle_precombine_segs": None,
            "need_auto_precombine_segs": None,
        },
        "timeline_layout.json": {
            "activeTimeline": timeline_id,
            "dockItems": [{"dockIndex": 0, "ratio": 1,
                           "timelineIds": [timeline_id],
                           "timelineNames": ["时间线01"]}],
            "layoutOrientation": 1,
        },
        "key_value.json": {},
        "attachment_pc_common.json": {
            "ai_packaging_infos": [], "broll": {"ai_packaging_infos": [],
                                                "ai_packaging_segments": []},
        },
        "common_attachment/attachment_action_scene.json": {},
        "common_attachment/attachment_plugin_draft.json": {},
        "common_attachment/attachment_id_mapping.json": {"id_mapping": {"mapping": []}},
        "common_attachment/attachment_pc_timeline.json": {
            "reference_lines_config": {"horizontal_lines": [], "is_lock": False,
                                       "is_visible": False, "vertical_lines": []},
            "safe_area_type": 0,
        },
        "common_attachment/attachment_script_video.json": {
            "script_video": {"attachment_valid": False, "language": "", "overdub_recover": [],
                             "overdub_sentence_ids": [], "parts": [], "sync_subtitle": False,
                             "translate_segments": [], "translate_type": "", "version": "1.0.0"},
        },
    }
    for rel, obj in files.items():
        write_json(draft / rel, obj)
        write_json(draft / "Timelines" / timeline_id / rel, obj)
    write_json(draft / "Timelines" / timeline_id / "attachment_editing.json", {})
    (draft / "draft_settings").write_text(
        "[General]\r\ncloud_last_modify_platform=windows\r\n"
        f"draft_create_time={now_s}\r\ndraft_last_edit_time={now_s}\r\n"
        "real_edit_seconds=0\r\nreal_edit_keys=0\r\n", encoding="utf-8")
    for folder in ("Resources", "matting", "smart_crop", "adjust_mask",
                   "subdraft", "qr_upload", "deepagent", "common_attachment",
                   "Timelines", "Timelines/" + timeline_id + "/common_attachment"):
        (draft / folder).mkdir(parents=True, exist_ok=True)
    return {"aux_files": len(files) + 2, "timeline_id": timeline_id}


def make_badge_png(text: str, out_path: Path, canvas=(1080, 1920),
                   fill=(255, 212, 59), ink=(20, 20, 20), y_ratio=0.86) -> Path:
    """画一张「圆角黄底 + 深色粗字」的花字 PNG（透明背景，整屏尺寸）。

    为什么用图而不是 TextSegment：pyJianYingDraft 的 `TextBackground` 写不进
    剪映的 content（只保留 styles/text），做不出带底色框的花字；用户 2026-11-26
    「你给我的花字不是花字，就是普通的黄色字幕」。PNG 能精确控制圆角、底色、留白。
    """
    from PIL import Image, ImageDraw, ImageFont

    W, H = canvas
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    fp = "C:/Windows/Fonts/msyhbd.ttc"
    size = 104 if len(text) <= 4 else 88
    font = ImageFont.truetype(fp, size) if Path(fp).is_file() else ImageFont.load_default()
    tw = d.textlength(text, font=font)
    pad_x, pad_y = 56, 30
    bw, bh = int(tw + pad_x * 2), int(size + pad_y * 2)
    x0, y0 = (W - bw) // 2, int(H * y_ratio) - bh // 2
    d.rounded_rectangle([x0, y0, x0 + bw, y0 + bh], radius=32, fill=fill + (255,))
    bbox = d.textbbox((0, 0), text, font=font)
    ty = y0 + (bh - (bbox[3] - bbox[1])) // 2 - bbox[1]
    d.text((x0 + pad_x, ty), text, font=font, fill=ink + (255,))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    return out_path


_FONT_META_INDEX = None


def _font_index() -> dict:
    """resource_id → (名字, effect_id, md5)。剪映缓存按 **effect_id** 建目录，
    而草稿里写的是 resource_id，两者不同（实测：优设标题黑 resource_id=7068…7502、
    effect_id=1588336，缓存目录名是后者）。"""
    global _FONT_META_INDEX
    if _FONT_META_INDEX is not None:
        return _FONT_META_INDEX
    idx = {}
    try:
        import pyJianYingDraft as jy
        for name in dir(jy.FontType):
            if name.startswith("_"):
                continue
            v = getattr(jy.FontType, name).value
            rid = str(getattr(v, "resource_id", "") or "")
            if rid:
                idx[rid] = (str(getattr(v, "name", name)),
                            str(getattr(v, "effect_id", "") or ""),
                            str(getattr(v, "md5", "") or ""))
    except Exception:  # noqa: BLE001
        idx = {}
    _FONT_META_INDEX = idx
    return idx


def _find_font_file(resource_id: str) -> Path | None:
    """在剪映字体缓存里找 ttf/otf。两种布局都要试：

        Cache/effect/{effect_id}/{md5}/字体名.ttf     ← 常见（优设标题黑）
        Cache/effect/{resource_id}/{md5}/…            ← 也有（点宋体是这个形态）

    找不到就说明这个字体本机从没下载过——剪映首次打开工程时会按资源 id 自己拉。
    """
    try:
        import pathportable as pp
    except ImportError:
        return None
    meta = _font_index().get(str(resource_id)) or ("", "", "")
    keys = [k for k in (meta[1], str(resource_id)) if k]
    # jianying_cache_roots() 返回的是 `.../JianyingPro`，effect 实际在
    # `User Data/Cache/effect` 下；不同版本层级不同，三种都试。
    _subs = (("User Data", "Cache", "effect"), ("Cache", "effect"), ("effect",))
    for root in pp.jianying_cache_roots():
        for _sub in _subs:
            for k in keys:
                d = Path(root).joinpath(*_sub) / k
                if not d.is_dir():
                    continue
                for f in d.rglob("*"):
                    if f.suffix.lower() in (".ttf", ".otf") and f.is_file():
                        return f
    return None


def _make_words(text: str, dur_us: int) -> dict:
    """给字幕素材造 `words`（逐词时间，毫秒，相对本条起点）。

    剪映的「智能字幕」素材必须有这个字段，否则在字幕面板里认不出来。
    人工剪的工程里它是 ASR 的逐词时间；我们用按字均分代替 ——
    静态显示完全一致，只有「逐字高亮」这类动效的节奏会略平，
    而我们要的正是「能批量改样式」，不是逐字动效。
    """
    chars = [c for c in str(text) if c.strip()]
    if not chars:
        return {"start_time": [], "end_time": [], "text": []}
    total_ms = max(1, int(dur_us // 1000))
    step = max(1, total_ms // len(chars))
    st, et = [], []
    for i in range(len(chars)):
        st.append(i * step)
        et.append(min((i + 1) * step, total_ms))
    return {"start_time": st, "end_time": et, "text": chars}


def patch_subtitle_type(draft_dir: Path, track_name: str = "字幕") -> dict:
    """把字幕轨的文字素材从「普通文本」改成剪映的「智能字幕」。

    为什么必须改（2026-12-02 用户选 A）：
      普通文本（type="text"）在剪映里是一堆散落的文本框，改字体得一个个点；
      「智能字幕」（type="subtitle"）能在字幕面板里全选、统一改字体/字号/位置。
      同事要的就是后者。

    判据来自人工工程的实测结构（样片 癸医生/_明文）：
      type="subtitle" + words{start_time,end_time,text} + recognize_text + recognize_task_id
      （样式字段 text_color/font_size/border_width/shadow_* 在素材顶层，
        content.styles 里那份照旧保留，剪映两处都读）
    """
    dc = draft_dir / "draft_content.json"
    if not dc.is_file():
        return {"converted": 0, "error": "缺 draft_content.json"}
    try:
        data = json.loads(dc.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"converted": 0, "error": f"{type(exc).__name__}: {exc}"}

    # 字幕轨里每个 segment 的 material_id → (start_us, dur_us)
    spans = {}
    for tr in data.get("tracks") or []:
        if (tr.get("name") or "") != track_name:
            continue
        for s in tr.get("segments") or []:
            r = s.get("target_timerange") or {}
            spans[str(s.get("material_id") or "")] = (
                int(r.get("start") or 0), int(r.get("duration") or 0))

    if not spans:
        return {"converted": 0, "note": f"没找到「{track_name}」轨"}

    converted = 0
    for m in (data.get("materials") or {}).get("texts") or []:
        mid = str(m.get("id") or "")
        if mid not in spans:
            continue
        c = m.get("content")
        try:
            obj = json.loads(c) if isinstance(c, str) else (c or {})
        except ValueError:
            continue
        text = str(obj.get("text") or "").strip()
        if not text:
            continue
        _st, dur = spans[mid]
        m["type"] = "subtitle"
        m["recognize_text"] = text
        m["recognize_task_id"] = f"aiedit_{mid[:8]}"
        m["words"] = _make_words(text, dur)
        m.setdefault("current_words", {})
        m.setdefault("subtitle_keywords", {})
        m.setdefault("caption_template_info", {"resource_id": "", "path": ""})
        m.setdefault("lyrics_template", {"resource_id": "", "path": ""})
        m.setdefault("layer_weight", 1)
        m.setdefault("add_type", 1)
        m.setdefault("check_flag", 15)
        m.setdefault("initial_scale", 1.0)

        # 顶层样式字段：剪映的**字幕面板读这里**，不读 content.styles。
        # 少了这些，素材虽然 type=subtitle，面板里仍改不了字号/颜色/字体。
        st0 = (obj.get("styles") or [{}])[0]

        def _hex(rgb):
            try:
                return "#" + "".join(
                    f"{max(0, min(255, int(round(float(c) * 255)))):02x}" for c in rgb[:3])
            except (TypeError, ValueError):
                return "#ffffff"

        fill = (((st0.get("fill") or {}).get("content") or {}).get("solid") or {})
        if fill.get("color"):
            m["text_color"] = _hex(fill["color"])
        m.setdefault("text_color", "#ffffff")
        m["font_size"] = float(st0.get("size") or SUB_SIZE)

        strokes = st0.get("strokes") or []
        if strokes:
            sc = (((strokes[0].get("content") or {}).get("solid") or {}).get("color"))
            if sc:
                m["border_color"] = _hex(sc)
            m["border_width"] = float(strokes[0].get("width") or 0.0)
        else:
            m.setdefault("border_color", "#000000")
            m.setdefault("border_width", 0.08)

        shs = st0.get("shadows") or []
        if shs:
            s0 = shs[0]
            m["shadow_alpha"] = float(s0.get("alpha") or 1.0)
            m["shadow_distance"] = float(s0.get("distance") or 5.0)
            m["shadow_angle"] = float(s0.get("angle") or -45.0)
            m["shadow_smoothing"] = 0.45
        m.setdefault("shadow_alpha", 1.0)
        m.setdefault("shadow_distance", 5.0)
        m.setdefault("shadow_angle", -45.0)
        m.setdefault("shadow_smoothing", 0.45)
        # 阴影方向单位向量（-45° → (0.707, -0.707)），人工工程就是这个值
        m.setdefault("shadow_point", {"x": 0.7071067811865476, "y": -0.7071067811865476})
        m.setdefault("background_color", "#000000")

        # 字体：剪映顶层读 font_title / font_path / font_resource_id
        fnt = st0.get("font") or {}
        m["font_path"] = str(fnt.get("path") or "")
        m["font_resource_id"] = str(fnt.get("id") or "")
        if m["font_resource_id"]:
            _meta = _font_index().get(m["font_resource_id"])
            if _meta:
                m["font_title"] = _meta[0]
        m.setdefault("font_title", SUB_FONT)
        m.setdefault("font_category_name", "我的收藏")
        m.setdefault("font_category_id", "favoured")
        m.setdefault("font_source_platform", 1)
        converted += 1

    if converted:
        dc.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return {"converted": converted, "total_segments": len(spans)}


def patch_font_paths(draft_dir: Path) -> dict:
    """把草稿里字体的占位 path（"D:"）换成剪映缓存里的真实路径。

    为什么需要：pyJianYingDraft 写 `{"id": <资源id>, "path": "D:"}`，源码注释写明
    「并不会真正在此处放置字体文件」——它只保证 id 对，靠剪映自己按 id 找。
    实测人工剪的工程里 path 是完整缓存路径，回填后跨机器/首次打开更稳。
    **字体没下载过时找不到 ttf，只能保留 id**（剪映打开会自己拉），此时给出提示。
    """
    dc = draft_dir / "draft_content.json"
    if not dc.is_file():
        return {"fixed": 0, "pending": [], "error": "缺 draft_content.json"}
    try:
        data = json.loads(dc.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"fixed": 0, "pending": [], "error": f"{type(exc).__name__}: {exc}"}

    fixed, pending = 0, set()
    for m in (data.get("materials") or {}).get("texts") or []:
        c = m.get("content")
        is_str = isinstance(c, str)
        try:
            obj = json.loads(c) if is_str else c
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        for st in obj.get("styles") or []:
            f = st.get("font") or {}
            fid = str(f.get("id") or "").strip()
            if not fid:
                continue
            cur = str(f.get("path") or "")
            if len(cur) > 4:          # 已经是真实路径，不重复处理
                continue
            hit = _find_font_file(fid)
            if hit:
                f["path"] = str(hit).replace("\\", "/")
                fixed += 1
            else:
                pending.add(fid)
        if is_str:
            m["content"] = json.dumps(obj, ensure_ascii=False)
    if fixed:
        dc.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return {"fixed": fixed, "pending": sorted(pending)}


def pick_voice_wav(project: Path, plan: dict) -> Path | None:
    """优先任务单声明；否则取 数字人原片 下最新的 原声_*.wav。"""
    declared = plan.get("delivery", {}).get("voice_wav")
    if declared and Path(declared).is_file():
        return Path(declared)
    cands = sorted((project / "数字人原片").glob("原声_*.wav"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    if cands:
        return cands[0]
    # 老项目把原声放在 输出/音频/原声.wav（v1 之前的工作流），一并认
    legacy = project / "输出" / "音频" / "原声.wav"
    return legacy if legacy.is_file() else None


PREBUILD_FOLDERS = ("封面模板", "工程文件", "数字人原片", "素材", "文案")


def prebuild_check(project: Path, plan: dict, args) -> tuple:
    """构建前一次性门禁（`PREBUILD_CHECK_V1`）：能自动修的修掉，真要人处理的才拒绝构建。

    为什么必须有这一道：乙医生批次实测——因为构建前没人检查，一条片子在草稿目录留下
    4 个工程（原版缺免责 / 一改换行错 / 二改字幕不变黄 / 三改才对）。同事打开分不清哪个能交。
    缺陷都在构建**之后**才暴露，于是每补一次漏就多一版。
    把检查前移，缺什么当场说清楚，一次就出最终版。

    返回 (fails, fixes)：fails 非空就拒绝构建；fixes 是已经自动补好的项（写进 notes）。
    """
    fails, fixes = [], []
    out = project / "输出"

    # ① 动效配置：缺了就从示例复制（onfig 里带 subtitle_highlight，缺了字幕就只有白字）
    if not getattr(args, "no_motion", False):
        cfg_path = find_motion_config(project, out, getattr(args, "motion_config", "") or "")
        if not cfg_path.is_file():
            example = Path(__file__).resolve().parent.parent / "assets" / "motion-sticker-config.example.json"
            try:
                if example.is_file():
                    data = json.loads(example.read_text(encoding="utf-8"))
                    data["stickers"] = []          # 示例里的贴纸不能直接用到片子里
                    data["note"] = "构建前自动从 example 复制；贴纸由 plan_stickers 单独给"
                    cfg_path.parent.mkdir(parents=True, exist_ok=True)
                    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                        encoding="utf-8", newline="\n")
                    fixes.append(f"已从示例补建动效配置：{cfg_path}")
            except Exception as exc:  # noqa: BLE001
                fails.append(f"动效配置缺失且自动补建失败：{exc}")
        # 读回确认关键词变黄真的开着
        cfg = read_json(cfg_path, {}) or {}
        hl = cfg.get("subtitle_highlight") or {}
        if not hl.get("enabled"):
            fails.append("动效配置里 subtitle_highlight.enabled 不是 true —— 字幕不会变黄。"
                         f" 检查 {cfg_path}")

    # ② 免责：转义 / 内容 / 换行
    raw = str(getattr(args, "disclaimer", "") or "").strip()
    if not raw:
        raw = str(((plan.get("disclaimer") or {}).get("text")) or "").strip()
    if not raw:
        # 空不等于错：构建器会退回团队通用话术。只有当编导在文案里写了【】、
        # 却没收集进来时才是真缺陷（v2.61 之前反复出现的那种）。
        _sc = str(getattr(args, "disclaimer_from_script", "") or "")
        if _sc:
            fails.append(f"给了 --disclaimer-from-script 但收集结果为空，检查 {_sc} 里是否有【】")
        else:
            fixes.append("免责为空，将使用团队通用话术（如文案有【】提示，"
                         "加 --disclaimer-from-script 自动收集）")
    else:
        if "\\n" in raw and "\n" not in raw:
            fails.append("免责里是字面反斜杠+n（shell 传参没转义），不是真换行。"
                         "用 --disclaimer-from-script 或在任务单里写")
        _lines = len([x for x in raw.split("\n") if x.strip()])
        if _lines > 3:
            fixes.append(f"免责 {_lines} 行偏多，字号会自动下调，建议核对是否该合并")

    # ③ 插入点看图结论（KEYWORD_CUT_V1 门禁的上游）
    pts = ((plan.get("assets") or {}).get("insert_points") or [])
    if pts:
        unseen = [i + 1 for i, x in enumerate(pts) if not x.get("visual_checked")]
        if unseen:
            fails.append(f"插入点 {unseen} 还没看图（visual_checked=false）——"
                         "先跑 verify_inserts --apply-verdict 再构建")

    # ④ ffmpeg：只提示不拦。本机常在 D:/work/tools/ffmpeg（不在 PATH），
    # 而构建真要用它时会自己报错并给明确提示；这里硬拦反而挡住「只想验工程结构」的场景。
    if not (getattr(args, "ffmpeg", "") or fflocate.find("ffmpeg")):
        fixes.append("没找到 ffmpeg（不在 PATH）：要出封面/抽帧请加 --ffmpeg D:/work/tools/ffmpeg")

    # ⑤ 交付五文件夹（自动建，不等人工补）
    for name in PREBUILD_FOLDERS:
        d = project / name
        if not d.is_dir():
            try:
                d.mkdir(parents=True, exist_ok=True)
                fixes.append(f"自动补建交付文件夹：{name}/")
            except OSError:
                pass

    return fails, fixes


def load_style_card(project: Path, out: Path, plan: dict) -> dict:
    """读风格卡（样片工程/样片的提取结果）。找不到给 {}，构建按公司默认走。

    路径优先级：任务单 `style_profile.card` > `style_profile.source` > `输出/风格卡.json`。
    为什么构建器要读它：以前构建器**完全不读 style_profile**，用户指定了参考样片工程、
    也提取出了样式，标题轨却照旧用硬编码的黑字黄底——「指定了不起作用」就是这么来的。
    """
    cands: list[Path] = []
    sp = plan.get("style_profile") or {}
    if sp.get("card"):
        cands.append(Path(str(sp["card"])))
    if sp.get("source"):
        cands.append(Path(str(sp["source"])))
    cands.append(out / "风格卡.json")
    for p in cands:
        try:
            if p.is_file():
                d = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    return d
        except Exception:  # noqa: BLE001 - 风格卡坏了不该阻断出片
            continue
    return {}


def prepare_rebuild(target: Path, keep_versions: bool = False) -> tuple:
    """同名草稿的处理：默认「先备份 → 同名重建」，--keep-versions 才拒绝。

    红线「版本不覆盖」的本意是保护**人工改过的草稿**，但被解读成
    「AI 自己补漏也要递增版本」后，一条片子留下 4 个工程（原版/一改/二改/三改），
    同事打开分不清哪个能交。
    现在两边都满足：草稿目录永远只有 1 个工程，旧稿在 `_覆盖备份/` 里能找回。

    返回 (action, bak_path, error):
      action = "none"（无同名，直接建）/ "rebuild"（已备份，可同名重建）/ "refuse"
    """
    if not target.exists():
        return "none", None, None
    if keep_versions:
        return "refuse", None, f"同名工程已存在，--keep-versions 下拒绝覆盖：{target}"
    _ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    _bak = target.parent / "_覆盖备份" / f"{target.name}_{_ts}"
    try:
        _bak.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(target, _bak)
    except Exception as exc:  # noqa: BLE001
        return "refuse", None, f"同名工程备份失败，为免丢稿拒绝覆盖：{exc}"
    # 备份校验（2026-11-23）：文件数对不上就当没备份，绝不删原目录。
    # 用户明确要求「不能丢失原工程」，而 copytree 中途出错只会抛异常、已复制的部分看着像成功。
    try:
        _n_src = sum(1 for x in target.rglob("*") if x.is_file())
        _n_bak = sum(1 for x in _bak.rglob("*") if x.is_file())
    except OSError:
        _n_src = _n_bak = -1
    if _n_src >= 0 and _n_src != _n_bak:
        return "refuse", _bak, (f"备份不完整（源 {_n_src} 个文件 / 备份 {_n_bak} 个），"
                                f"为免丢稿已停下。备份目录：{_bak}")
    try:
        shutil.rmtree(target)
    except Exception as exc:  # noqa: BLE001
        return "refuse", _bak, (f"旧工程已备份到 {_bak}，但删除原目录失败：{exc}。"
                                "若剪映正开着这个工程，先在剪映里切到别的草稿（或直接关掉剪映）再跑")
    return "rebuild", _bak, None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--drafts-dir", required=True)
    ap.add_argument("--draft-name", default="")
    ap.add_argument("--keep-versions", action="store_true",
                    help="同名工程已存在时拒绝覆盖（旧行为）。默认是**先备份到 "
                         "_覆盖备份/ 再同名重建**，避免草稿目录堆满 -一改/-二改/-三改")
    ap.add_argument("--subtitle-extra", default="",
                    help="编导写的「字幕：」行（.字幕.json）。A 方案：台词进智能字幕，"
                         "这些行另建「字幕补充」轨当花字/要点，不与台词抢同一层。")
    ap.add_argument("--strict-gates", action="store_true",
                    help="门禁全拦（旧行为）。默认把「缺了也能出片」的项降为警告："
                         "封面/缩略图/贴纸文件/素材重复/动效版本等不阻断。"
                         "自动批量跑建议保持默认，别停在等人决策")
    ap.add_argument("--width", type=int, default=1080)
    ap.add_argument("--height", type=int, default=1920)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--top-title", default="")
    ap.add_argument("--disclaimer", default="")
    ap.add_argument("--disclaimer-from-script", default="",
                    help="从文案自动收集免责（【】提示 + 通用话术）。"
                         "**优先用这个而不是 --disclaimer**：shell 里写 \\n 会变成字面反斜杠n，"
                         "换行会坏掉（乙医生批次「一改」就是这么废的）")
    ap.add_argument("--motion-config", default="",
                    help="动效配置；默认 <项目>/工具/贴纸与动效配置.json")
    ap.add_argument("--no-motion", action="store_true", help="不读动效配置，出静态工程")
    ap.add_argument("--no-bgm", action="store_true", help="任务单没有 BGM 时跳过 BGM 轨")
    ap.add_argument("--no-bgm-download", action="store_true",
                    help="禁止从剪映曲库下载 BGM（默认允许）。--no-provision 只管线上补采，"
                         "不该连带禁掉曲库下载——曲库文件在本地 CDN，不是第三方补采")
    ap.add_argument("--no-sfx", action="store_true", help="不建音效轨")
    ap.add_argument("--dept", default="",
                    help="科室名（如 内分泌科）：L2 用它找/写 assets/词表/<科室>.txt；"
                         "缺省=通用表。只影响关键词染色，不影响断句")
    ap.add_argument("--ai-notes", default="",
                    help="L3 AI 标注 JSON；缺省自动找 <项目>/ai_notes.json。"
                         "文件不存在/坏掉都只退回 L1+L2，不阻断出片")
    ap.add_argument("--no-ai-notes", action="store_true", help="不读 AI 标注（排障用）")
    ap.add_argument("--no-learn", action="store_true",
                    help="不把本片术语写回科室词表（词表已满/只想试跑时用）")
    ap.add_argument("--split", type=int, default=1,
                    help="主视频等分几段（>1 才有切点可挂转场；源时间连续，不影响总时长）")
    ap.add_argument("--split-at", default="",
                    help="按秒指定切点，逗号分隔（如 12.4,28.9）；优先于任务单与自动切点，"
                         "段数=切点数+1")
    ap.add_argument("--card-mode", action="store_true",
                    help="卡片模式：画面由字幕卡承担，跳过为「纯口播配图片」设计的门禁"
                         "（字幕质检/插入点质检/切入规则/构建计划/时间轴）")
    ap.add_argument("--card-texts", default="",
                    help="字幕卡（**原生文字轨，不生成图片**）：json 数组，"
                         "每项 {\"title\": \"1.化妆、染发\", \"detail\": \"建议康复期…\"}，"
                         "或文件路径。给了就在主视频每段**之前**留出卡片时段（时间轴整体后移），"
                         "该时段主轨留空、文字轨放大字+小字。用户 2026-11-26："
                         "「能不能不搞图片形式」——文字轨可编辑、矢量清晰、不用出图")
    ap.add_argument("--cards", default="",
                    help="（旧）卡片用图片：json 或逗号分隔的图片路径；新场景请用 --card-texts")
    ap.add_argument("--card-seconds", type=float, default=2.0,
                    help="每张卡片占几秒（默认 2.0）")
    ap.add_argument("--trim-map", default="",
                    help="apply_trim 输出的 时间映射.json：主视频/原声按 keep 区间在原片上分段，"
                         "不重编码。给了这个就忽略 --split / --split-at / 转场"
                         "（气口切点挂转场不合理）")
    ap.add_argument("--transition", default="",
                    help="按切点依次挂剪映原生转场，逗号分隔，如「叠化,闪白」；不传则读任务单 "
                         "transition.type。名称取自 pyJianYingDraft.TransitionType（显示名也认）")
    ap.add_argument("--transition-duration", type=float, default=0.0,
                    help="转场时长（秒），不给则读任务单 transition.duration，再不给用剪映默认值")
    ap.add_argument("--stickers", default="",
                    help="贴纸配置 json（plan_stickers.py 输出，三源混用）；"
                         "给了它就不再读动效配置里的 stickers")
    ap.add_argument("--avoid-faces", default="auto", choices=["auto", "off"],
                    help="贴纸避让人脸：auto=按贴纸出现时间抽帧检测人脸，"
                         "把会压脸的贴纸挪开/缩小，实在没位置就丢弃（默认）；off=关闭")
    ap.add_argument("--beauty", default=None,
                    help="美颜预设（natural/light/strong）或用逗号分隔的 skin 参数，"
                         "如「whitening=35,smooth=20」；不传则读任务单 beauty。"
                         "不传就不加美颜（默认不改画面）")
    ap.add_argument("--beauty-shape", default="",
                    help="美型参数，如「slim=15,small_face=10」（可选，一般不用）")
    ap.add_argument("--beauty-body", default="",
                    help="美体参数，如「slim_body=10」（可选，一般不用）")
    ap.add_argument("--no-auto-cut", action="store_true",
                    help="不按字幕句末自动取切点（任务单 transition.auto_cut=false 等效）")
    ap.add_argument("--no-provision", action="store_true",
                    help="关闭线上素材自动补采（默认开启：本地缺 BGM/音效/贴纸就去网上找并落盘）")
    ap.add_argument("--provision-timeout", type=float, default=15.0,
                    help="自动补采单次网络超时秒数")
    args = ap.parse_args()

    project = Path(args.project).resolve()
    # 项目落点在网络盘/映射盘上时先提醒：剪映工程放网络盘，常见病症是
    # 「保存到一半失败 / 素材变红 / 工程打不开」。不阻断（有人就是这么用的），但要让人知道。
    try:
        import pathportable as _pp
        if _pp.is_network_path(project):
            print("  ⚠ 项目目录在网络盘/映射盘上，剪映对网络盘支持很差（保存失败、素材变红）；"
                  "建议拷到本地盘再跑", file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass
    drafts = Path(args.drafts_dir).resolve()
    out = project / "输出"
    # 素材库根目录指到**批次根/_素材库**，让音效/贴纸/BGM 跟着批次一起交付。
    # 绝不落到「本机全局库」——那会让同事打开工程时音效轨整条空（2026-11-20 事故）。
    import os as _os
    _batch_root = project.parent if project.parent.name else project.parent
    _os.environ["JY_LIB_ROOT"] = str(_batch_root / "_素材库")
    plan = read_json(out / "剪辑任务单.json")
    if not plan:
        return emit({"ok": False, "stage": "plan",
                     "error": "缺任务单 输出/剪辑任务单.json（先按 assets/剪辑任务单模板.json 生成）"}, 2)
    # 只准用简体：顶标题 / 免责 / 贴纸文案会原样写进草稿，任务单里带繁体就是成片带繁体。
    # 只转文本字段，路径与 effect_id 跳过（改了会找不到文件、草稿会废）。
    plan, plan_zh = zh.normalize_obj(plan)
    delivery = plan.get("delivery", {})
    name = args.draft_name or delivery.get("draft_name") or project.name
    target = drafts / name

    # ---------- 门禁 ----------
    sub_qc = read_json(out / "字幕" / "字幕_质检.json", {}) or {}
    # 质检结果两个位置都认：select_inserts --verify 实际写在 输出/ 根，
    # 旧约定是 输出/说明/。只认后者会让 ins_qc 永远为空、gate 永远 false（实测踩到）。
    ins_qc = (read_json(out / "说明" / "insert_points_质检.json", {})
              or read_json(out / "insert_points_质检.json", {}) or {})
    bp = read_json(out / "工程构建" / "构建计划.json", {}) or {}
    cfg_path = find_motion_config(project, out, args.motion_config)
    cfg = {} if args.no_motion else (read_json(cfg_path, {}) or {})
    ins_points = plan.get("assets", {}).get("insert_points", []) or []
    zero_card = next((p for p in ins_points if float(p.get("target_in", 1e9)) == 0.0), None)
    opening_policy = plan.get("opening_card_policy", {}) or {}
    allow_opening = bool(opening_policy.get("allow_opening_card")) or \
        "允许片头" in str(opening_policy.get("rule", ""))

    # 从文案收集免责（Python 内部处理换行，绕开 shell 转义坑）
    if getattr(args, "disclaimer_from_script", ""):
        try:
            import run_pipeline as _rp
            _auto_dis = _rp.collect_disclaimer(project, plan, args.disclaimer_from_script)
            if _auto_dis.strip():
                args.disclaimer = _auto_dis
        except Exception as _exc:  # noqa: BLE001
            print(json.dumps({"warning": f"从文案收集免责失败：{_exc}"}, ensure_ascii=False),
                  file=sys.stderr)

    # PREBUILD_CHECK_V1：构建前一次性门禁，放在所有 gate 判断**之前**。
    # 能自动修的当场修掉（补动效配置、补五文件夹），要人处理的直接拒绝构建——
    # 避免「构建完才发现缺东西 → 补一次多一版」，乙医生批次就是这样留下 4 个工程。
    _pfails, _pfixes = prebuild_check(project, plan, args)
    if _pfails:
        return emit({"ok": False, "stage": "prebuild", "error": "构建前门禁未通过",
                     "fails": _pfails, "fixes": _pfixes,
                     "hint": "按 fails 逐条补齐后重跑；无人动过的草稿直接同名重建，不用加 -一改"}, 2)

    # 字幕质检：needs_review（逐字稿↔ASR 有同音/多字差异、时间靠插值）**放行**，
    # 只有真 FAIL 才拦。2026-12-03：一条 70s 片子 34 处插值就被判 needs_review →
    # 整条不出工程；用户要「先出工程，字幕人工再调」。与 build_insert_draft 的口径一致。
    _sq_status = str((sub_qc.get("alignment") or {}).get("status") or "").lower()
    _sq_pass = bool(sub_qc.get("pass")) or _sq_status in ("needs_review", "needsreview", "review")
    gates = {
        "字幕质检 pass": _sq_pass,
        "插入点质检 ok": bool(ins_qc.get("ok")),
        "切入规则 KEYWORD_CUT_V1": ins_qc.get("timing_rule") == "KEYWORD_CUT_V1",
        "构建计划 gate.ok": bool((bp.get("gate") or {}).get("ok")),
        "时间轴 timeline.ok": bool((bp.get("timeline") or {}).get("ok")),
        "插入段与计划一致": len(bp.get("segments", [])) == len(ins_points),
        "独立封面存在": bool(delivery.get("cover")) and Path(delivery["cover"]).is_file(),
        "工程缩略图存在": bool(delivery.get("draft_cover")) and Path(delivery["draft_cover"]).is_file(),
        "首页草稿根目录存在": drafts.is_dir(),
    }

    # 素材重复兜底：路径重复 + 内容重复（同一张图存多份）都拦，避免成片里同一画面反复出现
    _srcs = [str(p.get("source") or "") for p in ins_points if p.get("source")]
    _dup_path = len(_srcs) != len(set(_srcs))
    _dup_content = []
    _fp_seen = {}
    for _s in _srcs:
        _pp = Path(_s)
        if not _pp.is_absolute():
            _pp = project / _s
        if not _pp.is_file():
            continue
        _fp = content_fingerprint(_pp)
        if not _fp:
            continue
        if _fp in _fp_seen and _fp_seen[_fp] != _s:
            _dup_content.append(f"{_pp.name} 与 {Path(_fp_seen[_fp]).name}")
        else:
            _fp_seen.setdefault(_fp, _s)
    gates["插入素材不重复"] = not _dup_path and not _dup_content
    if _dup_path or _dup_content:
        gate_hints = []
        if _dup_path:
            gate_hints.append("同一个文件被插入多次")
        if _dup_content:
            gate_hints.append("内容相同的副本被当成不同素材：" + "；".join(_dup_content))
        gates["插入素材不重复-原因"] = False
        dup_note = "；".join(gate_hints)
    # 封面政策：默认「封面不放开头」，只有显式允许时才放行 0s 卡片
    if allow_opening:
        if zero_card is None:
            gates["片头卡授权"] = True
        else:
            _zl, _zt = rights_policy.resolve(zero_card.get("source"),
                                             zero_card.get("license_status"))
            gates["片头卡授权"] = _zl == "approved"
    else:
        gates["时间轴内无 0s 片头卡（封面不放开头）"] = zero_card is None
    if cfg:
        gates["动效配置版本 MOTION_STICKER_V1"] = cfg.get("version") == "MOTION_STICKER_V1"
        _st_all = cfg.get("stickers", [])
        _st_native = [x for x in _st_all if str(x.get("resource_id") or "").strip()]
        _st_local = [x for x in _st_all if not str(x.get("resource_id") or "").strip()]
        gates["贴纸文件齐全"] = all(Path(x["file"]).is_file() for x in _st_local if x.get("file"))
        gates["原生贴纸均带 resource_id"] = all(
            str(x["resource_id"]).strip() for x in _st_native)

    if getattr(args, "card_mode", False):
        # 卡片模式的产物结构和纯口播不同：没有字幕轨（文字在卡上）、
        # 不要求插入素材数量（画面就是卡片）、时间轴由走位单元给出。
        # 这组门禁是为「纯口播 + 每 30 秒若干张图」设计的，套过来只会误报。
        _relax = ("字幕质检 pass", "插入点质检 ok", "切入规则 KEYWORD_CUT_V1",
                  "构建计划 gate.ok", "时间轴 timeline.ok",
                  "独立封面存在", "工程缩略图存在")
        for _k in _relax:
            if _k in gates:
                gates[_k] = True
    _all_failed = [k for k, v in gates.items() if not v]
    _soft_on = not bool(getattr(args, "strict_gates", False))
    # gates 里有「插入素材不重复-原因」这种从属键，按前缀一起判，否则主键放行了从属键还在拦
    soft_failed = [k for k in _all_failed if _soft_on
                   and (k in SOFT_GATES or k.split("-原因")[0] in SOFT_GATES)]
    failed = [k for k in _all_failed if k not in soft_failed]
    soft_notes = [f"⚠ 门禁放宽（仅外围项）：{k} 未通过，已放行（不影响画面）"
                  for k in soft_failed]
    if soft_failed:
        soft_notes.append(f"  放行 {len(soft_failed)} 项 / 共 {len(gates)} 项，均不涉及画面；"
                          f"要全拦加 --strict-gates")
    if failed:
        payload = {"ok": False, "stage": "gate", "error": "门禁未通过，禁止构建工程",
                   "failed_gates": failed, "soft_failed": soft_failed, "gates": gates}
        if "插入素材不重复" in failed:
            payload["duplicate_detail"] = dup_note
            payload["hint"] = ("同一素材被插入多次。请重跑 select_inserts.py --scan 让内容指纹重新去重，"
                               "或换掉重复的那条；素材库里存了多份副本时，以第一份为准")
        return emit(payload, 2)
    # pre_notes 必须早于 prepare_rebuild 初始化：同名重建的分支要往里写一句提示。
    # v2.11 曾把它放在选曲之后（会 NameError），v2.104 实测同名重建直接
    # UnboundLocalError —— 也就是说「备份后同名重建」这条路一直是崩的，只是没人走到。
    pre_notes: list[str] = list(_pfixes) + soft_notes
    _action, _bak, _err = prepare_rebuild(target, bool(getattr(args, "keep_versions", False)))
    if _action == "refuse":
        return emit({"ok": False, "stage": "overwrite", "error": _err,
                     "hint": "换 --draft-name 生成新版本；或用默认行为（备份后同名重建）"}, 2)
    if _action == "rebuild":
        pre_notes.append(f"同名工程已备份到 {_bak}（已核对文件数），随后同名重建"
                         f"（草稿目录只留一个）。若剪映正开着这个工程，跑完请"
                         f"切走再切回或重启剪映，否则剪映退出时会用内存里的旧状态覆盖新稿。")

    final = float(delivery.get("final_duration") or 0)
    if final <= 0:
        return emit({"ok": False, "stage": "plan", "error": "任务单缺 delivery.final_duration"}, 2)
    full_us = int(round(final * SEC))
    main_video = Path(delivery.get("main_video") or "")
    voice_wav = pick_voice_wav(project, plan)
    cover_src = Path(delivery.get("cover") or "")
    draft_cover_src = Path(delivery.get("draft_cover") or "")
    srt = Path((delivery.get("subtitles") or [""])[0]) if delivery.get("subtitles") else \
        out / "字幕" / "字幕.srt"
    if not srt.is_file():
        srt = out / "字幕" / "字幕.srt"

    bgm_path, bgm_vol, fade_in, fade_out, bgm_name = None, 0.0, 0.0, 0.0, ""
    bgm_pieces: list[tuple[int, int, float, float]] = []
    bgm_license = None
    bgm_auto = False
    # pre_notes 已在 prepare_rebuild 之前初始化（同名重建要用），这里不再重复定义。
    if plan_zh:
        pre_notes.append(f"任务单里有 {plan_zh} 处繁体，已按 ZH_T2S_V1 转成简体后再写入工程"
                         f"（路径与 effect_id 不动）")
    bgm_conf = (plan.get("audio", {}) or {}).get("bgm", {}) or {}
    bgm_loop = bool(bgm_conf.get("loop"))
    if not args.no_bgm and bgm_conf.get("confirmed"):
        lib = str(bgm_conf.get("library") or "").replace("//", "/")
        if lib:
            cand = Path(lib) / bgm_conf["confirmed"]
            if cand.is_file():
                bgm_path = cand
                bgm_vol = float(bgm_conf.get("volume_percent", 12)) / 100.0
                fade_in = float(bgm_conf.get("fade_in_seconds", 1.0))
                fade_out = float(bgm_conf.get("fade_out_seconds", 1.5))
                bgm_name = bgm_conf["confirmed"]

    # 任务单给了风格词（pick / query）→ 按「剪映曲库 → 线上补采 → 本地曲库」挑。
    # 顺序由 `audio.bgm.source` 决定，**v2.14 起默认剪映优先**（v2.12 是本地优先）：
    #   "jianying"（缺省/留空）→ 剪映曲库 → 线上 → 本地
    #   "online"              → 线上 → 剪映曲库 → 本地
    #   "local"               → 只用本地文件（不联网、不碰剪映曲库）
    # 为什么这么排（用户 2026-11-13 定）：剪映曲库是成片里最贴风格的一批（1216 首、会员可用），
    # 本地曲库是人工攒的兜底、文件名匹配粗糙，线上补采夹在中间按风格词精确检索。
    # `--no-provision` / 离线时 online 会被 plan_bgm_order 摘掉，不会白等超时。
    bgm_from = "confirmed" if bgm_path else ""
    if not args.no_bgm and bgm_path is None:
        _order = plan_bgm_order(bgm_conf.get("source"),
                                allow_online=not args.no_provision)
        _hit, _via = None, ""
        for _from in _order:
            if _from == "jianying":
                # 2026-11-24：原来这里是 `not args.no_provision`，而 run_pipeline 硬传了
                # --no-provision，结果是「曲库里 1216 首、本地缓存 0 个文件、又不许下载」
                # → 三档全空 → BGM 轨静默消失。曲库下载走剪映 CDN，属于本地取用，
                # 不是第三方补采，所以改用独立开关。
                _hit = resolve_bgm_from_jianying(
                    bgm_conf, allow_download=not getattr(args, "no_bgm_download", False))
            elif _from == "online":
                _hit = resolve_bgm_online(bgm_conf, timeout=args.provision_timeout)
            elif _from == "local":
                _hit = resolve_bgm_pick(bgm_conf) or resolve_bgm_cache(float(final or 0))
            else:
                _hit = resolve_bgm_pick(bgm_conf)
            if _hit:
                _via = _from
                break
        if _hit:
            bgm_path = _hit["path"]
            bgm_vol = float(bgm_conf.get("volume_percent", 12)) / 100.0
            fade_in = float(bgm_conf.get("fade_in_seconds", 1.0))
            fade_out = float(bgm_conf.get("fade_out_seconds", 1.5))
            bgm_name = _hit.get("name") or _hit["file"]
            # 曲库曲目的 19 位 id：有它就能只写 resource_id、不写 path（云端引用）
            bgm_resource_id = str(_hit.get("resource_id") or "")
            bgm_license = _hit.get("license")
            bgm_from = _via
            if _via == "jianying":
                pre_notes.append(f"BGM 取自剪映曲库：「{bgm_name}」"
                                 f"（{'已下载并转 mp3' if _hit.get('downloaded') else '本地已有文件'}）")
            elif _via == "online":
                bgm_auto = True
                pre_notes.append(f"BGM 剪映曲库无命中，已按「{_hit.get('query')}」联网补采："
                                 f"{bgm_name}（{_hit.get('provision_source')}；"
                                 f"来源见同名 .license.json）")
            else:
                pre_notes.append(f"BGM 取自本地曲库：{bgm_name}")
            # 只有明确 False 才告警；剪映曲库是平台授权，licence 状态记 None（未知/不适用）
            if _hit.get("commercial_ok") is False:
                pre_notes.append(f"⚠ BGM「{_hit['name']}」许可不明（{_hit['license']}），"
                                 f"依 ONLINE_ASSETS_V1 禁止商用，仅可内部试听")
        else:
            pre_notes.append("BGM 未命中（按 " + " → ".join(_order) +
                             " 三档都为空），本片不建 BGM 轨")

    if bgm_path is not None:
        # 剪映曲库 resolver 返回的是 str（不是 Path），直接 .with_suffix 会抛
        # AttributeError（实测丙医生批次 B03：任务单不点名 confirmed 时必崩）
        bgm_path = Path(bgm_path)
        # 许可自证：旁边有 .license.json 就读；unknown / 无 sidecar 只提示，不阻断
        side = bgm_path.with_suffix(".license.json")
        for cand_side in (side, bgm_path.with_suffix(bgm_path.suffix + ".license.json")):
            if cand_side.is_file():
                try:
                    bgm_license = json.loads(cand_side.read_text(encoding="utf-8"))
                    break
                except (OSError, ValueError):
                    bgm_license = None

    events = parse_srt(srt) if srt.is_file() else []
    if not srt.is_file():
        return emit({"ok": False, "stage": "srt", "error": f"缺字幕 SRT：{srt}"}, 2)

    missing = [str(p) for p in (main_video, voice_wav, cover_src, draft_cover_src) if not p or not p.is_file()]
    if missing:
        return emit({"ok": False, "stage": "inputs", "error": "必需素材缺失", "missing": missing}, 2)
    if not events:
        return emit({"ok": False, "stage": "srt", "error": "SRT 未解析出字幕"}, 2)
    if events[-1][1] / SEC > final + 0.10:
        return emit({"ok": False, "stage": "timeline", "error": "字幕末句超出最终时长"}, 2)

    # 卡片模式的两个清单要在顶标题推导之前就有值：下面会用 _card_texts 判断
    # 「要不要跳过顶标题」，晚了会 NameError（实测 2026-11-26 自测 39 因此崩掉）。
    _card_texts, _doctor = [], []

    _tt_explicit = (args.top_title
                    or (plan.get("top_title") or {}).get("text")
                    or "")
    # 没有显式文案就**从文案总结**；总结不出来宁可不建，也不放占位废话
    # 卡片模式的 SRT 是占位（只为过入场检查），从它总结出来的顶标题就是废话
    # （实测得到「卡片模式测试」，直接压在画面上）。卡片模式不建顶标题轨。
    _cm = bool(getattr(args, "card_mode", False)) or bool(_card_texts)
    top_title = "" if _cm else (_tt_explicit or derive_top_title(events) or "")
    # 注意：这里还在 main 前段，notes 尚未初始化，不能记 notes；
    # 提炼结果会写进构建报告的 top_title 字段，不需要额外日志。
    disclaimer = args.disclaimer or plan.get("disclaimer", {}).get("text") or DEFAULT_DISCLAIMER

    try:
        import pyJianYingDraft as jy
    except ImportError as exc:
        return emit({"ok": False, "error": "缺少 pyJianYingDraft", "detail": str(exc),
                     "hint": "pip install pyJianYingDraft"}, 2)

    folder = jy.DraftFolder(str(drafts))
    script = folder.create_draft(name, args.width, args.height, fps=args.fps,
                                 allow_replace=False)
    notes = list(pre_notes)

    # 0) 滤镜：全片一层的调色底子，取自剪映滤镜库（只写 effect_id，剪映自己渲染）。
    #    必须是 TrackType.filter 且「第一个创建」——剪映 UI 同组内按创建顺序排，
    #    所以滤镜轨会显示在所有轨之上（用户 2026-11-12 反馈：滤镜应在最前）。
    #    v2.24 起**默认不建**：同事反馈原生滤镜推色太重、整片发脏。要开必须写
    #    `filter_enabled: true`，光写 filter{...} 不算。
    flt_conf = (cfg.get("filter") if cfg else None) or {}
    flt_name = str(flt_conf.get("type") or FILTER_TYPE_NAME)
    flt_int = float(flt_conf.get("intensity") if flt_conf.get("intensity") is not None
                    else FILTER_INTENSITY)
    flt_meta = getattr(jy.FilterType, flt_name, None)
    filter_json = None
    if not filter_allowed(cfg, plan):
        if flt_conf:
            notes.append("滤镜轨未建：配了滤镜但没开 filter_enabled"
                         "（v2.24 起默认关闭；需要调色时在剪辑任务单写 \"filter_enabled\": true，"
                         "强度建议 ≤30）")
    elif flt_meta is None:
        notes.append(f"⚠ 滤镜「{flt_name}」不在剪映滤镜库，已跳过滤镜轨（可用名见 "
                     f"pyJianYingDraft.metadata.FilterType）")
    else:
        script.append_track(jy.TrackSpec(jy.TrackType.filter, name="滤镜"))
        # 必须用 add_filter：它会把 Filter 素材注册进 materials（导出为 effects），
        # 手写 FilterSegment + add_segment 不会注册，material_id 会悬空。
        script.add_filter(flt_meta, jy.Timerange(0, full_us),
                          track_name="滤镜", intensity=max(0.0, min(100.0, flt_int)))
        filter_json = {"name": flt_name, "type": "filter",
                       "intensity": max(0.0, min(100.0, flt_int))}
        notes.append(f"滤镜轨 1 段全片：「{flt_name}」强度 {flt_int:.0f}/100"
                     f"（剪映原生滤镜，只写 effect_id 由剪映渲染；整轨可删可换，不烧画面）")

    # 0.5) 特效轨：剪映原生视频特效（走 add_effect，素材进 materials.video_effects）。
    #      只认静态表里有短 effect_id 的名字；面板独有的特效只有 resource_id，写不进工程。
    fx_conf = ((cfg.get("effects") if cfg else None)
               or (plan.get("effects") if plan else None) or [])
    # v2.15：特效轨**默认不建**。医疗科普里叠发光/光晕，观众注意力会跑到特效上，
    # 一眼就"假"。要开必须显式写 effects_enabled=true，光写 effects[] 不算。
    if fx_conf and not effects_allowed(cfg, plan):
        notes.append(f"特效轨未建：配了 {len(fx_conf)} 条特效但没开 effects_enabled"
                     f"（v2.15 起默认关闭；需要时在动效配置写 \"effects_enabled\": true）")
        fx_conf = []
    fx_ref = None
    fx_added, fx_skipped = [], []
    for fx in fx_conf:
        if isinstance(fx, str):
            fx = {"name": fx}
        fx_name = str(fx.get("name") or "").strip()
        meta = getattr(jy.VideoSceneEffectType, fx_name, None) or \
            getattr(jy.VideoCharacterEffectType, fx_name, None)
        if meta is None:
            fx_skipped.append(fx_name)
            continue
        st = int(round(float(fx.get("start") or 0) * SEC))
        du = int(round(float(fx.get("duration") or 2.0) * SEC))
        st = max(0, min(st, full_us - 1))
        du = max(1, min(du, full_us - st))
        if fx_ref is None:
            fx_ref = script.append_track(jy.TrackSpec(jy.TrackType.effect, name="特效"))
        try:
            script.add_effect(meta, jy.Timerange(st, du), track_name="特效",
                              params=fx.get("params"))
        except (ValueError, TypeError) as exc:  # noqa: BLE001
            fx_skipped.append(f"{fx_name}({exc})")
            continue
        fx_added.append({"name": fx_name, "start": st / SEC, "duration": du / SEC})
    if fx_added:
        notes.append("特效轨 " + "、".join(f"{x['name']}({x['start']:.2f}s/{x['duration']:.1f}s)"
                                          for x in fx_added)
                     + "（剪映原生视频特效，只写 effect_id+md5 由剪映渲染；整轨可删）")
    if fx_skipped:
        notes.append("⚠ 特效未写入（静态表里没有短 effect_id）：" + "、".join(fx_skipped)
                     + "；面板缓存只给 resource_id，需先补齐静态表")

    # 1) 视频分镜：主视频静音，原声走独立音轨；可选全片极缓推近
    #    --split N 会把主视频等分成 N 段（源时间连续），用来给切点挂转场：
    #    剪映的转场不是独立轨，而是挂在「后一段」video segment 的
    #    extra_material_refs 上，且两段必须严格首尾相接，否则剪映不显示。
    #
    #    --trim-map 走另一套（TRIM_IN_DRAFT_V1）：主视频是**原片**，
    #    按 apply_trim 的 keep 区间拆成 N 段，每段 source 指原片、target 相接。
    #    剪掉的气口由工程表达，不重编码、不损失画质，切点还能在剪映里拖动。
    # 自动发现分段表：`apply_trim.py --apply` 的产物固定落在 输出/气口与重复/时间映射.json。
    # 2026-11-25 实测踩到的坑：那份映射明明在（keep 段已正确排除气口），
    # 但任务单 trim 是 null、命令行也没传 --trim-map，于是工程按原片整段建 ——
    # 表现就是「气口只被分开、没有真的剪掉，还留在主视频轨上」。
    # 文件在那儿就该用上，不依赖谁记得传参数或补任务单字段。
    _tm_path = str(getattr(args, "trim_map", "") or "")
    if not _tm_path:
        _auto_tm = out / "气口与重复" / "时间映射.json"
        if _auto_tm.is_file():
            _tm_path = str(_auto_tm)
            notes.append(f"自动使用气口分段表：{_auto_tm.name}"
                         "（主视频按保留区间切段，气口不入轨）")
    trim_segs = load_trim_map(_tm_path)
    if getattr(args, "trim_map", "") and not trim_segs:
        # 明确给了分段表却读不出东西：报错，不要静默按整段建。
        # 静默的后果是「任务单写着剪了气口、工程里其实一刀没切」，事后极难发现。
        return emit({"ok": False, "stage": "trim_map",
                     "error": f"--trim-map 读不到有效分段：{args.trim_map}"}, 2)
    # ---- 字幕卡：在每段主视频**之前**插 N 秒卡片，时间轴整体后移 ----
    # 用户 2026-11-26 的形式：「字幕卡（1.化妆、染发）→ 医生入画说『可以』→ 卡片2 → …」
    # 卡片不叠在医生脸上，而是各占一段；主轨每段的目标起点因此要向后让位。
    _cards, _card_us = [], int(round(float(getattr(args, "card_seconds", 2.0) or 2.0) * SEC))
    if getattr(args, "card_texts", ""):
        _cr = str(args.card_texts).strip()
        try:
            _obj = (json.loads(Path(_cr).read_text(encoding="utf-8"))
                    if Path(_cr).is_file() else json.loads(_cr))
            _lst = _obj if isinstance(_obj, list) else (_obj.get("cards") or [])
            _card_texts = [{"title": str(c.get("title") or ""),
                            "detail": str(c.get("detail") or "")}
                           for c in _lst if isinstance(c, dict)]
            # 医生台词（花字）：plan_cards 已经按走位单元配好时间
            if isinstance(_obj, dict):
                _doctor = [{"text": str(c.get("text") or ""),
                            "start": float(c.get("start") or 0),
                            "duration": float(c.get("duration") or 0)}
                           for c in (_obj.get("doctor_cards") or [])
                           if isinstance(c, dict)]
        except (OSError, ValueError) as exc:
            notes.append(f"⚠ --card-texts 解析失败（{type(exc).__name__}），本次不插卡片")
        if _card_texts and trim_segs:
            # 卡片**和医生段同时出现**，不单独占时间、不后移时间轴。
            # 用户 2026-11-26 的截图明确：「这样才是对的」——卡片是叠在口播画面上的一层字，
            # 不是「卡片 2 秒 → 医生 4 秒」的交替。之前做成交替，卡片时段画面是空的，
            # 看起来像声画错位。
            notes.append(f"字幕卡 {len(_card_texts)} 张（原生文字轨，与对应口播段同时显示，"
                         f"不占独立时长）")
        elif _card_texts:
            notes.append("⚠ 给了 --card-texts 但没有主轨分段，卡片暂不加")
    if getattr(args, "cards", ""):
        _raw = str(args.cards).strip()
        try:
            if _raw.startswith(("[", "{")):
                _obj = (json.loads(Path(_raw).read_text(encoding="utf-8"))
                        if Path(_raw).is_file() else json.loads(_raw))
                _lst = _obj if isinstance(_obj, list) else (_obj.get("cards") or [])
                _cards = [str(c.get("file") if isinstance(c, dict) else c) for c in _lst]
            else:
                _cards = [x.strip() for x in _raw.split(",") if x.strip()]
        except (OSError, ValueError) as exc:
            notes.append(f"⚠ --cards 解析失败（{type(exc).__name__}），本次不插卡片")
            _cards = []
        _cards = [c for c in _cards if c and Path(c).is_file()]
        if _cards and trim_segs:
            _shift, _new = 0, []
            for _i, (_si, _du, _ti) in enumerate(trim_segs):
                if _i < len(_cards):
                    _shift += _card_us
                _new.append((_si, _du, _ti + _shift))
            trim_segs = _new
            notes.append(f"字幕卡 {len(_cards)} 张（每张 {_card_us / SEC:.1f}s）插在主轨每段之前，"
                         f"时间轴整体后移 {_shift / SEC:.1f}s")
        elif _cards:
            notes.append("⚠ 给了 --cards 但没有主轨分段（trim_segs 为空），卡片暂不加")

    vdur = ffprobe_video_duration(main_video)
    # 卡片模式的成片长度 = 各段口播之和（卡片不占独立时长）。
    # 任务单里的 final_duration 是旧值（含卡片时段），直接用会让 BGM/免责
    # 拖到视频结束之后多出一截——实测 29.6 vs 19.6，用户 2026-11-26 反馈「后面多出 BGM 和字幕条」。
    if trim_segs and (getattr(args, "card_mode", False) or _card_texts):
        _real = max(_ti + _du for _si, _du, _ti in trim_segs) / SEC
        if abs(_real - final) > 0.1:
            final = round(_real, 3)
            full_us = int(round(final * SEC))
            notes.append(f"卡片模式：成片长度按分段表修正为 {final:.2f}s（任务单原值含卡片时段）")
    main_us = full_us
    if trim_segs:
        # 目标轴总长以 keep 累加为准：它才是「剪完之后的成片有多长」
        main_us = max(t for _, _, t in trim_segs) + trim_segs[-1][1]
        span = max(si + du for si, du, _ in trim_segs)
        if vdur and span > vdur * SEC + 500_000:
            notes.append(f"⚠ 保留区间到 {span / SEC:.2f}s，超出原片视频流 {vdur}s，"
                         f"末段可能被剪映判越界；核对时间映射.json")
    elif vdur and 0 < vdur < final:
        main_us = int(round(max(0.0, vdur - 0.002) * SEC))
        notes.append(f"主视频按视频流 {vdur}s 夹紧（声明 {final}s，音频尾巴 "
                     f"{round(final - vdur, 3)}s 不入画面轨）")
    main_ref = script.append_track(jy.TrackSpec(jy.TrackType.video, name="视频分镜"))
    # 切点/转场：优先命令行，其次任务单；任务单没开就保持 1 段不切
    if trim_segs:
        # keep 段本身就是「该切的地方」，再挂转场等于给气口加特效，不合理
        tr_names, tr_from_cli, tr_dur, auto_cut = [], False, 0.0, False
        subtitle_cuts, cut_source, cut_us = [], "trim_map", []
    else:
        tr = plan_transition(plan, main_us, out, cli_names=args.transition,
                             cli_duration=args.transition_duration,
                             cli_split_at=args.split_at,
                             no_auto_cut=getattr(args, "no_auto_cut", False))
        if tr.get("error"):
            return emit({"ok": False, "stage": "split_at", "error": tr["error"]}, 2)
        tr_names = tr["names"]
        tr_from_cli = tr["from_cli"]
        tr_dur = tr["duration"]
        auto_cut = tr["auto_cut"]
        subtitle_cuts = tr["subtitle_cuts"]
        cut_source = tr["cut_source"]
        cut_us = tr["cuts_us"]
    if tr_names and not cut_us:
        notes.append("⚠ 要转场但取不到切点（字幕缺失或句子过长/过短），已退回不切；"
                     "可手工给 transition.split_at")
    n_split = max(1, min(len(cut_us) + 1 if cut_us else int(getattr(args, "split", 1) or 1), 60))
    if cut_us:
        bounds = [0] + sorted(set(cut_us)) + [main_us]
    else:
        step = main_us // n_split
        bounds = [i * step for i in range(n_split)] + [main_us]
    n_split = len(bounds) - 1

    main_mat = jy.VideoMaterial(str(main_video), material_name=main_video.name)
    mv = cfg.get("main_video_motion") if cfg else None
    # start == end 视为「不推」：**一个关键帧都不加**。
    # 2026-11-24：加两个同值关键帧虽然画面不变，却让段进入「有关键帧」状态，
    # 与 clip.scale 形成两套缩放（剪映以哪套为准不可控）——这正是图片尺寸失控的同源问题。
    if mv and abs(float(mv.get("start_scale") or 1.0)
                  - float(mv.get("end_scale") or 1.0)) < 1e-6:
        mv = None
    msegs = []
    if trim_segs:
        # 每段：源 = 原片保留区间，目标 = 重排后的连续位置
        for i, (si, du, ti) in enumerate(trim_segs):
            du = min(du, main_us - ti)
            if du <= 0:
                continue
            seg = jy.VideoSegment(main_mat, jy.Timerange(ti, du),
                                  source_timerange=jy.Timerange(si, du), volume=0.0)
            if mv and i == 0:
                seg.add_keyframe(jy.KeyframeProperty.uniform_scale, "0s", float(mv["start_scale"]))
            if mv and i == len(trim_segs) - 1:
                seg.add_keyframe(jy.KeyframeProperty.uniform_scale,
                                 f"{du / SEC:.3f}s", float(mv["end_scale"]))
            script.add_segment(seg, main_ref)
            msegs.append(seg)
    else:
        for i in range(n_split):
            st = bounds[i]
            du = bounds[i + 1] - st
            if du <= 0:
                continue
            seg = jy.VideoSegment(main_mat, jy.Timerange(st, du),
                                  source_timerange=jy.Timerange(st, du), volume=0.0)
            if mv and i == 0:
                seg.add_keyframe(jy.KeyframeProperty.uniform_scale, "0s", float(mv["start_scale"]))
            if mv and i == n_split - 1:
                seg.add_keyframe(jy.KeyframeProperty.uniform_scale,
                                 f"{du / SEC:.3f}s", float(mv["end_scale"]))
            script.add_segment(seg, main_ref)
            msegs.append(seg)
    _src_label = {"cli": "--split-at", "plan": "任务单 split_at",
                  "subtitle": "字幕句末自动"}.get(cut_source, cut_source)
    if trim_segs:
        notes.append(f"视频分镜 {len(msegs)} 段 / {main_us / SEC:.3f}s（原片内切段，不重编码；"
                     f"剪掉 {len(trim_segs) - 1} 处气口，切点可在剪映里拖动）"
                     + (f"；全片缓推 {mv['start_scale']}→{mv['end_scale']}" if mv else ""))
    else:
        notes.append(f"视频分镜 {len(msegs)} 段 / {main_us / SEC:.3f}s（画面静音，原声独立成轨）"
                     + (f"；全片缓推 {mv['start_scale']}→{mv['end_scale']}" if mv else "")
                     + (f"；切点 {', '.join(f'{v / SEC:g}s' for v in sorted(set(cut_us)))}"
                        f"（来源 {_src_label}，共 {len(msegs)} 段）" if cut_us
                        else (f"；按 --split {n_split} 等分，供切点挂转场" if len(msegs) > 1 else "")))

    # 2) 插入素材：全部静音、独立轨、按构建计划的词边界时间轴
    ins_ref = script.append_track(jy.TrackSpec(jy.TrackType.video, name="插入素材"))
    skipped_media: list = []
    _kb_done = 0
    # 卡片模式下任务单里没有插入素材段（画面由字幕卡承担），bp 可能没有 segments 键。
    # 用 .get 兜住，否则 KeyError 直接把工程构建打断。
    for s in (bp.get("segments") or []):
        src = Path(s["source"])
        if not src.is_file():
            return emit({"ok": False, "stage": "insert", "error": f"插入素材不存在：{src}"}, 2)
        t_start, t_dur = s["target_timerange_us"]
        kwargs = {"volume": 0.0}
        if s.get("source_timerange_us"):
            si, sd = s["source_timerange_us"]
            kwargs["source_timerange"] = jy.Timerange(si, sd)
        # 布局：构建计划的 window 布局已按「脸框 / 顶标题带 / 字幕带 / 免责带」禁区算好位置与尺寸，
        # 这里必须照着摆。只认 fit_scale 会让小窗退化成 scale=1 整屏铺满，正好盖住医生的脸。
        cs = insert_clip_settings(s)
        if cs is not None:
            kwargs["clip_settings"] = cs
        _mat, src = _video_material(src)
        if _mat is None:
            # 单张坏图不该拖垮整条十轨：跳过并记名，交付说明里能看到少了哪张
            notes.append(f"跳过插入素材（剪映读不出尺寸且无法转 PNG）：{src.name}")
            skipped_media.append(str(src))
            continue
        iseg = jy.VideoSegment(_mat, jy.Timerange(t_start, t_dur), **kwargs)
        # 入场：默认「渐显」，和出场「渐隐」统一成淡入淡出（2026-11-23 用户确认）。
        # 项目没有动效配置文件时也要有——否则图片是硬切出现，跟淡出对不上。
        ia = cfg.get("insert_animation") if cfg else None
        if ia is None:
            ia = {"type": "渐显", "duration": "0.1s"}
        if ia:
            try:
                iseg.add_animation(getattr(jy.IntroType, ia["type"]), ia["duration"])
            except (AttributeError, KeyError, TypeError) as exc:
                notes.append(f"插入素材入场动画「{ia.get('type')}」不可用，已跳过：{exc}")

        # INSERT_MOTION_V1：图片微动效（2026-11-23 用户要求）
        # 静态图看着"死"，加**出场淡出 + 缓慢推拉关键帧**就有微视频的呼吸感，
        # 效果等价于在剪映里手动给图片挂「缩放」关键帧。
        # 关键：关键帧值必须乘上小窗自己的 scale——uniform_scale 是**绝对倍数**
        # （主视频缓推 1.0→1.05 就是全屏），直接写 1.0 会把小窗弹成全屏、正好盖住医生的脸。
        im = (cfg.get("insert_motion") if cfg else None) or {}
        _im_photo = str(s.get("material_type") or "") == "photo"
        if bool(im.get("enabled", True)) and (_im_photo or not im.get("photo_only", True)):
            _io = im.get("outro")
            if _io:
                try:
                    iseg.add_animation(getattr(jy.OutroType, _io),
                                       str(im.get("outro_duration") or "0.1s"))
                except (AttributeError, KeyError, TypeError) as exc:
                    notes.append(f"插入素材出场动画「{_io}」不可用，已跳过：{exc}")
            # 推拉关键帧默认关（ratio=0）。2026-11-24 实测：加了 uniform_scale 关键帧的段
            # 会与 clip.scale 形成两套缩放，剪映以哪套为准不可控 → 图片尺寸失控。
            # 只在显式配置 ratio>0 时才加，且必须先在小窗上验证。
            _ratio = float(im.get("ken_burns_ratio") or 0.0)
            if _ratio > 0 and cs is not None:
                _sx = float(getattr(cs, "scale_x", 0) or 0)
                _sy = float(getattr(cs, "scale_y", 0) or 0)
                # 只对等比缩放的小窗挂关键帧：xy 不等比时放大 4% 会拉伸画面
                if _sx > 0 and abs(_sx - _sy) < 1e-4:
                    iseg.add_keyframe(jy.KeyframeProperty.uniform_scale, "0s", round(_sx, 4))
                    iseg.add_keyframe(jy.KeyframeProperty.uniform_scale,
                                      f"{t_dur / SEC:.3f}s", round(_sx * (1 + _ratio), 4))
                    _kb_done += 1
                elif _ratio > 0:
                    notes.append("插入素材有一段的 x/y 缩放不等比，跳过推拉关键帧（避免拉伸）")
        script.add_segment(iseg, ins_ref)
    _im_cfg = (cfg.get("insert_motion") if cfg else None) or {}
    _im_bits = []
    if _kb_done:
        _im_bits.append(f"缓推关键帧 {_kb_done} 段"
                        f"（+{float(_im_cfg.get('ken_burns_ratio') or 0) * 100:.0f}%）")
    if _im_cfg.get("outro"):
        _im_bits.append(f"出场淡出 {_im_cfg.get('outro')}")
    notes.append(f"插入素材 {len(bp.get('segments') or [])} 段（volume=0；KEYWORD_CUT_V1 词边界）"
                 + ("；图片微动效：" + "、".join(_im_bits) if _im_bits else ""))

    # 3) 原声独立轨
    voice_ref = script.append_track(jy.TrackSpec(jy.TrackType.audio, name="原声"))
    # 原声素材可能比成片短一点点：从 mp4 抽音频时，音频流常比视频短 0.01–0.05s
    # （实测 60460000 vs 60480000 us）。硬按成片时长截会抛
    # 「截取的素材时间范围超出了素材时长」，所以取两者较小值，尾部最多差 20ms 听不出来。
    _vmat = jy.AudioMaterial(str(voice_wav), material_name=voice_wav.name)
    _vsrc = min(full_us, int(_vmat.duration))
    if trim_segs:
        # 原声必须跟画面用**同一组保留区间**：否则画面剪掉了气口、声音还在，
        # 删掉的话会被「听回去」，而且从第一个切点起全线错位。
        _amat = int(_vmat.duration or 0)
        for si, du, ti in trim_segs:
            du = min(du, main_us - ti)
            if _amat:
                du = min(du, max(0, _amat - si))
            if du <= 0:
                continue
            script.add_segment(
                jy.AudioSegment(_vmat, jy.Timerange(ti, du),
                                source_timerange=jy.Timerange(si, du), volume=VOICE_GAIN),
                voice_ref)
        notes.append(f"原声独立轨 {len(trim_segs)} 段 / {main_us / SEC:.3f}s"
                     f"（与画面同一切点，PCM WAV）")
    else:
        script.add_segment(
            jy.AudioSegment(_vmat, jy.Timerange(0, full_us),
                            source_timerange=jy.Timerange(0, _vsrc), volume=1.0),
            voice_ref)
        notes.append(f"原声独立轨 1 段 / {final}s（PCM WAV，避免压在画面轨里）")

    # 4) BGM 独立轨（公司基线 6%-19%，淡入淡出）
    if bgm_path:
        bgm_ref = script.append_track(jy.TrackSpec(jy.TrackType.audio, name="BGM"))
        # material_name 决定剪映轨道上显示什么，尽量用曲名而不是文件名
        # BGM 也必须落进批次：原来直接写技能库/本机 BGM 目录的绝对路径，
        # 同事机器上没有那个目录 → BGM 轨静默变空
        _bgm_local = _localize_file(Path(bgm_path), "BGM")
        bgm_path = _bgm_local
        bgm_mat = jy.AudioMaterial(str(bgm_path), material_name=(bgm_name or bgm_path.name))
        mat_us = int(getattr(bgm_mat, "duration", 0) or 0) or full_us
        # 素材比成片短时不能拿整片时长当截取范围（库会抛 ValueError）。
        # 分段规则见 plan_bgm_pieces()：loop=true 循环铺满，否则截断并告警。
        seam = 0.06
        pieces = plan_bgm_pieces(mat_us, full_us, bgm_loop, fade_in, fade_out, seam)
        bgm_pieces = pieces
        if mat_us < full_us and not bgm_loop:
            notes.append(f"⚠ BGM《{bgm_name}》只有 {mat_us / SEC:.1f}s，短于成片 {final}s："
                         f"只铺前 {mat_us / SEC:.1f}s，其后静音；要铺满请在任务单设 "
                         f"audio.bgm.loop=true")
        for _t0, _dur, _fin, _fout in pieces:
            _seg = jy.AudioSegment(bgm_mat, jy.Timerange(_t0, _dur),
                                   source_timerange=jy.Timerange(0, _dur), volume=bgm_vol)
            if _fin > 0 or _fout > 0:
                _seg.add_fade(f"{_fin}s", f"{_fout}s")
            script.add_segment(_seg, bgm_ref)
        if len(pieces) > 1:
            notes.append(f"BGM 循环铺满：素材 {mat_us / SEC:.1f}s × {len(pieces)} 段 → {final}s"
                         f"（接缝 {seam}s 微淡）")
        notes.append(f"BGM 独立轨 {len(pieces)} 段：{bgm_name} / 音量 {bgm_vol:.0%} / "
                     f"淡入 {fade_in}s 淡出 {fade_out}s")
        if bgm_license is None:
            notes.append("⚠ BGM 缺来源 sidecar：建议用 provision_assets.py 重新补采，"
                         "来源会随文件一起落盘，日后可追溯可替换")
        else:
            grade = str(bgm_license.get("license_grade") or "unknown")
            trace = bool(bgm_license.get("download_url") or bgm_license.get("source_page"))
            notes.append(f"BGM 来源：{bgm_license.get('source_label') or bgm_license.get('source') or '未知'}"
                         f"｜许可：{bgm_license.get('license') or '未标注'}（{grade}）"
                         f"｜{'来源可追溯' if trace else '⚠ 来源缺失'}")
            if grade in ("unknown", "noncommercial"):
                notes.append("  提示：该曲许可未明确，正式商用前建议复核或换曲（当前不阻断构建）")
    else:
        notes.append("BGM 轨未建（任务单无 confirmed BGM 或 --no-bgm）；交付前必须补")

    # 4b) 转场音效轨：「嗖」/「叮」只做转场点缀，排在所有轨最末，绝不压口播
    sfx_conf = (plan.get("audio", {}) or {}).get("sfx") or {}
    sfx_placed = 0
    if not args.no_sfx and isinstance(sfx_conf, dict):
        raw_items = [it for it in (sfx_conf.get("items") or [])
                     if str(it.get("file") or "") and Path(str(it["file"])).is_file()]
        # 插入素材切点：耳朵听到「嗖」时画面刚好切走
        cuts = [seg["target_timerange_us"][0] / SEC
                for seg in (bp.get("segments") or [])
                if seg.get("target_timerange_us")]
        # 任务单写了要音效但一条都没有 → 自动补采后回填
        # --no-provision 只该关掉「联网补采」，不该连带关掉本地音效布点：
        # 本地库有文件时布点是纯本地计算，断网也该照常建轨（v2.15 修）。
        # auto 缺省按 true 处理（2026-11-23）：模板里 audio.sfx 一直没有 auto 字段，
        # 于是补采永不触发、音效轨永不出现——同事报的「一直不出现」就是这个。
        if not raw_items and sfx_conf.get("auto", True):
            try:
                import provision_assets as _pa
                _q = str(sfx_conf.get("query") or "转场")
                # 切点多就多备几条，别拿同一条循环铺满全片
                _want = min(max(2, len(cuts)), 5)
                _r = _pa.ensure("sfx", _q, _want, timeout=args.provision_timeout,
                                offline=args.no_provision)
                if _r.get("ok") and _r.get("files"):
                    if cuts:
                        files = _r["files"]
                        # 单条音效全片最多用 2 次：第 3 次出现就会明显「同一声一直在响」
                        per_file, auto = {}, []
                        for c in cuts:
                            f = next((x for x in files if per_file.get(x, 0) < 2), None)
                            if f is None:
                                break
                            per_file[f] = per_file.get(f, 0) + 1
                            auto.append({"file": f,
                                         "t": round(max(0.0, c - 0.1), 3),
                                         "duration": float(sfx_conf.get("duration") or 0.6),
                                         "name": Path(f).stem,
                                         "anchor": f"第{len(auto) + 1}个插入切点前 0.1s"})
                        sfx_conf = dict(sfx_conf)
                        sfx_conf["items"] = auto
                        raw_items = [it for it in auto if Path(it["file"]).is_file()]
                        skipped = len(cuts) - len(auto)
                        notes.append(f"音效本地无匹配，已按「{_q}」补采 {len(files)} 条，挂在 "
                                     f"{len(auto)} 个切点前 0.1s（单条最多复用 2 次；{_r.get('source')}）")
                        if skipped > 0:
                            notes.append(f"另有 {skipped} 个切点未挂音效：素材条数不够，"
                                         f"宁缺勿滥不重复铺同一声；需要更密就加大 --want 或换关键词")
                    else:
                        notes.append(f"音效已补采（{_q}）但本片无插入切点可挂，未建音效轨")
            except Exception as exc:  # noqa: BLE001
                notes.append(f"音效自动补采异常：{type(exc).__name__}: {exc}")

        # 兜底（SFX_FROM_LIB_V1）：补采没有结果（离线 / 无网 / 本地库空）时，用随包音效库
        # 的 resource_id 造轨。静音占位只为建段，保存后由 inject_cloud_sfx 改写，
        # 剪映打开时自己下载——同事机器上不需要任何音效素材，轨也不会空。
        if not raw_items and cuts:
            raw_items = sfx_from_library(project, cuts, want=min(max(2, len(cuts)), 5))
            if raw_items:
                notes.append(f"音效改用随包音效库占位 {len(raw_items)} 条"
                             f"（{'、'.join(x['name'] for x in raw_items[:3])}"
                             f"{'…' if len(raw_items) > 3 else ''}）：剪映按 resource_id 下载，"
                             f"不依赖本机音效素材")

        if raw_items:
            sfx_ref = script.append_track(jy.TrackSpec(jy.TrackType.audio, name="转场音效"))
            base_vol = float(sfx_conf.get("volume_percent", 45)) / 100.0
            for it in raw_items:
                p = Path(it["file"])
                t = float(it.get("t") or 0)
                if t >= final:
                    continue
                d = min(float(it.get("duration") or 0.8), max(0.2, final - t))
                t_us, d_us = int(round(t * SEC)), int(round(d * SEC))
                seg = jy.AudioSegment(
                    jy.AudioMaterial(str(p), material_name=p.stem),
                    jy.Timerange(t_us, d_us),
                    source_timerange=jy.Timerange(0, d_us),
                    volume=float(it.get("volume_percent", base_vol * 100)) / 100.0)
                script.add_segment(seg, sfx_ref)
                sfx_placed += 1
            if sfx_placed:
                notes.append(f"转场音效轨 {sfx_placed} 段：卡切点前 0.05–0.15s / 单条音量 "
                             f"{base_vol:.0%} / 时长为 0 或超片长的条目已跳过")
        elif sfx_conf.get("count_range"):
            notes.append("转场音效轨未建（任务单无可用音效条目）；如需点缀可置 audio.sfx.auto=true 自动补采")

    # 5) 顶标题：**先判要不要建**，样式优先照参考样片
    #    真人剪辑并不统一——有人给医生加顶部标题（开头几秒的黄字钩子），有人干脆不加。
    #    2026-11-23 实测 `口播样片/癸医生/1.mp4`：顶部只有开头约 3 秒的黄字黑描边两行标题，
    #    之后整片留空；底部才是常驻的黄字强调 + 白色免责。之前一律套「黑字 + 黄底 + 全片常驻」，
    #    正是用户说的「标题轨生成出来的东西有点丑，参考样片工程指定了不起作用」。
    #    优先级：任务单 top_title 显式 > 风格卡 title（样片提取） > 公司默认
    tt_conf = plan.get("top_title") or {}
    tt_pill = tt_conf.get("pill") or {}
    _card = load_style_card(project, out, plan)
    _ref = (_card.get("title") or {}) if isinstance(_card, dict) else {}
    _ref_ok = bool(_ref.get("exists"))

    _pill_on = False          # 标题底条默认不建；建与不建都要有值，后面轨道数校验要读
    _want_title, _tt_why = True, "公司默认样式"
    if not str(top_title or "").strip():
        # 文案总结不出主题 → 宁可不建这条轨，也别放「健康科普：先把结论说清楚」这种废话
        _want_title, _tt_why = False, "文案里总结不出主题（要固定标题就把 top_title.text 填上）"
    elif tt_conf.get("enabled") is False:
        _want_title, _tt_why = False, "任务单 top_title.enabled=false"
    elif str(tt_conf.get("text") or "").strip():
        _tt_why = "任务单显式文案"
    elif _ref_ok:
        _tt_why = "照样片「" + str(_ref.get("source_track") or "标题轨") + "」"
    elif _ref and _ref.get("exists") is False:
        # 2026-11-24 用户：样片没有标题轨时**也要建**——同事习惯了顶部有标题，
        # 不建会以为漏了。样式走公司默认（黄字黑描边），只在这里记一句来源。
        _tt_why = "样片没有标题轨，按公司默认样式补建（同事习惯）"

    if not _want_title:
        notes.append("顶标题轨不建：" + _tt_why)
    else:
        top_size = TOP_SIZE
        if _ref_ok and _ref.get("font_size"):
            top_size = float(_ref["font_size"])
        if tt_conf.get("size"):
            top_size = float(tt_conf["size"])
        top_y = TOP_Y
        if _ref_ok and _ref.get("transform_y") is not None:
            top_y = float(_ref["transform_y"])
        if tt_conf.get("transform_y") is not None:
            top_y = float(tt_conf["transform_y"])
        _p_top_y = (plan.get("params") or {}).get("title_y")
        if _p_top_y is not None and abs(float(_p_top_y) - top_y) > 1e-6:
            notes.append(f"⚠ params.title_y={_p_top_y} 不生效（构建器不读这个字段）："
                         f"顶标题位置只认 top_title.transform_y，当前生效 {top_y}")
        _top_font = _pick_font(tt_conf.get("font"))

        # 时段先算：配色要按「标题出现的那一帧」取背景，得知道标题铺多久
        # 样片是「开头几秒」就铺几秒；样片常驻给 0（全片）；没样片用默认 5 秒
        _tt_dur = TOP_DURATION
        if _ref_ok and _ref.get("full_length"):
            _tt_dur = 0.0
        elif _ref_ok and _ref.get("duration_s"):
            _tt_dur = float(_ref["duration_s"])
        if tt_conf.get("duration") is not None:
            _tt_dur = float(tt_conf["duration"])
        _top_us = full_us if _tt_dur <= 0 else max(1, int(min(_tt_dur, final) * SEC))

        # 字色/描边：任务单 > 样片 > 画面自适应 > 公司默认
        # 画面自适应（TITLE_COLOR_V1）：固定黄字在黑衣服上好看、在白大褂/浅墙上就糊；
        # 2026-11-23 用户要求「按视频主体的颜色划定，很多颜色都可以尝试」。
        _tt_fill_c = hex_rgb(tt_conf.get("color"), None)
        _tt_stroke_c = hex_rgb(tt_conf.get("stroke_color"), None)
        _tt_color_src = ""
        if not _tt_fill_c and _ref_ok and _ref.get("text_color"):
            _ref_fill = hex_rgb(_ref["text_color"], None)
            # 样片若本来就是「黄底黑字」，提取到的 text_color 是 #000000；照抄过来就成了
            # 没底条的黑字，压在画面上几乎看不见（2026-12-04 用户报的「标题变黑」）。
            # 深色只在有底条托底时才成立，所以这里把样片的深色字色丢掉，退回自适应。
            _ref_lum = (0.2126 * _ref_fill[0] + 0.7152 * _ref_fill[1] + 0.0722 * _ref_fill[2]
                        if _ref_fill else 1.0)
            if _ref_fill and _ref_lum < 0.35:
                notes.append(f"样片标题是深色字（{rgb_hex(_ref_fill)}，多半配了黄底条），"
                             f"不照抄；改用画面自适应字色")
            else:
                _tt_fill_c = _ref_fill
                _tt_stroke_c = _tt_stroke_c or hex_rgb(_ref.get("border_color"), None)
                _tt_color_src = "样片"
        if not _tt_fill_c:
            try:
                import title_color as _tc
                _at = 2.5 if _tt_dur <= 0 else max(0.4, min(_tt_dur, 6.0) / 2)
                _sug = _tc.suggest(main_video, at=_at)
                if _sug.get("ok"):
                    # ⚠ 量纲：title_color._hex_rgb 返回 0-255，而 TextStyle 要 0-1。
                    # 之前这里写的是 `_tc._hex_rgb(...)`，把 (17,17,17) 直接塞进 color，
                    # 剪映 clamp 后标题常年是白的（日志里也被 rgb_hex 报成 #FFFFFF），
                    # 2026-12-04 查标题变色时才发现。统一走本模块的 hex_rgb（0-1 口径）。
                    _tt_fill_c = hex_rgb(_sug["fill"], None)
                    _tt_stroke_c = _tt_stroke_c or hex_rgb(_sug["stroke"], None)
                    _tt_color_src = "按画面自适应（" + str(_sug.get("name")) + "）"
                    notes.append("标题配色自适应：" + str(_sug.get("reason")))
                    if _sug.get("alternatives"):
                        notes.append("  同样可用：" + "、".join(
                            f"{a['name']}({a['contrast']}:1)" for a in _sug["alternatives"]))
                else:
                    notes.append("标题配色自适应失败，用公司默认：" + str(_sug.get("error")))
            except Exception as exc:  # noqa: BLE001
                notes.append(f"标题配色自适应异常，用公司默认：{type(exc).__name__}: {exc}")
        if not _tt_fill_c:
            _tt_fill_c = hex_rgb(TOP_FILL, (1.0, 0.83, 0.0))
            _tt_color_src = _tt_color_src or "公司默认"
        if not _tt_stroke_c:
            _tt_stroke_c = hex_rgb(TOP_STROKE, (0.0, 0.0, 0.0))
        _tt_sw = TOP_STROKE_W
        if _ref_ok and _ref.get("border_width"):
            # 样片 style 里是草稿值（0.092 量级），TextBorder 要的是百分比参数（46 量级）
            _tt_sw = round(float(_ref["border_width"]) / 0.2 * 100, 1)
        if tt_conf.get("stroke_width"):
            _tt_sw = float(tt_conf["stroke_width"])

        # 黄底黑字：**默认不建**。2026-12-04 用户反馈「顶部标题轨道有时候会变成黑色字体」——
        # 根因是这条分支把字色硬写成 (0,0,0)，靠一张 PNG 胶囊托底；而胶囊是按「1080 宽工程」
        # 的像素口径估的、又没设 scale，工程一换分辨率，黄底就比字窄一圈，黑字露在条外。
        # 现在改成：只有任务单显式写 top_title.pill.enabled=true 才建，且底条按画布换算缩放。
        if tt_pill.get("enabled") is not None:
            _pill_on = bool(tt_pill.get("enabled"))
        else:
            _pill_on = False
            if _ref_ok and _ref.get("has_pill"):
                notes.append("样片有黄色标题底条，但不自动套用（黄底黑字容易露黑边）；"
                             "要这个样式请在任务单写 top_title.pill.enabled=true")
        top_bg_color = str(tt_pill.get("color") or TOP_BG)

        top_ref = script.append_track(jy.TrackSpec(jy.TrackType.text, name="顶标题"))
        _tt_kw = dict(font=_top_font, clip_settings=jy.ClipSettings(transform_y=top_y))
        # 轻投影：只有黑描边时字偏"平"，加一层很淡的投影立体一点（可在配置里 shadow=false 关掉）
        if tt_conf.get("shadow", True):
            _tt_kw["shadow"] = jy.TextShadow(alpha=0.45, color=(0.0, 0.0, 0.0),
                                             diffuse=12, distance=4, angle=-45)
        if _pill_on:
            # 有黄底才用黑字：黑字压黄底是样片的做法
            top_seg = jy.TextSegment(
                top_title, jy.Timerange(0, _top_us),
                style=jy.TextStyle(size=top_size, bold=True, color=(0.0, 0.0, 0.0),
                                   align=1, auto_wrapping=False), **_tt_kw)
        else:
            top_seg = jy.TextSegment(
                top_title, jy.Timerange(0, _top_us),
                style=jy.TextStyle(size=top_size, bold=True, color=_tt_fill_c,
                                   align=1, auto_wrapping=False),
                border=jy.TextBorder(color=_tt_stroke_c, width=_tt_sw), **_tt_kw)
        _bi = tt_conf.get("bicolor") or {}
        _bi_split = int(_bi.get("split") or 0)
        if 0 < _bi_split < len(top_title):
            patch_text_highlight(top_seg, [(_bi_split, len(top_title))],
                                 hex_rgb(_bi.get("color"), SUB_HIGHLIGHT_RGB))
            notes.append(f"顶标题双色：前 {_bi_split} 字 + 后 {len(top_title) - _bi_split} 字 "
                         f"{_bi.get('color') or '默认色'}")
        script.add_segment(top_seg, top_ref)
        _dur_txt = "全片" if _tt_dur <= 0 else f"{_tt_dur:g}s"
        _color_txt = ("黄底黑字" if _pill_on
                      else f"{_tt_color_src} {rgb_hex(_tt_fill_c)}字/{rgb_hex(_tt_stroke_c)}描边")
        notes.append(f"顶标题轨 1 段 {_dur_txt}：size={top_size} / y={top_y} / "
                     f"{_color_txt}（{_tt_why}）")

        # 底条：PNG 胶囊（不用剪映「文字背景」，基准不明；PNG 是像素级的）
        if _pill_on:
            _tw, _th = estimate_text_px(top_title, top_size)
            _pw = int(_tw + float(tt_pill.get("pad_x") or 44) * 2)
            _ph = int(_th + float(tt_pill.get("pad_y") or 26) * 2)
            # 文件名带尺寸与底色：同一工程反复构建时，改字号/改色不会误用上一次的旧图
            _png_name = f"标题底条_{_pw}x{_ph}_{str(top_bg_color).strip('#')}.png"
            _png = make_pill_png(project / "输出/配片/底板" / _png_name, _pw, _ph,
                                 top_bg_color, float(tt_pill.get("radius_ratio") or 0.5))
            # estimate_text_px 是 1080 宽工程的口径；其他分辨率按画布宽度等比还原，
            # 否则黄底盖不住字、黑字露边（就是用户看到的「标题变黑」）。
            _pill_k = float(getattr(args, "width", 1080) or 1080) / 1080.0
            _pill_ref = script.append_track(jy.TrackSpec(jy.TrackType.video, name="标题底条"))
            script.add_segment(jy.VideoSegment(jy.VideoMaterial(str(_png), material_name=_png.name),
                                               jy.Timerange(0, _top_us), volume=0.0,
                                               clip_settings=jy.ClipSettings(
                                                   transform_y=top_y,
                                                   scale_x=_pill_k, scale_y=_pill_k)),
                               _pill_ref)
            notes.append(f"标题底条 {_pw}×{_ph}px 胶囊 PNG（{top_bg_color}，全圆角），"
                         f"scale={_pill_k:g}（按画布宽度还原）")

    # 6) 字幕：逐条文本 + 原生入场/出场/循环动画 + 弹跳关键帧（仍是可编辑文本轨）
    #    任务单 subtitle 可覆盖：transform_y（字幕中心高度）/ stroke_color / stroke_width / size
    sb_conf = plan.get("subtitle") or {}
    sub_y = float(sb_conf.get("transform_y", SUB_Y))
    _p_sub_y = (plan.get("params") or {}).get("subtitle_y")
    if _p_sub_y is not None and abs(float(_p_sub_y) - sub_y) > 1e-6:
        notes.append(f"⚠ params.subtitle_y={_p_sub_y} 不生效（构建器不读这个字段）："
                     f"字幕位置只认 subtitle.transform_y，当前生效 {sub_y}")
    sub_size = float(sb_conf.get("size") or SUB_SIZE)
    sub_stroke_rgb = hex_rgb(sb_conf.get("stroke_color"), SUB_STROKE_RGB)
    sub_stroke_w = float(sb_conf.get("stroke_width") or SUB_STROKE_WIDTH)
    _sub_font = _pick_font(sb_conf.get("font") or SUB_FONT)
    # ── 金句大字轨（KEYWORD_CARD_V1）────────────────────────────────
    # 用户 2026-11-25 指着 v7 工程截图：「AI 剪的非常好」。那条片子里最抓眼的是
    # 画面中下部一行橙黄大字「勤喝水就能控糖」——和底部小字幕**同时出现**，
    # 一句一个片段、跨整句时长。我们之前只有底部字幕，没有这一层，观感差很多。
    # 放在字幕轨之前 = 层叠在字幕之上（剪映后建的轨在上层）。
    _kc = (cfg.get("keyword_card") if cfg else None) or {}
    # 金句大字轨默认**不建**。用户 2026-11-26 明确「那种大字幕口播金句轨道给我删掉，
    # 技能包不要搞这个轨道，太丑了」——字幕已经承担信息，再压一行大字只是糊画面。
    # 真要做法保留能力：任务单显式写 keyword_card.enabled=true 才建。
    if bool(_kc.get("enabled", False)) and events:
        _kc_size = int(_kc.get("size", 18))
        _kc_color = tuple(_kc.get("color") or (1.0, 0.64, 0.0))      # 橙黄，v7 取样
        _kc_border = tuple(_kc.get("border_color") or (0.16, 0.07, 0.01))
        _kc_bw = int(_kc.get("border_width", 3))
        _kc_y = float(_kc.get("transform_y", 0.16))
        jj_ref = script.append_track(jy.TrackSpec(jy.TrackType.text, name="金句"))
        _kc_n = 0
        # 金句取「主体」而非整句：v7 里大字是「勤喝水就能控糖」、底部小字是「勤喝水」，
        # 两者不同；我们原来两边都用整句，同一句话在画面上出现两遍（用户 2026-11-25：
        # 「又是用的重复的」）。这里把套话尾巴去掉，只留动作/对象主体。
        _TAILS = ("就能控糖", "就能降糖", "就能控制", "就会", "才能", "可以", "能够", "的话", "很重要")
        for _i, (_s, _e, _txt) in enumerate(events, 1):
            _core = str(_txt or "").strip().rstrip("，。！？、")
            for _tl in _TAILS:
                if _core.endswith(_tl) and len(_core) - len(_tl) >= 2:
                    _core = _core[: -len(_tl)]
                    break
            # 太短的句子当大字没气势（比如两个字的语气词），跳过更稳
            if len(_core) < 3:
                continue
            try:
                _seg = jy.TextSegment(
                    _core, jy.Timerange(_s, _e - _s),
                    style=jy.TextStyle(size=_kc_size, bold=True, color=_kc_color,
                                       align=1, auto_wrapping=False),
                    border=jy.TextBorder(color=_kc_border, width=_kc_bw),
                    shadow=jy.TextShadow(**SUB_SHADOW),
                    clip_settings=jy.ClipSettings(transform_y=_kc_y))
                script.add_segment(_seg, jj_ref)
                _kc_n += 1
            except Exception:  # noqa: BLE001 - 单句失败不该拖垮整条片
                continue
        notes.append(f"金句大字 {_kc_n} 条（{_kc_size}px 橙黄描边，y={_kc_y}）")

    # ── 字幕卡轨（SUBTITLE_CARD_V1，原生文字，不生成图片）────────────
    # 节奏：卡片(2s) → 医生入画说两个字 → 卡片 → …  卡片占独立时段（主轨留空=黑底），
    # 大字在上、小字在下，两段 TextSegment。用户 2026-11-26：
    # 「能不能不搞图片形式」——文字轨可编辑、矢量清晰，比 PIL 出图更实用。
    if _card_texts:
        # 大字和小字必须分**两条轨**：剪映的文字轨不允许同一时间段两段重叠
        # （压在同一条轨上会抛 SegmentOverlap，实测 2026-11-26）。
        _cref = script.append_track(jy.TrackSpec(jy.TrackType.text, name="字幕卡-标题"))
        _cref2 = script.append_track(jy.TrackSpec(jy.TrackType.text, name="字幕卡-说明"))
        _ct, _cn = 0, 0
        for _i, _cd in enumerate(_card_texts):
            # 卡片时长跟这一段口播走：医生这段说多久，卡片就显示多久
            _ct = trim_segs[_i][2] if _i < len(trim_segs) else _ct
            _card_us = trim_segs[_i][1] if _i < len(trim_segs) else _card_us
            if _i == 0:
                _ct = trim_segs[0][2] if trim_segs else 0
            _ttl = str(_cd.get("title") or "").strip()
            _dtl = str(_cd.get("detail") or "").strip()
            if _ttl:
                # 标题字号按字数自适应：4 字 150 → 12 字 96（和 make_cards 同一套手感）
                # 剪映 size 是相对值不是像素：SUB_SIZE=12 是字幕基准。
                # 之前写 92–150（基准的 8–12 倍）直接把整屏糊满，用户 2026-11-26：
                # 「字幕超级大」。改成 22（醒目但不夸张）→ 16（字多时收一点）。
                _tsz = int(min(22, max(16, 22 - (max(len(_ttl), 4) - 4) * 0.8)))
                script.add_segment(jy.TextSegment(
                    _ttl, jy.Timerange(_ct, _card_us), font=_sub_font,
                    style=jy.TextStyle(size=_tsz, bold=True, color=(1.0, 0.80, 0.24),
                                       align=1, auto_wrapping=False),
                    border=jy.TextBorder(color=(0.1, 0.1, 0.1), width=0.07),
                    shadow=jy.TextShadow(**SUB_SHADOW),
                    clip_settings=jy.ClipSettings(transform_y=-0.38)), _cref)
            if _dtl:
                script.add_segment(jy.TextSegment(
                    _dtl, jy.Timerange(_ct, _card_us), font=_sub_font,
                    style=jy.TextStyle(size=12, bold=False, color=(0.92, 0.95, 0.98),
                                       align=1, auto_wrapping=True),
                    border=jy.TextBorder(color=(0.1, 0.1, 0.1), width=0.04),
                    clip_settings=jy.ClipSettings(transform_y=-0.56)), _cref2)
            _cn += 1
            # 下一张卡的起点 = 下一个视频段的起点（与口播同步），不再自己累加
            if _i + 1 < len(trim_segs):
                _ct = trim_segs[_i + 1][2]
        notes.append(f"字幕卡轨 {_cn} 段（原生文字，大字黄 + 小字白，各占 {_card_us / SEC:.1f}s）")

    # ── 医生口播花字（DOCTOR_BADGE_V1）──────────────────────────────
    # 用户 2026-11-26：「医生的口播字幕能不能以花字出现，这样与字幕能做好区分」。
    # 做法：黄底深字 + 大字号 + 圆角背景块，压在画面下部；卡片文字保持普通白字，
    # 两者层级一眼能分开（卡片=信息板，花字=医生表态）。
    if _doctor:
        # 真花字：圆角黄底 + 深色粗字的 PNG（TextSegment 做不出底框）
        _dref = script.append_track(jy.TrackSpec(jy.TrackType.video, name="医生口播花字"))
        _badge_dir = project / "输出" / "花字"
        _dn = 0
        for _dc in _doctor:
            _dt = str(_dc.get("text") or "").strip()
            _ds, _dd = float(_dc.get("start") or 0), float(_dc.get("duration") or 0)
            if not _dt or _dd <= 0.05:
                continue
            _png = make_badge_png(_dt, _badge_dir / f"badge_{_dn + 1:02d}.png",
                                  canvas=(args.width, args.height))
            _mat = jy.VideoMaterial(str(_png), material_name=_png.name)
            script.add_segment(jy.VideoSegment(
                _mat, jy.Timerange(int(round(_ds * SEC)), int(round(_dd * SEC))),
                volume=0.0, clip_settings=jy.ClipSettings()), _dref)
            _dn += 1
        notes.append(f"医生口播花字 {_dn} 段（圆角黄底 PNG，画面下部 78% 处）")

    # 卡片模式不建普通字幕轨：文字全在卡片上，医生只说的「可以/不可以」不需要挂字幕。
    # 之前为了过入场检查塞了个占位 SRT，结果整条片子压着一行「卡片模式测试」（用户截图里那条红条）。
    _skip_sub = bool(getattr(args, "card_mode", False)) or bool(_card_texts)
    if _skip_sub:
        events = []
    sub_ref = (script.append_track(jy.TrackSpec(jy.TrackType.text, name="字幕"))
               if not _skip_sub else None)
    sa = (cfg.get("subtitle_animation") if cfg else None) or {}
    loop_idx = set(sa.get("loop_on_indices") or [])
    # 弹跳关键帧默认只给「核心句」：bounce_on_indices 列了序号就只挂这些句，
    # 留空/不写才全挂（向后兼容老配置）。实测爆款样板也只用两成句子弹，
    # 全片每条都弹会晃眼、且读字被打断。
    bounce_idx = set(sa.get("bounce_on_indices") or [])
    bounce_hit = 0
    # 老任务单里没有 subtitle_highlight 这项，而代码是 `if hl_conf.get("enabled")` 才跑，
    # 于是关键词标黄从上线起就没真正执行过（用户 2026-11-25：「关键字标黄什么的很多都没达到」）。
    # 没有这个键 → 按默认开；显式写了 enabled:false → 尊重用户关掉。
    _cfg_has_hl = bool(cfg) and isinstance(cfg, dict) and ("subtitle_highlight" in cfg)
    hl_conf = (cfg.get("subtitle_highlight") if cfg else None) or {}
    if not _cfg_has_hl:
        hl_conf = {"enabled": True}
    # 关键词全片限额的默认档（v2.105）：60–90s 的抖音片给 2 次，长片给 3 次。
    # 为什么按片长分：同一支 3 分钟的片，「血糖」出现十来次很正常，只黄 2 次会让
    # 关键词高亮中途"消失"；而 60s 短片黄 3 次就满屏都是同一个词了。
    # 显式写了 repeat_cap 就一律听配置（写 0 = 不限次，恢复 v2.104 行为）。
    if hl_conf.get("enabled") and hl_conf.get("repeat_cap") is None and events:
        _span = (max(e for _s, e, _t in events) - min(s for s, _e, _t in events)) / SEC
        hl_conf = dict(hl_conf, repeat_cap=(2 if _span <= 90 else 3))
    # ── 三层语料（CORPUS_V1，v2.104）───────────────────────────────
    #   L1 jieba TF-IDF     本片抽一次（无网、无外部服务）
    #   L2 科室词表          跑过的片子自己攒的（assets/词表/<科室>.txt）
    #   L3 AI 标注           会话里的 AI 读完全文写的 ai_notes.json
    # L3 不调任何 API：AI 本来就在跑这条片，让它顺手把判断写成文件，
    # 脚本只负责应用 —— 这样既不用配 key，也不是每次都要重新问一遍模型。
    _dept = str(getattr(args, "dept", "") or "")
    _ai = {"path": "", "found": False, "terms": [], "sentences": [],
           "sentences_text": [], "dept": "", "why": {}, "error": ""}
    _ai_path = ""
    if not getattr(args, "no_ai_notes", False):
        _ap_raw = str(getattr(args, "ai_notes", "") or "")
        _ap = Path(_ap_raw).expanduser() if _ap_raw else corpus.ai_notes_path(project)
        _ai_path = str(_ap)
        _ai = corpus.load_ai_notes(_ap)
        if not _ai.get("dept") and _dept:
            _ai["dept"] = _dept
        # 反过来也认：AI 只在 JSON 里写了科室、命令行没传 --dept 时，L2 照样落到那个科室。
        # 少记一个参数就少一处「忘了传，词表全进通用」的坑。
        if not _dept and _ai.get("dept"):
            _dept = _ai["dept"]
        if _ai["error"]:
            notes.append(f"AI 标注读不了（{_ai['error']}）：本次退回 L1+L2。"
                         f"改好 {_ap.name} 再跑一次即可，不影响出片")
    # AI 写「原话」比写序号可靠，这里统一折算成字幕条序号
    _ai_sent = list(_ai["sentences"])
    if _ai["sentences_text"]:
        _hit, _miss = corpus.match_text_sentences([t for _s, _e, t in events],
                                                  _ai["sentences_text"])
        _ai_sent += [i for i in _hit if i not in _ai_sent]
        if _miss:
            notes.append("AI 标注里有句子没在字幕中找到（已忽略）：" + "、".join(_miss[:5]))
    # jieba 术语集：**全片抽一次**。没装 jieba 时是空字典，行为与之前完全一致。
    _base_terms = extract_terms([t for _s, _e, t in events], hl_conf) \
        if hl_conf.get("enabled") else {}
    _l2_terms = corpus.load_dept_terms(_dept) if hl_conf.get("enabled") else set()
    hl_terms = corpus.merge_terms(_base_terms, _l2_terms, _ai["terms"]) \
        if hl_conf.get("enabled") else {}
    # 句子级异色：哪些整句要上色、上黄还是上红，先全局算一遍
    sd_conf = hl_conf.get("sentence") or {}
    sent_plan = plan_emphasis(events, sd_conf, forced=_ai_sent)
    # L2 自增长：本片**真的在字幕里出现过**的术语才写回科室词表。
    # 不写字幕没出现的（AI 有时会多给几个相关词），避免词表越攒越野。
    _learn = {"dept": corpus.safe_dept(_dept), "file": "", "added": [], "error": ""}
    if hl_conf.get("enabled") and not getattr(args, "no_learn", False):
        _texts = [t for _s, _e, t in events]
        _cand = [w for w in list(_base_terms) + list(_ai["terms"])
                 if any(w in t for t in _texts)]
        _learn.update(corpus.learn(_dept, _cand, source=name))
        if _learn["error"]:
            notes.append(f"科室词表没写进去（{_learn['error']}）：只影响下次，本次出片不受影响")
    sent_hit = {"yellow": 0, "red": 0}
    hl_hit, hl_words = 0, []
    # 全片关键词限额账本（v2.105）：同一个术语黄满 N 次就不再黄，见 pick_highlight_words
    hl_quota: dict = {}
    hl_capped: list = []
    for i, (start, end, text) in enumerate(events, 1):
        tseg = jy.TextSegment(
            text, jy.Timerange(start, end - start), font=_sub_font,
            style=jy.TextStyle(size=sub_size, bold=True, color=(1.0, 1.0, 1.0),
                               align=1, auto_wrapping=False),
            # 描边按规范默认关掉（SUB_STROKE_WIDTH=0）：不传 border，草稿里就没有 strokes 字段，
            # 剪映显示为「无描边」；传 width=0 反而可能留下一条极细边。
            **({"border": jy.TextBorder(color=sub_stroke_rgb, width=sub_stroke_w)}
               if sub_stroke_w > 0 else {}),
            shadow=jy.TextShadow(**SUB_SHADOW),
            clip_settings=jy.ClipSettings(transform_y=sub_y))
        # 关键词变黄（v2.16）：按字符区间着色，只动命中的词，其余仍白字
        if hl_conf.get("enabled"):
            _hw = pick_highlight_words(text, hl_conf, hl_terms, quota=hl_quota, idx=i)
            hl_capped.extend(LAST_HL_CAPPED)
            _hr = highlight_ranges(text, _hw)
            _sent = sent_plan.get(i)
            if _sent:
                # 关键句默认**整句一色**，不再叠第二层词色。
                # 一句里同时出现「整句黄 + 词红」，会和普通句的「白 + 黄词」抢注意力，
                # 关键词高亮就被整句色盖住了。要双层对比（少见）才开 word_contrast。
                if _hr and sd_conf.get("word_contrast"):
                    patch_text_highlight(tseg, complement_ranges(len(text), _hr),
                                         _sent["rgb"])
                    patch_text_highlight(tseg, _hr, SUB_SENT_CONTRAST[_sent["kind"]])
                    note_hl_used(hl_quota, _hw, i)      # 词色露出来了，占额度
                else:
                    patch_text_highlight(tseg, [(0, len(text))], _sent["rgb"])
                sent_hit[_sent["kind"]] += 1
            elif _hr:
                patch_text_highlight(tseg, _hr, hl_conf.get("color"))
                note_hl_used(hl_quota, _hw, i)
            if _hr:
                hl_hit += 1
                hl_words.extend(_hw)
        if sa.get("intro"):
            tseg.add_animation(getattr(jy.TextIntro, sa["intro"]), sa.get("intro_duration", "0.22s"))
        if sa.get("outro"):
            tseg.add_animation(getattr(jy.TextOutro, sa["outro"]), sa.get("outro_duration", "0.10s"))
        if sa.get("loop") and i in loop_idx:
            tseg.add_animation(getattr(jy.TextLoopAnim, sa["loop"]))
        # 弹跳关键帧：bounce_on_indices 非空时只挂这些句（默认只给核心句弹），
        # 留空才全挂——全片每条都弹会晃眼，且读字节奏被打断
        if subtitle_should_bounce(sa, i):
            for off, val in sa["bounce_keyframes"]:
                tseg.add_keyframe(jy.KeyframeProperty.uniform_scale, off, float(val))
            bounce_hit += 1
        script.add_segment(tseg, sub_ref)
    if sa:
        _anim = []
        if sa.get("intro"):
            _anim.append(f"{sa['intro']} {sa.get('intro_duration', '0.22s')}")
        if sa.get("outro"):
            _anim.append(f"{sa['outro']} {sa.get('outro_duration', '0.10s')}")
        if sa.get("loop") and loop_idx:
            _anim.append(f"{len(loop_idx)} 条核心句挂循环 {sa['loop']}")
        if bounce_hit:
            _scope = f"{len(bounce_idx)} 条指定句" if bounce_idx else f"全部 {len(events)} 条"
            _anim.append(f"{_scope}挂缩放弹跳 {bounce_hit} 条")
        if hl_hit:
            _uniq = list(dict.fromkeys(hl_words))[:10]
            _anim.append(f"{hl_hit} 条关键词变黄（{'、'.join(_uniq)}…）")
        if sent_hit["yellow"] or sent_hit["red"]:
            _anim.append(f"{sum(sent_hit.values())} 条关键句整句异色"
                         f"（黄 {sent_hit['yellow']} / 红 {sent_hit['red']}，"
                         f"句内关键词取对比色）")
        notes.append(f"字幕轨 {len(events)} 条：" + ("、".join(_anim) if _anim else "无动效")
                     + f"；描边 {sub_stroke_w / 100 * 0.2:.3f}（{sb_conf.get('stroke_color') or '基线色'}）+ 阴影；"
                     "仍是独立可编辑文本轨")
    else:
        notes.append(f"字幕轨 {len(events)} 条：静态（未启用动效配置），描边 + 阴影")

    # 6.5) 插入说明条：参考样片 2.mp4 的「黄底 + 黑字白描边 + 编号」图注。
    #      压在卡片下沿之下（0.845 画高）而不是字幕那条线上——我们的字幕是逐句常驻，
    #      跟样片「字幕/说明条交替」的节奏不同，硬叠会糊成一团。放这儿既不抢字幕也不遮图。
    ins_caps = ((plan.get("assets") or {}).get("captions") or [])
    cap_placed = 0
    if ins_caps:
        cp = (plan.get("assets") or {}).get("caption_style") or {}
        _cap_font = _pick_font(cp.get("font"))
        cap_ref = script.append_track(jy.TrackSpec(jy.TrackType.text, name="插入说明"))
        cap_pill_ref = None
        for it in ins_caps:
            txt = str(it.get("text") or "").strip()
            if not txt:
                continue
            _t = float(it.get("t") or 0)
            _d = float(it.get("duration") or 0)
            if _d <= 0.2 or _t >= final:
                continue
            _d = min(_d, max(0.25, final - _t))
            _size = float(it.get("size") or cp.get("size") or 10)
            _ty = float(it.get("transform_y", cp.get("transform_y", -0.69)))
            cseg = jy.TextSegment(
                txt, jy.Timerange(int(round(_t * SEC)), int(round(_d * SEC))), font=_cap_font,
                style=jy.TextStyle(size=_size, bold=True,
                                   color=hex_rgb(cp.get("color"), (0.0, 0.0, 0.0)),
                                   align=1, auto_wrapping=False),
                border=jy.TextBorder(color=hex_rgb(cp.get("stroke_color"), (1.0, 1.0, 1.0)),
                                     width=float(cp.get("stroke_width") or 34)),
                clip_settings=jy.ClipSettings(transform_y=_ty))
            if cp.get("intro"):
                cseg.add_animation(getattr(jy.TextIntro, cp["intro"]),
                                   cp.get("intro_duration", "0.18s"))
            script.add_segment(cseg, cap_ref)
            # 说明条底：黄色胶囊 PNG，垫在文字下面（同一位置、同一时间窗）
            if cp.get("pill", {}).get("enabled", True):
                _tw, _th = estimate_text_px(txt, _size)
                # 样片的说明条不是「胶囊包住整行」，而是一条压在下半部的荧光条：
                # height_scale<1 把条压细、width_scale>1 让它比字更宽、dy 把条往下压。
                _pw = int(_tw * float(cp["pill"].get("width_scale") or 1.0)
                          + float(cp["pill"].get("pad_x") or 40) * 2)
                _ph = int(_th * float(cp["pill"].get("height_scale") or 1.0)
                          + float(cp["pill"].get("pad_y") or 22) * 2)
                _png = make_pill_png(project / "输出/配片/底板" / f"说明底条_{cap_placed + 1}.png",
                                     _pw, _ph, str(cp["pill"].get("color") or TOP_BG),
                                     float(cp["pill"].get("radius_ratio") or 0.5))
                if cap_pill_ref is None:
                    cap_pill_ref = script.append_track(
                        jy.TrackSpec(jy.TrackType.video, name="说明底条"))
                script.add_segment(
                    jy.VideoSegment(jy.VideoMaterial(str(_png), material_name=_png.name),
                                    jy.Timerange(int(round(_t * SEC)), int(round(_d * SEC))),
                                    volume=0.0,
                                    clip_settings=jy.ClipSettings(
                                        transform_y=_ty - float(cp["pill"].get("dy") or 0.0))),
                    cap_pill_ref)
            cap_placed += 1
        if cap_placed:
            notes.append(f"插入说明条 {cap_placed} 段：黑字白描边 + 黄底胶囊 PNG（压卡片下沿 "
                         f"y={float(cp.get('transform_y', -0.69))}），与字幕不抢位")

    # 6.5) 字幕补充轨（A 方案）：编导在文案里单写的「字幕：」行
    #      台词进智能字幕（与音频对齐），这些行是**屏幕上另加的字**，单独一条轨。
    #      时间靠配对表挂到「它紧跟的那句台词」上，不靠猜。
    _extra_p = str(getattr(args, "subtitle_extra", "") or "")
    if _extra_p and Path(_extra_p).is_file() and events and not _skip_sub:
        try:
            _ex = json.loads(Path(_extra_p).read_text(encoding="utf-8"))
            _pairs = [x for x in (_ex.get("pairs") or []) if str(x.get("text") or "").strip()]
            if _pairs:
                _exref = script.append_track(jy.TrackSpec(jy.TrackType.text, name="字幕补充"))
                _by_text = {}
                for _s, _e, _t in events:
                    _by_text.setdefault(str(_t).strip(), (_s, _e))
                _n_ex, _miss_ex = 0, 0
                for _pr in _pairs:
                    _key = str(_pr.get("after") or "").strip()
                    _hit = _by_text.get(_key)
                    if _hit is None and _key:
                        for _s, _e, _t in events:
                            if _key in str(_t):
                                _hit = (_s, _e)
                                break
                    if _hit is None:
                        _miss_ex += 1
                        continue
                    _s0, _e0 = _hit
                    _dur = max(0.6, float(_e0) - float(_s0))
                    script.add_segment(jy.TextSegment(
                        str(_pr["text"]),
                        jy.Timerange(int(round(float(_s0) * SEC)), int(round(_dur * SEC))),
                        style=jy.TextStyle(size=max(6, SUB_SIZE - 2), bold=True,
                                           color=(1.0, 1.0, 1.0), align=1,
                                           auto_wrapping=False),
                        border=jy.TextBorder(color=hex_rgb(SUB_STROKE_RGB, (0.0, 0.0, 0.0)),
                                             width=SUB_STROKE_WIDTH),
                        shadow=jy.TextShadow(**SUB_SHADOW),
                        clip_settings=jy.ClipSettings(transform_y=0.30)), _exref)
                    _n_ex += 1
                notes.append(f"字幕补充轨 {_n_ex} 段（屏幕另加的文字，与台词分轨；"
                             f"位置 y=0.30、字号 {max(6, SUB_SIZE - 2)}）")
                if _miss_ex:
                    notes.append(f"字幕补充有 {_miss_ex} 行没找到对应台词（已跳过，"
                                 f"检查文案里「医生：」是否缺句）")
        except Exception as _exc:  # noqa: BLE001 - 花字出问题不该拖死成片
            notes.append(f"字幕补充轨跳过（{type(_exc).__name__}: {_exc}）")

    # 7) 免责声明：全片常驻
    _dis_cfg = plan.get("disclaimer") if isinstance(plan.get("disclaimer"), dict) else {}
    dis_y = float(_dis_cfg["transform_y"]) if _dis_cfg.get("transform_y") is not None else DIS_Y
    dis_ref = script.append_track(jy.TrackSpec(jy.TrackType.text, name="免责声明"))
    # 免责是「水印」性质：全片常驻、小字、贴底。规范写的是**两行**（字号 5 ≈ 渲染 52px）。
    # 但编导用【】标了中医专用免责后，一条片子可能 3 行（1 行辨证提示 + 2 行通用话术），
    # 52px × 3 行会顶到画面外。行数多时自动降一号，保证整块不超安全区。
    _dis_lines = len([x for x in str(disclaimer).split("\n") if x.strip()])
    dis_size = DIS_SIZE if _dis_lines <= 2 else max(3, DIS_SIZE - (_dis_lines - 2))
    script.add_segment(
        jy.TextSegment(
            disclaimer, jy.Timerange(0, full_us),
            style=jy.TextStyle(size=dis_size, color=(1.0, 1.0, 1.0),
                               align=1, auto_wrapping=False),
            border=jy.TextBorder(color=(0.0, 0.0, 0.0), width=25),
            clip_settings=jy.ClipSettings(transform_y=dis_y)),
        dis_ref)
    notes.append(f"免责声明轨 1 段全片常驻：{_dis_lines} 行 / size={dis_size} / y={dis_y}"
                 + ("（占位文案待团队复核）" if disclaimer == DEFAULT_DISCLAIMER else ""))

    if getattr(args, "stickers", ""):
        _sj = read_json(Path(args.stickers), {}) or {}
        stickers = _sj.get("stickers") or []
        if stickers:
            _n = sum(1 for x in stickers if x.get("resource_id"))
            notes.append(f"贴纸来自 --stickers（三源合并）：{_n} 个剪映原生 + "
                         f"{len(stickers) - _n} 个本地 emoji")
    else:
        stickers = (cfg.get("stickers") or []) if cfg else []
    native_stickers = []
    if stickers:
        stickers, _trimmed, _dropped = dedupe_sticker_overlaps(stickers)
        if _trimmed or _dropped:
            notes.append(f"贴纸轨防重叠：{_trimmed} 条裁短相接、{_dropped} 条因太短丢弃"
                         f"（同轨重叠哪怕 0.012s 也会让构建抛 SegmentOverlap）")
        # 7.5) 贴纸避让人脸（AVOID_FACES_V1）
        #      plan_stickers 给的是「左右交替 + y 0.46/0.55」的固定落点，而竖屏人物素材的
        #      人脸恰好就在画面上中部——不判一下必然糊脸。这里按每个贴纸的出现时间抽帧
        #      （YuNet，CPU 20ms/帧，带缓存），把人脸框外扩后当禁区：先平移，挪不开就缩小，
        #      实在没位置就丢掉。压脸比少一个贴纸难看得多，所以默认宁可少。
        if getattr(args, "avoid_faces", "auto") != "off":
            try:
                import avoid_faces as af
                vus = int(round((vdur or 0) * SEC))
                want, src_of = [], {}
                for it in stickers:
                    try:
                        t0 = float(it.get("t") or 0)
                        du = float(it.get("duration") or 1.4)
                    except (TypeError, ValueError):
                        continue
                    for tt in (round(t0 + 0.15, 2), round(t0 + du * 0.5, 2),
                               round(t0 + du - 0.12, 2)):
                        src = (af.target_to_source(int(round(tt * SEC)), trim_segs, vus) / SEC
                               if vus > 0 else tt)
                        src_of[tt] = round(src, 2)
                        want.append(round(src, 2))
                det = af.detect_at(main_video, want, use_cache=True) if want else {}
                if det:
                    face_map = {tt: det.get(s, []) for tt, s in src_of.items()}
                    rep = af.avoid(stickers, face_map,
                                   soft=(af.LAST_ENGINE == "skin"))
                    _eng = "肤色兜底" if af.LAST_ENGINE == "skin" else "人脸检测"
                    if rep["hit_faces_before"]:
                        stickers = rep["stickers"]
                        notes.append(
                            f"贴纸避让人脸（{_eng}）：{rep['checked']} 个里 "
                            f"{rep['hit_faces_before']} 个原本压在脸上 → 挪开 {rep['adjusted']}"
                            + (f"，放弃 {rep['dropped']}（四周都是人脸）" if rep["dropped"] else "")
                            + (f"；⚠ {','.join(x['name'] or str(x['t']) for x in rep['log'] if x['dropped'])}"
                               " 建议人工确认" if rep["dropped"] else ""))
                    else:
                        notes.append(f"贴纸避让人脸（{_eng}）：检测 {rep['checked']} 个，没有人压脸")
            except Exception as exc:  # noqa: BLE001 - 检测失败不该阻断整条构建
                notes.append(f"⚠ 贴纸避让人脸未执行（{type(exc).__name__}: {exc}），贴纸位置保持原样")
        # 8) 贴纸：两种来源必须分轨，因为剪映的轨道类型不同——
        #    带 resource_id 的走「剪映原生贴纸」：只写 resource_id，剪映打开工程时自己下载并渲染，
        #    效果就是素材库原样，员工可双击换贴纸；轨道类型必须是 TrackType.sticker
        #    （TrackType.video 只接受 VideoSegment，混插会 TypeError）。
        #    没有 resource_id 的回落到本地透明 PNG，走普通视频轨。
        st_native_ref = st_local_ref = None
        for it in stickers:
            t_us = int(round(float(it["t"]) * SEC))
            d_us = int(round(float(it["duration"]) * SEC))
            sc = float(it.get("scale") or STICKER_SCALE)
            # 2026-12-04 用户「贴纸调小一点」：删掉旧版「0<sc<0.3 一律抬到 0.5（半屏宽）」的纠偏。
            # 那段是 2026-11-25 的历史逻辑，会把计划器的 0.22 重新放大到半屏 —— 两个模块打架，
            # 用户看到的大贴纸就是这么来的。现在只对明显非法的值兜底。
            if not (0.03 <= sc <= 1.0):
                sc = STICKER_SCALE
            cs = jy.ClipSettings(scale_x=sc, scale_y=sc,
                                 transform_x=float(it["transform_x"]),
                                 transform_y=float(it["transform_y"]))
            rid = str(it.get("resource_id") or "").strip()
            if rid:
                if st_native_ref is None:
                    st_native_ref = script.append_track(
                        jy.TrackSpec(jy.TrackType.sticker, name="贴纸"))
                sseg = jy.StickerSegment(rid, jy.Timerange(t_us, d_us), clip_settings=cs)
                native_stickers.append({"resource_id": rid, "name": it.get("name", ""),
                                        "t": it["t"], "duration": it["duration"]})
                st_ref = st_native_ref
            else:
                if st_local_ref is None:
                    st_local_ref = script.append_track(
                        jy.TrackSpec(jy.TrackType.video, name="贴纸PNG"))
                # 本地 PNG 先复制进「批次素材库」，再写副本路径——
                # 直接写技能库的绝对路径，同事机器上贴纸会静默消失
                sp = _localize_sticker_png(Path(it["file"]))
                sseg = jy.VideoSegment(
                    jy.VideoMaterial(str(sp), material_name=sp.name),
                    jy.Timerange(t_us, d_us), volume=0.0, clip_settings=cs)
                st_ref = st_local_ref
            # StickerSegment 没有 add_animation（剪映原生贴纸的动效由素材本身与
            # 面板上的「动画」页签控制），只有本地 PNG 段能挂 IntroType 入场。
            if it.get("animation") and hasattr(sseg, "add_animation"):
                sseg.add_animation(getattr(jy.IntroType, it["animation"]),
                                   it["animation_duration"])
            for off, val in (it.get("bounce_keyframes") or []):
                sseg.add_keyframe(jy.KeyframeProperty.uniform_scale, off, float(val))
            script.add_segment(sseg, st_ref)
        _n = len(native_stickers)
        if _n:
            notes.append(f"贴纸轨 {len(stickers)} 个：{_n} 个剪映原生贴纸（只写 resource_id，"
                         f"打开工程时由剪映联网下载渲染，员工可双击换）+ "
                         f"{len(stickers) - _n} 个本地 PNG / 左右交替 / 避开顶标题与字幕")
        else:
            notes.append(f"贴纸轨 {len(stickers)} 个：本地透明 PNG / 左右交替 / 避开顶标题与字幕 / "
                         f"每个挂「{stickers[0].get('animation') or '无'}」入场 + 弹跳缩放")

    try:
        script.save()
        # 顺序很重要：**先回填字体路径，再转智能字幕**。
        # 转字幕时要把 content.styles.font.path 映射到素材顶层 font_path，
        # 晚于回填就会把占位的 "D:" 写进顶层（剪映字幕面板显示字体名为空）。
        _fp = patch_font_paths(target)
        if _fp.get("fixed"):
            notes.append(f"字体路径已回填 {_fp['fixed']} 处（占位 D: → 剪映缓存真实路径）")
        _sb = patch_subtitle_type(target)
        if _sb.get("converted"):
            notes.append(f"字幕轨已转为「智能字幕」{_sb['converted']} 条"
                         f"（剪映字幕面板可批量改字体/字号/位置）")
        elif _sb.get("note"):
            notes.append(str(_sb["note"]))

        if _fp.get("pending"):
            notes.append(f"⚠ 有 {len(_fp['pending'])} 个字体在本机缓存里没有 ttf"
                         f"（{'、'.join(_fp['pending'][:3])}）：剪映首次打开会按资源 id 自行下载；"
                         f"若显示成默认字体，先在剪映里手动套一次该字体再重跑")
    except Exception as exc:  # noqa: BLE001
        return emit({"ok": False, "stage": "save",
                     "error": f"构建工程失败：{type(exc).__name__}: {exc}"}, 2)

    # ---------- 按已验证契约补齐工程文件 ----------
    content_path = target / "draft_content.json"
    meta_path = target / "draft_meta_info.json"

    # 音效改成剪映云端资源（type=sound + resource_id）——
    # 用本地 mp3 路径的工程换台机器音效轨就整条空（2026-11-20 事故）。
    try:
        _sfx_r = _apply_cloud_sfx(content_path)
        if _sfx_r.get("changed"):
            notes.append(f"音效轨已改为剪映云端资源 {_sfx_r['changed']} 条"
                         f"（同事打开按 resource_id 自动下载，不依赖本机文件）")
        if _sfx_r.get("kept_local"):
            notes.append(f"有 {_sfx_r['kept_local']} 条音效不在剪映音效库里、仍是本地路径——"
                         f"换机器会丢，建议补进 assets/剪映音效库.json")
    except Exception as exc:  # noqa: BLE001
        notes.append(f"音效云端化失败（保持本地引用）：{type(exc).__name__}: {exc}")

    # 视频/图片素材补 name：不补的话剪映「素材库」面板里看不到任何视频
    try:
        _nm_r = _fill_material_names(content_path)
        if _nm_r.get("filled"):
            notes.append(f"素材库补名 {_nm_r['filled']} 条"
                         f"（视频/图片按文件名登记，剪映素材库才能列出来）")
    except Exception as exc:  # noqa: BLE001
        notes.append(f"素材库补名失败（素材库会看不到视频）：{type(exc).__name__}: {exc}")

    # BGM 云化：曲库曲目只写 resource_id，不绑本地路径（用户要求「都走云端」）
    if bgm_path is not None and not bgm_resource_id:
        # 走的是本地缓存兜底（任务单没写 pick/mood 风格词，或曲库文件已失效）：
        # 这种 BGM 没有曲库 id，无法云化，换机器会丢。
        notes.append("⚠ BGM 没有曲库 id（走本地缓存兜底，未云化）：换机器会丢。"
                     "要云化请在任务单 audio.bgm.pick 写风格词或曲名，让构建从剪映曲库挑。")
    if bgm_path is not None and bgm_resource_id and os.environ.get("KJ_BGM_LOCAL", "") != "1":
        try:
            _bg = _apply_cloud_bgm(content_path, str(bgm_path), bgm_resource_id)
            if _bg.get("ok"):
                notes.append(f"BGM 已云化：「{_bg.get('name')}」只写曲库 id {bgm_resource_id}，"
                             f"不依赖本机文件（剪映打开时按 id 取）")
            else:
                notes.append(f"BGM 云化跳过（{_bg.get('error')}），仍用本地文件")
        except Exception as exc:  # noqa: BLE001
            notes.append(f"BGM 云化失败（保持本地引用）：{type(exc).__name__}: {exc}")

    # 素材库登记：不写 draft_materials 的话，剪映素材库只列它自己缓存的音频，
    # 外部路径的视频/图片一个都不显示（2026-12-08 两次实测）
    try:
        _reg_r = _register_materials(content_path, meta_path)
        if _reg_r.get("added"):
            notes.append(f"素材库登记 {_reg_r['added']} 条（共 {_reg_r['total']} 条），"
                         f"剪映「素材库」面板才会列出视频与图片")
    except Exception as exc:  # noqa: BLE001
        notes.append(f"素材库登记失败（素材库会只显示音频）：{type(exc).__name__}: {exc}")

    # 转场：pyJianYingDraft 没有转场 API，构建完直接往明文档里补
    trans_audit = None
    if tr_names:
        if len(msegs) < 2:
            return emit({"ok": False, "stage": "transition",
                         "error": f"要挂转场「{'、'.join(tr_names)}」但视频分镜只有 1 段：请加 "
                                  f"--split-at / 任务单 transition.split_at，或确认字幕已生成"
                                  f"（auto_cut 依赖句末）"}, 2)
        trans_audit = inject_transitions(
            content_path, tr_names, duration_us=int(round(tr_dur * SEC)))
        if not trans_audit.get("ok"):
            return emit({"ok": False, "stage": "transition", "audit": trans_audit,
                         "error": trans_audit.get("error")
                                  or "转场写入自检失败（引用或相邻性不成立）"}, 2)
        notes.append("转场 " + "、".join(f"{x['name']}(段{x['at_seg']},"
                                        f"{x['duration_us'] / SEC:.2f}s)"
                                        for x in trans_audit["added"]))

    # 滤镜素材校验：剪映把滤镜存在 materials.effects（不是 filters），
    # 这里只做核对，不改写——add_filter 已经写对了。
    if filter_json:
        data = json.loads(content_path.read_text(encoding="utf-8"))
        eff = (data.get("materials", {}) or {}).get("effects") or []
        if not any(x.get("type") == "filter" and x.get("name") == filter_json["name"]
                   for x in eff):
            return emit({"ok": False, "stage": "filter_material",
                         "error": "滤镜素材没进 materials.effects：add_filter 未被调用或返回失效"}, 2)
    # 美颜（画面 → 美颜美体）：官方库没有 FigureEffect，与转场一样改明文档。
    # 只有任务单/参数显式要求时才加——多数医生片子不需要，默认不改画面。
    beauty_spec = args.beauty if args.beauty is not None else plan.get("beauty")
    beauty_audit = None
    if beauty_spec:
        import argparse as _ap2
        import add_beauty as _ab
        ns = _ap2.Namespace(preset=[], skin="", shape=args.beauty_shape,
                            body=args.beauty_body)
        if isinstance(beauty_spec, dict):
            p = beauty_spec.get("preset") or []
            ns.preset = [p] if isinstance(p, str) else list(p)
            ns.skin = str(beauty_spec.get("skin") or "")
            ns.shape = ns.shape or str(beauty_spec.get("shape") or "")
            ns.body = ns.body or str(beauty_spec.get("body") or "")
        else:
            for part in str(beauty_spec).replace("；", ";").split(";"):
                part = part.strip()
                if not part:
                    continue
                if part in _ab.PRESETS:
                    ns.preset.append(part)
                elif "=" in part:
                    key = part.split("=", 1)[0].strip()
                    if key in _ab.SHAPE:
                        ns.shape = f"{ns.shape},{part}" if ns.shape else part
                    elif key in _ab.BODY:
                        ns.body = f"{ns.body},{part}" if ns.body else part
                    else:
                        ns.skin = f"{ns.skin},{part}" if ns.skin else part
        try:
            _ops = _ab.collect_ops(ns)
        except ValueError as exc:
            return emit({"ok": False, "stage": "beauty", "error": str(exc)}, 2)
        if not _ops:
            return emit({"ok": False, "stage": "beauty",
                         "error": f"美颜配置 {beauty_spec!r} 没解析出任何参数"}, 2)
        _bd = json.loads(content_path.read_text(encoding="utf-8"))
        try:
            _res = _ab.apply_to_draft(_bd, _ops, _ab.MAIN_TRACK, False, False)
        except ValueError as exc:
            return emit({"ok": False, "stage": "beauty", "error": str(exc)}, 2)
        _chk = _ab.audit(_bd, _ops, _ab.MAIN_TRACK, False)
        if not _chk["ok"]:
            return emit({"ok": False, "stage": "beauty", "audit": _chk,
                         "error": "美颜写入自检失败：" + "；".join(_chk["fails"])}, 2)
        content_path.write_text(json.dumps(_bd, ensure_ascii=False, separators=(",", ":")),
                                encoding="utf-8")
        beauty_audit = {
            "params": {f"{o['group']}.{o['name']}": o["intensity"] for o in _ops},
            "segments": _chk["segments"], "written": len(_res["written"]),
            "makeup_roots": len(_res["roots"]), "audit_ok": _chk["ok"],
        }
        notes.append("美颜 " + "、".join(f"{o['draft_name']}{int(o['intensity'])}"
                                       for o in _ops) + f"（{_chk['segments']} 段）")

    data = json.loads(content_path.read_text(encoding="utf-8"))
    timeline_id = data["id"]
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    project_id = meta["draft_id"]
    now_us = time.time_ns() // 1000
    now_s = now_us // SEC

    meta.update({
        "draft_cover": "draft_cover.jpg",
        "draft_fold_path": target.as_posix(),
        "draft_id": project_id,
        "draft_is_invisible": False,
        "draft_name": name,
        "draft_new_version": "164.0.0",
        "draft_removable_storage_device": drafts.drive or "D:",
        "draft_root_path": drafts.as_posix(),
        "tm_draft_create": now_us,
        "tm_draft_modified": now_us,
        "tm_draft_removed": 0,
        "tm_duration": full_us,
    })
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")

    # 封面：剪映 5.9+ 的草稿列表缩略图是 540×720（`draft_cover.jpg`），
    # 另外还有一张 180×240 的 `draft_local_cover.jpg`。直接 copy 源图会尺寸不符，
    # 列表里可能显示不全/发虚（参考 codex-jianying-draft-cover 的实测口径）。
    _write_cover_pair(draft_cover_src, target)

    # 留一份「未进剪映的原工程」：之后剪映把目录那份加密了，检查/比对还有基准
    _plain_bak = backup_plain_draft(target, project)
    if _plain_bak:
        pre_notes.append(f"明文原稿已备份到 {_plain_bak}（剪映保存后目录里那份会加密，"
                         f"后续检查以这份为准，不改剪映那份）")

    tl_dir = target / "Timelines" / timeline_id
    tl_dir.mkdir(parents=True, exist_ok=True)
    project_json = {
        "config": {"color_space": 0, "hdr_vivid": False, "mixed_track_mode_on": False,
                   "render_index_track_mode_on": False, "use_float_render": False},
        "create_time": now_us,
        "id": timeline_id,
        "main_timeline_id": timeline_id,
        "timelines": [{"create_time": now_us, "id": timeline_id,
                       "is_marked_delete": False, "name": "时间线01",
                       "update_time": now_us}],
        "update_time": now_us,
        "version": 0,
    }
    write_json(target / "Timelines" / "project.json", project_json)
    write_json(target / "Timelines" / "project.json.bak", project_json)
    shutil.copy2(content_path, tl_dir / "draft_content.json")
    shutil.copy2(content_path, tl_dir / "draft_content.json.bak")
    shutil.copy2(target / "draft_cover.jpg", tl_dir / "draft_cover.jpg")
    shutil.copy2(target / "draft_cover.jpg", tl_dir / "template-2.tmp")
    neutral_aux(target, timeline_id, now_s)

    # ---------- 结构完整性兜底（DRAG_STRUCT_V1） ----------
    # 剪映靠 visible / track_attribute / track_render_index 这几个字段判断片段「该怎么被编辑」。
    # 缺了就会出现「只有插入素材轨拖不动、主轨却正常」（主轨缺字段时剪映按默认主轨处理）。
    # 库或模板一旦退化成瘦结构，这里当场补齐，绝不把拖不动的草稿交出去。
    # 结构检查要读刚落盘的内容；这里必须先载入，否则下面「回读验收」才赋值时
    # 这一段会 UnboundLocalError（实测整批 13 条都倒在这一行）。
    fresh = json.loads(content_path.read_text(encoding="utf-8"))
    _struct = diagnose_drag.check_structure(fresh)
    if not _struct["ok"]:
        _fix = diagnose_drag.fix_structure(fresh)
        content_path.write_text(json.dumps(fresh, ensure_ascii=False, separators=(",", ":")),
                                encoding="utf-8")
        shutil.copy2(content_path, tl_dir / "draft_content.json")
        shutil.copy2(content_path, tl_dir / "draft_content.json.bak")
        _after = diagnose_drag.check_structure(fresh)
        if not _after["ok"]:
            return emit({"ok": False, "stage": "structure",
                         "error": "草稿结构补齐后仍不完整：" + json.dumps(_after, ensure_ascii=False)}, 2)
        notes.append(f"结构兜底补齐：片段 {_fix['segments_filled']} 处字段、"
                     f"materials {len(_fix['categories_added'])} 个类目")

    # ---------- 回读验收 ----------
    fresh = json.loads(content_path.read_text(encoding="utf-8"))
    tracks = [{"name": t.get("name"), "type": t.get("type"),
               "segments": len(t.get("segments", []))} for t in fresh.get("tracks", [])]
    tmap = {t.get("id"): t for t in fresh.get("materials", {}).get("texts", [])}
    track_map = {t.get("name"): t for t in fresh.get("tracks", [])}

    def first_text(name_):
        segs = track_map.get(name_, {}).get("segments", [])
        if not segs:
            return {}, {}, 0
        return (tmap.get(segs[0].get("material_id"), {}),
                segs[0].get("clip") or {}, len(segs))

    sub_mat, sub_clip, sub_count = first_text("字幕")
    _, top_clip, _ = first_text("顶标题")
    _, dis_clip, _ = first_text("免责声明")

    # 插入素材小窗：构建计划给了 clip（window 布局）的，草稿里必须真落在同一位置，
    # 否则就是「计划算好了避脸框、实际却整屏铺满盖脸」——外观正常、验收全绿的那种错。
    _ins_segs = track_map.get("插入素材", {}).get("segments", [])
    _plan_segs = bp.get("segments") or []
    insert_window_ok, insert_window_fails = True, []
    if len(_ins_segs) != len(_plan_segs):
        insert_window_ok = False
        insert_window_fails.append(f"段数不符：草稿 {len(_ins_segs)} / 计划 {len(_plan_segs)}")
    else:
        for _k, _s in enumerate(_plan_segs):
            _want = _s.get("clip") or {}
            if not _want.get("scale_x"):
                continue
            _got = _ins_segs[_k].get("clip") or {}
            # 草稿里的 clip 是 {"scale":{"x","y"},"transform":{"x","y"}}，不是扁平的 scale_x
            _gsc, _gtr = _got.get("scale") or {}, _got.get("transform") or {}
            for _name, _gv, _wv in (
                    ("scale.x", _gsc.get("x"), _want.get("scale_x")),
                    ("scale.y", _gsc.get("y"), _want.get("scale_y")),
                    ("transform.x", _gtr.get("x"), _want.get("transform_x") or 0.0),
                    ("transform.y", _gtr.get("y"), _want.get("transform_y") or 0.0)):
                if abs(float(_gv or 0) - float(_wv or 0)) > 2e-3:
                    insert_window_ok = False
                    insert_window_fails.append(
                        f"第{_k + 1}段 {_name}：草稿 {_gv} / 计划 {_wv}")
    # WIN_SAFE_BAND_V1 审计：小窗必须落在「字幕之下、免责之上」。
    # 只看草稿里实际的 transform_y 与 size_px，不允许出现「计划在带内、实际压字幕」。
    _band_top, _band_bot = 0.675, 0.885
    _canvas_h = float((project_json.get("canvas_config") or {}).get("height") or 1920)
    insert_safe_ok, insert_safe_fails = True, []
    for _k, _seg in enumerate(_ins_segs):
        _cs = _seg.get("clip") or {}
        # 草稿里的位移是嵌套结构 clip.transform.y，不是扁平 transform_y。
        # 按扁平键取会永远读到 0（=画面正中），于是每个小窗都被判成「压在字幕上」，
        # 13 条工程全部 ok:false，而工程本身是对的（实测 audit 与 draft 对不上就出在这）。
        _tr = _cs.get("transform") or {}
        _ty = float(_tr.get("y", _cs.get("transform_y")) or 0.0)
        _sh_px = None
        for _c in (_plan_segs[_k].get("clip") or {}).get("size_px") or []:
            _sh_px = _c
        _sz = ((_plan_segs[_k].get("clip") or {}).get("size_px") or [None, None])
        _h = float(_sz[1] or 0)
        if _h <= 0:
            continue
        _cy = (0.5 - _ty / 2) * _canvas_h          # 段中心（像素）
        _top = (_cy - _h / 2) / _canvas_h
        _bot = (_cy + _h / 2) / _canvas_h
        # 允许 0.005 浮动（四舍五入）；超出即压字幕或贴免责
        if _top < _band_top - 0.005 or _bot > _band_bot + 0.005:
            insert_safe_ok = False
            insert_safe_fails.append(
                f"第{_k + 1}段 落在 {_top:.3f}–{_bot:.3f}，安全带是 "
                f"{_band_top:.3f}–{_band_bot:.3f}（会压字幕 / 贴免责）")

    sub_style = (json.loads(sub_mat.get("content", "{}")).get("styles") or [{}])[0]
    sub_segs = track_map.get("字幕", {}).get("segments", [])
    sticker_segs = track_map.get("贴纸", {}).get("segments", [])
    sticker_segs_png = track_map.get("贴纸PNG", {}).get("segments", [])
    anim_mat = fresh.get("materials", {}).get("material_animations", [])
    # 十轨契约 TRACK_LAYOUT_V2：基线 6 条（视频分镜/插入素材/原声/顶标题/字幕/免责），
    # 有滤镜、BGM、贴纸、转场音效、特效各自 +1。滤镜 v2.24 起默认不建，所以基线回到 6。
    # 轨道数按「实际建了几条」算，不写死：写死 8/7 时 --no-bgm 会被误判失败（已实测踩到）。
    # 贴纸 PNG 轨（本地 emoji）必须算进去：它是一条独立 video 轨，
    # 漏算会让 track_count==expected_tracks 恒假、整条工程退出码 2（丙医生批次 B04）
    _png_track = 1 if sticker_segs_png else 0
    # 金句大字轨（v2.165）也是一条独立文字轨，基线从 6 变 7。
    # 不算进来的话 track_count==expected_tracks 恒假、整条工程退出码 2（就是这次的
    # 「写剪映草稿失败」）。
    _kc_on = bool((((cfg.get("keyword_card") if cfg else None) or {}).get("enabled", False))
                  and events)
    _base_tracks = 7 if _kc_on else 6
    expected_tracks = (_base_tracks + (1 if filter_json else 0) + (1 if bgm_path else 0) + _png_track
                       + (1 if stickers else 0) + (1 if sfx_placed else 0)
                       + (1 if fx_added else 0) + (1 if cap_placed else 0)
                       + (1 if _pill_on else 0)
                       + (1 if cap_placed and ((plan.get("assets") or {}).get("caption_style") or {})
                          .get("pill", {}).get("enabled", True) else 0))
    # 十轨顺序体检：剪映 UI 按类型分组渲染，视频轨组内按创建序。这里按「类型分组」
    # 还原成人眼看到的从上到下顺序，校验滤镜在首、转场音效在末。
    _grp = ["filter", "effect", "text", "sticker", "video", "audio"]
    ui_order = sorted(tracks,
                      key=lambda t: _grp.index(t["type"]) if t["type"] in _grp else 99)
    ui_names = [t["name"] for t in ui_order]
    _eff = fresh.get("materials", {}).get("effects") or []
    filter_mat_ok = bool(filter_json) and any(
        x.get("type") == "filter" and x.get("name") == filter_json.get("name")
        for x in _eff)
    # 没要求建滤镜时（filter_json 为空）这一项要判 True：
    # any() 在空集合上返回 False，等于「不加滤镜」反而审计不过，
    # 构建直接 ok=false、草稿写不出来（2026-11-25 实测）。
    filter_intensity_ok = (not filter_json) or any(
        abs(float(x.get("value") or 0) - float(filter_json.get("intensity") or 0) / 100.0) < 1e-6
        for x in _eff if x.get("type") == "filter")
    # 美颜回读：要求「段数 × 参数数」条 figure + 每段一条 makeup-root 都真的落盘了
    if beauty_audit:
        _fig = [x for x in _eff if x.get("type") == "figure"]
        _root = [x for x in _eff if x.get("type") == "makeup_root"]
        _want = beauty_audit["segments"] * len(beauty_audit["params"])
        beauty_mat_ok = (len(_fig) == _want
                         and len(_root) == beauty_audit["segments"])
        beauty_audit.update({"figure_materials": len(_fig), "makeup_roots_expected":
                             beauty_audit["segments"], "readback_ok": beauty_mat_ok})
    else:
        beauty_mat_ok = True
    audit = {
        "track_count": len(tracks),
        "tracks": tracks,
        "ui_track_order": ui_names,
        "filter_track": sum(1 for t in tracks if t["type"] == "filter"),
        "filter_material_in_effects": filter_mat_ok,
        "filter_intensity_ok": filter_intensity_ok,
        "beauty": beauty_audit,
        "beauty_materials_ok": beauty_mat_ok,
        "insert_window_ok": insert_window_ok,
        "insert_window_fails": insert_window_fails,
        "insert_safe_band": insert_safe_ok,
        "insert_safe_band_fails": insert_safe_fails,
        "insert_window_segments": sum(1 for _s in _plan_segs if (_s.get("clip") or {}).get("scale_x")),
        "filter_in_materials_filters": bool(
            fresh.get("materials", {}).get("filters") or []),
        # 没有滤镜轨时，"最上面一条"就是顶标题，别再强求名为「滤镜」
        "ui_first_is_filter": (not filter_json) or (bool(ui_names) and ui_names[0] == "滤镜"),
        "ui_last_is_sfx": bool(ui_names) and (
            ui_names[-1] == "转场音效" or not sfx_placed),
        "subtitle_segments": sub_count,
        "subtitle_transform_y": (sub_clip.get("transform") or {}).get("y"),
        "subtitle_size": sub_style.get("size"),
        "subtitle_auto_wrapping": sub_style.get("auto_wrapping"),
        "subtitle_has_stroke": bool(sub_style.get("strokes")),
        "subtitle_stroke_width": ((sub_style.get("strokes") or [{}])[0] or {}).get("width"),
        "subtitle_highlight_lines": hl_hit,
        "subtitle_highlight_words": list(dict.fromkeys(hl_words))[:20],
        # 全片限额（v2.105）：次数用满/挨太近而被跳过的词。看到这里一堆同一个词，
        # 说明那词在这一片里确实出现得太密，该改文案而不是放开限额。
        "subtitle_highlight_repeat_cap": int(hl_conf.get("repeat_cap", 2) or 0),
        "subtitle_highlight_capped": list(dict.fromkeys(hl_capped))[:20],
        # 术语来源：装了 jieba 才有非空术语集；方便验收时判断「换个模式为什么字不一样」
        "subtitle_terms_engine": ("jieba" if _base_terms else
                                  ("ai" if _ai["terms"] else
                                   ("dept" if _l2_terms else "lexicon_only"))),
        "subtitle_terms_count": len(hl_terms),
        "subtitle_terms": list(hl_terms)[:20],
        # 三层语料的分层账：哪层给了多少词、AI 标的关键句用上了几条，
        # 出问题时不用重跑就能判断是「没抽到」还是「抽到了没应用」
        "subtitle_corpus": {
            "l1_terms": len(_base_terms),
            "l2_dept": _learn["dept"],
            "l2_terms": len(_l2_terms),
            "l2_learned": _learn["added"],
            "l2_file": _learn["file"],
            "l2_error": _learn["error"],
            "l3_path": _ai_path,
            "l3_found": bool(_ai["found"]),
            "l3_terms": len(_ai["terms"]),
            "l3_sentences": _ai_sent,
            "l3_applied": list(LAST_EMPHASIS["forced"]),
            "l3_skipped": list(LAST_EMPHASIS["skipped"]),
            "l3_error": _ai["error"],
        },
        "subtitle_emphasis_lines": sum(sent_hit.values()),
        "subtitle_emphasis_yellow": sent_hit["yellow"],
        "subtitle_emphasis_red": sent_hit["red"],
        "subtitle_emphasis_indices": sorted(sent_plan.keys()),
        "subtitle_has_shadow": bool(sub_style.get("shadows")),
        "subtitle_shadow": ((sub_style.get("shadows") or [{}])[0] or None),
        "top_transform_y": (top_clip.get("transform") or {}).get("y"),
        "disclaimer_transform_y": (dis_clip.get("transform") or {}).get("y"),
        "content_id": fresh.get("id"),
        "declared_duration_us": fresh.get("duration"),
        "expected_duration_us": full_us,
        "timeline_id": timeline_id,
        "project_id": project_id,
        "root_timeline_mirror_equal": (tl_dir / "draft_content.json").read_bytes() ==
                                      content_path.read_bytes(),
        "draft_cover_exists": (target / "draft_cover.jpg").is_file(),
        "project_json_exists": (target / "Timelines" / "project.json").is_file(),
        # 原生贴纸在 sticker 轨、本地 PNG 在 video 轨，两者都要算，否则 PNG 方案永远对不上数
        "sticker_segments": len(sticker_segs) + len(sticker_segs_png),
        "animated_subtitle_segments": sum(1 for x in sub_segs if x.get("extra_material_refs")),
        "sticker_segments_animated": sum(1 for x in sticker_segs + sticker_segs_png
                                         if x.get("extra_material_refs")),
        "material_animation_count": len(anim_mat),
        "bgm_track": bool(bgm_path),
        # 段数 >1 说明素材短于成片、已循环铺满；验收时可直接比对
        "bgm_segments": len(bgm_pieces),
        "bgm_loop": bool(bgm_path) and len(bgm_pieces) > 1,
        "bgm_from": bgm_from or None,
        # 曲名（剪映轨道上显示的就是它），验收时不用再翻 notes
        "bgm_name": bgm_name or None,
        "bgm_license": bgm_license,
        "bgm_auto_provisioned": bgm_auto,
        "sfx_track": sfx_placed,
        # 转场：挂在后一段 extra_material_refs、前后段严格相接
        "transition_count": len((fresh.get("materials", {}).get("transitions") or [])),
        "transition_names": [x.get("name") for x in
                             (fresh.get("materials", {}).get("transitions") or [])],
        "transition_refs_ok": bool((trans_audit or {}).get("refs_ok", True)),
        "transition_adjacent_ok": bool((trans_audit or {}).get("adjacent_ok", True)),
        # 特效：原生视频特效轨（materials.video_effects）
        "effect_track": 1 if fx_added else 0,
        "effect_segments": len(fx_added),
        "effect_names": [x["name"] for x in fx_added],
        "effect_skipped": fx_skipped,
        "effect_materials": len((fresh.get("materials", {}).get("video_effects") or [])),
        # 切点来源：cli(--split-at) / plan(任务单 split_at) / subtitle(句末自动) / split(等分)
        "transition_source": cut_source if (tr_names and cut_us) else "",
        "transition_requested": tr_names,
        "transition_names_from": "cli" if tr_from_cli else "plan",
        "auto_cut": auto_cut,
        "subtitle_cut_points": [round(x, 3) for x in subtitle_cuts],
        "cut_points": [round(v / SEC, 3) for v in sorted(set(cut_us))],
        "video_segments": len(msegs),
    }
    audit["ok"] = (
        audit["track_count"] == expected_tracks
        and audit["subtitle_segments"] == len(events)
        and audit["subtitle_transform_y"] == sub_y
        and audit["subtitle_size"] == sub_size
        and audit["subtitle_has_stroke"]
        and audit["subtitle_has_shadow"]
        and abs((audit["subtitle_stroke_width"] or 0) - sub_stroke_w / 100 * 0.2) < 1e-6
        # 关闭自动换行时 pyJianYingDraft 直接不写该键，故「缺键」等同 False；
        # 但「不换行」最终必须在剪映里目视确认（历史上竖排大字就是这里翻车）
        and audit["subtitle_auto_wrapping"] in (None, False)
        and audit["top_transform_y"] == top_y
        and audit["disclaimer_transform_y"] == dis_y
        and audit["root_timeline_mirror_equal"]
        and audit["draft_cover_exists"]
        and audit["project_json_exists"]
        and audit["insert_safe_band"]          # 小窗不许压字幕 / 贴免责
        and audit["sticker_segments"] == len(stickers)
        # 只有配置里真的声明了贴纸动画（it["animation"]）才要求「每条都挂动画素材」。
        # 旧写法无条件比对，而贴纸段只有写了 animation 才挂 extra_material_refs，
        # 于是静态贴纸配置（意图化后全是静态）恒为 0 == N → 整条工程必失败（B19）。
        and (not stickers or not any(x.get("animation") for x in stickers)
             or audit["sticker_segments_animated"] == len(stickers))
        # 声明了入场/出场才要求「每条都有动画素材」；只配了弹跳关键帧时
        # 字幕段可以不挂 extra_material_refs（关键帧直接写在段上）
        and (not (sa.get("intro") or sa.get("outro"))
             or audit["animated_subtitle_segments"] == len(events))
        # 十轨契约：建了滤镜就必须在最上、素材落在 materials.effects 且类型是 filter
        and audit["filter_track"] == (1 if filter_json else 0)
        and audit["ui_first_is_filter"]
        and audit["ui_last_is_sfx"]
        and (not filter_json or audit["filter_material_in_effects"])
        and (not filter_json or audit["filter_intensity_ok"])
        and not audit["filter_in_materials_filters"]
        # 美颜契约：段数 × 参数数的 figure 与每段一条 makeup-root 必须真的落盘
        and audit["beauty_materials_ok"]
        # 小窗契约：window 布局的插入素材必须落在计划算好的位置（铺满即盖脸）
        and audit["insert_window_ok"]
        # 转场契约：数量与请求一致、每个只被引用一次、前后段严格相接
        and audit["transition_count"] == (trans_audit["count"] if trans_audit else 0)
        and audit["transition_refs_ok"]
        and audit["transition_adjacent_ok"]
        # 任务单/命令行点名要转场时，必须真的落进工程（不能静默 0 个）
        and (not tr_names or audit["transition_count"] >= 1)
        # 特效：写了几段就要有几段素材，素材必须落在 materials.video_effects
        and audit["effect_segments"] == len(fx_added)
        and audit["effect_materials"] >= len(fx_added)
        and audit["video_segments"] == len(msegs)
    )

    rep_dir = out / "工程构建"
    rep_dir.mkdir(parents=True, exist_ok=True)
    (rep_dir / "draft_content_完整工程_明文备份.json").write_bytes(content_path.read_bytes())

    # 交付前路径可移植性审计（PATH_PORTABILITY_V1）——挡住「本机能用、同事必丢」的工程。
    # 实测老工程一次抓出 11 处：BGM/音效全指向 D://work//素材//...，同事机器上没有。
    # 只警告不中断（工程已经注册了，删掉反而让同事更懵），但把结论写进报告，
    # 让汇总里明确标出「这条交付不安全」。
    portability = {"ok": True, "skipped": True}
    try:
        import audit_path_portability as app
        # 构建器拿不到当次的 --images/--videos，改用环境里的素材库根做参照：
        # 只要路径落在批次范围内（含 _素材库）就算可移植
        # 参照目录：当次任务单里记的素材根 + 批次素材库，三者都算「同事拿得到」
        _lib = __import__("os").environ.get("JY_LIB_ROOT", "")
        _inp = (plan.get("inputs") or {})
        portability = app.audit(
            target,
            str(_inp.get("images_root") or ""),
            str(_inp.get("videos_root") or ""),
            [_lib, str(Path(_lib).parent) if _lib else ""])
        portability["skipped"] = False
    except Exception as exc:  # noqa: BLE001
        portability = {"ok": False, "skipped": True,
                       "error": f"{type(exc).__name__}: {exc}"}
    (rep_dir / "路径可移植性审计.json").write_text(
        json.dumps(portability, ensure_ascii=False, indent=2), encoding="utf-8")
    if not portability.get("ok") and not portability.get("skipped"):
        notes.append(f"**交付不安全**：路径可移植性审计未通过（{portability.get('failed')} 处），"
                     f"详见 工程构建/路径可移植性审计.json——同事打开会丢音效/BGM")
    reg_info = {
        "draft_name": name,
        "draft_id": project_id,
        "timeline_id": timeline_id,
        "draft_fold_path": target.as_posix(),
        "draft_root_path": drafts.as_posix(),
        "draft_cover": (target / "draft_cover.jpg").as_posix(),
        "draft_json_file": content_path.as_posix(),
        "tm_duration": full_us,
        "created_at": now_us,
    }
    write_json(rep_dir / "注册信息.json", reg_info)
    report = {
        "ok": bool(audit["ok"]), "draft_name": name, "draft_dir": str(target),
        "final_duration": final, "notes": notes, "audit": audit, "gates": gates,
        "top_title": {"text": top_title, "placeholder": True, "needs_user_confirmation": True},
        "disclaimer": {"text": disclaimer, "placeholder": True, "needs_user_confirmation": True},
        "encryption": "明文工程（pyJianYingDraft 产物）；剪映 11.7 打开保存后会自行加密 "
                      "draft_content.json；不伪造加密、不复制 .recycle_bin 旧密文",
        "motion": {"enabled": bool(cfg), "config": cfg_path.as_posix() if cfg else None,
                   "subtitle_animation": sa or None,
                   "sticker_count": len(stickers),
                   "insert_animation": (cfg.get("insert_animation") if cfg else None),
                   "main_video_motion": (cfg.get("main_video_motion") if cfg else None)},
        "effects": {"requested": [str(x.get("name") if isinstance(x, dict) else x)
                                  for x in fx_conf],
                    "added": fx_added, "skipped": fx_skipped},
        "transition": {"requested": tr_names, "names_from": "cli" if tr_from_cli else "plan",
                       "cut_source": cut_source if (tr_names and cut_us) else "",
                       "cut_points_seconds": [round(v / SEC, 3) for v in sorted(set(cut_us))],
                       "duration_seconds": round(tr_dur, 3) or None,
                       "auto_cut": auto_cut,
                       "subtitle_pool": [round(x, 3) for x in subtitle_cuts],
                       "added": (trans_audit or {}).get("added") or [],
                       "skipped": (trans_audit or {}).get("skipped") or []},
        "deferred": ["剪映 11.7 需目视确认动画资源 ID 能正常显示（来自 pyJianYingDraft 内置元数据）",
                     "顶标题与免责声明文案需团队模板与医疗合规复核"]
                    + ([] if bgm_path else ["BGM 轨未建，交付前必须补"])
                    + ([] if stickers else ["贴纸轨未建（无动效配置）"]),
    }
    (rep_dir / "完整工程构建报告.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # 登记进剪映草稿索引：剪映的草稿列表不是实时扫目录，而是读
    # %LOCALAPPDATA%/JianyingPro/User Data/Projects/com.lveditor.draft/root_meta_info.json。
    # 不登记就得「退出剪映再重进」才看得见（用户 2026-11-25 的疑问）。
    # 失败不阻断出片——最坏也就是回到原来的重启行为。
    try:
        import sync_draft_index as _sdi
        _sy = _sdi.sync(Path(target), int(full_us or 0))
        if _sy.get("ok"):
            notes.append(f"已登记剪映草稿索引（{_sy.get('action')}），下次打开剪映即可见")
        elif _sy.get("running"):
            # 剪映开着时它独占 root_meta_info.json，写完会被内存数据覆写（实测 30s 内消失）。
            # 这条必须如实写，不能让用户以为「切个页面就能看到」。
            notes.append("⚠ 剪映正在运行，草稿索引此刻写不进去（剪映会用内存数据覆写）。"
                         f"请关掉剪映再打开，就能看到「{target.name}」")
        else:
            notes.append(f"草稿索引未登记（{_sy.get('why')}），需关掉剪映重开才可见")
    except Exception as exc:  # noqa: BLE001
        notes.append(f"草稿索引未登记（{type(exc).__name__}），需退出剪映重进才可见")

    return emit({"ok": bool(audit["ok"]), "draft_dir": str(target),
                 "draft_id": project_id, "timeline_id": timeline_id,
                 "tracks": tracks, "audit": audit, "notes": notes,
                 "next": "跑 register_draft.py 注册到剪映首页；再让剪映打开一次（会自动加密）"},
                0 if audit["ok"] else 2)


if __name__ == "__main__":
    sys.exit(main())
