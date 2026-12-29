---
name: handoff
description: 创建、查询、删除前后端交接任务，或触发交付验收；大任务先拆成小任务、尽量一会话一任务，只通过 handoffctl 操作。用户说「交给后端」「提个后端单」「后端做完了吗」「删除任务」「清空所有任务」时使用。
---

# handoff

把对话里的后端需求变成一张可校验的任务单。**只调 `handoffctl`，不直接改 `tasks/*.json`，不自己跑 git。**

引擎和交接仓是两个独立仓库。开始执行前：

1. 先在**任务工作区所属的环境**解析 `HANDOFF_ROOT`。Windows DSH 打开 WSL 工作区（`\\wsl.localhost\<distro>\...`）时，不要用宿主 PowerShell 里缺失或陈旧的同名变量；调用 `wsl.exe -d <distro> -- bash -lc 'printenv HANDOFF_ROOT'` 读取该发行版的 login-shell 环境，后续 CLI 也在同一发行版内执行。
2. `HANDOFF_ROOT` 必须指向包含 `config/repositories.yaml` 的交接仓；未设置时只可使用同一环境中确实存在的 `$HOME/code/handoff-store`，否则询问用户。禁止回退到历史仓名，也不要把引擎目录当交接仓。
3. 优先调用同一环境 PATH 中已安装的 `handoffctl`；若不存在，再从该环境的 `HANDOFF_ENGINE_ROOT` 指向的引擎虚拟环境调用。不要从交接仓寻找引擎代码。
4. 下文 `$CTL` 表示 `handoffctl --root "$HANDOFF_ROOT"`；原生 Windows PowerShell 工作区等价为 `handoffctl.exe --root $env:HANDOFF_ROOT`。

安装、环境变量和 Windows/WSL 示例见引擎仓的 `doc/DEPLOY-AGENT.md`。

## 会话里的四个动作

| 用户说 | 你做什么 |
|---|---|
| 「这块要后端做」 | 先判大任务并按需拆分 → 抽需求 → 写草稿 → `$CTL create ...` → 报任务 ID；第 2 张及以后任务先在当前项目下新建会话再发 |
| 「后端做完了吗」 | `$CTL show <id>`，只报状态与缺失环节，不猜 |
| 「验收」/「验一下」 | `$CTL deliver <id>`，按结果分支回报 |
| 「修正验收标准后重跑」 | `$CTL amend <id> ...` → `$CTL reverify <id> ...` → `$CTL deliver <id>`；不得直接改任务 JSON |
| 「前端已验收」/前端自己验收通过 | `$CTL accept <id> --reason '前端验收通过'`（仅 `verified` 可转），或让用户点面板「前端已验收」按钮 |
| 「删除任务」/「清空所有任务」 | 先解析精确范围，再调用 `$CTL delete ... --yes --json` |

不需要用户自己敲命令。所有操作都由 CLI 完成并留在 Git 历史中；创建和状态变化还会生成审计事件。

## 先判断

需求不清楚就先问一句，不要猜。以下任一缺失就停下来问：

- 哪个接口、什么方法、请求/响应长什么样
- 已知的边界情况（空值、历史数据、权限）
- 怎么算做完（能写成结构化检查吗）
- 需要 dev 真实场景联调时，测试数据由谁负责、如何获授权、谁负责前端验收、具体由谁执行

### dev 联调安排

在 `requirement` 写清以下安排，发单前与相关人员确认；不增设自造的任务字段：

- **数据负责人**：谁准备、重置并维护 dev 联调数据；注明环境、非敏感数据别名和必要前置条件。
- **授权流程**：向谁、通过哪个批准渠道申请何种最小权限，获批后如何通过团队密钥管理或本机 secret 配置取用。任务单、契约、附件、报告和日志中只允许非敏感引用；禁止记录 token、Cookie、签名 URL 或原始业务数据。
- **前端验收负责人及执行人**：谁负责复核及确认前端验收、谁实际执行哪些场景；可以是同一人，但两项都要写清。

取证优先安排给前端：已获授权且能从页面、用户流程或公开业务接口验证的，由前端优先实现用例或脚本、执行实测并提供脱敏证据。只有依赖后端内部状态、独有权限或工具的证据才交给后端。混合场景按证据项拆分，不让后端重复前端能做的检查。把分工写入 `requirement`，把各方应提供的证据写入 `acceptance.report`；交付报告应把尚待前端实测的场景标为未验证，不得代报通过。

发单时逐项明确验收场景、执行方和最小证据。同一个断言能由结构化检查充分覆盖时，不再要求人工重跑或另附截图、长报告；只有必须在目标环境实测且自动检查不能充分证明的场景，才要求独立业务证据。不要因此删掉契约已经明确要求的证据或人工判断。

### 创建前的验收环境预检

**先做场景门禁预检（最容易复发的一类错误）。** 把草稿写到临时文件后，
调用交接仓登记的预检脚本：

```bash
python "$HANDOFF_ROOT/config/preflight_draft.py" /tmp/handoff-draft.json
```

它检查「已由 `dev-evidence-*` 脚本覆盖的场景被写成 `require_business_evidence`
+ `evidence_scenarios` 人工门禁」以及同一断言的双重门禁。返回 1 时**必须**
按报错改草稿后再发单，不要绕过。已覆盖的场景清单见
`$HANDOFF_ROOT/config/checks.yaml` 的映射注释；新增脚本覆盖时同步更新预检脚本
的 `COVERED` 与那份注释。

判定原则：**能用一条命令从 dev 得到明确 true/false 的场景，一律走
`acceptance.checks` 的 `repo_script` blocking 检查**；只有必须人看、人操作、
或产品口径未定的场景才开证据门禁。这样 `deliver` 自己跑脚本、自己判定，
任务不会停在 `deployed / awaiting_business_evidence`，也不需要人写证据报告。

在写草稿和调用 `$CTL create` 之前，先从需求、契约及 `acceptance.checks` 用到的已登记脚本中盘点验收依赖的环境变量和凭据，例如 `SAAS_TEST_SESSION_COOKIE`：

- 发起端/前端：先查 `config/local.yaml` 的 `secrets`（含 `refs`/`bindings` 与 `*_FILE`）和进程环境，已经配置且文件存在/可解析的 secret（如 `OPENAPI_API_KEY`、`DOCS_API_KEY`、`SAAS_TEST_SESSION_COOKIE`）直接取用，不再询问用户。只有确实缺失本机配置或文件时，才停下来明确指出变量名并向用户索取；拿到后由助手写入前端本机 secret 文件与 `local.yaml` 的 `refs`/`bindings`，后续 create 直接复用。检查时只报告“存在/缺失”，不得输出明文值。
- 后端：不要从本机环境推断远端状态，也不要在 create 前追问后端是否手工配置。后端侧以 `$CTL create` 的 `secret_provision` + `secret_preflight` 实测结果为准：前者在已签名通道内把前端 secret 加密推送给后端 listener 自动落盘，后者验证双方均存在且按 `same_value` 要求一致。
- `secret_provision` / `secret_preflight` 任一步 fail closed（本机缺失、后端未开启 provision、ref 未授权、值不一致、协议/签名错误）就不写任务，绝不先创建再等后端索取凭据。
- 凭据值不得写入草稿、`requirement`、契约、附件或回报；用户提供后只能通过双方约定的安全配置方式注入本机运行环境，明文绝不进任务/Git/日志。

## 大任务拆分与会话分配

发单前先做这两项判断，再进入[拆解交接要求](#拆解交接要求)。

### 判断是否为大任务

需求命中以下任一条件即视为大任务，必须先拆成几个小任务，不要塞进一张单：

- **多个独立业务目标**：并列的功能、修复、权限或报表，彼此没有运行时依赖，可各自独立上线和验收。
- **涉及多个独立接口、模块或服务**，或跨多个后端目标仓（`--target`）/环境。
- **阶段混杂**：调查定位、实现、数据库迁移、部署、补证绑在一起，其中某一阶段会阻塞其他阶段。
- **验收需要多套独立数据/权限/窗口**，或改动范围无法用一张单的 `scope.allowed_paths` 与 `acceptance.checks` 清楚界定。

拆分要求：

1. 按依赖排序（先调查/契约/基础能力，再实现，再依赖它的后续单），给出每张单的标题、范围、验收要点、前置依赖与发单条件；相互独立且前提齐备的单可并行发。**`create` 的先后顺序不是依赖门禁**，当前后端会直接认领 `open` 任务，不会等待前置任务完成。
2. 有依赖的后续单先保留为拆分计划，不调用 `create`。待前置任务完成后，用 `$CTL show <id> --json` 及交付报告核实状态和产出，确认调查结论、接口契约或已验收的基础能力等实际前提已满足，再补齐后续单的草稿并走 preflight + create。前置任务未完成、失败或产出尚未确认时，不发依赖它的任务；不能用需求正文里的「等待前置单」代替发单条件。
3. 每张实际发出的单必须自包含：需求、契约、数据/授权安排和门禁写全，不写「等另一张单完成后再补」；同一断言不重复写进多张单，也不把同一功能的实现与验收割裂。拆完每张单都应能单独走完 `deliver` 到 `verified` / `frontend_accepted`。
4. 先简要告知用户拆分方案，再按下面的会话规则发出当前已满足条件的任务；用户已明确要求直接发时不必等待二次确认，但仍须遵守前置依赖与会话规则。每张实际发出的单均走完整 preflight + create，最后分别回报已创建的任务 ID、待前置完成的计划和待新会话发出的任务，不把计划说成已创建。
5. 预检会拦下明显的大任务：`acceptance.evidence_scenarios` 达到 8 个、requirement 达到 12000 字、或达到 8000 字且至少有 8 个 `## ` 章节。命中时先判断能否拆分，不得删验收场景来绕过。确属不可拆的原子任务时，先让用户明确确认保留一张单，在草稿顶层用 `split_exception` 写明具体理由（至少 12 个文字或数字、最多 500 字符，不含敏感信息），然后在 `create` 加 `--confirm-split-exception`。草稿预检通过不代表已确认建单；理由脱敏后记在 `task.created` 事件，不写进任务正文。

### 一会话一任务

`create` 会把当前前端会话登记到 `frontend_session`，任务进入 `verified` / `failed` 后完成通知会回推到**创建它的那个会话**。同一会话连发多张单会让多条完成通知和验收上下文混在一起，因此默认**一个会话对应一个任务**：

1. 本会话发第 1 张单后，后续任务（包括大任务拆出的第 2..N 张）默认都要**先在当前项目下新建会话**，再在新会话里执行该任务的 `$CTL create`。新会话沿用当前项目的工作目录/工作区、同一个前端仓库（`--source-path`）和同一套 `HANDOFF_ROOT` / `$CTL` 解析方式，不切到别的项目；在新会话执行 `create` 时自动登记它自己的会话 id，完成通知才会回到对应会话。
2. 新建会话的做法：把该任务的完整草稿路径、需求摘要、发单命令（含 `--source-path`、必要的 `--contract` / `--attachment`）、验收要点与已核实的前置结果整理成独立的 UTF-8 发单说明文件，要求新会话只处理这一张单、按本 skill 走 preflight + create。**DSH 中优先调用下方 `start-session` 自动交接**；Codex 仍需宿主支持同项目新开 thread，不用 DSH 接口冒充 Codex 会话。无此能力或调用失败时先停下，不得静默在旧会话续发；只有确定尚未交接时才提供人工「新建会话 + 发单说明」。超时等结果不明的情况按下方重试规则核实，不能直接另建会话人工执行。
3. `create` 默认拒绝同会话续发。只有**用户明确要求留在当前会话发新任务**，才加 `--allow-shared-session`。环境无法新建会话或用户要求「直接发」都不算授权。确实在原会话创建第 2 张不同任务后，须提醒「本会话已关联多张任务，后续完成通知会回到同一会话」；以后新任务仍默认使用新会话。
4. 对**同一张任务**做 `amend` / `reverify` / 补证不属于发起新任务，继续在原会话处理即可，不触发新会话要求，也不因此报告多任务关联。
5. 不要用 `--no-session-register`、伪造 `--source-thread` 或未经用户明确要求在同一会话续发新任务来规避上述规则。

#### DSH 自动新会话

对**当前已满足发单条件**的第 2 张及以后任务，将发单说明写到文件，然后执行（路径属于当前 CLI 环境，Windows/WSL 沿用前述解析规则）：

```bash
$CTL start-session \
  --from-file /tmp/handoff-next-task.md \
  --source-path /path/to/frontend \
  --request-id split-order-report-1 \
  --title '后端单：订单报表' \
  --json
```

- `--from-file` 是完整发单说明文本，**不是** `create --from-file` 的 JSON 草稿；说明内给出草稿、契约、附件的可访问路径和所有必要上下文，不传凭据值。
- 源会话默认只取 `DSH_SESSION_ID`；必要时 `--source-session <真实源会话 id>`。宿主从源会话继承当前目录所属的已有 workspace 与 agent preset，不接受调用方覆盖 cwd/workspace，不复制旧会话历史。新会话采用 profile 的默认模型；远程执行宿主暂不支持，失败时按人工交接处理。
- `--request-id` 对每个逻辑子任务唯一且稳定；重试必须使用**同一 id、同一说明和参数**。宿主持久化预留新会话 ID，重试复用原会话并对初始提示去重；不要因超时换 id 重发。改需求先核查已交接会话，不能靠换 id 盲建。
- 超时、响应丢失、5xx 或返回已预留 `sessionId` 时，可能已经入队：先按原参数重试或核实目标会话是否已接收/已 `create`，**确认尚未交接前，不得再建人工会话或在旧会话补发**。只有确定不支持该能力或确认创建/投递前失败时，才转人工交接。
- 成功回执的 `session_id` 是新会话真实 ID，`handoff_status=queued` 仅表示说明已入队，**不是交接任务已经创建**。当前会话回报新会话 ID 与交接状态；任务 ID 以新会话的 `create` 成功结果为准，登记和完成通知均使用新会话自己的 ID，不把源会话 ID 填进新单命令。
- 此命令不替代 preflight、任务依赖门禁或用户确认；不要交接尚待前置完成的计划去提前发单，也不要在当前会话再执行同一单的 `create`。旧版 bridge 缺少路由时需更新/重载插件，否则提供人工交接说明。

## 拆解交接要求

1. **requirement**：字段级。接口、方法、请求、响应、边界。不是复述用户的话；必须自包含，不能要求后端工作目录存在前端文档。
2. **acceptance.checks**：能自动验证的必验项在发单前写入实际配置；需求正文不会自动生成门禁。只支持这四类：
   - `http`：`method` / `url`（`{base_url}` 开头）/ `expect_status` / `expect_jsonpath`
   - `openapi_diff`：`expected_path` + `actual_url`
   - `repo_script`：`repo` + `name`（必须已在 `config/checks.yaml` 登记）
   - `test_suite`：`repo` + `name`（同上）

   可自动化的业务回归应由项目维护者在业务仓落实并审核，在交接仓 `config/checks.yaml` 的 `repo_scripts` 或 `test_suites` 中登记，任务在 `acceptance.checks` 按对应类型和 `repo` / `name` 引用并显式设 `severity: "blocking"`。不要写任意 shell 或虚构登记项；调查任务不必凑检查项，`/version` 不是业务证据。发单后核对实际门禁：Studio 「新建任务」初始化为空检查列表，正文里的场景 ID 不会变成检查。没有业务检查或证据门禁时，版本对齐后的 `verified` 不代表业务已验收。同一断言不要同时写进自动检查和业务证据门禁。
    dropspot-api 已登记两个 dev 证据自检脚本（`tools/dev_evidence.py`，凭据经本机 refs 注入，勿写入任务单）：`dev-evidence-host-payout`（Portal Host 月结：待付清单断言、到期未登记、缺资料 409、登记幂等/冲突、401/403/400/404 边界）与 `dev-evidence-notification-inbox`（管理员通知收件箱：过滤器、未读计数、标记幂等、mark-all、账号隔离、SSE 定向与刷新）。这两类运营侧任务**必须引用对应 repo_script 作 blocking 检查**，不得再写人工口径的 `require_business_evidence` + `evidence_scenarios`；发单前跑 `config/preflight_draft.py` 校验。场景有超出脚本覆盖的部分才补充人工证据口径，且只在 `acceptance.report` 描述未覆盖项，不要重复已覆盖断言。
3. **`require_business_evidence` / `acceptance.report`**：确需业务实测证据才能关闭结构化验收时，在草稿顶层显式写 `"require_business_evidence": true`（可选布尔值，缺省为 `false`），并在 `acceptance.report` 写明场景、预期、应提交的脱敏证据和未覆盖项。报告应注明本轮 attempt、验收环境及观测版本。需要机器逐项核对时，可在 `acceptance.evidence_scenarios` 按场景 ID 独立约定标量 `expected`，可选场景写 `required: false`；新发单和 `amend` 还要给每个场景显式写 `owner: "backend"` 或 `owner: "frontend"`，前端场景写 `depends_on`（没有依赖写 `[]`，有依赖只列本单必验后端场景 ID），后端场景不得写 `depends_on`。在报告正文唯一的 `handoff-evidence` 围栏中提交 `observed_sha` 与 `scenarios`（ID 到实测值的映射）；分工时只提交 `owner` 属于自己的场景，不能把对方的预期值或结果抄成实测。不要只留在业务私有仓，也不要把凭据、签名 URL、原始日志或个人数据放进交接仓。用 `$CTL report <id>` 阅读。自动检查通过但证据待补时，结果为 `awaiting_business_evidence`、状态仍为 `deployed`；按 [deliver 指引](../deliver/SKILL.md) 分角色补证并重跑，不要报验收已通过。依赖未就绪的后端缺项只催后端；独立前端场景或依赖已满足、且尚无当前版本有效实测的前端场景就绪后，引擎可向原前端会话发送非终态的 `task.frontend_evidence_requested`，它不是完成通知，也不是已提交证据；已实测但不符预期的不重复催交。
4. **scope**：`allowed_paths` 写清允许改的 glob；`forbidden_paths` 至少包含 `.github/**` 与 `infra/prod/**`；`out_of_scope` 写语义边界（只给人看）。
5. **migration**：需要迁移就写 `plan` / `rollback` / `order`；不确定时写 `required: true` 并说明，别默认 false。

`source.commit_sha` 不用自己查——`--source-path` 会让 CLI 读前端当前 HEAD。`target.base_sha` 也不用写；前端发单不访问后端仓，后端 worker 认领时会固定完整 SHA。

### 提交信息脱敏（git commit）

凡是需要你写提交信息（`git commit -m ...`、执行器的 `commit_message`、或让 CLI 代写提交信息）的场合，**任务号码与任务名称都要脱敏**。它们只是驱动本次执行的任务数据，跟代码里修了什么功能无关，没有理由透露在提交历史里：

- 任务号码：不得把 `ho-YYYYMMDD-...` 这类任务 ID 写进提交信息，包括 `handoff(ho-xxx): ...` 这种前缀、正文和结尾。
- 任务名称：不得把任务的 `title` 或能反推出任务的标题性文字写进提交信息。
- 提交信息只描述**代码改了什么、为什么改**，用中性、可复用的措辞；任务与需求的对应关系留在交接仓的任务单、审计事件和面板里，不进 Git 提交历史。

这条与既有脱敏要求同级：凭据、token、Cookie、签名 URL、客户身份、原始业务数据不能进交接仓，任务数据（任务号码、任务名称）也不能借提交信息泄漏到 Git 历史。

### requirement 与契约文件

`--contract` 会把原文件复制到交接仓的 `contracts/<task-id>/`，worker 还会把契约原文直接嵌入后端执行提示中的“接口契约（原文，只读）”。因此：

- `requirement` 即使脱离源文档也必须足以执行；契约文件用于补充细节和追溯，不能成为启动任务的前置文件。
- 禁止写“以 `doc/foo.md` 为准”“先读取 `doc/foo.md`”或其他会让后端去自己仓库查找前端相对路径的句子。
- 引用文件时优先使用 Markdown 链接，不写裸路径。任务 ID 已知时使用：`[doc/foo.md](/contracts/<task-id>/foo.md)`。
- 草稿阶段若任务 ID 尚未生成，不伪造 `/contracts/` 路径；改写为“详细契约已通过 `--contract` 附带并会内嵌到执行提示”，同时把所有不可缺少的要求写进 `requirement`。
- `create` 成功后，向用户报告实际契约位置时使用返回的任务 ID，例如：`[doc/foo.md](/contracts/ho-20261109-01M6Z245S3KR6KF5B0P3HS0P9A/foo.md)`。

错误示例：

```markdown
以随任务附带的 doc/MOBILE_API_BACKEND_DELIVERY.md 为准；找不到时停止。
```

正确示例：

```markdown
本 requirement 已包含可独立执行的范围与约束。详细契约已通过 `--contract` 附带并会内嵌到执行提示；不得因后端工作目录中不存在前端文档而停止。
```

## 怎么写出去

1. 把草稿写到临时文件（[格式示例](../../../doc/task-draft.example.json)），**先跑** `python "$HANDOFF_ROOT/config/preflight_draft.py" <draft>`；返回 1 就按报错改草稿，不要发给 CLI。需要阻断检查或逐场景证据校验时，用下列 CLI 结构化建单；Studio 新建任务会将 `acceptance.checks` 初始化为空。发单模板见[交接任务编写指南](../../../doc/WRITING-HANDOFF-TASKS.md)。
2. 调 CLI：

```bash
$CTL create \
  --from-file /tmp/handoff-draft.json \
  --source-path <前端仓库路径> \
  --contract <契约文件> --contract-kind openapi \
  --attachment <截图或日志>
```

3. 用 `$CTL show <id> --json` 核对实际门禁。根据 CLI 输出报告任务 ID、store commit、通知状态和下一步命令。

`create` 必须登记原前端会话：Codex 会话自动使用 `CODEX_THREAD_ID`，DSH 会话使用 `DSH_SESSION_ID`（`session-<uuid>`），并按 id 形状推断执行器类型，`--source-path` 作为续接工作区。普通终端没有上述环境变量时必须显式传 `--source-thread`（必要时再传 `--source-executor`）。不要把会话 id 写进草稿或任务正文。缺少会话或登记失败时任务不会写入 Git；成功创建时 `frontend_session.status` 必须是 `registered`。`--no-session-register` 已禁用，不得使用。

因此默认一会话只发一张单：本会话已发过单时，按[大任务拆分与会话分配](#大任务拆分与会话分配)先在当前项目下新建会话再调 `create`，不要在同一会话连发多张单。

`notification.status` 要按原义回报：

- `sent`：任务已进交接仓，后端监听器也已持久化接收。
- `pending`：任务已经创建成功，但局域网通知暂未送达；outbox 会重试。不能把它说成发单失败，也不能说后端已经收到。
- `disabled`：未启用主动通知，任务仍已进交接仓，后端靠轮询发现。
- `error`：任务已创建，但通知配置错误且没有可靠入队；贴出 `notification.error`。

多项目时不要手抄 `source.repo`：`--source-path` 会从该仓库的 `origin` 识别。目标后端不是默认那个就加 `--target`，环境不同就加 `--environment`。识别失败（本地 remote）时 CLI 会报错，再用 `--source-repo`。

## 删除任务

删除是永久移除当前 Git 快照中的任务单、事件、契约和附件；提交历史仍可恢复。只有用户明确说“删除”时才执行，“取消任务”只做状态转换，不能当成删除。

1. 先用 `$CTL list --json` 核对当前任务和范围。用户指定 ID 时只能删除这些 ID；用户明确说“所有任务”时可直接使用 `--all`，不必重复确认。
2. 执行其一：

```bash
$CTL delete <id> [<id> ...] --yes --json
$CTL delete --all --yes --json
```

3. 按原样报告 `count`、`deleted`、`store_commit`、`notifications_deleted`、`frontend_sessions_deleted`。`count: 0` 表示当时已经没有任务，不得说成失败。

CLI 会同步远端、提交并推送删除，同时清理本机这些任务的租约、待发送通知和已有管理索引。它不会删除业务仓分支、PR 或 Codex worktree。若用户要恢复，说明可对 `store_commit` 做 Git revert；本地通知队列记录不会随 Git 恢复。

缺少 `--yes`、任务 ID 不存在、范围冲突或 push 失败时，把 CLI 错误原文交给用户，不要绕过 CLI 直接删目录或改 SQLite。

## 后端跑完之后

- 提交、部署与补证分开。若 `deliver` 返回 `awaiting_business_evidence`，保留原任务 ID 和当前 attempt，区分待补场景、受后端依赖阻塞和实测不符。**只缺证据不取消、不重发、不启动新的实现 attempt**。按 [deliver 指引](../deliver/SKILL.md) 在已部署环境由对应角色只补缺失或失效的证据；分工任务提交用 `--role backend|frontend`，引擎只更新本角色的有效实测，不再要求后端代交前端证据。最终 `deliver` 仍会重跑自动检查。实测不符交对应负责人排查，不当作缺证据催补。不要把仍为 `deployed` 的任务当作 `verified`，也不要先执行 `accept`。
- 共享 dev 由部署负责人协调短验收窗口：数据、权限和执行人就绪后再约定窗口，窗口内不安排其他会改变 dev 版本的部署。代码实现可并行，不为待人、待数据或待权限占住环境。没有协调好的窗口时，报告待安排，不自行锁环境或新增任务字段。
- 配置了双向通知时，任务进入 `verified` 或 `failed` 后，前端 `frontend-listener` 会把消息排回创建任务的原会话。收到该消息后必须先 `$CTL show <id> --json` 拉取并核对通知里的 revision/store commit；`verified` 后按契约完成剩余联调和前端验收，`failed` 则报告 failure/checks，不得当作可验收交付。前端验收负责人确认通过后执行 `$CTL accept <id> --reason '前端验收通过'`，把任务标记为 `frontend_accepted`（前端已验收）终态。
- 没有自动登记或要纠正映射时，用 `$CTL register-session <id> --thread <thread-id> --workspace <前端仓>`；DSH 会话再加 `--executor dsh`（通常能从 `session-` 前缀自动推断）；不要直接改 SQLite。
- 想知道后端 Codex 会话在哪：`$CTL session <id>`，里面有 thread id、worktree、`codex resume` 命令。
- 想把一句话推回某个还在运行的 Codex 会话：`$CTL notify --thread <id> --message "..."`（需要同一台机器的 app-server）。`notify` 只支持 Codex；DSH 会话的回推走 `dsh-handoff-bridge` 插件，由 `frontend-listener` 自动完成，没有手敲命令。桥接地址由插件自己公布到 `$DSH_HOME/handoff-bridge.json`，**不要手写 `notifications.dsh_bridge_url`**——DSH 端口每次重启都变，写死会失效。回推不工作时先跑 `$CTL doctor --role frontend`，看 `dsh:bridge` / `dsh:bridge-token` / `dsh:bridge-live` 三条。

验收标准本身写错时，可对 `deployed` 或 `failed` 且 `failure.stage=verification` 的任务使用 `amend`。修订文件必须给出完整 `acceptance`，requirement 文案变化用精确的 `requirement_replacements`，附带契约变化用 `--contract`；它不能补开顶层 `require_business_evidence` 或新增/修改共享报告要求。随后调用 `reverify`，它保留 merge SHA 和 attempt，不会重新运行实现。

## 与原后端会话互相提问

前后端可以在各自原会话中直接澄清，不靠人工来回转述：

- **后端 → 前端**：后端 Agent 可通过原生 `ask_user_question` 把问题回推到本会话（120 秒 Agent 优先期内优先由本会话作答）。收到后先按最新任务事实回答；无法可靠回答时用 `$CTL agent-question <id> <question-id> --human` 转面板人工回答，不要臆造数据或替人授权。用 `$CTL agent-question <id> <question-id>` 查看后端待答问题。
- **前端 → 后端**：需求、字段、验收口径或证据归属需要后端澄清时，在原前端会话写 UTF-8 问题文件并发送只读追问：

  ```bash
  echo '问题正文' > /tmp/handoff-question.txt
  $CTL conversation <id> --request-id <唯一ID> --from-file /tmp/handoff-question.txt --json
  ```

  `--request-id` 对每条问题唯一，重试必须复用；默认 `--kind question` 为只读追问，后端仅基于已有上下文答复，不调用工具或改代码。`--kind change` 需要 `panel.conversation_changes: true` 且由后端人工审批，不会自动合并或部署。
- 后端会话进入 `verified` / `failed` 后，完成通知仍回到创建本任务的原会话；提问不改变会话绑定和验收状态。若原会话未恢复，先按上文核对 `$CTL show <id> --json` 与 `$CTL doctor --role frontend`，不要伪造会话 ID。

## 不要

- 不要塞整段会话。只要契约和事实。
- 不要动业务仓库，不要 `git add -A` / commit / push。
- 不要在 CLI 报校验错时手改任务单去绕过。把错误原文贴给用户。
- 不要伪造 `base_sha`、附件摘要或验收命令。
- 不要把“取消”理解成“删除”，也不要自行扩大到 `--all`。
- 不要用 `/prompts:handoff` 这类旧入口；本 skill 就是入口。
