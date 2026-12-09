#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""编导的 docx 文案库 -> 逐条纯文案（剪辑员不用再一条条复制粘贴）。

为什么需要它：
  编导发来的是一份「某医生 11 月 25 条实拍」的 Word，里面混着条目标记（定稿1~25）、
  标题、参考视频链接、发布文案与话题标签、拍摄说明（站立 / 翻A4纸 / 医生做动作）、
  分镜序号（第一张：…第十七张：）。剪辑要一条条复制到对应视频下方，既慢又容易配错条。

本脚本只做一件事：按条切分 -> 剥离非正文杂质 -> 一条一个 txt 落地，
并把「剥掉了什么」「哪条标题是猜的」写进报告，供人工抽查 3 条即可开工。

用法：
  python <SKILL_DIR>/scripts/extract_docx_scripts.py \
      --docx "D:/work/文案/丙医生医生11月25条实拍.docx" --out "D:/work/文案/提取"

  # 只看会切出几条、不落盘
  python <SKILL_DIR>/scripts/extract_docx_scripts.py --docx 文案.docx --dry-run

产出（--out 目录下）：
  NN_标题.txt        每条一个纯文案（段落之间空行，可直接喂 build_subtitles --script）
  NN_素材/           该条内嵌的图片（若有）；对标视频截图会被单独标注，不要直接进成片
  提取报告.md        切了几条 / 每条标题来源 / 剥掉了哪些行 / 全部警告
  提取清单.csv       机读版，供 match_scripts_to_videos.py 配对用

设计红线：
  1. 边界认不出来就报错退出（列出前 20 段），绝不硬切成一条。静默切错比停下来更贵。
  2. 剥离的每一行都进报告，误删正文能立刻发现。
  3. 不修改源 docx，只读。

纯 Python 3 标准库（zipfile + 正则），不需要 python-docx / Word。
"""
import argparse
import csv
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import zh  # noqa: E402  只准用简体

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# w:t 必须用词边界：(?:\s[^>]*)? 只吃属性，否则 <w:tr>/<w:tc>/<w:tbl> 会被一起匹配，
# 抽出来的正文里会混进 XML 标签——不报错、看起来像读到了，是最坏的失败方式。
W_T = re.compile(r"<w:t(?:\s[^>]*)?>(.*?)</w:t>", re.S)
W_P = re.compile(r"<w:p[\s>].*?</w:p>", re.S)
W_TBL = re.compile(r"<w:tbl[\s>].*?</w:tbl>", re.S)
W_TR = re.compile(r"<w:tr[\s>].*?</w:tr>", re.S)
W_TC = re.compile(r"<w:tc[\s>].*?</w:tc>", re.S)
R_EMBED = re.compile(r'r:embed="([^"]+)"')
REL = re.compile(r'Id="([^"]+)"[^>]*Target="([^"]+)"')

# 条目边界：从最可信的开始试，命中条数最多的那个胜出（并列时按此顺序优先）。
# 第三项是 group(1) 的含义："num"=序号，"title"=该行本身就是标题（编号用顺序补）。
# 真实文档里编导各写各的：丙医生用「定稿1~25」，乙医生用「标题：…」+「正文：…」。
BOUNDARY_PATTERNS = [
    ("定稿N", re.compile(r"^定稿\s*(\d+)"), "num"),
    # 「01 标题：xxx」——序号在前，剪辑按序号找人，标题仍要单独取出来
    ("N标题", re.compile(r"^(\d{1,3})\s*[、.．,，:：\-—]?\s*标题\s*[:：]\s*(.*)$"), "title_num"),
    ("标题：", re.compile(r"^标题\s*[:：]\s*(.*)$"), "title"),
    ("第N条", re.compile(r"^第\s*([一二三四五六七八九十百两\d]+)\s*[条集]"), "num"),
    ("N、", re.compile(r"^(\d{1,3})\s*[、.．,，]\s*(?=\S)"), "num"),
    # 「1 甲状腺不好…」「6糖尿病吃西瓜…」「7.猪油…」「13  控糖7个秘诀」——
    # 序号直接粘在正文前面，分隔符可能是空白、点、或干脆没有，全凭编导手感
    # （实测 2026-12-03 甲医生实测 13 条，一篇里三种写法混着来）。
    # 光靠正则会把「90%的人」这类正文当边界，所以这里只做候选，
    # 真正判定在 build_items 里按「序号连续递增」把关。
    # 2026-12-08 用户：「个悄悄废掉你 10 被你省略了吗」——是。原来这条把开头 1–3 位数字
    # 一律当序号剥掉，「10个悄悄废掉你肾脏的坏习惯」→「个悄悄废掉你肾脏的坏习惯」，
    # 前两个字直接没了，字幕跟着错。数字后面紧跟量词的是**正文**
    # （10个/4种/3条/5大招/6类/7岁/8天/9年），不能当序号。
    ("顺序编号", re.compile(
        r"^(\d{1,3})(?!\d)\s*[、.．,，:：]?\s*(?![个种条大类招步岁天年月斤次杯份期项])"
        r"(?=\S)"), "seq"),
    ("【N】", re.compile(r"^【\s*(\d{1,3})\s*】"), "num"),
    ("案例N", re.compile(r"^案例\s*(\d{1,3})"), "num"),
    ("视频N", re.compile(r"^视频\s*(\d{1,3})"), "num"),
]

# 剥掉序号后如果正文以这些量词开头，说明**剥错了**——中文不可能以「个/种/条」起句，
# 一定是「4个习惯」这类标题被当成「4 号条目」剥掉了数字。
# 2026-12-08 用户：「个悄悄废掉你 10 被你省略了吗」——就是这条规则漏网。
LEAD_QTY = set("个种条大类招步岁天年月斤次杯份期项只位名款张段句")

CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
          "八": 8, "九": 9, "十": 10, "两": 2}


def cn_to_int(s: str) -> int:
    """只处理 1-99 的中文数字，够用且不会被奇怪输入搞崩。"""
    s = s.strip()
    if s.isdigit():
        return int(s)
    if s in CN_NUM:
        return CN_NUM[s]
    if "十" in s:
        head, _, tail = s.partition("十")
        tens = CN_NUM.get(head, 1) if head else 1
        ones = CN_NUM.get(tail, 0) if tail else 0
        return tens * 10 + ones
    return 0


# 真没用：整行丢弃，记入报告备查
DROP_RULES = [
    ("发布文案与话题", re.compile(r"^发布文案")),
    ("脚本标签", re.compile(r"^脚本\s*[;；:：]?$")),
    ("话题标签行", re.compile(r"^(#[^\s#]+\s*)+$")),
    ("分隔线", re.compile(r"^[-—=_*~]{3,}$")),
]
# 有信息、但绝不能进字幕：收进「侧记」给剪辑看（拍摄动作 / 素材来源 / 对标参考）
# 真实文档里这些和正文混排，无脑丢会把配片线索一起丢掉。
NOTE_RULES = [
    # 2026-12-04 实测：编导写的是「参考视频 douyin.com/video/7698...」——空格分隔、没有冒号，
    # 原来的 \s*[:：;；,，] 一条都匹配不上，网址直接进了正文会被字幕念出来。
    ("参考视频", re.compile(r"^参考视频\s*[:：;；,，\s]\s*\S")),
    ("对标/发布标题", re.compile(r"^\s*(对标|发布标题|发布文案|封面标题|话题|标签)\s*[:：;；,，\s]")),
    ("素材链接", re.compile(r"^[^\s]{0,4}(开头|结尾|中间|开场|片尾)?素材\s*[:：;；,，]")),
    # 整行只有一个标注词、没有冒号（实测 2026-12-04 皮肤科己医生：「开头新闻素材」独占一行，
    # 冒号被编导写到了下一段开头）。不认的话它会当正文进字幕。
    ("素材标注（整行）", re.compile(r"^[^\s]{0,6}素材\s*$")),
    ("裸链接", re.compile(r"^https?://\S+$")),
    ("拍摄说明", re.compile(r"^[（(]?\s*(拍摄|站立|坐姿|坐着|站着|走[进出]|医生做动作|读稿|念台词|"
                              r"分形象|分角色|换装|分饰|演绎|一人分饰|"
                              # 「医生分形象演绎」这类写法：中间隔着「医生」两个字，
                              # 上面的前缀匹配会落空（实测 2026-11-26 定稿14）。
                              r"[医编导摄][^）)]{0,10}(分形象|分角色|演绎|一人分饰))")),
    ("分镜动作", re.compile(r"^动作\s*\d*\s*[:：;；]")),
    ("商单备注", re.compile(r"^[（(【\[]?\s*(商单|商务|广告|带货|品牌合作|品牌方|甲方|植入)")),
]
# 水印：画面底部的合规小字，绝不进字幕（用户 2026-11-16 定）。
# 两种真实写法都要抽：整体独立的【骨疏康胶囊适应症：…】、句尾内嵌的「…连喝一周；【需经辨证为肝肾亏虚】」，
# 以及有人用半角括号写的「(需辨证为脾胃虚弱、中焦不通)」——只认这几个合规开头，别把正文里的普通括号当水印。
WM_INLINE = re.compile(r"【([^】]{1,160})】")
WM_PAREN = re.compile(r"[（(]\s*((?:需经?辨证|适应症|功能主治|禁忌)[^）)]{0,160})[）)]")
# 商单：要求比常规片严格得多（甲方脚本、指定口播、画面限制），模板套不出合格片，
# 所以整条排除：不配对、不出工程、不自动剪辑，只把视频和文案一起交给人手剪。
# 两种真实写法都要认：标题里「（商单已确定，内容不作修改）」、条目标记行「定稿1商单请按照对标拍摄」。
AD_PATTERN = re.compile(
    r"商单|商务单|商务合作|品牌合作|品牌方|甲方|带货|广告|植入|推广合作")
# 分镜序号只去前缀、保留后面的话（「第一张：血脂高不…」-> 正文）
SHOT_PREFIX = re.compile(r"^第\s*[一二三四五六七八九十百\d]{1,3}\s*张\s*[:：]\s*")
# 台词角色前缀（第 23、25 条整篇都是「医生：…」「ai配音：…」），剥前缀但记下有哪些角色
ROLE_PREFIX = re.compile(
    r"^(医生|患者|病人|家属|顾客|主持人|记者|旁白|配音|口播|画外音|解说|采访|提问|回答|"
    r"[Aa][Ii]\s*配音|AI配音|Ai配音|编导|导演|"
    # 多角色合说：「编导+医生：」「形象1&形象2：」（+ & 和 与 几种连接）
    r"(?:编导|导演|医生|患者|病人)[\s]*[+＋&＆和与][\s]*(?:编导|导演|医生|患者|病人)|"
    # 对话式双人演绎：「形象1：…」「角色A：…」「人物2：…」，一人分饰两角时常用。
    # 不认这些前缀的话，「形象1：」会原样进字幕（实测 2026-11-26 定稿14 就是这样）。
    r"形象\s*[0-9一二三四五六七八九十A-Za-z]+|"
    r"角色\s*[0-9一二三四五六七八九十A-Za-z]+|"
    r"人物\s*[0-9一二三四五六七八九十A-Za-z]+)"
    # 「形象1：&形象2：」两个角色合说同一句，中间的冒号必须一起吃掉，
    # 否则会残留「&形象2：」进字幕（实测 2026-11-26 定稿14）。
    r"\s*[:：]?\s*(?:[&＆和与]\s*(?:形象|角色|人物)\s*[0-9一二三四五六七八九十A-Za-z]+)?\s*[:：]\s*")
LABEL_PREFIX = re.compile(r"^[【\[（(]?\s*(口播|正文|文案|字幕|台词)\s*[】\]）)]?\s*[:：]?\s*")
# 标题尾部的内部备注（不是文案内容，也不该进文件名）
#   降血脂的最高境界，就是化瘀血，记好一个平价药（商单已确定，内容不作修改）
META_NOTE = re.compile(r"[（(]\s*(商单|已确定|内容不作修改|勿改|不改|勿删|定稿)[^）)]*[）)]")
# 标题尾部的拍摄说明：心脏好不好，看脸就知道(念台词手指后面一下)
TITLE_TAIL = re.compile(
    r"[（(]\s*(拍摄|站立|坐着|站着|走[进出][走]?|念台词|手指|读稿|动作|医[生护]做|"
    r"分形象|分角色|换装|分饰|演绎|一人分饰)[^）)]*[）)]\s*$")
# 疑似对标截图（文件名/同段文字里出现这些词，提示不要直接进成片）
# 走位标注：编导在标题末尾写「（走进走出）」，意思是这条原片是走位素材，
# 剪辑要按走位剪法（刀口落在走出/走进的动作上），不是普通口播。
# 2026-12-04 用户：急诊科戊医生这份 20 条里 5 条带这个标注。
# 写法不统一：全角「（走进走出）」、半角混搭「(走进走出）」、「走出走入」「走位」都有。
# 这个标注**必须剥掉**：它只是给剪辑的指令，进标题会跟着进顶标题、进文件名。
WALKIN_TAG = re.compile(r"[（(]\s*(走[进出][走出入]{0,3}|走位|出入境)\s*[）)]")
SCREENSHOT_HINT = re.compile(r"对标|截图|抖音|快手|小红书|视频号|@[\w\u4e00-\u9fa5]+")


def detect_ad(*texts) -> str:
    """命中商单标记就返回那个词，否则空串。

    只喂「标记/标题/备注」这类短文本，绝不扫长正文——正文里出现「推广」两个字
    不代表这是商单，误判会让常规片被无故踢出流水线。
    """
    for t in texts:
        if not t or len(t) > 80:
            continue
        m = AD_PATTERN.search(t)
        if m:
            return m.group(0)
    return ""


def read_parts(path: Path):
    """返回 (document.xml, rels 映射, zip 句柄)。rels 用来把 rId 还原成 media 文件名。"""
    z = zipfile.ZipFile(path)
    xml = z.read("word/document.xml").decode("utf-8")
    rels = {}
    try:
        rx = z.read("word/_rels/document.xml.rels").decode("utf-8")
        rels = {m.group(1): m.group(2) for m in REL.finditer(rx)}
    except KeyError:
        pass
    return xml, rels, z


_XML_ENT = {"&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"', "&apos;": "'"}


def plain(p_xml: str) -> str:
    s = "".join(W_T.findall(p_xml)).strip()
    # docx 的 document.xml 里 & 是 &amp;，不解码的话「形象1：&形象2：」会变成
    # 「形象1：&amp;形象2：」，合说标记认不出来（实测 2026-11-26 庚医生定稿14）。
    for k, v in _XML_ENT.items():
        s = s.replace(k, v)
    return s


def paragraph_rows(xml: str):
    """[(段落序号, 文本, [图片 media 名])]，跳过空段落但保留序号，便于把图片归到条。"""
    rows = []
    for i, p in enumerate(W_P.findall(xml)):
        text = plain(p)
        imgs = [m for m in R_EMBED.findall(p)]
        if text or imgs:
            rows.append((i, text, imgs))
    return rows


def table_rows(xml: str):
    """表格模式：每行 -> 每列文本。有表头的按表头名映射，没表头按列序。"""
    out = []
    for tbl in W_TBL.findall(xml):
        for tr in W_TR.findall(tbl):
            cells = [plain(tc) for tc in W_TC.findall(tr)]
            if any(cells):
                out.append(cells)
    return out


def detect_boundary(texts):
    """返回 (名字, 正则, 命中段数, 组含义)。命中 <2 视为认不出来。"""
    best = None
    for name, rx, kind in BOUNDARY_PATTERNS:
        hits = sum(1 for t in texts if rx.match(t))
        if hits >= 2 and (best is None or hits > best[2]):
            best = (name, rx, hits, kind)
    return best


def take_watermarks(text: str):
    """抽出【…】与合规括号 → (正文, [水印])。

    **【…】原样保留在正文里**（v2.62 改）。原因：编导以后统一用【】写中医专用免责，
    下游靠正则 `【([^】]+)】` 抓进免责水印轨。以前这里直接删掉，等于把唯一的
    信息源销毁了，下游只能靠 CSV 中转，绕而且容易断。
    字幕端由 build_subtitles 统一剔除【…】（不念出来），两边各管一段。

    合规括号（如「（需辨证）」）仍然剥离：它不是编导显式标注的免责，留着容易混进字幕。
    句尾只剩悬空分号时收成句号，否则字幕会以「；」结尾看着像没说完。
    """
    got = []

    def keep(m):
        got.append(m.group(1).strip())
        return m.group(0)          # 【…】保留

    def drop(m):
        got.append(m.group(1).strip())
        return ""                  # 括号剥离

    t = WM_INLINE.sub(keep, text)
    t = WM_PAREN.sub(drop, t)
    if got:
        t = t.strip()
        t = re.sub(r"[，,；;、]+\s*$", "。", t)
        t = re.sub(r"[，,；;、]{2,}", "，", t)
    return t.strip(), got


def norm_speaker(s: str) -> str:
    """角色名归一：去掉空白、合说组合按字典序排。

    为什么要归一：同一批文案里「形象 1」和「形象1」、「编导+医生」和「医生+编导」
    混着写，不归一就会被当成不同角色——分组取段时一半句子找不到归属
    （实测 2026-11-26 庚医生 20 条，12 条多角色，写法就有 3 种）。
    """
    # 冒号也要去掉：「形象1：&形象2」中间的冒号 rstrip 去不掉，
    # 留着会和「形象1&形象2」变成两个不同角色。
    s = re.sub(r"[\s　:：]+", "", str(s or ""))
    if not s:
        return ""
    if re.search(r"[+＋&＆和与]", s):
        parts = [x for x in re.split(r"[+＋&＆和与]", s) if x]
        return "&".join(sorted(set(parts)))
    # 大小写归一：AI配音 / ai配音 / Ai配音 是同一个
    return s.lower() if s.lower() in ("ai配音", "aivoice") else s


def strip_item(lines, title_hint=""):
    """lines: [(段号, 文本, [图片])] -> {title, body, dropped, notes, roles, warns}。

    dropped = 真没用、整行丢；notes = 有信息但不进字幕（拍摄动作/素材链接/对标参考）。
    两者都进报告，误删正文能立刻发现。title_hint 来自「标题：xxx」边界行。
    """
    # 2026-12-04 用户：「正文应该就是医生说的话，字幕应该就是视频里要显示的字」。
    # 这两套在文档里是**配对**写的（`医生：多喝白水` / `字幕：每天七到八杯`），
    # 以前全拼进 body，等于台词和字幕混一份：配音会念两遍、字幕会重复。
    # 现在按前缀分流：医生/正文/口播 → kept（台词）；字幕 → sub_rows（屏幕文字）。
    dropped, notes, kept, roles, watermarks = [], [], [], set(), []
    sub_rows = []
    # A 方案（2026-12-04 用户确认）：台词进智能字幕，字幕行另建花字/重点轨。
    # 花字要挂到对的时间点，就必须知道「这行字幕是配哪句台词说的」——
    # 文档里是紧跟写法（医生：多喝白水 → 字幕：每天七到八杯），按「最近一句台词」配对。
    _last_line = ""
    for idx, text, imgs in lines:
        text = re.sub(r"%%+", "%", text)

        # 水印先剥：它绝不进字幕，剥完还能剩字的继续走下面的规则
        text, wm = take_watermarks(text)
        watermarks.extend(wm)
        if not text:
            continue

        hit = next((r for r, rx in DROP_RULES if rx.match(text)), None)
        if hit:
            dropped.append((hit, text))
            continue

        note = next((r for r, rx in NOTE_RULES if rx.match(text)), None)
        if note:
            notes.append((note, text))
            continue

        # 「字幕：」单独分流，不进台词
        _sm = re.match(r"^\s*(字幕|屏幕字|花字)\s*[:：]\s*(.*)$", text)
        if _sm:
            _sv = _sm.group(2).strip()
            if _sv:
                sub_rows.append((idx, _sv, imgs, _last_line))
                notes.append(("字幕行（进屏幕文字，不进台词）", _sv[:40]))
            continue

        speaker = ""
        m = ROLE_PREFIX.match(text)
        if m:
            _role_full = norm_speaker(m.group(0).rstrip(":：").strip())
            roles.add(norm_speaker(m.group(1)))
            # 记下这句是谁说的（「形象1：&形象2：」会带 & 号，留给上层判合说）
            speaker = _role_full
            text = text[m.end():]

        # 标注行被拿走后，正文段可能以孤立的冒号/逗号开头（「：这是真的！」），不能进字幕
        text = re.sub(r"^\s*[:：;；,，、]\s*", "", text).strip()
        cleaned = LABEL_PREFIX.sub("", SHOT_PREFIX.sub("", text)).strip()
        if cleaned and cleaned != text:
            notes.append(("分镜/标签前缀（正文保留）", text[:40]))
        if cleaned:
            kept.append((idx, cleaned, imgs, speaker))
            _last_line = cleaned

    warns = []
    title = ""
    if title_hint:
        mm = META_NOTE.search(title_hint)
        if mm:
            notes.append(("标题内备注（已剔除）", mm.group(0)))
        title = META_NOTE.sub("", title_hint).strip()
    if not title and len(kept) >= 2:
        head = kept[0][1]
        tm = TITLE_TAIL.search(head)
        head_clean = META_NOTE.sub("", head[:tm.start()].strip() if tm else head).strip()
        if 2 <= len(head_clean) <= 40 and not re.search(r"[。！？；]$", head_clean) \
                and len(kept[1][1]) >= 6:
            title = head_clean
            if tm:
                notes.append(("标题尾部拍摄说明（已剔除）", tm.group(0)))
            kept = kept[1:]

    body = "\n".join(x[1] for x in kept)
    # 兜底：有的条目只写「字幕：」没写台词（如纯列表式科普）。这时台词为空，
    # 智能字幕轨会整条没有内容 —— 把字幕行回退当台词用，宁可字幕=台词，也不要空轨。
    if not body.strip() and sub_rows:
        body = "\n".join(x[1] for x in sub_rows)
        notes.append(("本条只有字幕行，已回退当台词（否则字幕轨为空）", ""))
    if len(body) < 20:
        warns.append(f"正文过短（{len(body)} 字），可能切开位置不对或该条只有标题")
    if not title:
        warns.append("未识别出标题（正文首句即标题，字幕会照念，一般可接受）")
    if re.search(r"参考视频|发布文案|定稿\s*\d", body):
        warns.append("正文里仍残留条目标记/参考视频字样，需人工确认")
    if len(roles) > 1:
        warns.append(f"对话式文案（角色：{'、'.join(sorted(roles))}），角色前缀已剥离，字幕是否要区分请确认")
    # 走位标注：从标题里剥掉，同时记下「这条是走进走出素材」（给下游强制走位剪法用）
    walkin = False
    _mw = WALKIN_TAG.search(title)
    if _mw:
        walkin = True
        notes.append(("走位标注（已剔除；本条按「走进走出」剪法）", _mw.group(0)))
        title = WALKIN_TAG.sub("", title).strip()
    if not walkin:
        _mw2 = WALKIN_TAG.search(body[:60])
        if _mw2:
            walkin = True
            notes.append(("正文开头有走位标注（已剔除）", _mw2.group(0)))
            body = WALKIN_TAG.sub("", body, count=1).strip()

    return {"title": title, "body": body, "dropped": dropped, "walkin": walkin,
            # after = 这行字幕配的是哪句台词（空表示写在任何台词之前）
            "subtitles": [{"text": x[1], "after": x[3]} for x in sub_rows],
            "notes": notes, "roles": sorted(roles), "watermarks": watermarks,
            # 逐句说话人：{"rows": [{"text": "...", "speaker": "形象1"}, ...]}
            # 一文案多原片（对话式双人演绎）要靠它把句子分给对应的原片。
            "rows": [{"text": x[1], "speaker": x[3]} for x in kept],
            "warns": warns}


def safe_name(s: str, limit: int = 40) -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", s).strip(" ._")
    s = re.sub(r"\s+", " ", s)
    return s[:limit] or "未命名"


def build_items(paras, boundary, warnings=None):
    name, rx, _, kind = boundary
    items, cur = [], None
    expect, n = None, 0
    if warnings is None:
        warnings = []
    for idx, text, imgs in paras:
        m = rx.match(text)
        restart = False
        if m:
            if kind == "seq":
                # 顺序编号：只有「下一个号」才算新条目，其余当正文
                # （否则「90%的人都不知道」这种起头会把一条切成两半）
                n = int(m.group(1))
                if expect is None:
                    expect = n
                if n == expect:
                    restart = True
                    expect = n + 1
            else:
                restart = True
        if restart:
            if cur:
                items.append(cur)
            cur = {"mark": text, "lines": []}
            if kind == "title_num":
                # 序号由编导写死，剪辑靠它找人；标题文字去掉序号与「标题：」
                cur.update(no=int(m.group(1)), title_hint=(m.group(2) or "").strip())
            elif kind == "title":
                # 「标题：xxx」整行就是标题，编号按顺序补
                cur.update(no=len(items) + 1, title_hint=(m.group(1) or "").strip())
            elif kind == "seq":
                # 「7.猪油吃得越多…」整行就是正文，只把「序号 + 分隔符」剥掉；
                # 不剥的话字幕第一条会念出「7」，文件名词条也会带号。
                _rest = text[m.end():].strip()
                # 但「5、标题：xxx」这种写法要再剥一层：seq 模式命中数往往最多而胜出，
                # 若只剥序号，「标题：」三个字会留在正文首行、被字幕照念
                # （2026-12-04 急诊科 20 条实测：21 条里全部中招）。
                _tm = re.match(r"^标题\s*[:：]\s*(.*)$", _rest)
                if _rest and _rest[0] in LEAD_QTY and not _tm:
                    # 剥完剩「个悄悄废掉你…」这种以量词开头的残片 → 剥错了，
                    # 数字是标题的一部分（4个习惯 / 10种食物）。原样还原并告警，
                    # 宁可多留一个可能没剥干净的数字，也不能吃掉正文。
                    cur.update(no=n, lines=[(idx, text.strip(), imgs)])
                    warnings.append(
                        f"第 {idx} 段开头「{text.strip()[:16]}」的数字疑似标题内容，已保留"
                        f"（剥掉会剩「{_rest[:10]}」，中文不会以「{_rest[0]}」起句）")
                elif _tm:
                    cur.update(no=n, title_hint=(_tm.group(1) or "").strip())
                else:
                    cur.update(no=n, lines=[(idx, _rest, imgs)])
            else:
                cur.update(no=cn_to_int(m.group(1)) if m.groups() else len(items) + 1)
        elif cur is not None:
            cur["lines"].append((idx, text, imgs))
    if cur:
        items.append(cur)
    return items


def emit_table_items(rows, out_dir: Path):
    """表格版 docx：表头含 序号/标题/正文 就按名取，否则按列序（1=序号 2=标题 3=正文）。"""
    if not rows:
        return []
    head = [c.strip() for c in rows[0]]
    as_head = any(k in "".join(head) for k in ("序号", "标题", "正文", "文案"))
    body_rows = rows[1:] if as_head else rows

    def col(keyword, fallback):
        if as_head:
            for i, h in enumerate(head):
                if keyword in h:
                    return i
        return fallback

    i_no, i_title, i_body = col("序号", 0), col("标题", 1), col("正文", 2)
    items = []
    for r in body_rows:
        def get(i):
            return r[i].strip() if i is not None and 0 <= i < len(r) else ""
        no_raw = get(i_no)
        no = cn_to_int(no_raw) if no_raw else len(items) + 1
        items.append({"no": no, "mark": no_raw or f"第{len(items)+1}条",
                      "title": get(i_title), "body": get(i_body),
                      "lines": [], "from_table": True})
    return items


# ── 格式体检（FORMAT_CHECK_V1）────────────────────────────────────
# 2026-12-04 用户：「我把成本给到编导，让他按我的格式改，有时候他们改得不严谨，
# 我是一个比较有强迫症的人」。所以除了「能不能跑」，还要出一张**给人看**的单子：
# 分三栏——必须改 / 建议改 / 工具已自动兜住。前两栏拿去要求编导，第三栏不用管。
STD_WALKIN = "（走进走出）"


def format_check_md(items, src_name: str) -> str:
    must, should, auto = [], [], []

    # 工具已经自动处理掉的（按类型计数，让人知道哪些不用自己盯）
    _auto_cnt = {}
    for it in items:
        for reason, text in (it.get("notes") or []):
            _auto_cnt[reason] = _auto_cnt.get(reason, 0) + 1
            # 走位标注写法不规范：括号混用 / 用了别的说法
            if reason.startswith("走位标注"):
                if text != STD_WALKIN:
                    should.append((it["no"], "走位标注写法不统一", text, STD_WALKIN + "（全角括号、固定四个字）"))
        for reason, text in (it.get("dropped") or []):
            _auto_cnt[f"丢弃：{reason}"] = _auto_cnt.get(f"丢弃：{reason}", 0) + 1
        # 参考资料行写成正文样式（没有冒号）→ 建议加冒号，便于识别
        for reason, text in (it.get("notes") or []):
            if reason in ("参考视频", "对标/发布标题") and "：" not in text and ":" not in text:
                should.append((it["no"], "参考资料行缺冒号",
                               text[:40],
                               text.split()[0] + "：" + " ".join(text.split()[1:])[:30]))

    # 会影响成片的
    for it in items:
        w = "；".join(it.get("warns") or [])
        if not it.get("title"):
            must.append((it["no"], "没有标题", "（空）", "写成「N、标题：xxx」"))
        if "重复出现" in w or "跳号" in w:
            must.append((it["no"], "序号不规范", w[:40], "序号连续、不重号"))
        if "正文过短" in w:
            must.append((it["no"], "正文过短，可能切错位置", w[:40], "检查该条是否被上一条吞掉"))
        if "仍残留" in w:
            must.append((it["no"], "正文残留标签/链接", w[:40], "把参考视频等行单独放，不要贴在正文里"))

    n = len(items)
    lines = [f"# 文案格式体检", "",
             f"- 文件：`{src_name}`",
             f"- 条数：**{n}**",
             f"- 必须改：**{len(must)}** ／ 建议改：**{len(should)}**",
             ""]
    if not must and not should:
        lines += ["**全部合规，可以直接进流程。**", ""]

    def table(title, rows, note=""):
        out = [f"## {title}", ""]
        if note:
            out += [note, ""]
        if not rows:
            out += ["（无）", ""]
            return out
        out += ["| 条 | 问题 | 现在 | 建议 |", "|---|---|---|---|"]
        for no, prob, now, fix in rows:
            out.append(f"| {no} | {prob} | `{now}` | {fix} |")
        out.append("")
        return out

    lines += table("一、必须改（会影响成片）", must,
                   "> 这些不解决，出来的片子会错。优先让编导改这几条。")
    lines += table("二、建议改（不影响出片，只是写法不统一）", should,
                   "> 不改也能跑，工具会自动兜。要统一写法时按这一栏去说。")
    lines += ["## 三、工具已自动兜住（不用管）", ""]
    _rename = {"分镜/标签前缀（正文保留）": "正文/口播/字幕 这类标签前缀（剥掉标签、正文保留）"}
    if _auto_cnt:
        for k, v in sorted(_auto_cnt.items(), key=lambda x: -x[1]):
            lines.append(f"- {_rename.get(k, k)}：**{v}** 处")
    else:
        lines.append("- 无")
    lines += ["", "## 四、标准写法（发给编导）", "",
              "```",
              "1、标题：xxxx（走进走出）      ← 序号+顿号+「标题：」；走位素材在末尾标（走进走出）",
              "口播：                          ← 可选，单独一行",
              "正文第一句……                    ← 进字幕",
              "参考视频：douyin.com/xxxx       ← 单独一行、带冒号，不进字幕",
              "```", ""]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="编导 docx 文案库 -> 逐条纯文案")
    ap.add_argument("--docx", required=True, help="编导给的 docx")
    ap.add_argument("--out", default="", help="输出目录，默认 <docx 同目录>/提取")
    ap.add_argument("--dry-run", action="store_true", help="只打印会切出几条，不落盘")
    ap.add_argument("--keep-images", action="store_true",
                    help="把内嵌图片抽到 NN_素材/（默认只统计数量，不落盘）")
    ap.add_argument("--min-body", type=int, default=20, help="正文短于该字数即警告，默认 20")
    ap.add_argument("--allow-single", action="store_true",
                    help="允许只切出 1 条（单条文案也当成功）")
    args = ap.parse_args()

    src = Path(args.docx).expanduser()
    if not src.is_file():
        print(json.dumps({"ok": False, "error": f"docx 不存在：{src}"}, ensure_ascii=False))
        return 2
    if src.suffix.lower() == ".doc":
        print(json.dumps({"ok": False,
                          "error": "这是老 .doc（OLE 二进制），标准库读不了；"
                                   "请在 Word/WPS 里另存为 .docx 再跑"},
                         ensure_ascii=False))
        return 2

    try:
        xml, rels, z = read_parts(src)
    except (zipfile.BadZipFile, KeyError) as exc:
        print(json.dumps({"ok": False, "error": f"不是有效的 docx（zip/xml 打不开）：{exc}"},
                         ensure_ascii=False))
        return 2

    paras = paragraph_rows(xml)
    tables = table_rows(xml)
    texts = [t for _, t, _ in paras]

    table_items = emit_table_items(tables, Path(".")) if tables else []
    boundary = detect_boundary(texts)

    result = {"ok": True, "docx": str(src), "paragraphs": len(paras),
              "tables": len(W_TBL.findall(xml)), "items": []}

    if table_items and len(table_items) >= 2:
        mode, items = "table", table_items
    elif boundary:
        _split_warns = []
        mode, items = f"boundary:{boundary[0]}", build_items(paras, boundary, _split_warns)
        for _w in _split_warns:
            print(f"[WARN] {_w}", file=sys.stderr)
    elif args.allow_single or len([t for t in texts if t]) > 0:
        mode = "single"
        items = [{"no": 1, "mark": "(未识别条目边界，当作单条)", "lines": paras}]
    else:
        print(json.dumps({"ok": False, "error": "文档里没有可读文本",
                          "hint": "确认是 .docx 而不是改了后缀的 .doc"}, ensure_ascii=False))
        return 2

    if mode == "single" and not args.allow_single:
        print(json.dumps({
            "ok": False,
            "error": "认不出条目边界，拒绝硬切成一条（静默切错比停下更贵）",
            "paragraphs": len(paras),
            "preview": [t[:60] for t in texts[:20]],
            "hint": "把条目编号统一成「定稿N」或「N、」后重跑；或用 --allow-single 显式接受单条",
        }, ensure_ascii=False, indent=2))
        return 3

    # 汇总每条
    out_dir = Path(args.out).expanduser() if args.out else src.parent / "提取"
    for it in items:
        if it.get("from_table"):
            body = re.sub(r"%%+", "%", it["body"] or "")
            body, wm = take_watermarks(body)
            warns = [f"正文过短（{len(body)} 字）"] if len(body) < args.min_body else []
            it.update(title=it["title"] or "", body=body, dropped=[],
                      notes=[], roles=[], watermarks=wm, warns=warns)
        else:
            it.update(strip_item(it["lines"], it.get("title_hint", "")))

        # 商单判定只在「标记 / 标题 / 备注」里找，不扫正文
        hit = detect_ad(it.get("mark", ""), it.get("title_hint", ""),
                        it.get("title", ""),
                        *[t for _, t in it.get("dropped", [])],
                        *[t for _, t in (it.get("notes") or [])])
        it["is_ad"] = bool(hit)
        it["ad_hit"] = hit

    # 只准用简体（ZH_T2S_V1）：编导的 docx 常从别处粘，标题/正文偶尔带繁体。
    # 趁还在内存里就转，后面生成的文件名、正文、字幕、顶标题全是简体，
    # 不用等到交付才被 qc 拦下来。
    zh_fixed = 0
    for it in items:
        for key in ("title", "body"):
            raw = it.get(key) or ""
            fixed = zh.to_simplified(raw)
            if fixed != raw:
                zh_fixed += len(zh.diff(raw))
                it[key] = fixed
    result["zh"] = {"version": zh.VERSION, "converted_chars": zh_fixed}

    # 序号是剪辑找人的唯一入口：重号会让两条抢同一个号、跳号通常意味着漏了一条
    seen = {}
    for it in items:
        seen[it["no"]] = seen.get(it["no"], 0) + 1
    nums = sorted(seen)
    holes = [n for n in range(nums[0], nums[-1] + 1) if n not in seen] if nums else []
    for it in items:
        if seen.get(it["no"], 0) > 1:
            it["warns"].append(f"序号 {it['no']} 重复出现，剪辑按号找人会找错条")
    result["number_holes"] = holes

    multi = len(items) > 1
    used = set()
    for it in items:
        base = f"{it['no']}_{safe_name(it['title'] or it['body'][:20])}" if multi \
            else safe_name(it["title"] or src.stem)
        name, k = base, 2
        while name in used:
            name, k = f"{base}_{k}", k + 1
        used.add(name)
        it["file"] = f"{name}.txt"

    result["mode"] = mode
    result["count"] = len(items)
    result["ad_count"] = sum(1 for it in items if it.get("is_ad"))
    result["walkin_count"] = sum(1 for it in items if it.get("walkin"))
    result["items"] = [{"no": it["no"], "title": it["title"], "file": it["file"],
                        "chars": len(it["body"]), "dropped": len(it["dropped"]),
                        "notes": len(it.get("notes") or []),
                        "roles": it.get("roles") or [],
                        "watermarks": it.get("watermarks") or [],
                        "is_ad": bool(it.get("is_ad")),
                        "walkin": bool(it.get("walkin")),
                        "subtitles": len(it.get("subtitles") or []),
                        "images": sum(len(i) for _, _, i in it["lines"]),
                        "warns": it["warns"]} for it in items]

    if args.dry_run:
        result["dry_run"] = True
        result["dropped_detail"] = [{"no": it["no"], "rows": it["dropped"]} for it in items
                                    if it["dropped"]]
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)

    # 落盘前统一清一遍：任何路径（段落切分 / 表格 / 单条）产出的正文，
    # 行首都不许留孤立的冒号逗号——标注行被拿走后正文常以「：」开头，字幕会照念。
    def _tidy(body: str) -> str:
        out = []
        for ln in str(body or "").split("\n"):
            ln = re.sub(r"^\s*[:：;；,，、]\s*", "", ln).strip()
            if ln:
                out.append(ln)
        return "\n".join(out)

    for it in items:
        it["body"] = _tidy(it["body"])
        (out_dir / it["file"]).write_text(it["body"] + "\n", encoding="utf-8")
        # 屏幕文字单独一份：有就写，没有就说明「字幕就用台词」。
        # 下游出字幕时优先这份，配音/TTS 用 .txt（台词）。
        _subs = [s["text"] for s in (it.get("subtitles") or []) if str(s.get("text")).strip()]
        if _subs:
            (out_dir / (Path(it["file"]).stem + ".字幕.txt")).write_text(
                "\n".join(_subs) + "\n", encoding="utf-8")
            # 配对表：花字轨靠它把每行挂到「那句台词」的时间上。
            # after 为空 = 这行写在所有台词之前，下游按片头处理。
            (out_dir / (Path(it["file"]).stem + ".字幕.json")).write_text(
                json.dumps({"file": it["file"], "pairs": it.get("subtitles") or []},
                           ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        # 逐句说话人单独落盘（不污染 txt，txt 保持纯文案给配片用）。
        # 一文案多原片（对话式双人演绎）要靠它把句子分给对应的原片：
        # rows.json 里 "speaker" 为空 = 旁白/标题；带 "&" = 两个角色合说。
        _rows = it.get("rows") or []
        if any(r.get("speaker") for r in _rows):
            (out_dir / (Path(it["file"]).stem + ".rows.json")).write_text(
                json.dumps({"file": it["file"], "roles": it.get("roles") or [],
                            "rows": _rows}, ensure_ascii=False, indent=2),
                encoding="utf-8")
        if args.keep_images:
            imgs = [n for _, _, names in it["lines"] for n in names]
            if imgs:
                d = out_dir / f"{Path(it['file']).stem}_素材"
                d.mkdir(exist_ok=True)
                for k, rid in enumerate(imgs, 1):
                    target = rels.get(rid)
                    if not target:
                        continue
                    member = "word/" + target.lstrip("/")
                    if member not in z.namelist():
                        continue
                    suffix = Path(member).suffix or ".png"
                    (d / f"{k:02d}{suffix}").write_bytes(z.read(member))
                it["image_dir"] = d.name

    # 清单 CSV
    csv_path = out_dir / "提取清单.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["序号", "类型", "标题", "文件", "正文字数", "丢弃行数",
                    "图片数", "水印", "警告"])
        for it in items:
            w.writerow([it["no"], "商单" if it.get("is_ad") else "常规", it["title"],
                        it["file"], len(it["body"]),
                        len(it["dropped"]), sum(len(i) for _, _, i in it["lines"]),
                        " ｜ ".join(it.get("watermarks") or []),
                        " / ".join(it["warns"])])

    # 报告
    lines = [f"# 文案提取报告", "",
             f"- 源文件：`{src}`",
             f"- 切分方式：`{mode}`",
             f"- 段落数：{len(paras)}　表格数：{len(W_TBL.findall(xml))}",
             f"- **切出 {len(items)} 条**", "",
             "## 逐条清单", "",
             "| 序号 | 类型 | 标题 | 文件 | 字数 | 丢弃 | 侧记 | 图片 | 警告 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for it in items:
        kind = "**商单**" if it.get("is_ad") else "常规"
        lines.append(f"| {it['no']} | {kind} | {it['title'] or '（无，首句即标题）'} | "
                     f"{it['file']} | "
                     f"{len(it['body'])} | {len(it['dropped'])} | "
                     f"{len(it.get('notes') or [])} | "
                     f"{sum(len(i) for _, _, i in it['lines'])} | "
                     f"{'；'.join(it['warns']) or '-'} |")

    ads = [it for it in items if it.get("is_ad")]
    if ads:
        lines += ["", "## 商单（不自动出片，交人工剪辑）", "",
                  "> 甲方要求多、指定口播和画面，套模板出不来合格片。"
                  "这些条目**不参与自动配对、不生成工程**，"
                  "视频会单独挑出来连同文案一起交给人手剪。", ""]
        for it in ads:
            lines.append(f"- 第 {it['no']} 条 **{it['title'] or it['file']}**"
                         f"（命中标记：`{it.get('ad_hit') or '商单'}`）→ `{it['file']}`")
        lines.append("")

    wm_items = [it for it in items if it.get("watermarks")]
    if wm_items:
        lines += ["", "## 画面水印（合规小字，不进字幕）", "",
                  "> 这些字已从正文里剥出来，字幕不会念到；"
                  "做工程时挂在该条画面底部。", ""]
        for it in wm_items:
            joined = "；".join(f"`{w}`" for w in it["watermarks"])
            lines.append(f"- 第 {it['no']} 条：{joined}")
        lines.append("")

    notes_any = [it for it in items if it.get("notes")]
    if notes_any:
        lines += ["", "## 侧记：拍摄动作 / 素材来源 / 对标参考", "",
                  "> 这些不进字幕，但剪辑时有用；带 ⚠️ 的是线上参考素材，"
                  "**只能看不能直接剪进成片**（裁水印 ≠ 拿到授权）。", ""]
        for it in notes_any:
            lines.append(f"### 第 {it['no']} 条")
            for reason, text in it["notes"]:
                flag = "　⚠️ 对标/线上素材，不可直接进成片" if re.search(r"https?://", text) else ""
                lines.append(f"- `{reason}`：{text}{flag}")
            lines.append("")

    dropped_any = [it for it in items if it["dropped"]]
    if dropped_any:
        lines += ["", "## 被丢弃的行（逐条核对，误删正文请立刻改）", ""]
        for it in dropped_any:
            lines.append(f"### 第 {it['no']} 条")
            for reason, text in it["dropped"]:
                lines.append(f"- `{reason}`：{text}")
            lines.append("")

    warn_items = [it for it in items if it["warns"]]
    lines += ["", "## 需要人工抽查的条目", ""]
    if warn_items:
        for it in warn_items:
            lines.append(f"- 第 {it['no']} 条：{'；'.join(it['warns'])}")
    else:
        lines.append("- 无")

    (out_dir / "提取报告.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    # 给人看的体检单（编导要不要返工，看这张就够）
    try:
        (out_dir / "格式体检.md").write_text(format_check_md(items, src.name), encoding="utf-8")
    except Exception:  # noqa: BLE001 - 体检单坏了不影响提取本身
        pass

    result["out"] = str(out_dir)
    result["files"] = [str(out_dir / it["file"]) for it in items]
    result["need_check"] = [it["no"] for it in items if it["warns"]]
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
