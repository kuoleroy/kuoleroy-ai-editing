# 命令与参数速查

执行时只需知道「有哪几条命令、顺序是什么」（在 SKILL.md 首屏）；参数细节在这里查。
**报错先看退出码**：2 = 质检不过或缺产物，1 = 验收有 FAIL。非 0 一律停，别绕过。

## 路径与退出码

### 路径与命令解析（v1.1）

- `<SKILL_DIR>` = 本技能包安装目录（含 `SKILL.md` 的那一层）。WorkBuddy 默认 `%USERPROFILE%\.workbuddy\skills\kuoleroy-ai-editing`，Codex 默认 `%USERPROFILE%\.codex\skills\kuoleroy-ai-editing`。
- **不要假设当前工作目录是技能包目录**：智能体的 cwd 通常是项目目录，`python <SKILL_DIR>/scripts/xxx.py` 会找不到文件。所有脚本一律用 `<SKILL_DIR>/scripts/xxx.py` 调用；脚本内部靠自身位置定位 `assets/`，不依赖 cwd。
- 外部工具 `jy_tools.py` 用 `JY_TOOLS_HOME` 解析，真实草稿目录用 `JY_DRAFT_DIR`（见 `references/environment.md`）；换机先自检，不硬编码盘符。
- **退出码即门禁**：阶段 A 的 `organize_media.py --apply` 无 `--confirm` 返回 `2`，`--verify` 发现缺失返回 `2`；阶段 B 的 `build_subtitles.py` / `select_inserts.py` / `build_insert_draft.py` 质检不过返回 `2`，`qc_delivery.py` 存在 FAIL 返回 `1`（默认严格）。自动化必须同时检查 stdout 的 `ok` 字段与退出码，非 0 立即停止；`--allow-fail` / `--no-strict` / `--allow-replace` 仅供排查，生产禁用。
- 文档里出现的 `references/...`、`assets/...` 相对路径均相对 `<SKILL_DIR>` 解析，不要用项目目录去拼。

## 阶段 A · 素材准备与配片

### 阶段 A · 素材准备与配片（当前默认）

> 完整规则见 `references/素材准备与配片规范.md`（**执行阶段 A 前必读**）；员工只看 `assets/员工上手卡.md` 一页纸。
> 本阶段纯 Python 3 标准库，零外部依赖，不需要剪映、FFmpeg、ASR 或五文件夹。

#### A0 · 判定与输入

- 确认员工给的 `--root` 是本机真实存在的文件夹（中文路径可用），不写死 `D:\work\素材` 之类示例路径。
- 读 `assets/library-config.json`，确认 `stage=A`、`gaps`、`external_policy`；**不得**因缺封面模板 / 参考工程 / BGM / 音效而拒绝执行。
- 员工说「用通用分类」→ `--profile general`；默认 `medical`。换行业只加 `assets/profiles/<新方案>.json`，不改脚本。

#### A1 · 扫描 + 出计划（只读）

```bash
python <SKILL_DIR>/scripts/organize_media.py --root <素材根目录> --scan
python <SKILL_DIR>/scripts/organize_media.py --root <素材根目录> --plan --profile medical
```

- 产出 `_整理记录/素材清单.csv`（类型 / 大小 / 修改时间 / 已整理）、`分类计划.csv`（建议分类 / 置信度 / 判定依据 / 状态）、`本次配置.json`。
- 脚本只按**文件名关键词**做确定性命中；未命中一律 `pending`，不猜画面内容。
- 已整理过的文件跳过，支持分批往库里加素材。

#### A2 · AI 视觉复核（AI 的唯一判断环节）

- 对 `pending` 项看实际图片或视频首帧 / 关键帧，有把握的改写「建议分类 / 状态 / 判定依据 / 置信度」四列，依据写 `visual_checked:<看到了什么>`。
- 看不了、看不清、多义的**保持 `pending`**，apply 时进 `99-待确认/`；不生成替代证据，不把「未观察到」写成「不存在」。
- 系统性误分报告给管理员调整 `profiles/*.json` 关键词，不逐条硬改。

#### A3 · 授权后执行整理

```bash
python <SKILL_DIR>/scripts/organize_media.py --root <素材根目录> --apply --mode copy --confirm
python <SKILL_DIR>/scripts/organize_media.py --root <素材根目录> --verify
```

- 「整理素材 <路径>」= 授权 copy 模式（原件保留、可逆），AI 可同轮完成 A1→A2→A3；「直接整理」不等待中间确认。
- **move 模式必须员工明确「移动模式，我已备份」**；同名冲突拒绝覆盖并列入报告。
- 目录契约：`图片素材/<分类>/`、`视频素材/<分类>/`、`其他素材/`、`99-待确认/`、`_整理记录/`。
- `verify` 核对每个目标存在、大小一致，copy 模式还核对原件仍在；不过返回 `2`，停止配片。
- 交付摘要必须写明：文件总数、已分类数、待确认数、冲突数、模式、报告路径。

#### A4 · 按文案配图片 / 视频片段

```bash
python <SKILL_DIR>/scripts/match_assets.py --root <素材库> --script <文案.txt> --top 3
```

- 按标点断句，每句给 1–3 个本地候选（2-gram + 分类命中 + 停用字过滤，不用单字交集）。
- 产出 `_整理记录/配片/素材匹配候选.csv`、`剪辑清单.md`（**给剪辑员的执行表**）、`配片缺口.md`、`insert_points_候选.json`、`外部素材登记表.csv`。
- 候选一律 `license_status=unknown`、`status=suggested`、`no_asr_timeline`；`target_in=null`、`timeline_ready=false`。
- **切入时机统一 `KEYWORD_CUT_V1`**：每句在 `剪辑清单.md` 标注「第 N 句（说到「关键词」时切入）」，候选 CSV 有「插入时机」列，候选 JSON 带 `insert_at_keyword` / `timing_rule`。**声音不打断（素材静音）、画面卡关键词词边界**，不得切在词中间、不得按秒数猜；片头卡是唯一豁免。
- **禁止**把 `insert_points_候选.json` 直接写进 `plan.json` 的 `assets.insert_points`，**禁止**调用 `build_insert_draft.py`。
- AI 必须逐条看实际画面复核候选；文件名相似不等于画面合适。无命中的句子写入 `配片缺口.md`，不编造素材路径。

#### A5 · 缺口与外部素材（音效 / 贴纸 / BGM）

- 本地 `gaps` 为空路径时，AI 只能给候选名称 / 来源链接 / 许可说明，并登记到 `外部素材登记表.csv`。
- 顺序：确认本地确实缺 → 给候选 → 登记来源与许可 → 人工确认后才下载 / 入清单。许可不明保持 `unknown`。
- 不静默下载、不调用付费 API、不上传第三方媒体、不碰凭证；缺口必须在交付摘要显式列出，不写「已配置」。
- 以后本地库补齐：在 `library-config.json` 填 `local_libraries` 路径并移出 `gaps`，同一套指令自动切换本地优先。

#### A6 · 升级到阶段 B 的条件

文案 + 数字人原片 + 词级 ASR 时间戳 + 参考工程 + 剪映工具链 + BGM 经用户选定。任一缺失则继续阶段 A 并登记缺口。升级时：分类后的库填 `plan.json` 的 `assets.library`，`select_inserts.py --scan` 重算 `target_in` / 源入出点 / 授权，`素材清单.csv` 作为全库文件名索引，`外部素材登记表.csv` 作为来源与授权证据链。

## 阶段 B · 完整剪辑

### 阶段 B · 完整剪辑（条件齐备时）

#### 步骤 0 · 环境与输入自检

- 按 `references/environment.md` 检查：剪映版本、真实草稿目录、`videoeditor.dll`、便携 Python、FFmpeg、`build_full_draft.py` 依赖的 `pyJianYingDraft`。**不需要 `jy_tools.py`**——建工程用 `build_full_draft.py`，读加密草稿用 `jy_draft_decrypt.py`。未通过则先部署，不要开始剪片。
- 按 `<SKILL_DIR>/scripts/init_project.py --check <项目目录>` 校验五文件夹：`封面模板/`、`工程文件/`、`数字人原片/`、`素材/`、`文案/`。**缺项先报告，不要脑补**。
- 确认目标草稿没有在剪映中打开（含后台驻留进程）。

#### 步骤 0.5 · 编导交整份 docx 时，先走批量入口（v2.21，可选）

员工只拿到「一个 Word + 一堆原片」时（十几二十几条一期），**不要人工逐条复制文案进每个视频的文件夹**：

```bash
# ① 先看会切几条，不落盘
python <SKILL_DIR>/scripts/extract_docx_scripts.py --docx "编导文案.docx" --dry-run

# ② 视频 → ASR → 反查文案 → 以文案为准出字幕 → 一条一个目录
python <SKILL_DIR>/scripts/match_and_prepare.py --videos <原片目录> --scripts "编导文案.docx" \
  --out <项目目录> --dry-run          # 看配对结果；去掉 --dry-run 才建目录出字幕
```

- **顺序不能反**：ASR 只提供时间轴，**字幕文本一律用编导写的**（ASR 会把「低密度脂蛋白」「幽门螺杆菌」写成同音错字，错字进画面就是事故）。
- **转写不用干等**：模型按线程复用（同一进程只加载一次，实测每条省 2.7s），批量默认开 `min(3, 核数//4)` 路并行。赶时间或只配对时用 `--asr-jobs 1 --beam-size 1`（单条最快、约再快 0.5 倍，个别字会差一点）。已转过的片子按 `输出/_asr/<片名>.json` 命中跳过，换模型/换 beam 想重算就删这个目录。
- **只准用简体**：编导 docx 偶尔带繁体，`extract_docx_scripts.py` 提取时就转（OpenCC 表，词组优先），字幕/任务单再各转一次；`build_subtitles.py` 与 `qc_delivery.py` 会把仍带繁体的字幕判 FAIL。手工查一条：`python <SKILL_DIR>/scripts/zh.py --text "醫師說這時間"`；查文件 `--check 字幕.srt`（有繁体退出码 2）。
- **配对结论看 `char_match_rate`**（配对了 0.85+，配错了 0.3~0.6），不要拿文件名的相似度当结论——实拍是 `C0215.MP4` 这类机器编号。
- **商单整条不自动出片**：标题/条目标记带「商单」的不配对、不出工程、不出字幕，只在 `匹配汇总.md` 单列，原片 + 文案交人手剪。识别只看文档明写的「商单」二字，**不从内容猜**。
- `【…】` 是画面水印、`（商单已确定…）` 是内部备注，**都不进字幕**；抽取器已剥出，正文里若还残留说明抽取有问题，停下来查。
- 边界认不出会**直接报错并列出前 10 段**，绝不硬切——宁可停下问人。
- 编导侧只需做到一条：**一条视频一个条目**。发他们 `assets/编导文案交付格式.docx` 即可，不用让他们改习惯。

**夜间批量没人盯（v2.26，`UNATTENDED_V1`）**：配对完要连着跑十几条时，卡点常是"人看过没有"（商单签字、配对待确认），不是判断对错。这类判据客观，不必半夜等人：

```bash
python <SKILL_DIR>/scripts/unattended.py --project <项目> --check          # 只读：列出能自动/需人工，不写文件
python <SKILL_DIR>/scripts/unattended.py --project <项目> --apply --yes    # 自动签商单 + 待确认照收，逐条写裁决记录
python <SKILL_DIR>/scripts/unattended.py --project <项目> --summary        # 白天复核
python <SKILL_DIR>/scripts/unattended.py --project <项目> --revert         # 撤销自动签字（留裁决记录）
```

- 每次放行写 `<项目>/输出/自动裁决记录.json`：哪一项、依据什么、谁放的、怎么撤销。白天逐条复核。
- **只自动客观判据**：文档明写商单、char_match_rate 数值。样片风格、商单套不套模板、素材许可一律不碰。

**插入素材看图（v2.31，`SHEET_V1` · 不需要 key）**：自动配片按文件名/科室选，可能选到带硬字幕、错医生的视频或不相关伤口图。让 AI 真看画面再定：

```bash
# 1) 出两张图：当前选中(黄字1..N) + 全部候选(青字C1..CM)
python <SKILL_DIR>/scripts/verify_inserts.py --project <项目> --sheet

# 2) AI 看 输出/_看图/核验拼图.jpg 与 候选拼图.jpg，写 输出/_看图/视觉裁决.json
#    可用: {"1":{"ok":true,"seen":"看到什么"}}
#    换:   {"2":{"ok":false,"reason":"硬字幕","swap_to":"体检_0234","swap_seen":"干净实景"}}
#    丢弃: {"3":{"ok":false,"reason":"候选全带字幕","drop":true}}

# 3) 应用裁决（可用写 visual_checked+seen、swap_to 指名换、drop 移除、留痕）
python <SKILL_DIR>/scripts/verify_inserts.py --project <项目> --apply-verdict
```

- **不需要任何 API key**：AI 用图片查看工具看拼图，脚本只做抽帧/拼图/写回。
- `swap_to` 支持**跨点候选池**查找（同一素材可能只出现在别的点的候选里），并**防重复**（同一素材不给两个点）。
- `drop` 用于"候选看过了、确实没有干净素材"——如实少插，别让 1 个素材重复用。
- 每次判定写 `输出/自动裁决记录.json`，白天可复核。
- 想完全无人值守调 API 才需要 key（`--verify`/`--apply` 是可选路径，`assets/api-config.json`），日常不用。

**批量编排（v2.34，`BATCH_RUN_V1`）**：B0 配对完，一批条目一条命令跑完，不用一条一条手工跑：

```bash
# 试机：先跑 1 条，确认能出工程
python <SKILL_DIR>/scripts/batch_run.py --root <批次目录> \
    --images <图片素材> --videos <视频素材> --drafts-dir <剪映草稿根> \
    --ffmpeg D:/work/tools/ffmpeg --limit 1

# 全批：默认只跑「已配对」，待确认要显式放开
python <SKILL_DIR>/scripts/batch_run.py --root <批次目录> ... --status 已配对,待确认
```

- **串行不并发**：剪映草稿登记写 root_meta_info.json，并发会互相覆盖；ASR 已在单条内部多线程。
- **失败不断批**：单条退出码非 0 只记进汇总，继续下一条；汇总里写明「卡在哪一步 + 为什么」。
- **断点续跑默认开**：已出过工程/任务单的条目跳过；要重跑覆盖加 `--no-resume`。
- **跨条不撞素材**（v2.34）：自动维护 `_批次素材占用.json`，第 N 条配片先避开前 N-1 条用过的素材；实在找不到新的才复用，并在该条 warnings 写「复用了其他条已用过的」。流水线侧对应 `--exclude-assets <json>`。同事各自本地素材库，只按批次算。
- **启动自检**（v2.33）：先跑 doctor，缺 ffmpeg / pyJianYingDraft 直接退 2（`--skip-doctor` 仅排查）。
- **看图证据**（v2.33）：`--stage build` 前查「视觉裁决.json 存在 + 每个点有 seen + 拼图早于裁决」，缺一即拒（`--skip-vision-check` 仅排查）。
- **复用 B0 的词表**（`--words`），不重跑 ASR；`--no-build` 只验到门禁。
- 每条日志在 `<批次>/_批量输出/_日志/<条目>.log`，汇总在 `<批次>/_批量输出/批量汇总.md`。

**看图自动接在流水线里**：`run_pipeline --run`（出工程时）默认在写任务单后、句末门禁前自动调 `verify_inserts` 看图并换素材，一条命令跑到底。key 填 `assets/api-config.json`（copy 自 `api-config.example.json`）或设 `DEEPSEEK_API_KEY`；没 key 时该步会明确报「缺 API key」，门禁照常拦，不会静默放行。要关掉加 `--no-auto-verify`。

**字幕不烧录（工程交付）**：交付物是剪映工程，字幕为可编辑轨道，剪辑人员打开就能看、能改。验收时加 `--draft-only` 跳过成片 MP4/命名/版本检查，字幕/封面/任务单/工程一一对应照验；烧录成片由剪辑人员定稿后另出。
- **绝不假标看过画面**：`visual_checked` 要真看图，脚本没看图就只登记进 `needs_human`，不写 true；第二天只补这几条，不卡整批。
- 旧格式清单（无「类型」列）**拒绝自动签字**、退 2 不硬猜。

#### 步骤 1 · 学习参考风格（样片优先）

- **默认走样片**：`<SKILL_DIR>/scripts/pick_sample.py --lib <样片库根> --doctor <医生> --type oral|live` 取出该医生这一类型的那条样片 + 封面，再交给 `extract_style.py --sample <选中的mp4>` 出风格卡。一步到位：`extract_style.py --sample-lib <样片库根> --sample-doctor <医生> --sample-type live`。
- 员工给了工程时就**直接读**：`extract_style.py --sample <工程目录>`（加密的会自动解密）或 `style_profile.py`，提轨道结构、字号、坐标、关键词色、BGM 音量；**工程不是必须，缺了不报错、不追问**。
- 材料价值排序：**样片成片 + 封面（默认） > 明文参考工程（有就用，精确数值加分） > 公司基线**。不要为了「更准」去要求员工导出工程。
- **不同医生不同参数**，各用各的样片，不要一套模板套全部，也不要跨医生借用样片。
- 参数基线见 `references/company-standard.md`；与样片/风格卡冲突时以该医生样片为准，并在验收报告注明偏差与 `degraded_from`。

#### 步骤 1.5 · 原片是「走进走出」的，先量刀口（v2.24，`WALKIN_V2`）

原片是「入画 → 站定说词 → 走出画」循环拍的（一条文案要拼好几段），**不要凭眼睛挑切点**：实测同一条 90 秒原片，人眼估的三个切点全部落在她站定说话的中段，拼起来每次都像「画面闪回」。

```bash
python <SKILL_DIR>/scripts/scan_walkin.py --video "数字人原片/xxx.MP4" --project <项目目录>
# 结果：输出/走位/走位图谱.json、走位图谱.md、_空镜基准.png
```

- **刀口必须落在空镜窗口里**（`summary.units[].clip_in / clip_out` 就是算好的取段），刀口两侧都是空镜才不会有可见跳变。
- 只看三个字段决定能不能自动落刀：`state`（`walkin` / `none` / `flat` / `broken` / `unstable`）、`confidence`（`high` 可自动，`medium` 过一眼，`low` 必须人看）、`limits`（为什么打折，逐条列出来）。
- `flat` / `none` = 医生全程在画面里，**按常规坐姿口播处理，不是报错**；`broken` = 有空镜但找不到站定段，多半基准选错，用 `--list-empty` 挑一段空镜再 `--baseline-at` 指过去。
- `unstable` = 镜头本身在动（手持/推拉/变焦），这套算法前提不成立，**不要硬剪**，按常规方式处理原片。
- 基准是自动挑的（找最稳定的一簇帧）。只有 `tightness > 2.5`（连最稳的一簇都在动）才会换帧重算，并在 `warnings` 里说明；先看 `_空镜基准.png` 确认画面里确实没人。

**剪的时候让图谱接管气口（`WALKIN_TRIM_V1`）**：走位素材的句间空档不是废话，是节奏本身。常规气口压缩会把它压到 0.28s，两刀之间就成了「刚说完的人」对「刚要开口的人」——观感是闪回。

```bash
# 手工剪：带上图谱，删除区间改由空镜决定
python <SKILL_DIR>/scripts/apply_trim.py --words asr-words.json --script 文案.txt \
  --duration 71.94 --main 原片.mp4 --walkin 输出/走位/走位图谱.json --apply

# 跑流水线：有 输出/走位/走位图谱.json 就自动接管，不用传参
# （trim-mode 默认已是 draft：工程内切段，走位保护照样生效）
python <SKILL_DIR>/scripts/run_pipeline.py ...
```

- 规则只有一条：**只删空镜中间那段，两头各留 0.45s 纯空镜**（`--walkin-pad` 可调）。于是刀口两侧都是空房间，剪完看不出来；走出画 / 走进画的动作完整保留。
- 空镜短于 0.6s、或大空档里根本没有空镜可落 → 不硬剪，退回常规气口，并在 `warnings` 里点名那几处「可能跳帧」。
- 图谱与当前原片不是同一条片子（比对文件名）就整个忽略，不会拿别人的空镜乱剪。
- 剪完的报告 `气口与重复预览.md` 会多一节「走位保护」，逐条列「用哪段空镜、实际剪掉哪段」，落刀前扫一眼即可。
- `preflight.py --stage B` 会复核 `cuts.json`：**任何一处走位剪点没落在空镜里就退出码 2**；图谱 `state=unstable` 也直接拦。

#### 步骤 2 · 生成任务单

- 复制 `assets/剪辑任务单模板.json` 到项目 `输出/` 目录，填入分镜、字幕、素材插入点、BGM、音量、坐标、命名，以及片尾清理后的最终成片时长 `delivery.final_duration`。
- 未确认的 BGM 先列 4–5 首候选供用户试听，**用户选定后才加入渲染**。
- 样板阶段未完成的规范项（插入素材、BGM、美颜、风格卡等）登记到 `acceptance.deferred_items`，批量开始前必须清零。

#### 步骤 3 · 生成字幕（最容易出错的环节）

```bash
python <SKILL_DIR>/scripts/build_subtitles.py \
  --script 文案/逐字稿.txt --out 输出/字幕 \
  --words asr-words.json --duration 71.94 \
  --protect <SKILL_DIR>/assets/保护词表-医疗示例.txt
```

- **长音频先分块转写**：单次 Whisper 转写会漏掉后半段；按 25s 窗 / 20s 步长切分再合并词级时间戳，确保 ASR 首尾覆盖全片。
- 脚本做**逐字稿 ↔ ASR 字符级强制对齐**：等长的医学术语校正沿用原时间；长度变化或「稿有 ASR 无」的字记入 `alignment.differences`，需人工核对后用 `--allow-interpolation` 显式放行。**禁止按字数估时或外推时间轴**。
- `--duration` 取**片尾清理后的最终成片时长**（任务单 `delivery.final_duration`），不是原始素材容器时长；末句延长 0.6 秒到成片结尾之后。
- 硬规则：文本逐字来自逐字稿；去标点；单行；每行 ≤11 字；语义短句与保护词不跨画面；首句对齐口播实际起点；相邻事件无重叠；关闭剪辑器「自动换行」；断句不跨标点拼接，单字行判不合格（口头语应在逐字稿阶段删除）。
- 质检不通过（无时间戳 / ASR 覆盖不足 / 匹配率过低 / 插值未复核 / 单字行 / 保护词被切 / 末句未覆盖片尾）→ 退出码 `2`，停止交付。详见 `references/pitfalls.md`。
- 医学术语用 `assets/保护词表-医疗示例.txt` 扩充保护词表（成语、辨证名词、专有短语）。

#### 步骤 4 · 素材、封面、包装

- 按逐字稿语义匹配插入素材，每条 ≥3 处（建议 5 处），开头最重要；素材竖屏化、静音、清除平台硬字幕；不重复使用同一素材；**切入时机按 `KEYWORD_CUT_V1`：声音不打断，画面卡关键词**。
- **统一要求 `KEYWORD_CUT_V1`（阶段 A / B 都适用）**：插入素材 `volume=0` 铺画面，口播原声全程不停；画面切点落在这一句**说到关键词的词边界**上，允许句中、禁止切在词中间；唯一事实来源 `assets/insert-timing-rules.json`。阶段 B 由 `select_inserts.py --verify/--apply` 的 `keyword_boundary` 门禁机器校验：合法窗口是任一词边界 `[词 start − 0.12, 词 start + 0.12]`，关键词边界优先；没有词级时间戳时退字幕句首并标 `subtitle_only`；片头插入卡只允许放在第一句开口之前。切点不在词边界、或素材没静音，门禁返回退出码 2，立即停止批量与交付。
- **插入素材（含视频片段）统一走 `<SKILL_DIR>/scripts/select_inserts.py` 三段式**：`--scan` 按句末 `end` 出候选（**不改任务单**）→ 人工编辑 `输出/insert_points_候选.json` 确认语义、源入出点（授权由 `RIGHTS_POLICY_V1` 判定，只在冲突时人工裁决）→ `--apply` 写入 `plan.json` 并质检 → 工程生成前 `--verify` 复核。命令：`python <SKILL_DIR>/scripts/select_inserts.py --project <项目目录> --scan|--apply|--verify`。
- **大素材库两阶段扫描（v1.4）**：全库**只扫文件名**建索引（实测 905 个 mp4 约 19ms，`--include 关键词` 可按主题收窄）；只对最终入选的 3–5 个素材调 ffprobe 读时长/帧率/分辨率（约 37ms/个）。禁止对上千素材逐个探测（约 33s），也不要用 `--no-probe` 猜源入出点（会因容器时长余量不足导致 `VideoSegment` 越界）。文件名语义打分用主题 2-gram + 停用字过滤，避免「三伏天/人多」被「天/人」单字误命中。
- `plan.json` 的 `assets.insert_points` 是对象数组，字段定义见模板 `insert_points_schema`：**AI 只给候选、不自动定稿**；`license_status` 由 `RIGHTS_POLICY_V1` 判定（内部自有素材放行并留痕，线上素材仍 `unknown` 必 FAIL，`rejected` 永不放行）。视频片段必须 `volume=0`（静音 ≠ 删音轨）、带源入出点且留 ≥0.2s 余量、单条 1.7–2.4s；同轨零重叠、素材不重复、切点通过 `KEYWORD_CUT_V1` 关键词词边界门禁、开头 3s 内有插入。退出码 2 立即停止批量与交付。
- 素材来源顺序：项目 `素材/` → 公司素材库（只读复制）→ 外部可商用来源；记录来源清单。
- 封面按 `assets/封面生成提示词.md` 执行，**底图必须来自本片抽帧（`COVER_FROM_THIS_VIDEO_V1`，v2.16 起强制）**，**版式必须跟着这位医生自己的样片封面走（`COVER_STYLE_PROFILE_V1`，v2.17 起）**：
  1. 先给该医生量一张风格卡（一位医生只做一次，之后一直复用）：
     `python <SKILL_DIR>/scripts/make_cover.py analyze --sample-cover 样片/<医生>/口播/封面.jpg --doctor <医生> --out 样片/<医生>/封面风格.json`
     量出「有几行字 / 每行什么颜色 / 字号多大 / 在画面什么高度 / 居中还是左对齐 / 有没有描边 / 有没有下划线 / 有没有背景条」。
     **量完必须打开 json 核一遍**：行数是否和样片一致、颜色对不对。量不准的（白字压在浅色桌面上、白+黄混排的双语行）会在 `warnings` 里点名 y 坐标，手工补一行即可。
  2. `python <SKILL_DIR>/scripts/make_cover.py contact --video <成片> --out 输出/封面` 出 12 帧接触表，挑「睁眼正视 / 嘴闭合 / 双手自然 / 构图居中」那一帧；
  3. `python <SKILL_DIR>/scripts/make_cover.py build --video <成片> --frame <秒> --lines "第一行|第二行|…" --style 样片/<医生>/封面风格.json --out 输出/封面/封面.jpg` 出图。
  **封面配色（v2.19，和视频字幕是两套东西）**，规则分两档：
  - **有该医生样片 → 单色还是双色按样片定**（`analyze` 自动判定，报告里 `color_mode` 会写明）：样片全片一种字色 → 单色，原样保留（不改人家的风格）；样片两种字色 → 双色，**按行还原**（哪一行有黄就哪一行整行黄：样片黄在第 2 行，生成的黄也落在第 2 行，**不会硬挪到末行**，也不会留半白半黄）；样片三种色以上 → 逐行照样片。量出来的颜色会**吸附到团队标准色**（黄统一 `#FFD400`），否则每位医生样片 JPEG 压出来的黄各不相同（实测出现过 226,176,64 / 254,204,55 / 255,216,0 三种「黄」），一年比一年对不上。
  - **没有样片 → 团队通用：上行白、下行黄**，且只有末行黄（3 行以上 = 前面全白、末行黄；单行 = 黄）。
  **共同的一条**：封面**不做行内关键词高亮**——那是视频字幕的做法（字幕一闪而过，才需要把 2–4 个字染黄钉住注意力）；封面是静帧，一眼看全，靠行与行的层级分主次，一行里半白半黄、或两行都黄，缩到信息流 1/4 屏都会糊成一片。黄要配黑描边（纯黄发灰、橙黄显脏；没有黑边，黄字压白大褂会直接消失）。
  覆盖开关：`--line-colors "#FFFFFF,#FFD400"` 强制指定配色（不受样片约束）、`--no-line-palette` 强制原色、`--keep-keyword-highlight` 复刻行内混排风格。
  **封面文字不许压脸（v2.20，用户 2026-11-13 定）**：风格卡只管版式，**人脸位置每次 build 都要在本片抽帧上重新量**——换一帧、人往前坐、起身，脸就跑到字底下了。工具先按「肤色连通块 + 近似方形 + 中部偏上」定位脸框（纯 Pillow，180px 缩略图约 0.04 秒，不需要装 opencv），再按**行距把文案分成自然组**（顶部两行大标题一组、底部两行署名一组）：某一组与脸框相交 → 整组往上或往下让开，**行距不变**，白玻璃横条也跟着走（不然字离开衬底，白字压白大褂直接消失）。只进了「脸 + 45px 净空」这一圈但没盖住脸的，只记 `near_face` 不动版式——否则本来就贴着下巴的正常封面每次跑都被微调，反而把医生的风格改歪。上下都放不下、或要挪超过 10% 画布高时**绝不硬挪**：报告里 `face_avoid.ok=false` + 建议换帧，`build` 的 `warnings` 也会点名。三档开关：`--face-avoid auto`（默认，小位移自动让）/ `strict`（让不开就拒绝出图，给批量流水线用）/ `off`（个别医生风格本来就把字压在肩上）；检测不到脸时用 `--face-box "x0,y0,x1,y1"` 手工框（比例或像素都认）。报告里 `face.box`、`face_avoid.applied/dy/groups` 可复核。验收只需看一条：**人物的眼睛、鼻子、嘴、下巴有没有被字盖住**。
  **底线**：样片封面只借版式，**绝不进成图**——用户 2026-11-13 抓到过「直接拿样片封面改字」，那次还把 300×400 的 3:4 图硬拉成 9:16、人像拦腰截断。1080×1920、原生不拉伸不补边，不出现药名。
  **没有该医生样片时**才用 `assets/封面风格卡/团队通用基线.json`（两行 + 白玻璃带 + 黑色下划线，配色走上行白/下行黄，取自 2026-11-13 实跑封面）。它是兜底、不是标准答案——不同医生封面风格差别很大（行数、字号、有没有横条都不一样），拿基线套所有医生正是 v2.16 及以前的老毛病；**有样片就以该医生的单色/双色判断为准，基线只在没样片时生效**。
- **封面三条护栏**：① 人像必须来自本人授权真人照片或成片抽帧，禁止文生图凭空生成「医生脸」冒充真人，**也禁止拿样片库封面当底图改字**（`make_cover.py` 已强制 `--video`，无「用图当底图」的入口）；② 中文文案不让模型直出，AI 只出空白标题条，文案后期叠加且逐字取自 `plan.json` 的 `cover` 字段；③ 医疗合规人工复核（无绝对化用语、无疗效/剂量建议、肖像与医院标识有授权）。底图来源与授权写进 `cover.portrait_source` / `cover.portrait_license`。
- **封面不放开头（v2.0 团队规定）**：封面只作平台发布首图与工程缩略图 `draft_cover.jpg`，**`insert_points` 禁止出现 `target_in=0` 的片头卡**；片头钩子由第一句口播 + 顶标题承担。任务单必须写 `opening_card_policy`，构建门禁校验「政策已登记 + 时间轴内无 0s 片头卡」。
- **素材来源统一优先级（v2.14 · `SOURCE_PRIORITY_V1`，用户 2026-11-13 定）**：凡「剪映里本来就有」的素材，一律先吃剪映原生，顺序固定为 **剪映原生 id → 线上补采 → 本地库**，前一档没命中才走下一档。滤镜 / 贴纸 / 转场 / 特效只写 `effect_id` / `resource_id`，由剪映打开时自己下载渲染，效果与素材库一致且可双击更换；BGM 是唯一例外（草稿音频只认 `path`，必须落地成本地文件），但挑曲顺序同样是**剪映曲库 → 线上补采 → 本地曲库**，`audio.bgm.source` 缺省值即此顺序，写 `local` 才只走本地、不联网不碰剪映曲库，`--no-provision` 或离线时自动摘掉「线上」档、不白等超时。三档全空才算缺口：写进报告并说明，**绝不随便凑一个凑数**。
- **贴纸与字幕动效（用户要「百万剪辑师效果」时）**：**首选剪映原生贴纸**——`scripts/sync_jianying_stickers.py --plan` 按文案挑出 `resource_id`，写进 `工具/贴纸与动效配置.json`（`MOTION_STICKER_V1`）；工程里只写 id，剪映打开时自己下载渲染，就是素材库原样（立体实物图形，员工双击可换）。没有匹配的 id 时才回落到 `scripts/fetch_stickers.py` 的 OpenMoji + 中文强调贴纸（离线可用）。两条铁律：**原生贴纸必须挂 `TrackType.sticker` 轨**（挂 video 轨会 `TypeError`）、**不得给 StickerSegment 挂 IntroType 入场**（该类没有 `add_animation`）。详见 `references/工程构建与动效贴纸.md` §4–§6。
- **开头细声先定量再动刀**：用 `scripts/check_audio_head.py` 出底噪 / 口播电平 / 细声峰值，峰值低于 `-45 dBFS` 不处理；要处理只静音**起音前那段空白**，绝不切到第一句，改完量一次前后 dBFS（应为 -43 → -240 量级）并核对时长不变。
- 提示词是文本资产、不是出图脚本：本技能不自动出封面，出图与叠字后须按 `assets/交付验收清单.md` E 节人工验收；`draft_cover.jpg`（工程缩略图）与独立交付封面 JPG 两者都要有。
- 顶标题全片常驻，用吸引点击的问句；美颜只作用于医生口播画面，不作用于插入素材。

#### 步骤 5 · 生成工程与成片

- **视频片段进剪映工程（v1.4 阶段 2）**：`<SKILL_DIR>/scripts/build_insert_draft.py --project <项目目录>` 默认 dry-run 只出 `输出/工程构建/构建计划.json`；人工确认后加 `--build --drafts-dir <剪映草稿目录> --draft-name <新工程名>` 才写工程。它复用 `select_inserts.py` 的全部门禁，用 `pyJianYingDraft` 把每条插入点写成 `VideoSegment(source_timerange, volume=0)` 并挂到独立「插入素材」轨；可选 `--main-video` 建底层视频轨、`--srt` 建最上层字幕轨。**布局（AUTO_INSERT_WINDOW_V1，v2.36 按类型分）**：`auto` 模式——**视频片段走 fullscreen 铺满**（画面整体切走、医生不在画面内，不存在盖脸），**图片/科普卡走 window 小窗**（抽插入点那一帧量脸框，把「顶标题带 / 字幕带 / 免责带 / 脸框」全当禁区，取剩余最大空位 contain 进去）；量不到脸框退回铺满并警告。优先级：单条 `layout` > `--insert-layout window|fullscreen` > 按类型默认。视频铺满时会提示「字幕叠在画面上，确认素材底部无关键信息」。`--no-auto-fit` 完全不算缩放。**`build_full_draft.py` 必须照着 `clip` 摆**，只认 `fit_scale` 会让小窗退化成整屏铺满。产出 `draft_content_明文备份.json`、`构建报告.json`、`剪映打开验证.md`。**同名工程一律拒绝覆盖**（红线：版本不覆盖），门禁不过或构建失败返回退出码 2。
- **完整十轨工程（v2.2 主力路径，不需要 `jy_tools.py`）**：
  ```bash
  python <SKILL_DIR>/scripts/build_full_draft.py --project <项目目录> --drafts-dir <剪映草稿目录>
  python <SKILL_DIR>/scripts/register_draft.py --project <项目目录> --drafts-dir <剪映草稿目录>
  ```
  `build_full_draft.py` 读任务单与 `输出/工程构建/构建计划.json`，一次写出：视频分镜 / 插入素材 / 原声 / BGM / **音效** / 顶标题 / 字幕 / 免责声明 / 贴纸 至多九条独立轨（有 BGM、贴纸、音效才出现对应轨；无动效配置时不建贴纸轨），并按契约补齐 `draft_meta_info.json`、`Timelines/project.json`、`Timelines/<id>/draft_content.json` 镜像、`draft_cover.jpg` 与辅助配置；门禁（字幕质检 pass / 插入点 ok / `KEYWORD_CUT_V1` / 构建计划 gate / 时间轴 / 封面政策 / 贴纸文件）任一不过退出码 2，同名工程一律拒绝覆盖。产物附 `输出/工程构建/完整工程构建报告.json`、`注册信息.json` 与 `draft_content_完整工程_明文备份.json`。
- **三层语料（v2.104，`CORPUS_V1`）**：关键词 / 关键句的判定来源分三层，**都不需要配 API**。L1 是脚本自己的 jieba TF-IDF + 词表；L2 是 `assets/词表/<科室>.txt`（出工程时把本片**字幕里真出现过**的术语回写，按科室分文件、每科上限 400 词，`--dept 科室名` 贯穿 `run_pipeline → build_subtitles → build_full_draft`，`batch_run` 可在任务单里按条写 `dept`）；L3 是**会话里的 AI 自己写**的 `<项目目录>/ai_notes.json`，形如 `{"v":1,"dept":"内分泌科","terms":["胰岛素抵抗","糖化血红蛋白"],"sentences":[8,10],"sentences_text":["根本不会把血管堵上","这是真的吗"],"why":{"8":"先给结论"}}`。`sentences` 是字幕条序号（1 起），`sentences_text` 是原话片段（脚本按包含关系自己找序号，匹配不到的写进报告）——**两条路都认，AI 不用数序号**。AI 指定的句子**分数不够也入选**，但仍受「每 30s 3–4 句」配额与 `min_gap` 约束，超出的进报告 `l3_skipped`；红色配额满了降级成黄色而不是丢弃。文件缺失 / JSON 坏了 / 句子找不到 → 自动退回 L1+L2，只留一句 note，**不阻断出片**。参数：`--dept`、`--ai-notes`（缺省自动找项目下的 `ai_notes.json`）、`--no-ai-notes`、`--no-learn`；报告字段 `subtitle_corpus` 记分层账（`l1_terms` / `l2_terms` / `l2_learned` / `l3_terms` / `l3_applied` / `l3_skipped` / `l3_error`）。
- **边界**：`build_insert_draft.py --build` 只负责把插入片段挂进工程，`build_full_draft.py` 不负责成片渲染、封面生成与导出。剪映 11.7 现存工程是加密 `draft_content.json`，脚本产出明文工程，**必须人工在剪映打开验证一次**（打开保存后剪映会自行加密）；`root_meta_info.json` 由 `register_draft.py` 注册。加密链实测结论见 `references/environment.md` §8：`videoeditor.dll` 的 `encryptFile/decryptFile` 在引擎未初始化时不可用，**禁止伪造加密**。
- 旧路径（仅供对照，新流程不用）：`plan.json` → `jy_tools.py build` → 注册 `root_meta_info.json`。**现行做法**是 `build_full_draft.py` 直接产出十轨工程 + `register_draft.py` 注册。
- 工程必须包含独立视频分镜轨、原声轨、BGM 轨、顶标题轨、字幕轨、免责声明轨（要动效/贴纸时再加贴纸轨）；顶标题 `transform_y=0.84`，正文胸口字幕 `-0.20`，免责声明 `≈-0.91`。双 id 分开维护：`draft_content.json["id"]` 是 timeline id，`draft_meta_info.json["draft_id"]` 是工程 id，**不要强行统一**（详见 `references/工程构建与动效贴纸.md` §1.3）。
- 成片另存并与工程分开；每次改版生成新版本文件，不覆盖旧版。
- **先交 1 条样板给用户验收，通过后才能批量处理其余视频**。

#### 步骤 6 · 回读与质检

- 回读核对：用 `build_full_draft.py` 自带的 `audit`（轨道数、字幕条数/字号/坐标/描边、镜像字节一致、贴纸段数与动画数）+ 人工在剪映打开一次，逐条核对：能否打开、时长、分镜数、轨道、文本条数、素材路径、坐标、必备文件（`draft_info.json` / `draft_content.json`、`draft_meta_info.json`、`draft_cover.jpg`）。需要读**别人给的加密工程**时用 `jy_draft_decrypt.py --project <工程> --out <明文>`。
- **判断当前是明文还是密文**：读 `draft_content.json` 首字符，`{` 即明文，否则是 base64 密文。密文状态下不要试图手改，用 `输出/工程构建/draft_content_完整工程_明文备份.json` 做结构核对。
- 运行 `<SKILL_DIR>/scripts/qc_delivery.py --project <项目目录> --drafts <剪映草稿目录>` 做交付验收，生成 `输出/验收报告.md`。**默认严格：存在 FAIL 返回退出码 `1`**，失败项必须修复或明确报告，不得略过；`--no-strict` 仅供排查。
- 用关键帧对照成片与工程画面（历史上曾因两套坐标换算不一致导致标题压到人物脸上）。

#### 步骤 7 · 交付

- 每条交付：独立工程目录 + 可预览 MP4 + 封面 + `plan.json` + 字幕文件 + 剪辑说明 + 验收报告。
- 输出汇总表：工程名、完整路径、时长、轨道结构、成片路径、封面路径、验收结果、剩余风险。
- 批量时一条一工程、保留旧版本；任何加密写入、注册或回读失败都停止并报告。

## 脚本一览

## 脚本（全部纯 Python 3 标准库；工程构建需 pyJianYingDraft）

| 脚本 | 用途 | 典型命令 |
|---|---|---|
| `<SKILL_DIR>/scripts/organize_media.py` | **阶段 A**：素材扫描 / 分类计划 / 授权整理 / 复核（v1.5） | `python <SKILL_DIR>/scripts/organize_media.py --root <素材根目录> --apply --mode copy --confirm` |
| `<SKILL_DIR>/scripts/match_assets.py` | **阶段 A**：按文案配图片 / 视频片段候选 + 剪辑清单 + 缺口（v1.5） | `python <SKILL_DIR>/scripts/match_assets.py --root <素材库> --script <文案.txt>` |
| `<SKILL_DIR>/scripts/extract_docx_scripts.py` | **编导 docx 文案库解析（v2.21）**：零依赖读 `.docx`（`zipfile` + 正则，2–9ms），边界探测（`定稿N` / `标题：` / `第N条` / `N、` / `【N】`），剥杂质（参考视频链接、发布文案话题、`第一张:` 分镜序号、拍摄说明、`医生：/ai配音：` 角色前缀），内嵌图片按条归档；**商单整条标 `类型=商单`** 并在报告单列；认不出边界**直接报错不硬切** | `python <SKILL_DIR>/scripts/extract_docx_scripts.py --docx 文案.docx --out 提取`；先看会切几条用 `--dry-run` |
| `<SKILL_DIR>/scripts/match_and_prepare.py` | **视频 ↔ 文案自动配对（v2.21）**：每条视频先 ASR → 用内容反查是哪条文案（文件名靠不住）→ **以文案文本为准**出字幕（ASR 只提供时间轴）→ 组成「一条一个目录、原片+文案+字幕」的可直接开剪结构。配对不靠打分赌：2-gram 只排候选，判定用 `char_match_rate`（配错掉到 0.3~0.6）；**商单不产出**只挑出来交人手剪；一条文案被两条视频占用会单列（重拍/多版本） | `python <SKILL_DIR>/scripts/match_and_prepare.py --videos 原片目录 --scripts 文案.docx --out 项目目录 --dry-run` |
| `<SKILL_DIR>/scripts/run_pipeline.py` | **一键流水线（v1.7 / v1.9 接样片库）**：素材索引 → 样片选样 → 风格提取 → ASR → 字幕 → 配片 → 关键词词边界门禁 → 写剪映草稿；默认 dry-run。**`--trim-mode` 默认 `draft`**（v2.99）：气口/重复不重编码，交给工程分段（`draft` 默认 / `auto` 压母片 / `preview` 只看 / `off` 不剪）；`--stop-after-plan` 时会把分段表写进任务单，`batch_run --stage build` 接着用 | `python <SKILL_DIR>/scripts/run_pipeline.py --main 原片.mp4 --images 图片 --videos 片段 --script 文案.txt --drafts-dir <草稿目录> --sample-lib <样片库根> --sample-doctor 姚家喜 --sample-type live --out 项目目录` |
| `<SKILL_DIR>/scripts/pick_sample.py` | **样片库选样（v1.9）**：按原片类型取该医生的口播/实拍样片 + 封面，含降级与 `--list` 核对 | `python <SKILL_DIR>/scripts/pick_sample.py --lib <样片库根> --doctor 姚家喜 --type live` |
| `<SKILL_DIR>/scripts/setup_asr.py` | **ASR 部署（v2.2）**：`--auto` 一条命令装依赖+下模型+冒烟验证；检测 / 自动实测选最快 pip 源 / 下模型 / 真实音频验证 / 团队共用说明 | `python <SKILL_DIR>/scripts/setup_asr.py --auto`（首次部署）；查状态 `--check` |
| `<SKILL_DIR>/install_asr.cmd` | 双击即装（GBK 编码，中文系统不乱码）；**只在自动装失败时兜底** | 双击运行 |
| `<SKILL_DIR>/scripts/find_online_assets.py` | **线上找 BGM / 音效 / 贴纸（v2.1）**：只出候选与许可分级，`--download --pick --license-ack` 才落盘 | `python <SKILL_DIR>/scripts/find_online_assets.py --kind sfx --q 点击 --out 项目/输出/线上素材` |
| `<SKILL_DIR>/scripts/provision_assets.py` | **⚠️ 会联网下载，夜间批量禁止调用**（每下载一次都要人确认，会卡死整批；缺素材登记 gap 第二天补）。**线上素材自动补采与复用（v2.2，`ONLINE_AUTOPROVISION_V1`）**：本地缺 BGM/音效/贴纸时按语义关键词联网找 → 下载落盘 → 写来源 sidecar → 更新本地索引；同需求下次零联网命中；关键词必须真命中分类才落盘（防「搜 whoosh 给 click」） | `python <SKILL_DIR>/scripts/provision_assets.py --kind sfx --q 转场 --want 2`；查缓存 `--list-cache` |
| `<SKILL_DIR>/scripts/init_project.py` | 搭建/校验五文件夹项目结构，生成任务单 | `python <SKILL_DIR>/scripts/init_project.py <项目目录> --doctor 姚家喜 --topic 前列腺增生` |
| `<SKILL_DIR>/scripts/zh.py` | **繁简归一（v2.25，`ZH_T2S_V1`）**：只准用简体。OpenCC 表（Apache-2.0，随包 117KB，零依赖），词组优先 + 单字兜底；`慰藉/乾隆` 这类两体都合法的字不动（照第一个值硬换比繁体更糟）。被提取器 / 字幕 / 任务单 / 交付质检共用 | `python <SKILL_DIR>/scripts/zh.py --text "醫師說"`；查文件 `--check 字幕.srt`；自检 `--selftest` |
| `<SKILL_DIR>/scripts/build_subtitles.py` | 逐字稿 → 断句字幕 + 强制对齐 + 质检（v1.1） | `python <SKILL_DIR>/scripts/build_subtitles.py --script 文案.txt --out 输出/字幕 --words asr-words.json --duration <最终成片时长> --protect <SKILL_DIR>/assets/保护词表-医疗示例.txt` |
| `<SKILL_DIR>/scripts/style_profile.py` | 从剪映明文草稿 JSON 提取风格参数卡 | `python <SKILL_DIR>/scripts/style_profile.py --draft draft_content.json --out 风格卡.json` |
| `<SKILL_DIR>/scripts/extract_style.py` | **参考复刻（v1.7 / v1.9 支持样片库目录）**：样片库 → 明文工程 → 成片 → 基线，产出统一风格卡 | `python <SKILL_DIR>/scripts/extract_style.py --sample-lib <样片库根> --sample-doctor 姚家喜 --sample-type oral --out 风格卡.json` |
| `<SKILL_DIR>/scripts/apply_trim.py` | **气口压缩 + 整句重复自动剪（v1.8）**：检测 → 预览 → 真剪 → 时间戳/逐字稿同步重排，产出 `cuts.json` 与 `时间映射.json`（`keep_segments` 带 `source_in/source_out/target_in/duration`）；默认只预览。**预览阶段就会写时间映射**，所以 `--trim-mode draft` 直接拿它去工程里分段，不需要 `--apply` 重编码 | `python <SKILL_DIR>/scripts/apply_trim.py --words asr-words.json --script 文案.txt --duration 42.6 --main 原片.mp4 --out 输出/气口与重复 --apply` |
| `<SKILL_DIR>/scripts/sync_draft_index.py` | **草稿登记进剪映索引（v2.167）**：剪映的草稿列表不是实时扫目录，而是读 `%LOCALAPPDATA%/JianyingPro/User Data/Projects/com.lveditor.draft/root_meta_info.json` 的 `all_draft_store`。写完草稿调它登记一条，**切回首页即可看到，不用退出剪映重进**。`build_full_draft` 保存后自动调用；写前备份、只按草稿名更新同名条目、失败不拦出片 | `python <SKILL_DIR>/scripts/sync_draft_index.py --draft "<草稿目录>" --duration-us 64066666` |
| `<SKILL_DIR>/scripts/trim_report.py` | **气口 / 重复检测（v1.7）**：只出报告与切断候选，`auto_cut=false`；要真剪用 `apply_trim.py` | `python <SKILL_DIR>/scripts/trim_report.py --words asr-words.json --duration 42.6 --out 输出/气口与重复` |
| `<SKILL_DIR>/scripts/qc_delivery.py` | 工程/成片/封面/字幕/命名/版本交付验收（默认严格退出） | `python <SKILL_DIR>/scripts/qc_delivery.py --project <项目目录> --drafts <剪映草稿目录>` |
| `<SKILL_DIR>/scripts/make_cover.py` | **封面（v2.16–v2.20）**：`analyze` 从该医生样片封面量风格卡（行数/字号/位置/对齐/描边/下划线/背景条，一位医生一次）、`contact` 抽 12 帧接触表、`build --style` 按卡把本片抽帧渲染成封面；配色走 `line_palette`（上行白/下行黄，只有末行黄；封面不做关键词高亮），`--line-colors` 换色、`--no-line-palette` 回原色、`--keep-keyword-highlight` 单独开关；样片只借版式不进成图，`--sample-cover` 与底图太像直接拒绝；**v2.20 自动避开人脸**（`--face-avoid auto/off/strict`、`--face-box` 手工框脸，零新增依赖） | `python <SKILL_DIR>/scripts/make_cover.py analyze --sample-cover 样片/巩树研/口播/封面.jpg --doctor 巩树研 --out 样片/巩树研/封面风格.json` |
| `<SKILL_DIR>/scripts/select_inserts.py` | 插入素材（含视频片段）候选、授权确认、硬约束质检；含 `KEYWORD_CUT_V1` 关键词词边界门禁（v2.0）；**v2.3 内容指纹去重（FINGERPRINT_V1）**：同一张图存多份副本只算一个、优先保留原件；全库只扫文件名 + 入选才 ffprobe | `python <SKILL_DIR>/scripts/select_inserts.py --project <项目目录> --scan --assets <素材库> --include 失眠` |
| `<SKILL_DIR>/scripts/rights_policy.py` | `RIGHTS_POLICY_V1` 授权策略：内部自有素材放行并留痕、线上素材仍拦、`rejected` 永不翻案（v2.2） | `python <SKILL_DIR>/scripts/rights_policy.py <素材路径>` |
| `<SKILL_DIR>/scripts/build_insert_draft.py` | 把插入点写成剪映草稿工程的 `VideoSegment`（v1.4 阶段 2） | `python <SKILL_DIR>/scripts/build_insert_draft.py --project <项目目录> --build --drafts-dir <剪映草稿目录> --draft-name <新工程名>` |
| `<SKILL_DIR>/scripts/make_trim_probe_draft.py` | **分段验证工程**（`MAKE_TRIM_PROBE_V1`）：造一个素材自带刻度的最小工程（色块 + 大字显示原片秒数 + 每段不同音调），放进剪映点开就能判断「段序对不对 / 切点准不准 / 原声跟没跟着切」。同时出 `probe_preview.mp4`（按 keep 拼好的预期效果），先看预览再对比剪映就能分清是工程错了还是剪映渲染差异。工程自包含（素材在 `probe_media/`），剪映里删掉即彻底清干净 | `python <SKILL_DIR>/scripts/make_trim_probe_draft.py --keep 0-3,6-9,12-15` |
| `<SKILL_DIR>/scripts/avoid_faces.py` | **贴纸避让人脸**（`AVOID_FACES_V1`）：按每个贴纸的出现时间抽 2–3 帧判人脸，把会压脸的贴纸平移/缩小，实在没位置才丢。有 opencv 时用 YuNet（`assets/models/face_detection_yunet_2023mar.onnx`，随包 232KB）；没 opencv 自动退回复用 `make_cover` 的纯 Pillow 肤色连通域（软避让：只挑最远位置、不丢贴纸）。构建器默认 `--avoid-faces auto` 已接上，一般不必单独跑；独立跑用来先看报告 | `python <SKILL_DIR>/scripts/avoid_faces.py --video 原片.mp4 --stickers 贴纸.json -o 贴纸_避让后.json --report 报告.txt` |

**关键词全片限次（v2.105）**：`subtitle_highlight.repeat_cap` 控制同一个词全片最多黄几次（不给就按片长自动：≤90s → 2、更长 → 3；写 `0` = 不限次），`repeat_gap` 控制两次至少隔几句（默认 2）。额度用完时同句还有别的候选就换词、不空着；整句异色的句子看不到词色，不占额度；`words` 里点名的词不受限。被限掉的词进报告 `subtitle_highlight_capped`。
| `<SKILL_DIR>/scripts/make_element_probe_draft.py` | **全要素验收工程**（`MAKE_ELEMENT_PROBE_V1`）：18s / 6 段 / 11 轨，一次验完 BGM、贴纸、转场、音效、滤镜、特效、文字动效。转场挂 5 个切点（闪白→叠化→向右→闪黑→叠化，**时长按各转场资源默认值**：闪白/叠化/闪黑 500ms、向右 1000ms）；贴纸 6 个剪映原生 `resource_id`；BGM 用 6s 素材 loop 铺 3 段（音量 12%，验证短素材循环与接缝微淡）；音效 6 条本地占位 + 构建后自动换成剪映云端 `sound`；滤镜青橙电影 22、特效五彩纸屑 6.0-8.5s。字幕 6 条：4 条白字+黄关键词，第 3 条整句黄、第 5 条整句红（验整句异色）。每段画面有巨大段号、`T=秒数`、0–18s 刻度尺，原声只在段首 1.2s 响一个音调（留白给 BGM 让耳）。附带 `验收清单.txt` 九项人读对照；自检不过会返回非 0 并指出缺哪一轨 | `python <SKILL_DIR>/scripts/make_element_probe_draft.py --name "_测试_全要素验收_可删"` |
| `<SKILL_DIR>/scripts/build_full_draft.py` | **完整十轨工程构建（v2.5）**：不依赖 `jy_tools.py`，出**滤镜**/顶标题/字幕/免责声明/贴纸/视频分镜/插入素材/原声/BGM/**转场音效** + 目录契约 + 明文备份；滤镜第一个建（UI 排最上）、素材落 `materials.effects`；本地缺 BGM 自动联网补采铺底、缺音效按插入切点前 0.1s 自动布点；轨道总数按实际建的轨动态核算。**`--trim-map <时间映射.json>`**（v2.97）：主视频与**原声**各按 keep 区间分段，`source` 指原片、`target` 相接 —— 气口在工程里剪，不重编码；给了它就忽略 `--split / --split-at / 转场` | `python <SKILL_DIR>/scripts/build_full_draft.py --project <项目目录> --drafts-dir <剪映草稿目录>` |
| `<SKILL_DIR>/scripts/detect_offscript.py` | **穿帮话检测（`OFFSCRIPT_DETECT_V1`）**：按停顿切语段、逐段到文案里查，找出「文案里没有的话」。**不做全局 difflib**（§8.1 实测会产上百假词、误删正文）。分三档：`auto`（≥8 字+文案查不到+前后有停顿，可直接剪）/ `confirm`（短句，列清单给人扫一眼）/ `keep`（引流话术，§8.1 明确保留）。`apply_trim.py` 已内置这一档，默认执行，`--no-offscript` 关闭 | `python <SKILL_DIR>/scripts/detect_offscript.py --words words.json --script 文案.txt --out 输出/气口与重复` |
| `<SKILL_DIR>/scripts/plan_stickers.py` | **贴纸（`--mode intent` 默认）**：按字幕逐句判意图再选贴纸，不是字面命中。意图表 `assets/贴纸意图表.json`（27 类 / 203 词 / 5.5KB），**判定在代码里查表、AI 不参与推演**。没命中就不放（宁缺毋滥），不凑数。新科室词用 `--intent-extra` 指向项目扩展表补词（**不进技能包**）；`--report-unmatched` 导出未命中句供 AI **只做归类**、结果回填扩展表。旧行为用 `--mode keyword`。 | `python <SKILL_DIR>/scripts/plan_stickers.py --subtitles <项目>/输出/字幕/字幕.json --native assets/贴纸库.json --emoji-dir <贴纸目录> --out 输出/贴纸配置.json` |
| `<SKILL_DIR>/scripts/plan_stickers.py` | **三源贴纸合并（`STICKER_MERGE_V1`）**：剪映原生 + OpenMoji + Windows emoji **混着用**。按文案语义（警示/重点/肯定/否定/身体/食物/时间/动作/医疗/序号）挑，剪映原生命中优先（可双击换），没有就用本地 emoji；两者在工程里自动分两条轨（`resource_id`→sticker 轨、`file`→贴纸PNG 轨）。`--emoji-ratio` 控制 emoji 占比，默认 0.4 | `python <SKILL_DIR>/scripts/plan_stickers.py --script 文案.txt --duration 60 --native assets/贴纸库.json --emoji-dir "D:/work/素材/贴纸_windows" --out 输出/贴纸配置.json` |
| `<SKILL_DIR>/scripts/make_emoji_stickers.py` | **Windows 自带 emoji → 贴纸 PNG（`WINDOWS_EMOJI_STICKER_V1`，离线零下载）**：用 Segoe UI Emoji 字体 `embedded_color=True` 渲染彩色 emoji（实测 231 色），内置医疗口播 66 个（警示/知识点/指向/肯定/身体/食物/时间/动作/医疗/强调）。**夜间批量不能联网时用它兜底**；排序仍是 剪映原生 → OpenMoji → 本套 | `python <SKILL_DIR>/scripts/make_emoji_stickers.py --out "D:/work/素材/贴纸_windows" --preset medical` |
| `<SKILL_DIR>/scripts/add_beauty.py` | **美颜 / 美型 / 美体（v2.23，`BEATY_V1`）**：给已构建的草稿写剪映「画面 → 美颜美体」滑杆。纯 JSON 改写 `materials.effects`（`type=figure`）+ 片段 `extra_material_refs`，每段各自一条素材、每段一条 `makeup-root`；官方 pyJianYingDraft 没有 FigureEffect，所以走与转场同一套明文档注入。`--reset` 清掉历史残留，`--dry-run` 只看结论 | `python <SKILL_DIR>/scripts/add_beauty.py --project <草稿目录> --preset natural`；`--skin whitening=35,smooth=20 --dry-run`；`--list` 查全部参数 |
| `<SKILL_DIR>/scripts/register_draft.py` | 注册/更新剪映首页索引（幂等），对齐三处 `draft_id`；不重复插条目 | `python <SKILL_DIR>/scripts/register_draft.py --project <项目目录> --drafts-dir <剪映草稿目录>` |
| `<SKILL_DIR>/scripts/check_audio_head.py` | **开头细声检测与局部静音（v2.0）**：双阈值判底噪/细声/正式口播，只静音起音前空白；可顺手 `-map 0:v -map 1:a -c:v copy` 换回音轨 | `python <SKILL_DIR>/scripts/check_audio_head.py --audio 原声.wav --duration 2.0` |
| `<SKILL_DIR>/scripts/fetch_stickers.py` | **贴纸素材入库（v2.0，离线兜底）**：在线下载 OpenMoji 透明 PNG + 程序化生成中文强调贴纸 + 写 `贴纸登记表.json`（含来源与许可）。**v2.4 起只作兜底**，首选剪映原生贴纸 | `python <SKILL_DIR>/scripts/fetch_stickers.py --out "D:/work/素材/贴纸"` |
| `--jianying-cache`（batch_run / run_pipeline） | 剪映缓存路径（贴纸 / 音效 / BGM 来源）。三种层级都认：`.../JianyingPro`、`.../JianyingPro/User Data`、`.../User Data/Cache`；显式给了就独占，不回落本机目录 | `--jianying-cache "C:/Users/你/AppData/Local/JianyingPro/User Data"` |
| `<SKILL_DIR>/scripts/sync_jianying_music.py` | **剪映音乐库（v2.12，`JIANYING_MUSIC_LIBRARY_V1`）**：读剪映缓存里的 `lv/v1/get_collection_songs` 响应，导出 `assets/剪映音乐库.json`（曲名/作者/时长/VIP/试听直链，实测 1216 首），`--search` 按词看命中、`--download` 把音频落地并转 mp3。**BGM 不存在只写 id 这条路**——草稿音频素材是 `extract_music` 只认 `path`，剪映自己从曲库加歌也是先下载再引用 | `python <SKILL_DIR>/scripts/sync_jianying_music.py --scan`；`--search 舒缓 --limit 10`；`--download <song_id>` |
| `<SKILL_DIR>/scripts/sync_jianying_stickers.py` | **剪映原生素材库（v2.6，`SYNC_JY_ASSETS_V3`；贴纸子集仍叫 `JIANYING_NATIVE_STICKER_V1`）**：只读剪映面板缓存，导出 `resource_id` 清单到 `assets/贴纸库.json`；`--suggest` 按文案语义挑、`--plan` 直接产出 stickers 配置。工程里只写 id，剪映打开时自己下载渲染，效果与素材库一致、可双击更换 | `python <SKILL_DIR>/scripts/sync_jianying_stickers.py --export`（贴纸库）；`--export --all --slim`（全量素材库 13000+ 条）；`--export --panel 滤镜`；`--pick 青橙 --panel 滤镜`；`--suggest "真正该少碰的是盐和油"`；`--plan 输出/字幕/字幕清单.json` |
| `<SKILL_DIR>/scripts/make_card_frame.py` | **插卡版式（`CARD_FRAME_V1`，对准样板的必备）**：把插入素材图裁成统一比例卡片画幅——样片实测为 **4:3、50% 画宽、顶边 59.1%**，全片插入图同一形状才不会忽大忽小。只缩不放，可指定裁切保留侧 | `python <SKILL_DIR>/scripts/make_card_frame.py --dir 素材图 --out-dir 输出/卡片 --aspect 4:3 --width 540 --anchor center` |
| `<SKILL_DIR>/scripts/list_jianying_effects.py` | **转场/滤镜/特效名字表**：导出 pyJianYingDraft 静态表里的可点名清单，任务单要写 `transition`/`filter` 名字时先查这张表，别凭记忆写错名 | `python <SKILL_DIR>/scripts/list_jianying_effects.py` |
| `<SKILL_DIR>/scripts/sync_bgm_library.py` | **本地 BGM 库导出**：把本地音乐文件夹扫成 `assets/音乐库.json`（名称/风格标签/时长/许可分级），供任务单按关键词点名；与剪映曲库（`sync_jianying_music.py`）互补 | `python <SKILL_DIR>/scripts/sync_bgm_library.py --dir "D:/work/素材/音乐"` |
| `<SKILL_DIR>/scripts/add_beauty.py` | **美颜/美型/美体（每条必加）**：给草稿主视频轨加剪映原生美颜滑杆，默认只加「视频分镜」轨、不碰插入素材。`--preset natural/light/strong`，或 `--skin whitening=30,smooth=20` 细调。`batch_run` 建完工程自动调（`--beauty` 控制，默认 natural） | `python <SKILL_DIR>/scripts/add_beauty.py --project <工程目录> --preset natural` |
| `<SKILL_DIR>/scripts/flow.py` | **执行顺序（`FLOW_V1`）**：固定八步 `S0 环境 → S1 项目就位 → S2 字幕 → S3 配片 → S4 看图 → S5 封面 → S6 构建 → S7 验收`，判据**从产物推断**（文件不在就是没做，不靠 AI 自述）。`--status` 人读、`--json` 给 AI、`--check S4` 查能否跳进去。S6 要求工程轨道 ≥6，三轨工程会被直接拦住 | `python <SKILL_DIR>/scripts/flow.py --project <项目> --status` |
| `<SKILL_DIR>/scripts/doctor.py` | **环境自检（`DOCTOR_V1`）**：查 Python 版本 / jieba / Pillow / pyJianYingDraft / faster-whisper / ffmpeg / ffprobe / 剪映草稿目录 / 关键脚本，输出缺项与**可直接执行的安装命令**。`--install` 按腾讯云→阿里云→默认源回退自动装 Python 包。ffmpeg 扫描 `FFMPEG_PATH`、包内 `bin/`、`D://work//tools//ffmpeg` 等常见位置，避免"有却报缺" | `python <SKILL_DIR>/scripts/doctor.py`；`--json` 给 AI 读；`--install` 自动补包 |
| `<SKILL_DIR>/scripts/selftest.py` | 回归自测 **191 项**（含草稿索引同步），任意工作目录可跑（25–27 关键词切点门禁；28–30 参考复刻 / 气口检测 / 一键流水线；31–33 自动剪与剪后重排；34–36 样片库选样 / 降级 / 流水线贯通；37 字幕偏移时插入点仍锚定 ASR；38 开头细声定位与静音生效；39 十轨构建器门禁与缺任务单报错；**40 线上素材许可分级与默认放行留痕；41 ASR 配置读取与镜像选源；42 授权策略四边界；43 线上补采索引命中/死文件剔除/离线不装死；44 音效契约与轨道数动态；45 素材重复防线；46 剪映贴纸库：两种面板格式都读 / 只认 type=2 / 导出与语义匹配；47 十轨契约：滤镜在最前且素材进 effects / 转场音效最后 / 强度 0-100；48 通用素材库：三级识别 / 下划线参数 / 合集封面不导出；49 换台电脑：无缓存读随包清单 / 滤镜不误判贴纸 / 只挑免费；50 转场契约：挂后一段 / 前后段相接 / 键集与剪映样本一致；51 任务单转场：默认关 / 字幕句末自动切 / 最小段长与上限；52 BGM 库：许可分级 / 只挑可商用 / 无命中不瞎选；53 BGM 铺轨：短素材不越界 / 循环相接 / 接缝微淡；54 剪映曲库：清单结构 / 关键词与运算 / 未下载不瞎选 / 平台授权可追溯；55 字幕样式：描边 0.092 + 阴影对齐爆款 / 弹跳只给指定句；56 BGM 来源顺序：默认剪映优先 / 三档回落 / 离线摘掉线上；57 贴纸特效护栏：特效默认关 / 贴纸去重叠 / plan 认真实字幕清单；58 字幕断句不切词；59 关键词变黄 + 封面必本片抽帧；60 字幕短碎片吸附 / 序数标点修复 / 数字量词不拆；61 封面风格卡：两位医生两种版式，各量各的；62 封面一行内白+黄分段 / 白字压浅色靠描边兜底；63 封面配色按样片定单双色（无样片才白黄）、颜色吸附标准色、老卡自动推断、封面无关键词高亮；64 封面字不许压脸：整组避让 / 分散两组不误报 / 挪不开不硬挪 / strict 拒绝出图 / 横条跟随；65 商单整条排除：两种标记都认 / 标题清干净 / 不进自动配对池 / 正文提「推广」不误判；66 序号两种来源：Word 自动编号按文档顺序补 1、2、3（数字不进文本）/ 手写照抄不重排 / 重号跳号报警 / 文件名不带前导零；**67 阶段门禁 preflight：缺产物即拦 / 商单签字漏签签错都拦 / 旧格式清单不当成无商单；68 美颜：每段独立素材不共用 / 强度归一 / 幂等只改强度 / 越界未知键报错；69 插入素材摆位：window 的 clip 压过 fit_scale / 半截 clip 退回铺满；70 走位扫描：说词段与横穿分开 / 刀口落空镜 / 坐姿判无走位；71 滤镜轨默认不建：写 filter{} 不算开；72 机位体检：推拉判 moving 不硬剪；73 空镜基准不被「差异最大帧」顶掉；74 走位保护：剪点落空镜内部 / 无图谱行为不变；75 走位门禁：不在空镜就拦 / 无图谱不打扰；76 繁简归一：文案字幕任务单只出简体；77 ASR 提速：模型按线程复用 / 缓存命中不重算；78 无人值守：客观判据自动签商单 + 裁决留痕可撤销；79 y 参数：transform_y 生效 / 旧字段有提示；80 无人值守字幕同音放行；81 配片相关性科室分类+主题段+零分不硬塞；82 看图自动换：只读/缺key拒/换候选/留痕不假标；83 验收工程模式：不烧录不因缺成片MP4判FAIL；84 批量编排：状态过滤/断点续跑/失败原因可读；85 AI看图裁决：指名换/跨池/丢弃/防重复；86 环境自检 doctor；87 看图证据门禁；88 批量跨条去重；89 批量草稿命名；90 插入布局按类型分；91 执行顺序 flow；92 三源贴纸合并**） | `python <SKILL_DIR>/scripts/selftest.py` |

除 `selftest.py` 打印人读汇总外，所有脚本均以 JSON 输出结果，便于智能体直接读取；`--help` 查看完整参数。阶段 A 两个脚本与字幕/选点/验收/自测/风格/气口/开头音频脚本仍是纯标准库、任何机器可跑；**一键流水线读成片风格与自动剪需 ffmpeg/ffprobe，ASR 需 faster-whisper，`build_insert_draft.py --build` 与 `build_full_draft.py` 需 `pyJianYingDraft`**，缺依赖会明确报错而不猜数值。**读加密草稿用自带的 `jy_draft_decrypt.py`**——它已经封装好 `videoeditor.dll` 的 C++ 导出（`EncryptUtils::decrypt` 的 MSVC 修饰名 + MSVC std::string 布局），不需要自己写 ctypes；`extract_style.py --sample <工程目录>` 会自动调它解密。本机没有可用的剪映 dll 时如实报错，不会静默降级。**每次升级技能包先跑 `selftest.py`，191 项全绿再分发。**


## 美颜 / 美体参数（v2.23，`BEATY_V1`）

加美颜 = 给主轨「视频分镜」的每个片段写一组「画面 → 美颜美体」滑杆。**不传就不加**：脸不黑的医生不要动画面。

| 预设 | 写进去的参数 | 什么时候用 |
|---|---|---|
| `light` | 美白 15 / 磨皮 12 | 只是略暗 |
| `natural` | 美白 30 / 匀肤 18 / 磨皮 20 / 祛黑眼圈 12 | 默认，出镜正常但脸偏暗 |
| `strong` | 美白 45 / 匀肤 25 / 磨皮 28 / 祛黑眼圈 20 | 逆光、背光明显 |

单个滑杆直接写：`--skin whitening=35,smooth=20,even=18`
美型：`--beauty-shape slim=15,small_face=10`；美体：`--beauty-body slim_body=10`

可用参数（`--list` 查全量）：

- **skin（美颜）**：`even` 匀肤 / `plump` 丰盈 / `smooth` 磨皮 / `dewrinkle` 祛法令纹 / `bright_eye` 亮眼 / `dark_circle` 祛黑眼圈 / `whitening` 美白 / `white_teeth` 白牙
- **shape（美型）**：`small_face` 小脸 / `slim` 瘦脸 / `v_shape` V脸 / `jaw` 下颌骨 / `cheekbone` 颧骨 / `shorten` 短脸 / `contour_smooth` 流畅脸 / `lower` 下庭 / `middle` 中庭 / `upper` 上庭 / `hairline` 发际线
- **body（美体）**：`small_head` 小头 / `swan_neck` 天鹅颈 / `slim_arm` 瘦手臂 / `straight_shoulder` 直角肩 / `slim_body` 瘦身 / `slim_waist` 瘦腰 / `long_leg` 长腿 / `slim_hip` 美胯 / `smooth` 磨皮 / `whitening` 美白

`skin.smooth` 与 `body.smooth`、`skin.whitening` 与 `body.whitening` 是**两套不同素材**，别混用。

三条边界：

1. **每段各自一条素材**。剪映的 material 是「使用实例」不是「资源」：7 段就是 7 套，共用一条时只有第一段生效（自测 68 专门盯这条）。
2. **首次打开要联网**。草稿只写 `resource_id`，素材由剪映自己下载；断网机器上加不进去。
3. **美颜救脸，不救曝光**。整片都暗是曝光问题，该调滤镜或亮度；美颜只提亮人脸。
4. **只加主轨**。插入素材轨（B-roll、产品图、截图）不加：那里没脸，误检反而坏事。

为什么不是调库：官方 `pyJianYingDraft` 没有 `FigureEffect`（美颜素材类），只有 capcut-mate 的 fork 有。素材 id 与字段取自那个开源项目（Apache-2.0），写入方式沿用本项目转场同一套「构建完改明文档」。
| `<SKILL_DIR>/scripts/jy_draft_decrypt.py` | **解密剪映加密草稿**（只读）：复用剪映自带 `videoeditor.dll` 的 `EncryptUtils::decrypt` 导出，不硬猜算法、不改原工程。社区方案验证到剪映 10.3.0–10.6.5（另一分支到 11.1.0）；**11.8 实测调用返回空**，那时装个旧版剪映用 `--install-dir` 指过去即可。 | `python <SKILL_DIR>/scripts/jy_draft_decrypt.py --check`（查兼容性）/ `--project <草稿目录> --out ./明文` |
| `<SKILL_DIR>/scripts/jy_draft_slim.py` | 裁剪剪映版本目录，只留解密需要的文件：按 PE 导入表递归求闭包，2.3G → **380M（76 个文件）**，实测解密正常。分发 dll 给同事前用这个瘦身。 | `python <SKILL_DIR>/scripts/jy_draft_slim.py --src <Apps/版本目录> --out ./剪映解密dll` |
| `<SKILL_DIR>/scripts/check_asset_density.py` | **素材密度体检**（`ASSET_DENSITY_V1`）：每分钟 6–8 图 + 4–6 视频（= 每 30 秒 3–4 图 + 2–3 视频），口径唯一来源 `assets/asset-density.json`，不够就算清缺口并判 FAIL；`batch_run` 开跑前读同一份配置硬拦。`batch_run` 开跑前自动调，`--allow-thin-assets` 放行 | `python <SKILL_DIR>/scripts/check_asset_density.py --images <图> --videos <视频> --root <批次>` |
| `<SKILL_DIR>/scripts/audit_path_portability.py` | **交付前路径可移植性审计**（`PATH_PORTABILITY_V1`）：抓出「本机能用、同事必丢」的路径——音效/BGM/贴纸写成 `D://work//...` 这类本机绝对路径一律 FAIL。`build_full_draft` 构建后自动跑，结果写 `工程构建/路径可移植性审计.json` | `python <SKILL_DIR>/scripts/audit_path_portability.py --draft <工程>` |
| `<SKILL_DIR>/scripts/scan_presets.py` | **预设目录扫描**（`PRESET_SCAN_V1`）：把同事自己的三类预设扫成一份清单——`素材/<主题>/` 素材包、`样式/*.json` 剪映样式参数、`工程/<名称>/` 样板工程。样式会带出 `editable` 参数供 AI 按内容调值；工程明文才列轨道，加密只标存在。环境变量 `JY_PRESET_DIR` 指一次即可 | `python <SKILL_DIR>/scripts/scan_presets.py --root "D:/我的预设"` |
| `<SKILL_DIR>/scripts/find_online_assets.py --kind image` | **线上图搜配图（三源）**：按文案关键词依次搜 **Bing → 360 → 百度**（配置里 `priority` 10/20/30）。Bing 解析 `murl` 原图 + `purl` 来源页；360 给原图 `img` + 来源页 `link`（质量最好，Bing 挂了优先它）；百度只能取 `thumbURL` 转码图（原图地址是加密串还原不了，追溯靠标题 + 搜索页）。无扩展名地址按文件头判真实格式，避免存成 .bin 剪映读不出。`--download --pick all` 一次全下（无人值守不用人工挑），单张失败不影响整体，写 `partial` 并计数。每张写同名 `.license.json` 记关键词、原图地址、来源页 | `python <SKILL_DIR>/scripts/find_online_assets.py --kind image --q "血管堵塞" --download --pick all --lib-dir <批次素材库>` |
| `<SKILL_DIR>/scripts/title_color.py` | **标题配色自适应**（`TITLE_COLOR_V1`）：抽标题所在那一帧，取标题带区域的平均色与 WCAG 相对亮度，对 8 个候选字色算对比度后选最优；**亮背景只许深字、中暗背景只许亮字**（以亮度 0.5 为界），并给出同样过线的备选色。构建时在「任务单 / 样片都没指定颜色」时自动调用 | `python <SKILL_DIR>/scripts/title_color.py --video <成片> --at 2.5`；`--json` 给 AI 读 |
| `<SKILL_DIR>/scripts/diagnose_drag.py` | **片段拖不动：查结构 + 算余量 + 就地修**（`DIAGNOSE_DRAG_V2`）。先报草稿结构（片段缺哪些字段、materials 缺哪些类目），再逐段打材质时长 / 源区间 / 目标时长 / 速度 / 前余量 / 后余量 / 判定。`--fix` 只补字段与类目、**不动时间轴**，写前自动备份。2026-11-23 同事报「只有插入素材轨拖不动」的根因就是结构残缺（片段 14 字段 / materials 8 类目，补到 26 / 46 立刻能拖） | `python <SKILL_DIR>/scripts/diagnose_drag.py --draft <工程>`；`--fix` 就地修；`--json` 给 AI 读；`--probe` 用 ffprobe 实测素材真实时长 |
| `<SKILL_DIR>/scripts/harvest_jianying_sfx.py` | **从本机草稿收集用过的剪映音效**（`JY_SFX_HARVEST_V1`）：扫全部草稿 → 解密 → 取 `type=sound` 的 `(resource_id, name, md5)`，写 `assets/剪映音效库.json`。带 resource_id 的音效可在工程里引用，剪映按 id 云端下载，换机器不丢 | `python <SKILL_DIR>/scripts/harvest_jianying_sfx.py` |
| `<SKILL_DIR>/scripts/fflocate.py` | **ffmpeg / ffprobe 定位 + 能力探测**（`FFLOCATE_V1`）：环境变量 → 技能包 `bin/` → 常见安装目录（`D:/work/tools/ffmpeg` 等）→ PATH → **剪映自带**（`%LOCALAPPDATA%\JianyingPro\Apps\<版本>\`，放最后，因为它是精简版）。`probe()` 实测这套 ffmpeg 有没有 `libx264`、哪些 h264 编码器**真能用**（列表里有 ≠ 能用，`h264_qsv` 在无核显机器上初始化失败），结果缓存到 `assets/_local/ffmpeg_caps.json`；`h264_args()` 按探测结果给参数（无 libx264 时自动换 `h264_mf` + `-b:v`） | `python <SKILL_DIR>/scripts/fflocate.py`（含能力摘要） |
| `<SKILL_DIR>/scripts/pathportable.py` | **换机/换盘符解析**（`PORTABLE_PATHS_V1`）：枚举本机真实盘符 × 统一相对结构，解析草稿根/剪映缓存/**剪映安装目录**/ffmpeg 候选/素材/样片/ASR 模型；写盘前用 `writable_dir()`，盘不存在就退 `assets/_local/`。所有默认值都不写盘符 | `python <SKILL_DIR>/scripts/pathportable.py`（人读）或 `--json` |
| `<SKILL_DIR>/scripts/envprep.py` | **开跑前环境预检 + 自动修复**（`ENV_PREP_V1`）：查剪映缓存/草稿/ffmpeg/ASR 权重/Python 包/素材路径，缺什么**直接装**（pip 三源回退、权重走 hf-mirror、**没 pip 先 ensurepip、目录不可写自动转 `--user`**）。**ffmpeg 三级兜底、通常零下载**：已有 → 引用剪映自带 → 都没有才下到 `assets/_local/bin`。`batch_run` / `run_pipeline` 启动时自动调用；**不产出报告**，只打几行进度 | `python <SKILL_DIR>/scripts/envprep.py --no-fix` |
| `<SKILL_DIR>/scripts/make_release.py` | **打分发 zip**（`MAKE_RELEASE_V1`）：白名单式排除`assets/_local`（本机缓存）、`assets/_backup`、`assets/词表`（各人自攒，发出去互相覆盖）、**`assets/api-config.json`（含本机 key）**；保留 `assets/models` 的人脸模型。打完自检关键文件与泄漏 | `python <SKILL_DIR>/scripts/make_release.py`（产物在 `dist/`）|
| `<SKILL_DIR>/scripts/corpus.py` | **三层语料**（`CORPUS_V1`）：L2 科室词表查看/手工加词、L3 `ai_notes.json` 校验。科室词表在 `assets/词表/<科室>.txt`，一行一个词，出工程时自动累积（只影响关键词染色，不影响断句） | `python <SKILL_DIR>/scripts/corpus.py --dept 内分泌科` / `--check "<工程目录>"` |
