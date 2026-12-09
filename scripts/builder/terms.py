#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""builder.terms — 术语抽取与重点词表（KEYWORD_JIEBA_V1）。

v3.0 拆分第二块（2026-12-03）。这一组**自包含**：只依赖 `re` 和 jieba，
不反向依赖主构建器，所以搬出来零风险。

里面有三张表，各自作用不同：
- `_HL_NUMBER_RE`  数字+量词（「两周」「三种」），信息量最高，优先着色
- `_HL_TOPIC`      病名/中医证型/长术语（人工维护，比 jieba 准）
- `_HL_WARNING`    警示词（千万/一定/不要…），最泛，最后才用
`extract_terms` 则是兜底：从全片逐字稿抽 TF-IDF 术语，补上述手写表覆盖不到的。
"""
from __future__ import annotations

import re

# 自动挑词的优先级：数字量词 > 强警告词 > 病名/关键名词（每句默认最多 1 处）
# 数字 / 中文数字 + 量词。「两周」「三种」这类要算上（医生最爱说）；
# 但「一个/一种」太常见，中文数字里排除单独的「一」，避免满屏都黄。
_HL_NUMBER_RE = re.compile(
    r"(?:\d+(?:\.\d+)?|[两二三四五六七八九十百千]+)\s*"
    r"(?:%|％|个|次|种|天|周|月|年|岁|克|斤|倍|度|成|条|片|层|步|"
    r"g|kg|mg|ml|mL|cm|mm)")
# 警告词表刻意**不含单字「最」和「别」**：
# 「最」会命中「最后/最近/最常见/最多」，「别」会命中「特别/区别/别人/类别」——
# 中文口播里这两个字几乎总以非警告义出现，实测「最后，把这条转给总熬夜的人」
# 曾被染黄成「最」后，整句可读性反而下降。真正的「最重要/最关键」由
# 「重要」「关键」覆盖，不靠单字。
# 「别」只在祈使位置（句首或标点后）才算警告，见 _HL_BIE_RE。
_HL_WARNING = ("千万", "一定", "必须", "注意", "警惕", "严重", "危险", "不要", "不能",
               "立刻", "马上", "赶紧", "及时", "记住", "重点", "关键",
               "重要", "最先", "首先", "唯一", "只能", "禁止", "避免")
# 祈使「别」：只认句首/标点后的那一处（别熬夜、别乱吃），
# 不认「特别 / 区别 / 类别 / 告别 / 分别」，也不认句首的「别人 / 别的 / 别处」。
_HL_BIE_RE = re.compile(r"(?:^|[，。！？、；：,.!?;:\n])\s*别(?!人|的|处)")
_HL_TOPIC = ("结节", "贫血", "癌症", "肿瘤", "息肉", "囊肿", "结石", "血栓", "斑块",
             "血糖", "血压", "血脂", "尿酸", "胆固醇", "血红蛋白", "缺铁", "含铁",
             "肺结节", "甲状腺", "肝硬化", "胃溃疡", "幽门螺杆菌",
             # 2026-12-02 补：中医证型与常见四字重点词。
             # 同事实测「肝胆湿热」被涂成「证为肝胆」——词表里压根没有四字证型，
             # jieba 又把它切成「证为 / 肝胆」，着色只能命中 2 字。
             # 加进这张表后，「长词优先」规则会自动把被包住的短词剔掉。
             "肝胆湿热", "脾胃湿热", "下焦湿热", "湿热蕴结", "湿热下注", "寒湿困脾",
             "痰湿内阻", "气血两虚", "气血不足", "气滞血瘀", "气阴两虚", "阴虚火旺",
             "阳虚水泛", "脾肾阳虚", "脾胃虚弱", "脾胃虚寒", "脾虚湿盛", "肝郁气滞",
             "肝气郁结", "肝阳上亢", "肝肾阴虚", "心脾两虚", "心血不足", "瘀血阻络",
             "辨证论治", "疏肝理气", "健脾祛湿", "活血化瘀", "化痰散结", "益气养血",
             # 四字以上西医术语（长词优先保住整词不被截半）
             "胰岛素抵抗", "代谢综合征", "动脉粥样硬化", "糖化血红蛋白", "低密度脂蛋白",
             "高密度脂蛋白", "空腹血糖", "餐后血糖", "甲状腺功能", "良性肿瘤",
             "恶性肿瘤", "癌前病变", "心肌梗死", "脑供血不足", "自主神经")

# ===== jieba 术语补充（KEYWORD_JIEBA_V1）=====
# 病名词表只有 24 个，真实稿子里的「胰岛素抵抗 / 糖化血红蛋白 / 下焦湿热 /
# 低密度脂蛋白」补不完 —— 靠手写词表永远追不上医生说什么。
# 装了 jieba 就从**整条片子的逐字稿**里抽一次术语集（词性过滤 + TF-IDF 权重），
# 逐句只做「这个词在不在本句」的匹配。
#
# 为什么必须「全片抽一次」而不是逐句抽：TF-IDF 依赖全片统计，逐句单独抽时
# 同一个词的权重会跳，高亮位置就跟着闪；而且短句样本太小，TF-IDF 基本等于乱猜。
_HL_TERM_POS = ("n", "nz", "vn", "an", "eng")
# 词性对了但没有信息量的词。短稿上 TF-IDF 最容易把这几类顶到前面：
# 「画面 / 有关 / 可能 / 状态 / 模式」—— 它们确实是名词，但不是这条片子的重点。
_HL_TERM_STOP = frozenset("""
画面 有关 可能 情况 问题 时候 东西 意思 方式 方法 过程 结果 感觉 觉得
知道 看到 出现 开始 时间 地方 部分 事情 内容 状态 模式 程度 范围 原因
一会 一会儿 一下子 大家 自己 我们 你们 他们 别人 什么 怎么 这样 那样
""".split())
_JIEBA_AN = None


def _jieba_analyse():
    """拿 jieba.analyse；没装返回 None（调用方退回词表，不报错、不阻断）。"""
    global _JIEBA_AN
    if _JIEBA_AN is None:
        try:
            import jieba
            import jieba.analyse  # noqa: F401
            jieba.setLogLevel(60)          # 关掉 "Building prefix dict" 之类日志
            _JIEBA_AN = jieba.analyse
        except Exception:                   # noqa: BLE001
            _JIEBA_AN = False
    return _JIEBA_AN or None


def extract_terms(texts, conf=None) -> dict:
    """从全片逐字稿抽术语集 → {词: 权重}。没装 jieba 返回 {}（行为与不装时一致）。

    只取名词性词（n/nz/vn/an/eng），带一个相对权重下限：
    低于「头条词的 26%」一律丢掉，否则「有关 / 画面」这种也会被当成术语。
    """
    an = _jieba_analyse()
    if an is None:
        return {}
    conf = conf or {}
    body = "\n".join(str(t or "") for t in texts)
    if len(body) < 20:
        return {}
    # 术语数量按片长给：30 秒口播 8 个够用，3 分钟给到 40 个
    topk = int(conf.get("terms_topk") or max(8, min(40, len(body) // 45)))
    try:
        got = an.extract_tags(body, topK=topk * 2, allowPOS=_HL_TERM_POS, withWeight=True)
    except Exception:                       # noqa: BLE001
        return {}
    if not got:
        return {}
    floor = float(conf.get("terms_floor", 0.26) or 0.26) * float(got[0][1])
    out = {}
    for w, wt in got:
        w = str(w or "").strip()
        if not (2 <= len(w) <= 6) or w in _HL_TERM_STOP:
            continue
        if w.isdigit() or _HL_NUMBER_RE.fullmatch(w):
            continue
        if wt <= floor:
            continue
        out[w] = float(wt)
        if len(out) >= topk:
            break
    return out


# 十轨契约（TRACK_LAYOUT_V2）：剪映 UI 按素材类型分组显示，同组内按创建顺序。
# 因此「滤镜在最上、转场音效在最下」靠类型+创建顺序共同保证：
#   0 滤镜(filter) → 1-3 文字(text) → 4 贴纸(sticker/video) → 5-6 画面(video)
#   → 7-9 声音(audio: 原声/BGM/转场音效)
# 滤镜走「剪映原生滤镜」：只写 effect_id/resource_id，由剪映自己渲染，不落 LUT。
# 强度是 0–100（不是 0–1）；素材必须落在 materials.effects —— 剪映 videoeditor.dll
# 自己的注释就写着 "AI filters persist in effects"，与贴纸走 resource_id 是同一套机制。
FILTER_TYPE_NAME = "青橙电影"
# v2.24：滤镜轨默认不建（见 filter_allowed），这里只是「显式开启但没写强度」时的兜底。
# 原来是 68，会把诊室自然光下的肤色推得很重；真要靠滤镜调色的人一定会写 intensity，
# 没写的人多半是随手开的，给个不至于毁画面的保守值。
FILTER_INTENSITY = 30.0

DEFAULT_TOP_TITLE = "健康科普：先把结论说清楚"
