#!/usr/bin/env bash
# Single-line production installer for Vector Node (VPS Hosting Bot & Web Dashboard)
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/GAMERADITYA764/vps-bot/main/install.sh | sudo bash
# Optional env overrides:
#   REPO_URL="https://github.com/GAMERADITYA764/vps-bot.git" BRANCH="main" INSTALL_DIR="/opt/vps-bot"
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/GAMERADITYA764/vps-bot.git}"
BRANCH="${BRANCH:-main}"
INSTALL_DIR="${INSTALL_DIR:-/opt/vps-bot}"
SERVICE_USER="${SERVICE_USER:-vpsbot}"

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "[install] Please run as root (use: curl -fsSL https://raw.githubusercontent.com/GAMERADITYA764/vps-bot/main/install.sh | sudo bash)" >&2
  exit 1
fi

echo "[install] Installing system packages..."
if command -v apt-get >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq git python3 python3-venv python3-pip curl ca-certificates
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y -q git python3 python3-pip curl ca-certificates
elif command -v yum >/dev/null 2>&1; then
  yum install -y -q git python3 python3-pip curl ca-certificates
fi

if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi

if [[ -d "$INSTALL_DIR/.git" ]]; then
  echo "[install] Updating existing repository in $INSTALL_DIR..."
  git config --global --add safe.directory "$INSTALL_DIR" >/dev/null 2>&1 || true
  git -C "$INSTALL_DIR" fetch --all --prune
  git -C "$INSTALL_DIR" checkout "$BRANCH"
  git -C "$INSTALL_DIR" pull --ff-only origin "$BRANCH"
else
  echo "[install] Cloning $REPO_URL ($BRANCH) into $INSTALL_DIR..."
  git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$INSTALL_DIR"
fi

cd "$INSTALL_DIR"
mkdir -p data/logs

if [[ ! -d ".venv" ]]; then
  python3 -m venv .venv
fi
.venv/bin/pip install --upgrade pip -q
.venv/bin/pip install -r requirements.txt -q

if [[ ! -f ".env" ]]; then
  if [[ -f "production/.env.example" ]]; then
    cp production/.env.example .env
  elif [[ -f ".env.example" ]]; then
    cp .env.example .env
  else
    cat > .env <<'ENVEOF'
DISCORD_TOKEN=
BOT_OWNER_ID=
HOSTING_NAME=Vector Node
SECRET_KEY=
ADMIN_SECRET=
WEB_CONSOLE_ENABLED=true
WEB_CONSOLE_HOST=0.0.0.0
WEB_CONSOLE_PORT=8788
WEB_CONSOLE_PUBLIC_URL=
ADMIN_WEB_ENABLED=true
DATA_DIR=data
ENVEOF
  fi
  SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  ADMIN_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  sed -i "s|^SECRET_KEY=.*|SECRET_KEY=${SECRET_KEY}|" .env
  sed -i "s|^ADMIN_SECRET=.*|ADMIN_SECRET=${ADMIN_SECRET}|" .env
  chmod 600 .env
  echo "[install] Created .env with auto-generated SECRET_KEY and ADMIN_SECRET."
fi

chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR"

cat > "$INSTALL_DIR/start-bot.sh" <<STARTEOF
#!/usr/bin/env bash
set -euo pipefail
cd "$INSTALL_DIR"
exec "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/bot.py"
STARTEOF
chmod +x "$INSTALL_DIR/start-bot.sh"
ln -sf "$INSTALL_DIR/start-bot.sh" /usr/local/bin/vps-bot

if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
  cat > /etc/systemd/system/vps-bot.service <<UNITEOF
[Unit]
Description=Vector Node Discord Bot & Web Dashboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${SERVICE_USER}
Group=${SERVICE_USER}
WorkingDirectory=${INSTALL_DIR}
EnvironmentFile=${INSTALL_DIR}/.env
ExecStartPre=${INSTALL_DIR}/.venv/bin/python ${INSTALL_DIR}/bot.py --selftest
ExecStart=${INSTALL_DIR}/.venv/bin/python ${INSTALL_DIR}/bot.py
Restart=on-failure
RestartSec=5s
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=${INSTALL_DIR}/data

[Install]
WantedBy=multi-user.target
UNITEOF

  systemctl daemon-reload
  systemctl enable vps-bot

  if grep -qE '^DISCORD_TOKEN=.+' .env; then
    echo "[install] Running preflight selftest..."
    sudo -u "$SERVICE_USER" "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/bot.py" --selftest
    systemctl restart vps-bot
    echo "[install] vps-bot started! Check status: systemctl status vps-bot"
  else
    echo ""
    echo "[install] Setup complete!"
    echo "  1. Run setup wizard: cd $INSTALL_DIR && .venv/bin/python -m scripts.setup_env"
    echo "  2. Start the bot:    systemctl start vps-bot"
    echo "  3. View logs:        journalctl -u vps-bot -f"
  fi
else
  echo ""
  echo "[install] Non-systemd container detected (no systemctl). Created $INSTALL_DIR/start-bot.sh (and 'vps-bot' command)."
  if grep -qE '^DISCORD_TOKEN=.+' .env; then
    echo "[install] Running preflight selftest..."
    "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/bot.py" --selftest
    nohup "$INSTALL_DIR/start-bot.sh" > "$INSTALL_DIR/data/logs/stdout.log" 2>&1 &
    echo "[install] vps-bot started in background! Logs: tail -f $INSTALL_DIR/data/logs/stdout.log"
  else
    echo "  1. Run setup wizard: cd $INSTALL_DIR && .venv/bin/python -m scripts.setup_env"
    echo "  2. Start the bot:    vps-bot   (or background: nohup vps-bot > $INSTALL_DIR/data/logs/stdout.log 2>&1 &)"
  fi
fi
