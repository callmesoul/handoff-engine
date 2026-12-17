# 内网交接仓：SSH 主仓与 GitHub 单向备份

当前后端都能稳定访问同一个内网 Git 服务、但从公网拉取交接仓较慢时，可以把**交接数据仓**移到内网，原有私有 GitHub 交接仓保留为异地备份。不需要改 Handoff Engine、状态机、通知或面板协议。

```text
前端 CLI / 面板 ── SSH 读写 ──▶ 内网交接仓 main ── 每 5 分钟快进推送 ──▶ GitHub 私有备份 main
后端 worker    ── SSH 读写 ──▶ （唯一可写主仓）                        （不作为客户端 origin）
```

- 保持 `store.remote: origin`、`store.branch: main` 和现有 `HANDOFF_ROOT` / `--root`。通知仍是唤醒信号，状态以 Git 为准。
- 只切换交接仓，保留已有 clone 和本地运行状态。`repositories` 里的业务仓、GitHub 凭据、PR 和 CI/CD 不变。
- 不做双向同步、自动切回或强推。内网不可达时先停写排障，不要让部分客户端临时连回 GitHub 发单。

以下域名、账号和路径均为示例。请勿将实际机器配置或凭据提交到引擎仓。

## 内网服务器与 SSH 权限

1. 在内网主机上用 `git init --bare --initial-branch=main /srv/handoff/store.git` 建立裸仓。设置 `receive.denyDeletes=true`、`receive.denyNonFastForwards=true`，并用 `pre-receive` 只允许更新 `refs/heads/main`。准备阶段保持写入关闭；可用服务器本机的启用标记控制写入口和备份作业。
2. 前端和后端分别以**实际运行账号**生成专用 SSH 密钥，只将公钥交给服务器管理员。可用 `authorized_keys` 的 `restrict,command="/srv/handoff/git-access"` 限制密钥。这里的 `git-access` 是部署方维护的脚本，只允许对这一个裸仓执行 `git-upload-pack` 或 `git-receive-pack`；不提供 shell 或转发，不直接执行任意 `$SSH_ORIGINAL_COMMAND`。不要复用管理员密钥。
3. 在客户端核对并固定服务器主机公钥，保留 `StrictHostKeyChecking=yes`。Windows 能解析主机名而 WSL 不能时，优先补内网 DNS；临时使用已确认的 IP 时，可用 `HostName` 和 `HostKeyAlias` 保持主机密钥绑定。跨网使用批准的内网接入，不为此暴露公网 SSH。

### Linux / macOS / WSL 复用 SSH 连接

只换地址并不能消除首次 DNS 和握手成本。OpenSSH 支持连接复用时，可按主机启用。示例：在运行账号的 `~/.ssh/config_handoff` 中配置，并创建对应的专用密钥及已核验的 `known_hosts` 文件：

```sshconfig
Host handoff-git.example.com
    IdentityFile ~/.ssh/handoff-store-client
    IdentitiesOnly yes
    BatchMode yes
    UserKnownHostsFile ~/.ssh/known_hosts_handoff
    StrictHostKeyChecking yes
    ConnectTimeout 8
    ServerAliveInterval 10
    ServerAliveCountMax 2
    ControlMaster auto
    ControlPersist 5m
    ControlPath ~/.ssh/handoff-%C
```

只在交接仓 clone 使用该配置，不改全局 Git 设置：

```bash
chmod 700 "$HOME/.ssh"
chmod 600 "$HOME/.ssh/config_handoff" "$HOME/.ssh/handoff-store-client"
git -C "$HANDOFF_ROOT" config --local core.sshCommand "ssh -F '$HOME/.ssh/config_handoff'"
```

`-F` 隔离默认 SSH 配置；`IdentitiesOnly yes` 本身不会排除其他配置中声明的 `IdentityFile`。检查服务环境是否有 `GIT_SSH_COMMAND` 覆盖仓库配置，并用服务运行账号实际测试 `git fetch origin`。原生 Windows 也可用仓库级 `core.sshCommand` 指向独立 SSH 配置，使用 Git for Windows 可读取的路径；不确定 OpenSSH 是否支持复用时，去掉三个 `Control*` 选项。

## GitHub 单向备份

备份在**内网服务器**上运行，客户端不持有备份凭据。组织关闭 Deploy Keys 时，推荐由组织所有者创建组织所属的私有 GitHub App，关闭 Webhook，只授予 `Contents: Read and write`（另有默认元数据读取权限），安装时只选择这一份私有备份仓。私钥仅留在服务器，权限 `0600`；作业用 App JWT 换短期 installation token，经 HTTPS 推送。私钥、令牌和带凭据 URL 不进入 Git、命令行参数或日志。详见 [GitHub App 安装身份认证](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation)。

备份作业由部署方维护，`handoffctl` 不会自动安装。推荐行为：

- 每 5 分钟触发一次；切换前不运行。持有文件锁，避免作业重叠，给网络操作设置超时。
- 固定当轮内网 `main` 的完整 SHA，执行普通 `git push --no-follow-tags <backup-url> <sha>:refs/heads/main`。不要用 `--mirror` 或 `--force`，也不要从 GitHub 反向同步到运行中的内网主仓。
- 记录最近尝试的时间、SHA、退出状态与脱敏错误；单独保留最后成功时间和 SHA。TLS 中断可由后续周期重试，不关闭证书校验；分叉或规则拒绝必须先排查。5 分钟是**触发间隔**，不是备份时效保证，应监控距最后一次成功的时间。
- Git 只备份提交内容。本机密钥、通知队列、索引和日志按部署策略另行处理。

## 切换存量部署

1. **暂存。** 将 GitHub 当前 `main` 的完整历史导入内网裸仓，内网暂不可写。以服务实际运行账号执行 `git ls-remote <lan-url> refs/heads/main` 核对连通性、主机密钥和权限。使用备份身份做推送预演。预演通过不等于服务端规则允许真实写入。
2. **统一停写。** 暂停所有交接写入端，以及会重启它们的计划任务或自动更新。确认各 clone 无已跟踪的未提交改动、待推送提交或进行中的合并。再对齐 GitHub 和内网的 `main`；只允许快进，发现分叉先停下处理。
3. **只改交接仓的 `origin`。** 记录旧地址及本地 HEAD。用 `git remote set-url origin <lan-url>` 切换，再分别用 `git remote get-url --all origin` 和 `git remote get-url --push --all origin` 确认只指向同一个内网地址。独立的 `pushurl` 可能使拉取走内网、推送仍走 GitHub，必须排除。验证 `git fetch origin`，需要对齐时只用 `git merge --ff-only origin/main`。不做硬重置或强推。
4. **启用并恢复。** 对齐后打开内网写入和单向备份，只启动已验证使用内网 `origin` 的客户端。确认重启后配置仍生效；尚未切换的客户端保持停写。

## 验收、测速与回退

- **真实写入验收：** 通过 `handoffctl` 从前端发一条无需改代码、建 PR 或部署的冒烟任务。核对 worker 实际认领并写回状态，以及前端看到更新；如启用了回程通知，也验证原会话收到回执。将写回的**交接仓提交 SHA**与 GitHub 备份 `main` 对照，目标提交须等于 HEAD 或为其祖先。同 SHA 的空推送或 `push --dry-run` 不能替代真实写入验证。
- **性能验收：** 在同一个 checkout 用相同命令对比，例如 `time git -C "$HANDOFF_ROOT" fetch --dry-run --no-write-fetch-head --no-tags origin refs/heads/main`。分开记录首轮和连接复用后的耗时，再单独测面板的「拉取最新」。一次 WSL 部署中，GitHub 拉取约 3.1–5.1 秒、内网冷连接约 3.8–4.9 秒、复用后约 50 毫秒；本机面板温连接复测三次约 81–94 毫秒。首次连接也可能较慢或超时，这些数字不是延迟承诺。
- **回退：** 先统一停写，确认最后的内网提交已备份、两边 `main` 一致；关闭内网写入和备份定时任务，再统一把所有客户端的 `origin` 改回 GitHub 并恢复服务。若有未备份提交或历史分叉，保持停写，先恢复一致性；禁止单端回退或盲目强推。
