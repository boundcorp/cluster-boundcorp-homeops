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

Live review 2026-12-18 06:04–06:30 PST; see [the dated journal](journals/2026-12-18.md) for all measured per-unit baselines and limits. Overall **degraded / high**; no auto-fixes.

- Nodes / capacity: 4/4 Ready without pressure; `enterprise` intentionally cordoned (`unschedulable` since 2026-08-04). All 4 have seven-day CPU/memory, requests/allocatable and 5m peak evidence; 7d mean CPU enterprise/nova/vega/ziti `26.35/27.56/3.71/5.01%`. `ziti` first-to-last-24h memory rose `29.12→34.25%` (peak `34.75%`), matching `monitoring/loki-chunks-cache-0` growth (`2,315→3,120 MiB`). `enterprise`/`vega` k3s active and inspected `/dev/sda` SMART PASSED (`vega` 7d kernel journal `101` lines, `0` e1000e/hang/lockup matches); `nova`/`ziti` kernel/SMART and Titan NAS health unknown. Prior `nova` 11-29 stall and `vega` placement risks remain open. Source: kubectl, Prometheus, permitted SSH, 14:04–14:30Z.
- Workloads / exposure: all 66 controllers (50 Deployments, 7 StatefulSets, 9 DaemonSets) have resource, restart (`0` Prometheus pod restarts in 7d; Jellyfin replaced daily at 06:00 PST), readiness-probe (`17/66` missing), and scrape mapping; 64/64 positive-replica controllers Available. `games/satisfactory` (`0/0`) is Git intent; `monitoring/speedtest-exporter` (`0/0`) is undeclared live Flux suspension. 18 internal HTTP probes from HA `hostNetwork` passed (`recipes:80` 404 vs `:8080` 200; `database/*` timed out from `hostNetwork` while passing locally inside pods); configured HTTPS ingress checks returned 200/403 except `adguard` (502, no backend) and `filebrowser` (404, orphan outside Git). Traefik logged `300/300` bounded errors (`backups/syncthing-tls` missing secret every 10 s); Frigate `/api/stats` showed transient `5.4/10.5` skipped fps in first probe (`0.2/10.2` in second). `home/speakr` sustained `~12.49 rollbacks/s` (`61.32M` cumulative). Source: Home kubectl, metadata-only SQL, HTTP, bounded logs, 14:04–14:30Z.
- Flux / certificates: 3 GitRepositories, 1 OCIRepository, 45/45 Kustomizations, and 34/34 HelmReleases `Ready=True` at `main@f69a4f0` (`speedtest-exporter` suspended live); 3/3 Certificates and ClusterIssuer Ready (`jellyfin-tls` renewed to `2027-03-14`, earliest expiry `boundcorp-net-production` `2027-02-04`). No `gotk_*` Flux metrics in Prometheus. Source: kubectl/Prometheus, 14:06–14:28Z.
- Titan / PVCs: 29/29 Bound and recovery-mapped; 22/29 direct `du -sk` measurements, 7 explicit unknowns (`3` bounded traversals, `1` distroless Loki container, `3` zero-consumer claims). Requested PVC sizes (NFS/`local-path`) are not enforced hard quotas, and shared kubelet stats (`NVMe 164.91 GiB / 3.634 TiB`, `HDD 7,273.84 GiB / 18.183 TiB`, inode telemetry `0`) measure pool capacity rather than per-claim fill. `home/home-assistant-config-v1` uses `5.47 GiB` (`5,735,824 KiB`) over `5Gi` claim; `8` local native backups total `3.991 GiB` (`newest 12-18 11:01Z`), integrity/off-host unverified. Titan SSH denied (`Permission denied (publickey)`). Source: kubectl/du/metadata and documented route, 14:05–14:17Z.
- PGO / backups: 16/16 logical DB `SELECT 1` passed; `0` deadlocks; `pg_stat_archiver` `2,846` archived / `39` failed (`+6` exit-82 >60 s timeouts Dec 12 and Dec 16 `09:32Z`; async pushes succeeded seconds later). `pgbackrest info` status `ok` (`full 12-13`, `incr 12-18`); isolated restore proof missing. Dec 16 CNC cleanup removed `pvc-backup-29933760` (`27` retained Jobs now) and cleared `KubeJobFailed`, **but Dec 17 `pvc-backup-29958240-jlnnd` failed with `BadDigest` on live `frigate.db-wal` (masked by `backoffLimit: 1` retry)**; Dec 18 `29959680` completed `08:06:02Z`. `etcd-snapshot-offload` re-copies/re-prunes ~19 on-demand snapshots every 12 h (`KEEP_OTHER=20` vs `39` local files). Source: SQL, PGO, pgBackRest, job logs, Git, 14:08–14:28Z.
- Monitoring: 52/52 active targets `up`; raw `up[7d]` at `14:15:00Z` returned `1,360,800` samples across `52` series with `0` down samples and `0` gaps >1.5× cadence; `17` persisted TSDB blocks span `2026-12-08T06:00Z–12-18T12:00Z` (`10d / 20GiB` configured). PG/Flux metrics missing; Loki exposes only `loki_experimental_features_in_use_total`. Grafana `/api/health` 200 (`v12.3.1`), anonymous `/api/datasources` 401 (authenticated check blocked). Alertmanager has 2 active alerts (`Watchdog`, `KubePodNotReady` on evicted `grafana-7596949cf-rpvwd`); Slack `#home` (`12-11 14:00Z–12-18 14:15Z`, 75 messages, 0 threads) shows `31` firing + `1` `[RESOLVED] KubeJobFailed` (`12-16 22:35Z`) and `41` firing `KubePodNotReady`. Source: Prometheus, Alertmanager, Grafana, Slack archive, 14:06–14:26Z.
- Owner follow-up: Lee & HA/Frigate owners this week to replace live SQLite sync with consistent snapshots via Git and verify HA native backups/claim size; Lee this week for Titan NAS access, `nova` stall route, and `vega` placement; Lee & data owners before next review for S3 versioning/retention and isolated restore drills; Speakr owner this week for `~12.5/s` rollbacks and `0 KiB` `speakr-instance`; DB/monitoring/network/media owners next review for WAL timeouts, PG/Flux/Loki telemetry, authenticated Grafana, `syncthing-tls`, `adguard`/`filebrowser`/`speedtest-exporter`, `grafana-7596949cf-rpvwd`, `etcd-snapshot-offload`, and `loki-chunks-cache` sizing.

## Journals

Each live review creates or appends `docs/sre-audit/journals/YYYY-MM-DD.md` using the project timezone and the evidence-first SRE Review journal structure. Configuration-time discovery does not create a journal.
