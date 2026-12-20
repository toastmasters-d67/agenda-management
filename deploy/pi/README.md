# 樹莓派部署

Raspberry Pi 5（8 GB，Debian 12 arm64）。透過 WireGuard VPN 管理（`10.66.66.1`），
對外只走 Cloudflare Tunnel，主機不開任何 port。

```
訪客 ──https──▶ Cloudflare ◀──tunnel── cloudflared ──▶ proxy(nginx) ─┬─▶ web  (Next.js :3000)
                                                                    └─▶ api  (FastAPI :8001) ──▶ db (Postgres)
```

| 檔案 | 放到樹莓派的位置 |
|---|---|
| `docker-compose.yml`、`nginx.conf`、`update.sh`、`backup.sh` | `/srv/club-management/` |
| `env.example` | 複製成 `/srv/club-management/.env` 填值 |
| `systemd/*.service`、`systemd/*.timer` | `/etc/systemd/system/` |

## 更新方式

不用 SSH 部署：CI 在 main 通過後把 api／web 映像（amd64 + arm64）推到 GHCR 的 `latest`，
樹莓派的 `club-management-update.timer` 每 5 分鐘跑 `update.sh`：

1. `docker compose pull`；`latest` 沒變就結束
2. 有新版：`backup.sh pre-deploy` → `alembic upgrade head` → `docker compose up -d`
3. 120 秒內 `/login` 與 `/.well-known/oauth-protected-resource` 沒回應 → 換回上一版映像，
   並記下這版，之後不再重試同一版（修好推新版，或手動 `./update.sh --force`）

失敗時只換回映像，**migration 不會自動退回**；需要時用 `/mnt/hdd/backups/club-management/` 裡的 pre-deploy dump 還原（見 `backup.sh`）。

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
chmod 755 update.sh backup.sh
cp env.example .env && chmod 600 .env    # 填值

# 4. GHCR 登入（映像是 private；用只有 read:packages 的權杖）
docker login ghcr.io -u <GitHub 帳號>    # 密碼貼權杖

# 5. 第一次部署（先不開 tunnel，只在本機測）
./update.sh --force
curl -I http://127.0.0.1:8080/login

# 6. 排程
sudo cp systemd/club-management-*.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now club-management-update.timer club-management-backup.timer
systemctl list-timers 'club-management-*'
```

## Cloudflare Tunnel

1. Cloudflare 後台 → Zero Trust → Networks → Tunnels → 建立 tunnel（cloudflared 類型），複製 token
2. Public Hostname：`clubtools.toastmasters.org.tw` → Service `HTTP`，URL `proxy:80`
3. `.env` 填 `CLOUDFLARE_TUNNEL_TOKEN`，打開 `COMPOSE_PROFILES=tunnel`
4. `./update.sh --force`；`docker compose logs cloudflared` 看到 `Registered tunnel connection` 即連上

DNS 切換（舊 VM → tunnel）等本機測試都正常後再做。

## 常用指令

```bash
cd /srv/club-management
docker compose ps
docker compose logs -f --tail 100 api web
journalctl -u club-management-update -n 100     # 自動更新紀錄
cat .deploy-history                              # 換版紀錄
ls -lh /mnt/hdd/backups/club-management/
```
