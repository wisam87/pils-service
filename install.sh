#!/usr/bin/env bash
# Installs or updates Pils Service on Ubuntu 20.04 / 22.04 / 24.04. Safe to run again.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Run as root: sudo ./install.sh" >&2
    exit 1
fi

# Optional: --port N sets the port Pils Service listens on (default 8000).
PORT=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --port) PORT="${2:-}"; shift 2 ;;
        *) echo "Unknown option: $1 (usage: sudo ./install.sh [--port N])" >&2; exit 1 ;;
    esac
done
if [[ -n "$PORT" && ! "$PORT" =~ ^[0-9]+$ ]]; then
    echo "--port needs a number" >&2
    exit 1
fi

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR=/opt/pils-service
DATA_DIR=/var/lib/pils-service
CONF_DIR=/etc/pils-service
ENV_FILE="$CONF_DIR/pils-service.env"
TESSDATA_DIR=/usr/local/share/pils-service/tessdata
TESSDATA_URL=https://github.com/tesseract-ocr/tessdata_fast/raw/main/eng.traineddata
export UV_PYTHON_INSTALL_DIR="$APP_DIR/python"

echo "==> System packages"
export DEBIAN_FRONTEND=noninteractive
. /etc/os-release
apt-get update -qq
apt-get install -y -qq curl ca-certificates rsync software-properties-common
if [[ "${VERSION_ID}" == "20.04" || "${VERSION_ID}" == "22.04" ]] && ! grep -rqs "alex-p/tesseract-ocr5" /etc/apt/sources.list.d; then
    # 20.04 and 22.04 ship Tesseract 4; this PPA provides Tesseract 5.
    add-apt-repository -y ppa:alex-p/tesseract-ocr5
    apt-get update -qq
fi
apt-get install -y -qq tesseract-ocr libtesseract-dev libleptonica-dev pkg-config build-essential

echo "==> OCR model (tessdata_fast)"
mkdir -p "$TESSDATA_DIR"
if [[ ! -s "$TESSDATA_DIR/eng.traineddata" ]]; then
    curl -fsSL "$TESSDATA_URL" -o "$TESSDATA_DIR/eng.traineddata.tmp"
    mv "$TESSDATA_DIR/eng.traineddata.tmp" "$TESSDATA_DIR/eng.traineddata"
fi

echo "==> User and directories"
if ! id pils-service >/dev/null 2>&1; then
    useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin pils-service
fi
mkdir -p "$APP_DIR" "$DATA_DIR" "$CONF_DIR"
chown pils-service:pils-service "$DATA_DIR"
chmod 2770 "$DATA_DIR"
chown root:pils-service "$CONF_DIR"
chmod 750 "$CONF_DIR"

echo "==> uv"
if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
fi

echo "==> Application"
rsync -a --delete \
    --exclude .git --exclude .venv --exclude sample --exclude tests/fixtures \
    --exclude debug --exclude '__pycache__' --exclude '*.db*' \
    "$SRC_DIR/" "$APP_DIR/src/"
if [[ ! -x "$APP_DIR/venv/bin/python" ]]; then
    uv venv --python 3.12 "$APP_DIR/venv"
fi
uv pip install --quiet --python "$APP_DIR/venv/bin/python" --reinstall-package pils-service "$APP_DIR/src"
chmod -R a+rX "$APP_DIR"
ln -sf "$APP_DIR/venv/bin/pils-service" /usr/local/bin/pils-service

echo "==> Configuration"
if [[ ! -f "$ENV_FILE" ]]; then
    cp "$SRC_DIR/pils-service.env.example" "$ENV_FILE"
fi
if [[ -n "$PORT" ]]; then
    sed -i '/^#\?PILS_SERVICE_PORT=/d' "$ENV_FILE"
    echo "PILS_SERVICE_PORT=$PORT" >> "$ENV_FILE"
fi
PORT="$(grep -E '^PILS_SERVICE_PORT=' "$ENV_FILE" | tail -1 | cut -d= -f2)"
PORT="${PORT:-8000}"
chown pils-service:pils-service "$ENV_FILE"
# Readable by the pils-service group so operators' CLI sees the port and database path.
chmod 640 "$ENV_FILE"

echo "==> API key"
# Keys live in the database. Create the first one only when there are none.
if [[ "$(runuser -u pils-service -- pils-service key list --json 2>/dev/null || echo '[]')" == "[]" ]]; then
    runuser -u pils-service -- pils-service key create default
    echo "Save this key now: it cannot be shown again."
fi

echo "==> systemd service"
install -m 644 "$SRC_DIR/deploy/pils-service.service" /etc/systemd/system/pils-service.service
systemctl daemon-reload
systemctl enable --quiet pils-service
systemctl restart pils-service

echo "==> Waiting for the service"
for _ in $(seq 1 20); do
    if curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
        break
    fi
    sleep 0.5
done
pils-service status || true

echo
echo "Done. Pils Service listens on 127.0.0.1:$PORT. Next: put nginx or Caddy in front of it (see SETUP.md)."
