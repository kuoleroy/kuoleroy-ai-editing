#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把剪映素材面板的清单批量缓存成本地可检索的素材库（SYNC_JY_ASSETS_V3）。

为什么这么做
------------
剪映的贴纸 / 滤镜 / 转场 / 特效 / 花字 都不是素材文件，是服务端下发的一条记录：
`resource_id`（滤镜叫 `effect_id`，是同一个数）+ 名称 + 分类 + 封面 + 是否会员。
工程里只写这个 id，剪映打开时自己去 CDN 拉资源包并渲染。
所以「批量缓存」要缓存的不是素材本体，而是**清单**：把这些 id 一次性存到本地，
以后每条片子直接挑 id 写进工程，不必每次开剪映翻面板。

清单从哪来
----------
剪映每打开一次素材面板，就把服务端返回的完整 JSON 写进本机 sqlite 缓存
（`User Data/Cache/ressdk_db/<id>/rp.db` 的 `http_cache` 表，明文）。
本脚本只读这份缓存：不调接口、不逆向签名、不改剪映任何文件。

  前提：在剪映里点开各个面板，**滑到底**（不需要点下载），再回来跑本脚本。
  滑一下 = 触发一次列表接口 = 缓存里多一页 id；点下载只是拉素材包，与本脚本无关。

面板怎么认
----------
同一批接口 `/artist/v1/effect/get_resources_by_category_id_<HEX>_<key>_jianyingpro`
里，`<key>` 是面板/分类标识（default=贴纸、filter=滤镜、effects2=特效…）；
条目里除 `common_attr`/`author` 之外的那个兄弟字段（`sticker`/`filter`/
`special_effect`/`word_art`/`subtitle_template`…）是最可靠的判别依据。
三级识别：判别字段 > URL 里的 key > effect_type 编号。

用法
----
  python sync_jianying_stickers.py --scan                 # 看本机已缓存哪些面板、各多少条
  python sync_jianying_stickers.py --export               # 导出 贴纸库.json（兼容旧流程）
  python sync_jianying_stickers.py --export --all         # 导出 素材库.json（全部面板）
  python sync_jianying_stickers.py --export --panel 滤镜   # 只导某个面板 → 素材库_滤镜.json
  python sync_jianying_stickers.py --export --covers      # 同时下封面图（可视化索引）
  python sync_jianying_stickers.py --pick 重点 箭头 --panel 贴纸   # 按关键词挑素材
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sqlite3
import ssl
import sys
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# ---------------------------------------------------------------- 面板识别表

# 条目里除 common_attr/author 之外的兄弟字段 → 面板名（最可靠）
PANEL_BY_DISCRIMINATOR = {
    "sticker": "贴纸",
    "filter": "滤镜",
    "special_effect": "特效",
    "word_art": "花字",
    "subtitle_template": "字幕模板",
    "transition": "转场",
    "digital_human": "数字人",
    "image": "图片",
    "text": "文字模板",
}

# URL 里 `<key>` → 面板名（没有判别字段时用）
PANEL_BY_KEY = {
    "default": "贴纸",
    "transitions": "转场",
    "filter": "滤镜",
    "effects2": "特效",
    "video-stroke": "特效",
    "gameplay": "玩法",
    "velocity": "玩法",
    "flower": "花字",
    "lyrics": "歌词",
    "pubuliu": "歌词",
    "subtitle-templates": "字幕模板",
    "voice-change": "变声",
    "shuziren2408": "数字人",
    "digital_human": "数字人",
    "ai_painting": "AI绘画",
    "ai_character_background": "AI绘画",
    "complex_video_mask": "蒙版",
    "facial_features": "美颜",
    "face_shape": "美颜",
    "one_click_beauty": "美颜",
    "auto-beauty2": "美颜",
    "skin_management": "美颜",
    "aiavatarmask": "美颜",
    "sticker_collection_cover": "合集封面",
    "sticker_collection_exampleimage": "合集封面",
}

# effect_type 编号兜底。老格式面板（get_panel_info，category_resources）没有判别
# 字段也没有 URL key，只能靠这个编号；下面的名字是逐条看条目名归纳出来的。
PANEL_BY_ETYPE = {
    1: "花字",
    2: "贴纸",
    7: "特效",
    9: "合集封面",
    10: "字体",          # 拾肆手写 / 山海手记 / 剪映清风
    11: "音色",          # 真人播客女 / 台湾腔甜妹 / 新闻女主播
    12: "滤镜",
    13: "组合动画",      # 拖影放大 / 模糊缩小 / 震波
    18: "文字动画",      # 粒子划入 / 打字光标 / 渐显
    19: "转场",
    20: "美颜",          # 小脸 / 窄脸 / V脸
    22: "美妆",          # 派对微醺 / 原生 / 甜心芭比
    23: "美体",          # 天鹅颈 / 瘦手臂 / 直角肩
    24: "美颜",          # 磨皮 / 美白 / 白牙
    26: "变声",
    27: "贴纸合集",      # 招财进宝-春节 / 冬奥 / 订阅-NEWS
    28: "蒙版",          # 线性 / 镜面 / 圆形
    29: "特效",          # 外发光 / 轮廓光 / DeepGlow
    34: "文字模板",      # 背景装饰37 / 会话59
    35: "入场动画",      # 弹簧 / 滑动 / 旋出
    36: "混合模式",      # 变暗 / 滤色 / 正片叠底
    37: "运镜",          # 蒙太奇 / 英雄时刻 / 子弹时间
    38: "特效",          # 单层描边 / 虚线描边 / 撕纸描边
    46: "AI绘画",
    47: "玩法",
    48: "字幕模板",
    49: "文字模板",      # 标题59 / 会话101
    58: "数字人",
    61: "曲线",          # 缓入 / 二次方缓入
    62: "内部算法",      # custom_lockon / LensLock_*
    63: "内部算法",      # SmartMotionI/II
    64: "打光",          # 氛围暖光 / 温柔面光 / 霓虹双色
    69: "面具",
    92: "纹理",          # 纸张褶皱 / PS网格 / 金属质感
    94: "内部算法",      # matting_config
    144: "调色",
    162: "AI风格",       # 黏土风 / 油画风 / 赛博朋克
    215: "歌词",
    221: "数字人",
}

# 这些面板不是「可直接写进工程的一条素材」，默认不导出
UNUSABLE_PANELS = {"合集封面", "贴纸合集", "内部算法"}

STICKER_EFFECT_TYPES = {2}
STICKER_PANEL = "贴纸"

DB_GLOBS = [
    r"C:\Users\*\AppData\Local\JianyingPro\User Data\Cache\ressdk_db\*\rp.db",
    r"D:\Users\*\AppData\Local\JianyingPro\User Data\Cache\ressdk_db\*\rp.db",
    r"C:\Users\*\AppData\Local\JianyingPro\User Data\Cache\ressdk_db\*\*.db",
]

ARTIST_CACHE_GLOBS = [
    r"C:\Users\*\AppData\Local\JianyingPro\User Data\Cache\artistEffect\*",
    r"D:\Users\*\AppData\Local\JianyingPro\User Data\Cache\artistEffect\*",
]

ASSETS = Path(__file__).resolve().parent.parent / "assets"
STICKER_OUT = ASSETS / "贴纸库.json"
ALL_OUT = ASSETS / "素材库.json"
COVER_DIR = ASSETS / "贴纸封面"


def jianying_cache_roots() -> list[Path]:
    """本机剪映的 `User Data` 目录（贴纸面板 / 音效缓存都在这下面）。

    统一走 `pathportable.user_data_roots()`：`JIANYING_CACHE_ROOT` 填
    `...\\JianyingPro` / `...\\JianyingPro\\User Data` / `...\\User Data\\Cache` 都认，
    和音乐脚本共用同一套语义（以前两边要的层级不一样，同一个路径一个能用一个不能）。
    """
    import pathportable as pp

    return pp.user_data_roots()


def _db_candidates() -> list[Path]:
    out: list[Path] = []
    for root in jianying_cache_roots():
        base = root / "Cache" / "ressdk_db"
        try:
            for sub in base.glob("*"):
                if sub.is_dir():
                    out.extend(sub.glob("*.db"))
        except OSError:
            continue
    for g in DB_GLOBS:          # 兜底：老版本可能不在这套路径下
        out.extend(Path(p) for p in glob.glob(g))
    return out


def find_dbs() -> list[Path]:
    seen, uniq = set(), []
    for p in _db_candidates():
        try:
            if not p.is_file():
                continue
            rp = p.resolve()
        except OSError:
            continue
        if rp not in seen:
            seen.add(rp)
            uniq.append(rp)
    return uniq


def iter_panels(db: Path):
    """逐条产出 (url, data)。只读，不改缓存。

    剪映两种返回格式都有：
      A. 老格式 `data.category_resources`：以分类为键的字典，分类名在同条
         `data.categories` 里（字体/花字/特效等面板）
      B. 新格式 `data.effect_item_list`：扁平列表，**没有分类字段**，分类只能从
         URL 里 `get_resources_by_category_id_<HEX>_<key>_<app>` 反推
    """
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return
    try:
        for url, body in con.execute("select url, response_body from http_cache"):
            if not body:
                continue
            try:
                j = json.loads(body)
            except Exception:  # noqa: BLE001
                continue
            d = j.get("data")
            if not isinstance(d, dict):
                continue
            if d.get("category_resources") or d.get("effect_item_list"):
                yield url or "", d
    except sqlite3.Error:
        return
    finally:
        con.close()


def category_key_of(url: str) -> str:
    """从 `..._get_resources_by_category_id_<HEX>_<key>_jianyingpro` 里取出 key。

    注意 key 里可能有下划线（ai_painting、voice-change、digital_human），
    第一版只写了 `[a-z0-9-]` 就把 ai_painting 那 400 多条全丢了。
    """
    m = re.search(r"get_resources_by_category_id_[0-9A-Fa-f]{16,}_([A-Za-z0-9_\-]+?)_jianyingpro",
                  url)
    if m:
        return m.group(1)
    m = re.search(r"get_resources_by_category_id_[0-9A-Fa-f]{16,}_([A-Za-z0-9_\-]+?)_", url)
    return m.group(1) if m else ""


def discriminator_of(item: dict) -> str:
    """条目里那个「兄弟字段」的名字，就是面板类型（sticker/filter/…）。"""
    for k in item:
        if k in PANEL_BY_DISCRIMINATOR:
            return k
    return ""


def classify(item: dict, url_key: str, etype: int) -> tuple[str, str]:
    """返回 (面板名, 判别来源)。三级：判别字段 > URL key > effect_type。"""
    disc = discriminator_of(item)
    if disc:
        return PANEL_BY_DISCRIMINATOR[disc], "disc"
    if url_key in PANEL_BY_KEY:
        return PANEL_BY_KEY[url_key], "url"
    if etype in PANEL_BY_ETYPE:
        return PANEL_BY_ETYPE[etype], "etype"
    return "其他", "none"


def local_cached_index() -> dict[str, Path]:
    """本机已经下载过的贴纸资源包：Cache/artistEffect/<resource_id>/。

    有本地包不代表能离线用（工程里写的仍是 resource_id），但它能让 --pick
    先看到「这台机器已经预览过」的贴纸，也方便做封面兜底。
    """
    out: dict[str, Path] = {}
    for root in jianying_cache_roots():
        for d in (root / "Cache" / "artistEffect").glob("*"):
            if d.is_dir() and d.name.isdigit():
                out.setdefault(d.name, d)
    for g in ARTIST_CACHE_GLOBS:          # 兜底
        for d in glob.glob(g):
            p = Path(d)
            if p.is_dir() and p.name.isdigit():
                out.setdefault(p.name, p)
    return out


def _vip_of(ca: dict) -> bool:
    try:
        return bool(json.loads((ca.get("business_info") or {}).get("json_str")
                               or "{}").get("is_vip"))
    except Exception:  # noqa: BLE001
        return "vip" in str(ca.get("business_info") or "").lower()


def harvest(db_list: list[Path]):
    """汇总所有面板条目，按 resource_id 去重。

    返回 (items, panels_seen, sticker_like)
    """
    items: dict[str, dict] = {}
    panels = 0
    sticker_like = 0
    cat_names: dict[str, str] = {}   # category_id -> 中文名（跨库汇总）
    for db in db_list:
        for url, d in iter_panels(db):
            panels += 1
            cats = {str(c.get("category_key") or c.get("category_id")): c
                    for c in (d.get("categories") or [])}
            for k, c in cats.items():
                nm = c.get("category_name")
                if nm:
                    cat_names.setdefault(k, nm)

            key_from_url = category_key_of(url)

            # 统一成 [(category_id, category_name, item_list), ...]
            buckets = []
            if d.get("category_resources"):
                for cid, bucket in (d.get("category_resources") or {}).items():
                    if not isinstance(bucket, dict):
                        continue
                    cat = cats.get(str(cid)) or {}
                    buckets.append((str(cid), cat.get("category_name") or "",
                                    bucket.get("effect_item_list") or []))
            else:
                buckets.append((key_from_url, cat_names.get(key_from_url, ""),
                                d.get("effect_item_list") or []))

            for cid, cat_name, lst in buckets:
                for e in lst:
                    if not isinstance(e, dict):
                        continue
                    ca = e.get("common_attr") or {}
                    rid = str(ca.get("id") or ca.get("effect_id") or "")
                    if not rid:
                        continue
                    try:
                        et = int(ca.get("effect_type"))
                    except (TypeError, ValueError):
                        et = -1
                    panel, src = classify(e, key_from_url, et)
                    is_sticker = panel == STICKER_PANEL
                    if is_sticker:
                        sticker_like += 1
                    if rid in items:
                        continue
                    cu = ca.get("cover_url") or {}
                    row = {
                        "resource_id": rid,
                        "name": ca.get("title") or "",
                        "panel": panel,
                        "effect_type": et,
                        "category_id": cid,
                        "category_name": cat_name,
                        "panel_key": key_from_url,
                        "cover": cu.get("static_img") or cu.get("small") or "",
                        "is_vip": _vip_of(ca),
                        "is_sticker": is_sticker,
                        "usable": panel not in UNUSABLE_PANELS,
                        "classified_by": src,
                    }
                    # 花字/字幕模板自带依赖（字体、文字样式），施工时要一起写
                    st = e.get("subtitle_template") or {}
                    if st.get("depend_resource_list"):
                        row["depend"] = [
                            {"type": x.get("type"), "resource_id": str(x.get("resource_id"))}
                            for x in st["depend_resource_list"][:6]
                        ]
                    items[rid] = row
    return items, panels, sticker_like


def panel_stats(items: dict) -> list[tuple[str, int, int]]:
    """[(面板, 条目数, VIP数)]，按条目数降序。"""
    cnt = Counter()
    vip = Counter()
    for x in items.values():
        cnt[x["panel"]] += 1
        if x["is_vip"]:
            vip[x["panel"]] += 1
    return [(p, n, vip[p]) for p, n in cnt.most_common()]


def scan(items: dict, panels: int, sticker_like: int) -> None:
    print(f"解析面板响应 {panels} 个，去重条目 {len(items)} 条")
    stats = panel_stats(items)
    print(f"\n{'面板':10s} {'条目':>6s} {'VIP':>6s}  说明")
    for p, n, v in stats:
        note = "← 合集封面/示例图，不导出" if p in UNUSABLE_PANELS else ""
        print(f"{p:10s} {n:6d} {v:6d}  {note}")
    if not stats:
        print("⚠ 没有发现任何素材面板数据 —— 请先在剪映里点开面板再跑本脚本。")
        return
    by_src = Counter(x["classified_by"] for x in items.values())
    print(f"\n识别方式：判别字段 {by_src.get('disc', 0)}，URL {by_src.get('url', 0)}，"
          f"effect_type {by_src.get('etype', 0)}，未识别 {by_src.get('none', 0)}")

    stickers = [x for x in items.values() if x["is_sticker"]]
    if stickers:
        print(f"\n✅ 贴纸 {len(stickers)} 个（VIP {sum(1 for x in stickers if x['is_vip'])}）")
        for x in stickers[:8]:
            print(f"  {x['resource_id']:20s} {x['name'][:16]:18s} "
                  f"{'VIP' if x['is_vip'] else '免费'}")

    for p in ("滤镜", "转场", "特效", "花字"):
        rows = [x for x in items.values() if x["panel"] == p]
        if rows:
            print(f"\n{p} {len(rows)} 个，样例：")
            for x in rows[:5]:
                print(f"  {x['resource_id']:20s} {x['name'][:16]:18s} "
                      f"{'VIP' if x['is_vip'] else '免费'}")


def download_covers(items: list[dict], workers: int = 12, insecure: bool = False) -> int:
    COVER_DIR.mkdir(parents=True, exist_ok=True)
    # 默认走完整证书校验。之前这里无条件 check_hostname=False + CERT_NONE，
    # 等于所有封面下载都不验证书（CVSS 5.9）。剪映封面是 https 公网图，
    # 正常网络不需要降级；只有自签代理等特殊环境才用 --insecure 显式打开。
    ctx = ssl.create_default_context()
    if insecure:
        print("WARNING: --insecure 已关闭 TLS 证书校验，仅在可信网络/自签代理下使用")
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    todo = [x for x in items if x.get("cover") and
            not (COVER_DIR / f"{x['resource_id']}.png").exists()]
    print(f"封面待下载 {len(todo)} 张（已存在 {len(items) - len(todo)} 张跳过）")
    done = [0]

    def one(it):
        try:
            req = urllib.request.Request(it["cover"], headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=25, context=ctx) as r:
                data = r.read()
            (COVER_DIR / f"{it['resource_id']}.png").write_bytes(data)
            it["cover_local"] = (COVER_DIR / f"{it['resource_id']}.png").as_posix()
            done[0] += 1
        except Exception:  # noqa: BLE001
            it["cover_local"] = ""

    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, todo))
    print(f"封面下载完成 {done[0]}/{len(todo)} → {COVER_DIR}")
    return done[0]


def export(items: dict, out: Path, panel: str = "", all_panels: bool = False,
           slim: bool = False) -> dict:
    local = local_cached_index()
    pool = list(items.values())
    if panel:
        pool = [x for x in pool if x["panel"] == panel]
    elif all_panels:
        pool = [x for x in pool if x["usable"]]
    else:
        pool = [x for x in pool if x["is_sticker"]]
    for x in pool:
        p = local.get(x["resource_id"])
        x["cached_locally"] = bool(p)
        if p:
            png = sorted(p.rglob("singleImage.png")) + sorted(p.rglob("SequenceMap.png"))
            x["local_preview"] = png[0].as_posix() if png else ""
    if slim:
        # 封面是带签名的临时直链（x-expires），过期即失效，随包分发没有意义；
        # 精简版只留「写工程 / 挑素材」需要的字段。
        keep = {"resource_id", "name", "panel", "effect_type", "category_name",
                "is_vip", "cached_locally"}
        for x in pool:
            for k in list(x):
                if k not in keep:
                    x.pop(k, None)

    is_sticker_lib = (not panel and not all_panels)
    payload = {
        "version": "SYNC_JY_STICKERS_V2" if is_sticker_lib else "SYNC_JY_ASSETS_V3",
        "source": "剪映本地面板缓存（ressdk_db/rp.db → http_cache）",
        "captured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "note": "resource_id 供 pyJianYingDraft 的 StickerSegment / add_filter 使用；"
                "剪映打开工程时自行下载渲染，不随本技能包分发任何素材本体",
        "count": len(pool),
        "items": sorted(pool, key=lambda x: (x.get("panel", ""), x["category_name"], x["name"])),
    }
    if not is_sticker_lib:
        # 面板统计只算真正写进这份文件的，别把剔除的合集封面算进去
        payload["panels"] = dict(Counter(x["panel"] for x in pool).most_common())
        payload["usage"] = {
            "贴纸": "贴纸与动效配置.json → stickers[].resource_id",
            "滤镜": "剪辑任务单.json → filter.type（或用 effect_id 直调 add_filter）",
            "转场": "素材库_转场.json 取 resource_id 写 transition",
            "特效": "素材库_特效.json 取 resource_id 写 video_effect",
            "花字": "素材库_花字.json，需连同 depend 里的字体一起写",
        }

    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        bak_dir = out.parent.parent / "_backup"
        bak_dir.mkdir(parents=True, exist_ok=True)
        keep_path = bak_dir / out.name
        out.replace(keep_path)
        print(f"旧库已备份 → _backup/{keep_path.name}")
    # 上万条时缩进排版会让文件涨到 3MB，改成紧凑写，体积降到三分之一
    if len(pool) > 3000:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    out.write_text(text, encoding="utf-8")
    vip = sum(1 for x in pool if x["is_vip"])
    cached = sum(1 for x in pool if x.get("cached_locally"))
    print(f"已导出 {out}（{len(pool)} 条，VIP {vip}，本机已预览 {cached}）")
    # 自动并入共享索引（同事只要给提示词，命令都不用手敲）
    try:
        import index_store as _ix
        _ix.auto_share(["贴纸库.json"])
    except Exception:  # noqa: BLE001
        pass
    return payload


def pick(items: dict, words: list[str], panel: str = "", limit: int = 12) -> None:
    pool = [x for x in items.values() if x["usable"]]
    if panel:
        pool = [x for x in pool if x["panel"] == panel]
    else:
        pool = [x for x in pool if x["is_sticker"]]
    scope = panel or "贴纸"
    print(f"在 {len(pool)} 个「{scope}」里按关键词搜：")
    for w in words:
        hit = [x for x in pool if w in x["name"]]
        print(f"\n「{w}」命中 {len(hit)} 条")
        for x in hit[:limit]:
            flag = "VIP" if x["is_vip"] else "免费"
            print(f"  {x['resource_id']:20s} {x['name'][:18]:20s} {flag}")


def suggest(items: dict, text: str, n: int = 2) -> list[dict]:
    """给一句文案，挑 n 个语义对得上的贴纸。

    名字是中文的，所以直接按语义族命中，比英文别名可靠：
    「少碰 / 别吃 / 误区」→ 叉号、禁止、问号；「重点 / 注意」→ 箭头、感叹号。
    """
    FAMILIES = [
        (("少碰", "别吃", "不要", "误区", "错误", "错的", "假的", "别信", "不能"),
         ("叉号", "打叉", "红叉", "错误", "禁止", "问号", "疑惑", "拒绝", "摇头", "不行")),
        (("重点", "注意", "关键", "记住", "划重点", "一定"),
         ("箭头", "感叹号", "重点", "提示", "指引", "标记", "注意")),
        (("涨", "增加", "上升", "升高", "越来越多"),
         ("上升", "上涨", "向上", "增长")),
        (("少", "降", "减少", "下降", "低", "少吃"),
         ("下降", "降低", "向下", "减少")),
        (("钱", "省", "便宜", "划算", "优惠", "性价比"),
         ("省", "划算", "优惠", "便宜", "价格", "红包")),
        (("好", "对", "正确", "推荐", "可以", "有效"),
         ("对号", "打勾", "点赞", "推荐", "不错")),
        (("关注", "收藏", "点赞", "转发", "评论"),
         ("关注", "收藏", "点赞")),
        (("分钟", "小时", "倒计时", "计时", "几点"),
         ("时钟", "时间", "计时", "倒计时")),
        (("热", "火", "爆", "抢", "卖"),
         ("热卖", "火爆", "爆炸", "爆款", "抢")),
    ]
    pool = [x for x in items.values() if x["is_sticker"]]

    def score(it: dict) -> int:
        s = 0
        name = it["name"]
        for trig, kws in FAMILIES:
            if any(t in text for t in trig):
                s += sum(3 for k in kws if len(k) >= 2 and k in name)
        # 名字太长多是营销合集贴纸，语义不够准，压一压
        if len(name) > 12:
            s -= 2
        return s

    ranked = sorted(((score(x), -len(x["name"]), x) for x in pool), key=lambda p: (-p[0], p[1]))
    out = [x for sc, _, x in ranked if sc > 0][:n]
    print(f"\n文案：{text}")
    if not out:
        print("  没命中语义族，建议直接用 --pick 关键词手挑")
        return []
    for x in out:
        flag = "VIP" if x["is_vip"] else "免费"
        print(f"  → {x['resource_id']:20s} {x['name'][:20]:22s} {flag}")
    return out


def _rows_from_spec(spec_path: Path) -> list:
    """把各种字幕清单形态统一成 [(text, t), ...]。

    实测踩过的坑：真实清单是 `{"meta": ..., "events": [{text,start,end}, ...]}`，
    旧版直接 for 一个 dict，把**键名**当句子（"m"/"e"），结果 0 个贴纸，
    还把同目录的 贴纸与动效配置.json 静默覆盖成空的。
    所以这里既认 list，也认 dict 里的 events / items / segments / subtitles。
    """
    raw = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    rows_raw = raw
    if isinstance(raw, dict):
        rows_raw = []
        for key in ("events", "items", "segments", "subtitles", "字幕"):
            if isinstance(raw.get(key), list):
                rows_raw = raw[key]
                break
    out = []
    for r in rows_raw:
        if isinstance(r, dict):
            text = str(r.get("text") or r.get("content") or "").strip()
            t = r.get("t")
            if t is None:
                t = r.get("start")
        elif isinstance(r, (list, tuple)) and r:
            text = str(r[0]).strip()
            t = r[1] if len(r) > 1 else None
        else:
            continue
        if text:
            out.append((text, t))
    return out


def plan(items: dict, spec_path: Path, duration: float = 2.2,
         scale: float = 0.42, max_stickers: int = 10) -> int:
    """按字幕清单产出 stickers[]，写到同目录 贴纸与动效配置.json。

    写出的贴纸**只带 resource_id**（剪映原生），不带 file —— 本地透明 PNG 不是
    剪映素材库贴纸，打开工程看不到成品效果（用户 2026-11-13 反馈）。

    密度：语义命中的句子按时间**均匀抽样**到 max_stickers 条（默认 10 条），
    不做逐句贪心（那样会全堆在前半段），并保证前后不重叠 ——
    同轨重叠哪怕 0.012s 都会让工程构建抛 SegmentOverlap。
    解析不出条目时直接报错返回，**不写任何文件**。
    """
    rows = _rows_from_spec(spec_path)
    if not rows:
        print(f"\n解析不出字幕条目：{spec_path}\n"
              f"  认的格式：[{{\"text\":..., \"t\":...}}]，"
              f"或 {{\"events\":[{{\"text\":..., \"start\":...}}]}}。未写任何文件。")
        return 2

    cands = []
    for text, t in rows:
        got = suggest(items, text, 2)   # 多备一个不同 id，防止同一张贴纸几秒内重复出现
        if got:
            cands.append((text, t, got))
    if not cands:
        print(f"\n{len(rows)} 条字幕没有一条命中贴纸语义族，未写任何文件。\n"
              f"  改用 --pick 关键词手挑，例如 --pick 重点 箭头 打叉。")
        return 3

    if max_stickers > 0 and len(cands) > max_stickers:
        step = len(cands) / float(max_stickers)
        picked = [cands[min(len(cands) - 1, int(i * step))] for i in range(max_stickers)]
    else:
        picked = cands

    out, last_end, recent = [], -1e9, []
    for i, (text, t, options) in enumerate(picked):
        if t is None:
            t = 1.0 + i * 3.5
        t = float(t)
        if t < last_end + 0.05:
            continue
        # 同一张贴纸 8 秒内不重复出现（连着两个「重点提示」看着像卡带），换备选 id
        x = next((c for c in options
                  if not any(rid == c["resource_id"] and abs(t - tt) < 8.0
                             for tt, rid in recent)), None)
        if x is None:
            continue
        out.append({
            "index": i + 1,
            "t": round(t, 2),
            "duration": duration,
            "resource_id": x["resource_id"],
            "name": x["name"],
            "kind": "jianying",
            "side": "right" if i % 2 == 0 else "left",
            "scale": scale,
            "transform_x": 0.22 if i % 2 == 0 else -0.22,
            "transform_y": 0.12 - (i % 3) * 0.05,
            "semantic_anchor": text[:24],
            "animation": "弹近",
            "animation_duration": "0.30s",
            "bounce_keyframes": [["0s", scale * 0.58], ["0.15s", scale * 1.18],
                                 ["0.30s", scale]],
            "volume": 0,
        })
        last_end = t + duration
        recent.append((t, x["resource_id"]))

    payload = {
        "version": "MOTION_STICKER_V1",
        "sticker_source": "剪映原生贴纸（resource_id，来源 assets/贴纸库.json，剪映打开工程时自行下载渲染）",
        "note": "只写 resource_id，不要改成 file：本地 PNG 不是剪映素材库贴纸，打开工程看不到成品效果。",
        "stickers": out,
    }
    dest = Path(spec_path).with_name("贴纸与动效配置.json")
    dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已写 {dest}（{len(out)} 个剪映原生贴纸，命中候选 {len(cands)} 条）")
    return 0


def load_library(path: Path) -> dict[str, dict]:
    """读随包分发的清单（素材库.json 或 贴纸库.json），给没有剪映缓存的机器用。"""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for x in raw.get("items") or []:
        rid = str(x.get("resource_id") or "")
        if not rid:
            continue
        x.setdefault("panel", STICKER_PANEL)
        # 素材库.json 里每条自带 panel，贴纸库.json 没有 → 才默认贴纸
        x["is_sticker"] = x["panel"] == STICKER_PANEL
        x.setdefault("effect_type", 2 if x["is_sticker"] else -1)
        x.setdefault("is_vip", False)
        x.setdefault("category_name", "")
        x.setdefault("usable", True)
        out[rid] = x
    return out


def load_snapshot() -> tuple[dict, Path | None]:
    """没有本机缓存时的兜底：优先全量素材库.json，没有再退贴纸库.json。"""
    for path in (ALL_OUT, STICKER_OUT):
        lib = load_library(path)
        if lib:
            return lib, path
    return {}, None


def snapshot_age_days(path: Path) -> int:
    """快照采集于几天前（用于提示「该重新导一次了」）。"""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        t = time.mktime(time.strptime(str(raw.get("captured_at"))[:19], "%Y-%m-%d %H:%M:%S"))
        return max(0, int((time.time() - t) // 86400))
    except Exception:  # noqa: BLE001
        return -1


def describe_env() -> str:
    """一句话说明本机剪映在哪、能扫到几个缓存库（同事排障先看这个）。"""
    roots = jianying_cache_roots()
    if not roots:
        return ("没找到剪映 User Data 目录（找过 %LOCALAPPDATA%、各盘 Users\\*\\AppData\\Local）。"
                "剪映没装、装在别的盘、或换了缓存位置时，设 JIANYING_CACHE_ROOT 指向 "
                "`...\\JianyingPro\\User Data`。")
    return "剪映 User Data：" + "，".join(str(r) for r in roots)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan", action="store_true")
    ap.add_argument("--export", action="store_true")
    ap.add_argument("--covers", action="store_true", help="同时下载封面图做可视化索引")
    ap.add_argument("--pick", nargs="*", default=None, help="按关键词推荐")
    ap.add_argument("--suggest", default="", help="给一句文案，自动挑语义匹配的贴纸")
    ap.add_argument("--plan", default="", help="按字幕清单 json 直接产出 stickers[] 配置")
    ap.add_argument("--max-stickers", type=int, default=10,
                    help="--plan 最多出多少个贴纸（默认 10，按时间均匀抽样）")
    ap.add_argument("--panel", default="", help="只处理某个面板（贴纸/滤镜/转场/特效/花字…）")
    ap.add_argument("--effect-type", default="", help="只导出指定 effect_type（旧参数）")
    ap.add_argument("--only-sticker", action="store_true", help="（默认行为，保留兼容）")
    ap.add_argument("--all", action="store_true", help="导出全部面板（素材库.json）")
    ap.add_argument("--slim", action="store_true",
                    help="精简版：去掉会过期的封面直链，包体减半（随技能包分发用这个）")
    ap.add_argument("--out", default="", help="输出路径（默认贴纸库.json / 素材库.json）")
    ap.add_argument("--insecure", action="store_true",
                    help="关闭 TLS 证书校验（仅自签代理等特殊环境；默认校验）")
    args = ap.parse_args()

    dbs = find_dbs()
    items: dict = {}
    panels = 0
    sticker_like = 0
    used_snapshot = False
    if dbs:
        print(f"缓存库 {len(dbs)} 个：" + "，".join(
            f"{d.parent.name}({d.stat().st_size // 1048576}MB)" for d in dbs))
        items, panels, sticker_like = harvest(dbs)
    else:
        print(describe_env())

    if not items:
        lib, snap = load_snapshot()
        if not lib:
            print("未找到剪映缓存库，也没有随包清单。确认剪映已安装、面板至少滑过一次。")
            return 2
        items = lib
        sticker_like = sum(1 for x in lib.values() if x["is_sticker"])
        used_snapshot = True
        print(f"本机没有面板数据，改用随包清单 assets/{snap.name}：{len(lib)} 条，"
              f"采集于 {snapshot_age_days(snap)} 天前。")
        print("想拿到最新素材：在本机剪映里把各面板滑到底，再重跑本脚本即可覆盖。")

    if args.scan or not any([args.export, args.pick, args.suggest, args.plan]):
        scan(items, panels, sticker_like)
    if args.pick is not None:
        pick(items, args.pick or [], args.panel)
    if args.suggest:
        suggest(items, args.suggest)
    if args.plan:
        rc = plan(items, Path(args.plan), max_stickers=args.max_stickers)
        if rc:
            return rc

    if args.export:
        if args.effect_type:
            pool = {k: v for k, v in items.items()
                    if str(v["effect_type"]) == args.effect_type}
        elif args.panel:
            pool = {k: v for k, v in items.items() if v["panel"] == args.panel}
            if not pool:
                print(f"\n没有「{args.panel}」面板数据。先看 --scan 里有哪些面板名字。")
                return 3
        else:
            pool = items
        if not pool:
            print("\n没有面板数据：请先在剪映里点开面板滑到底，再重跑 --export。")
            return 3
        if args.out:
            out = Path(args.out)
        elif args.panel:
            out = ASSETS / f"素材库_{args.panel}.json"
        elif args.all or args.effect_type:
            out = ALL_OUT
        else:
            out = STICKER_OUT
        if args.covers:
            tmp = [x for x in pool.values() if x.get("cover")]
            download_covers(tmp, insecure=bool(getattr(args, "insecure", False)))
        if used_snapshot:
            print("⚠ 当前数据来自随包清单快照，导出的只是这份快照的副本；"
                  "要更新请先在本机剪映里滑面板。")
        export(pool, out, args.panel, args.all or bool(args.effect_type), args.slim)
    return 0


if __name__ == "__main__":
    sys.exit(main())
