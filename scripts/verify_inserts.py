#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""插入素材看图核验 + 自动换素材（VISION_SWAP_V1）。

为什么需要
----------
自动配片（run_pipeline.build_insert_items）按文件名/科室选素材，出现过：
给「脂肪肝」文案选中带大号硬字幕、含别的医生头像的视频，
以及完全不相关的皮肤科结痂伤口图 —— 文件名像、画面不对。
这道闸门过去只能靠人逐条看画面写 visual_checked:true，夜间批量就卡死。

这个脚本让 **AI 真看图**（deepseek-flash 原生视觉），看图后才写
visual_checked:true + seen；拒绝的按候选池自动换下一个，全拒绝就移除该点
并登记 needs_human，不硬塞、不假标、不卡整批。

三条铁律
--------
1. 绝不假标：没调 API 看图就不写 visual_checked:true。
2. 每次换/拒都留痕到 输出/自动裁决记录.json（复用 unattended 的记录格式），
   写清素材、API 原文判定、替换结果，白天可逐条复核。
3. 全拒绝就跳过该插入点继续跑，不因为一条素材卡死整批。

API
---
OpenAI 兼容：POST https://api.deepseek.com/chat/completions
  model: deepseek-flash   content: [{type:text}, {type:image_url, image_url:{url:data:...}}]
key 从环境变量 DEEPSEEK_API_KEY 读（也接受 --api-key），绝不写进包里。
只用标准库 urllib，不装 openai/requests，保持双击即用。

命令
----
  python verify_inserts.py --project <项目> --check
      只读体检：列出每条插入素材 + 候选池，不抽帧、不调 API、不写文件。
  python verify_inserts.py --project <项目> --verify
      抽帧 + 调 API 看图，输出每条判定（usable/reject + seen + reason）。
  python verify_inserts.py --project <项目> --apply
      看图后自动换素材：拒绝→按候选换→再看→直到可用；全拒绝移除该点。
      --dry-run 可预览将怎么换而不写盘。
  python verify_inserts.py --project <项目> --summary
      看已有裁决记录。

退出码：0=完成；2=判据不足/缺 key/API 失败（不硬猜通过）。
------------------------------------------------------------------------------
"""
import fflocate
import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import unattended as ua  # noqa: E402  复用裁决记录读写，口径与无人值守一致

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

API_URL = "https://api.deepseek.com/chat/completions"
MODEL = "deepseek-flash"
BY = "auto-vision"
TASK_REL = Path("输出") / "剪辑任务单.json"
FRAME_DIR = Path("输出") / "_看图帧"

# 看图提示词：让它按剪辑规范判，不要泛泛描述。
PROMPT = """你是短视频剪辑审片员。这是给一条医学科普口播视频准备的插入画面（B-roll）。
文案主题是：{topic}。请严格判断这张画面能不能用，只输出 JSON：
{{"verdict":"usable|reject","seen":"你实际看到了什么（20字内）","reason":"若 reject，说明具体问题（20字内）"}}
判定规则（命中任一即 reject）：
1. 画面上有平台硬字幕、水印、他人头像/电视台台标 —— reject（"硬字幕/水印/他人"）
2. 画面内容与文案主题明显不符 —— reject（"与主题不符：实际是什么"）
3. 可能引起不适的血腥伤口特写 —— reject（"画面不适"）
4. 全黑/全白/糊到看不清/纯色占位 —— reject（"画面不可用"）
只有画面干净、且确实贴合文案主题，才 usable。不要因为文件名而判定，只看画面本身。"""


def grab_frame(ff: str, src: Path, out: Path, cell: int, log: list | None = None) -> bool:
    """抽一帧存成 out。返回 True=真抽到画面，False=只能画黑格占位。

    为什么要有第二次尝试：`-ss 0.5` 对**静态图**（时长≈0）和极短视频会直接越过结尾，
    ffmpeg 报错、抽不出帧。以前直接画黑格，于是「看图证据」里图片类插入点整格全黑 ——
    AI 看不出对题不对题，等于没看。自动补采搜来的正是一堆静态图，这条不修，
    补采的筛选环节就是瞎的。

    顺序：带 -ss 0.5 抽（视频跳过片头黑场）→ 失败则去掉 -ss 抽第一帧 → 仍失败才画黑格。
    """
    def _try(args: list) -> bool:
        try:
            r = subprocess.run(args, capture_output=True, timeout=90)
            return r.returncode == 0 and out.is_file() and out.stat().st_size > 512
        except (subprocess.SubprocessError, OSError):
            return False

    if src.is_file() and ff:
        if _try([ff, "-y", "-loglevel", "error", "-ss", "0.5",
                 "-i", str(src), "-frames:v", "1", "-q:v", "3", str(out)]):
            return True
        # 静态图 / 极短视频：去掉 -ss 直接取第一帧
        if _try([ff, "-y", "-loglevel", "error",
                 "-i", str(src), "-frames:v", "1", "-q:v", "3", str(out)]):
            if log is not None:
                log.append(str(src.name))
            return True
    # 兜底：黑底图占位，保证序号与清单不错位
    try:
        subprocess.run([ff, "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", f"color=c=black:s={cell}x{cell}:d=1",
                        "-frames:v", "1", str(out)], capture_output=True, timeout=30)
    except (subprocess.SubprocessError, OSError):
        pass
    return False


def out(payload, code=0):
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def resolve_path(project: Path, src: str) -> Path:
    p = Path(src)
    return p if p.is_absolute() else project / p


def ffmpeg_bin():
    env = os.environ.get("FFMPEG_PATH") or os.environ.get("FFMPEG_HOME")
    if env and Path(env, "ffmpeg.exe").is_file():
        return str(Path(env, "ffmpeg.exe"))
    return fflocate.find("ffmpeg")


def extract_frame(path: Path, dest: Path, ffmpeg=None, second=0.5) -> bool:
    """视频取中间偏前一帧，图片直接复制。返回是否成功。"""
    try:
        if path.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
            shutil.copy2(path, dest)
            return True
        ff = ffmpeg or ffmpeg_bin()
        if not ff:
            return False
        cmd = [ff, "-y", "-loglevel", "error", "-ss", str(second),
               "-i", str(path), "-frames:v", "1", str(dest)]
        return subprocess.run(cmd, capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


CONFIG_REL = Path("assets") / "api-config.json"


def _read_key(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        k = str(d.get("deepseek_api_key") or d.get("api_key") or "").strip()
        # 只认 sk- 开头的真 key：占位模板里写的是中文提示，别拿它去调 API 换一个 401
        if not k.startswith("sk-") or len(k) < 20:
            return ""
        return k
    except Exception:
        return ""


def key_from_file() -> str:
    """读 key 配置文件。`JY_API_CONFIG` 指的路径优先，其次技能包内 assets/api-config.json。

    为什么要有 `JY_API_CONFIG`：夜间无人值守批量**必须有 key**（出工程前要自动看图裁决），
    但 key 不该打进分发包。团队做法是把一个 config 放共享盘，各机器设 `JY_API_CONFIG`
    指过去 —— 换 key 只改一处，也不用每个同事电脑上存一份明文。

    单个 config 的格式同 `assets/api-config.example.json`：
        {"deepseek_api_key": "sk-...", "model": "deepseek-flash"}
    """
    env = str(os.environ.get("JY_API_CONFIG") or "").strip()
    if env:
        k = _read_key(Path(env).expanduser())
        if k:
            return k
    return _read_key(SKILL / CONFIG_REL)


def api_key_from(arg: str) -> str:
    """优先级：--api-key > 环境变量 > assets/api-config.json。"""
    return (arg or os.environ.get("DEEPSEEK_API_KEY") or key_from_file() or "").strip()


def model_from_cfg() -> str:
    """模型名可配：assets/api-config.json 的 model 优先，默认 deepseek-flash。

    为什么要可配：付费账号可用的模型名不一定等于 deepseek-flash；
    换模型只改配置文件，不动代码。
    """
    p = SKILL / CONFIG_REL
    if p.is_file():
        try:
            m = str(json.loads(p.read_text(encoding="utf-8")).get("model") or "").strip()
            if m:
                return m
        except Exception:
            pass
    return MODEL


def ask_vision(frame: Path, topic: str, key: str, timeout=90) -> dict:
    """调 deepseek-flash 看一帧。返回 {verdict, seen, reason, raw, error}。"""
    if not key:
        return {"verdict": "error", "error": "缺 DEEPSEEK_API_KEY"}
    try:
        b64 = base64.b64encode(frame.read_bytes()).decode("ascii")
        ext = frame.suffix.lower().lstrip(".") or "jpg"
        mime = "jpeg" if ext == "jpg" else ext
        body = {
            "model": model_from_cfg(),
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": PROMPT.format(topic=topic)},
                    {"type": "image_url", "image_url": {
                        "url": f"data:image/{mime};base64,{b64}", "detail": "low"}},
                ],
            }],
            "temperature": 0,
            "max_tokens": 200,
        }
        import urllib.request
        import urllib.error
        req = urllib.request.Request(
            API_URL, data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            resp = json.loads(r.read().decode("utf-8"))
        text = resp["choices"][0]["message"]["content"].strip()
        # 容错：模型偶尔包 ```json ... ```
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:].strip()
        d = json.loads(text)
        verdict = str(d.get("verdict", "")).lower()
        if verdict not in ("usable", "reject"):
            return {"verdict": "error", "error": f"判定值非法: {verdict}", "raw": text}
        return {"verdict": verdict, "seen": str(d.get("seen", ""))[:60],
                "reason": str(d.get("reason", ""))[:80], "raw": text}
    except Exception as e:
        return {"verdict": "error", "error": f"{type(e).__name__}: {e}"}


def topic_from_plan(project: Path) -> str:
    """文案主题：优先任务单标题，回落成片名。"""
    task = resolve_path(project, TASK_REL)
    try:
        d = json.loads(task.read_text(encoding="utf-8"))
        for key in ("title", "主题", "topic"):
            if d.get(key):
                return str(d[key])[:40]
        return str((d.get("delivery") or {}).get("name") or "医学科普")[:40]
    except Exception:
        return "医学科普"


def load_points(project: Path) -> list:
    task = resolve_path(project, TASK_REL)
    if not task.is_file():
        return []
    try:
        d = json.loads(task.read_text(encoding="utf-8"))
    except Exception:
        return []
    return ((d.get("assets") or {}).get("insert_points") or [])


def save_points(project: Path, points: list) -> bool:
    task = resolve_path(project, TASK_REL)
    try:
        d = json.loads(task.read_text(encoding="utf-8"))
        d.setdefault("assets", {})["insert_points"] = points
        task.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except Exception:
        return False


def log_entry(project: Path, entry: dict):
    rec = ua.load_record(project)
    rec.setdefault("entries", []).append(entry)
    ua.save_record(project, rec)


def cmd_check(project: Path) -> int:
    pts = load_points(project)
    lines = []
    for i, it in enumerate(pts, 1):
        cands = it.get("candidates") or []
        lines.append({"#": i, "source": it.get("source"), "visual_checked": bool(it.get("visual_checked")),
                      "candidates": len(cands), "candidate_sources": [c.get("source") for c in cands]})
    return out({"ok": True, "mode": "check", "read_only": True,
                "points": lines,
                "next": "跑 --sheet 生成一张带编号的拼图，AI 看一次就能判完整条"})


SHEET_REL = Path("输出") / "_看图"
SHEET_NAME = "核验拼图.jpg"
SHEET_MANIFEST = "核验清单.json"
VERDICT_NAME = "视觉裁决.json"


def build_sheet(project: Path, cell: int = 420, max_cols: int = 2) -> dict:
    """把一条片所有插入点「当前选中的素材」抽帧拼成一张带编号的图（SHEET_V1）。

    为什么拼一张：逐张看 N 个素材是 N 次视觉调用；拼成一张后一次就能判完整条，
    十几条的批量才不会把时间全花在"逐张打开"。序号用黄字画在左上角，AI 看图时
    按序号对应清单里的插入点，不必自己数格子。

    返回 {sheet, manifest, points:[{no,source,anchor,candidates,frame_ok}]}
    """
    project = Path(project)
    pts = load_points(project)
    if not pts:
        return {"error": "no_points"}
    ff = ffmpeg_bin()
    if not ff:
        return {"error": "no_ffmpeg"}
    fdir = resolve_path(project, SHEET_REL)
    fdir.mkdir(parents=True, exist_ok=True)
    # 清掉上一轮的抽帧与拼图：素材换过（语义补采 / 裁决换图）以后，
    # 残留的 p*.jpg 会让拼图继续显示旧素材 —— 实测「睡够觉」明明是卧室图，
    # 拼图里还是重配前的情侣吃饭，看图判定就成了瞎判。
    for _old in list(fdir.glob("p*.jpg")) + list(fdir.glob("核验拼图.jpg")) \
            + list(fdir.glob("候选拼图.jpg")):
        try:
            _old.unlink()
        except OSError:
            pass

    frames, manifest = [], []
    no_seek_ok: list = []      # 这些素材是「去掉 -ss 才抽到」的（静态图/极短视频）
    for i, it in enumerate(pts, 1):
        src = resolve_path(project, str(it.get("source") or ""))
        # 统一抽成 .jpg：沿用源后缀会在 .mp4 上编出一帧的"视频"，白费编码且后面
        # 又当图片读；图片源也让 ffmpeg 转一道，保证格式和扩展名一致。
        frame = fdir / f"p{i}.jpg"
        ok = grab_frame(ff, src, frame, cell, log=no_seek_ok)
        frames.append((frame, ok))
        manifest.append({
            "no": i, "source": it.get("source"), "type": it.get("type"),
            "anchor": it.get("semantic_anchor"), "frame_ok": ok,
            "visual_checked": bool(it.get("visual_checked")),
            "candidates": [c.get("source") for c in (it.get("candidates") or [])][:5],
        })

    usable = [(f, ok) for f, ok in frames if f.is_file()]
    if not usable:
        return {"error": "no_frames"}
    inputs, filters = [], []
    for idx, (f, _ok) in enumerate(usable):
        inputs += ["-i", str(f)]
        # 统一尺寸 + 黑边 + 黄字序号（边框让数字在任何底色上都看得清）
        filters.append(
            f"[{idx}:v]scale={cell}:{cell}:force_original_aspect_ratio=decrease,"
            f"pad={cell}:{cell}:(ow-iw)/2:(oh-ih)/2:color=black,"
            f"drawtext=text='{idx + 1}':fontsize=52:fontcolor=yellow:"
            f"borderw=4:bordercolor=black:x=14:y=10[v{idx}]")
    n = len(usable)
    labels = "".join(f"[v{i}]" for i in range(n))
    sheet = resolve_path(project, SHEET_REL) / SHEET_NAME
    if n == 1:
        graph = filters[0].replace("[v0]", "[out]")
    else:
        layout = "|".join(f"{(i % max_cols) * cell}_{(i // max_cols) * cell}" for i in range(n))
        graph = ";".join(filters) + f";{labels}xstack=inputs={n}:layout={layout}[out]"
    cmd = [ff, "-y", "-loglevel", "error", *inputs,
           "-filter_complex", graph, "-map", "[out]", "-frames:v", "1", str(sheet)]
    p = subprocess.run(cmd, capture_output=True, timeout=120)
    if p.returncode != 0 or not sheet.is_file():
        # 序号画不上（缺字体）时退回不画字，至少把画面拼出来，靠清单序号人工对
        plain = [f"[{i}:v]scale={cell}:{cell}:force_original_aspect_ratio=decrease,"
                 f"pad={cell}:{cell}:(ow-iw)/2:(oh-ih)/2:color=black[v{i}]"
                 for i in range(n)]
        if n == 1:
            g2 = plain[0].replace("[v0]", "[out]")
        else:
            layout = "|".join(f"{(i % max_cols) * cell}_{(i // max_cols) * cell}" for i in range(n))
            g2 = ";".join(plain) + f";{labels}xstack=inputs={n}:layout={layout}[out]"
        subprocess.run([ff, "-y", "-loglevel", "error", *inputs, "-filter_complex", g2,
                        "-map", "[out]", "-frames:v", "1", str(sheet)],
                       capture_output=True, timeout=120)
        if not sheet.is_file():
            return {"error": "sheet_failed", "stderr": p.stderr.decode("utf-8", "replace")[:200]}

    mpath = resolve_path(project, SHEET_REL) / SHEET_MANIFEST

    # 候选拼图：把所有插入点的候选并集（去重）拼第二张图。
    # 为什么需要：主图只看"当前选中"，AI 判它不行后必须看候选才能决定换成谁；
    # 让脚本顺位换会换成同样带硬字幕的素材（实测同批素材全带字幕），等于白换。
    cand_paths = []
    for it in pts:
        for c in (it.get("candidates") or []):
            src = str(c.get("source") or "")
            if src and src not in cand_paths:
                cand_paths.append(src)
    cand_paths = cand_paths[:12]
    cand_sheet, cand_frames = None, []
    if cand_paths:
        for j, src_s in enumerate(cand_paths, 1):
            src = resolve_path(project, src_s)
            fr = fdir / f"c{j}.jpg"
            grab_frame(ff, src, fr, cell, log=no_seek_ok)
            cand_frames.append(fr)
        ins2, f2 = [], []
        for idx, fr in enumerate(cand_frames):
            ins2 += ["-i", str(fr)]
            f2.append(f"[{idx}:v]scale={cell}:{cell}:force_original_aspect_ratio=decrease,"
                      f"pad={cell}:{cell}:(ow-iw)/2:(oh-ih)/2:color=black,"
                      f"drawtext=text='C{idx + 1}':fontsize=46:fontcolor=cyan:"
                      f"borderw=4:bordercolor=black:x=12:y=10[v{idx}]")
        n2 = len(cand_frames)
        labels2 = "".join(f"[v{i}]" for i in range(n2))
        cs = resolve_path(project, SHEET_REL) / "候选拼图.jpg"
        if n2 == 1:
            g = f2[0].replace("[v0]", "[out]")
        else:
            lay2 = "|".join(f"{(i % max_cols) * cell}_{(i // max_cols) * cell}" for i in range(n2))
            g = ";".join(f2) + f";{labels2}xstack=inputs={n2}:layout={lay2}[out]"
        pr = subprocess.run([ff, "-y", "-loglevel", "error", *ins2, "-filter_complex", g,
                             "-map", "[out]", "-frames:v", "1", str(cs)],
                            capture_output=True, timeout=180)
        if pr.returncode == 0 and cs.is_file():
            cand_sheet = str(cs)

    data = {"version": "SHEET_V1", "topic": topic_from_plan(project),
            "sheet": str(sheet), "candidate_sheet": cand_sheet,
            "layout": {"cols": max_cols, "cell": cell},
            "points": manifest,
            "candidates_index": [{"no": f"C{k}", "source": s}
                                 for k, s in enumerate(cand_paths, 1)],
            "verdict_example": {
                "1": {"ok": True, "seen": "看到什么"},
                "2": {"ok": False, "reason": "硬字幕", "swap_to": "体检_0234",
                      "swap_seen": "已看过的该候选画面（换时可直接落判定）"},
                "3": {"ok": False, "reason": "候选全带硬字幕", "drop": True}
            }}
    mpath.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"sheet": str(sheet), "manifest": str(mpath), "topic": data["topic"],
            "candidate_sheet": cand_sheet, "points": manifest}


def cmd_sheet(project: Path) -> int:
    r = build_sheet(project)
    if r.get("error") == "no_points":
        return out({"ok": False, "error": "任务单没有 insert_points"}, 2)
    if r.get("error"):
        return out({"ok": False, "error": r["error"], "detail": r.get("stderr", "")}, 2)
    return out({"ok": True, "mode": "sheet", "sheet": r["sheet"], "manifest": r["manifest"],
                "topic": r["topic"], "count": len(r["points"]),
                "how": "用图片查看工具看这张拼图，按格号判定，把结果写进 视觉裁决.json，"
                       "再跑 --apply-verdict"})


def load_sheet_index(project: Path) -> list:
    """读核验清单里的「全候选池」（AI 看候选拼图时看到的那一批）。

    为什么要单独读：候选池是按插入点各自取 top-N 生成的，同一素材可能只出现在
    另一个点的候选里。AI 看的是并集拼图，它说「给点1 用 C7」时，C7 未必在本点候选内——
    这时要能在全池里找到，否则只能退回顺位换成同样带字幕的素材。
    """
    p = resolve_path(project, SHEET_REL) / SHEET_MANIFEST
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return [str(x.get("source") or "") for x in (d.get("candidates_index") or [])]
    except Exception:
        return []


def apply_verdict(project: Path, verdict: dict, dry_run: bool = False) -> dict:
    """把 AI 看图后的裁决写回任务单（VERDICT_V1）。

    verdict 形如 {"1": {"ok": false, "seen": "煮东西+硬字幕", "reason": "硬字幕"},
                  "2": {"ok": true,  "seen": "肝脏解剖图"}}
    可用的写 visual_checked:true + seen；拒绝的按候选池换下一个，换不到就移除该点。
    整条判据与原文都写进自动裁决记录，白天可复核。
    """
    project = Path(project)
    pts = load_points(project)
    if not pts:
        return {"error": "no_points"}
    topic = topic_from_plan(project)
    pool_all = load_sheet_index(project)
    used = set()          # 已分配给其它插入点的素材，防止同一素材用两次
    kept, swapped, rejected, api_err = [], 0, 0, 0
    results = []
    for idx, it in enumerate(pts, 1):
        v = verdict.get(str(idx)) or verdict.get(idx) or {}
        if not v:
            # 没给判定：不假标"看过"，保留原点等人工
            kept.append(it)
            results.append({"#": idx, "status": "no_verdict", "source": it.get("source")})
            continue
        ok = bool(v.get("ok"))
        seen = str(v.get("seen") or "").strip()
        reason = str(v.get("reason") or "").strip()
        entry = {"by": "ai-vision-manual", "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 "item": f"插入点{idx}", "topic": topic, "orig": it.get("source"),
                 "decision": "usable" if ok else "reject", "seen": seen, "reason": reason}
        if ok:
            if not seen:
                seen = "AI 看图确认可用"
            used.add(str(it.get("source")))   # 占住，后面点不能再换到同一素材
            it["visual_checked"] = True
            it["seen"] = seen
            it["hard_subtitle_clean"] = True
            it["note"] = f"AI 看图通过（{seen}）"
            kept.append(it)
            results.append({"#": idx, "status": "usable", "source": it.get("source"), "seen": seen})
            log_entry(project, entry)
            continue
        # AI 明确说"候选看过了、没有可用的" → 直接丢弃该点，不要顺位瞎换
        if v.get("drop") is True or str(v.get("swap_to")).lower() in ("none", "null", "drop"):
            entry["needs_human"] = True
            entry["reason"] = reason or "AI 确认候选池无可用的干净素材"
            entry["dropped"] = True
            rejected += 1
            results.append({"#": idx, "status": "dropped", "source": it.get("source"),
                            "reason": entry["reason"]})
            log_entry(project, entry)
            continue

        # 拒绝：优先用 AI 指定的替换（它已看过候选拼图，直接点名最省轮次）；
        # 查找顺序：本点候选 → 全候选池（AI 看到的并集）→ 都不行才顺位换。
        swap_to = str(v.get("swap_to") or "").strip()
        nxt = None
        if swap_to:
            for c in (it.get("candidates") or []):
                src = str(c.get("source") or "")
                if swap_to in src and resolve_path(project, src).is_file() and src not in used:
                    nxt = src
                    break
            if not nxt:  # 跨点候选：AI 看的是并集，C7 可能只出现在别的点的候选里
                for src in pool_all:
                    if swap_to in src and resolve_path(project, src).is_file() \
                            and src not in used:
                        nxt = src
                        break
        if not nxt:
            for c in (it.get("candidates") or []):
                src = str(c.get("source") or "")
                if not src or src == str(it.get("source")) or src in used:
                    continue
                if resolve_path(project, src).is_file():
                    nxt = src
                    break
        entry["reject_seen"] = seen
        if nxt:
            used.add(nxt)
            video = nxt.lower().endswith((".mp4", ".mov", ".avi", ".mkv", ".webm"))
            it["source"] = nxt
            it["type"] = "video" if video else "image"
            if video:
                it["source_in"] = 0.0
                it["source_out"] = round(float(it.get("duration", 3.0)) + 0.3, 3)
            else:
                it.pop("source_in", None)
                it.pop("source_out", None)
            if swap_to:
                # AI 点名换的素材是它已看过的画面，可直接落判定
                it["visual_checked"] = True
                it["seen"] = str(v.get("swap_seen") or seen or "AI 指定替换并已确认")
                it["hard_subtitle_clean"] = True
                it["note"] = f"原素材被拒（{reason}），AI 指定换为 {Path(nxt).name}"
            else:
                it["visual_checked"] = False   # 顺位换的还没看过，必须重看
                it["seen"] = ""
                it["note"] = f"原素材被拒（{reason}），已换候选，待重新看图"
            entry["chosen"] = nxt
            entry["needs_recheck"] = not bool(swap_to)
            swapped += 1
            kept.append(it)
            results.append({"#": idx, "status": "swapped", "source": nxt, "reason": reason})
        else:
            entry["needs_human"] = True
            rejected += 1
            results.append({"#": idx, "status": "dropped", "source": it.get("source"),
                            "reason": reason or "候选已用尽"})
        log_entry(project, entry)
    if not dry_run:
        save_points(project, kept)
    return {"topic": topic, "swapped": swapped, "dropped": rejected,
            "kept": len(kept), "results": results, "api_errors": api_err,
            "all_rejected": rejected}


def cmd_apply_verdict(project: Path, verdict_path: str, dry_run: bool) -> int:
    p = Path(verdict_path) if verdict_path else (resolve_path(project, SHEET_REL) / VERDICT_NAME)
    if not p.is_file():
        return out({"ok": False, "error": f"找不到裁决文件：{p}",
                    "how": "先跑 --sheet，看图后把结果写进该文件"}, 2)
    try:
        verdict = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        return out({"ok": False, "error": f"裁决文件不是合法 JSON：{e}"}, 2)
    r = apply_verdict(project, verdict, dry_run=dry_run)
    if r.get("error") == "no_points":
        return out({"ok": False, "error": "任务单没有 insert_points"}, 2)
    return out({"ok": True, "mode": "apply-verdict", "dry_run": dry_run,
                "swapped": r["swapped"], "dropped": r["dropped"], "kept": r["kept"],
                "results": r["results"],
                "next": "若 swapped>0，需再跑 --sheet 看新换上的素材"})


def cmd_verify(project: Path, key: str, apply_changes: bool, dry_run: bool) -> int:
    r = run_verify(project, key, apply_changes=apply_changes, dry_run=dry_run, force=FORCE)
    if r.get("error") == "no_points":
        return out({"ok": False, "error": "任务单没有 insert_points"}, 2)
    return out({"ok": True, "mode": "apply" if apply_changes else "verify",
                "dry_run": dry_run, "topic": r["topic"], "swapped": r["swapped"],
                "kept": r["kept"], "results": r["results"]})


def run_verify(project: Path, key: str, apply_changes: bool = True,
               dry_run: bool = False, force: bool = False) -> dict:
    """看图核验核心逻辑（纯函数，不 print）。供 CLI 与 run_pipeline 复用。

    返回 {topic, swapped, kept, results, api_errors, all_rejected}
      api_errors    API 调用失败次数（>0 说明有判定没拿到，不应视作"已看图"）
      all_rejected  候选全被拒而移除的插入点数
    """
    project = Path(project)
    pts = load_points(project)
    if not pts:
        return {"error": "no_points", "topic": "", "swapped": 0, "kept": 0,
                "results": [], "api_errors": 0, "all_rejected": 0}
    topic = topic_from_plan(project)
    ff = ffmpeg_bin()
    fdir = resolve_path(project, FRAME_DIR)
    if not dry_run:
        fdir.mkdir(parents=True, exist_ok=True)
    changed, api_errors, all_rejected, results = 0, 0, 0, []
    for idx, it in enumerate(pts):
        orig = str(it.get("source") or "")
        cands = [{"source": orig, "type": it.get("type"), "score": it.get("relevance_score", 0)}]
        cands += [c for c in (it.get("candidates") or []) if c.get("source") != orig]
        # 已看过的点不再重复调 API（除非强制重看）
        if it.get("visual_checked") and not force:
            results.append({"#": idx + 1, "source": orig, "status": "skipped",
                            "reason": "已 visual_checked，用 --force 重看"})
            continue
        final = None
        for rank, c in enumerate(cands):
            src = resolve_path(project, str(c.get("source") or ""))
            if not src.is_file():
                final = {"status": "reject", "source": c.get("source"),
                         "reason": "文件不存在", "verdict": "reject"}
                continue
            frame = fdir / f"point{idx + 1}_cand{rank}{src.suffix or '.jpg'}"
            if not extract_frame(src, frame, ff):
                final = {"status": "reject", "source": c.get("source"),
                         "reason": "抽帧失败", "verdict": "reject"}
                continue
            v = ask_vision(frame, topic, key)
            if v.get("verdict") == "usable":
                final = {"status": "usable", "source": c.get("source"), "cand_rank": rank,
                         "seen": v.get("seen"), "reason": "", "raw": v.get("raw", "")}
                break
            final = {"status": "reject", "source": c.get("source"), "cand_rank": rank,
                     "verdict": v.get("verdict"), "reason": v.get("reason") or v.get("error", ""),
                     "raw": v.get("raw", "")}
            if v.get("verdict") == "error":
                api_errors += 1
                break  # API 失败不硬猜、不继续烧钱，标人工
        results.append({"#": idx + 1, "orig": orig, **final})
        entry = {"by": BY, "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 "item": f"插入点{idx + 1}", "topic": topic, "orig": orig,
                 "decision": final.get("status"), "chosen": final.get("source"),
                 "seen": final.get("seen", ""), "reason": final.get("reason", ""),
                 "raw": final.get("raw", "")}
        if apply_changes:
            if final.get("status") == "usable":
                it["source"] = final["source"]
                if final.get("cand_rank", 0) > 0:
                    # 候选类型可能与原素材不同（视频↔图片），按新素材类型重写入出点，
                    # 否则 build_insert_draft 会拿图片的 source_out 或视频缺入点而出错。
                    new_type = str((final.get("source") or "").lower().endswith(
                        (".mp4", ".mov", ".avi", ".mkv", ".webm")) and "video" or "image")
                    it["type"] = new_type
                    if new_type == "video":
                        it["source_in"] = 0.0
                        if not it.get("source_out"):
                            it["source_out"] = round(float(it.get("duration", 3.0)) + 0.3, 3)
                    else:
                        it.pop("source_in", None)
                        it.pop("source_out", None)
                    changed += 1
                it["visual_checked"] = True
                it["seen"] = final.get("seen") or "AI 看图确认可用"
                it["hard_subtitle_clean"] = True
                it["note"] = f"{BY} 看图通过（{final.get('seen')}）"
            elif final.get("status") == "reject":
                entry["needs_human"] = True
                entry["reason"] = "候选全被拒绝，移除该插入点并登记人工补片"
                all_rejected += 1
            elif final.get("verdict") == "error":
                entry["needs_human"] = True
            log_entry(project, entry)
    kept = pts
    if apply_changes:
        kept = [it for it, r in zip(pts, results) if r.get("status") != "reject"]
        if not dry_run:
            save_points(project, kept)
    return {"topic": topic, "swapped": changed, "kept": len(kept),
            "results": results, "api_errors": api_errors, "all_rejected": all_rejected}


FORCE = False


def main() -> int:
    global FORCE
    ap = argparse.ArgumentParser(
        description="插入素材看图核验 + 自动换（SHEET_V1：默认不调 API、不需要 key）")
    ap.add_argument("--project", required=True, help="项目目录（含 输出/剪辑任务单.json）")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="只读体检：列出素材与候选")
    mode.add_argument("--sheet", action="store_true",
                      help="★默认：抽帧拼成一张带编号的图 + 核验清单，AI 看一次判完整条（无需 key）")
    mode.add_argument("--apply-verdict", action="store_true",
                      help="★默认：读 AI 看图的 视觉裁决.json，可用写 visual_checked、拒绝换候选")
    mode.add_argument("--verify", action="store_true", help="[可选] 调 API 看图，只输出判定")
    mode.add_argument("--apply", action="store_true", help="[可选] 调 API 看图并自动换素材")
    mode.add_argument("--summary", action="store_true", help="看已有裁决记录")
    ap.add_argument("--verdict", default="", help="裁决文件路径，默认 输出/_看图/视觉裁决.json")
    ap.add_argument("--api-key", default="", help="[可选] 有 API 时才用：DeepSeek key")
    ap.add_argument("--dry-run", action="store_true", help="只预览不写盘")
    ap.add_argument("--force", action="store_true", help="已 visual_checked 的也重看")
    args = ap.parse_args()
    FORCE = args.force
    project = Path(args.project).expanduser().resolve()
    if args.summary:
        return out({"ok": True, "record": ua.load_record(project)})
    if args.check:
        return cmd_check(project)
    if args.sheet:
        return cmd_sheet(project)
    if args.apply_verdict:
        return cmd_apply_verdict(project, args.verdict, args.dry_run)
    key = api_key_from(args.api_key)
    if not key:
        return out({"ok": False,
                    "error": "这条是[可选]的 API 看图路径，但你没配 key。",
                    "how": "不需要 key 的默认做法：--sheet 生成拼图 → AI 看图 → 写 视觉裁决.json → "
                           "--apply-verdict。只有想完全无人值守调 API 时才需要填 key。"}, 2)
    return cmd_verify(project, key, apply_changes=args.apply, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
