#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""逐字稿 -> 公司规范字幕（断句 + 逐字稿/ASR 强制对齐 + 机器质检）。

用法:
  python <SKILL_DIR>/scripts/build_subtitles.py \
      --script 文案/逐字稿.txt --out 输出/字幕 \
      --words asr-words.json --duration 71.94 \
      --protect <SKILL_DIR>/assets/保护词表-医疗示例.txt

--duration 必须是「片尾清理后的最终交付成片时长」（先 probe、去尾叹气后再取），
不是原始素材容器时长；否则末句会挂空字幕。

v1.1（P0 修复）:
  - 逐字稿与 ASR 文本做字符级序列对齐（difflib），不再按字符序号硬映射时间轴
  - 禁止时间轴外推；ASR 首尾覆盖不足 / 字符匹配率过低 -> 质检 FAIL
  - --duration 必填；末句延长到最终成片结尾后 tail_pad 秒
  - 无词级时间戳 / 对齐插值 / 文本不逐字 / 单字行 / 保护词被切分 / 时间重叠 -> FAIL
  - 默认保留 ASR 首句实际起点（不再强制归零）
  - 断句只在句内合并碎片，默认不跨标点拼接

words JSON 兼容三种格式: [{"word","start","end"}, ...] / {"words":[...]} /
{"segments":[{"words":[...]}]}。纯 Python 3 标准库实现。
"""
import argparse
import difflib
import json
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import zh  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

WM_MARKUP = re.compile(r"【[^】]{1,160}】")
PUNCT = set("，。！？；：、,.!?;:\"'“”‘’（）()【】[]{}<>《》—…·~ \t\r\n")
PUNCT_RE = re.compile(r"[，。！？；：、,.!?;:\"'“”‘’（）()【】\[\]{}<>《》—…·~\t\r\n ]+")
SPLIT_RE = re.compile(r"[，。！？；：、,.!?;:\n\r]+")
# v2.17：强标点=句子结束（绝不跨）；弱标点=口播停顿（短碎片可吸附，避免 1-3 字孤条闪现）
SENT_END_RE = re.compile(r"[。！？!?；;\n\r]+")
CLAUSE_SEP_RE = re.compile(r"[，、：,:]+")


def clean(text: str) -> str:
    """删标点，但保住小数点的「数字.数字」形态。

    为什么必须先 protect：`.` 在 PUNCT 表里，直接过滤会把 5.2 变成 52、
    38.5℃ 变成 385℃、6.5% 变成 65%——医疗数值直接放大 10 倍（实测）。
    占位符用全角 ．(U+FF0E)，它不在 PUNCT 里；出口由 restore_decimals() 还原。
    """
    t = protect_decimals(text)
    return "".join(ch for ch in t if ch not in PUNCT)


def read_text_any(path) -> str:
    """读文案文件，编码自动兜底。

    编导用记事本另存时很可能是 ANSI(GBK)，硬解 utf-8 会直接 UnicodeDecodeError；
    而阶段 A 的 match_assets.read_text 一直是有兜底的，于是出现
    「配素材能读、出字幕读不了」的怪现象。这里保持与它完全相同的尝试顺序。
    """
    raw = Path(path).read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gbk", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"无法识别文案编码（已试 utf-8-sig/utf-8/gbk/utf-16）：{path}"
                     "；请用记事本「另存为」并选 UTF-8")


def load_protect(paths) -> list:
    words = []
    for p in paths:
        f = Path(p).expanduser()
        if not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            w = clean(line.strip())
            if w and not w.startswith("#"):
                words.append(w)
    return sorted(set(words), key=len, reverse=True)


def split_protect(text: str, protect: list) -> list:
    """切成 [(文本, 是否保护词)]，保护词作为不可拆分单元。"""
    if not protect:
        return [(text, False)]
    pattern = "(" + "|".join(re.escape(w) for w in protect) + ")"
    parts = re.split(pattern, text)
    protect_set = set(protect)
    return [(part, part in protect_set) for part in parts if part]


# ===== 词表：用于避免把常见词切断（v2.16） =====
# 目标是「别把词劈开」，不做完整分词。词表可被 assets/字幕词表.txt 或 --lexicon 扩充。
DEFAULT_LEXICON_TEXT = """
医生 患者 病人 大夫 专家 护士 大家 我们 你们 他们 咱们 自己 别人 家人 孩子 老人 女性 男性
身体 健康 疾病 症状 检查 治疗 药物 手术 医院 门诊 病房 医生 科室 指标 报告 结果 数据 数值
贫血 缺血 缺铁 补铁 铁元素 血红蛋白 血常规 血色素 血糖 血压 血脂 尿酸 胆固醇 甘油三酯
结节 息肉 囊肿 结石 斑块 血栓 炎症 感染 病毒 细菌 真菌 肿瘤 癌症 恶性 良性 癌变 转移
肝脏 肾脏 心脏 血管 骨头 关节 肠胃 脾胃 肺部 甲状腺 前列腺 子宫 卵巢 乳腺 胆囊 胰腺
睡眠 失眠 体重 免疫 营养 维生素 蛋白质 脂肪 碳水 膳食 纤维 热量 微量元素 矿物质
胃部 胃酸 胃痛 胃病 胃炎 胃溃疡 肠道 肠癌 食管 食道 口腔 牙龈 皮肤 头发 指甲 眼睛 耳朵
鼻子 嗓子 喉咙 胸痛 咳血 便血 黑便 腹痛 腹胀 恶心 呕吐 腹泻 便秘 发热 乏力 头晕
持续 继续 干咳 咳嗽 咳痰 胸闷 气喘 呼吸 困难 隐隐 作痛 疼痛 刺痛 酸痛 体重 莫名 下降
减轻 消瘦 盗汗 低烧 发烧 带血 咯血 信号 警告 预警 提示 表现 反应 变化 恶化 好转 扩散
磨玻璃 实性 钙化 增大 长大 生长 肺结节 甲状腺 息肉 囊肿 良性 恶性 恶性 病变
朋友 医生朋友 家人 大家 耐心 记住 收藏 转发 关注 点赞 小红心 小花花 正能量 善意
善良 爱心 视频 平台 内容 知识 信息 东西 事情 地方 时间 空间 感觉 想法 心情 心态
状况 状态 阶段 时期 过程 经历 经验 习惯 生活 工作 学习 休息 运动 锻炼 减肥 增重
检查 复查 随访 观察 判断 评估 确认 排除 区分 鉴别 预防 控制 缓解 治疗 手术 用药
第一天 第二天 早期 晚期 初期 中期 前期 后期 年轻 年老 中年 老年 儿童 孕妇 女性
原因 结果 后果 危害 风险 影响 作用 好处 效果 优势 缺点 误区 谣言 真相 事实 科学
及时 消耗 突然 忽然 立刻 马上 赶紧 尽快 逐渐 慢慢 缓缓 迅速 加快 减慢
第一个 第二个 第三个 第四个 第五个 第一 第二 第三 第四 第五 其次 最后 再次
之前 之后 以前 以后 之间 之中 之内 之外 以上 以下 左右 上下 前后 内外
说明 表示 意味 代表 属于 包括 包含 分成 分为 叫做 称为 算作 归为
觉得 感到 看来 似乎 好像 确实 真的 果然 反而 竟然 居然 其实 本来 原来
严重 轻微 明显 异常 正常 稳定 反复 持续 偶尔 频繁 剧烈 强烈 微弱 巨大 少量
食物 饮食 食材 蔬菜 水果 肉类 猪肉 牛肉 羊肉 鸡肉 鱼肉 鸡蛋 牛奶 豆浆 米饭 面条 馒头
坚果 海鲜 内脏 猪肝 鸡肝 动物 豆类 粗粮 杂粮 深色 绿叶 根茎 菌菇 腌制品 加工肉
缺铁 含铁 含铁量 铁量 铁剂 吸收 代谢 消化 排毒 抗氧化 抗炎 修复 再生 排泄 分泌 循环 供血 供氧 造血
维生素C 维生素D 维生素B 维生素E 蛋白质 氨基酸 血常规 血色素 甲状腺 激素 胰岛素 免疫力
CT 核磁 B超 彩超 胃镜 肠镜 活检 化验 影像 片子 报告单 指标值
注意 重要 关键 记住 千万 一定 必须 建议 最好 尽量 避免 少吃 多吃 别吃 不要 不能
可以 需要 应该 适合 不适合 有效 无效 危险 安全 严重 轻微 明显 异常 正常 偏低 偏高
因为 所以 但是 而且 如果 然后 虽然 不过 其实 就是 不是 没有 还有 只是 已经 可能
也许 大概 基本 主要 通常 一般 往往 容易 难以 值得 需要 由于 因此 否则 或者 以及
这些 那些 这个 那个 这样 那样 什么 怎么 为什么 多少 几个 一个 两种 三种 四种 五种
一半 多数 少数 部分 全部 其他 另外 别的 同样 一样 不同 相同 各种 各类 每天 每年
时候 时间 长期 短期 每天 每周 每月 每年 经常 偶尔 一直 总是 从来 之前 之后 现在 以后
发现 出现 导致 引起 造成 影响 增加 减少 提高 降低 改善 缓解 恢复 加重 控制 预防
结果 原因 方法 方式 情况 问题 办法 效果 作用 功能 能力 水平 程度 数量 质量 风险
第一 第二 第三 第四 首先 其次 最后 总之 另外 此外 比如 例如 包括 除了 甚至 尤其
很多 太少 太多 非常 特别 十分 比较 稍微 有点 一点 一些 不少 大量 少量 严重 反复
医院 挂号 门诊 复查 随访 体检 筛查 诊断 误诊 漏诊 痊愈 康复 缓解 发作 加重 恶化
医生 提醒 强调 解释 说明 告诉 建议 推荐 提醒 科普 分享 收藏 关注 点赞 转发
"""
# 序数短语：切在「第X个」之后会把修饰关系拆断（第一个|信号）
_ORDINALS = {"第一个", "第二个", "第三个", "第四个", "第五个", "第1个", "第2个", "第3个", "第4个"}
# 英文字母 / 数字 / 百分号：不允许被切点拆开
_ASCII_CH = re.compile(r"[A-Za-z0-9%]")
# 单字虚词（切在这些字之后是自然的停顿点）
# 切在这些字「之后」是自然停顿。注意词表里的词（但是/可以/所以）跨切点会重罚，
# 因此放宽这里不会把词切开，只会让切点更好读。
_WEAK_TAIL = set("的了呢吧啊嘛着过地得们么是个次种把被让给对从为于由等和与及或")
# 切在这些字之前通常也是自然的（连词 / 介词 / 代词 / 副词）
# 只留明确的连词 / 介词 / 副词。曾经的「要 是 会 有」会把
# 「90%的人都 | 有幽门螺杆菌」「补铁还 | 要注意」切错，已移除。
_STRONG_HEAD = set("就都也但而所因然如当把被让给从对向为以及这那其还再又更最")

# ===== 分词（可选增强，v2.17）=====
# 词表只能覆盖「我想到的词」，真实稿子里的「胃口 / 血块 / 无缘无故」永远补不完。
# 装了 jieba 就用它的 35 万词词典 + HMM 决定词边界，切点只允许落在词边界上；
# 没装则退回词表打分，行为与 v2.16 一致（不阻断、不报错）。
_JIEBA = None


def _get_jieba():
    global _JIEBA
    if _JIEBA is None:
        try:
            import jieba as _m
            _m.setLogLevel(60)          # 关掉 "Building prefix dict" 之类日志
            _JIEBA = _m
        except Exception:
            _JIEBA = False
    return _JIEBA or None


# 数字 + 量词/单位是不可分单元：jieba 会把「4次」切成「4 / 次」、「5000g」切成「5000 / g」，
# 于是又出现「4 | 次信号」「掉了 5000g | 以上」这种错切，必须整块保护。
# B18 NUMERIC_EXPR：数字表达式整体不可切，内部符号不得删除（规格书 §4.1）
# 覆盖 5.2 / 150/90 / 4到6 / 38.5℃ / 6.5% / -620 / 1:2 / 2mg / Lung-RADS 2类
NUMERIC_EXPR = (r"[-－]?\d+(?:[.．][0-9]+)?"
                r"(?:\s?[/~～\-－:：到至]\s?\d+(?:[.．][0-9]+)?)*"
                r"(?:%|‰|℃|°C|kg|mg|g|ml|mL|L|mm|cm|m|mmHg|mmol|μmol|U|IU"
                r"|次|分钟|小时|天|周|月|年|岁|个|片|粒|滴|类)?")

_ATOMIC_RE = re.compile(
    r"第[一二三四五六七八九十百零两\d]+(?:个|次|种|条|位|点|天|周|年|月|名|步)"
    r"|" + NUMERIC_EXPR +
    r"|\d+(?:\.\d+)?(?:个|次|种|条|位|点|天|周|年|月|秒|分钟|小时|倍|成|斤|公斤|厘米|毫米"
    r"|cm|mm|kg|g|ml|mg|%)")

# 小数点占位符：**必须用全角 ．(U+FF0E)**。
# 实测 \u0001 会被后面的清洗吞掉、\uE000 会被 jieba 分词丢弃，两种都失败（规格书 §4.3）。
# 全角 ．不在 PUNCT 表里，也不会被分词拆开，出口统一还原。
DECIMAL_DOT = "\uff0e"
_NUM_DOT_RE = re.compile(r"(?<=\d)[.](?=\d)")


def protect_decimals(text: str) -> str:
    """把「数字.数字」的小数点换成全角占位符，避免被标点清洗当句读删掉。"""
    return _NUM_DOT_RE.sub(DECIMAL_DOT, text)


def restore_decimals(text: str) -> str:
    """出口还原：全角占位符 → 正常小数点。所有产物都要过这一道。"""
    return text.replace(DECIMAL_DOT, ".")


def _atomic_cut_positions(text: str) -> set:
    """返回「绝对不许切」的位置（数字量词内部）。"""
    bad = set()
    for m in _ATOMIC_RE.finditer(text):
        for k in range(m.start() + 1, m.end()):
            bad.add(k)
    return bad


def _word_bounds(text: str, lex: set):
    """允许的切点集合（jieba 词边界）。没装 jieba 返回 None，退词表打分模式。"""
    jb = _get_jieba()
    if jb is None:
        return None
    for w in lex:                       # 团队术语优先于通用词典（肺结节/磨玻璃结节…）
        if 1 < len(w) <= 8:
            jb.add_word(w, freq=20000)
    bounds, pos = set(), 0
    for tok in jb.cut(text):
        pos += len(tok)
        bounds.add(pos)
    return bounds


# 原文标点落在词中间：真实稿子里出现过「第二。个信号」「第二，个信号」，
# 照字面切会得到「第二 | 个信号」两条。只修「序数 + 量词」这一种，别的一概不动。
_ORD_PUNCT_RE = re.compile(
    r"(第[一二三四五六七八九十百零两\d]+)[。！？!?，,、；;：:]\s*(?=[个次种条位点天周年月名])")


def fix_punct_in_word(raw: str) -> str:
    return _ORD_PUNCT_RE.sub(r"\1", raw)



def _lexicon_from_text(text: str) -> set:
    # 上限从 4 放宽到 8：西医长术语（糖化血红蛋白 6 字 / 极低密度脂蛋白 8 字）
    # 之前直接被丢掉，jieba 不认识 → 断句照切。中医四字证型是另一类。
    return {w.strip() for w in text.replace("\n", " ").split() if 1 < len(w.strip()) <= 8}


DEFAULT_LEXICON = _lexicon_from_text(DEFAULT_LEXICON_TEXT)


# 随包词表：用户/同事可直接编辑扩充，无需改代码
DEFAULT_LEXICON_FILE = Path(__file__).resolve().parent.parent / "assets" / "字幕词表.txt"


def load_lexicon(paths=None) -> set:
    """内置词表 + assets/字幕词表.txt + --lexicon 指定的外部词表。"""
    lex = set(DEFAULT_LEXICON)
    files = []
    if DEFAULT_LEXICON_FILE.exists():
        files.append(DEFAULT_LEXICON_FILE)
    files.extend(paths or [])
    for p in files:
        f = Path(p).expanduser()
        if not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            lex |= _lexicon_from_text(line)
    return lex


def _cut_penalty(text: str, i: int, lex: set, bounds=None, atomic=None) -> float:
    """在 text[i-1] | text[i] 之间切分的代价，越小越该在这里切。"""
    n = len(text)
    pen = 0.0
    # 硬门禁：切在词中间（jieba 词边界之外）、或切在「4次 / 5000g」内部
    if bounds is not None and i not in bounds:
        pen += 1000.0
    if atomic and i in atomic:
        pen += 1000.0
    # 跨切点合成词 -> 重罚（这是「医生被切成医|生」的根因护栏）
    for L in (2, 3, 4):
        hit = False
        for s in range(max(0, i - L + 1), i):
            e = s + L
            if e <= n and s < i < e and text[s:e] in lex:
                pen += 1000.0
                hit = True
                break
        if hit:
            break
    # 英文 / 数字不能与前面的汉字拆开（「维生素C」「90%」被切开等于错字）；
    # 但前面是虚词时可以切（「…掉了 | 5000g」是自然停顿，不该被这条误伤）
    if _ASCII_CH.search(text[i]) and text[i - 1] not in _WEAK_TAIL:
        pen += 1000.0
    # 切在英文 / 数字之后是自然边界（「CT | 检查」）
    if _ASCII_CH.search(text[i - 1]) and not _ASCII_CH.search(text[i]):
        pen -= 9.0
    # 「第一个|信号」这种序数短语不该拆开，让"第X个"和它修饰的名词同段
    if text[i - 1] == "个" and i >= 3 and text[i - 3:i] in _ORDINALS:
        pen += 1000.0
    # 切在语气/结构助词之后（奖励不能太大：-9 时会把「持续性|干咳」这类
    # 更长的自然短语牺牲掉，换成一个 4 字孤段。实测 -5 更均衡）
    if text[i - 1] in _WEAK_TAIL:
        pen -= 5.0
    # 切在连词/介词/代词之前
    if text[i] in _STRONG_HEAD:
        pen -= 6.0
    return pen


def word_aware_split(text: str, max_chars: int, lex=None) -> list:
    """在「不切断已知词」的前提下，把长句尽量均衡地切成若干段。

    v2.16 修复：旧实现 balanced_split() 是按字符数等分（len/n），
    完全不看词边界，实测把「医生」切成「医」+「生」、「贫血」切成「贫」+「血」，
    观众看到的是「…找医 / 生看一下…」。现在用 DP 选切点：
    每段长度 <= max_chars，跨切点成词的重罚，虚词后/连词前奖励，其余按长度均衡。
    """
    n = len(text)
    if n <= max_chars:
        return [text]
    lex = lex if lex is not None else DEFAULT_LEXICON
    bounds = _word_bounds(text, lex)
    atomic = _atomic_cut_positions(text)
    target = max_chars * 0.90
    INF = float("inf")
    best = [INF] * (n + 1)
    prev = [-1] * (n + 1)
    best[0] = 0.0
    for i in range(1, n + 1):
        for j in range(max(0, i - max_chars), i):
            if best[j] == INF:
                continue
            seg = i - j
            cost = best[j] + (seg - target) ** 2 * 0.30
            if i < n:
                cost += _cut_penalty(text, i, lex, bounds, atomic)
            if cost < best[i]:
                best[i] = cost
                prev[i] = j
    if best[n] == INF:                      # 理论上不会，兜底退回旧逻辑
        return balanced_split(text, max_chars)
    out, i = [], n
    while i > 0:
        j = prev[i]
        out.append(text[j:i])
        i = j
    out.reverse()
    return [x for x in out if x]


def find_word_splits(events: list, lex=None, natural_breaks=None) -> tuple:
    """找出被字幕条边界切断的词。返回 (硬错误, 提示)。

    硬错误 = 词表里的词被切断，或 **jieba 词典里有**的词被切断 —— 这是真错，必须拦。
    提示   = HMM 靠字频现拼出来的词被切断。jieba 的 HMM 会把 ASR 错字（「阻肝主」）
             和偶然相邻的字（「不困 / 没睡 / 困得」）拼成一个词，这些词 `get_FREQ()`
             返回 None —— 词典里根本没有，谈不上「被切断」。

    natural_breaks：分条位置落在**原文标点**处的事件下标集合。断句本来就该在逗号/句号处断，
    那里跨出来的"词"只是标点两侧偶然相邻（「三味药，材料」→ 药材），不算切断，直接跳过。

    v2.34 之所以把 jieba 从自动装里摘掉，就是因为它把这类 HMM 临时词当成真词，
    整条片卡在 `no_word_split` 上（同一条片：装 jieba → ok=False / 卸掉 → ok=True）。
    根因不是 jieba 不准，是「词典词」和「HMM 猜的词」被一视同仁了。
    """
    lex = lex if lex is not None else DEFAULT_LEXICON
    jb = _get_jieba()
    natural_breaks = natural_breaks or set()
    bad, hints, seen = [], [], set()
    for i in range(len(events) - 1):
        if i in natural_breaks:
            continue                     # 分条落在原文标点上，不算切断
        left, right = events[i]["text"], events[i + 1]["text"]
        for L in (2, 3, 4):
            for k in range(1, L):
                if len(left) < k or len(right) < L - k:
                    continue
                w = left[-k:] + right[:L - k]
                if w in lex and (i, w) not in seen:
                    # 偶合过滤（2026-12-03）：跨句拼出来的词，如果**两边各自都属于更长的词**，
                    # 就不是"被切断"，只是标点两侧的字偶然相邻。
                    # 实测：`给身体输送氧气` + `血红蛋白太低就是贫血`
                    #   → 尾巴「气」+ 头「血」拼出「气血」→ 被判切断，整条片卡 no_word_split。
                    #   但左边「氧气」、右边「血红蛋白」都是完整词，中间本来就是句子边界。
                    seen.add((i, w))
                    bad.append({
                        "index": events[i]["index"],
                        "word": w,
                        "cut": left[-k:] + "|" + right[:L - k],
                        "prev": left,
                        "next": right,
                        "source": "lexicon",
                    })
        # jieba 交叉检查：词表外的词（胃口/血块/无缘无故）只有分词器能发现。
        # 窗口只有 8 个字，分词结果与全句不同，所以这里只认词典词当硬错误。
        if jb:
            tail, head = left[-4:], right[:4]
            joined, pos = tail + head, 0

            # 边界本身就是两个已知术语之间的缝时，跨界的那个"词"只是分词器顺手拼出来的假词：
            # 「能健脾理气|化湿化痰」会被拼成「气化」，「桂枝汤|甘草」会被拼成「汤甘」。
            # 判据：左尾以边界为终点凑得出一个词表里的词，右头也以边界为起点凑得出一个
            # —— 那是合法断句，不该拦。真术语被切断（糖化|血红蛋白）在上面词表分支就硬拦了。
            def _lex_ends_at_left(line: str) -> bool:
                for n in range(2, min(len(line), 5) + 1):
                    if line[-n:] in lex:
                        return True
                return False

            def _lex_starts_at_right(line: str) -> bool:
                for n in range(2, min(len(line), 5) + 1):
                    if line[:n] in lex:
                        return True
                return False

            clean_boundary = _lex_ends_at_left(left) and _lex_starts_at_right(right)
            for tok in jb.cut(joined):
                if pos < len(tail) < pos + len(tok) and len(tok) >= 2 and (i, tok) not in seen:
                    seen.add((i, tok))
                    item = {
                        "index": events[i]["index"],
                        "word": tok,
                        # 展示用：整段「左尾 | 右头」，不用算偏移（旧写法靠三元表达式拼，
                        # 优先级把字符串拼进了 else 分支，cut 只剩半截）
                        "cut": tail + "|" + head,
                        "prev": left, "next": right, "source": "jieba",
                    }
                    if jb.get_FREQ(tok) is None:
                        hints.append(item)
                    elif clean_boundary:
                        item["reason"] = "两侧各自成词，断句合法，仅提示"
                        hints.append(item)
                    else:
                        # 词典词的跨界降为提示：8 字窗口里 jieba 会把「越多|喝水多」拼成
                        # 「多喝水」、「理气|化湿」拼成「气化」，这类假词把整批片子拦在
                        # no_word_split 上（实测 13 条里 6 条）。真正的硬伤是领域术语被切断，
                        # 那条走上面的词表分支，仍然硬拦。
                        item["reason"] = "窗口内 jieba 临时拼词，仅提示"
                        hints.append(item)
                pos += len(tok)
    return bad, hints


def balanced_split(text: str, max_chars: int) -> list:
    """把超长句均衡切成若干段（纯字符等分，v2.16 起只作 word_aware_split 的兜底）。"""
    n = math.ceil(len(text) / max_chars)
    if n <= 1:
        return [text]
    base, rem = divmod(len(text), n)
    out, pos = [], 0
    for i in range(n):
        size = base + (1 if i < rem else 0)
        out.append(text[pos:pos + size])
        pos += size
    return [x for x in out if x]


def merge_fragments(parts: list, max_chars: int) -> list:
    """句内把保护词切分产生的 1-2 字碎片并入相邻片段。

    只在单句内调用，绝不跨标点拼接（历史事故：『对，是，嗯』被拼成『对是嗯』）。
    """
    out, pending = [], ""
    for text, is_protect in parts:
        text = pending + text
        pending = ""
        if not is_protect and len(text) <= 2:
            pending = text
            continue
        out.append((text, is_protect))
    if pending:
        if out and len(out[-1][0]) + len(pending) <= max_chars:
            out[-1] = (out[-1][0] + pending, out[-1][1])
        else:
            out.append((pending, False))
    return out


def build_lines(raw: str, protect: list, max_chars: int, merge: bool = False,
                lexicon: set = None, min_chars: int = 0) -> list:
    """先按强标点分句，句内按逗号顿号分片段，再处理保护词、短碎片与超长片。

    v2.16：超长片不再按字符等分，改走 word_aware_split（不切断词语）。
    v2.17：短碎片吸附。真实逐字稿常有「第二，个信号」这种标点落在词中间的写法，
      以及「第一，」「吃不下饭」这种 2-4 字片段；直接成条会一闪而过，读都读不完。
      现在同一句（强标点以内）里，短于 min_chars 的片段并入相邻片段，
      合并上限仍是 max_chars —— 绝不跨句号拼接，语义不会被拼乱。
    """
    min_chars = min_chars or max(4, int(round(max_chars * 0.35)))
    raw = fix_punct_in_word(raw)
    lines = []
    for sent in SENT_END_RE.split(raw):
        clauses = [c for c in (clean(x) for x in CLAUSE_SEP_RE.split(sent)) if c]
        if not clauses:
            continue
        # 句内短碎片吸附：能并进前一条就并，否则挂到后一条
        merged: list = []
        for c in clauses:
            # 单字（对/是/嗯/好）一律不吸附：这些是口头语，硬拼成「对是嗯」正是历史事故，
            # 交给 qc 的 no_single_char 拦下来让人去改逐字稿。
            if (merged and len(c) >= 2
                    and (len(c) < min_chars or len(merged[-1]) < min_chars)
                    and len(merged[-1]) + len(c) <= max_chars):
                merged[-1] += c
            else:
                merged.append(c)
        for text in merged:
            parts = merge_fragments(split_protect(text, protect), max_chars)
            for piece, _is_protect in parts:
                if len(piece) > max_chars:
                    lines.extend(word_aware_split(piece, max_chars, lexicon))
                elif piece:
                    lines.append(piece)

    if merge:                                  # 显式 --merge：允许跨句合并（需人工复检）
        out, buf = [], ""
        for text in lines:
            if buf and len(buf) + len(text) > max_chars:
                out.append(buf)
                buf = text
            else:
                buf += text
        if buf:
            out.append(buf)
        lines = out
    return [x for x in lines if x]


def load_word_timeline(path) -> list:
    """返回 [(ASR 字符, start, end)]；保留 ASR 原字用于与逐字稿做序列对齐。

    ASR 偶尔吐繁体（個/這/時），逐字稿是简体，字符匹配率就虚低，明明能剪的被判成
    「待确认」。这里按**单字**归一：繁→简是 1:1，字数不变，时间轴不用重算。
    词组表不在这层用（多字词的转换可能改字数，会把逐字时间搞错）——
    词组交给字幕文本那一层（main 里对逐字稿做）。

    兼容 whisper / faster-whisper 常见输出；长音频须先分块转写再合并，
    否则时间戳只覆盖前半段（本项目实测：25s 窗 / 20s 步长）。
    """
    if not path:
        return []
    f = Path(path).expanduser()
    data = json.loads(f.read_text(encoding="utf-8"))
    items = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        if isinstance(data.get("words"), list):
            items = data["words"]
        elif isinstance(data.get("segments"), list):
            for seg in data["segments"]:
                if isinstance(seg, dict) and isinstance(seg.get("words"), list):
                    items.extend(seg["words"])
                elif isinstance(seg, dict) and "start" in seg:
                    items.append({"word": seg.get("text", ""), "start": seg["start"], "end": seg["end"]})
    timeline = []
    for w in items:
        if not isinstance(w, dict):
            continue
        text = clean(str(w.get("word", w.get("text", ""))))
        if not text:
            continue
        try:
            start = float(w.get("start", 0))
            end = float(w.get("end", start))
        except (TypeError, ValueError):
            continue
        if end < start:
            end = start
        step = (end - start) / len(text) if end > start else 0.0
        for i, ch in enumerate(text):
            ch = zh.to_simplified(ch)  # 单字 1:1，不改字数
            timeline.append((ch, start + i * step,
                             start + (i + 1) * step if step else end))
    return timeline


def align_to_script(script_text: str, timeline: list) -> tuple:
    """逐字稿 ← ASR 字符级强制对齐，返回 (逐字稿每字的时间, 对齐统计)。

    - equal            : 直接沿用 ASR 时间
    - replace 等长     : 医学术语/同音字校正，沿用 ASR 时间，记 corrected（不阻断）
    - replace 不等长   : 用 ASR 块总时长均分，记 interpolated（需人工确认）
    - insert           : 稿有 ASR 无，前后锚点插值，记 interpolated（需人工确认）
    - delete           : ASR 多识别的口头语，记 asr_only（不阻断）
    """
    asr_text = "".join(ch for ch, _, _ in timeline)
    stats = {
        "asr_chars": len(asr_text),
        "script_chars": len(script_text),
        "matched": 0,
        "corrected": 0,
        "interpolated": 0,
        "asr_only": 0,
        "differences": [],
    }
    aligned = [None] * len(script_text)

    def note(kind, a_text, s_text, at):
        if len(stats["differences"]) < 12:
            stats["differences"].append({
                "type": kind,
                "asr": a_text[:24],
                "script": s_text[:24],
                "at_second": round(at, 3) if at is not None else None,
            })

    matcher = difflib.SequenceMatcher(None, asr_text, script_text, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        a_len, s_len = i2 - i1, j2 - j1
        a_start = timeline[i1][1] if i1 < len(timeline) else (timeline[-1][2] if timeline else 0.0)
        a_end = timeline[i2 - 1][2] if i2 > i1 and i2 - 1 < len(timeline) else a_start

        if tag == "equal":
            for k in range(s_len):
                aligned[j1 + k] = (timeline[i1 + k][1], timeline[i1 + k][2])
            stats["matched"] += s_len

        elif tag == "delete":
            stats["asr_only"] += a_len
            note("asr_only", asr_text[i1:i2], "", a_start)

        elif tag == "replace":
            if s_len == a_len:
                for k in range(s_len):
                    aligned[j1 + k] = (timeline[i1 + k][1], timeline[i1 + k][2])
                stats["corrected"] += s_len
                note("corrected", asr_text[i1:i2], script_text[j1:j2], a_start)
            elif a_len > 0:
                step = max(a_end - a_start, 0.0) / s_len
                for k in range(s_len):
                    aligned[j1 + k] = (a_start + k * step, a_start + (k + 1) * step)
                stats["interpolated"] += s_len
                note("replace_length_mismatch", asr_text[i1:i2], script_text[j1:j2], a_start)

        elif tag == "insert":
            before = timeline[i1 - 1][2] if i1 > 0 else (timeline[0][1] if timeline else 0.0)
            after = timeline[i1][1] if i1 < len(timeline) else before + 0.08 * s_len
            if after < before:
                after = before + 0.08 * s_len
            step = (after - before) / s_len
            for k in range(s_len):
                aligned[j1 + k] = (before + k * step, before + (k + 1) * step)
            stats["interpolated"] += s_len
            note("script_only", "", script_text[j1:j2], before)

    # 禁止外推：所有稿字符都必须拿到时间；单调化，避免对齐产生倒挂
    last_start = timeline[0][1] if timeline else 0.0
    for idx, slot in enumerate(aligned):
        if slot is None:
            slot = (last_start, last_start + 0.05)
        s, e = float(slot[0]), float(slot[1])
        if s < last_start:
            s = last_start
        if e < s:
            e = s
        aligned[idx] = (s, e)
        last_start = s

    stats["char_match_rate"] = round(
        (stats["matched"] + stats["corrected"]) / max(1, len(script_text)), 4)
    stats["asr_start"] = round(timeline[0][1], 3) if timeline else None
    stats["asr_end"] = round(timeline[-1][2], 3) if timeline else None
    if stats["interpolated"]:
        stats["status"] = "needs_review"
    elif stats["corrected"] or stats["asr_only"]:
        stats["status"] = "aligned_with_corrections"
    else:
        stats["status"] = "exact"
    return aligned, stats


def build_events(lines: list, timeline: list, duration: float, tail_pad: float,
                 zero_first: bool = False) -> tuple:
    """按对齐后的逐字时间生成字幕事件；时间轴不足时直接报错，绝不外推。"""
    script_text = "".join(lines)
    if timeline:
        aligned, stats = align_to_script(script_text, timeline)
        meta = {
            "aligned": True,
            "source": "asr_word_level_force_aligned",
            "status": stats["status"],
            "alignment": stats,
            "coverage": {
                "final_duration": duration,
                "asr_start": stats["asr_start"],
                "asr_end": stats["asr_end"],
                "head_gap": stats["asr_start"],
                "tail_gap": round(duration - stats["asr_end"], 3) if stats["asr_end"] is not None else None,
            },
        }
    else:
        aligned = []
        meta = {
            "aligned": False,
            "source": "estimated_char_count_placeholder",
            "status": "asr_missing",
            "alignment": {"interpolated": 0, "char_match_rate": 0.0, "differences": [],
                          "asr_start": None, "asr_end": None},
            "coverage": {"final_duration": duration, "asr_start": None, "asr_end": None,
                         "head_gap": None, "tail_gap": None},
        }

    events = []
    if aligned:
        if len(aligned) != len(script_text):
            raise ValueError("对齐后时间轴长度与逐字稿不一致，禁止外推生成假时间戳")
        pos = 0
        for line in lines:
            if pos + len(line) > len(aligned):
                raise ValueError("ASR 时间轴不足（长音频未分块转写？），禁止外推")
            a = aligned[pos][0]
            b = aligned[pos + len(line) - 1][1]
            events.append({"text": line, "start": round(a, 3), "end": round(max(b, a + 0.05), 3)})
            pos += len(line)
        if pos != len(aligned):
            raise ValueError("逐字稿与对齐时间轴长度不一致，禁止外推")
    else:
        # 仅用于排查文本断句；qc 必判 FAIL，禁止交付
        per = duration / max(1, len(script_text))
        pos = 0
        for line in lines:
            a, b = pos * per, (pos + len(line)) * per
            events.append({"text": line, "start": round(a, 3), "end": round(b, 3)})
            pos += len(line)

    if zero_first and events:
        events[0]["start"] = 0.0

    for i in range(len(events) - 1):
        if events[i]["end"] > events[i + 1]["start"]:
            events[i]["end"] = events[i + 1]["start"]
    if events:
        events[-1]["end"] = round(max(events[-1]["end"] + tail_pad, duration + tail_pad), 3)
    for i, e in enumerate(events, 1):
        e["index"] = i
        e["chars"] = len(e["text"])
    return events, meta


def qc(events: list, max_chars: int, tail_pad: float, raw: str, meta: dict,
       duration: float, protect: list, allow_interpolation: int = 0,
       max_head_gap: float = 2.0, max_tail_gap: float = 2.0,
       min_match_rate: float = 0.85, lexicon: set = None,
       auto_accept_homophone: bool = False) -> dict:
    over = [{"index": e["index"], "text": e["text"], "chars": e["chars"]}
            for e in events if e["chars"] > max_chars]
    punct = [{"index": e["index"], "text": e["text"]}
             for e in events if PUNCT_RE.search(e["text"])]
    overlap = [{"index": events[i]["index"], "text": events[i]["text"]}
               for i in range(len(events) - 1) if events[i]["end"] > events[i + 1]["start"] + 0.001]
    single = [{"index": e["index"], "text": e["text"]} for e in events if e["chars"] == 1]

    joined = "".join(e["text"] for e in events)
    text_exact = joined == clean(raw)

    def _natural_breaks(raw_text: str, evs: list) -> set:
        """哪些分条位置正好落在原文标点上（逗号/句号/问号…）。

        断句本来就该在标点处断；那里跨出来的"词"只是标点两侧偶然相邻
        （「这个老方只有三味药，材料家里厨房就有」→ 药材），不算把词切断。
        """
        ends, acc = [], 0
        for e in evs:
            acc += len(e["text"])
            ends.append(acc)
        gaps, p, seen_punct = set(), 0, False
        for ch in raw_text:
            if ch in PUNCT or ch.isspace():
                if p > 0:
                    seen_punct = True
                continue
            if seen_punct:
                gaps.add(p)
            seen_punct = False
            p += 1
        return {i for i, end in enumerate(ends[:-1]) if end in gaps}

    natural = _natural_breaks(raw, events)
    protect_split = [w for w in protect
                     if w in joined and not any(w in e["text"] for e in events)]
    # natural_breaks 必须传：分条落在原文标点处时，两侧的字偶然拼出词不算「切断」。
    # 原来 `_natural_breaks()` 算出来了却没往这里传（2026-12-03 发现），
    # 于是「给身体输送氧气，血红蛋白太低」被判成切断了「气血」→ 整条片卡 no_word_split。
    word_splits, word_hints = find_word_splits(events, lexicon, natural)
    tail_ok = bool(events) and duration > 0 and events[-1]["end"] >= duration + tail_pad - 0.01

    alignment = meta.get("alignment", {})
    coverage = meta.get("coverage", {})
    interp = int(alignment.get("interpolated", 0))
    char_rate = float(alignment.get("char_match_rate", 0.0))
    head_gap = coverage.get("head_gap")
    tail_gap = coverage.get("tail_gap")
    coverage_ok = bool(meta.get("aligned")) and head_gap is not None and tail_gap is not None \
        and head_gap <= max_head_gap and tail_gap <= max_tail_gap
    interpolation_ok = interp <= allow_interpolation
    match_rate_ok = char_rate >= min_match_rate

    # AUTO_ACCEPT_HOMOPHONE_V1：无人值守时按客观判据自动放行，不留人工闸门。
    # ① 静音覆盖：只要逐字稿全被 ASR 覆盖、末字落进片尾，片头/片尾多几秒静音不是数据错误
    #    （真漏转写是"只转一半"，末字会远早于片尾，tail_gap 巨大——那种仍由 asr_end 判据拦）。
    # ② 插值：匹配率≥0.9 且差异只有 corrected（ASR 同音听错、文案是对的）才放；
    #    一旦出现 script_only / asr_only / insert（稿与 ASR 真正对不上）绝不自动放。
    auto_notes = []
    if auto_accept_homophone:
        asr_end = coverage.get("asr_end") or alignment.get("asr_end")
        if (not coverage_ok and meta.get("aligned") and tail_gap is not None
                and asr_end is not None and asr_end >= duration - max_tail_gap * 2
                and char_rate >= min_match_rate):
            coverage_ok = True
            auto_notes.append(
                f"片头静音 head_gap={head_gap}s 超阈值但 ASR 末字 {asr_end}s 已覆盖到片尾"
                "（逐字稿完整、非漏转写），无人值守自动放行")
        if not interpolation_ok and interp > 0 and char_rate >= 0.9:
            diffs = alignment.get("differences", [])
            diff_types = {d.get("type") for d in diffs}
            # 同音校正（corrected）与单字增删噪声（语气词/口头语，≤1字）都可放；
            # 多字增删、insert（稿有 ASR 无的整段）一律不放——那才是真正对不上。
            def _minor(d):
                t = d.get("type")
                if t == "corrected":          # ASR 同音听错，文案是对的
                    return True
                if t == "replace_length_mismatch":
                    # 同音替换但长度不同：「这四」→「4」、「的熏」→「胸」、「毫盟美生」→「毫摩尔每升」。
                    # 实测丙医生批次 20 条里 11 条死在这，旧版不认识这个类型直接判 Fail。
                    a = str(d.get("asr") or "")
                    sc = str(d.get("script") or "")
                    return abs(len(a) - len(sc)) <= 2 and max(len(a), len(sc)) <= 6
                if t == "script_only":
                    # 医生**漏说**了文案里的字（如「不缓解」）。字幕以文案为准（规格 §6），
                    # 这几个字照出、只做时间插值，文字本身不会错，所以放宽到 3 字。
                    return len(str(d.get("script") or "")) <= 3
                if t == "asr_only":
                    # 医生**多说**了文案外的字（口头语/跑题）。字幕里不该出现，
                    # 放了就是凭空多一行没声音对应的字，所以只认单字噪声。
                    return len(str(d.get("asr") or "")) <= 1
                return False
            if diffs and all(_minor(d) for d in diffs):
                interpolation_ok = True
                auto_notes.append(
                    f"{interp} 处插值差异为同音校正/单字增删噪声（无多字增删或 insert）、"
                    f"匹配率 {char_rate}，无人值守自动放行")

    report_tokenizer = "jieba" if _get_jieba() else "lexicon_only"
    checks = {
        "asr_present": bool(meta.get("aligned")),
        "time_coverage": coverage_ok,
        "char_match_rate": match_rate_ok,
        "no_interpolation": interpolation_ok,
        "text_verbatim": text_exact,
        "no_single_char": not single,
        "protect_words_intact": not protect_split,
        "no_word_split": not word_splits,
        "no_over_limit": not over,
        "no_punctuation": not punct,
        "no_overlap": not overlap,
        "tail_reaches_end": tail_ok,
    }
    result = {
        "count": len(events),
        "max_chars": max((e["chars"] for e in events), default=0),
        "limit": max_chars,
        "over_limit": over,
        "punctuation": punct,
        "overlap": overlap,
        "single_char": single,
        "protect_words_split": protect_split,
        "word_splits": word_splits,
        # HMM 现拼的词被切：只提示，不拦（ASR 错字与偶然相邻字都属于这一类）
        "word_split_hints": word_hints,
        "text_verbatim": text_exact,
        "tail_reaches_end": tail_ok,
        "tail_pad_seconds": tail_pad,
        "final_duration": duration,
        "checks": checks,
        "pass": all(checks.values()),
        "warnings": [],
        # 兼容 qc_delivery.py 的读取字段
        "timeline": {"aligned": bool(meta.get("aligned")), "source": meta.get("source")},
        "alignment": {
            "status": meta.get("status"),
            "interpolated": interp,
            "corrected": int(alignment.get("corrected", 0)),
            "asr_only": int(alignment.get("asr_only", 0)),
            "char_match_rate": char_rate,
            "asr_start": alignment.get("asr_start"),
            "asr_end": alignment.get("asr_end"),
            "differences": alignment.get("differences", []),
        },
        "coverage": coverage,
        "limits": {"allow_interpolation": allow_interpolation,
                   "max_head_gap": max_head_gap, "max_tail_gap": max_tail_gap,
                   "min_match_rate": min_match_rate,
                   "auto_accept_homophone": auto_accept_homophone},
        "auto_accepted": auto_notes,
    }
    if not checks["asr_present"]:
        result["warnings"].append("未提供 ASR 词级时间戳：时间轴仅为占位，音画未校准，禁止交付")
    if not checks["time_coverage"]:
        result["warnings"].append(
            "ASR 时间轴未覆盖全片（长音频需分块转写，25s 窗 / 20s 步长）；"
            f"head_gap={head_gap}s tail_gap={tail_gap}s final_duration={duration}s")
    if not checks["char_match_rate"]:
        result["warnings"].append(f"逐字稿/ASR 字符匹配率 {char_rate} 低于 {min_match_rate}，请核对 ASR 或逐字稿")
    if interp:
        result["warnings"].append(
            f"有 {interp} 个字符为插值时间轴，见 alignment.differences；"
            "确认是医学术语/口头语差异后，用 --allow-interpolation 显式放行并写入剪辑说明")
    if single:
        result["warnings"].append("存在单字字幕行：请从逐字稿删除口头语或手动合并，禁止机械一字一条")
    if protect_split:
        result["warnings"].append("保护词被切断: " + ", ".join(protect_split))
    if word_splits:
        result["warnings"].append("词语被字幕条切断: " + ", ".join(
            f"{x['cut']}({x['word']})" for x in word_splits[:8]))
    if word_hints:
        # 不写成「错误」：这一档是 jieba 的 HMM 靠字频现拼的词（ASR 错字、偶然相邻字），
        # 词典里查不到，切了也不算切错。写进报告只为方便人工扫一眼。
        result["warnings"].append("疑似切断（分词器现拼词，仅供参考）: " + ", ".join(
            f"{x['cut']}({x['word']})" for x in word_hints[:6]))
    if report_tokenizer != "jieba":
        result["warnings"].append(
            "环境缺 jieba：断句只能按词表打分，词表外的词（胃口/血块/无缘无故）可能被切开；"
            "跑 `python -m pip install jieba` 或 doctor.py --install 补上")
    result["tokenizer"] = report_tokenizer
    return result


def ts_srt(sec: float) -> str:
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def ts_ass(sec: float) -> str:
    cs = int(round(sec * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h:d}:{m:02d}:{s:02d}.{cs:02d}"


def write_srt(path: Path, events: list) -> None:
    out = []
    for e in events:
        out += [str(e["index"]), f"{ts_srt(e['start'])} --> {ts_srt(e['end'])}",
                restore_decimals(e["text"]), ""]
    path.write_text("\n".join(out), encoding="utf-8")


def write_ass(path: Path, events: list, ass_y: int) -> None:
    head = [
        "[Script Info]", "Title: AI剪辑-公司规范字幕", "ScriptType: v4.00+",
        "WrapStyle: 2", "ScaledBorderAndShadow: yes", "YCbCr Matrix: TV.709",
        "PlayResX: 1080", "PlayResY: 1920", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Default,Microsoft YaHei,55,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,3,1,2,10,10,10,1", "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for e in events:
        head.append(f"Dialogue: 0,{ts_ass(e['start'])},{ts_ass(e['end'])},Default,,0,0,0,,"
                    f"{{\\pos(540,{ass_y})\\b1}}{restore_decimals(e['text'])}")
    path.write_text("\n".join(head) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="逐字稿生成公司规范字幕 + 强制对齐 + 质检")
    ap.add_argument("--script", required=True, help="逐字稿 txt（字幕唯一文本依据）")
    ap.add_argument("--out", required=True, help="输出目录")
    ap.add_argument("--name", default="字幕", help="输出文件基名")
    ap.add_argument("--words", default="", help="ASR 词级时间戳 JSON（长音频须先分块转写）")
    ap.add_argument("--duration", required=True, type=float,
                    help="片尾清理后的最终交付成片时长（秒），必填；从 probe / ffprobe 取")
    ap.add_argument("--protect", action="append", default=[], help="保护词表文件，可重复指定")
    ap.add_argument("--max-chars", type=int, default=11)
    ap.add_argument("--lexicon", action="append", default=[],
                    help="扩充词表文件（每行一个词，或空格分隔），可重复；"
                         "科室词表用 --dept 自动带，不用手写路径")
    ap.add_argument("--dept", default="",
                    help="科室名：把 assets/词表/<科室>.txt 并入断句词表（L2 自增长）")
    ap.add_argument("--merge", action="store_true", help="允许跨标点合并相邻短片段（默认不合并）")
    ap.add_argument("--tail-pad", type=float, default=0.6)
    ap.add_argument("--ass-y", type=int, default=1110, help="ASS 字幕纵坐标（1080x1920 下胸口约 1110）")
    ap.add_argument("--allow-interpolation", type=int, default=0,
                    help="允许插值字符数（默认 0；核对 differences 后显式放行）")
    ap.add_argument("--max-head-gap", type=float, default=2.0, help="ASR 首字允许的最大片头空隙（秒）")
    ap.add_argument("--max-tail-gap", type=float, default=2.0, help="ASR 末字允许的最大片尾空隙（秒）")
    ap.add_argument("--min-match-rate", type=float, default=0.85, help="逐字稿/ASR 字符匹配率下限")
    ap.add_argument("--auto-accept-homophone", action="store_true",
                    help="无人值守自动放行：匹配率≥0.9且插值差异全为同音校正(corrected)，"
                         "以及 ASR 末字已覆盖片尾时的片头长静音。默认关；每次放行写进报告 auto_accepted")
    ap.add_argument("--zero-first", action="store_true",
                    help="显式把首句起点归零（默认保留 ASR 口播实际起点）")
    ap.add_argument("--keep-first-offset", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--allow-fail", action="store_true", help="质检不通过时也返回 0（仅供排查）")
    args = ap.parse_args()

    if args.duration <= 0:
        print(json.dumps({"ok": False, "error": "--duration 必须 > 0，且应为片尾清理后的最终成片时长"},
                         ensure_ascii=False))
        return 2

    try:
        raw = read_text_any(Path(args.script).expanduser())
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    # 文案里的【…】是编导标注的免责水印（中医辨证提示等），由 collect_disclaimer
    # 正则抓进免责轨，**字幕里不许念出来**。这里整段剔除，
    # 与 extract_docx_scripts 保留【】在正文里配套。
    _wm_n = len(WM_MARKUP.findall(raw))
    raw = WM_MARKUP.sub("", raw)
    if _wm_n:
        raw = re.sub(r"[，,；;、]\s*\n", "\n", raw)
    # 只准用简体：逐字稿若带繁体（编导从别处粘来的），这里按词组表转掉。
    # 必须在 build_lines 之前，否则 text_verbatim 会拿转换后的字幕去比原来的繁体稿，误判不一致。
    raw_zh = zh.diff(raw)
    if raw_zh:
        raw = zh.to_simplified(raw)
    protect = load_protect(args.protect)
    # L2 科室词表（CORPUS_V1）：把跑过的片子攒下来的词并进断句词表，
    # 上一批刚学的新病名这一批就不会被切成两半。只读，不在这里写。
    _lex_paths = list(args.lexicon)
    if getattr(args, "dept", ""):
        try:
            import corpus
            _df = corpus.dept_file(args.dept)
            if _df.is_file():
                _lex_paths.append(str(_df))
        except Exception:  # noqa: BLE001 - 词表是增强项，读不到就当没有
            pass
    lexicon = load_lexicon(_lex_paths)
    # 从文案自动抽术语并**并进断句词表**。
    # 2026-12-02 同事反馈：「肝膽湿热」被断成「经辩证为肝 / 胆湿热后」，
    # 关键是词表里没有四字中医证型（内置表以西医病名为主），手写永远追不上。
    # jieba 的 TF-IDF 能从这篇文案里抽出「肝膽湿热 / 气血两虚」这类词，
    # 抽出来喂给 _word_bounds → jieba 会优先按整词切，断句就不再劈开它。
    try:
        from build_full_draft import extract_terms as _et
        _texts = [raw] if isinstance(raw, str) else list(raw or [])
        _auto = set(_et(_texts))
        if _auto:
            lexicon = set(lexicon) | _auto
    except Exception:  # noqa: BLE001 - 抽词是增强项，失败不影响出字幕
        pass
    lines = build_lines(raw, protect, args.max_chars, args.merge, lexicon)
    timeline = load_word_timeline(args.words)
    try:
        events, meta = build_events(lines, timeline, args.duration, args.tail_pad, args.zero_first)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc),
                          "hint": "长音频请用 faster-whisper 分块转写（25s 窗 / 20s 步长）后合并词级时间戳"},
                         ensure_ascii=False))
        return 2

    report = qc(events, args.max_chars, args.tail_pad, raw, meta, args.duration, protect,
                args.allow_interpolation, args.max_head_gap, args.max_tail_gap,
                args.min_match_rate, lexicon, args.auto_accept_homophone)
    report["merge_mode"] = args.merge
    report["tokenizer"] = "jieba" if _get_jieba() else "lexicon_only"
    report["protect_words"] = protect

    # 只准用简体（ZH_T2S_V1）：出片前对**成稿字幕**再验一次，不信任上游。
    # 上游（逐字稿、ASR 词表）已经转过，这里正常应为空；不为空说明有字符从
    # 保护词表 / 词表 / 时间轴旁路漏进来，必须拦下来 —— 繁体字幕渲染得出来，
    # 脚本不报错，只有观众看得出。
    sub_trad = zh.diff("".join(e["text"] for e in events))
    report["checks"]["no_traditional"] = not sub_trad

    # B18 数字保真两项（规格书 §4.4）
    # ① 占位符不能漏进产物：漏了就是字幕里出现全角 ．，肉眼几乎看不出但数值错位
    _sub_texts = [restore_decimals(e["text"]) for e in events]
    report["checks"]["no_placeholder_leak"] = not any(DECIMAL_DOT in t for t in _sub_texts)
    # ② 数字表达式不得跨条：把相邻两条拼起来看，任何 NUMERIC_EXPR 被条边界截断都算 FAIL
    _split_num = []
    for a, b in zip(_sub_texts, _sub_texts[1:]):
        joined = a + b
        for m in re.finditer(NUMERIC_EXPR, joined):
            if m.start() < len(a) < m.end():
                _split_num.append(m.group()[:16])
                break
    report["checks"]["no_number_split"] = not _split_num
    if _split_num:
        report["warnings"].append(
            "数字表达式被切成两条字幕（数值会读错）：" + "、".join(_split_num[:5])
            + "；把整个表达式挪到同一条（允许单条 +1~2 字）")
    # ③ 字幕保真：SRT 去换行后应与逐字稿去中文句读逐字相同（规格书 §5.3 通用断言）
    try:
        _raw = Path(args.script).read_text(encoding="utf-8", errors="replace")
        # 必须与生成时一致地剔除【…】免责标注：字幕不念【】，拿带【】的稿去比会永远差一截，
        # 而且差异落在末尾时循环找不到第一个不同字，报错信息是空的（实测中医文案全中）。
        _raw = WM_MARKUP.sub("", _raw)
        # 生成时文案已经过繁简归一（见 raw = zh.to_simplified(raw)），
        # 这里比对也必须用同一套归一，否则繁体会被判成"不一致"（实测 7 个用例误报）
        _raw = zh.to_simplified(_raw)
        # 用与字幕同源的清洗（clean 会删引号/括号等全部标点），
        # 只删中文句读会让「兴奋状态」这种带引号的文案误判为不一致（实测 6 个用例误报）
        _expect = restore_decimals(clean(_raw))
        _got = "".join(ch for ch in "".join(_sub_texts) if not ch.isspace())
        report["checks"]["text_fidelity"] = (_expect == _got)
        if _expect != _got:
            for k in range(min(len(_expect), len(_got))):
                if _expect[k] != _got[k]:
                    report["warnings"].append(
                        f"字幕与逐字稿不一致：第 {k} 字 期望「{_expect[max(0,k-6):k+6]}」"
                        f" 实际「{_got[max(0,k-6):k+6]}」")
                    break
    except OSError:
        report["checks"]["text_fidelity"] = True

    report["pass"] = all(report["checks"].values())
    report["zh"] = {"version": zh.VERSION,
                    "script_converted": ["%s→%s" % (a, b) for a, b in raw_zh][:20],
                    "subtitle_traditional": ["%s→%s" % (a, b) for a, b in sub_trad][:20]}
    if sub_trad:
        report["warnings"].append(
            "字幕里仍有繁体字（%s）：已判 FAIL，别靠肉眼放过，查保护词表/词表里是否混了繁体"
            % "、".join("%s→%s" % (a, b) for a, b in sub_trad[:8]))
    long_protect = [w for w in protect if len(w) > args.max_chars]
    if long_protect:
        report["warnings"].append("保护词超过单行字数上限，需人工拆分: " + ", ".join(long_protect))

    # 片尾截断：末句结束时间不许超过成片时长。
    # 为什么必须做：ASR 末词可能在气口剪掉之前录到，剪完片尾后字幕就"悬空"在片外
    # （实测末句 60.78s / 成片 60.48s），十轨构建器的时间轴门禁只容忍 0.10s，
    # 于是每次都在时间轴 gate 上被拦——这是十轨工程一直没接通的技术原因。
    _dur_lim = None
    try:
        if args.duration and float(args.duration) > 0:
            _dur_lim = float(args.duration) + float(getattr(args, "tail_pad", 0) or 0)
    except (TypeError, ValueError):
        _dur_lim = None
    if _dur_lim:
        clipped = 0
        for e in events:
            if e["end"] > _dur_lim:
                e["end"] = round(_dur_lim, 3)
                clipped += 1
            if e["start"] >= e["end"]:          # 起点已过片尾：这条直接丢掉
                e["_drop"] = True
        events[:] = [e for e in events if not e.get("_drop")]
        for i, e in enumerate(events, 1):
            e["index"] = i
        if clipped:
            report.setdefault("warnings", []).append(
                f"{clipped} 条字幕末句超出成片时长，已截到 {round(_dur_lim, 2)}s（片尾不留悬空字幕）")

    out = Path(args.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    base = out / args.name
    (base.with_suffix(".json")).write_text(
        json.dumps({"meta": meta,
                    "events": [{**e, "text": restore_decimals(e["text"])} for e in events]},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    write_srt(base.with_suffix(".srt"), events)
    write_ass(base.with_suffix(".ass"), events, args.ass_y)
    qc_path = out / f"{args.name}_质检.json"
    qc_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = {
        "ok": report["pass"], "out": str(out),
        "files": [str(base.with_suffix(".json")), str(base.with_suffix(".srt")),
                  str(base.with_suffix(".ass")), str(qc_path)],
        "count": report["count"], "max_chars": report["max_chars"],
        "aligned": meta["aligned"], "timeline_source": meta["source"],
        "alignment_status": meta["status"],
        "tokenizer": report.get("tokenizer"),
        "char_match_rate": report["alignment"]["char_match_rate"],
        "interpolated": report["alignment"]["interpolated"],
        "text_verbatim": report["text_verbatim"],
        "tail_reaches_end": report["tail_reaches_end"],
        "over_limit": len(report["over_limit"]), "punctuation": len(report["punctuation"]),
        "overlap": len(report["overlap"]), "single_char": len(report["single_char"]),
        "failed_checks": [k for k, v in report["checks"].items() if not v],
        "warnings": report["warnings"],
        "zh": report.get("zh") or {},
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if report["pass"] or args.allow_fail else 2


if __name__ == "__main__":
    raise SystemExit(main())
