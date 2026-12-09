"""换机 / 换盘符的路径解析（PORTABLE_PATHS_V1）。

## 为什么需要这个

团队的目录结构是统一的，**只有盘符不一样**：我这边是
`D:\\work\\素材`、`D:\\work\\models\\faster-whisper`，
同事那边可能是 `G:\\work\\素材`、`G:\\work\\models\\faster-whisper`，
甚至有人只有一个 C 盘、剪映装在 `E:\\Program Files`。

旧代码把「我机器上的绝对路径」当成「默认值」，结果分三类：

1. **静默找不到**：`detect_drafts_dir()` 只认 `D:/Program Files/...`，
   同事的草稿在 G 盘 → 返回空串 → 后面报「没给 --drafts-dir」，
   人看着自己的剪映明明开着，只觉得脚本坏了。
2. **直接报错**：BGM 下载目录默认 `D:/work/素材/BGM`，
   G 盘机器上 `D:` 根本不存在 → `mkdir` 抛 FileNotFoundError。
3. **污染随包资产**：把 `bgm_dir` / `source` / `library` 这类绝对路径
   写进了 `assets/*.json`，我跑一次，同事拿到手的配置就是错的。

所以规则很简单：**先枚举真实存在的盘，再用统一的相对结构去拼**。
相对结构（`work/tools/ffmpeg`、`Program Files/JianyingPro Drafts`、
`Users/*/AppData/Local/JianyingPro`）跨机器稳定，盘符不稳定。

## 用法

    import pathportable as pp
    pp.drives()                 # ['C:\\', 'G:\\']  真实存在才返回
    pp.draft_roots()            # 剪映草稿根（含 G 盘、含非标准安装位置）
    pp.jianying_cache_roots()   # 剪映缓存根（贴纸/音效面板扫描用）
    pp.ffmpeg_dirs()            # ffmpeg 可能在哪（喂给 fflocate）
    pp.first_rel("work", "素材", "图片素材")   # 任意常见相对结构
    pp.writable_dir(preferred, "BGM")         # 要写盘时用，绝不写不存在的盘
    pp.explain()                # 体检：这台机器上每条规则解析到了什么

任何函数都不因为「盘不存在 / 没权限」抛异常——找不到就返回空，
让调用方按原有逻辑提示。**路径解析永远不该是崩溃点。**
"""
from __future__ import annotations

import os
import threading
import re
import string
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SKILL = Path(__file__).resolve().parent.parent

# A/B 是软驱与历史保留盘，扫它们纯浪费；Z 以后是映射盘，按需由环境变量指定
_LETTERS = "CDEFGHIJKLMNOPQRSTUVWXY"

_drive_cache: list[str] | None = None


# ────────────────────────────── 盘符 ──────────────────────────────

_KIND_NAMES = {1: "none", 2: "removable", 3: "fixed", 4: "remote", 5: "cdrom", 6: "ram"}


def _drive_kind(ch: str) -> str:
    """盘符类型：fixed / remote / removable / cdrom / ram / none。

    为什么不用 `os.path.isdir("X:\\\\")` 探测：**它会真的去访问那块盘**。
    同事机器上常见的「断开的网络映射盘」会让 isdir 卡 SMB 超时（实测 20s+），
    而这段代码在每个入口启动时都会跑——等于整条流水线先卡半分钟。
    `GetDriveTypeW` 是纯内核查询，26 个盘符合计 0.1ms，且断开的映射盘直接返回
    `DRIVE_NO_ROOT_DIR(1)`，正好用来过滤掉它们。
    """
    if os.name != "nt":
        return "fixed"
    try:
        import ctypes

        t = ctypes.windll.kernel32.GetDriveTypeW(f"{ch}:\\")
        return _KIND_NAMES.get(int(t), "none")
    except Exception:  # noqa: BLE001
        return "fixed"      # 查不到类型就退回 isdir 复核，不要凭空丢掉盘


def _isdir_timeout(root: str, seconds: float = 0.8) -> bool:
    """带超时的 isdir：用于复核 GetDriveTypeW 说「没有」的盘。

    断开的网络映射盘会让裸 `os.path.isdir` 卡 SMB 超时（实测 20s+），
    而这段代码在每个入口都会跑。这里放到守护线程里等 0.8 秒：
    可用盘（本地/SUBST/正常映射）基本 0.1 秒内返回 True；
    真断开的放弃即可，线程是 daemon，不会拖住进程退出。
    """
    result = [False]

    def _probe() -> None:
        try:
            result[0] = os.path.isdir(root)
        except OSError:
            result[0] = False

    th = threading.Thread(target=_probe, daemon=True)
    th.start()
    th.join(seconds)
    return result[0]


def drives(refresh: bool = False) -> list[str]:
    """本机真实存在、可直接访问的盘根（`['C:\\\\', 'G:\\\\']`）。非 Windows 返回 `['/']`。

    顺序：本地固定盘 → 移动盘 → 内存盘 → 网络映射盘。
    团队素材都在本地盘上，本地盘排前面能保证「第一个命中的就是对的」，
    也避免网络盘慢的时候把整条解析链拖住。
    """
    global _drive_cache
    if _drive_cache is not None and not refresh:
        return list(_drive_cache)
    if os.name != "nt":
        _drive_cache = ["/"]
        return list(_drive_cache)

    order = {"fixed": 0, "removable": 1, "ram": 2, "cdrom": 3, "remote": 4}
    found: list[tuple[int, str]] = []
    for ch in _LETTERS:
        root = f"{ch}:\\"
        kind = _drive_kind(ch)
        if kind == "none":
            # GetDriveTypeW 报「根目录不可用」，但这不等于盘不能用：
            # SUBST 虚拟盘、部分网络映射盘会误报 DRIVE_NO_ROOT_DIR，
            # 同事的 Z: 就是这种情况（能正常读写，却被当成死盘 → 自测判失败）。
            # 所以再用一次**带超时**的 isdir 复核：可用就留下（排到最末），
            # 真的断开就在这里放弃，最多多等 0.8 秒，不会像裸 isdir 那样卡 20 秒。
            if not _isdir_timeout(root):
                continue
            found.append((order.get("remote", 4), root))
            continue
        try:
            if os.path.isdir(root):
                found.append((order.get(kind, 9), root))
        except OSError:
            continue
    found.sort(key=lambda x: x[0])
    _drive_cache = [r for _, r in found]
    return list(_drive_cache)


def is_network_path(path) -> bool:
    """路径是不是在网络盘 / UNC 共享上。

    为什么要在意：剪映工程（draft_content.json + 一堆素材引用）放网络盘上，
    文件锁、SMB 延迟、断线都会让「保存到一半 / 素材变红 / 工程打不开」。
    同事实测就是拿 `Z:` 映射王涛的盘直接跑，工程各种问题 —— 正确做法是**拷到本地再跑**。

    UNC（`\\\\server\\share`）一律算网络；盘符路径看 `GetDriveTypeW` 的 remote 类型。
    """
    if not path:
        return False
    s = str(path)
    if s.startswith("\\\\"):
        return True
    if os.name != "nt":
        return False
    m = re.match(r"^([A-Za-z]):", s)
    if not m:
        return False
    return _drive_kind(m.group(1).upper()) == "remote"


def drive_kinds() -> dict:
    """`{'C:\\\\': 'fixed', 'W:\\\\': 'remote'}`——体检单里用来说清「他这台机器几块什么盘」。"""
    if os.name != "nt":
        return {"/": "fixed"}
    return {f"{ch}:\\": _drive_kind(ch) for ch in _LETTERS if _drive_kind(ch) != "none"}


def _glob_drive(drive: str, pattern: str) -> list[Path]:
    try:
        return [p for p in Path(drive).glob(pattern) if p.is_dir()]
    except (OSError, ValueError):
        return []


def _dedup(paths) -> list[Path]:
    seen, out = set(), []
    for p in paths:
        try:
            k = str(p).lower()
            if k in seen or not p.is_dir():
                continue
            seen.add(k)
            out.append(p)
        except OSError:
            continue
    return out


# ───────────────────────── 业务目录：剪映 ─────────────────────────

_DRAFT_RELS = (
    "Program Files/JianyingPro Drafts",
    "Program Files (x86)/JianyingPro Drafts",
    "programs/JianyingPro Drafts",
    "JianyingPro Drafts",
)

_DRAFT_USER_REL = "Users/*/AppData/Local/JianyingPro/User Data/Projects/com.lveditor.draft"
_CACHE_USER_REL = "Users/*/AppData/Local/JianyingPro"


def _has_drafts(p: Path) -> bool:
    """这个目录里有没有真草稿（至少一个子目录带 draft_content.json）。

    为什么必须判：本机 `%LOCALAPPDATA%\\...\\com.lveditor.draft` 常年存在但**是空的**
    （剪映建过目录、草稿实际放在 D 盘），而 `D:\\Program Files\\JianyingPro Drafts`
    才是有货的那个。只判「目录存在」会把草稿全扫成 0 条，看起来像采集坏了。
    """
    try:
        for d in p.iterdir():
            if d.is_dir() and (d / "draft_content.json").is_file():
                return True
    except OSError:
        return False
    return False


def draft_roots() -> list[Path]:
    """剪映草稿根目录候选，有真草稿的排最前。

    顺序：`JY_DRAFT_DIR` 环境变量 → `%LOCALAPPDATA%` 默认位置 →
    每个真实盘符下的 `Program Files/JianyingPro Drafts` 等 →
    每个盘符下 `Users/*/AppData/...`（用户目录不在 C 盘的机器也能命中）。
    """
    out: list[Path] = []
    env = os.environ.get("JY_DRAFT_DIR")
    if env:
        out.append(Path(env).expanduser())
    local = os.environ.get("LOCALAPPDATA")
    if local:
        out.append(Path(local) / "JianyingPro/User Data/Projects/com.lveditor.draft")
    for d in drives():
        for rel in _DRAFT_RELS:
            out.append(Path(d) / rel)
        out.extend(_glob_drive(d, _DRAFT_USER_REL))

    roots = _dedup(out)
    with_drafts = [p for p in roots if _has_drafts(p)]
    return with_drafts + [p for p in roots if p not in with_drafts]


def jianying_cache_roots() -> list[Path]:
    """剪映 User Data 根（贴纸面板 / 音效缓存都在这下面）。

    `JIANYING_CACHE_ROOT` 可指向 `.../User Data` 也可指向 `.../JianyingPro`，两种都认。
    """
    out: list[Path] = []
    env = os.environ.get("JIANYING_CACHE_ROOT")
    if env:
        p = Path(env).expanduser()
        out.append(p if p.name.lower() == "jianyingpro" else p / "JianyingPro")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        out.append(Path(local) / "JianyingPro")
    for d in drives():
        out.extend(_glob_drive(d, _CACHE_USER_REL))
    return _dedup(out)


# ───────────────────────── 工具与素材 ─────────────────────────

def user_data_roots() -> list[Path]:
    """剪映 `User Data` 目录（`Cache/`、`Projects/` 都在它下面）。

    **这是团队对外统一的「剪映缓存路径」语义**：提示词/任务单让剪辑人员填的
    「剪映缓存=<路径>」一律按这条规则解释，不再让两个脚本各理解一套
    （历史上贴纸脚本要 `.../JianyingPro`、音乐脚本要 `.../User Data`，
    同一个人填同一个路径，一个能扫到一个扫不到）。

    允许的填法（都往 `User Data` 归一）：
      `...\\JianyingPro\\User Data`   ← 推荐，最明确
      `...\\JianyingPro`              ← 少写一层也行
      `...\\User Data\\Cache`         ← 直接给了 Cache 也能退回去
    """
    explicit: Path | None = None
    out: list[Path] = []
    env = os.environ.get("JIANYING_CACHE_ROOT")
    if env:
        p = Path(env).expanduser()
        if p.name.lower() == "cache":
            p = p.parent
        if p.name.lower() == "jianyingpro":
            p = p / "User Data"
        elif p.name.lower() != "user data" and (p / "User Data").is_dir():
            p = p / "User Data"
        explicit = p
    if explicit is not None:
        # **独占语义**：显式给了就只认它，不再追加本机真实目录。
        # 否则「指定一个空/错目录」永远会被本机真实缓存覆盖掉——
        # 排障和自测都会被这件事骗（54 号用例就是靠这条守住 scan 为空的）。
        # 给错了也要如实返回，让预检能报「这个路径不存在」。
        return [explicit]

    local = os.environ.get("LOCALAPPDATA")
    if local:
        out.append(Path(local) / "JianyingPro/User Data")
    for d in drives():
        for p in _glob_drive(d, _CACHE_USER_REL):
            out.append(p / "User Data")
    return _dedup(out)


def cache_kinds(root: Path) -> dict:
    """一个 `User Data` 目录里的三类素材缓存还在不在（贴纸 / 音效与音乐 / 面板库）。

    贴纸、音效、BGM 的来源各不相同，缺哪一类决定「能不能本机采集」：
      - `artistEffect/`：已下载的贴纸资源包（有它才能本地预览贴纸）
      - `music/`：音效与音乐文件（`<md5>.mp3`）
      - `ressdk_db/`：面板清单数据库（贴纸/滤镜/转场的分类与 id 都在这）
    """
    def _n(rel: str, suffix: str = "") -> int:
        base = root / rel
        try:
            if suffix:
                return sum(1 for x in base.iterdir()
                           if x.is_dir() and any(x.glob(suffix)))
            return sum(1 for x in base.iterdir())
        except OSError:
            return 0

    return {
        "root": str(root),
        "exists": root.is_dir(),
        "stickers": _n("Cache/artistEffect"),
        "sounds": _n("Cache/music"),
        "panels": _n("Cache/ressdk_db", "*.db"),
    }


_FF_RELS = (
    "work/tools/ffmpeg",
    "work/tools/ffmpeg/bin",
    "tools/ffmpeg",
    "ffmpeg/bin",
    "work/AI剪辑/_bin",
    "AI剪辑/_bin",
    "Program Files/ffmpeg/bin",
)


def ffmpeg_dirs() -> list[Path]:
    """ffmpeg 可能被解压到的目录（喂给 fflocate 做兜底，PATH 仍然最优先）。"""
    out: list[Path] = []
    for d in drives():
        for rel in _FF_RELS:
            out.append(Path(d) / rel)
    return _dedup(out)


# ─────────────────────── 剪映自带的 ffmpeg ───────────────────────
#
# 剪映 Windows 版目录里就带着 ffmpeg.exe / ffprobe.exe（11.8 实测），
# 同事机器上「装了剪映但没装 ffmpeg」是常态 —— 从这里拿，免下载 100MB。
#
# 三个坑（2026-11-21 实测）：
#   1. 是 `--enable-shared` 构建，exe 依赖同目录 avcodec-61 / avformat-61 /
#      avutil-59 / swresample-5 / swscale-8 / ffmpeg.dll（约 26MB）。
#      只拷两个 exe 会静默不出声，连 `-version` 都打不出来。
#   2. 所以「能引用就引用」，不复制。
#   3. 是精简构建：没有 libx264、没有 subtitles 滤镜。能力差异由
#      fflocate.probe() 探测，调用方按需降级。

_JY_APPS_PARENTS = (
    "JianyingPro/Apps",                  # 用户级安装（默认位置）
    "Program Files/JianyingPro/Apps",    # 全机安装
    "Program Files (x86)/JianyingPro/Apps",
    "JianyingPro",                       # 绿色版 / 直接解压
)


def _ver_key(p: Path) -> tuple:
    """`11.8.0.14778` → (11, 8, 0, 14778)。字典序会把 9.6 排到 11.8 前面。"""
    nums = re.findall(r"\d+", p.name)[:4]
    return tuple(int(x) for x in nums) if nums else (0,)


def _jy_usable(d: Path) -> bool:
    """真有 ffmpeg.exe，且共享库 dll 也齐（否则是个跑不起来的空壳）。"""
    try:
        if not (d / "ffmpeg.exe").is_file():
            return False
        return (d / "avcodec-61.dll").is_file() or bool(list(d.glob("avcodec-*.dll")))
    except OSError:
        return False


def jianying_install_dirs() -> list[Path]:
    """剪映安装目录，含可用的 ffmpeg.exe，按版本从新到旧。

    不写死盘符：`%LOCALAPPDATA%` 优先（剪映默认装这），再扫每块真实存在的盘。
    """
    cands: list[Path] = []

    for var in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        base = os.environ.get(var)
        if not base:
            continue
        try:
            for d in Path(base).glob("JianyingPro/Apps/*"):
                if d.is_dir():
                    cands.append(d)
        except (OSError, ValueError):
            pass

    for drv in drives():
        for rel in _JY_APPS_PARENTS:
            cands.extend(_glob_drive(drv, rel + "/*"))

    out, seen = [], set()
    for d in sorted(cands, key=_ver_key, reverse=True):
        try:
            k = str(d).lower()
        except (OSError, ValueError):
            continue
        if k in seen or not _jy_usable(d):
            continue
        seen.add(k)
        out.append(d)
    return out


_SAMPLE_RELS = (
    "work/样片/口播样片",
    "work/样片",
    "work/样片库",
    "样片/口播样片",
    "样片库",
)


def sample_libs() -> list[Path]:
    """样片库候选（只用于封面风格卡，找不到不阻断流程）。"""
    out: list[Path] = []
    for d in drives():
        for rel in _SAMPLE_RELS:
            out.append(Path(d) / rel)
    return _dedup(out)


_IMAGE_RELS = ("work/素材/图片素材", "work/素材/图片", "AI剪辑/AI素材库")
_VIDEO_RELS = ("work/素材/视频素材", "work/素材/视频", "AI剪辑/AI素材库")
def deps_roots() -> list[Path]:
    """离线依赖包根目录候选（`kuoleroy-deps-*`），按版本新→旧。

    2026-11-25 用户想把 models/ 与 ffmpeg/ 一起放进离线包，做到「一个包拿走就能跑」。
    所以模型与 ffmpeg 的查找链里要能看见包内目录：
    `<deps>/models/faster-whisper`、`<deps>/ffmpeg/ffmpeg.exe`。
    这里独立实现（不 import envprep，避免循环依赖），规则与 envprep 一致：
    `JY_DEPS_DIR` 优先，其次各盘 work/tools、tools、work 下的 kuoleroy-deps-*。
    """
    out: list[Path] = []
    env = os.environ.get("JY_DEPS_DIR")
    explicit: Path | None = Path(env).expanduser() if env else None
    if explicit is not None:
        out.append(explicit)
    if os.name == "nt":
        # 走 drives() 而不是写死盘符表：一来符合 PORTABLE_PATHS_V1（同事可能没 D 盘），
        # 二来自测模拟「只有 G 盘」时 monkeypatch 掉 drives() 就能完全隔离本机真实盘
        # （写死 D/E/F/C 会绕过模拟，把本机包也算进来）。
        for d in drives():
            for sub in ("work/tools", "tools", "work"):
                try:
                    for p in Path(d, sub).glob("kuoleroy-deps-*"):
                        if (p / "wheels").is_dir() or any(p.glob("*.whl")):
                            out.append(p)
                except OSError:
                    continue
    # 去重 + 版本号大的在前
    seen, uniq = set(), []
    for d in out:
        k = str(d).lower()
        if k not in seen:
            seen.add(k)
            uniq.append(d)

    def _ver(d: Path):
        m = re.search(r"v(\d+)\.(\d+)", d.name)
        try:
            mt = d.stat().st_mtime
        except OSError:
            mt = 0
        return ((int(m.group(1)), int(m.group(2))) if m else (0, 0), mt)

    uniq.sort(key=_ver, reverse=True)
    # 显式指定的那个**永远排第一**：用户/AI 传 --deps 或设 JY_DEPS_DIR 就是"就用这个"，
    # 不能被自动发现的"版本号更大"顶掉（自测 168 抓到过：指定 fakepack 却被真包反超）。
    if explicit is not None:
        for i, d in enumerate(uniq):
            if str(d).lower() == str(explicit).lower():
                uniq.insert(0, uniq.pop(i))
                break
    return uniq


_MODEL_RELS = (
    "work/models/faster-whisper",
    "models/faster-whisper",
    "AI剪辑/models/faster-whisper",
)


def image_roots() -> list[Path]:
    return _hit(_IMAGE_RELS)


def video_roots() -> list[Path]:
    return _hit(_VIDEO_RELS)


def model_dirs() -> list[Path]:
    """faster-whisper 权重目录候选。

    默认策略仍然是 `~/.cache/faster-whisper`（跟 faster-whisper 官方一致），
    这里只负责「我机器上已经下好一份在 work/models，别重复下 460MB」。

    2026-11-25：模型也被挪进离线包了，所以 `<deps>/models/faster-whisper` 排最前。
    之前 `default_model_dir()` 接了包内、这里没接，导致 doctor 还显示旧路径 —— 两处必须同源。
    """
    out: list[Path] = []
    _roots = deps_roots()
    if _roots:
        out += [_roots[0] / "models" / "faster-whisper", _roots[0] / "models"]
    out += _hit(_MODEL_RELS)
    return out


def _has_whisper_model(p: Path) -> bool:
    """目录里有没有真的权重（faster-whisper 的 download_root 布局是 models--Systran--xxx/）。"""
    try:
        return any(d.name.startswith("models--") for d in p.iterdir() if d.is_dir())
    except OSError:
        return False


def default_model_dir() -> Path:
    """ASR 权重目录：先找现成的（任何盘的 work/models、**离线包内 models/**、用户缓存），
    都没有才回 home cache。

    为什么不能直接返回 `D:/work/models`：同事没有 D 盘 → 目录不存在 →
    faster-whisper 要么在别人的盘上凭空建目录，要么每台机器白下 460MB。

    2026-11-25：用户把模型挪进离线包，所以 `<deps>/models/faster-whisper`（HF 布局）
    与 `<deps>/models`（faster-whisper download_root 布局）都进候选，优先于用户缓存。
    """
    home = Path.home() / ".cache" / "faster-whisper"
    cands = [home] + _hit(_MODEL_RELS)
    # 只认优先级最高的那个包：把所有包依次插到最前，等于让「最旧的那个包」反超
    # JY_DEPS_DIR 指定的目标（自测 166 就是这么挂的）。
    _roots = deps_roots()
    if _roots:
        cands = [_roots[0] / "models" / "faster-whisper", _roots[0] / "models"] + cands
    for c in cands:
        if _has_whisper_model(c):
            return c
    return home


def _hit(rels) -> list[Path]:
    out: list[Path] = []
    for d in drives():
        for rel in rels:
            out.append(Path(d) / rel)
    return _dedup(out)


def first_rel(*parts: str) -> Path | None:
    """按相对结构在**每个真实盘**上找，返回第一个命中的。"""
    for d in drives():
        p = Path(d) / Path(*parts)
        try:
            if p.is_dir():
                return p
        except OSError:
            continue
    return None


# ───────────────────────── 要写盘的地方 ─────────────────────────

def _drive_alive(p: Path) -> bool:
    """路径所在的盘还在吗（UNC 共享盘就检查锚点）。"""
    anchor = p.anchor
    if not anchor:
        return True
    try:
        return os.path.isdir(anchor)
    except OSError:
        return False


def writable_dir(preferred=None, fallback_rel: str = "素材") -> Path:
    """拿到一个**确实能写**的目录。

    优先用调用方给的；给了但盘不存在（同事没有 D 盘）就**不硬写**，
    退到技能包内 `assets/_local/<fallback_rel>` —— 跟着技能包走，
    换机器、换盘符都不会丢，也不会在别人的 D 盘上凭空建目录。
    """
    cands: list[Path] = []
    if preferred:
        cands.append(Path(str(preferred)).expanduser())
    cands.append(SKILL / "assets" / "_local" / fallback_rel)
    for c in cands:
        try:
            if not _drive_alive(c):
                continue
            c.mkdir(parents=True, exist_ok=True)
            if os.access(c, os.W_OK):
                return c
        except OSError:
            continue
    raise OSError(f"找不到可写目录（试过：{[str(c) for c in cands]}）")


def path_is_sane(p) -> bool:
    """这个路径在本机还活着吗——用来判断配置里存的绝对路径要不要忽略。"""
    if not p:
        return False
    try:
        q = Path(str(p)).expanduser()
    except (OSError, ValueError):
        return False
    return _drive_alive(q) and q.is_dir()


# ───────────────────────── 体检 ─────────────────────────

def explain() -> dict:
    """这台机器上每条规则解析到了什么（doctor / 排障用）。"""
    from fflocate import find  # 局部导入，避免循环

    return {
        "rule_id": "PORTABLE_PATHS_V1",
        "drives": drives(),
        "draft_roots": [str(p) for p in draft_roots()][:6],
        "jianying_cache_roots": [str(p) for p in jianying_cache_roots()][:6],
        "ffmpeg": find("ffmpeg") or "（没找到，可用 FFMPEG_PATH 指定）",
        "ffmpeg_dirs": [str(p) for p in ffmpeg_dirs()][:6],
        "sample_libs": [str(p) for p in sample_libs()][:4],
        "image_roots": [str(p) for p in image_roots()][:4],
        "video_roots": [str(p) for p in video_roots()][:4],
        "model_dirs": [str(p) for p in model_dirs()][:4],
        "skill": str(SKILL),
    }


def main(argv=None) -> int:
    import json

    ap_argv = sys.argv[1:] if argv is None else argv
    info = explain()
    if "--json" in ap_argv:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    print(f"本机盘符：{' '.join(info['drives']) or '（非 Windows）'}")
    for k, label in (("draft_roots", "剪映草稿根"), ("jianying_cache_roots", "剪映缓存根"),
                     ("ffmpeg_dirs", "ffmpeg 候选目录"), ("sample_libs", "样片库"),
                     ("image_roots", "图片素材"), ("video_roots", "视频素材"),
                     ("model_dirs", "ASR 模型目录")):
        vals = info[k]
        print(f"\n{label}：")
        if not vals:
            print("  （没有命中——同事机器上这是正常的，不是错误）")
        for v in vals:
            print(f"  ✓ {v}")
    print(f"\nffmpeg：{info['ffmpeg']}")
    print(f"技能包：{info['skill']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
