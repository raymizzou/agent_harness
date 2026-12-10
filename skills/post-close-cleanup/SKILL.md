---
name: post-close-cleanup
description: Preview or apply cleanup after a GitHub issue is closed and accepted, reconcile prior closed issues, or keep local Codex sessions within a retention policy. Use for requests about closed-task worktrees, duplicate evidence, or inactive Codex sessions.
---

# post-close-cleanup

在工单已关闭且验收结论可查时清理本机工作副本，或处理本机超过保留期的 Codex 会话。Claude Code、Codex 与 Antigravity 都调用同一份 `scripts/post_close_cleanup.py`。脚本使用 Python 3.11+ 标准库，默认只读预览。

按 ADR-0001 用锁定的 tag 将 Skill 安装到项目层。以下示例中，`$cleanup` 指向已安装 Skill 的脚本，`$project`、`$worktrees`、`$evidence`、`$ledger` 和 `$auth_record` 由调用方指定。

## 已关闭工单

1. 先确认仓库、候选根目录、外部账本和应保留的服务及回滚路径。运行预览核对每条路径与保留原因。
2. 按项目已授权的范围加 `--apply`。结果记录在账本，并回写原工单。回写失败或部分清理失败时，按账本核对后重跑。
3. 补查历史工单时，用 `--reconcile` 替换 `--issue`。它只检查本地已识别、账本还未完成的工单。每张票仍单独检查关闭和验收状态。

```sh
python3 "$cleanup" ticket --repo acme/widget --repo-root "$project" \
  --worktree-root "$worktrees" --evidence-root "$evidence" \
  --ledger-dir "$ledger" --issue 42 --preview --json
```

- `--issue`、两个候选根目录选项、`--protected-path`、`--protected-glob` 和 `--launchd-dir` 可重复。省略仓库参数时从当前 Git 检出和 GitHub origin 推断。macOS 默认读取用户的 `~/Library/LaunchAgents`。
- 必须读回 GitHub 的 `CLOSED`，并找到可核实的验收记录。可采信带负责人或证据引用的 `STATE.json` 结论、验收区所有已勾选的条目、逐项明确的 `PASS`、`USER_ACCEPTED` 或带适用性理由的 `N/A`。保留验收不全的路径。
- 路径可由工单命名、Git worktree 清单和任务记录匹配。应为状态文件提供明确的 `issue_number` 和绝对 `registered_paths`。保留仍在用、含未提交或未发布内容、有数据库或唯一证据的目录。共享父目录保留时，仍可清理经独立核实的闲置子副本。普通构建产物须有可核实的归档、Git 原件、保留副本，或登记在 `STATE.json` 的绝对 `disposable_paths` 中。Git 只移除目标 worktree，保留分支和其他注册项。
- 固定路径 HTML、任务记录、数据库及归档受保护。若原路径带 `requires_archive`，用任务记录或 `--archive-manifest` 提供绝对原路径到归档文件的映射。恢复检查读取同名 `.sha256`，验证非空归档、校验和及归档可读性。有条件时使用 `tar` 和 `zstd`。
- macOS/APFS 可对保留目录中相同且空闲的文件原地克隆去重。最小文件大小由 `--dedupe-min-bytes` 指定，默认 65536，设为 0 可关闭。账本分别报告删除与克隆涉及的逻辑字节，以及文件系统实测增量。
- 默认账本位于 `$XDG_STATE_HOME/post-close-cleanup/tickets/<owner>__<repo>`，未设置环境变量时使用 `~/.local/state`。账本必须位于候选目录和检出之外。曾确认释放的路径在重跑时报告 `already_freed`，缺失但无释放记录的路径报告 `unknown_missing_without_freed_record`。
- 每台主机在同一工单上维护一条带主机标记的评论并读回 URL。可用 `--host-label` 指定稳定标签，`--comment-footer` 指定末行署名。`--no-writeback`、`--issue-fixtures` 和 `--gh-bin` 支持已明确约定的离线验证。实时回写需要登录的 `gh`。

## 本机 Codex 会话

```sh
python3 "$cleanup" codex-sessions --handoff-root "$evidence" \
  --preview-out "$ledger/session-preview.json" --json
```

预览只将最后可核实活动距今**超过 15 个完整日**的会话列为候选。活动时间取线程库、历史库、桌面状态和 rollout 文件中的最新值。运行中、置顶、有排队操作、有未完成目标、被可恢复交接引用的会话及保留会话的祖先都要保留。检查无法核实时保留受影响的会话。

- `--codex-home` 默认为 `$CODEX_HOME` 或 `~/.codex`。可重复提供 `--handoff-root`。`--inactive-days`、`--now-epoch` 和 `--codex-bin` 支持不同保留期和隔离验证。默认账本在状态目录下的 `post-close-cleanup/codex-sessions`。
- 实际删除用 `--apply`，可用 `--from-preview` 限定已审核的快照。`--require-auth --auth-record "$auth_record"` 要求已有一份 JSON 授权记录，含 `authorized: true`、`authorization_id`、`authorized_by`、`authorized_at`。`--requirement-id` 只记录需求登记号，另存于账本。
- 逐个 UUID 重新校验活动和保护状态，再调用 Codex 原生删除。仅在命令成功且线程行已消失后检查同 UUID 的空闲残留文件，包括压缩 rollout。确认删除后若有残留暂不能清理，后续执行会按账本重试这些残留。报告保留理由、删除结果和授权信息，写入 `run-*.json` 与 `latest.json`。

### 每日 launchd

```sh
python3 "$cleanup" codex-sessions --handoff-root "$evidence" \
  --install-launchd --auth-record "$auth_record" --dry-run
```

先检查 dry-run 输出的 plist，再按已获授权安装。默认在登录用户的 `~/Library/LaunchAgents` 下配置每天 04:15 直接调用本脚本，执行时总是要求有效授权。可用 `--plist-dir`、`--label`、`--hour` 和 `--minute` 覆盖默认值。用 `--launchd-status` 查看 plist 和服务状态，用 `--uninstall-launchd` 撤销已安装的任务。单独的 Skill 安装不会注册任务。

## JSON 配置

两个子命令都接受 `--config`。键名使用参数名的下划线形式，例如 `worktree_root` 和 `protected_path`。可重复参数在 JSON 中写成数组。显式参数覆盖对应配置值。清理和任务注册操作由命令行显式选择。用各子命令的 `--help` 查看完整选项。
