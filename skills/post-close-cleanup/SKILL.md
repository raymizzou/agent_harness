---
name: post-close-cleanup
description: At GitHub issue close time, preview reclaimable worktree copies and inactive local Codex sessions, then clean only the scope the user confirms in chat.
---

# post-close-cleanup

Claude Code、Codex 与 Antigravity 调用同一份 Python 3.11+ 标准库脚本。按 ADR-0001 用锁定的 tag 安装 Skill。以下示例中，`$cleanup` 指向已安装的脚本，`$config` 指向项目的清理配置。

## 关单时预览并确认

1. 用户确认工单可以关闭时，运行只读预览。根据 `tickets[].paths` 和 `eligible_logical_bytes` 汇报可清理的工单副本、预计字节及需保留的路径。根据 `codex_sessions.candidates` 和 `candidate_rollout_bytes` 汇报超过 15 个完整日无活动的会话数量及预计文件字节。
2. 简要询问用户是否清理工单副本、闲置会话或两者，等待用户在聊天中明确确认。
3. 仅执行用户确认的命令。工单清理执行时须从 GitHub 读回 `CLOSED`。预览在工单开放和关闭时都可运行。

```sh
python3 "$cleanup" check --issue 42 --config "$config" --json
python3 "$cleanup" ticket --issue 42 --config "$config" --apply --json
python3 "$cleanup" codex-sessions --config "$config" --apply --json
```

也可分别运行 `ticket --issue 42 --preview` 和 `codex-sessions --preview`。如需将会话执行限定为预览时的候选集，预览时用 `--preview-out` 写入外部快照，执行时传入同一路径的 `--from-preview`。

## 共享 JSON 配置

三个命令可共用一个 `--config` 文件。配置键使用选项名的下划线形式。可重复选项在 JSON 中使用数组，例如 `worktree_root`、`evidence_root`、`protected_path`、`launchd_dir` 和 `handoff_root`。显式命令行选项优先，各命令使用适用于自己的配置键。工单编号由 `--issue` 显式提供，可重复指定。

- 工单选项包括 `repo`、`repo_root`、`worktree_root`、`evidence_root` 和 `ticket_ledger_dir`。macOS 默认读取用户的 `~/Library/LaunchAgents` 以保护服务引用的路径。
- 会话选项包括 `codex_home`、`handoff_root`、`inactive_days` 和 `session_ledger_dir`。显式配置 `handoff_root` 可让组合预览和单独会话执行使用相同的交接目录。组合预览在未指定交接目录时使用工单证据根目录。
- 清理账本应位于清理候选范围之外。默认状态目录为 `$XDG_STATE_HOME/post-close-cleanup`，未设置时使用 `~/.local/state/post-close-cleanup`。用各命令的 `--help` 查看完整选项。

## 清理保护

- 工单清理保留活跃服务及回滚路径、固定路径 HTML、唯一证据、数据库、归档、未提交内容及未合入远端引用的 worktree 提交。普通产物须有可核实的保留来源或显式登记。已验证的归档和 macOS/APFS 原地克隆去重仍受完整性检查约束。
- 工单执行结果写入外部账本，并在原工单维护每台主机一条结果评论。部分清理或回写失败后，在已确认范围内用同一工单编号重跑，账本会区分已释放路径和缺少释放证据的路径。
- 会话清理保留运行中、置顶、有排队操作或未完成目标、被可恢复交接引用的会话及其祖先，以及活动状态无法核实的会话。执行逐个重新校验，再用 Codex 原生命令删除。确认线程行消失后才处理同 UUID 的已核实残留文件，结果记入会话账本。
