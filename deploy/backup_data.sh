#!/usr/bin/env bash
# Nightly tar.gz backup helper for Reading Framework (/opt/reading-framework/data).
# Retries/skips if any book's job.json currently has "state": "running".
#
# Environment variables (all optional):
#   DATA_DIR           Path to Reading Framework data dir (default: /opt/reading-framework/data)
#   BACKUP_DIR         Local backup directory (default: /var/backups/reading-framework; set empty to skip local copy)
#   KEEP_DAYS          Delete local backups older than N days (default: 14; 0 = keep forever)
#   BACKUP_GCS_BUCKET  Optional GCS bucket or gs://bucket/prefix to upload the compressed archive
#   MAX_RETRIES        Number of wait cycles while a book job is running (default: 5)
#   RETRY_SLEEP_SECS   Seconds to wait between checks when a job is running (default: 60)
set -euo pipefail

DATA_DIR="${DATA_DIR:-/opt/reading-framework/data}"
BACKUP_DIR="${BACKUP_DIR-/var/backups/reading-framework}"
KEEP_DAYS="${KEEP_DAYS:-14}"
BACKUP_GCS_BUCKET="${BACKUP_GCS_BUCKET:-}"
MAX_RETRIES="${MAX_RETRIES:-5}"
RETRY_SLEEP_SECS="${RETRY_SLEEP_SECS:-60}"

if [[ ! -d "$DATA_DIR" ]]; then
  echo "error: data directory not found at '$DATA_DIR'" >&2
  exit 1
fi

if [[ -z "$BACKUP_DIR" && -z "$BACKUP_GCS_BUCKET" ]]; then
  echo "error: both BACKUP_DIR and BACKUP_GCS_BUCKET are empty; nothing to write to." >&2
  exit 1
fi

check_running_jobs() {
  python3 - "$DATA_DIR" <<'PY'
import json
import sys
from pathlib import Path

data_dir = Path(sys.argv[1])
running = []
for job_file in sorted(data_dir.glob("books/*/job.json")):
    try:
        payload = json.loads(job_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: could not read {job_file}: {exc}", file=sys.stderr)
        sys.exit(2)
    if not isinstance(payload, dict):
        print(f"error: {job_file} did not contain a JSON object", file=sys.stderr)
        sys.exit(2)
    if payload.get("state") == "running":
        running.append(job_file.parent.name)

if running:
    print(",".join(running))
    sys.exit(1)
PY
}

attempt=0
while true; do
  if running_slugs="$(check_running_jobs)"; then
    break
  else
    rc=$?
  fi
  if (( rc != 1 )); then
    echo "error: job state check failed (exit ${rc}); aborting backup" >&2
    exit "$rc"
  fi
  attempt=$((attempt + 1))
  if (( attempt > MAX_RETRIES )); then
    echo "error: book job(s) still running after ${MAX_RETRIES} retries: ${running_slugs}" >&2
    exit 1
  fi
  echo "Waiting ${RETRY_SLEEP_SECS}s (${attempt}/${MAX_RETRIES}); running book job(s): ${running_slugs}"
  sleep "$RETRY_SLEEP_SECS"
done

tmp_dir="$(mktemp -d /tmp/reading-framework-backup.XXXXXX)"
cleanup() {
  rm -rf "$tmp_dir"
}
trap cleanup EXIT

ts="$(date -u +%Y%m%d-%H%M%SZ)"
archive_name="reading_data-${ts}.tar.gz"
archive_tmp="$tmp_dir/$archive_name"

data_parent="$(dirname "$DATA_DIR")"
data_base="$(basename "$DATA_DIR")"
tar -czf "$archive_tmp" -C "$data_parent" "$data_base"
if [[ ! -s "$archive_tmp" ]]; then
  echo "error: tar produced an empty archive at '$archive_tmp'" >&2
  exit 1
fi
if ! tar -tzf "$archive_tmp" >/dev/null; then
  echo "error: tar archive failed integrity listing: '$archive_tmp'" >&2
  exit 1
fi

upload_src="$archive_tmp"
if [[ -n "$BACKUP_DIR" ]]; then
  mkdir -p "$BACKUP_DIR"
  chmod 700 "$BACKUP_DIR"
  dest_path="${BACKUP_DIR%/}/${archive_name}"
  mv "$archive_tmp" "$dest_path"
  chmod 600 "$dest_path"
  upload_src="$dest_path"
  echo "Local backup saved: $dest_path"
  if [[ "$KEEP_DAYS" =~ ^[0-9]+$ ]] && [[ "$KEEP_DAYS" -gt 0 ]]; then
    find "$BACKUP_DIR" -maxdepth 1 -type f -name 'reading_data-*.tar.gz' -mtime +"$KEEP_DAYS" -delete
  fi
fi

if [[ -n "$BACKUP_GCS_BUCKET" ]]; then
  if ! command -v gcloud >/dev/null 2>&1; then
    echo "error: BACKUP_GCS_BUCKET is set, but gcloud CLI is not installed." >&2
    exit 1
  fi
  gcs_path="${BACKUP_GCS_BUCKET#gs://}"
  gcs_uri="gs://${gcs_path%/}/${archive_name}"
  gcloud storage cp "$upload_src" "$gcs_uri"
  echo "GCS backup uploaded: $gcs_uri"
fi
