#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""精修后的增量修改（PATCH_DRAFT_V1）。

解决的问题
----------
只有「构建 → 精修 → 重建」一条路时，精修永远白做：
改个 BGM 就要重建，标题字号、贴纸位置、删掉的句子全丢。

本脚本只动**指定的那一轨**，其他轨字节级不动，精修原样保留。

为什么不加密写回
----------------
剪映 6.0+ 把 draft_content.json 存成 Base64(加密(JSON))，我们只有解密入口、
没有加密入口。但**剪映能读明文**（我们构建的就是明文），所以：
解密当前稿 → 局部改 → 明文写回，剪映照样能打开。下次它在保存时会重新加密。

改动的分级（不是保守，是物理限制）
----------------------------------
- L1 安全：BGM / 顶标题文字 —— 独立轨，整段替换，不碰时间轴
- L2 谨慎：插入素材增删 —— 涉及素材引用与相邻关系，要过 verify 门禁
- L3 禁止：主视频分段 / 原声 / 字幕时间轴 / 变速 —— 一动全盘错位，必须重建

核心保证
--------
改之前把**除目标轨外所有轨**的 segments 序列化取 SHA-256，改完再算一遍，必须完全一致。
不一致立即回滚。这样「程序 bug 顺手改坏别的轨」不可能静默发生。

用法
----
    python <SKILL_DIR>/scripts/patch_draft.py --project <项目> --list
    python <SKILL_DIR>/scripts/patch_draft.py --project <项目> --set-bgm "D:/音乐/xxx.mp3" --volume 12
    python <SKILL_DIR>/scripts/patch_draft.py --project <项目> --set-title "鸡蛋真的不能吃吗"
    python <SKILL_DIR>/scripts/patch_draft.py --project <项目> --set-bgm xxx.mp3 --dry-run
    python <SKILL_DIR>/scripts/patch_draft.py --project <项目> --rollback
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import time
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

SEC = 1_000_000

# L3：这些轨一律拒绝改动（改了等于重排整个时间轴）
FORBIDDEN = ("主视频", "视频分镜", "原声")
# L1：独立轨，整轨/整段替换是安全的（设计文档确认过的范围）
SAFE = ("BGM", "背景音乐", "顶标题", "标题", "免责", "贴纸", "音效")
# 其中已经写好的命令；其余标「暂未实现」，别让人以为现在就能改
IMPLEMENTED = ("BGM", "背景音乐", "顶标题", "标题")


def out(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def read_json(p: Path, default=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def draft_dir_of(project: Path, drafts_dir: str = "", name: str = "") -> Path | None:
    import e2e_check
    return e2e_check.find_draft(project, drafts_dir, name)


def load_current(project: Path, draft_dir: Path) -> tuple:
    """取当前稿：明文直读 → 加密则解密 → 退 _原工程（与 e2e 同一套）。"""
    import e2e_check
    content = draft_dir / "draft_content.json"
    if not content.is_file():
        content = draft_dir / "draft_info.json"
    return e2e_check.load_draft_json(content, project)


def track_name(t: dict) -> str:
    return str(t.get("name") or t.get("type") or "未命名")


def track_hashes(draft: dict, only: list | None = None) -> dict:
    """每轨一个哈希（只用 segments，不掺 name 顺序以外的东西，便于稳定比对）。"""
    hs = {}
    for t in (draft.get("tracks") or []):
        nm = track_name(t)
        if only is not None and nm not in only:
            continue
        raw = json.dumps(t.get("segments") or [], sort_keys=True, ensure_ascii=False)
        hs[nm] = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return hs


def find_track(draft: dict, want: tuple) -> dict | None:
    for t in (draft.get("tracks") or []):
        nm = track_name(t)
        if any(w in nm for w in want):
            return t
    return None


def probe_duration_us(path: Path) -> int:
    """读音频时长（微秒）。失败返回 0，由调用方决定怎么办。"""
    try:
        import fflocate
        ff = fflocate.find("ffprobe")
    except Exception:  # noqa: BLE001
        ff = None
    if not ff or not path.is_file():
        return 0
    try:
        r = subprocess.run([ff, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", str(path)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60)
        return int(float((r.stdout or "0").strip() or 0) * SEC)
    except (subprocess.SubprocessError, ValueError, OSError):
        return 0


# ────────────────────────── 备份 / 回滚 ──────────────────────────
def backup_dir(project: Path) -> Path:
    return project / "输出" / "_覆盖备份"


def make_backup(draft_dir: Path, project: Path, tag: str) -> Path:
    ts = time.strftime("%Y%m%d_%H%M%S")
    dest = backup_dir(project) / f"{ts}_{tag}"
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("draft_content.json", "draft_meta_info.json", "draft_cover.jpg",
                 "draft_local_cover.jpg"):
        f = draft_dir / name
        if f.is_file():
            shutil.copy2(f, dest / name)
    (dest / "说明.json").write_text(
        json.dumps({"tag": tag, "from": str(draft_dir),
                    "at": time.strftime("%Y-%m-%d %H:%M:%S")},
                   ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
    return dest


def write_back(draft: dict, draft_dir: Path) -> None:
    """明文写回草稿目录（剪映能读明文；它下次保存会重新加密）。"""
    target = draft_dir / "draft_content.json"
    target.write_text(json.dumps(draft, ensure_ascii=False, separators=(",", ":")),
                      encoding="utf-8")


def do_rollback(project: Path, draft_dir: Path) -> int:
    base = backup_dir(project)
    if not base.is_dir():
        return out({"ok": False, "error": f"没有备份目录：{base}"}, 2)
    cands = sorted([d for d in base.iterdir() if d.is_dir()], reverse=True)
    if not cands:
        return out({"ok": False, "error": "没有可回滚的备份"}, 2)
    src = cands[0]
    restored = []
    for name in ("draft_content.json", "draft_meta_info.json", "draft_cover.jpg",
                 "draft_local_cover.jpg"):
        f = src / name
        if f.is_file():
            shutil.copy2(f, draft_dir / name)
            restored.append(name)
    return out({"ok": True, "rolled_back_from": str(src), "restored": restored,
                "note": "已从最近一次备份还原；若剪映正开着这个工程，先关掉再重开"})


# ────────────────────────── L1 改动 ──────────────────────────
def patch_bgm(draft: dict, audio: Path, volume: float | None) -> dict:
    """换 BGM：只改音频素材的 path/name/duration，segment 结构不动。

    为什么改素材而不是重建 segment：素材是引用，segment 结构（时间轴、淡入淡出、
    extra_material_refs）都保持不变，风险最小。时长以视频总长为上限。
    """
    tr = find_track(draft, ("BGM", "背景音乐"))
    if tr is None:
        raise RuntimeError("这条草稿没有 BGM 轨（可能构建时没挑到曲子）；请在任务单里配好 BGM 后重建")
    segs = tr.get("segments") or []
    if not segs:
        raise RuntimeError("BGM 轨是空的")
    mid = str(segs[0].get("material_id") or "")
    auds = (draft.get("materials") or {}).get("audios") or []
    mat = next((a for a in auds if str(a.get("id")) == mid), None)
    if mat is None:
        raise RuntimeError(f"BGM 轨引用的音频素材（{mid}）在 materials.audios 里找不到")

    dur = probe_duration_us(audio)
    if dur <= 0:
        raise RuntimeError(f"读不出音频时长：{audio}（文件损坏或 ffprobe 不可用）")

    before = {"path": mat.get("path"), "name": mat.get("name")}
    mat["path"] = str(audio)
    mat["name"] = audio.name
    mat["duration"] = dur
    mat["type"] = mat.get("type") or "extract_music"

    # 片长：以主视频轨/最长轨的 target_timerange 末点为上限
    total = 0
    for t in (draft.get("tracks") or []):
        for s in (t.get("segments") or []):
            trr = s.get("target_timerange") or {}
            total = max(total, int(trr.get("start") or 0) + int(trr.get("duration") or 0))
    use = min(dur, total) if total > 0 else dur

    for s in segs:
        if str(s.get("material_id")) != mid:
            continue
        s["target_timerange"] = {"start": 0, "duration": use}
        s["source_timerange"] = {"start": 0, "duration": use}
        if volume is not None:
            s["volume"] = round(float(volume) / 100.0, 4)
    return {"before": before, "after": {"path": str(audio), "name": audio.name},
            "duration_used_s": round(use / SEC, 2), "volume": volume}


def patch_title(draft: dict, text: str) -> dict:
    """改顶标题文字：只替换 text material 的 content.text，样式与时间轴全不动。"""
    tr = find_track(draft, ("顶标题", "标题"))
    if tr is None:
        raise RuntimeError("没有顶标题轨")
    segs = [s for s in (tr.get("segments") or [])]
    if not segs:
        raise RuntimeError("顶标题轨是空的")
    mid = str(segs[0].get("material_id") or "")
    texts = (draft.get("materials") or {}).get("texts") or []
    mat = next((x for x in texts if str(x.get("id")) == mid), None)
    if mat is None:
        raise RuntimeError(f"顶标题引用的文字素材（{mid}）找不到")

    content = mat.get("content")
    obj = json.loads(content) if isinstance(content, str) else dict(content or {})
    before = obj.get("text")
    obj["text"] = text
    mat["content"] = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    # words 是逐字动画用的；改文字后不同步会让字与动画错位
    if isinstance(mat.get("words"), list):
        mat["words"] = []
    if isinstance(mat.get("current_words"), list):
        mat["current_words"] = []
    return {"before": before, "after": text}


# ────────────────────────── 主流程 ──────────────────────────
def main() -> int:
    ap = argparse.ArgumentParser(description="精修后的增量修改（只动指定轨，其他轨字节不变）")
    ap.add_argument("--project", required=True)
    ap.add_argument("--drafts-dir", default="")
    ap.add_argument("--draft-name", default="")
    ap.add_argument("--list", action="store_true", help="列出轨道与可改性")
    ap.add_argument("--set-bgm", default="", metavar="音频路径", help="[L1] 换 BGM")
    ap.add_argument("--volume", type=float, default=None, help="配合 --set-bgm：音量 0-100")
    ap.add_argument("--set-title", default="", metavar="文字", help="[L1] 改顶标题")
    ap.add_argument("--rollback", action="store_true", help="还原到最近一次备份")
    ap.add_argument("--dry-run", action="store_true", help="只报告将做什么，不写盘")
    args = ap.parse_args()

    project = Path(args.project).expanduser().resolve()
    dd = draft_dir_of(project, args.drafts_dir, args.draft_name)
    if dd is None:
        return out({"ok": False, "error": "找不到草稿目录（用 --drafts-dir / --draft-name 指定）"}, 2)

    if args.rollback:
        return do_rollback(project, dd)

    draft, note = load_current(project, dd)
    if not isinstance(draft, dict):
        return out({"ok": False, "error": f"读不到草稿：{note}"}, 2)

    if args.list:
        rows = []
        for t in (draft.get("tracks") or []):
            nm = track_name(t)
            if any(f in nm for f in FORBIDDEN):
                level, why = "L3-禁止", "改了要重排整个时间轴，请走重建"
            elif any(s in nm for s in SAFE):
                if any(i in nm for i in IMPLEMENTED):
                    level, why = "L1-可改", "独立轨，整段替换安全（已支持）"
                else:
                    level, why = "L1-可改", "独立轨，安全，但命令行还没实现（计划中）"
            else:
                level, why = "L2-谨慎", "涉及时序/素材引用，需过门禁"
            rows.append({"track": nm, "segments": len(t.get("segments") or []),
                         "level": level, "why": why})
        return out({"ok": True, "draft": str(dd), "source": note or "明文",
                    "tracks": rows,
                    "supported": ["--set-bgm", "--set-title"],
                    "planned": ["--add-insert（L2）", "--replace-track 贴纸（L1）"]})

    if not (args.set_bgm or args.set_title):
        return out({"ok": False, "error": "没说改什么：用 --set-bgm / --set-title / --list"}, 2)

    # 改前指纹（除目标轨外的所有轨）
    target = "顶标题" if args.set_title else "BGM"
    others_before = {k: v for k, v in track_hashes(draft).items()
                     if not (target in k or (target == "BGM" and "背景音乐" in k))}

    changes: dict = {}
    try:
        if args.set_bgm:
            audio = Path(args.set_bgm).expanduser()
            if not audio.is_file():
                return out({"ok": False, "error": f"音频不存在：{audio}"}, 2)
            changes["bgm"] = patch_bgm(draft, audio.resolve(), args.volume)
        if args.set_title:
            changes["title"] = patch_title(draft, args.set_title)
    except RuntimeError as exc:
        return out({"ok": False, "error": str(exc)}, 2)

    # 改后校验：其他轨必须一模一样
    others_after = {k: v for k, v in track_hashes(draft).items()
                    if not (target in k or (target == "BGM" and "背景音乐" in k))}
    diff = [k for k in others_before if others_before.get(k) != others_after.get(k)]

    payload = {"ok": not diff, "draft": str(dd), "source": note or "明文",
               "target": target, "changed": changes,
               "untouched_verified": sorted(others_before.keys())}
    if diff:
        payload["error"] = f"其他轨被意外改动：{diff}（已放弃写入）"
        return out(payload, 3)

    if args.dry_run:
        payload["note"] = "dry-run：以上改动未写盘"
        return out(payload, 0)

    bak = make_backup(dd, project, f"patch_{target}")
    payload["backup"] = str(bak)
    try:
        write_back(draft, dd)
    except OSError as exc:
        for name in ("draft_content.json", "draft_meta_info.json"):
            f = bak / name
            if f.is_file():
                try:
                    shutil.copy2(f, dd / name)
                except OSError:
                    pass
        payload["ok"] = False
        payload["error"] = f"写回失败，已从备份还原：{exc}"
        return out(payload, 2)

    payload["note"] = ("已写回草稿目录（明文）。请在剪映里打开确认，没问题再保存"
                       "（保存后剪映会重新加密，下次读取自动解密，无需处理）")
    return out(payload, 0)


if __name__ == "__main__":
    sys.exit(main())
