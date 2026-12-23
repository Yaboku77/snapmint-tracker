#!/usr/bin/env bash
# One-time setup & systemd user service installer for Wexpo Snapmint Bot + Website on Debian (error PC).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"
mkdir -p "$HOME/.local/bin" "$HOME/.config/systemd/user"

chmod +x "$SCRIPT_DIR/run_error_pc.sh" "$SCRIPT_DIR/setup_error_pc.sh"

echo "==> 1/5 Checking Python virtual environment..."
if [[ ! -x "$SCRIPT_DIR/.venv/bin/python" ]]; then
    if [[ -x "$SCRIPT_DIR/venv/bin/python" ]]; then
        PY_BIN="$SCRIPT_DIR/venv/bin/python"
    else
        echo "Creating .venv..."
        python3 -m venv "$SCRIPT_DIR/.venv"
        PY_BIN="$SCRIPT_DIR/.venv/bin/python"
    fi
else
    PY_BIN="$SCRIPT_DIR/.venv/bin/python"
fi

if ! "$PY_BIN" -c "import telegram, aiohttp, bs4, dotenv" >/dev/null 2>&1; then
    echo "Installing Python dependencies from requirements.txt..."
    "$PY_BIN" -m pip install -r "$SCRIPT_DIR/requirements.txt"
else
    echo "Python dependencies OK ($PY_BIN)."
fi

echo "==> 2/5 Checking cloudflared (for Telegram Mini App HTTPS URL)..."
if ! command -v cloudflared >/dev/null 2>&1; then
    ARCH="$(uname -m)"
    case "$ARCH" in
        x86_64|amd64) CF_ARCH="amd64" ;;
        aarch64|arm64) CF_ARCH="arm64" ;;
        armv7l|armhf) CF_ARCH="arm" ;;
        *)
            echo "Unsupported architecture '$ARCH' for automatic cloudflared download." >&2
            exit 1
            ;;
    esac
    CF_URL="https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${CF_ARCH}"
    echo "Downloading $CF_URL -> $HOME/.local/bin/cloudflared ..."
    if command -v curl >/dev/null 2>&1; then
        curl -fL "$CF_URL" -o "$HOME/.local/bin/cloudflared"
    elif command -v wget >/dev/null 2>&1; then
        wget -O "$HOME/.local/bin/cloudflared" "$CF_URL"
    else
        echo "Neither curl nor wget found. Please install cloudflared manually." >&2
        exit 1
    fi
    chmod +x "$HOME/.local/bin/cloudflared"
fi
echo "cloudflared OK: $(command -v cloudflared) ($(cloudflared --version | head -n 1))"

echo "==> 3/5 Checking .env web configuration..."
if [[ ! -f "$SCRIPT_DIR/.env" ]]; then
    cp "$SCRIPT_DIR/.env.example" "$SCRIPT_DIR/.env"
    echo "Created .env from .env.example — fill in BOT_TOKEN, ADMIN_CHAT_IDS, EMIS_EMAIL, EMIS_PASSWORD before starting!"
fi

TS_IP=""
if command -v tailscale >/dev/null 2>&1; then
    TS_IP="$(tailscale ip -4 2>/dev/null | head -n 1 || true)"
fi

"$PY_BIN" - "$SCRIPT_DIR/.env" "$TS_IP" <<'PY'
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
ts_ip = sys.argv[2].strip()
lines = env_path.read_text(encoding="utf-8", errors="ignore").splitlines()
kv = {}
out = []
for raw in lines:
    line = raw.rstrip("\r")
    s = line.strip()
    if s and not s.startswith("#") and "=" in s:
        k, v = s.split("=", 1)
        kv[k.strip()] = v.strip()
    out.append(line)

defaults = {
    "WEB_ENABLED": "true",
    "WEB_HOST": "0.0.0.0",
    "WEB_PORT": "8787",
    "WEB_PUBLIC_URL": "",
    "WEB_LOCAL_URL": f"http://{ts_ip}:8787" if ts_ip else "",
    "WEB_AUTH_TTL_SECONDS": "86400",
}
for k, v in defaults.items():
    if k not in kv:
        out.append(f"{k}={v}")

env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
PY

echo "==> 4/5 Stopping any standalone bot.py or cloudflared processes..."
if command -v systemctl >/dev/null 2>&1; then
    systemctl --user stop snapmint-bot.service >/dev/null 2>&1 || true
fi
# Avoid Telegram getUpdates Conflict when switching to systemd
PIDS_TO_STOP="$(pgrep -f "$SCRIPT_DIR/bot\.py" || true)"
if [[ -n "$PIDS_TO_STOP" ]]; then
    echo "Stopping old bot.py process(es): $PIDS_TO_STOP"
    kill $PIDS_TO_STOP 2>/dev/null || true
    sleep 2
fi
# Also catch relative 'python bot.py' running inside SCRIPT_DIR
for pid in $(pgrep -f "python.*bot\.py" || true); do
    cwd_link="$(readlink -f "/proc/$pid/cwd" 2>/dev/null || true)"
    if [[ "$cwd_link" == "$SCRIPT_DIR" ]]; then
        echo "Stopping bot.py PID $pid in $SCRIPT_DIR..."
        kill "$pid" 2>/dev/null || true
        sleep 1
    fi
done

echo "==> 5/5 Installing & starting systemd user service (snapmint-bot.service)..."
SERVICE_FILE="$HOME/.config/systemd/user/snapmint-bot.service"
cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Wexpo Snapmint Buy Box Bot + Web Dashboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$SCRIPT_DIR
ExecStart=/bin/bash $SCRIPT_DIR/run_error_pc.sh
Restart=always
RestartSec=10
KillMode=control-group
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
EOF

if command -v systemctl >/dev/null 2>&1 && systemctl --user list-units >/dev/null 2>&1; then
    systemctl --user daemon-reload
    systemctl --user enable snapmint-bot.service
    systemctl --user restart snapmint-bot.service

    # Try enabling linger so the user service stays alive even when logged out
    if command -v loginctl >/dev/null 2>&1; then
        LINGER_VAL="$(loginctl show-user "$USER" -p Linger --value 2>/dev/null || echo 'no')"
        if [[ "$LINGER_VAL" != "yes" ]]; then
            loginctl enable-linger "$USER" 2>/dev/null || echo "Note: run 'sudo loginctl enable-linger $USER' once so it auto-starts on boot without login."
        fi
    fi

    echo "Waiting for web dashboard + tunnel to come up..."
    WEB_PORT="$("$PY_BIN" -c 'from dotenv import dotenv_values; print(dotenv_values(".env").get("WEB_PORT", "8787"))')"
    for _ in $(seq 1 45); do
        if "$PY_BIN" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${WEB_PORT}/api/health', timeout=2).read()" >/dev/null 2>&1; then
            break
        fi
        sleep 1
    done

    echo ""
    echo "================ SETUP COMPLETE ================"
    systemctl --user --no-pager -l status snapmint-bot.service | head -n 18 || true
    echo ""
    "$PY_BIN" - "$SCRIPT_DIR/.env" <<'PY'
import sys
from pathlib import Path
env = {}
for raw in Path(sys.argv[1]).read_text(encoding="utf-8", errors="ignore").splitlines():
    s = raw.strip()
    if s and not s.startswith("#") and "=" in s:
        k, v = s.split("=", 1)
        env[k.strip()] = v.strip()
port = env.get("WEB_PORT", "8787")
print(f"Local Dashboard  : http://127.0.0.1:{port}/")
if env.get("WEB_LOCAL_URL"):
    print(f"Tailscale URL    : {env['WEB_LOCAL_URL']}/")
if env.get("WEB_PUBLIC_URL"):
    print(f"Telegram MiniApp : {env['WEB_PUBLIC_URL']}/")
else:
    print("Telegram MiniApp : Tunnel not ready yet — check: journalctl --user -u snapmint-bot.service -n 40")
PY
    echo ""
    echo "Next: Open your Telegram bot and send /web or /menu !"
    echo "Logs: journalctl --user -u snapmint-bot.service -f"
else
    echo "systemd --user is not available in this session."
    echo "You can start everything manually in this terminal with:"
    echo "  bash $SCRIPT_DIR/run_error_pc.sh"
fi
