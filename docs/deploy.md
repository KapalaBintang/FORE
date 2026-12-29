# Public Single-VPS Deployment Guide (Ubuntu)

This guide deploys **Upgrade Risk Analyst (FORE)** publicly on a single Ubuntu 24.04/22.04 LTS VPS using `docker-compose.prod.yml` and `Caddyfile`:

- **Caddy** terminates automatic HTTPS (Let's Encrypt) on ports `80` and `443` — the **only** ports published to the host.
- **FastAPI (`app`)** runs as non-root `appuser` with a read-only root filesystem, `SELF_HOST=false`, `API_REQUIRE_HTTPS=true`, trusted-proxy IP extraction, bounded body size (`256 KiB`), and bounded anonymous GitHub signals (`15` requests/job by default).
- **PostgreSQL (`db`)** stays strictly on the internal Docker bridge network with **no** published host port.
- **Zero server LLM keys:** the server does **not** use `OPENROUTER_API_KEY` or `GITHUB_TOKEN`. Users browse the precomputed gallery, run bounded signals-only checks, or bring their own ephemeral BYOK keys in request headers.

---

## 1. Harden SSH (Keys Only, No Password or Root Login)

Run as `root` on a fresh Ubuntu VPS to create a non-root operator account (replace `deploy` and your public key):

```bash
adduser --disabled-password --gecos "" deploy
usermod -aG sudo deploy
install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
# Paste your local ~/.ssh/id_ed25519.pub into authorized_keys:
echo "ssh-ed25519 AAAA... you@workstation" > /home/deploy/.ssh/authorized_keys
chown deploy:deploy /home/deploy/.ssh/authorized_keys
chmod 600 /home/deploy/.ssh/authorized_keys
```

Disable password authentication and root login via a drop-in config:

```bash
cat <<'EOF' > /etc/ssh/sshd_config.d/99-hardening.conf
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
X11Forwarding no
EOF

sshd -t
systemctl reload ssh
```

**Before closing your current root session**, open a second terminal and verify `ssh deploy@<VPS_IP>` and `sudo -v` succeed.

---

## 2. Configure Firewall (`ufw`) — and Note Docker's `iptables` Bypass

```bash
sudo apt-get update
sudo apt-get install -y ufw
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
sudo ufw status verbose
```

> **Critical Docker + `ufw` warning:** By default, Docker inserts `DOCKER-USER` / `PREROUTING` rules into `iptables`/`nftables` that **bypass `ufw`** for any container port published with `ports: ["5432:5432"]` or `ports: ["8000:8000"]`. Never rely on `ufw` alone to hide a published Docker port!
>
> In `docker-compose.prod.yml`, **`db` and `app` declare no `ports:` at all**, so they are unreachable from outside the host even with Docker's iptables rules. Only `caddy` publishes `80` and `443`. Always verify after startup with `sudo ss -tulpn`.

---

## 3. Install Docker Engine & Compose Plugin

Follow Docker's official Ubuntu apt repository (run as `deploy` with `sudo`):

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl gnupg
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg

echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu \
  $(. /etc/os-release && echo "${VERSION_CODENAME}") stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker "$USER"
newgrp docker
docker --version
docker compose version
```

---

## 4. Point DNS to the VPS

At your DNS provider, create an `A` record (and optional `AAAA` record if your VPS has IPv6):

- **Host:** `fore.example.com` (match `APP_DOMAIN`)
- **Type:** `A`
- **Value:** `<VPS_PUBLIC_IPV4>`

Confirm DNS has propagated before starting Caddy so Let's Encrypt HTTP-01/TLS-ALPN-01 succeeds on the first try:

```bash
dig +short A fore.example.com
```

---

## 5. Clone Repository & Create `.env.prod`

```bash
sudo install -d -m 755 -o "$USER" -g "$USER" /opt/fore
git clone https://github.com/KapalaBintang/FORE.git /opt/fore
cd /opt/fore
git checkout v0.13.0   # or the release tag/commit you are deploying

cp .env.prod.example .env.prod
chmod 600 .env.prod
```

Generate a random Postgres password and edit `.env.prod`:

```bash
openssl rand -hex 24
nano .env.prod
```

Set at minimum:
- `APP_DOMAIN=fore.example.com`
- `ACME_EMAIL=ops@example.com`
- `POSTGRES_PASSWORD=<output of openssl rand -hex 24>`

Do **not** add `OPENROUTER_API_KEY` or `GITHUB_TOKEN` to `.env.prod`.

---

## 6. First Start & Post-Deploy Verification

```bash
cd /opt/fore
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --build
docker compose --env-file .env.prod -f docker-compose.prod.yml ps
```

Verify TLS, health, gallery, and closed internal ports:

```bash
# 1. Confirm ONLY SSH (22) and Caddy (80/443) listen publicly — NOT 5432 or 8000:
sudo ss -tulpn

# 2. Check HTTPS healthz (must report "mode": "hosted"):
curl -fsS https://fore.example.com/healthz

# 3. Check gallery:
curl -fsS https://fore.example.com/v1/gallery | head -c 300

# 4. Check HTTP redirects to HTTPS:
curl -I http://fore.example.com/healthz
```

---

## 7. Updating

```bash
cd /opt/fore
git fetch origin --tags
git checkout <new-tag-or-commit>
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --build
docker compose --env-file .env.prod -f docker-compose.prod.yml ps
curl -fsS https://fore.example.com/healthz
```

---

## 8. Rollback

Record the current commit before updating (`git rev-parse HEAD`). To roll back:

```bash
cd /opt/fore
git checkout <previous-tag-or-commit>
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --build
curl -fsS https://fore.example.com/healthz
```

---

## 9. Database Backups & Restore

Create a timestamped compressed backup (does not print `POSTGRES_PASSWORD`):

```bash
mkdir -p /opt/fore/backups
chmod 700 /opt/fore/backups
set -a && source /opt/fore/.env.prod && set +a
docker compose --env-file /opt/fore/.env.prod -f /opt/fore/docker-compose.prod.yml \
  exec -T db pg_dump -U "${POSTGRES_USER:-repo_analyst}" "${POSTGRES_DB:-repo_analyst}" \
  | gzip > "/opt/fore/backups/fore-$(date -u +%Y%m%dT%H%M%SZ).sql.gz"
```

Keep 14 days of nightly backups via `crontab -e`:

```cron
0 3 * * * /bin/bash -c 'set -a && source /opt/fore/.env.prod && set +a && docker compose --env-file /opt/fore/.env.prod -f /opt/fore/docker-compose.prod.yml exec -T db pg_dump -U "${POSTGRES_USER:-repo_analyst}" "${POSTGRES_DB:-repo_analyst}" | gzip > "/opt/fore/backups/fore-$(date -u +\%Y\%m\%dT\%H\%M\%SZ).sql.gz" && find /opt/fore/backups -name "fore-*.sql.gz" -mtime +14 -delete'
```

Restore from a backup:

```bash
set -a && source /opt/fore/.env.prod && set +a
gunzip -c /opt/fore/backups/fore-YYYYMMDDTHHMMSSZ.sql.gz | \
  docker compose --env-file /opt/fore/.env.prod -f /opt/fore/docker-compose.prod.yml \
  exec -T db psql -U "${POSTGRES_USER:-repo_analyst}" "${POSTGRES_DB:-repo_analyst}"
```

---

## 10. Checking Logs Safely Without Exposing Keys

- **Caddy access logs** filter out `X-Llm-Api-Key`, `X-Github-Token`, `Authorization`, and `Cookie` (`Caddyfile` `format filter`).
- **FastAPI logs** install `install_secret_redaction_filter` + per-job `ephemeral_secrets` redaction, and never log request headers or raw user source code.
- **Docker log rotation** is enforced in `docker-compose.prod.yml` (`json-file`, `10m` per file, 3–5 files per service).

Inspect recent logs safely:

```bash
cd /opt/fore
docker compose --env-file .env.prod -f docker-compose.prod.yml logs --tail=100 app
docker compose --env-file .env.prod -f docker-compose.prod.yml logs --tail=100 caddy
docker compose --env-file .env.prod -f docker-compose.prod.yml logs --tail=50 db
```

Avoid running `docker inspect`, `docker compose config`, or `env` in shared screens or pasting their output into bug reports, because those commands display `DATABASE_URL` / `POSTGRES_PASSWORD` from `.env.prod`.
