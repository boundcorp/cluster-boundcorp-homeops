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
set -u

if [ -f "$STAGING_DIR/run.env" ]; then
  # shellcheck disable=SC1091
  . "$STAGING_DIR/run.env"
fi

if [ -z "$S3_BUCKET" ] || [ -z "$RUN_DATE" ] || [ -z "$RUN_ID" ]; then
  echo "ERROR: S3_BUCKET, RUN_DATE, and RUN_ID must be set" >&2
  exit 2
fi

SET_PREFIX="$S3_BUCKET/sets/$RUN_DATE/$RUN_ID"
RUN_STATUS_URI="$S3_BUCKET/status/runs/$RUN_ID.json"
LATEST_COMPLETE_URI="$S3_BUCKET/status/latest-complete.json"

echo "=== HomeOps PVC Backup Upload - run_id=$RUN_ID date=$RUN_DATE ==="
echo "Target set prefix: $SET_PREFIX"

ERRORS=0
if [ -f "$STAGING_DIR/.stage-failed" ]; then
  echo "ERROR: Staging verification failed; skipping bulk PVC sync to preserve bounded upload spend."
  ERRORS=$((ERRORS + 1))
else
  for dir in "$PVCS_ROOT"/*/; do
    [ -d "$dir" ] || continue
    name=$(basename "$dir")
    exclude_file="$STAGING_DIR/excludes/$name.txt"
    echo "--- Syncing non-DB files for $name ---"

    set --
    if [ -f "$exclude_file" ]; then
      while IFS= read -r pat || [ -n "$pat" ]; do
        [ -n "$pat" ] || continue
        set -- "$@" --exclude "$pat"
      done < "$exclude_file"
    fi

    # Non-destructive dated sync: never prune or remove remote objects.
    if ! aws s3 sync "$dir" "$SET_PREFIX/files/$name/" "$@" --only-show-errors 2>&1; then
      echo "ERROR: Failed to sync $name"
      ERRORS=$((ERRORS + 1))
    fi
  done

  if [ -d "$STAGING_DIR/snapshots" ]; then
    echo "--- Uploading offline-verified SQLite/app snapshots ---"
    if ! aws s3 cp "$STAGING_DIR/snapshots" "$SET_PREFIX/snapshots" --recursive --only-show-errors 2>&1; then
      echo "ERROR: Failed to upload staged snapshots"
      ERRORS=$((ERRORS + 1))
    fi
  fi
fi

if [ -f "$STAGING_DIR/manifest.json" ]; then
  if ! aws s3 cp "$STAGING_DIR/manifest.json" "$SET_PREFIX/manifest.json" --only-show-errors 2>&1; then
    echo "ERROR: Failed to upload manifest.json"
    ERRORS=$((ERRORS + 1))
  fi
  if ! aws s3 cp "$STAGING_DIR/manifest.json" "$RUN_STATUS_URI" --only-show-errors 2>&1; then
    echo "ERROR: Failed to upload run status marker"
    ERRORS=$((ERRORS + 1))
  fi
fi

if [ "$ERRORS" -eq 0 ] && [ -f "$STAGING_DIR/manifest.json" ]; then
  if ! aws s3 cp "$STAGING_DIR/manifest.json" "$LATEST_COMPLETE_URI" --only-show-errors 2>&1; then
    echo "ERROR: Failed to update latest-complete.json"
    ERRORS=$((ERRORS + 1))
  fi
fi

echo "=== Backup upload finished - errors=$ERRORS ==="
[ "$ERRORS" -eq 0 ]
