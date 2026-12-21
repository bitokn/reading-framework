#!/usr/bin/env bash
# First-time VM setup for reading-framework (run on the VM via `sudo bash deploy/setup.sh`).
set -euo pipefail

APP_NAME="reading-framework"
APP_USER="readerbot"
APP_DIR="/opt/${APP_NAME}"
STAGE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: setup.sh must be run as root (use sudo)." >&2
  exit 1
fi

echo "==> Installing system Python venv packages (if needed)"
if ! dpkg -s python3-venv >/dev/null 2>&1 || ! dpkg -s python3-pip >/dev/null 2>&1; then
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv python3-pip
fi

echo "==> Ensuring system user ${APP_USER}"
if ! id -u "${APP_USER}" >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin "${APP_USER}"
fi

echo "==> Creating ${APP_DIR} layout"
mkdir -p "${APP_DIR}/data/books"

echo "==> Copying application code, prompts, and config"
rm -rf "${APP_DIR}/src" "${APP_DIR}/prompts" "${APP_DIR}/deploy"
cp -a "${STAGE_DIR}/src" "${APP_DIR}/src"
cp -a "${STAGE_DIR}/prompts" "${APP_DIR}/prompts"
cp -a "${STAGE_DIR}/deploy" "${APP_DIR}/deploy"
cp -a "${STAGE_DIR}/config.yaml" "${APP_DIR}/config.yaml"
cp -a "${STAGE_DIR}/pyproject.toml" "${APP_DIR}/pyproject.toml"
if [[ -f "${STAGE_DIR}/.env.example" ]]; then
  cp -a "${STAGE_DIR}/.env.example" "${APP_DIR}/.env.example"
fi

echo "==> Installing .env"
if [[ -f "${STAGE_DIR}/.env" ]]; then
  cp "${STAGE_DIR}/.env" "${APP_DIR}/.env"
elif [[ ! -f "${APP_DIR}/.env" ]]; then
  cp "${STAGE_DIR}/.env.example" "${APP_DIR}/.env"
  echo "WARNING: Installed placeholder .env from .env.example (its placeholder login lets nobody in)."
  echo "         Fill in local .env and run './deploy/update.sh --env'."
fi
chmod 600 "${APP_DIR}/.env"

echo "==> Creating virtualenv and installing VM requirements"
if [[ ! -d "${APP_DIR}/.venv" ]]; then
  python3 -m venv "${APP_DIR}/.venv"
fi
"${APP_DIR}/.venv/bin/pip" install -q --upgrade pip
"${APP_DIR}/.venv/bin/pip" install -q -r "${APP_DIR}/deploy/requirements-vm.txt"
"${APP_DIR}/.venv/bin/pip" install -q --no-deps --no-build-isolation -e "${APP_DIR}"

echo "==> Setting ownership and directory permissions"
chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}"
chmod 600 "${APP_DIR}/.env"
chmod 750 "${APP_DIR}/data"

echo "==> Installing and enabling systemd unit"
cp "${APP_DIR}/deploy/${APP_NAME}.service" "/etc/systemd/system/${APP_NAME}.service"
systemctl daemon-reload
systemctl enable "${APP_NAME}"
systemctl restart "${APP_NAME}"

echo "==> First-time setup complete."
echo "    Expose tailnet-only on :10000 (not Funnel):"
echo "      sudo tailscale serve --bg --https=10000 http://127.0.0.1:8091"
echo "      sudo tailscale serve status; sudo tailscale funnel status"
echo "    Measure RAM after a live generation:"
echo "      systemctl show ${APP_NAME} -p MemoryCurrent"
