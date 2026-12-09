#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""剪映索引的共享存取（INDEX_STORE_V1）。

为什么要这一层
--------------
曲库、贴纸库、音效库、滤镜静态表都是「扫一次就能给所有机器用」的索引。
现在的落点是技能包内 `assets/`，等于**每台机器各扫一遍**：

- 同事 A 扫到 1216 首，写在自己的包里；
- 同事 B 的机器扫不到那么多（剪映面板没滑全），写 295 首，覆盖自己那份；
- 两个人做完片子互相不知道对方扫过什么，白扫。

放一份在**共享的离线依赖包**里（U 盘 / 共享盘 / NAS），谁扫到就往里合并，
所有人直接读现成的，重复劳动就没了。

怎么判断「该放共享还是本机」
--------------------------
- **索引类**（音乐库 / 贴纸库 / 音效库 / 滤镜静态表）→ 可以共享
- **本机专属**（`_local/` 下的 ffmpeg 能力表、人脸缓存、BGM 音频）→ 绝不共享，
  它们描述的是「这台机器能干什么」，别人拿到也没用，还会误导

读写规则
--------
- 读：`<deps>/jianying-index/<name>` 有就用它，否则退到技能包 `assets/<name>`
- 写：共享目录**可写**就写共享（共享是增量合并的，见调用方），
  不可写（只读 U 盘 / 权限不足）就写本地，绝不让保存失败挡住出片

目录约定
--------
    <deps>/jianying-index/剪映音乐库.json
    <deps>/jianying-index/贴纸库.json
    <deps>/jianying-index/剪映音效库.json
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
ASSETS = SKILL / "assets"
SHARED_DIRNAME = "jianying-index"


def _pp():
    import pathportable
    return pathportable


def shared_dir(create: bool = False) -> Path | None:
    """共享索引目录（`<deps>/jianying-index`）。没有离线包就返回 None。

    `create=True` 时尝试建目录（离线包可能是只读 U 盘，建不了就返回 None）。
    """
    try:
        roots = _pp().deps_roots()
    except Exception:  # noqa: BLE001
        return None
    for root in roots:
        d = root / SHARED_DIRNAME
        if d.is_dir():
            return d
        if create:
            try:
                d.mkdir(parents=True, exist_ok=True)
                return d
            except OSError:
                continue
    return None


def shared_writable() -> bool:
    """共享目录能不能写（只读 U 盘 / 权限不足时为 False）。"""
    d = shared_dir()
    if d is None:
        return False
    probe = d / ".write-probe"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def local_path(name: str) -> Path:
    return ASSETS / name


def resolve(name: str) -> Path:
    """**读**哪个文件：共享优先，没有就本地。"""
    d = shared_dir()
    if d is not None:
        p = d / name
        if p.is_file():
            return p
    return local_path(name)


def candidates(name: str) -> list[Path]:
    """所有可能的位置（共享 + 本地），供"取更全的那份"用。"""
    out = []
    d = shared_dir()
    if d is not None:
        out.append(d / name)
    out.append(local_path(name))
    return out


def load_json(name: str, default=None):
    """读 JSON：共享优先；共享不存在或坏掉时退本地。"""
    for p in candidates(name):
        try:
            if p.is_file():
                return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return default


def save_json(name: str, payload, verbose: bool = True) -> Path:
    """写 JSON：共享可写就写共享，否则写本地。返回实际写入的路径。

    注意：调用方负责"合并"（例如曲库按 id 合并新旧），这里只负责落盘位置。
    """
    text = json.dumps(payload, ensure_ascii=False, indent=1) + "\n"
    if shared_writable():
        d = shared_dir()
        if d is not None:
            p = d / name
            try:
                p.write_text(text, encoding="utf-8", newline="\n")
                if verbose:
                    print(f"  · 已写入共享索引：{p}", file=sys.stderr)
                return p
            except OSError:
                pass
    p = local_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")
    if verbose:
        print(f"  · 已写入本机索引：{p}", file=sys.stderr)
    return p


def auto_share(names: list | None = None, verbose: bool = True) -> dict:
    """扫描完**自动**把新条目并进共享索引 —— 剪辑同事不该碰任何命令。

    用户 2026-11-25：「跑的时候让他自动 push 可以吗，我不想让剪辑同事操作代码性的东西，
    最好 AI 自动完成」「剪辑同事只要提供提示词就行」。

    所以在扫描收尾处直接调它：
    - 共享目录不存在/只读/没有新条目 → **静默跳过**，绝不因为分享失败影响出片
    - 有新条目 → 一行提示（让 AI 和日志能看出「这台机器贡献了什么」）

    返回 {"shared": bool, "added": int, "dir": str}，调用方可忽略。
    """
    try:
        d = shared_dir(create=False)
        if d is None:
            return {"shared": False, "reason": "没有共享目录（未配置离线包）"}
        if not shared_writable():
            return {"shared": False, "reason": "共享目录只读"}
        r = push(names, verbose=False)
        added = sum(int(x.get("added") or 0) for x in (r.get("pushed") or []))
        if added and verbose:
            print(f"  ⇅ 已自动并入共享索引：新增 {added} 条（{d}）", file=sys.stderr)
        return {"shared": True, "added": added, "dir": str(d),
                "pushed": r.get("pushed") or [], "skipped": r.get("skipped") or []}
    except Exception as exc:  # noqa: BLE001 —— 分享失败绝不影响主流程
        return {"shared": False, "reason": f"{type(exc).__name__}: {exc}"}


def status() -> dict:
    """体检用：共享索引目录在哪、能不能写、里面有什么。"""
    d = shared_dir()
    files = []
    if d is not None:
        try:
            files = sorted(x.name for x in d.glob("*.json"))
        except OSError:
            files = []
    src_n = 0
    if d is not None:
        try:
            src_n = len(list((d / _SOURCE_DIRNAME).glob("*.json")))
        except OSError:
            src_n = 0
    return {"dir": str(d) if d else "", "writable": shared_writable(),
            "files": files, "sources": src_n}


# 可以共享的索引 —— **白名单制**，不在表里的绝不推出去。
#
# 加进来的标准：内容来自剪映资源库本身（resource_id + 名字），换台机器一样能用。
# 不加的两类，各有理由：
#   ① 本机能力类（_local/ffmpeg_caps、face_cache、BGM 音频）—— 描述「这台机器能干什么」，
#      别人拿到没用还会误导；
#   ② 含密钥/账号的（api-config.json）—— 里面有 API key，推出去等于泄露。
#      这条是硬红线，宁可少共享也不能碰。
SHAREABLE = (
    "剪映音乐库.json",
    "贴纸库.json",
    "剪映音效库.json",
    "滤镜库_静态表.json",
    "特效库_静态表.json",
    "转场库.json",
    "素材库.json",          # 29 个面板 13391 条：贴纸/字体/特效/花字/动画/音色/转场…
    "剪映音乐库_备用.json",
)

# 明确禁止外推的文件（做自测断言用，也防以后有人手滑加进 SHAREABLE）
NEVER_SHARE = (
    "api-config.json",
    "ffmpeg_caps.json",
    "face_cache.json",
)


def _local_candidates(name: str) -> list[Path]:
    return [ASSETS / name, ASSETS / "_local" / name, SKILL / "assets" / "_local" / name]


def _count_of(payload) -> int:
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        for k in ("items", "count", "total"):
            v = payload.get(k)
            if isinstance(v, int):
                return v
            if isinstance(v, list):
                return len(v)
    return 0


_SOURCE_DIRNAME = "_来源"


def machine_snapshot() -> dict:
    """这台机器跑出来的「剪映 json 环境」快照。

    2026-11-25 用户：「他们电脑跑的抓取 json，AI 放的时候也可以把他们的剪映 json 环境放进去」。
    光有合并后的数据不够——出了问题要知道**这份数据是哪台机器、什么剪映版本、面板缓存扫了多少**。
    比如「他的曲库比我多 900 首」，看快照就知道是剪映版本新还是他滑过面板。

    只记环境和条数，**不记个人隐私路径以外的东西**（草稿目录名属于工作路径，必须记，
    否则没法复现）。
    """
    import platform
    import socket
    import time

    info: dict = {
        "machine": socket.gethostname(),
        "user": os.environ.get("USERNAME") or os.environ.get("USER") or "",
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "platform": platform.platform(),
        "python": platform.python_version(),
    }
    try:
        pp = _pp()
        installs = [str(x) for x in pp.jianying_install_dirs()]
        info["jianying"] = {
            "install_dirs": installs[:3],
            "version": Path(installs[0]).name if installs else "",
            "draft_roots": [str(x) for x in pp.draft_roots()][:3],
            "cache_roots": [str(x) for x in pp.jianying_cache_roots()][:3],
        }
    except Exception as exc:  # noqa: BLE001
        info["jianying"] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        import re as _re
        _md = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        _m = _re.search(r"（v(\d+\.\d+)）", _md)      # SKILL.md 里写的是「…（v2.137）」
        info["skill_version"] = _m.group(1) if _m else ""
    except Exception:  # noqa: BLE001
        info["skill_version"] = ""
    counts = {}
    for name in SHAREABLE:
        payload = load_json(name, None)
        if payload is not None:
            counts[name] = _count_of(payload)
    info["index_counts"] = counts
    return info


def push_snapshot(verbose: bool = True) -> Path | None:
    """把本机环境快照写进共享（`_来源/<机器>-<时间>.json`），供排查「谁的数据、什么版本」。"""
    d = shared_dir(create=True)
    if d is None or not shared_writable():
        return None
    src = d / _SOURCE_DIRNAME
    try:
        src.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    snap = machine_snapshot()
    machine = snap.get("machine") or "unknown"
    name = f"{machine}-{snap['at'].replace(':', '').replace(' ', '_')}.json"
    out = src / name
    try:
        # 同一台机器只留最新一份：每次 push 都新建文件的话，
        # 一个人跑十几次就有十几个快照（实测攒到 17 个全是同一台机器），
        # 汇总时根本看不出「有几台机器参与」。
        for old_f in src.glob(f"{machine}-*.json"):
            if old_f.name != name:
                try:
                    old_f.unlink()
                except OSError:
                    pass
        out.write_text(json.dumps(snap, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        if verbose:
            print(f"  · 环境快照：{out}", file=sys.stderr)
        return out
    except OSError:
        return None


def sources() -> list[dict]:
    """共享里已有的机器快照（按时间新→旧）。"""
    d = shared_dir()
    if d is None:
        return []
    src = d / _SOURCE_DIRNAME
    out = []
    if src.is_dir():
        for f in sorted(src.glob("*.json"), reverse=True):
            payload = load_json_path(f)
            if isinstance(payload, dict):
                payload["_file"] = f.name
                out.append(payload)
    return out


def _items_of(payload):
    if isinstance(payload, dict):
        for k in ("items", "stickers", "list"):
            v = payload.get(k)
            if isinstance(v, list):
                return v
    if isinstance(payload, list):
        return payload
    return None


def _item_key(x: dict) -> str:
    for k in ("id", "resource_id", "name", "title"):
        v = x.get(k)
        if v:
            return str(v)
    return ""


def _merge_payload(old, new):
    """按条目 id 做**并集**，同 id 用 new 覆盖。

    为什么不能"取更全的那份"：A 机器扫到 500 首、B 扫到 400 首但大半不同，
    比条数会把 B 那 400 首整个丢掉 —— 越 push 越少，跟"重复利用"的初衷相反。
    曲库/贴纸库/音效库都有稳定 id，天然适合并集。
    """
    ia, ib = _items_of(old), _items_of(new)
    if not isinstance(ia, list) or not isinstance(ib, list):
        # 不是条目结构（配置类）：按字典合并，新的覆盖旧的同名键。
        # 不能比 _count_of —— 它对不带 items 的字典恒为 0，会永远返回旧的那份。
        # 返回值形态必须和正常分支一致（都是 (payload, added)），否则调用方解包崩。
        if isinstance(old, dict) and isinstance(new, dict):
            m = dict(old)
            m.update(new)
            return m, len(set(new) - set(old))
        return new, 0
    by = {}
    for x in ia:
        k = _item_key(x) if isinstance(x, dict) else str(x)
        if k:
            by[k] = x
    added = 0
    for x in ib:
        k = _item_key(x) if isinstance(x, dict) else str(x)
        if k and k not in by:
            added += 1
        if k:
            by[k] = x
    merged = dict(old) if isinstance(old, dict) else {"items": []}
    merged["items"] = list(by.values())
    for k in ("count", "total"):
        if k in merged:
            merged[k] = len(by)
    merged["merged_at"] = __import__("time").strftime("%Y-%m-%d %H:%M:%S")
    return merged, added


def push(names: list[str] | None = None, verbose: bool = True) -> dict:
    """把本地索引灌进共享目录（同名的取「条数更多」的那份，不会越推越少）。"""
    d = shared_dir(create=True)
    if d is None:
        return {"ok": False, "error": "没有可用的离线包目录（或建不了 jianying-index）"}
    if not shared_writable():
        return {"ok": False, "error": f"共享目录只读：{d}"}
    pushed, skipped = [], []
    for name in (names or SHAREABLE):
        best = None
        for lp in _local_candidates(name):
            payload = load_json_path(lp)
            if payload is None:
                continue
            if best is None:
                best = (lp, payload)
            else:
                # 同名可能有两份：随包基线 assets/ 与本机采集 _local/（音效库就是这样）。
                # 只挑"更全的那一份"会把另一份整个丢掉，两份先并起来再跟共享并。
                merged_local, _ = _merge_payload(best[1], payload)
                best = (best[0], merged_local)
        if best is None:
            skipped.append({"name": name, "why": "本地没有"})
            continue
        sp = d / name
        cur = load_json_path(sp)
        if cur is not None:
            # 并集合并：各机器扫到的不同曲目都要留住，越收越全
            merged, added = _merge_payload(cur, best[1])
            if added == 0:
                skipped.append({"name": name,
                                "why": f"共享已有 {_count_of(merged)} 条，本地没有新条目"})
                continue
            sp.write_text(json.dumps(merged, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            pushed.append({"name": name, "from": str(best[0]), "added": added,
                           "total": _count_of(merged)})
            if verbose:
                print(f"  ↑ {name}：新增 {added} 条 → 共 {_count_of(merged)} 条", file=sys.stderr)
            continue
        sp.write_text(json.dumps(best[1], ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        pushed.append({"name": name, "from": str(best[0]), "added": _count_of(best[1]),
                       "total": _count_of(best[1])})
        if verbose:
            print(f"  ↑ {name}：首次写入 {_count_of(best[1])} 条 ← {best[0]}", file=sys.stderr)
    snap = push_snapshot(verbose=verbose)
    return {"ok": True, "dir": str(d), "pushed": pushed, "skipped": skipped,
            "snapshot": str(snap) if snap else ""}


def pull(verbose: bool = True) -> dict:
    """把共享索引拉回本地（共享更全时才覆盖本地）。"""
    d = shared_dir()
    if d is None:
        return {"ok": False, "error": "没有共享索引目录"}
    got = []
    for name in SHAREABLE:
        sp = d / name
        if not sp.is_file():
            continue
        cur = load_json_path(sp)
        home = ASSETS / name
        old = load_json_path(home)
        home.parent.mkdir(parents=True, exist_ok=True)
        if old is not None:
            merged, added = _merge_payload(old, cur)
            if added == 0:
                continue
            home.write_text(json.dumps(merged, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            got.append({"name": name, "added": added, "total": _count_of(merged)})
            if verbose:
                print(f"  ↓ {name}：拉回新增 {added} 条 → 共 {_count_of(merged)} 条", file=sys.stderr)
            continue
        home.write_text(json.dumps(cur, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        got.append({"name": name, "added": _count_of(cur), "total": _count_of(cur)})
        if verbose:
            print(f"  ↓ {name}：{_count_of(cur)} 条 → {home}", file=sys.stderr)
    return {"ok": True, "dir": str(d), "pulled": got}


def load_json_path(p: Path):
    try:
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return None


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="剪映索引的共享存取（放离线包里，多机复用）")
    ap.add_argument("--status", action="store_true", help="看共享目录在哪、能不能写、有哪些索引（默认）")
    ap.add_argument("--push", action="store_true", help="把本地索引灌进共享（取更全的那份）")
    ap.add_argument("--pull", action="store_true", help="把共享索引拉回本地")
    ap.add_argument("--snapshot", action="store_true", help="只写本机环境快照（谁的机器/剪映版本/条数）")
    ap.add_argument("--sources", action="store_true", help="列共享里已有哪些机器的快照")
    ap.add_argument("--json", action="store_true", help="给调用方读的 JSON")
    args = ap.parse_args()

    if args.sources:
        r = {"ok": True, "sources": sources()}
    elif args.snapshot:
        p = push_snapshot(verbose=not args.json)
        r = {"ok": bool(p), "snapshot": str(p) if p else ""}
    elif args.push:
        r = push(verbose=not args.json)
    elif args.pull:
        r = pull(verbose=not args.json)
    else:
        r = status()
    print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if r.get("ok", True) else 2


if __name__ == "__main__":
    sys.exit(main())
