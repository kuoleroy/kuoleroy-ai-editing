# 工程结构（v3.0）

> 这份文档解释「代码为什么这样放」。改代码前先看它，比看 4000 行的单文件快。

## 为什么做 v3.0

2026-12-02～03 两天里修的 5 个 bug，**没有一个是逻辑错，全是「写了但没接上」**：

| bug | 本质 |
|---|---|
| `_natural_breaks()` 算出来却没传给 `find_word_splits` | 调用处漏传 |
| `_card_texts` 引用早于初始化 | 顺序 |
| `warnings` 在另一个函数里，`main` 里没有 | 作用域 |
| `report` 在 `main` 里不存在 | 作用域 |
| `step()` 加了 `blocking` 参数但函数没改 | 改了调用没改定义 |

`build_full_draft.py` 当时 4285 行。**改一处看不到它在别处怎么被用**，就是这五类 bug 的共同土壤。

v3.0 的目标不是"代码好看"，是**让这类错误被结构挡住**。

## 现在的分层

```
scripts/
├── build_full_draft.py     构建器主流程 + 门禁（4071 行，仍在瘦身中）
├── run_pipeline.py         一键流水线（素材→ASR→剪气口→字幕→配片→建工程）
├── build_subtitles.py      字幕断句 / 时间轴 / 质检
├── build_insert_draft.py   插入片段 + 门禁
├── apply_trim.py           气口 / 重复 / 废片切割
├── check_media.py          素材体检（黑屏 / 卡帧 / 无动态）
├── selftest.py             191 个回归用例
└── builder/                ← v3.0 新增
    ├── constants.py        尺寸 / 颜色 / 字号基线（纯值，24 个常量）
    ├── terms.py            术语表 + jieba TF-IDF 抽取
    └── util.py             JSON / 颜色 / 字体 / 输出（7 个纯函数）
```

**`build_full_draft.py` 保留为门面**：所有搬走的成员都 re-export，外部 `bfd.read_json(...)`、`bfd.SUB_SIZE` 的调用方式**完全不变**。这是拆分的硬约束——10 个脚本 import 它，接口一动全崩。

## 拆分的三条规矩

**① 只拆自包含的块**
搬出去的东西不能反向依赖主模块，否则形成循环 import。

**② 只搬纯值，不搬可变状态**
`LAST_EMPHASIS`（可变 dict）、`_FONT_META_INDEX`（cache）、`LAST_HL_CAPPED`（会被重新赋值）**都留在主模块**。
状态搬走会让「改一处、读另一处」的隔离消失——比不拆更危险。

**③ 每拆一块跑一次 191 用例**
不允许"拆完一起验"。两次误删（`FILTER_INTENSITY`、`DEFAULT_TOP_TITLE`）都是靠用例当场抓到的。

## 已知的坑（拆的时候踩过）

**按行号一刀切会误删夹层内容。**
拆 `terms.py` 时切了 122 行，把夹在 `extract_terms` 和 `derive_top_title` 之间的
`FILTER_TYPE_NAME` / `FILTER_INTENSITY` / `DEFAULT_TOP_TITLE` 三个常量一起删了。
用例 47 立刻报 `AttributeError: module 'build_full_draft' has no attribute 'FILTER_INTENSITY'`。

**`endswith` 式的边界会漏掉最后一行。**
补 `SEC` 和 `DEFAULT_TOP_TITLE` 都是这个原因——`end = next(... startswith("DEFAULT_TOP_TITLE"))`
把那一行本身排除在外了。

**测试校验源码文本，一搬就挂。**
用例 150 原来是 `"TOP_STROKE_W = 46" in bf`（读源码字符串），常量搬走后必然失败。
改成校验**值**（`getattr(bfd, "TOP_STROKE_W") == 46`）——本来就是更好的测法：测行为，不测实现位置。

## 还没拆的（以及为什么不拆）

| 块 | 卡点 |
|---|---|
**字幕着色** `pick_highlight_words` / `plan_emphasis` | 依赖 `LAST_HL_CAPPED`（会被整体重新赋值，不是原地改），跨模块不共享 |
**BGM / 音效** | 函数分散在 173–717 行，中间夹着别的函数，按行切必误删 |
**贴纸** | 依赖 `_localize_sticker_png` 的目录布局约定 |
**卡片模式** | 耦合全流程（切点、花字、字幕轨、门禁全要分支） |

**要做这四块，得先按函数名逐个搬（不是按行号切），并且把 `LAST_HL_CAPPED` 改成模块属性访问。**
那是一次独立的改造，不在 v3.0 范围内。

## 下一步建议

1. **先按函数名搬**（而不是行号）：用 `ast` 解析出每个 `def` 的起止行，精确到函数
2. **状态外置**：把 `LAST_HL_CAPPED` / `LAST_EMPHASIS` 改成 `builder.state` 模块里的属性，用 `state.LAST_HL_CAPPED = ...` 访问
3. 每次搬完跑 191 用例 + 一条真片端到端
