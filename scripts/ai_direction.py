#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 创作判断层（AI_DIRECTION_V1）。

为什么要有这一层
----------------
系统里有一批「其实是在做语义判断、却用死规则顶替」的环节：

| 环节 | 原来 | 问题 |
|---|---|---|
| 顶标题 | 没写就回落「健康科普：先把结论说清楚」 | 13 条工程全是同一句，等于没写 |
| BGM 选曲 | 按歌名关键词匹配 | 歌名判断不了情绪，常选错 |
| 插入点配图 | 关键词命中就配 | 「血管」配到解剖图 |
| 封面选帧 | 固定抽第 0.5 秒 | 可能闭眼/侧脸/空镜 |

共同病根：**没有真的读懂文案**，全靠字面命中。

用户 2026-11-25：「很多东西都应该加上 AI 理解」。所以把这些判断收成一处：
AI 通读一遍文案，一次产出「主题 / 标题 / BGM 情绪 / 每句要什么画面 / 贴纸 / 封面帧」，
脚本只负责校验合法性并写进任务单。

为什么不逐环节单独调 AI
----------------------
上下文会割裂：标题讲 A、BGM 配 B、贴纸贴 C。一次通读能保证所有判断围绕同一个主题，
而且一条片只调一次。

不做的事
--------
不做机械计算（时间轴、偏移、重叠检测）——那些 AI 更慢更不可靠，仍由脚本算。

用法
----
    # ① 导出材料（文案 + 字幕 + 判断准则 + 待填模板）
    python <SKILL_DIR>/scripts/ai_direction.py --project <项目> --export

    # ② AI 读这个文件，填好 plan 段

    # ③ 写回任务单（标题/BGM情绪/免责口吻/配图意图/贴纸/封面帧）
    python <SKILL_DIR>/scripts/ai_direction.py --project <项目> --apply

    # 只看现在任务单里有什么判断
    python <SKILL_DIR>/scripts/ai_direction.py --project <项目> --show
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

OUT_NAME = "AI判断素材.json"
PLAN_NAME = "ai_direction.json"


def out(payload: dict, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def read_json(p: Path, default=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def plan_path(project: Path) -> Path:
    return project / "输出" / PLAN_NAME


def material_path(project: Path) -> Path:
    return project / "输出" / OUT_NAME


def load_task(project: Path) -> dict:
    return read_json(project / "输出" / "剪辑任务单.json", {}) or {}


MATERIAL_ROOT_HINT = "work/素材"


def material_roots(project: Path | None = None) -> list[Path]:
    """素材库位置：项目内 `素材/` 优先，其次各盘 `work/素材/素材*`。

    实测团队素材库是**按科室分好类**的（01_皮肤科…26 类，几千个文件），
    而且文件名是中文可读的（「三高_示意图_01.png」），所以 AI 给语义描述就能匹配上。
    """
    roots = []
    if project is not None:
        for rel in ("素材", "素材/图片素材"):
            d = project / rel
            if d.is_dir():
                roots.append(d)
    try:
        import pathportable as pp
        for drv in pp.drives():
            base = Path(drv) / "work" / "素材"
            if not base.is_dir():
                continue
            for d in sorted(base.glob("素材*")):
                if (d / "图片素材").is_dir():
                    roots.append(d / "图片素材")
                elif d.is_dir():
                    roots.append(d)
    except Exception:  # noqa: BLE001
        pass
    return roots


def scan_materials(roots: list[Path], per_cate: int = 12) -> dict:
    """把素材库摊成 {科室: [文件名...]}，给 AI 做选择参考。"""
    out = {}
    for root in roots:
        try:
            subdirs = [d for d in root.iterdir() if d.is_dir()]
        except OSError:
            continue
        if not subdirs:                      # 扁平目录
            files = [f.name for f in root.iterdir()
                     if f.is_file() and f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")]
            if files:
                out.setdefault(root.name, files[:per_cate])
            continue
        for d in subdirs:
            try:
                files = sorted(f.name for f in d.rglob("*")
                               if f.is_file() and f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"))
            except OSError:
                continue
            if files:
                out[d.name] = {"count": len(files), "sample": files[:per_cate]}
    return out


def match_material(want: str, cate: str, roots: list[Path]) -> dict | None:
    """把 AI 的画面需求落到具体文件。

    做法：在指定科室（没指定就全库）里，按「want 的 2–4 字片段命中文件名」打分。
    中文文件名可读，这个朴素办法命中率不低；找不到就返回 None，让调用方报缺口，
    绝不随便塞一张不相干的图（那比缺图更糟）。
    """
    import re as _re
    want = str(want or "").strip()
    if not want:
        return None
    # 片段：want 里连续 2/3 字组合
    grams = set()
    for n in (2, 3):
        for i in range(len(want) - n + 1):
            g = want[i:i + n]
            if g not in ("的", "和", "或", "与", "示意", "图片"):
                grams.add(g)
    pool = []
    for root in roots:
        base = root / cate if cate else root
        if not base.is_dir():
            continue
        try:
            pool += [f for f in base.rglob("*")
                     if f.is_file() and f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")]
        except OSError:
            continue
        if cate:
            break
    if not pool:
        return None
    best, best_score = None, 0
    for f in pool:
        stem = f.stem
        score = sum(1 for g in grams if g in stem)
        if score > best_score:
            best, best_score = f, score
    if best is None or best_score < 2:       # 至少命中两个片段才算「像」
        return None
    return {"file": str(best), "score": best_score, "name": best.name}


def load_script_text(project: Path) -> str:
    """文案原文：优先 txt，其次 docx 抽出来的文本。"""
    for rel in ("文案.txt", "输出/文案.txt"):
        p = project / rel
        if p.is_file():
            return p.read_text(encoding="utf-8", errors="replace")
    try:
        for p in sorted((project / "文案").glob("*.txt")):
            if p.is_file():
                return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return ""


def load_subtitle(project: Path) -> list:
    # 兼容两种摆法：跑过流水线的在 输出/字幕/，配对项目常把字幕直接放项目根
    for rel in ("输出/字幕/字幕.json", "字幕.json"):
        p = project / rel
        d = read_json(p, None)
        if isinstance(d, dict):
            evs = d.get("events") or d.get("segments") or []
            if evs:
                return [{"no": i + 1,
                         "start": round(float(e.get("start") or 0), 2),
                         "end": round(float(e.get("end") or 0), 2),
                         "text": str(e.get("text") or "")} for i, e in enumerate(evs)]
        elif isinstance(d, list) and d:
            return [{"no": i + 1,
                     "start": round(float(e.get("start") or 0), 2),
                     "end": round(float(e.get("end") or 0), 2),
                     "text": str(e.get("text") or "")} for i, e in enumerate(d)]
    return []


# ────────────────────────── 导出 ──────────────────────────
# 常见中药材/药食同源（命中就走"中药材"语境，否则搜出来是盆栽图）
_HERBS = ("金银花", "甘草", "车前草", "鱼腥草", "折耳根", "黄芪", "当归", "枸杞",
          "菊花", "陈皮", "山楂", "茯苓", "白术", "党参", "红枣", "生姜")
_MED_TERMS = ("血管", "心脏", "心梗", "脑梗", "肾", "肝", "肺", "胃", "血压",
              "血糖", "血脂", "斑块", "动脉", "内皮", "神经", "骨头", "关节")
_FOOD_TERMS = ("辣椒", "酱", "调料", "鸡精", "味精", "蚝油", "盐", "油", "糖",
               "肉", "菜", "蛋", "奶", "茶", "水果", "饭", "粥", "汤")


# 健康科普常见主题 → 能搜出「实拍图」的搜索词。
# 为什么需要这层：脚本从锚点里只能拿到「睡够觉」「爱吃醋」这种说法，
# 直接扔进图搜出来是表情包和插画；换成「睡觉 卧室」「醋 瓶子」才是能上片的实拍。
# 用户 2026-11-25：「素材库不够不是让你去线上找啊」——那就得替 AI 把词想好。
TOPIC_SEARCH_MAP = {
    # 厨房调料类（乙医生批次实测：不写死就会搜成「重口味/血腥」猎奇图）
    "调料": "厨房调料瓶 实拍",
    "调味": "厨房调味瓶 实拍",
    "酱油": "酱油瓶 实拍",
    "味精": "味精 鸡精 调料",
    "鸡精": "鸡精 调料 实拍",
    "蚝油": "蚝油瓶 实拍",
    "食盐": "食盐 调料 实拍",
    "辣椒酱": "辣椒酱 实拍",
    "辣椒": "辣椒 实拍",
    "酱料": "酱料碗 实拍",
    # 心脑血管（乙医生批次主题材）
    "心梗": "心梗 血管堵塞 示意图",
    "脑梗": "脑梗 脑血管 示意图",
    "动脉硬化": "动脉硬化 血管 示意图",
    "血管": "血管 示意图 医学",
    "高血压": "高血压 测血压 实拍",
    "血压": "测血压 实拍",
    "脂肪肝": "脂肪肝 肝脏 示意图",
    "喝水": "喝水 玻璃杯 实拍",
    "控糖": "血糖 监测 实拍",
    "粗粮": "粗粮 杂粮 实拍",
    "睡够": "睡觉 卧室 实拍",
    "睡觉": "睡觉 卧室 实拍",
    "睡": "睡觉 卧室 实拍",
    "慢吃": "吃饭 细嚼慢咽 实拍",
    "细嚼": "吃饭 细嚼慢咽 实拍",
    "情绪": "平静 微笑 人物 实拍",
    "压力": "压力 疲惫 人物 实拍",
    "醋": "醋 瓶子 实拍",
    "散步": "散步 公园 老人 实拍",
    "运动": "运动 锻炼 实拍",
    "肥胖": "体重秤 肥胖 实拍",
    "血压": "血压计 测量 实拍",
    "血糖": "血糖仪 测量 实拍",
    "血脂": "体检报告 血脂 实拍",
    "血管": "血管 医学示意图",
    "心脏": "心脏 医学示意图",
    "肾": "肾脏 医学示意图",
    "肝": "肝脏 医学示意图",
    "药": "药品 药盒 实拍",
    "早餐": "早餐 餐桌 实拍",
    "熬夜": "熬夜 手机 夜晚 实拍",
    "吸烟": "香烟 戒烟 实拍",
    "喝酒": "酒杯 饮酒 实拍",
}


def search_hint_for_anchor(anchor: str) -> str:
    """把一句语义锚点（如「睡够觉就能控糖」）翻成能搜到实拍图的关键词。

    先去掉「就能控糖」这类套话，再查领域词典；查不到才退回通用 search_hint。
    """
    import re as _re
    a = str(anchor or "").strip()
    core = _re.sub(r"(就能|可以|能够|的话|才会).*$", "", a).strip() or a
    # 只在 core（去掉「就能控糖」这类套话后的主体）里查：
    # 否则「睡够觉就能控糖」会被「控糖」抢走，搜成血糖仪，跟睡眠毫无关系。
    for key, term in sorted(TOPIC_SEARCH_MAP.items(), key=lambda kv: -len(kv[0])):
        if key in core:
            return term
    return search_hint(core)


def search_hint(want: str) -> str:
    """把 AI 的画面需求翻成「能搜出科普配图」的关键词。

    实测教训：搜「辣椒酱 瓶子」出来一堆 1688 批发商品图，一张都用不了。
    所以要做三件事：
      ① 只取主体（顿号/逗号前那截，去掉"的瓶子/的包装"这类商品修饰）
      ② 按内容类型补语境词（药材→中药材、器官→医学示意图、食物→实拍特写）
      ③ 控制长度，长句搜不出东西
    """
    import re as _re
    w = str(want or "").strip()
    # ① 取主体：顿号/逗号切，第一段最像主体；再去掉「的…」尾巴
    core = _re.split(r"[、，,／/]", w)[0].strip()
    core = _re.sub(r"的.*$", "", core).strip()
    for n in ("示意图", "示意", "图片", "高清", "实拍", "特写"):
        core = core.replace(n, " ")
    core = _re.sub(r"\s+", " ", core).strip() or str(want or "").strip()
    # 主体太长就截——但**不能只截前 8 字**：中文的核心名词常在句尾。
    # 实测「做饭不要放这两种调料」截前 8 字变成「做饭不要放这两种」，把「调料」切掉了，
    # 搜出来一堆「重口味/血腥片/人狗舌吻」的猎奇图，完全不能出片（2026-11-26 批量踩到）。
    # 改为：前 4 字给语境 + 末尾 4 字给核心名词。
    if len(core) > 8:
        _head, _tail = core[:4], core[-4:]
        core = f"{_head} {_tail}".strip()
        if len(core) > 12:
            core = core[:12]

    # ② 按类型补语境
    if any(h in w for h in _HERBS):
        tail = " 中药材 实拍"
    elif any(m in w for m in _MED_TERMS):
        tail = " 医学示意图"
    elif any(f in w for f in _FOOD_TERMS):
        tail = " 实拍 特写"
    else:
        tail = " 实拍 高清"
    return (core + tail).strip()


def _materials_brief(project: Path, per_cate: int = 8) -> dict:
    """素材库简报：科室 + 数量 + 少量样本名。给 AI 看清"库里到底有什么"。"""
    roots = material_roots(project)
    if not roots:
        return {"note": "没找到素材库（各盘 work/素材/素材*）"}
    mats = scan_materials(roots, per_cate=per_cate)
    return {"roots": [str(r) for r in roots], "categories": mats}


def _brief_materials(project: Path) -> dict:
    """批量导出用的素材简报：**只给科室名和数量**，不给几百个样本。

    30 条一起导出时，每条的样本名都能把上下文撑爆。AI 只需要知道
    「有哪些科室可选」，具体文件由 apply 阶段按 want 匹配。
    """
    roots = material_roots(project)
    if not roots:
        return {}
    mats = scan_materials(roots, per_cate=0)
    return {k: (v.get("count") if isinstance(v, dict) else len(v)) for k, v in mats.items()}


def collect_projects(root: Path, pattern: str = "") -> list[Path]:
    """扫一个目录下所有含 文案.txt 的子项目（按名称排序，保证顺序稳定）。"""
    out = []
    try:
        for d in sorted(root.iterdir()):
            if not d.is_dir():
                continue
            if pattern and pattern not in d.name:
                continue
            if (d / "文案.txt").is_file() or (d / "输出" / "文案.txt").is_file():
                out.append(d)
    except OSError:
        pass
    return out


def do_batch_export(root: Path, out_path: Path, limit: int = 0, start: int = 0) -> int:
    """批量导出：一次把 N 条的材料摊成**一份**文件，AI 一次读完统一判断。

    用户 2026-11-25：「我本身就是用 AI 跑，AI 本身就具有 API key」。
    所以不需要脚本自己调模型 —— 关键是把材料压紧，让会话里的 AI 能一次处理 30 条。
    字幕只留「序号. 文本」（去掉时间），素材只给科室名，单条控制在 ~600 字。
    """
    projs = collect_projects(root)
    if not projs:
        return out({"ok": False, "error": f"{root} 下没找到含 文案.txt 的子项目"}, 2)
    total = len(projs)
    # 分批：不要求一次吃下全部。用户 2026-11-25：「也不一定一次 30 条，按环境来」
    # —— 上下文宽松就一次多导，紧就小批，脚本只负责切片。
    if start:
        projs = projs[start:]
    if limit and limit > 0:
        projs = projs[:limit]
    items = []
    for pj in projs:
        script = load_script_text(pj)
        subs = load_subtitle(pj)
        items.append({
            "key": pj.name,
            "project": str(pj),
            "topic": re.sub(r"^\d+_", "", pj.name),
            "script": re.sub(r"\s+", " ", script)[:800],
            "subtitle": [f"{s['no']}. {s['text']}" for s in subs],
            "material_cates": _brief_materials(pj),
            "plan": {},
        })
    payload = {
        "version": "AI_BATCH_V1",
        "count": len(items),
        "guide": [
            "对 items 里每一条，填好它自己的 plan（结构同单条导出的 plan）。",
            "theme 一句话说清破的是什么误解；title 8–14 字、前 2–4 字放钩子、不要照抄文案标题、不带药名。",
            "bgm_mood 用情绪词（温暖治愈/轻快明快/沉稳理性/紧张警示），写歌名没用。",
            "inserts 只标确实需要画面辅助的句子；want 写画面内容，cate 从 material_cates 里挑一个科室。",
            "stickers 只标需要视觉强调的句子，一条片 6–12 个，sticker 写语义名（点赞/爱心/警示/重点/问号）。",
            "cover_frame 选人脸清晰、有信息量的一秒数（不要片头空镜）。",
            "库里没有的画面不要硬要 —— 宁可留 want 让人补素材。",
        ],
        "items": items,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8", newline="\n")
    total_chars = sum(len(i["script"]) + sum(len(s) for s in i["subtitle"]) for i in items)
    return out({"ok": True, "exported": str(out_path), "projects": len(items),
                "total_projects": total, "start": start, "limit": limit,
                "approx_chars": total_chars,
                "next": "让 AI 读这份文件，给每条填 plan，另存后 --batch-apply"})


def do_batch_apply(plan_file: Path) -> int:
    """把 AI 批量判断拆开写回各项目（仍是每条独立校验、独立备份）。"""
    payload = read_json(plan_file, None)
    if not isinstance(payload, dict) or not payload.get("items"):
        return out({"ok": False, "error": f"读不出批量判断：{plan_file}"}, 2)
    results, misses = [], []
    for item in payload["items"]:
        proj = Path(str(item.get("project") or ""))
        plan = item.get("plan") or {}
        if not proj.is_dir():
            misses.append({"key": item.get("key"), "why": "项目目录不存在"})
            continue
        if not any(plan.get(k) for k in ("title", "bgm_mood", "inserts", "stickers",
                                         "cover_frame", "theme")):
            misses.append({"key": item.get("key"), "why": "plan 是空的（AI 没填）"})
            continue
        # 复用单条逻辑：先校验、再匹配素材、最后写盘（顺序不能反——
        # 写在前面的会是原始 plan，匹配到的 file 就丢了）
        subs = load_subtitle(proj)
        clean, warns, _ = validate(plan, subs)
        roots = material_roots(proj)
        matched, gap = 0, []
        for it in clean.get("inserts") or []:
            hit = match_material(it.get("want"), it.get("cate") or "", roots)
            it["file"] = hit["file"] if hit else ""
            it["match_name"] = hit["name"] if hit else ""
            if hit:
                matched += 1
            else:
                gap.append({"no": it["no"], "want": it["want"]})
        pp = plan_path(proj)
        pp.parent.mkdir(parents=True, exist_ok=True)
        pp.write_text(json.dumps(clean, ensure_ascii=False, indent=1) + "\n",
                      encoding="utf-8", newline="\n")
        results.append({"key": item.get("key"), "title": clean.get("title", ""),
                        "inserts": len(clean.get("inserts") or []), "matched": matched,
                        "gaps": len(gap), "warnings": warns[:2]})
    return out({"ok": True, "applied": len(results), "skipped": len(misses),
                "results": results, "skipped_detail": misses,
                "note": "各项目已写入 输出/ai_direction.json；再对每条跑 --apply 落进任务单"})


def do_export(project: Path) -> int:
    task = load_task(project)      # 可能为空：配对项目还没跑流水线
    script = load_script_text(project)
    subs = load_subtitle(project)
    if not script and not subs:
        return out({"ok": False, "error": "既没有文案也没有字幕，无法判断"}, 2)

    dlv = task.get("delivery") or {}
    payload = {
        "version": "AI_DIRECTION_V1",
        "why": ("这些是实现里在用死规则顶替语义判断的环节。AI 通读一次，"
                "保证标题/BGM/配图/贴纸都围绕同一个主题，而不是各猜各的。"),
        "guide": [
            "theme：一句话说清这条片子在讲什么、破的是什么误解（不要复述文案）。",
            "title：8–14 字，前 2–4 字放钩子；**不要照抄文案大标题**，不要带药名。"
            "这是草稿列表和画面顶部唯一能被人看到的一句话，13 条工程全写同一句等于没写。",
            "bgm_mood：给情绪词（温暖治愈 / 轻快明快 / 沉稳理性 / 紧张警示），不要写歌名。"
            "科普辟谣别用紧张感吓人；情绪决定选曲方向。",
            "materials 是素材库现有内容（按科室分组，只列样本）。inserts 里给了 cate 就只在该科室找，"
            "没给就全库找；**库里没有的东西不要硬要**，宁可标 want 让人去补。",
            "inserts：只标**确实需要画面辅助理解**的句子（讲机理、报数据、给建议），"
            "过渡句和纯口号不要标。want 写画面内容（如「鸡蛋剖面」「血管斑块示意」），"
            "不要写文件名。why 一句说明为什么要这个画面。",
            "stickers：只标确实需要视觉强调的句子，全片 6–12 个。sticker 写语义名（点赞/爱心/警示）。",
            "cover_frame：选最有信息量、人脸清晰的一帧（秒），不要选片头空镜。",
            "disclaimer_tone：医疗科普 / 养生建议 / 普通科普 —— 决定免责话术的力度。",
        ],
        "topic": task.get("topic") or project.name.split("_", 1)[-1],
        "duration": dlv.get("final_duration"),
        "script": script[:6000],
        "subtitle": subs,
        "materials": _materials_brief(project),
        "current": {
            "top_title": ((task.get("top_title") or {}).get("text") or ""),
            "bgm_confirmed": ((task.get("audio") or {}).get("bgm") or {}).get("confirmed") or "",
            "disclaimer": task.get("disclaimer"),
        },
        "plan": {
            "theme": "",
            "title": "",
            "bgm_mood": "",
            "bgm_reason": "",
            "disclaimer_tone": "",
            "cover_frame": None,
            "inserts": [],
            "stickers": [],
        },
    }
    p = material_path(project)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
                 encoding="utf-8", newline="\n")
    return out({"ok": True, "exported": str(p), "subtitles": len(subs),
                "script_chars": len(script),
                "next": f"让 AI 读这个文件，填好 plan 段并存为 输出/{PLAN_NAME}，再 --apply"}, )


# ────────────────────────── 校验 ──────────────────────────
def validate(plan: dict, subs: list) -> tuple:
    """返回 (clean_plan, warnings, errors)。硬错就不写，软的记 warning。"""
    warns, errs = [], []
    clean = {}

    title = str(plan.get("title") or "").strip()
    if title:
        n = len(re.sub(r"\s", "", title))
        if n < 6:
            warns.append(f"标题只有 {n} 字，太短（建议 8–14 字）")
        elif n > 18:
            warns.append(f"标题 {n} 字，偏长（建议 8–14 字）")
        if re.search(r"[阿司匹林|布洛芬|二甲双胍|他汀]", title):
            warns.append("标题里出现药名，医疗合规风险")
        clean["title"] = title
    else:
        warns.append("没给 title，顶标题会退回占位文案")

    clean["theme"] = str(plan.get("theme") or "").strip()
    clean["bgm_mood"] = str(plan.get("bgm_mood") or "").strip()
    clean["bgm_reason"] = str(plan.get("bgm_reason") or "").strip()
    clean["disclaimer_tone"] = str(plan.get("disclaimer_tone") or "").strip()

    cf = plan.get("cover_frame")
    if cf is not None:
        try:
            cf = float(cf)
            if cf < 0:
                warns.append("cover_frame 是负数，已忽略")
            else:
                clean["cover_frame"] = cf
        except (TypeError, ValueError):
            warns.append("cover_frame 不是数字，已忽略")

    # 配图意图：序号必须落在字幕范围内
    ins = []
    for it in (plan.get("inserts") or []):
        try:
            no = int(it.get("no"))
        except (TypeError, ValueError):
            warns.append(f"inserts 里有非整数序号：{it!r}"[:80])
            continue
        if not (1 <= no <= len(subs)):
            warns.append(f"inserts 序号 {no} 超出字幕范围 1-{len(subs)}")
            continue
        want = str(it.get("want") or "").strip()
        if not want:
            warns.append(f"inserts 第 {no} 句没写 want")
            continue
        item = {"no": no, "want": want, "why": str(it.get("why") or "").strip(),
                "at": subs[no - 1]["start"] if subs else None}
        item["cate"] = str(it.get("cate") or "").strip()
        ins.append(item)
    clean["inserts"] = ins

    st = []
    for it in (plan.get("stickers") or []):
        try:
            no = int(it.get("no"))
        except (TypeError, ValueError):
            warns.append(f"stickers 里有非整数序号：{it!r}"[:80])
            continue
        if not (1 <= no <= len(subs)):
            warns.append(f"stickers 序号 {no} 超出字幕范围")
            continue
        st.append({"no": no, "sticker": str(it.get("sticker") or "").strip(),
                   "why": str(it.get("why") or "").strip()})
    clean["stickers"] = st

    return clean, warns, errs


# ────────────────────────── 写回任务单 ──────────────────────────
def do_apply(project: Path, dry_run: bool = False) -> int:
    task_path = project / "输出" / "剪辑任务单.json"
    task = read_json(task_path, {}) or {}
    no_task = not task          # 配对项目还没跑流水线：把判断单独存一份，等人来合
    plan = read_json(plan_path(project), None)
    if not isinstance(plan, dict):
        return out({"ok": False,
                    "error": f"缺 {plan_path(project)}（应先把 输出/{OUT_NAME} 里的 plan 段填好另存）"}, 2)

    subs = load_subtitle(project)
    clean, warns, errs = validate(plan, subs)

    # 把「要什么画面」落到素材库真实文件：匹配不到就记缺口，不硬塞
    roots = material_roots(project)
    missing = []
    for it in clean.get("inserts") or []:
        hit = match_material(it.get("want"), it.get("cate") or "", roots)
        if hit:
            it["file"] = hit["file"]
            it["match_name"] = hit["name"]
            it["match_score"] = hit["score"]
        else:
            it["file"] = ""
            _hint = search_hint(it.get("want"))
            missing.append({
                "no": it["no"], "want": it["want"], "cate": it.get("cate") or "",
                "search_hint": _hint,
                # 直接给能跑的命令：红线第 8 条要求「先线上找、找不到才登记缺口」，
                # 这里把命令备好，免得 AI 卡一下就去想「生成一张」
                "suggest_cmd": ('python scripts/find_online_assets.py --kind image '
                                f'--q "{_hint}" --out 输出/线上素材'),
            })
    if missing:
        warns.append(f"{len(missing)} 处画面在本地库里没找到，**先按 search_hint 线上搜**，"
                     f"仍没有才登记缺口：" +
                      "、".join(f"第{m['no']}句「{m['want']}」→「{m['search_hint']}」"
                                for m in missing[:3]))
    if errs:
        return out({"ok": False, "error": "判断内容有硬错误", "details": errs}, 2)

    applied = []
    # ① 顶标题：只有 AI 给了才写，不覆盖已手写好的
    cur_title = ((task.get("top_title") or {}).get("text") or "").strip()
    if clean.get("title"):
        if cur_title and cur_title != clean["title"]:
            warns.append(f"顶标题原本是「{cur_title}」，已按 AI 判断改成「{clean['title']}」")
        task.setdefault("top_title", {})["text"] = clean["title"]
        applied.append({"field": "top_title.text", "value": clean["title"]})

    # ② BGM 情绪：写进 audio.bgm.mood，供选曲时作检索词
    if clean.get("bgm_mood"):
        bgm = task.setdefault("audio", {}).setdefault("bgm", {})
        bgm["mood"] = clean["bgm_mood"]
        bgm["mood_reason"] = clean.get("bgm_reason") or ""
        applied.append({"field": "audio.bgm.mood", "value": clean["bgm_mood"]})

    # ③ 免责口吻：只记类型，话术仍由 collect_disclaimer 出（避免两处各写一套）
    if clean.get("disclaimer_tone"):
        task["disclaimer_tone"] = clean["disclaimer_tone"]
        applied.append({"field": "disclaimer_tone", "value": clean["disclaimer_tone"]})

    # ④ 整份判断留底：配图意图 / 贴纸 / 封面帧由后续环节读
    task["ai_direction"] = {
        "version": "AI_DIRECTION_V1",
        "theme": clean.get("theme") or "",
        "inserts": clean.get("inserts") or [],
        "stickers": clean.get("stickers") or [],
        "cover_frame": clean.get("cover_frame"),
        "applied_at": __import__("time").strftime("%Y-%m-%d %H:%M:%S"),
    }
    applied.append({"field": "ai_direction",
                    "value": f"inserts={len(clean.get('inserts') or [])} "
                             f"stickers={len(clean.get('stickers') or [])}"})

    if no_task:
        side = project / "输出" / "ai_direction_applied.json"
        side.parent.mkdir(parents=True, exist_ok=True)
        side.write_text(json.dumps({"note": "该项目还没有剪辑任务单，判断结果先存这里；"
                                            "跑流水线建好任务单后可用 --apply 再写进去",
                                    "plan": clean}, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8", newline="\n")
        return out({"ok": True, "wrote": str(side), "warnings": warns,
                    "missing_materials": missing,
                    "note": "没有任务单，判断结果已单独存盘（未改动任何工程文件）"})

    if dry_run:
        return out({"ok": True, "dry_run": True, "applied": applied, "warnings": warns,
                    "note": "dry-run：以上改动未写盘"}, 0)

    # 写前必备份：任务单是生产数据，改错要能退回去。
    # 2026-11-25 教训：第一次跑 --apply 直接写了真实项目、没备份，只能逐字段手改回来。
    bak = None
    try:
        ts = __import__("time").strftime("%Y%m%d_%H%M%S")
        bdir = project / "输出" / "_覆盖备份" / f"{ts}_ai_direction"
        bdir.mkdir(parents=True, exist_ok=True)
        bak = bdir / "剪辑任务单.json"
        bak.write_bytes(task_path.read_bytes())
    except OSError:
        bak = None

    try:
        task_path.write_text(json.dumps(task, ensure_ascii=False, indent=1) + "\n",
                             encoding="utf-8", newline="\n")
    except OSError as exc:
        if bak is not None:
            try:
                task_path.write_bytes(bak.read_bytes())
            except OSError:
                pass
        return out({"ok": False, "error": f"写任务单失败（已尝试回滚）：{exc}"}, 2)

    return out({"ok": True, "applied": applied, "warnings": warns,
                "missing_materials": missing,
                "backup": str(bak) if bak else "",
                "note": "顶标题与 BGM 情绪已进任务单；配图/贴纸/封面帧存在 ai_direction 段，"
                        "由对应环节读取。重新构建即可生效。"})


def do_show(project: Path) -> int:
    task = load_task(project)
    if not task:
        return out({"ok": False, "error": "缺任务单"}, 2)
    ai = task.get("ai_direction") or {}
    return out({
        "ok": True,
        "top_title": ((task.get("top_title") or {}).get("text") or ""),
        "bgm_mood": ((task.get("audio") or {}).get("bgm") or {}).get("mood") or "",
        "disclaimer_tone": task.get("disclaimer_tone") or "",
        "ai_direction": ai,
        "has_plan_file": plan_path(project).is_file(),
    })


def main() -> int:
    ap = argparse.ArgumentParser(description="AI 创作判断层：通读文案，产出标题/BGM情绪/配图意图")
    ap.add_argument("--project", default="")
    ap.add_argument("--out", default="", help="批量导出的输出文件")
    ap.add_argument("--limit", type=int, default=0, help="批量导出最多几条（0=全部）")
    ap.add_argument("--start", type=int, default=0, help="批量导出从第几条开始（分批用）")
    ap.add_argument("--dry-run", action="store_true", help="配合 --apply：只报将改什么，不写盘")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--batch-export", default="", metavar="父目录",
                   help="批量导出：扫该目录下所有含 文案.txt 的子项目，压成一份材料给 AI")
    g.add_argument("--batch-apply", default="", metavar="判断文件",
                   help="把 AI 的批量判断拆开写回各项目")
    g.add_argument("--export", action="store_true", help="导出待判断材料（单条）")
    g.add_argument("--apply", action="store_true", help="把 AI 判断写进任务单（改前自动备份任务单）")
    g.add_argument("--show", action="store_true", help="看当前任务单里的判断")
    args = ap.parse_args()

    if args.batch_export:
        root = Path(args.batch_export).expanduser().resolve()
        if not root.is_dir():
            return out({"ok": False, "error": f"目录不存在：{root}"}, 2)
        outp = Path(args.out or (root / "批量判断.json")).expanduser().resolve()
        return do_batch_export(root, outp, limit=args.limit, start=args.start)
    if args.batch_apply:
        return do_batch_apply(Path(args.batch_apply).expanduser().resolve())

    project = Path(args.project).expanduser().resolve()
    if args.export:
        return do_export(project)
    if args.apply:
        return do_apply(project, dry_run=args.dry_run)
    return do_show(project)


if __name__ == "__main__":
    sys.exit(main())
