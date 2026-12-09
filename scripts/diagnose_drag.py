#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拖动诊断与结构修复（`DIAGNOSE_DRAG_V2`）——「片段拖不动」先算余量，再查结构。

背景（2026-11-23 用户投诉）
--------------------------
同事反映工程里的视频片段「往前和往后都拖不动」，怀疑是「素材在外面截好了才放进去」。
实测本机同类草稿（变速 1.16×、原速、整条用完三种）**都能拖**，说明写法本身没错。

**最终定位（2026-11-23 二次实测）**：问题出在草稿的**结构完整度**，不在素材、余量或变速。
把同一份故障工程（8 个 materials 类目 / 片段 14 字段）用当前库按同样参数重做一遍
（46 类目 / 26 字段），插入素材轨立刻可以前后拖动。故障工程逐项比对后确认：

  片段少 15 个字段    visible、track_attribute、track_render_index、reverse、
                      common_keyframes、keyframe_refs、is_tone_modify、
                      last_nonzero_volume、enable_adjust、enable_color_curves、
                      enable_color_wheels、enable_lut、
                      enable_color_correct_adjust、enable_color_match_adjust、
                      enable_smart_color_adjust
  materials 少 39 个类目（原有 8 个）

`track_attribute` / `track_render_index` 是剪映判断「这个片段在第二条视频轨上该怎么被编辑」
的依据，缺了就只剩「知道自己在轨上、不知道怎么被编辑」，最直观的表现就是**只有插入素材轨
拖不动、主轨却正常**（主轨缺字段时剪映按默认主轨处理）。

两个用途
--------
1. **算余量**——把每个片段的前余量 / 后余量算出来。余量为 0 拖不动是必然，不用查代码。
2. **查结构 + 就地修复**——`--fix` 按当前库的标准补齐缺失字段与类目（先备份原文件），
   已经发出去的旧工程不用重跑流程就能拖。

用法
----
    python <SKILL_DIR>/scripts/diagnose_drag.py --draft "<工程目录>"
    python <SKILL_DIR>/scripts/diagnose_drag.py --draft "<工程目录>" --json
    python <SKILL_DIR>/scripts/diagnose_drag.py --draft "<工程目录>" --probe
    python <SKILL_DIR>/scripts/diagnose_drag.py --draft "<工程目录>" --fix

不给 --json 打人读表格；给 --json 出结构化结果（给 AI 读）。
--probe 会额外用 ffprobe 实测素材真实时长，用来发现「文件在但读不出来 / 头写坏了」。
--fix 只补结构、不动时间轴，写前自动备份为 `draft_content.json.bak-结构修复-<时间戳>`；
加密草稿无法就地修（要重新加密），会提示改用工程里的明文备份。

剪映的规则（PR / 剪映都一样）
----------------------------
片段是素材上的一个「取景窗」，两端手柄拖的就是窗口的入点出点，窗口不能超出素材总长。
所以：素材文件读得到、material.duration 正确，才谈得上拖。

用法
----
    python <SKILL_DIR>/scripts/diagnose_drag.py --draft "<工程目录>"
    python <SKILL_DIR>/scripts/diagnose_drag.py --draft "<工程目录>" --json
    python <SKILL_DIR>/scripts/diagnose_drag.py --draft "<工程目录>" --probe

不给 --json 打人读表格；给 --json 出结构化结果（给 AI 读）。
--probe 会额外用 ffprobe 实测素材真实时长，用来发现「文件在但读不出来 / 头写坏了」。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

SEC = 1_000_000
MIN_ROOM = 0.05          # 余量小于这个数（秒）就算「拖不动」
VIDEO_TRACK_TYPES = {"video"}

# 剪映片段的标准字段（取值取自 pyJianYingDraft 当前版本的输出，实测可拖）
# 缺这些字段时，插入素材轨的片段会失去「被编辑」的身份：手柄拉不动、时间轴不给反馈。
SEGMENT_DEFAULTS = {
    "visible": True,
    "track_attribute": 0,
    "track_render_index": 0,
    "reverse": False,
    "common_keyframes": [],
    "keyframe_refs": [],
    "is_tone_modify": False,
    "last_nonzero_volume": 1.0,
    "enable_adjust": True,
    "enable_color_correct_adjust": False,
    "enable_color_curves": True,
    "enable_lut": True,
    "enable_color_match_adjust": False,
    "enable_color_wheels": True,
    "enable_smart_color_adjust": False,
}

# 剪映 materials 的标准类目（46 个）。只补缺，不删原有——旧草稿可能带 placeholder_infos。
MATERIAL_CATEGORIES = (
    "ai_translates", "audio_balances", "audio_effects", "audio_fades",
    "audio_track_indexes", "audios", "beats", "canvases", "chromas",
    "color_curves", "common_mask", "digital_humans", "drafts", "effects",
    "flowers", "green_screens", "handwrites", "hsl", "images",
    "log_color_wheels", "loudnesses", "manual_deformations", "masks",
    "material_animations", "material_colors", "multi_language_refs",
    "placeholders", "plugin_effects", "primary_color_wheels",
    "realtime_denoises", "shapes", "smart_crops", "smart_relights",
    "sound_channel_mappings", "speeds", "stickers", "tail_leaders",
    "text_templates", "texts", "time_marks", "transitions", "video_effects",
    "video_trackings", "videos", "vocal_beautifys", "vocal_separations",
)


def _find_draft(p: Path) -> Path | None:
    if p.is_file():
        return p
    cand = p / "draft_content.json"
    return cand if cand.is_file() else None


def load_draft(path: Path):
    """读草稿 JSON。返回 (data, note, encrypted)。加密草稿尝试解密，失败给明确指引。"""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8"):
        try:
            return json.loads(raw.decode(enc)), "", False
        except Exception:  # noqa: BLE001
            continue
    # 加密草稿：剪映 11.2+ 的 decrypt 调用方式变了，多数机器解不开
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import jy_draft_decrypt as jdd  # type: ignore

        install = jdd._find_install_dir("")
        ok, why = jdd.version_ok(install)
        if not ok:
            return None, f"草稿是加密的，本机剪映版本解不开（{why}）", True
        dec = jdd.DraftDecryptor(install)
        return json.loads(dec.decrypt_bytes(raw).decode("utf-8")), "已解密", True
    except Exception as exc:  # noqa: BLE001
        return None, (f"草稿是加密的，解密失败（{exc}）。"
                      "办法：用工程里的备份明文，或在剪映里打开后另存一份再跑"), True


def _probe_ffprobe(path: Path) -> float | None:
    """素材真实时长（秒）。读不出来返回 None。"""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import fflocate  # type: ignore

        exe = fflocate.find("ffprobe")
    except Exception:  # noqa: BLE001
        exe = ""
    if not exe:
        return None
    import subprocess

    try:
        r = subprocess.run([exe, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", str(path)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=20)
        if r.returncode == 0:
            return round(float((r.stdout or "").strip()), 3)
    except Exception:  # noqa: BLE001
        pass
    return None


def analyse(draft_json: dict, probe: bool = False) -> dict:
    mats = {m["id"]: m for m in (draft_json.get("materials", {}).get("videos") or [])
            if isinstance(m, dict) and m.get("id")}
    auds = {m["id"]: m for m in (draft_json.get("materials", {}).get("audios") or [])
            if isinstance(m, dict) and m.get("id")}

    tracks_out: list[dict] = []
    problems: list[str] = []
    for ti, t in enumerate(draft_json.get("tracks") or []):
        ttype = str(t.get("type") or "")
        tname = str(t.get("name") or f"轨{ti}")
        if ttype not in ("video", "audio"):
            continue
        rows: list[dict] = []
        for si, s in enumerate(t.get("segments") or [], 1):
            mid = s.get("material_id")
            m = mats.get(mid) if ttype == "video" else auds.get(mid)
            st = s.get("source_timerange") or {}
            tg = s.get("target_timerange") or {}
            src_start = int(st.get("start") or 0)
            src_dur = int(st.get("duration") or 0)
            tgt_dur = int(tg.get("duration") or 0)
            speed = s.get("speed")

            mat_path = str((m or {}).get("path") or "")
            is_photo = str((m or {}).get("type") or "") in ("photo", "image")
            mat_us = int((m or {}).get("duration") or 0)
            exists = Path(mat_path).is_file() if mat_path else False
            probed = _probe_ffprobe(Path(mat_path)) if (probe and exists) else None

            if is_photo:
                head_room = tail_room = None       # 图片可任意延长，不受素材时长限制
                verdict = "图片：可任意拖长"
            else:
                base_us = int(probed * SEC) if probed else mat_us
                head_room = src_start / SEC
                tail_room = (base_us - (src_start + src_dur)) / SEC if base_us else None
                if not exists:
                    verdict = "素材文件不存在 → 剪映读不到时长，手柄会锁死"
                elif base_us <= 0:
                    verdict = "材质时长未知 → 剪映按 0 处理，拖不动"
                elif tail_room is None:
                    verdict = "无法判定"
                elif tail_room <= MIN_ROOM and head_room <= MIN_ROOM:
                    verdict = "两端都没有余量 → 必然拖不动"
                elif tail_room <= MIN_ROOM:
                    verdict = "只能往前拖，往后已到素材末尾"
                elif head_room <= MIN_ROOM:
                    verdict = "只能往后拖，起点已贴素材开头"
                else:
                    verdict = "两端都能拖"

            row = {
                "seq": si,
                "material_name": (m or {}).get("material_name") or Path(mat_path).name,
                "material_path": mat_path,
                "file_exists": exists,
                "material_duration_s": round(mat_us / SEC, 3) if mat_us else None,
                "probed_duration_s": probed,
                "source_start_s": round(src_start / SEC, 3),
                "source_duration_s": round(src_dur / SEC, 3),
                "target_duration_s": round(tgt_dur / SEC, 3),
                "speed": speed,
                "head_room_s": None if head_room is None else round(head_room, 3),
                "tail_room_s": None if tail_room is None else round(tail_room, 3),
                "verdict": verdict,
            }
            rows.append(row)

            if not is_photo and not exists:
                problems.append(f"{tname} 第{si}段：素材文件不存在（{mat_path}）")
            elif not is_photo and (tail_room is not None and tail_room <= MIN_ROOM
                                   and head_room <= MIN_ROOM):
                problems.append(f"{tname} 第{si}段：两端零余量")
        tracks_out.append({"type": ttype, "name": tname, "segments": rows})
    return {"tracks": tracks_out, "problems": problems}


def check_structure(draft_json: dict) -> dict:
    """检查草稿结构完整度：哪些轨的片段缺字段、materials 缺哪些类目。"""
    seg_missing: dict[str, list[str]] = {}
    for t in draft_json.get("tracks") or []:
        if str(t.get("type") or "") not in ("video", "audio"):
            continue
        tname = str(t.get("name") or f"轨{len(seg_missing)}")
        lack: set[str] = set()
        for s in t.get("segments") or []:
            lack |= set(SEGMENT_DEFAULTS) - set(s)
        if lack:
            seg_missing[tname] = sorted(lack)
    mats = draft_json.get("materials") or {}
    cat_missing = [c for c in MATERIAL_CATEGORIES if c not in mats]
    return {
        "segment_missing": seg_missing,
        "category_missing": cat_missing,
        "ok": not seg_missing and not cat_missing,
    }


def fix_structure(draft_json: dict) -> dict:
    """就地补齐缺失字段与类目。只加不改：已有字段一律保持原值。"""
    seg_filled = 0
    seg_touched: dict[str, int] = {}
    for t in draft_json.get("tracks") or []:
        if str(t.get("type") or "") not in ("video", "audio"):
            continue
        tname = str(t.get("name") or "")
        n = 0
        for s in t.get("segments") or []:
            for k, v in SEGMENT_DEFAULTS.items():
                if k not in s:
                    s[k] = list(v) if isinstance(v, list) else v
                    seg_filled += 1
                    n += 1
        if n:
            seg_touched[tname] = n
    mats = draft_json.setdefault("materials", {})
    cat_added = []
    for c in MATERIAL_CATEGORIES:
        if c not in mats:
            mats[c] = []
            cat_added.append(c)
    return {"segments_filled": seg_filled, "segments_by_track": seg_touched,
            "categories_added": cat_added}


def _fmt(rows: list[dict]) -> str:
    out = []
    for r in rows:
        sp = r["speed"]
        sp_s = "—" if sp is None else f"{sp:.4f}"
        head = "—" if r["head_room_s"] is None else f"{r['head_room_s']:.2f}s"
        tail = "—" if r["tail_room_s"] is None else f"{r['tail_room_s']:.2f}s"
        out.append(f"  第{r['seq']}段 {r['material_name'][:26]:<26} "
                   f"材质{(r['material_duration_s'] or 0):6.2f}s "
                   f"源[{r['source_start_s']:6.2f}+{r['source_duration_s']:5.2f}] "
                   f"目标{r['target_duration_s']:5.2f}s 速{sp_s:>8} "
                   f"前余{head:>7} 后余{tail:>7}")
        out.append(f"        {r['verdict']}")
        if not r["file_exists"] and r["material_path"]:
            out.append(f"        文件缺失：{r['material_path']}")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description="诊断剪映工程里片段的可拖余量，并检查/修复草稿结构")
    ap.add_argument("--draft", required=True, help="工程目录，或直接给 draft_content.json")
    ap.add_argument("--json", action="store_true", help="输出 JSON（给 AI 读）")
    ap.add_argument("--probe", action="store_true", help="用 ffprobe 实测素材真实时长")
    ap.add_argument("--fix", action="store_true",
                    help="补齐缺失的片段字段与 materials 类目（先备份原文件，不动时间轴）")
    args = ap.parse_args()

    f = _find_draft(Path(args.draft))
    if not f:
        msg = f"找不到 draft_content.json：{args.draft}"
        print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False) if args.json else msg)
        return 2

    data, note, encrypted = load_draft(f)
    if data is None:
        print(json.dumps({"ok": False, "error": note}, ensure_ascii=False) if args.json else note)
        return 2

    res = analyse(data, probe=args.probe)
    struct = check_structure(data)
    fix_res = None

    if args.fix:
        if encrypted:
            msg = ("草稿是加密的，就地修复会把它写成明文、剪映将不认。"
                   "请改用工程里的明文备份（例如 `工程文件/<某备份>/draft_content.json`），"
                   "或在剪映里「另存为」一份再修。")
            print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False) if args.json else msg)
            return 3
        if struct["ok"]:
            fix_res = {"skipped": "结构已完整，无需修复"}
        else:
            import shutil
            import time

            bak = f.with_name(f"draft_content.json.bak-结构修复-{time.strftime('%Y%m%d-%H%M%S')}")
            shutil.copy2(f, bak)
            fix_res = fix_structure(data)
            fix_res["backup"] = str(bak)
            tmp = f.with_suffix(".json.tmpwrite")
            tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                           encoding="utf-8")
            tmp.replace(f)
            struct = check_structure(json.loads(f.read_text(encoding="utf-8")))

    if args.json:
        payload = {"ok": True, "draft": str(f), "note": note, "structure": struct, **res}
        if fix_res is not None:
            payload["fix"] = fix_res
        print(json.dumps(payload, ensure_ascii=False, indent=1))
        return 0

    print(f"工程：{f}")
    if note:
        print(f"（{note}）")

    # 结构优先：结构残缺时，余量算得再准也拖不动
    struct_fixed = bool(fix_res and not fix_res.get("skipped"))
    print("\n[结构] ", end="")
    if struct["ok"] and struct_fixed:
        print(f"修复前残缺 → 已补齐（片段补 {fix_res['segments_filled']} 处字段，"
              f"materials 补 {len(fix_res['categories_added'])} 个类目）")
    elif struct["ok"]:
        print("完整（片段字段与 materials 类目都齐）")
    else:
        print("残缺 ← 这才是「插入素材轨拖不动」的直接原因")
        for tname, lack in struct["segment_missing"].items():
            print(f"  {tname}：片段缺 {len(lack)} 个字段")
            print(f"       {', '.join(lack)}")
        if struct["category_missing"]:
            print(f"  materials 缺 {len(struct['category_missing'])} 个类目："
                  f"{', '.join(struct['category_missing'])}")

    for t in res["tracks"]:
        print(f"\n[{t['type']}] {t['name']}  {len(t['segments'])} 段")
        print(_fmt(t["segments"]))

    print("\n诊断结论：")
    if not struct["ok"]:
        print("  ✘ 草稿结构残缺：插入素材轨会拖不动。加 `--fix` 就地补齐（自动备份），"
              "或在剪映里重新跑一遍当前版本。")
    if res["problems"]:
        for p in res["problems"]:
            print(f"  ✘ {p}")
    elif struct["ok"]:
        print("  ✔ 结构完整、没有零余量片段、素材文件也都在。"
              "若仍拖不动，问题在剪映版本对草稿的兼容，不在片段写法。")

    if fix_res is not None:
        print("\n修复：")
        if fix_res.get("skipped"):
            print(f"  {fix_res['skipped']}")
        else:
            print(f"  片段补 {fix_res['segments_filled']} 处字段，"
                  f"materials 补 {len(fix_res['categories_added'])} 个类目")
            print(f"  原文件已备份：{fix_res['backup']}")
            print("  现在关掉剪映重开（或重启剪映），再拖一次插入素材轨。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
