# Handoff Engine 交接协议

## 目的

前端在 codex 会话里，把需要后端实现的部分直接交给后端的 codex，后端做完再把结果送回来。全程不靠人肉转发、不靠截图、不靠复述。

要解决的三件事：

1. 上下文断在人际边界。前端说「接口要个 status 字段」，后端得再问一遍含义。
2. 交付靠嘴。谁改了什么、什么时候能验，全靠问。
3. 验收靠猜。后端说好了，前端不知道验的是哪个版本。

## 不做什么

**不同步 `~/.codex/sessions`。**

Codex 会话是本地文件（`sessions/YYYY/MM/DD/rollout-*.jsonl.zst`，zstd 压缩）。跨机器搬它，cwd、项目路径、模型版本全对不上，`resume` 会崩。所以交接的不是会话，是任务单加代码。

**不自动推主干。** 后端产物只到 `feat/<id>`，合 dev 要过 gate。

**不共享任何凭据。** 每台机器用自己的 codex 登录态。

---

## 功能

### 1. 发起交接

前端在会话里说一句「这块要后端做」，`/handoff` 从当前上下文抽出：

- 需求描述、验收标准、不在范围内的事
- 接口契约（openapi 片段、字段含义、类型定义）
- 复现材料（报错堆栈、请求响应、截图路径）
- 前端侧的 `git diff --stat`（说明自己改到哪了）
- `base_commit`：发起时的 commit，后端必须基于它开分支

产出 `handoffs/<id>.json`，commit 推送到交接仓库。

**不塞整段会话。** 几十万 token，后端读不完还费钱。

### 2. 送达

交接仓库单独一个 clone，只放任务单，永远 clean。跟任何人的工作目录隔离。

如果自动化用独立工作目录，用 `git worktree add --detach`，不重复拉历史。但要注意：

- 同一分支不能同时 checkout 到两个 worktree，必须 `--detach`
- `git stash` 是全局的，别在交接仓库里用
- 不能 `rm -rf`，要 `git worktree remove`，否则留孤儿记录

只走 API 合并的场景，连 worktree 都不需要，`git fetch` 就够。

### 3. 后端执行

watcher 轮询交接仓库，捞出 `assignee=backend` 且 `status=open` 的单，在自己的项目目录跑：

```
codex exec --sandbox workspace-write --cd <后端项目> "读 handoffs/<id>.json，按 requirement 与 acceptance 实现，改动留在 feat/<id>，不要碰主干"
```

跑完回填分支名、commit sha、测试结果。状态转 `merged` 或 `failed`。

`sandbox` 必须开。无人值守，它不会问你。

### 4. 合入与部署

`feat/<id>` → `dev` → 验收 → `main`。

dev 合进去自动触发部署。合并这一步是 gate，不让 codex 直接合。

自动合的条件，三条全满足：

- CI 全绿
- rebase 到最新 dev 无冲突
- 改动路径都在 `out_of_scope` 之外

有一条不满足就留给人。

合并走平台 API，不做本地 `git merge`：

```bash
gh pr merge "$PR" --squash --auto
```

本地一次 merge 都不做，所以任何人工作区的未提交改动都影响不到它。

部署两个硬要求：

- **绑 sha，不绑分支。** 用合并后的 commit sha 触发。绑分支的话，排队期间 dev 又前进了，部出来的是别人的代码。
- **串行加锁。** 同一环境同时只跑一个部署。两个人五分钟内先后合，第二个排队。

dev 环境需要 `/version` 返回当前运行的 commit sha。没有这个，验收就是对着空气打拳。

### 5. 验收

前端运行 `handoffctl deliver <id>`：

1. 轮询 `/version`，等 SHA 等于目标合并提交，或用 Git 提交图证明当前 SHA 已包含目标提交。超时或无法证明时延期，不视为验收失败。
2. 跑 `acceptance.checks`，逐条记录严重级别、状态、脱敏输出和观测 SHA；若验收期间 SHA 变化，结果不采信。
3. 版本稳定且没有阻断失败时，按下述证据门禁决定是否进入 `verified`。

`acceptance.checks` 只接受结构化 HTTP、OpenAPI、已登记脚本或套件，不接受 shell 字符串；见 [任务草稿示例](task-draft.example.json)。可自动化的业务回归应落实到业务仓，由项目维护者审核并在实际交接仓的 `config/checks.yaml` 登记为 `repo_scripts` 或 `test_suites`；任务以 `repo_script` 或 `test_suite` 引用相同的 `repo` 和 `name`，显式设 `severity: "blocking"`。注册项目检查不是在任务里临时写命令，也不是用 `/version` 或接口契约来替代业务回归。

#### dev 联调和业务证据门禁

- 在 `requirement` 写清数据负责人（准备并维护 dev 数据）、授权流程（申请/审批人或渠道、最小权限、获批后的取用方式）、前端验收负责人及实际执行人。发单前确认这些安排；不添加自造字段。只记录脱敏场景、数据别名和公开 secret 引用；不得把 token、Cookie、签名 URL 或原始业务数据写进任务单、契约、附件、报告或日志。
- 按证据项分工：已获授权且能从页面、用户流程或公开业务接口验证的，优先由前端实现用例、执行并提供脱敏结果；只有依赖后端内部状态、独有工具或权限的才交给后端。取证和写入交接仓是两件事：目标侧可以汇总前端提供的本轮证据，不需要重新执行前端场景。
- 混合任务用 `acceptance.evidence_scenarios.<id>.owner` 固定分工。字段值只能是 `backend` 或 `frontend`；一旦出现任一 `owner`，同单所有场景都要显式声明。`frontend` 必须带 `depends_on` 数组，元素只能是同单的必验后端场景 ID（没有依赖用 `[]`）；`backend` 不得带 `depends_on`。不能指向自己、可选场景、未知或重复 ID，也不能以传递依赖把后端场景交回前端。无 `owner` 的旧快照仍可读取；新发单和 `amend` 必须显式分工。未声明 `owner` 的历史场景沿用旧规则，不因升级突然变成缺证据。分工只是执行职责，不是鉴权边界；各执行方必须实际完成自己的场景。
- `acceptance.report` 描述报告要求：场景、执行者、观测环境与 SHA、预期/实际结果、证据及未覆盖项。新建前端→后端任务的默认共享报告要求本身不启用下述门禁。`require_business_evidence` 是草稿和任务顶层的可选布尔值，缺省 `false`，省略时不改变原有部署和检查流程。需要真实场景结果才能验收时才设为 `true`；报告不能代替可自动化的阻断检查。
- 开启门禁后，当前 attempt 的 `result.report` 必须来自实际执行器报告（`source: "runner"`）或显式提交（`source: "submitted"`）。引擎生成的检查摘要（`source: "engine"`）、来源未标记的历史报告或其他 attempt 的报告均不满足门禁。机器校验来源和轮次；负责人仍须核对业务结论。
- 有分工的场景证据按角色保存到 `result.report.contributions.{backend,frontend}`，每份包含 `attempt`、从该份 `handoff-evidence` 解析的 `observed_sha` 和脱敏正文 `body`；顶层 `body` 是便于人阅读的汇总，门禁会重新解析各角色贡献，不信任汇总中的抄写值。后端 worker 的有效报告只记作 `backend` 贡献，不允许用它替代 `frontend`；缺失、格式错误或含无权限场景的报告不记该角色贡献，也不会阻断 `deliver` 返回明确的缺项。显式提交只能写自己的场景，后端实测不符可作为真实观测留档并诊断，前端还要先满足所依赖的后端实测。修正同一 attempt、同 SHA 的贡献替换该角色旧值并保留另一个仍有效的角色；SHA 或 attempt 改变则丢弃旧贡献，旧报告不会成为新版本的实测。
- 环境稳定且无阻断失败，但缺少合格证据时，验收返回 `awaiting_business_evidence`，保留通过的检查结果，任务仍为 `deployed`，不是 `failed`、`verified` 或 `frontend_accepted`。分工任务按角色运行 `handoffctl submit-evidence <task-id> --attempt <N> --role backend|frontend --from-file <redacted.md>`；没有 `owner` 的旧任务不传 `--role`，保持整份报告替换的向后兼容行为。`<N>` 为当前 attempt（至少为 1）；文件为 UTF-8 脱敏正文（最多 12,000 字符），不能只有链接或路径。提交有审计记录、不改变状态；再运行 `handoffctl deliver <task-id>`。`acceptance.report` 与分工的职责说明仍须让执行人知道何时开始取证。
- 分工任务在自动检查通过、版本稳定且需要前端实测时，由 `deliver`（或等待期间的后端补证提交）唤醒原前端会话。只有在**当前 attempt 与部署 SHA** 下，某前端场景的所有必验后端依赖均有实测且与预期相符，才把该场景列入取证请求；后端缺测或实测不符不会提前催前端，也不会用预期值冒充观测；前端已提交当前 attempt/SHA 的真实观测（即使不符预期）也不重复催交，只由最终验收报告实测不符。事件为 `task.frontend_evidence_requested`，携带任务标识、attempt、观测 SHA、`scenario_ids` 和存储提交号；它使用与完成通知相同的受控入队、签名投递及重试路径，但**不是** `task.completed`，不改变状态、不自动签收、不绕过最终 `deliver`。相同任务、attempt、SHA 和场景集合的去重键只成功入队一次；新增就绪场景会发送更新后的稳定集合。通知通道失败只记录可核对的状态，不把缺证据改为失败或已验证；已授权的前端也可按缺项显式提交。
- 业务实测证据写进本轮共享报告正文，不另存一份。Studio 在任务详情的「共享报告」里展示，符合补交条件时可在同处手工编辑，或先生成 AI 草稿再核对提交。
- 前端用 `handoffctl report <id>` 阅读报告；`/version` 只证明部署版本。任务进入 `verified` 后，仍须由前端验收负责人核对证据并确认前端验收，才可 `accept`。

**逐场景机器核对（可选）**：启用 `require_business_evidence` 后，可以在任务草稿的 `acceptance.evidence_scenarios` 里独立约定预期和负责方。例如后端负责必验场景、前端负责仅需页面直接确认的可选场景：`{"anonymous-denied": {"expected": 403, "owner": "backend"}, "legacy-entry": {"expected": 200, "required": false, "owner": "frontend", "depends_on": []}}`。默认必验，至少要有一个必验场景；新任务的显式分工规则见上文。`acceptance.report` 仍写场景步骤、数据别名和负责方。共享报告的 Markdown 正文除脱敏说明外，加上一个 `handoff-evidence` 围栏（下面的 SHA 为格式示例，提交时必须换成实测版本）：

````markdown
```handoff-evidence
{"observed_sha":"1111111111111111111111111111111111111111","scenarios":{"anonymous-denied":403}}
```
````

- 实测值必须是与约定预期类型和值相同的 JSON 标量。`null` 是明确的实测值，不等于缺少该场景。可选场景未覆盖或结果不符只在报告说明，不阻断。只写真实实测；自动探测不能替未覆盖的场景补值。分工时每个角色围栏只列自己的场景 ID；引擎合并的只是已提交的实测记录，不推断场景实际发生了什么。
- 引擎核对必验场景和本次验收观测的 SHA，`deliver --json` 在 `evidence_gap` 中列出缺失或不匹配的场景 ID。它核对的是**提交的观测记录**，不替代业务负责人复核，也不把 SHA 当成业务结果。
- 不声明 `evidence_scenarios` 的既有任务继续兼容原报告：将预期/实际写清，例如「预期 HTTP 403；实际 HTTP 403」，未覆盖项单列。自由文本无法可靠核对每个必验项；需要严格核对的任务应声明场景。启用新字段前先更新读写交接仓的引擎实例。

### 6. 并行，不串行等

`contract` 里定死 openapi，前端先用 MSW 或 Prism 起 mock，页面照写。后端交付后把 baseURL 切到 dev，跑一次契约测试。

前端从第一天就不阻塞。

---

## 任务单

```json
{
  "id": "ho-20261030-001",
  "title": "",
  "from": { "role": "frontend", "session": "" },
  "to": { "role": "backend" },
  "repos": { "backend": "org/api", "frontend": "org/web" },
  "base_commit": "",
  "requirement": "",
  "contract": {
    "openapi": "contracts/ho-20261030-001.yaml",
    "endpoints": [
      { "method": "GET", "path": "/api/x", "req": "", "res": "" }
    ]
  },
  "repro": { "error": "", "logs": "", "screenshots": [] },
  "acceptance": { "base_url": "", "checks": [] },
  "out_of_scope": [],
  "status": "open",
  "result": {
    "branch": "",
    "commit_sha": "",
    "pr": "",
    "deploy_sha": "",
    "migration": "",
    "notes": ""
  },
  "created_at": "",
  "updated_at": ""
}
```

`migration` 不是必填项。交接范围只到 develop 分支的代码交付，不承担数据库迁移——建单时可以整体省略这个字段，缺省视为「不需要迁移」。若确有迁移诉求，再写 `required: true` 并交清计划与回滚；这类任务要人工批准，且不会因为迁移声明而阻断自动合并（`deny_auto_merge_if_migration_required` 默认关闭）。

状态机：

```
… → merged → deployed → verifying → verified → frontend_accepted
                 ↑          │
                 └──────────┘ 缺少必需业务证据（awaiting_business_evidence）
```

`verified` 表示部署对齐、无阻断检查失败且满足已启用的业务证据门禁；前端在自己的环境里验收成功后再标记
`frontend_accepted`（前端已验收），作为终态记录。两处入口等价：`handoffctl accept <id>`
或交接面板任务抽屉的「前端已验收」按钮。

---

## 硬约束

| 约束 | 原因 |
|---|---|
| 后端只出 `feat/<id>` | 无人值守的 codex 不知道 dev 上压着谁的活 |
| 合 dev 要过 gate | 同上 |
| 部署绑 sha | 防环境漂移 |
| 部署串行 | 防并发顶掉 |
| 自动化不碰人的工作区 | 未提交改动会毁掉流程 |
| `acceptance` 可执行 | 否则验收靠猜 |
| dev 有 `/version` | 否则验的是哪版都说不清 |

---

## 链路

```
前端会话 ──/handoff──▶ handoffs/<id>.json ──git──▶ 后端 watcher
                                                      │
                                                  codex exec
                                                      │
                                                  feat/<id>
                                                      │
                              gate（CI 绿 + rebase 干净）│
                                                      ▼
                                                    dev ──自动部署──▶ /version
                                                      │
前端会话 ◀──/deliver────────────────────────────────────┘
```
