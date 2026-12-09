#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""开头细声/试音检测与局部静音（纯标准库，只处理 PCM WAV）。

要解决的问题
------------
口播原片开头常有一段很轻的杂音：医生清嗓子、试音的一个「好」、椅子声、呼吸。
它比正式口播低 15 dB 以上，**波形上几乎看不见**，但成片第一秒会「毛」，抖音上很吃亏。
直接剪掉又容易切到第一句的起音 —— 正确做法是**只在两段之间的空白里静音，不动口播**。

判据为什么不能只用「超过某个阈值就算人声」
--------------------------------------------
轻声试音本身也是人声，纯能量阈值会把它当成「第一句」，于是什么都不用处理、问题照旧。
本脚本用**双阈值**：先用底噪定「有没有声音」，再用正常说话电平定「够不够像正式口播」。

1. 10ms 窗算 RMS；底噪 = 前 N 秒的 10 分位，下限夹到 -80 dB（数字静音是 -inf，不夹会算出 -240）。
2. 正式口播电平 = 有声音窗的 85 分位；`loud_thr = 电平 - 8 dB`。
3. 「正式起音」= 连续 80ms 超过 `loud_thr` 的第一个窗。
4. 「细声段」= 起音之前、介于 `底噪+4dB` 与 `loud_thr` 之间的连续窗，最短 50ms。
5. 建议静音 = 首个细声段前 30ms 到（正式起音 − 60ms），**绝不进第一句**。

用法
----
  # 只分析，不改文件
  python check_audio_head.py --audio 数字人原片/原声.wav --duration 2.0

  # 按建议静音，写新 WAV
  python check_audio_head.py --audio in.wav --apply --auto --out out.wav

  # 手动指定区间 + 同时换回视频音轨（画面不重编码）
  python check_audio_head.py --audio in.wav --apply --mute 0.28:1.06 \
      --fade 0.020 --mp4-in main.mp4 --mp4-out main_clean.mp4 --mp4-duration 69.637
"""
from __future__ import annotations

import argparse
import array
import json
import math
import subprocess
import sys
import wave
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

WIN_MS = 10
FLOOR_MIN_DB = -80.0     # 底噪下限，避免数字静音算出 -240
ABS_AUDIBLE_DB = -55.0   # 绝对可闻门槛：低于它一律当底噪（数字静音残留常在 -70 以下）
ATTACK_GUARD_SEC = 0.25  # 起音前这么近的「细声」视为第一句的起音缓坡，不许静音
RECOMMEND_PEAK_DB = -45.0  # 峰值低于此值说明实际听不出来（BGM 一盖就没），不必动刀


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def read_wav(path: Path):
    with wave.open(str(path), "rb") as f:
        ch, sw, sr = f.getnchannels(), f.getsampwidth(), f.getframerate()
        nframes = f.getnframes()
        raw = f.readframes(nframes)
    if sw != 2:
        raise ValueError(f"只支持 16-bit PCM WAV，当前 sampwidth={sw}；"
                         f"先用 ffmpeg -c:a pcm_s16le 转一遍")
    arr = array.array("h")
    arr.frombytes(raw)
    if sys.byteorder == "big":
        arr.byteswap()
    return arr, ch, sr, nframes


def rms_db_frames(samples, ch: int, f0: int, f1: int) -> float:
    """按帧区间算 RMS（dBFS）。samples 是按帧交错的样本数组。"""
    a0, a1 = f0 * ch, f1 * ch
    seg = samples[a0:a1]
    if not seg:
        return FLOOR_MIN_DB
    s = 0
    for v in seg:
        s += v * v
    rms = math.sqrt(s / len(seg)) / 32768.0
    db = 20 * math.log10(rms + 1e-12)
    return round(max(FLOOR_MIN_DB, db), 1)


def percentile(vals, p: float) -> float:
    if not vals:
        return FLOOR_MIN_DB
    vs = sorted(vals)
    return vs[min(len(vs) - 1, max(0, int(len(vs) * p)))]


def analyze(samples, ch: int, sr: int, nframes: int, duration: float) -> dict:
    win = max(1, int(sr * WIN_MS / 1000))
    total = min(nframes, int(sr * duration))
    curve = []
    f = 0
    while f < total:
        e = min(total, f + win)
        curve.append((round(f / sr, 3), rms_db_frames(samples, ch, f, e)))
        f = e
    if not curve:
        return {"error": "音频为空"}

    floor = max(FLOOR_MIN_DB, percentile([d for _, d in curve], 0.10))
    audible_thr = max(ABS_AUDIBLE_DB, min(-20.0, floor + 4.0))
    loud_windows = [d for _, d in curve if d >= audible_thr]
    speech_level = percentile(loud_windows, 0.85) if loud_windows else audible_thr + 10
    loud_thr = round(speech_level - 8.0, 1)

    onset = None
    run = 0
    for t, db in curve:
        if db >= loud_thr:
            run += 1
            if run >= 8:                       # 连续 80ms
                onset = round(max(0.0, t - (run - 1) * WIN_MS / 1000), 3)
                break
        else:
            run = 0

    spans, cur = [], None
    for t, db in curve:
        if onset is not None and t >= onset:
            break
        if db >= audible_thr and db < loud_thr:
            if cur is None:
                cur = {"start": t, "end": t + WIN_MS / 1000, "peak": db}
            else:
                cur["end"] = t + WIN_MS / 1000
                cur["peak"] = max(cur["peak"], db)
        else:
            if cur is not None and cur["end"] - cur["start"] >= 0.05:
                spans.append(cur)
            cur = None
    if cur is not None and cur["end"] - cur["start"] >= 0.05:
        spans.append(cur)

    # 合并相邻段（间隔 <= 30ms 视为同一段）
    merged = []
    for s in spans:
        if merged and s["start"] - merged[-1]["end"] <= 0.03:
            merged[-1]["end"] = s["end"]
            merged[-1]["peak"] = max(merged[-1]["peak"], s["peak"])
        else:
            merged.append(dict(s))
    for s in merged:
        s["start"] = round(s["start"], 3)
        s["end"] = round(s["end"], 3)
        s["contrast_db"] = round(speech_level - s["peak"], 1)

    safe = [s for s in merged if s["end"] <= onset - ATTACK_GUARD_SEC] if onset is not None else []
    recommend = None
    if safe:
        best = max(safe, key=lambda s: s["peak"])
        if best["peak"] >= RECOMMEND_PEAK_DB:
            lo = max(0.0, safe[0]["start"] - 0.03)
            hi = min(max(s["end"] for s in safe) + 0.10, onset - 0.10)
            if hi > lo:
                recommend = [round(lo, 3), round(hi, 3)]

    if recommend:
        peak = max(s["peak"] for s in safe if s["end"] <= recommend[1])
        judgement = (f"开头有一段低电平内容（峰值 {peak} dBFS，比正常口播低约 "
                     f"{round(speech_level - peak, 1)} dB），在第一句起音之前有安全空隙，可静音")
    elif safe:
        peak = max(s["peak"] for s in safe)
        judgement = (f"开头只有 {peak} dBFS 级残响（比口播低 "
                     f"{round(speech_level - peak, 1)} dB），BGM 一盖就听不出来，无需处理")
    elif merged:
        judgement = "检测到低电平段，但它紧贴第一句起音、没有 0.1s 以上安全空隙，建议人工试听后再决定"
    else:
        judgement = "开头就是干净底噪，无需处理"

    return {
        "duration_analyzed": round(total / sr, 3),
        "sample_rate": sr, "channels": ch,
        "noise_floor_dbfs": floor,
        "speech_level_dbfs": round(speech_level, 1),
        "loud_threshold_dbfs": loud_thr,
        "audible_threshold_dbfs": round(audible_thr, 1),
        "speech_onset_sec": onset,
        "quiet_spans_before_onset": merged,
        "recommend_mute": recommend,
        "judgement": judgement,
        "window_curve": [[t, d] for t, d in curve],
    }


def apply_mute(samples, ch: int, sr: int, lo: float, hi: float, fade: float, out: Path) -> dict:
    a = array.array("h", samples)
    nframes = len(a) // ch
    f0, f1 = max(0, int(sr * lo)), min(nframes, int(sr * hi))
    fw = max(1, int(sr * fade))
    for f in range(f0, f1):
        g = 0.0                      # 区间内部全静音
        if f - f0 < fw:              # 起始 20ms 淡出，防爆音
            g = (f - f0) / fw
        elif f1 - f < fw:            # 结束前 20ms 淡回，接第一句不突兀
            g = (f1 - f) / fw
        base = f * ch
        for c in range(ch):
            a[base + c] = int(a[base + c] * g)
    out.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out), "wb") as fp:
        fp.setnchannels(ch)
        fp.setsampwidth(2)
        fp.setframerate(sr)
        fp.writeframes(a.tobytes())
    return {
        "out": out.as_posix(), "muted": [lo, hi],
        "muted_seconds": round(hi - lo, 3), "fade_seconds": fade,
        "before_dbfs": rms_db_frames(samples, ch, f0, f1),
        "after_dbfs": rms_db_frames(a, ch, f0, f1),
        "duration_unchanged": True,
    }


def remux(mp4_in: Path, wav_in: Path, mp4_out: Path, duration: float) -> dict:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-i", str(mp4_in), "-i", str(wav_in),
           "-map", "0:v:0", "-map", "1:a:0",
           "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    if duration > 0:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-movflags", "+faststart", str(mp4_out)]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return {"ok": r.returncode == 0, "mp4_out": mp4_out.as_posix(),
            "note": "视频流 copy 未重编码", "stderr": (r.stderr or "").strip()[:400]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", required=True)
    ap.add_argument("--duration", type=float, default=2.0, help="分析开头多少秒，默认 2.0")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--auto", action="store_true", help="用自动推荐区间")
    ap.add_argument("--mute", default="", help="手动区间，格式 start:end（秒）")
    ap.add_argument("--fade", type=float, default=0.020)
    ap.add_argument("--out", default="")
    ap.add_argument("--mp4-in", default="")
    ap.add_argument("--mp4-out", default="")
    ap.add_argument("--mp4-duration", type=float, default=0.0)
    ap.add_argument("--no-curve", action="store_true", help="不输出逐窗能量曲线")
    args = ap.parse_args()

    audio = Path(args.audio).resolve()
    if not audio.is_file():
        return emit({"ok": False, "error": f"音频不存在：{audio}"}, 2)
    try:
        samples, ch, sr, nframes = read_wav(audio)
    except ValueError as exc:
        return emit({"ok": False, "error": str(exc)}, 2)

    info = analyze(samples, ch, sr, nframes, args.duration)
    if args.no_curve:
        info.pop("window_curve", None)
    else:
        info["window_curve"] = info["window_curve"][:400]

    if not args.apply:
        return emit({"ok": True, "audio": audio.as_posix(), "analysis": info,
                     "next": "确认后加 --apply --auto（或 --mute start:end）执行静音"})

    if args.mute:
        lo, hi = (float(x) for x in args.mute.split(":"))
    elif args.auto and info.get("recommend_mute"):
        lo, hi = info["recommend_mute"]
    else:
        info.pop("window_curve", None)
        return emit({"ok": False, "stage": "mute",
                     "error": "没有可执行区间：既没给 --mute，自动推荐也为空",
                     "analysis": info}, 2)

    out_wav = Path(args.out) if args.out else audio.with_name(audio.stem + "_clean.wav")
    applied = apply_mute(samples, ch, sr, lo, hi, args.fade, out_wav)
    result = {"ok": True, "audio": audio.as_posix(), "analysis": info, "apply": applied}
    if args.mp4_in:
        if not args.mp4_out:
            return emit({"ok": False, "stage": "mp4", "error": "给了 --mp4-in 就必须给 --mp4-out"}, 2)
        result["remux"] = remux(Path(args.mp4_in), out_wav, Path(args.mp4_out), args.mp4_duration)
    return emit(result)


if __name__ == "__main__":
    sys.exit(main())
