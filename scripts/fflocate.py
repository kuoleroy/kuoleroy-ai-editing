"""ffmpeg / ffprobe 定位（FFLOCATE_V1）。

为什么单独一个模块：**同事机器上 ffmpeg 往往解压在 D:\\work\\tools\\ffmpeg，
但没人知道要加 PATH**。原来 12 个脚本各自 `shutil.which("ffmpeg")`，
找不到就报「缺 ffmpeg」——其实文件就在硬盘上，人一看就懵：
「我明明装了」。这种**假缺失**比真缺失更打击人。

doctor.py 早就实现了「环境变量 → 技能包 bin/ → 常见目录 → PATH」四级查找，
但只有 doctor 用，跑流程的脚本还是 which —— 于是 doctor 说「✅ 可以开工」，
真跑起来第一步就 `ffprobe 读不到原片时长`（2026-11-21 实测）。

现在统一到这里，所有脚本都调 `find("ffmpeg")`。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# 中文 Windows 的控制台默认 GBK，打印路径/中文会乱码甚至抛 UnicodeEncodeError
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# scripts/ 的上一级 = 技能包根
SKILL = Path(__file__).resolve().parent.parent


def find(kind: str, allow_jianying: bool = True) -> str:
    """找 ffmpeg / ffprobe 可执行文件，找不到返回空串（调用方自己判）。

    顺序：
      1. `FFMPEG_PATH` / `FFMPEG_HOME` 环境变量（用户显式指定的最优先）
      2. 技能包内 `bin/`（随包分发时把 exe 放这）
      3. 常见安装目录（员工解压了但没设 PATH 的重灾区）
      4. PATH
      5. **剪映自带**（最后兜底：精简构建，缺 libx264，但抽音频给 ASR、
         探元数据、抽帧做封面、静音检测、`-c copy` 切段全都有 —— 见 probe()）

    第 5 档为什么放最后：剪映那份缺 libx264（重编码会退 h264_mf 并降质），
    机器上已经有完整版时不该被它顶掉。但它缺的字幕滤镜对我们没影响：
    本技能只交付可编辑剪映工程，不烧字幕、不出成片 mp4。

    返回**绝对路径**，避免调用方拿到相对名后在不同 cwd 下行为不一致。
    """
    exe = f"{kind}.exe" if os.name == "nt" else kind

    for env in ("FFMPEG_PATH", "FFMPEG_HOME"):
        base = os.environ.get(env)
        if not base:
            continue
        p = Path(base)
        try:
            if p.is_file() and p.name.lower() == exe.lower():
                return str(p)
            cand = p / exe
            if cand.is_file():
                return str(cand)
        except OSError:
            continue

    for c in _common_dirs(exe):
        try:
            if c.is_file():
                return str(c)
        except OSError:
            continue

    hit = shutil.which(kind)
    if hit:
        return hit

    if allow_jianying:
        for d in _jianying_dirs():
            cand = d / exe
            try:
                if cand.is_file():
                    return str(cand)
            except OSError:
                continue
    return ""


def _jianying_dirs():
    """剪映安装目录（真实存在的，按版本新→旧）。盘符不写死，交给 pathportable。"""
    try:
        import pathportable as pp
        return pp.jianying_install_dirs()
    except Exception:  # noqa: BLE001  兜底失败不该连累主流程
        return []


def _common_dirs(exe: str):
    """员工实际放 ffmpeg 的地方，按命中概率排序。

    盘符不写死：同事可能没有 D 盘（G 盘、只有 C 盘都常见），
    所以「每个真实存在的盘 + 统一的相对结构」交给 pathportable 枚举。
    """
    yield SKILL / "bin" / exe
    # 预检自动下载的位置（PREFLIGHT_V1）：技能包内自带，不污染系统、不依赖 PATH
    yield _local_dir() / "bin" / exe
    yield SKILL / "工具" / "ffmpeg" / exe
    # 离线依赖包里自带的 ffmpeg（2026-11-25 用户把 D://work//tools//ffmpeg 挪进包里）
    try:
        import pathportable as _pp
        for _d in _pp.deps_roots():
            for _sub in ("ffmpeg", "ffmpeg/bin", "tools/ffmpeg"):
                yield _d / _sub / exe
    except Exception:  # noqa: BLE001 - 路径兜底失败不该连累主流程
        pass
    try:
        import pathportable as pp
        for d in pp.ffmpeg_dirs():
            yield d / exe
    except Exception:  # noqa: BLE001  路径兜底失败不该连累主流程
        for c in (Path("D:/work/tools/ffmpeg"), Path("C:/ffmpeg/bin"), Path("D:/ffmpeg/bin")):
            yield c / exe
    for var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(var)
        if base:
            yield Path(base) / "ffmpeg/bin" / exe


# ───────────────────── 能力探测（FFMPEG_CAPS_V1） ─────────────────────
#
# 为什么非探不可：剪映自带的是**精简构建**（`--enable-shared`，
# 只 enable 了 gif / mjpeg_qsv 几个编码器）。同一行命令，
# 完整版跑得通、剪映版直接 `Unrecognized option 'crf'` 退出。
#
# 光看 `-encoders` 列表也不够：i5-12400F（无核显）上 `h264_qsv`
# 明明列着，真跑却 `Error initializing a MFX session: unsupported`。
# 所以每个候选都真编一帧，成功才算可用。

def _local_dir() -> Path:
    """本机缓存目录。`JY_LOCAL_DIR` 可覆盖。

    默认仍在技能包内 `assets/_local`（同事无感）；自测/多机复用时用环境变量
    指到临时目录 —— 否则跑一遍自测就往技能包里写贴纸库和 ffmpeg 能力表。
    """
    env = os.environ.get("JY_LOCAL_DIR")
    return Path(env).expanduser() if env else (SKILL / "assets" / "_local")


def _caps_cache() -> Path:
    return _local_dir() / "ffmpeg_caps.json"
_H264_CANDIDATES = ("libx264", "h264_mf", "h264_nvenc", "h264_qsv", "h264_amf")

# crf 只对 libx264 有意义；硬件/WMF 编码器只能按码率控，用这张表粗映射
_BITRATE_BY_CRF = ((18, "10M"), (20, "8M"), (23, "5M"), (26, "3M"), (29, "2M"), (99, "1.5M"))


def _run(exe: str, args: list, timeout: int = 20) -> tuple:
    """跑一次 ffmpeg，吞掉异常，返回 (returncode, 合并输出)。不弹控制台窗口。"""
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000          # CREATE_NO_WINDOW
    try:
        r = subprocess.run([exe, *args], capture_output=True, text=True,
                           timeout=timeout, encoding="utf-8", errors="replace", **kw)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as exc:  # noqa: BLE001
        return -1, f"{type(exc).__name__}: {exc}"


def _caps_key(exe: str) -> str:
    """缓存键跟着 exe 的 mtime/大小走：剪映升级换版本目录，缓存自动失效。"""
    try:
        st = os.stat(exe)
        return f"{exe}|{st.st_size}|{int(st.st_mtime)}"
    except OSError:
        return exe


def probe(exe: str = "", use_cache: bool = True) -> dict:
    """这套 ffmpeg 会什么、不会什么。

    返回 `{exe, ok, version, source, libx264, subtitles, aac, loudnorm,
    h264: [...], encoder}`。`source=="jianying"` 表示用的是剪映自带那份。

    `subtitles` 字段只是信息：**本技能只交付可编辑剪映工程，不烧字幕出 mp4**
    （`qc_delivery --draft-only`），所以缺这个滤镜不影响任何一步，不该当缺口报。
    """
    exe = exe or find("ffmpeg")
    if not exe:
        return {"exe": "", "ok": False, "reason": "没找到 ffmpeg"}

    key = _caps_key(exe)
    if use_cache:
        try:
            cached = json.loads(_caps_cache().read_text(encoding="utf-8"))
            if cached.get("key") == key and cached.get("caps"):
                return cached["caps"]
        except (OSError, ValueError):
            pass

    caps = {"exe": exe, "ok": False, "version": "", "source": "local",
            "libx264": False, "subtitles": False, "aac": False, "loudnorm": False,
            "h264": [], "encoder": ""}

    rc, out = _run(exe, ["-hide_banner", "-version"])
    if rc != 0:
        caps["reason"] = "跑不起来（很可能是缺同目录的 avcodec-*.dll）"
        return caps
    m = re.search(r"ffmpeg version (\S+)", out)
    caps["version"] = m.group(1) if m else ""
    caps["ok"] = True

    _, encs = _run(exe, ["-hide_banner", "-encoders"])
    _, flts = _run(exe, ["-hide_banner", "-filters"])
    caps["libx264"] = "libx264" in encs
    caps["aac"] = bool(re.search(r"^\s*A\S*\s+aac\s", encs, re.M))
    caps["subtitles"] = bool(re.search(r"\bsubtitles\b", flts))
    caps["loudnorm"] = "loudnorm" in flts

    for enc in _H264_CANDIDATES:
        if enc == "libx264":
            if not caps["libx264"]:
                continue
        elif enc not in encs:
            continue
        rc, _ = _run(exe, ["-hide_banner", "-loglevel", "error", "-f", "lavfi",
                           "-i", "testsrc=size=320x240:rate=5:duration=0.2",
                           "-c:v", enc, "-f", "null", "-"], timeout=30)
        if rc == 0:
            caps["h264"].append(enc)
    caps["encoder"] = caps["h264"][0] if caps["h264"] else ""

    for d in _jianying_dirs():
        try:
            if Path(exe).parent == d:
                caps["source"] = "jianying"
                break
        except OSError:
            pass

    # 写入同样受 use_cache 控制：`--no-fix` / dry-run 只查不修，连能力表都不留
    # （只挡住读、没挡住写，等于每次 dry-run 照样往缓存目录扔一个文件）
    if use_cache:
        try:
            _caps_cache().parent.mkdir(parents=True, exist_ok=True)
            _caps_cache().write_text(
                json.dumps({"key": key, "caps": caps}, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return caps


def h264_args(crf: int = 20, preset: str = "medium", exe: str = "") -> list:
    """按「目标画质」给一组可用的 h264 编码参数。

    完整版走 `libx264 -crf N -preset P`；
    剪映版没有 libx264，退回 h264_mf 等，这些**不认 `-crf`/`-preset`**
    （会 `Unrecognized option` 直接退出），所以把 crf 映射成 `-b:v`。
    """
    caps = probe(exe)
    enc = caps.get("encoder") or ""
    if not enc:
        raise RuntimeError(
            "这套 ffmpeg 没有可用的 h264 编码器（libx264 / h264_mf / 硬件编码器都试过了）。"
            f"当前用的是 {caps.get('exe')}，版本 {caps.get('version') or '未知'}。"
            "换一个完整版 ffmpeg，或设 FFMPEG_PATH 指向它。")
    if enc == "libx264":
        return ["-c:v", "libx264", "-crf", str(crf), "-preset", preset, "-pix_fmt", "yuv420p"]
    bitrate = next(b for c, b in _BITRATE_BY_CRF if crf <= c)
    return ["-c:v", enc, "-b:v", bitrate, "-pix_fmt", "yuv420p"]


def find_or_raise(kind: str) -> str:
    """要硬失败的地方用这个：给一句能直接照做的提示，而不是 `None` 崩栈。"""
    p = find(kind)
    if p:
        return p
    raise FileNotFoundError(
        f"找不到 {kind}。把 ffmpeg 解压到任意盘的 work\\tools\\ffmpeg 下（脚本会自己按盘符找），"
        f"或设环境变量 FFMPEG_HOME 指向 bin 目录。"
        f"（提示：`python scripts/fflocate.py` 会列出它扫过的目录）")


if __name__ == "__main__":
    for k in ("ffmpeg", "ffprobe"):
        print(f"{k}: {find(k) or '未找到'}")
    caps = probe()
    if caps.get("ok"):
        src = "剪映自带（精简版）" if caps["source"] == "jianying" else "本机独立安装"
        print(f"\n来源：{src}   版本：{caps['version'] or '未知'}")
        print("能力："
              f"libx264={'有' if caps['libx264'] else '无'}  "
              f"aac={'有' if caps['aac'] else '无'}  "
              f"loudnorm={'有' if caps['loudnorm'] else '无'}")
        print(f"可用的 h264 编码器：{'、'.join(caps['h264']) or '无（不能重编码）'}")
    else:
        print(f"\n能力探测失败：{caps.get('reason') or '未知'}")
