#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""素材体检（MEDIA_GATE_V1）——进工程前先筛掉黑屏/卡帧/闪帧的废素材。

为什么需要
----------
2026-12-02 同事给的规范里有一条硬要求：

    「素材要求：无黑屏、无卡帧、不闪帧、有动态」

之前我们只按「文件名/搜索词能不能命中文案锚点」选素材（语义匹配），
没检查素材本身能不能看。结果是：图/视频选对了主题，但放进去是一张黑图、
或者视频卡在一个静止帧——观众看到的是「画面卡住」，剪辑人员还得自己删。

这个脚本用 ffmpeg 的物理检测回答「这段素材能不能用」：
- **黑屏**：blackdetect，连续 ≥0.15s 像素全黑 → 弃用
- **卡帧/冻结**：freezedetect，连续 ≥0.6s 画面无变化 → 弃用（开头 1s 内除外，很多素材是首帧定住再动）
- **无动态**：整段几乎全冻结 → 弃用（等于一张图，不配「视频素材」）
- **帧率/分辨率**：低于 24fps 记警告（不弃用，剪映能补帧）

用法
----
    # 单个文件
    python scripts/check_media.py --file a.mp4 --file b.jpg --json out.json

    # 整个目录（只查视频/图片）
    python scripts/check_media.py --dir "D:/视频成片/视频图片素材 - 副本" --out 体检.json

    # 只打印结论，不写文件
    python scripts/check_media.py --dir ./素材

退出码：0 = 全部通过；1 = 有废素材（--strict 时）；2 = 配置/环境错。
"""
import argparse
import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".flv", ".mts"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".heic"}

BLACK_MIN = 0.15        # 黑屏最短判定（秒）
FREEZE_MIN = 0.6        # 冻结最短判定（秒）
FREEZE_HEAD_GRACE = 1.0 # 开头这段的冻结不算（首帧定住很常见）
MIN_FPS = 24.0


def find_ffmpeg() -> str:
    for c in ("ffmpeg", "ffmpeg.exe"):
        p = shutil.which(c)
        if p:
            return p
    for base in ("D:/work/tools", "C:/work/tools"):
        for f in Path(base).glob("*/ffmpeg/ffmpeg.exe"):
            return str(f)
    return ""


def find_ffprobe(ffmpeg: str) -> str:
    if ffmpeg:
        p = Path(ffmpeg).with_name("ffprobe.exe" if ffmpeg.endswith(".exe") else "ffprobe")
        if p.is_file():
            return str(p)
    for c in ("ffprobe", "ffprobe.exe"):
        p = shutil.which(c)
        if p:
            return p
    return ""


def probe(ffprobe: str, path: Path) -> dict:
    """读时长/分辨率/帧率。"""
    r = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate,nb_frames",
         "-show_entries", "format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        d = json.loads(r.stdout or "{}")
    except ValueError:
        return {}
    st = (d.get("streams") or [{}])[0]
    fr = st.get("r_frame_rate") or "0/1"
    try:
        num, den = fr.split("/")
        fps = float(num) / float(den) if float(den) else 0.0
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    try:
        dur = float((d.get("format") or {}).get("duration") or 0)
    except ValueError:
        dur = 0.0
    return {"width": st.get("width"), "height": st.get("height"),
            "fps": round(fps, 2), "duration": round(dur, 3)}


def scan_video(ffmpeg: str, path: Path) -> dict:
    """黑屏 + 冻结一次跑完（两个滤镜串联，只解一遍码）。"""
    vf = (f"blackdetect=d={BLACK_MIN}:pix_th=0.10,"
          f"freezedetect=n=-60dB:d={FREEZE_MIN}")
    try:
        r = subprocess.run([ffmpeg, "-v", "info", "-i", str(path), "-vf", vf,
                            "-an", "-f", "null", "-"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120)
    except subprocess.TimeoutExpired:
        return {"blacks": [], "freezes": [], "timeout": True}
    log = r.stderr or ""
    blacks, freezes = [], []
    cur = None
    for line in log.splitlines():
        s = line.strip()
        if "black_start:" in s:
            try:
                cur = float(s.split("black_start:")[1].split()[0])
            except (IndexError, ValueError):
                cur = None
        elif "black_end:" in s and cur is not None:
            try:
                e = float(s.split("black_end:")[1].split()[0])
                blacks.append([round(cur, 2), round(e, 2)])
            except (IndexError, ValueError):
                pass
            cur = None
        elif "freeze_start:" in s:
            try:
                cur = float(s.split("freeze_start:")[1].split()[0])
            except (IndexError, ValueError):
                cur = None
        elif "freeze_end:" in s and cur is not None:
            try:
                e = float(s.split("freeze_end:")[1].split()[0])
                freezes.append([round(cur, 2), round(e, 2)])
            except (IndexError, ValueError):
                pass
            cur = None
    # 没闭合的最后一段（跑到片尾）
    if cur is not None:
        (blacks if "black" in log.split("black_start:")[-1][:40] else freezes).append(
            [round(cur, 2), None])
    return {"blacks": blacks, "freezes": freezes}


def judge(path: Path, ffmpeg: str, ffprobe: str) -> dict:
    """单个素材的结论。"""
    ext = path.suffix.lower()
    out = {"file": str(path), "name": path.name, "kind": "image" if ext in IMAGE_EXT else "video",
           "ok": True, "issues": [], "warnings": []}

    if ext in IMAGE_EXT:
        # 图片没有「卡帧」问题，但要防全黑图（一张黑图也是废素材）
        if ffmpeg:
            r = subprocess.run(
                [ffmpeg, "-v", "error", "-i", str(path), "-vf", "blackframe=amount=90:threshold=24",
                 "-f", "null", "-"], capture_output=True, text=True,
                encoding="utf-8", errors="replace")
            if "blackframe" in (r.stderr or "") or "black_start" in (r.stderr or ""):
                out["ok"] = False
                out["issues"].append("整图偏黑（blackframe 命中）")
        return out

    info = probe(ffprobe, path) if ffprobe else {}
    out.update({k: info.get(k) for k in ("width", "height", "fps", "duration") if k in info})

    if not ffmpeg:
        out["warnings"].append("没有 ffmpeg，跳过画面检测")
        return out

    sc = scan_video(ffmpeg, path)
    if sc.get("timeout"):
        out["warnings"].append("检测超时（>120s），未完成黑屏/卡帧检查")
        return out
    dur = float(out.get("duration") or 0)

    real_blacks = [b for b in sc["blacks"] if (b[1] is None or b[1] - b[0] >= BLACK_MIN)]
    if real_blacks:
        out["ok"] = False
        out["issues"].append(f"黑屏 {len(real_blacks)} 段：" +
                             "、".join(f"{b[0]}s" + (f"-{b[1]}s" if b[1] else "至尾")
                                      for b in real_blacks[:3]))

    # 开头 1 秒内的冻结是正常首帧，剔掉
    real_friz = [f for f in sc["freezes"]
                 if f[0] >= FREEZE_HEAD_GRACE and (f[1] is None or f[1] - f[0] >= FREEZE_MIN)]
    if real_friz:
        out["ok"] = False
        out["issues"].append(f"卡帧/静止 {len(real_friz)} 段：" +
                             "、".join(f"{f[0]}s" + (f"-{f[1]}s" if f[1] else "至尾")
                                      for f in real_friz[:3]))
    elif sc["freezes"] and dur > 0:
        # 只有开头那一段冻结 → 后半段有没有动？冻住时长过半就是"几乎没动态"
        head_friz = [f for f in sc["freezes"] if f[0] < FREEZE_HEAD_GRACE]
        frozen = sum(((f[1] if f[1] is not None else dur) - f[0]) for f in head_friz)
        if dur > 1.0 and frozen / dur > 0.5:
            out["ok"] = False
            out["issues"].append(f"几乎无动态（冻结占 {frozen / dur:.0%}，等于一张图）")

    fps = out.get("fps") or 0
    if fps and fps < MIN_FPS:
        out["warnings"].append(f"帧率 {fps} < {MIN_FPS}（剪映可补帧，但不建议做慢动作）")
    if not out.get("width"):
        out["warnings"].append("读不到分辨率")
    return out


def _paths_from_json(path: Path, key: str) -> list:
    """从配片结果里取素材路径（默认读 items[].source）。

    这是**主要用法**：全库 7000+ 个素材逐个体检要几十分钟，
    而一条片子真正进工程的只有几十个——只查这些才有意义。
    """
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = d.get(key) if isinstance(d, dict) else d
    if not isinstance(items, list):
        return []
    out = []
    for it in items:
        s = it.get("source") if isinstance(it, dict) else it
        if not s:
            continue
        p = Path(str(s))
        if not p.is_absolute():
            p = path.parent / p
        if p.is_file():
            out.append(p)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="素材体检 MEDIA_GATE_V1")
    ap.add_argument("--file", action="append", default=[], help="单个素材，可重复")
    ap.add_argument("--dir", action="append", default=[], help="目录，递归扫视频/图片，可重复")
    ap.add_argument("--from-json", action="append", default=[],
                    help="从配片结果 json 取 items[].source（推荐：只查要进工程的那几十个）")
    ap.add_argument("--json-key", default="items", help="--from-json 里装列表的键名")
    ap.add_argument("--out", default="", help="结果 json 路径")
    ap.add_argument("--jobs", type=int, default=4, help="并行数")
    ap.add_argument("--strict", action="store_true", help="有废素材时退出码 1")
    args = ap.parse_args()

    targets = [Path(f) for f in args.file if Path(f).is_file()]
    for j in args.from_json:
        targets += _paths_from_json(Path(j), args.json_key)
    targets = list(dict.fromkeys(targets))     # 去重保序
    for d in args.dir:
        p = Path(d)
        if p.is_dir():
            targets += [f for f in p.rglob("*")
                        if f.is_file() and f.suffix.lower() in (VIDEO_EXT | IMAGE_EXT)]

    if not targets:
        print(json.dumps({"ok": False, "error": "没有可检查的素材"}, ensure_ascii=False))
        return 2

    ffmpeg, ffprobe = find_ffmpeg(), ""
    ffprobe = find_ffprobe(ffmpeg)
    if not ffmpeg:
        print(json.dumps({"ok": False, "error": "找不到 ffmpeg"}, ensure_ascii=False))
        return 2

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as ex:
        results = list(ex.map(lambda p: judge(p, ffmpeg, ffprobe), targets))

    bad = [r for r in results if not r.get("ok")]
    payload = {"ok": not bad, "total": len(results), "rejected": len(bad),
               "passed": len(results) - len(bad),
               "results": results}
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
        payload["written"] = args.out

    print(json.dumps({k: payload[k] for k in ("ok", "total", "rejected", "passed", "written")
                      if k in payload}, ensure_ascii=False, indent=2))
    if bad:
        print("\n—— 废素材 ——", file=sys.stderr)
        for r in bad[:20]:
            print(f"  ✗ {r['name']}：{'；'.join(r['issues'])}", file=sys.stderr)
    return 1 if (bad and args.strict) else 0


if __name__ == "__main__":
    sys.exit(main())
