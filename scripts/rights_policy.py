#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RIGHTS_POLICY_V1 —— 素材授权策略（一次设置，之后不再逐片追问）。

## 为什么分两类素材

- **内部自有素材**：员工自己拍的医生出镜、实拍片段、口播原片。
  这类素材「授权」的实质只是「确认是不是自己拍的」，一次声明即可，
  没必要每条片、每张图都问一遍，问了也会被无脑点「是」。
- **外部获取素材**：从线上找来的 BGM / 音效 / 贴纸（find_online_assets.py 落盘）。
  这是别人的版权，不能因为「我们公司内部用」就豁免，许可分级必须逐件核对。

所以本策略只放行第一类；第二类无论什么模式都要过 ONLINE_ASSETS_V1 的许可闸。

## 三档模式

| 模式 | 行为 |
|---|---|
| `trusted_local`（默认） | 内部自有素材的 `unknown` 自动视为 `approved`，写 trace 可回查 |
| `confirm` | 旧行为：`unknown` 一律拦，必须 `--authorize-own` 或人工改 approved |
| `strict` | 同 `confirm`，且不接受 `--trust-rights` 覆盖（审计/外部交付用） |

## 铁律

`rejected` **任何模式都不放行**。模式只影响 `unknown`（尚未确认），
不影响 `rejected`（已明确拒绝）——拒绝是人的决定，策略不能替人翻案。
"""
from __future__ import annotations

import csv
import json
import os
from datetime import datetime
from pathlib import Path
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

POLICY_VERSION = "RIGHTS_POLICY_V1"
MODES = ("trusted_local", "confirm", "strict")

# 线上素材落盘目录的识别标记（防止把下载来的东西当自有素材放行）
EXTERNAL_MARKERS = ("线上素材", "外部素材", "online_assets", "online-assets")

DEFAULT_POLICY = {
    "version": POLICY_VERSION,
    "mode": "trusted_local",
    "trusted_roots": [],
    "keep_external_gate": True,
    "record_trace": True,
    "note": "内部自有素材默认放行；线上素材仍走许可闸。",
}


def _config_path() -> Path:
    return Path(__file__).resolve().parent.parent / "assets" / "library-config.json"


def load_policy() -> dict:
    """读 assets/library-config.json#rights_policy；缺失或损坏一律退回默认，绝不因配置崩溃。"""
    p = dict(DEFAULT_POLICY)
    f = _config_path()
    if f.is_file():
        try:
            cfg = json.loads(f.read_text(encoding="utf-8"))
            got = cfg.get("rights_policy") or {}
            if isinstance(got, dict):
                p.update({k: v for k, v in got.items() if k in DEFAULT_POLICY or k == "version"})
        except Exception:  # noqa: BLE001
            pass
    if p.get("mode") not in MODES:
        p["mode"] = "trusted_local"
    return p


def effective_mode(policy: dict, require_rights: bool = False,
                   trust_rights: bool = False) -> str:
    """命令行开关覆盖配置。strict 是最高优先级，任何开关都翻不回来。"""
    mode = str(policy.get("mode") or "trusted_local")
    if mode == "strict":
        return "strict"
    if require_rights:
        return "confirm"
    if trust_rights:
        return "trusted_local"
    return mode


def is_external(source, policy: dict | None = None) -> bool:
    """判断是否外部获取素材：路径带线上素材标记，或旁边有 .license.json sidecar。"""
    if not source:
        return False
    s = str(source).replace("\\", "/")
    low = s.lower()
    for m in EXTERNAL_MARKERS:
        if m.lower() in low:
            return True
    p = Path(source)
    # find_online_assets.py 落盘时会在同目录写 <stem>.license.json
    for cand in (p.with_suffix(".license.json"),
                 p.parent / (p.stem + ".license.json"),
                 p.parent / ".license.json"):
        try:
            if cand.is_file():
                return True
        except OSError:
            pass
    roots = (policy or {}).get("trusted_roots") or []
    if roots:
        try:
            sabs = str(p.resolve()).lower()
        except OSError:
            sabs = low
        for r in roots:
            rr = str(r).replace("\\", "/").rstrip("/").lower()
            if rr and sabs.startswith(rr):
                return False
        return True  # 配置了白名单却不在其中 → 按外部处理，宁可多问一次
    return False


def resolve(source, status, policy: dict | None = None, mode: str | None = None) -> tuple[str, dict]:
    """返回 (最终授权状态, trace)。trace 说明这条为什么被放行，供回查。"""
    pol = policy if isinstance(policy, dict) else load_policy()
    m = mode or effective_mode(pol)
    st = str(status or "unknown").strip().lower() or "unknown"
    trace = {"policy": POLICY_VERSION, "mode": m, "input": st}

    if st == "rejected":
        trace.update(by="human_rejected", note="明确拒绝，任何策略模式都不放行")
        return "rejected", trace

    if st == "approved":
        trace.update(by="pre_approved", note="已由人工确认")
        return "approved", trace

    ext = is_external(source, pol)
    trace["external"] = ext

    if ext and pol.get("keep_external_gate", True):
        # 例外：**有来源留痕的线上素材**放行。
        # 业务口径（2026-11-25 用户确认）：医生科普配图不逐张核版权，但来源必须留痕
        # —— find_online_assets 落盘时写的同名 `.license.json` 就是那份留痕（含来源页）。
        # 边界：只对「状态明确标记为 external_traced」的放行；
        # 状态是 unknown 的（没留痕）照样拦；商单本来整条排除，不走这条路。
        if st == "external_traced" and pol.get("allow_traced_external", True):
            trace.update(by="traced_external",
                         note="线上搜得且留有来源页（.license.json），按业务口径放行")
            return "approved", trace
        trace.update(by="external_gate",
                     note="线上/外部素材不受信任模式豁免，须逐件核对许可")
        return st, trace

    if m == "trusted_local":
        trace.update(by="trusted_local",
                     note="内部自有素材，按 RIGHTS_POLICY_V1 直接放行",
                     at=datetime.now().isoformat(timespec="seconds"))
        return "approved", trace

    trace.update(by="confirm_mode", note="confirm/strict 模式：未确认的授权仍拦截")
    return st, trace


def append_trace(project_dir, rows: list[dict], policy: dict | None = None) -> Path | None:
    """把本次放行记录追加到 <project>/_整理记录/授权记录.csv，跨机交接可回查。"""
    pol = policy if isinstance(policy, dict) else load_policy()
    if not pol.get("record_trace", True) or not rows:
        return None
    try:
        d = Path(project_dir) / "_整理记录"
        d.mkdir(parents=True, exist_ok=True)
        f = d / "授权记录.csv"
        new = not f.is_file()
        with f.open("a", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(["时间", "素材", "外部素材", "策略模式", "判定", "依据"])
            for r in rows:
                w.writerow([datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            r.get("source", ""), "是" if r.get("external") else "否",
                            r.get("mode", ""), r.get("result", ""), r.get("note", "")])
        return f
    except OSError:
        return None


def describe(policy: dict | None = None, mode: str | None = None) -> str:
    """一行人类可读说明，给日志、报告与员工提示用。"""
    pol = policy if isinstance(policy, dict) else load_policy()
    m = mode or effective_mode(pol)
    if m == "trusted_local":
        return "授权策略：内部自有素材免逐条确认（仍留痕），线上素材照旧查许可"
    if m == "strict":
        return "授权策略：严格模式，所有素材必须逐条确认授权"
    return "授权策略：逐条确认（unknown 会被拦）"


if __name__ == "__main__":  # 便于手工自检
    import sys
    pol = load_policy()
    print(json.dumps(pol, ensure_ascii=False, indent=2))
    print(describe(pol))
    if len(sys.argv) > 1:
        for s in sys.argv[1:]:
            st, tr = resolve(s, "unknown", pol)
            print(f"{s} -> {st}  {tr.get('by')}")
