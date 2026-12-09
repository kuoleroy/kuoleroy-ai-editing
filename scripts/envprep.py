"""开跑前环境预检 + 自动修复（ENV_PREP_V1）。

## 这个脚本跟 `preflight.py` 不是一回事

- `preflight.py`（STAGE_GATE_V1）：**产物**门禁——进阶段 A / B0 / B / deliver 前，
  检查该有的文件在不在，缺了就退出码 2。
- `envprep.py`（本文，ENV_PREP_V1）：**环境**准备——开跑前查机器上的剪映缓存、
  草稿、ffmpeg、ASR 权重、Python 包、素材路径，缺什么直接装。

## 跟「体检单」的区别（用户明确要求过）

2026-11-21 先做过一版面向人的体检单，让同事跑、把报告发回来。用户否掉了：
**不要报给剪辑人员，开跑前你自己查、缺什么直接装上就行**。所以这里：

1. 只往 stderr 打几行进度（「下载 ffmpeg…」「ASR 权重已就绪」）；
2. 能装的自己装，装不上留一句警告；
3. **不生成任何要人读的报告文件**。`--json` 只给 batch_run / run_pipeline 判断用。

## 为什么每次开跑都查

环境会变：换电脑、剪映升级清缓存、加块盘、重装 Python。查一次几十毫秒
（除了真要下载），比「跑到一半集体炸」便宜得多。

## 自动修的范围

| 项 | 能自动修 | 做法 |
|---|---|---|
| Python 包（pyJianYingDraft / Pillow / jieba） | ✅ | pip，腾讯云 → 阿里云 → 官方源；**没 pip 先 ensurepip，系统目录不可写自动转 `--user`** |
| ffmpeg / ffprobe | ✅ **优先免下载** | ① 机器上已有就复用 ② 没有就用**剪映自带**那份（原地引用，不拷、不改 PATH）③ 剪映也没装才联网下载 |
| ASR 权重 | ✅ 需联网（约 460MB） | 走 `setup_asr.py --download`（hf-mirror） |
| 剪映缓存 | ❌ | 只能提示「打开一次剪映」；贴纸/音效有随包基线兜底 |
| 草稿目录 | ❌ | 必须人打开一次剪映，或任务单给 `--drafts-dir` |
| 素材路径 | ❌ | 路径是人给的，给错了要说清楚（不猜、不替换） |

## 为什么剪映那份不复制出来

剪映的 ffmpeg 是 `--enable-shared` 构建，exe 依赖同目录 `avcodec-61.dll`
`avformat-61.dll` `avutil-59.dll` `swresample-5.dll` `swscale-8.dll`
`ffmpeg.dll`（约 26MB）。**只拷两个 exe 会静默不出声**，连 `-version`
都打不出来（2026-11-21 实测）。所以「原地引用」：零拷贝、依赖齐全、
剪映升级自动跟随；万一剪映被卸了，下一轮预检会重新下载，是可修复的降级。

## 用法

    python <SKILL_DIR>/scripts/envprep.py                    # 查 + 修，只打几行
    python <SKILL_DIR>/scripts/envprep.py --json             # 同上，另给 JSON
    python <SKILL_DIR>/scripts/envprep.py --no-fix           # 只查不修（排障用）
    python <SKILL_DIR>/scripts/envprep.py --fast             # 跳过模型/ffmpeg 两个大下载
    python <SKILL_DIR>/scripts/envprep.py --cache-dir "C:\\...\\JianyingPro\\User Data"
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SKILL = Path(__file__).resolve().parent.parent
SCRIPTS = SKILL / "scripts"
RULE_ID = "ENV_PREP_V1"
def local_dir() -> Path:
    """本机缓存目录。`JY_LOCAL_DIR` 可覆盖（自测指到临时目录，免得往技能包里写）。"""
    env = os.environ.get("JY_LOCAL_DIR")
    return Path(env).expanduser() if env else (SKILL / "assets" / "_local")


def local_bin() -> Path:
    return local_dir() / "bin"


def _auto_find_deps() -> Path | None:
    """在常见位置自动找离线依赖包（`kuoleroy-deps-*`），找不到返回 None。

    2026-11-25：同事把包放在 `D://work//tools//kuoleroy-deps-v2.108-py313`，
    但没设 JY_DEPS_DIR、也没放进技能目录 deps/ —— 于是 wheelhouse() 返回 None，
    离线机重装时会退到在线安装直接失败。所以除了显式指定，再自动扫一遍常见位置：
    各盘的 `work/tools`、`tools`，以及技能目录同级的 `tools`。
    """
    import glob as _glob
    cands = []
    for drive in ("D", "E", "F", "C"):
        for sub in ("work/tools", "tools", "work"):
            cands.append(f"{drive}:/{sub}/kuoleroy-deps-*")
    cands.append(str(SKILL.parent / "tools" / "kuoleroy-deps-*"))
    hands = []
    for pat in cands:
        try:
            hands += _glob.glob(pat)
        except OSError:
            continue
    valid = []
    for h in hands:
        d = Path(h)
        try:
            if (d / "wheels").is_dir() or any(d.glob("*.whl")):
                valid.append(d)
        except OSError:
            continue
    if not valid:
        return None
    # 目录名里的版本号优先，其次最近修改
    def _key(d: Path):
        import re as _re
        m = _re.search(r"v(\d+)\.(\d+)", d.name)
        ver = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
        try:
            mt = d.stat().st_mtime
        except OSError:
            mt = 0
        return (ver, mt)
    valid.sort(key=_key, reverse=True)
    return valid[0]


def deps_dir() -> Path:
    """离线依赖包根目录。`JY_DEPS_DIR` 优先（U 盘 / 共享盘），其次技能包内 deps/，
    最后自动扫常见位置（`X:/work/tools/kuoleroy-deps-*`）。"""
    env = os.environ.get("JY_DEPS_DIR")
    if env:
        return Path(env).expanduser()
    local = SKILL / "deps"
    try:
        if (local / "wheels").is_dir() or any(local.glob("*.whl")):
            return local
    except OSError:
        pass
    # 复用 pathportable 的同一套发现规则（两处各写一遍必然漂移：
    # 之前 envprep 找得到、fflocate / default_model_dir 找不到，就是这种裂缝）
    try:
        import pathportable as _pp
        roots = _pp.deps_roots()
        if roots:
            return roots[0]
    except Exception:  # noqa: BLE001
        pass
    auto = _auto_find_deps()
    return auto if auto is not None else local


def wheelhouse() -> Path | None:
    """找到可用的 wheel 目录就返回，没有返回 None。

    认三种摆法：`<deps>/wheels`、`<deps>` 本身、`JY_DEPS_DIR` 直接指到 wheels。
    """
    root = deps_dir()
    for cand in (root / "wheels", root):
        try:
            if cand.is_dir() and any(cand.glob("*.whl")):
                return cand
        except OSError:
            pass
    return None

# ffmpeg 自动下载源（按顺序试）。gyan 国内一般能连，GitHub 兜底。
_FF_URLS = (
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
    "ffmpeg-master-latest-win64-gpl.zip",
)


def log(msg: str) -> None:
    """进度一律走 stderr：剪辑人员该看到的只有「在装什么」，不是一屏检查项。"""
    print(f"[预检] {msg}", file=sys.stderr, flush=True)


def _ff_origin(exe: str, use_cache: bool = True) -> str:
    """给 ffmpeg 路径补一句来源说明。

    剪映自带那份是精简构建（无 libx264），重编码会自动改走 h264_mf，
    说清楚用的是哪一份，免得以后「转码参数怎么和文档不一样」对不上账。

    只提 libx264，**不提字幕滤镜**：本技能交付的是可编辑剪映工程，
    字幕留在工程轨道里，不出烧录版 mp4，缺那个滤镜一步都不影响。
    """
    try:
        import fflocate
        caps = fflocate.probe(exe, use_cache=use_cache)
    except Exception:  # noqa: BLE001
        return ""
    if caps.get("source") != "jianying":
        return ""
    if caps.get("libx264"):
        return "（剪映自带，免下载）"
    return (f"（剪映自带，免下载；无 libx264，"
            f"重编码自动改用 {caps.get('encoder') or '系统自带编码器'}）")


# ───────────────────────────── 自动修 ─────────────────────────────

def _pkg_ok(mod: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(mod) is not None
    except Exception:  # noqa: BLE001
        return False


_MIRRORS = (
    "https://mirrors.cloud.tencent.com/pypi/simple",
    "https://mirrors.aliyun.com/pypi/simple",
    "",
)

# 权限类失败的特征词：命中就说明「装到系统目录」这条路走不通，
# 该换用户级（--user）而不是继续换镜像。
_PERM_HINTS = ("permission", "denied", "not writeable", "not writable",
               "errno 13", "access is denied", "winerror 5", "read-only")


def _pip_usable() -> bool:
    """`python -m pip` 到底能不能用。便携版 / 精简版 Python 常常没有 pip。"""
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "--version"],
                           capture_output=True, text=True, timeout=90,
                           encoding="utf-8", errors="replace")
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _ensure_pip() -> bool:
    """没 pip 就先 ensurepip 长一个出来（不联网，用 Python 自带 wheel）。"""
    if _pip_usable():
        return True
    try:
        subprocess.run([sys.executable, "-m", "ensurepip", "--upgrade"],
                       capture_output=True, text=True, timeout=300,
                       encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    return _pip_usable()


def _need_user() -> bool:
    """要不要直接用 `--user`：装在 Program Files 的系统 Python + 同事没管理员权限。

    这是同事机上最常见的一种「装不上」——pip 报 Errno 13 / Permission denied，
    换几个镜像都没用，只是没人看得懂报错。先探一次 site-packages 可不可写，
    不可写就直接走用户级安装（`%APPDATA%\\Python\\...`，无需管理员）。

    venv 里**不能**加 `--user`（pip 会直接拒绝："Can not perform a '--user' install"），
    所以先排除虚拟环境。
    """
    try:
        if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
            return False        # 当前在 venv 里
    except Exception:  # noqa: BLE001
        pass
    import site
    import sysconfig

    cands: list[str] = []
    try:
        cands.append(sysconfig.get_paths().get("purelib") or "")
    except Exception:  # noqa: BLE001
        pass
    try:
        cands += list(site.getsitepackages() or [])
    except Exception:  # noqa: BLE001
        pass
    cands = [c for c in cands if c]
    if not cands:
        return False
    return not any(os.access(c, os.W_OK) for c in cands)


def _pip_cmd(pkgs: list[str], mirror: str, as_user: bool,
             wheelhouse: str = "") -> list[str]:
    """拼一条 pip 命令。镜像为空串表示官方源；给了 wheelhouse 就走纯离线。"""
    cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir",
           "--disable-pip-version-check", "--upgrade"]
    if as_user:
        cmd.append("--user")
    if wheelhouse:
        cmd += ["--no-index", "--find-links", wheelhouse]
    cmd += list(pkgs)
    if mirror:
        cmd += ["-i", mirror, "--trusted-host", mirror.split("/")[2]]
    return cmd


def _run_pip(cmd: list[str], timeout: int) -> tuple:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
        if r.returncode == 0:
            return True, ""
        return False, (r.stderr or r.stdout or "")[-200:]
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def _pip(pkgs: list[str], timeout: int = 600) -> tuple:
    """装包：腾讯云 → 阿里云 → 官方源，装不上再换用户级重来一轮。

    返回 (成功, 说明)。说明里会写清「哪个源 / 是否用户级」，
    出问题时一眼能看出是网络还是权限。
    """
    if not _ensure_pip():
        return False, ("这个 Python 里没有 pip（ensurepip 也补不上）；"
                       "装 Python 3.9+ 时勾选 Add Python to PATH，或用 装依赖.cmd")

    # ① 离线包优先：同事机器装不上 pip / 网络被封时，这是唯一能走通的路。
    #    失败不算错（可能 wheel 是为别的 Python 版本编的），继续走在线。
    wh = wheelhouse()
    if wh:
        ok, err = _run_pip(_pip_cmd(pkgs, "", False, wheelhouse=str(wh)), 600)
        if ok:
            return True, f"离线包 {wh}"
        log(f"离线包装不上（{err[:80]}），改用在线源")

    user_first = _need_user()
    last = ""
    if user_first:
        # site-packages 不可写：直奔用户级，别在必然失败的路线上耗 3 分钟
        for mirror in _MIRRORS:
            ok, err = _run_pip(_pip_cmd(pkgs, mirror, True), timeout)
            if ok:
                return True, f"{mirror or '官方源'}（用户级）"
            last = err
        return False, last

    for mirror in _MIRRORS:
        ok, err = _run_pip(_pip_cmd(pkgs, mirror, False), timeout)
        if ok:
            return True, mirror or "官方源"
        last = err

    # 普通安装全灭：只有「权限」这类失败才值得换用户级再试；
    # 纯网络问题（连不上镜像）换 --user 也一样连不上，别白等一轮。
    low = last.lower()
    if any(h in low for h in _PERM_HINTS):
        for mirror in _MIRRORS:
            ok, err = _run_pip(_pip_cmd(pkgs, mirror, True), timeout)
            if ok:
                return True, f"{mirror or '官方源'}（用户级：系统目录不可写）"
            last = err
    return False, last


def _download_ffmpeg(timeout: int = 600) -> tuple:
    """下载 ffmpeg/ffprobe 到技能包内 `assets/_local/bin`。

    只留两个 exe，不整包落盘；**不写系统 PATH、不动 Program Files**——
    同事没有管理员权限也能用，删技能包即干净。
    """
    env_url = os.environ.get("FFMPEG_DOWNLOAD_URL", "").strip()
    urls = ([env_url] if env_url else []) + list(_FF_URLS)
    bin_dir = local_bin()
    bin_dir.mkdir(parents=True, exist_ok=True)

    for url in urls:
        tmp_zip = Path(tempfile.gettempdir()) / f"ffmpeg_envprep_{os.getpid()}.zip"
        try:
            log(f"下载 ffmpeg：{url.split('/')[2]} …")
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=60) as resp, tmp_zip.open("wb") as fh:
                total = int(resp.headers.get("Content-Length") or 0)
                got, mark = 0, time.time()
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    fh.write(chunk)
                    got += len(chunk)
                    if time.time() - mark > 10:
                        mark = time.time()
                        mb = got / 1048576
                        log(f"  {mb:.0f} MB" + (f" / {total/1048576:.0f} MB" if total else ""))
            if tmp_zip.stat().st_size < 1_000_000:
                raise ValueError("下载内容过小，可能被网关拦了")

            # 完整性校验（可选）：公司内网镜像 / 代理偶尔回一个「大小对但内容坏」的包，
            # 解压时才报错，人看不出是下载的问题。设 FFMPEG_SHA256 就核对；
            # 不设维持原样，只说明一句「未校验」，别让人以为校验过了。
            want = os.environ.get("FFMPEG_SHA256", "").strip().lower()
            if want:
                import hashlib
                h = hashlib.sha256()
                with tmp_zip.open("rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
                if h.hexdigest() != want:
                    raise ValueError(f"SHA256 不符（得到 {h.hexdigest()[:12]}…）")
                log("  已校验 SHA256")
            else:
                log("  未校验 SHA256（设 FFMPEG_SHA256 可校验）")

            with zipfile.ZipFile(tmp_zip) as zf:
                names = zf.namelist()
                for target in ("ffmpeg.exe", "ffprobe.exe"):
                    hit = next((n for n in names
                                if n.replace("\\", "/").endswith("/bin/" + target)
                                or n.endswith("/" + target)), None)
                    if not hit:
                        raise ValueError(f"包里没有 {target}")
                    dst = bin_dir / target
                    with zf.open(hit) as src, dst.open("wb") as out:
                        shutil.copyfileobj(src, out)
                    try:
                        os.chmod(dst, 0o755)
                    except OSError:
                        pass
            log(f"ffmpeg 已就位：{bin_dir}")
            return True, str(bin_dir)
        except Exception as exc:  # noqa: BLE001
            log(f"  这个源不行（{type(exc).__name__}），换下一个")
        finally:
            try:
                tmp_zip.unlink()
            except OSError:
                pass
    return False, ("所有下载源都失败（公司网络可能拦了 exe 下载；"
                   "可设 FFMPEG_DOWNLOAD_URL 指内网包）")


def _asr_fail_stamp() -> Path:
    return local_dir() / "asr_install_failed.json"


def _asr_fail_recent(hours: int = 24) -> str:
    """最近装过且失败？是就返回原因，否则空串。

    防的是「公司网络封了 pip，每条片开跑都先等十几分钟再报错」——
    批量 15 条等于白等一上午。24h 内只提示不重试，`--retry-asr` 可强制。
    """
    try:
        d = json.loads(_asr_fail_stamp().read_text(encoding="utf-8"))
        if time.time() - float(d.get("ts") or 0) < hours * 3600:
            return str(d.get("why") or "")[:120]
    except (OSError, ValueError, TypeError):
        pass
    return ""


def _mark_asr_fail(why: str) -> None:
    try:
        _asr_fail_stamp().parent.mkdir(parents=True, exist_ok=True)
        _asr_fail_stamp().write_text(
            json.dumps({"ts": time.time(), "why": why}, ensure_ascii=False),
            encoding="utf-8")
    except OSError:
        pass


def _install_asr_pkg(timeout: int = 1800) -> tuple:
    """装 faster-whisper（约 200MB，带 ctranslate2/onnxruntime）。

    复用 `setup_asr.py --install`，不在这里重写 pip 源实测：那边会先量各镜像的
    真实下载速度再选最快的，比写死腾讯云/阿里云两条更靠谱（这包依赖多，源慢会差出几分钟）。
    """
    # 有离线包就直接装（不联网、不需要测镜像速度）；没有才走 setup_asr 的在线实测
    if wheelhouse():
        log("从离线包装 faster-whisper…")
        return _pip(["faster-whisper"], timeout=timeout)
    script = SCRIPTS / "setup_asr.py"
    if not script.is_file():
        return False, "缺 setup_asr.py"
    log("安装 faster-whisper（约 200MB，首次会久一点）…")
    try:
        r = subprocess.run([sys.executable, str(script), "--install"],
                           capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", cwd=str(SCRIPTS))
        out = (r.stdout or "") + (r.stderr or "")
        return r.returncode == 0, out[-200:]
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


_OFFLINE_SNAP = "0" * 40      # 离线还原用的快照名；实测任意 hash 都能加载


def _restore_model_from_deps(model_dir: Path) -> tuple:
    """把离线包里的模型还原成 HF 缓存结构（4 个实体文件，不需要 blobs）。

    实测：snapshots 下放实体文件 + refs/main 指向它，faster-whisper 离线就能加载，
    目录叫什么 hash 都行。这样离线包只存 464MB，而不是整份缓存（zip 会翻成 924MB）。
    """
    root = deps_dir() / "models"
    if not root.is_dir():
        return False, "离线包没带 models/"
    cands = [p for p in sorted(root.iterdir())
             if p.is_dir() and (p / "model.bin").is_file()]
    if not cands:
        return False, "离线包里没有 model.bin"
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
        return False, f"{type(exc).__name__}: {exc}"
    return True, f"{src.name} → {model_dir}"


def _ensure_model(model_dir: Path, fast: bool) -> tuple:
    """要有权重：离线包有就先拷，没有才下载。"""
    if pp._has_whisper_model(model_dir):
        return True, "已就绪"
    got, detail = _restore_model_from_deps(model_dir)
    if got:
        return True, f"离线包 {detail}"
    return _download_model(fast)


def _download_model(fast: bool, timeout: int = 1800) -> tuple:
    """拉 ASR 权重。复用 setup_asr 的 hf-mirror 逻辑，别在这里重写一遍。"""
    if fast:
        return False, "（--fast 跳过）"
    script = SCRIPTS / "setup_asr.py"
    if not script.is_file():
        return False, "缺 setup_asr.py"
    log("下载 ASR 权重（约 460MB，首次会久一点）…")
    try:
        r = subprocess.run([sys.executable, str(script), "--download"],
                           capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", cwd=str(SCRIPTS))
        out = (r.stdout or "") + (r.stderr or "")
        return r.returncode == 0, out[-200:]
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


# ───────────────────────────── 检查 ─────────────────────────────

def _resolve_cache(cache_dir: str = "") -> Path:
    """定位剪映 `User Data`（缓存根）。给了 `--cache-dir` 就以它为准。

    提示词里让剪辑填的「剪映缓存=<路径>」最终落到这里；层级归一
    （JianyingPro / User Data / Cache 三种填法）由 pathportable 负责。
    """
    import pathportable as pp

    if cache_dir:
        os.environ["JIANYING_CACHE_ROOT"] = str(Path(cache_dir).expanduser())
    roots = pp.user_data_roots()
    return roots[0] if roots else Path()


def run(cache_dir: str = "", images: str = "", videos: str = "",
        drafts_dir: str = "", fix: bool = True, fast: bool = False,
        need_asr: bool = True, retry_asr: bool = False) -> dict:
    """跑一遍环境预检。返回结构化结果；`ok=False` 表示有阻断项没解决。"""
    import pathportable as pp
    import fflocate

    items: list[dict] = []

    def rec(name: str, status: str, detail: str, action: str = "") -> None:
        items.append({"name": name, "status": status, "detail": detail, "action": action})
        if status == "fixed":
            log(f"{name}：{detail}")

    # ── ① 剪映缓存（贴纸 / 音效 / 面板库的来源）
    root = _resolve_cache(cache_dir)
    kinds = pp.cache_kinds(root) if root else {"exists": False, "root": "", "stickers": 0,
                                               "sounds": 0, "panels": 0}
    if not kinds["exists"]:
        rec("剪映缓存", "warn", f"{kinds['root'] or '未找到'} 不存在",
            "打开一次剪映生成缓存，或用 剪映缓存=<路径> 指定；贴纸/音效有随包基线兜底")
    elif kinds["panels"] == 0:
        rec("剪映缓存", "warn", f"{kinds['root']} 里没有 ressdk_db（还没下载过素材面板）",
            "打开剪映素材面板翻一下；贴纸有随包基线兜底")
    else:
        rec("剪映缓存", "ok",
            f"{kinds['root']}（贴纸缓存 {kinds['stickers']} / 音乐音效 {kinds['sounds']} "
            f"/ 面板库 {kinds['panels']}）")
        # 让后续子进程（贴纸/音乐/音效采集）都用这个根，避免各猜各的
        os.environ["JIANYING_CACHE_ROOT"] = kinds["root"]

    # ── ② 草稿目录（出工程必需）
    if drafts_dir:
        d = Path(drafts_dir).expanduser()
        if not d.is_dir():
            rec("草稿目录", "warn", f"--drafts-dir {drafts_dir} 不存在（写工程时会失败）",
                "路径给错了，换成本机真实路径")
            roots = []
        else:
            roots = [d]
    else:
        roots = pp.draft_roots()
    have_drafts = [p for p in roots if pp._has_drafts(p)]
    if roots and have_drafts:
        rec("草稿目录", "ok", f"{have_drafts[0]}（共 {len(have_drafts)} 个可用位置）")
    elif roots:
        # 不阻断：prepare / dry-run 阶段不需要草稿，真正写工程前 build_full_draft
        # 会硬校验。在这里 block 会让「只想先跑素材配对」的人连门都进不去。
        rec("草稿目录", "warn", "候选位置里都没有 draft_content.json（写工程时才需要）",
            "打开一次剪映；或出工程时 --drafts-dir 指定")

    # ── ③ ffmpeg / ffprobe
    for name in ("ffmpeg", "ffprobe"):
        hit = fflocate.find(name)
        if hit:
            # 能力说明只对 ffmpeg 有意义（ffprobe 不编码，探不到编码器很正常）
            # 只查不修时不写 ffmpeg 能力表缓存：`--no-fix` / dry-run 不该留痕迹
            rec(name, "ok", f"{hit}{_ff_origin(hit, use_cache=fix) if name == 'ffmpeg' else ''}")
            continue
        if not fix:
            rec(name, "block", "没找到", "去掉 --no-fix 让预检自动装")
            continue
        if name == "ffprobe":
            hit = fflocate.find("ffprobe")     # ffmpeg 的包里两个一起给
            rec(name, "ok" if hit else "block", hit or "随 ffmpeg 一起下载失败")
            continue
        ok, detail = _download_ffmpeg()
        after = fflocate.find(name)
        if ok and after:
            rec(name, "fixed", f"自动装好 → {after}")
        else:
            rec(name, "block", f"自动安装失败：{detail}",
                "解压到任意盘 work\\tools\\ffmpeg，或设 FFMPEG_PATH")

    # ── ④ ASR（faster-whisper 包 + 权重）
    # v2.107：ASR 从「可选」改成「必需」。理由不是偏好，是流程没有第二条路：
    # 插入点锚在**真实语音的词边界**上，词级时间戳只能 ASR 产出；没有就退回字幕时间，
    # 字幕一偏画面就偏（asr-config.json 的 why 早写了这句，但 doctor/envprep/文档
    # 三处还写着「按需手装」，等于四个人四套口径）。
    # 唯一可跳过的情况：调用方已经给了词级时间戳（run_pipeline --words）。
    model_dir = pp.default_model_dir()
    if not need_asr:
        rec("ASR 模型", "ok", "本条有词级时间戳（--words），不需要 ASR")
    elif pp._has_whisper_model(model_dir):
        rec("ASR 模型", "ok", f"{model_dir}（已就绪）")
    elif not _pkg_ok("faster_whisper"):
        if not fix:
            rec("ASR 模型", "block",
                "faster-whisper 未安装（没有词级时间戳时必需）",
                "python scripts/setup_asr.py --install --download")
        elif fast:
            rec("ASR 模型", "warn", "faster-whisper 未安装（--fast 跳过安装）",
                "python scripts/setup_asr.py --auto")
        elif not retry_asr and _asr_fail_recent():
            rec("ASR 模型", "warn",
                f"上次装 faster-whisper 失败（{_asr_fail_recent()}），24 小时内不重试",
                "网络恢复后加 --retry-asr，或双击 install_asr.cmd")
        else:
            ok, detail = _install_asr_pkg()
            # 装完必须让 importlib 重新找一遍，否则同进程里还认为「没装」
            if ok:
                import importlib
                importlib.invalidate_caches()
            if not ok or not _pkg_ok("faster_whisper"):
                _mark_asr_fail(detail)      # 记下来，别让下一条片再等一遍
                rec("ASR 模型", "warn",
                    f"自动安装失败：{detail}",
                    "双击技能包里的 install_asr.cmd 重试（24 小时内不会自动重试）")
            else:
                try:
                    _asr_fail_stamp().unlink()
                except OSError:
                    pass
                log("faster-whisper 装好了，接着准备权重")
                ok2, detail2 = _ensure_model(model_dir, fast)
                rec("ASR 模型", "fixed" if ok2 else "warn",
                    f"已装包并备好权重 → {model_dir}（{detail2}）" if ok2
                    else f"装好包但权重没备好：{detail2}",
                    "" if ok2 else "网络恢复后重跑；或手动拷权重到该目录")
    else:
        ok, detail = _ensure_model(model_dir, fast)
        rec("ASR 模型", "fixed" if ok else "warn",
            f"已备好 → {model_dir}（{detail}）" if ok else f"权重没备好：{detail}",
            "" if ok else "网络恢复后重跑；或用离线依赖包（make_offline_deps.py）")

    # ── ⑤ Python 包
    # jieba 自 v2.103 起是必需：字幕断句只在 jieba 词边界上切，
    # 关键词异色的「术语档」也靠它抽词表外的病名。缺了不至于崩，
    # 但断句质量掉一档，所以按必需项报（--no-fix 时明确指出）。
    required = [("pyJianYingDraft", "pyJianYingDraft"), ("jieba", "jieba")]
    optional = [("PIL", "Pillow")]
    missing = [pkg for mod, pkg in required if not _pkg_ok(mod)]
    if missing:
        if fix:
            ok, detail = _pip(missing)
            still = [pkg for mod, pkg in required if not _pkg_ok(mod)]
            if ok and not still:
                rec("Python 包", "fixed", f"自动装好：{'、'.join(missing)}")
            else:
                rec("Python 包", "block", f"缺 {'、'.join(still or missing)}：{detail}",
                    "双击技能包根目录的 装依赖.cmd（会自动换镜像、换用户级装）；"
                    "或 pip install jieba pyJianYingDraft")
        else:
            rec("Python 包", "block", f"缺 {'、'.join(missing)}", "去掉 --no-fix 自动装")
    else:
        rec("Python 包", "ok", "pyJianYingDraft / jieba 已就位")

    miss_opt = [pkg for mod, pkg in optional if not _pkg_ok(mod)]
    if miss_opt and fix:
        ok, _ = _pip(miss_opt)
        rec("可选包", "fixed" if ok else "warn",
            f"自动装好：{'、'.join(miss_opt)}" if ok else f"装不上：{'、'.join(miss_opt)}（不影响出工程）")

    # ── ⑥ 素材路径（人给的，只验不猜）
    for label, val in (("图片素材", images), ("视频素材", videos)):
        if not val:
            continue
        p = Path(val).expanduser()
        if not p.exists():
            rec(label, "block", f"{val} 不存在",
                "路径可能是别人机器上的（盘符不同），换成本机真实路径")
        else:
            try:
                n = sum(1 for x in p.rglob("*") if x.is_file()) if p.is_dir() else 1
            except OSError:
                n = -1
            rec(label, "ok" if n > 0 else "warn", f"{p}（{n} 个文件）",
                "" if n > 0 else "目录是空的")

    block = [i for i in items if i["status"] == "block"]
    warn = [i for i in items if i["status"] == "warn"]
    fixed = [i for i in items if i["status"] == "fixed"]
    return {
        "rule_id": RULE_ID,
        "ok": not block,
        "block": block,
        "warn": warn,
        "fixed": fixed,
        "items": items,
        "cache_root": os.environ.get("JIANYING_CACHE_ROOT", ""),
        "summary": ("环境就绪" + (f"，自动修好 {len(fixed)} 项" if fixed else "")
                    + (f"，{len(warn)} 项警告" if warn else "")
                    + (f"，{len(block)} 项阻断" if block else "")),
    }


def main(argv=None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="开跑前环境预检（缺什么自动装，不产出报告）")
    ap.add_argument("--deps", default="",
                    help="离线依赖包根目录（等价于设 JY_DEPS_DIR，但更可靠："
                         "让 AI 显式传路径，不依赖 shell 里的环境变量能不能带到子进程）")
    ap.add_argument("--cache-dir", default="",
                    help="剪映缓存路径（User Data；也认 JianyingPro / Cache 层）")
    ap.add_argument("--images", default="", help="图片素材目录（验存在性）")
    ap.add_argument("--videos", default="", help="视频素材目录")
    ap.add_argument("--drafts-dir", default="", help="剪映草稿根目录")
    ap.add_argument("--no-fix", action="store_true", help="只查不修")
    ap.add_argument("--fast", action="store_true", help="跳过模型 / ffmpeg 两个大下载")
    ap.add_argument("--retry-asr", action="store_true",
                    help="忽略「上次装失败」记录，重新尝试装 faster-whisper")
    ap.add_argument("--no-asr", action="store_true",
                    help="已有词级时间戳（--words）时跳过 ASR 检查/安装")
    ap.add_argument("--json", action="store_true", help="给调用方读的 JSON")
    args = ap.parse_args(argv)
    if getattr(args, "deps", ""):
        # 显式参数优先：让 AI 直接传包路径，不依赖 shell 环境变量能否带到子进程
        os.environ["JY_DEPS_DIR"] = str(Path(args.deps).expanduser())

    r = run(cache_dir=args.cache_dir, images=args.images, videos=args.videos,
            drafts_dir=args.drafts_dir, fix=not args.no_fix, fast=args.fast,
            need_asr=not args.no_asr, retry_asr=args.retry_asr)

    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        log(r["summary"])
        for i in r["block"]:
            log(f"  ✗ {i['name']}：{i['detail']}" + (f"（{i['action']}）" if i["action"] else ""))
        for i in r["warn"]:
            log(f"  ! {i['name']}：{i['detail']}")
    return 0 if r["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
