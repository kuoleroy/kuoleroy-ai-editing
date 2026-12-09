#!/usr/bin/env python3
"""剪映 BGM 库导出：把本地音乐文件夹扫成 assets/音乐库.json，供任务单按关键词点名。

为什么 BGM 不走「剪映原生 resource_id」这条路
------------------------------------------------
剪映草稿里，本地导入的音频素材是 `type: "extract_music"`，只认 `path`（真实文件）；
只有剪映音乐库里的曲子才会带服务端 `resource_id` / `music_id`。实测真实爆款工程
（`2026-11-12-壬医生医生——肝癌皮肤痒-抖音版v1`）的 BGM 轨就是 `extract_music` +
`D:\\work\\素材\\BGM\\鼓点_强节拍卡点_471.mp3`——**用的是本地文件，不是音乐库**。

所以 BGM 的「库」不是 id 清单，而是**文件清单 + 许可状态**。这个脚本只做三件事：
扫目录、读同目录的 `*.license.json`、按关键词挑。纯标准库，不联网、不改文件。

用法
----
    python scripts/sync_bgm_library.py --scan                  # 看现有曲目与许可
    python scripts/sync_bgm_library.py --export                # 写 assets/音乐库.json
    python scripts/sync_bgm_library.py --pick 卡点              # 按关键词挑（默认可商用优先）
    python scripts/sync_bgm_library.py --pick 卡点 --all-licenses   # 含不可商户，会标警告
    python scripts/sync_bgm_library.py --scan --dir "D:/别的/BGM"

许可判定
--------
`license_grade` 取 `safe` / `unknown`；只有 `safe` 才算 `commercial_ok=true`。
依据 `ONLINE_ASSETS_V1`：许可不明 = 禁止商用，只能内部试听。挑到 `unknown` 的曲目时
脚本会明确打印警告，不会静默让人用进商用片。
"""

from __future__ import annotations
import fflocate

import sys

import argparse
import datetime as _dt
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ASSETS = Path(__file__).resolve().parent.parent / "assets"
LIB_OUT = ASSETS / "音乐库.json"
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".flac", ".aac", ".ogg"}

# 文件名里出现这些词就当风格标签（命中即打标，纯中文也行）
STYLE_WORDS = [
    "卡点", "鼓点", "律动", "推进", "明快", "轻快", "昂扬", "收尾", "正向", "节奏",
    "放克", "funk", "funk on", "funk", "电子", "轻音乐", "钢琴", "吉他", "治愈",
    "紧张", "悬疑", "温暖", "励志", "燃", "欢快", "舒缓", "安静", "科技", "搞笑",
]
# 适合口播的默认音量区间（company-standard：BGM 6%–19%）
BGM_VOLUME_DEFAULT = 12


def find_root(explicit: str = "") -> Path | None:
    """BGM 根目录：显式 > 环境变量 BGM_DIR > 已有清单里的 root_hint。"""
    for cand in (explicit, os.environ.get("BGM_DIR", ""),
                 (json.loads(LIB_OUT.read_text(encoding="utf-8")).get("root_hint", "")
                  if LIB_OUT.is_file() else "")):
        if cand and Path(cand).is_dir():
            return Path(cand)
    return None


# MPEG1 Layer3 比特率表（kbps）与采样率表
_BR_V1 = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0]
_BR_V2 = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0]
_SR = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}


def _mp3_info(path: Path) -> dict:
    """纯标准库估 MP3 时长：优先 Xing/Info 帧数（准），否则按首帧码率算（约 ±10%）。

    没有 ffprobe 的机器也能给出可用时长，避免「挑 BGM 时不知道够不够长」。
    """
    try:
        data = path.read_bytes()[: 400_000]
    except Exception:  # noqa: BLE001
        return {}
    # 跳过 ID3v2
    off = 10 + int.from_bytes(data[6:10], "big") if data[:3] == b"ID3" and len(data) > 10 else 0
    i = off
    while i < len(data) - 4:
        if data[i] != 0xFF or (data[i + 1] & 0xE0) != 0xE0:
            i += 1
            continue
        ver = (data[i + 1] >> 3) & 0x03      # 3=MPEG1, 2=MPEG2, 0=MPEG2.5
        layer = (data[i + 1] >> 1) & 0x03
        bri = (data[i + 2] >> 4) & 0x0F
        sri = (data[i + 2] >> 2) & 0x03
        if ver == 1 or layer != 1 or bri in (0, 15) or sri == 3:
            i += 1
            continue
        br = (_BR_V1 if ver == 3 else _BR_V2)[bri] * 1000
        sr = _SR[ver][sri]
        spf = 1152 if ver == 3 else 576
        # Xing / Info 头里有总帧数
        win = data[i:i + 200]
        for tag in (b"Xing", b"Info"):
            p = win.find(tag)
            if p >= 0 and len(win) > p + 8:
                flags = int.from_bytes(win[p + 4:p + 8], "big")
                if flags & 1 and len(win) >= p + 12:
                    frames = int.from_bytes(win[p + 8:p + 12], "big")
                    if frames:
                        return {"duration_sec": round(frames * spf / sr, 2), "source": "xing"}
        total = path.stat().st_size - i
        return {"duration_sec": round(total * 8 / br, 2), "source": "estimate"}
    return {}


def probe_duration(path: Path) -> tuple[float | None, str]:
    """时长：ffprobe 优先，其次纯标准库估。返回 (秒, 来源)。"""
    exe = fflocate.find("ffprobe")
    if exe:
        try:
            r = subprocess.run([exe, "-v", "error", "-show_entries", "format=duration",
                                "-of", "csv=p=0", str(path)],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
            if r.stdout.strip():
                return round(float(r.stdout.strip()), 2), "ffprobe"
        except Exception:  # noqa: BLE001
            pass
    if path.suffix.lower() == ".mp3":
        info = _mp3_info(path)
        if info:
            return info["duration_sec"], info["source"]
    return None, ""


def tags_of(name: str) -> list[str]:
    low = name.lower()
    out = [w for w in STYLE_WORDS if w.lower() in low]
    # 去重保序
    return list(dict.fromkeys(out))


def pretty_name(stem: str) -> str:
    """`鼓点_强节拍卡点_471` → `强节拍卡点`；`bgm_Keep-the-Funk-ON_mixkit_bgm` 保留原名。"""
    s = re.sub(r"\.(mp3|wav|m4a|flac|aac|ogg)$", "", stem, flags=re.I)
    s = re.sub(r"^(bgm|BGM)_", "", s)
    s = re.sub(r"_?(mixkit|pixabay|bensound)(_bgm)?$", "", s, flags=re.I)
    s = re.sub(r"_\d+$", "", s)
    s = s.replace("_", " ").strip()
    return s or stem


def read_license(audio: Path) -> dict:
    """同目录 `<文件名>.license.json`（有的脚本会写成 `<stem>.license.json`）。"""
    for cand in (audio.with_suffix(audio.suffix + ".license.json"),
                 audio.with_suffix(".license.json")):
        if not cand.is_file():
            continue
        try:
            d = json.loads(cand.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(d, dict):
            return d
    return {}


def harvest(root: Path) -> list[dict]:
    items = []
    for f in sorted(root.rglob("*")):
        if not f.is_file() or f.suffix.lower() not in AUDIO_EXT:
            continue
        lic = read_license(f)
        grade = str(lic.get("license_grade") or "unknown").lower()
        dur, dur_src = probe_duration(f)
        items.append({
            "file": f.relative_to(root).as_posix(),
            "name": pretty_name(f.name),
            "tags": tags_of(f.name),
            "duration_sec": dur,
            "duration_source": dur_src,
            "size_bytes": f.stat().st_size,
            "license": lic.get("license") or "unknown",
            "license_grade": grade,
            "commercial_ok": grade == "safe" and bool(lic.get("verified", True)),
            "source": lic.get("source_page") or lic.get("source_site") or lic.get("candidate_source"),
            "author": lic.get("author"),
            "note": lic.get("note") or lic.get("action_required") or "",
        })
    return items


def summarize(items: list[dict]) -> dict:
    safe = [x for x in items if x["commercial_ok"]]
    return {
        "total": len(items),
        "commercial_ok": len(safe),
        "unknown_license": len(items) - len(safe),
        "duration_known": sum(1 for x in items if x["duration_sec"]),
    }


def export(items: list[dict], root: Path, out: Path) -> dict:
    payload = {
        "version": "BGM_LIBRARY_V1",
        "generated_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "root_hint": root.as_posix(),
        "count": len(items),
        "license_summary": summarize(items),
        "volume_percent_default": BGM_VOLUME_DEFAULT,
        "note": ("BGM 走本地文件（草稿里是 extract_music + path），不是剪映音乐库的 resource_id。"
                 "commercial_ok=false 的曲目依 ONLINE_ASSETS_V1 禁止商用，只能内部试听。"),
        "items": items,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return payload


def load_library() -> dict:
    if not LIB_OUT.is_file():
        return {}
    try:
        return json.loads(LIB_OUT.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def search(lib: dict, words: list[str], commercial_only: bool = True) -> list[dict]:
    """按关键词在 name + tags + file 里找；空关键词返回全部（按可商用优先排序）。"""
    pool = list(lib.get("items") or [])
    if commercial_only:
        pool = [x for x in pool if x.get("commercial_ok")]
    if words:
        hits = []
        for x in pool:
            hay = " ".join([x.get("name", ""), x.get("file", ""), " ".join(x.get("tags") or [])]).lower()
            if all(w.lower() in hay for w in words):
                hits.append(x)
        pool = hits
    return sorted(pool, key=lambda x: (not x.get("commercial_ok"), x.get("name", "")))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan", action="store_true", help="列出目录里的曲目与许可状态")
    ap.add_argument("--export", action="store_true", help="写 assets/音乐库.json")
    ap.add_argument("--pick", nargs="*", default=None, help="按关键词挑，如 --pick 卡点 鼓点")
    ap.add_argument("--dir", default="", help="BGM 根目录（默认 BGM_DIR 环境变量或已有清单里的路径）")
    ap.add_argument("--all-licenses", action="store_true", help="连不可商用的也列出来（会打警告）")
    ap.add_argument("--out", default="", help="输出路径（默认 assets/音乐库.json）")
    args = ap.parse_args()

    lib = load_library()

    if args.scan or args.export:
        root = find_root(args.dir)
        if root is None:
            print("找不到 BGM 目录。用 --dir 指定，或设环境变量 BGM_DIR。")
            print("（BGM 走本地文件，所以必须指到一个真实存在的音乐文件夹）")
            return 2
        items = harvest(root)
        if not items:
            print(f"{root} 下没有音频文件（支持 {'/'.join(sorted(AUDIO_EXT))}）。")
            return 2
        s = summarize(items)
        print(f"BGM 目录：{root}")
        print(f"曲目 {s['total']} 首｜可商用 {s['commercial_ok']}｜许可不明 {s['unknown_license']}"
              f"｜时长已知 {s['duration_known']}")
        for x in items:
            flag = "可商用" if x["commercial_ok"] else "许可不明"
            dur = f"{x['duration_sec']:.1f}s" if x["duration_sec"] else "时长?"
            print(f"  [{flag}] {x['name'][:22]:24s} {dur:>7s}  {x['file']}")
        if args.export:
            out = Path(args.out) if args.out else LIB_OUT
            payload = export(items, root, out)
            print(f"\n已写 {out}（{payload['count']} 首，"
                  f"{out.stat().st_size // 1024}KB）")
        return 0

    if args.pick is not None:
        if not lib:
            print("还没有音乐库清单。先跑：--export --dir <BGM目录>")
            return 2
        hits = search(lib, args.pick, commercial_only=not args.all_licenses)
        scope = " 与 ".join(args.pick) if args.pick else "全部"
        print(f"音乐库 {lib.get('count')} 首｜在「{scope}」里搜"
              f"{'（只含可商用）' if not args.all_licenses else '（含不可商用）'}：")
        if not hits and not args.all_licenses:
            # 可商用里没命中 → 显式降级把许可不明的列出来，但必须带警告，不静默推荐
            hits = search(lib, args.pick, commercial_only=False)
            if hits:
                print("  可商用曲目里没命中。以下是许可不明的（ONLINE_ASSETS_V1：禁止商用，仅试听）：")
                for x in hits[:12]:
                    dur = f"{x['duration_sec']:.0f}s" if x["duration_sec"] else "时长?"
                    print(f"  {x['name'][:24]:26s} {dur:>6s}  {x['license']}  ⚠ 禁止商用")
                print("\n  要用它们必须先确认来源（见 BGM授权待核实.md 的方案 A/B/C）。")
                return 1
        if not hits:
            print("  没命中。换个词，或去掉关键词看全部（--pick）。")
            return 1
        for x in hits[:12]:
            dur = f"{x['duration_sec']:.0f}s" if x["duration_sec"] else "时长?"
            warn = "" if x["commercial_ok"] else "  ⚠ 许可不明，禁止商用"
            print(f"  {x['name'][:24]:26s} {dur:>6s}  {x['license']}{warn}")
        if len(hits) > 12:
            print(f"  …另有 {len(hits) - 12} 首")
        print("\n任务单写法：\"audio\": {\"bgm\": {\"pick\": \""
              + (args.pick[0] if args.pick else "卡点") + "\", \"library\": \"<BGM目录>\"}}")
        return 0

    # 默认：概览
    if lib:
        s = lib.get("license_summary") or {}
        print(f"音乐库 {lib.get('count')} 首（{lib.get('generated_at')}）"
              f"｜可商用 {s.get('commercial_ok')}｜许可不明 {s.get('unknown_license')}")
        for x in (lib.get("items") or [])[:8]:
            print(f"  {'可商用' if x['commercial_ok'] else '许可不明'}  {x['name']}")
        print("\n用法：--scan 看目录 / --export 导出 / --pick 卡点 挑曲子")
    else:
        print("还没有音乐库清单。先跑：--scan --dir <BGM目录>")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
