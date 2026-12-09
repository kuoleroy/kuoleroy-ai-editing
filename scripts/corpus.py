"""三层语料：L1 规则 / L2 科室自增长 / L3 AI 现场标注（CORPUS_V1）。

## 三层各管什么

| 层 | 谁提供 | 落到哪 | 特点 |
|---|---|---|---|
| **L1 本地规则** | 脚本自己 | `assets/字幕词表.txt` + jieba TF-IDF | 零依赖、零联网；词表外的新病名抽不到 |
| **L2 科室词表** | 跑过的片子自己攒 | `assets/词表/<科室>.txt` | 越跑越准；按科室分文件，互不污染 |
| **L3 AI 标注** | 会话里的 AI | `<工程目录>/ai_notes.json` | 一次就准（AI 读过全文）；**不调任何外部 API** |

## 为什么不把三层合成一个大词表

`字幕词表.txt` 是**断句**用的：一个词进了词表，字幕就绝不在它中间切。词表越杂，
越容易「为了不切某个词，把一句切在更糟的地方」。所以：

- 断句只用 `字幕词表.txt` + 科室词表（`build_subtitles --dept`，**只认 2–4 字的词**：
  字幕一行最多 11 字，长词越多可切点越少，反而憋出超长行）；
- 关键词异色的术语档是**另一条路**（`pick_highlight_words` 的 `term` 档），
  只影响染色，不影响断句，塞多少都不会把字幕切坏。

## L2 为什么按科室分表

全公司一张表跑一周就会变成几千词的大杂烩：皮肤科的「刷酸」进了消化科的片子，
断句和染色都跟着歪。按科室分文件后，消化科的表只被消化科的稿子喂，
词表规模天然有上限（`MAX_PER_DEPT`），也不会互相污染。

## L3 为什么是文件而不是接口

用户在 WorkBuddy 里跑，AI 本来就在场（有全文、有上下文），再让脚本去调一次
大模型 API 属于重复付费 + 多一个要配的 key。所以约定成**一个可编辑的 JSON**：

    {"v": 1, "dept": "内分泌科",
     "terms": ["胰岛素抵抗", "糖化血红蛋白"],
     "sentences": [3, 11],
     "sentences_text": ["所以要少吃精制糖"],
     "why": {"3": "开场钩子", "11": "否定警告"}}

- `sentences` 是字幕条序号（1 起），`sentences_text` 是句子片段（脚本按包含关系
  自己找序号）——**AI 不用数到第几条**，写原话更不容易错；
- 文件缺了 / JSON 坏了 / 字段类型不对：**一律静默退回 L1+L2**，只在报告里记一句，
  绝不因为一个可选增强把整条片卡住；
- 人也能改：剪辑觉得 AI 挑的关键句不对，直接编辑这个 JSON 再出工程即可。

## 用法

    python scripts/corpus.py --dept 内分泌科                 # 看这个科室攒了多少词
    python scripts/corpus.py --dept 通用 --add 胰岛素抵抗 糖化
    python scripts/corpus.py --check "D:/片/某条_AI剪辑"      # 校验 ai_notes.json
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SKILL = Path(__file__).resolve().parent.parent
DEPT_DIR = SKILL / "assets" / "词表"
GENERIC = "通用"
MAX_PER_DEPT = 400
AI_NOTES_NAME = "ai_notes.json"
RULE_ID = "CORPUS_V1"

_BAD_CH = re.compile(r'[\\/:*?"<>|\s]+')
_NUM_ONLY = re.compile(r"^[0-9０-９.%％]+$")
# 术语最小黑名单：这些词进术语档只会把「画面/可能」染黄，没有任何信息量。
# 与 build_full_draft._HL_TERM_STOP 同源，但这里独立维护——corpus 会被
# build_subtitles / 独立 CLI 调用，不该反过来依赖渲染脚本。
_STOP = frozenset("""
画面 有关 可能 情况 问题 时候 东西 意思 方式 方法 过程 结果 感觉 觉得
知道 看到 出现 开始 时间 地方 部分 事情 内容 状态 模式 程度 范围 原因
一会 一会儿 一下子 大家 自己 我们 你们 他们 别人 什么 怎么 这样 那样
""".split())


# ───────────────────────── 科室词表（L2） ─────────────────────────

def safe_dept(name: str) -> str:
    """科室名 → 安全文件名。「消化/肝胆」→「消化_肝胆」，空 → 通用。"""
    s = _BAD_CH.sub("_", str(name or "").strip())
    s = s.strip("._")[:40]
    return s or GENERIC


def dept_file(dept: str) -> Path:
    return DEPT_DIR / f"{safe_dept(dept)}.txt"


def clean_term(w: str) -> str:
    """能进术语档的词：2–8 字（英文术语可长些）、不是纯数字、不在黑名单。"""
    w = str(w or "").strip()
    if not (2 <= len(w) <= 8):
        return ""
    if w in _STOP or _NUM_ONLY.match(w):
        return ""
    return w


def read_word_file(path: Path) -> list[str]:
    """读一行一词的词表（兼容「空格分隔」和 # 注释），保序去重。"""
    out, seen = [], set()
    p = Path(path)
    if not p.is_file():
        return out
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        for tok in re.split(r"[\s,，、;；]+", line):
            tok = tok.strip()
            if tok and tok not in seen:
                seen.add(tok)
                out.append(tok)
    return out


def load_dept_terms(dept: str) -> set:
    """科室词表 + 通用词表。`dept` 为空/通用时只读通用表。"""
    got = set(read_word_file(dept_file(GENERIC)))
    d = safe_dept(dept)
    if d != GENERIC:
        got |= set(read_word_file(dept_file(d)))
    return got


def merge_terms(base: dict | None = None, dept_terms=None, ai_terms=None) -> dict:
    """把三层术语合成一张 {词: 权重}，**权重只用于同句排序**。

    优先级（同权重高于词表档，保证先被挑中）：
        L3 AI 标注 > L2 科室词表 > L1 jieba 抽词
    用「相对倍数」而不是绝对值：jieba 的 TF-IDF 权重是 0–1 的小数，
    不同片子的头条词权重也不一样，乘一个倍数才可比。
    """
    out = {str(k): float(v) for k, v in (base or {}).items() if str(k)}
    top = max(out.values()) if out else 1.0
    for w in (dept_terms or ()):
        w = clean_term(w)
        if w:
            out[w] = max(out.get(w, 0.0), top * 0.85)
    for w in (ai_terms or ()):
        w = clean_term(w)
        if w:
            out[w] = max(out.get(w, 0.0), top * 1.2)
    return out


def learn(dept: str, terms, source: str = "", dry_run: bool = False,
          limit: int = MAX_PER_DEPT) -> dict:
    """把本片命中的术语追加进科室词表（只增不改、带来源注释）。

    返回 {added, skipped, full, file, error}。写失败**不抛**——语料自增长
    是可选增强，绝不能因为它把出工程带崩（技能包可能是只读安装）。
    """
    path = dept_file(dept)
    have = read_word_file(path)
    have_set = set(have)
    add, skip = [], []
    for w in dict.fromkeys(str(x).strip() for x in (terms or ())):
        w2 = clean_term(w)
        if not w2 or w2 in have_set:
            continue
        add.append(w2)
        have_set.add(w2)

    room = max(0, int(limit) - len(have))
    if room <= 0:
        return {"added": [], "skipped": add, "full": True, "file": str(path), "error": ""}
    if len(add) > room:
        skip = add[room:]
        add = add[:room]
    if not add:
        return {"added": [], "skipped": skip, "full": False, "file": str(path), "error": ""}
    if dry_run:
        return {"added": add, "skipped": skip, "full": False,
                "file": str(path), "error": "", "dry_run": True}

    try:
        DEPT_DIR.mkdir(parents=True, exist_ok=True)
        new_file = not path.exists()
        # 手工编辑过的词表很可能最后一行没换行：直接 append 会把新词粘在上一行末尾
        # （「血糖胰岛素抵抗」这种脏词会一路传下去），所以先探一下末字节。
        prefix = ""
        if not new_file and path.stat().st_size > 0:
            with path.open("rb") as fh:
                try:
                    fh.seek(-1, 2)
                    if fh.read(1) not in (b"\n", b"\r"):
                        prefix = "\n"
                except OSError:
                    prefix = "\n"
        lines = []
        if new_file:
            lines += [f"# 科室词表：{safe_dept(dept)}（跑片自动累积；可手工删改）",
                      "# 一行一个词；# 开头是注释。只影响关键词染色，不影响断句。"]
        if source:
            import datetime
            day = datetime.date.today().isoformat()
            lines.append(f"# {day} 来源：{source}")
        lines += add
        with path.open("a", encoding="utf-8") as fh:
            fh.write(prefix + "\n".join(lines) + "\n")
    except OSError as exc:
        return {"added": [], "skipped": add + skip, "full": False,
                "file": str(path), "error": f"{type(exc).__name__}: {exc}"}
    return {"added": add, "skipped": skip, "full": False, "file": str(path), "error": ""}


# ───────────────────────── AI 标注（L3） ─────────────────────────

def ai_notes_path(project_dir) -> Path:
    """约定位置：工程目录下的 ai_notes.json（和 逐字稿.txt 放一起，人一眼能找到）。"""
    return Path(project_dir) / AI_NOTES_NAME


def load_ai_notes(path) -> dict:
    """读 AI 标注。**永不抛异常**：坏文件退化成空标注 + error 字段。"""
    out = {"path": str(path), "found": False, "terms": [], "sentences": [],
           "sentences_text": [], "dept": "", "why": {}, "error": ""}
    p = Path(path)
    if not p.is_file():
        return out
    out["found"] = True
    try:
        raw = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"JSON 读不了：{type(exc).__name__}: {exc}"
        return out
    if not isinstance(raw, dict):
        out["error"] = "顶层不是对象（应形如 {\"terms\": [...], \"sentences\": [...]}）"
        return out

    terms = raw.get("terms") or raw.get("术语") or []
    if isinstance(terms, str):
        terms = re.split(r"[\s,，、;；]+", terms)
    if isinstance(terms, list):
        out["terms"] = [w for w in (clean_term(t) for t in terms) if w]

    ss = raw.get("sentences") or raw.get("关键句") or []
    if isinstance(ss, (int, str)):
        ss = [ss]
    if isinstance(ss, list):
        for x in ss:
            try:
                n = int(x)
            except (TypeError, ValueError):
                continue
            if n > 0:
                out["sentences"].append(n)
    out["sentences"] = list(dict.fromkeys(out["sentences"]))

    st = raw.get("sentences_text") or raw.get("关键句文本") or []
    if isinstance(st, str):
        st = [st]
    if isinstance(st, list):
        out["sentences_text"] = [str(x).strip() for x in st if str(x).strip()]

    out["dept"] = str(raw.get("dept") or raw.get("科室") or "").strip()
    why = raw.get("why") or {}
    if isinstance(why, dict):
        out["why"] = {str(k): str(v) for k, v in why.items()}
    return out


def match_text_sentences(texts, needles) -> tuple:
    """句子片段 → 字幕条序号（1 起）。返回 (命中的序号列表, 没匹配上的片段)。

    AI 写原话比数序号可靠得多，所以两条路都支持：能写序号就写序号，
    不想数就让脚本按「字幕里包含这段字」自己找。一条字幕只被认领一次。
    """
    hits, miss = [], []
    for raw in (needles or ()):
        needle = str(raw or "").strip()
        if not needle:
            continue
        found = 0
        for i, t in enumerate(texts, 1):
            if i in hits:
                continue
            if needle in str(t or ""):
                hits.append(i)
                found = i
                break
        if not found:
            miss.append(needle)
    return hits, miss


# ───────────────────────── CLI（排障用，流程不依赖） ─────────────────────────

def _main(argv=None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="科室词表 / AI 标注查看与校验（CORPUS_V1）")
    ap.add_argument("--dept", default="", help="科室名（缺省看通用表）")
    ap.add_argument("--add", nargs="*", default=None, help="手工加词到该科室词表")
    ap.add_argument("--source", default="手工", help="来源说明（写进注释行）")
    ap.add_argument("--check", default="", help="校验某个工程目录的 ai_notes.json")
    args = ap.parse_args(argv)

    if args.check:
        p = ai_notes_path(args.check)
        got = load_ai_notes(p)
        print(f"[{RULE_ID}] {p}")
        if not got["found"]:
            print("  没找到（可选文件；缺了自动退回 L1+L2）")
            return 0
        if got["error"]:
            print(f"  ✗ {got['error']}")
            return 2
        print(f"  ✓ 术语 {len(got['terms'])} 个：{'、'.join(got['terms'][:12]) or '无'}")
        print(f"  ✓ 关键句 {len(got['sentences'])} 条：{got['sentences'][:12] or '无'}")
        if got["sentences_text"]:
            print(f"  ✓ 关键句文本 {len(got['sentences_text'])} 条（按包含关系匹配）")
        if got["dept"]:
            print(f"  ✓ 科室：{got['dept']}")
        return 0

    if args.add is not None:
        r = learn(args.dept, args.add, source=args.source)
        if r["error"]:
            print(f"写不进去：{r['error']}")
            return 2
        print(f"新增 {len(r['added'])} 个 → {r['file']}"
              + (f"（已满 {MAX_PER_DEPT}，{len(r['skipped'])} 个没写）" if r["full"] else ""))

    terms = read_word_file(dept_file(args.dept))
    print(f"[{RULE_ID}] {dept_file(args.dept)}：{len(terms)} 个词")
    if terms:
        print("  " + "、".join(terms[:30]) + ("…" if len(terms) > 30 else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
