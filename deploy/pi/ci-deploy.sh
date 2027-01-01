#!/usr/bin/env bash
#
# GitHub Actions 連進來部署時，唯一能執行的程式（~/.ssh/authorized_keys 的 command=）。
# 部署用的 SSH key 不能開 shell、不能跑其他指令，只認得：
#
#   start  <run>   在背景跑 update.sh；同一個 <run> 重複呼叫不會跑第二次
#   status <run>   印出到目前為止的紀錄；跑完的話最後一行是 exit=<結束碼>
#
# <run> 是 GitHub 的 <run_id>-<attempt>。更新在背景跑，VPN 或 SSH 中途斷線也不會
# 停在一半，GitHub 重新連上再問 status 就好。紀錄在 .deploy-runs/<run>/log，留最近 30 次。
set -euo pipefail

cd "${CLUB_DIR:-/srv/club-management}"

read -r action run extra <<< "${SSH_ORIGINAL_COMMAND:-}" || true
if [[ -n "${extra:-}" || ! "${run:-}" =~ ^[0-9]{1,20}-[0-9]{1,5}$ ]]; then
  echo "用法：start|status <run_id>-<attempt>" >&2
  exit 64
fi
dir=.deploy-runs/$run

case "$action" in
  start)
    mkdir -p .deploy-runs
    if mkdir "$dir" 2>/dev/null; then
      # shellcheck disable=SC2016
      setsid bash -c './update.sh >"$1/log" 2>&1; echo $? >"$1/exit.tmp"; mv "$1/exit.tmp" "$1/exit"' \
        _ "$dir" </dev/null >/dev/null 2>&1 &
      # 名稱只會是上面檢查過的數字格式
      ls -1t .deploy-runs | tail -n +31 | while read -r old; do rm -rf ".deploy-runs/$old"; done
    fi
    echo "started $run"
    ;;
  status)
    [[ -d "$dir" ]] || { echo "沒有這次部署：$run" >&2; exit 66; }
    # 先看有沒有跑完再印紀錄，才不會漏掉最後幾行
    code=$(cat "$dir/exit" 2>/dev/null || true)
    cat "$dir/log" 2>/dev/null || true
    [[ -z "$code" ]] || echo "exit=$code"
    ;;
  *)
    echo "不支援的指令" >&2
    exit 64
    ;;
esac
