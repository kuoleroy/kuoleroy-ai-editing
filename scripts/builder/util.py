#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""builder.util — 与业务无关的纯工具函数。

v3.0 拆分第一步（2026-12-03）：把 `build_full_draft.py` 里的通用小工具搬出来。
拆的理由不是"文件大不好看"，而是那 5 个 bug 全是「写了但没接上」——
单文件 4285 行里改一处，看不到它在别处怎么被用。

这批函数**不依赖任何剪映对象、常量、全局状态**，所以搬出来零风险。
`build_full_draft.py` 仍然 re-export 它们，外部 `bfd.read_json(...)` 的使用完全不变。
"""
from __future__ import annotations

import json
from pathlib import Path


def rgb_hex(rgb) -> str:
    """(0.91, 0.067, 0.176) → '#E8112D'，只给日志/提示用。"""
    try:
        return "#%02X%02X%02X" % tuple(
            max(0, min(255, int(round(float(c) * 255)))) for c in list(rgb)[:3])
    except (TypeError, ValueError, IndexError):
        return ""


def hex_rgb(h, default=None):
    """'#E8112D' → (0.909, 0.067, 0.176)。写不出就退回 default。"""
    try:
        s = str(h).strip().lstrip("#")
        if len(s) == 3:
            s = "".join(c * 2 for c in s)
        if len(s) != 6:
            return default
        return tuple(round(int(s[i:i + 2], 16) / 255.0, 4) for i in (0, 2, 4))
    except (ValueError, TypeError):
        return default


def pick_font(name):
    """任务单里写字体名（如 '优设标题黑'）→ jy.FontType；写错就退回系统默认，不阻断构建。"""
    if not name:
        return None
    try:
        import pyJianYingDraft as jy
        return getattr(jy.FontType, str(name))
    except AttributeError:
        return None


def estimate_text_px(text: str, size: float) -> tuple:
    """估一行字的像素宽高。剪映字号 12 ≈ 110px（本团队 1080 宽工程的实测口径），
    中文按 1 个字号宽、英文数字按 0.55 个。只用来给底条留边，估偏一点看不出来。"""
    px = float(size) * (110.0 / 12.0)
    w = 0.0
    for ch in str(text):
        w += px * (1.0 if ord(ch) > 0x2E80 else 0.55)
    return w, px


def emit(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def read_json(path: Path, default=None):
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return default


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8")


__all__ = ["rgb_hex", "hex_rgb", "pick_font", "estimate_text_px",
           "emit", "read_json", "write_json"]
