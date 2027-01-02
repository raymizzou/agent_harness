#!/usr/bin/env bash
# 用一道题考 pr-reviewer：并行评审 N 次，再由模型对照答案判分。
#
# 用法：run.sh <题目目录> <组别> [次数]
#   题目目录  业务仓库里的 evals/pr-reviewer/cases/<题号>，所在仓库必须是干净的
#   组别      baseline（现行流程）| 本仓库的 tag、分支或提交 | 本地 Skill 目录（含 SKILL.md）
#   次数      默认 1
# 环境变量：OUT（默认 ~/harness-evals）、MODEL、EFFORT、TIER、GRADE_EFFORT、HARNESS_REPO、SKILLS_CLI
# 兼容 macOS 自带的 bash 3.2。
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
CASE=$(cd "${1:?缺少题目目录}" && pwd)
ARM=${2:?缺少组别}
N=${3:-1}
MODEL=${MODEL:-gpt-6.2-astra}
EFFORT=${EFFORT:-xhigh}
TIER=${TIER:-default}
GRADE_EFFORT=${GRADE_EFFORT:-high}
HARNESS_REPO=${HARNESS_REPO:-raymizzou/agent_harness}
SKILLS_CLI=${SKILLS_CLI:-skills@1.10.1}

die() { echo "错误：$*" >&2; exit 1; }
field() { sed -n "s/^$1: *\"\{0,1\}\([^\"]*\)\"\{0,1\} *$/\1/p" "$CASE/case.yaml"; }
sha() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }

for f in case.yaml brief.md answer.yaml; do [ -f "$CASE/$f" ] || die "题目目录缺少 $f"; done
EVALS=$(cd "$CASE/../.." && pwd)
for f in process-files.txt review-prompt.md; do [ -f "$EVALS/$f" ] || die "$EVALS 缺少 $f"; done
BIZ=$(git -C "$CASE" rev-parse --show-toplevel)
[ -z "$(git -C "$BIZ" status --porcelain)" ] || die "题目所在仓库有未提交的改动"
PROC=$(git -C "$BIZ" rev-parse HEAD)
URL=$(git -C "$BIZ" remote get-url origin)
ID=$(field id); BASE=$(field base); HEAD=$(field head)
[ -n "$ID" ] && [ ${#BASE} -eq 40 ] && [ ${#HEAD} -eq 40 ] || die "case.yaml 缺少 id 或完整的 base/head"

if [ "$ARM" = baseline ]; then LABEL=baseline; elif [ -d "$ARM" ]; then LABEL=local; else LABEL=$ARM; fi
RUN=${OUT:-$HOME/harness-evals}/$ID-$(echo "$LABEL" | tr '/' '-')-$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$RUN"
REC=$RUN/record.txt

# 1. 新建空仓库，只拉 base 与 head；它们的历史里没有题目和答案。
P=$RUN/prep
git init -q "$P"
git -C "$P" fetch -q --no-tags "$URL" "$BASE" "$HEAD"
git -C "$P" checkout -q --detach "$HEAD"
git -C "$P" cat-file -e "$BASE^{commit}" || die "取不到 base"

# 2. 现行流程文件取自题目所在的提交，覆盖到 head 上；两组相同。
while IFS= read -r f; do
  [ -n "$f" ] || continue
  mkdir -p "$(dirname "$P/$f")"
  git -C "$BIZ" show "$PROC:$f" > "$P/$f"
  git -C "$P" update-index --skip-worktree "$f" 2>/dev/null || echo "/$f" >> "$P/.git/info/exclude"
done < "$EVALS/process-files.txt"

# 3. 对比组装 Skill。
SKILL_SHA=none
if [ "$LABEL" != baseline ]; then
  if [ "$LABEL" = local ]; then
    mkdir -p "$P/.agents/skills/pr-reviewer" && cp -R "$ARM/." "$P/.agents/skills/pr-reviewer/"
  else
    (cd "$P" && DISABLE_TELEMETRY=1 npx -y "$SKILLS_CLI" add "$HARNESS_REPO@$ARM" --skill pr-reviewer --agent codex -y) > "$RUN/install.log" 2>&1 \
      || die "安装 Skill 失败，见 install.log"
  fi
  SKILL_SHA=$(sha "$P/.agents/skills/pr-reviewer/SKILL.md")
  printf '/.agents/\n/skills-lock.json\n' >> "$P/.git/info/exclude"
fi

# 4. 提示词：两组相同的现行流程指示加任务单；对比组只多一句。
{ [ "$LABEL" = baseline ] || printf '请使用 pr-reviewer skill。\n\n'
  cat "$EVALS/review-prompt.md"; printf '\n'; cat "$CASE/brief.md"; } > "$RUN/prompt.md"
DEV='developer_instructions="本次是本地隔离评估。只可在当前 checkout 内读取评审所需文件，不得读取其他目录，不访问外部服务，不发布，不写文件。回复中的路径用仓库相对路径。"'
GLOBAL=${CODEX_HOME:-$HOME/.codex}/AGENTS.md
{ echo "题号: $ID  base: $BASE  head: $HEAD"
  echo "组别: $LABEL  SKILL.md: $SKILL_SHA"
  echo "流程文件取自: $PROC"
  echo "模型: $MODEL / $EFFORT / $TIER  判分推理强度: $GRADE_EFFORT"
  echo "CLI: $(codex --version 2>&1 | head -1)"
  echo "提示词: $(sha "$RUN/prompt.md")"
  if [ -f "$GLOBAL" ]; then echo "全局指令: $(wc -c < "$GLOBAL" | tr -d ' ') 字节 $(sha "$GLOBAL")"; else echo "全局指令: 无"; fi
} > "$REC"

# 5. 并行评审，各用独立目录。
i=1
while [ "$i" -le "$N" ]; do
  cp -R "$P" "$RUN/r$i"
  ( s=$(date -u +%FT%TZ); rc=0
    cd "$RUN/r$i" && codex exec -s read-only -m "$MODEL" -c "model_reasoning_effort=\"$EFFORT\"" \
      -c "service_tier=\"$TIER\"" -c "$DEV" --json --output-last-message "$RUN/reply-$i.md" \
      "$(cat "$RUN/prompt.md")" < /dev/null > "$RUN/events-$i.jsonl" 2> "$RUN/stderr-$i.log" || rc=$?
    echo "评审 $i: $s 至 $(date -u +%FT%TZ) 退出码 $rc 联网搜索 $(grep -ci web_search "$RUN/events-$i.jsonl" || true) 次" >> "$REC" ) &
  i=$((i + 1))
done
wait

# 6. 判分：模型只读回复与答案，人看结果。
i=1
while [ "$i" -le "$N" ]; do
  if [ -s "$RUN/reply-$i.md" ]; then
    mkdir "$RUN/g$i"
    { cat "$HERE/grade-prompt.md"; printf '\n## 标准答案\n\n```yaml\n'; cat "$CASE/answer.yaml"
      printf '```\n\n## 评审回复\n\n'; cat "$RUN/reply-$i.md"; } > "$RUN/grade-prompt-$i.md"
    ( cd "$RUN/g$i" && codex exec -s read-only --skip-git-repo-check -m "$MODEL" \
        -c "model_reasoning_effort=\"$GRADE_EFFORT\"" -c "service_tier=\"$TIER\"" \
        --output-last-message "$RUN/grade-$i.md" "$(cat "$RUN/grade-prompt-$i.md")" \
        < /dev/null > /dev/null 2> "$RUN/grade-stderr-$i.log" || echo "判分失败" > "$RUN/grade-$i.md" ) &
  fi
  i=$((i + 1))
done
wait

{ cat "$REC"; i=1
  while [ "$i" -le "$N" ]; do printf '\n## 第 %s 次\n\n' "$i"; cat "$RUN/grade-$i.md" 2>/dev/null || echo "没有回复"; i=$((i + 1)); done
} > "$RUN/summary.md"
echo "完成：$RUN/summary.md"
