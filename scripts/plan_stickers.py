#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三源贴纸合并规划（`STICKER_MERGE_V1`）—— 剪映原生 + OpenMoji + Windows emoji 混着用。

为什么要合并
------------
三个来源各有短板，单用哪一个都不够：
  - 剪映原生：最好看、可双击换，但**必须有剪映缓存/清单**，题材也有限
  - OpenMoji：语义全（4000+），但要联网下载
  - Windows emoji：离线、彩色、几千个，但风格是系统 emoji，不如原生精致

用户要求三者一起用。工程层本来就能混：`build_full_draft` 见 `resource_id` 走
`TrackType.sticker` 原生轨，见 `file` 走普通视频轨「贴纸PNG」，两条轨共存没问题。
所以这里只负责**把三个来源合成一份 stickers 配置**。

分派规则
--------
1. 按句子里的语义关键词定"要什么贴纸"（警示/重点/肯定/否定/序号/身体/食物…）
2. 有剪映原生命中 → 优先用它（可双击换，员工最省事）
3. 没有命中 → 用本地 emoji（Windows 优先，离线；OpenMoji 有就用）
4. 同一条片里来源交替，避免"整条全是 emoji"或"整条全是一种风格"

用法
----
  python scripts/plan_stickers.py --script 文案.txt --duration 60 \
      --native assets/贴纸库.json --emoji-dir "D:/work/素材/贴纸_windows" \
      --out 输出/贴纸配置.json
"""
import argparse
import json
import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# 语义 → emoji 字符（Windows/OpenMoji 都是这套码点，只看渲染出来的文件）
# 贴纸显示尺寸（占画布比例）。
# 用户 2026-11-26：「贴纸怎么又开始覆盖人脸了」。0.5 = 半屏宽，而 avoid_faces 里
# 贴纸半径按 0.55*scale 估算 → 0.275 画面高、直径 55%，竖屏半身口播里脸就占上部 40%，
# 这个尺寸无论挪到哪都会压脸（实测 13 个里 6 个只能放弃、剩下 7 个挪完仍压）。
# 贴纸尺寸统一由 builder/constants.py 提供（计划器与构建器共用同一个值，
# 免得一边写 0.22、另一边又按旧逻辑抬到 0.5）。
try:
    from builder.constants import STICKER_SCALE  # noqa: F401
except Exception:  # noqa: BLE001 - 单独拷出去用时兜底
    STICKER_SCALE = 0.26   # 与 builder/constants.py 保持一致（实测 0.30 起全部压脸）

SEMANTIC = [
    ("警示", ["注意", "警惕", "危险", "小心", "切记", "千万别", "严重", "不能"], ["❗", "⚠️", "🚨", "⛔"]),
    ("重点", ["重点", "关键", "记住", "核心", "一定", "必须", "最重要"], ["💡", "📌", "📝"]),
    ("肯定", ["有用", "有效", "可以", "建议", "好处", "正确"], ["✅", "👍", "💯"]),
    ("否定", ["不要", "别再", "错误", "误区", "别信", "不靠谱"], ["❌", "⛔"]),
    ("身体", ["肝", "肾", "胃", "脾", "心", "肺", "血管", "血糖", "血脂", "肠"], ["🧠", "❤️", "🫀", "🫁"]),
    ("食物", ["吃", "喝", "食物", "饮食", "水果", "蔬菜", "汤", "茶"], ["🍚", "🥬", "🍎", "🍵"]),
    ("时间", ["每天", "早上", "晚上", "睡前", "坚持", "一周", "一个月"], ["⏰", "🌙", "📅"]),
    ("动作", ["运动", "散步", "睡觉", "戒烟", "戒酒", "按摩"], ["🏃", "💤", "🚭"]),
    ("医疗", ["检查", "医院", "药", "治疗", "医生", "挂号"], ["💊", "🏥", "🩺"]),
]
SEQ = [(["第一", "首先", "一是"], "1️⃣"), (["第二", "其次", "二是"], "2️⃣"),
       (["第三", "最后", "三是"], "3️⃣")]

# 剪映贴纸名是中文（「引导重点-三色向下箭头符号」），不可能含 emoji 字符，
# 所以要按关键词把语义组映射到原生贴纸名，否则命中率极低、整条全靠 emoji。
GROUP_KEYWORDS = {
    "警示": ["警示", "警告", "注意", "感叹", "别", "错", "叉"],
    "重点": ["重点", "强调", "箭头", "提示", "标记", "指向", "划线"],
    "肯定": ["对勾", "正确", "赞", "棒", "好", "yes", "ok"],
    "否定": ["错", "禁止", "叉", "no"],
    # 「心/肝/肾」单字会命中「心动」「心有热爱」这类情感词，改成带后缀的器官词
    "身体": ["肾脏", "护肾", "养肾", "肝脏", "护肝", "养肝", "脾胃", "胃病", "心脏",
             "护心", "肺部", "血管", "血糖", "血脂", "肠道", "器官"],
    "食物": ["食物", "水果", "蔬菜", "茶", "饭", "吃", "喝", "餐"],
    "时间": ["时间", "闹钟", "日历", "提醒", "每天", "每晚"],
    "动作": ["运动", "跑", "走", "睡", "戒", "按摩"],
    "医疗": ["医疗", "医院", "药", "医生", "检查", "听诊"],
    "序号": ["1", "2", "3", "一", "二", "三", "序", "步骤"],
    "强调": ["重点", "强调", "爆炸", "闪", "星", "火"],
}

EMOJI_BY_CHAR = {}   # 字符 → 文件路径


def index_emoji_dirs(dirs: list) -> dict:
    """把贴纸目录里的 PNG 按「字符」建索引：文件名形如 警示_2757.png / 重点_1F4A1.png。"""
    idx = {}
    for d in dirs:
        root = Path(d).expanduser()
        if not root.is_dir():
            continue
        reg = root / "贴纸登记表_windows.json"
        if reg.is_file():
            try:
                for it in json.loads(reg.read_text(encoding="utf-8")).get("items", []):
                    if it.get("char") and Path(it["file"]).is_file():
                        idx.setdefault(it["char"], it["file"])
                continue
            except Exception:
                pass
        for p in root.glob("*.png"):
            stem = p.stem
            if "_" in stem:
                code = stem.rsplit("_", 1)[-1]
                try:
                    ch = "".join(chr(int(c, 16)) for c in code.split("-"))
                    idx.setdefault(ch, str(p))
                except ValueError:
                    pass
    return idx


def load_native(path: str) -> list:
    """读剪映贴纸清单：[{resource_id, name, tags?}]"""
    if not path:
        return []
    p = Path(path).expanduser()
    if not p.is_file():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    # 注意运算符优先级：`a or b or c if cond else d` 会整体成三元，dict 时直接给空列表
    if isinstance(raw, list):
        items = raw
    else:
        items = raw.get("stickers") or raw.get("items") or []
    out, skipped = [], 0
    for it in items:
        if not (isinstance(it, dict) and it.get("resource_id")):
            continue
        panel = str(it.get("panel") or "")
        et = it.get("effect_type")
        # 2026-12-08 实测：贴纸库里混着**非贴纸**资源——panel=字幕模板 / 组合动画 / 特效 / 其他，
        # effect_type 也不是 2。挑进贴纸轨后剪映渲染出来完全不是贴纸（也看不见），
        # 用户说的「贴纸老是重复、很小看不见」有一部分就是这些东西占位。
        # 只认 panel=贴纸 且 effect_type=2；老库没有这两个字段时不过滤（向后兼容）。
        if panel and panel != "贴纸":
            skipped += 1
            continue
        if et is not None and str(et).strip() not in ("2", "2.0"):
            skipped += 1
            continue
        tags = " ".join(map(str, it.get("tags") or []))
        cat = str(it.get("category_name") or "")
        out.append({"resource_id": str(it["resource_id"]),
                    "name": str(it.get("name") or ""),
                    "tags": f"{tags} {cat} {panel}".strip()})
    return out


def split_sentences(text: str) -> list:
    return [s.strip() for s in re.split(r"[。！？!?；;\n]+", text) if s.strip()]


# ---------------------------------------------------------------- 意图模式
# INTENT 模式的核心：判定在这张表里查，不靠 AI 现场推演，也不做字面匹配。
# 表在 assets/贴纸意图表.json（5KB / 26 类 / 187 词），加词改 json 即可，不用改代码。
INTENT_TABLE_PATH = Path(__file__).resolve().parent.parent / "assets" / "贴纸意图表.json"


def index_emoji_by_stem(dirs: list) -> dict:
    """按**文件名**索引本地贴纸（`身体_1FAC0` → png）。

    不能用 index_emoji_dirs：那个的 key 是 emoji 字符（❗❤️），
    而意图表里写的是文件名 stem。两套索引对不上时 emoji 会被静默跳过，
    结果全条只剩原生贴纸（实测 02 项目 emoji=0 就是这个原因）。
    """
    out = {}
    for d in dirs or []:
        try:
            for f in Path(d).expanduser().glob("*.png"):
                out.setdefault(f.stem, f)
        except OSError:
            continue
    return out


_STK_CATS = ("重点", "箭头", "圈", "框", "感叹", "点赞", "警示", "叉", "星",
              "时间", "时钟", "日历", "爱心", "食物", "水果", "药", "医院")


def _sticker_cat(name: str) -> str:
    nm = str(name or "")
    for k in _STK_CATS:
        if k in nm:
            return k
    return nm[:2] if nm else "?"


def limit_same_category(picks: list, cap: int = 2) -> tuple:
    """同一视觉类别最多留 cap 个（默认 2），超出的丢弃并如实报数。

    2026-12-08 用户：「应该按语义来啊」「跑的每一条里面运用的都是重复的贴纸」。
    语义命中会连着挑「划重点/重点/重点标记框/闪光重点」——语义没错，但视觉上就是重复。
    这里在**最终输出**统一裁一次，不管来自语义命中还是补齐档。
    """
    out, seen, dropped = [], {}, []
    for it in sorted(picks, key=lambda x: float(x.get("t") or 0)):
        c = _sticker_cat(it.get("name"))
        if seen.get(c, 0) >= cap:
            dropped.append(it)
            continue
        seen[c] = seen.get(c, 0) + 1
        out.append(it)
    return out, dropped


def _semantic_hit(text: str, kws: list) -> bool:
    """语义关键词命中判定，单字词必须落在词边界上。

    2026-12-08：直接 `k in text` 会把「爱心音符」判成「身体」（关键词含单字"心"），
    讲肾脏配个爱心音符就成笑话了。单字只认「开头 / 分隔符后」，多字照旧包含匹配。
    """
    import re as _re
    for k in kws:
        if not k:
            continue
        if len(k) == 1:
            if _re.search(r"(^|[\s\-_、，。·/])" + _re.escape(k), text):
                return True
        elif k in text:
            return True
    return False


def _usage_path() -> Path:
    # 环境变量可覆盖：自测要隔离记录，否则跑测试会把「用过」写进真实记录，
    # 下一次测试的候选顺序就变了（实测用例 175 偶发失败就是这个原因）。
    import os as _os
    over = (_os.environ.get("KJ_STICKER_USAGE") or "").strip()
    if over:
        return Path(over)
    return Path(__file__).resolve().parent.parent / "assets" / "_local" / "贴纸使用记录.json"


def load_usage() -> dict:
    """跨条贴纸使用记录：{resource_id: {"n": 用过几次, "ts": 上次用的大概日期}}。

    2026-12-08 用户：「我不是说单条里面的贴纸没有重复，而是说我跑的每一条里面
    运用的都是重复的贴纸」。根因是挑选用 `_avail[fi % len(_avail)]`，`fi` 每条都从 0 开始
    ——每条片子挑的都是同一个「第 0 个可用」，跨条必然撞成同一批。
    这里记使用次数，挑选时用得少的优先，跑多条自然就轮换开了。
    """
    p = _usage_path()
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_usage(usage: dict, picked: list) -> None:
    """把本条用到的贴纸累加进记录（只增不减，够用且不会无限膨胀）。"""
    if not picked:
        return
    import time as _t
    now = int(_t.time())
    for rid in picked:
        k = str(rid or "").strip()
        if not k:
            continue
        rec = usage.get(k) if isinstance(usage.get(k), dict) else {}
        usage[k] = {"n": int(rec.get("n") or 0) + 1, "ts": now}
    p = _usage_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(usage, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:  # noqa: BLE001 - 记录写不进去不该拦住出片
        pass


def _by_least_used(cands: list, usage: dict) -> list:
    """按「用得少 + 上次用得早」排序。语义匹配不变，只在同类候选里换着用。"""
    def key(c):
        rec = usage.get(str(c.get("resource_id") or "")) or {}
        return (int(rec.get("n") or 0), -int(rec.get("ts") or 0))
    return sorted(cands, key=key)


def load_intent_table(path: str = "", extra: str = "") -> dict:
    """读基础意图表；若给了项目扩展表，把里面的词并进对应类别。

    为什么要扩展表：新科室词汇（甲状腺、血糖仪…）基础表覆盖不到。
    但**不把词写进技能包**——扩在项目里（输出/贴纸意图_扩展.json），
    这样技能包体积不涨，同科室下次跑直接用，且结果可复现。
    格式：{"keywords": {"身体_心": ["甲状腺"], "医疗_查": ["血糖仪"]}}
    """
    fp = Path(path).expanduser() if path else INTENT_TABLE_PATH
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    if extra:
        ep = Path(extra).expanduser()
        if ep.is_file():
            try:
                ext = (json.loads(ep.read_text(encoding="utf-8")) or {}).get("keywords") or {}
                for it in data.get("intents", []):
                    add = ext.get(it.get("name")) or []
                    if add:
                        merged = list(dict.fromkeys(list(it.get("keywords") or []) + list(add)))
                        it["keywords"] = merged
                data["_extended_from"] = str(ep)
            except Exception:  # noqa: BLE001
                pass
    return data


def resolve_sticker(want: str, native: list, emoji_idx: dict) -> dict | None:
    """把 AI 写的贴纸名解析成真实素材。

    AI 不该背 10138 条贴纸名，它只说「想要个点赞的」，这里负责落到具体素材：
    ① 精确名 → ② 名字包含 want → ③ emoji stem 匹配。
    宁可返回 None 让调用方报「这条没找到」，也不要瞎指一个不相干的贴纸。
    """
    want = str(want or "").strip()
    if not want:
        return None
    by_name = {str(x.get("name") or ""): x for x in native}
    if want in by_name:
        return {"kind": "jianying", "name": want,
                "resource_id": by_name[want].get("resource_id")}
    hits = [n for n in by_name if want in n]
    if hits:
        # 短名优先：越短越接近"泛用款"，长名常是梗图
        hits.sort(key=len)
        n = hits[0]
        return {"kind": "jianying", "name": n, "resource_id": by_name[n].get("resource_id")}
    if want in emoji_idx:
        return {"kind": "emoji", "name": want,
                "file": emoji_idx[want].resolve().as_posix()}
    return None


def plan_from_ai(plan: dict, events: list, native: list, emoji_idx: dict,
                 table: dict) -> tuple:
    """按 **AI 的判断** 出贴纸，脚本只做校验，不自己猜意图。

    2026-11-25 用户：「意图表是数据驱动，应该按 AI 的理解去加，数据驱动可以但不要为主，
    主要依靠 AI 自身的理解」。

    这是对的：`intent_of()` 是按词命中——「关注血糖变化」里有「关注」就挂「点赞 关注」，
    完全是错的语境。规则只能当没人在场时的兜底，判断该由读得懂内容的模型来做。

    AI 的计划格式（`--export-prompts` 导出的模板就是它）：
        {"picks": [{"no": 3, "sticker": "点赞 关注", "reason": "这句在引导关注"}, ...]}

    这里只校验：序号存在 / 贴纸能落到真实素材 / 时间不重叠 / 不超过上限。
    校验不过的进 rejected，不静默丢弃。
    """
    gap = float(table.get("min_gap") or 2.0)
    dur = table.get("duration") or {}
    d_nat, d_emo = float(dur.get("native") or 1.4), float(dur.get("emoji") or 1.5)
    max_n = int(plan.get("max_n") or 18)

    picks, rejected = [], []
    last_t = -9.0
    for raw in (plan.get("picks") or []):
        try:
            no = int(raw.get("no"))
        except (TypeError, ValueError):
            rejected.append({"item": raw, "why": "no 不是整数"})
            continue
        if not (1 <= no <= len(events)):
            rejected.append({"item": raw, "why": f"no={no} 超出字幕范围 1-{len(events)}"})
            continue
        ev = events[no - 1]
        try:
            t = float(ev.get("start"))
        except (TypeError, ValueError):
            rejected.append({"item": raw, "why": "该句没有有效 start"})
            continue
        if t - last_t < gap:
            rejected.append({"item": raw, "why": f"与上一张贴纸 {t - last_t:.1f}s < {gap}s，太挤"})
            continue
        got = resolve_sticker(raw.get("sticker"), native, emoji_idx)
        if got is None:
            rejected.append({"item": raw, "why": f"素材库里找不到「{raw.get('sticker')}」"})
            continue
        if len(picks) >= max_n:
            rejected.append({"item": raw, "why": f"超过上限 {max_n}"})
            continue
        last_t = t
        side = "right" if len(picks) % 2 else "left"
        item = {
            "t": round(t + 0.12, 2),
            "duration": d_nat if got["kind"] == "jianying" else d_emo,
            "kind": got["kind"], "name": got["name"],
            "intent": "AI判断", "anchor_kw": str(raw.get("sticker") or ""),
            "anchor_text": str(ev.get("text") or ""),
            "reason": str(raw.get("reason") or ""),
            "side": "left" if got["kind"] == "jianying" else side,
            "transform_x": -0.58 if got["kind"] == "jianying" else (0.60 if side == "right" else -0.60),
            "transform_y": 0.55 if got["kind"] == "jianying" else 0.46,
            "scale": STICKER_SCALE, "volume": 0,
        }
        if got["kind"] == "jianying":
            item["resource_id"] = got["resource_id"]
        else:
            item["file"] = got["file"]
        picks.append(item)
    return picks, rejected


def intent_of(text: str, table: dict):
    """按优先级自上而下，先命中先返回。返回 (意图名, emoji stem, 命中的词)。"""
    for it in table.get("intents", []):
        for kw in it.get("keywords", []):
            if kw and kw in text:
                return it.get("name"), it.get("emoji"), kw
    return None, None, None


def plan_by_intent(events: list, native: list, emoji_idx: dict, table: dict,
                   max_n: int = 18, max_native: int = 6) -> tuple:
    """遍历字幕事件，逐句判意图。**没有意图就不放**（不撒点、不凑数）。"""
    by_name = {}
    for it in native:
        by_name.setdefault(str(it.get("name") or ""), it)
    nat_map = table.get("native") or {}
    gap = float(table.get("min_gap") or 2.0)
    # 2026-12-04 用户：「不要总用重复的，AI 跑的时候非常喜欢重复」→ 默认每张只用一次
    reuse_limit = int(table.get("reuse_limit") or 1)
    dur = table.get("duration") or {}
    d_nat, d_emo = float(dur.get("native") or 1.4), float(dur.get("emoji") or 1.5)

    picks, used, nat_used = [], {}, {}
    nat_total, last_t = 0, -9.0
    # 跨条使用记录：同一条片子内用 nat_used 去重，跨条用这份记录轮换，
    # 否则每条都挑 cands[0]（同一批贴纸反复出现在所有片子里）。
    _usage = load_usage()
    for ev in events:
        if len(picks) >= max_n:
            break
        text = str(ev.get("text") or "")
        try:
            t = float(ev.get("start"))
        except (TypeError, ValueError):
            continue
        if t - last_t < gap:
            continue
        name, stem, kw = intent_of(text, table)
        if not name:
            continue                      # 关键：没意图就不放
        side = "right" if len(picks) % 2 else "left"

        # ① 该意图有原生候选、原生没超上限 → 用剪映原生（可双击换、走会员素材）
        # 候选 = 意图表白名单 + **按语义关键词在整库里检索**
        # 2026-12-08 用户：「应该按语义来啊」。原来只用意图表那 5 条白名单
        # （禁止/警告/步骤/肯定/引导关注），每类 2–4 个候选，跑几条就轮完了；
        # 而且「禁止」和「警告」指向同一批贴纸，必然撞。
        # GROUP_KEYWORDS 本来就把语义组映射到了贴纸名关键词，只是没接到这里。
        _wl = [n for n in (nat_map.get(name) or []) if n in by_name]
        _kw = GROUP_KEYWORDS.get(name) or [name]
        _sem = [it["name"] for it in native
                if it.get("name")
                and _semantic_hit(it["name"] + " " + str(it.get("tags") or ""), _kw)]
        cands = list(dict.fromkeys(_wl + _sem))
        if cands and nat_total < max_native:
            # 先按跨条使用次数（少的优先），再按本条已用次数——
            # 原来直接 next() 取第一个，等于每条片子都挑同一张。
            cands = sorted(
                cands,
                key=lambda n: (int((_usage.get(str(by_name[n].get("resource_id") or "")) or {})
                                   .get("n") or 0),
                               int(nat_used.get(n, 0))))
            pick = next((n for n in cands if nat_used.get(n, 0) < reuse_limit), None)
            if pick:
                nat_used[pick] = nat_used.get(pick, 0) + 1
                nat_total += 1
                last_t = t
                picks.append({"t": round(t + 0.12, 2), "duration": d_nat,
                              "kind": "jianying", "resource_id": by_name[pick]["resource_id"],
                              "name": pick, "intent": name, "anchor_kw": kw,
                              "anchor_text": text, "side": "left",
                              "transform_x": -0.58, "transform_y": 0.55,
                              "scale": STICKER_SCALE, "volume": 0})
                continue

        # ② 否则本地 emoji（同一张最多两次）
        if not stem or stem not in emoji_idx or used.get(stem, 0) >= reuse_limit:
            continue
        used[stem] = used.get(stem, 0) + 1
        last_t = t
        picks.append({"t": round(t + 0.1, 2), "duration": d_emo,
                      "kind": "emoji", "file": emoji_idx[stem].resolve().as_posix(),
                      "name": stem, "intent": name, "anchor_kw": kw, "anchor_text": text,
                      "side": side, "transform_x": 0.60 if side == "right" else -0.60,
                      "transform_y": 0.46, "scale": STICKER_SCALE, "volume": 0})

    # 兜底：B19 未修时，构建器把「原生贴纸段数」当贴纸总数，纯 emoji 会判 0==N 恒假。
    # 保证至少 1 个原生，否则整条工程建不出来。
    if picks and not any(x["kind"] == "jianying" for x in picks):
        nm = by_name.get("互动警示")
        if nm:
            picks[0].update({"kind": "jianying", "resource_id": nm["resource_id"],
                             "name": "互动警示", "intent": picks[0].get("intent") or "警告",
                             "transform_y": 0.55, "transform_x": -0.58, "scale": STICKER_SCALE})
            picks[0].pop("file", None)
    picks.sort(key=lambda x: x["t"])
    # 最终裁一次同类：语义命中会连着挑「划重点/重点/重点标记框」，语义没错但视觉重复
    picks, _dup_cat = limit_same_category(picks, cap=2)
    # 记进跨条使用表，下次这些就用得少 → 自动轮到别的
    save_usage(_usage, [p.get("resource_id") for p in picks if p.get("resource_id")])
    return picks, nat_total


FILL_CHARS = ["⭐", "🔥", "💡", "✅", "❗", "💯", "📌", "👉"]
FILL_TAGS = ("强调", "重点", "箭头", "提示", "标记", "问号", "感叹", "高亮")

# ── 内容信号词表（CONTENT_FILL_V1）────────────────────────────────
# 2026-12-04 用户：「不是要你固定时间出贴纸，而是要根据文案实际内容去出贴纸，
# 尽量维持这个时间区间」。所以补齐不再按「最大空档中点」平均撒点，而是：
#   ① 先看**这句话本身**值不值得配（疑问/警示/数字/转折/长陈述）
#   ② 值不值得看的是内容，不是时间；时间只用来避免两个贴纸挤在 1 秒里
#   ③ 数量是被内容带出来的结果，--min 只是参考下限，凑不满也不硬塞
QUESTION_WORDS = ("吗", "呢", "怎么", "为什么", "多少", "是不是", "有没有", "能不能",
                  "会不会", "怎么办", "哪", "如何")
WARN_WORDS = ("不能", "别", "千万", "危险", "注意", "严重", "小心", "切记", "导致",
              "引起", "禁止", "伤", "有毒", "超标", "异常")
CONTRAST_WORDS = ("但是", "其实", "反而", "不是", "而是", "真正", "却", "可是", "千万")
NUMBER_RE = re.compile(r"\d|[一二三四五六七八九十百千万]|百分|倍")


def content_signal(text: str) -> tuple:
    """这句话值不值得配贴纸 → (分数, 该配哪一类)。

    分数 0 = 不值得，不配。分数越高越值得。
    只认内容特征，不看这句话出现在第几秒。
    """
    t = str(text or "").strip()
    if len(t) < 4:
        return 0, ""
    score, kind = 0, ""
    if any(w in t for w in WARN_WORDS):
        score += 3
        kind = kind or "感叹"
    if any(w in t for w in QUESTION_WORDS) or t.rstrip().endswith(("？", "?")):
        score += 3
        kind = kind or "问号"
    if NUMBER_RE.search(t):
        score += 2
        kind = kind or "标记"
    if any(w in t for w in CONTRAST_WORDS):
        score += 2
        kind = kind or "箭头"
    if len(t) >= 10:
        score += 1
        kind = kind or "重点"
    return score, kind


def _native_by_tag(native: list, tag: str, used: set) -> list:
    """按强调类目取原生贴纸候选，跳过已用过的名字（去重）。"""
    out = []
    for n in native:
        nm = str(n.get("name") or "")
        if nm in used:
            continue
        hay = nm + str(n.get("tags") or "") + str(n.get("category_name") or "")
        if tag and tag in hay:
            out.append(n)
    return out


def fill_by_content(events: list, picks: list, native: list, emoji_idx: dict,
                    min_n: int, max_n: int, gap_min: float = 2.0) -> int:
    """按内容补齐到参考区间，返回补了几条。

    与 fill_to_min 的区别：那个是「找最大空档的中点」填，跟文案说什么无关；
    这个是「先筛出值得配的句子」再填，句子不重要就宁可空着。
    """
    if not events or len(picks) >= max_n:
        return 0
    taken = [float(p.get("t") or 0) for p in picks]
    used_names = {str(p.get("name") or "") for p in picks}
    # 跨条使用记录：补齐时优先挑没怎么用过的，避免每条都是同一批
    _usage = load_usage()

    cands = []
    for ev in events:
        try:
            t = float(ev.get("start"))
        except (TypeError, ValueError):
            continue
        if any(abs(t - x) < gap_min for x in taken):
            continue
        score, kind = content_signal(ev.get("text"))
        if score <= 0:
            continue
        cands.append((score, t, kind, str(ev.get("text") or "")))

    # 分高的优先；同分按时间先后（保持叙事顺序）
    cands.sort(key=lambda x: (-x[0], x[1]))

    added, fi = 0, 0
    for score, t, kind, text in cands:
        if len(picks) >= max_n:
            break
        # 内容够了就停：达到参考下限后，只继续补「高分句」（≥4），不再拿平庸句凑数
        if len(picks) >= min_n and score < 4:
            continue
        if any(abs(t - x) < gap_min for x in taken):
            continue
        side = "right" if len(picks) % 2 else "left"

        cand = None
        for tag in (kind, "重点", "强调"):
            _c = _native_by_tag(native, tag, used_names)
            if _c:
                cand = _c[fi % len(_c)]
                break
        if cand is None:
            continue
        nm = str(cand.get("name") or kind or "强调")
        used_names.add(nm)
        picks.append({"t": round(t + 0.12, 2), "duration": 1.4, "kind": "jianying",
                      "resource_id": cand["resource_id"], "name": nm,
                      "intent": "内容补齐", "anchor_kw": kind, "anchor_text": text,
                      "filled": True, "side": side,
                      "transform_x": -0.58 if side == "left" else 0.58,
                      "transform_y": 0.55, "scale": STICKER_SCALE, "volume": 0,
                      "extra": {"filled": True, "score": score, "kind": kind}})
        taken.append(t)
        added += 1
        fi += 1
    return added


def fill_to_min(picks: list, native: list, emoji_idx: dict, min_n: int,
                max_n: int, duration: float, gap_min: float = 2.0) -> int:
    """把 picks 补到 min_n 个（不超 max_n），返回补了几条。

    2026-11-23 用户要求「贴纸轨必须出现，至少 N 个，宁凑不缺」。原来两条分支都有洞：
      · intent 模式根本不读 --min，`plan_by_intent` 的原则是「没有意图就不放」，实跑常只出 1–2 个；
      · keyword 模式在找不到「强调/重点/箭头」类原生贴纸时直接 break（同事机器没有本地 emoji 就必中）。
    现在统一走这里：强调类找不到就从原生池任取一条，不允许空手而回。
    空档不足 gap_min 才停——宁少也不硬塞，两条贴纸叠在一起比少一个更难看。
    """
    # 跨条使用记录：补齐到下限时优先挑没怎么用过的（否则每条片子都是同一批贴纸）
    _usage = load_usage()
    if min_n <= 0 or len(picks) >= min_n:
        return 0
    target = min_n if max_n < min_n else min(min_n, max_n)
    taken = sorted(float(p.get("t") or 0) for p in picks)
    tail = (max(1.5, float(duration) - 2.0) if duration
            else (max(taken) + 3.0 if taken else 6.0))
    pool = [n for n in native
            if any(k in (str(n.get("name") or "") + str(n.get("tags") or "")) for k in FILL_TAGS)]
    # 短名字的泛用款优先：补齐是要「有东西点一下」，不是要语义。
    # 不排序的话会轮到「Hajimi吉娃娃点赞Meme-重点突出综艺」这类长名字梗图，跟正片完全不对味。
    pool.sort(key=lambda n: (len(str(n.get("name") or "")), str(n.get("name") or "")))
    # 同名只留一条：池里「问号」有好几个不同 resource_id，不去重会连贴三个问号
    _seen, _uniq = set(), []
    for _n in pool:
        _nm = str(_n.get("name") or "")
        if _nm in _seen:
            continue
        _seen.add(_nm)
        _uniq.append(_n)
    pool = _uniq
    added, fi = 0, 0
    while len(picks) < target:
        bounds = [1.5] + sorted(taken) + [tail]
        best_gap, best_t = 0.0, None
        for a, b in zip(bounds, bounds[1:]):
            if b - a > best_gap:
                best_gap, best_t = b - a, (a + b) / 2
        # 中点离两端各半个空档，所以要 gap >= 2×gap_min 才动手，否则会贴着别人 1 秒
        if best_t is None or best_gap < gap_min * 2:
            break
        side = "right" if len(picks) % 2 else "left"
        # 已用满 2 次的名字不再选（补齐会和语义命中撞名，撞了就超复用上限）
        _used = {}
        for _p in picks:
            _nm = str(_p.get("name") or "")
            _used[_nm] = _used.get(_nm, 0) + 1
        if len(picks) % 2 == 0 and emoji_idx:
            # 轮换而不是固定取第一个：原来 `next(...)` 每次都拿同一个字符，
            # 补齐出来的贴纸全长一样，正是用户说的「非常喜欢重复」。
            _chars = [c for c in FILL_CHARS if c in emoji_idx]
            ch = _chars[fi % len(_chars)] if _chars else None
            if ch:
                picks.append({"t": round(best_t, 2), "duration": 1.2, "kind": "emoji",
                              "file": str(emoji_idx[ch]), "name": "强调", "intent": "补齐",
                              "filled": True, "side": side,
                              "transform_x": 0.60 if side == "right" else -0.60,
                              "transform_y": 0.46, "scale": STICKER_SCALE, "volume": 0,
                              "extra": {"char": ch, "filled": True}})
                taken.append(picks[-1]["t"])
                added += 1
                fi += 1
                continue
        cand = None
        # 补齐档：先找完全没出现过的；找不到才放宽到第二次。
        # 2026-12-08 用户「应该按语义来」：补齐时最容易堆同类（实测一排「划重点」×3、
        # 重点框/圈圈/感叹号连着上），所以按**视觉类别**再限一次，
        # 同一类别先只让上 1 个，不够再放到 2 个。
        def _cat(n):
            nm = str(n.get("name") or "")
            for k in ("重点", "箭头", "圈", "框", "感叹", "点赞", "警示", "叉", "星",
                      "时间", "时钟", "日历", "爱心", "食物", "水果", "药", "医院"):
                if k in nm:
                    return k
            return nm[:2] if nm else "?"

        _cat_used = {}
        for _p in picks:
            if _p.get("kind") != "jianying":
                continue
            _c = _cat({"name": str(_p.get("name") or "")})
            _cat_used[_c] = _cat_used.get(_c, 0) + 1

        for _src in (pool, native):
            if cand is not None or not _src:
                continue
            for _cap in (1, 2):
                for _cat_cap in (1, 2):
                    _avail = [n for n in _src
                              if _used.get(str(n.get("name") or ""), 0) < _cap
                              and _cat_used.get(_cat(n), 0) < _cat_cap]
                    if _avail:
                        # 同时按跨条使用次数轮换，避免每条都挑同一张
                        _avail = _by_least_used(_avail, _usage)
                        cand = _avail[0]
                        break
                if cand is not None:
                    break
        if cand:
            picks.append({"t": round(best_t, 2), "duration": 1.4, "kind": "jianying",
                          "resource_id": cand["resource_id"],
                          "name": str(cand.get("name") or "强调"), "intent": "补齐",
                          "filled": True, "side": side,
                          "transform_x": -0.58 if side == "left" else 0.58,
                          "transform_y": 0.55, "scale": STICKER_SCALE, "volume": 0,
                          "extra": {"filled": True}})
            taken.append(picks[-1]["t"])
            added += 1
            fi += 1
            continue
        break
    picks.sort(key=lambda x: x["t"])
    return added


def main() -> int:
    ap = argparse.ArgumentParser(description="三源贴纸合并规划（剪映原生 + OpenMoji + Windows emoji）")
    ap.add_argument("--mode", default="auto", choices=["auto", "ai", "intent", "keyword"],
                    help="intent=按语句意图选（默认，需 --subtitles）；keyword=旧的字面命中+补齐")
    ap.add_argument("--subtitles", default="",
                    help="字幕 json（intent 模式必填，按事件逐句判意图）")
    ap.add_argument("--script", default="", help="文案/逐字稿 txt（keyword 模式用）")
    ap.add_argument("--intent-table", default="", help="意图表 json，默认 assets/贴纸意图表.json")
    ap.add_argument("--intent-extra", default="",
                    help="项目级扩展表（给新科室词补词，不进技能包）；格式 "
                         "{\"keywords\":{\"身体_心\":[\"甲状腺\"]}}")
    ap.add_argument("--report-unmatched", default="",
                    help="把未命中的句子写到这个 json，供 AI 归类后回填 --intent-extra")
    ap.add_argument("--max-native", type=int, default=6, help="原生贴纸上限，默认 6")
    ap.add_argument("--max", type=int, default=18, help="intent 模式下的贴纸总数上限，默认 18")
    ap.add_argument("--duration", type=float, default=0.0,
                    help="成片时长（秒）；keyword 模式必填，intent 模式从字幕自动推")
    ap.add_argument("--native", default="", help="剪映贴纸清单 json（可选）")
    ap.add_argument("--emoji-dir", action="append", default=[],
                    help="本地贴纸目录，可重复传（Windows emoji / OpenMoji）")
    ap.add_argument("--export-prompts", default="",
                    help="导出「待 AI 判断」清单到该路径（字幕逐句 + 可选素材），交给模型读")
    ap.add_argument("--from-plan", default="",
                    help="按 AI 的判断出贴纸（该文件即 --export-prompts 的模板填好 picks）；"
                         "脚本只校验合法性，不自己猜意图")
    ap.add_argument("--out", required=True)
    # --max 统一到上面（默认 18）；keyword 模式仍按它截断
    ap.add_argument("--min", type=int, default=12,
                    help="目标下限，默认 12：语义命中不够就用强调类贴纸补齐（用户要求尽量多）")
    ap.add_argument("--no-fill", action="store_true", help="不做补齐，只出语义命中的")
    ap.add_argument("--scale-px", type=int, default=130,
                    help="本地 PNG 显示宽度（1080 画布），默认 130px")
    ap.add_argument("--emoji-ratio", type=float, default=0.4,
                    help="本地 emoji 占比上限（0–1），其余给剪映原生；默认 0.4")
    args = ap.parse_args()

    if args.mode == "intent" and not args.subtitles:
        print(json.dumps({"ok": False, "error": "intent 模式必须给 --subtitles（字幕 json）",
                          "hint": "旧行为可用 --mode keyword --script <文案.txt>"},
                         ensure_ascii=False))
        return 2
    if args.mode == "keyword" and not args.script:
        print(json.dumps({"ok": False, "error": "keyword 模式必须给 --script"}, ensure_ascii=False))
        return 2
    script = Path(args.script).expanduser() if args.script else None
    if script is not None and not script.is_file():
        print(json.dumps({"ok": False, "error": f"文案不存在：{script}"}, ensure_ascii=False))
        return 2
    text = script.read_text(encoding="utf-8", errors="replace") if script else ""

    native = load_native(args.native)
    emoji_idx = index_emoji_dirs(args.emoji_dir)
    if not native and not emoji_idx:
        print(json.dumps({"ok": False, "stage": "sources",
                          "error": "既没有剪映贴纸清单，也没有本地 emoji 目录——先跑 "
                                   "sync_jianying_stickers.py 或 make_emoji_stickers.py"},
                         ensure_ascii=False, indent=2))
        return 2

    # ---- 导出「待 AI 判断」清单 ----
    # 用户 2026-11-25：「主要依靠 AI 自身的理解，数据驱动可以但不要为主」。
    # 所以先把材料摊开给模型看，再由模型决定哪句该贴、贴什么。
    if args.export_prompts:
        if not args.subtitles:
            print(json.dumps({"ok": False, "error": "--export-prompts 需要 --subtitles"},
                             ensure_ascii=False))
            return 2
        try:
            sub = json.loads(Path(args.subtitles).expanduser().read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "error": f"字幕 json 读不出来：{exc}"},
                             ensure_ascii=False))
            return 2
        events = sub.get("events") if isinstance(sub, dict) else sub
        if not events:
            print(json.dumps({"ok": False, "error": "字幕 json 里没有 events"}, ensure_ascii=False))
            return 2
        # 候选素材：意图表里已映射的 + 名字短的泛用款，够模型知道"有什么可选"
        table = load_intent_table(args.intent_table, args.intent_extra)
        cand = set()
        for v in (table.get("native") or {}).values():
            for n in (v or []):
                cand.add(str(n))
        short = sorted({str(x.get("name") or "") for x in native
                        if 0 < len(str(x.get("name") or "")) <= 6})
        cand |= set(short[:40])
        payload = {
            "version": "STICKER_AI_PLAN_V1",
            "why": "由 AI 读字幕决定每句要不要贴纸、贴什么；脚本只校验合法性，不自己猜意图。",
            "guide": [
                "只给**确实需要视觉强调**的句子加贴纸：引导互动（关注/点赞/收藏/小红花/红心/加号）、"
                "风险警示、关键结论、步骤序号。",
                "讲医学机理、报数据、过渡句不要加 —— 贴纸密了比不贴更廉价。",
                "整片 6–12 个为宜，两句贴纸至少隔 2 秒。",
                "sticker 写你想要的**语义名**（如「点赞」「爱心」「警示」），脚本会落到素材库里最接近的；"
                "candidates 是常见可选名。",
                "reason 一句话说明**为什么这句要贴**，后续要能审计。",
            ],
            "subtitle": [{"no": i + 1, "start": round(float(e.get("start") or 0), 2),
                          "end": round(float(e.get("end") or 0), 2),
                          "text": str(e.get("text") or "")} for i, e in enumerate(events)],
            "candidates": sorted(cand)[:60],
            "picks": [],           # ← AI 在这里填：[{"no": 3, "sticker": "点赞", "reason": "..."}]
        }
        outp = Path(args.export_prompts).expanduser().resolve()
        outp.parent.mkdir(parents=True, exist_ok=True)
        outp.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8", newline="\n")
        print(json.dumps({"ok": True, "exported": str(outp),
                          "subtitles": len(events), "candidates": len(payload["candidates"]),
                          "next": "让 AI 读这个文件，填好 picks 后用 --from-plan 传回来"},
                         ensure_ascii=False, indent=2))
        return 0

    # ---- 按 AI 的判断出贴纸（只校验，不猜）----
    if args.from_plan:
        if not args.subtitles:
            print(json.dumps({"ok": False, "error": "--from-plan 需要 --subtitles（同序号基准）"},
                             ensure_ascii=False))
            return 2
        try:
            sub = json.loads(Path(args.subtitles).expanduser().read_text(encoding="utf-8"))
            plan = json.loads(Path(args.from_plan).expanduser().read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "error": f"读文件失败：{exc}"}, ensure_ascii=False))
            return 2
        events = sub.get("events") if isinstance(sub, dict) else sub
        table = load_intent_table(args.intent_table, args.intent_extra)
        emoji_by_stem = index_emoji_by_stem(args.emoji_dir)
        picks, rejected = plan_from_ai(plan, events or [], native, emoji_by_stem, table)
        outp = Path(args.out).expanduser().resolve()
        outp.parent.mkdir(parents=True, exist_ok=True)
        outp.write_text(json.dumps({
            "version": "STICKER_AI_PLAN_V1",
            "note": "贴纸由 AI 读字幕判断，脚本只校验（序号/素材/间隔/上限）；"
                    "每条带 reason 可审计，rejected 记录被打回的原因",
            "decided_by": "ai",
            "picks": picks, "rejected": rejected,
            "count": len(picks), "rejected_count": len(rejected),
        }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
        print(json.dumps({"ok": True, "out": str(outp), "picks": len(picks),
                          "rejected": len(rejected), "detail": rejected[:5]},
                         ensure_ascii=False, indent=2))
        return 0

    # ---- intent 模式：按字幕逐句判意图，没有意图就不放 ----
    if args.mode == "intent":
        try:
            sub = json.loads(Path(args.subtitles).expanduser().read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "error": f"字幕 json 读不出来：{exc}"}, ensure_ascii=False))
            return 2
        events = sub.get("events") if isinstance(sub, dict) else sub
        if not events:
            print(json.dumps({"ok": False, "error": "字幕 json 里没有 events"}, ensure_ascii=False))
            return 2
        table = load_intent_table(args.intent_table, args.intent_extra)
        if not table.get("intents"):
            print(json.dumps({"ok": False, "error": f"意图表为空或缺失：{args.intent_table or INTENT_TABLE_PATH}"},
                             ensure_ascii=False))
            return 2
        emoji_by_stem = index_emoji_by_stem(args.emoji_dir)
        picks, n_nat = plan_by_intent(events, native, emoji_by_stem, table,
                                      max_n=args.max, max_native=args.max_native)
        # 补齐到 --min（用户要求贴纸轨必须出现）；--no-fill 才跳过。
        # 2026-12-04 起优先走**内容驱动**补齐；内容不够就宁少不多，不再按空档撒点。
        _filled = 0
        if not args.no_fill:
            _filled = fill_by_content(events, picks, native, emoji_by_stem,
                                      args.min, args.max)
            if not _filled and not picks:
                # 兜底：一个字都对不上时至少留一个，否则贴纸轨整条不存在（红线）
                _dur = 0.0
                for _ev in events:
                    try:
                        _dur = max(_dur, float(_ev.get("end") or (float(_ev.get("start") or 0) + 1.5)))
                    except (TypeError, ValueError):
                        continue
                _filled = fill_to_min(picks, native, emoji_by_stem, 1, args.max, _dur)
            if _filled:
                n_nat = sum(1 for x in picks if x.get("kind") == "jianying")
        outp = Path(args.out).expanduser().resolve()
        outp.parent.mkdir(parents=True, exist_ok=True)
        outp.write_text(json.dumps({
            "version": "STICKER_INTENT_V1",
            "decided_by": "rule",
            "note": "【兜底模式】按关键词表判意图选贴纸。规则只按字面命中，"
                    "「关注血糖变化」这类医学语境也会被误判成引导关注；"
                    "有人在场的场景应先用 --export-prompts 导出、由 AI 判断后 --from-plan 传回。",
            # 按时间排好再写：内容补齐是「按分数挑、按分数插」的，数组顺序会乱；
            # 构建器虽然按 t 建段，但配置本身乱了不便人工核对。
            "stickers": sorted(picks, key=lambda x: float(x.get("t") or 0)),
        }, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
        # 未命中清单：给 AI 归类用（只归类、不自由发挥），不是每次跑都推演
        if args.report_unmatched:
            miss = []
            seen_t = set()
            for ev in events:
                txt = str(ev.get("text") or "")
                try:
                    tt = float(ev.get("start"))
                except (TypeError, ValueError):
                    continue
                if intent_of(txt, table)[0]:
                    continue
                if tt in seen_t:
                    continue
                seen_t.add(tt)
                miss.append({"t": round(tt, 2), "text": txt})
            mp = Path(args.report_unmatched).expanduser().resolve()
            mp.parent.mkdir(parents=True, exist_ok=True)
            mp.write_text(json.dumps({
                "version": "STICKER_UNMATCHED_V1",
                "note": "这些句子没命中意图表。交给 AI 只做归类（从 27 个类别里选一个或选 none），"
                        "结果写进 --intent-extra 指向的扩展表，下次直接复用；不要每次跑都重新推演。",
                "categories": [x["name"] for x in table.get("intents", [])],
                "unmatched": miss,
            }, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")

        print(json.dumps({"ok": bool(picks), "mode": "intent", "out": str(outp),
                          "total": len(picks), "jianying": n_nat, "emoji": len(picks) - n_nat,
                          "intents": sorted({x["intent"] for x in picks}),
                          "emoji_index": len(emoji_by_stem), "native_pool": len(native)},
                         ensure_ascii=False, indent=2))
        return 0 if picks else 2

    sents = split_sentences(text)
    if not sents:
        print(json.dumps({"ok": False, "error": "文案没解析出句子"}, ensure_ascii=False))
        return 2

    # 给每句配语义标签
    wanted = []
    for s in sents:
        hit = None
        for group, keys, chars in SEMANTIC:
            if any(k in s for k in keys):
                hit = (group, chars)
                break
        if not hit:
            for keys, ch in SEQ:
                if any(k in s for k in keys):
                    hit = ("序号", [ch])
                    break
        if hit:
            wanted.append((s, hit[0], hit[1]))

    # 均匀铺时间点，避开片头 1.5s 与片尾 2s
    step = max(2.5, (args.duration - 3.5) / max(1, min(args.max, len(wanted))))
    picks, used_chars, last_t = [], set(), -99.0
    emoji_budget = int(round(args.max * max(0.0, min(1.0, args.emoji_ratio))))
    for i, (sent, group, chars) in enumerate(wanted[: args.max]):
        t = round(1.5 + i * step, 2)
        if t > args.duration - 2.0:
            break
        if t - last_t < 2.0:
            continue
        # 剪映原生优先：按语义组在 name/tags 里找
        _kw = GROUP_KEYWORDS.get(group) or [group]
        nat = next((n for n in native
                    if any(k in (n["name"] + n["tags"]) for k in _kw)), None)
        # 预算没花完且轮到 emoji 档 → 用 emoji；预算用完 → 只能用原生（有命中就上）
        use_emoji = (nat is None) or (emoji_budget > 0 and i % 3 == 2)
        if use_emoji:
            ch = next((c for c in chars if c in emoji_idx and c not in used_chars), None)
            if ch is None:
                ch = next((c for c in chars if c in emoji_idx), None)
            if ch:
                picks.append({"t": t, "duration": 1.2, "file": emoji_idx[ch],
                              "name": f"{group}", "kind": "emoji",
                              "side": "right" if i % 2 == 0 else "left",
                              "extra": {"char": ch}})
                used_chars.add(ch)
                emoji_budget -= 1
                last_t = t
                continue
        if nat:
            picks.append({"t": t, "duration": 1.2,
                          "resource_id": nat["resource_id"], "name": nat["name"] or group,
                          "kind": "jianying",
                          "side": "right" if i % 2 == 0 else "left"})
            last_t = t

    # ---- 补齐：用户明确「尽量搞多一点，AI 改快人工改快」，语义命中不足就补强调类 ----
    # 只补到 --min，不硬塞到 --max；时间点选「当前最大空档中点」，保证分布均匀不打架。
    if not args.no_fill and len(picks) < args.min:
        FILL = ["⭐", "🔥", "💡", "✅", "❗", "💯", "📌", "👉"]
        taken = [p["t"] for p in picks]
        fi = 0
        while len(picks) < min(args.min, args.max):
            # 找最大空档
            bounds = [1.5] + sorted(taken) + [max(1.5, args.duration - 2.0)]
            best_gap, best_t = 0.0, None
            for a, b in zip(bounds, bounds[1:]):
                if b - a > best_gap:
                    best_gap, best_t = b - a, (a + b) / 2
            if best_t is None or best_gap < 2.0:
                break                      # 空档太小，不再补（宁少不打架）
            ch = FILL[fi % len(FILL)]
            fi += 1
            # 交替来源：偶数补 emoji，奇数补剪映原生（保证两条轨都有内容）
            if len(picks) % 2 == 0 and ch in emoji_idx:
                picks.append({"t": round(best_t, 2), "duration": 1.0,
                              "file": emoji_idx[ch], "name": "强调", "kind": "emoji",
                              "side": "right" if len(picks) % 2 == 0 else "left",
                              "extra": {"char": ch, "filled": True}})
            else:
                _nat = next((n for n in native
                             if any(k in (n["name"] + n["tags"]) for k in
                                    ("强调", "重点", "箭头", "提示", "标记", "问号", "感叹", "高亮"))),
                            None)
                # 原生池里没有「强调类」就从池里任取一条，绝不因此 break。
                # 2026-11-23：同事机器没有本地 emoji 目录时，走到这里拿不到强调类就直接 break，
                # 结果 --min 6 只出 2 个贴纸，贴纸轨形同虚设。用户要求「宁凑不缺」。
                if _nat is None and native:
                    _nat = native[fi % len(native)]
                if _nat:
                    picks.append({"t": round(best_t, 2), "duration": 1.0,
                                  "resource_id": _nat["resource_id"],
                                  "name": _nat["name"] or "强调", "kind": "jianying",
                                  "side": "left" if len(picks) % 2 else "right",
                                  "extra": {"filled": True}})
                elif ch in emoji_idx:
                    picks.append({"t": round(best_t, 2), "duration": 1.0,
                                  "file": emoji_idx[ch], "name": "强调", "kind": "emoji",
                                  "side": "right",
                                  "extra": {"char": ch, "filled": True}})
                else:
                    break
            taken.append(picks[-1]["t"])
        picks.sort(key=lambda x: x["t"])

    # 统一补齐摆位参数（两种来源都要，build_full_draft 直接吃）
    for i, it in enumerate(picks):
        it["index"] = i + 1
        it["transform_x"] = 0.22 if it["side"] == "right" else -0.22
        it["transform_y"] = 0.14 - (i % 3) * 0.05
        if it["kind"] == "emoji":
            it["scale"] = round(args.scale_px / 256.0, 3)   # emoji PNG 按 256px 渲染
        else:
            it["scale"] = STICKER_SCALE
        it["animation"] = "弹近"
        it["animation_duration"] = "0.30s"
        it["bounce_keyframes"] = [["0s", it["scale"] * 0.58],
                                  ["0.15s", it["scale"] * 1.18],
                                  ["0.30s", it["scale"]]]
        it["volume"] = 0
        it["semantic_anchor"] = wanted[i][0][:24] if i < len(wanted) else ""

    n_nat = sum(1 for x in picks if x["kind"] == "jianying")
    out = {
        "version": "STICKER_MERGE_V1",
        "sticker_source": f"合并：剪映原生 {n_nat} 个（resource_id，打开时下载）+ "
                          f"本地 emoji {len(picks) - n_nat} 个（file，走贴纸PNG轨）",
        "note": "两种来源自动分两条轨：有 resource_id 的走 TrackType.sticker，"
                "有 file 的走普通视频轨。不要手动把 file 改成 resource_id。",
        "stickers": picks,
    }
    outp = Path(args.out).expanduser().resolve()
    outp.parent.mkdir(parents=True, exist_ok=True)
    outp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"ok": bool(picks), "out": str(outp), "total": len(picks),
                      "jianying": n_nat, "emoji": len(picks) - n_nat,
                      "emoji_index": len(emoji_idx), "native_pool": len(native)},
                     ensure_ascii=False, indent=2))
    return 0 if picks else 2


if __name__ == "__main__":
    sys.exit(main())
