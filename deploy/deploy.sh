#!/usr/bin/env bash
# Deploy airdesk as its own systemd service on a port, leaving anything on 80/443 alone:
#   ./deploy/deploy.sh [user@host] [port]
# shortcut: plain HTTP on the port; put it behind the host's HTTPS proxy for real shop data
set -euo pipefail
HOST=${1:-root@149.248.52.224}
PORT=${2:-8787}
IP=${HOST#*@}
cd "$(dirname "$0")/.."

rsync -az --delete --exclude .git --exclude .venv --exclude '*.db*' --exclude .env --exclude __pycache__ \
  --exclude voiceos/node_modules --exclude .taste-skill --exclude shots ./ "$HOST:/opt/airdesk/"

ssh "$HOST" PORT="$PORT" IP="$IP" bash -s <<'REMOTE'
set -euo pipefail
[ -x /root/.local/bin/uv ] || curl -LsSf https://astral.sh/uv/install.sh | sh
cd /opt/airdesk
# first deploy only: keep the server's secrets across redeploys
if [ ! -f .env ]; then
  cp .env.example .env
  sed -i -e "s|^AIRDESK_API_KEY=.*|AIRDESK_API_KEY=$(openssl rand -hex 24)|" \
         -e "s|^AIRDESK_SECRET=.*|AIRDESK_SECRET=$(openssl rand -hex 32)|" \
         -e "s|^PUBLIC_URL=.*|PUBLIC_URL=http://$IP:$PORT|" -e "s|^DEMO_MODE=.*|DEMO_MODE=1|" \
         -e "s|^AIRDESK_HOST=.*|AIRDESK_HOST=0.0.0.0|" -e "s|^AIRDESK_PORT=.*|AIRDESK_PORT=$PORT|" .env
fi
/root/.local/bin/uv sync -q
cp deploy/airdesk.service /etc/systemd/system/airdesk.service
systemctl daemon-reload
systemctl enable -q airdesk
systemctl restart airdesk
command -v ufw >/dev/null && ufw allow "$PORT/tcp" >/dev/null || true
for i in $(seq 1 30); do curl -sf "http://127.0.0.1:$PORT/api/login-options" >/dev/null && break; sleep 1; done
curl -sf "http://127.0.0.1:$PORT/api/login-options" >/dev/null && echo "airdesk up: http://$IP:$PORT" || { journalctl -u airdesk -n 30 --no-pager; exit 1; }
echo "AIRDESK_API_KEY=$(grep ^AIRDESK_API_KEY= .env | cut -d= -f2)"
REMOTE
