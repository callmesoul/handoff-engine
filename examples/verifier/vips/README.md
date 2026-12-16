# 复用 vips 验证镜像

这是离线运行环境检查：确认现有 worker 镜像里的 vips 能缩放 PNG、编码 WebP 并重新解码像素。不测订单、对象存储、转码回调、部署 SHA 或业务场景，不能代替它们的业务证据。

## 运行检查并自动恢复本机镜像

从引擎仓根目录执行：

```powershell
python examples/verifier/vips/verify_vips.py
```

- 本机已有 `handoff-vips-verify:1` 时直接复用，不重建；缺失时从脚本锁定的本机 worker 镜像摘要重建一次，再跑 smoke 检查。构建不安装软件包；Docker 构建器可能查询基底的镜像元数据。运行检查时不挂载宿主目录、不联网、不拉镜像。
- 脚本只连接标准本机 Docker socket（Windows 的 `docker_engine` 管道或 Unix 的 `/var/run/docker.sock`），不使用远端 context。Docker 不可用或已审核的基底也不在本机时，直接报缺项；不会启动 Docker、找替代基底或重部署 dev。
- 需要更换 vips 基底或 smoke 定义时，由维护者审核新基底并同步修改脚本中的摘要与验证镜像标签，再运行一次。基底需要 Linux、`/bin/sh`、`mktemp`、`vips`、`vipsheader`、PNG/WebP 支持，并允许非 root 用户读取工具和依赖。
- 需要 vips CLI 处理已批准的本地 fixture 时，可以复用同一镜像，显式使用 `--entrypoint /usr/bin/vips`，只挂测试输入和专用输出目录，不挂凭据目录或 Docker socket。

## 在交接验收中登记（可选）

由业务仓维护者审阅并将 `verify_vips.py`、`Dockerfile` 和 `smoke.sh` 一起放到 verifier 读取的业务仓副本，例如 `scripts/verify-vips/`。仅当验收确实依赖本机 vips 环境时，在交接仓的 `config/checks.yaml` 添加：

```yaml
repo_scripts:
  media-vips-smoke:
    repo: your-org/api
    path: scripts/verify-vips/verify_vips.py
    timeout_seconds: 150
```

任务通过 `repo_script` 类型及对应的 `repo`、`name` 引用；不要将它注册成业务回归。日常补证若只需要确认运行环境，直接使用现成镜像和脚本，不要求为了该检查重新建单或部署。
