#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""环境自检（DOCTOR_V1）—— 同事装完技能，第一次用之前跑一遍，缺什么这里说清楚。

为什么需要它
------------
技能是让同事在 WorkBuddy 里"上传 ZIP 就完事"，不该让他们开命令行装包。
但 WorkBuddy 的 Python 环境里不一定有 jieba / Pillow / pyJianYingDraft，
ffmpeg 也不一定在 PATH 里。这些缺了不会立刻报错，而是跑到某一步才炸
（比如出工程才提示没有 pyJianYingDraft），同事根本不知道该怎么办。

所以这个脚本只做一件事：把缺的东西列出来，并给出**可以直接复制的安装命令**。
AI 读这个 JSON，就能自己把依赖装上，同事一句"帮我装好"即可。

用法
----
  python scripts/doctor.py            # 人读清单 + JSON
  python scripts/doctor.py --json     # 只输出 JSON（AI 读这个）
  python scripts/doctor.py --install  # 直接按清单装（需联网）

退出码：0=环境齐全；2=有缺项（详见 fix）。
"""
import argparse
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent

# 包名 → (import 名, 缺了影响哪一步, 是否必需, 是否纳入 --install 自动装)
#
# jieba 是**必需**依赖（v2.103 起）：
# ① 字幕断句只在 jieba 词边界上切，没有它只能按词表打分，词表外的词必被切开；
# ② 关键词异色的「术语档」靠它从全片抽词表外的病名（胰岛素抵抗/糖化/空腹）。
#
# v2.34 曾把它从自动装里摘掉，因为装上后整条片卡在 `no_word_split`。
# 根因已修：那一档误判来自 jieba 的 HMM 把 ASR 错字（「阻肝主」）和偶然相邻字
# （「不困/没睡/困得」）现拼成词，而 `get_FREQ()` 查不到 —— 现在只有**词典里有的词**
# 被切断才算硬错误，HMM 现拼的降级为提示（build_subtitles.find_word_splits 返回二元组）。
PACKAGES = [
    ("jieba", "jieba", "字幕断句按词边界切 + 关键词认词表外术语（必需）", True, True),
    ("Pillow", "PIL", "封面出图", False, True),
    ("pyJianYingDraft", "pyJianYingDraft", "生成剪映工程（出片核心）", True, True),
    # v2.107 起必需：插入点锚在真实语音的词边界上，词级时间戳只能 ASR 产出
    # （有 --words 时可跳过，见 run_pipeline / envprep 的 need_asr）
    ("faster-whisper", "faster_whisper", "自动 ASR 转写（没有词级时间戳时必需）", True, True),
]


def check_python() -> dict:
    v = sys.version_info
    return {"path": sys.executable, "version": f"{v.major}.{v.minor}.{v.micro}",
            "ok": (v.major, v.minor) >= (3, 9)}


def check_packages() -> list:
    out = []
    for pip_name, import_name, why, required, auto in PACKAGES:
        try:
            ok = importlib.util.find_spec(import_name) is not None
        except (ImportError, ValueError):
            ok = False
        out.append({
            "name": pip_name, "import_name": import_name, "ok": ok,
            "required": required, "auto_install": auto, "why": why,
            "install": f'"{sys.executable}" -m pip install --upgrade "{pip_name}"',
        })
    return out


def find_ffmpeg(kind: str) -> str:
    """兼容旧调用：实际查找已统一到 `fflocate.find`（FFLOCATE_V1）。

    原来 doctor 自己有一套四级查找，但跑流程的脚本用 `shutil.which`——
    于是 doctor 说「✅ 可以开工」，真跑起来第一步就报 `ffprobe 读不到原片时长`。
    两边必须用同一份逻辑，否则自检就是在骗人。
    """
    import fflocate
    return fflocate.find(kind)


def check_media() -> dict:
    ff = find_ffmpeg("ffmpeg")
    fp = find_ffmpeg("ffprobe")
    origin = ""
    if ff:
        # 用的是剪映自带那份时标一下：它是精简版（无 libx264），
        # 排障时这个信息很关键，不然「转码参数为什么不是 crf」说不清。
        # 不提字幕滤镜——工程交付模式不烧字幕，缺它不算缺口。
        try:
            import fflocate
            caps = fflocate.probe(ff)
            if caps.get("source") == "jianying":
                origin = "剪映自带"
                if not caps.get("libx264"):
                    origin += "·无libx264"
        except Exception:  # noqa: BLE001
            pass
    return {
        "ffmpeg": {"ok": bool(ff), "path": ff, "origin": origin},
        "ffprobe": {"ok": bool(fp), "path": fp},
    }


def check_jianying() -> dict:
    """剪映草稿根目录：可能有多个候选，取**草稿数最多**的那个。

    为什么不能"找到第一个就用"：剪映默认位置在 AppData，但员工常把草稿改到 D 盘。
    实测本机两处并存——AppData 3 个、D 盘 38 个，真实的在 D 盘。
    只认第一个会把工程出到剪映看不到的地方，员工打开剪映一片空白。
    """
    import pathportable as pp

    # 盘符不写死：每个真实存在的盘 + 用户目录不在 C 盘的机器都要覆盖（PORTABLE_PATHS_V1）
    cands = pp.draft_roots()
    found = []
    for c in cands:
        try:
            if c.is_dir():
                n = sum(1 for x in c.iterdir() if x.is_dir())
                found.append({"path": str(c), "drafts": n})
        except OSError:
            continue
    if not found:
        return {"ok": False, "path": "", "cands": [str(x) for x in cands[:3]]}
    best = max(found, key=lambda x: x["drafts"])
    return {"ok": True, "path": best["path"], "drafts": best["drafts"],
            "candidates": found,
            "note": "多个候选时取草稿最多的（那才是剪映实际在用的）"}


def check_paths() -> dict:
    """换机体检：这台机器上「按相对结构找目录」都解析到了什么（PORTABLE_PATHS_V1）。

    同事机器盘符不同（没有 D 盘、用 G 盘）时，这里能一眼看出哪条没命中，
    而不是等跑到一半才报「找不到草稿 / 找不到 ffmpeg」。
    """
    import pathportable as pp
    info = pp.explain()
    info.pop("skill", None)
    info.pop("rule_id", None)
    return info


def check_expect(items: list) -> list:
    """校验「同事填的路径」是否真的对。

    2026-11-25 用户：「主要同事的电脑环境很乱，规定好会比较好」。
    环境乱的时候**不能靠自动发现**——多版本剪映、多个草稿目录、多个素材盘，
    猜错就会拿别人的素材剪这一批。所以路径全部显式填，这里逐个验：

    - 不存在 → block（不是 warn）：继续跑只会拿错素材，越晚发现代价越大
    - 类型不对（该给目录给了文件）→ block
    - 全对 → 这一行才绿

    用法：`--expect "名字=路径"`，可给多次。
    """
    out = []
    for raw in items or []:
        if "=" not in raw:
            out.append({"name": raw, "ok": False, "path": "",
                        "detail": "格式应为 名字=路径"})
            continue
        name, path_s = raw.split("=", 1)
        name, path_s = name.strip(), path_s.strip().strip('"')
        if not path_s:
            out.append({"name": name, "ok": False, "path": "",
                        "detail": "没填路径"})
            continue
        p = Path(path_s).expanduser()
        ok = p.exists()
        detail = ""
        if not ok:
            detail = "路径不存在"
        else:
            # 先认「工程/目录」这类明确要目录的（否则"参考样片**工程**"里的"样片"
            # 会让它被当成文件，填个 mp4 也判绿）；再认「样片/成片/mp4」是要文件。
            if any(k in name for k in ("工程", "目录", "文件夹", "素材库")):
                wants_file = False
            elif any(k in name for k in ("样片", "成片", "mp4")):
                wants_file = True
            else:
                wants_file = False
            if not wants_file and p.is_file():
                ok, detail = False, "应为目录，但填的是文件"
            elif wants_file and p.is_dir():
                ok, detail = False, "应为文件，但填的是目录"
        out.append({"name": name, "ok": ok, "path": str(p), "detail": detail})
    return out


def check_files() -> list:
    must = ["scripts/run_pipeline.py", "scripts/build_insert_draft.py",
            "scripts/preflight.py", "scripts/selftest.py", "scripts/batch_run.py"]
    return [{"file": m, "ok": (SKILL / m).is_file()} for m in must]


def main() -> int:
    ap = argparse.ArgumentParser(description="AI剪辑 环境自检（DOCTOR_V1）")
    ap.add_argument("--json", action="store_true", help="只输出 JSON（给 AI 读）")
    ap.add_argument("--install", action="store_true", help="按清单自动安装缺的 Python 包")
    ap.add_argument("--expect", action="append", default=[], metavar="名字=路径",
                    help="校验同事填的路径（可多次）。不存在或类型不对直接判 block，"
                         "因为环境乱时靠猜会拿错别人的素材")
    ap.add_argument("--deps", default="",
                    help="离线依赖包根目录（等价于 JY_DEPS_DIR；显式传比设环境变量可靠）")
    args = ap.parse_args()
    if getattr(args, "deps", ""):
        os.environ["JY_DEPS_DIR"] = str(Path(args.deps).expanduser())

    py = check_python()
    pkgs = check_packages()
    media = check_media()
    jy = check_jianying()
    files = check_files()
    expect = check_expect(getattr(args, "expect", []))

    fix = [p["install"] for p in pkgs if not p["ok"] and p.get("auto_install")]
    manual = [p for p in pkgs if not p["ok"] and not p.get("auto_install")]
    warns = []
    if not media["ffmpeg"]["ok"]:
        fix.append("下载 ffmpeg 并解压，设环境变量 FFMPEG_PATH=<ffmpeg所在目录>")
        warns.append("缺 ffmpeg：读时长/抽帧/出工程都做不了，必须补")
    if not media["ffprobe"]["ok"]:
        warns.append("缺 ffprobe：读不到素材时长，插入点算不准")
    if not jy["ok"]:
        warns.append("没找到剪映草稿目录：出工程前请先打开一次剪映，或手动指定 --drafts-dir")
    elif jy.get("path"):
        # 草稿目录在网络盘/映射盘上：剪映对这个支持很差（文件锁、SMB 延迟、断线），
        # 典型症状是「保存到一半 / 素材变红 / 工程打不开」。不 block，但要明确提示挪本地。
        try:
            import pathportable as _pp
            if _pp.is_network_path(jy["path"]):
                warns.append(
                    f"⚠ 剪映草稿目录在网络盘/映射盘上（{jy['path']}）："
                    "剪映对网络盘支持很差，容易保存失败、素材变红。"
                    "建议把草稿目录和项目都**拷到本地盘**再跑（这也是团队当前做法）")
        except Exception:  # noqa: BLE001
            pass
    if not py["ok"]:
        warns.append(f"Python {py['version']} 低于 3.9，请升级")

    required_missing = [p["name"] for p in pkgs if p["required"] and not p["ok"]]
    bad_files = [f["file"] for f in files if not f["ok"]]
    # 同事填的路径只做**提醒**，不阻断（2026-11-25 用户：「不用强制校验咯」）。
    # 环境乱时提前看一眼有价值，但硬失败会卡住整批 —— 路径对不对交给 AI 现场判断。
    bad_expect = [e for e in expect if not e["ok"]]
    for e in bad_expect:
        warns.append(f"路径「{e['name']}」可能有问题：{e['detail']}（{e['path'] or '未填'}）")
    ok = (py["ok"] and not required_missing and media["ffmpeg"]["ok"]
          and not bad_files)

    result = {
        "ok": ok, "manual_optional": [p["name"] for p in manual],
        "python": py,
        "packages": pkgs,
        "media": media,
        "jianying": jy,
        "paths": check_paths(),
        "files": files,
        "expect": expect,
        "bad_expect": bad_expect,
        "fix": fix,
        "warnings": warns,
        "required_missing": required_missing,
        "missing_files": bad_files,
    }

    if args.install and fix:
        import subprocess
        # ① 先找离线包：团队机器上通常有一份 kuoleroy-deps-*（含 faster-whisper 全套 + 模型），
        # 以前这里只走在线镜像，等于白白重下 200MB —— 离线机上更是直接装不上。
        try:
            import envprep as _ep
            _wh = _ep.wheelhouse()
        except Exception:  # noqa: BLE001
            _wh = None
        if _wh is not None:
            print(f"  · 发现离线依赖包：{_wh.parent}（优先离线安装）")
        mirrors = [None, "https://mirrors.cloud.tencent.com/pypi/simple",
                   "https://mirrors.aliyun.com/pypi/simple"]
        done = []
        for p in pkgs:
            if p["ok"] or not p.get("auto_install"):
                continue
            last = None
            used = ""
            # ① 离线包优先
            if _wh is not None:
                r0 = subprocess.run(
                    [sys.executable, "-m", "pip", "install", "--no-cache-dir",
                     "--no-index", "--find-links", str(_wh), "--upgrade", p["name"]],
                    capture_output=True, text=True, encoding="utf-8", errors="replace")
                if r0.returncode == 0:
                    done.append({"name": p["name"], "rc": 0, "via": f"离线包 {_wh.name}",
                                 "tail": ((r0.stdout or "")[-200:])})
                    continue
                last, used = r0, "离线包（未命中，转在线）"
            for m in mirrors:
                cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir",
                       "--upgrade", p["name"]]
                if m:
                    cmd += ["-i", m]
                r = subprocess.run(cmd, capture_output=True, text=True,
                                   encoding="utf-8", errors="replace")
                last = r
                used = m or "默认源"
                if r.returncode == 0:
                    break
            done.append({"name": p["name"], "rc": last.returncode if last else 1,
                         "via": used,
                         "tail": ((last.stdout or last.stderr or "")[-200:]
                                  if last else "未执行")})
        result["installed"] = done
        # 装完重查；人读分支也要用新值，否则装成功了还显示「缺」
        result["packages"] = check_packages()
        pkgs = result["packages"]
        fix = [p["install"] for p in pkgs if not p["ok"] and p.get("auto_install")]
        manual = [p for p in pkgs if not p["ok"] and not p.get("auto_install")]
        result["fix"] = fix
        result["ok"] = check_python()["ok"] and all(
            p["ok"] for p in result["packages"] if p["required"]) and media["ffmpeg"]["ok"]

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("=" * 56)
        print(f" AI剪辑 环境自检   结论：{'✅ 可以开工' if ok else '⚠️ 有缺项'}")
        print("=" * 56)
        print(f" Python  {py['version']}  {py['path']}")
        for p in pkgs:
            mark = "OK " if p["ok"] else ("缺  " if p["required"] else "缺(可选)")
            print(f" {mark} {p['name']:<18} {p['why']}")
        _fo = f"（{media['ffmpeg']['origin']}）" if media["ffmpeg"].get("origin") else ""
        print(f" {'OK ' if media['ffmpeg']['ok'] else '缺  '} ffmpeg             {media['ffmpeg']['path'] or '不在 PATH'}{_fo}")
        print(f" {'OK ' if media['ffprobe']['ok'] else '缺  '} ffprobe            {media['ffprobe']['path'] or '不在 PATH'}")
        print(f" {'OK ' if jy['ok'] else '缺  '} 剪映草稿目录       {jy['path'] or '未找到'}")
        pth = result["paths"]
        print(f" 本机盘符           {' '.join(pth['drives']) or '（非 Windows）'}")
        print(f" ASR 模型目录       {(pth['model_dirs'] or ['（未找到，首次运行会自动下载）'])[0]}")
        # 同事显式填的路径：逐个验，错一个就红（环境乱时不能靠猜）
        for e in result.get("expect") or []:
            mark = " OK " if e["ok"] else " ✗  "
            tail = "" if e["ok"] else f"  ← {e['detail']}"
            print(f"{mark}{e['name']:<16} {e['path'] or '（未填）'}{tail}")
        # 共享索引状态：曲库/贴纸/音效放离线包里供多机复用，这里让人一眼看到有没有生效
        try:
            import index_store as _ix
            _st = _ix.status()
            if _st.get("dir"):
                _names = _st.get("files") or []
                _w = "可写" if _st.get("writable") else "只读"
                _src = _st.get("sources") or 0
                _src_txt = f"，{_src} 台机器的快照" if _src else ""
                print(f" 共享索引           {_st['dir']}（{_w}，{len(_names)} 个："
                      f"{'、'.join(x.replace('.json', '') for x in _names[:4]) or '空'}{_src_txt}）")
            else:
                print(" 共享索引           （未启用：离线包里还没有 jianying-index/ 目录）")
        except Exception:  # noqa: BLE001
            pass
        if manual:
            print("\n 可选（不装也能跑，按需手装）：")
            for p in manual:
                print(f"   {p['name']}：{p['why']}")
        if fix:
            print("\n 要补的东西（可直接复制执行）：")
            for f in fix:
                print(f"   {f}")
        if warns:
            print("\n 提醒：")
            for w in warns:
                print(f"   - {w}")
        print("\n JSON 详情：python scripts/doctor.py --json")
        print(" 自动装 Python 包：python scripts/doctor.py --install")

    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
