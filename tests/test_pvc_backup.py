"""Tests for offline-verified HomeOps PVC/SQLite backup and isolated restore checks.

Run with: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import fnmatch
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import zipfile

try:
    import yaml
except ImportError:
    yaml = None

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "kubernetes/apps/backups/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import pvc_backup  # noqa: E402
import restore_verify  # noqa: E402


def _create_sqlite_db(path: Path, table: str = "events", rows: list[tuple[int, str]] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, secret_payload TEXT NOT NULL)")
        for row in rows or [(1, "PII_SENSITIVE_TOKEN_DO_NOT_LEAK")]:
            conn.execute(f"INSERT INTO {table} (id, secret_payload) VALUES (?, ?)", row)
        conn.commit()
    finally:
        conn.close()


def _build_ha_tar(tar_path: Path, db_path: Path, wal_bytes: bytes = b"") -> None:
    tar_path.parent.mkdir(parents=True, exist_ok=True)
    inner_buf = io.BytesIO()
    with tarfile.open(fileobj=inner_buf, mode="w:gz") as inner:
        inner.add(db_path, arcname="data/home-assistant_v2.db")
        wal_info = tarfile.TarInfo("data/home-assistant_v2.db-wal")
        wal_info.size = len(wal_bytes)
        inner.addfile(wal_info, io.BytesIO(wal_bytes))
    inner_bytes = inner_buf.getvalue()

    with tarfile.open(tar_path, "w") as outer:
        bj = b'{"slug":"test","name":"Custom_backup"}\n'
        bj_info = tarfile.TarInfo("./backup.json")
        bj_info.size = len(bj)
        outer.addfile(bj_info, io.BytesIO(bj))

        ha_info = tarfile.TarInfo("homeassistant.tar.gz")
        ha_info.size = len(inner_bytes)
        outer.addfile(ha_info, io.BytesIO(inner_bytes))


def _build_zip(zip_path: Path, members: dict[str, bytes]) -> None:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)


def _install_mock_aws(fake_bin: Path) -> Path:
    mock_aws = fake_bin / "aws"
    mock_aws.write_text(
        """#!/usr/bin/env python3
import fnmatch, os, shutil, sys
from pathlib import Path

s3_root = Path(os.environ["MOCK_S3_ROOT"])
log_path = Path(os.environ["MOCK_AWS_LOG"])
args = sys.argv[1:]
with log_path.open("a") as fh:
    fh.write(" ".join(args) + "\\n")

if "--delete" in args:
    sys.stderr.write("FORBIDDEN --delete passed\\n")
    sys.exit(99)

if args[:2] == ["s3", "sync"]:
    src = Path(args[2])
    dst_uri = args[3]
    if os.environ.get("FAIL_ON_PVC") and os.environ["FAIL_ON_PVC"] in str(src):
        sys.stderr.write("simulated network timeout\\n")
        sys.exit(1)
    no_follow = "--no-follow-symlinks" in args
    rel_dst = dst_uri.replace("s3://boundcorp-backups-eu-north-1/", "")
    dst = s3_root / rel_dst
    dst.mkdir(parents=True, exist_ok=True)
    excludes = [args[i + 1] for i, a in enumerate(args) if a == "--exclude"]
    saw_symlink_warning = False
    for dirpath, _dirnames, filenames in os.walk(src, followlinks=False):
        for fname in filenames:
            p = Path(dirpath) / fname
            rel = p.relative_to(src).as_posix()
            if any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(fname, pat) for pat in excludes):
                continue
            if p.is_symlink():
                if no_follow:
                    continue
                if not p.exists():
                    sys.stderr.write(f"warning: Skipping file {p}. File does not exist.\\n")
                    saw_symlink_warning = True
                    continue
            target = dst / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)
    if saw_symlink_warning:
        sys.exit(2)
elif args[:2] == ["s3", "cp"]:
    src = Path(args[2])
    dst_uri = args[3]
    fail_sub = os.environ.get("FAIL_CP_SUBSTR")
    if fail_sub and fail_sub in dst_uri:
        sys.stderr.write(f"simulated s3 cp failure for {dst_uri}\\n")
        sys.exit(1)
    rel_dst = dst_uri.replace("s3://boundcorp-backups-eu-north-1/", "")
    dst = s3_root / rel_dst
    if "--recursive" in args:
        shutil.copytree(src, dst, dirs_exist_ok=True)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
else:
    sys.exit(2)
""",
        encoding="utf-8",
    )
    mock_aws.chmod(0o755)
    return mock_aws


@unittest.skipIf(yaml is None, "PyYAML is required for manifest YAML policy checks")
class ManifestPolicyTests(unittest.TestCase):
    def test_every_cronjob_mount_has_explicit_policy(self):
        docs = list(yaml.safe_load_all((REPO_ROOT / "kubernetes/apps/backups/pvc-backup-cronjob.yaml").read_text()))
        cron = next(d for d in docs if d and d.get("kind") == "CronJob")
        pod_spec = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]

        self.assertEqual(cron["spec"]["concurrencyPolicy"], "Forbid")
        self.assertEqual(cron["spec"]["timeZone"], "America/Los_Angeles")
        self.assertEqual(cron["spec"]["jobTemplate"]["spec"]["backoffLimit"], 1)
        self.assertGreater(cron["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"], 0)
        self.assertFalse(pod_spec["automountServiceAccountToken"])

        for policy in pvc_backup.PVC_POLICIES.values():
            self.assertNotEqual(policy.strategy, "app_export_or_pending")

        for container_group in (pod_spec["initContainers"], pod_spec["containers"]):
            for c in container_group:
                self.assertIn("@sha256:", c["image"], f"Unpinned image in {c['name']}")
                self.assertIn("resources", c)
                for vm in c["volumeMounts"]:
                    if vm["mountPath"].startswith("/pvcs/"):
                        self.assertTrue(vm.get("readOnly"), f"{vm['mountPath']} must stay readOnly")
                        pvc_key = vm["mountPath"].removeprefix("/pvcs/")
                        self.assertIn(pvc_key, pvc_backup.PVC_POLICIES)

    def test_jellyfin_backup_is_daily_nonroot_no_prune_and_monitored(self):
        jf = yaml.safe_load((REPO_ROOT / "kubernetes/apps/media/jellyfin/app/jellyfin-backup.yaml").read_text())
        self.assertEqual(jf["spec"]["schedule"], "30 23 * * *")
        self.assertEqual(jf["spec"]["timeZone"], "America/Los_Angeles")
        self.assertEqual(jf["spec"]["concurrencyPolicy"], "Forbid")

        pod_spec = jf["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        self.assertEqual(pod_spec["nodeSelector"]["kubernetes.io/hostname"], "nova")
        self.assertEqual(pod_spec["securityContext"]["runAsUser"], 568)
        self.assertEqual(pod_spec["securityContext"]["runAsGroup"], 568)
        self.assertTrue(pod_spec["securityContext"]["runAsNonRoot"])
        self.assertEqual(pod_spec["securityContext"]["fsGroup"], 568)

        c0 = pod_spec["containers"][0]
        self.assertIn("@sha256:", c0["image"])
        self.assertEqual(c0["securityContext"]["runAsUser"], 568)
        self.assertTrue(c0["securityContext"]["runAsNonRoot"])
        self.assertEqual(c0["securityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertNotIn("add", c0["securityContext"]["capabilities"])

        cmd_text = "\n".join(c0["command"])
        self.assertNotIn("apk add", cmd_text)
        self.assertNotIn("rmtree", cmd_text)
        self.assertIn("PRAGMA integrity_check", cmd_text)

        ks = yaml.safe_load((REPO_ROOT / "kubernetes/apps/media/jellyfin/app/kustomization.yaml").read_text())
        self.assertIn("./prometheusrule.yaml", ks["resources"])
        jf_rule = yaml.safe_load((REPO_ROOT / "kubernetes/apps/media/jellyfin/app/prometheusrule.yaml").read_text())
        jf_alerts = {r["alert"]: r for r in jf_rule["spec"]["groups"][0]["rules"]}
        self.assertIn("JellyfinBackupPodFailed", jf_alerts)
        self.assertIn("JellyfinBackupJobFailed", jf_alerts)
        self.assertIn("JellyfinBackupStale", jf_alerts)

    def test_restore_job_template_retains_scratch_and_validates_relpath(self):
        job_text = (REPO_ROOT / "kubernetes/apps/backups/restore-check/job-template.yaml").read_text()
        job = yaml.safe_load(job_text)
        self.assertNotIn("ttlSecondsAfterFinished", job["spec"])
        init_cmd = "\n".join(job["spec"]["template"]["spec"]["initContainers"][0]["command"])
        self.assertIn("SNAPSHOT_RELPATH", init_cmd)
        self.assertIn("snapshots/*/*", init_cmd)

    def test_no_delete_flag_and_no_accidental_flux_envsubst(self):
        for rel in (
            "kubernetes/apps/backups/pvc-backup-cronjob.yaml",
            "kubernetes/apps/backups/scripts/run_backup.sh",
            "kubernetes/apps/backups/scripts/pvc_backup.py",
            "kubernetes/apps/backups/scripts/restore_verify.py",
            "kubernetes/apps/backups/prometheusrule.yaml",
            "kubernetes/apps/backups/restore-check/job-template.yaml",
            "kubernetes/apps/media/jellyfin/app/jellyfin-backup.yaml",
            "kubernetes/apps/media/jellyfin/app/prometheusrule.yaml",
        ):
            text = (REPO_ROOT / rel).read_text()
            self.assertNotIn("--delete", text, f"--delete must not appear in {rel}")
            if rel != "kubernetes/apps/backups/pvc-backup-cronjob.yaml":
                self.assertIsNone(re.search(r"\$\{[^}]+\}", text), f"Unexpected Flux envsubst token in {rel}")

    def test_prometheus_rule_catches_retry_masked_pod_failure(self):
        rule = yaml.safe_load((REPO_ROOT / "kubernetes/apps/backups/prometheusrule.yaml").read_text())
        alerts = {r["alert"]: r for r in rule["spec"]["groups"][0]["rules"]}
        self.assertIn("PvcBackupPodFailed", alerts)
        self.assertIn('phase="Failed"', alerts["PvcBackupPodFailed"]["expr"])
        self.assertIn("PvcBackupJobFailed", alerts)
        self.assertIn('condition="true"', alerts["PvcBackupJobFailed"]["expr"])
        self.assertIn("PvcBackupStale", alerts)
        self.assertIn("kube_cronjob_info", alerts["PvcBackupStale"]["expr"])


class ConcurrentWalAndStagingTests(unittest.TestCase):
    def test_concurrent_wal_writer_online_backup_and_missing_exporter_fails_explicitly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pvcs = root / "pvcs"
            staging = root / "staging"

            # 1. Synthetic Home Assistant tar
            ha_src_db = root / "src_ha.db"
            _create_sqlite_db(ha_src_db, table="states", rows=[(1, "SECRET_HA_TOKEN"), (2, "SECRET_USER_EMAIL")])
            _build_ha_tar(
                pvcs / "home-assistant-config/backups/Custom_backup_2026-12-19_03.00_001.tar",
                ha_src_db,
                wal_bytes=b"",
            )
            (pvcs / "home-assistant-config/home-assistant_v2.db").write_bytes(b"live-db")
            (pvcs / "home-assistant-config/home-assistant_v2.db-wal").write_bytes(b"live-wal")
            (pvcs / "home-assistant-config/configuration.yaml").write_text("homeassistant: {}\n")

            # 2. Synthetic Radarr zip
            radarr_db = root / "src_radarr.db"
            _create_sqlite_db(radarr_db, table="Movies", rows=[(10, "PRIVATE_TITLE")])
            _build_zip(
                pvcs / "radarr-config/Backups/scheduled/radarr_backup_2026.12.17.zip",
                {"radarr.db": radarr_db.read_bytes(), "config.xml": b"<Config/>", "INFO": b"v6"},
            )
            (pvcs / "radarr-config/radarr.db-wal").write_bytes(b"live-wal")

            # 3. Synthetic Sonarr zip (active DB is Postgres)
            _build_zip(
                pvcs / "sonarr-config/Backups/scheduled/sonarr_backup_2026.12.16.zip",
                {"config.xml": b"<Config/>", "INFO": b"v4"},
            )

            # 4. Synthetic Jellyfin snapshot + Syncthing rebuildable WAL cache
            jf_db = root / "src_jf.db"
            _create_sqlite_db(jf_db, table="TypedBaseItems", rows=[(7, "MEDIA_ROW")])
            (pvcs / "jellyfin-config/backups/2026-12-19T233000Z").mkdir(parents=True)
            shutil.copy2(jf_db, pvcs / "jellyfin-config/backups/2026-12-19T233000Z/jellyfin.db")
            (pvcs / "jellyfin-config/backups/2026-12-19T233000Z/config").mkdir(parents=True)
            (pvcs / "jellyfin-config/backups/2026-12-19T233000Z/config/system.xml").write_text("<Server/>")

            (pvcs / "syncthing-config/config/index-v2").mkdir(parents=True)
            (pvcs / "syncthing-config/config/config.xml").write_text("<configuration/>\n")
            (pvcs / "syncthing-config/config/index-v2/main.db").write_bytes(b"SQLite format 3\x00cache")
            (pvcs / "syncthing-config/config/index-v2/main.db-wal").write_bytes(b"cache-wal")

            # Live WAL writer thread on synthetic frigate DB + missing Grafana/SABnzbd exporters
            frigate_dir = pvcs / "frigate-config"
            frigate_dir.mkdir(parents=True)
            live_db = frigate_dir / "frigate.db"
            _create_sqlite_db(live_db, table="event", rows=[(1, "FRIGATE_EVENT_0")])
            (pvcs / "grafana").mkdir(parents=True)
            (pvcs / "grafana/grafana.db").write_bytes(b"SQLite format 3\x00grafana")
            (pvcs / "sabnzbd-config/admin").mkdir(parents=True)
            (pvcs / "sabnzbd-config/admin/history1.db").write_bytes(b"SQLite format 3\x00sab")

            stop_event = threading.Event()
            writer_errors: list[Exception] = []

            def writer_loop():
                wconn = sqlite3.connect(str(live_db), timeout=10.0)
                wconn.execute("PRAGMA journal_mode=WAL;")
                wconn.execute("PRAGMA synchronous=NORMAL;")
                idx = 1
                try:
                    while not stop_event.is_set():
                        idx += 1
                        wconn.execute(
                            "INSERT INTO event (id, secret_payload) VALUES (?, ?)",
                            (idx, f"LIVE_EVENT_{idx}"),
                        )
                        wconn.commit()
                        time.sleep(0.005)
                except Exception as exc:
                    writer_errors.append(exc)
                finally:
                    wconn.close()

            t = threading.Thread(target=writer_loop, daemon=True)
            t.start()
            try:
                time.sleep(0.03)
                snap_copy = root / "online_frigate_snap.db"
                src_conn = sqlite3.connect(f"file:{live_db}?mode=ro", uri=True, timeout=10.0)
                dst_conn = sqlite3.connect(str(snap_copy))
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
                    src_conn.close()
                ver = pvc_backup.verify_sqlite_offline(snap_copy)
                self.assertEqual(ver["integrity_check"], "ok")
                self.assertGreaterEqual(ver["tables"]["event"], 1)

                (pvcs / "esphome-config").mkdir(parents=True)
                (pvcs / "esphome-config/washermonitor.yaml").write_text("esphome: {}\n")
                (pvcs / "zwave-js-ui-config/c8927088.jsonl.lock").mkdir(parents=True)
                (pvcs / "zwave-js-ui-config/settings.json").write_text("{}\n")

                manifest = pvc_backup.stage_backups(pvcs, staging, run_id="20261219T080000Z-test")
            finally:
                stop_event.set()
                t.join(timeout=5)

            self.assertEqual(writer_errors, [])
            self.assertFalse(manifest["complete"])
            self.assertEqual(manifest["staging_status"], "partial_failure")
            self.assertEqual(manifest["status"], "staged_partial_failure")
            # Missing exporters MUST fail explicitly rather than silently skipping
            for missing_pvc in ("frigate-config", "grafana", "sabnzbd-config"):
                self.assertEqual(manifest["pvcs"][missing_pvc]["status"], "failed")
                self.assertEqual(manifest["pvcs"][missing_pvc]["failure_reason"], "missing_exporter")
                self.assertTrue(manifest["pvcs"][missing_pvc]["sync_non_db"])
            self.assertEqual(
                [u["pvc"] for u in manifest["unexported_sqlite_stores"]],
                ["frigate-config", "grafana", "sabnzbd-config"],
            )
            # Healthy datasets and Syncthing remain protected
            self.assertEqual(manifest["pvcs"]["home-assistant-config"]["status"], "ok")
            self.assertEqual(manifest["pvcs"]["radarr-config"]["status"], "ok")
            self.assertEqual(manifest["pvcs"]["sonarr-config"]["status"], "ok")
            self.assertEqual(manifest["pvcs"]["jellyfin-config"]["status"], "ok")
            self.assertEqual(manifest["pvcs"]["syncthing-config"]["status"], "ok")

            # CLI with --fail-on-error exits non-zero on missing exporters
            rc = pvc_backup.main(
                ["--pvcs-root", str(pvcs), "--staging-dir", str(root / "staging-cli"), "--run-id", "cli-test", "--fail-on-error"]
            )
            self.assertEqual(rc, 1)

            manifest_text = (staging / "manifest.json").read_text()
            self.assertNotIn("SECRET_HA_TOKEN", manifest_text)
            self.assertNotIn("SECRET_USER_EMAIL", manifest_text)
            self.assertNotIn("PRIVATE_TITLE", manifest_text)
            self.assertNotIn("MEDIA_ROW", manifest_text)
            self.assertEqual(manifest["pvcs"]["home-assistant-config"]["snapshot"]["verification"]["tables"], {"states": 2})

            # Restore check refuses incomplete/staged sets by default
            with self.assertRaises(ValueError):
                restore_verify.verify_isolated_restore(
                    pvc_name="home-assistant-config",
                    scratch_dir=root / "restore-refused",
                    local_set_dir=staging,
                )

    def test_corrupt_truncated_wal_and_traversal_rejections(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Truncated DB
            trunc = root / "trunc.db"
            trunc.write_bytes(b"SQLite format 3\x00" + b"\x00" * 10)
            with self.assertRaises(ValueError):
                pvc_backup.verify_sqlite_offline(trunc)

            # 2. Corrupt B-tree DB
            corrupt = root / "corrupt.db"
            _create_sqlite_db(corrupt)
            raw = bytearray(corrupt.read_bytes())
            raw[-50:] = b"\xff" * 50
            corrupt.write_bytes(bytes(raw))
            with self.assertRaises(ValueError):
                pvc_backup.verify_sqlite_offline(corrupt)

            # 3. Non-empty WAL inside HA tar
            good_db = root / "good.db"
            _create_sqlite_db(good_db)
            pvcs = root / "pvcs"
            _build_ha_tar(
                pvcs / "home-assistant-config/backups/Custom_backup_bad.tar",
                good_db,
                wal_bytes=b"uncheckpointed-wal-data",
            )
            staging = root / "staging"
            manifest = pvc_backup.stage_backups(pvcs, staging, run_id="bad-wal-run")
            self.assertEqual(manifest["staging_status"], "failed")
            self.assertIn("Non-empty WAL", manifest["errors"][0])

            # 4. Path traversal guard
            with self.assertRaises(ValueError):
                pvc_backup._ensure_within_dir(root, "../../etc/passwd")
            with self.assertRaises(ValueError):
                pvc_backup._ensure_within_dir(root, "/etc/passwd")

            # 5. Unexpected SQLite file in sync PVC disables sync for that PVC only
            pvcs2 = root / "pvcs2"
            (pvcs2 / "esphome-config").mkdir(parents=True)
            (pvcs2 / "esphome-config/unexpected.db").write_bytes(b"SQLite format 3\x00")
            (pvcs2 / "birdweather-media").mkdir(parents=True)
            (pvcs2 / "birdweather-media/clip.mp3").write_bytes(b"audio")
            m2 = pvc_backup.stage_backups(pvcs2, root / "staging2", run_id="unexpected-db")
            self.assertEqual(m2["staging_status"], "partial_failure")
            self.assertFalse(m2["pvcs"]["esphome-config"]["sync_non_db"])
            self.assertTrue(m2["pvcs"]["birdweather-media"]["sync_non_db"])
            self.assertIn("unexpected SQLite", m2["errors"][0])

            # 6. Restore traversal, symlink, and checksum rejections on completed S3 set
            s3_set = root / "s3_set"
            (s3_set / "snapshots/home-assistant-config").mkdir(parents=True)
            good_tar = s3_set / "snapshots/home-assistant-config/Custom_backup_good.tar"
            _build_ha_tar(good_tar, good_db, wal_bytes=b"")
            digest, size = pvc_backup.sha256_file(good_tar)
            outside = root / "secret_outside.tar"
            _build_ha_tar(outside, good_db, wal_bytes=b"")
            base_manifest = {
                "schema_version": 1,
                "run_id": "good-run",
                "status": "succeeded",
                "pvcs": {
                    "home-assistant-config": {
                        "status": "ok",
                        "strategy": "app_export_tar",
                        "snapshot": {
                            "staged_relpath": "snapshots/home-assistant-config/Custom_backup_good.tar",
                            "sha256": digest,
                            "bytes": size,
                        },
                    }
                },
            }

            # Traversal / absolute / cross-PVC / symlink attacks in manifest staged_relpath
            for bad_rel in (
                "../../secret_outside.tar",
                "/etc/passwd",
                "snapshots/other-pvc/Custom_backup_good.tar",
                "snapshots/home-assistant-config/../../secret_outside.tar",
            ):
                bad_m = json.loads(json.dumps(base_manifest))
                bad_m["pvcs"]["home-assistant-config"]["snapshot"]["staged_relpath"] = bad_rel
                (s3_set / "manifest.json").write_text(json.dumps(bad_m))
                with self.assertRaises(ValueError, msg=f"Failed to reject {bad_rel}"):
                    restore_verify.verify_isolated_restore(
                        pvc_name="home-assistant-config",
                        scratch_dir=root / "restore-traversal",
                        local_set_dir=s3_set,
                    )

            # Symlink artifact inside local_set_dir must be rejected
            sym_tar = s3_set / "snapshots/home-assistant-config/symlink.tar"
            sym_tar.symlink_to(outside)
            sym_m = json.loads(json.dumps(base_manifest))
            sym_m["pvcs"]["home-assistant-config"]["snapshot"]["staged_relpath"] = (
                "snapshots/home-assistant-config/symlink.tar"
            )
            (s3_set / "manifest.json").write_text(json.dumps(sym_m))
            with self.assertRaises(ValueError):
                restore_verify.verify_isolated_restore(
                    pvc_name="home-assistant-config",
                    scratch_dir=root / "restore-symlink",
                    local_set_dir=s3_set,
                )

            # Truncation / checksum mismatch rejection
            (s3_set / "manifest.json").write_text(json.dumps(base_manifest))
            good_tar.write_bytes(good_tar.read_bytes()[:-64])
            with self.assertRaises(ValueError):
                restore_verify.verify_isolated_restore(
                    pvc_name="home-assistant-config",
                    scratch_dir=root / "restore-fail",
                    local_set_dir=s3_set,
                )


class UploadScriptFailureInjectionAndRetentionTests(unittest.TestCase):
    def _setup_env(self, root: Path):
        fake_bin = root / "bin"
        fake_bin.mkdir(exist_ok=True)
        s3_root = root / "s3"
        aws_log = root / "aws_calls.log"
        _install_mock_aws(fake_bin)

        env = os.environ.copy()
        env["PATH"] = f"{fake_bin}:{env['PATH']}"
        env["MOCK_S3_ROOT"] = str(s3_root)
        env["MOCK_AWS_LOG"] = str(aws_log)
        env["S3_BUCKET"] = "s3://boundcorp-backups-eu-north-1/homeops-backup-nfs"
        return s3_root, aws_log, env

    def test_upload_failures_never_publish_succeeded_and_preserve_partial_datasets(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s3_root, aws_log, env = self._setup_env(root)

            # Pre-existing dated backup set that must remain untouched
            prior_file = (
                s3_root
                / "homeops-backup-nfs/sets/2026-12-18/20261218T080000Z-prev/files/esphome-config/keep.yaml"
            )
            prior_file.parent.mkdir(parents=True)
            prior_file.write_text("retained: true\n")

            pvcs = root / "pvcs"
            (pvcs / "esphome-config").mkdir(parents=True)
            (pvcs / "esphome-config/node.yaml").write_text("name: node1\n")
            (pvcs / "birdweather-media").mkdir(parents=True)
            (pvcs / "birdweather-media/sound.wav").write_bytes(b"RIFFdata")
            # Dangling symlink inside PVC must NOT fail aws s3 sync
            (pvcs / "birdweather-media/dangling.link").symlink_to("/nonexistent/target")

            ha_db = root / "ha.db"
            _create_sqlite_db(ha_db, table="states", rows=[(1, "SECRET_TOKEN")])
            _build_ha_tar(pvcs / "home-assistant-config/backups/Custom_backup_1.tar", ha_db)
            (pvcs / "home-assistant-config/home-assistant_v2.db-wal").write_bytes(b"live-wal")
            (pvcs / "home-assistant-config/configuration.yaml").write_text("homeassistant: {}\n")

            env["PVCS_ROOT"] = str(pvcs)

            # 1. Failure injection: single PVC S3 sync failure
            staging1 = root / "staging1"
            pvc_backup.stage_backups(pvcs, staging1, run_id="20261219T080000Z-pod1", now_ts=1797667200.0)
            env["STAGING_DIR"] = str(staging1)
            env["FAIL_ON_PVC"] = "esphome-config"
            res1 = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertNotEqual(res1.returncode, 0)
            run1_marker = json.loads(
                (s3_root / "homeops-backup-nfs/status/runs/20261219T080000Z-pod1.json").read_text()
            )
            self.assertEqual(run1_marker["status"], "partial")
            self.assertFalse(run1_marker["complete"])
            self.assertEqual(run1_marker["upload_failed_pvcs"], ["esphome-config"])
            self.assertFalse((s3_root / "homeops-backup-nfs/status/latest-complete.json").exists())
            # Healthy PVC files + snapshot still uploaded
            self.assertTrue((s3_root / "homeops-backup-nfs/files/birdweather-media/sound.wav").is_file())
            self.assertTrue(
                (
                    s3_root
                    / "homeops-backup-nfs/sets/2026-12-19/20261219T080000Z-pod1/snapshots/home-assistant-config/Custom_backup_1.tar"
                ).is_file()
            )
            self.assertEqual(prior_file.read_text(), "retained: true\n")
            env.pop("FAIL_ON_PVC", None)

            # 2. Failure injection: snapshot upload failure
            staging2 = root / "staging2"
            pvc_backup.stage_backups(pvcs, staging2, run_id="20261219T080300Z-pod2", now_ts=1797667380.0)
            env["STAGING_DIR"] = str(staging2)
            env["FAIL_CP_SUBSTR"] = "/snapshots/"
            res2 = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertNotEqual(res2.returncode, 0)
            run2_marker = json.loads(
                (s3_root / "homeops-backup-nfs/status/runs/20261219T080300Z-pod2.json").read_text()
            )
            self.assertEqual(run2_marker["status"], "partial")
            self.assertFalse(run2_marker["complete"])
            self.assertIn("snapshot:home-assistant-config", run2_marker["upload_failed_pvcs"])
            self.assertFalse((s3_root / "homeops-backup-nfs/status/latest-complete.json").exists())

            # 3. Failure injection: set manifest.json upload fails -> run status marker must NOT say succeeded
            staging3 = root / "staging3"
            pvc_backup.stage_backups(pvcs, staging3, run_id="20261219T080400Z-pod3", now_ts=1797667440.0)
            env["STAGING_DIR"] = str(staging3)
            env["FAIL_CP_SUBSTR"] = "/sets/2026-12-19/20261219T080400Z-pod3/manifest.json"
            res3 = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertNotEqual(res3.returncode, 0)
            run3_marker = json.loads(
                (s3_root / "homeops-backup-nfs/status/runs/20261219T080400Z-pod3.json").read_text()
            )
            self.assertNotEqual(run3_marker["status"], "succeeded")
            self.assertFalse(run3_marker["complete"])
            self.assertFalse((s3_root / "homeops-backup-nfs/status/latest-complete.json").exists())
            env.pop("FAIL_CP_SUBSTR", None)

            # 4. Full healthy run with dangling symlink -> succeeds, updates latest-complete, passes isolated restore
            staging4 = root / "staging4"
            pvc_backup.stage_backups(pvcs, staging4, run_id="20261219T080600Z-pod4", now_ts=1797667560.0)
            env["STAGING_DIR"] = str(staging4)
            res4 = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertEqual(res4.returncode, 0, res4.stderr + res4.stdout)

            run4_marker = json.loads(
                (s3_root / "homeops-backup-nfs/status/runs/20261219T080600Z-pod4.json").read_text()
            )
            self.assertEqual(run4_marker["status"], "succeeded")
            self.assertTrue(run4_marker["complete"])
            self.assertTrue((s3_root / "homeops-backup-nfs/status/latest-complete.json").is_file())
            self.assertTrue((s3_root / "homeops-backup-nfs/files/esphome-config/node.yaml").is_file())
            self.assertFalse(
                (s3_root / "homeops-backup-nfs/files/home-assistant-config/home-assistant_v2.db-wal").exists()
            )
            set4_root = s3_root / "homeops-backup-nfs/sets/2026-12-19/20261219T080600Z-pod4"
            self.assertTrue((set4_root / "snapshots/home-assistant-config/Custom_backup_1.tar").is_file())
            # Verify files/ uses stable versioned prefix, never sets/.../files/
            self.assertFalse((set4_root / "files").exists())
            self.assertEqual(prior_file.read_text(), "retained: true\n")
            log_text = aws_log.read_text()
            self.assertIn("--no-follow-symlinks", log_text)
            self.assertNotIn("--delete", log_text)

            # Isolated restore verification on completed uploaded set
            scratch = root / "restore-scratch"
            report = restore_verify.verify_isolated_restore(
                pvc_name="home-assistant-config",
                scratch_dir=scratch,
                local_set_dir=set4_root,
            )
            self.assertTrue(report["sha256_matched"])
            self.assertEqual(report["integrity_check"], "ok")
            self.assertEqual(report["tables"], {"states": 1})
            self.assertEqual(stat.S_IMODE(scratch.stat().st_mode), 0o700)
            self.assertNotIn("SECRET_TOKEN", (scratch / "restore-check-report.json").read_text())

    def test_single_pvc_staging_failure_and_missing_exporters_preserve_healthy_pvcs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s3_root, _aws_log, env = self._setup_env(root)

            pvcs = root / "pvcs"
            # Healthy PVC + healthy HA tar
            (pvcs / "birdweather-media").mkdir(parents=True)
            (pvcs / "birdweather-media/clip.mp3").write_bytes(b"mp3")
            ha_db = root / "ha.db"
            _create_sqlite_db(ha_db, table="states", rows=[(1, "HA_OK")])
            _build_ha_tar(pvcs / "home-assistant-config/backups/Custom_backup_good.tar", ha_db)
            # Failing sync PVC (unexpected .db)
            (pvcs / "esphome-config").mkdir(parents=True)
            (pvcs / "esphome-config/rogue.db").write_bytes(b"SQLite format 3\x00rogue")
            (pvcs / "esphome-config/node.yaml").write_text("name: bad\n")
            # Missing exporter PVC (frigate)
            (pvcs / "frigate-config").mkdir(parents=True)
            (pvcs / "frigate-config/config.yml").write_text("cameras: {}\n")
            (pvcs / "frigate-config/frigate.db").write_bytes(b"SQLite format 3\x00live")

            staging = root / "staging"
            pvc_backup.stage_backups(pvcs, staging, run_id="20261219T081200Z-partial", now_ts=1797667920.0)
            env["PVCS_ROOT"] = str(pvcs)
            env["STAGING_DIR"] = str(staging)

            res = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0)

            set_root = s3_root / "homeops-backup-nfs/sets/2026-12-19/20261219T081200Z-partial"
            run_marker = json.loads(
                (s3_root / "homeops-backup-nfs/status/runs/20261219T081200Z-partial.json").read_text()
            )
            self.assertEqual(run_marker["status"], "partial")
            self.assertFalse(run_marker["complete"])
            self.assertFalse((s3_root / "homeops-backup-nfs/status/latest-complete.json").exists())

            # Healthy mounts and non-DB configs STILL uploaded; unsafe sync PVC skipped; raw frigate.db excluded
            self.assertTrue((s3_root / "homeops-backup-nfs/files/birdweather-media/clip.mp3").is_file())
            self.assertTrue((s3_root / "homeops-backup-nfs/files/frigate-config/config.yml").is_file())
            self.assertFalse((s3_root / "homeops-backup-nfs/files/frigate-config/frigate.db").exists())
            self.assertFalse((s3_root / "homeops-backup-nfs/files/esphome-config/rogue.db").exists())
            self.assertFalse((s3_root / "homeops-backup-nfs/files/esphome-config/node.yaml").exists())
            self.assertTrue((set_root / "snapshots/home-assistant-config/Custom_backup_good.tar").is_file())

            # Default isolated restore refuses partial set; --allow-partial verifies the healthy snapshot
            with self.assertRaises(ValueError):
                restore_verify.verify_isolated_restore(
                    pvc_name="home-assistant-config",
                    scratch_dir=root / "restore-denied",
                    local_set_dir=set_root,
                )
            rep = restore_verify.verify_isolated_restore(
                pvc_name="home-assistant-config",
                scratch_dir=root / "restore-partial-ok",
                local_set_dir=set_root,
                allow_partial=True,
            )
            self.assertEqual(rep["integrity_check"], "ok")


if __name__ == "__main__":
    unittest.main()
