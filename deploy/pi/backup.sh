#!/usr/bin/env bash
# compose 的 db 做 pg_dump，放在外接硬碟 /mnt/hdd/backups/club-management/，保留 14 天。
#   每天 03:30（台北）由 club-management-backup.timer 執行：./backup.sh
#   update.sh 在 migration 前執行：./backup.sh pre-deploy
#
# 備份跟資料庫在同一顆外接硬碟上，只防操作失誤，不防硬碟壞掉；
# 重要的話請定期把備份複製到別台機器。
#
# 還原（會覆蓋現有資料）：
#   docker compose exec -T db sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists' < /mnt/hdd/backups/club-management/<檔名>.dump
set -euo pipefail
cd /srv/club-management
BACKUP_DIR=${BACKUP_DIR:-/mnt/hdd/backups/club-management}
LABEL=${1:-nightly}
mkdir -p "$BACKUP_DIR"
STAMP=$(TZ=Asia/Taipei date +%Y%m%d-%H%M%S)
OUT="$BACKUP_DIR/agenda-$LABEL-$STAMP.dump"
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$OUT.tmp"
mv "$OUT.tmp" "$OUT"
find "$BACKUP_DIR" -name 'agenda-*.dump' -mtime +14 -delete
echo "$(TZ=Asia/Taipei date -Is) backup ok: $(basename "$OUT")"
