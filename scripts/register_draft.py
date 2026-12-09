#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把新建的剪映草稿注册到首页索引 root_meta_info.json（幂等，可反复运行）。

为什么要单独一个脚本
--------------------
剪映运行时会在退出时**按内存里的索引重写 root_meta_info.json**，可能把刚注册的新工程
抹掉；而剪映运行中又可能主动扫描草稿目录、自己给新工程分配一个 draft_id 并重写
`draft_meta_info.json`。所以正确流程是：

  完全退出剪映 → 运行本脚本（或双击 重新注册首页.cmd）→ 重新打开剪映

契约（来自本机已验证可打开的工程）
----------------------------------
- `all_draft_store` 条目的 `draft_id` 必须等于工程内 `draft_meta_info.json` 的 `draft_id`
- `draft_cover` / `draft_json_file` 用绝对路径，分隔符是反斜杠（与剪映一致）
- `draft_root_path` 是草稿根目录，`draft_fold_path` 是工程目录
- 若剪映已自行分配过 id（`draft_meta_info.draft_id` 不在注册信息里），以工程 meta 为准

用法
----
  python register_draft.py --project <项目目录> --drafts-dir <剪映草稿目录>
  python register_draft.py --project <项目目录> --drafts-dir <草稿目录> --index <root_meta_info.json>
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# pyJianYingDraft 模板里固定的 draft_id；出现它说明没被替换，必须换新 id 免得撞号
TEMPLATE_ID = "BC69C7CD-7C5E-4185-B284-AF3E1047A664"

DEFAULT_INDEX = (Path(os.environ.get("LOCALAPPDATA", r"C:\Users\PC\AppData\Local"))
                 / "JianyingPro" / "User Data" / "Projects"
                 / "com.lveditor.draft" / "root_meta_info.json")

TPL = {
    "cloud_draft_cover": False,
    "cloud_draft_sync": False,
    "draft_cloud_last_action_download": False,
    "draft_cloud_purchase_info": "",
    "draft_cloud_template_id": "",
    "draft_cloud_tutorial_info": "",
    "draft_cloud_videocut_purchase_info": "",
    "draft_cover": "",
    "draft_fold_path": "",
    "draft_id": "",
    "draft_is_ai_shorts": False,
    "draft_is_cloud_temp_draft": False,
    "draft_is_infinite_canvas_draft": False,
    "draft_is_invisible": False,
    "draft_is_pippit_draft": False,
    "draft_is_web_article_video": False,
    "draft_json_file": "",
    "draft_name": "",
    "draft_new_version": "164.0.0",
    "draft_root_path": "",
    "draft_timeline_materials_size": 0,
    "draft_type": "",
    "draft_web_article_video_enter_from": "",
    "pippit_avatar_url": "",
    "pippit_extra_info": "",
    "pippit_id": "",
    "pippit_user_name": "",
    "streaming_edit_draft_ready": True,
    "tm_draft_cloud_completed": "",
    "tm_draft_cloud_entry_id": -1,
    "tm_draft_cloud_modified": 0,
    "tm_draft_cloud_parent_entry_id": -1,
    "tm_draft_cloud_space_id": -1,
    "tm_draft_cloud_user_id": -1,
    "tm_draft_create": 0,
    "tm_draft_modified": 0,
    "tm_draft_removed": 0,
    "tm_duration": 0,
}


def out(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--drafts-dir", required=True)
    ap.add_argument("--index", default="")
    ap.add_argument("--name", default="", help="首页显示名；默认用注册信息里的 draft_name")
    ap.add_argument("--prune", action="store_true",
                    help="顺带剔除 all_draft_store 里目录已不存在的条目（清测试草稿后用）")
    ap.add_argument("--draft-dir", default="",
                    help="直接指定要注册的草稿目录（默认取 注册信息.json 里的 draft_fold_path）；"
                         "清掉测试草稿后用它把正片重新挂回首页")
    args = ap.parse_args()

    project = Path(args.project).resolve()
    drafts = Path(args.drafts_dir).resolve()
    index = Path(args.index) if args.index else DEFAULT_INDEX

    reg_info = project / "输出" / "工程构建" / "注册信息.json"
    if not reg_info.is_file():
        return out({"ok": False, "error": f"缺注册信息：{reg_info}（先跑 build_full_draft.py）"}, 2)
    info = json.loads(reg_info.read_text(encoding="utf-8"))
    if args.draft_dir:
        draft = Path(args.draft_dir).resolve()
        info.setdefault("draft_name", draft.name)
        info.setdefault("tm_duration", 0)
    else:
        draft = Path(info.get("draft_fold_path") or (drafts / info["draft_name"]))
    content = draft / "draft_content.json"
    meta_path = draft / "draft_meta_info.json"
    cover = draft / "draft_cover.jpg"
    for p in (content, meta_path, cover):
        if not p.is_file():
            return out({"ok": False, "error": f"工程文件缺失：{p}"}, 2)
    if not index.is_file():
        return out({"ok": False, "error": f"首页索引不存在：{index}",
                    "hint": "确认剪映已安装并至少打开过一次；或用 --index 指定 root_meta_info.json"}, 2)

    raw_meta = meta_path.read_text(encoding="utf-8", errors="replace")
    if not raw_meta.lstrip().startswith("{"):
        return out({"ok": False, "stage": "encrypted",
                    "error": "draft_meta_info.json 已被剪映加密，无法读写 draft_id",
                    "hint": "完全退出剪映后，用 输出/工程构建/draft_content_完整工程_明文备份.json 重建，"
                            "或直接在剪映首页确认工程是否已可见"}, 2)
    meta = json.loads(raw_meta)
    project_id = str(meta.get("draft_id") or "")
    renamed = False
    if not project_id or project_id == TEMPLATE_ID:
        project_id = str(uuid.uuid4()).upper()
        meta["draft_id"] = project_id
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        info["draft_id"] = project_id
        reg_info.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        renamed = True

    backup_dir = project / "输出" / "说明"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"root_meta_info_注册前备份_{time.strftime('%Y%m%d-%H%M%S')}.json"
    shutil.copy2(index, backup)

    data = json.loads(index.read_text(encoding="utf-8"))
    store = data.setdefault("all_draft_store", [])
    fold = draft.as_posix()
    display = args.name or (draft.name if args.draft_dir else info["draft_name"])
    if args.draft_dir:
        info["tm_duration"] = int(meta.get("tm_duration") or info.get("tm_duration") or 0)
    now_us = time.time_ns() // 1000
    entry = dict(TPL)
    entry.update({
        "draft_cover": fold + "\\draft_cover.jpg",
        "draft_fold_path": fold,
        "draft_id": project_id,
        "draft_json_file": fold + "\\draft_content.json",
        "draft_name": display,
        "draft_root_path": drafts.as_posix(),
        "tm_draft_create": int(info.get("created_at") or now_us),
        "tm_draft_modified": now_us,
        "tm_draft_removed": 0,
        "tm_duration": int(info["tm_duration"]),
    })

    pruned = []
    if args.prune:
        keep = []
        for e in store:
            fp = str(e.get("draft_fold_path") or "")
            if fp and not Path(fp).is_dir():
                pruned.append(e.get("draft_name"))
            else:
                keep.append(e)
        store[:] = keep

    existing = next((e for e in store
                     if e.get("draft_name") == display
                     or str(e.get("draft_fold_path") or "").lower() == fold.lower()), None)
    if existing is not None:
        existing.update(entry)
        action = "updated"
    else:
        store.insert(0, entry)
        action = "inserted"

    index.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                     encoding="utf-8")
    return out({
        "ok": True, "action": action, "renamed_template_id": renamed,
        "draft_name": display, "draft_id": project_id,
        "timeline_id": info.get("timeline_id"), "draft_dir": fold,
        "index": index.as_posix(), "backup": backup.as_posix(),
        "store_count": len(store),
        "pruned": pruned,
        "note": "剪映若仍在运行，退出时可能重写索引；请完全退出剪映后重跑本脚本，再打开剪映",
    })


if __name__ == "__main__":
    sys.exit(main())
