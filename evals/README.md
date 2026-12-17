# 评估

用固定的题目考一个 Skill，回答两个问题：它比业务仓库现行的做法好、差，还是差不多；改了 Skill 之后有没有改坏。计划与结论见 [Issue #13](https://github.com/raymizzou/agent_harness/issues/13)。

本仓库只放考试脚本和判分指示。题目、答案、对照组的定义和原始结果都放在业务仓库，本仓库只收聚合指标。

## pr-reviewer

### 业务仓库里的题目

```
evals/pr-reviewer/
  process-files.txt     # 现行评审流程的文件，每行一个路径
  review-prompt.md      # 现行流程给评审员的指示，两组相同
  cases/<题号>/
    case.yaml           # id、repo、base 与 head 的完整 SHA、type
    brief.md            # 交给评审员的任务单，两组相同
    answer.yaml         # 必须抓到 / 不该报 / 不计分，每项有 id 和内容
```

- 题型三类：有真缺陷、没有问题、容易误报。
- 只给有定论的项目计分。答案依据业务事实和人的判断，不以被考 Skill 自己的规则为依据。

### 运行

在装有 Codex 和 Node 的机器上：

```sh
evals/pr-reviewer/run.sh <业务仓库>/evals/pr-reviewer/cases/<题号> <组别> [次数]
```

组别是 `baseline`（现行流程）、本仓库的 tag 或分支，或者一个本地 Skill 目录（改 Skill 时用）。

脚本做的事：

1. 新建空仓库，只拉取 base 与 head 两个提交，评审员因此看不到题目和答案。
2. 把 `process-files.txt` 所列文件从题目所在的提交取出，覆盖到 head 上。题目的 head 通常早于现行流程。
3. 对比组安装指定版本的 Skill，提示词多一句“请使用 pr-reviewer skill”，其余与对照组相同。
4. 用与实际评审相同的模型和推理强度，只读、并行运行指定次数。
5. 由模型对照答案判分。

结果写在 `~/harness-evals/<题号>-<组别>-<时间>/`。`summary.md` 汇总每次的记录和判分；`record.txt` 记下题目、组别、Skill 校验值、流程文件所取的提交、模型、CLI 版本、全局指令的大小与校验值，以及每次的起止时间、退出码和联网搜索次数。

| 场合 | 跑什么 |
| --- | --- |
| 改 Skill 时 | 相关的 1 道题，本地 Skill 目录，1 次 |
| 发版前 | 全部题，新版本，各 3 次 |
| 只做一次 | `baseline`，存下复用；换模型、CLI 或现行流程文档时重跑 |
