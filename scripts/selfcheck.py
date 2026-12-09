#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发版自检（`SELF_CHECK_V1`）——把「人工复验清单」变成一条命令。

为什么需要它
------------
第三方审查连续两轮都抓到同一个问题：**CHANGELOG 已经写了新版本，三个标题行却还停在旧版本**
（v2.47→v2.53、v2.53→v2.54）。这不是手误，是流程缺口——升版时只 append 了 CHANGELOG 内容，
没有任何东西会提醒「标题也得改」。

同一个缺口还造成过：文档写"90 项自测"实际 93、"34 个脚本"实际 42。
这类不一致不影响出片，但会让人按文档核对时以为装错了。

这个脚本把这些检查固化成命令，**发版前必须跑通**：
  python scripts/selfcheck.py

退出码：0 全过 / 1 有 FAIL（WARN 不算失败）。
"""
import json
import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
CHANGELOG = ROOT / "references" / "CHANGELOG.md"
SKILL = ROOT / "SKILL.md"
README = ROOT / "先读我.txt"
INSTALL_DOC = ROOT / "assets" / "安装与分发说明.md"

results = []


def add(name: str, ok: bool, detail: str, warn_only: bool = False):
    results.append({"name": name, "ok": bool(ok), "detail": detail,
                    "level": "WARN" if (warn_only and not ok) else ("PASS" if ok else "FAIL")})


def latest_changelog_version() -> str:
    """CHANGELOG 里最靠前的 `### vX.Y` 就是当前版本。"""
    if not CHANGELOG.is_file():
        return ""
    last = ""
    for line in CHANGELOG.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"^###\s+v(\d+\.\d+(?:\.\d+)?)", line.strip())
        if m:
            last = m.group(1)      # 文件是正序，最新条目在末尾
    return last


def check_version():
    """三处标题必须等于 CHANGELOG 最新版本——这是连续两轮被抓的那条。"""
    want = latest_changelog_version()
    if not want:
        add("版本一致性", False, "CHANGELOG 里没找到 `### vX.Y` 条目")
        return
    found = []
    sk_lines = (SKILL.read_text(encoding="utf-8", errors="replace").splitlines()[:12]
                if SKILL.is_file() else [])
    m = next((re.search(r"[（(]v(\d+\.\d+(?:\.\d+)?)[）)]", l) for l in sk_lines
              if re.search(r"[（(]v\d+\.\d+[）)]", l)), None)
    found.append(("SKILL.md", m.group(1) if m else ""))
    rd = README.read_text(encoding="utf-8", errors="replace").splitlines()[:1] if README.is_file() else [""]
    m2 = re.search(r"v(\d+\.\d+(?:\.\d+)?)", rd[0] if rd else "")
    found.append(("先读我.txt", m2.group(1) if m2 else ""))
    cl = CHANGELOG.read_text(encoding="utf-8", errors="replace").splitlines()[:1] if CHANGELOG.is_file() else [""]
    m3 = re.search(r"→\s*v(\d+\.\d+(?:\.\d+)?)", cl[0] if cl else "")
    found.append(("CHANGELOG.md:1", m3.group(1) if m3 else ""))
    bad = [f"{n}={v or '未找到'}（应 {want}）" for n, v in found if v != want]
    add("版本一致性", not bad,
        f"三处均 {want}" if not bad else " ｜ ".join(bad))


def check_script_count():
    """文档里的脚本数要与实际文件数一致。"""
    n = len(list(SCRIPTS.glob("*.py")))
    if not INSTALL_DOC.is_file():
        add("脚本数", True, f"实际 {n}（无安装说明可查）", warn_only=True)
        return
    txt = INSTALL_DOC.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"(\d+)\s*个脚本", txt)
    doc_n = int(m.group(1)) if m else None
    if doc_n is None:
        add("脚本数", True, f"实际 {n}（文档未写数字）", warn_only=True)
        return
    add("脚本数", doc_n == n, f"文档 {doc_n} / 实际 {n}")


def check_selftest_count():
    """文档里的自测项数必须与 selftest.py 一致。

    以前只看「结论：N/N」和「回归自测 N 项」，漏掉两种真实写法：
      · 反引号包着的 `` `57/57 通过` ``（没有「结论」前缀）
      · 「57 项回归」这种倒装
    2026-11-21 审查：安装说明里一个 `57/57` 躺了好几版没人发现，就是因为正则眼瞎。
    现在两种都认，且同一份文档里出现多个不同数字也判 FAIL（说明改漏了某处）。
    """
    st = SCRIPTS / "selftest.py"
    if not st.is_file():
        add("自测数", True, "无 selftest.py", warn_only=True)
        return
    n = len(re.findall(r"^\s*\(\"\d+\s", st.read_text(encoding="utf-8", errors="replace"), re.M))
    pat = re.compile(r"结论[:：]?\s*`?(\d+)\s*/\s*(\d+)`?"
                     r"|回归自测\s*(\d+)\s*项"
                     r"|(\d+)\s*项回归")
    bad = []
    for p in (README, INSTALL_DOC):
        if not p.is_file():
            continue
        vals, mismatch = [], []
        # 逐行扫，跳过历史变更段落：安装说明里写着「从 52 项加到 53 项」「当时 11 项」
        # 这类记录，是**当时的**事实，不该跟着现在改
        text = "\n".join(ln for ln in p.read_text(encoding="utf-8", errors="replace").splitlines()
                         if not re.search(r"变更|当时|加到|历史", ln))
        for m in pat.finditer(text):
            if m.group(2):
                x, y = int(m.group(1)), int(m.group(2))
                if x != y:
                    mismatch.append(f"{x}/{y}")
                vals.append(x)
            else:
                vals.append(int(m.group(3) or m.group(4)))
        uniq = sorted(set(vals))
        if uniq and uniq != [n]:
            bad.append(f"{p.name} 写 {'、'.join(str(v) for v in uniq)}")
        if mismatch:
            bad.append(f"{p.name} 分子分母不一致 {'、'.join(mismatch)}")
    add("自测数", not bad, f"实际 {n} 项" + ("" if not bad else " ｜ " + "；".join(bad)))


def check_tls():
    """CERT_NONE 只许出现在 insecure 分支里。"""
    hits = []
    for p in SCRIPTS.glob("*.py"):
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        for i, line in enumerate(lines):
            if "CERT_NONE" not in line or line.strip().startswith("#"):
                continue
            window = "\n".join(lines[max(0, i - 6):i + 1])
            if "if insecure" not in window and "insecure" not in window:
                hits.append(f"{p.name}:{i + 1}")
    add("TLS 校验", not hits, "均在 insecure 开关内" if not hits else "无条件降级：" + "、".join(hits))


def check_subprocess():
    """不许 shell=True / os.system / eval。"""
    hits = []
    for p in SCRIPTS.glob("*.py"):
        if p.name == "selfcheck.py":       # 本文件本身含这些字面量作检测用
            continue
        t = p.read_text(encoding="utf-8", errors="replace")
        for pat in ("shell=True", "os.system(", " eval(", "eval("):
            if pat in t:
                hits.append(f"{p.name}:{pat.strip()}")
    add("子进程安全", not hits, "无 shell=True/os.system/eval" if not hits else "、".join(hits[:5]))


def check_drag_structure():
    """草稿结构兜底不能退化（DRAG_STRUCT_V1）。

    2026-11-23 同事报「插入素材轨拖不动」：那份草稿的片段只有 14 个字段、materials 只有 8 个类目，
    剪映不认它是可编辑片段。补到 26 字段 / 46 类目后立刻能拖。这道检查防止有人「精简」字段表
    或摘掉构建脚本里的兜底，把拖不动的草稿又发出去。
    """
    dg = SCRIPTS / "diagnose_drag.py"
    bf = SCRIPTS / "build_full_draft.py"
    if not dg.is_file():
        add("草稿结构", False, "缺 scripts/diagnose_drag.py")
        return
    src = dg.read_text(encoding="utf-8", errors="replace")
    sys.path.insert(0, str(SCRIPTS))
    try:
        import importlib

        m = importlib.import_module("diagnose_drag")
    except Exception as exc:  # noqa: BLE001
        add("草稿结构", False, f"导入 diagnose_drag 失败：{type(exc).__name__}: {exc}")
        return
    problems = []
    n_seg, n_cat = len(m.SEGMENT_DEFAULTS), len(m.MATERIAL_CATEGORIES)
    if n_seg < 15:
        problems.append(f"片段字段只有 {n_seg} 个（应 ≥15）")
    if n_cat < 46:
        problems.append(f"materials 类目只有 {n_cat} 个（应 ≥46）")
    for key in ("track_attribute", "track_render_index", "visible", "last_nonzero_volume"):
        if key not in m.SEGMENT_DEFAULTS:
            problems.append(f"字段表缺 {key}（剪映靠它判断轨道身份与音量）")
    if "--fix" not in src:
        problems.append("diagnose_drag 没有 --fix 入口")
    if not bf.is_file():
        problems.append("缺 build_full_draft.py")
    elif "DRAG_STRUCT_V1" not in bf.read_text(encoding="utf-8", errors="replace"):
        problems.append("build_full_draft.py 没有 DRAG_STRUCT_V1 结构兜底")
    add("草稿结构", not problems,
        f"字段 {n_seg} 项 / 类目 {n_cat} 项 / 兜底在" if not problems else "；".join(problems))


def check_references():
    """SKILL.md 里引用的 references/ assets/ 文件都要真实存在。"""
    if not SKILL.is_file():
        add("引用完整性", False, "缺 SKILL.md")
        return
    txt = SKILL.read_text(encoding="utf-8", errors="replace")
    missing = []
    for m in re.finditer(r"`((?:references|assets)/[^`\s]+)`", txt):
        rel = m.group(1).rstrip("，。、）")
        # 两类天然不存在、不该算缺：
        #   ① 占位符（`assets/词表/<科室>.txt`、`*.json`）——括号/星号是给人看的模板；
        #   ② 运行时目录（`assets/_local/...`）——首次开跑才建，装完就有。
        if "<" in rel or "*" in rel or "_local/" in rel:
            continue
        if not (ROOT / rel).exists():
            missing.append(rel)
    add("引用完整性", not missing, "引用文件齐全" if not missing else "缺：" + "、".join(sorted(set(missing))[:5]))


def check_paths():
    """文档里不许出现 `python scripts/`（应统一 <SKILL_DIR>/scripts/）。"""
    bad = []
    _files = set(list(ROOT.glob("*.md")) + list(ROOT.glob("*.txt"))
                 + list((ROOT / "references").glob("*.md"))
                 + list((ROOT / "assets").glob("*.md")))   # assets 以前漏扫，残留过旧路径
    for p in sorted(_files):
        if p.name == "CHANGELOG.md":
            continue
        for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if "python scripts/" in line:
                bad.append(f"{p.name}:{i}")
    add("路径一致性", not bad, "统一 <SKILL_DIR>/scripts/" if not bad else "、".join(bad[:5]))


def check_eol():
    """行尾统一：混用会让 diff 把整文件算成变更，掩盖真实改动。"""
    crlf = lf = 0
    offenders = []
    _files = set(list(SCRIPTS.glob("*.py")) + list(ROOT.glob("*.md")) + list(ROOT.glob("*.txt"))
                 + list((ROOT / "references").glob("*.md")) + list((ROOT / "assets").glob("*.md")))
    for p in sorted(_files):
        b = p.read_bytes()
        if b"\r\n" in b:
            crlf += 1
            offenders.append(p.name)
        else:
            lf += 1
    add("行尾一致", not (crlf and lf),
        f"CRLF {crlf} / LF {lf}" + ("" if not (crlf and lf) else f"（CRLF: {', '.join(offenders[:4])}…）"))


def check_pycache():
    bad = [str(p) for p in ROOT.rglob("__pycache__")] + [str(p) for p in ROOT.rglob("*.pyc")]
    add("无编译缓存", not bad, "干净" if not bad else f"{len(bad)} 处")


def check_redlines():
    """八条红线必须还在——防止整理文档时误删。"""
    if not SKILL.is_file():
        add("八条红线", False, "缺 SKILL.md")
        return
    t = SKILL.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"## 八条红线.*?(?=\n## |\Z)", t, re.S)
    n = len(re.findall(r"^\s*\d+\.\s", m.group(0), re.M)) if m else 0
    add("八条红线", n == 8, f"检出 {n} 条")


def check_stdout_utf8():
    """所有出输出的脚本都必须把 stdout/stderr 重配成 UTF-8。

    GBK 控制台下不重配会两类故障：含 emoji 的直接 UnicodeEncodeError，
    只含中文的虽然不崩、但按 GBK 吐字节，父进程按 UTF-8 解就是乱码。
    """
    missing = [p.name for p in sorted(SCRIPTS.glob("*.py"))
               if "print(" in p.read_text(encoding="utf-8", errors="replace")
               and "sys.stdout.reconfigure" not in p.read_text(encoding="utf-8", errors="replace")]
    add("统一 UTF-8 输出", not missing,
        "全部已重配" if not missing else f"未重配 {len(missing)} 个：" + "、".join(missing[:6]))


def check_subprocess_encoding():
    """`text=True` 必须同时给 encoding，否则按 locale（中文 Windows=GBK）解码。"""
    import ast
    bad = []
    for p in sorted(SCRIPTS.glob("*.py")):
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            if name not in ("run", "Popen", "check_output", "call"):
                continue
            kw = {k.arg for k in node.keywords}
            if "text" in kw and "encoding" not in kw:
                bad.append(f"{p.name}:{node.lineno}")
    add("子进程解码", not bad,
        "均显式 UTF-8" if not bad else "缺 encoding：" + "、".join(bad[:6]))


def main() -> int:
    print(f"发版自检  {ROOT}\n")
    for fn in (check_version, check_script_count, check_selftest_count, check_tls,
               check_subprocess, check_drag_structure, check_references, check_paths, check_eol,
               check_pycache, check_redlines, check_stdout_utf8, check_subprocess_encoding):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - 单项检查崩了不该让整轮失败
            add(fn.__name__, False, f"{type(exc).__name__}: {exc}")

    icon = {"PASS": "✅", "WARN": "⚠️ ", "FAIL": "❌"}
    for r in results:
        print(f"  {icon.get(r['level'], '?')} {r['name']:10s} {r['detail']}")

    n_fail = sum(1 for r in results if r["level"] == "FAIL")
    n_warn = sum(1 for r in results if r["level"] == "WARN")
    print(f"\n结果：{len(results) - n_fail - n_warn} 通过 / {n_warn} 警告 / {n_fail} 失败")
    if n_fail:
        print("发版前必须清零失败项。")
    print(json.dumps({"version": "SELF_CHECK_V1", "failed": n_fail, "warn": n_warn,
                      "results": results}, ensure_ascii=False))
    return 0 if n_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
