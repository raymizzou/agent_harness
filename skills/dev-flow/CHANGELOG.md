# Changelog：dev-flow

dev-flow 不发 tag，各机器跟随 main（见 [ADR-0002](../../docs/decisions/0002-cross-repo-tool-skills.md)），这里按日期记录。

## 2026-12-22

首次放入本仓库。此前是单台机器上手工维护的副本。

- 工作机自动发现：本机装了 `codex` 就用本机，否则用 hc 里唯一在线的机器，有多台时由用户指定。同一任务固定用一台。不写任何机器名或主机路径。
- 每次运行先把所在的 Agent Harness 检出快进到最新 main，评审规则 pr-reviewer 从同一份检出读取。
- 写法对 Claude Code、Codex、Antigravity 中性，三者都可以做 Main。用户或仓库规则另外指定评审方时，按规则走。
- 新增 `clean`：只读预览本任务的工作树和 `scratch/`，确认后只移除干净、已合并、没有进程在用的工作树，分支保留。验收用的副本放进 `scratch/`，用完即删。
- `start` 报告工作机可用空间，低于阈值时列出较大的旧任务。
- `publish` 从工作机推送，PR 改由 Main 所在机器的 `gh` 创建，因为工作机的 `gh` 不一定已登录。
