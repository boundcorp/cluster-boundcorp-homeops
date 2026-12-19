"""Tests for offline-verified HomeOps PVC/SQLite backup and isolated restore checks.

Run with: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import hashlib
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

        for container_group in (pod_spec["initContainers"], pod_spec["containers"]):
            for c in container_group:
                self.assertIn("@sha256:", c["image"], f"Unpinned image in {c['name']}")
                self.assertIn("resources", c)
                for vm in c["volumeMounts"]:
                    if vm["mountPath"].startswith("/pvcs/"):
                        self.assertTrue(vm.get("readOnly"), f"{vm['mountPath']} must stay readOnly")
                        pvc_key = vm["mountPath"].removeprefix("/pvcs/")
                        self.assertIn(pvc_key, pvc_backup.PVC_POLICIES)

    def test_jellyfin_backup_is_pinned_and_colocated_on_nova(self):
        jf = yaml.safe_load((REPO_ROOT / "kubernetes/apps/media/jellyfin/app/jellyfin-backup.yaml").read_text())
        pod_spec = jf["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        self.assertEqual(pod_spec["nodeSelector"]["kubernetes.io/hostname"], "nova")
        self.assertEqual(jf["spec"]["concurrencyPolicy"], "Forbid")
        self.assertIn("@sha256:", pod_spec["containers"][0]["image"])
        cmd_text = "\n".join(pod_spec["containers"][0]["command"])
        self.assertNotIn("apk add", cmd_text)
        self.assertIn("PRAGMA integrity_check", cmd_text)

    def test_no_delete_flag_and_no_accidental_flux_envsubst(self):
        for rel in (
            "kubernetes/apps/backups/pvc-backup-cronjob.yaml",
            "kubernetes/apps/backups/scripts/run_backup.sh",
            "kubernetes/apps/backups/scripts/pvc_backup.py",
            "kubernetes/apps/backups/scripts/restore_verify.py",
            "kubernetes/apps/backups/prometheusrule.yaml",
            "kubernetes/apps/backups/restore-check/job-template.yaml",
            "kubernetes/apps/media/jellyfin/app/jellyfin-backup.yaml",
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
        self.assertIn("PvcBackupStale", alerts)


class ConcurrentWalAndStagingTests(unittest.TestCase):
    def test_concurrent_wal_writer_online_backup_and_full_staging(self):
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

            # 4. Synthetic Jellyfin snapshot + concurrent WAL writer simulating live frigate DB
            jf_db = root / "src_jf.db"
            _create_sqlite_db(jf_db, table="TypedBaseItems", rows=[(7, "MEDIA_ROW")])
            (pvcs / "jellyfin-config/backups/2026-12-01").mkdir(parents=True)
            shutil.copy2(jf_db, pvcs / "jellyfin-config/backups/2026-12-01/jellyfin.db")
            (pvcs / "jellyfin-config/backups/2026-12-01/config").mkdir(parents=True)
            (pvcs / "jellyfin-config/backups/2026-12-01/config/system.xml").write_text("<Server/>")

            # Live WAL writer thread on synthetic frigate DB
            frigate_dir = pvcs / "frigate-config"
            frigate_dir.mkdir(parents=True)
            live_db = frigate_dir / "frigate.db"
            _create_sqlite_db(live_db, table="event", rows=[(1, "FRIGATE_EVENT_0")])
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
                # Test same-host online SQLite .backup() while WAL writer is active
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

                # Non-DB PVC
                (pvcs / "esphome-config").mkdir(parents=True)
                (pvcs / "esphome-config/washermonitor.yaml").write_text("esphome: {}\n")
                (pvcs / "zwave-js-ui-config/c8927088.jsonl.lock").mkdir(parents=True)
                (pvcs / "zwave-js-ui-config/settings.json").write_text("{}\n")

                manifest = pvc_backup.stage_backups(pvcs, staging, run_id="20261219T080000Z-test")
            finally:
                stop_event.set()
                t.join(timeout=5)

            self.assertEqual(writer_errors, [])
            self.assertEqual(manifest["errors"], [])
            self.assertEqual(manifest["status"], "degraded_unexported_sqlite")
            self.assertEqual([u["pvc"] for u in manifest["unexported_sqlite_stores"]], ["frigate-config"])
            self.assertEqual(manifest["pvcs"]["home-assistant-config"]["status"], "ok")
            self.assertEqual(manifest["pvcs"]["radarr-config"]["status"], "ok")
            self.assertEqual(manifest["pvcs"]["sonarr-config"]["status"], "ok")
            self.assertEqual(manifest["pvcs"]["jellyfin-config"]["status"], "ok")

            manifest_text = (staging / "manifest.json").read_text()
            self.assertNotIn("SECRET_HA_TOKEN", manifest_text)
            self.assertNotIn("SECRET_USER_EMAIL", manifest_text)
            self.assertNotIn("PRIVATE_TITLE", manifest_text)
            self.assertNotIn("MEDIA_ROW", manifest_text)
            self.assertEqual(manifest["pvcs"]["home-assistant-config"]["snapshot"]["verification"]["tables"], {"states": 2})

            # Isolated restore check on staged set
            scratch = root / "restore-scratch"
            report = restore_verify.verify_isolated_restore(
                pvc_name="home-assistant-config",
                scratch_dir=scratch,
                local_set_dir=staging,
            )
            self.assertTrue(report["sha256_matched"])
            self.assertTrue(report["bytes_matched"])
            self.assertEqual(report["integrity_check"], "ok")
            self.assertEqual(report["tables"], {"states": 2})
            self.assertTrue(report["scratch_retained"])
            self.assertTrue((scratch / "restore-check-report.json").is_file())
            self.assertTrue((scratch / "extracted/restored.db").is_file())
            self.assertEqual(stat.S_IMODE(scratch.stat().st_mode), 0o700)
            self.assertNotIn("SECRET_HA_TOKEN", (scratch / "restore-check-report.json").read_text())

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
            self.assertEqual(manifest["status"], "failed")
            self.assertTrue((staging / ".stage-failed").is_file())
            self.assertIn("Non-empty WAL", manifest["errors"][0])

            # 4. Path traversal guard
            with self.assertRaises(ValueError):
                pvc_backup._ensure_within_dir(root, "../../etc/passwd")

            # 5. Unexpected SQLite file in sync PVC
            pvcs2 = root / "pvcs2"
            (pvcs2 / "esphome-config").mkdir(parents=True)
            (pvcs2 / "esphome-config/unexpected.db").write_bytes(b"SQLite format 3\x00")
            m2 = pvc_backup.stage_backups(pvcs2, root / "staging2", run_id="unexpected-db")
            self.assertEqual(m2["status"], "failed")
            self.assertIn("unexpected SQLite", m2["errors"][0])

            # 6. Restore checksum / truncation failure
            pvcs3 = root / "pvcs3"
            _build_ha_tar(
                pvcs3 / "home-assistant-config/backups/Custom_backup_good.tar",
                good_db,
                wal_bytes=b"",
            )
            s3_dir = root / "s3_set"
            m3 = pvc_backup.stage_backups(pvcs3, s3_dir, run_id="good-run")
            self.assertEqual(m3["status"], "succeeded")
            staged_tar = s3_dir / m3["pvcs"]["home-assistant-config"]["snapshot"]["staged_relpath"]
            staged_tar.write_bytes(staged_tar.read_bytes()[:-64])  # truncate artifact in S3 set
            with self.assertRaises(ValueError):
                restore_verify.verify_isolated_restore(
                    pvc_name="home-assistant-config",
                    scratch_dir=root / "restore-fail",
                    local_set_dir=s3_dir,
                )


class UploadScriptRetryAndRetentionTests(unittest.TestCase):
    def test_failure_retry_dated_sets_and_retained_existing_data(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            s3_root = root / "s3"
            aws_log = root / "aws_calls.log"

            # Pre-existing dated backup set that must remain untouched
            prior_file = s3_root / "homeops-backup-nfs/sets/2026-12-18/20261218T080000Z-prev/files/esphome-config/keep.yaml"
            prior_file.parent.mkdir(parents=True)
            prior_file.write_text("retained: true\n")

            # Mock aws CLI supporting `s3 sync` and `s3 cp` without --delete
            mock_aws = fake_bin / "aws"
            mock_aws.write_text(
                """#!/usr/bin/env python3
import os, shutil, sys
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
    rel_dst = dst_uri.replace("s3://boundcorp-backups-eu-north-1/", "")
    dst = s3_root / rel_dst
    dst.mkdir(parents=True, exist_ok=True)
    excludes = [args[i + 1] for i, a in enumerate(args) if a == "--exclude"]
    import fnmatch
    for p in src.rglob("*"):
        if p.is_file():
            rel = p.relative_to(src).as_posix()
            if any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(p.name, pat) for pat in excludes):
                continue
            target = dst / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)
elif args[:2] == ["s3", "cp"]:
    src = Path(args[2])
    dst_uri = args[3]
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

            pvcs = root / "pvcs"
            (pvcs / "esphome-config").mkdir(parents=True)
            (pvcs / "esphome-config/node.yaml").write_text("name: node1\n")
            ha_db = root / "ha.db"
            _create_sqlite_db(ha_db)
            _build_ha_tar(pvcs / "home-assistant-config/backups/Custom_backup_1.tar", ha_db)
            (pvcs / "home-assistant-config/home-assistant_v2.db-wal").write_bytes(b"live-wal")

            # Attempt 1: simulated PVC sync timeout/failure
            staging1 = root / "staging1"
            pvc_backup.stage_backups(pvcs, staging1, run_id="20261219T080000Z-pod1", now_ts=1797667200.0)
            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:{env['PATH']}"
            env["MOCK_S3_ROOT"] = str(s3_root)
            env["MOCK_AWS_LOG"] = str(aws_log)
            env["PVCS_ROOT"] = str(pvcs)
            env["STAGING_DIR"] = str(staging1)
            env["S3_BUCKET"] = "s3://boundcorp-backups-eu-north-1/homeops-backup-nfs"
            env["FAIL_ON_PVC"] = "esphome-config"

            res1 = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertNotEqual(res1.returncode, 0)
            # Failed attempt recorded its status marker, did NOT touch latest-complete, and preserved 2026-12-18
            self.assertTrue((s3_root / "homeops-backup-nfs/status/runs/20261219T080000Z-pod1.json").is_file())
            self.assertFalse((s3_root / "homeops-backup-nfs/status/latest-complete.json").exists())
            self.assertEqual(prior_file.read_text(), "retained: true\n")

            # Attempt 2: retry on same day succeeds under distinct run_id
            staging2 = root / "staging2"
            pvc_backup.stage_backups(pvcs, staging2, run_id="20261219T080600Z-pod2", now_ts=1797667560.0)
            env["STAGING_DIR"] = str(staging2)
            env.pop("FAIL_ON_PVC", None)
            res2 = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertEqual(res2.returncode, 0, res2.stderr + res2.stdout)

            # Both dated runs + prior day's data retained; live WAL excluded from S3 files; latest-complete updated
            self.assertEqual(prior_file.read_text(), "retained: true\n")
            self.assertTrue((s3_root / "homeops-backup-nfs/status/runs/20261219T080000Z-pod1.json").is_file())
            self.assertTrue((s3_root / "homeops-backup-nfs/status/runs/20261219T080600Z-pod2.json").is_file())
            self.assertTrue((s3_root / "homeops-backup-nfs/status/latest-complete.json").is_file())
            set2_root = s3_root / "homeops-backup-nfs/sets/2026-12-19/20261219T080600Z-pod2"
            self.assertTrue((set2_root / "files/esphome-config/node.yaml").is_file())
            self.assertFalse((set2_root / "files/home-assistant-config/home-assistant_v2.db-wal").exists())
            self.assertTrue((set2_root / "snapshots/home-assistant-config/Custom_backup_1.tar").is_file())
            self.assertNotIn("--delete", aws_log.read_text())

            # Attempt 3: staging failure skips bulk upload to bound upload spend
            staging3 = root / "staging3"
            _build_ha_tar(pvcs / "home-assistant-config/backups/Custom_backup_2.tar", ha_db, wal_bytes=b"bad-wal")
            pvc_backup.stage_backups(pvcs, staging3, run_id="20261219T081200Z-pod3", now_ts=1797667920.0)
            env["STAGING_DIR"] = str(staging3)
            res3 = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertNotEqual(res3.returncode, 0)
            self.assertFalse((s3_root / "homeops-backup-nfs/sets/2026-12-19/20261219T081200Z-pod3/files").exists())
            self.assertTrue((s3_root / "homeops-backup-nfs/status/runs/20261219T081200Z-pod3.json").is_file())


if __name__ == "__main__":
    unittest.main()
