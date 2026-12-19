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
set -u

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

FILES_PREFIX="$S3_BUCKET/files"
SET_PREFIX="$S3_BUCKET/sets/$RUN_DATE/$RUN_ID"
RUN_STATUS_URI="$S3_BUCKET/status/runs/$RUN_ID.json"
LATEST_COMPLETE_URI="$S3_BUCKET/status/latest-complete.json"

echo "=== HomeOps PVC Backup Upload - run_id=$RUN_ID date=$RUN_DATE stage_errors=$STAGE_ERRORS ==="
echo "Target files prefix (versioned): $FILES_PREFIX"
echo "Target snapshot set prefix: $SET_PREFIX"

UPLOAD_ERRORS=0
UPLOAD_OK=0
FAILED_UPLOAD_LIST=""

add_failed_item() {
  local item="$1"
  if [ -z "$FAILED_UPLOAD_LIST" ]; then
    FAILED_UPLOAD_LIST="\"$item\""
  else
    FAILED_UPLOAD_LIST="$FAILED_UPLOAD_LIST, \"$item\""
  fi
}

# Isolate staging/sync failures per PVC: never drop healthy PVCs when one mount fails.
for dir in "$PVCS_ROOT"/*/; do
  [ -d "$dir" ] || continue
  name=$(basename "$dir")

  if ! grep -Fxq "$name" "$STAGING_DIR/sync-pvcs.txt"; then
    echo "SKIP: non-DB sync disabled for $name (staging SQLite safety guard)"
    continue
  fi

  exclude_file="$STAGING_DIR/excludes/$name.txt"
  echo "--- Syncing non-DB files for $name ---"

  set --
  if [ -f "$exclude_file" ]; then
    while IFS= read -r pat || [ -n "$pat" ]; do
      [ -n "$pat" ] || continue
      set -- "$@" --exclude "$pat"
    done < "$exclude_file"
  fi

  # Non-destructive sync to stable versioned prefix: never prune/delete and never follow symlinks.
  if aws s3 sync "$dir" "$FILES_PREFIX/$name/" "$@" --no-follow-symlinks --only-show-errors 2>&1; then
    UPLOAD_OK=$((UPLOAD_OK + 1))
  else
    echo "ERROR: Failed to sync $name" >&2
    UPLOAD_ERRORS=$((UPLOAD_ERRORS + 1))
    add_failed_item "$name"
  fi
done

if [ -d "$STAGING_DIR/snapshots" ]; then
  for snap_dir in "$STAGING_DIR/snapshots"/*/; do
    [ -d "$snap_dir" ] || continue
    snap_pvc=$(basename "$snap_dir")
    echo "--- Uploading offline-verified snapshot for $snap_pvc ---"
    if aws s3 cp "$snap_dir" "$SET_PREFIX/snapshots/$snap_pvc/" --recursive --only-show-errors 2>&1; then
      UPLOAD_OK=$((UPLOAD_OK + 1))
    else
      echo "ERROR: Failed to upload staged snapshot for $snap_pvc" >&2
      UPLOAD_ERRORS=$((UPLOAD_ERRORS + 1))
      add_failed_item "snapshot:$snap_pvc"
    fi
  done
fi

TOTAL_ERRORS=$((STAGE_ERRORS + UPLOAD_ERRORS))
if [ "$TOTAL_ERRORS" -eq 0 ] && [ "$UPLOAD_OK" -gt 0 ]; then
  FINAL_STATUS="succeeded"
  FINAL_COMPLETE="true"
  UPLOAD_STATUS="succeeded"
elif [ "$UPLOAD_OK" -gt 0 ]; then
  FINAL_STATUS="partial"
  FINAL_COMPLETE="false"
  if [ "$UPLOAD_ERRORS" -gt 0 ]; then
    UPLOAD_STATUS="partial"
  else
    UPLOAD_STATUS="succeeded"
  fi
else
  FINAL_STATUS="failed"
  FINAL_COMPLETE="false"
  UPLOAD_STATUS="failed"
fi

update_manifest_status() {
  local f_status="$1"
  local f_complete="$2"
  local u_status="$3"
  local u_errors="$4"
  local u_failed="$5"
  local tmp_manifest="$STAGING_DIR/.manifest.final.json.tmp"
  awk \
    -v f_status="$f_status" \
    -v f_complete="$f_complete" \
    -v u_status="$u_status" \
    -v u_errors="$u_errors" \
    -v u_failed="$u_failed" \
    '
    /^  "complete": / { comma = ($0 ~ /,$/ ? "," : ""); print "  \"complete\": " f_complete comma; next }
    /^  "status": / { comma = ($0 ~ /,$/ ? "," : ""); print "  \"status\": \"" f_status "\"" comma; next }
    /^  "upload_errors": / { comma = ($0 ~ /,$/ ? "," : ""); print "  \"upload_errors\": " u_errors comma; next }
    /^  "upload_failed_pvcs": / { comma = ($0 ~ /,$/ ? "," : ""); print "  \"upload_failed_pvcs\": " u_failed comma; next }
    /^  "upload_status": / { comma = ($0 ~ /,$/ ? "," : ""); print "  \"upload_status\": \"" u_status "\"" comma; next }
    { print }
    ' "$STAGING_DIR/manifest.json" > "$tmp_manifest"
  mv "$tmp_manifest" "$STAGING_DIR/manifest.json"
}

FAILED_JSON="[$FAILED_UPLOAD_LIST]"
update_manifest_status "$FINAL_STATUS" "$FINAL_COMPLETE" "$UPLOAD_STATUS" "$UPLOAD_ERRORS" "$FAILED_JSON"

if ! aws s3 cp "$STAGING_DIR/manifest.json" "$SET_PREFIX/manifest.json" --only-show-errors 2>&1; then
  echo "ERROR: Failed to upload manifest.json" >&2
  UPLOAD_ERRORS=$((UPLOAD_ERRORS + 1))
  add_failed_item "manifest.json"
  FAILED_JSON="[$FAILED_UPLOAD_LIST]"
  if [ "$UPLOAD_OK" -gt 0 ]; then
    FINAL_STATUS="partial"
    UPLOAD_STATUS="partial"
  else
    FINAL_STATUS="failed"
    UPLOAD_STATUS="failed"
  fi
  FINAL_COMPLETE="false"
  update_manifest_status "$FINAL_STATUS" "$FINAL_COMPLETE" "$UPLOAD_STATUS" "$UPLOAD_ERRORS" "$FAILED_JSON"
fi

if ! aws s3 cp "$STAGING_DIR/manifest.json" "$RUN_STATUS_URI" --only-show-errors 2>&1; then
  echo "ERROR: Failed to upload run status marker" >&2
  UPLOAD_ERRORS=$((UPLOAD_ERRORS + 1))
fi

TOTAL_ERRORS=$((STAGE_ERRORS + UPLOAD_ERRORS))
if [ "$TOTAL_ERRORS" -eq 0 ] && [ "$FINAL_STATUS" = "succeeded" ]; then
  if ! aws s3 cp "$STAGING_DIR/manifest.json" "$LATEST_COMPLETE_URI" --only-show-errors 2>&1; then
    echo "ERROR: Failed to update latest-complete.json" >&2
    UPLOAD_ERRORS=$((UPLOAD_ERRORS + 1))
  fi
else
  echo "WARN: Leaving latest-complete.json untouched (status=$FINAL_STATUS stage_errors=$STAGE_ERRORS upload_errors=$UPLOAD_ERRORS)"
fi

TOTAL_ERRORS=$((STAGE_ERRORS + UPLOAD_ERRORS))
echo "=== Backup upload finished - status=$FINAL_STATUS stage_errors=$STAGE_ERRORS upload_errors=$UPLOAD_ERRORS ==="
[ "$TOTAL_ERRORS" -eq 0 ]
