#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""打一个「离线依赖包」（MAKE_OFFLINE_DEPS_V1）—— 给网络受限 / 内网机器用。

同事机器装不上 pip 包、或下不动 464MB 模型时，把这包拷过去，技能会自动优先用它：

    deps/
      wheels/*.whl        必需包及其全部依赖（已编译成 wheel，不再需要构建环境）
      models/small/*      ASR 权重（4 个实体文件，不是 HF 的 blobs 硬链接结构）
      README.txt          给同事和 AI 看的用法
      清单.json            版本、大小、目标 Python 版本

技能侧读取顺序（envprep）：
    1. 环境变量 `JY_DEPS_DIR` 指的目录（可放 U 盘 / 共享盘，不必塞进技能包）
    2. 技能包自身的 `deps/`
    两者都没有才联网。

为什么 models 存扁平 4 文件而不是整份 HF 缓存：
    本机 HF 缓存里 `blobs/` 和 `models--*/snapshots/` 是硬链接，du 看着 464MB，
    用 zip 打出来会展开成 924MB。实测「只有 snapshots 的 4 个实体文件、没有 blobs」
    时 faster-whisper 照样能离线加载（2.1s），所以按 4 文件存，省一半。

为什么 jieba 要单独 `pip wheel` 一次：
    jieba 只发 sdist，离线 `pip install --no-index` 会去下载 setuptools 构建，
    断了网就死在 "Could not find a version that satisfies the requirement setuptools"。
    先本地编成 wheel 放进去，离线安装就全是 wheel，零构建。

用法：
    python <SKILL_DIR>/scripts/make_offline_deps.py                 # wheels + small 模型
    python <SKILL_DIR>/scripts/make_offline_deps.py --no-model      # 只打 wheels（约 115MB）
    python <SKILL_DIR>/scripts/make_offline_deps.py --zip           # 顺手打成 zip 发同事
    python <SKILL_DIR>/scripts/make_offline_deps.py --out E:/deps   # 直接写 U 盘
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SKILL = Path(__file__).resolve().parent.parent
SCRIPTS = SKILL / "scripts"
RULE_ID = "MAKE_OFFLINE_DEPS_V1"
REQUIRED = ["faster-whisper", "jieba", "pyJianYingDraft", "Pillow"]
# 可选但推荐：有它贴纸避让人脸更准（没装会退回纯 Pillow 肤色判断，偏保守）。
# 用 headless 版：省 GUI 依赖，FaceDetectorYN 照样在（约 58MB，其中 numpy 已被 faster-whisper 带来）
OPTIONAL = ["opencv-python-headless"]
MIRRORS = ("https://mirrors.cloud.tencent.com/pypi/simple",
           "https://mirrors.aliyun.com/pypi/simple",
           "")


def log(msg: str) -> None:
    print(f"[离线包] {msg}", file=sys.stderr, flush=True)


def asr_cfg() -> dict:
    try:
        return json.loads((SKILL / "assets" / "asr-config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def default_model_dir() -> Path:
    sys.path.insert(0, str(SCRIPTS))
    import pathportable as pp
    return pp.default_model_dir()


def pip(args: list, timeout: int = 3600) -> tuple:
    """跑 pip，镜像按顺序回退。返回 (成功, 说明)。"""
    for idx in MIRRORS:
        cmd = [sys.executable, "-m", "pip", *args, "--disable-pip-version-check"]
        if idx:
            cmd += ["-i", idx, "--trusted-host", idx.split("/")[2]]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                               encoding="utf-8", errors="replace")
            if r.returncode == 0:
                return True, (r.stdout or "")[-400:]
            last = (r.stderr or r.stdout or "")[-300:]
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
    return False, last


def build_wheels(out: Path, with_optional: bool = True) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    pkgs = list(REQUIRED) + (list(OPTIONAL) if with_optional else [])
    log(f"下载 wheel 到 {out}（约 150MB，首次几分钟）…")
    ok, detail = pip(["wheel", *pkgs, "-w", str(out)])
    if not ok:
        return {"ok": False, "error": f"pip wheel 失败：{detail}"}
    # pip wheel 对只有 sdist 的包会留下 tar.gz；离线装它需要联网拿 setuptools，
    # 所以统一删掉 —— 能被 pip wheel 编出来的包，wheel 已经在目录里了
    dropped = []
    for f in list(out.glob("*.tar.gz")) + list(out.glob("*.zip")):
        dropped.append(f.name)
        f.unlink()
    whls = sorted(p.name for p in out.glob("*.whl"))
    return {"ok": bool(whls), "wheels": len(whls), "dropped_sdist": dropped,
            "optional": bool(with_optional),
            "size_mb": round(sum(p.stat().st_size for p in out.glob("*.whl")) / 1048576, 1)}


def verify_offline(wheels: Path, with_optional: bool = True) -> dict:
    """`--dry-run` 解析一遍依赖闭包：缺哪个包，这里就会报出来（不真装）。"""
    cmd = [sys.executable, "-m", "pip", "install", "--no-index",
           "--find-links", str(wheels), "--dry-run", "--ignore-installed",
           "--disable-pip-version-check",
           *(REQUIRED + (OPTIONAL if with_optional else []))]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                           encoding="utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    tail = (r.stdout or r.stderr or "")[-400:]
    if r.returncode == 0:
        return {"ok": True, "would_install": tail.count("Would install") and
                len([x for x in tail.split() if x and not x.startswith("-")]) or None}
    return {"ok": False, "error": tail}


def copy_model(out_models: Path, model_names: list) -> dict:
    """把本机已下好的模型按「4 个实体文件」拷出来。"""
    src_root = default_model_dir()
    got, missing = [], []
    for name in model_names:
        repo = f"models--Systran--faster-whisper-{name}"
        snaps = src_root / repo / "snapshots"
        snap = None
        if snaps.is_dir():
            cands = sorted(p for p in snaps.iterdir() if (p / "model.bin").exists())
            snap = cands[0] if cands else None
        if not snap:
            missing.append(name)
            continue
        dst = out_models / name
        dst.mkdir(parents=True, exist_ok=True)
        n = 0
        for f in snap.iterdir():
            if not f.is_file():          # snapshots 里是符号链接，copyfile 会跟随成实体
                continue
            shutil.copyfile(f, dst / f.name)
            n += 1
        size_mb = round(sum(p.stat().st_size for p in dst.glob("*") if p.is_file()) / 1048576, 1)
        got.append({"model": name, "files": n, "size_mb": size_mb,
                    "snapshot": snap.name})
        log(f"模型 {name}：{n} 个文件 / {size_mb}MB")
    return {"ok": bool(got), "models": got, "missing": missing}


def copy_decrypt(out: Path, src: Path) -> dict:
    """把「剪映解密 dll」闭包一起拷进去（读手动剪的加密工程才用得到）。

    为什么不塞进技能包本身：`videoeditor.dll` 是剪映的版权文件，技能包是随包分发物。
    离线包是**内部一次性拷贝**，可控；技能包里只留 `工具/剪映解密dll说明.md`。

    目录结构原样保留（`<版本号>/videoeditor.dll` + 同目录几十个 Qt/算法库），
    因为这份 dll 是 `--enable-shared` 构建，只拷 dll 一个文件会加载失败。
    """
    if not src or not src.is_dir():
        return {"ok": False, "why": f"源目录不存在：{src}"}
    dst = out / "decrypt"
    n, total = 0, 0
    for p in src.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(src)
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, dst / rel)
        n += 1
        total += p.stat().st_size
    ver = ""
    subs = [d.name for d in dst.iterdir() if d.is_dir()]
    if subs:
        ver = sorted(subs)[-1]
    return {"ok": bool(n), "files": n, "size_mb": round(total / 1048576, 1), "version": ver}


def write_readme(out: Path, models: list) -> None:
    txt = f"""离线依赖包（{RULE_ID}）
============================

里面是什么
----------
  wheels/        必需 Python 包及其全部依赖（全是 .whl，不需要编译器、不需要联网）
  models/{models[0] if models else 'small'}/   ASR 权重（4 个文件；只有这一个模型时约 464MB）
  清单.json       版本与大小

怎么用（两种，任选）
--------------------
A. 交给 AI（最省事）
   把这个目录的**绝对路径**告诉 AI，例如：
     「离线依赖包在 E:\\kuoleroy-deps，先装它再跑」
   技能会读环境变量 JY_DEPS_DIR 或技能包内 deps/，优先离线安装，装不上才联网。

B. 自己双击（不用开 AI）
   先设环境变量（本窗口有效）：
     set JY_DEPS_DIR={out}
   再双击技能目录里的 装依赖.cmd（需要 ASR 就双击 install_asr.cmd）。
   两个 .cmd 都会先试离线包。

放在哪
------
- 塞进技能包：放到 <技能目录>\\deps\\，最省事，但技能包会大 500MB+；
- 放 U 盘 / 共享盘：设 JY_DEPS_DIR 指过去，技能包保持 1.9MB，多台机器共用一份。

注意
----
- wheel 是**针对打包机的 Python 版本和 64 位 Windows**编的。同事的 Python 大版本要一致
  （同为 3.13 最稳）。版本不符时 pip 会直接报「no matching distribution」，
  不会装坏东西；这时让 AI 联网装，或换对应版本的离线包。
- 模型只需 4 个实体文件；不要自行替换成整个 HF 缓存目录（那是硬链接，zip 会翻倍）。
"""
    (out / "README.txt").write_text(txt, encoding="utf-8")


def make_zip(src: Path, name: str) -> Path:
    """打 zip：wheel 压缩、model.bin 直接存（已量化，再压几乎没收益还慢）。"""
    zip_path = SKILL / "dist" / f"{name}.zip"
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    log(f"打包 {zip_path.name}（约 500MB，需要一两分钟）…")
    with zipfile.ZipFile(zip_path, "w") as zf:
        for p in sorted(src.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(src)
            comp = (zipfile.ZIP_STORED if p.suffix == ".bin"
                    else zipfile.ZIP_DEFLATED)
            zf.write(p, f"{name}/{rel.as_posix()}", compress_type=comp)
    return zip_path


def main() -> int:
    ap = argparse.ArgumentParser(description="打离线依赖包（wheels + ASR 权重）")
    ap.add_argument("--out", default=str(SKILL / "deps"), help="输出目录（可指 U 盘）")
    ap.add_argument("--no-model", action="store_true", help="只打 wheels，不带 ASR 权重")
    ap.add_argument("--models", default="", help="要带的模型，逗号分隔；默认取 asr-config 的默认模型")
    ap.add_argument("--zip", action="store_true", help="额外打成 zip（放 dist/）")
    ap.add_argument("--skip-download", action="store_true", help="复用已有 wheels/，只补模型与清单")
    ap.add_argument("--decrypt-src", default="",
                    help="剪映解密 dll 目录（如 D:/work/tools/剪映草稿解密工具），给了就一起打进 decrypt/")
    ap.add_argument("--no-decrypt", action="store_true", help="不带解密 dll")
    ap.add_argument("--no-opencv", action="store_true",
                    help="不带 opencv（省约 38MB；没有它贴纸避让人脸会偏保守）")
    args = ap.parse_args()

    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    ver = ""
    try:
        head = (SKILL / "SKILL.md").read_text(encoding="utf-8", errors="replace")[:4000]
        import re
        m = re.search(r"公司通用工作流（(v[\d.]+)）", head)
        ver = m.group(1) if m else ""
    except OSError:
        pass

    wheels_dir = out / "wheels"
    if args.skip_download and any(wheels_dir.glob("*.whl")):
        w = {"ok": True, "wheels": len(list(wheels_dir.glob("*.whl"))),
             "size_mb": round(sum(p.stat().st_size for p in wheels_dir.glob("*.whl")) / 1048576, 1),
             "dropped_sdist": []}
    else:
        w = build_wheels(wheels_dir, with_optional=not args.no_opencv)
    if not w.get("ok"):
        print(json.dumps({"ok": False, "stage": "wheels", **w}, ensure_ascii=False, indent=2))
        return 1
    log(f"wheel：{w['wheels']} 个 / {w['size_mb']}MB"
        + (f"（删掉 {len(w['dropped_sdist'])} 个 sdist：{', '.join(w['dropped_sdist'][:3])}）"
           if w.get("dropped_sdist") else ""))
    v = verify_offline(wheels_dir, with_optional=not args.no_opencv)
    log("依赖闭包自检：" + ("通过" if v.get("ok") else f"不通过 —— {v.get('error','')[:160]}"))
    if not v.get("ok"):
        print(json.dumps({"ok": False, "stage": "verify", **v}, ensure_ascii=False, indent=2))
        return 1

    models = []
    m_res = {"ok": True, "models": [], "missing": []}
    if not args.no_model:
        names = [s.strip() for s in (args.models or "").split(",") if s.strip()]
        if not names:
            names = [asr_cfg().get("model_default") or "small"]
        m_res = copy_model(out / "models", names)
        models = [m["model"] for m in m_res["models"]]
        if m_res["missing"]:
            log(f"本机没有这些模型，未拷：{', '.join(m_res['missing'])}"
                f"（先在联网机器上跑一次自动转写，或 setup_asr.py --download）")

    dec = {"ok": True}
    if not args.no_decrypt and args.decrypt_src:
        dec = copy_decrypt(out, Path(args.decrypt_src).expanduser())
        if dec.get("ok"):
            log(f"解密 dll：{dec['files']} 个文件 / {dec['size_mb']}MB（{dec.get('version')}）")
        else:
            log(f"解密 dll 没拷成：{dec.get('why')}")

    write_readme(out, models)
    total_mb = round(sum(p.stat().st_size for p in out.rglob("*") if p.is_file()) / 1048576, 1)
    manifest = {
        "rule_id": RULE_ID, "skill_version": ver,
        "created": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "platform": sys.platform,
        "wheels": {"count": w["wheels"], "size_mb": w["size_mb"]},
        "verify": v.get("ok"),
        "models": m_res["models"], "models_missing": m_res["missing"],
        "decrypt": (dec if dec.get("ok") and dec.get("files") else None),
        "total_mb": total_mb,
        "how": "设 JY_DEPS_DIR 指向本目录，或把它放到 <技能目录>/deps；envprep 会优先离线装",
    }
    (out / "清单.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                   encoding="utf-8")

    z = ""
    if args.zip:
        # 文件名带上 Python 版本：同事装上发现不匹配时，一眼能看出是「包和解释器版本不一致」
        z = str(make_zip(out, f"kuoleroy-deps-{ver or 'v0'}-py"
                              f"{sys.version_info.major}{sys.version_info.minor}"))

    print(json.dumps({"ok": True, "out": str(out), "total_mb": total_mb,
                      "wheels": w["wheels"], "models": models,
                      "zip": z, "zip_mb": (round(Path(z).stat().st_size / 1048576, 1) if z else 0),
                      "decrypt_mb": (dec.get("size_mb", 0) if dec.get("ok") else 0)},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
