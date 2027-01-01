# 通用规则索引

做表里的事之前，先读对应规则。规则正文只在本仓库维护，个人规则和项目规则只引用，不复述。

| 要做的事 | 先读 |
| --- | --- |
| 开始任务计划、交接、恢复会话，或目标版本变化 | [任务上下文核对](task-context-check.md) |
| 澄清需求、写方案、评审方案、按方案实施或修复、独立验收 | [从用户预期到独立验收](requirements-acceptance.md) |
| 项目第一次用，缺 `PRINCIPLES.md` 或 `GOALS.md` | 提议建立一次。用户同意后，用 [design-principles](../skills/design-principles/SKILL.md) 采访、用 [project-goals](../skills/project-goals/SKILL.md) 量现状，补对应缺项。 |
| 收到新需求、新想法或成效断言，写方案之前 | [empirical-research](../skills/empirical-research/SKILL.md) |
| 方案、开发或评审中，两种做法都说得通，准备问用户之前 | 先用 [design-principles](../skills/design-principles/SKILL.md) 对照。原则能定的取舍，写方案时把答案和依据随方案交用户确认。开发或评审中，已批准范围内的小取舍可直接定，并向用户说明依据。原则定不了、超出已批准范围、需要改架构或涉及严重损害时，停下来问用户。 |
| 写交接或任务步骤 | 步骤一直列到关单。写明本票推进 `GOALS.md` 里的哪个目标、改动前的数字，并把下一行的复测各列成一步。没有 `GOALS.md` 或不推进任何目标时，写明这一点，不列复测。 |
| 推进目标的改动上线当天，以及上线后第一次真实使用后 | 各用 [project-goals](../skills/project-goals/SKILL.md) 按同一方法复测一次，向用户报告前后数字。上线当天还没有人用过时，只报改动前的数字，注明改动后未测量。不需要上线的改动，验收通过后复测一次。 |
| 派出或执行代码评审、处理评审意见 | [评审意见处置](review-disposition.md) |
| 写、改或运行测试，给测试提速 | [测试设计](test-design.md) |
| 启动、交接或停止临时验证或监控 | [临时监控](temporary-monitoring.md) |
| 修改个人或项目的 Agent 指令、工作流，或确认它们已生效 | [指令治理](instruction-governance.md) |
| 工单验收后复盘和收尾，包括只请用户批准关单 | [工单复盘与收尾](ticket-retrospective.md)（附[汇报模板](ticket-retrospective-template.md)，尚未在真实工单试用）。原则被推翻或同类取舍问过用户两次以上，用 [design-principles](../skills/design-principles/SKILL.md) 提议修改。目标已达到或过时，用 [project-goals](../skills/project-goals/SKILL.md) 提议修改。 |
| 用户说「记住」，或要撤销刚记的内容 | 当场写入，不再问一遍。做法见[用户说「记住」时](wiki-mvp.md#用户说记住时)。 |
| 读取个人 Wiki | [个人 Wiki 读取核对](wiki-read-check.md) |
| 建立或维护个人 Wiki | [个人 Wiki MVP](wiki-mvp.md) |

同名的 `*-cases.md` 是合成验收案例，只在演练时读。架构决策见 [decisions/](decisions/)。

用户级 Skill 未挂软链接时，按上表直接读对应的 `SKILL.md`。三个决策 Skill 的演练材料见[合成案例](decision-skills-cases.md)。

## 版本

用户级入口跟随本仓库最新的 main，见 [ADR-0002](decisions/0002-cross-repo-tool-skills.md)。业务仓库锁定了副本的，在该仓库里用锁定的副本，升级时整组替换副本并更新来源提交和 SHA256。

## 本仓库的 CI

仅适用于 `raymizzou/agent_harness`。确认仓库没有配置 CI、没有必需检查、对应提交也没有检查任务后，PR 和合并后 main 的 CI 项都记为「不适用」，不能记为通过，也不必接入 CI 或逐次申请例外。这条优先于通用流程对缺少 CI 记录的处理。

仍须核对 PR head 和合并后 main 的准确 SHA。实际出现的检查按原规则处理，失败、待定、缺少应有检查或状态不明时不得放行。本地验证、独立评审和绑定当前 head 的合并批准照常需要。
