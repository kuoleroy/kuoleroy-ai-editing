#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ASR 部署一条命令：检测 → 安装 → 下模型 → 冒烟验证 → 告诉团队怎么共用。

为什么需要这个脚本
------------------
插入点锚在「真实语音的词边界」上，词级时间戳只能由 ASR 产出。没有 ASR 就退回
字幕时间，字幕一偏画面就偏。但「装 ASR」对剪辑同事是个门槛：Python 包、模型权重、
下载源、CPU 计算类型，任何一步卡住整条流水线都跑不动。所以这里把四步压成一条命令，
并把国内网络的两个坑写死处理：
  1. pip 默认源慢 → 自动实测各源真实速度后选最快的（2026-11-11 实测：腾讯云 4.4MB/s
     > 官方 1.2MB/s > 中科大 785KB/s > 阿里云 192KB/s，清华源当时 403 且缺 cp313 wheel）；
  2. huggingface.co 国内常超时 → 自动设 HF_ENDPOINT=https://hf-mirror.com。

用法
----
  # 0) 首次部署就用这一条（装依赖 + 下模型 + 冒烟验证，全自动）
  python setup_asr.py --auto

  # 1) 先看现在缺什么（不装任何东西）
  python setup_asr.py --check

  # 2) 装依赖 + 下 small 模型（--auto 的展开写法）
  python setup_asr.py --install --download

  # 2) 只下指定模型 / 放到共享盘
  python setup_asr.py --download --model large-v3-turbo --model-dir "//nas/models/faster-whisper"

  # 3) 验证模型真能用（加载 + 转写一段静音，不验证准确率）
  python setup_asr.py --verify

  # 4) 拿到团队共用说明（转写一个人做、其他人 --words 引用）
  python setup_asr.py --share

退出码：0 = 就绪；2 = 缺依赖 / 下载失败 / 模型不可用（会把下一步命令打出来）。
"""

from __future__ import annotations
import fflocate

import argparse
import importlib.util
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
CONFIG = SKILL / "assets" / "asr-config.json"

DEFAULTS = {
    "model_default": "small",
    "model_for_long": "large-v3-turbo",
    "long_threshold_sec": 300,
    "model_dir": "",
    "hf_endpoint": "https://hf-mirror.com",
    "compute_type": "int8",
    "device": "cpu",
    "install_index_url": "https://mirrors.aliyun.com/pypi/simple/",
    "install_packages": ["faster-whisper", "pillow"],
}


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def load_cfg() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG.is_file():
        try:
            cfg.update(json.loads(CONFIG.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            pass
    if os.environ.get("WHISPER_MODEL_DIR"):
        cfg["model_dir"] = os.environ["WHISPER_MODEL_DIR"]
    if not cfg.get("model_dir"):
        # 先找现成权重（任何盘的 work/models 或用户缓存），盘符不写死；
        # 都没有才回 home cache —— 同事没有 D 盘时不会在 D 盘凭空建目录
        import pathportable as pp
        cfg["model_dir"] = str(pp.default_model_dir())
    return cfg


MIRRORS = [
    "https://mirrors.aliyun.com/pypi/simple/",
    "https://pypi.tuna.tsinghua.edu.cn/simple/",
    "https://mirrors.ustc.edu.cn/pypi/simple/",
    "https://mirrors.cloud.tencent.com/pypi/simple/",
    "https://pypi.org/simple/",
]


def _get(url: str, timeout: float = 8.0) -> tuple:
    try:
        ctx = ssl.create_default_context()
        req = urllib.request.Request(url, headers={"User-Agent": "pip/24"})
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return True, r.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def measure_mirror(index_url: str, probe_pkg: str = "ctranslate2",
                   probe_bytes: int = 524288, timeout: float = 8.0) -> dict:
    """实测一个镜像：索引是否可达、有没有本机 Python 的包、真实下载速度。

    只测索引是不够的——索引 0.1 秒响应、文件却只有 180KB/s 是常态，
    所以按 Range 只取前 512KB 计时，换算 KB/s，量出来的才是装包速度。
    """
    tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
    page = urllib.parse.urljoin(index_url, probe_pkg + "/")
    ok, html = _get(page, timeout)
    if not ok:
        return {"index": index_url, "reachable": False, "kb_s": 0.0, "has_wheel": False,
                "error": html[:80]}
    hrefs = re.findall(r'href="([^"]+\.whl[^"]*)"', html)
    if not hrefs:
        return {"index": index_url, "reachable": True, "kb_s": 0.0, "has_wheel": False,
                "error": "索引里没有 whl"}
    mine = [h for h in hrefs if tag in h and "win" in h.lower()] or \
           [h for h in hrefs if tag in h]
    pick = (mine or hrefs)[0]
    url = urllib.parse.urljoin(page, pick)
    got, speed_kb, err = 0, 0.0, ""
    try:
        ctx = ssl.create_default_context()
        req = urllib.request.Request(url, headers={"User-Agent": "pip/24",
                                                   "Range": f"bytes=0-{probe_bytes - 1}"})
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            blob = r.read()
        dt = max(time.time() - t0, 0.001)
        got = len(blob)
        speed_kb = round(got / 1024 / dt, 1)
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {str(exc)[:60]}"
    return {"index": index_url, "reachable": True, "has_wheel": bool(mine),
            "probe_file": pick.split("/")[-1], "probe_kb": round(got / 1024, 1),
            "kb_s": speed_kb, "error": err}


def pick_mirror(prefer_fastest: bool = True, timeout: float = 8.0) -> dict:
    """并发意义不大（镜像少），顺序测；返回最快且含本机 wheel 的那个。"""
    results = [measure_mirror(m, timeout=timeout) for m in MIRRORS]
    usable = [r for r in results if r["reachable"] and r["has_wheel"] and r["kb_s"] > 0]
    usable.sort(key=lambda r: r["kb_s"], reverse=True)
    fastest = usable[0] if usable else None
    return {"mirrors": results, "fastest": fastest,
            "chosen": (fastest or {}).get("index") or MIRRORS[0],
            "note": ("按 512KB Range 实测下载速度排序；只有含本机 Python 版本 wheel 的源才可选，"
                     "否则会出现「装到一半报 No matching distribution」。")}


def has_mod(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:  # noqa: BLE001
        return False


def pkg_version(name: str) -> str:
    try:
        from importlib.metadata import version
        return version(name)
    except Exception:  # noqa: BLE001
        return "未知"


def find_ffmpeg() -> tuple:
    """返回 (path, 来源)。PATH → imageio-ffmpeg 内置 → 常见目录。"""
    exe = fflocate.find("ffmpeg")
    if exe:
        on_path = (shutil.which("ffmpeg") or "")
        src = "PATH" if on_path and on_path.lower() == str(exe).lower() else "自动定位（环境变量/技能包/各盘常见目录）"
        return exe, src
    if has_mod("imageio_ffmpeg"):
        try:
            import imageio_ffmpeg
            p = imageio_ffmpeg.get_ffmpeg_exe()
            if p and Path(p).is_file():
                return p, "imageio-ffmpeg"
        except Exception:  # noqa: BLE001
            pass
    # 盘符不写死：fflocate 已在上面按「每个真实盘 + 统一相对结构」找过
    # （同事没有 D 盘、把 ffmpeg 放 G:\tools\ffmpeg 也能命中），这里不再堆绝对路径
    return "", ""


def dir_size_mb(p: Path) -> float:
    """统计真实占用。HuggingFace 缓存里 snapshots/ 是硬链接指向 blobs/，
    直接累加会把同一个文件算两遍（small 真占 464MB，会显示成 927MB），
    所以按 (设备号, inode) 去重，跟资源管理器看到的数字一致。"""
    if not p.exists():
        return 0.0
    total = 0
    seen = set()
    for f in p.rglob("*"):
        if not f.is_file():
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        key = (st.st_dev, st.st_ino)
        if key in seen:
            continue
        seen.add(key)
        total += st.st_size
    return round(total / 1024 / 1024, 1)


def cached_models(model_dir: Path) -> list:
    """faster-whisper 的 download_root 下每个模型一个目录（models--Systran--faster-whisper-xxx）。"""
    if not model_dir.exists():
        return []
    out = []
    for d in sorted(model_dir.iterdir()):
        if d.is_dir() and "whisper" in d.name.lower():
            out.append({"dir": str(d), "name": d.name.replace("models--", "").replace("--", "/"),
                        "size_mb": dir_size_mb(d)})
    return out


def status(cfg: dict) -> dict:
    fw = has_mod("faster_whisper")
    model_dir = Path(cfg["model_dir"]).expanduser()
    ff, ff_src = find_ffmpeg()
    models = cached_models(model_dir)
    missing = []
    if not fw:
        missing.append("faster-whisper 未安装")
    if not models:
        missing.append(f"模型目录里没有模型：{model_dir}")
    if not ff:
        missing.append("找不到 ffmpeg（裁剪与探测都要用）")
    return {
        "python": sys.version.split()[0],
        "faster_whisper": {"installed": fw, "version": pkg_version("faster-whisper") if fw else None},
        "pillow": {"installed": has_mod("PIL"),
                   "version": pkg_version("pillow") if has_mod("PIL") else None},
        "ffmpeg": {"path": ff, "from": ff_src},
        "model_dir": str(model_dir),
        "model_dir_exists": model_dir.exists(),
        "model_dir_size_mb": dir_size_mb(model_dir),
        "cached_models": models,
        "hf_endpoint": os.environ.get("HF_ENDPOINT") or cfg.get("hf_endpoint"),
        "default_model": cfg["model_default"],
        "ready": not missing,
        "missing": missing,
    }


_OFFLINE_SNAP = "0" * 40      # 与 envprep._OFFLINE_SNAP 保持一致


def offline_root() -> Path:
    """离线依赖包根目录：`JY_DEPS_DIR` 优先，否则技能包内 deps/。"""
    env = os.environ.get("JY_DEPS_DIR")
    return Path(env).expanduser() if env else (SKILL / "deps")


def offline_wheels() -> str:
    root = offline_root()
    for cand in (root / "wheels", root):
        try:
            if cand.is_dir() and any(cand.glob("*.whl")):
                return str(cand)
        except OSError:
            pass
    return ""


def restore_offline_model(model_dir: Path) -> dict:
    """离线包里带了 ASR 权重就直接摆成 HF 缓存结构（4 个实体文件，不需要 blobs）。

    逻辑与 `envprep._restore_model_from_deps` 一致 —— 两边都要能在没有网络时装出来，
    改一处记得改另一处。实测 snapshots 目录名用全 0 也能加载。
    """
    root = offline_root() / "models"
    if not root.is_dir():
        return {"ok": False, "why": "离线包没带 models/"}
    cands = [p for p in sorted(root.iterdir())
             if p.is_dir() and (p / "model.bin").is_file()]
    if not cands:
        return {"ok": False, "why": "离线包里没有 model.bin"}
    src = cands[0]
    repo = model_dir / f"models--Systran--faster-whisper-{src.name}"
    snap = repo / "snapshots" / _OFFLINE_SNAP
    try:
        snap.mkdir(parents=True, exist_ok=True)
        for f in src.iterdir():
            if f.is_file():
                shutil.copyfile(f, snap / f.name)
        (repo / "refs").mkdir(parents=True, exist_ok=True)
        (repo / "refs" / "main").write_text(_OFFLINE_SNAP, encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "why": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, "model": src.name, "from": str(src)}


def pip_install(cfg: dict, packages: list, extra_index: str = "") -> dict:
    cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check"]
    wh = offline_wheels()
    if wh:
        # 有离线包就不碰网络：不测镜像、不走索引，快且不会卡在超时上
        cmd += ["--no-index", "--find-links", wh]
    elif extra_index or cfg.get("install_index_url"):
        cmd += ["-i", extra_index or cfg["install_index_url"]]
    cmd += packages
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3600)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "pip 安装超时（30 分钟）", "cmd": " ".join(cmd)}
    tail = (r.stdout or "")[-1200:] + (r.stderr or "")[-600:]
    return {"ok": r.returncode == 0, "rc": r.returncode, "cmd": " ".join(cmd), "tail": tail}


def download_model(cfg: dict, model: str, model_dir: Path) -> dict:
    endpoint = os.environ.get("HF_ENDPOINT") or cfg.get("hf_endpoint")
    if endpoint:
        os.environ.setdefault("HF_ENDPOINT", endpoint)
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    model_dir.mkdir(parents=True, exist_ok=True)
    off = restore_offline_model(model_dir)
    if off.get("ok"):
        return {"ok": True, "model": off["model"], "model_dir": str(model_dir),
                "from": f"offline:{off['from']}", "size_mb": dir_size_mb(model_dir)}
    try:
        from faster_whisper import WhisperModel
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"未安装 faster-whisper：{exc}",
                "next": "python setup_asr.py --install"}
    try:
        WhisperModel(model, device=cfg.get("device", "cpu"),
                     compute_type=cfg.get("compute_type", "int8"),
                     download_root=str(model_dir))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                "hint": f"检查能不能连上 {endpoint}；也可先设为环境变量 HF_ENDPOINT 再试"}
    return {"ok": True, "model": model, "model_dir": str(model_dir),
            "endpoint": endpoint, "size_mb": dir_size_mb(model_dir)}


def verify(cfg: dict, model: str, audio: str = "") -> dict:
    endpoint = os.environ.get("HF_ENDPOINT") or cfg.get("hf_endpoint")
    if endpoint:
        os.environ.setdefault("HF_ENDPOINT", endpoint)
    try:
        from faster_whisper import WhisperModel
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"未安装 faster-whisper：{exc}"}
    model_dir = Path(cfg["model_dir"]).expanduser()
    try:
        m = WhisperModel(model, device=cfg.get("device", "cpu"),
                         compute_type=cfg.get("compute_type", "int8"),
                         download_root=str(model_dir))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"模型加载失败：{type(exc).__name__}: {str(exc)[:160]}"}

    target = audio
    temp = None
    if not target:
        ff, _ = find_ffmpeg()
        if not ff:
            return {"ok": True, "loaded": True, "transcribed": False,
                    "note": "模型能加载；本机没有 ffmpeg，跳过转写冒烟（装 ffmpeg 后再验）"}
        temp = Path(tempfile.gettempdir()) / "asr_smoke.wav"
        try:
            subprocess.run([ff, "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                            "-ar", "16000", "-ac", "1", str(temp)],
                           capture_output=True, timeout=60, check=True)
            target = str(temp)
        except Exception as exc:  # noqa: BLE001
            return {"ok": True, "loaded": True, "transcribed": False,
                    "note": f"模型能加载；生成测试音频失败，跳过转写：{exc}"}
    try:
        segs, info = m.transcribe(target, word_timestamps=True, vad_filter=True, language="zh")
        words = [w.word for s in segs for w in (s.words or [])]
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"转写失败：{type(exc).__name__}: {str(exc)[:160]}"}
    finally:
        if temp and temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass
    return {"ok": True, "loaded": True, "transcribed": True, "model": model,
            "audio": audio or "（1 秒 440Hz 正弦，预期识别为空）",
            "word_count": len(words),
            "note": "冒烟只验「能加载能跑」；识别准确率要用真实口播片验证。"}


def share_note(cfg: dict) -> dict:
    model_dir = cfg["model_dir"]
    return {
        "ok": True,
        "three_ways": {
            "1_转写一人做": {
                "steps": ["在一台机器上跑 run_pipeline.py 生成 asr-words.json",
                          "把 asr-words.json 发群里",
                          "其他人 run_pipeline.py --words asr-words.json"],
                "pros": "零安装、零下载，最适合先把流程跑顺",
                "cons": "转写那个人要在线；多人同时等会排队",
            },
            "2_每台自己装": {
                "steps": ["python setup_asr.py --install --download",
                          "以后每次直接跑 run_pipeline.py，不用再管"],
                "pros": "各干各的，不依赖别人",
                "cons": "每台机器要占几百 MB，首次装要等下载",
            },
            "3_共享盘放模型": {
                "steps": [f"把模型放到共享盘，例如 //nas/models/faster-whisper",
                          "每台机器设 WHISPER_MODEL_DIR 指向它，或改 assets/asr-config.json 的 model_dir",
                          "python setup_asr.py --verify"],
                "pros": "只下一次，全组复用",
                "cons": "依赖内网共享盘，断网时不可用",
            },
        },
        "current_model_dir": model_dir,
        "models": cached_models(Path(model_dir).expanduser()),
        "reminder": "不装模型的代价很明确：插入点退回字幕时间，报告会标 subtitle_only 并告警。",
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="ASR 部署：检测 / 安装 / 下模型 / 验证 / 团队共用说明")
    ap.add_argument("--auto", action="store_true",
                    help="一条命令全做完：装依赖 → 下模型 → 验证（首次部署用这个）")
    ap.add_argument("--check", action="store_true", help="只检测现状，不装任何东西")
    ap.add_argument("--install", action="store_true", help="pip 安装 faster-whisper（默认走国内镜像）")
    ap.add_argument("--download", action="store_true", help="下载模型权重")
    ap.add_argument("--verify", action="store_true", help="加载并转写一段音频，确认可用")
    ap.add_argument("--share", action="store_true", help="输出团队共用的三种做法")
    ap.add_argument("--model", default="", help="small / large-v3-turbo，默认取配置")
    ap.add_argument("--model-dir", default="", help="模型目录（可指向共享盘）")
    ap.add_argument("--audio", default="", help="--verify 用真实音频替身（可选）")
    ap.add_argument("--index-url", default="", help="pip 源；不填则自动实测选最快的")
    ap.add_argument("--mirror", default="auto", choices=["auto", "config"],
                    help="auto=实测选最快（默认）；config=用配置文件里的源")
    ap.add_argument("--probe-mirrors", action="store_true",
                    help="只测各 pip 源的真实下载速度后退出，不装任何东西")
    args = ap.parse_args()

    if args.auto:
        args.install = args.download = args.verify = True

    cfg = load_cfg()
    if args.auto:
        print(f"[1/3] 开始安装：pip 源自动实测选最快，模型走 {cfg.get('hf_endpoint')}",
              file=sys.stderr)
    if args.model_dir:
        cfg["model_dir"] = args.model_dir
    model = args.model or cfg["model_default"]

    if args.probe_mirrors:
        res = pick_mirror()
        return emit({"mode": "probe_mirrors", "ok": bool(res.get("fastest")), **res},
                    0 if res.get("fastest") else 2)

    if not any([args.check, args.install, args.download, args.verify, args.share]):
        ap.print_help()
        return emit({"ok": True, "hint": "什么都没做；先跑 --check"}, 0)

    steps = []

    if args.check:
        st = status(cfg)
        return emit({"mode": "check", **st,
                     "next": (None if st["ready"] else
                              "python setup_asr.py --install --download")},
                    0 if st["ready"] else 2)

    if args.install:
        index_url = args.index_url
        probe = None
        if not index_url:
            if args.mirror == "auto":
                probe = pick_mirror()
                index_url = probe["chosen"]
                steps.append({"step": "probe_mirrors",
                              "chosen": index_url,
                              "measured": [{k: m.get(k) for k in ("index", "kb_s", "has_wheel",
                                                                 "reachable")}
                                           for m in probe["mirrors"]]})
            else:
                index_url = cfg.get("install_index_url", "")
        res = pip_install(cfg, cfg.get("install_packages", ["faster-whisper"]), index_url)
        steps.append({"step": "install", **res})
        if not res["ok"]:
            return emit({"mode": "install", "ok": False, "steps": steps,
                         "hint": ("先跑 --probe-mirrors 看哪个源真的快；"
                                  "若报 No matching distribution，多半是该源没有本机 Python 版本的包"
                                  "（本机 Python " + sys.version.split()[0] + "），换阿里云，"
                                  "或改用 Python 3.10–3.12 再装")}, 2)

    if args.download:
        res = download_model(cfg, model, Path(cfg["model_dir"]).expanduser())
        steps.append({"step": "download", **res})
        if not res["ok"]:
            return emit({"mode": "download", "ok": False, "steps": steps}, 2)

    if args.verify:
        res = verify(cfg, model, args.audio)
        steps.append({"step": "verify", **res})
        if not res["ok"]:
            return emit({"mode": "verify", "ok": False, "steps": steps}, 2)

    if args.share:
        return emit({"mode": "share", **share_note(cfg)}, 0)

    st = status(cfg)
    return emit({"mode": "setup", "ok": st["ready"], "steps": steps, "status": st}, 0 if st["ready"] else 2)


if __name__ == "__main__":
    sys.exit(main())
