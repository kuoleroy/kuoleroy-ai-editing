#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""剪映音乐库同步：从本机剪映缓存导出曲库清单，按需下载音频文件。

背景（v2.12 实测结论）
--------------------
BGM 和贴纸/滤镜/转场不是一条路：

* 贴纸/滤镜/转场/特效 → `/artist/v1/effect/get_resources_by_category_id_*`，
  响应整包落在 `rp.db` 的 `http_cache` 表，且草稿里只写 `resource_id`。
* 音乐 → `/lv/v1/get_collection_songs_<HASH>`，**响应同样落在 `http_cache`**，
  但 url 键是纯哈希、不含 music 字样，按关键词搜会全部漏掉（踩过）。
  `rp.db` 里那几张 `music / recommend_music / playlist_music / search_music`
  业务表**始终 0 行**，别再从那里找。

注意：音乐**不能**只写 id 就完事。草稿里的音频素材是 `type="extract_music"`，
只认 `path`（真实文件）；剪映自己从曲库加歌时也是先下载成本地文件再引用。
所以本脚本做两件事：导出清单（挑哪首）+ 下载音频（铺轨用）。

用法
----
    python sync_jianying_music.py --scan                 # 扫缓存，导出 assets/剪映音乐库.json
    python sync_jianying_music.py --scan                 # 扫描合并曲库（会员曲优先）
    python sync_jianying_music.py --search 舒缓           # 关键词搜（不清屏、不写文件）
    python sync_jianying_music.py --search 古风 --limit 10
    python sync_jianying_music.py --download <id> [<id>] # 下载指定曲目到 BGM 目录
    python sync_jianying_music.py --search 轻快 --take 3 --download   # 搜到几首直接下
    python sync_jianying_music.py --list-files           # 看已下载了哪些

`preview_url` 带时效签名，过期会 403。下载前会自动重扫缓存换新地址；
若缓存里的也过期，会提示回剪映滑一下音乐面板刷新。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

SEC = 1000
LIB_NAME = "剪映音乐库.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

SKILL_DIR = Path(__file__).resolve().parent.parent
ASSETS = SKILL_DIR / "assets"
_DEFAULT_LIB = ASSETS / LIB_NAME
LIB_PATH = _DEFAULT_LIB          # 外部可以改它（自测 / 自定义目录），改了就以它为准

# 绝不写死盘符（2026-11-21）：以前是 "D:/work/素材/BGM"，同事没有 D 盘时
# 下载直接 mkdir 失败，而且这个值会被回写进随包清单，等于把错路径发给所有人。
# 现在默认落在技能包内 assets/_local/BGM，跟着技能包走；要换地方用 --dir 或环境变量。
DEFAULT_BGM_DIR = str(ASSETS / "_local" / "BGM")

# 缓存里音乐接口的 url 前缀（后面跟的是参数哈希，不是歌名）
SONG_URL_PREFIX = "/lv/v1/get_collection_songs"


# --------------------------------------------------------------------------
# 一、找缓存库
# --------------------------------------------------------------------------
def candidate_roots() -> list[Path]:
    """剪映 `User Data` 目录候选（音乐库索引在 `Cache/ressdk_db/*/rp.db`）。

    `JIANYING_CACHE_ROOT` 是**独占**语义：给了就只认它，不再猜盘符——
    否则「换机器/测试无缓存」永远会被本机真实目录覆盖掉。
    层级归一交给 `pathportable.user_data_roots()`，和贴纸脚本同一套规则
    （提示词让剪辑填的「剪映缓存=<路径>」不需要知道谁要哪一层）。
    """
    import pathportable as pp

    return pp.user_data_roots()


def find_dbs() -> list[Path]:
    """找所有 ressdk_db/*/rp.db。"""
    dbs: list[Path] = []
    for root in candidate_roots():
        base = root / "Cache" / "ressdk_db"
        if not base.is_dir():
            continue
        for p in sorted(base.iterdir()):
            db = p / "rp.db"
            if db.is_file():
                dbs.append(db)
    return dbs


def _ro_connect(db: Path) -> tuple[sqlite3.Connection, tempfile.TemporaryDirectory]:
    """复制 db + -wal 到临时目录再读。

    为什么必须复制：剪映运行时会持锁，直接只读打开看不到未 checkpoint 的 WAL 数据。
    复制时 db 和 -wal 必须成对，否则新写入的行整批丢失（踩过）。
    """
    tmp = tempfile.TemporaryDirectory(prefix="jymusic_")
    td = Path(tmp.name)
    dst = td / "rp.db"
    shutil.copy2(db, dst)
    for suf in ("-wal", "-shm"):
        src = Path(str(db) + suf)
        if src.is_file():
            try:
                shutil.copy2(src, Path(str(dst) + suf))
            except OSError:
                pass
    con = sqlite3.connect(str(dst))
    return con, tmp


# --------------------------------------------------------------------------
# 二、读曲目
# --------------------------------------------------------------------------
def _songs_from_body(body: str | bytes | None) -> list[dict]:
    if not body:
        return []
    if isinstance(body, bytes):
        try:
            body = body.decode("utf-8")
        except UnicodeDecodeError:
            return []
    try:
        top = json.loads(body)
    except ValueError:
        return []
    data = top.get("data")
    if not isinstance(data, dict):
        # 有些版本把真正内容塞在 response 字符串里
        resp = top.get("response")
        if isinstance(resp, str):
            try:
                data = json.loads(resp)
            except ValueError:
                return []
        elif isinstance(resp, dict):
            data = resp
        else:
            return []
    songs = data.get("songs") if isinstance(data, dict) else None
    return songs if isinstance(songs, list) else []


def scan_songs(verbose: bool = True) -> dict[str, dict]:
    """扫全部资源库，返回 {song_id: song}。同一首取字段最全的那条。"""
    out: dict[str, dict] = {}
    dbs = find_dbs()
    if not dbs:
        if verbose:
            print("✗ 没找到剪映缓存库。请确认剪映装过、且打开过「音频 → 音乐」面板滑过列表。",
                  file=sys.stderr)
        return out
    pages = 0
    for db in dbs:
        try:
            con, tmp = _ro_connect(db)
        except (OSError, sqlite3.Error):
            continue
        try:
            cur = con.cursor()
            try:
                rows = cur.execute(
                    "SELECT url, response_body FROM http_cache WHERE url LIKE ?",
                    (f"%{SONG_URL_PREFIX}%",),
                ).fetchall()
            except sqlite3.Error:
                rows = []
            for _url, body in rows:
                songs = _songs_from_body(body)
                if not songs:
                    continue
                pages += 1
                for s in songs:
                    sid = str(s.get("id") or "").strip()
                    if not sid:
                        continue
                    old = out.get(sid)
                    if old is None or len(json.dumps(s, ensure_ascii=False)) > \
                            len(json.dumps(old, ensure_ascii=False)):
                        out[sid] = s
        finally:
            con.close()
            tmp.cleanup()
    if verbose:
        print(f"扫到 {len(dbs)} 个缓存库 / {pages} 页 / 去重后 {len(out)} 首")
    return out


def normalize(song: dict) -> dict:
    """把接口原始结构压成我们自己的清单项（字段名保持稳定）。"""
    beats = song.get("beats") or {}
    cover = song.get("cover_url") or {}
    dur = song.get("duration")
    return {
        "id": str(song.get("id")),
        "title": (song.get("title") or "").strip(),
        "author": (song.get("author") or "").strip(),
        "duration_sec": int(dur) if isinstance(dur, (int, float)) else 0,
        "paid_type": song.get("paid_type") or "",
        "is_commerce": bool(song.get("is_commerce")),
        "copyrighted": bool(song.get("copyrighted")),
        "preview_url": song.get("preview_url") or "",
        "cover_url": cover.get("medium") or cover.get("thumb") or "",
        "beat_url": beats.get("beat_url") or "",
        "beat_level": beats.get("level"),
        "file": "",           # 下载后回填
        "downloaded_at": "",
    }


def build_library(songs: dict[str, dict],
                  min_duration: int = 0) -> dict:
    items: list[dict] = []
    for s in songs.values():
        it = normalize(s)
        if min_duration and it["duration_sec"] < min_duration:
            continue
        items.append(it)
    items.sort(key=lambda x: (-x["duration_sec"], x["title"]))
    free = sum(1 for x in items if x["paid_type"] == "free")
    return {
        "version": "JIANYING_MUSIC_LIBRARY_V1",
        "generated_at": time.strftime("%Y-%m-%d %H:%M"),
        "source": f"剪映音乐库（本机缓存 http_cache / {SONG_URL_PREFIX}）",
        "count": len(items),
        "stats": {
            "total": len(items),
            "free": free,
            "subscribe": len(items) - free,
            "duration_ge_60": sum(1 for x in items if x["duration_sec"] >= 60),
            "duration_ge_120": sum(1 for x in items if x["duration_sec"] >= 120),
        },
        "note": ("剪映音乐库清单，来自本机剪映缓存（滑一次音乐面板即可刷新）。"
                 "草稿里音乐必须落地成本地文件（extract_music + path），"
                 "所以本清单的 preview_url 用于下载音频，不是直接写进草稿的 id。"
                 "paid_type=subscribe 为会员曲，需剪映会员；本清单不做商用判定，"
                 "对外发布前由使用者确认授权范围。"),
        "items": items,
    }


# --------------------------------------------------------------------------
# 三、下载
# --------------------------------------------------------------------------
def find_ffmpeg() -> str | None:
    for name in ("ffmpeg", "ffmpeg.exe"):
        hit = shutil.which(name)
        if hit:
            return hit
    # 盘符不写死：fflocate 扫「每个真实盘 + tools/ffmpeg 等相对结构」（PORTABLE_PATHS_V1）
    try:
        import fflocate
        p = fflocate.find("ffmpeg")
        if p:
            return p
    except Exception:  # noqa: BLE001
        pass
    for g in (SKILL_DIR.parent.parent / "_bin" / "ffmpeg.exe",
              SKILL_DIR / "_bin" / "ffmpeg.exe"):
        if g.is_file():
            return str(g)
    return None


def safe_name(text: str, limit: int = 40) -> str:
    text = re.sub(r'[\\/:*?"<>|\r\n\t]', " ", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] or "untitled"


def download_one(item: dict, out_dir: Path, ffmpeg: str | None,
                 timeout: int = 60, verbose: bool = True) -> Path | None:
    """下载 preview_url 并（尽量）转成 mp3。返回最终文件路径。"""
    url = item.get("preview_url") or ""
    if not url:
        if verbose:
            print(f"  ✗《{item.get('title')}》没有 preview_url")
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"剪映_{safe_name(item.get('title'))}_{item['id'][-4:]}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    tmp_raw = out_dir / (stem + ".src")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
            ctype = r.headers.get("Content-Type") or ""
    except urllib.error.HTTPError as exc:
        if verbose:
            print(f"  ✗《{item.get('title')}》HTTP {exc.code}"
                  f"（preview_url 多半已过期，回剪映滑一下音乐面板刷新缓存）")
        return None
    except (urllib.error.URLError, OSError) as exc:
        if verbose:
            print(f"  ✗《{item.get('title')}》{type(exc).__name__}: {exc}")
        return None
    if len(data) < 20_000:
        if verbose:
            print(f"  ✗《{item.get('title')}》下载过小（{len(data)}B），地址可能失效")
        return None
    tmp_raw.write_bytes(data)

    final = out_dir / (stem + ".mp3")
    # 剪映自带的 ffmpeg 没有 libmp3lame（精简构建），硬转会失败再回退，白等几秒。
    # 先问能力：有 mp3 才转，没有就把原始 m4a 留下 —— 剪映自己就能解码 m4a。
    if ffmpeg and _has_mp3_encoder(ffmpeg):
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-i", str(tmp_raw),
               "-vn", "-codec:a", "libmp3lame", "-b:a", "192k", str(final)]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=180)
            tmp_raw.unlink(missing_ok=True)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
            final = out_dir / (stem + _audio_ext_of(tmp_raw.read_bytes()[:64]))
            tmp_raw.replace(final)
    else:
        if ffmpeg:
            print("  · 当前 ffmpeg 无 libmp3lame（剪映自带版），保留原始 m4a —— 剪映可直接解码")
        final = out_dir / (stem + _audio_ext_of(tmp_raw.read_bytes()[:64]))
        tmp_raw.replace(final)

    item["file"] = final.name
    item["downloaded_at"] = time.strftime("%Y-%m-%d %H:%M")
    if verbose:
        print(f"  ✓《{item.get('title')}》{item['duration_sec']}s → {final.name} "
              f"({final.stat().st_size/1024:.0f} KB)")
    return final


# --------------------------------------------------------------------------
# 四、匹配（给 build_full_draft 用）
# --------------------------------------------------------------------------
def merge_items(new_items: list, old_items: list, extra_items: list = None) -> list:
    """合并多份曲库清单：按 id 去重，新扫到的覆盖同 id，旧的与外部的一律保留。

    2026-11-25 用户：「剪映音乐库越多越好吧，多用会员的，最终与同事们的机器为准」。
    原来 `--scan` 是**整份覆盖**——一次在缓存不全的机器上扫到 295 首，就把 1216 首的索引
    连同 178 首免费曲一起砍掉了。曲库只该增不该减。
    """
    by_id: dict = {}
    order: list = []

    def _put(it: dict, overwrite: bool) -> None:
        sid = str(it.get("id") or "").strip()
        if not sid:
            return
        if sid not in by_id:
            order.append(sid)
            by_id[sid] = dict(it)
        elif overwrite:
            old = by_id[sid]
            merged = dict(old)
            merged.update(it)
            # 本地文件与下载时间不能被空值覆盖（换机扫描时 file 常常是空）
            for k in ("file", "downloaded_at"):
                if not merged.get(k) and old.get(k):
                    merged[k] = old[k]
            by_id[sid] = merged

    for it in (old_items or []):
        _put(it, False)
    for it in (extra_items or []):
        _put(it, False)
    for it in (new_items or []):
        _put(it, True)
    out = [by_id[s] for s in order]
    out.sort(key=lambda x: (-(x.get("duration_sec") or 0), x.get("title") or ""))
    return out


def _shared_read_path() -> Path:
    """曲库读哪个文件：共享索引（离线包）优先，退本地 assets/。

    2026-11-25 用户：「抓到的剪映 json 也可以放到指定的离线依赖包路径里，重复利用会好很多」。
    曲库是最典型的一份 —— 谁扫到就往共享里合并，别人直接读现成的，不用各扫一遍。
    """
    try:
        import index_store as _ix
        return _ix.resolve(LIB_NAME)
    except Exception:  # noqa: BLE001
        return LIB_PATH


def _shared_save(lib: dict) -> Path:
    """曲库写哪：共享可写就写共享（只读 U 盘会退本地）。"""
    try:
        import index_store as _ix
        return _ix.save_json(LIB_NAME, lib, verbose=False)
    except Exception:  # noqa: BLE001
        pass
    LIB_PATH.write_text(json.dumps(lib, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return LIB_PATH


def load_library(path: Path | None = None) -> dict:
    # 优先级：显式参数 > **被外部改过的 LIB_PATH**（自测 / 自定义）> 共享索引 > 本地。
    # 中间这档不能省：自测会把 LIB_PATH 指到临时库，如果一律走共享就测不到那份数据了。
    if path:
        p = Path(path)
    elif LIB_PATH != _DEFAULT_LIB:
        p = LIB_PATH
    else:
        p = _shared_read_path()
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def match_items(items: list[dict], words: list[str], any_mode: bool = False) -> list[dict]:
    """在歌名/作者里匹配关键词，按时长与标题排序。

    `any_mode=False`（默认）要求**所有**关键词都出现；
    `any_mode=True` 只要**任一**命中即可 —— 给分词回退用（见 `pick_for_bgm`）。

    为什么需要 any_mode：曲库索引里只有 title/author，**没有风格标签**
    （字段只有 id/title/author/duration_sec/paid_type/is_commerce/copyrighted/...）。
    任务单里写「积极轻快」这种四字风格词，整词在歌名里根本不存在，
    但拆成「积极」「轻快」分别能命中 13 首和 18 首。实测 2026-11-24。
    """
    words = [w.strip().lower() for w in words if str(w).strip()]
    if not words:
        return []
    hits = []
    for it in items:
        hay = " ".join([it.get("title", ""), it.get("author", "")]).lower()
        ok = any(w in hay for w in words) if any_mode else all(w in hay for w in words)
        if ok:
            hits.append(it)
    hits.sort(key=lambda x: (-x.get("duration_sec", 0), x.get("title", "")))
    return hits


def _has_mp3_encoder(ffmpeg: str) -> bool:
    """这份 ffmpeg 能不能编 mp3（libmp3lame）。

    剪映自带的是精简构建：`-encoders` 里**没有 libmp3lame**（实测 11.8.0：有 aac/mpeg4，
    没有 libx264/libmp3lame）。硬转 mp3 会失败再回退，白等几秒。
    探不到就返回 True，让它照旧试一次（失败也有兜底）。
    """
    try:
        r = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=20)
        return "libmp3lame" in (r.stdout or "")
    except (subprocess.SubprocessError, OSError):
        return True


def _audio_ext_of(data: bytes) -> str:
    """按文件头判音频容器，别把能放的 m4a 存成 .dat（剪映读不了 .dat）。"""
    head = data[:16]
    if head[:4] == b"RIFF":
        return ".wav"
    if head[:2] == b"\xff\xfb" or head[:3] == b"ID3":
        return ".mp3"
    if len(data) > 12 and data[4:8] == b"ftyp":
        return ".m4a"
    if head[:4] == b"OggS":
        return ".ogg"
    if head[:4] == b"fLaC":
        return ".flac"
    return ".dat"


def _platform_license(item: dict) -> dict:
    """剪映曲库曲目的来源／授权描述。

    不做商用判定：`commercial_ok=None`（平台授权，能否商用取决于账号与发布渠道）。
    `source_page` / `download_url` 是给审计用的溯源线索——缺了会被上游判「来源缺失」。
    """
    return {
        "source_label": "剪映音乐库",
        "license": f"剪映曲库授权（paid_type={item.get('paid_type')}）",
        "license_grade": "platform",
        "commercial_ok": None,
        "source_page": f"剪映音乐库(PC) / song_id={item.get('id')}",
        "download_url": item.get("preview_url") or "",
        "author": item.get("author") or "",
    }


def pick_for_bgm(words: list[str], library_dir: str | None = None,
                 min_duration: int = 60,
                 auto_download: bool = True) -> dict | None:
    """按风格词从剪映曲库挑一首，必要时自动下载。返回 {path, name, ...} 或 None。"""
    lib = load_library()
    items = lib.get("items") or []
    if not items:
        return None
    pool = [x for x in items if x.get("duration_sec", 0) >= min_duration]
    hits = match_items(pool, words)
    # 会员曲（paid_type=subscribe）优先：团队每人都有剪映 VIP，会员曲库是精选内容，
    # 比免费曲更贴片子调性（2026-11-25 用户「多用会员的」）。同档再按时长排序。
    if hits:
        hits = sorted(hits, key=lambda x: (0 if x.get("paid_type") == "subscribe" else 1,
                                           -(x.get("duration_sec") or 0)))
    if not hits:
        # 整词无命中 → 拆成 2 字子词做宽松匹配（「积极轻快」→「积极/极轻/轻快」）
        subs = []
        for w in words:
            if len(w) > 2:
                subs += [w[i:i + 2] for i in range(len(w) - 1)]
        if subs:
            hits = match_items(pool, subs, any_mode=True)
    if not hits:
        return None
    out_dir = resolve_bgm_dir(library_dir)
    for it in hits[:5]:
        fname = it.get("file") or ""
        if fname:
            cand = out_dir / fname
            if cand.is_file():
                # 2026-12-08：带上曲库 id。BGM 要云化（只写 resource_id、不写 path）
                # 就必须在这一步把 id 留住——下载成 mp3 后再也反查不回来
                # （音乐库 1218 条的 file 字段是后填的，历史曲目查不到）。
                return {"path": cand, "name": it.get("title") or fname,
                        "file": fname, "from": "jianying", "downloaded": False, "commercial_ok": None,
                        "resource_id": str(it.get("id") or ""),
                        "license": _platform_license(it),
                        "duration_sec": it.get("duration_sec")}
        if not auto_download:
            continue
        ffmpeg = find_ffmpeg()
        got = download_one(it, out_dir, ffmpeg, verbose=False)
        if got:
            _write_back_file(it["id"], got.name)
            return {"path": got, "name": it.get("title") or got.name,
                    "file": got.name, "from": "jianying", "downloaded": True, "commercial_ok": None,
                    "resource_id": str(it.get("id") or ""),
                    "license": _platform_license(it),
                    "duration_sec": it.get("duration_sec")}
    return None


def resolve_bgm_dir(explicit=None) -> Path:
    """BGM 落盘目录：显式 --dir > 清单里的 bgm_dir（本机还活着才认）> 技能包内默认。

    清单里的 bgm_dir 可能是别人机器上的绝对路径（历史数据），
    盘不存在就**忽略而不是照写**，否则等于在别人的机器上重现同一个坑。
    """
    import pathportable as pp

    lib = load_library()
    stored = lib.get("bgm_dir") or ""
    for cand, src in ((explicit, "参数 --dir"), (stored, "清单里的 bgm_dir")):
        if not cand:
            continue
        if pp.path_is_sane(cand):
            return Path(str(cand))
        print(f"⚠ {src} 指到 {cand}，本机没有这个盘/目录，已忽略", file=sys.stderr)
    return pp.writable_dir(None, "BGM")


def _write_back_file(song_id: str, fname: str) -> None:
    """把下载结果回填进清单，下次不用再下。"""
    lib = load_library()
    items = lib.get("items") or []
    changed = False
    for it in items:
        if it.get("id") == song_id:
            it["file"] = fname
            it["downloaded_at"] = time.strftime("%Y-%m-%d %H:%M")
            changed = True
            break
    if not changed:
        return
    # 只记录「本机真的能用的目录」，不把别人机器的盘符写进随包清单
    import pathportable as pp
    lib["bgm_dir"] = lib.get("bgm_dir") if pp.path_is_sane(lib.get("bgm_dir")) else ""
    try:
        _shared_save(lib)
    except OSError:
        pass


# --------------------------------------------------------------------------
# 五、命令行
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(description="剪映音乐库：导出清单 / 搜索 / 下载")
    ap.add_argument("--scan", action="store_true",
                    help="扫缓存并**合并**进 assets/%s（默认只增不减；曲库越多越好）" % LIB_NAME)
    ap.add_argument("--replace", action="store_true",
                    help="配合 --scan：整份重建，不保留本次没扫到的旧条目（慎用，会缩水）")
    ap.add_argument("--merge-from", default="",
                    help="配合 --scan：合并另一份清单（同事机器的 剪映音乐库.json），以并集为准")
    ap.add_argument("--min-duration", type=int, default=0, help="导出时过滤短于 N 秒的")
    ap.add_argument("--search", nargs="+", metavar="词", help="关键词搜索（标题/作者）")
    ap.add_argument("--limit", type=int, default=20, help="搜索结果条数上限")
    ap.add_argument("--take", type=int, default=0, help="配合 --download：只下前 N 首")
    ap.add_argument("--download", nargs="*", metavar="id", help="下载指定 id（可多个）")
    ap.add_argument("--dir", default=None, help=f"下载目录（默认 {DEFAULT_BGM_DIR}）")
    ap.add_argument("--list-files", action="store_true", help="列出已下载的曲子")
    ap.add_argument("--no-convert", action="store_true", help="不转 mp3，保留原始 m4a")
    args = ap.parse_args(argv)

    lib = load_library()
    need_scan = args.scan or not (lib.get("items"))

    if need_scan and (args.scan or args.search or args.download is not None or args.list_files):
        songs = scan_songs()
        if not songs:
            return 2
        new_lib = build_library(songs,
                                min_duration=args.min_duration)
        if args.scan:
            ASSETS.mkdir(parents=True, exist_ok=True)
            old_items = lib.get("items") or []
            extra = []
            if getattr(args, "merge_from", ""):
                try:
                    ext = json.loads(Path(args.merge_from).expanduser().read_text(encoding="utf-8"))
                    extra = ext.get("items") or []
                    print(f"  · 合并外部清单：{args.merge_from}（{len(extra)} 条）")
                except (OSError, ValueError) as exc:
                    print(f"  ⚠ --merge-from 读取失败，已忽略：{exc}", file=sys.stderr)
            if args.replace:
                merged = merge_items(new_lib["items"], [], extra)
                print("  · --replace：按本次扫描结果整份重建（旧条目不再保留）")
            else:
                merged = merge_items(new_lib["items"], old_items, extra)
                kept = len(merged) - len(new_lib["items"])
                if kept > 0:
                    print(f"  · 合并模式：本次扫到 {len(new_lib['items'])} 首，"
                          f"保留旧条目 {kept} 首（共 {len(merged)} 首）")
            new_lib["items"] = merged
            new_lib["count"] = len(merged)
            _free = sum(1 for x in merged if x.get("paid_type") == "free")
            new_lib["stats"] = {
                "total": len(merged), "free": _free,
                "subscribe": len(merged) - _free,
                "duration_ge_60": sum(1 for x in merged if (x.get("duration_sec") or 0) >= 60),
                "duration_ge_120": sum(1 for x in merged if (x.get("duration_sec") or 0) >= 120),
            }
            import pathportable as pp
            if pp.path_is_sane(lib.get("bgm_dir")):
                new_lib["bgm_dir"] = lib["bgm_dir"]
            _written = _shared_save(new_lib)
            print(f"  · 曲库已写入：{_written}", file=sys.stderr)
            st = new_lib["stats"]
            print(f"✓ 已导出 {_written}")
            # 自动并入共享，剪辑同事不用跑任何命令（失败静默）
            try:
                import index_store as _ix
                _ix.auto_share([LIB_NAME])
            except Exception:  # noqa: BLE001
                pass
            print(f"  共 {st['total']} 首｜免费 {st['free']}｜会员 {st['subscribe']}"
                  f"｜≥60s {st['duration_ge_60']}｜≥120s {st['duration_ge_120']}")
        lib = new_lib

    if args.search:
        hits = match_items(lib.get("items") or [], args.search)
        print(f"命中 {len(hits)} 首（显示前 {min(len(hits), args.limit)}）：")
        for it in hits[:args.limit]:
            mark = "✓" if it.get("file") else " "
            print(f" {mark} {it['duration_sec']:>4}s  {it['id']:<20} "
                  f"{it['title'][:34]:<36} / {it['author'][:16]:<18} {it['paid_type']}")
        if args.download is not None:
            args.download = [it["id"] for it in hits[:args.take or 1]]

    if args.download is not None:
        ids = [str(x) for x in (args.download or []) if str(x).strip()]
        if not ids:
            print("没有要下载的 id")
            return 0
        by_id = {it["id"]: it for it in (lib.get("items") or [])}
        # 地址有时效：先重扫一次缓存拿最新签名
        fresh = scan_songs(verbose=False)
        out_dir = resolve_bgm_dir(args.dir)
        ffmpeg = None if args.no_convert else find_ffmpeg()
        if not ffmpeg and not args.no_convert:
            print("⚠ 未找到 ffmpeg，保留原始 m4a（剪映可解码，但 mp3 更稳）")
        print(f"下载到 {out_dir}")
        ok = 0
        for sid in ids:
            it = by_id.get(sid)
            if it is None and sid in fresh:
                it = normalize(fresh[sid])
            if it is None:
                print(f"  ✗ {sid} 不在清单里")
                continue
            if sid in fresh:
                it["preview_url"] = fresh[sid].get("preview_url") or it.get("preview_url")
            if download_one(it, out_dir, ffmpeg):
                _write_back_file(sid, it["file"])
                ok += 1
        print(f"完成 {ok}/{len(ids)}")

    if args.list_files:
        done = [it for it in (lib.get("items") or []) if it.get("file")]
        print(f"已下载 {len(done)} 首：")
        out_dir = resolve_bgm_dir(args.dir)
        for it in done:
            exists = "✓" if (out_dir / it["file"]).is_file() else "✗ 文件丢失"
            print(f" {exists} {it['duration_sec']:>4}s  {it['title'][:34]:<36} {it['file']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
