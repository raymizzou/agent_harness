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
├── evals/              # 考试脚本与判分指示；题目和答案在业务仓库
└── skills/             # Skill 源文件，每个一个目录：SKILL.md、CHANGELOG.md
```

## Skills

| 名字 | 状态 | 说明 |
| --- | --- | --- |
| [`pr-reviewer`](skills/pr-reviewer/SKILL.md) | v0.1.0，尚无 Eval 基线 | 独立、只读地评审一个 PR：问题背景与修法是否被遵循，测试是否完备。契约见 [Issue #6](https://github.com/raymizzou/agent_harness/issues/6) |
| [`dev-flow`](skills/dev-flow/SKILL.md) | 跟随 main，不发 tag | 跨仓库的开发流程：Main 规划和调度，工作机上的 Codex 实现，独立评审。工作机自动发现，可以是本机。安装方式见下文 |
| [`post-close-cleanup`](skills/post-close-cleanup/SKILL.md) | v0.1.0 已完成合成沙箱试跑。复盘合并入口尚未发布 | 只读盘点本票工作树与临时副本，在收尾汇报中一起提出清理建议，也可单独使用。获批后清理并留痕 |
| [`design-principles`](skills/design-principles/SKILL.md) | 跟随 main，不发 tag，效果尚未验证 | 建立、应用和修订项目的取舍原则 |
| [`project-goals`](skills/project-goals/SKILL.md) | 跟随 main，不发 tag，效果尚未验证 | 定义项目与子系统目标，用实测数据核对改动成效 |
| [`empirical-research`](skills/empirical-research/SKILL.md) | 跟随 main，不发 tag，效果尚未验证 | 动手前查证新需求、新想法或方案的成效 |

## 决策记录

- [ADR-0001：Skill 的存放、版本锁定与多运行时消费](docs/decisions/0001-skill-distribution.md)
- [ADR-0002：跨仓库工具类 Skill 装在用户级目录，跟随 main](docs/decisions/0002-cross-repo-tool-skills.md)

## 通用规则

做什么事该读哪份规则，见[通用规则索引](docs/README.md)。

每台机器在个人规则里放一条固定入口，只放一次。以后新增或修改规则只改本仓库，不用再动各台机器：

> Agent Harness 通用规则：Main 开始或恢复任务时，先用 `git pull --ff-only` 更新 `~/.local/share/agent-harness-main`，再读其中的 `docs/README.md`；做表里列出的事之前，先读对应规则。更新失败就用本地版本，并说明提交号；读不到索引就报告，暂停依赖它的动作。Worker 和 Reviewer 不更新，按任务书给的规则和版本执行。项目锁定了副本的，用项目锁定的副本。

这个目录的安装方式见下文「安装用户级 Skill」。换过目录的，入口里写实际目录。先更新到含有索引的版本，再放入口。

## 如何使用某个 Skill

业务仓库锁定的 Skill 通过 [`npx skills`](https://github.com/vercel-labs/skills) 以固定的 tag 安装进业务仓库的项目层，并随业务仓库提交。这是 ADR-0001 提出的做法。v0.1.0 已用真实 tag 在 Linux 和 macOS 上安装成功，Claude Code、Codex、Antigravity 在装有它的项目里都能给出它的描述（记录见 [Issue #11](https://github.com/raymizzou/agent_harness/issues/11) 与 [#6](https://github.com/raymizzou/agent_harness/issues/6)；Antigravity 无法确认它没有自行读文件）。升级与回滚还没有用真实 tag 验证过。具体命令、目录布局和升级回滚方式见该 ADR。

## 许可证

待定，转公开前确定。社区版改写的来源与 MIT 许可见 [第三方许可](THIRD_PARTY_NOTICES.md)。

### 安装用户级 Skill

按 [ADR-0002](docs/decisions/0002-cross-repo-tool-skills.md)，四个跨仓库 Skill 共用一份跟踪 main 的检出。首次使用时克隆本仓库，已有检出先按通用规则更新。把仓库地址替换成该环境可拉取的地址。

```sh
repo_dir="$HOME/.local/share/agent-harness-main"
if [ ! -d "$repo_dir/.git" ]; then
  git clone '<本仓库地址>' "$repo_dir" || exit 1
fi

# Claude Code 用 ~/.claude/skills，Codex 和 Antigravity 用 ~/.agents/skills。
mkdir -p "$HOME/.claude/skills" "$HOME/.agents/skills" || exit 1
for skill in dev-flow design-principles project-goals empirical-research; do
  if [ ! -f "$repo_dir/skills/$skill/SKILL.md" ]; then
    printf '检出缺少 %s/SKILL.md\n' "$skill" >&2
    exit 1
  fi
  for skills_dir in "$HOME/.claude/skills" "$HOME/.agents/skills"; do
    target="$skills_dir/$skill"
    if [ -e "$target" ] || [ -L "$target" ]; then
      printf '已存在，跳过 %s\n' "$target"
      continue
    fi
    ln -s "$repo_dir/skills/$skill" "$target" || exit 1
  done
done
```

可按实际检出位置调整 `repo_dir`。之后每次运行 dev-flow 都会先把这份检出快进到最新 main。新增 dev-flow 工作机时，在该机器安装后到 hc 登记，dev-flow 会自动发现。
