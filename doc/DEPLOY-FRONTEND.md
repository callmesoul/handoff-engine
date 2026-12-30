# 前端部署与使用

前端机器需要两个独立 checkout：

- Handoff Engine：安装 CLI、skills 和可选 DSH 插件。
- 私有 Handoff Store：保存团队配置、任务、事件、契约与附件。

安装步骤见 [`DEPLOY-AGENT.md`](DEPLOY-AGENT.md)。以下示例假设：

```bash
export HANDOFF_ENGINE_ROOT=~/code/handoff-engine
export HANDOFF_ROOT=~/code/handoff-store
export PATH="$HANDOFF_ENGINE_ROOT/.venv/bin:$PATH"
```

## 本机配置

```bash
cp "$HANDOFF_ROOT/config/local.yaml.example" "$HANDOFF_ROOT/config/local.yaml"
```

在 `local.yaml` 中填写本机业务仓路径、环境覆盖、执行器位置和密钥文件路径。该文件必须被交接仓 `.gitignore` 排除。

前端机器通常只需要源业务仓权限和私有交接仓权限；不需要后端业务仓写权限。

团队使用内网主仓时，保留 `HANDOFF_ROOT` 和面板目录，只切换交接仓的 `origin`。SSH 连接复用与同步测速见[内网交接仓部署](DEPLOY-LAN-STORE.md)。

## DSH 插件边界

前端部署安装 `dsh-plugin/`（完成事件回推）和 `dsh-handoff-panel/`（前端跟踪/验收面板）。新建后端任务请在会话中使用 `handoff` 技能创建；`dsh-handoff-studio/` 是后端执行机专用面板，前端机器**不要安装**；历史上误装的应从当前 DSH profile 移除。

`dsh-handoff-panel` **只在前端部署安装**。其默认启动命令为：

```bash
handoffctl --root "$HANDOFF_ROOT" panel --role frontend --no-open
```

前端角色使用独立页面和受限 API，不提供执行器、自动模式、认领/重试/释放租约、推进、通知重放或执行日志。Windows DSH + WSL 源码的 staging 与 profile 安装命令见 [`../dsh-handoff-panel/README.md`](../dsh-handoff-panel/README.md)。后端部署不得安装此插件。

## 自检

```bash
handoffctl --root "$HANDOFF_ROOT" doctor --role frontend
handoffctl --root "$HANDOFF_ROOT" validate
```

## 创建任务

```bash
handoffctl --root "$HANDOFF_ROOT" create \
  --from-file /tmp/handoff-draft.json \
  --source-path ~/code/web \
  --contract /path/to/openapi.yaml
```

`create` 会：

1. 从源业务仓读取完整 commit SHA 与仓库标识；
2. 校验 scope、迁移信息和结构化验收检查；
3. 把契约/附件复制进交接仓并记录 SHA-256；
4. 原子写入任务与审计事件，commit 并 push；
5. 在配置通知时唤醒后端 worker。

不要直接编辑 `tasks/*.json`，也不要让任务携带任意 shell 命令。

## 查询和验收

```bash
handoffctl --root "$HANDOFF_ROOT" show <task-id>
handoffctl --root "$HANDOFF_ROOT" events <task-id>
handoffctl --root "$HANDOFF_ROOT" deliver <task-id> --json
```

`deliver` 只有在部署版本包含目标 merge SHA、验收期间环境未漂移且全部结构化检查通过时才写 `verified`。前端人工联调完成后：

```bash
handoffctl --root "$HANDOFF_ROOT" accept <task-id> --reason '前端验收通过'
```

## 会话恢复

创建任务时，CLI 使用 `CODEX_THREAD_ID` 或 `DSH_SESSION_ID` 登记原会话；普通终端需显式传 `--source-thread`。完成事件由 `frontend-listener` 恢复原会话：

```bash
handoffctl --root "$HANDOFF_ROOT" frontend-listener
handoffctl --root "$HANDOFF_ROOT" notifier
```

这些常驻进程应从引擎虚拟环境启动，但 `--root` 始终指向私有交接仓。

后端原生提问也通过 `frontend-listener` 回推。前后端均须升级；新任务创建时必须已登记原会话，且后端收到带该任务回调地址的签名创建通知。原前端会话内的 `handoffctl` 要能访问同一交接仓，并能读取宿主提供的 `CODEX_THREAD_ID` 或 `DSH_SESSION_ID`。Windows DSH + WSL 工作区时，请在 WSL 运行 CLI 并确认 `WSLENV` 传递宿主会话变量，不要手动填入冒充会话的 ID。没有有效原会话、绑定已换、原 Agent 转人工或优先期结束时，在任务面板回答即可。

可在私有仓的 `config/local.yaml` 中为恢复动作指定模型，两项均为可选：

```yaml
notifications:
  restore_models:
    codex: gpt-5.3-codex
    dsh:
      provider: deepseek-account
      model: deepseek-chat
```

省略 `codex` / `dsh`（或设为 `null`）时不会切换模型，由恢复会话沿用自己的选择；配置后则在每次恢复、投递完成消息之前切换。DSH 必须同时给出 `provider` 和 `model`，因为模型 id 在不同 provider 下可能重名。DSH 使用宿主官方 `selectModel` 接口，该接口还会把成功选择保存为当前 profile 的新会话默认模型。

## DSH 升级后自测

打开前端任务面板，点击工具栏的 **测试前端服务**。面板逐项检查本机完成通知监听器、配置的后端回推地址（`completion_url`）是否能在本机访问、本机/系统防火墙是否放行 `allowed_cidrs` 来源访问监听端口、后端服务（`notifications.url` 的 `/healthz`）是否可达且唤醒路由强制签名校验、DSH 桥接地址与健康响应，并用当前令牌访问实际投递路由。测试不指定会话，不会发送通知或改动任务；对后端唤醒路由的空请求不带签名，后端会拒绝且不会入队；它不验证特定会话能否恢复。

后端服务检查失败时，先确认后端机器在线、IP 与 `notifications.url` 一致、后端 worker/listener 正在运行，以及后端防火墙已放行前端机器访问监听端口。唤醒鉴权失败时，检查后端的 `notifications.allowed_cidrs` 是否包含本机地址、请求是否到达了 Handoff 后端。

防火墙检查只读取规则、不修改系统配置：原生 Windows 读取 Windows 防火墙活动规则，WSL 镜像网络读取 Hyper-V 防火墙规则。其它平台或无法读取规则时该项显示“未检查”，请按提示手动确认已放行监听端口的 TCP 入站。

若出现 HTTP 401，结果会区分 DSH 宿主在插件之前拦截和插件拒绝令牌。修复后可点 **重新测试**。

## Skills

`handoff` / `deliver` skill 从 `$HANDOFF_ENGINE_ROOT/.agents/skills/` 安装。skill 通过 `HANDOFF_ROOT` 找数据仓并调用 PATH 中的 `handoffctl`，不会把引擎目录当成 store。

## 更新

```bash
git -C "$HANDOFF_ENGINE_ROOT" pull --ff-only
"$HANDOFF_ENGINE_ROOT/.venv/bin/pip" install -e "$HANDOFF_ENGINE_ROOT"
git -C "$HANDOFF_ROOT" pull --ff-only
```

两次更新应分开执行：引擎代码可独立发布，交接数据只按团队 Git 流程同步。
