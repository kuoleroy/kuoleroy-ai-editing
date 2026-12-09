#!/usr/bin/env python3
"""给已生成的剪映草稿写「美颜 / 美型 / 美体」滑杆（画面 → 美颜美体）。

BEATY_V1。为什么是改明文档而不是调库：官方 pyJianYingDraft 没有 FigureEffect
（美颜素材），只有 capcut-mate 的 fork 才有；与其锁一个第三方 fork 的版本，
不如按它的字段直接写 draft_content.json —— 和 inject_transitions 同一套路子。

素材数据（resource_id / category_id / 强度落点）取自开源项目 capcut-mate
（Apache-2.0，https://github.com/Hommy-master/capcut-mate）的
src/pyJianYingDraft/metadata/beauty_meta.py，其注释声明"resource_id 均已与剪映
真实导出的草稿逐条核对"。写入位置：
  materials.effects（与滤镜同一数组，靠 type=figure 区分）+ 片段的 extra_material_refs
另：任一滑杆生效时，每段必须补一条 makeup-root（type=makeup_root，强度固定 0），
否则剪映的美颜面板会缺一个根节点。

用法：
  python scripts/add_beauty.py --project D:/.../草稿目录 --preset natural
  python scripts/add_beauty.py --project ... --skin whitening=35,smooth=20 --dry-run
  python scripts/add_beauty.py --list
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import uuid
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

MAIN_TRACK = "视频分镜"
PLACEHOLDER_RE = re.compile(r"##_draftpath_placeholder_([0-9A-Fa-f-]+)_##")

# 强度落点 value / adjust_param / face_adjust
# category_id：skin=auto-beauty2, shape=auto-beauty, body=auto-beauty3
# 括号内为「写入草稿的 name」（剪映面板中文名）
SKIN = {
    "even": ("匀肤", "7106322605304451614", "adjust_param", "face_adjust_yunfu", True),
    "plump": ("丰盈", "7165761391037518350", "adjust_param", "face_adjust_fuling", True),
    "smooth": ("磨皮", "6976822940608238093", "value", "", True),
    "dewrinkle": ("祛法令纹", "7127560078508429831", "adjust_param", "face_adjust_NasolabialFolds", True),
    "bright_eye": ("亮眼", "7210363411970921017", "adjust_param", "face_adjust_BrightEye", True),
    "dark_circle": ("祛黑眼圈", "7127559798861599268", "adjust_param", "face_adjust_Pouch", True),
    "whitening": ("美白", "6998408303826965006", "value", "", False),
    "white_teeth": ("白牙", "6998408263892996639", "adjust_param", "", True),
}

SHAPE = {
    "small_face": ("小脸", "7325345220688613914", "face_adjust_YouTaiFace"),
    "slim": ("瘦脸", "7126765507457323557", "face_adjust_TotalFace"),
    "v_shape": ("V脸", "7358087335411454501", "face_adjust_VFace"),
    "jaw": ("下颌骨", "7126764917918536199", "face_adjust_ZoomJawbone"),
    "cheekbone": ("颧骨", "7127587811795931662", "face_adjust_ZoomCheekbone"),
    "shorten": ("短脸", "7126865570653278751", "face_adjust_SmallFace"),
    "contour_smooth": ("流畅脸", "7165761469231927838", "face_adjust_lunkuopinghua"),
    "lower": ("下庭", "7130850220891443725", "face_adjust_lower_atrium"),
    "middle": ("中庭", "7130850182488396325", "face_adjust_mid_atrium"),
    "upper": ("上庭", "7130849819957924389", "face_adjust_upper_atrium"),
    "hairline": ("发际线", "7126865429154238984", "face_adjust_Forehead"),
}

BODY = {
    "small_head": ("小头", "6976812039847023111"),
    "swan_neck": ("天鹅颈", "7187453444146336313"),
    "slim_arm": ("瘦手臂", "7187394795965256247"),
    "straight_shoulder": ("直角肩", "7246635041663488567"),
    "slim_body": ("瘦身", "6976812219048661540"),
    "slim_waist": ("瘦腰", "6976812120591569416"),
    "long_leg": ("长腿", "6956089104412971534"),
    "plump_breast": ("丰胸", "7168288902728389157"),
    "slim_hip": ("美胯", "7168289037562679838"),
    "smooth": ("磨皮", "7125729150572171812"),
    "whitening": ("美白", "7125780457576206879"),
}

# 肤色预设：face_adjust 双参数（冷暖按 ÷99 归一，实测 11 → 0.1111111）
SKIN_TONE = {
    "冷白": "7148720872105185800",
    "暖白": "7148720647714116132",
}
SKIN_COLD_WARM_KEY = "face_adjust_skin_ColdWarm"
SKIN_INTENSITY_KEY = "face_adjust_skin_Intensity"

MAKEUP_ROOT_RESOURCE = "7273096354098844221"

# 2026-12-04 用户反馈「看不出调了美颜的效果」——旧档位（美白 30 / 磨皮 20）在
# 剪映面板上确实几乎无差别。强度换算本身是对的（面板 0-100 → 草稿 0-1，见
# beauty_meta 的注释），所以只调数值：默认档直接提到「打开面板就能看出来」的程度。
# 磨皮仍然克制（40 以上皮肤会失去质感、像滤镜脸，反而伤医生可信度），
# 亮度主要交给美白与匀肤，这两项对暗黄肤色最有效且不易假面。
PRESETS = {
    "light": {"skin": {"whitening": 35, "smooth": 16}},
    "natural": {"skin": {"whitening": 60, "even": 35, "smooth": 32, "dark_circle": 25}},
    "strong": {"skin": {"whitening": 78, "even": 48, "smooth": 42, "dark_circle": 35}},
    # high = 默认档。数值直接取自用户 2026-12-04 在剪映面板手调到满意的那一组
    # （截图：磨皮55 美白91 匀肤61 丰盈34 祛法令纹24 祛黑眼圈14），
    # 不再是我按「不假面」猜的保守值。丰盈/祛法令纹要算法路径，比纯美白重一些。
    # 面板里还有「祛斑祛痘」「清晰」两个滑杆，resource_id 尚未采集，暂不写入。
    "high": {"skin": {"whitening": 91, "even": 61, "smooth": 55,
                      "plump": 34, "dewrinkle": 24, "dark_circle": 14}},
}


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def find_draft(project: Path, explicit: str = "") -> Path | None:
    """草稿文件：显式指定 > 工程根 > 输出下任一层（老工程放法不一致）。"""
    if explicit:
        p = Path(explicit)
        return p if p.is_file() else None
    for c in (project / "draft_content.json",):
        if c.is_file():
            return c
    hits = sorted(project.glob("*/draft_content.json"))
    return hits[0] if hits else None


def parse_kv(text: str, table: dict, label: str) -> dict:
    """解析 `smooth=20,whitening=30`；未知键与越界值直接报错，不静默忽略。"""
    out = {}
    for part in [x.strip() for x in (text or "").split(",") if x.strip()]:
        if "=" not in part:
            raise ValueError(f"{label} 参数格式应为 key=value，收到 {part!r}")
        k, v = (x.strip() for x in part.split("=", 1))
        if k not in table:
            raise ValueError(f"{label} 里没有 {k!r}，可用：{'、'.join(sorted(table))}")
        try:
            num = float(v)
        except ValueError:
            raise ValueError(f"{label}.{k} 必须是数字，收到 {v!r}")
        if not 0.0 <= num <= 100.0:
            raise ValueError(f"{label}.{k} 超出 0-100：{num}")
        out[k] = num
    return out


def figure_json(meta: dict, intensity: float, alg_path: str, gid: str) -> dict:
    """按 FigureEffect.export_json 的字段集拼一条美颜素材（type=figure）。"""
    mode = meta["mode"]
    adjust_params, face_adjust_params, value = [], [], 0.0
    if mode == "value":
        value = intensity / 100.0
    elif mode == "adjust_param":
        adjust_params = [{"default_value": 0.0, "name": meta["param"], "value": intensity / 100.0}]
    elif mode == "face_adjust":
        params = [{"default_value": 0.0, "name": meta["param"], "value": intensity / 100.0}]
        if meta.get("cold_warm"):
            params.insert(0, {"default_value": 0.0, "name": meta["cold_warm_key"],
                              "value": meta["cold_warm_value"]})
        if meta.get("exclusion"):
            face_adjust_params_extra = {"disable_part": [], "enable": True, "face_id": "-1"}
        else:
            face_adjust_params_extra = {"disable_part": [], "enable": True, "face_id": "-1"}
        face_adjust_params = [{"adjust_params": params, **face_adjust_params_extra}]

    return {
        "adjust_params": adjust_params,
        "algorithm_artifact_path": alg_path if meta["needs_path"] else "",
        "apply_target_type": 0,
        "bloom_params": None,
        "category_id": meta["category_id"],
        "category_name": "",
        "color_match_info": {"source_feature_path": "", "target_feature_path": "",
                             "target_image_path": ""},
        "effect_id": "",
        "enable_skin_tone_correction": False,
        "exclusion_group": list(meta.get("exclusion_group") or []),
        "face_adjust_params": face_adjust_params,
        "formula_id": "",
        "id": gid,
        "intensity_key": meta.get("intensity_key", ""),
        "multi_language_current": "",
        "name": meta["draft_name"],
        "panel_id": "",
        "platform": "all",
        "request_id": "",
        "resource_id": meta["resource_id"],
        "source_platform": 0,
        "sub_type": meta["sub_type"],
        "time_range": None,
        "type": "figure",
        "value": value,
        "version": "",
    }


def makeup_root_json(alg_path: str, gid: str) -> dict:
    return {
        "adjust_params": [],
        "algorithm_artifact_path": alg_path,
        "apply_target_type": 0,
        "bloom_params": None,
        "category_id": "",
        "category_name": "",
        "color_match_info": {"source_feature_path": "", "target_feature_path": "",
                             "target_image_path": ""},
        "effect_id": "",
        "enable_skin_tone_correction": False,
        "exclusion_group": [],
        "face_adjust_params": [],
        "formula_id": "",
        "id": gid,
        "intensity_key": "",
        "multi_language_current": "",
        "name": "makeup-root",
        "panel_id": "",
        "platform": "all",
        "request_id": "",
        "resource_id": MAKEUP_ROOT_RESOURCE,
        "source_platform": 0,
        "sub_type": "auto_beauty",
        "time_range": None,
        "type": "makeup_root",
        "value": 0.0,
        "version": "",
    }


def build_meta(group: str, name: str, tables: dict) -> dict:
    """把三张表统一成内部 meta；参数不合法直接抛 ValueError。"""
    if group == "skin":
        draft_name, rid, mode, ikey, needs_path = SKIN[name]
        # adjust_params 里的参数名恒为 "0"（剪映实测），第 4 列是 intensity_key（面板标识），
        # 两者不是一回事：写成 face_adjust_yunfu 剪映读不到这个滑杆。
        return {"name": name, "draft_name": draft_name, "resource_id": rid, "mode": mode,
                "param": "0", "needs_path": needs_path, "category_id": "auto-beauty2",
                "sub_type": "auto_beauty" if name != "whitening" else "none",
                "intensity_key": ikey}
    if group == "shape":
        if name not in SHAPE:
            raise ValueError(f"shape 里没有 {name!r}，可用：{'、'.join(sorted(SHAPE))}")
        draft_name, rid, param = SHAPE[name]
        return {"name": name, "draft_name": draft_name, "resource_id": rid,
                "mode": "adjust_param", "param": "0", "needs_path": True,
                "category_id": "auto-beauty", "sub_type": "auto_beauty",
                "intensity_key": param}
    if group == "body":
        if name not in BODY:
            raise ValueError(f"body 里没有 {name!r}，可用：{'、'.join(sorted(BODY))}")
        draft_name, rid = BODY[name]
        return {"name": name, "draft_name": draft_name, "resource_id": rid,
                "mode": "value", "param": "", "needs_path": False,
                "category_id": "auto-beauty3", "sub_type": "none"}
    raise ValueError(f"未知分组 {group!r}")


def collect_ops(args) -> list[dict]:
    """汇总本次要写的滑杆：预设 < --skin/--shape/--body 显式值。"""
    groups: dict[str, dict] = {"skin": {}, "shape": {}, "body": {}}
    for preset in args.preset or []:
        if preset not in PRESETS:
            raise ValueError(f"没有预设 {preset!r}，可选：{'、'.join(PRESETS)}")
        for g, kv in PRESETS[preset].items():
            groups[g].update(kv)
    if args.skin:
        groups["skin"].update(parse_kv(args.skin, SKIN, "skin"))
    if args.shape:
        groups["shape"].update(parse_kv(args.shape, SHAPE, "shape"))
    if args.body:
        groups["body"].update(parse_kv(args.body, BODY, "body"))

    ops = []
    for g in ("skin", "shape", "body"):
        for name, val in groups[g].items():
            if not val:
                continue
            meta = build_meta(g, name, groups)
            meta["intensity"] = float(val)
            meta["group"] = g
            ops.append(meta)
    return ops


def apply_to_draft(data: dict, ops: list[dict], track_name: str,
                   all_video_tracks: bool, reset: bool) -> dict:
    mats = data.setdefault("materials", {})
    effects = mats.setdefault("effects", [])
    tracks = data.get("tracks") or []

    targets = []
    for t in tracks:
        if t.get("type") != "video":
            continue
        if all_video_tracks or t.get("name") == track_name:
            targets.append(t)
    if not targets:
        names = [t.get("name") for t in tracks if t.get("type") == "video"]
        raise ValueError(f"找不到视频轨 {track_name!r}，现有视频轨：{names}")

    # 同一草稿的美颜算法路径共用 placeholder：优先复用已写入的，避免剪映重算缓存
    ph = None
    for e in effects:
        m = PLACEHOLDER_RE.search(str(e.get("algorithm_artifact_path") or ""))
        if m:
            ph = m.group(1)
            break
    if not ph:
        ph = str(uuid.uuid4()).upper()

    if reset:
        effect_ids = {e.get("id") for e in effects if e.get("type") in ("figure", "makeup_root")}
        effects[:] = [e for e in effects if e.get("id") not in effect_ids]
        for t in tracks:
            for s in t.get("segments") or []:
                refs = s.get("extra_material_refs") or []
                s["extra_material_refs"] = [r for r in refs if r not in effect_ids]

    # 剪映的 material 是「使用实例」而不是「资源」：同一源文件被切成 7 段就有 7 个
    # video material（各自独立 id）。美颜素材同理必须每段一条，共用一条时剪映只认第一段。
    written, updated, roots = [], [], []

    for t in targets:
        for s in sorted(t.get("segments") or [],
                        key=lambda x: (x.get("target_timerange") or {}).get("start") or 0):
            vid = s.get("material_id")
            if not vid:
                continue
            alg = f"##_draftpath_placeholder_{ph}_##/video/figure_algorithm/{vid}"
            refs = s.setdefault("extra_material_refs", [])
            by_id = {e["id"]: e for e in effects}
            mine = [by_id[r] for r in refs if r in by_id and by_id[r].get("type") == "figure"]
            by_rid = {e.get("resource_id"): e for e in mine}

            for op in ops:
                rid = op["resource_id"]
                meta = dict(op)
                if op["mode"] == "face_adjust":
                    meta.setdefault("cold_warm", 0.0)
                    meta.setdefault("cold_warm_value", 0.0)
                    if meta.get("cold_warm"):
                        meta["cold_warm_key"] = SKIN_COLD_WARM_KEY
                        meta["cold_warm_value"] = float(meta.get("cold_warm")) / 99.0
                    meta["param"] = SKIN_INTENSITY_KEY
                old = by_rid.get(rid)
                if old is not None:
                    # 只改强度与算法路径，保留原 id，剪映里就是「改滑杆」而不是新增
                    old.update(figure_json(meta, op["intensity"], alg, old["id"]))
                    updated.append({"seg": s.get("id"), "name": op["draft_name"],
                                    "intensity": op["intensity"], "id": old["id"]})
                    if old["id"] not in refs:
                        refs.append(old["id"])
                    continue
                gid = uuid.uuid4().hex
                new = figure_json(meta, op["intensity"], alg, gid)
                effects.append(new)
                by_id[gid] = new
                by_rid[rid] = new
                refs.append(gid)
                written.append({"seg": s.get("id"), "name": op["draft_name"],
                                "intensity": op["intensity"], "id": gid})

            # 每段必须有且仅有一条 makeup-root（同样按段独立）
            root = next((by_id[r] for r in refs
                         if r in by_id and by_id[r].get("type") == "makeup_root"), None)
            if root is None:
                gid = uuid.uuid4().hex
                root = makeup_root_json(alg, gid)
                effects.append(root)
                by_id[gid] = root
            else:
                root["algorithm_artifact_path"] = alg
            if root["id"] not in refs:
                refs.append(root["id"])
            roots.append({"seg": s.get("id"), "id": root["id"]})

    return {"written": written, "updated": updated, "roots": roots,
            "placeholder": ph, "effect_total": len(effects)}


def audit(data: dict, ops: list[dict], track_name: str, all_video_tracks: bool) -> dict:
    """自检：引用完整性 / 每段一条 makeup-root / 强度值与参数一致。"""
    mats = data.get("materials", {})
    effects = {e.get("id"): e for e in (mats.get("effects") or [])}
    fails, warns = [], []
    segs = []
    for t in data.get("tracks") or []:
        if t.get("type") == "video" and (all_video_tracks or t.get("name") == track_name):
            segs += t.get("segments") or []
    if not segs:
        fails.append("目标视频轨没有片段")

    want_rids = {op["resource_id"] for op in ops}
    for s in segs:
        all_refs = s.get("extra_material_refs") or []
        refs = [r for r in all_refs if r in effects]
        figs = [effects[r] for r in refs if effects[r].get("type") == "figure"]
        roots = [effects[r] for r in refs if effects[r].get("type") == "makeup_root"]
        got = {f.get("resource_id") for f in figs}
        missing = want_rids - got
        if missing:
            fails.append(f"片段 {s.get('id')} 缺少美颜素材 {sorted(missing)}")
        if len(roots) != 1:
            fails.append(f"片段 {s.get('id')} 的 makeup-root 数量为 {len(roots)}，应为 1")
        if len(figs) != len(want_rids):
            fails.append(f"片段 {s.get('id')} 有 {len(figs)} 条美颜素材，应为 {len(want_rids)} 条")

    for op in ops:
        e = next((x for x in effects.values() if x.get("resource_id") == op["resource_id"]), None)
        if e is None:
            fails.append(f"素材 {op['draft_name']} 没写进 materials.effects")
            continue
        if op["mode"] == "value" and abs(float(e.get("value") or 0) - op["intensity"] / 100.0) > 1e-6:
            fails.append(f"{op['draft_name']} 的 value 与实际强度不符")
        if op["mode"] == "adjust_param":
            ap = (e.get("adjust_params") or [{}])[0]
            if abs(float(ap.get("value") or 0) - op["intensity"] / 100.0) > 1e-6:
                fails.append(f"{op['draft_name']} 的 adjust_params 强度不符")
        if op["needs_path"] and not e.get("algorithm_artifact_path"):
            fails.append(f"{op['draft_name']} 需要算法路径但为空")

    # 剪映要求每段各自的素材实例：一条素材被多段引用时只有第一段生效
    users: dict[str, list] = {}
    for s in segs:
        for r in (s.get("extra_material_refs") or []):
            if r in effects and effects[r].get("type") in ("figure", "makeup_root"):
                users.setdefault(r, []).append(s.get("id"))
    shared = {r: v for r, v in users.items() if len(v) > 1}
    if shared:
        fails.append(f"{len(shared)} 条美颜素材被多个片段共用，剪映只会认第一段")
    per_seg = len(want_rids) + 1
    fig_total = sum(1 for x in effects.values() if x.get("type") in ("figure", "makeup_root"))
    if fig_total != len(segs) * per_seg:
        warns.append(f"美颜素材共 {fig_total} 条，按 {len(segs)} 段 × {per_seg} 条应为 "
                     f"{len(segs) * per_seg} 条（重跑 --reset 可清掉历史残留）")
    return {"ok": not fails, "fails": fails, "warns": warns, "segments": len(segs)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="给剪映草稿加美颜 / 美型 / 美体滑杆")
    ap.add_argument("--project", help="工程目录（内含 draft_content.json）")
    ap.add_argument("--draft", default="", help="直接指定 draft_content.json")
    ap.add_argument("--preset", action="append", default=None,
                    help=f"预设：{'、'.join(PRESETS)}；可与 --skin 叠加覆盖")
    ap.add_argument("--skin", help="例：whitening=30,smooth=20,even=18")
    ap.add_argument("--shape", help="例：slim=15,small_face=10")
    ap.add_argument("--body", help="例：slim_body=10")
    ap.add_argument("--track", default=MAIN_TRACK, help=f"视频轨名，默认 {MAIN_TRACK}")
    ap.add_argument("--all-video-tracks", action="store_true",
                    help="所有视频轨都加（默认只加主轨，插入素材/贴纸轨不加）")
    ap.add_argument("--reset", action="store_true", help="先清掉已写入的美颜素材再重写")
    ap.add_argument("--dry-run", action="store_true", help="只报结果，不写文件")
    ap.add_argument("--list", action="store_true", help="列出全部参数与预设")
    args = ap.parse_args(argv)

    if args.list:
        return emit({
            "ok": True,
            "presets": PRESETS,
            "skin": {k: {"draft_name": v[0], "resource_id": v[1], "mode": v[2]} for k, v in SKIN.items()},
            "shape": {k: {"draft_name": v[0], "resource_id": v[1]} for k, v in SHAPE.items()},
            "body": {k: {"draft_name": v[0], "resource_id": v[1]} for k, v in BODY.items()},
            "skin_tone": SKIN_TONE,
        })

    if not args.project and not args.draft:
        return emit({"ok": False, "error": "要 --project 或 --draft"}, 2)
    project = Path(args.project) if args.project else Path(args.draft).parent
    content = find_draft(project, args.draft)
    if content is None:
        return emit({"ok": False, "error": f"{project} 下找不到 draft_content.json",
                     "fix": "先跑 build_full_draft.py 生成草稿，或传 --draft"}, 2)

    try:
        ops = collect_ops(args)
    except ValueError as e:
        return emit({"ok": False, "error": str(e)}, 2)
    if not ops:
        return emit({"ok": False, "error": "没有要写的参数：给 --preset 或 --skin/--shape/--body"}, 2)

    try:
        data = json.loads(content.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        return emit({"ok": False, "error": f"草稿不是合法 JSON：{e}"}, 2)

    try:
        res = apply_to_draft(data, ops, args.track, args.all_video_tracks, args.reset)
    except ValueError as e:
        return emit({"ok": False, "error": str(e)}, 2)

    chk = audit(data, ops, args.track, args.all_video_tracks)
    payload = {
        "ok": bool(chk["ok"]),
        "draft": str(content),
        "params": {op["group"] + "." + op["name"]: op["intensity"] for op in ops},
        "segments": chk["segments"],
        "written": len(res["written"]), "updated": len(res["updated"]),
        "makeup_roots": len(res["roots"]),
        "placeholder": res["placeholder"],
        "effects_total": res["effect_total"],
        "audit": chk,
        "dry_run": bool(args.dry_run),
    }
    if not chk["ok"]:
        payload["error"] = "自检未通过，未写文件"
        return emit(payload, 2)

    if args.dry_run:
        payload["note"] = "dry-run：以上结论基于内存改写，磁盘未改动"
        return emit(payload)

    backup = content.with_suffix(".json.bak")
    shutil.copy2(content, backup)
    tmp = content.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(content)
    payload["backup"] = str(backup)
    payload["note"] = ("已写入。在剪映里点开该片段 → 画面 → 美颜美体，"
                       "应能看到对应滑杆的数值；参数生效但面板空白说明素材未下载，需联网一次")
    return emit(payload)


if __name__ == "__main__":
    sys.exit(main())
