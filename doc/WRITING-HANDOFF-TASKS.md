# 交接任务怎么写：减少重复验收与补证

目标不是少测，而是让必验项真正能拦住交付，不让前后端对同一个断言重复取证。

## 发单前：先拆大任务，再定会话

- **大任务先拆**：命中多个独立业务目标、多个独立接口/模块/服务、跨目标仓或环境、调查/实现/迁移/补证阶段混杂、或需要多套独立验收数据/权限时，先拆成能各自验收的小单。CLI 与 Studio 都会拦下明显超大的草稿：`acceptance.evidence_scenarios` 达到 8 个、requirement 达到 12000 字、或达到 8000 字且至少有 8 个 `## ` 章节。确实无法拆分时，CLI 需在草稿顶层填 `split_exception` 并在用户确认后加 `--confirm-split-exception`；Studio 需填写理由并勾选确认。理由至少含 12 个文字或数字、最多 500 字符，脱敏后记入 `task.created` 事件，不写进任务正文。不得靠删场景绕过检查。
- **依赖决定何时发单**：独立且前提齐备的单可并行发；依赖前置结果的单先保留计划，待前置完成、核实状态及产出并补齐草稿后，再逐单 preflight + create。创建顺序不是后端依赖门禁；回报时区分已创建任务与尚未发出的计划。
- **一会话一任务**：CLI 默认拒绝在已有任务的会话创建新单。第 2 张及以后任务应先在当前项目下新建会话。DSH 优先用 `handoffctl start-session --from-file <UTF-8发单说明> --source-path <前端仓> --request-id <稳定子任务标识>` 自动交接到同 workspace 新会话；任务 ID 以新会话的 `create` 结果为准。超时或响应丢失时复用同一 request id、说明和参数重试或核实目标；确认尚未交接前不得人工另建或旧会话补发。确定不支持/尚未交接时才提供人工交接说明并暂停建单。只有用户明确要求留在当前会话时才用 `--allow-shared-session`，并提醒多张单的通知将回到同一会话。原单的修订、重验和补证不受影响。操作细节见 [handoff skill](../.agents/skills/handoff/SKILL.md#大任务拆分与会话分配)。

## 发单前，把四件事写清楚

| 要写什么 | 写到什么程度 |
| --- | --- |
| **改动与边界** | 写清接口或业务动作、改前和改后行为，以及哪些行为保持不变。待产品决定的问题单列。 |
| **怎么判通过** | 每个必验场景给一个 ID，写明前置条件、操作和预期结果，并把它落实到门禁配置。需求正文里的场景 ID 不会自动生成门禁。 |
| **谁来验证** | 能从页面或已授权业务接口观察的结果，由前端验证；必须访问内部队列、回调或存储状态的，由后端验证。混合场景按断言拆分。 |
| **在哪测、留什么** | 写明本地隔离或 dev、测试数据负责人、授权方式和执行人。只留脱敏的场景 ID、预期/实际值、环境、观测 SHA 和必要材料，不附完整日志、Cookie、令牌或真实客户数据。 |

### 把必验项放进真正的门禁

- **能自动验证**：写入 `acceptance.checks`，必验项显式设 `severity: "blocking"`。可选用结构化 HTTP、OpenAPI 契约比对，或已登记的脚本/测试套件。同一个业务断言不再要求人工截图或录屏。OpenAPI 比对不验证业务行为，`/version` 只证明版本；本地检查也不会自动变成 dev 实测。
- **必须实测且无法由自动检查充分证明**：在草稿顶层开启 `require_business_evidence: true`，在 `acceptance.report` 写清场景、预期、执行方和最小证据。如需机器逐项核对，在 `acceptance.evidence_scenarios` 按 ID 配置标量 `expected` 和 `owner`（默认必验，至少一项必验）。报告要求本身不是门禁；不要把同一断言同时配置为自动检查和人工实测门禁。
- **逐场景写明执行方。** 新任务每个场景都必须显式写 `owner: "backend"` 或 `owner: "frontend"`。前端场景另写 `depends_on`（没有前置项写 `[]`），列出它依赖的必验后端场景 ID；后端场景不得写 `depends_on`，依赖只能指向前端场景所依赖的必验后端场景。没有 `owner` 的旧草稿仍可读；一旦存在 `owner`，整张单就按严格分工校验。新发单或修订会要求补齐分工。`owner` 不是访问权限，前端依赖只表示本版本的前端取证要等相应后端观测已实测且与预期相符；不要把同一断言分给双方重复取证。
- **还不确定哪里有问题**：先发调查单，写清要核对的事实和调查输出，不把定位、修复、部署和所有边界验收都绑在一起。

#### A 类 / B 类：先分类，再写场景

对每个必验场景先问一句：**能不能用一条已登记的命令从 dev 得到明确的 true/false？**

- **A 类（能）**：必须写进 `acceptance.checks` 的 `repo_script` blocking 检查，**不得**开 `require_business_evidence`。这样 `deliver` 自己跑脚本、自己判定，任务不会停在 `deployed / awaiting_business_evidence`，也不需要人写证据报告。
- **B 类（不能）**：才开 `require_business_evidence: true`，在 `acceptance.report` 约定场景、预期、执行方和最小证据；需要逐项机器核对时填 `acceptance.evidence_scenarios`。

dropspot-api 已登记两个 A 类脚本（`tools/dev_evidence.py`，`config/checks.yaml` 有完整覆盖清单）。下表是**脚本实际打印的 check 名**，发单时 `acceptance.checks` / `evidence_scenarios` 的场景 ID 请直接使用这些名字；任务报告里自行起的别名（如 `qa-fixture-rebuilt`、`portal-permission-boundary`）不会被预检识别为已覆盖，不要凭别名断言覆盖：

| 脚本名 | `--suite` | 已覆盖的场景 ID |
| --- | --- | --- |
| `dev-evidence-host-payout` | `host-payout` | `fixture-slot-selected`、`fixture-seed-consistent`、`small-payable`、`outstanding-no-confirm-evidence`、`fixture-untransferred`、`db-consistency-invariant`、`paid-real-confirmations-preserved`、`missing-bank-details`、`manual-confirm-idempotent`、`manual-confirm-conflict`、`boundary-unauth-401`、`boundary-badsession-401`、`boundary-nobilling-403`、`boundary-invalid-period-400`、`boundary-invalid-status-400`、`boundary-unknown-id-404`、`boundary-future-time-400` |
| `dev-evidence-notification-inbox` | `notification-inbox` | `seed-deliver-inbox`、`list-filters`、`list-unread-filter`、`unread-count`、`mark-single`、`mark-single-idempotent`、`mark-all`、`account-isolation`、`sse-targeted`、`sse-refresh` |

命中上表的场景写成人工证据，是最近一批任务反复需要补证的根因。发单前跑
`python "$HANDOFF_ROOT/config/preflight_draft.py" <draft.json>`（返回 1 必须改草稿），
它会拦截这类误配和同一断言的双重门禁。

**需要阻断检查或逐场景证据校验时，发单前配置好。** Studio「新建任务」会把 `acceptance.checks` 初始化为空。用[结构化草稿](task-draft.example.json)及 `handoffctl create --from-file <draft.json> --source-path <前端仓库路径>` 创建，发单后用 `handoffctl show <id> --json` 核对实际配置。`amend` 可以在 `deployed` 或验收失败时修订检查契约，但不能补开顶层 `require_business_evidence`，也不能新增或改写已有的共享报告要求。未配置业务检查或证据门禁时，仅部署对齐也可能得到 `verified`；这既不证明业务通过，也不等于 `frontend_accepted`。

## 示例：Add Place 的 Spot 照片校验

**不推荐：**「修一下照片问题，新建、追加、历史数据都验一遍，前后端各出一份证明。」

**推荐：**「新建和追加 Spot 时校验三张屏幕照片。本单不回填历史数据；本例假设产品已确认，编辑历史 Spot 的非照片字段时不触发新规则。」

| 场景 ID | 操作与预期（其余输入有效） | 验证方式 |
| --- | --- | --- |
| `new-three` | 新建 Spot，三张照片齐全 → 成功 | 已登记的接口回归 |
| `new-missing` | 新建 Spot，少一张照片 → 拒绝，返回约定错误码 | 已登记的接口回归 |
| `append-three` | 追加 Spot，三张照片齐全 → 成功 | 已登记的接口回归 |
| `append-missing` | 追加 Spot，少一张照片 → 拒绝，返回约定错误码 | 已登记的接口回归 |
| `existing-edit` | 编辑历史 Spot 的非照片字段、不更换原照片 → 不因本次规则失败 | 优先用回归覆盖；确需 dev 历史数据时，指定一名执行人记录脱敏结果 |

新建和追加使用独立测试数据；重跑前重置相应数据，避免前一场景影响后一场景。已有回归覆盖的直接引用，不另写一套或要求截图。发单时填实际接口、字段和错误码；历史兼容条件先确认，不要同时标成「必验」和「待确认」。

## 发单模板

写完后先跑 `python "$HANDOFF_ROOT/config/preflight_draft.py" <draft.json>`，通过再 create。

```text
标题：<业务动作 + 要修正的行为>
目标：<现状 → 期望；接口/页面、关键字段或错误码>
不做：<保持不变的行为或边界>
前置条件：<环境、数据及负责人、授权方式；不贴凭据>

自动必验（acceptance.checks，severity: blocking）：
- <检查 ID>：<类型及配置，或已登记回归的 repo/name>。
  覆盖：<场景 ID；前置条件；操作 → 预期>。

必须实测（没有则写无，不开启证据门禁）：
- <场景 ID>：<为什么自动检查不够；前置条件；操作 → 预期>。
  执行方：<前端 / 后端>；最小证据：<脱敏实际值及必要材料>。
  有必验实测项时：require_business_evidence: true，并写 acceptance.report。
  需要逐项机器核对时：填 acceptance.evidence_scenarios 的 ID、expected 和 owner；
  前端场景写 depends_on: [<必须是本单必验后端场景的 ID>]，没有依赖写 []。

待确认：<产品或环境前置项；没有就写无>
```

## 原单补证：人只补缺项，自动检查照常重跑

1. **只缺证据，不取消重发、不重启实现或部署。** 先用 `handoffctl show <id> --json` 和 `handoffctl report <id>` 查看现状。只有任务仍为 `deployed`、已开启证据门禁且属于当前 attempt（至少为 1）才可提交。按场景分工的任务必须运行 `handoffctl submit-evidence <id> --attempt <N> --role backend|frontend --from-file <redacted.md>`，文件只能包含该执行方负责的场景，且 `observed_sha` 要是当前部署实测版本。引擎把双方在**同 attempt、同 SHA** 下的有效证据合并核对；一次提交只替换本角色的贡献，不覆盖另一方的有效实测。报告缺失、版本失效或实测不符不会拿另一方的结果顶替。没有分工的旧任务仍按后端目标侧提交整份报告（不传 `--role`，会整体替换正文）。提交不推进状态；随后运行 `handoffctl deliver <id> --json`，引擎重跑已配置的检查，不把上次通过当作本次结果。
2. **同 SHA 也要确认旧证据仍有效。** 只复用同 attempt、同环境、同观测 SHA、验收契约及所依赖的数据、配置和权限仍适用的结果；无法确认时重测受影响项。共享 dev 先准备数据、权限和执行人，再与部署负责人约短窗口，覆盖采证和最终验收。采证中换版就停止拼接证据，待环境稳定后只补当前版本缺失或失效的场景。
3. **没测与测了不符分开处理。** 读 `evidence_gap`，未测或失效的按分工补；结果与预期不符的记录真实值，交由负责人排查缺陷或核对验收约定，不当成少传了一份证明。引擎检查摘要、本地隔离测试和 `/version` 都不能替代 dev 业务实测。

### 逐场景证据的最小格式

例如草稿中约定 `"evidence_scenarios": {"legacy-edit-saved": {"expected": true, "owner": "backend"}}`。共享报告正文（分工任务里是**本角色提交的正文**）注明 attempt、环境及必要的脱敏背景，并包含**一个**如下的围栏。将示例 SHA 换成完整的 40 位小写实测 SHA（不是目标合并 SHA，除非两者实际相同），`scenarios` 只填本角色负责的已约定场景，值为真实 JSON 标量，类型和值都要与预期一致才能通过。缺测不要填预期值冒充实测，单有自然语言也不能通过逐场景门禁。

````markdown
```handoff-evidence
{"observed_sha":"1111111111111111111111111111111111111111","scenarios":{"legacy-edit-saved":true}}
```
````

完整约束见[交接协议：业务证据门禁](HANDOFF-SPEC.md#dev-联调和业务证据门禁)。


分工草稿的片段（`backend-ledger` 由后端验，`frontend-result` 必须等该后端实测匹配后才能由前端提交）：

```json
{
  "require_business_evidence": true,
  "acceptance": {
    "evidence_scenarios": {
      "backend-ledger": {"expected": "posted", "owner": "backend"},
      "frontend-result": {"expected": "visible", "owner": "frontend", "depends_on": ["backend-ledger"]}
    }
  }
}
```

自动检查通过且部署 SHA 对齐后，引擎不会把已分工给前端的场景计入后端缺项。它先等相应后端依赖实测就绪，再通过原前端会话的 `task.frontend_evidence_requested` 事件通知前端用例执行人。通知不是验收结果：前端仍须实际取证并以 `--role frontend` 提交，再运行 `deliver`。若没有已配置的前端通知地址，可显式提交；没有新前端证据或结果不符时，任务继续停在等待状态。
