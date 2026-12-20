#!/usr/bin/env bash
#
# 樹莓派自動更新：由 club-management-update.timer 每 5 分鐘執行一次。
#
#   1. 拉 GHCR 上的 latest（CI 在 main 每次通過後更新，api 與 web 一起換）
#   2. 沒有新版就結束
#   3. 有新版：備份資料庫 → alembic upgrade head → 換上新容器 → 健康檢查
#   4. 健康檢查失敗：換回上一版映像，並記下這組壞掉的映像，之後不再重試同一版
#
# 手動執行：
#   ./update.sh            照上面流程
#   ./update.sh --force    就算沒有新版也重跑一次（例如改了 .env 或 docker-compose.yml）
#
# 注意：失敗時只能換回映像，已經跑過的 migration 不會自動退回。
#       需要退回 schema 時，用 /mnt/hdd/backups/club-management/ 裡這次的 pre-deploy dump 還原。
set -euo pipefail

cd /srv/club-management

# 同一時間只跑一個（timer 與手動執行不會撞在一起）
exec 9>.update.lock
flock -n 9 || { echo "另一個更新正在執行，略過"; exit 0; }

REGISTRY=ghcr.io/toastmasters-d67
IMAGES=("$REGISTRY/agenda-management-api" "$REGISTRY/agenda-management-web")
FORCE=${1:-}

log() { printf '%s %s\n' "$(TZ=Asia/Taipei date '+%F %T')" "$*"; }
image_id() { docker image inspect --format '{{.Id}}' "$1:latest" 2>/dev/null || true; }
ids_now() { local i out=""; for i in "${IMAGES[@]}"; do out+="$(image_id "$i") "; done; printf '%s' "${out% }"; }

BEFORE=$(ids_now)
docker compose pull --quiet api web
AFTER=$(ids_now)

if [[ "$AFTER" == "$BEFORE" && "$FORCE" != "--force" ]]; then
  # 沒有新版。容器意外停掉時 restart: unless-stopped 會自己拉起來，這裡不用管。
  exit 0
fi

if [[ "$FORCE" != "--force" && -f .update-failed && "$(cat .update-failed)" == "$AFTER" ]]; then
  log "latest 還是上次失敗的那一版，略過（修好後推新版，或手動 ./update.sh --force）"
  # 把 latest 標回目前在跑的版本，下次 pull 才比得出差異
  read -r -a before_ids <<< "$BEFORE"
  for idx in "${!IMAGES[@]}"; do
    [[ -n "${before_ids[$idx]:-}" ]] && docker tag "${before_ids[$idx]}" "${IMAGES[$idx]}:latest"
  done
  exit 0
fi

log "有新版映像，開始更新"

# 保留目前這版，失敗時換回
read -r -a before_ids <<< "$BEFORE"
for idx in "${!IMAGES[@]}"; do
  [[ -n "${before_ids[$idx]:-}" ]] && docker tag "${before_ids[$idx]}" "${IMAGES[$idx]}:previous"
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
    rm -f .update-failed
    printf '%s\t%s\n' "$(TZ=Asia/Taipei date -Is)" "$AFTER" >> .deploy-history
    log "更新完成"
    docker image prune -f --filter "until=168h" >/dev/null || true
    exit 0
  fi
  sleep 3
done

log "120 秒內沒有就緒，換回上一版" >&2
docker compose logs --tail 80 api web >&2 || true
printf '%s' "$AFTER" > .update-failed
for idx in "${!IMAGES[@]}"; do
  if docker image inspect "${IMAGES[$idx]}:previous" >/dev/null 2>&1; then
    docker tag "${IMAGES[$idx]}:previous" "${IMAGES[$idx]}:latest"
  fi
done
docker compose up -d api web || true
exit 1
