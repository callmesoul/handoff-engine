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
2. 若任务要求共享验收报告，先检查当前 attempt 的报告已入共享任务单；缺失时停止。状态不到 `deployed` 时，轮询版本接口；`observed_sha == merge_sha`，或 Git 提交图证明目标是当前 dev 的祖先，均算已部署；
3. 部署超时写 `deployment.status=timeout` 和结构化环境异常，**报「部署没完成」，不把任务判成失败**；
4. 环境 SHA 对不上就延期验收，不跑检查、不写 `verified` 或 `failed`；
5. 跑 `acceptance.checks`，逐条记真实状态、严重级别、耗时、脱敏输出和结构化失败原因；
6. 检查严重级别分为 `blocking`（默认）、`repairable`、`warning`：前两者失败会阻断，`warning` 失败只记录警告；
7. 仅有 DNS、网络、版本探测等可重试环境异常时回到 `deployed`，写 `verification.deferred`，稍后可直接重验；
8. 验收前后各读一次版本接口；即使两版都包含目标，验收过程中 SHA 发生变化仍延期验收，结果不采信；
9. 没有阻断失败且环境稳定时写 `verified`；可能是“通过但有警告”。

## 怎么回报

按结果分支，原文优先，不要总结成「大概没问题」：

- `verified`：列出检查结果和 `observed_sha`；`warning_count > 0` 时明确写“通过但有警告”，并列出警告的结构化原因。若声明了 `acceptance.report`，先运行 `$CTL report <id>`，按要求核对结论、证据和未验证项；共享正文不完整时不要 `accept`。`/version` 只证明部署版本、不能替代报告。然后按 `contract` 对齐前端调用代码。前端在自己环境验收通过后，运行 `handoffctl accept <id> --reason '前端验收通过'`（或让用户点交接面板的「前端已验收」按钮）把任务标记为 `frontend_accepted` 终态。
- `failed`：贴失败检查的 `id`、`severity`、`category`、期望/实际值、修复建议与脱敏输出，附 `observed_sha`。
- `verification_deferred`：明确说明这是可重试的环境异常，任务仍为 `deployed`、未判失败，并给出 `remediation`。
- `deployment_not_ready`：说明目标 SHA 和当前观测 SHA，让用户决定等还是重部；这不是任务失败。
- `environment_drift`：说明当前环境无法证明包含目标版本，验收已延期且任务未判失败。
- `not_ready`：只报当前状态，继续等。

## 不要

- 不改后端代码，不改任务单 JSON。
- 若已通过 `handoffctl amend` 修正 verification 契约，先用 `handoffctl reverify` 回到 `deployed`，再运行 `deliver`；不要把契约错误变成新的 Codex attempt。
- 环境 SHA 不一致时，不要「先跑跑看」。
- 不把超时说成通过，不把部分通过说成全绿。
