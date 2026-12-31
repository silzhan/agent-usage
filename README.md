# agent-usage — AI CLI Token 用量看板

多 AI 编程助手（Qoder CLI 国际/国内、Qoder 桌面端、Claude Code、CodeBuddy、WorkBuddy、Cline CLI/插件、Reasonix、Codex、ZCode、AtomCode、DSH、Kiro CLI、Devin CLI、Antigravity CLI）的本地 token 用量统计与可视化。
OpenCode 仍在采集，但按需在看板上隐藏（见下方 `HIDDEN_SOURCE_KEYS`）。

Qoder CLI 较新的转录（2026-11 起）会写入真实 `usage`（`input_tokens` 已含缓存），本工具按 `message.id` 去重后直接采用；
老转录的 usage 全为 0，则退回扫描会话转录里的字符量来**估算** token 消耗。覆盖两个 CLI 目录：

- 国际版：`~\.qoder\projects`（qoder.sh）
- 国内版：`~\.qoder-cn\projects`（qoder.com.cn）

## 使用

双击 `start.bat`，或：

```
python server.py [端口]     # 默认 8765
```

打开 http://127.0.0.1:8765/ 。全量扫描约 65 秒（969 个转录文件，2026-12-08 实测），之后缓存 1 分钟；
增量扫描约 1 秒。页面右上角"重新扫描"可强制刷新。
数据停在区间外的来源（如 Qoder 桌面端）不会显示成一根 0，卡片副标题会写明「记录在所选区间外，最新 YYYY-MM-DD」。

也可以单独跑命令行版：

```
powershell -NoProfile -ExecutionPolicy Bypass -File collect.ps1
```

输出 JSON（总量 + 按天分布）。

## 估算口径

- **有真实 usage 就用真值**：一次响应会被拆成多条 assistant 行（thinking / text / tool_use，共用 `message.id`），
  先按 `message.id` 去重再计一次请求；`input_tokens` 已包含 `cache_read_input_tokens`，不再重复相加
  （2026-11-02 与本机 CPA 网关面板逐项核对一致）。usage 全为 0 的老转录才走下面的估算。
- **老转录按消息估算，系数由真实数据拟合**（2026-12-08，`$StateVersion` 11）。拟合集是本机 44,247 条带真实 usage 的消息
  （6.48B 输入 token），每条消息只估一次（不是每行一次）：
  - 输入 token = `28K + 0.1194 × min(前文字符, 115 万)`（`$EstB` / `$EstA` / `$EstC`）。前文字符 = 该消息首行到达时，
    转录里此前所有 **长度 ≥30 的行**的总长度（`if ($line.Length -lt 30) { continue }`：短于 30 字符的不是消息内容）。
    28K 是系统提示 + 工具定义的固定开销；0.1194 远低于字符均值 0.32，是因为行里有大量 JSON 外壳（id / 时间戳 / cwd）；
    超过 115 万字符后真实上下文被压缩，输入基本不再增长。
  - 输出 token = `0.489×text + 0.245×thinking + 0.447×tool_use 入参` 字符（`$OutText` / `$OutThink` / `$OutTool`）。
  - 验证：按文件一半训练、一半测试，测试集总量误差 0.1%；按时间切分（9-15..10-31 训练、11 月起测试）高估 6%。
    单条消息的误差仍有约 30%（输入）/ 37%（输出），所以日、模型这类小切片会有抖动，总量与趋势可信。
  - 旧口径（每行一次、0.32 token/字符、62.5 万字符封顶）在同一批数据上是真实输入的 **2.73 倍**：
    一次响应被拆成 2.2~2.6 行共用 `message.id`，每行各估一遍；输出又只数 `text`，比真实值低约 16 倍。
    改后 Qoder 国际版输入 14.09B → 6.61B、国内版 7.38B → 5.09B，请求数 91,433 → 49,032 / 46,530 → 33,893（现在是消息数）。
  - 局限：拟合集全是 2026-09-15 之后的转录，之前的老转录假设窗口与压缩行为相同；老转录里的模型别名
    （`efficient` / `dfmodel` 等）没有单独拟合，内置与 BYOK 分开拟合的参数差别小于 10%，所以合用一组。
  - 重新拟合：新转录越积越多，系数可以隔一段时间复核（把 `$EstA/$EstB/$EstC` 与 `$Out*` 对着新的真实消息再回归一次）。
- 日期按 UTC 日切分（北京时间会晚 8 小时跨天）
- 结果为估算：量级与分布可信，精确值以 Qoder 服务端为准

## 按模型统计

工具栏的 **按来源 / 按模型** 切换复用同一套卡片、堆叠图、图例和明细表，只是把聚合轴从"来源"换成"模型"：
把各来源每天的 `byModel` 跨来源合并成一个虚拟 root（同名模型在 Qoder / Claude Code / cc-switch 里出现几次都归一条）。

- **模型名归一化**（`collect.ps1` 的 `NormModel`、`collect-ccswitch.py` / `collect-sqlite.py` / `collect-atomcode.py` / `collect-dsh.py` / `collect-kiro.py` / `collect-devin.py` / `collect-antigravity.py` / `collect-codebuddy-traces.py` 的 `norm_model`、`index.html` 的 `normModel` 十份实现必须逐字一致；2026-10-13 用 47 条向量做四路交叉校验，逐份两两相等、零差异）：
  转小写 → 取最后一个 `/` 之后的部分（`anthropic/claude-3-5-sonnet-20241022` → `claude-3-5-sonnet`）
  → 去尾部日期 `-([a-z]{1,4})?-[0-9]{4,8}`（`gpt-4o-20250801` → `gpt-4o`、`deepseek-v4-flash-0731` → `deepseek-v4-flash`）
  → 去尾部分隔符；空值和 Claude 的 `<synthetic>` 都落到 `unknown`。
  不做别名合并（`k3` 与 `kimi-k3` 各自成条），因为猜错别名会把两个真实模型并成一条假数据。
  —— 各份实现只在"去前缀/去日期"这一步保持一致；**别名→产品名不在这里做**，见下一节。
- **不再合并「其他」**（2026-10-18 起）：所有模型逐一列出，按输入 token 降序。前 8 个用固定的 8 色调色板，
  第 9 个起用金色角旋转生成的深色系（亮度压到 45%，即使色相碰到调色板近似色也能区分）；`unknown` 固定灰色。
  排序带模型名 tie-break，保证图例、图表、表格里的顺序一致。
- **成本只来自 cc-switch**：其它来源没有可靠单价，一律不估价。所以 `真实值` ≠ 一定有 `$`——本地转录有真实 token 但无金额，
  只有 cc-switch 覆盖的模型才带 `total_cost_usd`。cc-switch 的聚合止于清理前最后一天，若日期区间没覆盖到它，模型视图不会出现任何 `$`。
- 采集状态文件当前是 `version 11`，版本变更后首次运行会全量重扫一次（2026-12-08 实测约 65 秒 / 969 个文件），之后是约 1 秒的增量扫描。

### Qoder 模型别名 → 产品名

转录里的 `"model"` **多数记的是选择器别名、不是模型名**（2026-10-13 本机 intl+cn 全量：92,670 次请求、14 个键）。
需要映射还原的 10 个：`efficient` 38,277、`qmodel_preview` 4,873、`lite` 3,884、`qmodel_latest` 3,505、
`qfmodel` 2,982、`gfmodel` 2,227、`gm51model` 1,030、`dmodel` 416、`dfmodel` 116、`auto` 2。
不需要映射的 4 个本来就是归一化后的型号名：`deepseek-v4.1-flash` 34,911、`deepseek-v4-flash` 360、
`glm-5.3-flash` 40、`unknown` 47——BYOK / 直连模型记的就是真名。
真名也不在 `~\.qoder\.models\<uid>\catalog-v6` 里（那份是加密的：base64 解出 67,445 字节，无 gzip/zlib 头）。

可用的明文来源是 **`~\.qoder{,-cn}\.auth\dynamic-texts.json`**——模型选择器的界面文案，
路径 `locales.<en|zh-CN>["modelSelector.item.<别名>"]`。`server.py` 读它并随 payload 返回 `modelNames`，
`index.html` 在渲染时映射，**不进缓存、不改 `$StateVersion`、不需要重扫**。

- 两份 bundle 的 namespace 不同（`qoder-ide` 1.0.322 / `qoder-cli` 1.0.9），取并集 32 条；冲突按文件 mtime 新的赢
  （`mmodel`：MiniMax-M3 vs MiniMax-M2.7）。优先用 `en`，`zh-CN` 只在档位上不同（经济/轻量/极致）。
- **按产品名分桶会合并同一模型**：cc-switch 记 `glm-5.3-flash`、Qoder 转录记 `gfmodel`，映射后是同一个模型，
  合成一行（实测 424,374,880 = 297,353,704 + 127,021,176）。全量数据里共 4 组会合并：
  `glm-5.3-flash`、`glm-5.2`、`deepseek-v4-pro`、`deepseek-flash`。图例和卡片用浅色标出贡献了哪些别名。
- **手动补充映射**（`server.py` 的 `MODEL_ALIAS_FIXUPS`，2026-10-18 起）：AtomCode 把 GLM-5.3-Flash 记成
  `glm5.3-flash`（glm 后少一个连字符），映射到同一产品名后与 cc-switch / ZCode / Qoder 的记录合并成一行。
  再遇到同类跨来源拼写差异，往这个 dict 加一条即可——同样是展示层生效、无需重扫。
- ⚠️ **档位不是模型**：`efficient` / `lite` / `ultimate` / `auto` / `performance` / `fast` 是"经济/轻量/极致/自动"档位，
  服务端每次可能路由到不同底座，`efficient` / `lite` / `ultimate` 永远只能是档位名。
- **`auto` 在 Qoder CLI 1.1.84 起可以还原**：这类转录的 assistant 行仍写 `"model":"auto"`，但每轮人类提示上带
  `businessModelKey`（自动路由选中的 qfmodel / dfmodel 等）。`collect.ps1` 现在按该字段归属，所以 2026-11-06/07 的
  658 条 auto 请求分别落到 Qwen3.8-Flash（398 条）和 DeepSeek-Flash（260 条）；只有更早真正选 "Auto" 档位的 5 条
  （2026-07，1,856 输入 token）仍显示为 Auto。`auto` → `Auto` 的展示映射保留，用于这 5 条。
- ⚠️ 这是**产品对外名称**，不等于 provider 上游型号；`modelSelector.item.<别名>.description` 里偶尔带日期，比标题更准
  （`dmodel` → 描述写 DeepSeek-V4-Pro-0813，`qmodel_38max` → Qwen3.8-Max-0902）。

## 文件

| 文件 | 说明 |
|---|---|
| `collect.ps1` | 扫描转录文件（Qoder 国际/国内 + Claude Code 本地 + CodeBuddy / WorkBuddy / Cline / Reasonix），输出 JSON |
| `collect-ccswitch.py` | 读取 cc-switch SQLite 数据库的日聚合用量（真实 token + 美元成本） |
| `collect-sqlite.py` | 读取 SQLite 直存的来源（ZCode `~\.zcode\cli\db\db.sqlite`、Qoder 桌面端 `%APPDATA%\Qoder\...\local.db`），全部以 `mode=ro` 打开 |
| `collect-atomcode.py` | 读取 AtomCode 会话元数据（`~\.atomcode\sessions\*\*.meta` 的 turn_stats 真实 token；按轮次落日期，见下方数据源说明） |
| `collect-dsh.py` | 读取 DSH 会话事件日志（`~\.dsh\sessions\*\*\session*.jsonl.zstd`；内嵌 Node 脚本解 zstd，**需要 `node` 在 PATH 上**） |
| `collect-kiro.py` | 读取 kiro-cli 新格式会话（`~\.kiro\sessions\<hash>\cli_*_*\messages.jsonl`）与旧版状态（`~\.kiro\sessions\cli\*.json`）；本地无真实 token，按上下文百分比与字符数估算 |
| `collect-devin.py` | 读取 Devin CLI 的 `%APPDATA%\devin\cli\sessions.db`（`message_nodes` 的真实 per-request usage；`mode=ro` 打开） |
| `collect-antigravity.py` | 读取 Antigravity CLI 的会话库（`~\.gemini\antigravity-cli\conversations\*.db` 的真实 per-request usage，`mode=ro` 打开） |
| `collect-codebuddy-traces.py` | 读取 CodeBuddy traces（`~\.codebuddy\traces` 下 jsonl）generation span 的 chat.completion 真实 usage，按 completion id 去重并剔除辅助调用（标题/输入建议/摘要）；持久化到 `codebuddy-traces-state.json`，源 trace 被清理后仍保留 |
| `server.py` | 本地 Web 服务（仅 Python 标准库），合并上述七个采集源、去重，并按 `HIDDEN_SOURCE_KEYS` 隐藏已关闭的来源 |
| `index.html` | 看板页面（原生 SVG 图表，无 CDN 依赖） |
| `start.bat` | 双击启动：先开浏览器再拉起 `server.py`（浏览器地址写死 8765，传别的端口需自己改 URL） |
| `cache.json` | 最近一次扫描结果缓存（自动生成） |
| `files-state.json` | 增量扫描状态（自动生成，`version` 变更时整体作废重扫） |
| `codebuddy-traces-state.json` | CodeBuddy traces 的已见 completion 持久化存储（自动生成，已 gitignore；不随源 trace 删除而丢历史） |

## 数据源说明

- **Qoder CLI**（`.qoder` / `.qoder-cn`）：优先用转录里的真实 usage（按 `message.id` 去重，`input_tokens` 已含缓存）；
  老记录 usage 为 0 时按消息估算（见上方「估算口径」，系数由真实消息拟合）
- **Claude Code 本地转录**（`.claude`）：真实 usage token；但 Claude Code 默认自动清理 30 天前的会话，历史会丢
- **CodeBuddy 本地转录 + traces 历史补回**（`.codebuddy`）：转录为真实 usage（`providerData.usage.inputTokens/outputTokens`，毫秒时间戳，`inputTokens` 已含缓存）。
  **丢史根因与补回口径**（2026-12-31 本机核查）：旧版本 CodeBuddy 在会话启动时会自动清理 mtime 超过 `cleanupPeriodDays`（默认 30 天）的会话 `.jsonl`（本机 12-28 删 16 个、12-31 22:16 删 1 个；22:18 更新后的新版自动清理已改为 `retainSessionHistory: true` 不删 jsonl，但仍清理 traces，手动 `codebuddy cleanup` 仍会删 jsonl），而 `collect.ps1` 在文件消失后也会移除其缓存统计，导致 CodeBuddy 历史看板回退。
  现由 `collect-codebuddy-traces.py` 从 `~/.codebuddy/traces` 的 generation span `toolOutput`（部分大响应外置为 `__WBTPREF1__` 引用时回退用 span 顶层 `inputTokens/outputTokens`）提取真实 usage，按 completion id 全局去重并剔除 `prompt_suggestion` / `conversation_topic` / `summary` 三类辅助调用（与 jsonl 主对话口径一致），按 `created` 秒级时间戳切 UTC 日；结果写入 `codebuddy-traces-state.json` 永久保留。`server.py` 按天去重合并进同一个 `codebuddy` 标签页：**只补会话 `.jsonl` 完全没有的日期**（与 cc-switch 对 Claude 的按天去重同理），重叠日期仍只取会话转录，不双算。注意 `~/.codebuddy/traces` 之外已丢失且无 trace 留存的更早记录本地无法补回，精确总量以官方服务端为准。
- **WorkBuddy 本地转录**（`.workbuddy`）：与 CodeBuddy 同一套记录结构，走 `collect.ps1` 里同一个分支。
  ⚠️ 记录里的 `"credit":0.31` 是**额度单位、不是美元**（本机 132 条合计 403.46），本工具不解析它，所以 WorkBuddy 不显示 `$`
- **ZCode**（`~\.zcode\cli\db\db.sqlite` 的 `model_usage` 表）：真实 token，按 `started_at` 毫秒时间戳切 UTC 日。
  只取 `model_usage`，**排除 `selection_side_chat`（划词侧边对话）**——那是临时问答、不是会话主线用量。
  同一份数据在 `~\.zcode\cli\projects` 的 JSONL 里也有，但那份是残缺的，所以以 SQLite 为准
- **Qoder 桌面端**（`%APPDATA%\Qoder\SharedClientCache\cache\db\local.db` 的 `chat_message` 表）：
  取 `role='assistant'` 行的 `token_info` JSON（`prompt_tokens` / `completion_tokens`），模型名在 `model_info`。
  注意这台机器上这份数据**停在 2026-06-03**，默认 30 天窗口内看不到，把日期范围放宽才有数字
- **cc-switch 汇总**（`.cc-switch/cc-switch.db`）：cc-switch 在清理前预聚合的真实日用量，含 USD 成本，覆盖 Claude / Codex / OpenCode——Claude Code 丢失的历史靠它补回；与本地转录重叠日期由 server.py 自动去重
- **AtomCode**（`~\.atomcode\sessions\<proj>\<sid>.meta`）：真实 token。每轮的 `turn_stats[].model_usage[]` 带
  `{model_id, tokens:{input, output, cached_input}}`；`input` 与 `cached_input` 互不重叠（本机逐轮验证 `used_tokens == input + cached_input`），
  所以输入侧 = `input + cached_input`（与 cc-switch 同一计费口径，不要相加出双份缓存）。`.meta` 没有逐轮时间戳，日期按三级回退解析：
  同目录 `<sid>.jsonl` 的同 turn_id 记录（`ts`/`iso`，UTC）→ `datalog\*\` 文件名里的本地墙钟时间（转 UTC）→ 会话 `updated_at`。
  用 datalog 文件名时要求该会话 `tN` 编号恰好覆盖 `1..turn_count`——重试轮次会漂移编号（实测 5 个定位文件对 4 轮），
  集合不吻合就整体退回天粒度，宁可粗日期也不给错日。只有 jsonl 的旧会话用 `usage:{prompt, completion, cached}`，
  `prompt` 已含 cached，绝不叠加。
  **正在进行的会话**（新版写 `.events`、会话结束才写 `.meta`）直接从事件日志采：`kind:"usage"` 事件带精确毫秒时间戳，
  模型按 `(turn, round)` 配对 `request_header` 事件；`.meta` 一出现就接管、跳过 events，不会双重计数。
- **DSH**（`~\.dsh\sessions\<project>\<session>\session.v4.jsonl.zstd`）：真实 token。追加式事件日志按多帧 zstd 存储，
  Python 标准库解不了，`collect-dsh.py` 内嵌一段 Node 脚本按帧魔数逐帧解压（**依赖 `node` 在 PATH 上**；同时装了 node 与
  Python 的环境里失败信息会出现在 `collectorErrors` 里）。用量在 `assistant/message` 事件的 `data.usage = {inputTokens, outputTokens, cacheReadTokens}`；
  `inputTokens` 不含缓存命中（已逐条核对 7 轮会话），输入侧 = `inputTokens + cacheReadTokens`。事件时间 epoch 毫秒 UTC；
  模型取该步之前最近的 `request/context`（或 `request/header`）事件，中途换模型的会话按步归属。失败的 `assistant/attempt` 全零、跳过。
  旧版 `session.jsonl.zstd` 仅在会话没有 `.v4` 文件时才读，不会重复计数。
- **Kiro CLI**（新格式 `~\.kiro\sessions\<hash>\cli_<id>_<suffix>\messages.jsonl`，旧格式 `~\.kiro\sessions\cli\<id>.json`）：**只能估算**，看板标「估算」。
  本地所有格式都没有真实 token：旧状态里 `input_token_count` / `output_token_count` 在本机全部会话里恒为 0（2026-12 逐个核对），
  新格式只有 `session_metadata.contextUsage.usagePercentage`；`metering_usage[]` 的 credit 是计费单位不是 token，不能可靠换算。估算口径：
  输入侧 = 上下文占窗口百分比 / 100 × `context_window_tokens`。新格式每个请求结束都写一条 `contextUsage.usagePercentage`
  （服务端算的上下文占比），按请求逐个累加，模型取该请求的 `reasoningModelId`（去掉 `qdev::` 前缀，如 auto / kimi-k3）；
  旧格式每轮只有结束百分比，输入 = 每轮请求数 × (上一轮结束上下文 + 本轮结束上下文) / 2（首轮按本轮结束值，缺失沿用最近值），
  模型取 `rts_model_state.model_info`（只保最新值，中途换模型的旧会话整段归到最后模型）。新格式文件开头会回放历史（没有
  `turn_start` / `reasoningModelId`），只统计首个 `turn_start` 之后；同一会话被新格式覆盖的旧轮次（结束时间不早于首个
  `turn_start`）跳过，不会重复计数。输出侧 = 助手正文 + tool_call 参数 + thinking 文本字符 × 0.32（旧格式取 `<id>.jsonl` 的
  `AssistantMessage`；thinking 里的 `signature` / 加密 `redactedContent` 不计，未落盘的思考内容看不到，输出是下限）。请求数是真实值；
  新格式按每个请求的时间戳切 UTC 日，旧格式按轮 `end_timestamp` 切 UTC 日；新格式的窗口取 `session.json` 的
  `skillCatalogueContextWindow.tokens`（本机 claude-sonnet-5.6 / claude-opus-5.5 为 1M，并按模型名记住、供缺这个字段的会话复用），
  旧格式取 `rts_model_state.model_info.context_window_tokens`；两者都没有才回退 `DEFAULT_WINDOW`（200K）。
- **Devin CLI**（`%APPDATA%\devin\cli\sessions.db`）：真实 token。每条 assistant 消息在 `message_nodes.chat_message` 的
  `metadata.metrics` 里带 `{input_tokens, output_tokens, cache_read_tokens, context_input_tokens}` 和 `generation_model`。
  `input_tokens` 不含缓存，`input_tokens + cache_read_tokens == context_input_tokens`，与同目录 ATIF 转录的 `prompt_tokens`
  逐条相等（2026-12 核对），所以输入侧 = 两者相加，绝不把缓存再叠到转录的 prompt 上。`message_nodes` 是分支/子代理森林，
  同一条消息会按节点重复存多份，按 `(session_id, message_id)` 去重后各副本的 metrics 完全一致；日期按 `created_at` 切 UTC 日，
  `hidden=1` 的会话（CLI 里已删除的历史）跳过。ATIF 转录（`transcripts\<id>.json`）只覆盖主链最后一段，不作数据源。
- **Antigravity CLI**（`~\.gemini\antigravity-cli\conversations\*.db`）：真实 token。`steps.metadata` 是 protobuf，带时间戳和每次请求的 usage
  （input / output / cache read，output 已含思考），输入侧 = `input + cache read`，按 response id 去重，日期切 UTC 日；模型名取自 `gen_metadata`。
  不读桌面版 IDE 的 `~\.gemini\antigravity\*.pb`。
- **按需隐藏**：`server.py` 顶部的 `HIDDEN_SOURCE_KEYS = {"ccs-opencode"}` 把 OpenCode 标签页从 payload 里
  过滤掉（数据仍在采集，只是不显示，按模型视图也不会汇总它们）。想恢复某个标签页，删掉对应 key 即可。
- **Trae 系（Trae / Trae CN / TRAE SOLO CN）：不支持**（2026-10-13 实测，三类存储全扫过）。
  - **会话与用量都在 SQLCipher 加密库**：`%APPDATA%\TRAE SOLO CN\ModularData\ai-agent\database.db`（61 MB，2026-10-10 还在写）、
    `ModularData\ckg_server\env_codekg.db`、`uno_packages.db`、`Local Storage\config.db`
    —— 文件头都不是 `SQLite format 3`，明文打不开。当前在用的是 **TRAE SOLO CN**（近 90 天 4466 个文件有写入），
    `Trae CN` 停在 2026-05-15，国际版 `Trae` 的主库停在 2026-04-27。
  - **明文 Electron 存储里一条消息都没有**：`Local Storage`（3.6 MB）、`Session Storage`（47 KB）、`IndexedDB`（6 个文件 2979 字节）
    按 `"role":"assistant|user|system|tool"` 扫，命中 **0**；220 个 leveldb 文件按 `prompt_tokens` / `inputTokens` 等键名扫，命中也是 **0**。
    所以**连字符估算都做不了**——没有可读的对话文本可估。
  - 唯一带 role 的明文对话在**国际版老 Trae** 的 `User\workspaceStorage\*\state.vscdb`（`memento/icube-ai-agent-storage*`、
    `icube-ai-ng-chat-storage*`，含模型名与毫秒时间戳），共 230 条消息，但日期全在 **2025-02-25 .. 2025-08-08**，
    且带数字后缀的 key 是同一份数据的迁移副本（求和会翻倍）。加进来看板 = 一根 14 个月前的柱子，默认 30 天窗口里永远是空的。
  - 日志侧只剩 `%APPDATA%\Trae CN\logs\*\Modular\ai-agent_*_stdout.log` 里的 `TimingCost` 事件（有模型名、无 token），
    全机器只留着 **2026-03-27 的 3 条**。
  - 结论：看板里没有 Trae 标签页，是数据不可读，不是漏配。
- **Cline CLI**（`.cline/data/sessions/*.messages.json`）：每条消息带 `metrics.{inputTokens, outputTokens, cacheReadTokens}` + 毫秒时间戳；另外 `.cline/data/db/sessions.db` 的 `metadata_json` 存每会话聚合 usage（可交叉验证）
- **Cline VSCode 插件**（`%APPDATA%\Code\User\globalStorage\saoudrizwan.claude-dev\tasks`）：每任务的 `api_conversation_history.json`，assistant 条目带 `metrics.tokens`（prompt/completion/cached）——注意这份数据是旧的（3-4 月），默认 30 天窗口内看不到
- **Reasonix**（`%APPDATA%\reasonix\stats`）：逐请求 stats（prompt/completion/cache_hit/cache_miss，带时区 ISO 时间戳）

### 采集器报错不再静默

`collect-ccswitch.py` / `collect-sqlite.py` / `collect-atomcode.py` / `collect-dsh.py` / `collect-kiro.py` / `collect-devin.py` / `collect-antigravity.py` 抛异常时，`server.py` 以前只 `print` 到控制台并塞回空 `roots[]`，
表现就是**标签页莫名少几个**（真实事故：SQL 里选了不存在的 `request_model` 列，Codex/Gemini/OpenCode 三个标签页长期消失）。
现在错误会随 `/api/usage` 的 `collectorErrors` 返回，并显示在看板右上角状态里。

## 历史问题

### CodeBuddy 曾少算约 21 倍（2026-10-13 已修复）

旧判据要求行内含 `"role":"assistant"`，但 CodeBuddy 把工具调用轮次写成 `"type":"function_call"`、
**没有 role 字段**，而这类记录恰好是大头。2026-10-13 对 `~/.codebuddy/projects`（6 个 jsonl、6.2 MB）逐行实测：

| | 请求 | 输入 token | 输出 token |
|---|---|---|---|
| 修复前 | 24 | 2.83M | 26.5K |
| 真实 | **430** | **59.19M** | **283K** |

现行口径（`collect.ps1`，随 `$StateVersion` 7 全量重扫）：

```powershell
# 判据只看 usage 键在不在，不要用 role
$cbIn  = [regex]::Match($line, '"inputTokens":(\d+)')
$cbOut = [regex]::Match($line, '"outputTokens":(\d+)')
# 模型名锚定，绕开 } 跨界：providerData 里 model 紧跟 requestModelId
if ($line -match '"model":"([^"]+)","requestModelId"') { $rawM = $matches[1] }
# 日期仍是 "timestamp":(\d{13}) 毫秒 -> UTC 日
```

实测依据（430/430 命中，看板合计与逐行累加分毫不差）：

- token 取 `providerData.usage` 的**驼峰**键；同一行里 `message.usage.input_tokens`（蛇形）和
  `providerData.rawUsage.prompt_tokens`（provider 原生）是同一数值的三份冗余（430/430 相等），**只能取一份，不要相加**。
- `inputTokens` **已包含缓存命中**（`inputTokensDetails[].cached_tokens` 恒 ≤ `inputTokens`，本批 58.80M / 59.19M 命中），
  所以不像 Claude 分支那样需要再叠加 `cache_read` / `cache_creation`。
- 每行恰好一条 usage；430 条按顶层 `id` 全唯一，按 `providerData.conversationRequestId + messageId` 也全唯一。
  这两个 id 字段在 **`providerData` 里、不在顶层**，`(sessionId, conversationRequestId, messageId)` 顶层取法会全部取到 `null`。
- 430 条只落在 `function_call`(406) 和 `message`(24) 两类行上；`function_call_result` / `reasoning` / `summary` 不带 usage 键，天然被跳过。
- 每条 usage 记录 `providerData.usage.requests` 恒为 1，逐条累加不会重复计数。
- ⚠️ **别写成 `$line -match 'A' -and $line -match 'B'` 再取 `$matches[1]/$matches[2]`**：第二个 `-match` 会覆盖 `$matches`，
  于是 `outputTokens` 灌进输入侧、`$matches[2]` 不存在使输出恒为 0。用 `[regex]::Match` 各取各的。


