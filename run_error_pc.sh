#!/usr/bin/env bash
# Launch Wexpo Snapmint Bot + Built-in Web Dashboard + Cloudflare HTTPS Quick Tunnel on Linux (error PC).
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"
ENV_FILE="$SCRIPT_DIR/.env"

if [[ ! -f "$ENV_FILE" ]]; then
    echo "[error] .env not found in $SCRIPT_DIR. Copy .env.example to .env first." >&2
    exit 1
fi

# Pick Python interpreter (prefer project .venv)
PY_BIN=""
for candidate in "$SCRIPT_DIR/.venv/bin/python" "$SCRIPT_DIR/venv/bin/python" "$(command -v python3 2>/dev/null || true)"; do
    if [[ -n "$candidate" && -x "$candidate" ]]; then
        PY_BIN="$candidate"
        break
    fi
done

if [[ -z "$PY_BIN" ]]; then
    echo "[error] Python 3 not found. Create .venv or install python3." >&2
    exit 1
fi

# Helper to read key=value from .env cleanly
read_env_val() {
    "$PY_BIN" - "$ENV_FILE" "$1" "${2:-}" <<'PY'
import sys
from pathlib import Path

env_path, key, default = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
val = default
if env_path.exists():
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key:
            val = v.strip()
print(val)
PY
}

# Helper to update or append key=value in .env without clobbering other keys
set_env_val() {
    "$PY_BIN" - "$ENV_FILE" "$1" "$2" <<'PY'
import sys
from pathlib import Path

env_path, key, new_val = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
lines = env_path.read_text(encoding="utf-8", errors="ignore").splitlines() if env_path.exists() else []
out = []
found = False
for line in lines:
    stripped = line.strip()
    if stripped and not stripped.startswith("#") and "=" in stripped:
        k, _ = stripped.split("=", 1)
        if k.strip() == key:
            out.append(f"{key}={new_val}")
            found = True
            continue
    out.append(line.rstrip("\r"))
if not found:
    out.append(f"{key}={new_val}")
env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
PY
}

WEB_ENABLED="$(read_env_val WEB_ENABLED true | tr '[:upper:]' '[:lower:]')"
WEB_HOST="$(read_env_val WEB_HOST 0.0.0.0)"
WEB_PORT="$(read_env_val WEB_PORT 8787)"
EXISTING_PUBLIC_URL="$(read_env_val WEB_PUBLIC_URL '')"
WEB_LOCAL_URL="$(read_env_val WEB_LOCAL_URL '')"

if [[ -z "$WEB_HOST" ]]; then
    set_env_val "WEB_HOST" "0.0.0.0"
    WEB_HOST="0.0.0.0"
fi

if [[ -z "$WEB_LOCAL_URL" ]] && command -v tailscale >/dev/null 2>&1; then
    TS_IP="$(tailscale ip -4 2>/dev/null | head -n 1 || true)"
    if [[ -n "$TS_IP" ]]; then
        WEB_LOCAL_URL="http://${TS_IP}:${WEB_PORT}"
        set_env_val "WEB_LOCAL_URL" "$WEB_LOCAL_URL"
    fi
fi

CF_PID=""
BOT_PID=""
CF_LOG="/tmp/snapmint-cloudflared-${WEB_PORT}.log"

cleanup() {
    if [[ -n "$BOT_PID" ]] && kill -0 "$BOT_PID" 2>/dev/null; then
        kill "$BOT_PID" 2>/dev/null || true
        wait "$BOT_PID" 2>/dev/null || true
    fi
    if [[ -n "$CF_PID" ]] && kill -0 "$CF_PID" 2>/dev/null; then
        kill "$CF_PID" 2>/dev/null || true
        wait "$CF_PID" 2>/dev/null || true
    fi
}
trap cleanup INT TERM EXIT

# Start Cloudflare Quick Tunnel unless disabled or a permanent non-trycloudflare URL is set
SHOULD_TUNNEL=0
if [[ "$WEB_ENABLED" != "false" && "$WEB_ENABLED" != "0" && "${CLOUDFLARED_DISABLE:-0}" != "1" ]]; then
    if [[ -z "$EXISTING_PUBLIC_URL" || "$EXISTING_PUBLIC_URL" == *"trycloudflare.com"* || "${FORCE_QUICK_TUNNEL:-0}" == "1" ]]; then
        SHOULD_TUNNEL=1
    fi
fi

if [[ "$SHOULD_TUNNEL" -eq 1 ]]; then
    CF_BIN="$(command -v cloudflared 2>/dev/null || true)"
    if [[ -n "$CF_BIN" ]]; then
        : > "$CF_LOG"
        echo "[run_error_pc] Starting Cloudflare quick tunnel for http://127.0.0.1:${WEB_PORT} ..."
        "$CF_BIN" tunnel --no-autoupdate --url "http://127.0.0.1:${WEB_PORT}" >"$CF_LOG" 2>&1 &
        CF_PID=$!

        TUNNEL_URL=""
        for _ in $(seq 1 60); do
            if ! kill -0 "$CF_PID" 2>/dev/null; then
                break
            fi
            TUNNEL_URL="$(grep -Eo 'https://[a-zA-Z0-9.-]+\.trycloudflare\.com' "$CF_LOG" | head -n 1 || true)"
            if [[ -n "$TUNNEL_URL" ]]; then
                break
            fi
            sleep 0.5
        done

        if [[ -n "$TUNNEL_URL" ]]; then
            set_env_val "WEB_PUBLIC_URL" "$TUNNEL_URL"
            EXISTING_PUBLIC_URL="$TUNNEL_URL"
            echo "[run_error_pc] Tunnel ready: $TUNNEL_URL"
        else
            echo "[run_error_pc] WARNING: cloudflared did not return a URL within 30s (check $CF_LOG)." >&2
            if kill -0 "$CF_PID" 2>/dev/null; then
                kill "$CF_PID" 2>/dev/null || true
                wait "$CF_PID" 2>/dev/null || true
            fi
            CF_PID=""
            if [[ "$EXISTING_PUBLIC_URL" == *"trycloudflare.com"* ]]; then
                set_env_val "WEB_PUBLIC_URL" ""
                EXISTING_PUBLIC_URL=""
            fi
        fi
    else
        echo "[run_error_pc] WARNING: cloudflared not found. Run 'bash setup_error_pc.sh' to install it for Telegram Mini App HTTPS." >&2
        if [[ "$EXISTING_PUBLIC_URL" == *"trycloudflare.com"* ]]; then
            set_env_val "WEB_PUBLIC_URL" ""
            EXISTING_PUBLIC_URL=""
        fi
    fi
fi

echo "------------------------------------------------------------"
echo " Wexpo Snapmint Bot + Built-in Website"
echo " Python       : $PY_BIN"
echo " Local URL    : http://127.0.0.1:${WEB_PORT}/"
if [[ -n "$WEB_LOCAL_URL" ]]; then
    echo " Tailscale URL: ${WEB_LOCAL_URL}/"
fi
if [[ -n "$EXISTING_PUBLIC_URL" ]]; then
    echo " Telegram App : ${EXISTING_PUBLIC_URL}/"
else
    echo " Telegram App : (not active — needs HTTPS tunnel)"
fi
echo "------------------------------------------------------------"

"$PY_BIN" -u "$SCRIPT_DIR/bot.py" &
BOT_PID=$!

while kill -0 "$BOT_PID" 2>/dev/null; do
    if [[ -n "$CF_PID" ]] && ! kill -0 "$CF_PID" 2>/dev/null; then
        echo "[run_error_pc] cloudflared exited unexpectedly; stopping bot so supervisor can restart with a fresh URL." >&2
        kill "$BOT_PID" 2>/dev/null || true
        wait "$BOT_PID" 2>/dev/null || true
        exit 1
    fi
    sleep 2
done

wait "$BOT_PID"
