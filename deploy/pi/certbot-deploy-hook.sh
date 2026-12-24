#!/usr/bin/env bash
# certbot 拿到（或續期）clubtools 的憑證後執行：複製到 compose 掛給 nginx 的 ./certs，
# 再讓 proxy 重新載入。由 root 執行（certbot 的 renewal hook）。
#
# 第一次申請（見 README「HTTPS 憑證」）：
#   sudo certbot certonly --webroot -w /srv/club-management/certbot-www \
#     -d clubtools.toastmasters.org.tw --deploy-hook /srv/club-management/certbot-deploy-hook.sh
# 之後 certbot.timer 自動續期，續期成功就會再跑這支。
set -euo pipefail
DOMAIN=clubtools.toastmasters.org.tw
SRC=/etc/letsencrypt/live/$DOMAIN
DST=/srv/club-management/certs

install -d -m 700 -o root -g root "$DST"
install -m 644 -o root -g root "$SRC/fullchain.pem" "$DST/fullchain.pem"
install -m 600 -o root -g root "$SRC/privkey.pem"   "$DST/privkey.pem"

cd /srv/club-management
docker compose exec -T proxy nginx -t </dev/null
docker compose exec -T proxy nginx -s reload </dev/null
echo "$(TZ=Asia/Taipei date -Is) certificate deployed for $DOMAIN"
