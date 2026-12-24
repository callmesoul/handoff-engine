# Handoff Studio（后端专用）

> 仅安装在后端执行机。前端部署负责发单、通知和验收，不安装本插件。

在原 `handoffctl panel` 之外并行运行的一套后端执行面板：**执行器换成了 DSH 自己**——用一个
在面板里选定的模型跑任务实现，而不是拉起 `codex` / `zcode` 子进程。

原面板一行没改。后端执行机上的两套面板读同一个交接仓，可以同时开着。

## 它做了什么

```text
浏览器里的 DSH 面板（React）
        │  /handoff-studio/panel/*        同源，无 CORS
        ▼
dsh-handoff-studio 插件（DSH 宿主进程）
        │  按需拉起 / 代理
        ▼
Python studio 引擎（127.0.0.1:8791）
        │  复用 handoff 的 worker 管线：认领 → worktree → gate → 提交 → PR
        ▼
   实现执行器 = DSH Agent
        │  POST /handoff-studio/agent/run（Bearer 令牌）
        ▲
插件用面板选的 provider / model / effort 开一个 Agent，跑完把结构化结果交回
```

关键点：**执行器换了，交付流程没换。** 认领、隔离 worktree、路径 gate、提交、推送、
PR、验收依旧是 `handoff` 原来那条链路，所以 studio 跑出来的任务和原面板跑出来的
完成了同一套检查。

## 模型怎么选

面板顶部的选择器列出 DSH 当前**路由得到**的全部模型（`sessionController.modelCatalog()`），
不是写死的清单。选中的模型和思考程度记在 `.handoff-run/panel-state.json` 的 `studio` 键里，
重启面板后仍然生效；下一个任务开始执行时使用。

每个模型支持的思考程度不同:选模型后,档位下拉会跟着换成该模型声明的那组,选了不支持的
档位会被明确拒绝(不会静默夹到别的值)。模型**一个档位都没声明**表示它不接受思考档位:
这时档位一律不下发(界面也不给选),派单前引擎与插件各校验一次——不这么做的后果是宿主
provider 适配器整轮拒绝(`UNSUPPORTED_REASONING_EFFORT`),任务第一条 turn 就判死。

## 额度用完自动换模型（后备模型链）

全自动配置里有一列「后备模型（额度用完接着跑）」，可以按优先级排若干个候选。任务执行时
按「主模型 → 候选 1 → 候选 2 …」依次尝试，直到有一个跑通。

**只在换模型有意义时才换**——判定依据是宿主回传的结构化失败码
（`turn/end.reason.error.code`，取值来自 `@deepseek-ai/dsh-llm` 的 `LLM_FAILURE_CODES`），
不是猜文案：

| 会换下一个 | 不会换 |
| --- | --- |
| 额度用尽（`QUOTA` / `ACCOUNT_QUOTA`）、被限流（`RATE_LIMIT`） | 内容被拒（`CONTENT_REFUSED`）、请求非法（`INVALID_REQUEST`） |
| 鉴权/凭据问题（`AUTH` / `ACCOUNT_TOKEN_INVALID` / `INVALID_CREDENTIAL` …） | 任务被取消、执行超时 |
| 模型不可用（`UNKNOWN_MODEL` / `MODEL_UNSUPPORTED` / `NO_ADAPTER` …） | agent 自己报告 blocked（那是有效结果） |
| 服务端故障 / 超时 / 断流（`SERVER` / `TIMEOUT` / `TRANSPORT` / `STREAM_CLOSED`） | 结果不符合 schema |

拿不到稳定码时退回看 HTTP 状态（401/402/403/429）和少数措辞（quota / rate limit / 额度 …），
两者都没有就不换——宁可一次明确失败，也不要把「任务本身有问题」拖成好几次重跑。

换模型时**接续同一个 DSH 会话**：宿主侧用 `model.select` 把原会话切到候选模型，再在原
会话里继续这一轮 prompt，上下文和历史都留着，不会另开一条新会话。整条链的日志落成同一
attempt 的日志文件，人点「执行日志」看到的是这一轮从头到尾发生了什么。全部候选都失败时，
失败原因会逐个列出（`候选模型全部不可用：…`）。

每个任务的新会话名字固定为「任务号后 8 位 + `-attempt-` + 第几次 attempt」（如
`4XPRD8NX-attempt-1`），宿主侧通过 `session/title` 钉住，侧边栏与工作台会话列表都对得上。

链存在 `.handoff-run/studio-state.json` 的 `auto.fallback_models` 里。保存时做三件事：
落到目录里的模型才留（不在目录的会标记出来但保留配置，让人自己决定删不删）、只给 model
时按目录补齐 provider、档位按该模型自己声明的集合校验(不支持的清空用默认;
一个档位都没声明的模型直接不带档位——见上一节)。

## 并行执行：隔离 worktree 下多单同时跑

「自动配置」里的**并行任务数**（`auto.max_parallel`，1..8）决定同时跑几个任务。
它**只在隔离 worktree 模式下生效**：

| 隔离模式 | 并行数 | 为什么 |
| --- | --- | --- |
| 隔离 worktree（`work_dir` 为空） | 1..8，按配置 | 每个任务一份目录 + 一条分支，互不相干 |
| 指定目录（`work_dir` 有值） | 恒为 1 | 所有任务写**同一个**目录：后交付的 `git add -A` 会把对方的改动一起提交，路径 gate 也就查不出谁改了什么 |

把并行数写进指定目录模式时，引擎**不报错，而是夹回 1** 并在 `/api/state` 的
`concurrency.note` 里说明原因——面板顶栏就显示这一句，人一眼看出「配了 3 为什么还在单跑」。

### 并行需要额外保证的三件事

单并发时被掩盖的竞争，在并行下全都会浮出来。这三处都补了：

1. **共享 repo cache 必须串行。** 每个 attempt 都在同一个 cache clone 上
   `worktree add`，两者都写 `$GIT_DIR` 下的 `worktrees/`、refs 与 `index.lock`。
   `workspace.py` 现在按 cache 路径加一把可重入锁，并在撞上 git 的瞬时锁冲突
   （`index.lock exists` / `cannot lock ref`）时退避重试，重试完仍失败才报错。
2. **验收必须排队，不能跳过。** 单个验收锁被别的单占着时，旧行为是「跳过自动验收」
   ——并行下那等于让这一单永远停在 `deployed`。现在改成等锁（最长 30 分钟），
   前一单的部署对齐结束后立刻接手。
3. **provider 不能串台。** `run_task` 与 `_build_runner` 之间用实例属性传 provider
   时，两个任务会互相覆盖，第二个模型就被派到错的 provider（`UNKNOWN_MODEL`）。
   改成线程局部。

### 面板怎么看

- 顶栏在真的配了多单时多一段「并行 2/3」；单并发下不出现，界面与以前一致。
- 并发时多出一条「并行执行中」列表，每单带自己的「停」按钮——停止会带上
  `task_id`，只停那一单，不会顺手打断同批的别人。

### 左侧工作区只有一个

DSH 的工作区成员校验要求**会话头 cwd 等于工作区路径**（`dsh-workspace` 的
`attachSession`）。按「每个任务一个隔离 worktree」去建工作区，就等于**每跑一单，
侧边栏多一个文件夹**——本机 `workspace.json` 里已经积了一长串
`.handoff-run\worktrees\ho-…\attempt-1`。

现在两件事分开了：

| | 取值 | 作用 |
| --- | --- | --- |
| 会话头 cwd | 仓库根（`…/.handoff-run/worktrees/<task>/attempt-<n>` 往上反推） | 只决定**归哪个工作区** |
| 当前工作目录 | 本轮的 worktree | agent 真正读写文件的地方 |

当前目录靠 DSH 自己的 `workingDirectory.set()` 挪（与官方
`dsh-experimental-worktree` 同一套机制：会 header 保持源仓库，检出目录写进
`working-directory/change`），必须在派 prompt **之前**做完，否则第一轮就在错的目录里跑。

两条保守边界：

- 反推不出 `<root>/.handoff-run/worktrees/…` 这种布局时（目录模式），这一轮目录
  自己就是工作区——不猜路径。
- 宿主没装 `workingDirectory` 服务时**不**挂公共根：那样子会话头是唯一的目录来源，
  挂共享根等于让 agent 在仓库根上改文件。宁可回到「一单一工作区」，也不能改错地方。

想固定成别的目录就配 `workspaceRoot`（见「配置」一节）。

## 任务 ID 搜索与「打开会话」

工具栏的状态筛选旁边有一个搜索框：输入任务 ID（片段也行）或标题里的字，
列表立刻过滤并回到第一页。搜索词原样透传给引擎 `GET /api/tasks?q=…`——过滤
规则复用原面板 `list_tasks` 的全文匹配（`search_terms` / `task_matches`），
studio 这层不另造一套。`q=` 空值与缺席等价，都不过滤；分页元数据（total /
pages）跟随过滤结果。`query` 与 `q` 两个参数名引擎都认。

任务详情抽屉里有两个「打开会话」入口：操作区的 **「↗ 打开会话」** 按钮和
「基本信息 → 会话」一栏的就地按钮。两者做同一件事：把 DSH 主区域切到这个
任务**最新一轮**的 DSH 会话（相当于在侧边栏点了那条会话）。

任务列表里「执行器」前一列是 **「任务 ID / 会话」**：任务 id（完整显示不截断，
点它仍打开详情抽屉）和行内的 **「打开会话」** 按钮。任务 id 从标题下方
挪到了这里——标题列只留标题与失败原因。行内按钮是**点击时才查**这个任务的
会话（列表 brief 里没有会话 id；表格每 3 秒随轮询重渲染，按需查询是唯一不
刷爆引擎的办法），解析出最新的 `session-…` 再走同一条跳转链路；这个任务还没
跑过时明确提示，而不是静默失败。

会话 id 的取法刻意绕开了两个坑：

1. **`run-…` 不是会话 id。** 任务事件 `codex.completed` 里记的 `run_id` 是本轮
   run 的句柄（见「会话索引」一节），拿去打开只会「会话不存在」。客户端
   （`latestDshSession`）只认 `session-…` 形状：优先取
   `/api/tasks/:id/sessions` 列表里第一条会话记录，列表还没有时退回
   `result.executor_session_id`（完成的那轮才有）。
2. **被打断的那轮也要找得到。** 引擎把任务历史与会话索引两份来源合并返回
   （`sessions()`），所以被宿主打断、没写 result 的那一轮同样能打开。

跳转前顺手调一次 `uiWorkspace.unarchiveSession`：宿主对没被归档的 id 是
**无写入的空操作**（dsh-workspace 明文承诺），被手动归档过的会话则被放回
列表——主区域跳转不依赖它成功。`uiWorkspace` 是 DSH 界面自带的服务，这里用
`ctx.get` 软依赖取（不写进插件的 inject）：服务缺席的部署上只是按钮禁用并
说明原因，而不是整个工作台等不到服务、永远加载不出来。

## 直接进入验收（强制）

任务详情抽屉的「操作」区里除了原有的「验收（deliver）」，还有一个醒目的
「直接进入验收」按钮。两者区别：

| | 验收（deliver） | 直接进入验收 |
| --- | --- | --- |
| 状态门槛 | 仅 merged / deployed / verifying 可点 | 忽略当前状态，随时可点 |
| 底层流程 | `cmd_deliver` | 先把任务归一到 merged，再走**同一个** `cmd_deliver` |
| 部署对齐 / 检查 | 完整执行 | 完整执行，不跳过 |
| 终态 cancelled | 不可用 | 明确拒绝 |

强制只跳过「到达可验收状态」这段门槛，不跳过部署对齐和验收检查——检查结论
仍由真实结果决定。归一通过 `store.update` 原地改状态并记录事件，不伪造合并
或部署证据。仍受验收锁约束：已有验收在进行时不能重复启动。

## 上传代码后自动合并分支

交付链路是「提交 → 推送分支 → 建 PR → 合并 → 等部署 → 验收」。自动合并这一环
（`auto_merge`，默认开）有两处以前会把人坑住：

**坑 1：仓库不支持 auto-merge 时直接失败。** `gh pr merge --auto` 只在仓库打开了
auto-merge、且有必需检查时可用；没打开的仓库会报
`Auto-merge is not allowed for this repository`。那不代表 PR 合不了，只代表这条路
不适用。现在 `GitHubHost.enable_auto_merge` 在 `--auto` 被拒时**退回立即 squash
合并**——把关没有放松，`merge_gate.evaluate` 已经确认平台报告 MERGEABLE、必需 CI
全绿、没有命中高风险路径，那三条才是真正的准入条件。

**坑 2：合并失败把已交付的任务判死。** 代码推上去了、PR 也建好了，只是合并这一步
出错（权限不足、网络抖动、平台拒绝），任务却被写成 `failed`——人看到的状态是
「这单没交上去」，于是重跑一遍，白烧一轮额度。现在这种失败**不改变任务状态**：
留在 `awaiting_merge`，原因写进日志，人点「恢复推进」即可。判定依据是「交付是否
已经落地」（`_delivery_is_done`：状态在 delivered/awaiting_merge/merged 且任务单里
有 head_sha / merge_sha / pr_number），不是猜错误类型。

合并成功之后照旧等部署对齐再验收，这两步没有变化。

### 冲突修复与串行合并

PR 明确报告有冲突时，交付服务先核对任务、PR 源分支及目标分支的提交，
再在临时副本中合入目标分支。Studio 将当前任务、契约和改过同一冲突文件的
历史任务交给不带工具的模型处理；模型只能返回冲突文件的新内容，不能操作 Git。
系统检查路径、安全规则和远端状态后才推送修复。无法确认或处理失败时保留 PR，
不覆盖他人改动。本次按要求暂不运行冲突修复的本地测试；原有 PR 合并 gate 和
平台分支保护仍然生效，不能把未运行测试说成通过。

同一交接仓根目录的多个 worker 共用跨进程合并锁：冲突修复、推送和 PR 合并
一次只处理一单。若平台合并仍在排队或结果不明，会保留记录并暂停其他 PR，
直到平台确认完成或关闭。这个锁不覆盖其他机器、其他交接仓或人工直接在平台上
发起的合并；多机器共同合并时需要另外的分布式锁或平台合并队列。

## 与原面板的区别

| | 原面板 `handoffctl panel` | Handoff Studio |
| --- | --- | --- |
| 执行器 | `codex` / `zcode` 子进程 | **DSH Agent**（另有 codex/zcode 可选） |
| 模型来源 | `config/*.yaml` + `~/.codex/config.toml` | DSH 宿主实时模型目录 |
| 界面 | 面板自己发的 HTML，DSH 里用 iframe 框 | DSH 原生 React 面板 |
| 端口 | 8790 | 8791 |
| 任务仓 | 同一个 | 同一个 |

两者共用 `config/panel.yaml`，但 studio **不读** 其中的 `default_executor`：那个字段
属于原面板的语义，studio 的默认执行器恒为 `dsh`。

## 路由

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/handoff-studio/health` | 免令牌；`{ ok, name, version, path, panel }` |
| GET | `/handoff-studio/models` | 需要令牌；宿主实时模型目录 |
| GET | `/handoff-studio/presets` | 需要令牌；可用 agent preset 与当前配置值（诊断用） |
| POST | `/handoff-studio/agent/run` | 需要令牌；`{ cwd, prompt, provider?, model?, effort?, resumeSessionId? }` → `202 { runId, sessionId }` |
| GET | `/handoff-studio/agent/run/:id?after=N` | 需要令牌；`{ phase, logs[], cursor, text, error, failure }`；`failure` 是本轮的模型级失败（`{code, message, status}`，无则 `null`） |
| POST | `/handoff-studio/agent/run/:id/cancel` | 需要令牌；尽力取消当前这一轮 |
| POST | `/handoff-studio/recover` | 需要令牌；`{ sessionId }` 或 `{ all: true }`，把已被归档的任务会话放回列表（见「任务会话不会从侧边栏消失」） |
| ANY | `/handoff-studio/panel/*` | 代理到 studio 引擎（`127.0.0.1:8791`），浏览器同源访问 |

引擎（`127.0.0.1:8791`）自己的路由与原面板同名同形，另外多了几条：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/tasks` | 与原面板同名同形的分页列表，多了 `q=`（任务 ID / 标题 / 任务单全文搜索，见「任务 ID 搜索与「打开会话」」）；`q` 与 `query` 两个参数名都认 |
| GET | `/api/tasks/:id/notify-status` | 该任务完成通知的送达情况（无记录回 `reason: "no_event"`，不是 404） |
| POST | `/api/notify/flush` | 立刻把 outbox 里到期的通知发一轮（面板顶栏「通知」按钮） |
| GET | `/api/state` | 含 `notify_pump`：投递线程是否在跑、pending / stale 条数、最近错误、水位；含 `concurrency`：要求/实际并行数与原因，以及 `runs`（全部在跑的单，`active` 只是最近一单） |
| POST | `/api/studio/select` | 选 provider / model / effort；显式给了不支持的档位会 **拒绝**，不静默改值 |
| POST | `/api/runs/cancel` | 可选 `{ task_id }`：给了就只停那一单（并行时面板这么用），不给仍是「停最近一单」 |

同一时刻只跑一个 Agent：handoff 的 worker 本来就是单并发，第二个请求回 `409`。

（隔离 worktree 模式下可以并行，见「并行执行」一节；插件侧的硬上限由
`maxConcurrentRuns` 控制。）

## AI 生成业务证据（含问答采集）

任务要求业务证据（`require_business_evidence`）时，抽屉里有 **「AI 生成证据」**。
它分两条路，**别用错**：

| 按钮 | 用在什么时候 | 做什么 |
| --- | --- | --- |
| **需要什么数据？** | 观测数据还没到手 | 模型只出问题清单（最多 5 条，每条带「为什么需要」和「怎么取」），**不写证据** |
| **生成草稿** | 数据齐了 | 按收集到的内容写证据正文 |

为什么必须分两步：数据不在手上就让模型写，只会得到一份「未取得」的报告，
被验收判 `awaiting_business_evidence`，白跑一轮。

问答是**累积**的：填完点「继续问」，已答的不会再问一遍（问答记录会作为
`known` 回灌）。

相关路由：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/studio/evidence-options` | 可选模型与档位、`selected_*`、`max_length` / `min_length` |
| POST | `/api/evidence/interview` | `{ task_id, provider, model, effort?, known?, qa? }` → `{ questions[], count, done, message }` |
| POST | `/api/evidence/generate` | `{ task_id, provider, model, effort?, submit?, deliver_after?, body? }`；给了 `body` 就不再调模型 |

**`submit` 默认 false**。证据一旦提交会进 Git 历史，所以必须人先读过；
勾了「提交并重跑验收」才写进交接仓并触发 deliver。

### 探测 dev 数据时的两个坑

1. **cookie 文件里常是完整 Set-Cookie 串**（`name=value; max-age=...; path=...;
   HttpOnly; Secure; SameSite=...`）。把整串塞进 `Cookie` 请求头一定 401——
   那是**头格式错**，不是会话过期。只取第一段 `name=value`。
2. **401 不等于没权限**，也可能只是过期。拿到 401 先确认头格式，再让人重新登录，
   不要穷举重试。

`engine/probe-dev.ps1` 已经把这两条固化：只读、只取第一段、401 即停、
不打印也不落盘任何 cookie 值。用法：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File engine\probe-dev.ps1
```

退出码：`0` 成功；`2` 读不到会话文件；`3` 会话无效/过期（此时 `probe-result.json`
里 `auth_failed=true`，所有判定都是「未取得」）。

**注意**：该脚本必须保持纯 ASCII。Windows PowerShell 不带 BOM 时按 ANSI 读
`.ps1`，中文会把字符串引号配对搞坏。

## 任务会话不会从侧边栏消失

**现象**：任务跑完、或者进入验收阶段，那个任务的 DSH 会话就从左侧边栏消失了。任务单还在、
磁盘日志也还在（「继续上次会话」照样能接上），但界面上就是找不到这一轮发生了什么。

**原因只有一个**：会话 id 进了 DSH 的**归档集合**
`$DSH_HOME/storages/workspace.json` 的 `global.archivedSessionIds`。那是「从所有分组界面
隐藏」的唯一事实来源（`dsh-workspace` 的 `WorkspaceRegistry`）；归档不动工作区记账、
也不删日志，所以「东西都在、只是看不见」。（实机上曾积了 70 个归档 id，其中 17 个正是
studio 任务会话——`ho-20261204-…` / `ho-20261207-…` 那两批；现已全部恢复。）

**为什么不能靠「拒绝归档」**：宿主的归档只有一条写路径，而它的拦阻机制
`workspace/session-activity` 是「有活动就拒绝」——任务跑完等待验收时恰好**没有活动**，
拦不住。

**插件怎么做**：

1. **捞**：会话一建立就调 `unarchiveSession` 把它移出归档集合
   （`keepTaskSessions`，默认开）。续跑一个「上一轮被归档」的会话同样会被救回来，日志里
   会写一行「会话曾被归档，已恢复到列表」。
2. **补**：`POST /handoff-studio/recover` 处理已经丢掉的历史会话——
   `{ "sessionId": "session-…" }` 恢复一个，`{ "all": true }` 把归档集合里的逐个放回并
   逐个回报（某个失败不影响其余）。

这里只能**拨回**、不能**上锁**：宿主的归档只有一条写路径，而它的拦阻机制
`workspace/session-activity` 只在**有活动**时才拒绝，任务等待验收时恰好没有活动，拦不住。
（置顶也不行——`archiveSession` 会在同一次写入里把 pin 摘掉，pin 挡不住归档。插件因此
不碰置顶：恢复只做恢复，不去动别人列表的顺序。）真又被人归档了，再调一次 recover 即可。

关掉开关（配置里 `keepTaskSessions: false`）就回到宿主默认行为；已经归档的不会因为关开关
自动回来，仍然要显式调一次 recover。

## 重启后不用再手动切一次「全自动」

**现象**：每次重启（DSH 重开、插件重载、引擎被回收），面板上「全自动」明明亮着，
8788 却是黑的——收不到前端发来的 `task.created`。手动切「手动」再切回「全自动」才恢复。

**原因**：`mode` 只是状态文件里的一个字段；真正把 8788 bind 起来的，是
`PanelService.set_mode()` 里的 `_ensure_auto_loop()`——那是全类里**唯一**创建自动线程、
从而唯一调用 `_start_wake_server()` 的地方。`__init__` 不调它。

原面板靠启动脚本传 `--mode auto` 把这一次 `set_mode` 补上；studio 引擎是插件 spawn 的，
命令行只有 `-m handoff_studio --port N`，于是重启后没有任何一方调 `set_mode`：
状态是 auto，自动线程和唤醒监听都不存在。来回切一次，本质是用一次 `set_mode` 把它拽起来。

**修法**：引擎启动横幅之后调 `StudioService.resume_saved_mode()`——存的是 auto 就恢复
auto（自动循环 + 8788 + 原样保留自动配置），手动就只把唤醒监听拉起来(不建自动线程)。幂等，重复调不会起第二条
自动线程。恢复失败（8788 被旧的 `handoffctl worker` 占着）不影响引擎本身可用，原因写进
`/api/state` 的 `wake_listener`。

顺带修正一处误导：`wake_listener.reason` 的默认文案是写死的「未启动（手动模式）」，
在 `mode=auto` 但还没恢复的那一小段里会把人往错误方向带；现在这种情形报
「重启后尚未启动，等待恢复唤醒监听」。

## 半自动:手动模式下 8788 照样开着

`mode` 现在只决定**认不认领**任务,不再决定唤醒监听在不在。

- 全自动:自动认领 open 任务 + 8788 在听
- 手动(半自动):8788 照常在听,前端推来的 `task.created` 由 WakeServer 自己落
  inbox,任务停在 `open` 等人点「执行」;只是不自动认领

**改法**:`StudioService._ensure_wake_listener()` 在 `set_mode()` 与
`resume_saved_mode()` 里都会走一遍;父类 `set_mode(manual)` 会顺手
`_stop_wake_server()`,studio 立刻把它补回来——那停掉的是自动认领,不是收单。
重启后同理:存的是手动,也照样把 8788 拉起来。

**为什么 `_start_wake_server()` 要判重**:手动模式已经绑过 8788,切回全自动时
自动线程(`_auto_loop`)会再调一次。父类不判重,第二次 bind 必然失败,反而把
`wake_listener` 写成失败原因——端口其实好好的。真实失败(旧 worker 占着端口)
仍由父类照常记录原因。

## 完成通知：为什么引擎里自己带一个投递线程

`handoff` 的完成通知是**两段式**的：

```text
store 进 verified / failed
   └─ emit_task_completed() → 只把 task.completed 写进本机 outbox（pending）

handoffctl notifier（独立常驻进程）
   └─ 定时 drain outbox → 签名 → POST 到前端监听端口
```

原面板由 `run-backend.ps1` / systemd 把第二段一起拉起来，所以没人注意到它是另一个
进程。studio 引擎是 DSH 插件按需 spawn 的**单个** Python 进程——第二段没人跑，
于是面板点「恢复推进 / 验收」后任务变成 `verified`，前端会话却永远收不到
`task.completed`。而「重发完成通知」按钮能用（它自己同步发一次），所以现象很容易
被误判成密钥或网段问题。

现在引擎自己带这段常驻逻辑（`engine/handoff_studio/notifier.py`）：

- 后台线程按 `notify_pump.interval_seconds` 扫 outbox，签名投递、指数退避；
- 「恢复推进」「验收」的线程一结束就 `kick()` 一次，不用等下一个 tick；
- **水位（watermark）**：只自动投递「本轮之后」创建的事件，历史积压（本机实测 82 条）
  不会被一次性灌给前端。水位落盘在 `.handoff-run/notify/studio-pump-watermark.json`，
  引擎重启不会漏掉自己刚入队的事件；
- 状态进 `/api/state` 的 `notify_pump`：顶栏显示「通知 pending N」，任务抽屉显示
  这条通知送到哪个地址、送达时间、最近错误。

历史积压要补发时仍然走原面板那条路（`handoffctl notifier --once`）或面板上的
「重发完成通知」——引擎不会替人决定要不要翻旧账。

## 令牌与地址发现

插件首次加载时生成 `$DSH_HOME/handoff-studio.token`（`0600`），并把实际地址写进
`$DSH_HOME/handoff-studio.json`。Python 侧读同样的两个文件，所以两边不需要手工同步
配置，DSH 端口变了也能自动跟上。

查找顺序（Python 侧）：`HANDOFF_STUDIO_URL` 环境变量 → 端点文件 → `DSH_WEB_URL`。
令牌：`HANDOFF_STUDIO_TOKEN` 环境变量 → 令牌文件。

## DSH 版本要求

`package.json` 声明 `engines.dsh: "^0.3.0-rc.1"`。本版本适配 0.3.0-rc.1，用到的
宿主接口在这个版本上全部可用：

| 宿主接口 | 说明 |
| --- | --- |
| `webServer.register({ auth: "anonymous" })` | **必须显式声明**。0.2.2-rc.2 起路由默认 `required`，宿主的连接认证层会在插件拿到请求**之前**回 401。本插件带的是自己的共享令牌（Python worker 用），没有 DSH 的浏览器 Cookie，所以自己鉴权。漏掉这个字段的表现就是「插件明明 active，所有路由却全 401」。 |
| `ctx.agents.create()` / `ctx.agents.resume()` | 0.2.3-alpha.4 起 `agentLoop.createAgent/resume` 变为私有，创建与恢复改走注册表。 |
| `modelController.catalog()` | `sessionController.modelCatalog()` 已移除；模型目录迁到 `modelController`，返回结构不变。 |
| `sessionData.create()` + `sessions.prepare/enter/announce` | 0.2.3-alpha.3 起 `ctx.sessions.create()` 已移除，会话按这四步建立。 |

`engines.dsh` 一旦存在就**单独**决定兼容性，`peerDependencies` 里的 DSH 范围会被忽略。
升级到更高的 DSH 大版本时，先改这里再改代码，否则插件会被宿主直接跳过。

## 配置（可选）

在 profile 的 `cordis.patch.yml` 里给这一行加配置：

```yaml
- id: handoff-studio
  config:
    # 引擎端口；默认 8791（8790 = 原面板，8789 = frontend-listener）
    enginePort: 8791
    # 拉引擎用的 Python；默认 HANDOFF_STUDIO_PYTHON 或 "python"
    pythonPath: 'C:\Users\you\code\handoff-engine\.venv-win\Scripts\python.exe'
    # 私有交接仓根目录；默认 HANDOFF_ROOT
    engineRoot: 'C:\Users\you\code\handoff-store'
    # 执行型 Agent 绑定的 preset；默认 standard（有 shell / 写文件能力）
    agentPreset: standard
    # 所有任务会话共用的那一个左侧工作区；留空 = 从本轮目录按引擎布局反推仓库根
    # （推不出来时退回「这一轮目录自己一个工作区」，见「左侧工作区只有一个」）
    workspaceRoot: ''
    # 引擎包所在目录；默认本插件包内的 engine/
    engineModulePath: ''
    # 单轮 Agent 的最长执行时间（默认 12 小时）。
    #
    # 这些任务是「读真实仓库 + 改代码 + 跑全量测试」，1 小时会把做到一半的
    # 任务判成超时并作废那一轮。宿主与引擎共用这一个数（引擎侧另有
    # HANDOFF_STUDIO_RUN_TIMEOUT 可覆盖），改一处即可。
    runTimeoutMs: 43200000
    # 宿主侧同时能跑几个 Agent；默认 1。这只是**上限**，不是开关：
    # 引擎只有在隔离 worktree 模式下才会真的同时派第二单（见「并行执行」）。
    maxConcurrentRuns: 1
    # 关掉面板代理（只用 agent 执行能力时）
    panelProxy: true
    # 任务会话跑完/进入验收后不许被归档（DSH 归档集合 = 从侧边栏隐藏）；
    # 默认开。关掉 = 回到宿主默认行为，见「任务会话不会从侧边栏消失」
    keepTaskSessions: true
```

### 为什么 `agentPreset` 不能省

Agent 的**执行能力来自它的 preset 组成**。新建 Agent 如果不显式绑定 preset，
它会加入**当前会话**的组成——从分析型会话里发起一次实现任务，Agent 就没有
shell、没有写文件工具，跑一圈回来只能说「我没有工具可用」。

所以插件在 Agent **发布之前**（`createAgent` / `resume` 的 `setup` 里）就把
`agentPreset` 挂上，挂不上就直接失败并说明原因，而不是让 Agent 白跑一轮。

挂载时机不是随便选的：宿主的 `agentPresets.select()` 只接受**还没开始第一轮**的
会话，否则会抛 `agent-preset/locked`（“This session has already started”）。
「继续上次会话」续的必然是一个跑过的会话，所以在创建之后再 `select()` 一定失败——
这正是旧版本续跑直接报「绑定失败：This session has already started」的原因。
改在 `setup` 里 `mount()` 之后，新建与续跑走的是同一条路，也是 DSH 自己
（`dsh-api-session-controller` 的 `composeAgent()`）创建会话时用的那条。

续跑时优先沿用**会话日志里记录的那个组成**（上一轮实际跑的是什么就接着用什么）；
记录的那个已经不在本机花名册里（profile 换过、preset 被删）时，才退回插件配置的
`agentPreset`，并把降级原因写进执行日志。可用值用插件路由 `/handoff-studio/presets` 查：

```powershell
$token = (Get-Content "$env:USERPROFILE\.dsh\handoff-studio.token" -Raw).Trim()
Invoke-RestMethod "http://127.0.0.1:<DSH端口>/handoff-studio/presets" -Headers @{ Authorization = "Bearer $token" }
```

本机实测：`standard` / `ptc` / `minimal` / `cordis` 都在，`standard` 具备完整
shell 与文件写入能力。

## 安装（仅后端执行机）

先在后端执行机安装 Handoff Engine，并让 `HANDOFF_ROOT` 指向后端使用的私有交接仓；然后安装插件：

```powershell
dsh plugin --profile desktop add C:\Users\you\code\handoff-engine\dsh-handoff-studio
```

装完重启 DSH：`dsh.client` 清单在入口 boot 时才读。前端机器不要安装；如果历史上误装，应从前端 profile 中移除 `dsh-handoff-studio`。

## 开发

```powershell
# 宿主半（假 Cordis 上下文，不起 DSH）
Set-Location C:\Users\you\code\handoff-engine\dsh-handoff-studio
node --test test/host.test.js

# 引擎侧（handoff-engine 已安装进当前 Python）
python -m pytest test -q

# 手工起引擎
$env:PYTHONPATH = 'C:\Users\you\code\handoff-engine\dsh-handoff-studio\engine'
python -m handoff_studio --root C:\Users\you\code\handoff-store --once
python -m handoff_studio --root C:\Users\you\code\handoff-store
```
