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

Live review 2026-12-25 06:08–06:18 PST; see [the dated journal](journals/2026-12-25.md) for all measured per-unit baselines and limits. Overall **degraded / high**; no auto-fixes.

- Nodes / capacity: 4/4 Ready without pressure; `enterprise` intentionally cordoned (`SchedulingDisabled`). 7d Prom CPU means enterprise/nova/vega/ziti `26.35/30.94/4.18/5.04%`. `nova` peaked at `94.48%` and fired two `CPUSustainedHigh` alerts (Dec 22 `01:44–03:09Z` `91.8%`, Dec 25 `00:57–01:07Z` `94.19%`), both correlated to `media/jellyfin` (`5.78–6.13` cores). `ziti` memory climbed another `+4.42` pp (`35.10→39.52%`, peak `40.03%`, `+10.9` pp over 14 d), tracking `monitoring/loki-chunks-cache-0` (`3,257→4,077 MiB`, peak `4,147 MiB` vs `9,830 Mi` request). `enterprise`/`vega` `k3s` active, `smartctl -H /dev/sda` PASSED, `0` 7d kernel `-p err` lines (`enterprise` `44` / `vega` `123` lines, `0` hang/lockup/e1000e matches); `nova`/`ziti` kernel/SMART and Titan NAS RAID/SMART/inodes remain **unknown**. `vega` now hosts HA, ESPHome, `speakr`, `radarr`, sole `cloudflared`, and all 7 Flux controllers. Source: kubectl, Prometheus, permitted SSH, 14:08–14:18Z.
- Workloads / exposure: all 66 controllers (50 Deployments, 7 StatefulSets, 9 DaemonSets) mapped for CPU/mem/restarts/probes (`17/66` missing)/scrapes; 64/64 positive-replica controllers Available (`games/satisfactory` `0/0` Git intent; `monitoring/speedtest-exporter` `0/0` live suspended). Prometheus recorded `9` container restarts across 3 pods (`networking/cloudflared` `7`, `11` cumulative; `media/jellyfin` `2`). `2026-12-21T17:00–17:03Z` upstream DNS/WAN blip caused `~167.8` CoreDNS `SERVFAIL` (`~281` 7d total), `cloudflared` DNS/API failure (`min_over_time(ha_connections) = 0`, `3` raw `up[7d]==0` samples), and concurrent PG WAL `exit code 82`. Traefik logged `~80.72k` 7d requests, `7` 502s (`5` `adguard`, `2` `home-assistant`), and `300/300` bounded errors on missing `backups/syncthing-tls`. Frigate `/api/stats` showed `0.0` skipped fps across both probes. `home/speakr` upgraded to `v0.12.11-lite` (PR #19) but rollback loop persists (`~7.31/s`, `67.34M` cumulative, `+6.02M` WoW; `speakr-instance` `0 KiB`). External HTTPS checks passed (`200`/`302`) except `adguard` (502), `filebrowser` (404, orphan outside Git), `flux-webhook` (404 root GET), and `hatchet.devbox.local` (DNS). Source: Home kubectl, metadata-only SQL, HTTP, bounded logs, 14:09–14:18Z.
- Flux / certificates: 3/3 GitRepositories, 1/1 OCIRepository (`home-kubernetes` at `main@1f44951`), 34/34 HelmReleases (`speedtest-exporter` live suspended), and **44/45 Kustomizations** `Ready=True`. **`flux-system/cluster-apps-loki` is `Ready=False` (`BuildFailed`, `x262+` over 16 h)** retrying every 1 m on rotating unpinned `raw.githubusercontent.com` Loki dashboard URLs (`URL is a git repository`; last succeeded `2026-12-25T13:05:49Z` on `1f44951`, so runtime Loki is unaffected). 3/3 Certificates and ClusterIssuer Ready (earliest expiry `boundcorp-net-production` `2027-02-04`). No `gotk_*` Flux metrics in Prometheus. Source: kubectl/Prometheus, 14:09–14:15Z.
- Titan / PVCs: 29/29 Bound and recovery-mapped; 22/29 direct `du -sk` measurements, 7 explicit unknowns (`3` bounded HDD traversals, `1` distroless Loki container, `3` zero-consumer claims). Shared kubelet pool stats: NVMe `/volume1/k8s` `166.56 GiB / 3.634 TiB` (`+1.65 GiB` WoW), HDD `/volume2/k8s-hdd` `7,443.15 GiB / 18.183 TiB` (`+169.31 GiB` WoW), inodes `0` (unsupported). `home/home-assistant-config-v1` grew to `5.52 GiB` (`5,786,144 KiB`) over `5Gi` claim (`8` local native backups = `4.017 GiB`, newest `12-25 11:01Z`; off-host upload blocked by `pvc-backup` timeout). Titan SSH denied (`Permission denied (publickey)`). Source: kubectl/du/Prometheus, 14:09–14:18Z.
- PGO / backups: 16/16 logical DB `SELECT 1` passed; `0` deadlocks; `pg_stat_archiver` `3,194` archived / `42` failed (`+3` exit-82 timeouts Dec 19, Dec 21 `17:02Z` WAN blip, Dec 23). `pgbackrest info` status `ok` (`full 12-20`, `incr 12-25`); `immich-library-backup` and `etcd-snapshot-offload` completing (offload still re-copying/pruning 19 files every 12 h). **Post-PR #15 (`39c4a0a`) regression:** `media/jellyfin-backup` failed 3 consecutive nights (`579.2 h` stale since `12-01`) with `PermissionError` on `drwxr-sr-x root:568` `/config/backups` (UID `568` cannot `mkdir`); `backups/pvc-backup` failed 3 consecutive nights (`102.1 h` stale since `12-21`, `DeadlineExceeded`) due to `stage_errors=6` (2 unexpected SQLite guards disabling `esphome-config` & `mosquitto-config`, 3 expected `missing_exporter` checks for Frigate/Grafana/SABnzbd, stale `jellyfin.db`) AND `S3_DEADLINE_SECONDS=3300` exhaustion dropping all verified snapshots (`home-assistant`, `radarr`, `sonarr`) and 12+ non-DB PVCs. Zero isolated restore drills executed across all backup workflows. Source: SQL, PGO, pgBackRest, job logs, Git, 14:09–14:17Z.
- Monitoring: 52/52 active targets `up`; raw `up[7d]` at `14:15:00Z` returned `1,360,800` samples across `52` series (`3` down samples on `cloudflared`, `0` gaps >1.5× cadence, `0` boundary anomalies); `18` persisted TSDB blocks span `2026-12-15T00:00Z–12-25T12:00Z` (`10d / 20GiB`). PG/Flux metrics missing; Loki exposes only 1 metric; Grafana `/api/health` 200 (`v12.3.1`), anonymous `/api/datasources` 401. Stale evicted `grafana-7596949cf-rpvwd` was cleaned up Dec 21 (`KubePodNotReady` resolved). Alertmanager has **24 active alerts** (`Watchdog` + 23 backup alerts across `pvc-backup` and `jellyfin-backup`, `0` silences); Slack `#home` (`12-18 14:00Z–12-25 13:46Z`, `204` messages, `0` threads) recorded `176` firing backup alerts, `19` firing + `1` resolved `KubePodNotReady`, `3` Dec 21 backup cleanup resolves, `2` firing + `2` resolved `nova` `CPUSustainedHigh`, and `1` media notification. Source: Prometheus, Alertmanager, Grafana, Slack archive on `octo`, 14:10–14:17Z.
- Owner follow-up: Lee & app owners today–this week to fix `media/jellyfin-backup` `/config/backups` permissions, `pvc-backup` upload ordering/deadline + `esphome`/`mosquitto` SQLite guards + Frigate/Grafana/SABnzbd exporter decisions, and `home-assistant-config-v1` sizing; Lee this week for Titan NAS / `nova` / `ziti` read-only access, `jellyfin` CPU limits/HW accel, and `vega` placement; monitoring owner this week to vendor Loki dashboard JSONs (`cluster-apps-loki` `BuildFailed`); Speakr owner this week for persistent `~7.31/s` rollbacks and `0 KiB` `speakr-instance`; Lee & data owners before next review for isolated restore drills and S3 verification; network/DB/monitoring/platform owners next review for `cloudflared` HA, `syncthing-tls`/`adguard`/`filebrowser`/`speedtest-exporter`, `loki-chunks-cache` & BestEffort sizing, `etcd-snapshot-offload` `KEEP_OTHER`, and PG/Flux/Loki telemetry + authenticated Grafana checks.

## Journals

Each live review creates or appends `docs/sre-audit/journals/YYYY-MM-DD.md` using the project timezone and the evidence-first SRE Review journal structure. Configuration-time discovery does not create a journal.
