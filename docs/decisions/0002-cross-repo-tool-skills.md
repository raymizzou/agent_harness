# ADR-0002：跨仓库工具类 Skill 装在用户级目录，跟随 main

- 状态：待合入；合入后即为 Accepted
- 日期：2026-12-22
- 关系：补充 [ADR-0001](0001-skill-distribution.md)，ADR-0001 对业务仓库的约定不变

## 背景

ADR-0001 规定业务仓库在项目层安装 Skill，并锁定到 tag。dev-flow 不属于任何业务仓库：Main 在任何仓库里都可能用它调度执行代码的 Codex。使用者还要求每台机器始终用上最新的 Agent Harness，新增机器或仓库时不需要改 Skill。

如果按 ADR-0001 装进业务仓库，每加一个仓库都要安装一次，各仓库的版本也会各自落后。

## 决定

- **范围：** 适用于跨仓库使用的工具类 Skill（dev-flow、design-principles、project-goals、empirical-research）和 [`docs/`](../README.md) 里的通用规则。2026-12-29 补充三个决策 Skill。业务仓库消费的 Skill 仍按 ADR-0001，锁定了规则副本的业务仓库用自己的副本。
- **安装：** 每台机器放一份跟踪 main 的本仓库检出，用软链接挂到各运行时的用户级技能目录：
  - Claude Code 读 `~/.claude/skills/`；
  - Codex 和 Antigravity 都读 `~/.agents/skills/`。
- **通用规则：** 每台机器的个人规则只放一条固定入口，指向同一份检出里的 `docs/README.md`，不复述规则正文。由 Main 在开始或恢复任务时更新检出并读索引，Worker 和 Reviewer 按任务书给的版本执行。2026-12-24 补充。
- **更新：** 不发 tag。dev-flow 脚本每次运行前把检出快进到最新 main，更新后重新执行新脚本。更新失败时给出警告，说明这次用的是哪个提交，不阻断运行。三个决策 Skill 无脚本，从 Main 在开始或恢复任务时更新的同一份检出读取。
- **机器无关：** 仓库里不写机器名、主机名或主机路径。需要跨机器时，在运行时从环境提供的机器清单里发现。

## 代价

- 没有版本锁定，main 上的错误会立即影响所有机器。回滚靠在 main 上 revert。
- 已打开的会话里，Skill 正文可能比脚本旧。脚本更新时会提示重新读取正文。
- 不依赖 Node，也不需要 `npx skills`。

## 证据

2026-12-22 在一台 macOS 机器上实测：

- 用软链接挂进不同目录的探测 Skill，Codex 能看到 `~/.agents/skills/` 和 `~/.codex/skills/` 里的，Antigravity CLI 1.6.1 能看到 `~/.agents/skills/` 和 `~/.gemini/skills/` 里的。两者共同读取 `~/.agents/skills/`，并且都认软链接。
- Claude Code 读 `~/.claude/skills/`。ADR-0001 已证明它认项目层的软链接，用户级目录在安装时另行验证。
