---
name: deliver
description: 拉取后端交付、等部署对齐、跑结构化验收并回报。当用户说「验收」「跑 deliver」「后端做完了吗」「验一下 ho-xxx」时使用。
---

# deliver

参数是任务 ID。没给就问。

引擎和交接仓是两个独立仓库。开始执行前：

1. 先在**任务工作区所属的环境**解析 `HANDOFF_ROOT`。Windows DSH 打开 WSL 工作区（`\\wsl.localhost\<distro>\...`）时，不要用宿主 PowerShell 里缺失或陈旧的同名变量；调用 `wsl.exe -d <distro> -- bash -lc 'printenv HANDOFF_ROOT'` 读取该发行版的 login-shell 环境，后续 CLI 也在同一发行版内执行。
2. `HANDOFF_ROOT` 必须指向包含 `config/repositories.yaml` 的交接仓；未设置时只可使用同一环境中确实存在的 `$HOME/code/handoff-store`，否则询问用户。禁止回退到历史仓名，也不要把引擎目录当交接仓。
3. 优先调用同一环境 PATH 中已安装的 `handoffctl`；若不存在，再从该环境的 `HANDOFF_ENGINE_ROOT` 指向的引擎虚拟环境调用。不要从交接仓寻找引擎代码。
4. 下文 `$CTL` 表示 `handoffctl --root "$HANDOFF_ROOT"`；原生 Windows PowerShell 工作区等价为 `handoffctl.exe --root $env:HANDOFF_ROOT`。

安装、环境变量和 Windows/WSL 示例见引擎仓的 `doc/DEPLOY-AGENT.md`。

## 做一件事

```bash
$CTL deliver <id> --json
```

`--json` 拿结构化结果。这一个命令内部已经做了：

1. 同步任务仓，读最新 revision；
2. 状态不到 `deployed` 时，轮询版本接口；`observed_sha == merge_sha`，或 Git 提交图证明目标是当前 dev 的祖先，均算已部署；
3. 部署超时写 `deployment.status=timeout` 和结构化环境异常，**报「部署没完成」，不把任务判成失败**；
4. 环境 SHA 对不上就延期验收，不跑检查、不写 `verified` 或 `failed`；
5. 跑 `acceptance.checks`，逐条记真实状态、严重级别、耗时、脱敏输出和结构化失败原因；
6. 检查严重级别分为 `blocking`（默认）、`repairable`、`warning`：前两者失败会阻断，`warning` 失败只记录警告；
7. 仅有 DNS、网络、版本探测等可重试环境异常时回到 `deployed`，写 `verification.deferred`，稍后可直接重验；
8. 验收前后各读一次版本接口；即使两版都包含目标，验收过程中 SHA 发生变化仍延期验收，结果不采信；
9. 没有阻断失败且环境稳定时，通常写 `verified`（可能是“通过但有警告”）。若任务顶层 `require_business_evidence: true`，并且本轮缺少合格业务证据（若声明了 `acceptance.evidence_scenarios`，还要核对本角色围栏中的实测版本、自己的必验场景值；分工任务核对 `result.report.contributions.{backend,frontend}` 的合并实测），则保留通过的检查结果、状态回到 `deployed`，返回 `awaiting_business_evidence`。这不是失败，也不是验收通过。等待期间可返回非终态的 `frontend_evidence_request`：只列后端依赖已满足且前端尚无当前 attempt/SHA 有效实测记录的场景（已实测不符的不重复催交，交给验收诊断）；入队/发送/disabled/error 都不能当作前端已签收或已提交证据。

## 怎么回报

按结果分支，原文优先，不要总结成「大概没问题」：

- `verified`：列出检查结果和 `observed_sha`；`warning_count > 0` 时明确写“通过但有警告”，并列出警告的结构化原因。用 `$CTL report <id>` 查阅已有报告；若约定了报告内容，按要求核对结论、证据和未验证项，分工任务须有各角色当前有效的实测贡献，尚待前端实测的场景由前端完成并提供脱敏结果。没有业务检查或证据门禁时，部署对齐就可能得到 `verified`，不要据此报业务通过。证据未补齐时不要 `accept`。前端验收负责人确认剩余联调及验收通过后，运行 `$CTL accept <id> --reason '前端验收通过'`（或让用户点交接面板的「前端已验收」按钮）标记为 `frontend_accepted`。
- `awaiting_business_evidence`：报告部署 SHA、检查结果和返回的 `evidence_gap`（报告缺失、后端未测/实测不符、前端依赖阻塞、前端未测/实测不符或版本不符）；明确当前为 `deployed`，不能 `accept`。按下文在原任务补齐缺项，不取消重发，不重启实现。`frontend_evidence_request` 的 `pending` 或 `disabled` 只说明非终态提示的投递状态，不表示前端已收到、已实测或任务完成。
- `failed`：贴失败检查的 `id`、`severity`、`category`、期望/实际值、修复建议与脱敏输出，附 `observed_sha`。
- `verification_deferred`：明确说明这是可重试的环境异常，任务仍为 `deployed`、未判失败，并给出 `remediation`。
- `deployment_not_ready`：说明目标 SHA 和当前观测 SHA，让用户决定等还是重部；这不是任务失败。
- `environment_drift`：说明当前环境无法证明包含目标版本，验收已延期且任务未判失败。
- `not_ready`：只报当前状态，继续等。

### 原单补证：人工只补缺项，自动检查仍会重跑

1. 用 `$CTL show <id> --json` 和 `$CTL report <id>` 核对状态、证据门禁、attempt、环境、观测 SHA、各角色贡献和已有证据；已有明确的 `evidence_gap` 时，不为重复确认而先跑一遍 `deliver`。列出缺项、受哪个后端依赖阻塞及执行方；每个角色只提交自己的场景，仅复用同 attempt、同环境、同观测 SHA、契约及所依赖的数据、配置和权限仍适用的证据；无法确认则重测受影响项。同一场景不让前后端各跑一遍。引擎生成的检查摘要、旧轮次报告和来源未知的历史报告不能充当所需业务证据。
2. 只在已授权的目标环境做缺项实测。前端能执行的场景由前端实测，后端只补独有证据；优先复用已登记的验证脚本及准备好的环境。补证会话不打开后端实现 worktree，不重新构建、提交、建 PR 或部署；如果 `evidence_gap` 指向实测不符，记录真实结果并交由对应负责人排查缺陷或核对契约，不当成缺证据催补，也不把补证变成实现任务。
3. 共享 dev 先确认数据、权限和人员就绪，再与部署负责人约定一个短窗口，覆盖采证和最终验收；窗口内其他部署排队。采证前后核对观测 SHA。稳定的新版本若经 CLI 确认包含目标，不要求回滚到目标 SHA；若采证中换版或无法证明版本包含目标，停止并报告，保留各证据的实际版本，不拼接跨版本结果。待环境稳定后只补当前版本缺失或已失效的证据。缺前置条件则记录缺项、负责人和恢复条件，结束本轮，不持续轮询或占窗口。
4. 只在任务已开启证据门禁且仍为 `deployed` 时，由证据所属角色执行 `$CTL submit-evidence <id> --attempt <N> --role backend|frontend --from-file <redacted.md>`（`<N>` 是最新 `show` 返回的当前 attempt，至少为 1）。文件只写实测证据：注明本轮 attempt、环境、观测 SHA、实际结果和脱敏背景；配置了 `acceptance.evidence_scenarios` 时，须含唯一一个 `handoff-evidence` 围栏（见[格式示例](../../../doc/WRITING-HANDOFF-TASKS.md#逐场景证据的最小格式)），`scenarios` 只列 `owner` 属于自己的场景，类型和值必须对应真实观测。后端证据可以留档实测不符值供诊断；前端还要等声明的必验后端依赖在同一 attempt、同 SHA 下已提交且与预期相符，不能先填预期值或代交。引擎按角色保存 `contributions`，同 attempt、同 SHA 的再次提交只更新该角色并保留另一方仍有效的贡献；合并后的共享正文仅供阅读，门禁重新解析各角色原始围栏。旧任务没有 `owner` 时才沿用不带 `--role` 的整份报告提交。每次提交后执行 `$CTL deliver <id> --json`，由 CLI 重跑规定检查并判断状态；提交本身不推进状态，不要再手工重复跑同一套结构化检查。收到 `task.frontend_evidence_requested` 时先核对任务仍为 `deployed`、当前 attempt 和部署 SHA，并确认所列场景仍有待取证项；revision/store commit 仅供追溯，正常补证或验收推进它们不算过期。任务已结束、attempt/SHA 已变化或所列场景均已提交时才跳过，不提交、不 deliver、不 accept，绝不把请求当作已验收或已取证。

### 提交信息脱敏（git commit）

`accept` / 验收推进这类操作会由 CLI 写进交接仓的 Git 历史。凡是**你要写或代写提交信息**的场合——`git commit -m ...`、执行器的 `commit_message`、`accept --reason` 生成的提交等——**任务号码与任务名称都要脱敏**。它们只是驱动本次执行的任务数据，跟这次交付的功能修复无关，没有理由透露在提交历史里：

- 任务号码：不得把 `ho-YYYYMMDD-...` 这类任务 ID 写进提交信息，包括 `handoff(ho-xxx): ...` 这种前缀、正文和结尾。
- 任务名称：不得把任务的 `title` 或能反推出任务的标题性文字写进提交信息。
- 提交信息只描述**做了什么、为什么做**，用中性、可复用的措辞；任务与需求的对应关系留在交接仓的任务单、审计事件和面板里，不进 Git 提交历史。

这条与既有脱敏要求同级：凭据、token、Cookie、签名 URL、客户身份、原始业务数据不能进交接仓，任务数据（任务号码、任务名称）也不能借提交信息泄漏到 Git 历史。

## 与原前端会话互相提问

交接两端都能在原会话里直接发问，不必把问题搁在工单里等人工转达：

- **后端 → 前端（原生 `ask_user_question`）**：需求、接口字段、验收口径、dev 数据、授权范围或证据归属有歧义且会影响实现或交付结论时，在后端 Agent 会话里优先调用原生 `ask_user_question` 主动提问（一次 1–3 个问题、给可选项）。问题经 `frontend-listener` 回推到创建本任务的原前端会话，答复在 120 秒 Agent 优先期内回到同一个挂起的工具调用。这只是澄清已有需求，不是操作者身份或审批证明；不要用提问请求额外权限，真实授权仍走独立流程。超时无答复时按已给约束继续，并在报告的「未验证项」注明待确认点。可用 `$CTL agent-question <id> <question-id>` 查阅提问，`--human` 转面板人工回答；面板回复同样回到挂起的原后端会话。
- **前端 → 后端（只读协作追问）**：前端在原会话用 `$CTL conversation <id> --request-id <唯一ID> --from-file <问题文件> --json` 发送 `question`；重试必须复用同一 `--request-id`。Studio 的 `ConversationPump` 会把它作为只读追问注入后端会话，后端仅凭已有上下文简明答复，不调用工具、不改代码。`--kind change` 需配置 `panel.conversation_changes: true` 且由后端人工审批，不会自动合并或部署。
- 能由任务单、契约或结构化检查确定的事实直接查，不要为「确认一下」反复打断对方；提问也不改变任务状态和会话绑定。

## 不要

- 不改后端代码，不改任务单 JSON。
- 若已通过 `handoffctl amend` 修正 verification 契约，先用 `handoffctl reverify` 回到 `deployed`，再运行 `deliver`；不要把契约错误变成新的 Codex attempt。
- 环境 SHA 不一致时，不要「先跑跑看」。
- 不把超时说成通过，不把部分通过说成全绿。
