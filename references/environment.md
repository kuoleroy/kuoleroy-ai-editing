# 工具链、环境与跨软件适配

## 1. 已验证的技术路线

```
逐字稿 + 原片 + 参考工程
        ↓  学习风格 / ASR 词级时间戳
     plan.json（标准任务单）
        ↓  pyJianYingDraft + jy_tools.py build
   剪映加密草稿 + 注册 root_meta_info.json
        ↓  jy_tools.py read 解密回读
   轨道 / 坐标 / 素材路径 / 字幕条数验收
        ↓
   独立可编辑工程 + 另存成片 + 封面 + 验收报告
```

最佳路线：**`pyJianYingDraft + 剪映草稿加解密 + 标准化 plan.json + 工程回读验收`**。理由：支持批量、版本可追踪、易固定公司模板、不依赖按钮位置或窗口分辨率。

不建议：用鼠标坐标/固定按钮模拟剪映界面做批量生产；用 FFmpeg 直出 MP4 冒充工程；依赖需要剪映宿主授权令牌的官方 `DraftEditing / XML`（可作后续升级方向）。

## 2. 组件清单

| 组件 | 用途 | 验证方式 |
|---|---|---|
| 剪映 JianyingPro 11.x | 工程宿主 | 打开剪映确认版本与草稿首页 |
| `videoeditor.dll` | 剪映 11.x 草稿加解密 | 由剪映安装提供，路径随版本变化 |
| `pyJianYingDraft`（支持加密草稿的分支） | 构建视频/音频/文本轨道 | `python -c "import pyJianYingDraft"` |
| `jy_tools.py` | `probe / frames / silence / build / read / list / text` | `python jy_tools.py list` 能列出本机草稿 |
| 便携 Python 3.11 | 运行上述脚本 | `python --version` |
| FFmpeg 6.x | 素材探测、抽帧、静音检测、封面、辅助质检 | `ffmpeg -version`、`jy_tools.py probe <视频>` |
| faster-whisper（必需，有 `--words` 时可跳过） | 口播识别与词级时间戳；**长音频必须分块**（25s 窗 / 20s 步长）再合并，否则漏后半段 | 转写一个短音频验证，并确认 ASR 首尾覆盖全片 |
| rembg / 图像生成（可选） | 封面人像抠图、底图生成 | 产出一张 1080×1920 封面验证；提示词见 `assets/封面生成提示词.md`，人像须用本人授权真人素材垫图、中文文案后期叠加 |

FFmpeg 的定位：**素材分析与辅助质检，不代替最终工程**。

## 3. 本机路径速查（示例，换机必须重新自检）

| 项 | 路径 |
|---|---|
| 剪映草稿目录（实际） | `H:\草稿位置\JianyingPro Drafts` |
| 剪映草稿索引 | `%LOCALAPPDATA%\JianyingPro\User Data\Projects\com.lveditor.draft\root_meta_info.json` |
| 默认草稿目录 | `%LOCALAPPDATA%\JianyingPro\User Data\Projects\com.lveditor.draft\` |
| 工具链根目录 | `H:\Codex` |
| 技能与脚本 | `H:\Codex\jianying-skill\SKILL.md`、`H:\Codex\jianying-skill\scripts\jy_tools.py` |
| 便携 Python / FFmpeg | `H:\Codex\jianying-tools\python\python.exe`、`H:\Codex\jianying-tools\ffmpeg\ffmpeg.exe` |
| 成片输出 | `G:\AI剪辑\<批次或片名>\` |
| 个人素材库 | `G:\AI剪辑\AI素材库`（按病症分类） |
| 公司公共素材盘 | `D:\君竹素材库【最新】`（**只读**） |
| 曲库 | `G:\君竹成片盘\王涛成片\BGM\` |

环境变量：`JY_TOOLS_HOME` 指向工具链根目录，`JY_DRAFT_DIR` 指向真实草稿目录（脚本内可覆盖）。

**2026-11-07 本机实测修正**（上表为团队示例，与本机不一致）：真实草稿目录是 `D:\programs\JianyingPro Drafts`，该目录下**没有** `root_meta_info.json`；`pyJianYingDraft` 已装在 `C:\Users\PC\AppData\Roaming\Python\Python313\site-packages`，FFmpeg/ffprobe 在 PATH 中。剪映 11.7 现存两个工程的 `draft_content.json` 与 `draft_meta_info.json` 都是**加密内容**，`videoeditor.dll` 的 `decrypt` 返回 `output_len=0`，回读验收链仍断。`build_insert_draft.py` 写出的是明文工程，是否可被 11.7 打开需人工验证一次。**换机一律用 `--drafts-dir` 显式指定，不要相信模板里写死的 H 盘路径。**

**命令解析（v1.4）**：技能包脚本一律用 `<SKILL_DIR>/scripts/xxx.py` 绝对路径调用——智能体的 cwd 通常是项目目录，写 `scripts/xxx.py` 会找不到文件；`jy_tools.py` 用 `JY_TOOLS_HOME` 定位，草稿目录用 `JY_DRAFT_DIR`。上表路径仅为示例，换机必须重新自检，不硬编码盘符。大素材库扫描走 `select_inserts.py`（全库文件名索引 + 入选才 ffprobe），工程构建走 `build_insert_draft.py`（默认 dry-run，`--build` 才写）。

## 3.5 换机 / 换盘符：同事没有 D 盘怎么办（PORTABLE_PATHS_V1）

**结论先说**：结构统一、盘符不统一。团队都用 `work\tools\ffmpeg`、`Program Files\JianyingPro Drafts`、
`work\models\faster-whisper` 这套相对结构，只是有人是 D 盘、有人是 G 盘、有人只有一个 C 盘。
所以**代码里不写盘符，只写相对结构**，运行时按「每个真实存在的盘」去拼。

一条命令看这台机器解析到了什么：

```bash
python <SKILL_DIR>/scripts/pathportable.py           # 人读
python <SKILL_DIR>/scripts/pathportable.py --json    # 给 AI / 工单用
python <SKILL_DIR>/scripts/doctor.py                # 也会打「本机盘符 / ASR 模型目录」两行
```

### 开跑前自动预检（ENV_PREP_V1）

**不需要人跑体检单、也不用发报告**：`batch_run` / `run_pipeline` 启动时自动查本机，
缺什么直接装，只在 stderr 打几行进度。

```bash
python <SKILL_DIR>/scripts/envprep.py            # 手动跑一次（查 + 修）
python <SKILL_DIR>/scripts/envprep.py --no-fix   # 只查不修（排障）
python <SKILL_DIR>/scripts/envprep.py --fast     # 跳过模型 / ffmpeg 两个大下载
```

| 查什么 | 缺了怎么办 |
|---|---|
| 剪映缓存（贴纸 / 音效 / 音乐 / `ressdk_db`） | 只提示「打开一次剪映」；贴纸/音效有随包基线兜底，不阻断 |
| 剪映草稿目录 | 只警告——prepare / dry-run 不需要；写工程前才硬校验 |
| ffmpeg / ffprobe | **三级兜底，通常零下载**：机器上已有 → 复用；没有 → 引用**剪映自带**那份（`%LOCALAPPDATA%\JianyingPro\Apps\<版本>\`）；剪映也没装才下到 `assets/_local/bin` |
| ASR 权重 | **自动下载**（`setup_asr.py`，hf-mirror）；已有权重绝不重下 |
| pyJianYingDraft / Pillow | **自动 pip 装**（腾讯云 → 阿里云 → 官方源）。没 pip 先 `ensurepip`；`site-packages` 不可写（Program Files 下的系统 Python + 无管理员权限）自动转 `--user`；普通装失败且错误带权限特征时再补一轮 `--user`。纯网络问题不会白等这一轮 |
| jieba | **必需，自动装**（`doctor.py` 里 `required=True, auto_install=True`）：字幕断句只在 jieba 词边界上切，关键词术语档靠它抽词表外病名。v2.103 起不再绕过——旧版那个「装了就卡门禁」的问题已从根上修掉（HMM 现拼词不再当硬错误） |
| opencv | 可选；没有则贴纸避让人脸退回复用封面那套纯 Pillow 肤色检测（软避让） |
| 素材路径 | 人给的只验不猜；不存在报「路径不存在」，不报成「素材不够」 |

判断标准是「**结构在不在**」，不是「盘在不在」：草稿看 `draft_content.json`，
素材看有没有文件，模型看有没有 `models--*` 目录。

### 剪映自带的 ffmpeg（v2.96）

剪映 Windows 版安装目录里就带着 `ffmpeg.exe` / `ffprobe.exe`，所以
**装了剪映的机器不用再单独装 ffmpeg**。两个必须知道的点：

1. **只能原地引用，不能拷出来。** 它是 `--enable-shared` 构建，exe 依赖同目录
   `avcodec-61.dll` / `avformat-61.dll` / `avutil-59.dll` / `swresample-5.dll` /
   `swscale-8.dll` / `ffmpeg.dll`（约 26MB）。2026-11-21 实测：只拷两个 exe
   到别处，连 `-version` 都打不出任何输出（静默失败，最难排查的那种）。
2. **是精简构建。** 实测能力：

   | 本技能要用的，全都有 | 唯一缺的 |
   |---|---|
   | 抽音频 16k wav（ASR）、`ffprobe` 读时长/分辨率、抽帧做封面 | `libx264`（软件 h264） |
   | `scale` / `crop` / `volume` / `amix` / `afade` / `loudnorm` / `volumedetect` | `subtitles`（字幕烧录）——**用不上** |
   | h264 编码（`h264_mf` / `h264_nvenc` / `h264_qsv`）、aac、pcm_s16le | |
   | mp4 / matroska / wav / mp3 / png 封装、`-c copy` 切段 | |

   所以 `fflocate.h264_args()` 会按探测结果给参数：有 `libx264` 走
   `-crf N -preset P`，没有则换 `h264_mf` 并按 `-b:v` 控码率
   （`-crf` 在 `h264_mf` 上是 `Unrecognized option`，会直接退出）。

   缺的两项都不影响交付：本技能**只出可编辑剪映工程**，字幕是工程里的轨道，
   不烧录、不生成成片 mp4（验收用 `qc_delivery --draft-only`），
   重编码也已经由 `h264_args()` 兜住。**不需要为这两项去装完整版 ffmpeg。**

探测结果缓存在 `assets/_local/ffmpeg_caps.json`，键是 exe 的大小 + mtime ——
剪映升级换了版本目录，缓存自动失效重探。

### 剪映缓存路径怎么填（贴纸 / 音效 / BGM 的来源）

命令行的 `--jianying-cache`、任务单的 `assets.jianying_cache_dir`、提示词里的
`剪映缓存=<路径>`，指的都是同一个东西——剪映的 `User Data` 目录。三种填法都认：

| 你填的 | 实际用 |
|---|---|
| `C:/Users/你/AppData/Local/JianyingPro` | 自动补成 `.../JianyingPro/User Data` |
| `C:/Users/你/AppData/Local/JianyingPro/User Data` | 直接用（推荐） |
| `C:/Users/你/AppData/Local/JianyingPro/User Data/Cache` | 自动退成 `.../User Data` |

**显式给了就独占**：不会再悄悄回落到别的账号目录。所以填错时预检会立刻报
「这个路径不存在」，而不是「找到了别的缓存、看起来一切正常」——后者最难查。
不填也能跑，按 `%LOCALAPPDATA%` → 各盘 `Users/*/AppData/Local/JianyingPro/User Data` 自动找。

缓存里三类东西各管一段：`Cache/artistEffect/`（已下载贴纸）、
`Cache/music/`（音效与音乐文件）、`Cache/ressdk_db/*/rp.db`（面板清单，贴纸/滤镜/转场的分类与 id）。

### 「我给他加了一块 D 盘」并不算修好

加盘只改变**报错的形状**，不解决问题：

| 加盘前 | 加盘后 |
|---|---|
| `D:` 不存在 → `mkdir` 抛 FileNotFoundError，一眼看出错了 | `D:` 存在但是**空盘** → `mkdir` 成功建出空目录，跑完才发现一张素材没用上 |
| 「找不到草稿目录」 | 候选目录依然不存在，只是不再报错，人以为是「新盘还没同步」 |

判断依据永远是「**结构在不在**」，不是「盘在不在」：草稿看有没有 `draft_content.json`，
素材看有没有文件，模型看有没有 `models--*` 目录。这也是 129 号用例专门断言
「空盘不误判」的原因。

**自测里怎么验的**（不用真换电脑）：`selftest.py` 123 号用例把 `pathportable.drives()` 换成
一个只有 G 盘的假环境（`G://Program Files\JianyingPro Drafts`、`G://work//tools//ffmpeg`、
`G://work//models//...`），断言草稿/缓存/ffmpeg/素材/模型五条都命中，且 `batch_run` 自动识别也一致。

### 剪映版本升级会让「本机采集」失效（2026-11-21 实测）

- 剪映 **11.8.0.14778** 起，`jy_draft_decrypt` 的 `decrypt` 返回**空内容**（社区方案验证到 11.1）。
  后果：`harvest_jianying_sfx.py` 扫 58 个草稿、成功 0 条；**贴纸不受影响**（走 `ressdk_db/rp.db` 面板缓存，实测仍能出 8837 条）。
- 要恢复音效的**新采集**：装一份 10.6.5 与现版共存，`--install-dir` 指向它；
  不想折腾就用随包基线（63 条音效 / 31 条带 `resource_id`，2140 条贴纸全带 id）。
- 防御：采集结果 0 条时**不覆盖**已有清单（`--force` 才清空），基线与本机采集分开存
  （`assets/剪映音效库.json` = 基线，`assets/_local/剪映音效库.json` = 本机）。

## 4. 智能体调用剪映技能的规范

1. **先完整读取本机 `SKILL.md`**，不能只读摘要。
2. 定位 `jy_tools.py`、便携 Python、FFmpeg；缺项先安装，不猜按钮位置。
3. 生成前确认目标草稿未在剪映中打开（含后台驻留进程）。
4. 先写标准化 `plan.json`（分镜 / 时间 / 字幕 / BGM / 音量 / 坐标）。
5. `jy_tools.py build` 写草稿并注册到剪映首页；任何加密写入或注册失败立即停止并报告。
6. `jy_tools.py read` 解密回读，核对时长、视频分镜数、音频轨、文本条数、素材路径、坐标。
7. 确认工程目录与 `draft_info.json` / `draft_content.json`、`draft_meta_info.json`、`draft_cover.jpg` 齐全。
8. 覆盖旧工程前必须备份；不能把单轨 MP4 草稿当成交付。

## 5. 新机部署（每台剪辑电脑一次）

1. 拷贝完整工具包：`jianying-skill/`、`.codex/skills/jianying-editing/`（或 WorkBuddy 的 `~/.workbuddy/skills/kuoleroy-ai-editing/`）、`jianying-tools/python/`、`jianying-tools/ffmpeg/`、模型目录（有 ASR 需求时）、`plan.json` 模板、坐标参数、回读检查脚本、团队提示词与使用说明。
2. 目标机要求：Windows 10/11、最新版剪映、本机 `videoeditor.dll`、Python 3.11、FFmpeg、`pyJianYingDraft` 及 `jy_tools.py` 依赖；优先复用工具包内便携版，不重复下载或覆盖已有版本。
3. **必须实测，不能只检查文件是否存在**：
   - `python --version`、`ffmpeg -version`；
   - `jy_tools.py list` 读取本机剪映草稿；
   - `jy_tools.py probe <一个视频>`；
   - 生成一个最小测试工程（真实视频轨 + 文本 + 音频）；
   - `jy_tools.py read` 解密回读，确认已注册到剪映首页；
   - 测试工程验证后可保留或安全清理。
4. 输出部署报告：组件与版本、Codex/WorkBuddy 是否可用、剪映版本与草稿目录、`videoeditor.dll` 路径、Python / FFmpeg 路径、测试工程名与绝对路径、剩余风险或缺失项。
5. 用一张真实素材做「一条团队试剪」，确认剪辑人员能打开工程并直接修改分镜、标题、字幕、BGM，再进入批量。

## 6. 跨软件适配（工具无关原则）

本技能的**规范层**（输入五文件夹、字幕规则、参数基线、命名版本、验收清单、红线）与具体剪辑软件无关，适用于剪映、AI剪辑、Premiere、达芬奇等任何以「工程文件 + 可编辑轨道」为核心的工具。

落地适配层只需实现四类能力，替换 `jy_tools.py` 即可：

| 能力 | 要求 |
|---|---|
| 读参考工程 | 提取轨道结构、片段时长、字号、坐标、音量、素材路径 |
| 写工程 | 按 `plan.json` 生成独立工程，轨道分离，文本不烧死 |
| 注册/可见 | 工程能在软件首页打开；素材路径为稳定本地路径 |
| 回读验收 | 重新读取工程，核对时长、轨道数、文本条数、坐标、素材路径 |

若目标软件没有可编程工程格式，则必须先明确这一限制并报告，**不得用「直接渲染 MP4」悄悄替代工程交付**；也**不得靠鼠标坐标猜按钮**来批量生产。

## 7. 环境故障

| 现象 | 处理 |
|---|---|
| 工作目录被移动/清理导致工具链失效 | 重新自检路径，更新 `JY_TOOLS_HOME`，不硬编码旧路径 |
| `root_meta_info.json` 不可写 | 工程本体仍完整，靠软件扫描草稿目录或「导入草稿」 |
| 加密草稿跨机读不出 | 只在本机拷贝+解密，不做跨机 zip 还原 |
| 剪映已关但文件被锁 | 检查后台进程，生成独立新工程，不覆盖 |
| 剪映 11.x 无法脚本导出 | 导出方式不限，工程文件 + 另存成片即可 |

## 8. 工程构建链路（v2.0 实测补充）

### 8.1 三条路线，按输入齐备程度选

| 路线 | 脚本 | 产出 | 适用 |
|---|---|---|---|
| 一键流水线 | `run_pipeline.py` | 草稿（依赖 `jy_tools.py` 或内部构建） | 五文件夹齐、要一步到位 |
| 只挂插入素材 | `build_insert_draft.py --build` | 插入素材轨 + 可选主视频/字幕 | 已有工程，只补 B-roll |
| **完整多轨工程** | **`build_full_draft.py`** | **十轨完整工程（含独立音效轨）+ 目录契约 + 注册信息 + 明文备份** | `jy_tools.py` 缺失时的主力路径 |

`build_full_draft.py` 是 `jy_tools.py build` 的等价替代（已在剪映 11.7 / v164 草稿上实测打开）：
- 不依赖任何剪映内部 CLI，只用 `pyJianYingDraft` + 标准库 + `ffprobe`；
- 读 `输出/剪辑任务单.json` 与 `输出/工程构建/构建计划.json`，门禁不过直接退出码 2；
- 基线六轨，有 BGM / 音效 / 贴纸各 +1（至多十轨）；有 `工具/贴纸与动效配置.json` 才挂贴纸与动效；
- 同名工程一律拒绝写入。

### 8.2 加密链实测结论（2026-11-11，剪映 11.7.0.14652）

`videoeditor.dll` 确实导出：

```text
?encryptFile@EncryptUtils@lvve@@SAHPEBD00@Z
?decryptFile@EncryptUtils@lvve@@SAHPEBD00@Z
?isFileEncrypted@EncryptUtils@lvve@@SA_NPEBD@Z
```

但 `ctypes.WinDLL` 加载后，**引擎未初始化时这些函数不可用**：`encryptFile` / `decryptFile`
返回 `1` 且不产文件，`isFileEncrypted` 对真实 base64 密文返回 `False`（误判）。

因此环境结论改为：

1. **不再尝试用 DLL 自加密**，也不要复制 `.recycle_bin` 里的旧密文顶替；
2. 明文工程写进草稿根目录 → 剪映打开保存时**自动加密** `draft_content.json` 与 `draft_meta_info.json`、
   重写 `draft_cover.jpg`、把 `Timelines/<id>/draft_content.json` 同步成密文镜像；
3. 构建后立刻把明文另存 `输出/工程构建/draft_content_完整工程_明文备份.json`，否则后续无法回读核对；
4. 判断当前状态：读 `draft_content.json` 首字符是 `{` 即明文，否则是密文（同量级 base64 单行）。

### 8.3 双 id 与剪映自动扫描

```text
timeline id = draft_content.json["id"] = Timelines/project.json["id"] = project.json["main_timeline_id"]
project  id = draft_meta_info.json["draft_id"] = root_meta_info.json 条目的 "draft_id"
```

两个值不同，**不要强行统一**。且剪映运行中会主动扫描草稿根目录，给自己没见过的工程
**分配新的 draft_id** 并重写 `draft_meta_info.json`；退出时还会按内存状态重写首页索引。
所以工程注册必须：**完全退出剪映 → 跑 `register_draft.py` → 重新打开**，
并把「工程 meta / `输出/工程构建/注册信息.json` / 首页索引条目」三处 id 对齐。

### 8.4 最小验证清单（换机 / 升级后必做）

1. `build_full_draft.py` 在一个真实项目上跑出 `audit.ok=true`；
2. 剪映首页能看到该工程，打开后轨道数为 7 或 8、字幕未烧死、素材无红色缺失；
3. 保存退出后 `draft_content.json` 变成密文（说明剪映接管正常）；
4. 明文备份仍在，能读回轨道结构；
5. 动效工程额外确认：字幕有弹入动画、贴纸在独立轨且可拖动。
