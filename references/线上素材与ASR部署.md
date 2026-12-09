# 线上素材与 ASR 部署（执行前必读）

> 适用两件事：**① 把语音模型装上**（否则插入点只能锚字幕时间，字幕一偏画面就偏）；
> **② 本地没有 BGM / 音效 / 贴纸时自动去线上找、下载、入库、复用**（`ONLINE_AUTOPROVISION_V1`）。
> 唯一事实来源：`assets/asr-config.json`（`ASR_DEPLOY_V1`）与 `assets/online-assets-sources.json`（`ONLINE_ASSETS_V1`）。

---

## 一、ASR 部署：默认自动，不用手动装

**v2.2 起同事什么都不用做**：第一次跑流水线时若缺 `faster-whisper` 或模型，`run_pipeline.py` 会自动调 `setup_asr.py --auto`（依赖走实测最快的 pip 源、模型走 `hf-mirror.com`，只装 small 约 460MB，2–5 分钟）。开关在 `assets/asr-config.json#auto_install.enabled`；网络受限时改成 `false` 即恢复手动。

只有自动装失败时才需要动手：

```bash
# 一条命令全做完（装依赖 + 下模型 + 冒烟验证）
python <SKILL_DIR>/scripts/setup_asr.py --auto
```

或者**双击技能包根目录的 `install_asr.cmd`**（GBK 编码 + CRLF，中文系统不乱码，同事不用碰命令行）。已下好的部分不会重复下。

需要分步排查时才用下面三条：

```bash
# 1) 先看缺什么（不装任何东西，10 秒出结果）
python <SKILL_DIR>/scripts/setup_asr.py --check

# 2) 装依赖 + 下模型（自动挑最快的 pip 源）
python <SKILL_DIR>/scripts/setup_asr.py --install --download

# 3) 用真实口播片验证（别只信「装完了」）
python <SKILL_DIR>/scripts/setup_asr.py --verify --audio 前15秒.wav
```

`--check` 会报四件事：Python 版本、`faster-whisper` 是否在、ffmpeg 在哪、模型目录里有哪些模型。
`ready=false` 时不要往下跑阶段 B——插入点会退回字幕时间，报告标 `subtitle_only` 并告警。

### 1.1 团队三种共用方式（省流量）

| 方式 | 做法 | 适合 |
|---|---|---|
| 一台机器转写 | 一人装好，把 `asr-words.json` 发给其他人 `--words` 引用 | 人少、网络一般 |
| 共享盘模型 | 模型目录放 `\\nas\models\faster-whisper`，所有人 `--model-dir` 指向它 | 一个办公室、机器多 |
| 各自自动装 | 什么都不做，首次跑流水线时自动装（当前默认） | 分散办公、网络还行 |

模型存放结构是 HuggingFace 缓存（`blobs/` + `snapshots/` + `refs/`）。**复制必须整个目录一起搬**，只拷 `snapshots/` 会断链重新下载。`--check` 的大小统计已按硬链接去重，显示的就是真实占用（small 为 463.7MB）。

### 1.1 pip 源必须实测，不能照抄教程

2026-11-11 本机实测（512KB Range 计时，非索引响应速度）：

| 源 | 实测速度 | 结论 |
|---|---|---|
| 腾讯云 | **4.39 MB/s** | 装完整套 45 秒 |
| PyPI 官方 | 1.18 MB/s | 可用 |
| 中科大 | 784 KB/s | 可用 |
| 阿里云 | 192 KB/s | **索引 0.1s 但大文件极慢，装大包像卡死** |
| 清华 | 403 | 本机 Range 被拒；且当时缺 cp313 的 ctranslate2 |

**「pip 装不动」十次有八次不是墙，是选错源。** 用 `--probe-mirrors` 现场测，别猜：

```bash
python <SKILL_DIR>/scripts/setup_asr.py --probe-mirrors
```

脚本选源时会同时校验「这个源有没有本机 Python 版本的 wheel」，避免装到一半报 `No matching distribution`。

### 1.2 三个已踩过的坑（都写进配置了）

| 症状 | 真实原因 | 处理 |
|---|---|---|
| `TypeError: open() got an unexpected keyword argument 'metadata_errors'` | PyAV 19 改了 `av.open` 签名，`faster-whisper 1.2.1` 还在传旧参数 | `pip install "av<19"`；实测 18.1.0 正常 |
| `ERROR: No matching distribution found for ctranslate2` | 该镜像没有本机 Python 版本的包（清华当时缺 cp313） | 换源；或改用 Python 3.10–3.12 |
| pip 跑十几分钟没动静 | 阿里云大文件约 190KB/s | 换腾讯云 |

### 1.3 模型怎么选、放哪、怎么共用

| 模型 | 体积 | 适用 | 备注 |
|---|---|---|---|
| `small` | 约 930MB（含缓存副本） | 日常默认 | CPU 上 15 秒音频约 10 秒转完 |
| `large-v3-turbo` | 约 1.6GB | 口音重 / 语速快 / 重点片 | 时长 > 300s 时脚本自动选它 |

**识别质量要说清楚**：`small` 对医疗词不稳——实测把「癌变」听成「矮便」、「尿频尿急」听成「尿瓶尿急」。
但字幕文本来自**逐字稿强制对齐**，ASR 只提供时间，所以文本错不会进成片字幕；受影响的是词边界精度。
重点片建议上 `large-v3-turbo`。

三种团队共用方式（`--share` 会打印）：

1. **一人转写、发 `asr-words.json` 给其他人 `--words` 引用** —— 零安装，最适合先跑顺。
2. **每人装一次 small** —— 各干各的，占几百 MB。
3. **模型放共享盘**（如 `//nas/models/faster-whisper`），设 `WHISPER_MODEL_DIR` 指向它 —— 只下一次，全组复用。

模型目录默认 `D:/work/models/faster-whisper`，改 `assets/asr-config.json` 或设 `WHISPER_MODEL_DIR` 即可；
模型不进技能包、不进 zip（太大且许可独立）。

---

## 二、BGM / 音效 / 贴纸：缺就自己去网上找（v2.2）

**规则 `ONLINE_AUTOPROVISION_V1`**：本地库没有 → 联网找 → 下载 → 落盘 → 写来源 → 记索引 → 下次直接用。
不再需要人工「先看候选、再挑、再确认」那一圈，业务已确认当前不把版权作为阻断项。

### 2.1 一条命令：找 + 下 + 入库 + 复用

```bash
# 要 2 条转场音效（本地没有会自动下载并放进 D:/work/素材/音效）
python <SKILL_DIR>/scripts/provision_assets.py --kind sfx --q 转场 --want 2

# 要 3 首卡点 BGM
python <SKILL_DIR>/scripts/provision_assets.py --kind bgm --q 卡点 --want 3

# 要 2 张「重点」贴纸（线上源不通会自动本地渲染兜底）
python <SKILL_DIR>/scripts/provision_assets.py --kind sticker --q 重点 --want 2

# 看索引里已经有什么（纯本地，不联网）
python <SKILL_DIR>/scripts/provision_assets.py --list-cache

# 强制重新找，忽略缓存
python <SKILL_DIR>/scripts/provision_assets.py --kind sfx --q 转场 --want 2 --refresh
```

返回 JSON 里的 `source` 字段说明这次走了哪条路：

| `source` | 含义 | 耗时（实测） |
|---|---|---|
| `cache` | 索引命中，文件都在，**一个字节都没下** | 0.009 秒 |
| `network` | 这次新下的 | 约 2 秒/条 |
| `partial` | 缓存不够，补下了一部分 | 介于两者之间 |
| `offline` | 加了 `--offline` 且本地没有 | 立即 |

`--kind` 支持中文别名：`音效` / `sfx`、`bgm` / `音乐` / `配乐`、`贴纸` / `表情`。

### 2.2 构建工程时自动补，不用单独调

`build_full_draft.py` 已接好，构建时缺什么补什么：

- **BGM 缺失**：按任务单 `audio.bgm.query`（默认「卡点」）自动补 1 首铺底，音量/淡入淡出照旧
- **音效缺失且 `audio.sfx.auto=true`**：自动补 2 条，**挂在每个插入素材切点前 0.1 秒**——耳朵听到「嗖」时画面刚好切走
- 报告里 `audit.bgm_auto_provisioned` / `audit.sfx_track` 可核对实际发生了什么

关掉自动补采：`--no-provision`；只关音效轨：`--no-sfx`。

### 2.3 落盘位置与索引

```
D:/work/素材/
├── BGM/           bgm_<名称>_mixkit_bgm.mp3 + .license.json
├── 音效/          sfx_<名称>_mixkit_sfx.mp3 + .license.json
├── 贴纸/          sticker_<文字>.png + .license.json
└── _整理记录/
    ├── 线上素材索引.json      ← kind|关键词 → 文件列表，命中就不再联网
    └── 外部素材登记表.csv
```

索引按「素材类型 + 关键词」分桶（`sfx|转场`、`bgm|卡点`）。**文件被删了不会被当成命中**——
脚本会识别为 stale、给告警、重新去拿，绝不把死路径塞进工程。

### 2.4 源可达性与「搜错素材」的坑

| 源 | 国内可达 | 许可 | 用途 |
|---|---|---|---|
| Mixkit 音效 / 音乐 | ✅ 实测 2–5 秒 | Mixkit Free License（可商用、免署名；不得单独再分发音乐文件，不能上电视广播/CD/游戏） | **主力源** |
| Pixabay | ✅（API 需 key） | Pixabay Content License | 人工下载 |
| 爱给网 / 耳聆网 | ✅ | 逐条不同，多为会员条款 | 人工来源 |
| Openverse / Wikimedia Commons | ❌ 超时 / 502 | CC 逐条 | 适配器保留，不通就跳过 |
| OpenMoji（GitHub raw） | ✅ 实测 1.2 秒 | CC BY-SA 4.0 | 贴纸，源不通用本地渲染兜底 |

**必须记住的坑（已实测踩过并修掉）**：早期版本在关键词没命中分类时会**静默回落默认分类**，
于是「搜 whoosh」下载回来的是 click 音效——名字看着对，声音完全不对题。

现在的规则：
1. 关键词必须真正命中站点分类，否则**直接报错**，不给默认分类的素材冒充
2. 自动补采（`provision_assets`）强制 `require_query_match`，未命中一律不落盘
3. 分类映射表同时收中文（嗖/划过/转场）与英文（whoosh/transition），也支持直接写 slug

所以关键词尽量用具体词：`转场` `嗖` `点击` `提示` `咔` `卡点` `紧张` `轻快`，
别用「好听」「高级」这种站点分类里不存在的词。

### 2.5 名称可信度

Mixkit 站内名称由前端异步渲染，抓不到可靠文本，脚本按页面顺序与直链对齐（`name_confidence=index_aligned`）。
**第一次补采后建议抽听一条**，确认声音与名字相符；相符就一直用索引里的，不必每次重下。

### 2.6 想人工挑的时候

```bash
python <SKILL_DIR>/scripts/find_online_assets.py --list                       # 看有哪些分类
python <SKILL_DIR>/scripts/find_online_assets.py --kind sfx --q 点击 --limit 8  # 只出候选
python <SKILL_DIR>/scripts/find_online_assets.py --kind sfx --q 点击 --download --pick 1,3 \
  --lib-dir "D:/work/素材/音效"                                                 # 挑着下
```

`--strict-license` 可恢复旧的许可硬门禁（`unknown` / `noncommercial` 一律拒下）；
默认关闭——「不拦」不等于「不留痕」，每个文件旁边的 `.license.json` 永远会写。

---

## 三、自检清单

- [ ] `setup_asr.py --check` 的 `ready=true`
- [ ] `--verify --audio 真实口播.wav` 能出词（不是只「加载成功」）
- [ ] `run_pipeline.py` 输出的 `anchor_sources` 里 `asr` 占多数（不是全 `subtitle_only`）
- [ ] 线上素材候选表里的 `license_grade` 没有 `unknown` 被误用
- [ ] 下载目录每个文件都有同名 `.license.json`
- [ ] 外部素材登记表已追加，`许可核验状态` 不是 `approved` 而是 `safe` / `attribution` / `requires_attribution`
