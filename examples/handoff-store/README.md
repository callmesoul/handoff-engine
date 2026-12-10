# Handoff Store Template

这是 Handoff Engine 的独立交接仓模板。复制到一个**私有 Git 仓库**后使用；不要把真实任务数据提交回引擎仓。

1. 修改 `config/repositories.yaml`、`environments.yaml`、`checks.yaml` 和 `admin.yaml`。
2. `cp config/local.yaml.example config/local.yaml`，写入机器专属路径；该文件不会进 Git。
3. 初始化并推送私有仓库。
4. 安装 Handoff Engine，运行 `handoffctl --root /path/to/store doctor`。

`tasks/`、`events/`、`contracts/`、`artifacts/` 由 `handoffctl` 管理，不要手工编辑。

## 项目业务回归

由项目维护者先在业务仓落实可自动化回归及相应的 dev 测试数据，再在实际交接仓的[检查配置](config/checks.yaml)审核登记 `test_suites` 或 `repo_scripts`。明确归属的 `repo`、可执行命令及所需的公开 secret 引用；不要写入真实凭据、签名 URL 或私有测试数据。任务的 `acceptance.checks` 以 `test_suite` 或 `repo_script` 引用匹配的 `repo` 和 `name`，并显式设置 `severity: "blocking"`。如需同时阻断 PR 合并，还须由项目配置对应的 CI 检查及 `gate.required_checks`；仅登记验收检查不会自动成为 PR 门禁。

本模板没有真实项目注册、业务数据集或已登记的回归。注释示例不能当作已存在的测试；拿不到项目维护者确认的数据或检查时，如实标明缺口。
