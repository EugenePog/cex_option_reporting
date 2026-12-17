# Server Setup — fresh Linux server, access by IP (no domain)

Production install of `cex_option_reporting` on a clean server, reached at **https://SERVER_IP**
with a self-signed certificate. 

**Assumptions**

- Ubuntu **24.04 LTS**, because it ships Python 3.12, which the project requires.
- You log in as a normal user with `sudo`. The app runs as that user.
- The repo will be cloned at `~/cex_option_reporting` on step 2.

**What runs where**

| Piece | How | Listens on |
|---|---|---|
| Postgres 16 | docker compose (`cex_pg`) | `127.0.0.1:5432` only |
| collector-snapshot, collector-history, pipeline, web, worker | pm2 (`ecosystem.config.js`) | web: `:8000`, blocked from outside by ufw |
| nginx (HTTPS, self-signed) | systemd | `:80` → redirect, `:443` → `127.0.0.1:8000` |

---

## 1. System packages and firewall

```bash
sudo apt update && sudo apt -y upgrade
sudo apt install -y python3.12 python3.12-venv python3-pip build-essential git make curl tmux ufw openssl

# Docker (Postgres 16 runs in a container; scripts/debug_*.sh expect it to be called cex_pg)
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER
# log out and back in (or reconnect SSH) so the docker group applies, then check:
docker ps

# Node + pm2
sudo apt install -y nodejs npm
sudo npm install -g pm2

# Firewall: SSH only for now (web ports are opened in step 8)
sudo ufw allow OpenSSH
sudo ufw enable
```

## 2. Python environment

```bash
git clone https://github.com/EugenePog/cex_option_reporting.git
cd ~/cex_option_reporting
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e .                 # runtime deps only (use `make install` to add pytest/ruff/mypy)
```

## 3. `.env`

```bash
cp .env.example .env
chmod 600 .env
```

### 3a. Database password (do this BEFORE step 4)

Generate a random password and write it into **both** `POSTGRES_PASSWORD` and `DATABASE_URL`.
It is hex, so it needs no escaping inside the URL.

```bash
cd ~/cex_option_reporting
PW=$(python3 -c "import secrets; print(secrets.token_hex(24))")
sed -i "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$PW|" .env
sed -i "s|^DATABASE_URL=.*|DATABASE_URL=postgresql+psycopg://cex:$PW@localhost:5432/cex_option_reporting|" .env
grep -E '^(POSTGRES_PASSWORD|DATABASE_URL)=' .env     # both lines must contain the same password
```

To do it by hand instead, run `python3 -c "import secrets; print(secrets.token_hex(24))"`
and paste the output into both lines:

```ini
POSTGRES_PASSWORD=3f9a1c7e...b3d
DATABASE_URL=postgresql+psycopg://cex:3f9a1c7e...b3d@localhost:5432/cex_option_reporting
```

> ⚠️ Postgres takes the password only when it **creates its data volume** (the first
> `docker compose up`). Changing `.env` afterwards has no effect, and the app then fails with
> `password authentication failed`. On a fresh server with no data yet, reset it with:
> `docker compose down -v && docker compose up -d db` (`-v` deletes the database volume).

### 3b. Bind Postgres to localhost

```bash
sed -i "s|^POSTGRES_PORT=.*|POSTGRES_PORT=127.0.0.1:5432|" .env
```

docker-compose publishes `"${POSTGRES_PORT}:5432"`, so this becomes `127.0.0.1:5432:5432`. **Docker writes
its own iptables rules, so ufw does NOT block published container ports.** With the default
`5432`, the database would be reachable from the internet. The app itself only reads `DATABASE_URL`,
so this value affects nothing else.

### 3c. Secrets and the rest

```bash
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"   # → CREDENTIALS_FERNET_KEY
python3 -c "import secrets; print(secrets.token_urlsafe(48))"                               # → APP_SECRET_KEY
```

Edit `.env` (`nano .env`):

```ini
APP_ENV=prod
CREDENTIALS_FERNET_KEY=<from above>
APP_SECRET_KEY=<from above>
PIPELINE_INTERVAL_SECONDS=30          # or keep 300

# one block per account label used in seed/prod/cex_account.csv
OKX_K_API_KEY=...
OKX_K_API_SECRET=...
OKX_K_PASSPHRASE=...
OKX_K_FLAG=0
# OKX_M_HEDGE_API_KEY=... etc.

TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
```

If you move an existing database here (step 6b), reuse the **same** `CREDENTIALS_FERNET_KEY`
as the old install.

### 3d. OKX IP whitelist

If your OKX API keys are bound to IP addresses, add the server's IP to **every** key.
Otherwise every call is rejected:

```bash
curl -4 -s ifconfig.me; echo
```

## 4. Postgres

```bash
cd ~/cex_option_reporting
docker compose up -d db          # only db. Don't start adminer: it would be public on :8080
docker compose ps                # cex_pg → (healthy)
```

`restart: unless-stopped` plus Docker's systemd unit bring the database back after a reboot.

## 5. Schema, seed, login

`seed/prod/` holds only a README, so `APP_ENV=prod` would load just the common rows:
**no users and no accounts**. Create the five CSVs first, using `seed/dev/` as a template
(format: `seed/README.md`):

```bash
cp seed/dev/{user,cex_account,subaccount,strategy,strategy_rule}.csv seed/prod/
nano seed/prod/*.csv
```

- `user.csv`: real e-mails and roles (`admin` / `client`).
- `cex_account.csv`: `label` must match the `<LABEL>_API_KEY` blocks in `.env`.

These files hold real e-mail addresses. Don't commit them if the GitHub repo is public.

```bash
source .venv/bin/activate
make migrate                                     # alembic upgrade head
make seed                                        # seed/common + seed/prod (APP_ENV from .env)
python -m app.cli set-password you@example.com   # repeat for every user who logs in
```

## 6. First data load

### 6a. New install: collect from OKX

```bash
python -m app.cli snapshot       # quick check: keys, passphrase and IP whitelist work
tmux new -s backfill             # backfill takes minutes (index candles); tmux survives an SSH drop
make backfill                    # full history depth + BTC-USD 1m candles from the earliest position
make pipeline                    # bronze → silver → gold
make alerts-test                 # one Telegram test message
# leave tmux: Ctrl-b d · back in: tmux attach -t backfill
```

### 6b. Alternative: move an existing database (keeps history older than OKX's ~3 months)

```bash
# on the old machine
docker exec cex_pg pg_dump -U cex -Fc cex_option_reporting > cex.dump
scp cex.dump user@SERVER_IP:~

# on the server, after step 4, INSTEAD of step 5 (migrate/seed) and 6a
docker exec -i cex_pg pg_restore -U cex -d cex_option_reporting --no-owner < ~/cex.dump
source .venv/bin/activate
make migrate && make pipeline
```

User passwords come along in the dump. Account API keys come from `.env`, so copy those blocks over too.

## 7. Run under pm2 (survives reboots)

```bash
cd ~/cex_option_reporting
CEX_PYTHON=$PWD/.venv/bin/python pm2 start ecosystem.config.js
pm2 ls                           # collector-snapshot, collector-history, pipeline, web, worker → online
pm2 save
pm2 startup systemd              # prints a `sudo env PATH=... pm2 startup ...` command: run it
pm2 install pm2-logrotate        # stops logs from filling the disk
```

## 8. nginx + HTTPS with a self-signed certificate (access by IP)

Let's Encrypt doesn't issue normal certificates for a bare IP, so nginx serves a self-signed one.
The traffic is encrypted. The browser warns once ("not secure"/"not private"); accept it.

```bash
sudo apt install -y nginx
IP=$(curl -4 -s ifconfig.me); echo "$IP"

# certificate for the server IP, valid ~2 years
sudo openssl req -x509 -nodes -newkey rsa:2048 -days 825 \
  -keyout /etc/ssl/private/cex.key -out /etc/ssl/certs/cex.crt \
  -subj "/CN=$IP" -addext "subjectAltName=IP:$IP"

sudo tee /etc/nginx/sites-available/cex >/dev/null <<'EOF'
server {
    listen 80 default_server;
    server_name _;
    return 301 https://$host$request_uri;
}
server {
    listen 443 ssl default_server;
    server_name _;
    ssl_certificate     /etc/ssl/certs/cex.crt;
    ssl_certificate_key /etc/ssl/private/cex.key;
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
EOF
sudo ln -sf /etc/nginx/sites-available/cex /etc/nginx/sites-enabled/cex
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx

sudo ufw allow 'Nginx Full'      # ports 80 + 443
sudo ufw status                  # OpenSSH + Nginx Full; 8000 and 5432 are NOT listed
```

Open **https://SERVER_IP**, accept the warning, and log in.

**Optional, recommended:** if you always connect from the same IP (home or office), only allow that address:

```bash
sudo ufw delete allow 'Nginx Full'
sudo ufw allow from <your-home-ip> to any port 80,443 proto tcp
```

Don't open port 8000 with `ufw allow 8000`. That skips nginx, so there's no HTTPS.

**Optional hardening:** now that the site is HTTPS only, the session cookie can be restricted to HTTPS
in `app/web/main.py`: `SessionMiddleware(..., https_only=True)`.

## 9. Check

```bash
pm2 ls
pm2 logs --lines 50
docker exec -it cex_pg psql -U cex -d cex_option_reporting \
  -c "select mode,status,row_count,started_at from bronze.ingest_run order by started_at desc limit 5;"
curl -kI https://127.0.0.1       # nginx → app: expect HTTP 200 or a redirect to the login page
```

## 10. Daily backups

OKX keeps only ~3 months of fills, and older history can't be collected again. Back up the database:

```bash
mkdir -p ~/backups
crontab -e
```

Add:

```cron
15 3 * * * docker exec cex_pg pg_dump -U cex -Fc cex_option_reporting > $HOME/backups/cex_$(date +\%F).dump && find $HOME/backups -name 'cex_*.dump' -mtime +14 -delete
```

Copy the dumps off the server now and then (e.g. `scp user@SERVER_IP:~/backups/*.dump .`).

Or pull a fresh dump from your laptop with `scripts/backup_prod.sh <ssh_user> <server_ip>`: it streams
`pg_dump -Fc` from the `cex_pg` container over SSH into `~/backups/cex_option_reporting/` (nothing is
written on the server) and keeps the newest 30 dumps. Optional: `SSH_PORT`, `KEEP`, `CEX_BACKUP_DIR`. The
script's header shows how to restore a dump into a separate database.

## 11. Deploying updates

```bash
cd ~/cex_option_reporting && source .venv/bin/activate
pm2 stop all
git pull
pip install -e .                 # new dependencies, if any
make migrate
make pipeline
pm2 restart all
```

## 12. Cap the log size
cat > /etc/docker/daemon.json <<'EOF'
{ "log-driver": "json-file", "log-opts": { "max-size": "20m", "max-file": "3" } }
EOF
systemctl restart docker
cd ~/cex_option_reporting && docker compose up -d --force-recreate db
pm2 restart all
docker inspect --format '{{.HostConfig.LogConfig}}' cex_pg    # should show max-size:20m

run journalctl --vacuum-size=200M to get back space from the system journal.


## 13. Cap the journal
sed -i 's/^#\?SystemMaxUse=.*/SystemMaxUse=300M/' /etc/systemd/journald.conf
grep SystemMaxUse /etc/systemd/journald.conf      # SystemMaxUse=300M
systemctl restart systemd-journald
journalctl --vacuum-size=300M


## 14. Set pm2 log rotation
pm2 install pm2-logrotate
pm2 set pm2-logrotate:max_size 20M
pm2 set pm2-logrotate:retain 5
pm2 set pm2-logrotate:compress true
pm2 flush                                          # clear log

## 15. fail2ban bans an IP after a few failed tries. The SSH protection is on by default on Ubuntu
apt install -y fail2ban
systemctl enable --now fail2ban
fail2ban-client status sshd            # after a while: "Currently banned: N"

## 16. Set up SSH key
# Generate a key on laptop
ls ~/.ssh/id_ed25519.pub              # do you already have a key?
ssh-keygen -t ed25519                 # only if not: press Enter for the default path;
cat ~/.ssh/id_ed25519.pub             # UBLIC KEY VALUE
# Copy to the server
mkdir -p /root/.ssh && chmod 700 /root/.ssh
echo 'PUBLIC KEY VALUE' >> /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys
# Check
ssh root@SERVER_IP                    # should log in without the server password

## 17. nginx: keep less loggs
# install + daily timer
apt install -y logrotate
systemctl enable --now logrotate.timer
systemctl list-timers | grep logrotate        # next run: daily
# nginx: keep 7 days, max 100 MB per file
sed -i 's/rotate [0-9]\+/rotate 7/' /etc/logrotate.d/nginx
grep -q maxsize /etc/logrotate.d/nginx || sed -i 's/^\(\s*\)daily/\1daily\n\1maxsize 100M/' /etc/logrotate.d/nginx
cat /etc/logrotate.d/nginx                    # check: daily, maxsize 100M, rotate 7
# dry run over all configs: no output = OK
logrotate -d /etc/logrotate.conf 2>&1 | grep -i error
# One-time cleanup, only on a server where the logs already grew:
ls -lhS /var/log/nginx | head
truncate -s 0 /var/log/nginx/access.log       # safe: nginx keeps writing to the same file
truncate -s 0 /var/log/btmp
rm -f /var/log/nginx/*.gz                     # optional: drop the old archives now

## Troubleshooting

| Symptom | Fix |
|---|---|
| `password authentication failed for user "cex"` | Password in `.env` ≠ the one the volume was created with (see 3a). New server: `docker compose down -v && docker compose up -d db`, then step 5 again. Existing data: change it inside Postgres with `docker exec -it cex_pg psql -U cex -c "ALTER USER cex PASSWORD '<new>';"`, then update both `.env` lines |
| `pm2 ls` shows `errored` after a reboot | pm2 started before Postgres was ready: `pm2 restart all` |
| OKX errors / 401 / IP not allowed | Step 3d (IP whitelist), passphrase, `<LABEL>_FLAG` (0 = live) |
| `No user with email ...` on `set-password` | User missing from `seed/prod/user.csv` → add, `make seed` |
| Browser can't connect | `sudo ufw status` (Nginx Full allowed?), `sudo nginx -t`, `pm2 logs web`; check the cloud provider's firewall / security group allows 80 + 443 |
| Server IP changed | Regenerate the certificate (step 8, `openssl` line), `sudo systemctl reload nginx`, update the OKX IP whitelist |
| Manual `make pipeline` hangs | The pm2 `pipeline` loop holds the lock: `pm2 stop pipeline && make pipeline; pm2 start pipeline` |
