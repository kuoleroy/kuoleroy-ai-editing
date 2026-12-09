#!/usr/bin/env python3
"""把生成的剪映草稿登记进剪映自己的草稿索引，省掉「退出剪映再重进」。

问题：剪映的草稿列表不是实时扫目录，而是启动时读
`%LOCALAPPDATA%/JianyingPro/User Data/Projects/com.lveditor.draft/root_meta_info.json`
里的 `all_draft_store`。我们直接写 draft_content.json，剪映不知道有新草稿，
于是必须退出重进才能看见（用户 2026-11-25：「为什么我必须退出剪映再重进才能看到草稿」）。

做法：按剪映自己的格式往 all_draft_store 里追加/更新一条。字段与实测样本一致：
  draft_id                      UUID（8-4-4-4-12）
  draft_name / draft_fold_path  草稿名与目录
  draft_cover                   封面图路径（不存在时退回目录）
  tm_draft_create/modified      微秒级时间戳（实测样本 1795594205076862）
  tm_duration                   时长微秒
  draft_new_version             跟随现有条目，不硬编版本号

安全：写前备份、只动同名条目、任何异常都不抛（登记失败不该拦住出片）。

用法：
  python scripts/sync_draft_index.py --draft "D:/Program Files/JianyingPro Drafts/xxx"
  python scripts/sync_draft_index.py --draft ... --duration-us 64066666 --dry-run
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

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def jianying_running() -> bool:
    """剪映是否正在运行。

    为什么必须先判断：剪映把 root_meta_info.json 读进内存后，运行期间会用内存数据
    **覆写**这个文件。实测（2026-11-25）：写完索引 30 秒后条目就消失了，用户
    「不退出还是找不到」。所以剪映开着的时候写这个文件等于白写，还可能和它的写入打架。
    """
    try:
        import subprocess
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq JianyingPro.exe", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8)
        return "JianyingPro.exe" in (r.stdout or "")
    except Exception:  # noqa: BLE001 - 检测不到就当没开，让后续写入自己失败
        return False


def index_path() -> Path | None:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    p = Path(base) / "JianyingPro" / "User Data" / "Projects" / "com.lveditor.draft" / "root_meta_info.json"
    return p if p.is_file() else None


def sync(draft_dir: Path, duration_us: int = 0, dry_run: bool = False) -> dict:
    if jianying_running():
        return {"ok": False, "running": True,
                "why": "剪映正在运行：它会用内存里的草稿列表覆写索引文件，现在写等于白写。"
                       "要让它看到新草稿，只能关掉剪映再打开（这是剪映自身的行为，绕不过去）"}
    idx = index_path()
    if idx is None:
        return {"ok": False, "why": "找不到剪映草稿索引（没装剪映或路径不同）"}
    if not draft_dir.is_dir():
        return {"ok": False, "why": f"草稿目录不存在：{draft_dir}"}

    try:
        d = json.loads(idx.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ok": False, "why": f"索引读不了：{type(exc).__name__}"}
    store = d.get("all_draft_store")
    if not isinstance(store, list):
        return {"ok": False, "why": "索引结构不认识（没有 all_draft_store）"}

    name = draft_dir.name
    root = str(draft_dir.parent).replace("\\", "/")
    fold = str(draft_dir).replace("\\", "/")
    cover = draft_dir / "draft_cover.jpg"
    now_us = int(time.time() * 1_000_000)

    # 现有条目里取样：字段齐、版本号跟随
    tpl = next((x for x in store if x.get("draft_name")), {}) or {}
    exist = next((i for i, x in enumerate(store)
                  if str(x.get("draft_name")) == name), None)

    entry = {
        "cloud_draft_cover": "False",
        "cloud_draft_sync": "False",
        "draft_cloud_last_action_download": "False",
        "draft_cloud_purchase_info": "",
        "draft_cloud_template_id": "",
        "draft_cloud_tutorial_info": "",
        "draft_cloud_videocut_purchase_info": "",
        "draft_cover": str(cover) if cover.is_file() else fold,
        "draft_fold_path": fold,
        "draft_id": (store[exist].get("draft_id") if exist is not None
                     else str(uuid.uuid4()).upper()),
        "draft_is_ai_shorts": False,
        "draft_is_cloud_temp_draft": False,
        "draft_is_infinite_canvas_draft": False,
        "draft_is_invisible": False,
        "draft_is_pippit_draft": False,
        "draft_is_web_article_video": False,
        "draft_json_file": fold,
        "draft_name": name,
        "draft_new_version": tpl.get("draft_new_version") or "164.0.0",
        "draft_root_path": root.replace("/", "\\"),
        "draft_timeline_materials_size": 0,
        "draft_type": "",
        "draft_web_article_video_enter_from": "",
        "pippit_avatar_url": "",
        "pippit_extra_info": "",
        "pippit_id": "",
        "pippit_user_name": "",
        "streaming_edit_draft_ready": True,
        "tm_draft_cloud_completed": "",
        "tm_draft_cloud_entry_id": 0,
        "tm_draft_cloud_modified": 0,
        "tm_draft_cloud_parent_entry_id": 0,
        "tm_draft_cloud_space_id": 0,
        "tm_draft_cloud_user_id": 0,
        "tm_draft_create": (store[exist].get("tm_draft_create") if exist is not None else now_us),
        "tm_draft_modified": now_us,
        "tm_draft_removed": 0,
        "tm_duration": int(duration_us or 0),
    }

    if dry_run:
        return {"ok": True, "dry_run": True, "action": "update" if exist is not None else "append",
                "name": name, "index": str(idx)}

    if exist is not None:
        store[exist] = entry
        action = "update"
    else:
        store.append(entry)
        action = "append"
    d["all_draft_store"] = store

    try:
        if not dry_run:
            bak = idx.with_suffix(".json.bak_by_skill")
            if not bak.is_file():
                shutil.copy2(idx, bak)
        idx.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "why": f"索引写不进去（剪映可能占着）：{type(exc).__name__}"}
    return {"ok": True, "action": action, "name": name, "total": len(store)}


def main() -> int:
    ap = argparse.ArgumentParser(description="把草稿登记进剪映草稿索引（免重启可见）")
    ap.add_argument("--draft", required=True, help="草稿目录")
    ap.add_argument("--duration-us", type=int, default=0, help="草稿时长（微秒），可省")
    ap.add_argument("--dry-run", action="store_true", help="只算不写")
    args = ap.parse_args()
    r = sync(Path(args.draft).expanduser(), args.duration_us, args.dry_run)
    print(json.dumps(r, ensure_ascii=False))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
