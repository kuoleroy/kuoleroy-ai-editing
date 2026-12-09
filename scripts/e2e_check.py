#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""出片后的端到端体检（E2E_CHECK_V1）。

为什么需要它
------------
单点自测（`selftest.py`）能保证「每个函数单独是对的」，但这两天真正暴露的问题
——图片密度不够、BGM 轨静默消失、标题没描边、封面尺寸不对——
**没有一个是被单点用例抓到的**，全是跑完真片看工程才发现的。

所以补一条「拿已生成的草稿，按交付标准逐项核对」的只读检查：
不改草稿、不重跑构建，几秒钟给结论。

检查项
------
1. 草稿结构：`draft_content.json` 能解析、轨道非空
2. 轨道齐全：按任务单 `expected_tracks`（或默认 8 轨）核对缺失
3. 插入点：区间无重叠、时长在规则区间、图片密度达标
4. 封面：`draft_cover.jpg` 540×720、`draft_local_cover.jpg` 180×240
5. 时间轴：草稿总时长与任务单 `final_duration` 相差 ≤ 0.5s
6. 素材引用：引用的本地文件是否还在（缺了剪映里会变红）

用法
----
    python <SKILL_DIR>/scripts/e2e_check.py --project <项目目录>
    python <SKILL_DIR>/scripts/e2e_check.py --project <项目> --json
    python <SKILL_DIR>/scripts/e2e_check.py --project <项目> --draft-name 某草稿名
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

SEC = 1_000_000          # 剪映时间单位：微秒


def load_draft_json(content: Path, project: Path | None = None):
    """读草稿 JSON：明文直读 → 加密则解密（只读，绝不改剪映那份）→ 退明文原稿。

    为什么必须自动解：用户在剪映里精修是常规流程，**一保存就把 draft_content.json 加密**
    （6.0+ 是 Base64(加密(JSON))）。不解密的话，精修后的工程在本工具链里就是黑盒 ——
    e2e、二次修改、质检全失效。实测离线包内 `decrypt/11.1.0.14287` 的 dll
    能解 11.8 保存的草稿（本机 11.8 自己的 dll 反而解不出，返回空内容）。

    返回 (draft_dict | None, note)。
    """
    draft = read_json(content, None)
    if isinstance(draft, dict):
        return draft, ""
    try:
        head = content.read_bytes()[:1]
    except OSError:
        return None, "读不到文件"
    if head in (b"{", b"["):
        return None, "JSON 格式损坏（不是加密）"
    # 看起来是密文 → 试着解密
    try:
        import tempfile
        import jy_draft_decrypt as jd
        install = jd._find_install_dir("")
        if not install or not (Path(install) / "videoeditor.dll").is_file():
            return None, "草稿被剪映加密，且本机/离线包里没有可用的解密 dll"
        dec = jd.DraftDecryptor(install)
        try:
            tmpdir = Path(tempfile.mkdtemp(prefix="e2e_plain_"))
            out = tmpdir / "draft_content.json"
            try:
                raw = dec.decrypt_file(content, out)
            except Exception:  # noqa: BLE001
                # 两条路子都要试：`decryptFile`（静态、3 个 const char*）在 11.1 上
                # 会返回 1 但不产出文件；成员版 `decrypt` 走 MsvcString 反而能解出来。
                # 命令行那边一直是这么兜的，e2e 这里漏了 → 明明能解却报「解不开」。
                raw = dec.decrypt_bytes(content.read_bytes())
            if raw:
                import json as _json
                return _json.loads(raw.decode("utf-8")), f"已用 {Path(install).name} 解密"
        finally:
            dec.close()
    except Exception as exc:  # noqa: BLE001
        _why = f"{type(exc).__name__}: {exc}"
    else:
        _why = "解密未产出内容"

    # ③ 退到「未进剪映的原工程」：构建时留的明文备份。
    # 这是用户 2026-11-25 定的口径 —— 不去动剪映保存后的加密稿，
    # 检查以我们自己的明文原稿为准。代价是看不到精修结果，报告里必须说清。
    if project is not None:
        bak = project / "输出" / "_原工程" / "draft_content.json"
        plain = read_json(bak, None)
        if isinstance(plain, dict):
            return plain, (f"剪映那份解不开（{_why[:60]}），改用构建时的明文原稿"
                           f"（{bak}）—— 注意：这不含你在剪映里的精修改动")
    return None, f"草稿被剪映加密，{_why}"


def read_json(p: Path, default=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def find_draft(project: Path, drafts_dir: str = "", name: str = "") -> Path | None:
    """找这条片子的草稿目录：显式 name > 任务单 delivery > 草稿根下最新的同名。"""
    plan = read_json(project / "输出" / "剪辑任务单.json", {}) or {}
    dlv = plan.get("delivery") or {}
    want = name or dlv.get("draft_name") or ""
    roots = []
    if drafts_dir:
        roots.append(Path(drafts_dir).expanduser())
    if dlv.get("draft_dir"):
        roots.append(Path(str(dlv["draft_dir"]).replace("//", "/")))
    if not roots:
        try:
            import pathportable as pp
            roots += pp.draft_roots()
        except Exception:  # noqa: BLE001
            pass
    hits = []
    for r in roots:
        if not r.is_dir():
            continue
        try:
            for d in r.iterdir():
                if not d.is_dir():
                    continue
                if not (d / "draft_content.json").is_file() and not (d / "draft_info.json").is_file():
                    continue
                if want and want not in d.name:
                    continue
                hits.append(d)
        except OSError:
            continue
    if not hits:
        return None
    hits.sort(key=lambda d: d.stat().st_mtime, reverse=True)
    return hits[0]


def track_names(draft: dict) -> list[str]:
    out = []
    for t in (draft.get("tracks") or []):
        nm = t.get("name") or t.get("type") or "未命名"
        out.append(str(nm))
    return out


# 同一条轨在不同片子里的叫法不一样：主视频有时叫「视频分镜」，免责有时叫「免责声明」。
# 按字面断言会误报「缺轨」（实测乙医生那条就是 视频分镜 / 免责声明）。
TRACK_ALIASES = {
    "主视频": ("主视频", "视频分镜", "视频"),
    "原声": ("原声", "原片"),
    "字幕": ("字幕",),
    "顶标题": ("顶标题", "标题"),
    "贴纸": ("贴纸",),
    "插入素材": ("插入素材", "插入"),
    "免责": ("免责",),
    "BGM": ("BGM", "背景音乐"),
}


def _track_matches(want: str, have: list[str]) -> bool:
    keys = TRACK_ALIASES.get(want, (want,))
    return any(any(k in h for h in have) for k in keys)


def check_tracks(draft: dict, plan: dict) -> dict:
    """轨道齐全性：按任务单期望，或默认核心轨（名字按别名表匹配）。"""
    have = track_names(draft)
    exp = plan.get("expected_tracks")
    if isinstance(exp, list) and exp:
        want = [str(x) for x in exp]
    else:
        want = ["主视频", "原声", "字幕", "顶标题", "贴纸", "插入素材", "免责", "BGM"]
    missing = [w for w in want if not _track_matches(w, have)]
    return {"ok": not missing, "have": have, "want": want, "missing": missing}


def check_inserts(draft: dict, plan: dict) -> dict:
    """插入素材轨：区间无重叠、时长合规、图片密度达标。"""
    texts = draft.get("materials", {}).get("texts") or []
    ins_track = None
    for t in (draft.get("tracks") or []):
        if "插入" in str(t.get("name") or "") or "素材" in str(t.get("name") or ""):
            ins_track = t
            break
    segs = []
    if ins_track:
        for s in (ins_track.get("segments") or []):
            tr = s.get("target_timerange") or {}
            st = float(tr.get("start") or 0) / SEC
            du = float(tr.get("duration") or 0) / SEC
            segs.append({"start": round(st, 3), "dur": round(du, 3)})
    segs.sort(key=lambda x: x["start"])

    overlaps = []
    for a, b in zip(segs, segs[1:]):
        if a["start"] + a["dur"] > b["start"] + 1e-6:
            overlaps.append({"at": a["start"], "end": round(a["start"] + a["dur"], 3),
                             "next": b["start"]})

    rule = read_json(SKILL / "assets" / "insert-timing-rules.json", {}) or {}
    rg = rule.get("duration_range") or {}
    lo, hi = float(rg.get("min") or 1.7), float(rg.get("max") or 2.4)
    bad_dur = [s for s in segs if not (lo - 0.05 <= s["dur"] <= hi + 0.05)]

    dens = read_json(SKILL / "assets" / "asset-density.json", {}) or {}
    per30 = float((dens.get("img_per_30s") or [5, 6])[0])
    dur_all = 0.0
    for t in (draft.get("tracks") or []):
        for s in (t.get("segments") or []):
            tr = s.get("target_timerange") or {}
            dur_all = max(dur_all, (float(tr.get("start") or 0) + float(tr.get("duration") or 0)) / SEC)
    import math
    need = int(math.ceil(dur_all / 30.0) * per30) if dur_all > 0 else 0
    gap = max(0, need - len(segs))

    return {"ok": not overlaps and not bad_dur and gap == 0,
            "count": len(segs), "segments": segs[:30],
            "overlaps": overlaps[:5], "bad_duration": bad_dur[:5],
            "duration": round(dur_all, 2), "need_images": need, "gap": gap,
            "range": [lo, hi]}


def check_cover(draft_dir: Path) -> dict:
    big, small = draft_dir / "draft_cover.jpg", draft_dir / "draft_local_cover.jpg"
    out = {"big": None, "small": None, "ok": False}
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        out["error"] = "没有 Pillow，跳过封面尺寸核对"
        out["ok"] = big.is_file()
        return out
    for key, p in (("big", big), ("small", small)):
        try:
            if p.is_file():
                with Image.open(p) as im:
                    out[key] = list(im.size)
        except OSError:
            pass
    out["ok"] = out["big"] == [540, 720] and out["small"] == [180, 240]
    return out


def check_media_refs(draft: dict) -> dict:
    """引用的本地素材还在不在（缺了剪映里会显示红色缺失）。"""
    paths = []
    mats = draft.get("materials") or {}
    for key in ("videos", "audios", "images"):
        for m in (mats.get(key) or []):
            p = m.get("path") or ""
            if p and not str(p).startswith("http"):
                paths.append(str(p))
    missing = [p for p in paths if not Path(p.replace("//", "/")).is_file()]
    return {"ok": not missing, "total": len(paths), "missing": missing[:10]}


def check_duration(draft: dict, plan: dict) -> dict:
    want = float((plan.get("delivery") or {}).get("final_duration") or 0)
    got = 0.0
    for t in (draft.get("tracks") or []):
        for s in (t.get("segments") or []):
            tr = s.get("target_timerange") or {}
            got = max(got, (float(tr.get("start") or 0) + float(tr.get("duration") or 0)) / SEC)
    if want <= 0:
        return {"ok": True, "skip": "任务单没填 final_duration", "got": round(got, 2)}
    return {"ok": abs(got - want) <= 0.5, "want": round(want, 2), "got": round(got, 2),
            "diff": round(got - want, 2)}


def main() -> int:
    ap = argparse.ArgumentParser(description="出片后的端到端体检（只读，不改草稿）")
    ap.add_argument("--project", required=True)
    ap.add_argument("--drafts-dir", default="", help="剪映草稿根目录；缺省从任务单/本机找")
    ap.add_argument("--draft-name", default="", help="草稿名关键字（同名多份时用）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    project = Path(args.project).expanduser().resolve()
    plan = read_json(project / "输出" / "剪辑任务单.json", {}) or {}
    draft_dir = find_draft(project, args.drafts_dir, args.draft_name)
    if draft_dir is None:
        payload = {"ok": False, "error": "找不到草稿目录（先构建，或用 --drafts-dir/--draft-name 指定）"}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 2

    content = draft_dir / "draft_content.json"
    if not content.is_file():
        content = draft_dir / "draft_info.json"
    draft, _note = load_draft_json(content, project)
    if not isinstance(draft, dict):
        # 区分「文件坏了」和「被剪映加密了」：后者是最常见情况，且要说清怎么办。
        # 剪映 6.0+ 把 draft_content.json 存成 Base64(加密(JSON))；11.8 又改了调用方式，
        # 现有解密方案（复用 videoeditor.dll，社区验证到 10.6.5 / 11.1）解不开。
        head = b""
        try:
            head = content.read_bytes()[:8]
        except OSError:
            pass
        if head[:1] in (b"{", b"["):
            err = f"草稿 JSON 格式损坏：{content}"
        else:
            err = ("草稿被剪映加密（6.0+ 的 Base64(加密(JSON))），本机解密不支持当前剪映版本。\n"
                   "  影响：所有读 draft_content.json 的检查（本脚本、diagnose_drag、qc_delivery）都读不到内容。\n"
                   "  办法：① 检查**刚构建出来的明文草稿**（构建后不要用剪映打开再保存，一保存就加密）；\n"
                   "        ② 或装一个 10.6.5 版剪映与现版共存，用 jy_draft_decrypt.py --install-dir 指过去解密。")
        print(json.dumps({"ok": False, "error": err, "draft": str(draft_dir),
                          "encrypted": head[:1] not in (b"{", b"[")},
                         ensure_ascii=False, indent=2))
        return 2

    report = {
        "draft": str(draft_dir),
        "note": _note,
        "tracks": check_tracks(draft, plan),
        "inserts": check_inserts(draft, plan),
        "cover": check_cover(draft_dir),
        "media": check_media_refs(draft),
        "duration": check_duration(draft, plan),
    }
    fails = [k for k, v in report.items()
             if isinstance(v, dict) and v.get("ok") is False]
    report["ok"] = not fails
    report["failed"] = fails

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"端到端体检  {draft_dir.name}")
        if _note:
            print(f"  数据来源  {_note}")
        t = report["tracks"]
        print(f"  轨道      {'OK' if t['ok'] else '缺 ' + '、'.join(t['missing'])}"
              f"（{len(t['have'])} 条：{'、'.join(t['have'][:8])}）")
        i = report["inserts"]
        print(f"  插入点    {'OK' if i['ok'] else '有问题'}"
              f"（{i['count']} 个 / 需 {i['need_images']} 个，缺 {i['gap']}）")
        if i["overlaps"]:
            print(f"    重叠 {len(i['overlaps'])} 处：{i['overlaps'][:2]}")
        if i["bad_duration"]:
            print(f"    时长越界 {len(i['bad_duration'])} 个（规则 {i['range']}）：{i['bad_duration'][:2]}")
        c = report["cover"]
        print(f"  封面      {'OK' if c['ok'] else '尺寸不对'}：大 {c['big']} / 小 {c['small']}")
        m = report["media"]
        if m["ok"]:
            print(f"  素材引用  OK（共 {m['total']} 个引用）")
        else:
            print(f"  素材引用  缺 {len(m['missing'])} 个（共 {m['total']} 个引用）")
        if m["missing"]:
            for p in m["missing"][:3]:
                print(f"    缺：{p}")
        d = report["duration"]
        print(f"  总时长    {'OK' if d['ok'] else '不一致'}"
              + (f"：{d.get('got')}s（任务单 {d.get('want')}s）" if "want" in d else f"：{d.get('got')}s"))
        print(f"\n结论：{'✅ 通过' if report['ok'] else '❌ ' + '、'.join(fails)}")
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
