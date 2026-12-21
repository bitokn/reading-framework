#!/usr/bin/env bash
# Deploy reading-framework code, prompts, and config to a GCP VM.
# Never overwrites /opt/reading-framework/data or .env (unless --env is passed).
#
# Usage:
#   VM_NAME=your-vm ./deploy/update.sh          # code + prompts + config + systemd unit only
#   VM_NAME=your-vm ./deploy/update.sh --env    # also upload local .env (first deploy, or when secrets change)
set -euo pipefail

: "${VM_NAME:?Set VM_NAME to your GCE instance name (e.g. VM_NAME=my-vm ./deploy/update.sh)}"
VM_ZONE="${VM_ZONE:-us-central1-a}"
APP_NAME="reading-framework"
APP_USER="readerbot"
APP_DIR="/opt/${APP_NAME}"
STAGE_DIR="/tmp/${APP_NAME}-stage"
LOCAL_TAR="/tmp/${APP_NAME}-deploy.tar.gz"

UPLOAD_ENV=false
for arg in "$@"; do
  case "${arg}" in
    --env) UPLOAD_ENV=true ;;
    -h|--help)
      sed -n '2,7p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown option: ${arg}" >&2
      exit 2
      ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_ROOT}"

if ! command -v gcloud >/dev/null 2>&1; then
  echo "Error: gcloud CLI not found on PATH." >&2
  exit 1
fi

if [[ "${UPLOAD_ENV}" == "true" && ! -f "${REPO_ROOT}/.env" ]]; then
  echo "Error: --env requested, but ${REPO_ROOT}/.env does not exist." >&2
  echo "Copy .env.example to .env and fill in READER_TAILSCALE_ALLOWED_LOGINS first." >&2
  exit 1
fi

trap 'rm -f "${LOCAL_TAR}"' EXIT

echo "==> Packing code tarball (excluding .env and data/)"
COPYFILE_DISABLE=1 tar --no-mac-metadata --no-xattrs \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='*.egg-info' \
  --exclude='.DS_Store' \
  -czf "${LOCAL_TAR}" \
  src prompts config.yaml pyproject.toml deploy .env.example

echo "==> Preparing staging directory on ${VM_NAME} (${VM_ZONE})"
gcloud compute ssh "${VM_NAME}" --zone="${VM_ZONE}" \
  --command="rm -rf ${STAGE_DIR} && mkdir -p ${STAGE_DIR}"

echo "==> Uploading code tarball"
gcloud compute scp --zone="${VM_ZONE}" "${LOCAL_TAR}" "${VM_NAME}:${STAGE_DIR}/deploy.tar.gz"

if [[ "${UPLOAD_ENV}" == "true" ]]; then
  echo "==> Uploading local .env"
  gcloud compute scp --zone="${VM_ZONE}" "${REPO_ROOT}/.env" "${VM_NAME}:${STAGE_DIR}/.env"
fi

echo "==> Deploying on ${VM_NAME}"
gcloud compute ssh "${VM_NAME}" --zone="${VM_ZONE}" --command="
set -euo pipefail
tar -xzf ${STAGE_DIR}/deploy.tar.gz -C ${STAGE_DIR}
rm -f ${STAGE_DIR}/deploy.tar.gz

if [[ ! -d ${APP_DIR}/.venv ]]; then
  echo '==> First deploy detected; running setup.sh'
  sudo bash ${STAGE_DIR}/deploy/setup.sh
else
  echo '==> Updating code, prompts, and config in ${APP_DIR}'
  sudo rm -rf ${APP_DIR}/src ${APP_DIR}/prompts ${APP_DIR}/deploy
  sudo cp -a ${STAGE_DIR}/src ${APP_DIR}/src
  sudo cp -a ${STAGE_DIR}/prompts ${APP_DIR}/prompts
  sudo cp -a ${STAGE_DIR}/deploy ${APP_DIR}/deploy
  sudo cp -a ${STAGE_DIR}/config.yaml ${APP_DIR}/config.yaml
  sudo cp -a ${STAGE_DIR}/pyproject.toml ${APP_DIR}/pyproject.toml
  sudo cp -a ${STAGE_DIR}/.env.example ${APP_DIR}/.env.example

  if [[ -f ${STAGE_DIR}/.env ]]; then
    echo '==> Updating ${APP_DIR}/.env'
    sudo cp ${STAGE_DIR}/.env ${APP_DIR}/.env
    sudo chmod 600 ${APP_DIR}/.env
  fi

  echo '==> Updating VM virtualenv'
  sudo ${APP_DIR}/.venv/bin/pip install -q -r ${APP_DIR}/deploy/requirements-vm.txt
  sudo ${APP_DIR}/.venv/bin/pip install -q --no-deps --no-build-isolation -e ${APP_DIR}

  sudo chown -R ${APP_USER}:${APP_USER} ${APP_DIR}
  sudo chmod 600 ${APP_DIR}/.env
  sudo chmod 750 ${APP_DIR}/data

  echo '==> Reloading systemd and restarting ${APP_NAME}'
  sudo cp ${APP_DIR}/deploy/${APP_NAME}.service /etc/systemd/system/${APP_NAME}.service
  sudo systemctl daemon-reload
  sudo systemctl restart ${APP_NAME}
fi

rm -rf ${STAGE_DIR}

echo '==> Health check'
for _ in 1 2 3 4 5; do
  if curl -fsS http://127.0.0.1:8091/healthz >/dev/null 2>&1; then
    echo 'OK: http://127.0.0.1:8091/healthz'
    break
  fi
  sleep 1
done

echo '==> Memory & recent logs'
systemctl show ${APP_NAME} -p MemoryCurrent
sudo journalctl -u ${APP_NAME} -n 15 --no-pager
"
