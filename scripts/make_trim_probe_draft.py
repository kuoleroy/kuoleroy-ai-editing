#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""造一个「分段验证」测试工程：主视频轨 / 原声轨各拆 N 段，剪映点开就能判断切点对不对。

为什么需要它：TRIM_IN_DRAFT_V1 让气口剪直接在工程里表达（零重编码、切点可拖），
但「JSON 层正确」不等于「剪映认」。实测只能靠人点开看，所以素材自带刻度：

  - 每 3 秒一个色块，中央超大数字 = **原片真实秒数**（不是段内秒数）
  - 每段一条不同的音调（440 / 554 / 659 / 880 / 1109 Hz）

于是只要看一眼、听一耳就能判断三件事：
  1. 段序对不对：默认保留 A(0-3) / C(6-9) / E(12-15)，画面应直接 A→C→E，数字 0→1→2 后跳 6
  2. 切点准不准：数字跳变处的画面必须正好换色块，不允许出现半秒旧画面
  3. 原声有没有跟着切：音调必须和色块同一刻跳（440 → 659 → 1109），
     若声音仍是连续的 5 段音阶，说明只切了画面没切原声 —— 这是最容易漏的 bug

用法：
    python scripts/make_trim_probe_draft.py                      # 造到默认草稿目录
    python scripts/make_trim_probe_draft.py --keep 0-3,6-9,12-15
    python scripts/make_trim_probe_draft.py --dry-run            # 只生成素材，不写草稿
    python scripts/make_trim_probe_draft.py --name "_测试_可删" --json
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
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
TOTAL = 15.0                      # 素材总长（秒）
FONT_CN = r"C\:/Windows/Fonts/msyh.ttc"
FONT_NUM = r"C\:/Windows/Fonts/arial.ttf"

# 5 个 3 秒刻度块：色 / 音调 / 段落名
BLOCKS = [
    (0.0, "#C0392B", 440, "A"),
    (3.0, "#E67E22", 554, "B"),
    (6.0, "#27AE60", 659, "C"),
    (9.0, "#2980B9", 880, "D"),
    (12.0, "#8E44AD", 1109, "E"),
]
BLOCK_DUR = 3.0
DEFAULT_KEEP = "0-3,6-9,12-15"
DEFAULT_NAME = "_测试_分段验证_可删"


def log(msg: str) -> None:
    print(f"[造工程] {msg}", file=sys.stderr, flush=True)


def parse_keep(spec: str) -> list[tuple[float, float]]:
    """`0-3,6-9` → [(0.0, 3.0), (6.0, 3.0)]，元素是 (起点, 时长)。"""
    out: list[tuple[float, float]] = []
    for chunk in (spec or "").replace("，", ",").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" not in chunk:
            raise SystemExit(f"--keep 要写成 起-止（秒），收到 {chunk!r}")
        a, b = chunk.split("-", 1)
        s, e = float(a), float(b)
        if e <= s:
            raise SystemExit(f"--keep 区间 {chunk!r} 止必须大于起")
        if e > TOTAL + 1e-6:
            raise SystemExit(f"--keep 区间 {chunk!r} 超出素材长度 {TOTAL}s")
        out.append((s, e - s))
    if not out:
        raise SystemExit("--keep 为空，至少给一段")
    return out


def build_media(dest: Path) -> tuple[Path, Path]:
    """生成刻度视频 + 抽好的原声 wav。返回 (mp4, wav)。"""
    dest.mkdir(parents=True, exist_ok=True)
    video = dest / "probe_source.mp4"
    voice = dest / "probe_voice.wav"
    if video.is_file() and voice.is_file():
        log(f"素材已有，直接复用：{video.name} / {voice.name}")
        return video, voice

    ffmpeg = fflocate.find_or_raise("ffmpeg")
    inputs: list[str] = []
    for idx, (t0, color, freq, _label) in enumerate(BLOCKS):
        inputs += ["-f", "lavfi", "-i",
                   f"color=c=0x{color.lstrip('#')}:s={W}x{H}:d={BLOCK_DUR}:r={FPS}"]
        inputs += ["-f", "lavfi", "-i",
                   f"sine=f={freq}:d={BLOCK_DUR}:sample_rate=48000"]
    n = len(BLOCKS)

    chains: list[str] = []
    for idx, (t0, _color, _freq, label) in enumerate(BLOCKS):
        base = int(round(t0))
        # 中央超大数字 = 原片真实秒数（t 是本段内时间，加基准偏移）
        big = (f"drawtext=fontfile='{FONT_NUM}':"
               f"text='%{{eif\\:trunc(t)+{base}\\:d}}':"
               f"fontsize=420:fontcolor=white@0.95:"
               f"x=(w-text_w)/2:y=(h-text_h)/2")
        tag = (f"drawtext=fontfile='{FONT_NUM}':"
               f"text='SEG {label}   {base}-{base + 3}s':"
               f"fontsize=76:fontcolor=white@0.9:"
               f"x=(w-text_w)/2:y=h*0.22")
        chains.append(f"[{idx * 2}:v]{big},{tag}[v{idx}]")

    chains.append("".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[v]")
    for i in range(n):
        chains.append(f"[{i * 2 + 1}:a]afade=t=in:d=0.008,"
                      f"afade=t=out:st={BLOCK_DUR - 0.008:.3f}:d=0.008[a{i}]")
    chains.append("".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[a]")

    log(f"生成刻度素材 {TOTAL:.0f}s / {W}x{H}@{FPS}…")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *inputs,
           "-filter_complex", ";".join(chains),
           "-map", "[v]", "-map", "[a]",
           "-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
           "-t", str(TOTAL), str(video)]
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0 or not video.is_file():
        raise SystemExit(f"素材生成失败：{(r.stderr or '').strip()[:600]}")

    r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                        "-i", str(video), "-vn", "-ac", "1", "-ar", "48000",
                        "-c:a", "pcm_s16le", str(voice)],
                       capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0 or not voice.is_file():
        raise SystemExit(f"原声抽取失败：{(r.stderr or '').strip()[:600]}")
    log(f"素材就绪：{video}（{video.stat().st_size // 1024}KB）")
    return video, voice


def build_draft(keep: list[tuple[float, float]], drafts: Path, name: str,
                media_dir: Path) -> tuple[Path, Path, Path]:
    """按 build_full_draft 的结构建：主视频 N 段 + 原声 N 段（同切点）+ 一条说明。

    ⚠ 素材必须在 `create_draft()` **之后**生成：allow_replace=True 会清空同名目录，
    先放进去的 probe_media 会被一起删掉（踩过一次）。
    """
    import pyJianYingDraft as jy

    drafts.mkdir(parents=True, exist_ok=True)
    folder = jy.DraftFolder(str(drafts))
    script = folder.create_draft(name, W, H, fps=FPS, allow_replace=True)
    # 探针脚本会在剪映草稿目录里留一个工程；不说一句，同事会以为是自己的片子
    print(f"[探针] 已在 {drafts} 创建草稿「{name}」，看完可手动删除",
          file=sys.stderr, flush=True)
    target = drafts / name

    video, voice = build_media(media_dir)

    vref = script.append_track(jy.TrackSpec(jy.TrackType.video, name="视频分镜"))
    aref = script.append_track(jy.TrackSpec(jy.TrackType.audio, name="原声"))
    tref = script.append_track(jy.TrackSpec(jy.TrackType.text, name="测试说明"))

    vmat = jy.VideoMaterial(str(video), material_name=video.name)
    amat = jy.AudioMaterial(str(voice), material_name=voice.name)

    # target 首尾相接；source 指回原片的保留区间 —— 这是整个方案的核心表达
    pos = 0
    plan: list[dict] = []
    for s, dur in keep:
        du = int(round(dur * SEC))
        seg = jy.VideoSegment(vmat, jy.Timerange(pos, du),
                              source_timerange=jy.Timerange(int(round(s * SEC)), du),
                              volume=0.0)
        script.add_segment(seg, vref)
        aseg = jy.AudioSegment(amat, jy.Timerange(pos, du),
                               source_timerange=jy.Timerange(int(round(s * SEC)), du),
                               volume=1.0)
        script.add_segment(aseg, aref)
        plan.append({"source_in": s, "duration": dur, "target_in": pos / SEC})
        pos += du

    labels = []
    for s, dur in keep:
        hit = next((b for b in BLOCKS if abs(b[0] - s) < 1e-6), None)
        labels.append(f"{hit[3]}({int(s)}-{int(s + dur)}s)" if hit else f"{int(s)}s")
    hint = (f"分段测试 {'→'.join(labels)}　缺段即正确\n"
            f"听音调 {len(keep)} 跳 / 看数字跳变 = 切点")
    tseg = jy.TextSegment(
        hint, jy.Timerange(0, pos), font=jy.FontType.文轩体,
        style=jy.TextStyle(size=42, bold=True, color=(1.0, 1.0, 1.0),
                           align=1, auto_wrapping=False),
        border=jy.TextBorder(color=(0.0, 0.0, 0.0), width=8),
        clip_settings=jy.ClipSettings(transform_y=-0.34))
    script.add_segment(tseg, tref)

    script.save()
    log(f"工程已写出：{target}（{len(keep)} 段 × 2 轨，总长 {pos / SEC:.2f}s）")
    return target, video, voice


def make_preview(video: Path, keep: list[tuple[float, float]], out: Path) -> Path | None:
    """把 keep 区间按顺序拼成一段 mp4 —— 这就是「工程理应播成什么样」。

    剪映里点开前先看这个，能分清是「工程建错了」还是「剪映渲染有差异」。
    """
    ffmpeg = fflocate.find("ffmpeg")
    if not ffmpeg:
        return None
    n = len(keep)
    chains = []
    for i, (s, dur) in enumerate(keep):
        chains.append(f"[0:v]trim={s}:{s + dur},setpts=PTS-STARTPTS[v{i}]")
        chains.append(f"[0:a]atrim={s}:{s + dur},asetpts=PTS-STARTPTS[a{i}]")
    chains.append("".join(f"[v{i}][a{i}]" for i in range(n))
                  + f"concat=n={n}:v=1:a=1[v][a]")
    r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                        "-i", str(video), "-filter_complex", ";".join(chains),
                        "-map", "[v]", "-map", "[a]",
                        "-c:v", "libx264", "-crf", "22", "-preset", "veryfast",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                        str(out)],
                       capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0 or not out.is_file():
        log(f"预览生成失败（不影响工程）：{(r.stderr or '').strip()[:300]}")
        return None
    return out


def make_cover(video: Path, out: Path) -> bool:
    """抽一帧当封面（剪映草稿列表的缩略图，没有就是灰卡）。"""
    try:
        ffmpeg = fflocate.find("ffmpeg")
        if not ffmpeg:
            return False
        r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                            "-ss", "1", "-i", str(video), "-frames:v", "1",
                            "-q:v", "3", str(out)],
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        return r.returncode == 0 and out.is_file()
    except Exception as exc:  # noqa: BLE001
        log(f"封面抽取失败（不影响打开）：{exc}")
        return False


def finalize(draft: Path, drafts: Path, name: str, full_us: int) -> dict:
    """照 build_full_draft 的收尾补齐工程文件。

    pyJianYingDraft 只写 draft_content.json，其余全靠这一步：
    `draft_meta_info.json` 的 name / fold_path / duration 全是模板里的空串，
    `Timelines/` 那一套（project.json + 时间线目录）也一个都没有。
    不补的话剪映 11.x 的列表里可能压根不显示这个工程，或者打开后看不到时间线。
    """
    import build_full_draft as bfd

    content_path = draft / "draft_content.json"
    meta_path = draft / "draft_meta_info.json"
    data = json.loads(content_path.read_text(encoding="utf-8"))
    timeline_id = data["id"]
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    now_us = time.time_ns() // 1000
    now_s = now_us // SEC

    meta.update({
        "cloud_draft_cover": False,
        "draft_cover": "draft_cover.jpg",
        "draft_fold_path": draft.as_posix(),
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

    tl_dir = draft / "Timelines" / timeline_id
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
    bfd.write_json(draft / "Timelines" / "project.json", project_json)
    bfd.write_json(draft / "Timelines" / "project.json.bak", project_json)
    tl_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(content_path, tl_dir / "draft_content.json")
    shutil.copy2(content_path, tl_dir / "draft_content.json.bak")
    cover = draft / "draft_cover.jpg"
    if cover.is_file():
        shutil.copy2(cover, tl_dir / "draft_cover.jpg")
        shutil.copy2(cover, tl_dir / "template-2.tmp")
    bfd.neutral_aux(draft, timeline_id, now_s)
    return {"timeline_id": timeline_id, "meta_name": meta["draft_name"]}


def verify(draft: Path, keep: list[tuple[float, float]]) -> dict:
    """回读 draft_content.json，确认段数 / 相接 / source 起点都对。"""
    f = draft / "draft_content.json"
    if not f.is_file():
        return {"ok": False, "error": "draft_content.json 不存在"}
    data = json.loads(f.read_text(encoding="utf-8"))
    out: dict = {"ok": True, "tracks": {}, "problems": []}
    want = len(keep)
    for t in data.get("tracks") or []:
        name = t.get("name") or ""
        segs = t.get("segments") or []
        if name not in ("视频分镜", "原声"):
            continue
        out["tracks"][name] = {"segments": len(segs), "detail": []}
        expect_pos = 0
        for i, s in enumerate(segs):
            src, tgt = s["source_timerange"], s["target_timerange"]
            out["tracks"][name]["detail"].append({
                "source_in": round(src["start"] / SEC, 3),
                "duration": round(src["duration"] / SEC, 3),
                "target_in": round(tgt["start"] / SEC, 3),
            })
            if i < want and abs(src["start"] / SEC - keep[i][0]) > 1e-3:
                out["problems"].append(f"{name} 第 {i + 1} 段 source_in "
                                       f"{src['start'] / SEC:.3f} ≠ 期望 {keep[i][0]}")
            if abs(tgt["start"] - expect_pos) > 1000:      # 1ms
                out["problems"].append(f"{name} 第 {i + 1} 段 target_in "
                                       f"{tgt['start'] / SEC:.3f} 与前段不相接")
            expect_pos = tgt["start"] + tgt["duration"]
        if len(segs) != want:
            out["problems"].append(f"{name} 段数 {len(segs)} ≠ 期望 {want}")
    if set(out["tracks"]) != {"视频分镜", "原声"}:
        out["problems"].append(f"轨道缺失，只有 {list(out['tracks'])}")

    # 剪映 11.x 认不认这个草稿，取决于收尾这一套：meta 字段 + Timelines/
    meta_f = draft / "draft_meta_info.json"
    meta = json.loads(meta_f.read_text(encoding="utf-8")) if meta_f.is_file() else {}
    tl_ok = (draft / "Timelines" / "project.json").is_file()
    meta_ok = bool(meta.get("draft_name")) and bool(meta.get("draft_fold_path"))
    out["timelines"] = tl_ok
    out["meta_filled"] = meta_ok
    if not tl_ok:
        out["problems"].append("缺 Timelines/project.json（剪映 11.x 列表里可能不显示该草稿）")
    if not meta_ok:
        out["problems"].append("draft_meta_info.json 的 draft_name / draft_fold_path 为空")

    out["ok"] = not out["problems"]
    return out


def main() -> int:
    ap = argparse.ArgumentParser(
        description="造一个分段验证用的测试剪映工程（素材自带刻度，点开即可判断切点）")
    ap.add_argument("--keep", default=DEFAULT_KEEP,
                    help=f"保留区间，秒，逗号分隔（默认 {DEFAULT_KEEP}）")
    ap.add_argument("--name", default=DEFAULT_NAME, help=f"工程名（默认 {DEFAULT_NAME}）")
    ap.add_argument("--drafts-dir", default="",
                    help="剪映草稿目录；不给则用 pathportable 解析（本机真实草稿根）")
    ap.add_argument("--media-dir", default="",
                    help="刻度素材目录；默认放工程目录内 probe_media（自包含）")
    ap.add_argument("--dry-run", action="store_true", help="只生成素材，不写剪映草稿")
    ap.add_argument("--json", action="store_true", help="输出 JSON（默认人读）")
    args = ap.parse_args()

    keep = parse_keep(args.keep)

    # 先定草稿位置：素材默认落在工程目录内 → 工程自包含，剪映里删掉就彻底清干净
    drafts: Path | None = None
    if not args.dry_run:
        if args.drafts_dir:
            drafts = Path(args.drafts_dir)
        else:
            roots = pp.draft_roots()
            if not roots:
                raise SystemExit("找不到剪映草稿目录，用 --drafts-dir 指定")
            drafts = roots[0]

    if args.media_dir:
        media_dir = Path(args.media_dir)
    elif drafts:
        media_dir = drafts / args.name / "probe_media"
    else:
        media_dir = SKILL_DIR / "assets" / "_local" / "probe"

    if args.dry_run:
        video, voice = build_media(media_dir)
        payload = {"ok": True, "dry_run": True, "video": str(video),
                   "voice": str(voice), "keep": keep}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    draft, video, voice = build_draft(keep, drafts, args.name, media_dir)
    preview = make_preview(video, keep, draft / "probe_preview.mp4")
    has_cover = make_cover(video, draft / "draft_cover.jpg")
    full_us = int(round(sum(d for _, d in keep) * SEC))
    fin = finalize(draft, drafts, args.name, full_us)
    chk = verify(draft, keep)

    payload = {"ok": chk["ok"], "draft": str(draft), "video": str(video),
               "voice": str(voice), "keep": keep, "verify": chk,
               "cover": has_cover, "preview": str(preview) if preview else "",
               "timeline_id": fin["timeline_id"],
               "hint": "剪映里打开后重点看：段序、数字跳变处是否正好换色块、"
                       "音调是否与色块同一刻跳"}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"工程：{draft}")
        print(f"素材：{video.name} / {voice.name}")
        print(f"封面：{'已补 draft_cover.jpg' if has_cover else '未补（列表里会是灰卡）'}")
        if preview:
            print(f"预期效果预览：{preview.name}（先用播放器看这个，再对比剪映里播的）")
        for tname, info in chk["tracks"].items():
            print(f"  {tname}：{info['segments']} 段")
            for d in info["detail"]:
                print(f"    源 {d['source_in']:>5.2f}s 时长 {d['duration']:.2f}s"
                      f" → 时间轴 {d['target_in']:>5.2f}s")
        if chk["problems"]:
            print("问题：")
            for p in chk["problems"]:
                print("  -", p)
        else:
            print("校验：段数、相接、source 起点全部一致")
    return 0 if chk["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
