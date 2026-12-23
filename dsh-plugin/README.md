# dsh-handoff-bridge

把 handoff 的完成事件排回创建任务的原 **DSH** 会话，并自动在同项目创建后续发单会话。

Codex 有 `codex queue --thread`，DSH 没有等价命令行：消息只能由宿主进程内的
`sessionController.prompt()` 入队——那是唯一会做 requestId 幂等、按需 resume
会话、并把消息当作 owner 用户消息投递的入口。所以本插件在 DSH 宿主的
webserver 上开一个 loopback 前缀路由，由 `handoffctl frontend-listener`
用共享令牌 POST 过来，插件再调 `prompt()`。

```text
handoffctl frontend-listener
        │  POST /v1/handoff/dsh/prompt   (Bearer <token>)
        ▼
dsh-handoff-bridge  ──sessionController.prompt()──▶  原 DSH 会话
```

## 装到某个 profile

插件必须装进目标 profile 的 `node_modules`，因为 cordis 的 loader 用锚在
该 profile `package.json` 作用域里的 `import.meta.resolve` 解析入口：

```bash
dsh plugin --profile desktop add /path/to/handoff-engine/dsh-plugin
```

装完由 bundle 的 `cordis.patch.yml` 注册 `dsh-handoff-bridge`。DSH 0.3.0-rc.4 起可在插件管理器安装本地目录；更新已链接目录后，重新启用该条目触发重组并检查健康接口的 `capabilities`。是否热应用以管理器的 `application` 结果为准，返回 `restart-required` 时按提示重启 DSH。Windows 宿主若无法解析 WSL/UNC 包路径，可将完整 bundle 复制到稳定的 Windows 目录再通过插件管理器安装；后续更新也要同步该副本。不要手改 profile 文件。

## 自动创建后续发单会话

前端会话已发过单、还有独立且前提齐备的新任务时，先把完整发单说明写到 UTF-8 文件，再执行：

```bash
handoffctl --root "$HANDOFF_ROOT" start-session \
  --from-file /tmp/next-task.md --source-path /path/to/frontend \
  --request-id split-order-report-1 --title '后端单：订单报表' --json
```

发单说明包含需求、JSON 草稿/契约/附件的可访问路径、命令、验收和已核实前置结果，要求新会话只发这一单并先 preflight。该命令**只交接说明，不直接创建任务**；`handoff_status=queued` 和 `session_id` 表示已投递到新会话，任务 ID 要以新会话实际 `create` 的结果为准。新会话发单时使用自身真实 ID 登记，完成通知回到它，不回到源会话。

源会话默认 `DSH_SESSION_ID`（可显式 `--source-session`），不使用 `CODEX_THREAD_ID`。宿主从源会话的当前工作目录解析已有 workspace，继承 agent preset，新会话不复制旧历史、使用 profile 默认模型。CLI 的 `--source-path` 只作为发单上下文，不用 Linux 路径覆盖 Windows 宿主的 cwd；源会话无 workspace 或使用远程执行宿主时拒绝，不回退到其他项目。Codex 自动新 thread 不在本接口支持范围。

每个逻辑子任务用唯一稳定的 `--request-id`。相同 id 必须保持说明和参数不变：持久化 receipt 在创建前预留会话 ID，投递失败/响应丢失时用同 id 重试，不会再建第二个会话；同 id 改内容返回 409。receipt 默认保存在 `$DSH_HOME/handoff-session-starts`，只存指纹与会话/项目元数据，不存说明正文或令牌。不要删除未处理完的 receipt，也不要因超时换 id 盲目重发。超时、响应丢失、5xx 或已有预留 sessionId 时可能已投递，必须先同参数重试或核实目标是否已接收/已 create，确认尚未交接前不得另建人工会话或在旧会话补发。只有确定接口不支持或确认创建/投递前失败时才保留说明转人工交接；依赖前置未完成的任务仍只保留计划。

## 端口怎么找

DSH 的 webserver 端口是**每次启动时由内核分配**的（默认配置 `port: 0`），
重启就变；写死配置过一天就失效。所以插件在监听真正绑定之后，把实际地址
写进 `$DSH_HOME/handoff-bridge.json`：

```json
{
  "version": 1,
  "name": "dsh-handoff-bridge",
  "url": "http://127.0.0.1:59945/v1/handoff/dsh/prompt",
  "origin": "http://127.0.0.1:59945",
  "path": "/v1/handoff/dsh/prompt",
  "pid": 40164,
  "updatedAt": "2026-11-16T16:23:06.000Z"
}
```

`handoffctl` 按这个顺序找地址：

1. `notifications.dsh_bridge_url`（显式配置，压过一切）；
2. `$DSH_HOME/handoff-bridge.json`（插件自公布，端口变了也跟得上）；
3. `DSH_WEB_URL`（只有从 DSH 会话里启动时才有，且是启动那一刻的端口）。

插件被卸载时会删掉这个文件（只在 `pid` 对得上时删，多个 DSH 实例共用
一个 `$DSH_HOME` 时不会误删别人的）。文件里**不含令牌**。

`handoffctl doctor --role frontend` 会显示地址是从哪条路找来的，并实地打
一次 `/health` 确认那个端口上真有插件在听——只看文件不够：DSH 崩过之后
文件还在，端口早没了。

## 配置

全部可选，默认值就能用：

| 键 | 默认 | 说明 |
|---|---|---|
| `path` | `/v1/handoff/dsh` | 注册的路由前缀，`/prompt` 与 `/health` 挂它下面 |
| `token` | `""` | 共享令牌；留空则读 `tokenFile` |
| `tokenFile` | `$DSH_HOME/handoff-bridge.token` | 令牌文件；不存在时自动生成 64 位十六进制并 `chmod 600` |
| `endpointFile` | `$DSH_HOME/handoff-bridge.json` | 自公布端点的位置；留空用默认 |
| `maxBodyBytes` | `65536` | 超过直接 413 |
| `loopbackOnly` | `true` | 非 loopback 来源 403 |
| `promptTimeoutMs` | `60000` | `prompt()` 的 AbortSignal 超时 |

写在 profile 的 `cordis.patch.yml` 里覆盖：

```yaml
- id: dsh-handoff-bridge
  config:
    maxBodyBytes: 262144
```

## 令牌

插件一加载就生成令牌并原子写入 `$DSH_HOME/handoff-bridge.token`（`0600`），
不用等第一条请求——装完重启 DSH 就能在 `$DSH_HOME` 下看到这个文件。
`handoffctl` 默认读同一个文件，所以两边不需要手工同步；要换位置就在
handoff 侧配 `notifications.dsh_bridge_token_env` 指向一个环境变量。

如果 handoff 跑在 WSL 里而 DSH 是 Windows 桌面应用，两边看到的 `$HOME`
不是同一个目录；`handoffctl` 会自动兜底去找 `$USERPROFILE/.dsh` 和
`/mnt/c/Users/<user>/.dsh` 下的同名文件。

## 接口

`GET <path>/health`

```json
{"ok": true, "name": "dsh-handoff-bridge", "path": "/v1/handoff/dsh/prompt", "port": 59945}
```

免令牌，但会顺手确认令牌文件可读——读不到回 503，免得等到第一条完成事件
才发现问题。`port` 只在监听绑定之后出现。

`POST <path>/prompt`

```json
{"sessionId": "session-…", "requestId": "handoff-<event id>", "mode": "queue", "text": "…"}
```

可选模型覆盖（`provider` 和 `model` 必须同时出现）：

```json
{"sessionId": "session-…", "requestId": "handoff-<event id>", "mode": "queue", "text": "…", "provider": "deepseek-account", "model": "deepseek-chat"}
```

插件会先等待 `sessionController.selectModel()` 成功，再调用 `prompt()`；不传两项时完全跳过模型切换，保留会话当前选择。DSH 官方接口还会把成功选择保存为当前 profile 的新会话默认模型。

| 状态 | 含义 |
|---|---|
| 200 | 已入队（`{"accepted": true}`） |
| 400 | envelope 不合法，或 `session/model-unavailable` |
| 401 | 令牌不符 |
| 403 | 非 loopback 来源 |
| 404 | `session/not-found`——会话已删或 id 写错 |
| 405 | 请求没打到插件（路由未注册时落到 SPA fallback）——插件没启用 |
| 409 | `session/agent-busy`——会话正在跑，稍后重试 |
| 413 | body 超限 |
| 500 | 其它宿主错误 |

`requestId` 就是幂等键：`handoffctl` 用事件 id 派生（`handoff-<event id>`），
投递成功但响应丢失时重试不会把同一条完成事件排进会话两次。

`POST <path>/start-session`（同样要求 Bearer 令牌与 loopback 来源）：

```json
{"sourceSessionId":"session-…","requestId":"split-order-report-1","text":"完整发单说明","title":"后端单：订单报表"}
```

`title` 可选；不能传 cwd、workspaceId、模型或任意其他字段。成功 200 返回 `accepted: true`、新 `sessionId`、`sourceSessionId`、`requestId`、`workspaceId`、`cwd`。失败保留错误 `code`；有已预留目标时返回 `sessionId` 便于排查。409 表示相同 requestId 内容冲突或目标会话/项目冲突，404 表示源/目标会话或 workspace 不存在。源会话不存在、缺少 workspace 等失败不会创建交接任务。健康接口额外返回 `capabilities: ["prompt", "start-session"]`。

配置 `sessionStateDir` 可覆盖 receipt 目录；`maxBodyBytes` 同时限制两种 POST 的总请求大小，默认 64 KiB。

## 安全

- 只监听 DSH 自己的 webserver，不额外开端口。
- 默认只接受 loopback（`127.0.0.0/8`、`::1`，含 `::ffff:` 映射形式）。
- 令牌比较用 `timingSafeEqual`，长度不等直接拒。
- 不走 `/api` 的 cookie 认证层——那条路是给浏览器用的，插件路由由自己的令牌守。
- 端点文件是 `0644`，只含地址与 pid，不含令牌。

## 开发

```bash
cd dsh-plugin
node --test test/*.test.js
```

测试用 `node:test`，把 `webServer.register`、`webServer.port`、`getOrigin()`
与 `sessionController.selectModel` / `sessionController.prompt` 换成最小假实现后直接打 HTTP，不需要起 DSH。
