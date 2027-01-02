#!/usr/bin/env bash
# 叫樹莓派更新，等到它跑完，結果就是這個 job 的結果。VPN 要先連好。
#
# 樹莓派 authorized_keys 的 command= 有兩種設法，這裡看第一次的回覆判斷：
#   ci-deploy.sh   更新在背景跑，回 "started <run>"；之後用 status 查進度，斷線不影響更新
#   update.sh      不管送什麼都直接更新，這條連線的輸出和結束碼就是結果
# 連線斷掉（ssh 回 255）就重試；update.sh 有鎖，也會比對正在跑的版本，重跑沒有關係。
#
# 需要：PI_SSH（user@host）、RUN（<run_id>-<attempt>）、SSH_KEY、SSH_KNOWN_HOSTS（檔案路徑）
set -euo pipefail

POLL=${POLL:-10}
TRIES=${TRIES:-180}          # 180 × 10 秒 = 30 分鐘

pi() {
  ssh -i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes \
      -o UserKnownHostsFile="$SSH_KNOWN_HOSTS" -o ConnectTimeout=15 \
      -o ServerAliveInterval=10 -o ServerAliveCountMax=3 "$PI_SSH" "$@"
}

started=""
first=$(mktemp)
trap 'rm -f "$first"' EXIT
for _ in $(seq 1 12); do
  code=0
  pi start "$RUN" 2>&1 | tee "$first" || code=${PIPESTATUS[0]}
  if grep -qxF "started $RUN" "$first"; then started=1; break; fi
  if (( code != 255 )); then
    (( code == 0 )) || echo "::error::樹莓派更新失敗，紀錄在上面"
    exit "$code"
  fi
  sleep "$POLL"
done
[[ -n "$started" ]] || { echo "::error::連不上樹莓派，或更新途中一直斷線"; exit 1; }

shown=0
for _ in $(seq 1 "$TRIES"); do
  if out=$(pi status "$RUN"); then
    total=$(printf '%s\n' "$out" | wc -l)
    if (( total > shown )); then
      printf '%s\n' "$out" | tail -n "+$((shown + 1))"
      shown=$total
    fi
    last=$(printf '%s\n' "$out" | tail -n 1)
    if [[ "$last" =~ ^exit=([0-9]+)$ ]]; then
      (( BASH_REMATCH[1] == 0 )) || echo "::error::樹莓派更新失敗，紀錄在上面"
      exit "${BASH_REMATCH[1]}"
    fi
  fi
  sleep "$POLL"
done
echo "::error::等不到部署結果。更新可能還在跑，請到樹莓派看 .deploy-runs/$RUN/log"
exit 1
