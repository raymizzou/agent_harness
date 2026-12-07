# ADR-0001：Skill 的存放、版本锁定与多运行时消费

- 状态：待合入；合入后即为 Accepted
- 日期：2026-12-06
- 相关 Issue：[#1 总纲](https://github.com/raymizzou/agent_harness/issues/1)、[#2 本 ADR 的关卡](https://github.com/raymizzou/agent_harness/issues/2)、[#3 机制核实与演练](https://github.com/raymizzou/agent_harness/issues/3)、[#4 Mac mini 实测](https://github.com/raymizzou/agent_harness/issues/4)

## 背景

业务仓库（先是 OpenTrader）需要以明确版本使用本仓库的 Skill，能独立升级和回滚，并保证三个运行时（Claude Code、Codex、Antigravity）在多台机器（Mac mini、MacBook Air）上读到的是同一份。业务仓库里应只有一个版本锁定来源。

约束：

- 开发者在本地通过 Herdr 在三个运行时之间切换，Skill 的格式和加载方式不能绑定其中任何一个。
- OpenTrader 的评审会话在独立的 git worktree 中启动，Skill 必须在全新 worktree 里开箱可用。
- MVP 不涉及 CI；本仓库的内容可以公开，转公开的时间未定。
- 新增代码越少越好。

## 决定

### D1 版本依赖：用 `npx skills`，固定到 tag，固定 CLI 版本

业务仓库通过 [`npx skills`](https://github.com/vercel-labs/skills)（vercel-labs/skills，MIT）安装 Skill：

```
# 写法未逐字实测，见“证据”一节
npx skills@1.10.1 add raymizzou/agent_harness@vX.Y.Z --skill <名字> --agent claude-code codex antigravity -y
```

- 固定 `skills` 的 CLI 版本（演练所用为 1.10.1），升级 CLI 本身是显式动作。
- 已知可用的是 GitHub 简写 `owner/repo@tag`；`file://…@tag` 不可用；其他写法未测。
- 约定设置 `DISABLE_TELEMETRY=1`（演练同时设了 `DO_NOT_TRACK=1`）。工具默认发送匿名使用数据，并对公开 GitHub 仓库发起安全审计请求；本仓库转公开后，安装会带出仓库和 Skill 标识。
- 要求 Node ≥ 22.20。

### D2 层级与布局：项目层，并且提交安装产物

Skill 放在**项目层**，不放全局层。随业务仓库 clone 即得到锁定版本，多台机器和 worktree 自动一致；全局层需要每台机器单独安装，且无法按项目锁定。

harness 侧（只建实际用到的）：

```
skills/<名字>/SKILL.md     # 另可含 references/、CHANGELOG.md
```

业务仓库侧，由 `npx skills` 生成：

```
.agents/skills/<名字>/     # 实际文件，Codex 与 Antigravity 读这里
.claude/skills/<名字>      # 指向上面的相对符号链接，Claude Code 读这里
skills-lock.json           # 记录来源、commit、校验值
```

**三者一并提交。** 这样 clone、新机器和 worktree 都不依赖 Node 或网络；锁文件用于升级、回滚和校验。

唯一的源格式是 `SKILL.md`（YAML 头加 Markdown 正文）。按官方文档，三个运行时都原生发现这种布局；实测已证明 Claude Code 与 Codex，Antigravity 的原生发现尚待对照（见“证据”）。据此**暂不建 `adapters/`**，仅当某个运行时被证明确需适配时再加。

### D3 升级与回滚是业务仓库里的显式操作

- **升级：** 把 tag 改成新版本，重新运行 `add`，作为业务仓库的一个 PR 提交。改动集中在 `SKILL.md`、新增文件和锁文件，diff 里都可见。
- **回滚：** `git revert` 该 PR，或重新 `add` 旧 tag。演练中两种方式都成功，且升级新增的文件在回滚后被正确删除。
- **没有“有新版本”的提示。** 固定了 tag 的 Skill 不会被 `update` 带到新 tag，`check` 也不会提示新 tag。因此发布新版本时需要另外通知业务仓库；这条要落进采用环节（[#1](https://github.com/raymizzou/agent_harness/issues/1) §4 环节 8）的流程，见遗留项。
- **锁的是 commit，不是 tag 名。** 远端 tag 被移动后，按锁文件还原出的仍是原版本；`npx skills check` 能发现已锁定的 tag 被移动，并以退出码 1 报告；它发现不了新 tag。

### D4 版本语义（初定，在 Eval 框架 Issue 中细化）

- 使用 `vMAJOR.MINOR.PATCH` tag，**整个仓库共用一套**（`npx skills add 仓库@tag` 是仓库级的）。
- 1.0 之前，行为变化提升 MINOR（包括一次经 Eval 的 Skill 改进，如 v0.1 到 v0.2），PATCH 只用于不改变行为的修订。1.0 的时间点另定。
- 破坏性变更（以 Reviewer 的输入或输出契约变化为准，具体项由 Skill 固化 Issue 定义）在 Release notes 里单独标明。
- Release notes 附 Eval 摘要，仅含聚合指标。
- 发布始终由人批准。

### D5 回流与隐私边界

本仓库的所有内容，包括 Issue、PR、Release，一律按公开内容对待。检查规则：

1. 不放业务代码、真实 Eval 案例、标准答案；示例只用合成案例。
2. 不放凭据，也不放个人信息：邮箱、本机用户名与绝对路径、私密的偏好与决策记录。
3. 不点名私有业务仓库，不引用其内容。
4. 从业务仓库回流的只有聚合指标和脱敏的报告。

检查方式：PR 描述里附一份对照上面四条的清单，并在转公开前做一次人工审查，范围包括既有 Issue 和评论（含编辑历史）。转公开时开启 secret scanning 与 push protection；它们只能抓凭据，抓不到个人信息、路径和私有仓库名。

## 备选方案

下表只列实测或有依据的项目；“推断”指按机制分析，未测。

| 标准 | `npx skills`（采用） | git submodule | 自写同步脚本 |
| --- | --- | --- | --- |
| 升级与回滚只改一处 | 实测通过 | 推断：改子模块指针 | 取决于实现 |
| 锁定到 tag 或 SHA | 实测：锁到 commit，tag 被移动后仍还原原版本 | 推断：SHA 天然锁定 | 需自行实现 |
| 改动在业务仓库 diff 中可见 | 实测：内容与锁文件的变化都可见 | 推断：只见指针变化，内容变化要另外看 | 取决于实现 |
| 三个运行时都能用 | 部分实测：`npx skills` 的产物只在 Linux 上由 Claude Code 验证过；Codex 与 Antigravity 在 macOS 上读到的是手工搭建的同形布局；Antigravity 的原生发现待证；worktree 里均有效 | 推断：仓库内是 `skills/<名字>/`，目录深度与运行时要求不符，需再加符号链接或复制 | 可生成同样的布局 |
| 拉取无需凭据 | 公开后成立；私有期走现有 git 或 gh 凭据（按文档，未测） | 同左 | 同左 |
| 新增代码 | 0 行，但引入第三方依赖 | 0 行 | 约几十行，自己维护 |

**subtree、GitHub Release 包、插件市场式的锁定**未深入评估：subtree 在不压缩历史时会把 harness 的历史并入业务仓库；Release 包需要自写下载与解压；插件市场式的锁定多半绑定单一运行时（推断，未核实）。在已演练的范围内 `npx skills` 满足各项标准，所以暂不再比较它们。

**保留 git submodule 与同步脚本作为后备**，仅在 `npx skills` 走真实 GitHub 流程失败，或其行为变化无法接受时启用。

## 证据

据 [#3](https://github.com/raymizzou/agent_harness/issues/3) 与 [#4](https://github.com/raymizzou/agent_harness/issues/4) 的演练记录，概括如下：

| 运行时 | 结果 | 机制证据 |
| --- | --- | --- |
| Claude Code（Linux） | 固定、升级、回滚、全新 worktree 都正确 | 强：启动事件的 `skills` 列表原生包含该 Skill；同一文件放到非发现路径时不被识别 |
| Codex 0.174.0（Mac mini） | 同一份布局下读到正确版本，全新 worktree 里也对 | 较强：日志中有使用该 Skill 的记录 |
| Antigravity `agy` 1.5.25（Mac mini） | 同上 | 待补：只有回复正确，缺少原生发现的对照 |

`npx skills` 本身只在 Linux 上跑过，用本地 git 仓库代替 GitHub，使用的是本地安装的 `skills` 1.10.1（`npx skills@1.10.1` 这一写法未逐字实测）；macOS 上用的是手工搭建的同样布局。

## 后果

好处：

- 业务仓库 clone 一次就得到锁定版本；已测的组合（Claude Code 在 Linux，Codex 与 Antigravity 在 macOS）读到的是同一份，升级与回滚是业务仓库里的一个 PR。
- 不需要自写代码，不需要 `adapters/`。
- 安装产物已提交，新机器和 worktree 不依赖 Node 与网络。

代价与风险：

- 依赖第三方 CLI：要求较新的 Node，默认带遥测，行为可能变化。缓解：固定 CLI 版本、关闭遥测、保留后备方案。
- 没有新版本提示，采用依赖发布流程里的显式通知。
- 业务仓库的 diff 会包含 Skill 内容的变化。这是想要的可见性，也会增加 diff 体积。
- 已提交的安装产物可能被手改而漂移。`skills list` 会标出与锁文件不一致的项，按锁文件还原会覆盖回锁定内容。约定：不手改已安装的 Skill，改动回到本仓库。
- 这套机制尚未用真实 GitHub 上的 tag 走通。

## 遗留项（不阻塞合入，合入后在 #3 的清单里逐项记录）

- Herdr 是否影响加载：未测，演练都是命令行直接启动。
- Antigravity 的原生发现机制对照，以及图形界面是否一致。
- 在 macOS 上用真实 tag 实际运行 `npx skills`：建议在 harness 首个真实 release 时做。
- 私有仓库转公开前，拉取所需的认证方式。
- MacBook Air 的 Node 版本（Mac mini 为 v26.7.0，满足要求）。
- 把“发布新版本需通知业务仓库”写进 #1 §4 环节 8 的流程。
- 占位 Skill 在 OpenTrader 分支上的预演（#3 的完成标准之一）：拟并入首次真实采用，待确认。
- 转公开前审查既有 Issue 和评论：有的点名了私有仓库，有的含本机用户名与路径。只改写评论不够，编辑历史对有读权限的人仍可见，必要时删除后重发。
- 演练每项只跑了一次，没有重复。Reviewer 的 Eval 初定按 3 次重复。

移交 Eval 框架 Issue 的输入：

- Mac mini 上的执行 Agent 在 Agent 会话里调用 `agy` 时清除了会话注入的 `ANTIGRAVITY_*` 环境变量，以得到独立会话；未做不清除的对照。若 runner 需要这样调用 `agy`，要考虑这一点。
- Codex 提示全局指令合计超过其项目文档上限（`project_doc_max_bytes`），是否截断未核实。manifest 可以考虑记录实际送到模型的指令大小。

## 本 ADR 不决定

- 许可证与转公开的时间（#2 的范围里原有这一项；转公开建议在首批内容经过审查之后）。
- Eval runner 与业务仓库案例之间的调用边界：案例的约定路径、runner 如何锁版本和被调用、结果写到哪里。#2 的范围里原有这一项，现移交 Eval 框架 Issue。
- Reviewer 的输入与输出契约，归 Skill 固化 Issue。
