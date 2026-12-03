# 双端验收密钥分发

handoff-engine 使用 **公开引用 + 每任务独立快照 + 双端本机解析 + 同步预检**，不会把密钥值、文件路径或可复用指纹写入任务单、Git、通知队列或验收结果。即使多个任务声明同一个 `ref/env`，它们也分别读取自己的快照；新任务或面板更新不会覆盖旧任务。

## 配置

前端发起端和后端 verifier 分别在各自未跟踪的 `config/local.yaml` 中配置同一个 public reference；两侧路径可以不同：

```yaml
secrets:
  refs:
    saas-test-session: /run/secrets/saas-test-session-cookie
  # HTTP/OpenAPI 占位使用自定义 ref（或仅来自进程环境的同名 ref）时，
  # 必须在两端明确批准 env → ref。ref 已列在 refs 时，同名 env 可省略 binding。
  bindings:
    SAAS_TEST_SESSION_COOKIE: saas-test-session

notifications:
  # 前端指向后端 listener；预检 URL 默认由它同源派生。
  url: http://192.168.1.20:8788/v1/handoff/wake
  # 只有拓扑不同时才显式配置，路径必须精确匹配。
  # preflight_url: https://handoff.example/v1/handoff/secret-preflight
```

通知共享密钥 `HANDOFF_NOTIFY_SECRET` 仍须在两端配置且至少 32 字节；它只认证预检请求/响应，绝不会注入执行 agent 或作为验收密钥使用。

registered suite/script 在 `config/checks.yaml` 声明它需要的最小集合：

```yaml
test_suites:
  saas-acceptance:
    repo: your-org/api
    argv: ["python", "-m", "pytest", "tests/saas_acceptance"]
    required_secrets:
      - ref: saas-test-session
        env: SAAS_TEST_SESSION_COOKIE
        same_value: true
```

HTTP/OpenAPI check 中实际会展开的 URL/header/body `{env:NAME}` 会被自动发现。需要把环境变量绑定到不同 reference 时，先在前端本机 `secrets.bindings` 授权，再在 draft 中显式声明。若不开启自动同步，后端也需配置该绑定：

```json
{
  "required_secrets": [
    {"ref": "saas-test-session", "env": "SAAS_TEST_SESSION_COOKIE", "same_value": true}
  ]
}
```

任务单最终只固化 `ref`、`env`、`same_value`；不包含值、路径或 proof。创建时会把当前本机来源物化到 `secrets.provision_dir/tasks/<task_id>/<sha256(ref)>`。以后预检和 verifier 优先读取该任务的快照，面板更新只替换并同步当前任务的值。更新 `secrets.refs` 指向的共享文件或进程环境只影响尚未初始化的任务。

## 自动同步（可选：前端配一次，后端自动落盘）

如果希望前端配置一次后后端无需手工抄写密钥，可打开 create 时的**受控自动推送**。通知控制面密钥仍是唯一信任根；推送只经已签名的局域网 listener 端点进行，任务单/Git/附件/回报仍只有公开引用。

后端 `config/local.yaml`：

```yaml
secrets:
  provision_enabled: true          # 后端接受推送并自动落盘
  provision_refs: [saas-test-session]  # 仅允许写入这些 reference（空数组=所有合法 ref）
  provision_dir: .handoff-run/secrets   # 自动落盘目录，0700；密钥文件 0600
```

前端 `config/local.yaml`（或 create 时显式加 `--provision-secrets`）：

```yaml
secrets:
  provision_push: true             # create 时自动把本机密钥加密推给后端
  refs:
    saas-test-session: /home/callmesoul/.config/handoff/saas-test-session-cookie
  bindings:
    SAAS_TEST_SESSION_COOKIE: saas-test-session
```

流程：

1. `handoffctl create` 在完整 schema 校验后、预检前调用 `POST /v1/handoff/secret-provision`；
2. 请求中的值用**纯标准库认证加密**封装：控制面密钥经 HKDF 派生 enc/mac 子密钥，counter keystream XOR + HMAC tag（encrypt-then-MAC），密文 base64 编码；明文不进请求日志、任务单或返回体；
3. 后端校验 CIDR、时间窗、请求 HMAC 和 `provision_refs` 白名单后，原子写入 `provision_dir/tasks/<task_id>/<sha256(ref)>`（目录 0700、文件 0600）；公开 ref 经过哈希，不会成为文件路径；
4. 推送只为该任务授权请求中的 `ref/env` 绑定，不修改全局 `refs` 或 `bindings`；随后的预检按同一 `task_id` 读取快照并比较同值，listener 重启后仍保持任务隔离；
5. 后端未开启 `provision_enabled`、ref 不在白名单、密文 tag 校验失败、请求/响应签名错误都会 fail closed，任务不会创建。

> 自动同步只解决“后端不必手工抄值”的运维负担；它**不降低**安全要求：两端必须共享同一个 `HANDOFF_NOTIFY_SECRET`（≥32 字节，绝不能提交 Git），listener 仍需限制来源 CIDR，且应仅在可信内网或 TLS 后运行。

## 创建与修订保证

当任务需要密钥时，`handoffctl create` 会在复制契约/附件、登记会话和写任务之前：

1. 使用与 verifier 相同的 resolver 检查发起端；
2. 向后端 `POST /v1/handoff/secret-preflight` 发送签名请求；
3. 确认后端也存在该 reference；
4. `same_value: true` 时，用通知控制面密钥派生、并绑定 `task_id`、随机 challenge 的域分离 HMAC 比较值是否相同；即使预检运行在可信内网 HTTP 上，被动监听者也不能仅凭 challenge/proof 离线猜测低熵业务密钥；
5. 校验后端响应的时间戳、request ID 和 HMAC 签名。

本地缺失、后端缺失、值不一致、端点不可达、响应未认证或协议异常都会 fail closed，任务不会创建。无密钥任务不发起预检，保持原有离线行为。`amend` 和 `reverify` 同样执行预检，不能绕过创建保证。

## verifier 隔离

- HTTP/OpenAPI 占位只接受本机配置授权或已签名推送为该任务授权的 env→reference 绑定。
- 含密钥的 HTTP/OpenAPI check 只能访问与环境 `{base_url}` 同源的 URL，并完全禁止重定向，避免 header/body 被转发到外部 sink。
- 每个 registered suite/script 只注入自身声明的环境变量。
- suite/script 不继承父进程的任意环境，只保留启动所需的基础非敏感变量。
- verifier 在任何截断与持久化之前脱敏已知明文、JSON/Python 转义及 URL/form 编码形式。
- `PATH`、`LD_PRELOAD`、`PYTHONPATH`、`HANDOFF_NOTIFY_SECRET`、`GIT_CONFIG_*` 等控制面或进程劫持变量禁止声明为验收密钥。

## 运维建议

- 优先使用 Vault、1Password Connect、systemd credentials 或权限为 `0600` 的本机文件生成 `secrets.refs` 所指文件。
- session cookie 最好由专用测试账号在运行时登录生成，避免长期 cookie；若暂时使用静态 cookie，定期轮换。
- 先升级并重启后端 listener，再升级前端发起端和面板。密钥推送和预检都使用携带 `task_id` 的 v2 协议；混用新旧版本时，带密钥的操作会被拒绝，不会降级为共享写入。
- 老任务没有快照时，首次预检或使用会从仍获授权的本机来源初始化，包含旧版 `refs.json` 提供的共享来源。已被旧版覆盖的历史值无法恢复；需要不同值时，在面板逐个更新任务。
- 快照是双端各自的本机文件，不随任务单自动清理。确认任务不再运行后，可按任务 ID 在两端清理对应目录；不要把快照目录纳入 Git 或普通任务备份。
- proof 绑定单次 request/challenge/task_id。listener 的内存 receipt 仅提供时间窗口内的幂等与“同 ID 不同正文”拒绝；它不是跨进程重启的持久 replay ledger。预检不会替换已存在的快照，仍会对每次请求校验认证与时间窗。
