# 樹莓派部署

Raspberry Pi 5（8 GB，Debian 12 arm64），由 Quee 提供。透過 WireGuard VPN 管理（`10.66.66.1`）。
對外：Cloudflare（DNS 由 Scott 管理）把 `clubtools` 以 A 紀錄、橘色雲朵代理到固定 IP
`220.135.38.52`，路由器把 80／443 轉到樹莓派。

```
訪客 ──https──▶ Cloudflare ──https──▶ 220.135.38.52:443 ─▶ proxy(nginx) ─┬─▶ web  (Next.js :3000)
     （http 會被 proxy 的 :80 轉到 https）                                 └─▶ api  (FastAPI :8001) ──▶ db (Postgres)
```

| 檔案 | 放到樹莓派的位置 |
|---|---|
| `docker-compose.yml`、`nginx.conf`、`nginx-app.conf`、`update.sh`、`ci-deploy.sh`、`backup.sh`、`certbot-deploy-hook.sh` | `/srv/club-management/` |
| `env.example` | 複製成 `/srv/club-management/.env` 填值 |
| `systemd/*.service`、`systemd/*.timer` | `/etc/systemd/system/` |

## 更新方式

每次更新都由 GitHub 發動：CI 在 main 通過後把 api／web 映像（amd64 + arm64）推到 GHCR 的
`latest`，`deploy` job 再連 WireGuard VPN、SSH 進樹莓派執行 `update.sh`，等它跑完才算成功。
樹莓派自己不會定時檢查新版。

1. `docker compose pull`；和正在跑的同一版就結束
2. 有新版：`backup.sh pre-deploy` → `alembic upgrade head` → `docker compose up -d`
3. 120 秒內 `/login` 與 `/.well-known/oauth-protected-resource` 沒回應 → 換回上一版映像，
   GitHub 上的 `deploy` job 顯示失敗（紀錄就在 job 裡）；修好推新版，或重跑 `deploy` job 再試一次

失敗時只換回映像，**migration 不會自動退回**；需要時用 `/mnt/hdd/backups/club-management/` 裡的 pre-deploy dump 還原（見 `backup.sh`）。

這個目錄的檔案（compose、nginx 設定、這些腳本）和 `.env` **不會**跟著映像更新，改了要自己複製到樹莓派。

### GitHub 連進來的設定

- GitHub repo → Settings → Environments → `raspberry-pi`（只允許 `main` 分支），三個 secrets：

  | Secret | 內容 |
  |---|---|
  | `PI_WIREGUARD_CONF` | WireGuard 設定檔全文。workflow 只讓 `10.66.66.1` 走 VPN |
  | `PI_SSH_KEY` | 部署專用的 SSH 私鑰（不是個人的 key） |
  | `PI_SSH_KNOWN_HOSTS` | 樹莓派的主機金鑰：`ssh-keyscan -t ed25519 10.66.66.1` |

- 樹莓派 `~developer/.ssh/authorized_keys` 加一行，這把 key 就只能發動更新和查進度，不能開 shell：

  ```
  restrict,command="/srv/club-management/ci-deploy.sh" ssh-ed25519 AAAA… github-actions-deploy
  ```
- 這樣設時，更新在樹莓派背景執行，中途 VPN 斷線不影響，GitHub 會重新連上查結果。紀錄：`.deploy-runs/<run_id>-<attempt>/log`。
- `command=` 直接設成 `update.sh` 也可以部署（2027-01-02 樹莓派上實際是這樣），`deploy-pi.sh` 兩種都認得。
  差別是更新跟著那條 SSH 連線跑，中途斷線可能停在一半，GitHub 會重連再跑一次。
- VPN 用 GitHub 專用的 peer（`10.66.66.10`，2027-01-02 換上），不和個人電腦共用。

## 第一次安裝

以下用有 sudo 的帳號執行（`developer`，登入 shell 要是一般 bash）。

```bash
# 1. Docker Compose v2（Debian 12 內建的 docker.io 沒有 compose 外掛）
#    建議改用 Docker 官方套件庫：https://docs.docker.com/engine/install/debian/
sudo apt-get install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
echo "deb [arch=arm64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian bookworm stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin
docker compose version

# 2. 資料庫資料放外接硬碟 /mnt/hdd/postgres_data
#    /mnt/hdd 要寫在 /etc/fstab 開機自動掛載；並讓 Docker 等硬碟掛好才啟動，
#    不然 Docker 會在 SD 卡上建空目錄，Postgres 以空資料庫起來。
findmnt /mnt/hdd                       # 確認有掛載
sudo mkdir -p /etc/systemd/system/docker.service.d
printf '[Unit]\nRequiresMountsFor=/mnt/hdd\n' | sudo tee /etc/systemd/system/docker.service.d/hdd.conf
sudo systemctl daemon-reload
sudo install -d -m 700 /mnt/hdd/postgres_data   # 擁有者由 postgres 容器第一次啟動時自己改
sudo install -d -o developer -g developer -m 750 /mnt/hdd/backups/club-management   # backup.sh 寫入

# 3. 部署目錄
sudo install -d -o developer -g developer -m 750 /srv/club-management
cd /srv/club-management
# 從 repo 複製 deploy/pi/ 的檔案過來（scp 或 git clone 後 cp）
chmod 755 update.sh ci-deploy.sh backup.sh certbot-deploy-hook.sh
cp env.example .env && chmod 600 .env    # 填值

# 4. GHCR 登入（映像是 private；用只有 read:packages 的權杖）
docker login ghcr.io -u <GitHub 帳號>    # 密碼貼權杖

# 5. 憑證目錄與臨時憑證（nginx 的 443 要有憑證才能啟動，見下方「HTTPS 憑證」）
sudo install -d -m 700 -o root -g root certs
install -d -m 755 certbot-www
sudo openssl req -x509 -nodes -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -days 3650 \
  -subj "/CN=clubtools.toastmasters.org.tw" -addext "subjectAltName=DNS:clubtools.toastmasters.org.tw" \
  -keyout certs/privkey.pem -out certs/fullchain.pem

# 6. 第一次部署
./update.sh --force
curl -I http://127.0.0.1:8080/login

# 7. 排程
sudo cp systemd/club-management-*.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now club-management-backup.timer
systemctl list-timers 'club-management-*'
```

## HTTPS 憑證

Cloudflare 這個網域的 SSL 模式是 **Full**（2026-12 實測：自簽憑證可以通）：Cloudflare 用 https
連樹莓派的 443，但不驗證憑證。所以 443 目前用的是**自簽憑證（10 年，到 2036-12）**，
放在 `/srv/club-management/certs/`（root、700），由 compose 掛給 proxy。

- http（:80）一律 301 轉到 `https://clubtools.toastmasters.org.tw`；Let's Encrypt 驗證路徑
  `/.well-known/acme-challenge/` 例外。Cloudflare 若改成 Flexible（`X-Forwarded-Proto: https`）
  就直接服務，不會無限轉址。
- 主機的 `127.0.0.1:8080` 對到容器的 8080，不轉址，給 `update.sh` 健康檢查。

**若 Cloudflare 改成 Full (strict)**，自簽憑證會變成 526，要換有效憑證，二選一：

1. **Let's Encrypt**（主機已裝 certbot，`certbot.timer` 會自動續期）：
   ```bash
   sudo certbot certonly --webroot -w /srv/club-management/certbot-www \
     -d clubtools.toastmasters.org.tw --agree-tos --register-unsafely-without-email \
     --deploy-hook /srv/club-management/certbot-deploy-hook.sh
   ```
   2026-12 試過會失敗：Let's Encrypt 從國外驗證時被 Cloudflare 擋（403，請求沒到樹莓派），
   要先請 Scott 讓 `clubtools.toastmasters.org.tw/.well-known/acme-challenge/*` 不受 WAF／國家限制。
2. **Cloudflare Origin Certificate**（Scott 在 SSL/TLS → Origin Server 產生，最長 15 年）：
   把憑證與私鑰放成 `certs/fullchain.pem`、`certs/privkey.pem`，
   `docker compose exec -T proxy nginx -s reload`。

## 常用指令

```bash
cd /srv/club-management
docker compose ps
docker compose logs -f --tail 100 api web
ls -t .deploy-runs | head; cat .deploy-runs/<run>/log   # GitHub 發動的更新紀錄
cat .deploy-history                              # 換版紀錄
ls -lh /mnt/hdd/backups/club-management/
```
