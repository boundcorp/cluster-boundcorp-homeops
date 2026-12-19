# HomeOps Consistent PVC & SQLite Backup Plan

> [!IMPORTANT]
> This plan accompanies PR #15 on branch `leewardbound/sqlite-protection-1219`. Do **not** merge, reconcile, deploy, execute backups, or run the isolated restore check until the coordinator / Lee reviews and approves rollout.
>
> PR #14 (`docs/sre-audit/journals/2026-12-18.md`) is kept strictly separate and untouched; historical SRE journal evidence remains immutable. Record a post-rollout verification entry only after rollout and the single isolated restore check complete.

## 1. Root Cause & SQLite/NFSv4.2 Semantics

Live cluster evidence (`backups/pvc-backup-29958240-jlnnd` on 2026-12-17 and both attempts of `backups/pvc-backup-29961120` on 2026-12-19) failed with S3 `BadDigest` on live SQLite WAL files (`frigate.db-wal`, `home-assistant_v2.db-wal`). Even when `backoffLimit: 1` allowed a retry to pass on Dec 17, structural defects remained:

1. **Cross-host `readOnly` WAL & NFSv4.2 locking:** All HomeOps PVCs use `StorageClass/nfs-titan-nvme` (`10.20.30.99:/volume1/k8s`, `mountOptions: [soft, timeo=30, retrans=3]`, defaulting to NFSv4.2 `local_lock=none`) mounted `readOnly: true` in `backups/pvc-backup` (scheduled on `vega`), while writers run across `vega`, `nova`, and `ziti`. SQLite WAL mode uses host-local `mmap()` shared memory (`-shm`), which is not coherent across OS kernels and requires read-write `-shm` access to register read marks. Opening a live WAL database with `?immutable=1` ignores `-wal` and `-shm`, producing stale or torn snapshots.
2. **Dangling symlinks & masked retries:** `aws s3 sync` without `--no-follow-symlinks` exits `2` on dangling symlinks, and `KubeJobFailed` (`kube_job_failed{condition="true"} > 0`) stayed `0` whenever a `backoffLimit: 1` retry succeeded.
3. **Failure visibility & partial protection:** Missing app exporters (`frigate`, `grafana`, `sabnzbd`) must fail explicitly (`status="partial"` / non-zero exit + Prometheus alerts) rather than silently exiting `0`, while healthy PVCs and verified snapshots still upload so one bad PVC does not drop protection for the other 18 mounts.

## 2. Complete PVC & SQLite Store Inventory (`19` mounts / `18` PVCs)

| Mount in `pvc-backup` | PVC (`ns/name`) | Writer Node | Observed DB / Mode | Backup Handling in `pvc_backup.py` |
| --- | --- | --- | --- | --- |
| `home-assistant-config` | `home/home-assistant-config-v1` | `vega` | `home-assistant_v2.db` (`WAL`, 337 MB + `-wal`/`-shm` + 3 `.corrupt.*`) | **App-supported daily export:** stages & offline-verifies newest `backups/Custom_backup_*.tar` (created by HA `recorder/backup.py` `lock_database()`, verified `wal == 0` + `PRAGMA integrity_check`); excludes live/corrupt DB files from raw sync. |
| `radarr-config` | `media/radarr-config` | `ziti` | `radarr.db` + `logs.db` (`WAL`) | **App-supported weekly export:** stages & offline-verifies newest `Backups/scheduled/radarr_backup_*.zip` (`testzip()` + `PRAGMA integrity_check`); excludes live `.db*` from raw sync. |
| `sonarr-config` | `media/sonarr-config` | `ziti` | Active DB in **PostgreSQL** (`pgBackRest`); legacy frozen `sonarr.db*`/`logs.db*` (Feb 8 2026) | **App-supported zip + PGO:** validates newest `sonarr_backup_*.zip` (`config.xml` + `INFO`); excludes legacy `.db*` from raw sync. |
| `jellyfin-config` | `media/jellyfin-config` | `nova` | `data/jellyfin.db` (`WAL`, 121 MB) + legacy `library.db.old*` | **Daily non-root same-node `.backup` CronJob:** `media/jellyfin-backup` (`30 23 * * * America/Los_Angeles`, UID/GID `568:568`, pinned to `nova`, no pruning/deletes, monitored by `JellyfinBackup*` alerts) writes offline-verified snapshots under `backups/<timestamp>/`; `pvc-backup` stages & re-verifies `backups/*/jellyfin.db` (`max_age_hours: 36`) and excludes live `data/*.db*`. |
| `frigate-config` | `home/frigate-config-v1` | `nova` | `frigate.db` (`WAL` + `vec0`, 62 MB + `-wal`/`-shm`), static `backup.db` | **Required exporter (currently missing -> explicit failure):** live `.db*` excluded from raw sync; non-DB configs still protected; missing `backups/frigate-*.db` marks PVC `failed` (`missing_exporter`), sets run `status="partial"`, skips `latest-complete.json`, and exits non-zero to alert. |
| `grafana` | `monitoring/grafana` | `nova` (unpinned) | `grafana.db` (rollback journal `01 01`, 4.9 MB) | **Required exporter (currently missing -> explicit failure):** live `.db*` excluded from raw sync; non-DB configs still protected; missing `backups/grafana-*.db` marks PVC `failed` (`missing_exporter`), sets run `status="partial"`, skips `latest-complete.json`, and exits non-zero to alert. |
| `sabnzbd-config` | `media/sabnzbd-config` | `ziti` (unpinned) | `admin/history1.db` (rollback journal `01 01`, 94 KB) | **Required exporter (currently missing -> explicit failure):** live `.db*` excluded from raw sync; non-DB configs still protected; missing `admin/backups/history1-*.db` marks PVC `failed` (`missing_exporter`), sets run `status="partial"`, skips `latest-complete.json`, and exits non-zero to alert. |
| `syncthing-config` | `backups/syncthing-config` | `nova` | `config/index-v2/{main,folder.*}.db` (`WAL`, rebuildable index cache) | Durable identity/config (`config.xml`, `cert.pem`, `key.pem`, `https-*.pem`) synced directly; `config/index-v2/*.db*` and `config/index-v2/.tmp/*` excluded as rebuildable caches (unexpected DBs elsewhere still fail). |
| `filebrowser-config` | `media/filebrowser-config` | `ziti` | PVC has `settings.json` only (`filebrowser.db` BoltDB is on ephemeral container rootfs) | Synced (`settings.json`). Note: `filebrowser` DB is outside the PVC on ephemeral rootfs. |
| `birdweather-media`, `esphome-config`, `mosquitto-config`, `recipes-media`, `recipes-static`, `satisfactory-backups`, `satisfactory-saved`, `speakr-instance`, `speakr-uploads`, `zwave-js-ui-config` | Various | Various | No SQLite stores (`recipes`/`birdweather`/`speakr` use PostgreSQL; `zwave-js-ui` uses JSONL + `*.lock/`) | Direct non-destructive `aws s3 sync --no-follow-symlinks`; fail-closed scan rejects any unexpected `.db`/`.sqlite`/`-wal`/`-shm` file (disabling sync for that offending PVC only, without dropping healthy PVCs). |

## 3. Verified S3 Bucket Metadata, Bounded Growth, & Retention

Read-only AWS S3 inspection via `Secret/pvc-backup-s3` (`boundcorp-backups-eu-north-1`, `eu-north-1`) verified:
- **Versioning:** `Status: Enabled`
- **Lifecycle Configuration (`retain-noncurrent-backups-30-days`, `Status: Enabled`, bucket-wide `Prefix: ""`):**
  - `NoncurrentVersionExpiration`: `NoncurrentDays: 30`
  - `AbortIncompleteMultipartUpload`: `DaysAfterInitiation: 7`

To prevent ~5–9 GiB/day of unpruned current-version object duplication while never running `--delete`:
- **Non-DB PVC files (`files/<pvc>/`):** `aws s3 sync --no-follow-symlinks` syncs to the stable versioned prefix `s3://boundcorp-backups-eu-north-1/homeops-backup-nfs/files/<pvc>/`. Unchanged files (e.g., ~5+ GiB of static Jellyfin metadata/artwork, `birdweather-media`, `speakr-uploads`, `esphome-config`) are skipped by `aws s3 sync`; modified files create a new object version while AWS S3 automatically expires noncurrent versions after 30 days. Deleted local files are never deleted on S3, and legacy `<pvc>/` folders remain untouched.
- **Dated verified SQLite/app snapshots (`sets/<YYYY-MM-DD>/<RUN_ID>/`):**
  - `sets/<YYYY-MM-DD>/<RUN_ID>/snapshots/<pvc>/` — offline-verified DB snapshots only (~658 MB/day vs ~5–9 GiB/day for all files).
  - `sets/<YYYY-MM-DD>/<RUN_ID>/manifest.json` — finalized **after** uploads complete with SHA-256, byte size, `PRAGMA integrity_check`, `PRAGMA quick_check`, schema table names/counts only, and exact `status` (`succeeded`, `partial`, or `failed`), `complete` (`true`/`false`), `staging_status`, `upload_status`, `upload_errors`, and `upload_failed_pvcs`.
- **Status markers:**
  - `status/runs/<RUN_ID>.json` — finalized per-attempt manifest uploaded even on partial/failed runs (never reports `succeeded` when staging or upload errors occurred).
  - `status/latest-complete.json` — updated **only** when `stage_errors == 0`, `upload_errors == 0`, `status == "succeeded"`, and manifest/run-status uploads succeeded.
- **Resource bounds:** `staging` `emptyDir.sizeLimit: 4Gi`, `tmp` `emptyDir.sizeLimit: 2Gi` (`TMPDIR=/tmp`), container CPU/memory limits, `concurrencyPolicy: Forbid`, `startingDeadlineSeconds: 600`, `activeDeadlineSeconds: 3600`, `backoffLimit: 1`. (Optional future lifecycle expiration on `sets/` prefix requires separate Lee approval.)

## 4. App-Supported Integration Blockers for Frigate, Grafana, & SABnzbd (Deploy Gated)

No app-supported DB snapshot exporter mechanism could be proven safe without live app/credential/node-placement changes, so no unsafe raw DB/WAL copies, `immutable=1` NFS tricks, or unapproved exporters are deployed:

1. **Frigate (`home/frigate`, `frigate.db`, WAL + `vec0` on `nova` `nfs-titan-nvme`):**
   - **Precise blocker:** Frigate `0.18.2` has no HTTP database snapshot/backup API. It runs `SqliteVecQueueDatabase` (WAL mode + `sqlite-vec` `vec0` extension) over NFSv4.2 (`local_lock=none`), where `frigate.db` + `-wal`/`-shm` require Frigate's in-process write queue/checkpointing; additionally `python:3.12.8-alpine3.21` lacks `vec0` for `PRAGMA integrity_check` on `vec0` virtual tables.
   - **Safe path forward (gated):** Add an in-process authenticated backup endpoint or periodic `SqliteVecQueueDatabase` `.backup()` task in Frigate (or a `nova`-pinned RW exporter using `ghcr.io/blakeblackshear/frigate:0.18.2` with `vec0` loaded and matching offline verification).
2. **Grafana (`monitoring/grafana`, `grafana.db`, rollback journal on `nfs-titan-nvme`):**
   - **Precise blocker:** Grafana has no HTTP API to export `grafana.db` (dashboard/datasource JSON APIs omit users and encrypted datasource credentials and would require provisioning an Admin API token/secret). Additionally, `monitoring/grafana` HelmRelease has no `nodeSelector` (`grafana` can schedule on `nova` or `ziti`), and `nfs-titan-nvme` uses `local_lock=none`, so an unpinned external `.backup` pod is unsafe across hosts.
   - **Safe path forward (gated):** Either migrate Grafana to HomeOps PostgreSQL (`pgBackRest`), or pin `monitoring/grafana` to a single node (or `podAffinity` co-locate a `472:472` RW `sqlite3 .backup` CronJob) after validating same-node NFSv4.2 rollback-journal locking.
3. **SABnzbd (`media/sabnzbd`, `admin/history1.db`, rollback journal on `nfs-titan-nvme`):**
   - **Precise blocker:** SABnzbd's `mode=config&name=create_backup` API backs up only `sabnzbd.ini`, not `admin/history1.db`. Furthermore, `media/sabnzbd` HelmRelease has no `nodeSelector` and runs on `nfs-titan-nvme` (`local_lock=none`), so an unpinned external `.backup` pod is unsafe.
   - **Safe path forward (gated):** Pin `media/sabnzbd` to a node (or `podAffinity` co-locate a `568:568` RW `sqlite3 .backup` CronJob) after validating same-node NFSv4.2 rollback-journal locking.

Until these 3 exporters are implemented/approved (or explicitly waived from `pvc-backup` scope by Lee), `pvc-backup` remains gated from clean `status="succeeded"` runs: it protects the other 16 PVCs + 4 verified SQLite/app snapshots (`home-assistant-config`, `jellyfin-config`, `radarr-config`, `sonarr-config`) while failing loudly with `status="partial"`, exit `1`, and firing `PvcBackupPodFailed` / `PvcBackupJobFailed` / `PvcBackupStale`.

## 5. Safe Deployment Sequencing, Isolated Restore Check, & Rollback Plan

### Safe Deployment Sequencing (ONLY after Lee / coordinator approval)
1. **Gate check:** Confirm with Lee whether to (a) deploy safe Frigate/Grafana/SABnzbd exporters first before turning `pvc-backup` green, or (b) proceed with rollout expecting `pvc-backup` to protect the 16 healthy datasets while alerting on the 3 missing exporters.
2. **Merge PR #15** (`leewardbound/sqlite-protection-1219` -> `main`) and wait for Flux reconciliation (`cluster-apps`).
3. **Verify resources & alerts:** Confirm `CronJob/jellyfin-backup` (`media`), `PrometheusRule/jellyfin-backup-alerts` (`media`), `CronJob/pvc-backup` (`backups`), `ConfigMap/pvc-backup-scripts` (`backups`), and `PrometheusRule/homeops-backup-alerts` (`backups`) reconciled cleanly.
4. **Seed daily `jellyfin-backup` first:** Run one manual `jellyfin-backup` job (`kubectl --context home -n media create job --from=cronjob/jellyfin-backup jellyfin-backup-seed-<ts>`) so a fresh (<36h) verified `jellyfin.db` snapshot exists before `pvc-backup` runs.
5. **Run ONE bounded `pvc-backup` job:** Trigger one manual `pvc-backup` job, verify `files/<pvc>/` and `sets/<date>/<run_id>/` uploads, confirm `manifest.json` accurately records `status` (`succeeded` if all 3 exporters landed, `partial` otherwise), and confirm `latest-complete.json` is updated **only** on `status="succeeded"`.

### One Isolated Restore Check (no TTL / no autodeletion)
1. Select one completed dated `SET_PREFIX` and `SNAPSHOT_RELPATH` (e.g., `snapshots/home-assistant-config/Custom_backup_*.tar`) from `manifest.json`.
2. Run `kubernetes/apps/backups/restore-check/job-template.yaml` (which omits `ttlSecondsAfterFinished` and mounts no live PVCs) or `restore_verify.py` into a private `0700` scratch directory (`--allow-partial` only if deliberately testing a healthy snapshot from a `partial` set).
3. Verify `restore-check-report.json` shows `sha256_matched: true`, `bytes_matched: true`, `integrity_check: "ok"`, `quick_check: "ok"`, and schema table names + counts only.
4. **Retain the restored scratch artifacts** (zero autodeletion / no TTL) until Lee approves cleanup.

### Rollback Plan
1. `git revert <merge-commit>` on `main` and push; Flux reconciles `backups` and `media/jellyfin` back to prior state.
2. Because no `--delete` or S3 pruning is performed, rollback never removes existing S3 backup data.
