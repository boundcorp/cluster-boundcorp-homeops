# HomeOps Consistent PVC & SQLite Backup Plan

> [!IMPORTANT]
> This plan accompanies the PR on branch `leewardbound/sqlite-protection-1219`. Do **not** merge, reconcile, deploy, execute backups, or run the isolated restore check until the coordinator / Lee reviews and approves rollout.
>
> PR #14 (`docs/sre-audit/journals/2026-12-18.md`) is kept strictly separate and untouched; historical SRE journal evidence remains immutable. Record a post-rollout verification entry only after rollout and the single isolated restore check complete.

## 1. Root Cause & SQLite/NFSv4.2 Semantics

Live cluster evidence (`backups/pvc-backup-29958240-jlnnd` on 2026-12-17 and both attempts of `backups/pvc-backup-29961120` on 2026-12-19) failed with S3 `BadDigest` on live SQLite WAL files (`frigate.db-wal`, `home-assistant_v2.db-wal`). Even when `backoffLimit: 1` allowed a retry to pass on Dec 17, two structural defects remained:

1. **Cross-host `readOnly` WAL inconsistency:** All HomeOps PVCs are NFSv4.2 (`vers=4.2,soft,timeo=30,retrans=3,local_lock=none`) mounted `readOnly: true` in `backups/pvc-backup` (scheduled on `vega`), while writers run across `vega`, `nova`, and `ziti`. SQLite WAL mode uses host-local `mmap()` shared memory (`-shm`), which is not coherent across OS kernels and requires read-write `-shm` access to register read marks. Opening a live WAL database with `?immutable=1` ignores `-wal` and `-shm`, producing stale or torn snapshots.
2. **Destructive sync & masked retries:** `aws s3 sync --delete` wrote to mutable prefixes (`s3://boundcorp-backups-eu-north-1/homeops-backup-nfs/<pvc>/`) without verified S3 bucket versioning/retention, and `KubeJobFailed` (`kube_job_failed > 0`) stayed `0` whenever a `backoffLimit: 1` retry succeeded.

## 2. Complete PVC & SQLite Store Inventory (`19` mounts / `18` PVCs)

| Mount in `pvc-backup` | PVC (`ns/name`) | Writer Node | Observed DB / Mode | Backup Handling in `pvc_backup.py` |
| --- | --- | --- | --- | --- |
| `home-assistant-config` | `home/home-assistant-config-v1` | `vega` | `home-assistant_v2.db` (`WAL`, 337 MB + `-wal`/`-shm` + 3 `.corrupt.*`) | **App-supported daily export:** stages & offline-verifies newest `/config/backups/Custom_backup_*.tar` (created by HA `recorder/backup.py` `lock_database()`, verified `wal == 0` + `PRAGMA integrity_check`); excludes live/corrupt DB files from raw sync. |
| `radarr-config` | `media/radarr-config` | `ziti` | `radarr.db` + `logs.db` (`WAL`) | **App-supported weekly export:** stages & offline-verifies newest `/config/Backups/scheduled/radarr_backup_*.zip` (`testzip()` + `PRAGMA integrity_check`); excludes live `.db*` from raw sync. |
| `sonarr-config` | `media/sonarr-config` | `ziti` | Active DB in **PostgreSQL** (`pgBackRest`); legacy frozen `sonarr.db*`/`logs.db*` (Feb 8 2026) | **App-supported zip + PGO:** validates newest `sonarr_backup_*.zip` (`config.xml` + `INFO`); excludes legacy `.db*` from raw sync. |
| `jellyfin-config` | `media/jellyfin-config` | `nova` | `data/jellyfin.db` (`WAL`, 121 MB) + legacy `library.db.old*` | **Same-node `.backup` CronJob:** `media/jellyfin-backup` pinned to `nova` with digest-pinned `python:3.12.8-alpine3.21` + offline `PRAGMA integrity_check`; `pvc-backup` stages & re-verifies `/config/backups/<date>/jellyfin.db` and excludes live `data/*.db*`. (Note: `jellyfin` sets `DOTNET_SYSTEM_IO_DISABLEFILELOCKING=true`.) |
| `frigate-config` | `home/frigate-config-v1` | `nova` | `frigate.db` (`WAL` + `vec0`, 62 MB + `-wal`/`-shm`), static `backup.db` | **App integration required:** Frigate 0.18.2 has no DB backup API. Live `.db*` excluded from raw sync (no fallback raw copy); auto-ingests `/data/backups/frigate-*.db` once app exporter is added; records `app_integration_required` in `manifest.json`. |
| `grafana` | `monitoring/grafana` | `nova` | `grafana.db` (rollback journal `01 01`, 4.9 MB) | **App integration required:** Live `.db*` excluded from raw sync; auto-ingests `backups/grafana-*.db` once Grafana API or `nova`-pinned `.backup` exporter is added. |
| `sabnzbd-config` | `media/sabnzbd-config` | `ziti` | `admin/history1.db` (rollback journal `01 01`, 94 KB) | **App integration required:** Live `.db*` excluded from raw sync; auto-ingests `admin/backups/history1-*.db` once `ziti`-pinned `.backup` exporter is added. |
| `syncthing-config` | `backups/syncthing-config` | `nova` | `config/index-v2/{main,folder.*}.db` (`WAL`, rebuildable index cache) | Durable identity/config (`config.xml`, `cert.pem`, `key.pem`, `https-*.pem`) synced directly; `index-v2/*.db*` excluded from raw sync. |
| `filebrowser-config` | `media/filebrowser-config` | `ziti` | PVC has `settings.json` only (`filebrowser.db` BoltDB is on ephemeral container rootfs) | Synced (`settings.json`). Note: `filebrowser` is an unmapped orphan whose DB is outside the PVC. |
| `birdweather-media`, `esphome-config`, `mosquitto-config`, `recipes-media`, `recipes-static`, `satisfactory-backups`, `satisfactory-saved`, `speakr-instance`, `speakr-uploads`, `zwave-js-ui-config` | Various | Various | No SQLite stores (`recipes`/`birdweather`/`speakr` use PostgreSQL; `zwave-js-ui` uses JSONL + `*.lock/`) | Direct non-destructive `aws s3 sync`; fail-closed scan rejects any unexpected `.db`/`.sqlite`/`-wal`/`-shm` file. |

## 3. Target Paths, Retention, Location Authorization, & Bounded Spend

- **Destination bucket & prefix:** `s3://boundcorp-backups-eu-north-1/homeops-backup-nfs` (`eu-north-1`), using existing `Secret/pvc-backup-s3` (`${SECRET_VOLSYNC_AWS_ACCESS_KEY_ID}` / `${SECRET_VOLSYNC_AWS_SECRET_ACCESS_KEY}`). No new credentials are provisioned or migrated.
- **Dated non-destructive sets (no `--delete`, no pruning):**
  - `sets/<YYYY-MM-DD>/<UTC_TIMESTAMP>-<POD_NAME>/files/<pvc>/` — non-DB config & media files
  - `sets/<YYYY-MM-DD>/<UTC_TIMESTAMP>-<POD_NAME>/snapshots/<pvc>/` — offline-verified DB snapshots/archives
  - `sets/<YYYY-MM-DD>/<UTC_TIMESTAMP>-<POD_NAME>/manifest.json` — SHA-256, byte size, `PRAGMA integrity_check`, `PRAGMA quick_check`, schema table names & counts (no row contents/PII)
  - `status/runs/<RUN_ID>.json` — per-attempt status (uploaded even on failure)
  - `status/latest-complete.json` — updated only when `errors == 0`
- **Bounded spend:** Staging only the latest verified HA `.tar` per dated set avoids re-uploading all 8 rolling `.tar` files (~3.5 GiB saved/day), bounding one scheduled cycle to ~10 GiB and one isolated restore check to a single selected artifact (~534 MB for HA, ~121 MB for Jellyfin, or ~1.6 MB for Radarr). `concurrencyPolicy: Forbid`, `startingDeadlineSeconds: 600`, `activeDeadlineSeconds: 3600`, and `backoffLimit: 1` prevent runaway duplicate jobs; `.stage-failed` skips bulk S3 sync so failed preflight runs do not waste upload bandwidth.

## 4. Proposed Application-Side Integrations (Separate Follow-Up / Approval)

No live DB mutations, checkpoints, quiesces, or unsafe openings are performed:
1. **Frigate (`home/frigate`):** Add an authenticated backup endpoint or periodic in-process `SqliteVecQueueDatabase` `.backup()` task (or co-located `nova` sidecar using `ghcr.io/blakeblackshear/frigate:0.18.2` with `/usr/local/lib/vec0`) writing offline-verified snapshots to `/data/backups/frigate-YYYYMMDDTHHMMSSZ.db` (retaining 7 days locally). `pvc_backup.py` will automatically pick them up once present.
2. **Grafana (`monitoring/grafana`):** Either provision a read-only Grafana API export token (requires explicit credential authorization) or add a `nova`-pinned CronJob running `sqlite3 .backup` on rollback-journal `/var/lib/grafana/grafana.db` into `/var/lib/grafana/backups/grafana-YYYYMMDDTHHMMSSZ.db` with offline `PRAGMA integrity_check`.
3. **SABnzbd (`media/sabnzbd`):** Add a `ziti`-pinned CronJob running `sqlite3 .backup` on rollback-journal `/config/admin/history1.db` into `/config/admin/backups/history1-YYYYMMDDTHHMMSSZ.db` with offline `PRAGMA integrity_check`.
4. **Radarr (`media/radarr`):** Optionally reduce Radarr UI `BackupInterval` from 7 days to 1 day (or wire an API-key secret for `POST /api/v3/command` `{"name":"Backup"}`).

## 5. Safe Deployment, Isolated Restore Check, & Rollback Plan

### Deployment Steps (only after coordinator / Lee approval)
1. Confirm blockers in Section 6 are cleared (or accepted by Lee).
2. Merge PR on `leewardbound/sqlite-protection-1219` to `main` and wait for Flux `cluster-apps` reconciliation (~30m or `flux reconcile ks cluster-apps -n flux-system --with-source`).
3. Verify `CronJob/pvc-backup` (`backups`), `ConfigMap/pvc-backup-scripts` (`backups`), `PrometheusRule/homeops-backup-alerts` (`backups`), and `CronJob/jellyfin-backup` (`media`) updated cleanly via `kubectl get`.
4. Trigger **one** bounded manual backup run (`kubectl --context home -n backups create job --from=cronjob/pvc-backup pvc-backup-verify-$(date +%s)`), observe pod logs, confirm `errors=0`, inspect `manifest.json`, and verify `PvcBackupPodFailed` / `PvcBackupJobFailed` alerts remain clear (or fire on injected test failure).

### One Isolated Restore Check (only after a completed backup set exists)
1. Select one completed dated `SET_PREFIX` and `SNAPSHOT_RELPATH` (e.g., `home-assistant-config` `Custom_backup_*.tar`) from `manifest.json`.
2. Instantiate an isolated one-shot Job from `kubernetes/apps/backups/restore-check/job-template.yaml` (no live PVC mounts, no connection to Home Assistant/Radarr/Jellyfin) — or run `restore_verify.py` into a private `0700` scratch directory on `devbox`.
3. Confirm `restore-check-report.json` reports `sha256_matched: true`, `bytes_matched: true`, `integrity_check: "ok"`, `quick_check: "ok"`, and schema table names + counts only (zero row contents/PII).
4. **Keep the restored scratch data** (no deletes) until the owner approves cleanup.
5. After verified rollout + isolated restore check, record a new follow-up journal entry in `docs/sre-audit/journals/` without editing `2026-12-18.md`.

### Rollback Plan
1. `git revert <merge-commit>` on `main` and push (Flux reconciles `pvc-backup-cronjob.yaml`, `kustomization.yaml`, `prometheusrule.yaml`, and `jellyfin-backup.yaml` back to prior state).
2. Because all uploads use non-destructive `sets/<date>/<run_id>/` prefixes without `--delete`, rolling back never removes or corrupts existing S3 backup sets.

## 6. Acceptance Criteria & Precise Blockers

- **Acceptance criteria:**
  - `tests/test_pvc_backup.py` passes (concurrent WAL writer, corrupt/truncated snapshots, path traversal, retry/timeout dated sets, retained existing data, isolated restore check without PII).
  - `kubectl kustomize kubernetes/apps/backups` and `kubectl kustomize kubernetes/apps/media/jellyfin/app` render cleanly.
  - One live manual `pvc-backup` run succeeds with `errors=0`, produces `manifest.json` + `status/latest-complete.json`, and zero `--delete` calls.
  - One isolated `restore_verify.py` check passes SHA-256, byte size, and offline `PRAGMA integrity_check`.
- **Precise blockers before production reliance:**
  1. **Coordinator / Lee review & merge approval** required before any cluster deployment, manual backup job, or restore check runs.
  2. **S3 bucket versioning & lifecycle retention** on `s3://boundcorp-backups-eu-north-1` remain `unknown` until verified with Lee/AWS owner (required to protect against external deletions and manage long-term dated-set growth).
  3. **Frigate, Grafana, & SABnzbd DB exports** are not yet emitted by those apps; until the Section 4 application-side integrations are approved and deployed, `pvc-backup` protects their non-DB configs and marks their live SQLite files `app_integration_required` (preventing `BadDigest` crashes and corrupt raw uploads, but leaving those 3 DBs unexported until app integration lands).
