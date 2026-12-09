#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一条视频 -> ASR -> 反查是哪条文案 -> 以文案为准出字幕 -> 组成可直接开剪的项目目录。

为什么是这个顺序（用户 2026-11-16 定）：
  文件名靠不住——实拍是 C0215.MP4 这种机器编号，数字人是剪映导出的另一套命名，
  而且编号顺序不等于文案顺序。所以不猜文件名，用内容认亲：
    视频 -> ASR 全文 -> 和每条文案算相似度 -> 定位到那一条 -> 以文案文本为准出字幕。
  「以文案为主」是硬要求：ASR 会把低密度脂蛋白、幽门螺杆菌念错，错字进了字幕就是事故；
  但时间轴只能来自 ASR。两者由 build_subtitles 的强制对齐合并。

配对正确性不靠赌：
  相似度只用来排候选（字符 2-gram），真正的判据是 build_subtitles 的 char_match_rate
  —— 配对了这条文案和 ASR 说的是同一段话，匹配率 0.85+；配错了措辞对不上，掉到 0.3~0.6。
  所以「文案例配错」这件事在这里是能机器拦住的，不用人逐条核对。

商单（用户 2026-11-16 定）：
  标题/条目标记里带「商单」的条目**整条排除**：不生成工程、不出字幕，
  但**仍然参与识别**——只有认出来才知道哪些原片属于商单，才能挑出来交人手剪。
  判据比常规更硬（≥门禁 且 比常规最佳高 0.05 以上），避免常规片被商单抢走。

用法：
  # 全流程：提取 docx（若给的是 docx）-> ASR -> 配对 -> 出字幕 -> 组目录
  python <SKILL_DIR>/scripts/match_and_prepare.py \
      --videos "D:/work/原片/乙医生11月实拍" \
      --scripts "D:/work/原片/乙医生11月实拍/乙医生医生（11月）实拍.docx" \
      --out "D:/work/项目/乙医生11月"

  # 只配对不出字幕、不建目录（先看配得对不对）
  python <SKILL_DIR>/scripts/match_and_prepare.py --videos ... --scripts ... --out ... --dry-run

  # 重跑时跳过已完成的条目（默认开），只补失败的
  python <SKILL_DIR>/scripts/match_and_prepare.py ... --retry-failed

产出：
  <out>/<NN>_<标题>/原片.mp4        硬链，不占额外空间
  <out>/<NN>_<标题>/文案.txt
  <out>/<NN>_<标题>/asr-words.json
  <out>/<NN>_<标题>/字幕.json/srt/ass
  <out>/<NN>_<标题>/匹配.json        候选排序 + 匹配率 + 判定依据
  <out>/匹配汇总.md                  人只看这一个：哪些配好了、哪些要人工确认
  <out>/匹配汇总.csv

失败隔离：单条出错只记该条失败，不影响其他；最后统一报。
纯标准库 + faster-whisper（复用 run_pipeline.transcribe，不重复实现）。
"""
import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_subtitles import (  # noqa: E402
    align_to_script, build_lines, clean, load_protect, load_word_timeline, read_text_any,
)
import zh  # noqa: E402  只准用简体

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".MP4", ".MOV", ".M4V"}


# ---------------------------------------------------------------- 基础工具

def find_bin(name: str) -> str:
    """找 ffprobe/ffmpeg：PATH -> 本机 tools -> 项目内 tools。找不到返回空串。"""
    hit = shutil.which(name)
    if hit:
        return hit
    # 盘符不写死：各盘 tools/ffmpeg 交给 fflocate 统一扫（PORTABLE_PATHS_V1）
    try:
        import fflocate
        hit = fflocate.find(name)
        return str(hit) if hit else ""
    except Exception:  # noqa: BLE001
        pass
    candidates = [
        SKILL / "tools" / "ffmpeg" / f"{name}.exe",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return ""


def probe_duration(video: Path) -> float:
    ff = find_bin("ffprobe")
    if ff:
        try:
            out = subprocess.run([ff, "-v", "error", "-show_entries", "format=duration",
                                  "-of", "csv=p=0", str(video)],
                                 capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
            if out.returncode == 0 and out.stdout.strip():
                return round(float(out.stdout.strip().splitlines()[0]), 3)
        except (subprocess.SubprocessError, ValueError):
            pass
    return 0.0


def bigram_set(text: str) -> set:
    s = clean(text)
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def overlap_score(a: set, b: set) -> float:
    """Szymkiewicz–Simpson：交集 / 较短者。ASR 多出废话、或只转了一段，都不会被过度惩罚。"""
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


# ---------------------------------------------------------------- 文案与视频

def load_scripts(path: Path, out_dir: Path) -> list:
    """返回 [{no,title,text,file}]。给 docx 就先跑提取器，给目录就读 txt。

    2026-11-20 新增：**给目录时，若目录里只有 docx 没有 txt，自动提取**。
    起因是团队的批次目录就是「原片 + 文案 docx」放在一起（没有再分 提取/ 子目录），
    提示词写「原片和文案=<批次目录>」时，原来会报「没找到可用 txt」。
    """
    if path.is_dir():
        _has_txt = any(path.glob("*.txt")) or (path / "提取清单.csv").is_file()
        if not _has_txt:
            _docxs = sorted([x for x in path.glob("*.docx") if not x.name.startswith("~$")],
                            key=lambda x: x.stat().st_mtime, reverse=True)
            if _docxs:
                path = _docxs[0]          # 交给下面的 docx 分支自动提取
    if path.suffix.lower() in (".docx", ".doc"):
        extracted = out_dir / "_文案提取"
        cmd = [sys.executable, str(HERE / "extract_docx_scripts.py"),
               "--docx", str(path), "--out", str(extracted)]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        if r.returncode != 0:
            raise RuntimeError(f"docx 提取失败（rc={r.returncode}）：{(r.stdout or r.stderr)[:400]}")
        path = extracted

    if not path.is_dir():
        raise RuntimeError(f"--scripts 既不是 docx 也不是目录：{path}")

    items = []
    csv_p = path / "提取清单.csv"
    if csv_p.is_file():
        with csv_p.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                p = path / (row.get("文件") or "")
                if not p.is_file():
                    continue
                items.append({"no": int(row.get("序号") or len(items) + 1),
                              "title": row.get("标题") or p.stem,
                              "is_ad": (row.get("类型") or "").strip() == "商单",
                              "text": zh.to_simplified(read_text_any(p)), "file": p.name})
    else:
        for p in sorted(path.glob("*.txt")):
            m = re.match(r"^(\d+)[_、.\s]+(.+)$", p.stem)
            items.append({"no": int(m.group(1)) if m else len(items) + 1,
                          "title": (m.group(2) if m else p.stem),
                          "is_ad": "商单" in p.stem,
                          "text": zh.to_simplified(read_text_any(p)), "file": p.name})
    if not items:
        raise RuntimeError(f"文案目录里没找到可用 txt：{path}")
    return items


def list_videos(root: Path, exclude: Path) -> list:
    vids = []
    for p in sorted(root.iterdir()):
        if p.is_file() and p.suffix in VIDEO_EXT:
            if exclude in p.parents or p.parent == exclude:
                continue
            vids.append(p)
    return vids


# ---------------------------------------------------------------- 核心：配对

def asr_of(video: Path, cache: Path, model: str, log, beam_size: int = 5,
           cpu_threads: int = 0) -> dict:
    """转写（带缓存）。返回 {ok, words_json, secs}。复用 run_pipeline.transcribe。"""
    cache.mkdir(parents=True, exist_ok=True)
    out_json = cache / f"{video.stem}.json"
    if out_json.is_file() and out_json.stat().st_size > 100:
        return {"ok": True, "words_json": out_json, "cached": True}
    from run_pipeline import transcribe
    t0 = time.perf_counter()
    r = transcribe(video, model, out_json, beam_size=beam_size, cpu_threads=cpu_threads)
    r["secs"] = round(time.perf_counter() - t0, 1)
    r["words_json"] = out_json
    log(f"    ASR {video.name}：{r.get('count', 0)} 词 / {r['secs']}s"
        + ("" if r.get("ok") else f"（失败：{r.get('error')}）"))
    return r


def resolve_asr_jobs(requested: int, cfg: dict | None = None) -> int:
    """批量转写开几路。默认按核数给，并给个上限。

    实测（i5-12400F 12 线程 / small / int8 / 89.76s 片）：
      单路 3.97s；两路并行各 5.6s（吞吐 1.4x）；三路 7.6s（1.56x）；再多就开始互相拖。
    单条转写是 12 线程全开最快的，所以「并行」不是让人等得更短，而是让一批更早跑完 ——
    片数少时 1 路反而最快，片数多时 2–3 路最划算。
    """
    if requested and requested > 0:
        return max(1, int(requested))
    cpu = os.cpu_count() or 4
    if (cfg or {}).get("device") == "cuda":
        return 1  # 显卡上单条已经很快，多路只会抢显存
    return max(1, min(3, cpu // 4))


def pretranscribe(videos: list, cache: Path, model: str, jobs: int, beam_size: int,
                  log, cpu_threads: int = 0) -> dict:
    """先并行把所有片子转完，再做配对。

    为什么拆成两步：转写只吃 CPU、彼此独立，是整条链路唯一的瓶颈；
    配对是纯内存的 bigram 计算，几毫秒。串行转写等于让 12 个核轮流值班。
    已缓存（`输出/_asr/<片名>.json`）的片子直接跳过，不重复算。

    每路线程各持一个模型实例（run_pipeline.whisper_model 按线程缓存）：
    同实例被两线程同时用会互抢线程，实测同一条片子 7.02s vs 两实例 5.62s。
    """
    results, lock = {}, threading.Lock()
    todo = []
    for v in videos:
        out_json = cache / f"{v.stem}.json"
        if out_json.is_file() and out_json.stat().st_size > 100:
            results[v.name] = {"ok": True, "words_json": out_json, "cached": True}
        else:
            todo.append(v)

    done = [0]
    total = len(todo)

    def work(v):
        try:
            r = asr_of(v, cache, model, lambda *_: None, beam_size, cpu_threads)
        except Exception as exc:  # noqa: BLE001
            r = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        with lock:
            results[v.name] = r
            done[0] += 1
            log(f"    转写 {done[0]}/{total}：{v.name} "
                + (f"{r.get('count', 0)} 词 / {r.get('secs', '?')}s" if r.get("ok")
                   else f"失败：{r.get('error', '')}"))

    if not todo:
        if results:
            log(f"    {len(results)} 条片子全部命中 ASR 缓存，跳过转写")
        return results

    log(f"    开始转写 {total} 条（{jobs} 路并行，模型 {model}"
        + (f"，每路 {cpu_threads} 线程" if cpu_threads else "") + "）")
    if jobs <= 1 or total == 1:
        for v in todo:
            work(v)
        return results
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        list(pool.map(work, todo))
    return results


def match_one(timeline, asr_text, scripts, topk: int) -> list:
    """粗筛 topk + 逐个精算匹配率。返回按 char_match_rate 降序的候选。"""
    a_set = bigram_set(asr_text)
    coarse = []
    for s in scripts:
        coarse.append((overlap_score(a_set, bigram_set(s["text"])), s))
    coarse.sort(key=lambda x: -x[0])
    out = []
    for gram, s in coarse[:topk]:
        _, stats = align_to_script(clean(s["text"]), timeline)
        out.append({"no": s["no"], "title": s["title"], "file": s["file"],
                    "gram": round(gram, 3),
                    "char_rate": round(float(stats.get("char_match_rate", 0.0)), 3)})
    out.sort(key=lambda x: -x["char_rate"])
    return out


# ---------------------------------------------------------------- 落盘

def link_or_note(src: Path, dst: Path) -> str:
    """视频只做硬链，绝不复制（原片动辄上 GB）。失败就留一个路径文件。"""
    try:
        if dst.exists():
            dst.unlink()
        os.link(src, dst)
        return "hardlink"
    except OSError:
        pass
    try:
        (dst.parent / "原片路径.txt").write_text(str(src), encoding="utf-8")
        return "path_only"
    except OSError:
        return "failed"


def run_subtitles(script_txt: Path, words_json: Path, out_dir: Path,
                  duration: float, log) -> dict:
    cmd = [sys.executable, str(HERE / "build_subtitles.py"),
           "--script", str(script_txt), "--words", str(words_json),
           "--out", str(out_dir), "--name", "字幕"]
    if duration > 0:
        cmd += ["--duration", str(duration)]
    protect = SKILL / "assets" / "保护词表-医疗示例.txt"
    if protect.is_file():
        cmd += ["--protect", str(protect)]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        data = json.loads((r.stdout or "").strip())
    except ValueError:
        return {"ok": False, "error": f"字幕脚本输出无法解析：{(r.stdout or r.stderr)[:200]}"}
    data["rc"] = r.returncode
    return data


def main() -> int:
    ap = argparse.ArgumentParser(description="视频 -> ASR -> 反查文案 -> 组项目目录")
    ap.add_argument("--videos", required=True, help="视频目录（一堆 mp4/mov）")
    ap.add_argument("--scripts", required=True, help="文案目录（提取后的 txt）或编导的 docx")
    ap.add_argument("--out", required=True, help="输出项目根目录")
    ap.add_argument("--asr-model", default="", help="small / large-v3-turbo，默认读 asr-config.json")
    ap.add_argument("--asr-jobs", type=int, default=0,
                    help="批量转写并行路数，0=按核数自动（1–3）；片少时 1 路最快")
    ap.add_argument("--beam-size", type=int, default=0,
                    help="解码宽度，0=读配置（默认 5）；1 约快 1.5 倍但个别字更差")
    ap.add_argument("--min-rate", type=float, default=0.85, help="字符匹配率门禁，默认 0.85")
    ap.add_argument("--topk", type=int, default=3, help="精算候选数，默认 3")
    ap.add_argument("--dry-run", action="store_true", help="只配对，不出字幕不建目录")
    ap.add_argument("--no-subtitle", action="store_true", help="建目录但不生成字幕")
    ap.add_argument("--retry-failed", action="store_true", help="重跑失败/待确认的条目")
    ap.add_argument("--max-videos", type=int, default=0, help="只处理前 N 个（试跑用）")
    args = ap.parse_args()

    logs = []

    def log(msg: str):
        print(msg, flush=True)
        logs.append(msg)

    videos_root = Path(args.videos).expanduser()
    scripts_path = Path(args.scripts).expanduser()
    out_root = Path(args.out).expanduser()
    if not videos_root.is_dir():
        print(json.dumps({"ok": False, "error": f"视频目录不存在：{videos_root}"},
                         ensure_ascii=False))
        return 2

    try:
        scripts = load_scripts(scripts_path, out_root)
    except RuntimeError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    videos = list_videos(videos_root, out_root)
    if args.max_videos:
        videos = videos[:args.max_videos]
    normal_pool = [s for s in scripts if not s.get("is_ad")]
    ad_pool = [s for s in scripts if s.get("is_ad")]
    log(f"文案 {len(scripts)} 条（常规 {len(normal_pool)} / 商单 {len(ad_pool)}）"
        f" / 视频 {len(videos)} 个")

    model = args.asr_model
    if not model:
        try:
            model = json.loads((SKILL / "assets" / "asr-config.json")
                               .read_text(encoding="utf-8")).get("model_default", "small")
        except (OSError, ValueError):
            model = "small"

    cache = out_root / "_asr"
    rows, t_all = [], time.perf_counter()

    # 转写先并行跑完（瓶颈就在这里），配对随后逐条做（纯内存，快）
    cfg_asr = {}
    try:
        cfg_asr = json.loads((SKILL / "assets" / "asr-config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    jobs = resolve_asr_jobs(args.asr_jobs or int(cfg_asr.get("asr_jobs") or 0), cfg_asr)
    beam = args.beam_size or int(cfg_asr.get("beam_size") or 5)
    cpu = os.cpu_count() or 4
    cpu_threads = max(1, cpu // jobs) if jobs > 1 else 0
    t_asr = time.perf_counter()
    asr_map = pretranscribe(videos, cache, model, jobs, beam, log, cpu_threads)
    asr_secs = round(time.perf_counter() - t_asr, 1)
    if not asr_map:
        log("    没有可转写的片子")
    else:
        all_cached = all(r.get("cached") for r in asr_map.values())
        log(f"    转写合计 {asr_secs}s（{len(videos)} 条 / {jobs} 路"
            f"{'，全部命中缓存' if all_cached else ''}）")

    for i, video in enumerate(videos, 1):
        log(f"[{i}/{len(videos)}] {video.name}")
        row = {"video": video.name, "dur": probe_duration(video),
               "no": "", "title": "", "gram": 0.0, "char_rate": 0.0,
               "status": "未处理", "note": "", "candidates": []}
        try:
            a = asr_map.get(video.name) or {"ok": False, "error": "转写阶段没有返回结果"}
            if not a.get("ok"):
                row.update(status="ASR失败", note=a.get("error", ""))
                rows.append(row)
                continue
            timeline = load_word_timeline(a["words_json"])
            asr_text = "".join(ch for ch, _, _ in timeline)

            # 商单先判：它要求多、模板套不出合格片，整条不产出，只负责把视频认出来交人手剪。
            # 判据要比常规更硬（≥门禁且比常规最佳高 0.05 以上），否则常规片会被商单抢走。
            ad_cands = match_one(timeline, asr_text, ad_pool, args.topk) if ad_pool else []
            cands = match_one(timeline, asr_text, normal_pool, args.topk)
            ad_best = ad_cands[0] if ad_cands else None
            ad_rate = ad_best["char_rate"] if ad_best else 0.0
            normal_rate = cands[0]["char_rate"] if cands else 0.0

            if ad_best and ad_rate >= args.min_rate and ad_rate >= normal_rate + 0.05:
                row.update(no=ad_best["no"], title=ad_best["title"],
                           gram=ad_best["gram"], char_rate=ad_rate,
                           status="商单(人工剪辑)",
                           note=f"命中商单「{ad_best['title']}」，不自动出片",
                           candidates=ad_cands)
                rows.append(row)
                continue

            row["candidates"] = cands
            if not cands:
                row.update(status="无匹配", note="相似度全为 0")
                rows.append(row)
                continue
            best = cands[0]
            second = cands[1]["char_rate"] if len(cands) > 1 else 0.0
            row.update(no=best["no"], title=best["title"],
                       gram=best["gram"], char_rate=best["char_rate"])

            if best["char_rate"] >= args.min_rate:
                if best["char_rate"] - second < 0.05 and second >= args.min_rate * 0.9:
                    row.update(status="待确认", note=f"与第 {cands[1]['no']} 条接近"
                                                    f"（{best['char_rate']} vs {second}）")
                else:
                    row.update(status="已配对")
            elif best["char_rate"] >= 0.6:
                row.update(status="待确认", note=f"匹配率偏低（{best['char_rate']}），建议听一遍")
            else:
                row.update(status="无匹配", note=f"最高仅 {best['char_rate']}，"
                                                "可能念的是旧稿/废片")

            # 落盘（dry-run 之外）
            if not args.dry_run and row["status"] in ("已配对", "待确认"):
                item_dir = out_root / f"{best['no']}_{re.sub(r'[\\\\/:*?\"<>|]', '_', best['title'])[:40]}"
                item_dir.mkdir(parents=True, exist_ok=True)
                script_src = None
                for s in scripts:
                    if s["no"] == best["no"]:
                        script_src = s
                        break
                if script_src:
                    (item_dir / "文案.txt").write_text(script_src["text"], encoding="utf-8")
                how = link_or_note(video, item_dir / "原片.mp4")
                shutil.copy2(a["words_json"], item_dir / "asr-words.json")
                (item_dir / "匹配.json").write_text(json.dumps(
                    {"video": video.name, "video_path": str(video), "duration": row["dur"],
                     "matched_no": best["no"], "title": best["title"],
                     "char_rate": best["char_rate"], "min_rate": args.min_rate,
                     "link": how, "candidates": cands, "status": row["status"],
                     "note": row["note"]}, ensure_ascii=False, indent=2), encoding="utf-8")
                if not args.no_subtitle and script_src:
                    sub = run_subtitles(item_dir / "文案.txt", item_dir / "asr-words.json",
                                        item_dir, row["dur"], log)
                    row["subtitle"] = "ok" if sub.get("ok") else f"失败：{sub.get('error', '')[:60]}"
        except Exception as exc:  # noqa: BLE001 - 失败隔离，一条挂不影响其他
            row.update(status="异常", note=f"{type(exc).__name__}: {exc}")
        rows.append(row)

    elapsed = round(time.perf_counter() - t_all, 1)

    if not args.dry_run:
        out_root.mkdir(parents=True, exist_ok=True)
        with (out_root / "匹配汇总.csv").open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["视频", "时长秒", "类型", "文案序号", "文案标题", "粗筛分", "匹配率",
                        "状态", "说明", "字幕"])
            for r in rows:
                w.writerow([r["video"], r["dur"],
                            "商单" if r["status"] == "商单(人工剪辑)" else "常规",
                            r["no"], r["title"], r["gram"],
                            r["char_rate"], r["status"], r["note"], r.get("subtitle", "")])

        ad_rows = [r for r in rows if r["status"] == "商单(人工剪辑)"]
        main_rows = [r for r in rows if r["status"] != "商单(人工剪辑)"]

        md = ["# 配对汇总", "",
              f"- 视频 {len(videos)} 个 / 文案 {len(scripts)} 条"
              f"（常规 {len(normal_pool)} / 商单 {len(ad_pool)}）/ 耗时 {elapsed}s",
              f"- 匹配率门禁：{args.min_rate}（配对了会到 0.85+，配错了会掉到 0.3~0.6）", "",
              "| 视频 | 时长 | 配对 | 匹配率 | 状态 | 说明 |",
              "|---|---|---|---|---|---|"]
        for r in main_rows:
            icon = {"已配对": "✅", "待确认": "⚠️", "无匹配": "❌",
                    "ASR失败": "❌", "异常": "❌"}.get(r["status"], "·")
            md.append(f"| {r['video']} | {r['dur']:.0f}s | "
                      f"{r['no'] or '-'} {r['title'][:20]} | {r['char_rate']} | "
                      f"{icon} {r['status']} | {r['note'] or '-'} |")
        ok_n = sum(1 for r in main_rows if r["status"] == "已配对")
        warn_n = sum(1 for r in main_rows if r["status"] == "待确认")
        bad_n = len(main_rows) - ok_n - warn_n
        md += ["", f"**结论：{ok_n} 条可直接开剪，{warn_n} 条需听一遍，"
                   f"{bad_n} 条要人工处理，{len(ad_rows)} 条是商单（人工剪）。**", ""]

        if ad_rows:
            md += ["## 商单：不自动出片，交人工剪辑", "",
                   "> 甲方要求多（指定口播、指定画面、指定卖点顺序），套模板出不来合格片。"
                   "这些**没有生成工程**，请把原片连同文案一起手剪。", "",
                   "| 原片文件 | 对应文案 | 匹配率 |", "|---|---|---|"]
            for r in ad_rows:
                md.append(f"| `{r['video']}` | {r['no']} {r['title']} | {r['char_rate']} |")
            md.append("")

        used = {r["no"] for r in rows if r["no"]}
        miss_normal = [s for s in normal_pool if s["no"] not in used]
        miss_ad = [s for s in ad_pool if s["no"] not in used]
        if miss_normal:
            md += ["## 没有视频对应的文案（可能还没拍）", ""]
            for s in miss_normal:
                md.append(f"- {s['no']} {s['title']}")
            md.append("")
        if miss_ad:
            md += ["## 商单文案没找到对应视频（可能还没拍/已单独交付）", ""]
            for s in miss_ad:
                md.append(f"- {s['no']} {s['title']}")
            md.append("")

        # 一条文案被两条视频占用 = 重拍/多版本，不是错配，但必须让人知道
        dup = {}
        for r in main_rows:
            if r["no"]:
                dup.setdefault(r["no"], []).append(r["video"])
        dup = {k: v for k, v in dup.items() if len(v) > 1}
        if dup:
            md += ["## 同一稿拍了多条（重拍/多版本，挑一条用）", ""]
            for no, vids in sorted(dup.items()):
                title = next((r["title"] for r in main_rows if r["no"] == no), "")
                md.append(f"- {no} {title} ← {'、'.join(f'`{v}`' for v in vids)}")
            md.append("")
        (out_root / "匹配汇总.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    summary = {"ok": True, "videos": len(videos), "scripts": len(scripts),
               "elapsed_sec": elapsed,
               "asr": {"seconds": asr_secs, "jobs": jobs, "beam_size": beam,
                       "cpu_threads": cpu_threads,
                       "cached": sum(1 for r in asr_map.values() if r.get("cached"))},
               "paired": sum(1 for r in rows if r["status"] == "已配对"),
               "need_check": sum(1 for r in rows if r["status"] == "待确认"),
               "ads": sum(1 for r in rows if r["status"] == "商单(人工剪辑)"),
               "failed": sum(1 for r in rows
                             if r["status"] not in ("已配对", "待确认", "商单(人工剪辑)")),
               "out": str(out_root), "rows": rows}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
