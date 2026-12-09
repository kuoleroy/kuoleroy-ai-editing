#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""繁简归一 zh —— 只准用简体（ZH_T2S_V1）。

公司交付一律简体：字幕、顶标题、贴纸、任务单都只写简体。
繁体从哪来的？两处，都不是人能盯住的：

  1) ASR 偶尔吐繁体。实测乙医生那批「個 / 這 / 時」混着出，
     逐字稿是简体、ASR 是繁体，字符匹配率就虚低（实测有一条掉到 0.766），
     于是「能剪」被判成「待确认」。
  2) 编导的 docx 从别处粘过来，偶尔带繁体。

更麻烦的是它不报错：字幕出成繁体照样能渲染，只有观众看得出。
所以这里做两件事——转换（to_simplified）+ 检出（traditional_chars），
后者接进 build_subtitles 的质检和 qc_delivery 的交付检查，繁体混进去直接判 FAIL。

字典
----------------------------------------------------------------
assets/繁简字典/ 下是 OpenCC（Apache-2.0）的原始表，纯文本、零依赖：
  TSCharacters.txt  繁→简单字 5062 条
  TSPhrases.txt     繁→简词组 505 条（处理「一目瞭然」这类要按词判的）

为什么不用 pip 装 opencc / zhconv
----------------------------------------------------------------
技能包要在同事机器上双击就跑，不能要求编译环境或联网 pip。
两张纯文本表读成 dict 就够，包只大 117KB。

一条保守规则（重要）
----------------------------------------------------------------
表里有 997 条是「该字在简体里也合法」，写成多值或把自己也列进去，例如：
    乾 → 干 乾        藉 → 藉 借        麵 → 面 麺
这类字**一律不换**。全部照第一个值替换会把「慰藉」改成「慰借」、
把「乾隆」改成「干隆」——比繁体更糟，而且同样不报错。
只有「简体里根本没有这个字」的 3151 条才替换（個→个、這→这、時→时）。
多字词走词组表，优先级高于单字。

用法
----------------------------------------------------------------
    python zh.py --text "醫師說這時間"              # 看转换结果
    python zh.py --file 文案.txt --out 文案-简.txt  # 转文件
    python zh.py --check 字幕.srt                    # 有繁体退出码 2（给门禁用）
    python zh.py --check --words 逐字稿.json         # 查词级时间戳
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
DICT_DIR = SKILL / "assets" / "繁简字典"

VERSION = "ZH_T2S_V1"
CHAR_DICT = DICT_DIR / "TSCharacters.txt"
PHRASE_DICT = DICT_DIR / "TSPhrases.txt"

_char: dict | None = None      # 繁体字 -> 简体字（只含「简体里没有」的）
_phrase: dict | None = None    # 繁体词 -> 简体词
_max_phrase = 1


def _read_pairs(path: Path) -> list:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        key = parts[0].strip()
        vals = parts[1].split()
        if key:
            out.append((key, vals))
    return out


def load_maps() -> tuple:
    """读两张表，返回 (单字表, 词组表)。失败返回空表 —— 宁可只做检出，也不让整条链路崩。"""
    global _char, _phrase, _max_phrase
    if _char is not None and _phrase is not None:
        return _char, _phrase

    char = {}
    for key, vals in _read_pairs(CHAR_DICT):
        if len(key) != 1 or not vals:
            continue
        # 该字在简体里也合法（多值或把自己列进去）→ 不动。见文件头「一条保守规则」。
        if key in vals:
            continue
        target = vals[0]
        if target != key:
            char[key] = target

    phrase = {}
    for key, vals in _read_pairs(PHRASE_DICT):
        if len(key) < 2 or not vals:
            continue
        target = vals[0]
        if target != key:
            phrase[key] = target

    _char, _phrase = char, phrase
    _max_phrase = max((len(k) for k in phrase), default=1)
    return _char, _phrase


def to_simplified(text: str) -> str:
    """繁体转简体。词组优先、单字兜底；原本就是简体时原样返回。"""
    if not text:
        return text
    char, phrase = load_maps()
    if not char and not phrase:
        return text
    out = []
    i, n = 0, len(text)
    while i < n:
        hit = None
        if phrase:
            for size in range(min(_max_phrase, n - i), 1, -1):
                target = phrase.get(text[i:i + size])
                if target:
                    hit = (size, target)
                    break
        if hit:
            out.append(hit[1])
            i += hit[0]
            continue
        ch = text[i]
        out.append(char.get(ch, ch))
        i += 1
    return "".join(out)


def traditional_chars(text: str) -> dict:
    """找出文本里所有该换的字 -> 该换成什么。返回 {} 表示已经是纯简体。"""
    if not text:
        return {}
    char, phrase = load_maps()
    found = {}
    for ch in text:
        if ch in char:
            found[ch] = char[ch]
    if phrase:
        for key in phrase:
            if key in text:
                for ch in key:
                    found.setdefault(ch, char.get(ch, ch))
    return found


def is_simplified(text: str) -> bool:
    return not traditional_chars(text)


def diff(text: str) -> list:
    """逐条列出差异 [(原, 改)]，去重保序 —— 报告里给人看的。"""
    pairs, seen = [], set()
    for ch, target in traditional_chars(text).items():
        if (ch, target) not in seen:
            seen.add((ch, target))
            pairs.append((ch, target))
    return pairs


def normalize_words(words, phrase: bool = False) -> tuple:
    """把 [{word,start,end}] 里的 word 归一。返回 (新列表, 改了几个词)。

    默认**只按单字**转（1:1，一个字换一个字），因为词级时间戳后面会按字数均分到每个字上，
    改字数就把时间轴搞偏了。要词组级转换先想清楚这一点。
    """
    if not words:
        return words, 0
    changed = 0
    out = []
    for w in words:
        if not isinstance(w, dict):
            out.append(w)
            continue
        raw = str(w.get("word", ""))
        fixed = to_simplified(raw) if phrase else "".join(to_simplified(c) for c in raw)
        if fixed != raw:
            changed += 1
            w = dict(w)
            w["word"] = fixed
            w["word_raw"] = raw
        out.append(w)
    return out, changed


# ---------------------------------------------------------------- 自检 / 命令行

_PATHISH_KEYS = {"path", "file", "files", "src", "source", "dir", "folder", "out", "outdir",
                 "video", "video_path", "draft_dir", "draft", "mp4", "asset", "asset_path",
                 "effect_id", "resource_id", "id", "name", "file_name", "filename"}


def _looks_like_path(s: str) -> bool:
    if len(s) > 1 and (s[0] in "/." or (len(s) > 2 and s[1] == ":")):
        return True
    if any(sep in s for sep in ("/", "\\")):
        return True
    low = s.lower()
    return any(low.endswith(ext) for ext in (".mp4", ".mov", ".mkv", ".jpg", ".jpeg", ".png",
                                             ".webp", ".mp3", ".wav", ".json", ".txt", ".srt",
                                             ".ass", ".docx", ".xlsx", ".zip"))


def normalize_obj(obj, count: list | None = None):
    """递归把结构里所有字符串归一（任务单这种深嵌套 JSON）。

    返回 (新结构, 改了多少个字)。任务单里的顶标题、免责、贴纸文案会直接写进工程，
    带繁体就是成片带繁体 —— 在这里一次性转掉，比逐个字段找稳妥。

    **路径和 id 一律跳过**：文件路径里带繁体（医生名字常见）改了就找不到文件，
    effect_id / resource_id 是剪映的键，改了草稿直接废。
    """
    if count is None:
        count = [0]

    def walk(node, key=""):
        if isinstance(node, str):
            if key.lower() in _PATHISH_KEYS or _looks_like_path(node):
                return node
            fixed = to_simplified(node)
            if fixed != node:
                count[0] += 1
            return fixed
        if isinstance(node, list):
            return [walk(x, key) for x in node]
        if isinstance(node, dict):
            return {k: walk(v, str(k)) for k, v in node.items()}
        return node

    return walk(obj), count[0]


def _selftest() -> int:
    cases = [
        ("醫師說這時間", "医师说这时间"),
        ("個 這 時 間 說 們 來 對 開 樣 裡 後 發 現 當 經 過 還 沒",
         "个 这 时 间 说 们 来 对 开 样 里 后 发 现 当 经 过 还 没"),
        ("一目瞭然", "一目了然"),          # 词组表生效
        ("慰藉", "慰藉"),                  # 简体里也合法，不许改
        ("乾隆", "乾隆"),
        ("血糖控制得不錯，餐後兩小時測一次。", "血糖控制得不错，餐后两小时测一次。"),
        ("", ""),
    ]
    bad = []
    for src, want in cases:
        got = to_simplified(src)
        if got != want:
            bad.append((src, want, got))
    # 检出：繁体必须被认出来，纯简体不许误报
    if is_simplified("醫師說"):
        bad.append(("医师说", "应判为繁体", "判成简体"))
    if not is_simplified("医生说这个时间"):
        bad.append(("医生说这个时间", "应判为简体", "判成繁体"))
    if traditional_chars("慰藉") != {}:
        bad.append(("慰藉", "不该报繁体", str(traditional_chars("慰藉"))))
    for src, want, got in bad:
        print(f"FAIL {src!r} 期望 {want!r} 实际 {got!r}")
    if bad:
        return 1
    char, phrase = load_maps()
    print(json.dumps({"ok": True, "version": VERSION, "单字": len(char), "词组": len(phrase),
                      "用例": len(cases)}, ensure_ascii=False))
    return 0


def _check_paths(paths) -> dict:
    """文件级检出：支持 .txt/.srt/.ass/.json（json 只扫 word/文本字段）。"""
    bad = {}
    for p in paths:
        f = Path(p).expanduser()
        if not f.is_file():
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        pairs = diff(text)
        if pairs:
            bad[str(f)] = pairs[:20]
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description=f"繁简归一 {VERSION}：只准用简体")
    ap.add_argument("--text", default="", help="直接给一段文本")
    ap.add_argument("--file", default="", help="读文件转换")
    ap.add_argument("--out", default="", help="转换结果写到哪（不给就打印）")
    ap.add_argument("--check", nargs="*", default=None,
                    help="只检出模式：列出文件里的繁体，有则退出码 2")
    ap.add_argument("--words", default="", help="词级时间戳 JSON，配合 --check 或 --fix")
    ap.add_argument("--fix", default="", help="把词级时间戳 JSON 里的繁体就地改成简体")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        return _selftest()

    if args.check is not None:
        bad = _check_paths(args.check)
        if args.words:
            data = json.loads(Path(args.words).expanduser().read_text(encoding="utf-8"))
            items = data.get("words") if isinstance(data, dict) else data
            pairs = {}
            for w in (items or []):
                for ch, t in traditional_chars(str(w.get("word", ""))).items():
                    pairs[ch] = t
            if pairs:
                bad[args.words] = list(pairs.items())[:20]
        print(json.dumps({"ok": not bad, "version": VERSION,
                          "traditional": bad,
                          "note": "有繁体即退出码 2；用 --fix（逐字稿）或直接转换源文件"},
                         ensure_ascii=False, indent=1))
        return 2 if bad else 0

    if args.fix:
        f = Path(args.fix).expanduser()
        data = json.loads(f.read_text(encoding="utf-8"))
        items = data.get("words") if isinstance(data, dict) else data
        fixed, n = normalize_words(items)
        if isinstance(data, dict):
            data["words"] = fixed
            data["zh"] = {"version": VERSION, "converted": n}
        else:
            data = fixed
        f.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"ok": True, "converted": n, "file": str(f)}, ensure_ascii=False))
        return 0

    if args.text or args.file:
        src = args.text or Path(args.file).expanduser().read_text(encoding="utf-8", errors="replace")
        out = to_simplified(src)
        if args.out:
            Path(args.out).expanduser().write_text(out, encoding="utf-8")
            print(json.dumps({"ok": True, "changed": out != src, "file": args.out,
                              "diff": diff(src)}, ensure_ascii=False))
        else:
            print(json.dumps({"ok": True, "changed": out != src, "text": out,
                              "diff": diff(src)}, ensure_ascii=False))
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
