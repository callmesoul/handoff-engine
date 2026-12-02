# 交接仓 artifacts 附件 sha256「与实际摘要不一致」——诊断与修复

日期：2026-11-30

## 现象

`worker.claim_and_process` 认领任务时报：

```
任务单校验失败: repro.attachments[0].sha256: 与文件实际摘要不一致
```

涉及任务：`ho-20261130-01M8N73VW0X42DJVP2WH1TWH1F`（状态 `open`），
标题「修复上传确认超时重试返回 UPLOAD_ALREADY_EXISTS」。

## 结论：摘要没算错，坏在工作区行尾

| 来源 | sha256 | CRLF |
|---|---|---|
| 任务单记录值 | `0c7ef11d…db3` | 0 |
| git 提交里的 blob | `0c7ef11d…db3` ✅ | 0 |
| 修复前的工作区文件 | `6e8060cd…f9c` ❌ | 17 |

记录值与 blob 完全一致，说明写入和提交都没问题；只有工作区被 git 写成了 CRLF。

## 因果链

1. `cli._copy_repo_file` 先把文本归一化成 LF 再落盘并取摘要，所以记录值是 LF 的。
2. 交接仓 `.gitattributes` 里 `artifacts/` 只有 `* text=auto` 兜底；仓库配置
   `core.autocrlf=false` 且 `core.eol` 未设置 → Windows 默认 `native`。
3. git 重新物化任何文件（checkout / `reset --hard` / `sync`）时就写 CRLF。
   `git ls-files --eol` 显示 `i/lf w/crlf`，而 `git status` 是干净的——
   即 git 认为「CRLF 工作区 = LF 索引内容」是同一个文件。
4. `schema.semantic_errors` 却拿工作区**原始字节**算摘要，于是文件被 checkout
   一次后就永久对不上，任务卡在 `open`，worker 认领即失败。

同类问题此前已为 `contracts/` 修过（commit `48e5f5e` 的 `contracts/** -text`），
`artifacts/` 是漏掉的那一处。`.json`/`.md` 等因带 `eol=lf` 不受影响。

## 修复

`.gitattributes` 新增：

```
artifacts/** text=auto eol=lf
```

并把已被写成 CRLF 的附件写回 LF（即 blob 里的字节，写完 `git status` 依然干净）。

提交：`4d16cfb`，已推送 `origin/main`。

### 为什么用 `text=auto eol=lf` 而不是 `-text`

实测（临时仓库，删文件后让 git 真正重建）：

| 规则 | 文本附件 | 二进制 PNG | 结论 |
|---|---|---|---|
| `artifacts/** -text` | LF ✅ | 不变 ✅ | 新建可行，但**会让历史 CRLF 附件在下一次 `git add -A` 被原样写成 CRLF 入库**，改变既有附件字节 |
| `artifacts/** text=auto eol=lf` | LF ✅ | 不变 ✅ | 采用 |
| `artifacts/** text eol=lf` | LF ✅ | **CRLF 被压掉 ❌** | 会损坏二进制 |

选中方案在真实交接仓副本上复验：删文件重建后附件仍是 LF、校验通过，
且历史遗留的 CRLF 附件（`.debug-target-restart-logcat.txt`，629 处 CRLF）字节完全不变。

## 验收

- 全仓 71 个任务跑真实 `schema.errors_for + semantic_errors`：**0 个不通过**。
- 原报错任务 `semantic_errors` 返回空，可被认领。
- `TaskStore.sync()` 恢复正常（修复过程中 `.gitattributes` 曾未提交，
  而 `sync()` 对已跟踪脏改动会直接抛 `GitError`——**这一点值得注意**：
  交接仓里任何已跟踪文件的未提交改动都会卡住整条流水线，而不只是这个修复）。

## 遗留提醒

- 附件写入侧无损：`_copy_repo_file` 的 LF 归一化是对的，无需改动。
- 若将来再加新的「按摘要校验的字节级产物」目录，同样需要在 `.gitattributes`
  里显式声明 `eol=lf`，否则会重复这个坑。
