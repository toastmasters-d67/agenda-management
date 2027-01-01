#!/usr/bin/env bash
# 叫樹莓派更新，等到它跑完，結果就是這個 job 的結果。VPN 要先連好。
#
# 更新在樹莓派的背景跑（deploy/pi/ci-deploy.sh），這裡只發動和查進度，
# 所以中間連線斷掉就重試；VPN 帳號同時被別的電腦使用時，偶爾會斷。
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
for _ in $(seq 1 12); do
  if pi start "$RUN"; then started=1; break; fi
  sleep "$POLL"
done
[[ -n "$started" ]] || { echo "::error::連不上樹莓派，沒有部署"; exit 1; }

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
