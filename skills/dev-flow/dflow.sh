#!/usr/bin/env bash
# dev-flow 的执行脚本：在 Main 所在的机器上执行，让工作机上的 Codex 实现和评审。工作机可以就是本机。
# 对所有仓库、机器和运行时通用：只提供动作，不规定先后顺序；顺序和门禁由各仓库自己的规则决定。不要在这里写任何仓库或机器的特例。
# 每次运行先把本脚本所在的 Agent Harness 检出快进到最新 main，再用更新后的脚本和评审规则执行。
# 工作机：任务已有记录就沿用；否则用 DFLOW_MACHINE；否则本机装了 codex 就用本机；否则用 hc 里唯一在线的机器，有多台时要指定。
# 用法：dflow.sh start  <仓库> <任务> [基线分支，默认 main]
#       dflow.sh work   <仓库> <任务> <任务书文件>     首次新开会话，之后续用同一会话
#       dflow.sh diff   <仓库> <任务>
#       dflow.sh commit <仓库> <任务> <提交说明文件>
#       dflow.sh review <仓库> <任务> <评审任务单文件>  评审代码；首次新开会话，复审续用同一会话
#       dflow.sh check  <仓库> <任务> <问题文件>        只读提问（例如评审方案），每次都是新会话
#       dflow.sh publish <仓库> <任务> <PR 标题文件> <PR 正文文件>
#       dflow.sh clean  <仓库> <任务> [yes]            不带 yes 只预览；带 yes 移除干净且已合并的工作树（保留分支）和 scratch/
# start、publish、clean 要在该仓库的本地克隆里运行。
# 环境变量：DFLOW_MACHINE=<hc 里的机器名，或 local 表示本机>
#           DFLOW_NO_SYNC=1：这次不更新 Agent Harness
#           DFLOW_TIER=fast|default（项目规则要求时才改）
#           DFLOW_MIN_FREE_GB（默认 30）：start 时工作机可用空间低于它就提醒
#           DFLOW_PROJECTS / DFLOW_TREES / DFLOW_STATE：工作机上的目录，默认在工作机主目录下的 projects、worktrees、.local/share/dev-flow
set -euo pipefail
die() { echo "错误：$*" >&2; exit 1; }

# 先更新 Agent Harness。脚本的真实位置是 <检出>/skills/dev-flow/dflow.sh，技能目录里的是指向它的软链接
SELF=$(python3 -I -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "${BASH_SOURCE[0]}")
HARNESS=$(cd "$(dirname "$SELF")/../.." && pwd)
if [ -z "${DFLOW_NO_SYNC:-}" ]; then
  export DFLOW_NO_SYNC=1
  if [ "$(git -C "$HARNESS" symbolic-ref -q --short HEAD 2>/dev/null || true)" != main ]; then
    echo "警告：$HARNESS 不在 main 分支上，没有更新 Agent Harness，这次用的是 $(git -C "$HARNESS" rev-parse --short HEAD 2>/dev/null || echo 未知)" >&2
  else
    old=$(git -C "$HARNESS" rev-parse HEAD)
    if git -C "$HARNESS" pull -q --ff-only </dev/null >&2; then
      new=$(git -C "$HARNESS" rev-parse HEAD)
      if [ "$old" != "$new" ]; then
        echo "Agent Harness 已更新到 ${new:0:7}。本 Skill 的 SKILL.md 可能也变了，重新读一遍" >&2
        exec "$SELF" "$@"
      fi
    else
      echo "警告：没能把 $HARNESS 更新到最新 main，这次用的是 $(git -C "$HARNESS" rev-parse --short HEAD)" >&2
    fi
  fi
fi

SKILL=${DFLOW_REVIEW_SKILL:-$HARNESS/skills/pr-reviewer/SKILL.md}
LIMIT=${DFLOW_TIMEOUT:-7200}
TIER=${DFLOW_TIER:-default}
MINFREE=${DFLOW_MIN_FREE_GB:-30}
CMD=${1:-}; REPO=${2:-}; TASK=${3:-}
[ -n "$CMD" ] && [ -n "$REPO" ] && [ -n "$TASK" ] || die "用法见脚本开头"
for v in "$REPO" "$TASK" "${4:-x}"; do case "$v" in -*|*..*) die "参数不合法：$v";; esac; done
[[ "$REPO$TASK" =~ ^[A-Za-z0-9._-]+$ ]] || die "仓库名和任务名只能用字母、数字、点、下划线、短横线"
case "$TIER" in fast|default) ;; *) die "DFLOW_TIER 只能是 fast 或 default";; esac
[[ "$MINFREE" =~ ^[0-9]+$ ]] || die "DFLOW_MIN_FREE_GB 只能是整数"

# 选工作机
PICK=${XDG_STATE_HOME:-$HOME/.local/state}/dev-flow/$REPO/$TASK.machine
MACHINES=
machines() { [ -n "$MACHINES" ] || MACHINES=$(hc machine ls --json) || die "读不到 hc 的机器清单（hc machine ls）"; }
hcq() { python3 -I -c "import json,sys; ms=json.loads(sys.argv[1])['machines']; $1" "$MACHINES" "${2:-}"; }
if [ -s "$PICK" ]; then
  M=$(cat "$PICK"); [ -z "${DFLOW_MACHINE:-}" ] || [ "$DFLOW_MACHINE" = "$M" ] || die "这个任务在 $M 上，不能改用 $DFLOW_MACHINE"
elif [ -n "${DFLOW_MACHINE:-}" ]; then M=$DFLOW_MACHINE
elif command -v codex >/dev/null 2>&1; then M=local
else
  machines; ON=$(hcq 'print(" ".join(m["name"] for m in ms if m.get("state")=="connected"))')
  case $(wc -w <<<"$ON" | tr -d ' ') in
    0) die "本机没有 codex，hc 里也没有在线的机器（hc machine ls）";;
    1) M=$ON;;
    *) die "本机没有 codex，hc 里有多台在线机器：${ON}。问用户这个任务用哪台，然后加 DFLOW_MACHINE=<机器名> 运行";;
  esac
fi
[[ "$M" =~ ^[A-Za-z0-9._-]+$ ]] || die "机器名不合法：$M"

# 本机直接执行；别的机器走 ssh，地址取 hc 登记的 target，可带端口（不是 ssh 接入的机器暂不支持）。远端脚本只用 POSIX 写法
if [ "$M" = local ]; then
  RHOME=$HOME; ONM=()
  remote() { "${SHELL:-/bin/sh}" -ls "$@"; }
  rsh() { sh -c "$1"; }
  put() { [ -s "$1" ] || die "文件不存在或为空：$1"; cat "$1" > "$ST/$2"; }
else
  machines
  H=$(hcq 'print(next((m.get("target") or "" for m in ms if m["name"]==sys.argv[2] and not m.get("via")), ""))' "$M")
  [ -n "$H" ] || die "hc 里没有机器 ${M}，或它不是通过 ssh 接入的"
  SSHP=(); if [[ "$H" =~ ^(.+):([0-9]+)$ ]]; then H=${BASH_REMATCH[1]}; SSHP=(-p "${BASH_REMATCH[2]}"); fi
  [[ "$H" =~ ^[A-Za-z0-9@._-]+$ ]] || die "机器地址不合法：$H"
  xssh() { ssh -o BatchMode=yes ${SSHP[@]+"${SSHP[@]}"} "$@"; }
  RHOME=$(xssh -n "$H" 'printf %s "$HOME"') || die "连不上工作机 $M"
  ONM=(--on "$M")
  remote() { xssh "$H" '"$SHELL"' -ls "$@"; }
  rsh() { xssh -n "$H" "$1"; }
  put() { [ -s "$1" ] || die "文件不存在或为空：$1"; xssh "$H" "cat > $ST/$2" < "$1"; }
fi
PROJECTS=${DFLOW_PROJECTS:-$RHOME/projects}
TREES=${DFLOW_TREES:-$RHOME/worktrees}
STATES=${DFLOW_STATE:-$RHOME/.local/share/dev-flow}
[[ "$PROJECTS$TREES$STATES" =~ ^[A-Za-z0-9._/-]+$ ]] || die "路径不合法"
R=$PROJECTS/$REPO; WT=$TREES/$REPO/$TASK; ST=$STATES/$REPO/$TASK
has_start() { rsh "test -f $ST/base" || die "还没有 start 这个任务"; }

# codex_run <角色> <沙箱> <模型> <强度> <输出名> <提示词> [续用的会话]
codex_run() {
  local json rc args=(codex exec -s "$2" -m "$3" -c "model_reasoning_effort=\"$4\"" -c 'approval_policy="never"' -c 'service_tier="'"$TIER"'"' -o "$ST/$5")
  [ -z "${7:-}" ] || args+=(resume "$7")
  json=$(hc run --json ${ONM[@]+"${ONM[@]}"} --cwd "$WT" --name "df-$1-$(date +%H%M%S)-$$" --outlive-parent --timeout "$LIMIT" -- "${args[@]}" "$6") || true
  rc=$(python3 -I -c '
import json,sys
try:
    d=json.loads(sys.argv[1]); w=d.get("wait") or {}
    print("终端:",d.get("address"),file=sys.stderr)
    print(w.get("exit_code") if w.get("ended") else "running")
except Exception: print("unknown")' "$json")
  [ "$rc" = running ] && die "到了 ${LIMIT} 秒仍在运行。不要重发，先用 hc read 看终端"
  [ "$rc" = 0 ] || die "Codex 没有正常结束（${rc}）。不要直接重发，先用 hc read 看终端"
}

session() { rsh "cat $ST/$1-session 2>/dev/null; touch $ST/stamp" || true; }
# save_session <角色> <任务书文件名>：按提示词里唯一的任务书路径找出会话号，供下一轮续用
save_session() {
  remote "$WT" "$ST" "$1" "$2" <<'E'
for f in $(find ~/.codex/sessions -name 'rollout-*.jsonl' -newer "$2/stamp"); do
  head -1 "$f" | grep -qF "\"cwd\":\"$1\"" && grep -F '"role":"user"' "$f" | grep -qE "(任务书|任务单) $2/$4" && { echo "$f" | grep -oE '[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}' | tail -1 > "$2/$3-session"; break; }
done
[ -s "$2/$3-session" ] || echo "警告：没找到 $3 会话号，下一轮会新开会话" >&2
E
}

case "$CMD" in
start)
  BASE=${4:-main}; [[ "$BASE" =~ ^[A-Za-z0-9._/-]+$ ]] || die "分支名不合法"
  URL=$(git remote get-url origin 2>/dev/null || true); [ "$(basename "${URL:-x}" .git)" = "$REPO" ] || URL=none
  [[ "$URL" =~ ^[A-Za-z0-9@:/._-]+$ ]] || die "远端地址不合法"
  echo "工作机：$M"
  remote "$R" "$WT" "$ST" "$TASK" "$BASE" "$URL" "$MINFREE" <<'E'
set -e
if [ ! -e "$1" ]; then
  [ "$6" = none ] && { echo "工作机上没有 $1。请在该仓库的本地克隆里运行 start，以便自动克隆" >&2; exit 1; }
  echo "工作机上没有该仓库，正在克隆"; git clone -q "$6" "$1" </dev/null
fi
[ "$6" = none ] && { echo "本机当前目录不是 $(basename "$1") 的克隆（或没有 origin），无法核对工作机上的 $1。请在该仓库的本地克隆里运行 start" >&2; exit 1; }
# 归一成 主机/路径：去掉尾斜杠和 .git；URL 写法去掉协议、用户和端口；scp 写法把主机后的冒号换成斜杠
norm() { printf '%s' "$1" | sed -E 's#/+$##; s#\.git$##; s#^[a-z+]+://([^@/]*@)?([^/:]+)(:[0-9]+)?/#\2/#; s#^[^@/:]*@##; s#^([^/:]+):#\1/#'; }
have=$(git -C "$1" remote get-url origin 2>/dev/null || true)
[ "$(norm "$have")" = "$(norm "$6")" ] || { echo "工作机上的 $1 指向 ${have:-（没有 origin）}，和本机的 $6 不是同一个仓库" >&2; exit 1; }
[ -e "$2" ] && { echo "工作树已存在：$2" >&2; exit 1; }
[ -e "$3" ] && { echo "任务记录已存在：$3" >&2; exit 1; }
cd "$1"; git fetch -q origin "$5" </dev/null
mkdir -p "$(dirname "$2")" "$3"
git worktree add -q --no-track -b "$4" "$2" "origin/$5" </dev/null
git -C "$2" rev-parse HEAD > "$3/base"; echo "$5" > "$3/base-branch"
echo "工作树: $2"; echo "记录: $3"; echo "base: $(cat "$3/base")"
avail=$(df -Pk "$HOME" | awk 'NR==2{print int($4/1048576)}'); echo "可用空间: ${avail}G"
if [ "$avail" -lt "$7" ]; then
  echo "提醒：可用空间低于 $7G。本仓库较大的旧任务（du 计，克隆副本实际占用更小）："
  find "$(dirname "$3")" "$(dirname "$2")" -mindepth 1 -maxdepth 1 -type d -exec du -sk {} + 2>/dev/null | sort -rn | head -5 | awk '{printf "  %.1fG\t%s\n", $1/1048576, $2}'
fi
E
  mkdir -p "$(dirname "$PICK")"; echo "$M" > "$PICK"
  ;;
work)
  has_start; N=$(date +%Y%m%d-%H%M%S); put "${4:?缺少任务书}" "work-$N.md"
  SID=$(session worker)
  codex_run worker workspace-write gpt-6.2-sol high "work-$N-reply.md" \
"你是 worker。完整读取任务书 $ST/work-$N.md 并一次做完。这是一次性的非交互运行：读完直接开始，不要停下来等 ACK 或放行，不要派生其他 agent。只改当前工作树 ${WT}。Git 只读：不暂存、不提交、不推送。没有网络；被沙箱拒绝时不要绕过，写进结果。最后的回复就是交接，写明：状态（DONE、BLOCKED 或 OUT_OF_SCOPE）、改了哪些文件、跑了哪些测试及结果、没完成或需要决定的事。" "$SID"
  [ -n "$SID" ] || save_session worker "work-$N.md"
  rsh "cat $ST/work-$N-reply.md"
  ;;
diff)
  has_start
  remote "$WT" "$ST" <<'E'
cd "$1" || exit 1; git status --short; git add -AN . </dev/null; git --no-pager diff "$(cat "$2/base")"; git reset -q </dev/null
E
  ;;
commit)
  has_start; put "${4:?缺少提交说明}" commit-msg
  remote "$WT" "$ST" <<'E'
set -e
cd "$1"; git add -A </dev/null; git commit -q -F "$2/commit-msg" </dev/null
echo "base: $(cat "$2/base")"; echo "head: $(git rev-parse HEAD)"; git --no-pager show --stat --format= HEAD
E
  ;;
review)
  has_start; N=$(date +%Y%m%d-%H%M%S); put "${4:?缺少评审任务单}" "review-$N.md"; put "$SKILL" pr-reviewer.md
  STATUS=$(rsh "git -C $WT status --porcelain") || die "读不到工作树状态"
  [ -z "$STATUS" ] || die "工作树有未提交的改动，先 commit 再评审"
  SID=$(session reviewer)
  codex_run review read-only gpt-6.3-astra xhigh "review-$N-reply.md" \
"你是独立评审员。先完整读取评审规则 $ST/pr-reviewer.md，再读取评审任务单 $ST/review-$N.md，然后按规则评审当前仓库 ${WT}。这是一次性的非交互运行：读完直接开始，不要停下来等 ACK 或放行，不要派生其他 agent。只读，不发布。最后的回复就是评审结果，用规则里的输出格式。" "$SID"
  [ -n "$SID" ] || save_session reviewer "review-$N.md"
  rsh "cat $ST/review-$N-reply.md"
  ;;
check)
  has_start; N=$(date +%Y%m%d-%H%M%S); put "${4:?缺少问题文件}" "check-$N.md"
  codex_run check read-only gpt-6.3-astra xhigh "check-$N-reply.md" \
"完整读取 $ST/check-$N.md 并照做，需要时阅读当前仓库 ${WT}。这是一次性的非交互运行：读完直接开始，不要停下来等 ACK 或放行，不要派生其他 agent。只读，不发布。最后的回复就是结果。"
  rsh "cat $ST/check-$N-reply.md"
  ;;
publish)
  has_start; [ -s "${4:-}" ] && [ -s "${5:-}" ] || die "缺少 PR 标题或正文文件"
  rsh "cd $WT && git push -q -u origin $TASK </dev/null" || die "推送失败"
  BASEBR=$(rsh "cat $ST/base-branch") || die "读不到任务的基线分支"
  URLS=$(gh pr list --head "$TASK" --state open --json url,isCrossRepository,baseRefName -q ".[] | select(.isCrossRepository == false and .baseRefName == \"$BASEBR\") | .url") || die "查询 PR 失败，没有创建新 PR"
  if [ -n "$URLS" ]; then echo "$URLS"; else gh pr create --base "$BASEBR" --head "$TASK" --title "$(cat "$4")" --body-file "$5"; fi
  ;;
clean)
  MODE=${4:-preview}; case "$MODE" in preview|yes) ;; *) die "第三个参数只能是 yes";; esac
  # 工作机的 gh 可能未登录，PR 状态在本机查；必须在该仓库的本地克隆里运行。按分支名查已合并的 PR，head 必须与工作树一致才算已合并
  HEADS=$(gh pr list --head "$TASK" --state merged --json headRefOid -q '.[].headRefOid' 2>/dev/null | tr '\n' ',' || true)
  [[ "$HEADS" =~ ^([0-9a-f]{40},)+$ ]] || HEADS=none   # 逗号分隔：远端参数经 ssh 拼成一行，不能含空格
  echo "工作机：$M"
  remote "$R" "$WT" "$ST" "$TASK" "$MODE" "$HEADS" <<'E'
cd "$1" || exit 1
[ -e "$2" ] || [ -e "$3" ] || { echo "没有这个任务的工作树或记录" >&2; exit 1; }
avail() { df -Pk "$HOME" | awk 'NR==2{printf "%.1fG", $4/1048576}'; }
base=$(cat "$3/base-branch" 2>/dev/null || echo main)
git fetch -q origin "$base" </dev/null || echo "警告：fetch 失败，合并状态可能过时"
keep=1
if [ -d "$2" ]; then
  dirty=$(git -C "$2" status --porcelain | wc -l | tr -d ' '); head=$(git -C "$2" rev-parse HEAD)
  # 只有“PR 已合并且 head 一致”或“有自己的提交且已进入基线分支”才算已合并；没有提交的工作树一律保留
  merged=no
  case ",$6" in *",$head,"*) merged=yes;; esac
  if [ "$merged" = yes ]; then :
  elif [ -f "$3/base" ] && [ "$head" != "$(cat "$3/base")" ] && git merge-base --is-ancestor "$head" "origin/$base"; then merged=yes; fi
  real=$(cd "$2" && pwd -P) || real=
  if [ -z "$real" ]; then busy="未知（取不到实际路径）"
  elif command -v lsof >/dev/null 2>&1; then busy=$(lsof -d cwd -Fn 2>/dev/null | grep -cE "^n$real(/|\$)"); else busy="未知（没有 lsof）"; fi
  echo "工作树 $2：$(du -sh "$2" | cut -f1)，未提交改动 $dirty 项，已合并：${merged}，在其中运行的进程：${busy}"
  git -C "$2" status --porcelain --ignored | grep '^!!' | head -10 | sed 's/^!! /  会一并删除的忽略文件：/'
  if [ "$dirty" = 0 ] && [ "$merged" = yes ] && [ "$busy" = 0 ]; then keep=0; else echo "  → 保留：有未提交改动、未确认合并或仍有进程在用"; fi
else echo "工作树已不存在：$2"; fi
if [ -d "$3" ]; then
  [ -d "$3/scratch" ] && echo "临时副本 $3/scratch：$(du -sh "$3/scratch" | cut -f1)（du 计，克隆副本实际占用更小）"
  find "$3" -mindepth 1 -maxdepth 1 -type d ! -name scratch -exec du -sk {} + | awk '$1>102400{printf "  不在 scratch 下、不会删的大目录：%s %.1fG\n", $2, $1/1048576}'
fi
echo "可用空间：$(avail)"
[ "$5" = yes ] || { echo "以上是预览，没有删除任何东西。"; exit 0; }
rc=0
if [ "$keep" = 0 ]; then
  if git worktree remove "$2" </dev/null; then echo "已移除工作树，分支保留"; else echo "工作树移除失败，已保留"; rc=1; fi
fi
if [ -d "$3/scratch" ]; then
  if [ -d "$2" ]; then echo "工作树保留，scratch 也保留"
  elif rm -rf -- "$3/scratch"; then echo "已删除 scratch"; else echo "scratch 删除失败"; rc=1; fi
fi
echo "清理后可用空间：$(avail)"
exit $rc
E
  ;;
*) die "未知命令：$CMD";;
esac
