# Boundcorp HomeOps weekly SRE review

## `$TARGET`

The Boundcorp HomeOps k3s homelab: one control-plane node (`enterprise`), worker nodes (`ziti`, `vega`, `nova`), Titan NFS storage, the Cilium/NetBird network path, Flux-managed Kubernetes workloads, persistent data, PostgreSQL, backups, and observability.

- Project timezone: `America/Los_Angeles`.
- Kubernetes access: `KUBECONFIG="$HOME/.kube/clusters/home" kubectl …` (also configured by `.envrc`).
- Kubernetes writes are prohibited during this review. This repository is Flux/GitOps-managed; remediation must be separately authorized and performed through Git.
- SSH transport reaches the homelab network from this environment. Titan supports read-only SSH as `admin` at `10.20.30.99` when the separately managed approved identity is available; direct Kubernetes-node SSH still requires a separately configured, non-interactive identity. Do not place identity paths, credentials, or keys in this document or a journal.

## `$CADENCE`

Weekly, with a rolling seven-day lookback, after the Sunday 02:00 local PostgreSQL full backup has completed. Journal dates and timestamps use `America/Los_Angeles`.

## `$SUBAGENT_MODEL`

`5.6-luna`

Every live investigation must request this model explicitly and launch independent units concurrently. If the runtime cannot provide it, record the constraint rather than silently substituting another model.

## `$RESOURCES`

At the start of every live review, enumerate dynamic membership. Dispatch one investigation for every discovered workload controller, logical database, backup workflow, Bound PVC, and node. A resource-group result does not replace examination of its members.

| Unit | Membership / evidence source | Required review checks |
|---|---|---|
| Kubernetes control plane and Flux | Control-plane node `enterprise`; `kube-system`; Flux `GitRepository`, `Kustomization`, and `HelmRelease` objects | API-server, scheduler, controller-manager, etcd, k3s service, node pressure, failed reconciliation, stuck releases, pending resources, recent events, and control-plane metrics. `enterprise` being cordoned must be compared to its taints/scheduling intent, not automatically marked unhealthy. |
| Each node | `enterprise`, `ziti`, `vega`, `nova` | Kubernetes Ready/pressure/taint/cordon state; kubelet/Cilium/CSI/NetBird DaemonSet readiness; CPU/memory/disk/network saturation; kernel and storage errors; SMART/NVMe/RAID status; OS/update state; and node-specific workload impact. |
| Every Kubernetes workload | Every `Deployment`, `StatefulSet`, `DaemonSet`, `Job`, and `CronJob` from `kubectl get deploy,statefulset,daemonset,job,cronjob -A`; terminal Jobs are recorded with their completion result before exclusion | Desired/current/available replicas, pod readiness, restart/OOM history, pending/failed pods, warning events, deployment generation, CronJob freshness/history, resource requests/limits, and relevant application metrics/logs. A deliberately scaled-to-zero workload must have its intent confirmed from GitOps configuration before it is not treated as degraded. |
| Network and service exposure | Cilium, Hubble, CoreDNS, ingress-nginx, Cloudflared, external-dns, k8s-gateway, NetBird, Cilium L2 resources, Services/EndpointSlices/Ingresses/Certificates | Network-policy and CNI health, node-to-node reachability, ingress/endpoints, DNS, certificate validity, tunnel health, external DNS reconciliation, load-balancer availability, and dependency correlation for user-facing workloads. |
| Titan NFS and CSI | Titan at `10.20.30.99`; NFS exports `/volume1/k8s` (`nfs-titan-nvme`) and `/volume2/k8s-hdd` (`nfs-titan-hdd`); CSI NFS controller and node DaemonSet | Export reachability, CSI node/controller readiness, mount errors/timeouts/staleness, per-share capacity/inodes/latency, RAID/filesystem and disk health, NAS system logs, snapshots/replication, and impact on every NFS-backed workload. NFS’s `soft` mount option requires particular attention to I/O error evidence. |
| Every PVC/PV | Every Bound claim/PV from `kubectl get pvc,pv -A`; presently all sampled claims use `nfs-titan-nvme` or `nfs-titan-hdd` | Bound state, StorageClass/share/path, actual capacity and inode use at Titan, growth, mount errors, reclaim behavior, workload/data classification, backup mapping, newest backup and restore proof. A Bound claim and its requested size do not prove free space, quota enforcement, or backup validity. |
| PGO control plane and shared PostgreSQL | `database/pgo`, `database/postgres`; logical databases `postgres`, `recipes`, `sonarr`, `birdweather`, `immich`, `speakr`; PgBouncer and pgMonitor exporter | Operator/CR conditions, primary and PgBouncer availability, PostgreSQL/Patroni health, connection pressure, database size/growth, locks/long transactions, WAL/archive state, query availability without sensitive results, exporter health, and storage pressure. Each logical database is a distinct investigation unit. |
| PostgreSQL backup repository | `database/postgres` pgBackRest repository in object storage and generated full/incremental backup CronJobs | Repository status, newest full/incremental backup age, archive continuity, schedule/job outcomes, retention, destination availability, and approved isolated restore evidence. `pgbackrest info` is repository metadata, not a recovery proof. |
| Non-PGO backups | Every backup-related CronJob/Job, initially `backups/pvc-backup`, `database/immich-library-backup`, and `media/jellyfin-backup` | Last schedule, success/failure, job logs without secrets, destination freshness/content/size, source-to-backup mapping, and isolated restore evidence. Identify data-bearing PVCs with no mapped backup. |
| Capacity and hardware | Every node plus Titan NFS NVMe/HDD pools, Kubernetes capacity and scheduling metrics | CPU/memory/disk/network headroom, disk I/O/latency/errors, filesystem/inode capacity, RAID/degradation, thermal/fan/power signals where exposed, pod scheduling headroom, and trend direction. |
| Prometheus, Grafana, Alertmanager, and logs | Prometheus/Alertmanager in `monitoring`, Grafana, Loki, Vector, node-problem-detector, node-exporter configuration, kube-state-metrics, application scrape objects, dashboards, rules | Active target/scrape/rule health; Prometheus storage/retention; Alertmanager active/silenced alerts; Grafana datasource, provisioning, and panel-query health; log ingestion/queryability; and dashboard coverage. Map every active service to Kubernetes/node metrics and, when it exposes application metrics, to a healthy scrape and useful dashboard/panel. An unmatched service is an observability gap, not a healthy service. |
| Alert history and quality | `#home` in the `boundcorp` Slack archive, Alertmanager and PrometheusRules | Retrieve firing/resolved pairs for the rolling week; inspect active/silenced alerts, repeated symptoms, alert duration, missing resolves, noisy rules, dashboard links, and scrape state during alerts. Retrieve a full Slack thread for every message with `thread_ts`. |

## `$EXTRA_INSTRUCTIONS`

### Evidence collection

All commands are read-only. Do not run `kubectl apply`, `helm install`, `helm upgrade`, reconciliation, restarts, package installation, storage commands with mutation, or restores during a review.

```sh
# Cluster, dynamic workload, Flux, storage, and recent-event inventory
KUBECONFIG="$HOME/.kube/clusters/home" kubectl get nodes,deploy,statefulset,daemonset,job,cronjob,pod -A -o wide
KUBECONFIG="$HOME/.kube/clusters/home" kubectl get events -A --sort-by=.lastTimestamp
KUBECONFIG="$HOME/.kube/clusters/home" kubectl get gitrepositories,kustomizations,helmreleases -A
KUBECONFIG="$HOME/.kube/clusters/home" kubectl get postgresclusters,pvc,pv -A -o wide

# PGO health and backup metadata (actual pod name is dynamically discovered).
KUBECONFIG="$HOME/.kube/clusters/home" kubectl get postgresclusters -A -o json
KUBECONFIG="$HOME/.kube/clusters/home" kubectl -n database exec <postgres-pod> -c database -- pgbackrest info --output=json

# Prometheus scrape state and observability inventory.
KUBECONFIG="$HOME/.kube/clusters/home" kubectl get configmap -A -l grafana_dashboard=1
KUBECONFIG="$HOME/.kube/clusters/home" kubectl get servicemonitor,podmonitor,probe,prometheusrule -A
KUBECONFIG="$HOME/.kube/clusters/home" kubectl -n monitoring exec <prometheus-pod> -c prometheus -- wget -qO- 'http://localhost:9090/api/v1/targets?state=active'
```

### SSH evidence and access limitation

Use the approved SSH identity and host aliases when they are available. Collect only necessary operational evidence, for example filesystem/inode capacity, RAID state, `smartctl`/`nvme` health, kernel storage/network errors, service status, and device error counters.

At access verification (2026-08-12T10:54:52-07:00), a separately managed identity successfully reached Titan as `admin` at `10.20.30.99`. Direct Kubernetes-node SSH remains unverified: the documented `setup` account on `enterprise` rejected the current identity and its tested key. Titan SMART exists but requires privileged access; passwordless privilege was not available, so physical-drive SMART health remains **unknown**. The live review must name any continuing missing access and its risk; it must not guess users or record private-key material.

### Backup validity standard

- Successful CronJob completion and `pgbackrest info` establish only job/repository metadata health.
- A backup is **recoverability-verified** only after a documented restore to an isolated, disposable target succeeds and the restored service/data integrity is safely checked.
- Never run a restore test against production, overwrite a PVC, alter an object store, or create test infrastructure without separate explicit authorization.
- For every PVC, record its source workload/data class, Titan share/path, actual usage, backup mapping, newest successful backup, off-host/copy status, and restore proof. Do not infer coverage from a PVC name, scheduled CronJob, or NFS availability.

### Alert-history query

Alertmanager is configured to route to `#home`. Use the local archive and do not include raw private messages, credentials, tokens, connection strings, database contents, object keys, or unnecessary hardware identifiers in journals.

```sh
slack-history-db sql 'SELECT m.timestamp, m.thread_ts, json_extract(m.blocks, "$.attachments[0].title"), json_extract(m.blocks, "$.attachments[0].text") FROM messages m JOIN channels c ON c.id=m.channel_id AND c.workspace=m.workspace WHERE m.workspace="boundcorp" AND c.name="home" AND m.timestamp >= datetime("now", "-7 days") ORDER BY m.timestamp ASC;'
```

For every returned `thread_ts`, run `slack-history-db thread <thread_ts> -w boundcorp` before drawing conclusions.

### Assessment rules

- Classify every examined unit as **healthy**, **degraded**, **unhealthy**, or **unknown**. `unknown` must state exactly which evidence/access is missing and the operational consequence.
- Keep observed facts separate from inferences. Prefer bounded metrics, timestamps, links/query references, and relevant logs over assertions.
- Compare the current window against the preceding journal. Establish availability, latency, saturation, RPO/RTO, and growth baselines only from observed evidence; never invent them.
- Correlate node reachability, CNI/NFS symptoms, pod lifecycle, alert history, scrape failures, Flux conditions, database state, and application availability before proposing a cause.
- Assess healthy workloads deliberately: readiness, recent events, relevant metrics/logs, active alerts, dependency state, and baseline trend are all required.

## `$AUTO_FIXES`

None. The review is strictly read-only. Every restart, configuration/deployment/alert change, package update, storage action, reconcile, backup/restore action, data operation, or access-control change requires explicit authorization outside this record and must use the project’s GitOps process where applicable.

## `$CURRENT_SERVICES_AND_STATUSES`

Live review 2027-01-01 06:12–06:35 PST (14:12–14:35Z). See [the dated journal](journals/2027-01-01.md) for all per-unit baselines, ledgers and limits, and [2026-12-25](journals/2026-12-25.md) for the prior baseline. Overall status is **degraded / high**; no auto-fixes were applied.

- **Nodes / capacity:**
  - 4/4 Ready, no pressure, 0 OOM kills, 0 reboots. `enterprise` is intentionally cordoned.
  - 7 d Prometheus CPU means (enterprise/nova/vega/ziti): `26.41/30.53/4.61/4.78%`. Memory means: `62.97/62.84/22.66/42.81%`.
  - `nova` peaked at `95.09%` and fired 1 `CPUSustainedHigh` (`2026-12-26T04:20Z`) from `media/jellyfin` (peak `6.14` cores). This is the 3rd consecutive week.
  - `ziti` memory daily mean rose from `40.22%` to `45.43%` (peak `45.94%`), tracking `loki-chunks-cache-0` (`4,146 → 5,110 MiB`).
  - `enterprise`/`vega`: `k3s` active, SMART PASSED, 0 kernel `-p err` lines over 7 d, 0 NIC errors. 44 local etcd snapshots (2.2 GiB, newest `2027-01-01T08:00:01Z`).
  - `nova`/`ziti` kernel/SMART and Titan RAID/SMART/inodes remain **unknown**.
  - Source: kubectl, Prometheus, permitted SSH, 14:13–14:25Z.
- **Workloads / exposure:**
  - 66 controllers (50 Deployments, 7 StatefulSets, 9 DaemonSets). 64/64 positive-replica controllers Available. `games/satisfactory` 0/0 is Git intent; `monitoring/speedtest-exporter` 0/0 is an undeclared live suspension. 17/66 have no readinessProbe.
  - Only 1 container restart in 7 d (`media/jellyfin`).
  - CoreDNS SERVFAIL `0` (was ~281). `cloudflared` 0 restarts (HA connections min 3, 0.19% errors).
  - External HTTPS checks: 200/302 everywhere except `adguard` 502, `filebrowser` 404 (orphan) and `flux-webhook` 404 (expected). Traefik still logs ~427 lines/h per pod for the missing `backups/syncthing-tls`.
  - Frigate: both cameras at 10 fps with `0.0` skipped.
  - `home/speakr` rollback loop unchanged after PR #23 (`7.19/s`, `71.76M` cumulative, +4.42M week over week); `speakr-instance` is still 0 KiB.
  - Source: kubectl, Prometheus, HTTP, metadata-only SQL, 14:13–14:27Z.
- **Flux / certificates:**
  - 3/3 GitRepositories at `main@037c377`, 1/1 OCIRepository, 45/45 Kustomizations and 34/34 HelmReleases Ready (`speedtest-exporter` KS and HR `suspend=True`).
  - **`cluster-apps-loki` recovered** after PR #22 (last BuildFailed `2026-12-25T22:27:08Z`).
  - `cluster-apps-external-snapshotter` `Ready=Unknown` in the coordinator snapshot was a transient reconcile (`Ready=True` at `14:06:29Z`).
  - 3/3 Certificates Ready. Earliest expiry `boundcorp-net-production` `2027-02-04` (renewal window opens `2027-01-05`).
- **Titan / PVCs:**
  - 29/29 Bound. 26/29 have kubelet series (missing `satisfactory-config`, `speakr-whisper-cache`, `etcd-snapshot-offload-titan`).
  - Shared pools: NVMe `168.01 GiB / 3.634 TiB` (+1.47 GiB week over week); HDD `7,475.42 GiB / 18.183 TiB` (+32.27 GiB).
  - `home/home-assistant-config-v1` `5,835,460 KiB` (5.57 GiB) is **over its 5Gi claim**, with 8 native backups (4.06 GiB) and ~622 MiB of legacy `.corrupt.*` files.
  - Titan was not probed (no authorized route).
- **PGO / backups:**
  - PGO: 16/16 DBs connectable. pgBackRest `ok` (full `2026-12-27`, incr `2027-01-01`). WAL archiver `3,540` OK / `43` failed (+1 isolated exit-82 at `2026-12-28T16:02:30Z`).
  - **PR #22 fixed `media/jellyfin-backup`** (7/7 nights OK since 12-26) and added `frigate-backup`, `grafana-backup` and `sabnzbd-backup` (each 7/7 OK).
  - **`backups/pvc-backup` is still unhealthy / high:** 7/7 Jobs Failed, **270.1 h** since last success (`2026-12-21T08:10:16Z`). `stage_errors=0` and the deadline is no longer hit, and all 7 verified DB snapshots upload nightly. Each run still ends `status=partial` because live files change during upload: `zwave-js-ui-config/logs/*.log` in 14/14 attempts, HA `.storage/core.restore_state` in 6/14.
  - `immich-library-backup` and `etcd-snapshot-offload` are completing. The offload still copies and prunes about 20 files every 12 h.
  - 0 isolated restore drills, and S3 contents are unverified.
- **Monitoring:**
  - 52/52 targets `up`. 1,360,800 raw `up[7d]` samples with 0 down. Retention `10d/20GiB` back to `2026-12-21T18:00Z`. Loki served 7-day LogQL range queries. Grafana `/api/health` ok, datasources need auth.
  - Alertmanager has **26 active alerts, 0 silences**. 12 are stale residue from the superseded Dec 23–25 `jellyfin-backup` Jobs (`failedJobsHistoryLimit: 3`); the rest are current `pvc-backup` failures plus `Watchdog`.
  - Slack `#home`: 338 messages this week (337 alert messages, 0 threads), up from 204.
  - PG/Flux/Loki application metrics are still missing.
  - `cluster-health` is not installed on devbox `PATH`.
- **Owner follow-up:**
  - Lee, this week: exclude or tolerate the live-changing `zwave-js-ui` logs and HA `core.restore_state` in `pvc-backup` and verify an exit 0; resize the HA PVC; provide Titan and `nova`/`ziti` read-only access.
  - Monitoring owner, this week: scope the backup Job/Pod failure alerts to the latest run or add `ttlSecondsAfterFinished`.
  - Lee and data owners, before next review: isolated restore drills and S3 verification.
  - Next review: Jellyfin CPU limits / hardware transcoding, `loki-chunks-cache` sizing, the `speakr` rollback loop, `syncthing-tls`/`adguard`/`filebrowser`/`speedtest-exporter` drift, `etcd-snapshot-offload` `KEEP_OTHER`, and the telemetry gaps.
  - Model constraint: this run used a single Claude Opus 5.5 Orca worker with bounded batches, not `$SUBAGENT_MODEL` `5.6-luna`.

## Journals

Each live review creates or appends `docs/sre-audit/journals/YYYY-MM-DD.md` using the project timezone and the evidence-first SRE Review journal structure. Configuration-time discovery does not create a journal.
