"""Tests for offline-verified HomeOps PVC/SQLite backup, conditional S3 uploads, and isolated restore checks.

Run with: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import struct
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
import s3_upload  # noqa: E402


def _has_vec0_runtime() -> bool:
    try:
        return pvc_backup._resolve_vec0_path() is not None
    except ValueError:
        return False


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


def _create_realistic_frigate_vec0_db(path: Path, vec_ext_path: str) -> None:
    """Create a realistic Frigate-like SQLite DB with WAL, events, and populated vec0 tables."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.enable_load_extension(True)
        try:
            conn.load_extension(vec_ext_path)
        finally:
            conn.enable_load_extension(False)

        conn.execute(
            "CREATE TABLE event ("
            "id TEXT PRIMARY KEY, label TEXT NOT NULL, camera TEXT NOT NULL, "
            "start_time REAL NOT NULL, end_time REAL, has_clip INTEGER NOT NULL DEFAULT 1)"
        )
        conn.execute(
            "CREATE TABLE recordings ("
            "id TEXT PRIMARY KEY, camera TEXT NOT NULL, path TEXT NOT NULL, "
            "start_time REAL NOT NULL, end_time REAL NOT NULL, duration REAL NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE reviewsegment ("
            "id TEXT PRIMARY KEY, camera TEXT NOT NULL, start_time REAL NOT NULL, "
            "end_time REAL, severity TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE VIRTUAL TABLE vec_thumbnails USING vec0("
            "id TEXT PRIMARY KEY, thumbnail_embedding FLOAT[4] distance_metric=cosine)"
        )
        conn.execute(
            "CREATE VIRTUAL TABLE vec_descriptions USING vec0("
            "id TEXT PRIMARY KEY, description_embedding FLOAT[4] distance_metric=cosine)"
        )
        conn.execute(
            "INSERT INTO event (id, label, camera, start_time, end_time, has_clip) VALUES (?, ?, ?, ?, ?, ?)",
            ("evt-001", "person", "frigate_doorbell", 1797667000.0, 1797667015.0, 1),
        )
        conn.execute(
            "INSERT INTO event (id, label, camera, start_time, end_time, has_clip) VALUES (?, ?, ?, ?, ?, ?)",
            ("evt-002", "dog", "adventure5m", 1797667100.0, 1797667120.0, 1),
        )
        conn.execute(
            "INSERT INTO recordings (id, camera, path, start_time, end_time, duration) VALUES (?, ?, ?, ?, ?, ?)",
            ("rec-001", "frigate_doorbell", "/media/frigate/rec-001.mp4", 1797667000.0, 1797667010.0, 10.0),
        )
        conn.execute(
            "INSERT INTO reviewsegment (id, camera, start_time, end_time, severity) VALUES (?, ?, ?, ?, ?)",
            ("rev-001", "frigate_doorbell", 1797667000.0, 1797667015.0, "alert"),
        )
        conn.execute(
            "INSERT INTO vec_thumbnails (id, thumbnail_embedding) VALUES (?, ?)",
            ("evt-001", struct.pack("4f", 0.25, 0.5, 0.75, 1.0)),
        )
        conn.execute(
            "INSERT INTO vec_thumbnails (id, thumbnail_embedding) VALUES (?, ?)",
            ("evt-002", struct.pack("4f", 0.1, 0.2, 0.3, 0.4)),
        )
        conn.execute(
            "INSERT INTO vec_descriptions (id, description_embedding) VALUES (?, ?)",
            ("evt-001", struct.pack("4f", 0.9, 0.1, 0.0, 0.2)),
        )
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
    """Install stateful versioned S3 mock supporting s3api conditional ops & lifecycle simulation."""
    mock_aws = fake_bin / "aws"
    mock_aws.write_text(
        """#!/usr/bin/env python3
import base64, hashlib, json, os, sys
from pathlib import Path

state_dir = Path(os.environ["MOCK_S3_STATE"])
blobs_dir = state_dir / "blobs"
blobs_dir.mkdir(parents=True, exist_ok=True)
index_path = state_dir / "versions.json"
uploads_path = state_dir / "mpu.json"
log_path = Path(os.environ["MOCK_AWS_LOG"])

args = sys.argv[1:]
with log_path.open("a") as fh:
    fh.write(" ".join(args) + "\\n")

if "--delete" in args or (len(args) >= 2 and args[0] == "s3api" and args[1] in ("delete-object", "delete-objects", "abort-multipart-upload")):
    sys.stderr.write(f"FORBIDDEN delete/abort command: {args}\\n")
    sys.exit(99)

def load_json(p, default):
    return json.loads(p.read_text()) if p.is_file() else default

def save_json(p, obj):
    p.write_text(json.dumps(obj, indent=2, sort_keys=True))

def parse_flags(rest):
    flags = {}
    pos = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok.startswith("--"):
            key = tok[2:]
            if i + 1 < len(rest) and not rest[i + 1].startswith("--"):
                flags[key] = rest[i + 1]
                i += 2
            else:
                flags[key] = True
                i += 1
        else:
            pos.append(tok)
            i += 1
    return flags, pos

if args[:1] != ["s3api"]:
    sys.stderr.write(f"Unsupported non-s3api command: {args}\\n")
    sys.exit(2)

op = args[1]
flags, pos = parse_flags(args[2:])
bucket = flags.get("bucket", "")
key = flags.get("key", "")
db = load_json(index_path, {})
mpus = load_json(uploads_path, {})
bucket_map = db.setdefault(bucket, {})

def fail_match(env_var):
    sub = os.environ.get(env_var, "")
    return bool(sub and sub in key)

if op == "head-object":
    if fail_match("FAIL_HEAD_SUBSTR"):
        sys.stderr.write(f"simulated head-object error for {key}\\n")
        sys.exit(1)
    versions = bucket_map.get(key, [])
    if not versions:
        sys.stderr.write("An error occurred (404) when calling the HeadObject operation: Not Found\\n")
        sys.exit(254)
    vid = flags.get("version-id")
    entry = next((v for v in versions if v["VersionId"] == vid), None) if vid else versions[-1]
    if entry is None:
        sys.stderr.write("An error occurred (404) when calling the HeadObject operation: Not Found\\n")
        sys.exit(254)
    out = {
        "VersionId": entry["VersionId"],
        "ETag": f'"{entry["ETag"]}"',
        "ContentLength": entry["ContentLength"],
    }
    if flags.get("checksum-mode") == "ENABLED" and "ChecksumSHA256" in entry:
        out["ChecksumSHA256"] = entry["ChecksumSHA256"]
    print(json.dumps(out))

elif op == "put-object":
    if fail_match("FAIL_PUT_SUBSTR"):
        sys.stderr.write(f"simulated put-object error for {key}\\n")
        sys.exit(1)
    if fail_match("RACE_409_SUBSTR"):
        sys.stderr.write("An error occurred (ConditionalRequestConflict) when calling the PutObject operation: 409\\n")
        sys.exit(254)
    body_path = Path(flags["body"])
    data = body_path.read_bytes()
    actual_b64 = base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")
    if flags.get("checksum-algorithm") == "SHA256" and flags.get("checksum-sha256") != actual_b64:
        sys.stderr.write("An error occurred (BadDigest) when calling the PutObject operation: ChecksumSHA256 mismatch\\n")
        sys.exit(254)

    versions = bucket_map.get(key, [])
    if flags.get("if-none-match") == "*" and versions:
        sys.stderr.write("An error occurred (PreconditionFailed) when calling the PutObject operation: 412\\n")
        sys.exit(254)
    if "if-match" in flags:
        if not versions or versions[-1]["ETag"] != str(flags["if-match"]).strip('"'):
            sys.stderr.write("An error occurred (PreconditionFailed) when calling the PutObject operation: 412\\n")
            sys.exit(254)

    vid = f"v{len(versions) + 1}-{hashlib.sha256((key + str(len(versions))).encode()).hexdigest()[:8]}"
    etag = hashlib.md5(data).hexdigest()
    blob_file = blobs_dir / f"{hashlib.sha256(key.encode()).hexdigest()}_{vid}.bin"
    blob_file.write_bytes(data)
    for v in versions:
        v["IsLatest"] = False
    versions.append({
        "VersionId": vid,
        "ETag": etag,
        "ContentLength": len(data),
        "ChecksumSHA256": actual_b64,
        "IsLatest": True,
        "BlobFile": blob_file.name,
    })
    bucket_map[key] = versions
    save_json(index_path, db)
    print(json.dumps({"VersionId": vid, "ETag": f'"{etag}"', "ChecksumSHA256": actual_b64}))

elif op == "create-multipart-upload":
    uid = f"mpu-{len(mpus) + 1}"
    mpus[uid] = {"bucket": bucket, "key": key, "parts": {}}
    save_json(uploads_path, mpus)
    print(json.dumps({"UploadId": uid}))

elif op == "upload-part":
    uid = flags["upload-id"]
    pnum = str(flags["part-number"])
    data = Path(flags["body"]).read_bytes()
    actual_b64 = base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")
    if flags.get("checksum-algorithm") == "SHA256" and flags.get("checksum-sha256") != actual_b64:
        sys.stderr.write("An error occurred (BadDigest) when calling the UploadPart operation\\n")
        sys.exit(254)
    pfile = blobs_dir / f"{uid}_part_{pnum}.bin"
    pfile.write_bytes(data)
    etag = hashlib.md5(data).hexdigest()
    mpus[uid]["parts"][pnum] = {"BlobFile": pfile.name, "ETag": etag, "ChecksumSHA256": actual_b64}
    save_json(uploads_path, mpus)
    print(json.dumps({"ETag": f'"{etag}"', "ChecksumSHA256": actual_b64}))

elif op == "complete-multipart-upload":
    uid = flags["upload-id"]
    versions = bucket_map.get(key, [])
    if flags.get("if-none-match") == "*" and versions:
        sys.stderr.write("An error occurred (PreconditionFailed) when calling the CompleteMultipartUpload operation: 412\\n")
        sys.exit(254)
    mpu_req = json.loads(flags["multipart-upload"])
    parts = sorted(mpu_req["Parts"], key=lambda p: p["PartNumber"])
    combined = bytearray()
    raw_digests = bytearray()
    for p in parts:
        rec = mpus[uid]["parts"][str(p["PartNumber"])]
        pdata = (blobs_dir / rec["BlobFile"]).read_bytes()
        combined.extend(pdata)
        raw_digests.extend(base64.b64decode(rec["ChecksumSHA256"]))
    if "mpu-object-size" in flags and int(flags["mpu-object-size"]) != len(combined):
        sys.stderr.write("An error occurred (InvalidRequest) when calling CompleteMultipartUpload: size mismatch\\n")
        sys.exit(254)
    comp_b64 = base64.b64encode(hashlib.sha256(bytes(raw_digests)).digest()).decode("ascii")
    if "checksum-sha256" in flags and flags["checksum-sha256"] != comp_b64:
        sys.stderr.write("An error occurred (BadDigest) when calling CompleteMultipartUpload: composite checksum mismatch\\n")
        sys.exit(254)
    vid = f"v{len(versions) + 1}-mpu{len(parts)}"
    etag = f"{hashlib.md5(bytes(combined)).hexdigest()}-{len(parts)}"
    blob_file = blobs_dir / f"{hashlib.sha256(key.encode()).hexdigest()}_{vid}.bin"
    blob_file.write_bytes(bytes(combined))
    for v in versions:
        v["IsLatest"] = False
    chk_full = f"{comp_b64}-{len(parts)}"
    versions.append({
        "VersionId": vid,
        "ETag": etag,
        "ContentLength": len(combined),
        "ChecksumSHA256": chk_full,
        "IsLatest": True,
        "BlobFile": blob_file.name,
    })
    bucket_map[key] = versions
    save_json(index_path, db)
    print(json.dumps({"VersionId": vid, "ETag": f'"{etag}"', "ChecksumSHA256": chk_full}))

elif op == "get-object":
    outfile = Path(pos[0])
    versions = bucket_map.get(key, [])
    if not versions:
        sys.stderr.write("An error occurred (NoSuchKey) when calling the GetObject operation\\n")
        sys.exit(254)
    vid = flags.get("version-id")
    entry = next((v for v in versions if v["VersionId"] == vid), None) if vid else versions[-1]
    if entry is None:
        sys.stderr.write("An error occurred (NoSuchVersion) when calling the GetObject operation\\n")
        sys.exit(254)
    data = (blobs_dir / entry["BlobFile"]).read_bytes()
    outfile.parent.mkdir(parents=True, exist_ok=True)
    outfile.write_bytes(data)
    returned_vid = os.environ.get("MOCK_GET_WRONG_VID") or entry["VersionId"]
    out = {
        "VersionId": returned_vid,
        "ETag": f'"{entry["ETag"]}"',
        "ContentLength": entry["ContentLength"],
    }
    if flags.get("checksum-mode") == "ENABLED" and "ChecksumSHA256" in entry:
        out["ChecksumSHA256"] = entry["ChecksumSHA256"]
    print(json.dumps(out))

else:
    sys.stderr.write(f"Unsupported s3api op: {op}\\n")
    sys.exit(2)
""",
        encoding="utf-8",
    )
    mock_aws.chmod(0o755)
    return mock_aws


def _expire_noncurrent_versions_30d(state_dir: Path) -> int:
    """Simulate S3 lifecycle rule `retain-noncurrent-backups-30-days` (NoncurrentVersionExpiration: 30)."""
    index_path = state_dir / "versions.json"
    blobs_dir = state_dir / "blobs"
    db = json.loads(index_path.read_text())
    removed = 0
    for bucket_map in db.values():
        for key, versions in bucket_map.items():
            kept = []
            for v in versions:
                if v.get("IsLatest"):
                    kept.append(v)
                else:
                    bf = blobs_dir / v["BlobFile"]
                    if bf.is_file():
                        bf.unlink()
                    removed += 1
            bucket_map[key] = kept
    index_path.write_text(json.dumps(db, indent=2, sort_keys=True))
    return removed


@unittest.skipIf(yaml is None, "PyYAML is required for manifest YAML policy checks")
class ManifestPolicyTests(unittest.TestCase):
    def test_every_cronjob_mount_has_explicit_policy_and_pinned_runtime_images(self):
        docs = list(yaml.safe_load_all((REPO_ROOT / "kubernetes/apps/backups/pvc-backup-cronjob.yaml").read_text()))
        cron = next(d for d in docs if d and d.get("kind") == "CronJob")
        pod_spec = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]

        self.assertEqual(cron["spec"]["concurrencyPolicy"], "Forbid")
        self.assertEqual(cron["spec"]["timeZone"], "America/Los_Angeles")
        self.assertEqual(cron["spec"]["jobTemplate"]["spec"]["backoffLimit"], 1)
        self.assertGreater(cron["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"], 0)
        self.assertFalse(pod_spec["automountServiceAccountToken"])

        init_img = pod_spec["initContainers"][0]["image"]
        upload_img = pod_spec["containers"][0]["image"]
        self.assertIn("frigate:0.18.2@sha256:", init_img)
        self.assertIn("amazon/aws-cli:2.37.8@sha256:", upload_img)

        for policy in pvc_backup.PVC_POLICIES.values():
            self.assertNotEqual(policy.strategy, "app_export_or_pending")
        self.assertTrue(pvc_backup.PVC_POLICIES["frigate-config"].require_vec0)

        for container_group in (pod_spec["initContainers"], pod_spec["containers"]):
            for c in container_group:
                self.assertIn("@sha256:", c["image"], f"Unpinned image in {c['name']}")
                self.assertIn("resources", c)
                env_names = {e["name"] for e in c.get("env", [])}
                self.assertIn("TMPDIR", env_names)
                for vm in c["volumeMounts"]:
                    if vm["mountPath"].startswith("/pvcs/"):
                        self.assertTrue(vm.get("readOnly"), f"{vm['mountPath']} must stay readOnly")
                        pvc_key = vm["mountPath"].removeprefix("/pvcs/")
                        self.assertIn(pvc_key, pvc_backup.PVC_POLICIES)

        ks = yaml.safe_load((REPO_ROOT / "kubernetes/apps/backups/kustomization.yaml").read_text())
        cm_files = ks["configMapGenerator"][0]["files"]
        self.assertIn("s3_upload.py=scripts/s3_upload.py", cm_files)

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
        self.assertIn("is_symlink", cmd_text)

        ks = yaml.safe_load((REPO_ROOT / "kubernetes/apps/media/jellyfin/app/kustomization.yaml").read_text())
        self.assertIn("./prometheusrule.yaml", ks["resources"])
        jf_rule = yaml.safe_load((REPO_ROOT / "kubernetes/apps/media/jellyfin/app/prometheusrule.yaml").read_text())
        jf_alerts = {r["alert"]: r for r in jf_rule["spec"]["groups"][0]["rules"]}
        self.assertIn("JellyfinBackupPodFailed", jf_alerts)
        self.assertIn("JellyfinBackupJobFailed", jf_alerts)
        self.assertIn("JellyfinBackupStale", jf_alerts)

    def test_restore_job_template_pins_version_id_and_retains_scratch(self):
        job_text = (REPO_ROOT / "kubernetes/apps/backups/restore-check/job-template.yaml").read_text()
        job = yaml.safe_load(job_text)
        self.assertNotIn("ttlSecondsAfterFinished", job["spec"])
        init_c = job["spec"]["template"]["spec"]["initContainers"][0]
        verify_c = job["spec"]["template"]["spec"]["containers"][0]
        self.assertIn("amazon/aws-cli:2.37.8@sha256:", init_c["image"])
        self.assertIn("frigate:0.18.2@sha256:", verify_c["image"])
        init_cmd = "\n".join(init_c["command"])
        self.assertIn("SNAPSHOT_RELPATH", init_cmd)
        self.assertIn("s3_version_id", init_cmd)
        self.assertIn("--version-id", init_cmd)
        self.assertIn("s3api", init_cmd)
        self.assertIn("get-object", init_cmd)

    def test_no_delete_abort_sync_or_accidental_flux_envsubst(self):
        for rel in (
            "kubernetes/apps/backups/pvc-backup-cronjob.yaml",
            "kubernetes/apps/backups/scripts/run_backup.sh",
            "kubernetes/apps/backups/scripts/s3_upload.py",
            "kubernetes/apps/backups/scripts/pvc_backup.py",
            "kubernetes/apps/backups/scripts/restore_verify.py",
            "kubernetes/apps/backups/prometheusrule.yaml",
            "kubernetes/apps/backups/restore-check/job-template.yaml",
            "kubernetes/apps/media/jellyfin/app/jellyfin-backup.yaml",
            "kubernetes/apps/media/jellyfin/app/prometheusrule.yaml",
        ):
            text = (REPO_ROOT / rel).read_text()
            self.assertNotIn("--delete", text, f"--delete must not appear in {rel}")
            self.assertNotIn("delete-object", text, f"delete-object must not appear in {rel}")
            self.assertNotIn("abort-multipart-upload", text, f"abort-multipart-upload must not appear in {rel}")
            self.assertNotIn("s3 rm", text, f"s3 rm must not appear in {rel}")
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
            for missing_pvc in ("frigate-config", "grafana", "sabnzbd-config"):
                self.assertEqual(manifest["pvcs"][missing_pvc]["status"], "failed")
                self.assertEqual(manifest["pvcs"][missing_pvc]["failure_reason"], "missing_exporter")
                self.assertTrue(manifest["pvcs"][missing_pvc]["sync_non_db"])
            self.assertEqual(
                [u["pvc"] for u in manifest["unexported_sqlite_stores"]],
                ["frigate-config", "grafana", "sabnzbd-config"],
            )
            self.assertEqual(manifest["pvcs"]["home-assistant-config"]["status"], "ok")
            self.assertEqual(manifest["pvcs"]["radarr-config"]["status"], "ok")
            self.assertEqual(manifest["pvcs"]["sonarr-config"]["status"], "ok")
            self.assertEqual(manifest["pvcs"]["jellyfin-config"]["status"], "ok")
            self.assertEqual(manifest["pvcs"]["syncthing-config"]["status"], "ok")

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

            with self.assertRaises(ValueError):
                restore_verify.verify_isolated_restore(
                    pvc_name="home-assistant-config",
                    scratch_dir=root / "restore-refused",
                    local_set_dir=staging,
                )

    def test_corrupt_truncated_wal_and_traversal_rejections(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            trunc = root / "trunc.db"
            trunc.write_bytes(b"SQLite format 3\x00" + b"\x00" * 10)
            with self.assertRaises(ValueError):
                pvc_backup.verify_sqlite_offline(trunc)

            corrupt = root / "corrupt.db"
            _create_sqlite_db(corrupt)
            raw = bytearray(corrupt.read_bytes())
            raw[-50:] = b"\xff" * 50
            corrupt.write_bytes(bytes(raw))
            with self.assertRaises(ValueError):
                pvc_backup.verify_sqlite_offline(corrupt)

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

            with self.assertRaises(ValueError):
                pvc_backup._ensure_within_dir(root, "../../etc/passwd")
            with self.assertRaises(ValueError):
                pvc_backup._ensure_within_dir(root, "/etc/passwd")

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
                            "s3_version_id": "v1-good",
                            "sha256": digest,
                            "bytes": size,
                        },
                    }
                },
            }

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

            # Missing s3_version_id must fail closed by default
            no_vid_m = json.loads(json.dumps(base_manifest))
            del no_vid_m["pvcs"]["home-assistant-config"]["snapshot"]["s3_version_id"]
            (s3_set / "manifest.json").write_text(json.dumps(no_vid_m))
            with self.assertRaises(ValueError):
                restore_verify.verify_isolated_restore(
                    pvc_name="home-assistant-config",
                    scratch_dir=root / "restore-no-vid",
                    local_set_dir=s3_set,
                )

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

            (s3_set / "manifest.json").write_text(json.dumps(base_manifest))
            good_tar.write_bytes(good_tar.read_bytes()[:-64])
            with self.assertRaises(ValueError):
                restore_verify.verify_isolated_restore(
                    pvc_name="home-assistant-config",
                    scratch_dir=root / "restore-fail",
                    local_set_dir=s3_set,
                )

    def test_frigate_vec0_missing_extension_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Even without vec0 loaded, a DB claiming vec0 in sqlite_master must fail closed
            # when SQLITE_VEC_PATH points to a nonexistent extension.
            db = root / "frigate_stub.db"
            conn = sqlite3.connect(str(db))
            try:
                conn.execute("CREATE TABLE event (id TEXT PRIMARY KEY)")
                conn.execute("INSERT INTO event VALUES ('e1')")
                conn.commit()
            finally:
                conn.close()

            old_env = os.environ.get("SQLITE_VEC_PATH")
            os.environ["SQLITE_VEC_PATH"] = str(root / "missing_vec0.so")
            try:
                with self.assertRaises(ValueError):
                    pvc_backup.verify_sqlite_offline(db, require_vec0=True)
            finally:
                if old_env is None:
                    os.environ.pop("SQLITE_VEC_PATH", None)
                else:
                    os.environ["SQLITE_VEC_PATH"] = old_env

    @unittest.skipUnless(
        _has_vec0_runtime() or os.environ.get("REQUIRE_VEC0_TESTS") == "1",
        "vec0.so extension not installed in this Python runtime",
    )
    def test_realistic_frigate_vec0_schema_vector_backup_and_restore(self):
        vec_ext = pvc_backup._resolve_vec0_path()
        self.assertIsNotNone(vec_ext)
        assert vec_ext is not None

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pvcs = root / "pvcs"
            live_db = root / "live_frigate.db"
            _create_realistic_frigate_vec0_db(live_db, vec_ext)

            # Export realistic WAL + vec0 database via sqlite3.backup() into frigate-config/backups/
            exported = pvcs / "frigate-config/backups/frigate-2026-12-19T233000Z.db"
            exported.parent.mkdir(parents=True, exist_ok=True)
            src = sqlite3.connect(f"file:{live_db}?mode=ro", uri=True, timeout=10.0)
            dst = sqlite3.connect(str(exported))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()

            # Missing vec0 extension MUST fail closed on realistic vec0 DB
            with self.assertRaises(ValueError):
                pvc_backup.verify_sqlite_offline(exported, vec_ext_path=str(root / "nope.so"))

            # Full staging verification with vec0 extension succeeds and records counts
            staging = root / "staging"
            manifest = pvc_backup.stage_backups(pvcs, staging, run_id="vec0-run-1")
            self.assertEqual(manifest["staging_status"], "succeeded", manifest["errors"])
            snap = manifest["pvcs"]["frigate-config"]["snapshot"]
            ver = snap["verification"]
            self.assertEqual(ver["integrity_check"], "ok")
            self.assertEqual(ver["quick_check"], "ok")
            self.assertIn("vec_thumbnails", ver["vec0_tables"])
            self.assertIn("vec_descriptions", ver["vec0_tables"])
            self.assertEqual(ver["tables"]["event"], 2)
            self.assertEqual(ver["tables"]["recordings"], 1)
            self.assertEqual(ver["tables"]["reviewsegment"], 1)
            self.assertEqual(ver["tables"]["vec_thumbnails"], 2)
            self.assertEqual(ver["tables"]["vec_descriptions"], 1)

            # Isolated restore verification of realistic Frigate vec0 snapshot
            snap["s3_version_id"] = "v1-vec0"
            manifest["status"] = "succeeded"
            (staging / "manifest.json").write_text(json.dumps(manifest))
            report = restore_verify.verify_isolated_restore(
                pvc_name="frigate-config",
                scratch_dir=root / "restore-vec0",
                local_set_dir=staging,
            )
            self.assertEqual(report["integrity_check"], "ok")
            self.assertEqual(report["tables"]["vec_thumbnails"], 2)
            self.assertIn("vec_thumbnails", report["vec0_tables"])

            # Corrupting vector chunk shadow table fails closed even if SQLite B-tree pages remain intact
            corrupted = root / "corrupted_vec0.db"
            shutil.copy2(exported, corrupted)
            cconn = sqlite3.connect(str(corrupted))
            try:
                cconn.execute("UPDATE vec_thumbnails_vector_chunks00 SET vectors = X'DEADBEEF'")
                cconn.commit()
            finally:
                cconn.close()
            with self.assertRaises(ValueError):
                pvc_backup.verify_sqlite_offline(corrupted, require_vec0=True)


class VersionedConditionalUploadAndRestoreTests(unittest.TestCase):
    def _setup_env(self, root: Path):
        fake_bin = root / "bin"
        fake_bin.mkdir(exist_ok=True)
        s3_state = root / "s3_state"
        s3_state.mkdir(exist_ok=True)
        aws_log = root / "aws_calls.log"
        _install_mock_aws(fake_bin)

        env = os.environ.copy()
        env["PATH"] = f"{fake_bin}:{env['PATH']}"
        env["MOCK_S3_STATE"] = str(s3_state)
        env["MOCK_AWS_LOG"] = str(aws_log)
        env["S3_BUCKET"] = "s3://boundcorp-backups-eu-north-1/homeops-backup-nfs"
        return s3_state, aws_log, env

    def _s3_index(self, s3_state: Path) -> dict[str, list[dict[str, object]]]:
        return json.loads((s3_state / "versions.json").read_text())["boundcorp-backups-eu-north-1"]

    def _read_s3_version(self, s3_state: Path, key: str, version_id: str | None = None) -> bytes:
        versions = self._s3_index(s3_state)[key]
        entry = next(v for v in versions if v["VersionId"] == version_id) if version_id else versions[-1]
        return (s3_state / "blobs" / entry["BlobFile"]).read_bytes()

    def test_conditional_puts_version_pinning_dedup_30d_lifecycle_and_exact_restore(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s3_state, aws_log, env = self._setup_env(root)

            pvcs = root / "pvcs"
            (pvcs / "esphome-config").mkdir(parents=True)
            (pvcs / "esphome-config/node.yaml").write_text("name: node1\n")
            (pvcs / "birdweather-media").mkdir(parents=True)
            (pvcs / "birdweather-media/sound.wav").write_bytes(b"RIFFdata-unchanged")
            (pvcs / "birdweather-media/dangling.link").symlink_to("/nonexistent/target")

            ha_db = root / "ha.db"
            _create_sqlite_db(ha_db, table="states", rows=[(1, "SECRET_TOKEN")])
            _build_ha_tar(pvcs / "home-assistant-config/backups/Custom_backup_1.tar", ha_db)
            (pvcs / "home-assistant-config/home-assistant_v2.db-wal").write_bytes(b"live-wal")
            (pvcs / "home-assistant-config/configuration.yaml").write_text("homeassistant: {}\n")

            env["PVCS_ROOT"] = str(pvcs)

            # 1. Failure injection: single PVC put failure isolates failure
            staging1 = root / "staging1"
            pvc_backup.stage_backups(pvcs, staging1, run_id="20261219T080000Z-pod1", now_ts=1797667200.0)
            env["STAGING_DIR"] = str(staging1)
            env["FAIL_HEAD_SUBSTR"] = hashlib.sha256(b"name: node1\n").hexdigest()
            res1 = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertNotEqual(res1.returncode, 0)
            idx1 = self._s3_index(s3_state)
            run1_marker = json.loads(
                self._read_s3_version(s3_state, "homeops-backup-nfs/status/runs/20261219T080000Z-pod1.json")
            )
            self.assertEqual(run1_marker["status"], "partial")
            self.assertFalse(run1_marker["complete"])
            self.assertEqual(run1_marker["upload_failed_pvcs"], ["esphome-config"])
            self.assertNotIn("homeops-backup-nfs/status/latest-complete.json", idx1)
            env.pop("FAIL_HEAD_SUBSTR", None)

            # 2. Failure injection: set manifest.json upload fails -> run status marker must NOT say succeeded
            staging2 = root / "staging2"
            pvc_backup.stage_backups(pvcs, staging2, run_id="20261219T080200Z-pod2", now_ts=1797667320.0)
            env["STAGING_DIR"] = str(staging2)
            env["FAIL_PUT_SUBSTR"] = "sets/2026-12-19/20261219T080200Z-pod2/manifest.json"
            res2 = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertNotEqual(res2.returncode, 0)
            run2_marker = json.loads(
                self._read_s3_version(s3_state, "homeops-backup-nfs/status/runs/20261219T080200Z-pod2.json")
            )
            self.assertNotEqual(run2_marker["status"], "succeeded")
            self.assertFalse(run2_marker["complete"])
            env.pop("FAIL_PUT_SUBSTR", None)

            # 3. Healthy Run 3 -> succeeds, uses content-addressed blobs & exact VersionIds
            staging3 = root / "staging3"
            pvc_backup.stage_backups(pvcs, staging3, run_id="20261219T080600Z-pod3", now_ts=1797667560.0)
            env["STAGING_DIR"] = str(staging3)
            res3 = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertEqual(res3.returncode, 0, res3.stderr + res3.stdout)

            idx3 = self._s3_index(s3_state)
            # Never writes to mutable files/ stable keys
            self.assertFalse(any(k.startswith("homeops-backup-nfs/files/") for k in idx3))
            set3_prefix = "homeops-backup-nfs/sets/2026-12-19/20261219T080600Z-pod3"
            m3 = json.loads(self._read_s3_version(s3_state, f"{set3_prefix}/manifest.json"))
            self.assertEqual(m3["status"], "succeeded")
            self.assertTrue(m3["complete"])
            ha_snap3 = m3["pvcs"]["home-assistant-config"]["snapshot"]
            self.assertTrue(ha_snap3["s3_version_id"])
            self.assertEqual(ha_snap3["s3_key"], f"{set3_prefix}/{ha_snap3['staged_relpath']}")

            # 4. Modify esphome-config/node.yaml, keep birdweather sound.wav unchanged, run Run 4
            (pvcs / "esphome-config/node.yaml").write_text("name: node1-updated\n")
            ha_db2 = root / "ha2.db"
            _create_sqlite_db(ha_db2, table="states", rows=[(1, "SECRET_TOKEN"), (2, "NEW_ROW")])
            _build_ha_tar(pvcs / "home-assistant-config/backups/Custom_backup_2.tar", ha_db2)
            staging4 = root / "staging4"
            pvc_backup.stage_backups(pvcs, staging4, run_id="20261220T080600Z-pod4", now_ts=1797753960.0)
            env["STAGING_DIR"] = str(staging4)
            res4 = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertEqual(res4.returncode, 0, res4.stderr + res4.stdout)

            set4_prefix = "homeops-backup-nfs/sets/2026-12-20/20261220T080600Z-pod4"
            m4 = json.loads(self._read_s3_version(s3_state, f"{set4_prefix}/manifest.json"))
            # Unchanged birdweather blob reused without re-upload
            self.assertEqual(m4["pvcs"]["birdweather-media"]["files_index"]["reused_blobs"], 1)
            self.assertEqual(m4["pvcs"]["birdweather-media"]["files_index"]["uploaded_new_blobs"], 0)
            # Modified node.yaml got a NEW content-addressed blob key (no overwrite)
            node1_hash = hashlib.sha256(b"name: node1\n").hexdigest()
            node2_hash = hashlib.sha256(b"name: node1-updated\n").hexdigest()
            self.assertNotEqual(node1_hash, node2_hash)

            # Simulate 30-day NoncurrentVersionExpiration lifecycle rule:
            # All immutable blobs, files-index, snapshots, and manifests MUST survive because IsLatest=True!
            expired = _expire_noncurrent_versions_30d(s3_state)
            self.assertEqual(expired, 1)  # Only the 1 prior version of mutable latest-complete.json expired

            # Verify Run 3 old esphome node.yaml blob still exists intact!
            self.assertEqual(
                self._read_s3_version(s3_state, f"homeops-backup-nfs/content/sha256/{node1_hash}"),
                b"name: node1\n",
            )

            # 5. Simulate an out-of-band corrupt v2 overwrite on Run 3's snapshot key in S3;
            # restore_verify MUST still fetch exact pinned v1 via --version-id and succeed!
            ha_key3 = ha_snap3["s3_key"]
            versions_db = json.loads((s3_state / "versions.json").read_text())
            v_list = versions_db["boundcorp-backups-eu-north-1"][ha_key3]
            for v in v_list:
                v["IsLatest"] = False
            corrupt_blob = s3_state / "blobs" / "corrupt_v2.bin"
            corrupt_blob.write_bytes(b"TAMPERED_LATEST_VERSION")
            v_list.append({
                "VersionId": "v2-tampered",
                "ETag": hashlib.md5(b"TAMPERED_LATEST_VERSION").hexdigest(),
                "ContentLength": 23,
                "ChecksumSHA256": base64.b64encode(hashlib.sha256(b"TAMPERED_LATEST_VERSION").digest()).decode("ascii"),
                "IsLatest": True,
                "BlobFile": corrupt_blob.name,
            })
            (s3_state / "versions.json").write_text(json.dumps(versions_db, indent=2, sort_keys=True))

            old_path = os.environ["PATH"]
            os.environ["PATH"] = env["PATH"]
            os.environ["MOCK_S3_STATE"] = env["MOCK_S3_STATE"]
            os.environ["MOCK_AWS_LOG"] = env["MOCK_AWS_LOG"]
            try:
                scratch = root / "restore-s3-pinned"
                report = restore_verify.verify_isolated_restore(
                    pvc_name="home-assistant-config",
                    scratch_dir=scratch,
                    set_prefix=f"s3://boundcorp-backups-eu-north-1/{set3_prefix}",
                )
                self.assertTrue(report["version_id_pinned"])
                self.assertEqual(report["s3_version_id"], ha_snap3["s3_version_id"])
                self.assertTrue(report["sha256_matched"])
                self.assertEqual(report["tables"], {"states": 1})
                self.assertEqual(stat.S_IMODE(scratch.stat().st_mode), 0o700)

                # Fail closed if S3 returns wrong VersionId on get-object
                os.environ["MOCK_GET_WRONG_VID"] = "v999-wrong"
                with self.assertRaises(ValueError):
                    restore_verify.verify_isolated_restore(
                        pvc_name="home-assistant-config",
                        scratch_dir=root / "restore-wrong-vid",
                        set_prefix=f"s3://boundcorp-backups-eu-north-1/{set3_prefix}",
                    )
            finally:
                os.environ.pop("MOCK_GET_WRONG_VID", None)
                os.environ["PATH"] = old_path
                os.environ.pop("MOCK_S3_STATE", None)
                os.environ.pop("MOCK_AWS_LOG", None)

            log_text = aws_log.read_text()
            self.assertIn("--if-none-match *", log_text)
            self.assertIn("--version-id", log_text)
            self.assertNotIn("--delete", log_text)

    def test_version_races_collisions_and_multipart_if_none_match(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s3_state, aws_log, env = self._setup_env(root)

            pvcs = root / "pvcs"
            (pvcs / "esphome-config").mkdir(parents=True)
            # 100 KiB file to test multipart upload (> single_put_max_bytes=64 KiB, part=40 KiB -> 3 parts)
            payload = b"ESPHOME_CONFIG_DATA_" * 5120
            (pvcs / "esphome-config/large.bin").write_bytes(payload)

            ha_db = root / "ha.db"
            _create_sqlite_db(ha_db, table="states", rows=[(1, "ROW1")])
            _build_ha_tar(pvcs / "home-assistant-config/backups/Custom_backup_1.tar", ha_db)

            env["PVCS_ROOT"] = str(pvcs)
            env["S3_SINGLE_PUT_MAX_BYTES"] = "65536"
            env["S3_MULTIPART_PART_BYTES"] = "40960"

            # 1. Multipart upload succeeds with IfNoneMatch=* and exact VersionId
            staging1 = root / "staging1"
            pvc_backup.stage_backups(pvcs, staging1, run_id="20261219T090000Z-race1", now_ts=1797670800.0)
            env["STAGING_DIR"] = str(staging1)
            res1 = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertEqual(res1.returncode, 0, res1.stderr + res1.stdout)
            log_text = aws_log.read_text()
            self.assertIn("create-multipart-upload", log_text)
            self.assertIn("complete-multipart-upload", log_text)
            self.assertNotIn("abort-multipart-upload", log_text)

            # 2. Re-running with the SAME RUN_ID MUST fail closed on 412 IfNoneMatch=* (no overwrite!)
            res_dup = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertNotEqual(res_dup.returncode, 0)
            self.assertIn("PreconditionFailed", res_dup.stderr)

            # 3. Corrupted pre-existing content-addressed blob (size/checksum mismatch) fails closed!
            bad_bytes = b"CORRUPT_CONTENT_ON_S3"
            bad_key = f"homeops-backup-nfs/content/sha256/{hashlib.sha256(bad_bytes).hexdigest()}"
            vdb = json.loads((s3_state / "versions.json").read_text())
            vdb["boundcorp-backups-eu-north-1"][bad_key] = [{
                "VersionId": "v1-corrupt",
                "ETag": "deadbeef",
                "ContentLength": 999999,
                "ChecksumSHA256": "WRONG==",
                "IsLatest": True,
                "BlobFile": "missing.bin",
            }]
            (s3_state / "versions.json").write_text(json.dumps(vdb))
            (pvcs / "esphome-config/bad.bin").write_bytes(bad_bytes)
            staging2 = root / "staging2"
            pvc_backup.stage_backups(pvcs, staging2, run_id="20261219T090500Z-corrupt", now_ts=1797671100.0)
            env["STAGING_DIR"] = str(staging2)
            res_bad = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertNotEqual(res_bad.returncode, 0)
            run2_marker = json.loads(
                (s3_state / "blobs" / self._s3_index(s3_state)["homeops-backup-nfs/status/runs/20261219T090500Z-corrupt.json"][-1]["BlobFile"]).read_text()
            )
            self.assertEqual(run2_marker["upload_failed_pvcs"], ["esphome-config"])
            self.assertEqual(run2_marker["status"], "partial")


if __name__ == "__main__":
    unittest.main()
