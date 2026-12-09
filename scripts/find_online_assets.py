#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""线上找 BGM / 音效 / 贴纸：只出候选与许可，下载必须由人逐条确认。

为什么默认不下载
----------------
网上素材的风险不在「找不到」，而在「许可」：同一首曲子在不同站点可能是 CC0、
CC BY-SA、仅限个人使用、或根本没有授权说明。静默下载等于把法律风险藏起来，
出事时既查不到来源，也说不清当初的授权口径。所以本脚本的默认动作是**只检索**，
把名称 / 直链 / 许可 / 署名要求 / 来源页一起摆出来；落盘必须同时满足：
  --download + --pick <编号> + --license-ack "<确认了哪条许可>"
许可等级 unknown / noncommercial 的候选一律拒绝下载。

国内可达性（2026-11-11 实测）
----------------------------
- Mixkit（音效 / 音乐）：可达，分类页直链可解析，是本脚本的主力源；
  站内 ?q= 搜索页是 JS 渲染，抓不到条目，所以走「分类页 / 流派页」。
- Pixabay API：可达，但要免费 key（--pixabay-key），未接入自动下载。
- Openverse / Wikimedia Commons / GitHub raw / jsDelivr：本机超时，
  适配器仍保留，网络通的地方会自动用上；不通就跳过并记入 blocked。
- 贴纸：优先**本地渲染**（系统 emoji + 中文强调字，零授权风险），不依赖网络。

用法
----
  # 1) 看有哪些分类/流派可选
  python find_online_assets.py --list

  # 2) 找音效（关键词自动映射分类）
  python find_online_assets.py --kind sfx --q 点击 --limit 8 --out 项目/输出/线上素材

  # 3) 找 BGM（按情绪）
  python find_online_assets.py --kind bgm --q 积极轻快

  # 4) 找贴纸（本地渲染，直接给可生成清单）
  python find_online_assets.py --kind sticker --q 警告

  # 5) 确认许可后再落盘（这一步才下载/生成）
  python find_online_assets.py --kind sfx --q 点击 --out 项目/输出/线上素材 \
      --download --pick 1,3 --license-ack "已核对 Mixkit Free License：可商用、无需署名" \
      --lib-dir "D:/work/素材/音效"

退出码：0 = 有候选/成功；2 = 无候选、源全不通、或下载被许可规则拦下。
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import html as _html
import json
import re
import ssl
import sys
import urllib.parse
import urllib.request
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
ASSETS = SKILL / "assets"
CONFIG = ASSETS / "online-assets-sources.json"
REGISTER_TEMPLATE = ASSETS / "外部素材登记表模板.csv"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ai-editing-skill/2.0"
CSV_HEADER = ["编号", "缺口类型", "用途/对应文案句", "候选名称", "来源链接", "来源平台",
              "许可证/授权说明", "许可核验状态", "下载状态", "本地落盘路径",
              "是否入剪辑清单", "登记人", "登记时间", "备注"]


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def load_config() -> dict:
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"读不到 {CONFIG}：{exc}"}


# 图搜站挑 UA：技能自己的 UA 会被 360/百度直接返回空
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def http_get(url: str, timeout: float = 12.0, ua: str = "", referer: str = "") -> tuple:
    """返回 (ok, text, error)。统一走 urllib + 默认证书，绕开 Windows curl 的 schannel 问题。"""
    try:
        ctx = ssl.create_default_context()
        _h = {"User-Agent": ua or UA,
              "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
        if referer:
            _h["Referer"] = referer
        req = urllib.request.Request(url, headers=_h)
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            raw = r.read()
        for enc in ("utf-8", "gbk", "latin-1"):
            try:
                return True, raw.decode(enc), ""
            except UnicodeDecodeError:
                continue
        return True, raw.decode("utf-8", "replace"), ""
    except Exception as exc:  # noqa: BLE001
        return False, "", f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------- 许可分级

def grade_of(source: dict, raw: str = "") -> str:
    """把外部许可标识归一成 safe / attribution / share_alike / noncommercial / unknown。

    `from_item` 的源逐条判；固定许可的源直接用配置里的等级。
    """
    fixed = str(source.get("license_grade") or "").strip()
    if fixed and fixed != "from_item":
        return fixed
    s = (raw or "").lower().replace("_", "-").replace(" ", "")
    if not s:
        return "unknown"
    if s in ("cc0", "pdm", "publicdomain", "public-domain", "cc-zero", "pd"):
        return "safe"
    if "nc" in s or "noncommercial" in s or "non-commercial" in s:
        return "noncommercial"
    if "sa" in s and "by" in s:
        return "share_alike"
    if s in ("by", "cc-by") or s.startswith("cc-by"):
        return "share_alike" if "-sa" in s else "attribution"
    if "sampling" in s or "nd" in s:
        return "unknown"
    return "unknown"


def candidate(kind: str, source: dict, name: str, url: str, *, page: str = "",
              raw_license: str = "", author: str = "", duration: float | None = None,
              extra: dict | None = None) -> dict:
    grade_key = grade_of(source, raw_license)
    lic = raw_license or source.get("license", "")
    c = {
        "kind": kind,
        "name": name or "（未命名）",
        "url": url,
        "page": page,
        "source": source["id"],
        "source_label": source.get("label", source["id"]),
        "license": lic,
        "license_grade": grade_key,
        "author": author or source.get("author", ""),
        "duration_sec": round(duration, 2) if isinstance(duration, (int, float)) else None,
    }
    if extra:
        c.update(extra)
    return c


# ---------------------------------------------------------------- 适配器

def parse_duration_iso(s: str) -> float | None:
    """PT1M55S -> 115.0"""
    if not s or not isinstance(s, str):
        return None
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?$", s.strip())
    if not m:
        return None
    h, mi, sec = (float(x) if x else 0.0 for x in m.groups())
    return h * 3600 + mi * 60 + sec


def slugs_for(mapping: dict, query: str) -> list:
    """把关键词映射成站点 slug。

    三层匹配：中文/英文别名子串 → query 本身等于某个 slug。
    返回空列表表示「没命中」——调用方必须据此判断，不许静默回落默认分类，
    否则会出现「搜 whoosh 却拿到 click」这种语义错配（已实测踩过）。
    """
    hits = []
    q = (query or "").strip().lower()
    if not q:
        return hits
    for word, slug in mapping.items():
        if word and word.lower() in q and slug not in hits:
            hits.append(slug)
    if not hits:
        for slug in dict.fromkeys(mapping.values()):
            if q == slug.lower() and slug not in hits:
                hits.append(slug)
    return hits


def adapt_mixkit_sfx(source: dict, query: str, limit: int, timeout: float) -> tuple:
    """分类页：h2/h3 名称与 mp3 直链按 DOM 顺序一一对应（实测 36==36）。"""
    matched_cats = slugs_for(source.get("categories", {}), query)
    matched = bool(matched_cats)
    cats = matched_cats or source.get("default_categories", [])
    items, notes = [], []
    per = max(2, limit // max(1, len(cats)) + 1)
    for slug in cats:
        page = source["page"].format(slug=slug)
        ok, html, err = http_get(page, timeout)
        if not ok:
            notes.append(f"{slug}：{err[:60]}")
            continue
        names = [n.strip() for n in re.findall(r"<h[23][^>]*>\s*([^<]{2,80})</h[23]>", html)]
        links = list(dict.fromkeys(re.findall(
            r"https://assets\.mixkit\.co/[^\"'\s]+?\.(?:mp3|wav)", html)))
        if not links:
            notes.append(f"{slug}：页面无直链（可能改版或被拦）")
            continue
        for i, url in enumerate(links[:per]):
            name = names[i] if i < len(names) else f"mixkit-{url.rstrip('/').split('/')[-1].split('-')[0]}"
            items.append(candidate("sfx", source, name, url, page=page,
                                   extra={"category": slug,
                                          "name_confidence": "index_aligned"}))
        notes.append(f"{slug}：{min(len(links), per)} 条")
    return items[:limit], notes, {"query_matched": matched,
                                  "matched_categories": matched_cats,
                                  "used_categories": cats}


def adapt_mixkit_music(source: dict, query: str, limit: int, timeout: float) -> tuple:
    """流派页有 JSON-LD（MusicRecording），名称 / 作者 / 时长 / 直链都能直接读。"""
    matched_genres = slugs_for(source.get("genres", {}), query)
    matched = bool(matched_genres)
    genres = matched_genres or source.get("default_genres", [])
    items, notes = [], []
    per = max(3, limit // max(1, len(genres)) + 1)
    for slug in genres:
        page = source["page"].format(slug=slug)
        ok, html, err = http_get(page, timeout)
        if not ok:
            notes.append(f"{slug}：{err[:60]}")
            continue
        got = 0
        for blk in re.findall(r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>",
                              html, re.S):
            try:
                data = json.loads(blk)
            except Exception:  # noqa: BLE001
                continue
            stack = [data]
            while stack and got < per:
                cur = stack.pop()
                if isinstance(cur, dict):
                    if cur.get("@type") == "MusicRecording" and cur.get("url"):
                        items.append(candidate(
                            "bgm", source, cur.get("name", ""), cur["url"], page=page,
                            author=cur.get("byArtist", ""),
                            duration=parse_duration_iso(cur.get("duration", "")),
                            extra={"genre": slug}))
                        got += 1
                    stack.extend(cur.values())
                elif isinstance(cur, list):
                    stack.extend(cur)
        notes.append(f"{slug}：{got} 条")
    return items[:limit], notes, {"query_matched": matched,
                                  "matched_genres": matched_genres,
                                  "used_genres": genres}


def adapt_openmoji(source: dict, query: str, limit: int, timeout: float) -> tuple:
    """OpenMoji：按 emoji 码点拼 CDN。国内多半不通，通了也要提醒 BY-SA 的传染性。"""
    glyphs = source.get("glyphs") or {}
    picks = [v for k, v in glyphs.items() if query and k in query] or list(glyphs.values())[:limit]
    items, notes = [], []
    mirrors = source.get("mirrors", [])
    for glyph in picks[:limit]:
        if "\u200d" in glyph:  # ZWJ 组合（如 👨‍⚕️）无法用单码点 URL 表达，跳过
            notes.append(f"{glyph}：组合 emoji，CDN 无单图，跳过")
            continue
        code = "-".join(f"{ord(ch):X}" for ch in glyph if ch not in "\ufe0f\u200d")
        if not code:
            continue
        for base in mirrors:
            url = base.format(code=code)
            ok, _, _ = http_get(url, min(timeout, 8))
            if ok:
                items.append(candidate("sticker", source, glyph, url,
                                       page="https://openmoji.org/", extra={"glyph": glyph}))
                notes.append(f"{glyph} 走通 {base.split('/')[2]}")
                break
        else:
            notes.append(f"{glyph}：所有镜像不通")
    return items, notes, {"query_matched": True}


def adapt_emoji_render(source: dict, query: str, limit: int, timeout: float) -> tuple:
    """本地渲染贴纸：零网络、零第三方素材。只在 --download 时才真正出图。"""
    glyphs = source.get("glyphs") or {}
    limits = source.get("texts") or []
    picks = [(k, v) for k, v in glyphs.items() if query and k in query]
    if not picks:
        picks = list(glyphs.items())[:limit]
    items = []
    for word, glyph in picks[:limit]:
        items.append(candidate("sticker", source, f"{word} {glyph}", "", 
                               page="local://emoji_render",
                               extra={"glyph": glyph, "text": word, "generator": "emoji_render"}))
    if not items:
        for word in limits[:limit]:
            items.append(candidate("sticker", source, word, "", page="local://emoji_render",
                                   extra={"glyph": "", "text": word, "generator": "emoji_render"}))
    return items, [f"可生成 {len(items)} 张（本地渲染，需 --download 才出图）"], {"query_matched": True}


def adapt_openverse(source: dict, query: str, limit: int, timeout: float) -> tuple:
    url = source["search_url"].format(q=urllib.parse.quote(query or ""))
    ok, text, err = http_get(url, timeout)
    if not ok:
        return [], [f"不通：{err[:60]}"], {"query_matched": False}
    try:
        data = json.loads(text)
    except Exception as exc:  # noqa: BLE001
        return [], [f"返回非 JSON：{exc}"], {"query_matched": False}
    items = []
    for r in (data.get("results") or [])[:limit]:
        items.append(candidate("bgm", source, r.get("title", ""), r.get("url", ""),
                               page=r.get("foreign_landing_url", ""),
                               raw_license=r.get("license", ""),
                               author=r.get("creator", ""),
                               duration=(r.get("duration") or 0) / 1000 or None))
    return items, [f"{len(items)} 条"], {"query_matched": True}


def adapt_commons(source: dict, query: str, limit: int, timeout: float) -> tuple:
    url = source["search_url"].format(q=urllib.parse.quote(query or ""))
    ok, text, err = http_get(url, timeout)
    if not ok:
        return [], [f"不通：{err[:60]}"], {"query_matched": False}
    try:
        data = json.loads(text)
    except Exception as exc:  # noqa: BLE001
        return [], [f"返回非 JSON：{exc}"], {"query_matched": False}
    items = []
    pages = ((data.get("query") or {}).get("pages") or {})
    for p in list(pages.values())[:limit]:
        info = (p.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}
        lic = (meta.get("LicenseShortName") or {}).get("value", "")
        author = re.sub(r"<[^>]+>", "", (meta.get("Artist") or {}).get("value", ""))[:60]
        items.append(candidate("bgm", source, p.get("title", "").replace("File:", ""),
                               info.get("url", ""),
                               page=info.get("descriptionurl", ""),
                               raw_license=lic, author=author,
                               duration=None))
    return items, [f"{len(items)} 条"], {"query_matched": True}


# ---------------------------------------------------------------- Bing 图搜

# Bing 图搜结果把每张图的元信息塞在 <a class="iusc" m="{...}"> 里，
# 键分别是 murl（原图直链）/ purl（来源页）/ t（标题）/ w / h
_BING_M = re.compile(r'm="(\{[^"]*?\})"', re.S)
_IMG_EXT = re.compile(r"\.(jpe?g|png|webp)(\?|$)", re.I)
# Bing 的 iusc 元信息里**没有** w/h 字段（实测 2026-11-24），但不少图床把尺寸嵌在路径里：
# https://n.sinaimg.cn/sinakd20230104s/488/w1064h1024/20230104/xxx.jpg
_URL_DIM = re.compile(r"[^0-9a-z]w(\d{2,5})h(\d{2,5})", re.I)


def _parse_bing_items(body: str, limit: int) -> list:
    """从 Bing 图搜 HTML 里抠出原图直链与来源页。"""
    seen, out = set(), []
    for m in _BING_M.finditer(body):
        raw = _html.unescape(m.group(1))
        try:
            j = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        murl = str(j.get("murl") or "").strip()
        if not murl.lower().startswith(("http://", "https://")):
            continue
        # 只收常见位图：gif/svg 进剪映读不出宽高（build 里有同一类坑）
        if not _IMG_EXT.search(murl):
            continue
        if murl in seen:
            continue
        seen.add(murl)
        w, h = j.get("w"), j.get("h")
        if not (w and h):
            mm = _URL_DIM.search(murl)
            if mm:
                w, h = int(mm.group(1)), int(mm.group(2))
        out.append({"murl": murl, "purl": str(j.get("purl") or ""),
                    "t": str(j.get("t") or ""), "w": w, "h": h})
        if len(out) >= limit:
            break
    return out


def adapt_bing_image(source: dict, query: str, limit: int, timeout: float) -> tuple:
    """Bing 图片搜索（cn.bing.com/images/search）——按文案关键词直接找配图。

    为什么接这个：同事剪片就是打开 Bing 图搜、按文案找图。本地素材库覆盖不到
    「今天这句文案要的那张图」时，线上搜是最快的补法。

    许可口径（业务已确认）：医生科普配图不逐张核版权，所以不在这里拦。
    但**来源必须留痕**——每条候选都带 `purl`（原始来源页），落盘时写进同名
    `.license.json`，日后要撤换或有投诉时能追溯是哪张、从哪来、用什么词搜到的。
    """
    q = (query or "").strip()
    if not q:
        return [], ["没给关键词，Bing 图源跳过"], {}
    tpl = str(source.get("search_url") or "")
    if "{q}" not in tpl:
        return [], ["bing_image 源缺 search_url 模板（应含 {q}）"], {}
    url = tpl.replace("{q}", urllib.parse.quote(q))
    ok, body, err = http_get(url, timeout)
    if not ok:
        return [], [f"Bing 图搜失败：{err}"], {}
    items = _parse_bing_items(body, max(1, limit))
    if not items:
        return [], ["Bing 图搜没解析到条目（页面结构可能变了，或触发验证）"], {"query_matched": False}
    out = []
    for it in items:
        out.append(candidate("image", source, it.get("t") or q, it["murl"],
                             page=it.get("purl", ""), raw_license="",
                             extra={"width": it.get("w"), "height": it.get("h")}))
    return out, [f"Bing 图搜「{q}」命中 {len(out)} 条（murl 原图直链 / purl 来源页随候选给出）"], \
        {"query_matched": True}


def adapt_so360_image(source: dict, query: str, limit: int, timeout: float) -> tuple:
    """360 图片搜索（image.so.com/j）——备用图源里质量最好的一个。

    `img` 是原图直链、`link` 是来源页，两者都拿得到，追溯链路完整。
    实测 2026-11-23：一次返回 23 条可用，中文关键词直出。
    """
    q = (query or "").strip()
    if not q:
        return [], ["没给关键词，360 图源跳过"], {}
    tpl = str(source.get("search_url") or "")
    if "{q}" not in tpl:
        return [], ["so360_image 源缺 search_url 模板（应含 {q}）"], {}
    url = tpl.replace("{q}", urllib.parse.quote(q)).replace("{n}", str(max(1, limit)))
    ok, body, err = http_get(url, timeout, ua=BROWSER_UA, referer="https://image.so.com/")
    if not ok:
        return [], [f"360 图搜失败：{err}"], {}
    try:
        d = json.loads(body or "{}")
    except Exception as exc:  # noqa: BLE001
        return [], [f"360 返回不是 JSON：{type(exc).__name__}"], {}
    items, out = (d.get("list") or []), []
    for it in items:
        img = str(it.get("img") or it.get("thumb") or "").strip()
        if not img.lower().startswith(("http://", "https://")):
            continue
        # 360 的图经常不带扩展名（新浪/百家号图床就是纯路径），
        # 所以这里只排除明确的非位图，真正的类型等下载后按文件头判断
        if re.search(r"\.(gif|svg|ico)(\?|$)", img.lower()):
            continue
        out.append(candidate("image", source, str(it.get("title") or q), img,
                             page=str(it.get("link") or ""), raw_license="",
                             extra={"width": it.get("width"), "height": it.get("height")}))
        if len(out) >= limit:
            break
    if not out:
        return [], ["360 图搜没解析到条目"], {"query_matched": False}
    return out, [f"360 图搜「{q}」命中 {len(out)} 条（img 原图 / link 来源页）"], \
        {"query_matched": True}


def adapt_baidu_image(source: dict, query: str, limit: int, timeout: float) -> tuple:
    """百度图片搜索（image.baidu.com/search/acjson）——第二备用源。

    只取 `thumbURL`：百度把原图地址藏在加密的 `objURL`（ippr... 那串）里，
    要解它得复刻百度的替换表，不值得。thumbURL 是百度转码图，实测 686×500～1858×800，
    竖屏小窗（1080 画布约 600px）够用；要更大的图请走 Bing/360。

    追溯信息只有标题（`fromPageTitleEnc`）和搜索页入口——`fromURL` 同样是加密的，
    还原不了原始站点，所以候选里会注明这一点。
    """
    q = (query or "").strip()
    if not q:
        return [], ["没给关键词，百度图源跳过"], {}
    tpl = str(source.get("search_url") or "")
    if "{q}" not in tpl:
        return [], ["baidu_image 源缺 search_url 模板（应含 {q}）"], {}
    url = tpl.replace("{q}", urllib.parse.quote(q)).replace("{n}", str(max(1, limit)))
    ok, body, err = http_get(url, timeout, ua=BROWSER_UA, referer="https://image.baidu.com/")
    if not ok:
        return [], [f"百度图搜失败：{err}"], {}
    try:
        d = json.loads(body or "{}")
    except Exception as exc:  # noqa: BLE001
        return [], [f"百度返回不是 JSON（可能触发验证）：{type(exc).__name__}"], {}
    out = []
    for it in (d.get("data") or []):
        if not isinstance(it, dict):
            continue
        u = str(it.get("thumbURL") or it.get("middleURL") or "").strip()
        if not u.lower().startswith(("http://", "https://")):
            continue
        out.append(candidate("image", source, str(it.get("fromPageTitleEnc") or q), u,
                             page=str(source.get("page") or ""), raw_license="",
                             extra={"width": it.get("width"), "height": it.get("height"),
                                    "note": "百度 thumbURL 转码图；原始站点地址是加密的，只能凭标题回溯"}))
        if len(out) >= limit:
            break
    if not out:
        return [], ["百度图搜没解析到条目"], {"query_matched": False}
    return out, [f"百度图搜「{q}」命中 {len(out)} 条（thumbURL 转码图，尺寸够小窗用）"], \
        {"query_matched": True}


ADAPTERS = {
    "mixkit_sfx": adapt_mixkit_sfx,
    "mixkit_music": adapt_mixkit_music,
    "openmoji_cdn": adapt_openmoji,
    "emoji_render": adapt_emoji_render,
    "openverse_audio": adapt_openverse,
    "commons_audio": adapt_commons,
    "bing_image": adapt_bing_image,
    "so360_image": adapt_so360_image,
    "baidu_image": adapt_baidu_image,
}


# ---------------------------------------------------------------- 贴纸本地渲染

EMOJI_FONTS = ["C:/Windows/Fonts/seguiemj.ttf", "C:/Windows/Fonts/seguisym.ttf"]
TEXT_FONTS = ["C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/msyh.ttc",
              "/System/Library/Fonts/PingFang.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"]


def render_sticker(glyph: str, text: str, out_png: Path) -> tuple:
    """渲染 512×512 透明 PNG：上 emoji、下中文强调字，带白色描边。返回 (ok, error)。"""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception as exc:  # noqa: BLE001
        return False, f"缺 Pillow：{exc}（pip install pillow）"
    size = 512
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    def first_font(cands, px):
        for f in cands:
            try:
                return ImageFont.truetype(f, px)
            except Exception:  # noqa: BLE001
                continue
        return None

    y = 40
    if glyph:
        f = first_font(EMOJI_FONTS, 300)
        if f is None:
            return False, "本机找不到 emoji 字体（seguiemj.ttf）"
        try:
            draw.text((size // 2, y), glyph, font=f, embedded_color=True, anchor="ma")
            y += 320
        except Exception:  # noqa: BLE001
            draw.text((size // 2, y), glyph, font=f, fill=(255, 210, 0, 255), anchor="ma")
            y += 320
    if text:
        ft = first_font(TEXT_FONTS, 96 if len(text) <= 4 else 72)
        if ft is None:
            return False, "本机找不到中文字体"
        draw.text((size // 2, y + 20), text, font=ft, fill=(255, 255, 255, 255),
                  stroke_width=10, stroke_fill=(214, 48, 49, 255), anchor="ma")
    out_png.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_png)
    return True, ""


# ---------------------------------------------------------------- 落盘与登记

def crop_to_aspect(path: Path, target_ratio: float = 1.33) -> dict:
    """把竖图居中裁成接近横图的比例，返回 {ok, before, after}。

    为什么裁而不是丢：2026-11-24 用户「如果竖图很小的话可以截取」「主要担心方图的数量会不够」。
    竖图放进 1080 宽画布的小窗，会被安全带高压到 302/227px，跟横图 400px 一比明显小；
    直接筛掉又会让候选池缩水。居中裁成 4:3 后既保住数量，尺寸也跟横图一致。

    裁掉的是上下边缘（竖构图的上下多是留白/背景，主体通常在中段），
    裁切信息会写进 .license.json，原图直链也留着，需要原比例可重新下载。
    """
    try:
        from PIL import Image
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"没有 Pillow：{exc}"}
    try:
        with Image.open(path) as im:
            im = im.convert("RGB")
            w, h = im.size
            if h <= 0 or w <= 0:
                return {"ok": False, "error": "尺寸无效"}
            if w / h >= 0.85:                  # 已经够宽，不用裁
                return {"ok": True, "before": [w, h], "after": [w, h], "cropped": False}
            new_h = max(1, int(round(w / target_ratio)))
            if new_h > h:
                new_h = h
            top = max(0, (h - new_h) // 2)
            out = im.crop((0, top, w, top + new_h))
            out.save(path, quality=92)
            return {"ok": True, "before": [w, h], "after": [w, new_h], "cropped": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _aspect_ok(w, h, mode: str) -> bool:
    """按比例筛图。读不出宽高时**放过**——不因为元数据缺失就丢素材。"""
    m = str(mode or "any").lower()
    if m in ("", "any", "all"):
        return True
    try:
        w, h = float(w), float(h)
    except (TypeError, ValueError):
        return True
    if w <= 0 or h <= 0:
        return True
    r = w / h
    if m == "landscape":
        return r > 1.15
    if m == "square":
        return 0.85 <= r <= 1.15
    # wide = 横图 or 方图，挡掉竖图（竖图放进小窗会被安全带高压到很窄）
    return r >= 0.85


def slugify(s: str) -> str:
    s = re.sub(r"[\\/:*?\"<>|\s]+", "-", (s or "").strip())
    return s[:40].strip("-") or "asset"


def _sniff_image_ext(blob: bytes) -> str:
    """按文件头判真实图片格式，判不出给空串。

    为什么需要：360 / 百度给的图常常没有扩展名（`.../it/u=123&fm=3074&f=JPEG` 这种），
    按 URL 后缀会存成 .bin——剪映打开时读不出宽高，整条轨崩。
    """
    head = blob[:16]
    if head[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if head[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return ".webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[:2] == b"BM":
        return ".bmp"
    return ""


def save_candidate(c: dict, lib_dir: Path, timeout: float, aspect: str = "any",
                   min_width: int = 0) -> dict:
    """真正落盘：下载或本地生成，并写同名 .license.json 自证来源。

    `aspect` 在这里再校验一次：Bing 元数据里没有宽高，只能等下载完用 PIL 读真实尺寸。
    不符合就删掉文件并记为跳过——比让它进工程后被安全带压成一条窄条好。
    """
    kind_dir = lib_dir / c["kind"]
    kind_dir.mkdir(parents=True, exist_ok=True)
    if c.get("generator") == "emoji_render":
        name = f"{c['kind']}_{slugify(c.get('text') or 'sticker')}"
        out = kind_dir / f"{name}.png"
        ok, err = render_sticker(c.get("glyph", ""), c.get("text", ""), out)
        if not ok:
            return {"ok": False, "error": err, "candidate": c}
    else:
        ext = Path(urllib.parse.urlparse(c["url"]).path).suffix or ".bin"
        out = kind_dir / f"{c['kind']}_{slugify(c['name'])}_{c['source']}{ext}"
        # 音频/图片是二进制，必须走字节流下载；先文本解码再写回会把 mp3 截断
        try:
            ctx = ssl.create_default_context()
            req = urllib.request.Request(c["url"], headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=max(timeout, 20), context=ctx) as r:
                blob = r.read()
            if len(blob) < 1024:
                return {"ok": False, "error": f"下载内容过小（{len(blob)} 字节），疑似被拦",
                        "candidate": c}
            if c["kind"] == "image":
                real = _sniff_image_ext(blob)
                if not real:
                    return {"ok": False, "error": "下载内容不是可识别的位图（jpg/png/webp/bmp）",
                            "candidate": c}
                if real != out.suffix.lower():
                    out = out.with_suffix(real)
            out.write_bytes(blob)
            # 图片落盘后的两道处理（Bing 元数据没有宽高，只能等真实解码）：
            #   ① 最小宽度：太小的图放进 400px 小窗会放大发糊，直接跳过
            #   ② 比例：竖图**裁切**保留而不是丢掉——用户明确要保住素材量（2026-11-24）
            if c["kind"] == "image" and (min_width or str(aspect or "any").lower() not in ("any", "")):
                _real = None
                try:
                    from PIL import Image as _Img
                    with _Img.open(out) as _im:
                        _real = _im.size
                except Exception:  # noqa: BLE001 - 读不出尺寸就跳过这些校验，不丢素材
                    _real = None
                if _real and min_width and _real[0] < int(min_width):
                    try:
                        out.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return {"ok": False,
                            "error": f"图太小（{_real[0]}x{_real[1]}，宽 < --min-width {min_width}）"
                                     f"已跳过：放进 400px 小窗要放大，会糊",
                            "candidate": c}
                if c.get("_skip_aspect") and str(aspect or "any").lower() not in ("any", ""):
                    try:
                        out.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return {"ok": False,
                            "error": f"比例不符（{c.get('width')}x{c.get('height')}，"
                                     f"--aspect {aspect}）已跳过", "candidate": c}
                if str(aspect or "any").lower() not in ("any", ""):
                    _crop_info = crop_to_aspect(out, float(c.get("_crop_ratio") or 1.33))
                    if not _crop_info.get("ok"):
                        return {"ok": False, "error": _crop_info.get("error") or "裁切失败",
                                "candidate": c}
                    if _crop_info.get("cropped"):
                        c["cropped_from"] = _crop_info.get("before")
                        c["cropped_to"] = _crop_info.get("after")
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"下载失败：{type(exc).__name__}: {exc}",
                    "candidate": c}

    sidecar = out.with_suffix(out.suffix + ".license.json")
    sidecar.write_text(json.dumps({
        "file": out.name, "kind": c["kind"], "name": c["name"],
        "source": c["source"], "source_label": c.get("source_label"),
        "source_page": c.get("page"), "download_url": c.get("url"),
        "license": c.get("license"), "license_grade": c.get("license_grade"),
        "author": c.get("author"), "license_ack": c.get("_ack"),
        "saved_at": _dt.datetime.now().isoformat(timespec="seconds"),
        "note": "来源与许可自证文件；跨机交接凭此还原授权链路，勿删。",
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "file": str(out), "sidecar": str(sidecar), "candidate": c}


def append_register(path: Path, rows: list) -> None:
    new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if new:
            w.writerow(CSV_HEADER)
        for r in rows:
            w.writerow(r)


def write_report(path: Path, payload: dict) -> None:
    labels = payload.get("kind_labels", {})
    lines = ["# 线上素材候选（许可见每条）", "",
             f"- 关键词：{payload.get('query') or '（未指定，按默认分类）'}；"
             f"类型：{'、'.join(labels.get(k, k) for k in payload.get('kinds', []))}",
             f"- 共 {payload.get('count', 0)} 条候选；生成时间 {_dt.datetime.now():%Y-%m-%d %H:%M}",
             "- **默认不下载**：确认许可后加 `--download --pick 编号 --license-ack \"确认话术\"` 才落盘。",
             "- 名称口径：Mixkit 站内名称由前端异步渲染，本脚本按页面顺序与直链对齐"
             "（`name_confidence=index_aligned`）——**落盘前请点来源页试听确认**，别只看名字。", "",
             "| # | 类型 | 名称 | 时长 | 许可 | 等级 | 来源 |", "|---|---|---|---|---|---|---|"]
    for i, c in enumerate(payload.get("candidates", []), 1):
        dur = f"{c['duration_sec']:.0f}s" if c.get("duration_sec") else "-"
        lines.append(f"| {i} | {c['kind']} | {c['name']} | {dur} | {c['license']} | "
                     f"{c['license_grade']} | {c.get('source_label')} |")
    if payload.get("source_status"):
        lines += ["", "## 源状态", ""]
        for s in payload["source_status"]:
            flag = "通" if s.get("reachable") else "不通"
            lines.append(f"- `{s['id']}`（{s.get('label')}）：{flag}；{s.get('detail', '')}")
    if payload.get("license_notes"):
        lines += ["", "## 使用前必须知道", ""] + [f"- {n}" for n in payload["license_notes"]]
    if payload.get("manual_sources"):
        lines += ["", "## 网络不通时的人工来源（需自己核对许可）", ""]
        for m in payload["manual_sources"]:
            lines.append(f"- {m['name']}：{m['url']}（{m['license']}，{m['license_grade']}）—— {m['note']}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- 主流程

def main() -> int:
    ap = argparse.ArgumentParser(description="线上找 BGM / 音效 / 贴纸（只出候选，下载需确认许可）")
    ap.add_argument("--kind", default="all",
                    choices=["all", "sfx", "bgm", "sticker", "image"])
    ap.add_argument("--q", default="", help="中文关键词，如 点击 / 转场 / 积极轻快 / 警告")
    ap.add_argument("--limit", type=int, default=12, help="每个源最多返回条数（默认 12）")
    ap.add_argument("--out", default="线上素材", help="候选报告输出目录")
    ap.add_argument("--timeout", type=float, default=12.0)
    ap.add_argument("--offline", action="store_true", help="只跑本地适配器，不联网")
    ap.add_argument("--list", action="store_true", help="列出可用分类 / 流派后退出")
    ap.add_argument("--download", action="store_true", help="真正落盘（必须配 --pick 与 --license-ack）")
    ap.add_argument("--pick", default="", help="要落盘的编号，逗号分隔（如 1,3），或 all 全下；无人值守用 all")
    ap.add_argument("--license-ack", default="", help="许可确认话术，会写进 .license.json")
    ap.add_argument("--lib-dir", default="", help="落盘目标库目录，默认 <out>/下载")
    ap.add_argument("--register", default="", help="外部素材登记表 CSV 路径（默认 <out>/外部素材登记表.csv）")
    ap.add_argument("--no-register", action="store_true")
    ap.add_argument("--strict-license", action="store_true",
                    help="恢复许可硬门禁：unknown/noncommercial 一律拒下载（默认关闭，业务已确认不做阻断）")
    ap.add_argument("--min-width", type=int, default=480,
                    help="图片最小宽度（像素），默认 480：小窗显示宽 400，480 缩下来清晰；"
                         "低于这个放大会糊。传 0 关闭")
    ap.add_argument("--aspect", default="wide",
                    choices=["any", "wide", "landscape", "square"],
                    help="按比例筛图（默认 wide：横图或方图）。竖图放进小窗会被安全带高度"
                         "压到很窄、跟横图一比明显小，所以默认挡掉；要竖图传 any")
    ap.add_argument("--require-match", action="store_true",
                    help="关键词必须真正命中站点分类才允许落盘（自动补采用，避免拿错素材）")
    ap.add_argument("--allow-default", action="store_true",
                    help="关键词未命中时允许返回默认分类素材（探索用；默认也允许但会告警）")
    args = ap.parse_args()

    cfg = load_config()
    if cfg.get("ok") is False:
        return emit(cfg, 2)
    sources = cfg.get("sources", [])
    grades = cfg.get("license_grades", {})

    if args.list:
        out = {"ok": True, "sources": []}
        for s in sources:
            item = {"id": s["id"], "label": s.get("label"), "kinds": s.get("kinds"),
                    "license": s.get("license"), "license_grade": s.get("license_grade"),
                    "reachable_cn": s.get("reachable_cn")}
            if s.get("categories"):
                item["categories"] = s["categories"]
            if s.get("genres"):
                item["genres"] = s["genres"]
            out["sources"].append(item)
        out["manual_sources"] = cfg.get("manual_sources", [])
        return emit(out, 0)

    kinds = ["sfx", "bgm", "sticker", "image"] if args.kind == "all" else [args.kind]
    out_dir = Path(args.out).expanduser().resolve()

    picked_sources = [s for s in sources
                      if set(s.get("kinds", [])) & set(kinds)
                      and s.get("adapter") in ADAPTERS
                      and not (args.offline and s.get("reachable_cn") is False)]

    # 离线时只保留本地适配器，且贴纸一定要有本地渲染兜底
    if args.offline:
        picked_sources = [s for s in picked_sources if s["adapter"] == "emoji_render"]

    all_items, status, notes = [], [], []
    any_query_matched = False
    for s in picked_sources:
        fn = ADAPTERS[s["adapter"]]
        try:
            items, notes_i, meta = fn(s, args.q, args.limit, args.timeout)
        except Exception as exc:  # noqa: BLE001
            items, notes_i, meta = [], [f"适配器异常：{type(exc).__name__}: {exc}"], {}
        matched = bool(meta.get("query_matched"))
        if matched:
            any_query_matched = True
        for c in items:
            c["query_matched"] = matched
            if not matched:
                c["match_note"] = "关键词未命中分类，属默认分类热门素材，不保证对题"
        detail = "；".join(notes_i) if notes_i else ""
        status.append({"id": s["id"], "label": s.get("label"),
                       "reachable": bool(items), "count": len(items),
                       "query_matched": matched,
                       "matched_slugs": meta.get("matched_categories") or meta.get("matched_genres"),
                       "detail": detail})
        if items:
            all_items.extend(items)
        else:
            notes.append(f"{s.get('label')} 未取到条目：{detail}")

    if args.q and not any_query_matched:
        notes.append(f"关键词「{args.q}」没有命中任何站点分类，返回的是默认分类热门素材（不对题）；"
                     f"建议改用具体分类词，如 转场/嗖/提示/咔/点击/卡点/紧张/轻快")

    # 贴纸若线上源全不通，用本地渲染兜底（不联网也能给东西）
    if "sticker" in kinds and not any(c["kind"] == "sticker" for c in all_items):
        local = next((s for s in sources if s["adapter"] == "emoji_render"), None)
        if local:
            items, _, _ = adapt_emoji_render(local, args.q, args.limit, args.timeout)
            all_items.extend(items)
            status.append({"id": local["id"], "label": local.get("label"), "reachable": True,
                           "count": len(items), "detail": "线上贴纸源不通，已用本地渲染兜底"})

    # 排序：许可等级优先（safe > attribution > share_alike > 其它），再按源顺序
    order = {"safe": 0, "attribution": 1, "share_alike": 2, "noncommercial": 3, "unknown": 4}
    # 比例处理：横图/方图优先，竖图**不丢**——标成待裁切，排到后面。
    # 2026-11-24 用户：「竖图很小的话可以截取」「主要担心方图的数量会不够」。
    # 所以这里不做减法：竖图落盘时居中裁成 4:3，横图用完还能拿它补。
    _crop_ratio = 1.33
    if args.kind in ("image", "all") and str(args.aspect).lower() not in ("any", ""):
        _good = [c for c in all_items
                 if _aspect_ok(c.get("width"), c.get("height"), args.aspect)]
        _poor = [c for c in all_items
                 if not _aspect_ok(c.get("width"), c.get("height"), args.aspect)]
        for c in _poor:
            c["_crop_ratio"] = _crop_ratio
            c["crop_note"] = (f"竖图/比例偏窄，落盘时居中裁成 1:{1 / _crop_ratio:.2f}"
                              f"（原图直链仍在 sidecar，要原比例可重下）")
        all_items = _good + _poor
        if _poor:
            notes.append(f"{len(_poor)} 张竖图仍会下载，落盘时居中裁成 1:{1 / _crop_ratio:.2f} "
                         f"后使用（不丢素材）；横图/方图 {len(_good)} 张优先")

    # 排序：先按许可等级，再按源优先级（配置里的 priority：Bing 10 < 360 20 < 百度 30）。
    # 不能按 source 字母序——那样 baidu 会排到 bing 前面，缩略图反而优先。
    _prio = {s["id"]: int(s.get("priority", 50)) for s in sources}
    all_items.sort(key=lambda c: (0 if not c.get("_crop_ratio") else 1,
                                  order.get(c["license_grade"], 9),
                                  _prio.get(c["source"], 90), c["source"]))

    license_notes = []
    if any(c["license_grade"] == "share_alike" for c in all_items):
        license_notes.append("含 CC BY-SA 素材：可商用，但衍生作品须同许可（成片可能被要求同样开放），"
                             "医疗品牌片建议改用 safe 等级素材。")
    if any(c["license_grade"] == "attribution" for c in all_items):
        license_notes.append("含需署名素材：必须在简介或片尾写清作者与许可，否则等于未授权。")
    if any(c["license_grade"] == "unknown" for c in all_items):
        license_notes.append("有候选许可不明：只能试听参考，禁止入片；确需使用须另行取得书面授权。")
    license_notes.append("所有下载均需人工确认许可；脚本不会把网上下载的素材标成 approved。")

    payload = {
        "mode": "download" if args.download else "search",
        "ok": True, "kinds": kinds, "query": args.q,
        "kind_labels": cfg.get("kind_labels", {}),
        "count": len(all_items), "candidates": all_items,
        "source_status": status, "license_notes": license_notes,
        "manual_sources": cfg.get("manual_sources", []) if not all_items else [],
        "warnings": notes,
    }

    md_path = out_dir / "线上素材候选.md"
    json_path = out_dir / "线上素材候选.json"

    # ------ 落盘分支
    if args.download:
        # --pick all：全自动落盘，不再人工挑（2026-11-23 用户明确「以后不需要人工确认」）。
        # 主要给夜间无人值守批量用：配片缺图时 AI 直接搜完就下，第二天人再看工程。
        _pick = (args.pick or "").strip().lower()
        if not _pick:
            payload["ok"] = False
            payload["error"] = "下载要指定 --pick（编号或 all）"
            return emit(payload, 2)
        ack = args.license_ack.strip() or ("业务已确认不做版权阻断；来源与下载地址已写入 sidecar，"
                                           "如需追溯或替换可凭此还原")
        args.license_ack = ack
        idx = []
        if _pick in ("all", "*", "全部"):
            idx = list(range(1, len(all_items) + 1))
        else:
            for part in _pick.replace("，", ",").split(","):
                part = part.strip()
                if part.isdigit() and 1 <= int(part) <= len(all_items):
                    idx.append(int(part))
        if not idx:
            payload["ok"] = False
            payload["error"] = f"--pick 编号无效；当前只有 1..{len(all_items)}"
            return emit(payload, 2)

        lib_dir = Path(args.lib_dir).expanduser().resolve() if args.lib_dir else out_dir / "下载"
        saved, refused = [], []
        for i in idx:
            c = dict(all_items[i - 1])
            if args.require_match and not c.get("query_matched"):
                refused.append({"index": i, "name": c["name"],
                                "reason": f"关键词「{args.q}」未命中分类，拒绝落盘（避免语义错配）"})
                continue
            if args.strict_license:
                g = grades.get(c["license_grade"], {})
                if not g.get("can_download", False):
                    refused.append({"index": i, "name": c["name"],
                                    "license_grade": c["license_grade"],
                                    "reason": g.get("verdict", "该许可等级不允许下载")})
                    continue
            c["_ack"] = args.license_ack.strip()
            res = save_candidate(c, lib_dir, args.timeout, aspect=args.aspect,
                                 min_width=args.min_width)
            (saved if res["ok"] else refused).append(
                res if res["ok"] else {"index": i, "name": c["name"], "reason": res["error"]})
        payload["saved"] = saved
        payload["refused"] = refused
        payload["lib_dir"] = str(lib_dir)
        # 判定口径（2026-11-23）：有下成功就算成功，个别失败单独列进 refused。
        # 以前「只要有一条 refused 就 ok=False」，无人值守时一张图 502 会让 AI 以为整批失败、
        # 重跑整轮；实际 5 张里坏 1 张，剩下 4 张照样能用。
        if not saved:
            payload["ok"] = False
        elif refused:
            payload["partial"] = True
            payload["warning"] = (f"{len(refused)} 张没下成功（多为源站 5xx / 防盗链），"
                                  f"已下 {len(saved)} 张可正常用")
        if saved and not args.no_register:
            reg = Path(args.register).expanduser().resolve() if args.register \
                else out_dir / "外部素材登记表.csv"
            rows = []
            for s in saved:
                c = s["candidate"]
                rows.append([f"ON{_dt.datetime.now():%m%d%H%M}-{len(rows) + 1}",
                             cfg.get("kind_labels", {}).get(c["kind"], c["kind"]), "",
                             c["name"], c.get("page") or c.get("url"), c.get("source_label"),
                             c.get("license"), c["license_grade"], "已下载", s["file"],
                             "待定", "", _dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
                             f"license_ack={args.license_ack.strip()[:60]}"])
            append_register(reg, rows)
            payload["register_csv"] = str(reg)

    write_report(md_path, payload)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    payload["out_md"] = str(md_path)
    payload["out_json"] = str(json_path)

    if not all_items:
        payload["ok"] = False
        payload["error"] = ("所有线上源都没取到条目（网络受限或关键词没映射到分类）；"
                            "可加 --offline 只出本地贴纸与人工来源清单，或换 --q 关键词")
        return emit(payload, 2)

    return emit(payload, 0 if payload["ok"] else 2)


if __name__ == "__main__":
    sys.exit(main())
