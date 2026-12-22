# agent_harness

独立于业务项目和 Agent 模型的、可复用且可评估的工作能力：通用 Skills、评估框架和质量原则。业务仓库以明确版本引用这里的 Skill，可以独立升级和回滚。

## 状态

早期阶段。仓库目前为私有，内容按公开标准编写，转公开的时间待定。MVP 以 **PR Reviewer** 为试点，在 [OpenTrader](https://github.com/raymizzou/open_trader) 上验证三件事：可度量、可进化、可迁移。

总纲和路线图见 [Issue #1](https://github.com/raymizzou/agent_harness/issues/1)。

## 与业务仓库的关系

| 放在这里（本仓库） | 放在业务仓库 |
| --- | --- |
| 通用 Skill 的源文件与版本 | 锁定的 Skill 版本（`skills-lock.json` 与已安装的 Skill） |
| 评估框架：case 格式、runner、比较与回归门禁 | Eval 案例、标准答案、项目规则、评估结果 |
| 质量原则；不含业务内容的合成案例 | 业务知识与项目约束 |
| 脱敏的 Improvement Issue | Feedback 记录（发生失败的地方） |

业务代码、真实 Eval 案例、凭据和个人信息**不进入**本仓库。回流的证据仅限聚合指标和报告。本仓库计划公开，其中所有内容（含 Issue、PR、Release）都按公开内容对待。

## 目录

只创建实际用到的目录，其余按需建立。

```
agent_harness/
├── README.md
├── docs/decisions/     # 架构决策记录（ADR）
└── skills/             # Skill 源文件，每个一个目录：SKILL.md、CHANGELOG.md
```

计划中：`evals/`（评估框架与合成案例）。

## Skills

| 名字 | 状态 | 说明 |
| --- | --- | --- |
| [`pr-reviewer`](skills/pr-reviewer/SKILL.md) | v0.1.0，尚无 Eval 基线 | 独立、只读地评审一个 PR：问题背景与修法是否被遵循，测试是否完备。契约见 [Issue #6](https://github.com/raymizzou/agent_harness/issues/6) |
| [`dev-flow`](skills/dev-flow/SKILL.md) | 跟随 main，不发 tag | 跨仓库的开发流程：Main 规划和调度，工作机上的 Codex 实现，独立评审。工作机自动发现，可以是本机。安装方式见下文 |
| [`post-close-cleanup`](skills/post-close-cleanup/SKILL.md) | v0.1.0 已完成合成沙箱试跑。复盘合并入口尚未发布 | 只读盘点本票工作树与临时副本，在收尾汇报中一起提出清理建议，也可单独使用。获批后清理并留痕 |

## 决策记录

- [ADR-0001：Skill 的存放、版本锁定与多运行时消费](docs/decisions/0001-skill-distribution.md)
- [ADR-0002：跨仓库工具类 Skill 装在用户级目录，跟随 main](docs/decisions/0002-cross-repo-tool-skills.md)

## 操作约定

- [任务上下文核对：目标、工作树、规则与证据新鲜度](docs/task-context-check.md)（附[合成验收案例](docs/task-context-check-cases.md)）
- [个人 Wiki 读取核对](docs/wiki-read-check.md)（附[合成文件验收案例](docs/wiki-read-check-cases.md)）
- [个人 Wiki MVP 的索引、写作与维护](docs/wiki-mvp.md)
- [指令治理：权限、冲突、按需读取与迁移验证](docs/instruction-governance.md)（附[合成验收案例](docs/instruction-governance-cases.md)）
- [从用户预期到独立验收](docs/requirements-acceptance.md)（附[合成验收案例](docs/requirements-acceptance-cases.md)）
- [评审意见处置：固定候选、批量修复与建议项收尾](docs/review-disposition.md)（附[合成验收案例](docs/review-disposition-cases.md)）
- [工单复盘与收尾](docs/ticket-retrospective.md)（附[汇报模板](docs/ticket-retrospective-template.md)和[合成验收案例](docs/ticket-retrospective-cases.md)，尚未发布或在真实工单试用）
- [临时监控：跨主机的期限、交接与退役要求](docs/temporary-monitoring.md)
- [测试设计：保护契约、控制时间与 CI 成本](docs/test-design.md)（附[合成验收案例](docs/test-design-cases.md)）

## 如何使用某个 Skill

Skill 通过 [`npx skills`](https://github.com/vercel-labs/skills) 以固定的 tag 安装进业务仓库的项目层，并随业务仓库提交。这是 ADR-0001 提出的做法。v0.1.0 已用真实 tag 在 Linux 和 macOS 上安装成功，Claude Code、Codex、Antigravity 在装有它的项目里都能给出它的描述（记录见 [Issue #11](https://github.com/raymizzou/agent_harness/issues/11) 与 [#6](https://github.com/raymizzou/agent_harness/issues/6)；Antigravity 无法确认它没有自行读文件）。升级与回滚还没有用真实 tag 验证过。具体命令、目录布局和升级回滚方式见该 ADR。

## 许可证

待定，转公开前确定。

### 例外：dev-flow 装在每台机器的用户级目录

dev-flow 跨仓库使用，并且要始终用最新的 main，所以不进业务仓库（见 ADR-0002）。在每台要当 Main 的机器上做一次：

```
git clone <本仓库地址> ~/.local/share/agent-harness-main   # 用这台机器能免交互拉取的地址
mkdir -p ~/.claude/skills ~/.agents/skills
ln -s ~/.local/share/agent-harness-main/skills/dev-flow ~/.claude/skills/dev-flow   # Claude Code
ln -s ~/.local/share/agent-harness-main/skills/dev-flow ~/.agents/skills/dev-flow   # Codex、Antigravity
```

目录名可以换（比如这个目录已被占用时），脚本是顺着软链接找到检出的。之后每次运行 dev-flow 都会先把这份检出快进到最新 main。新增机器时，在这台机器上做同样的三步，再到 hc 里登记它；dev-flow 会自动发现。
