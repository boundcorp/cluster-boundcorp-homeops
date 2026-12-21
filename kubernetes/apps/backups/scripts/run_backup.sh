#!/usr/bin/env bash
set -euo pipefail

# Avoid dollar-brace syntax anywhere in this file so Flux postBuild envsubst
# never alters shell parameter expansions when syncing kubernetes/apps/.
set +u
[ -n "$PVCS_ROOT" ] || PVCS_ROOT=/pvcs
[ -n "$STAGING_DIR" ] || STAGING_DIR=/staging
[ -n "$S3_BUCKET" ] || S3_BUCKET=""
[ -n "$RUN_DATE" ] || RUN_DATE=""
[ -n "$RUN_ID" ] || RUN_ID=""
[ -n "$STAGE_ERRORS" ] || STAGE_ERRORS=0
[ -n "$HOME" ] || HOME=/tmp
set -u
export HOME

if [ -f "$STAGING_DIR/run.env" ]; then
  # shellcheck disable=SC1091
  . "$STAGING_DIR/run.env"
fi

if [ -z "$S3_BUCKET" ] || [ -z "$RUN_DATE" ] || [ -z "$RUN_ID" ]; then
  echo "ERROR: S3_BUCKET, RUN_DATE, and RUN_ID must be set" >&2
  exit 2
fi

if [ ! -f "$STAGING_DIR/manifest.json" ] || [ ! -f "$STAGING_DIR/sync-pvcs.txt" ]; then
  echo "ERROR: Missing staged manifest.json or sync-pvcs.txt in $STAGING_DIR" >&2
  exit 2
fi

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
if [ -x /var/lang/bin/python3 ]; then
  PYTHON_BIN=/var/lang/bin/python3
elif command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN=$(command -v python3)
elif [ -x /usr/bin/python3 ]; then
  PYTHON_BIN=/usr/bin/python3
else
  echo "ERROR: python3 not found" >&2
  exit 2
fi

echo "=== HomeOps PVC Backup Upload - run_id=$RUN_ID date=$RUN_DATE stage_errors=$STAGE_ERRORS ==="
exec "$PYTHON_BIN" "$SCRIPT_DIR/s3_upload.py" \
  --pvcs-root "$PVCS_ROOT" \
  --staging-dir "$STAGING_DIR" \
  --s3-bucket "$S3_BUCKET" \
  --run-date "$RUN_DATE" \
  --run-id "$RUN_ID" \
  --stage-errors "$STAGE_ERRORS"
