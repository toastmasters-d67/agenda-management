#!/usr/bin/env bash
#
# 樹莓派更新：main 每次建好映像後，由 GitHub Actions 經 VPN 連進來執行（ci-deploy.sh）。
#
#   1. 拉 GHCR 上的 latest（CI 在 main 每次通過後更新，api 與 web 一起換）
#   2. 和正在跑的容器同一版就結束
#   3. 有新版：備份資料庫 → alembic upgrade head → 換上新容器 → 健康檢查
#   4. 健康檢查失敗：換回上一版映像，以失敗結束（GitHub 那邊會看到；重跑 deploy job 就會再試一次）
#
# 手動執行：
#   ./update.sh            照上面流程
#   ./update.sh --force    就算沒有新版也重跑一次（例如改了 .env 或 docker-compose.yml）
#
# 注意：失敗時只能換回映像，已經跑過的 migration 不會自動退回。
#       需要退回 schema 時，用 /mnt/hdd/backups/club-management/ 裡這次的 pre-deploy dump 還原。
set -euo pipefail

cd /srv/club-management

# 同一時間只跑一個；後到的等前一個跑完，再看還有沒有新版
exec 9>.update.lock
flock -w 1200 9 || { echo "等了 20 分鐘，另一個更新還沒跑完" >&2; exit 1; }

REGISTRY=ghcr.io/toastmasters-d67
IMAGES=("$REGISTRY/agenda-management-api" "$REGISTRY/agenda-management-web")
FORCE=${1:-}

log() { printf '%s %s\n' "$(TZ=Asia/Taipei date '+%F %T')" "$*"; }
image_id() { docker image inspect --format '{{.Id}}' "$1:latest"; }
# 正在跑的容器用的映像；沒在跑就是空字串。不看 latest 標籤：上次若在備份或 migration
# 就失敗，標籤已經是新版，容器還是舊的。
running_id() {
  local c
  c=$(docker compose ps -q "$1" 2>/dev/null | head -n 1)
  [[ -n "$c" ]] && docker inspect --format '{{.Image}}' "$c" || true
}

BEFORE=("$(running_id api)" "$(running_id web)")
docker compose pull --quiet api web
AFTER=("$(image_id "${IMAGES[0]}")" "$(image_id "${IMAGES[1]}")")

if [[ "${AFTER[*]}" == "${BEFORE[*]}" && "$FORCE" != "--force" ]]; then
  log "已經是最新版，不用更新"
  exit 0
fi

log "有新版映像，開始更新"

# 保留目前這版，失敗時換回
for idx in "${!IMAGES[@]}"; do
  [[ -z "${BEFORE[$idx]}" ]] || docker tag "${BEFORE[$idx]}" "${IMAGES[$idx]}:previous"
done

# 先只起資料庫，備份後再 migration（第一次部署資料庫是空的，備份也照做）
docker compose up -d --wait db
./backup.sh pre-deploy

log "alembic upgrade head"
docker compose run --rm --no-deps api alembic upgrade head

docker compose up -d --remove-orphans

log "等待服務就緒"
for _ in $(seq 1 40); do
  if curl -fsS -o /dev/null http://127.0.0.1:8080/login \
     && curl -fsS -o /dev/null http://127.0.0.1:8080/.well-known/oauth-protected-resource; then
    printf '%s\t%s\n' "$(TZ=Asia/Taipei date -Is)" "${AFTER[*]}" >> .deploy-history
    log "更新完成"
    docker image prune -f --filter "until=168h" >/dev/null || true
    exit 0
  fi
  sleep 3
done

log "120 秒內沒有就緒，換回上一版" >&2
docker compose logs --tail 80 api web >&2 || true
for idx in "${!IMAGES[@]}"; do
  if docker image inspect "${IMAGES[$idx]}:previous" >/dev/null 2>&1; then
    docker tag "${IMAGES[$idx]}:previous" "${IMAGES[$idx]}:latest"
  fi
done
docker compose up -d api web || true
exit 1
