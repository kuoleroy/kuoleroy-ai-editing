#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""ONLINE_AUTOPROVISION_V1 —— 缺素材时自己去网上找，找到即入库，下次直接复用。

为什么要有这个模块
------------------
公司现在本地没有 BGM / 转场音效 / 贴纸。只出「候选清单」对剪辑员没用 ——
他要的是能用上的文件。所以这里把三件事串成一条链：

    本地没有 → 联网找（关键词必须真命中分类）→ 下载落盘 → 写来源 sidecar
    → 更新本地索引 → 返回本地路径

下次同一个需求（比如「转场音效 whoosh」）会先查索引：命中且文件还在，
直接返回，**不联网、不重复下载**。索引坏了或文件被删，才重新找。

许可
----
业务负责人已明确：当前不把版权作为阻断项，优先保证找到可用素材。
因此默认 `license_gate = off`：不因为 unknown / noncommercial 拒绝下载。
但**来源 sidecar 永远写**（站点、页面、直链、许可、时间、sha256），
日后要追溯、要替换、要补授权，凭 sidecar 就能还原。加 `--strict-license`
可恢复旧的硬门禁行为。

用法
----
  # 确保本地有 2 条转场音效（没有就去网上下）
  python provision_assets.py --kind sfx --q whoosh --want 2

  # 确保有 3 首卡点 BGM
  python provision_assets.py --kind bgm --q 卡点 --want 3

  # 只看索引里已有什么（不联网）
  python provision_assets.py --list-cache

  # 强制重新找，忽略缓存
  python provision_assets.py --kind sfx --q 点击 --want 1 --refresh
"""
from __future__ import annotations

import argparse
import csv
import datetime as _dt
import hashlib
import json
import os
import ssl
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
sys.path.insert(0, str(HERE))

import find_online_assets as fo  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

INDEX_VERSION = 1
KIND_DIR = {"bgm": "BGM", "sfx": "音效", "sticker": "贴纸"}
KIND_ALIAS = {"bgm": "bgm", "music": "bgm", "音乐": "bgm", "配乐": "bgm",
              "sfx": "sfx", "音效": "sfx", "转场音效": "sfx", "声音": "sfx",
              "sticker": "sticker", "贴纸": "sticker", "表情": "sticker"}


# ---------------------------------------------------------------- 基础工具

def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def norm_kind(kind: str) -> str:
    k = (kind or "").strip().lower()
    return KIND_ALIAS.get(k, k)


def load_cfg() -> dict:
    return fo.load_config()


def default_lib_root(project: str = "", cfg: dict | None = None) -> Path:
    """素材库根目录——**绝不返回别人机器上的路径**。

    优先级：
      ① `library-config.json` 里显式配的（空字符串=没配，跳过）
      ② 传了 project（单条项目目录）→ **批次根/_素材库**
         （音效/贴纸/BGM 跟着批次一起交付，换机器不会丢）
      ③ `~/素材`（每台机器都有这个目录，最次也不会指向别人的盘）

    2026-11-20 修正：以前配了 `D:/work/素材/BGM`，取父级就成了 `D:/work/素材`，
    于是所有音效都落到「我这台机器」的库，同事打开工程音效轨整条空。
    用户原话：「本地绝对路径以后要绝对禁止，我要做的是同事环境通用」。
    """
    cfg = cfg or load_cfg()
    # ① 环境变量优先：构建器会把「批次根/_素材库」写进来，
    #    这样音效/贴纸/BGM 跟着批次交付，换机器不丢。
    env_root = os.environ.get("JY_LIB_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser()
    try:
        lib = json.loads((SKILL / "assets" / "library-config.json")
                         .read_text(encoding="utf-8"))
        for key in ("bgm", "sfx", "sticker"):
            p = (lib.get("local_libraries") or {}).get(key) or ""
            if p:
                return Path(p).expanduser().parent
    except Exception:  # noqa: BLE001
        pass
    if project:
        pj = Path(project).expanduser()
        # 单条项目是 <批次>/<条目>/，批次根取父级；已经是根就用自己
        root = pj.parent if pj.name and pj.parent.name else pj
        return root / "_素材库"
    return Path.home() / "素材"


def index_path_of(lib_root: Path, cfg: dict | None = None) -> Path:
    cfg = cfg or load_cfg()
    rel = (cfg.get("provision_policy") or {}).get(
        "index_name", "_整理记录/线上素材索引.json")
    return lib_root / rel


def load_index(path: Path) -> dict:
    if not path.is_file():
        return {"version": INDEX_VERSION, "entries": {}}
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(d.get("entries"), dict):
            d["entries"] = {}
        return d
    except Exception:  # noqa: BLE001
        # 索引坏了不能拖死流程：备份后重建
        try:
            path.rename(path.with_suffix(".bad.json"))
        except OSError:
            pass
        return {"version": INDEX_VERSION, "entries": {}}


def save_index(path: Path, idx: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    idx["version"] = INDEX_VERSION
    idx["updated_at"] = _dt.datetime.now().isoformat(timespec="seconds")
    path.write_text(json.dumps(idx, ensure_ascii=False, indent=2), encoding="utf-8")


def cache_key(kind: str, query: str) -> str:
    return f"{kind}|{(query or '').strip().lower()}"


REGISTER_HEADER = ["编号", "素材类型", "名称", "关键词", "来源平台", "来源页面",
                   "下载直链", "许可", "许可等级", "本地路径", "登记时间", "sha256_16"]


def append_register(lib_root: Path, cfg: dict, rows: list) -> Path | None:
    """把本次落盘的素材追加进总登记表，便于跨机交接与日后替换。"""
    if not rows:
        return None
    rel = (cfg.get("provision_policy") or {}).get(
        "register_name", "_整理记录/外部素材登记表.csv")
    path = lib_root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if new:
            w.writerow(REGISTER_HEADER)
        for i, r in enumerate(rows, 1):
            w.writerow([f"AP{_dt.datetime.now():%m%d%H%M}-{i}",
                        KIND_DIR.get(r.get("kind"), r.get("kind")), r.get("name"),
                        r.get("query"), r.get("source_label") or r.get("source"),
                        r.get("page"), r.get("url"), r.get("license"),
                        r.get("license_grade"), r.get("path"),
                        _dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
                        r.get("sha256_16") or ""])
    return path


def sha16(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()[:16]


# ---------------------------------------------------------------- 搜索

def search(kind: str, query: str, limit: int, timeout: float,
           include_unreachable: bool = False) -> tuple:
    """调各源适配器，只收「关键词真命中分类」的候选。

    不可达源默认跳过（Openverse / Commons 在部分网络下 502 / SSL 失败，
    留着会白等十几秒）。贴纸额外保留本地渲染兜底。
    """
    cfg = load_cfg()
    sources = [s for s in cfg.get("sources", [])
               if kind in (s.get("kinds") or [])
               and s.get("adapter") in fo.ADAPTERS
               and (include_unreachable or s.get("reachable_cn") is not False)]
    items, notes, unmatched = [], [], []
    for s in sources:
        fn = fo.ADAPTERS[s["adapter"]]
        try:
            got, notes_i, meta = fn(s, query, limit, timeout)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"{s.get('label')}：{type(exc).__name__}: {exc}")
            continue
        if not meta.get("query_matched"):
            unmatched.append(s.get("label"))
        for c in got:
            c["query_matched"] = bool(meta.get("query_matched"))
        items.extend(c for c in got if c.get("query_matched"))
    return items, notes, unmatched


# ---------------------------------------------------------------- 落盘

def download_one(c: dict, kind_dir: Path, timeout: float,
                 min_bytes: int = 1024) -> dict:
    """下载单条。返回 {ok, file, sidecar, error}。已存在同大小文件则直接复用。"""
    kind_dir.mkdir(parents=True, exist_ok=True)
    if c.get("generator") == "emoji_render":
        name = f"{c['kind']}_{fo.slugify(c.get('text') or 'sticker')}.png"
        out = kind_dir / name
        if out.is_file() and out.stat().st_size > min_bytes:
            return {"ok": True, "file": str(out), "reused": True}
        ok, err = fo.render_sticker(c.get("glyph", ""), c.get("text", ""), out)
        if not ok:
            return {"ok": False, "error": err}
    else:
        ext = Path(fo.urllib.parse.urlparse(c["url"]).path).suffix or ".bin"
        out = kind_dir / f"{c['kind']}_{fo.slugify(c['name'])}_{c['source']}{ext}"
        if out.is_file() and out.stat().st_size > min_bytes:
            return {"ok": True, "file": str(out), "reused": True}
        # 直接落在这个目录，不经过 save_candidate 的 kind 子目录拼接，避免 音效/sfx/ 双层
        try:
            ctx = ssl.create_default_context()
            req = urllib.request.Request(c["url"], headers={"User-Agent": fo.UA})
            with urllib.request.urlopen(req, timeout=max(timeout, 20), context=ctx) as r:
                blob = r.read()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"下载失败：{type(exc).__name__}: {exc}"}
        if len(blob) < min_bytes:
            return {"ok": False, "error": f"下载内容过小（{len(blob)} 字节），疑似被拦"}
        out.write_bytes(blob)

    side = out.with_suffix(out.suffix + ".license.json")
    if not side.is_file():
        side.write_text(json.dumps({
            "file": out.name, "kind": c["kind"], "name": c.get("name"),
            "source": c.get("source"), "source_label": c.get("source_label"),
            "source_page": c.get("page"), "download_url": c.get("url"),
            "license": c.get("license"), "license_grade": c.get("license_grade"),
            "author": c.get("author"),
            "saved_at": _dt.datetime.now().isoformat(timespec="seconds"),
            "sha256_16": sha16(out), "size_bytes": out.stat().st_size,
            "provisioned_by": "ONLINE_AUTOPROVISION_V1",
            "note": "自动补采落盘。来源可追溯；如需替换或补授权，按 download_url 回源。",
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "file": str(out), "sidecar": str(side),
            "size_bytes": out.stat().st_size}


# ---------------------------------------------------------------- 主入口

def ensure(kind: str, query: str, want: int = 2, lib_root: str | Path | None = None,
           timeout: float = 15.0, refresh: bool = False,
           strict_license: bool = False, allow_local_render: bool = True,
           offline: bool = False) -> dict:
    """确保本地库有 `want` 条符合 `query` 的素材，返回可直接用的本地路径。

    返回结构里的 `source` 很关键：
      - "cache"     索引命中，一个字节都没下（复用）
      - "network"   这次新下的
      - "partial"   缓存 + 新下拼够
    """
    kind = norm_kind(kind)
    if kind not in KIND_DIR:
        return {"ok": False, "error": f"未知素材类型 {kind}，只支持 bgm / sfx / sticker"}
    cfg = load_cfg()
    pol = cfg.get("provision_policy") or {}
    lib_root = Path(lib_root).expanduser() if lib_root else default_lib_root(cfg)
    lib_root = lib_root.resolve()
    idx_path = index_path_of(lib_root, cfg)
    idx = load_index(idx_path)
    key = cache_key(kind, query)
    want = max(1, int(want or 1))

    # --- 1) 缓存命中
    files, stale = [], 0
    entry = idx["entries"].get(key) or {}
    for f in entry.get("files") or []:
        p = Path(f.get("path", ""))
        if p.is_file() and p.stat().st_size > int(pol.get("min_file_bytes", 1024)):
            files.append(f)
        else:
            stale += 1

    result = {"ok": True, "kind": kind, "query": query, "lib_root": str(lib_root),
              "index": str(idx_path), "want": want, "cache_hit": 0, "downloaded": [],
              "files": [], "warnings": []}

    if not refresh and len(files) >= want:
        result.update({"source": "cache",
                       "cache_hit": len(files),
                       "files": [f["path"] for f in files[:want]],
                       "items": files[:want],
                       "note": f"索引命中，未联网。共 {len(files)} 条可用。"})
        return result

    if stale:
        result["warnings"].append(f"索引里 {stale} 条文件已丢失，已忽略")

    # --- 2) 联网补
    if offline:
        result.update({"ok": False, "source": "offline",
                       "error": f"离线模式下本地无可用 {kind}「{query}」素材",
                       "files": [], "items": [], "cache_hit": 0})
        result["warnings"].append(f"本地只有 {len(files)} 条符合，想要 {want} 条；已按 --offline 不联网")
        return result

    need = want - len(files)
    items, notes, unmatched = search(kind, query, max(need + 3, 6), timeout)
    result["warnings"].extend(notes)

    if not items:
        msg = (f"关键词「{query}」没命中任何可用素材分类"
               + (f"（{('、'.join(unmatched))} 未匹配）" if unmatched else "")
               + "；换个更具体的词，如 转场/嗖/提示/点击/卡点/紧张")
        result["warnings"].append(msg)

    kind_dir = lib_root / KIND_DIR[kind]
    got = list(files)
    for c in items:
        if len(got) >= want:
            break
        if strict_license:
            g = (cfg.get("license_grades") or {}).get(c.get("license_grade"), {})
            if not g.get("can_download", False):
                result["warnings"].append(
                    f"{c.get('name')} 许可 {c.get('license_grade')} 被 strict 模式拒绝")
                continue
        c = dict(c)
        c["_ack"] = "ONLINE_AUTOPROVISION_V1 自动补采"
        res = download_one(c, kind_dir, timeout,
                           int(pol.get("min_file_bytes", 1024)))
        if not res.get("ok"):
            result["warnings"].append(f"{c.get('name')} 下载失败：{res.get('error')}")
            continue
        rec = {"path": res["file"], "name": c.get("name"), "url": c.get("url"),
               "page": c.get("page"), "source": c.get("source"),
               "source_label": c.get("source_label"),
               "license": c.get("license"), "license_grade": c.get("license_grade"),
               "author": c.get("author"), "kind": kind, "query": query,
               "saved_at": _dt.datetime.now().isoformat(timespec="seconds"),
               "sha256_16": (sha16(Path(res["file"]))
                             if Path(res["file"]).is_file() else ""),
               "reused": bool(res.get("reused"))}
        got.append(rec)
        if not res.get("reused"):
            result["downloaded"].append(rec)

    if not got and kind == "sticker" and allow_local_render:
        local = next((s for s in cfg.get("sources", [])
                      if s.get("adapter") == "emoji_render"), None)
        if local:
            items2, _, _ = fo.adapt_emoji_render(local, query, want, timeout)
            for c in items2:
                c["_ack"] = "本地渲染兜底"
                res = download_one(c, kind_dir, timeout,
                                   int(pol.get("min_file_bytes", 1024)))
                if res.get("ok"):
                    got.append({"path": res["file"], "name": c.get("name"),
                                "source": "emoji_render", "kind": "sticker",
                                "query": query, "license": "自绘，无第三方素材",
                                "license_grade": "safe",
                                "saved_at": _dt.datetime.now().isoformat(timespec="seconds")})
            result["warnings"].append("线上贴纸源没给到，已用本地 emoji 渲染兜底")

    # --- 3) 写索引
    if got:
        idx["entries"][key] = {
            "kind": kind, "query": query,
            "updated_at": _dt.datetime.now().isoformat(timespec="seconds"),
            "files": got,
        }
        save_index(idx_path, idx)
        # 只为这次真下载的登记（复用的已在表里，免得重复刷行）
        reg = append_register(lib_root, cfg, result["downloaded"])
        if reg:
            result["register_csv"] = str(reg)

    result["files"] = [g["path"] for g in got]
    result["items"] = got
    result["cache_hit"] = len(files)
    result["source"] = ("cache" if files and not result["downloaded"]
                        else "partial" if files else "network")
    if not got:
        result["ok"] = False
        result["error"] = f"没能拿到 {kind}「{query}」素材；见 warnings"
        return result
    result["note"] = (f"{len(result['downloaded'])} 条新下载、{len(files)} 条复用；"
                      f"已登记到 {idx_path.name}，下次同需求直接命中本地。")
    return result


def list_cache(lib_root: str | Path | None = None) -> dict:
    cfg = load_cfg()
    lib_root = Path(lib_root).expanduser().resolve() if lib_root else default_lib_root(cfg)
    idx = load_index(index_path_of(lib_root, cfg))
    rows = []
    for k, e in idx.get("entries", {}).items():
        alive = [f for f in (e.get("files") or []) if Path(f.get("path", "")).is_file()]
        rows.append({"key": k, "kind": e.get("kind"), "query": e.get("query"),
                     "count": len(alive), "missing": len(e.get("files") or []) - len(alive),
                     "files": [f["path"] for f in alive],
                     "updated_at": e.get("updated_at")})
    return {"ok": True, "lib_root": str(lib_root), "entries": rows,
            "total": sum(r["count"] for r in rows)}


def main() -> int:
    ap = argparse.ArgumentParser(
        description="缺素材自动联网找 + 落盘入库 + 索引复用（ONLINE_AUTOPROVISION_V1）")
    ap.add_argument("--kind", default="sfx", help="bgm / sfx / sticker")
    ap.add_argument("--q", default="", help="关键词，如 转场 / whoosh / 卡点 / 紧张")
    ap.add_argument("--want", type=int, default=2, help="要几条（默认 2）")
    ap.add_argument("--lib-root", default="", help="素材库根目录（默认读 library-config）")
    ap.add_argument("--timeout", type=float, default=15.0)
    ap.add_argument("--refresh", action="store_true", help="忽略索引缓存，重新联网找")
    ap.add_argument("--strict-license", action="store_true",
                    help="恢复许可硬门禁（默认关闭：不因版权拒下）")
    ap.add_argument("--list-cache", action="store_true", help="只列索引内容，不联网")
    ap.add_argument("--offline", action="store_true", help="只用本地缓存，不联网")
    args = ap.parse_args()

    if args.list_cache:
        r = list_cache(args.lib_root or None)
        return emit(r, 0)

    if not args.q.strip():
        return emit({"ok": False, "error": "必须给 --q 关键词，如 转场 / whoosh / 卡点"}, 2)

    r = ensure(args.kind, args.q, args.want, args.lib_root or None,
               args.timeout, args.refresh, args.strict_license, offline=args.offline)
    return emit(r, 0 if r.get("ok") else 2)


if __name__ == "__main__":
    sys.exit(main())
