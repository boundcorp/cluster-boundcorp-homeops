"""Tests for offline-verified HomeOps PVC/SQLite backup, persistent boto3/botocore
conditional S3 uploads, exact VersionId restores, >64MiB COMPOSITE multipart,
vec0 compatibility, and actual count-scaled pinned-container overhead/bounds.

Run with: python3 -m unittest discover -s tests -p 'test_pvc_backup.py' -v
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import re
import shutil
import socketserver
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
from unittest import mock
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
import zipfile

try:
    import yaml
except ImportError:
    yaml = None

try:
    import boto3
    from botocore.exceptions import ParamValidationError
    from botocore.response import StreamingBody
    from botocore.stub import ANY, Stubber
except ImportError:
    boto3 = None
    ParamValidationError = None
    StreamingBody = None
    ANY = None
    Stubber = None

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "kubernetes/apps/backups/scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import pvc_backup  # noqa: E402
import restore_verify  # noqa: E402
import s3_upload  # noqa: E402

PINNED_SDK_IMAGE = (
    "public.ecr.aws/lambda/python:3.12@sha256:9935ca3dbb043ffd9655914870cb24ee6700649cb69782761c630a5c4d490eb6"
)
PINNED_FRIGATE_IMAGE = (
    "ghcr.io/blakeblackshear/frigate:0.18.2@sha256:fd60f99ffd4eb6c42360ed4e14953e270586f239309ab3983e55b2e97ffac09a"
)

# Observed read-only aggregate file counts across 17 live HomeOps mounts (2026-12-19):
# syncthing=17, birdweather=779, esphome=6119, frigate=4, home-assistant=2658,
# mosquitto=1, recipes-media=23, recipes-static=6868, speakr-instance=0,
# speakr-uploads=16, zwave-js-ui=5533, filebrowser=1, radarr=629, sabnzbd=15,
# sonarr=1106, grafana=551, jellyfin=30244 => total 54,564 files.
# satisfactory-saved & satisfactory-backups had no running pod in games namespace.
OBSERVED_LIVE_FILE_COUNTS: dict[str, int] = {
    "birdweather-media": 779,
    "esphome-config": 6119,
    "filebrowser-config": 1,
    "frigate-config": 4,
    "grafana": 551,
    "home-assistant-config": 2658,
    "jellyfin-config": 30244,
    "mosquitto-config": 1,
    "radarr-config": 629,
    "recipes-media": 23,
    "recipes-static": 6868,
    "sabnzbd-config": 15,
    "sonarr-config": 1106,
    "speakr-instance": 0,
    "speakr-uploads": 16,
    "syncthing-config": 17,
    "zwave-js-ui-config": 5533,
}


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


class MockVersionedS3State:
    """Thread-safe in-memory versioned S3 backend with lifecycle & checksum simulation."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.buckets: dict[str, dict[str, list[dict[str, object]]]] = {}
        self.uploads: dict[str, dict[str, object]] = {}
        self.head_calls: list[str] = []
        self.put_calls: list[str] = []
        self.get_calls: list[str] = []
        self.delete_calls: list[str] = []
        self.completed_uploads: list[str] = []
        self.last_complete_headers: dict[str, dict[str, str]] = {}
        self.fail_head_substr: str = ""
        self.fail_put_substr: str = ""
        self.race_409_substr: str = ""
        self.inject_race_on_key: dict[str, bytes] = {}
        self.early_close_412_keys: set[str] = set()
        self.omit_checksum_header_for: set[str] = set()
        self.composite_checksum_for: set[str] = set()
        self.transient_503_once: list[tuple[str, str]] = []  # (METHOD, key)
        self.wrong_get_version_id: str = ""
        self.corrupt_get_data_for: set[str] = set()

    def bucket_map(self, bucket: str) -> dict[str, list[dict[str, object]]]:
        return self.buckets.setdefault(bucket, {})

    def expire_noncurrent_versions_30d(self) -> int:
        """Simulate S3 lifecycle rule `retain-noncurrent-backups-30-days`."""
        removed = 0
        with self.lock:
            for bmap in self.buckets.values():
                for key, versions in bmap.items():
                    kept = [v for v in versions if v.get("IsLatest")]
                    removed += len(versions) - len(kept)
                    bmap[key] = kept
        return removed


class _MockVersionedS3Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: MockVersionedS3State

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def _parse(self) -> tuple[str, str, dict[str, list[str]]]:
        parsed = urllib.parse.urlsplit(self.path)
        qp = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        parts = [urllib.parse.unquote(p) for p in parsed.path.lstrip("/").split("/", 1)]
        bucket = parts[0] if parts else ""
        key = parts[1] if len(parts) > 1 else ""
        return bucket, key, qp

    def _send(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None, *, head_only: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.end_headers()
        if body and not head_only and self.command != "HEAD":
            self.wfile.write(body)

    def _send_s3_error(self, status: int, code: str, message: str, *, close: bool = False) -> None:
        root = ET.Element("Error")
        ET.SubElement(root, "Code").text = code
        ET.SubElement(root, "Message").text = message
        hdrs = {"Content-Type": "application/xml"}
        if close:
            hdrs["Connection"] = "close"
        self._send(status, ET.tostring(root, encoding="utf-8"), hdrs)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(length) if length > 0 else b""

    def _consume_transient_503(self, method: str, key: str) -> bool:
        with self.state.lock:
            target = (method, key)
            if target in self.state.transient_503_once:
                self.state.transient_503_once.remove(target)
                return True
        return False

    def _put_version_locked(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        checksum_sha256: str,
        checksum_type: str,
        etag: str | None = None,
        vid_tag: str = "",
    ) -> dict[str, object]:
        bmap = self.state.bucket_map(bucket)
        versions = bmap.setdefault(key, [])
        for v in versions:
            v["IsLatest"] = False
        suffix = vid_tag or hashlib.sha256((key + str(len(versions))).encode()).hexdigest()[:8]
        vid = f"v{len(versions) + 1}-{suffix}"
        eff_etag = etag or hashlib.md5(data).hexdigest()
        entry = {
            "VersionId": vid,
            "ETag": eff_etag,
            "ContentLength": len(data),
            "ChecksumSHA256": checksum_sha256,
            "ChecksumType": checksum_type,
            "IsLatest": True,
            "Data": data,
        }
        versions.append(entry)
        return entry

    def handle_expect_100(self) -> bool:
        if self.command == "PUT":
            bucket, key, qp = self._parse()
            if "uploadId" not in qp and self.headers.get("if-none-match") == "*":
                with self.state.lock:
                    if key in self.state.early_close_412_keys:
                        if key in self.state.inject_race_on_key:
                            rdata = self.state.inject_race_on_key.pop(key)
                            self._put_version_locked(
                                bucket,
                                key,
                                rdata,
                                checksum_sha256=base64.b64encode(hashlib.sha256(rdata).digest()).decode("ascii"),
                                checksum_type="FULL_OBJECT",
                            )
                        if self.state.bucket_map(bucket).get(key):
                            self._send_s3_error(412, "PreconditionFailed", "Early 100-continue 412", close=True)
                            self.close_connection = True
                            return False
        return super().handle_expect_100()

    def do_HEAD(self) -> None:  # noqa: N802
        bucket, key, qp = self._parse()
        if self._consume_transient_503("HEAD", key):
            self._send_s3_error(503, "SlowDown", "Transient test 503")
            return
        with self.state.lock:
            self.state.head_calls.append(key)
            if self.state.fail_head_substr and self.state.fail_head_substr in key:
                self._send_s3_error(500, "InternalError", f"Simulated head error for {key}")
                return
            versions = self.state.bucket_map(bucket).get(key, [])
            if not versions:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            vid = qp.get("versionId", [None])[0]
            entry = next((v for v in versions if v["VersionId"] == vid), None) if vid else versions[-1]
            if entry is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(entry["ContentLength"]))
            self.send_header("ETag", f'"{entry["ETag"]}"')
            self.send_header("x-amz-version-id", str(entry["VersionId"]))
            if self.headers.get("x-amz-checksum-mode") == "ENABLED" and key not in self.state.omit_checksum_header_for:
                csum = entry.get("ChecksumSHA256")
                if csum:
                    if key in self.state.composite_checksum_for or entry.get("ChecksumType") == "COMPOSITE":
                        csum_str = str(csum)
                        self.send_header("x-amz-checksum-sha256", csum_str if "-" in csum_str else f"{csum_str}-2")
                        self.send_header("x-amz-checksum-type", "COMPOSITE")
                    else:
                        self.send_header("x-amz-checksum-sha256", str(csum))
                        self.send_header("x-amz-checksum-type", str(entry.get("ChecksumType", "FULL_OBJECT")))
            self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        bucket, key, qp = self._parse()
        if self._consume_transient_503("GET", key):
            self._send_s3_error(503, "SlowDown", "Transient GET 503")
            return
        with self.state.lock:
            self.state.get_calls.append(key)
            versions = self.state.bucket_map(bucket).get(key, [])
            if not versions:
                self._send_s3_error(404, "NoSuchKey", "Missing key")
                return
            vid = qp.get("versionId", [None])[0]
            entry = next((v for v in versions if v["VersionId"] == vid), None) if vid else versions[-1]
            if entry is None:
                self._send_s3_error(404, "NoSuchVersion", "Missing version")
                return
            data = bytes(entry["Data"])  # type: ignore[arg-type]
            if key in self.state.corrupt_get_data_for:
                data = b"CORRUPTED_GET_BYTES"
            returned_vid = self.state.wrong_get_version_id or str(entry["VersionId"])
            hdrs = {
                "ETag": f'"{entry["ETag"]}"',
                "x-amz-version-id": returned_vid,
            }
            if self.headers.get("x-amz-checksum-mode") == "ENABLED" and entry.get("ChecksumSHA256"):
                hdrs["x-amz-checksum-sha256"] = str(entry["ChecksumSHA256"])
                hdrs["x-amz-checksum-type"] = str(entry.get("ChecksumType", "FULL_OBJECT"))
        self._send(200, data, hdrs)

    def do_PUT(self) -> None:  # noqa: N802
        bucket, key, qp = self._parse()
        body = self._read_body()
        if self._consume_transient_503("PUT", key):
            self._send_s3_error(503, "SlowDown", "Transient PUT 503")
            return
        if "uploadId" in qp and "partNumber" in qp:
            uid = qp["uploadId"][0]
            pnum = int(qp["partNumber"][0])
            part_raw = hashlib.sha256(body).digest()
            part_b64 = base64.b64encode(part_raw).decode("ascii")
            want_csum = self.headers.get("x-amz-checksum-sha256")
            if want_csum and want_csum != part_b64:
                self._send_s3_error(400, "BadDigest", "Part ChecksumMismatch")
                return
            etag = hashlib.md5(body).hexdigest()
            with self.state.lock:
                up = self.state.uploads.get(uid)
                if up is None:
                    self._send_s3_error(404, "NoSuchUpload", "Missing upload")
                    return
                up["parts"][pnum] = {  # type: ignore[index]
                    "data": body,
                    "etag": etag,
                    "checksum": part_b64,
                    "raw_sha256": part_raw,
                }
            self._send(200, b"", {"ETag": f'"{etag}"', "x-amz-checksum-sha256": part_b64})
            return

        with self.state.lock:
            if self.state.fail_put_substr and self.state.fail_put_substr in key:
                self._send_s3_error(500, "InternalError", f"Simulated put error for {key}")
                return
            if self.state.race_409_substr and self.state.race_409_substr in key:
                self._send_s3_error(409, "ConditionalRequestConflict", "Simulated 409 conflict")
                return

        want_csum = self.headers.get("x-amz-checksum-sha256")
        got_b64 = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
        if want_csum and want_csum != got_b64:
            self._send_s3_error(400, "BadDigest", "Put ChecksumMismatch")
            return

        with self.state.lock:
            if key in self.state.inject_race_on_key:
                rdata = self.state.inject_race_on_key.pop(key)
                self._put_version_locked(
                    bucket,
                    key,
                    rdata,
                    checksum_sha256=base64.b64encode(hashlib.sha256(rdata).digest()).decode("ascii"),
                    checksum_type="FULL_OBJECT",
                )
            versions = self.state.bucket_map(bucket).get(key, [])
            if self.headers.get("if-none-match") == "*" and versions:
                self._send_s3_error(412, "PreconditionFailed", "At least one precondition failed")
                return
            if "if-match" in self.headers:
                want_etag = self.headers["if-match"].strip('"')
                if not versions or versions[-1]["ETag"] != want_etag:
                    self._send_s3_error(412, "PreconditionFailed", "IfMatch failed")
                    return
            entry = self._put_version_locked(
                bucket,
                key,
                body,
                checksum_sha256=got_b64,
                checksum_type="FULL_OBJECT",
            )
            self.state.put_calls.append(key)
        self._send(
            200,
            b"",
            {
                "ETag": f'"{entry["ETag"]}"',
                "x-amz-version-id": str(entry["VersionId"]),
                "x-amz-checksum-sha256": got_b64,
            },
        )

    def do_POST(self) -> None:  # noqa: N802
        bucket, key, qp = self._parse()
        body = self._read_body()
        if "uploads" in qp:
            algo = self.headers.get("x-amz-checksum-algorithm", "")
            ctype = self.headers.get("x-amz-checksum-type", "")
            if algo == "SHA256" and ctype == "FULL_OBJECT":
                self._send_s3_error(400, "InvalidRequest", "FULL_OBJECT checksum type unsupported with SHA256")
                return
            with self.state.lock:
                uid = f"mpu-{len(self.state.uploads) + 1}"
                self.state.uploads[uid] = {"bucket": bucket, "key": key, "parts": {}, "checksum_type": ctype or "COMPOSITE"}
            root = ET.Element("InitiateMultipartUploadResult")
            ET.SubElement(root, "Bucket").text = bucket
            ET.SubElement(root, "Key").text = key
            ET.SubElement(root, "UploadId").text = uid
            self._send(200, ET.tostring(root, encoding="utf-8"), {"Content-Type": "application/xml"})
            return

        if "uploadId" in qp:
            uid = qp["uploadId"][0]
            if "x-amz-mpu-object-size" in self.headers:
                self._send_s3_error(400, "InvalidRequest", "Invalid header x-amz-mpu-object-size")
                return
            req_xml = ET.fromstring(body)
            req_parts = []
            for pe in req_xml.findall("*"):
                if pe.tag.split("}", 1)[-1] != "Part":
                    continue
                vals = {c.tag.split("}", 1)[-1]: (c.text or "") for c in pe}
                req_parts.append(
                    (
                        int(vals.get("PartNumber") or "0"),
                        vals.get("ETag", "").strip('"'),
                        vals.get("ChecksumSHA256", ""),
                    )
                )
            with self.state.lock:
                up = self.state.uploads.get(uid)
                if up is None or up["key"] != key:
                    self._send_s3_error(404, "NoSuchUpload", "Missing upload")
                    return
                if key in self.state.inject_race_on_key:
                    rdata = self.state.inject_race_on_key.pop(key)
                    self._put_version_locked(
                        bucket,
                        key,
                        rdata,
                        checksum_sha256=base64.b64encode(hashlib.sha256(rdata).digest()).decode("ascii"),
                        checksum_type="FULL_OBJECT",
                    )
                if self.headers.get("if-none-match") == "*" and self.state.bucket_map(bucket).get(key):
                    self._send_s3_error(412, "PreconditionFailed", "Conditional completion 412")
                    return
                assembled = bytearray()
                concat_hashes = bytearray()
                for pnum, etag, csum in req_parts:
                    stored = up["parts"].get(pnum)  # type: ignore[union-attr]
                    if not stored or stored["etag"] != etag or stored["checksum"] != csum:
                        self._send_s3_error(400, "InvalidPart", "InvalidPart")
                        return
                    assembled.extend(stored["data"])
                    concat_hashes.extend(stored["raw_sha256"])
                data = bytes(assembled)
                want_mp_size = self.headers.get("x-amz-mp-object-size")
                if want_mp_size is not None and int(want_mp_size) != len(data):
                    self._send_s3_error(400, "InvalidRequest", "x-amz-mp-object-size mismatch")
                    return
                want_ctype = self.headers.get("x-amz-checksum-type")
                if want_ctype and want_ctype != up["checksum_type"]:
                    self._send_s3_error(400, "BadDigest", "ChecksumType mismatch")
                    return
                comp_b64 = base64.b64encode(hashlib.sha256(bytes(concat_hashes)).digest()).decode("ascii")
                want_csum = self.headers.get("x-amz-checksum-sha256")
                if want_csum and want_csum not in (comp_b64, f"{comp_b64}-{len(req_parts)}"):
                    self._send_s3_error(400, "BadDigest", "Composite ChecksumSHA256 mismatch")
                    return
                composite_header = f"{comp_b64}-{len(req_parts)}"
                obj_etag = f"{hashlib.md5(data).hexdigest()}-{len(req_parts)}"
                entry = self._put_version_locked(
                    bucket,
                    key,
                    data,
                    checksum_sha256=composite_header,
                    checksum_type="COMPOSITE",
                    etag=obj_etag,
                    vid_tag=f"mpu{len(req_parts)}",
                )
                self.state.last_complete_headers[key] = {k.lower(): v for k, v in self.headers.items()}
                self.state.completed_uploads.append(key)
                self.state.put_calls.append(key)
                self.state.uploads.pop(uid, None)
            root = ET.Element("CompleteMultipartUploadResult")
            ET.SubElement(root, "Bucket").text = bucket
            ET.SubElement(root, "Key").text = key
            ET.SubElement(root, "ETag").text = f'"{obj_etag}"'
            ET.SubElement(root, "ChecksumSHA256").text = composite_header
            ET.SubElement(root, "ChecksumType").text = "COMPOSITE"
            self._send(
                200,
                ET.tostring(root, encoding="utf-8"),
                {"Content-Type": "application/xml", "x-amz-version-id": str(entry["VersionId"])},
            )
            return

        self._send(400)

    def do_DELETE(self) -> None:  # noqa: N802
        _, key, _ = self._parse()
        with self.state.lock:
            self.state.delete_calls.append(key)
        self._send_s3_error(403, "AccessDenied", "DELETE / AbortMultipartUpload forbidden under no-delete policy")


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def start_mock_s3() -> tuple[_ThreadedHTTPServer, MockVersionedS3State, str]:
    state = MockVersionedS3State()

    class Handler(_MockVersionedS3Handler):
        pass

    Handler.state = state
    srv = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    host, port = srv.server_address
    return srv, state, f"http://{host}:{port}"


@unittest.skipIf(yaml is None, "PyYAML is required for manifest YAML policy checks")
class ManifestPolicyTests(unittest.TestCase):
    @staticmethod
    def _parse_k8s_mem_bytes(spec: str) -> int:
        units = {"Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "K": 1000, "M": 1000**2, "G": 1000**3}
        for suffix, mult in units.items():
            if spec.endswith(suffix):
                return int(spec[: -len(suffix)]) * mult
        return int(spec)

    def test_every_cronjob_mount_has_explicit_policy_and_pinned_runtime_images(self):
        docs = list(yaml.safe_load_all((REPO_ROOT / "kubernetes/apps/backups/pvc-backup-cronjob.yaml").read_text()))
        cron = next(d for d in docs if d and d.get("kind") == "CronJob")
        pod_spec = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]

        self.assertEqual(cron["spec"]["concurrencyPolicy"], "Forbid")
        self.assertEqual(cron["spec"]["timeZone"], "America/Los_Angeles")
        self.assertEqual(cron["spec"]["jobTemplate"]["spec"]["backoffLimit"], 1)
        self.assertEqual(cron["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"], 6000)
        self.assertFalse(pod_spec["automountServiceAccountToken"])

        init_img = pod_spec["initContainers"][0]["image"]
        upload_img = pod_spec["containers"][0]["image"]
        self.assertEqual(init_img, PINNED_FRIGATE_IMAGE)
        self.assertEqual(upload_img, PINNED_SDK_IMAGE)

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

        upload_env = {e["name"]: e.get("value") for e in pod_spec["containers"][0].get("env", [])}
        self.assertEqual(upload_env.get("HOME"), "/tmp")
        self.assertEqual(upload_env.get("S3_HEAD_CONCURRENCY"), "24")
        self.assertEqual(upload_env.get("S3_UPLOAD_CONCURRENCY"), "8")
        self.assertEqual(upload_env.get("S3_DEADLINE_SECONDS"), "5400")

        stage_res = pod_spec["initContainers"][0]["resources"]
        upload_res = pod_spec["containers"][0]["resources"]
        self.assertEqual(stage_res["requests"]["memory"], "256Mi")
        self.assertEqual(stage_res["limits"]["memory"], "1Gi")
        self.assertGreaterEqual(
            self._parse_k8s_mem_bytes(upload_res["requests"]["memory"]),
            512 * 1024 * 1024,
        )
        self.assertGreaterEqual(
            self._parse_k8s_mem_bytes(upload_res["limits"]["memory"]),
            self._parse_k8s_mem_bytes(upload_res["requests"]["memory"]),
        )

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
        self.assertEqual(pod_spec["securityContext"]["fsGroup"], 568)

        init_c = pod_spec["initContainers"][0]
        self.assertEqual(init_c["name"], "fix-backup-dir-perms")
        self.assertIn("@sha256:", init_c["image"])
        self.assertEqual(init_c["securityContext"]["runAsUser"], 0)
        self.assertTrue(init_c["securityContext"]["readOnlyRootFilesystem"])
        self.assertFalse(init_c["securityContext"]["allowPrivilegeEscalation"])
        self.assertEqual(init_c["securityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertEqual(set(init_c["securityContext"]["capabilities"]["add"]), {"CHOWN", "FOWNER"})
        init_cmd = "\n".join(init_c["command"])
        self.assertIn("/config/backups", init_cmd)
        self.assertIn("568", init_cmd)
        self.assertNotIn("rmtree", init_cmd)

        c0 = pod_spec["containers"][0]
        self.assertIn("@sha256:", c0["image"])
        self.assertEqual(c0["securityContext"]["runAsUser"], 568)
        self.assertEqual(c0["securityContext"]["runAsGroup"], 568)
        self.assertTrue(c0["securityContext"]["runAsNonRoot"])
        self.assertTrue(c0["securityContext"]["readOnlyRootFilesystem"])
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

    def test_restore_job_template_uses_boto3_runtime_pins_version_id_and_retains_scratch(self):
        job_text = (REPO_ROOT / "kubernetes/apps/backups/restore-check/job-template.yaml").read_text()
        job = yaml.safe_load(job_text)
        self.assertNotIn("ttlSecondsAfterFinished", job["spec"])
        pod_spec = job["spec"]["template"]["spec"]
        pod_sc = pod_spec["securityContext"]
        self.assertEqual(pod_sc["runAsUser"], 1000)
        self.assertEqual(pod_sc["runAsGroup"], 1000)
        self.assertTrue(pod_sc["runAsNonRoot"])
        self.assertEqual(pod_sc["fsGroup"], 1000)

        init_c = pod_spec["initContainers"][0]
        verify_c = pod_spec["containers"][0]
        self.assertEqual(init_c["image"], PINNED_SDK_IMAGE)
        self.assertEqual(verify_c["image"], PINNED_FRIGATE_IMAGE)
        self.assertEqual(init_c["command"][0], "/var/lang/bin/python3")

        for c in (init_c, verify_c):
            sc = c["securityContext"]
            self.assertEqual(sc["runAsUser"], 1000)
            self.assertEqual(sc["runAsGroup"], 1000)
            self.assertTrue(sc["runAsNonRoot"])
            self.assertTrue(sc["readOnlyRootFilesystem"])
            self.assertFalse(sc["allowPrivilegeEscalation"])
            self.assertEqual(sc["capabilities"]["drop"], ["ALL"])
            self.assertNotIn("add", sc["capabilities"])
            self.assertGreaterEqual(
                self._parse_k8s_mem_bytes(c["resources"]["limits"]["memory"]),
                self._parse_k8s_mem_bytes(c["resources"]["requests"]["memory"]),
            )
            self.assertNotIn("chown", "\n".join(c["command"]))

        init_mounts = {m["name"]: m for m in init_c["volumeMounts"]}
        self.assertTrue(init_mounts["scripts"]["readOnly"])
        init_cmd = "\n".join(init_c["command"])
        self.assertIn("SNAPSHOT_RELPATH", init_cmd)
        self.assertIn("download_snapshot_set", init_cmd)
        self.assertIn('Path("/scratch/work")', init_cmd)
        self.assertIn('scratch_work / "set"', init_cmd)
        self.assertNotIn('chmod("/scratch"', init_cmd)
        self.assertNotIn("aws", init_cmd)

        verify_cmd = "\n".join(verify_c["command"])
        self.assertIn("--local-set-dir /scratch/work/set", verify_cmd)
        self.assertIn("--scratch-dir /scratch/work/verified", verify_cmd)

    def test_no_delete_abort_sync_cli_pip_or_accidental_flux_envsubst(self):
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
            "kubernetes/apps/home/frigate/app/frigate-backup.yaml",
            "kubernetes/apps/home/frigate/app/prometheusrule.yaml",
            "kubernetes/apps/monitoring/grafana/app/grafana-backup.yaml",
            "kubernetes/apps/monitoring/grafana/app/prometheusrule.yaml",
            "kubernetes/apps/media/sabnzbd/app/sabnzbd-backup.yaml",
            "kubernetes/apps/media/sabnzbd/app/prometheusrule.yaml",
        ):
            text = (REPO_ROOT / rel).read_text()
            self.assertNotIn("--delete", text, f"--delete must not appear in {rel}")
            self.assertNotIn("delete-object", text, f"delete-object must not appear in {rel}")
            self.assertNotIn("delete_object", text, f"delete_object must not appear in {rel}")
            self.assertNotIn("abort-multipart-upload", text, f"abort-multipart-upload must not appear in {rel}")
            self.assertNotIn("abort_multipart_upload", text, f"abort_multipart_upload must not appear in {rel}")
            self.assertNotIn("s3 rm", text, f"s3 rm must not appear in {rel}")
            self.assertNotIn("pip install", text, f"runtime pip must not appear in {rel}")
            if rel in (
                "kubernetes/apps/backups/scripts/s3_upload.py",
                "kubernetes/apps/backups/scripts/restore_verify.py",
            ):
                self.assertNotIn("import subprocess", text, f"CLI subprocess transport must not appear in {rel}")
                self.assertNotIn("subprocess.", text, f"CLI subprocess transport must not appear in {rel}")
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

    def test_app_exporter_cronjobs_node_pinning_and_loki_dashboards(self):
        cases = (
            (
                "kubernetes/apps/home/frigate/app/frigate-backup.yaml",
                "kubernetes/apps/home/frigate/app/prometheusrule.yaml",
                "kubernetes/apps/home/frigate/app/kustomization.yaml",
                "kubernetes/apps/home/frigate/app/helm-release.yaml",
                "home",
                "nova",
                1133,
                "frigate-config-v1",
                ("FrigateBackupPodFailed", "FrigateBackupJobFailed", "FrigateBackupStale"),
                True,
            ),
            (
                "kubernetes/apps/monitoring/grafana/app/grafana-backup.yaml",
                "kubernetes/apps/monitoring/grafana/app/prometheusrule.yaml",
                "kubernetes/apps/monitoring/grafana/app/kustomization.yaml",
                "kubernetes/apps/monitoring/grafana/app/helmrelease.yaml",
                "monitoring",
                "nova",
                472,
                "grafana",
                ("GrafanaBackupPodFailed", "GrafanaBackupJobFailed", "GrafanaBackupStale"),
                False,
            ),
            (
                "kubernetes/apps/media/sabnzbd/app/sabnzbd-backup.yaml",
                "kubernetes/apps/media/sabnzbd/app/prometheusrule.yaml",
                "kubernetes/apps/media/sabnzbd/app/kustomization.yaml",
                "kubernetes/apps/media/sabnzbd/app/helmrelease.yaml",
                "media",
                "ziti",
                568,
                "sabnzbd-config",
                ("SabnzbdBackupPodFailed", "SabnzbdBackupJobFailed", "SabnzbdBackupStale"),
                False,
            ),
        )
        for cj_path, rule_path, ks_path, hr_path, ns, node, uid, pvc_claim, expected_alerts, need_vec0 in cases:
            cj = yaml.safe_load((REPO_ROOT / cj_path).read_text())
            self.assertEqual(cj["metadata"]["namespace"], ns)
            self.assertEqual(cj["spec"]["timeZone"], "America/Los_Angeles")
            self.assertEqual(cj["spec"]["concurrencyPolicy"], "Forbid")
            pod_spec = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
            self.assertEqual(pod_spec["nodeSelector"]["kubernetes.io/hostname"], node)
            self.assertEqual(pod_spec["securityContext"]["runAsUser"], uid)
            self.assertEqual(pod_spec["securityContext"]["runAsGroup"], uid)
            self.assertEqual(pod_spec["securityContext"]["fsGroup"], uid)
            self.assertTrue(pod_spec["securityContext"]["runAsNonRoot"])
            c0 = pod_spec["containers"][0]
            self.assertIn("@sha256:", c0["image"])
            self.assertEqual(c0["securityContext"]["runAsUser"], uid)
            self.assertTrue(c0["securityContext"]["readOnlyRootFilesystem"])
            self.assertEqual(c0["securityContext"]["capabilities"]["drop"], ["ALL"])
            cmd_text = "\n".join(c0["command"])
            self.assertIn("PRAGMA integrity_check", cmd_text)
            self.assertIn("PRAGMA quick_check", cmd_text)
            self.assertNotIn("rmtree", cmd_text)
            if need_vec0:
                self.assertIn("/usr/local/lib/vec0", cmd_text)
            pvc_claims = [
                v["persistentVolumeClaim"]["claimName"]
                for v in pod_spec["volumes"]
                if "persistentVolumeClaim" in v
            ]
            self.assertEqual(pvc_claims, [pvc_claim])

            hr = yaml.safe_load((REPO_ROOT / hr_path).read_text())
            self.assertEqual(hr["spec"]["values"]["nodeSelector"]["kubernetes.io/hostname"], node)

            ks = yaml.safe_load((REPO_ROOT / ks_path).read_text())
            self.assertIn(f"./{Path(cj_path).name}" if ks_path.endswith("grafana/app/kustomization.yaml") or ks_path.endswith("sabnzbd/app/kustomization.yaml") else Path(cj_path).name, ks["resources"])
            self.assertIn(f"./{Path(rule_path).name}" if ks_path.endswith("grafana/app/kustomization.yaml") or ks_path.endswith("sabnzbd/app/kustomization.yaml") else Path(rule_path).name, ks["resources"])

            rule = yaml.safe_load((REPO_ROOT / rule_path).read_text())
            alerts = {r["alert"]: r for r in rule["spec"]["groups"][0]["rules"]}
            for alert_name in expected_alerts:
                self.assertIn(alert_name, alerts)

        loki_dash_dir = REPO_ROOT / "kubernetes/apps/monitoring/loki/app/dashboard"
        loki_ks_text = (loki_dash_dir / "kustomization.yaml").read_text()
        self.assertNotIn("http://", loki_ks_text)
        self.assertNotIn("https://", loki_ks_text)
        loki_ks = yaml.safe_load(loki_ks_text)
        self.assertEqual(len(loki_ks["configMapGenerator"]), 10)
        self.assertEqual(loki_ks["generatorOptions"]["labels"]["grafana_dashboard"], "true")
        self.assertEqual(loki_ks["generatorOptions"]["annotations"]["grafana_folder"], "Loki")
        self.assertEqual(
            loki_ks["generatorOptions"]["annotations"]["kustomize.toolkit.fluxcd.io/substitute"],
            "disabled",
        )
        for gen in loki_ks["configMapGenerator"]:
            for fname in gen["files"]:
                fpath = loki_dash_dir / fname
                self.assertTrue(fpath.is_file(), f"Missing vendored dashboard {fpath}")
                json.loads(fpath.read_text(encoding="utf-8"))


@unittest.skipIf(Stubber is None, "boto3/botocore is required for SDK model Stubber validation")
class SDKStubberValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.s3 = s3_upload.S3Client(
            "test-bucket",
            "eu-north-1",
            access_key="test-ak",
            secret_key="test-sk",
            max_bandwidth="0",
        )

    def tearDown(self) -> None:
        self.s3.close()

    def test_stubber_validates_real_botocore_models_and_no_delete_methods(self):
        for forbidden in ("delete_object", "delete_objects", "abort_multipart_upload"):
            self.assertFalse(hasattr(self.s3, forbidden))

        stubber = Stubber(self.s3.client)
        payload = b"sdk-stubber-payload"
        sha_hex = hashlib.sha256(payload).hexdigest()
        sha_b64 = base64.b64encode(hashlib.sha256(payload).digest()).decode("ascii")
        comp_b64 = s3_upload.composite_sha256_b64([hashlib.sha256(payload).digest()])

        stubber.add_response(
            "head_object",
            {
                "VersionId": "v1-head",
                "ContentLength": len(payload),
                "ETag": '"e1"',
                "ChecksumSHA256": sha_b64,
                "ChecksumType": "FULL_OBJECT",
            },
            {"Bucket": "test-bucket", "Key": "content/sha256/aa", "ChecksumMode": "ENABLED"},
        )
        stubber.add_response(
            "put_object",
            {"VersionId": "v1-put", "ETag": '"e1"', "ChecksumSHA256": sha_b64},
            {
                "Bucket": "test-bucket",
                "Key": "content/sha256/aa",
                "Body": ANY,
                "ContentLength": len(payload),
                "ChecksumAlgorithm": "SHA256",
                "ChecksumSHA256": sha_b64,
                "Metadata": {"sha256": sha_hex},
                "IfNoneMatch": "*",
            },
        )
        stubber.add_response(
            "create_multipart_upload",
            {"UploadId": "uid-123"},
            {
                "Bucket": "test-bucket",
                "Key": "sets/2026-12-19/run1/snapshots/big.db",
                "ChecksumAlgorithm": "SHA256",
                "ChecksumType": "COMPOSITE",
                "Metadata": {"sha256": sha_hex},
            },
        )
        stubber.add_response(
            "upload_part",
            {"ETag": '"part-etag-1"', "ChecksumSHA256": sha_b64},
            {
                "Bucket": "test-bucket",
                "Key": "sets/2026-12-19/run1/snapshots/big.db",
                "UploadId": "uid-123",
                "PartNumber": 1,
                "Body": ANY,
                "ContentLength": len(payload),
                "ChecksumAlgorithm": "SHA256",
                "ChecksumSHA256": sha_b64,
            },
        )
        stubber.add_response(
            "complete_multipart_upload",
            {
                "VersionId": "v1-mpu",
                "ETag": '"big-1"',
                "ChecksumSHA256": f"{comp_b64}-1",
                "ChecksumType": "COMPOSITE",
            },
            {
                "Bucket": "test-bucket",
                "Key": "sets/2026-12-19/run1/snapshots/big.db",
                "UploadId": "uid-123",
                "MultipartUpload": {
                    "Parts": [{"PartNumber": 1, "ETag": '"part-etag-1"', "ChecksumSHA256": sha_b64}]
                },
                "ChecksumType": "COMPOSITE",
                "ChecksumSHA256": comp_b64,
                "MpuObjectSize": len(payload),
                "IfNoneMatch": "*",
            },
        )
        stubber.add_response(
            "get_object",
            {
                "VersionId": "v1-mpu",
                "ETag": '"big-1"',
                "ContentLength": len(payload),
                "ChecksumSHA256": f"{comp_b64}-1",
                "ChecksumType": "COMPOSITE",
                "Body": StreamingBody(io.BytesIO(payload), len(payload)),
            },
            {
                "Bucket": "test-bucket",
                "Key": "sets/2026-12-19/run1/snapshots/big.db",
                "VersionId": "v1-mpu",
                "ChecksumMode": "ENABLED",
            },
        )

        with tempfile.TemporaryDirectory() as td, stubber:
            fp = Path(td) / "f.bin"
            fp.write_bytes(payload)
            h = self.s3.head_object("content/sha256/aa")
            self.assertEqual(h["VersionId"], "v1-head")
            put_resp = self.s3.put_object_file(fp, "content/sha256/aa", len(payload), sha_hex, sha_b64)
            self.assertEqual(put_resp["VersionId"], "v1-put")
            uid = self.s3.create_multipart_upload("sets/2026-12-19/run1/snapshots/big.db", sha_hex)
            part = self.s3.upload_part("sets/2026-12-19/run1/snapshots/big.db", uid, 1, payload, sha_b64)
            comp = self.s3.complete_multipart_upload(
                "sets/2026-12-19/run1/snapshots/big.db", uid, [part], len(payload), comp_b64
            )
            self.assertEqual(comp["VersionId"], "v1-mpu")
            dl_dest = Path(td) / "downloaded.bin"
            dl = self.s3.get_object_to_file(
                "sets/2026-12-19/run1/snapshots/big.db",
                dl_dest,
                version_id="v1-mpu",
                expected_bytes=len(payload),
                expected_sha256_hex=sha_hex,
            )
            self.assertEqual(dl["VersionId"], "v1-mpu")
            self.assertEqual(dl_dest.read_bytes(), payload)

        with self.assertRaises(ParamValidationError):
            self.s3.client.complete_multipart_upload(
                Bucket="test-bucket",
                Key="k",
                UploadId="u",
                MultipartUpload={"Parts": []},
                MpuObjectSize_TYPO=123,
            )


class LiveFileExclusionTests(unittest.TestCase):
    def test_scoped_exclusions_reach_uploader(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pvcs = root / "pvcs"
            (pvcs / "home-assistant-config").mkdir(parents=True)
            (pvcs / "zwave-js-ui-config").mkdir()
            stage = root / "stage"
            pvc_backup.stage_backups(pvcs, stage, run_id="test")
            cases = {
                "home-assistant-config": {
                    ".storage/core.restore_state": True,
                    ".storage/core.restore_state.backup": False,
                    "configuration.yaml": False,
                    "logs/server.log": False,
                },
                "zwave-js-ui-config": {
                    "logs/server.log": True,
                    "logs/server.jsonl": False,
                    "other/server.log": False,
                    "store/nodes.jsonl": False,
                    "logs/state.db": False,
                },
            }
            for pvc, paths in cases.items():
                excludes = (stage / "excludes" / f"{pvc}.txt").read_text().splitlines()
                for path, expected in paths.items():
                    with self.subTest(pvc=pvc, path=path):
                        self.assertEqual(s3_upload._is_excluded(path, Path(path).name, excludes), expected)

    def test_unexpected_sqlite_and_invalid_ha_snapshot_still_fail(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pvcs = root / "pvcs"
            zwave = pvcs / "zwave-js-ui-config/logs"
            zwave.mkdir(parents=True)
            _create_sqlite_db(zwave / "state.db", table="state", rows=[(1, "value")])
            backup = pvcs / "home-assistant-config/backups/Custom_backup_bad.tar"
            backup.parent.mkdir(parents=True)
            backup.write_bytes(b"not a valid snapshot")
            result = pvc_backup.stage_backups(pvcs, root / "stage", run_id="test")
            self.assertEqual(result["pvcs"]["zwave-js-ui-config"]["failure_reason"], "unexpected_sqlite")
            self.assertEqual(result["pvcs"]["home-assistant-config"]["failure_reason"], "verification_failed")
            self.assertEqual(result["status"], "staged_failed")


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

            exported = pvcs / "frigate-config/backups/frigate-2026-12-19T233000Z.db"
            exported.parent.mkdir(parents=True, exist_ok=True)
            src = sqlite3.connect(f"file:{live_db}?mode=ro", uri=True, timeout=10.0)
            dst = sqlite3.connect(str(exported))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()

            with self.assertRaises(ValueError):
                pvc_backup.verify_sqlite_offline(exported, vec_ext_path=str(root / "nope.so"))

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

    def test_non_sqlite_db_files_allowed_while_real_sqlite_and_sidecars_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pvcs = root / "pvcs"

            # 1. Real Mosquitto binary persistence header + ESPHome JSON usage.db & build cache -> allowed
            (pvcs / "mosquitto-config").mkdir(parents=True)
            (pvcs / "mosquitto-config/mosquitto.db").write_bytes(b"\x00\xb5\x00mosquitto db\x00" + b"\x00" * 32)
            (pvcs / "esphome-config/.esphome/platformio/cache/downloads").mkdir(parents=True)
            (pvcs / "esphome-config/.esphome/platformio/cache/downloads/usage.db").write_text('{"de32ce4d": 1}\n')
            (pvcs / "esphome-config/.esphome/build/node").mkdir(parents=True)
            (pvcs / "esphome-config/.esphome/build/node/firmware.bin").write_bytes(b"bin")
            (pvcs / "esphome-config/washermonitor.yaml").write_text("esphome: {}\n")

            m_ok = pvc_backup.stage_backups(pvcs, root / "staging-ok", run_id="non-sqlite-ok")
            self.assertEqual(m_ok["staging_status"], "succeeded", m_ok["errors"])
            self.assertEqual(m_ok["pvcs"]["mosquitto-config"]["status"], "ok")
            self.assertTrue(m_ok["pvcs"]["mosquitto-config"]["sync_non_db"])
            self.assertEqual(m_ok["pvcs"]["esphome-config"]["status"], "ok")
            self.assertTrue(m_ok["pvcs"]["esphome-config"]["sync_non_db"])

            # 2. Real SQLite .db, truncated SQLite prefix, empty 0-byte .db, or -wal sidecar -> still fail closed
            (pvcs / "mosquitto-config/real_sqlite.db").write_bytes(b"SQLite format 3\x00real")
            (pvcs / "esphome-config/truncated.db").write_bytes(b"SQLite")
            (pvcs / "birdweather-media").mkdir(parents=True)
            (pvcs / "birdweather-media/empty.db").write_bytes(b"")
            (pvcs / "recipes-media").mkdir(parents=True)
            (pvcs / "recipes-media/orphan.db-wal").write_bytes(b"wal-data")

            m_bad = pvc_backup.stage_backups(pvcs, root / "staging-bad", run_id="real-sqlite-fail")
            self.assertEqual(m_bad["staging_status"], "failed")
            for bad_pvc in ("mosquitto-config", "esphome-config", "birdweather-media", "recipes-media"):
                self.assertEqual(m_bad["pvcs"][bad_pvc]["status"], "failed")
                self.assertEqual(m_bad["pvcs"][bad_pvc]["failure_reason"], "unexpected_sqlite")
                self.assertFalse(m_bad["pvcs"][bad_pvc]["sync_non_db"])

    def test_exported_sqlite_snapshots_stage_cleanly_without_sibling_companions(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pvcs = root / "pvcs"

            # Grafana: 2 historical exports -> only newest staged, zero sibling companions
            g_old = pvcs / "grafana/backups/grafana-2026-12-24T234000Z.db"
            g_new = pvcs / "grafana/backups/grafana-2026-12-25T234000Z.db"
            _create_sqlite_db(g_old, table="dashboard", rows=[(1, "OLD")])
            _create_sqlite_db(g_new, table="dashboard", rows=[(1, "NEW"), (2, "NEW2")])
            os.utime(g_old, (1798155600.0, 1798155600.0))
            os.utime(g_new, (1798242000.0, 1798242000.0))
            (pvcs / "grafana/grafana.db").write_bytes(b"SQLite format 3\x00live")

            # SABnzbd: 2 historical exports -> only newest staged, zero sibling companions
            s_old = pvcs / "sabnzbd-config/admin/backups/history1-2026-12-24T234500Z.db"
            s_new = pvcs / "sabnzbd-config/admin/backups/history1-2026-12-25T234500Z.db"
            _create_sqlite_db(s_old, table="history", rows=[(1, "OLD_JOB")])
            _create_sqlite_db(s_new, table="history", rows=[(1, "JOB_1")])
            os.utime(s_old, (1798155900.0, 1798155900.0))
            os.utime(s_new, (1798242300.0, 1798242300.0))
            (pvcs / "sabnzbd-config/admin/history1.db").write_bytes(b"SQLite format 3\x00live")

            # Frigate: 2 historical exports when vec0 runtime is installed
            vec_ext = pvc_backup._resolve_vec0_path()
            if vec_ext is not None:
                f_old_live = root / "f_old_live.db"
                f_new_live = root / "f_new_live.db"
                _create_realistic_frigate_vec0_db(f_old_live, vec_ext)
                _create_realistic_frigate_vec0_db(f_new_live, vec_ext)
                f_old = pvcs / "frigate-config/backups/frigate-2026-12-24T233500Z.db"
                f_new = pvcs / "frigate-config/backups/frigate-2026-12-25T233500Z.db"
                f_old.parent.mkdir(parents=True, exist_ok=True)
                for src_p, dst_p in ((f_old_live, f_old), (f_new_live, f_new)):
                    sc = sqlite3.connect(f"file:{src_p}?mode=ro", uri=True)
                    dc = sqlite3.connect(str(dst_p))
                    try:
                        sc.backup(dc)
                    finally:
                        dc.close()
                        sc.close()
                os.utime(f_old, (1798155300.0, 1798155300.0))
                os.utime(f_new, (1798241700.0, 1798241700.0))

            staging = root / "staging"
            manifest = pvc_backup.stage_backups(pvcs, staging, run_id="20261226T080000Z-exporters", now_ts=1798272000.0)
            self.assertEqual(manifest["staging_status"], "succeeded", manifest["errors"])
            self.assertEqual(manifest["errors"], [])
            for pvc_name, expected_name in (
                ("grafana", "grafana-2026-12-25T234000Z.db"),
                ("sabnzbd-config", "history1-2026-12-25T234500Z.db"),
            ):
                rec = manifest["pvcs"][pvc_name]
                self.assertEqual(rec["status"], "ok")
                self.assertTrue(rec["snapshot"]["source_relpath"].endswith(expected_name))
                self.assertNotIn("companions", rec["snapshot"])
            if vec_ext is not None:
                frec = manifest["pvcs"]["frigate-config"]
                self.assertEqual(frec["status"], "ok")
                self.assertTrue(frec["snapshot"]["source_relpath"].endswith("frigate-2026-12-25T233500Z.db"))
                self.assertNotIn("companions", frec["snapshot"])


@unittest.skipIf(boto3 is None, "boto3/botocore is required for HTTP S3 emulator tests")
class VersionedHTTPMockS3Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.srv, self.state, self.endpoint = start_mock_s3()
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "AWS_ACCESS_KEY_ID": "test-access-key",
                "AWS_SECRET_ACCESS_KEY": "test-secret-key",
                "AWS_DEFAULT_REGION": "eu-north-1",
                "AWS_ENDPOINT_URL_S3": self.endpoint,
                "S3_BUCKET": "s3://boundcorp-backups-eu-north-1/homeops-backup-nfs",
                "S3_MAX_BANDWIDTH": "0",
            },
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self.assertEqual(self.state.delete_calls, [], "Backup/restore must never issue remote DELETE calls")
        self._env_patch.stop()
        self.srv.shutdown()
        self.srv.server_close()

    def _s3_bucket(self) -> dict[str, list[dict[str, object]]]:
        return self.state.bucket_map("boundcorp-backups-eu-north-1")

    def _read_s3_version(self, key: str, version_id: str | None = None) -> bytes:
        versions = self._s3_bucket()[key]
        entry = next(v for v in versions if v["VersionId"] == version_id) if version_id else versions[-1]
        return bytes(entry["Data"])  # type: ignore[arg-type]

    def _build_basic_pvcs(self, root: Path) -> Path:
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
        return pvcs

    def test_conditional_puts_version_pinning_dedup_30d_lifecycle_and_exact_restore(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pvcs = self._build_basic_pvcs(root)
            s3_uri = "s3://boundcorp-backups-eu-north-1/homeops-backup-nfs"

            # 1. Failure injection: single PVC HeadObject failure isolates failure -> partial
            staging1 = root / "staging1"
            pvc_backup.stage_backups(pvcs, staging1, run_id="20261219T080000Z-pod1", now_ts=1797667200.0)
            self.state.fail_head_substr = hashlib.sha256(b"name: node1\n").hexdigest()
            rc1 = s3_upload.run_upload(
                pvcs, staging1, s3_uri, "2026-12-19", "20261219T080000Z-pod1", 0, max_bandwidth="0"
            )
            self.assertNotEqual(rc1, 0)
            bmap1 = self._s3_bucket()
            run1_marker = json.loads(
                self._read_s3_version("homeops-backup-nfs/status/runs/20261219T080000Z-pod1.json")
            )
            self.assertEqual(run1_marker["status"], "partial")
            self.assertFalse(run1_marker["complete"])
            self.assertEqual(run1_marker["upload_failed_pvcs"], ["esphome-config"])
            self.assertNotIn("homeops-backup-nfs/status/latest-complete.json", bmap1)
            self.state.fail_head_substr = ""

            # 2. Failure injection: set manifest.json upload fails -> run status marker MUST NOT say succeeded
            staging2 = root / "staging2"
            pvc_backup.stage_backups(pvcs, staging2, run_id="20261219T080200Z-pod2", now_ts=1797667320.0)
            self.state.fail_put_substr = "sets/2026-12-19/20261219T080200Z-pod2/manifest.json"
            rc2 = s3_upload.run_upload(
                pvcs, staging2, s3_uri, "2026-12-19", "20261219T080200Z-pod2", 0, max_bandwidth="0"
            )
            self.assertNotEqual(rc2, 0)
            run2_marker = json.loads(
                self._read_s3_version("homeops-backup-nfs/status/runs/20261219T080200Z-pod2.json")
            )
            self.assertNotEqual(run2_marker["status"], "succeeded")
            self.assertFalse(run2_marker["complete"])
            self.state.fail_put_substr = ""

            # 3. Healthy Run 3 via run_backup.sh -> succeeds, immutable blobs & exact VersionIds
            staging3 = root / "staging3"
            pvc_backup.stage_backups(pvcs, staging3, run_id="20261219T080600Z-pod3", now_ts=1797667560.0)
            env = os.environ.copy()
            env["PVCS_ROOT"] = str(pvcs)
            env["STAGING_DIR"] = str(staging3)
            res3 = subprocess.run(["bash", str(SCRIPTS_DIR / "run_backup.sh")], env=env, capture_output=True, text=True)
            self.assertEqual(res3.returncode, 0, res3.stderr + res3.stdout)

            bmap3 = self._s3_bucket()
            self.assertFalse(any(k.startswith("homeops-backup-nfs/files/") for k in bmap3))
            set3_prefix = "homeops-backup-nfs/sets/2026-12-19/20261219T080600Z-pod3"
            m3 = json.loads(self._read_s3_version(f"{set3_prefix}/manifest.json"))
            self.assertEqual(m3["status"], "succeeded")
            self.assertTrue(m3["complete"])
            ha_snap3 = m3["pvcs"]["home-assistant-config"]["snapshot"]
            self.assertTrue(ha_snap3["s3_version_id"])
            self.assertEqual(ha_snap3["s3_key"], f"{set3_prefix}/{ha_snap3['staged_relpath']}")

            # 4. Modify esphome-config/node.yaml, keep birdweather sound.wav unchanged -> Run 4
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
            m4 = json.loads(self._read_s3_version(f"{set4_prefix}/manifest.json"))
            self.assertEqual(m4["pvcs"]["birdweather-media"]["files_index"]["reused_blobs"], 1)
            self.assertEqual(m4["pvcs"]["birdweather-media"]["files_index"]["uploaded_new_blobs"], 0)
            node1_hash = hashlib.sha256(b"name: node1\n").hexdigest()
            node2_hash = hashlib.sha256(b"name: node1-updated\n").hexdigest()
            self.assertNotEqual(node1_hash, node2_hash)

            # Simulate 30-day NoncurrentVersionExpiration lifecycle rule:
            expired = self.state.expire_noncurrent_versions_30d()
            self.assertEqual(expired, 1)  # Only prior version of mutable latest-complete.json expired
            self.assertEqual(
                self._read_s3_version(f"homeops-backup-nfs/content/sha256/{node1_hash}"),
                b"name: node1\n",
            )

            # 5. Simulate out-of-band corrupt v2 overwrite on Run 3's snapshot key;
            # restore_verify MUST fetch pinned v1 via VersionId and succeed!
            ha_key3 = ha_snap3["s3_key"]
            v_list = self._s3_bucket()[ha_key3]
            for v in v_list:
                v["IsLatest"] = False
            v_list.append({
                "VersionId": "v2-tampered",
                "ETag": hashlib.md5(b"TAMPERED_LATEST_VERSION").hexdigest(),
                "ContentLength": 23,
                "ChecksumSHA256": base64.b64encode(hashlib.sha256(b"TAMPERED_LATEST_VERSION").digest()).decode("ascii"),
                "ChecksumType": "FULL_OBJECT",
                "IsLatest": True,
                "Data": b"TAMPERED_LATEST_VERSION",
            })

            scratch = root / "restore-s3-pinned"
            report = restore_verify.verify_isolated_restore(
                pvc_name="home-assistant-config",
                scratch_dir=scratch,
                set_prefix=f"s3://boundcorp-backups-eu-north-1/{set3_prefix}",
                endpoint_url=self.endpoint,
                max_bandwidth="0",
            )
            self.assertTrue(report["version_id_pinned"])
            self.assertEqual(report["s3_version_id"], ha_snap3["s3_version_id"])
            self.assertTrue(report["sha256_matched"])
            self.assertEqual(report["tables"], {"states": 1})
            self.assertEqual(stat.S_IMODE(scratch.stat().st_mode), 0o700)

            # Fail closed on S3 returning wrong VersionId
            self.state.wrong_get_version_id = "v999-wrong"
            with self.assertRaises(ValueError):
                restore_verify.verify_isolated_restore(
                    pvc_name="home-assistant-config",
                    scratch_dir=root / "restore-wrong-vid",
                    set_prefix=f"s3://boundcorp-backups-eu-north-1/{set3_prefix}",
                    endpoint_url=self.endpoint,
                    max_bandwidth="0",
                )
            self.state.wrong_get_version_id = ""

            # Fail closed on corrupt downloaded bytes
            self.state.corrupt_get_data_for.add(ha_key3)
            with self.assertRaises(ValueError):
                restore_verify.verify_isolated_restore(
                    pvc_name="home-assistant-config",
                    scratch_dir=root / "restore-corrupt-bytes",
                    set_prefix=f"s3://boundcorp-backups-eu-north-1/{set3_prefix}",
                    endpoint_url=self.endpoint,
                    max_bandwidth="0",
                )

    def test_existing_blob_never_trusted_on_size_or_composite_checksum_alone(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pvcs = root / "pvcs"
            (pvcs / "esphome-config").mkdir(parents=True)
            payload = b"ESPHOME_PAYLOAD_BYTES"
            (pvcs / "esphome-config/item.bin").write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            bkey = f"homeops-backup-nfs/content/sha256/{digest}"
            s3_uri = "s3://boundcorp-backups-eu-north-1/homeops-backup-nfs"

            # Case A: Same length, corrupted bytes, NO checksum header -> safehashget detects poisoning & fails PVC
            bad_same_len = b"X" * len(payload)
            self._s3_bucket()[bkey] = [{
                "VersionId": "v1-bad",
                "ETag": "bad",
                "ContentLength": len(payload),
                "ChecksumSHA256": None,
                "ChecksumType": "",
                "IsLatest": True,
                "Data": bad_same_len,
            }]
            self.state.omit_checksum_header_for.add(bkey)
            staging1 = root / "staging1"
            pvc_backup.stage_backups(pvcs, staging1, run_id="20261219T091000Z-poison1", now_ts=1797671400.0)
            rc1 = s3_upload.run_upload(
                pvcs, staging1, s3_uri, "2026-12-19", "20261219T091000Z-poison1", 0, max_bandwidth="0"
            )
            self.assertNotEqual(rc1, 0)
            self.assertIn(bkey, self.state.get_calls)
            self.assertEqual(self._read_s3_version(bkey), bad_same_len)

            # Case B: Corrupt bytes WITH composite '-2' checksum header -> safehashget detects poisoning
            self.state.get_calls.clear()
            self.state.omit_checksum_header_for.clear()
            self.state.composite_checksum_for.add(bkey)
            self._s3_bucket()[bkey] = [{
                "VersionId": "v1-bad-comp",
                "ETag": "bad-comp",
                "ContentLength": len(payload),
                "ChecksumSHA256": base64.b64encode(hashlib.sha256(payload).digest()).decode("ascii"),
                "ChecksumType": "COMPOSITE",
                "IsLatest": True,
                "Data": bad_same_len,
            }]
            staging2 = root / "staging2"
            pvc_backup.stage_backups(pvcs, staging2, run_id="20261219T091500Z-poison2", now_ts=1797671700.0)
            rc2 = s3_upload.run_upload(
                pvcs, staging2, s3_uri, "2026-12-19", "20261219T091500Z-poison2", 0, max_bandwidth="0"
            )
            self.assertNotEqual(rc2, 0)
            self.assertIn(bkey, self.state.get_calls)

            # Case C: Valid bytes with composite '-2' header -> safehashget verifies full bytes and reuses
            self.state.get_calls.clear()
            self.state.put_calls.clear()
            self._s3_bucket()[bkey] = [{
                "VersionId": "v1-ok-comp",
                "ETag": "ok-comp",
                "ContentLength": len(payload),
                "ChecksumSHA256": base64.b64encode(hashlib.sha256(payload).digest()).decode("ascii"),
                "ChecksumType": "COMPOSITE",
                "IsLatest": True,
                "Data": payload,
            }]
            staging3 = root / "staging3"
            pvc_backup.stage_backups(pvcs, staging3, run_id="20261219T092000Z-okcomp", now_ts=1797672000.0)
            rc3 = s3_upload.run_upload(
                pvcs, staging3, s3_uri, "2026-12-19", "20261219T092000Z-okcomp", 0, max_bandwidth="0"
            )
            self.assertEqual(rc3, 0)
            self.assertIn(bkey, self.state.get_calls)
            self.assertNotIn(bkey, self.state.put_calls)

    def test_real_over_64mib_multipart_composite_safehashget_and_version_restore(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pvcs = root / "pvcs"
            (pvcs / "birdweather-media").mkdir(parents=True)
            big_path = pvcs / "birdweather-media/large-recording.bin"
            big_size = 65 * 1024 * 1024  # > DEFAULT_SINGLE_PUT_MAX_BYTES (64 MiB) -> 5 parts at 16 MiB
            block = (b"HOMEOPS-65MIB-AUDIO-PATTERN-" * 40000)[: 1024 * 1024]
            hasher = hashlib.sha256()
            with big_path.open("wb") as fh:
                for i in range(65):
                    chunk = block[:-4] + i.to_bytes(4, "big")
                    fh.write(chunk)
                    hasher.update(chunk)
            big_digest = hasher.hexdigest()

            ha_db = root / "ha.db"
            _create_sqlite_db(ha_db, table="states", rows=[(1, "ROW1")])
            _build_ha_tar(pvcs / "home-assistant-config/backups/Custom_backup_1.tar", ha_db)

            staging = root / "staging"
            pvc_backup.stage_backups(pvcs, staging, run_id="20261219T093800Z-big", now_ts=1797673080.0)
            rc = s3_upload.run_upload(
                pvcs,
                staging,
                "s3://boundcorp-backups-eu-north-1/homeops-backup-nfs",
                "2026-12-19",
                "20261219T093800Z-big",
                0,
                max_bandwidth="0",
            )
            self.assertEqual(rc, 0)

            big_key = f"homeops-backup-nfs/content/sha256/{big_digest}"
            self.assertIn(big_key, self.state.completed_uploads)
            obj = self._s3_bucket()[big_key][-1]
            self.assertEqual(obj["ContentLength"], big_size)
            self.assertEqual(obj["ChecksumType"], "COMPOSITE")
            self.assertTrue(str(obj["ChecksumSHA256"]).endswith("-5"))
            hdrs = self.state.last_complete_headers[big_key]
            self.assertEqual(hdrs["x-amz-mp-object-size"], str(big_size))
            self.assertEqual(hdrs["x-amz-checksum-type"], "COMPOSITE")
            self.assertEqual(hdrs["if-none-match"], "*")
            # Post-completion verify_existing_object invoked safehashget due to COMPOSITE checksum.
            self.assertIn(big_key, self.state.get_calls)

            # Verify pinned VersionId restore via download_snapshot_set + local offline verify_isolated_restore
            dl_dir = root / "dl-set"
            ha_snap = json.loads((staging / "manifest.json").read_text())["pvcs"]["home-assistant-config"]["snapshot"]
            rc_dl = restore_verify.main([
                "--download-only",
                "--pvc", "home-assistant-config",
                "--set-prefix", "s3://boundcorp-backups-eu-north-1/homeops-backup-nfs/sets/2026-12-19/20261219T093800Z-big",
                "--expected-relpath", ha_snap["staged_relpath"],
                "--scratch-dir", str(dl_dir),
                "--endpoint-url", self.endpoint,
                "--max-bandwidth", "0",
            ])
            self.assertEqual(rc_dl, 0)
            rep_split = restore_verify.verify_isolated_restore(
                pvc_name="home-assistant-config",
                scratch_dir=root / "split-verified",
                local_set_dir=dl_dir,
            )
            self.assertTrue(rep_split["version_id_pinned"])
            self.assertEqual(rep_split["tables"], {"states": 1})

            with self.assertRaises(ValueError):
                restore_verify.download_snapshot_set(
                    pvc_name="home-assistant-config",
                    set_prefix="s3://boundcorp-backups-eu-north-1/homeops-backup-nfs/sets/2026-12-19/20261219T093800Z-big",
                    scratch_set_dir=root / "dl-bad-rel",
                    expected_relpath="snapshots/home-assistant-config/wrong.tar",
                    endpoint_url=self.endpoint,
                    max_bandwidth="0",
                )

    def test_412_expect_100_races_duplicate_run_id_mutation_and_503_retries(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pvcs = root / "pvcs"
            (pvcs / "esphome-config").mkdir(parents=True)
            payload = b"ESPHOME_RACE_PAYLOAD_" * 100
            (pvcs / "esphome-config/race.yaml").write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            bkey = f"homeops-backup-nfs/content/sha256/{digest}"
            s3_uri = "s3://boundcorp-backups-eu-north-1/homeops-backup-nfs"

            # 1. Single-PUT Expect: 100-continue early 412 with valid winner + transient 503 retries
            self.state.early_close_412_keys.add(bkey)
            self.state.inject_race_on_key[bkey] = payload
            self.state.transient_503_once.append(("HEAD", bkey))
            staging1 = root / "staging1"
            pvc_backup.stage_backups(pvcs, staging1, run_id="20261219T094000Z-r1", now_ts=1797673200.0)
            rc1 = s3_upload.run_upload(
                pvcs, staging1, s3_uri, "2026-12-19", "20261219T094000Z-r1", 0, max_bandwidth="0"
            )
            self.assertEqual(rc1, 0)
            self.assertNotIn(bkey, self.state.put_calls)

            # 2. Re-running with SAME RUN_ID MUST fail closed on 412 IfNoneMatch=* (no overwrite!)
            rc_dup = s3_upload.run_upload(
                pvcs, staging1, s3_uri, "2026-12-19", "20261219T094000Z-r1", 0, max_bandwidth="0"
            )
            self.assertNotEqual(rc_dup, 0)

            # 3. Multipart 412 race at CompleteMultipartUpload -> verifies winner, zero DELETE, records incomplete
            big_data = (b"RACE-MPU-" * 250000)[: 2_500_000]
            (pvcs / "esphome-config/big.bin").write_bytes(big_data)
            big_key = f"homeops-backup-nfs/content/sha256/{hashlib.sha256(big_data).hexdigest()}"
            self.state.inject_race_on_key[big_key] = big_data
            staging2 = root / "staging2"
            pvc_backup.stage_backups(pvcs, staging2, run_id="20261219T094200Z-r2", now_ts=1797673320.0)
            rc2 = s3_upload.run_upload(
                pvcs,
                staging2,
                s3_uri,
                "2026-12-19",
                "20261219T094200Z-r2",
                0,
                single_put_max_bytes=1024 * 1024,
                multipart_part_bytes=900 * 1024,
                max_bandwidth="0",
            )
            self.assertEqual(rc2, 0)
            m2 = json.loads(
                self._read_s3_version("homeops-backup-nfs/sets/2026-12-19/20261219T094200Z-r2/manifest.json")
            )
            self.assertEqual(len(m2["incomplete_multipart_uploads"]), 1)
            self.assertFalse(m2["incomplete_multipart_uploads"][0]["remote_abort_called"])

            # 4. Mid-stream mutation during multipart upload -> fails PVC without completing or deleting
            mut_path = pvcs / "esphome-config/mutating.bin"
            mut_data = b"A" * 2_200_000
            mut_path.write_bytes(mut_data)
            mut_key = f"homeops-backup-nfs/content/sha256/{hashlib.sha256(mut_data).hexdigest()}"
            orig_upload_part = s3_upload.S3Client.upload_part

            def mutate_mid(client_self, key, uid, pnum, *a, **kw):
                res = orig_upload_part(client_self, key, uid, pnum, *a, **kw)
                if key == mut_key and pnum == 1:
                    with mut_path.open("r+b") as fh:
                        fh.seek(1_500_000)
                        fh.write(b"CORRUPTED-WRITE")
                return res

            staging3 = root / "staging3"
            pvc_backup.stage_backups(pvcs, staging3, run_id="20261219T094400Z-r3", now_ts=1797673440.0)
            with mock.patch.object(s3_upload.S3Client, "upload_part", new=mutate_mid):
                rc3 = s3_upload.run_upload(
                    pvcs,
                    staging3,
                    s3_uri,
                    "2026-12-19",
                    "20261219T094400Z-r3",
                    0,
                    single_put_max_bytes=1024 * 1024,
                    multipart_part_bytes=900 * 1024,
                    max_bandwidth="0",
                )
            self.assertNotEqual(rc3, 0)
            self.assertNotIn(mut_key, self._s3_bucket())
            self.assertNotIn(mut_key, self.state.completed_uploads)

    def test_upload_prioritizes_snapshots_first_and_defers_jellyfin_config(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pvcs = self._build_basic_pvcs(root)
            (pvcs / "zwave-js-ui-config").mkdir(parents=True)
            (pvcs / "zwave-js-ui-config/settings.json").write_text('{"zwave": true}\n')
            jf_db = root / "jf.db"
            _create_sqlite_db(jf_db, table="TypedBaseItems", rows=[(1, "J1")])
            (pvcs / "jellyfin-config/backups/2026-12-25T233000Z").mkdir(parents=True)
            shutil.copy2(jf_db, pvcs / "jellyfin-config/backups/2026-12-25T233000Z/jellyfin.db")
            (pvcs / "jellyfin-config/log").mkdir(parents=True)
            (pvcs / "jellyfin-config/log/log_20261225.log").write_text("active midnight log\n")
            (pvcs / "jellyfin-config/metadata").mkdir(parents=True)
            (pvcs / "jellyfin-config/metadata/poster.jpg").write_bytes(b"IMG-BYTES")

            staging = root / "staging"
            m = pvc_backup.stage_backups(pvcs, staging, run_id="20261226T080000Z-prio", now_ts=1798272000.0)
            self.assertEqual(m["staging_status"], "succeeded", m["errors"])

            rc = s3_upload.run_upload(
                pvcs,
                staging,
                "s3://boundcorp-backups-eu-north-1/homeops-backup-nfs",
                "2026-12-26",
                "20261226T080000Z-prio",
                0,
                max_bandwidth="0",
            )
            self.assertEqual(rc, 0)

            put_order = list(self.state.put_calls)
            ha_snap_idx = next(i for i, k in enumerate(put_order) if "/snapshots/home-assistant-config/" in k)
            jf_snap_idx = next(i for i, k in enumerate(put_order) if "/snapshots/jellyfin-config/" in k)
            zwave_idx = next(i for i, k in enumerate(put_order) if "/files-index/zwave-js-ui-config.json" in k)
            jf_idx = next(i for i, k in enumerate(put_order) if "/files-index/jellyfin-config.json" in k)

            self.assertLess(ha_snap_idx, zwave_idx)
            self.assertLess(jf_snap_idx, zwave_idx)
            self.assertLess(zwave_idx, jf_idx)

            # Verify jellyfin-config/log/* was excluded from files-index
            jf_index = json.loads(
                self._read_s3_version(
                    "homeops-backup-nfs/sets/2026-12-26/20261226T080000Z-prio/files-index/jellyfin-config.json"
                )
            )
            self.assertEqual([e["relpath"] for e in jf_index["files"]], ["metadata/poster.jpg"])


class PinnedContainerAndScaleTests(unittest.TestCase):
    def _build_stage_tar(self, extra_files: dict[str, bytes] | None = None) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for rel, path in (
                ("kubernetes/apps/backups/scripts/pvc_backup.py", SCRIPTS_DIR / "pvc_backup.py"),
                ("kubernetes/apps/backups/scripts/s3_upload.py", SCRIPTS_DIR / "s3_upload.py"),
                ("kubernetes/apps/backups/scripts/restore_verify.py", SCRIPTS_DIR / "restore_verify.py"),
                ("kubernetes/apps/backups/scripts/run_backup.sh", SCRIPTS_DIR / "run_backup.sh"),
                ("tests/test_pvc_backup.py", Path(__file__)),
            ):
                data = path.read_bytes()
                ti = tarfile.TarInfo(rel)
                ti.size = len(data)
                ti.mode = 0o555
                tf.addfile(ti, io.BytesIO(data))
            if extra_files:
                for rel, data in extra_files.items():
                    ti = tarfile.TarInfo(rel)
                    ti.size = len(data)
                    ti.mode = 0o555
                    tf.addfile(ti, io.BytesIO(data))
        return buf.getvalue()

    def test_pinned_sdk_runtime_suite_and_54564_actual_count_scaled_mock_overhead(self):
        if shutil.which("docker") is None:
            self.skipTest("docker not available")

        # Driver inside pinned public.ecr.aws/lambda/python:3.12 container:
        # 1) Runs SDKStubberValidationTests + VersionedHTTPMockS3Tests (including >64MiB HTTP emulator)
        # 2) Runs actual observed-count-scaled (54,564 files across 17 PVC dirs) staging + persistent boto3
        #    upload (cold Run 1 + warm incremental Run 2) inside read-only container with 1 CPU / 1GiB RAM,
        #    measuring process/SDK overhead & memory/tmpfs bounds (explicitly NOT real WAN/S3 network proof).
        driver = f"""
import importlib.util, json, os, resource, shutil, sqlite3, subprocess, sys, tempfile, time, unittest
from pathlib import Path

sys.path.insert(0, "/tmp/stage/kubernetes/apps/backups/scripts")
import pvc_backup
import s3_upload

spec = importlib.util.spec_from_file_location("tb", "/tmp/stage/tests/test_pvc_backup.py")
tb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tb)

# Part 1: Actual boto3 1.43.127 SDK models + >64MiB HTTP emulator + 412/version mismatch tests
suite = unittest.TestSuite([
    unittest.defaultTestLoader.loadTestsFromTestCase(tb.SDKStubberValidationTests),
    unittest.defaultTestLoader.loadTestsFromTestCase(tb.VersionedHTTPMockS3Tests),
])
res = unittest.TextTestRunner(verbosity=2).run(suite)
if not res.wasSuccessful():
    sys.exit(1)

# Part 2: Actual observed-count-scaled (54,564 files) mock process overhead & resource bounds
counts = {json.dumps(OBSERVED_LIVE_FILE_COUNTS)}
srv, state, endpoint = tb.start_mock_s3()
try:
    with tempfile.TemporaryDirectory(dir="/tmp") as td:
        root = Path(td)
        pvcs = root / "pvcs"
        created_total = 0
        for pvc, count in counts.items():
            pdir = pvcs / pvc
            pdir.mkdir(parents=True, exist_ok=True)
            for i in range(count):
                sub = pdir / f"b-{{i // 1000:02d}}"
                sub.mkdir(exist_ok=True)
                (sub / f"f-{{i:05d}}.dat").write_bytes(f"{{pvc}}-{{i}}".encode())
                created_total += 1

        # Add valid app-exported snapshots for HA/Radarr/Sonarr/Jellyfin; leave frigate/grafana/sabnzbd missing
        ha_db = root / "ha.db"
        tb._create_sqlite_db(ha_db, table="states", rows=[(1, "ROW1")])
        tb._build_ha_tar(pvcs / "home-assistant-config/backups/Custom_backup_1.tar", ha_db)
        rad_db = root / "rad.db"
        tb._create_sqlite_db(rad_db, table="Movies", rows=[(1, "M1")])
        tb._build_zip(pvcs / "radarr-config/Backups/scheduled/radarr_backup_1.zip", {{"radarr.db": rad_db.read_bytes(), "INFO": b"v6"}})
        tb._build_zip(pvcs / "sonarr-config/Backups/scheduled/sonarr_backup_1.zip", {{"config.xml": b"<Config/>", "INFO": b"v4"}})
        jf_db = root / "jf.db"
        tb._create_sqlite_db(jf_db, table="TypedBaseItems", rows=[(1, "J1")])
        (pvcs / "jellyfin-config/backups/2026-12-19T233000Z").mkdir(parents=True)
        shutil.copy2(jf_db, pvcs / "jellyfin-config/backups/2026-12-19T233000Z/jellyfin.db")

        env = os.environ.copy()
        env.update({{
            "AWS_ACCESS_KEY_ID": "test-ak",
            "AWS_SECRET_ACCESS_KEY": "test-sk",
            "AWS_DEFAULT_REGION": "eu-north-1",
            "AWS_ENDPOINT_URL_S3": endpoint,
            "S3_BUCKET": "s3://boundcorp-backups-eu-north-1/homeops-backup-nfs",
            "S3_HEAD_CONCURRENCY": "8",
            "S3_UPLOAD_CONCURRENCY": "2",
            "S3_MAX_BANDWIDTH": "0",
            "S3_DEADLINE_SECONDS": "3300",
            "PVCS_ROOT": str(pvcs),
            "TMPDIR": "/tmp",
            "HOME": "/tmp",
        }})

        # Cold scaled run
        st1 = root / "staging1"
        t0 = time.monotonic()
        m1 = pvc_backup.stage_backups(pvcs, st1, run_id="20261219T120000Z-scale1", now_ts=1797681600.0)
        t_stage1 = time.monotonic() - t0
        env["STAGING_DIR"] = str(st1)
        t1 = time.monotonic()
        r1 = subprocess.run(["/bin/bash", "/tmp/stage/kubernetes/apps/backups/scripts/run_backup.sh"], env=env, capture_output=True, text=True)
        t_up1 = time.monotonic() - t1
        heads1 = len(state.head_calls)
        puts1 = len(state.put_calls)

        # Warm incremental run (blobs already exist -> HEAD dedup only)
        state.head_calls.clear()
        state.put_calls.clear()
        st2 = root / "staging2"
        t2 = time.monotonic()
        m2 = pvc_backup.stage_backups(pvcs, st2, run_id="20261219T130000Z-scale2", now_ts=1797685200.0)
        t_stage2 = time.monotonic() - t2
        env["STAGING_DIR"] = str(st2)
        t3 = time.monotonic()
        r2 = subprocess.run(["/bin/bash", "/tmp/stage/kubernetes/apps/backups/scripts/run_backup.sh"], env=env, capture_output=True, text=True)
        t_up2 = time.monotonic() - t3
        heads2 = len(state.head_calls)
        puts2 = len(state.put_calls)

        # Check peak child RSS (KB) and staging size
        peak_rss_kb = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
        staging_bytes = sum(p.stat().st_size for p in st1.rglob("*") if p.is_file())

        report = {{
            "created_non_db_files": created_total,
            "stage1_sec": round(t_stage1, 3),
            "upload1_sec": round(t_up1, 3),
            "upload1_rc": r1.returncode,
            "heads1": heads1,
            "puts1": puts1,
            "stage2_sec": round(t_stage2, 3),
            "upload2_sec": round(t_up2, 3),
            "upload2_rc": r2.returncode,
            "heads2": heads2,
            "puts2": puts2,
            "peak_child_rss_mib": round(peak_rss_kb / 1024.0, 2),
            "staging_mib": round(staging_bytes / (1024 * 1024), 2),
            "delete_calls": len(state.delete_calls),
            "note": "Local HTTP mock process/SDK overhead only; NOT real WAN/S3 network proof.",
        }}
        print("SCALE_REPORT=" + json.dumps(report, sort_keys=True))
        assert created_total == 54564
        assert r1.returncode == 1  # explicit partial failure due to 3 missing exporters
        assert r2.returncode == 1
        assert len(state.delete_calls) == 0
        assert puts2 < puts1
        assert (t_stage1 + t_up1) < 600.0
        assert (t_stage2 + t_up2) < 300.0
        assert peak_rss_kb < 512 * 1024
finally:
    srv.shutdown()
"""
        tar_bytes = self._build_stage_tar({"driver.py": driver.encode("utf-8")})
        res = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-i",
                "--read-only",
                "--user",
                "1000:1000",
                "--cap-drop=ALL",
                "--memory=1g",
                "--cpus=1",
                "--tmpfs",
                "/tmp:rw,nosuid,size=768m",
                "-e",
                "HOME=/tmp",
                "--entrypoint",
                "/bin/sh",
                PINNED_SDK_IMAGE,
                "-ec",
                '/var/lang/bin/python3 -c "import io,sys,tarfile; tarfile.open(fileobj=io.BytesIO(sys.stdin.buffer.read())).extractall(\'/tmp/stage\')" '
                "&& /var/lang/bin/python3 /tmp/stage/driver.py",
            ],
            input=tar_bytes,
            capture_output=True,
        )
        out = res.stdout.decode("utf-8", "replace")
        err = res.stderr.decode("utf-8", "replace")
        self.assertEqual(res.returncode, 0, out + "\n" + err)
        m = re.search(r"SCALE_REPORT=(\{.*\})", out)
        self.assertIsNotNone(m, out)
        assert m is not None
        print(f"\n[54564-actual-count-scaled-local-mock] {m.group(1)}")

    def test_pinned_frigate_container_vec0_compatibility(self):
        if shutil.which("docker") is None:
            self.skipTest("docker not available")
        tar_bytes = self._build_stage_tar()
        res = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-i",
                "--read-only",
                "--user",
                "1000:1000",
                "--cap-drop=ALL",
                "--memory=512m",
                "--cpus=1",
                "--tmpfs",
                "/tmp:rw,nosuid,size=256m",
                "-e",
                "REQUIRE_VEC0_TESTS=1",
                "--entrypoint",
                "/bin/sh",
                PINNED_FRIGATE_IMAGE,
                "-ec",
                'python3 -c "import io,sys,tarfile; tarfile.open(fileobj=io.BytesIO(sys.stdin.buffer.read())).extractall(\'/tmp/stage\')" '
                "&& cd /tmp/stage && python3 -m unittest tests/test_pvc_backup.py -k ConcurrentWalAndStagingTests -v",
            ],
            input=tar_bytes,
            capture_output=True,
        )
        out = res.stdout.decode("utf-8", "replace")
        err = res.stderr.decode("utf-8", "replace")
        self.assertEqual(res.returncode, 0, out + "\n" + err)

    @unittest.skipIf(yaml is None, "PyYAML is required for rendered job-template tests")
    def test_restore_job_template_rendered_commands_uid1000_root_0770_fsgroup1000(self):
        if shutil.which("docker") is None:
            self.skipTest("docker not available")

        job = yaml.safe_load((REPO_ROOT / "kubernetes/apps/backups/restore-check/job-template.yaml").read_text())
        pod_spec = job["spec"]["template"]["spec"]
        pod_sc = pod_spec["securityContext"]
        self.assertEqual(pod_sc["fsGroup"], 1000)
        init_c = pod_spec["initContainers"][0]
        verify_c = pod_spec["containers"][0]

        tag = f"restore-e2e-{uuid.uuid4().hex[:10]}"
        net_name = f"{tag}-net"
        scripts_vol = f"{tag}-scripts"
        scratch_vols = [f"{tag}-scratch-frigate", f"{tag}-scratch-ha"]
        mock_name = f"{tag}-mock-s3"

        def _render_env(container: dict[str, object], overrides: dict[str, str]) -> list[str]:
            env_map: dict[str, str] = {}
            for item in container.get("env", []):  # type: ignore[union-attr]
                if "value" in item:
                    env_map[str(item["name"])] = str(item["value"])
            env_map.update(overrides)
            flags: list[str] = []
            for k, v in env_map.items():
                flags.extend(["-e", f"{k}={v}"])
            return flags

        def _init_fsgroup_scratch(vol_name: str) -> None:
            res = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--user",
                    "0:0",
                    "-v",
                    f"{vol_name}:/scratch",
                    "--entrypoint",
                    "/bin/sh",
                    PINNED_FRIGATE_IMAGE,
                    "-ec",
                    "chown 0:1000 /scratch && chmod 0770 /scratch",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

        try:
            subprocess.run(["docker", "network", "create", net_name], check=True, capture_output=True, text=True)
            subprocess.run(["docker", "volume", "create", scripts_vol], check=True, capture_output=True, text=True)
            for sv in scratch_vols:
                subprocess.run(["docker", "volume", "create", sv], check=True, capture_output=True, text=True)
                _init_fsgroup_scratch(sv)

            # Populate scripts volume matching ConfigMap defaultMode: 0555
            scripts_tar_buf = io.BytesIO()
            with tarfile.open(fileobj=scripts_tar_buf, mode="w") as tf:
                for fname in ("pvc_backup.py", "restore_verify.py", "s3_upload.py", "run_backup.sh"):
                    data = (SCRIPTS_DIR / fname).read_bytes()
                    ti = tarfile.TarInfo(fname)
                    ti.size = len(data)
                    ti.mode = 0o555
                    tf.addfile(ti, io.BytesIO(data))
            pop_res = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-i",
                    "--user",
                    "0:0",
                    "-v",
                    f"{scripts_vol}:/scripts",
                    "--entrypoint",
                    "/var/lang/bin/python3",
                    PINNED_SDK_IMAGE,
                    "-c",
                    'import io,sys,tarfile; tarfile.open(fileobj=io.BytesIO(sys.stdin.buffer.read())).extractall("/scripts")',
                ],
                input=scripts_tar_buf.getvalue(),
                capture_output=True,
            )
            self.assertEqual(pop_res.returncode, 0, pop_res.stderr.decode() + pop_res.stdout.decode())

            # Negative regression check: direct chmod('/scratch', 0o700) fails UID 1000 on root-owned 0770 fsGroup=1000 mount
            neg = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--read-only",
                    "--user",
                    "1000:1000",
                    "--cap-drop=ALL",
                    "-v",
                    f"{scratch_vols[0]}:/scratch",
                    "--entrypoint",
                    "/var/lang/bin/python3",
                    PINNED_SDK_IMAGE,
                    "-c",
                    'import os; os.chmod("/scratch", 0o700)',
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(neg.returncode, 0)
            self.assertIn("PermissionError", neg.stderr)

            # Generate realistic Frigate vec0 SQLite DB inside pinned Frigate container
            gen_frigate_py = (
                "import base64, importlib.util, json, sqlite3, sys, tempfile\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, '/scripts')\n"
                "import pvc_backup\n"
                "spec = importlib.util.spec_from_file_location('tb', '/tmp/tb.py')\n"
                "tb = importlib.util.module_from_spec(spec); spec.loader.exec_module(tb)\n"
                "with tempfile.TemporaryDirectory() as td:\n"
                "    live = Path(td) / 'live.db'\n"
                "    exp = Path(td) / 'frigate-2026-12-19T233000Z.db'\n"
                "    tb._create_realistic_frigate_vec0_db(live, '/usr/local/lib/vec0')\n"
                "    src = sqlite3.connect(f'file:{live}?mode=ro', uri=True)\n"
                "    dst = sqlite3.connect(str(exp))\n"
                "    src.backup(dst); dst.close(); src.close()\n"
                "    ver = pvc_backup.verify_sqlite_offline(exp, require_vec0=True)\n"
                "    print(json.dumps({'b64': base64.b64encode(exp.read_bytes()).decode('ascii'), 'verification': ver}))\n"
            )
            tb_tar_buf = io.BytesIO()
            with tarfile.open(fileobj=tb_tar_buf, mode="w") as tf:
                tb_bytes = Path(__file__).read_bytes()
                ti = tarfile.TarInfo("tb.py")
                ti.size = len(tb_bytes)
                ti.mode = 0o444
                tf.addfile(ti, io.BytesIO(tb_bytes))
            frigate_gen = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-i",
                    "--read-only",
                    "--user",
                    "1000:1000",
                    "--cap-drop=ALL",
                    "--tmpfs",
                    "/tmp:rw,nosuid,size=64m",
                    "-v",
                    f"{scripts_vol}:/scripts:ro",
                    "--entrypoint",
                    "/bin/sh",
                    PINNED_FRIGATE_IMAGE,
                    "-ec",
                    'python3 -c "import io,sys,tarfile; tarfile.open(fileobj=io.BytesIO(sys.stdin.buffer.read())).extractall(\'/tmp\')" '
                    f'&& python3 -c "{gen_frigate_py}"',
                ],
                input=tb_tar_buf.getvalue(),
                capture_output=True,
            )
            self.assertEqual(
                frigate_gen.returncode,
                0,
                frigate_gen.stderr.decode("utf-8", "replace") + frigate_gen.stdout.decode("utf-8", "replace"),
            )
            frigate_gen_payload = json.loads(frigate_gen.stdout.decode("utf-8").strip())
            frigate_db_bytes = base64.b64decode(frigate_gen_payload["b64"])
            frigate_ver = frigate_gen_payload["verification"]

            # Build HA tar fixture in memory
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ha_db = root / "ha.db"
                _create_sqlite_db(ha_db, table="states", rows=[(1, "SECRET_HA_TOKEN")])
                ha_tar = root / "Custom_backup_2026-12-19_03.00_001.tar"
                _build_ha_tar(ha_tar, ha_db, wal_bytes=b"")
                ha_tar_bytes = ha_tar.read_bytes()

            set_prefix = "homeops-backup-nfs/sets/2026-12-19/20261219T120000Z-e2e"
            frigate_rel = "snapshots/frigate-config/frigate-2026-12-19T233000Z.db"
            ha_rel = "snapshots/home-assistant-config/Custom_backup_2026-12-19_03.00_001.tar"
            manifest_doc = {
                "schema_version": 1,
                "run_id": "20261219T120000Z-e2e",
                "status": "succeeded",
                "pvcs": {
                    "frigate-config": {
                        "status": "ok",
                        "strategy": "app_export_sqlite",
                        "snapshot": {
                            "staged_relpath": frigate_rel,
                            "s3_key": f"{set_prefix}/{frigate_rel}",
                            "s3_version_id": "v1-frigate-pinned",
                            "sha256": hashlib.sha256(frigate_db_bytes).hexdigest(),
                            "bytes": len(frigate_db_bytes),
                            "verification": frigate_ver,
                        },
                    },
                    "home-assistant-config": {
                        "status": "ok",
                        "strategy": "app_export_tar",
                        "snapshot": {
                            "staged_relpath": ha_rel,
                            "s3_key": f"{set_prefix}/{ha_rel}",
                            "s3_version_id": "v1-ha-pinned",
                            "sha256": hashlib.sha256(ha_tar_bytes).hexdigest(),
                            "bytes": len(ha_tar_bytes),
                            "verification": {"tables": {"states": 1}},
                        },
                    },
                },
            }
            manifest_bytes = json.dumps(manifest_doc, indent=2, sort_keys=True).encode("utf-8")

            mock_server_py = f"""
import base64, hashlib, http.server, importlib.util, socketserver, sys
sys.path.insert(0, "/scripts")
spec = importlib.util.spec_from_file_location("tb", "/tmp/stage/tb.py")
tb = importlib.util.module_from_spec(spec); spec.loader.exec_module(tb)
state = tb.MockVersionedS3State()
bmap = state.bucket_map("boundcorp-backups-eu-north-1")
for key, vid, data in (
    ({f"{set_prefix}/{frigate_rel}"!r}, "v1-frigate-pinned", base64.b64decode({base64.b64encode(frigate_db_bytes).decode("ascii")!r})),
    ({f"{set_prefix}/{ha_rel}"!r}, "v1-ha-pinned", base64.b64decode({base64.b64encode(ha_tar_bytes).decode("ascii")!r})),
    ({f"{set_prefix}/manifest.json"!r}, "v1-manifest-pinned", base64.b64decode({base64.b64encode(manifest_bytes).decode("ascii")!r})),
):
    bmap[key] = [{{
        "VersionId": vid,
        "ETag": hashlib.md5(data).hexdigest(),
        "ContentLength": len(data),
        "ChecksumSHA256": base64.b64encode(hashlib.sha256(data).digest()).decode("ascii"),
        "ChecksumType": "FULL_OBJECT",
        "IsLatest": True,
        "Data": data,
    }}]

class Handler(tb._MockVersionedS3Handler):
    pass
Handler.state = state

class Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

srv = Srv(("0.0.0.0", 18080), Handler)
print("MOCK_S3_READY", flush=True)
srv.serve_forever()
"""
            mock_tar_buf = io.BytesIO()
            with tarfile.open(fileobj=mock_tar_buf, mode="w") as tf:
                for rel, data in (
                    ("tb.py", Path(__file__).read_bytes()),
                    ("mock_srv.py", mock_server_py.encode("utf-8")),
                ):
                    ti = tarfile.TarInfo(rel)
                    ti.size = len(data)
                    ti.mode = 0o555
                    tf.addfile(ti, io.BytesIO(data))

            subprocess.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    mock_name,
                    "--network",
                    net_name,
                    "--tmpfs",
                    "/tmp:rw,nosuid,size=64m",
                    "-v",
                    f"{scripts_vol}:/scripts:ro",
                    "--entrypoint",
                    "/bin/sh",
                    PINNED_SDK_IMAGE,
                    "-ec",
                    "mkdir -p /tmp/stage && sleep 300",
                ],
                check=True,
                capture_output=True,
            )
            # Copy mock payload and start server in detached container via docker exec -d
            # Better: start server directly as PID 1 after piping tar! Actually let's pass payload via python -c env/stdin?
            # Instead, write tar into mock container and exec mock_srv.py in background, wait for HTTP ready.
            subprocess.run(
                [
                    "docker",
                    "exec",
                    "-i",
                    mock_name,
                    "/var/lang/bin/python3",
                    "-c",
                    'import io,sys,tarfile; tarfile.open(fileobj=io.BytesIO(sys.stdin.buffer.read())).extractall("/tmp/stage")',
                ],
                input=mock_tar_buf.getvalue(),
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [
                    "docker",
                    "exec",
                    "-d",
                    mock_name,
                    "/bin/sh",
                    "-c",
                    "/var/lang/bin/python3 /tmp/stage/mock_srv.py >/tmp/mock.log 2>&1",
                ],
                check=True,
                capture_output=True,
            )
            wait_res = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    net_name,
                    "--entrypoint",
                    "/var/lang/bin/python3",
                    PINNED_SDK_IMAGE,
                    "-c",
                    f"import time, urllib.request\n"
                    f"for _ in range(50):\n"
                    f"    try:\n"
                    f"        urllib.request.urlopen('http://{mock_name}:18080/health', timeout=1)\n"
                    f"    except urllib.error.HTTPError:\n"
                    f"        break\n"
                    f"    except Exception:\n"
                    f"        time.sleep(0.1)\n"
                    f"else:\n"
                    f"    raise SystemExit('mock-s3 did not become ready')\n",
                ],
                capture_output=True,
                text=True,
            )
            if wait_res.returncode != 0:
                log_res = subprocess.run(["docker", "exec", mock_name, "cat", "/tmp/mock.log"], capture_output=True, text=True)
                self.fail(f"mock-s3 failed to start: {wait_res.stderr}\n{log_res.stdout}\n{log_res.stderr}")

            scenarios = (
                ("frigate-config", frigate_rel, "v1-frigate-pinned", scratch_vols[0]),
                ("home-assistant-config", ha_rel, "v1-ha-pinned", scratch_vols[1]),
            )
            for pvc_name, relpath, expected_vid, scratch_vol in scenarios:
                dl_env = _render_env(
                    init_c,
                    {
                        "AWS_ACCESS_KEY_ID": "test-ak",
                        "AWS_SECRET_ACCESS_KEY": "test-sk",
                        "AWS_ENDPOINT_URL_S3": f"http://{mock_name}:18080",
                        "SET_PREFIX": f"s3://boundcorp-backups-eu-north-1/{set_prefix}",
                        "MANIFEST_VERSION_ID": "v1-manifest-pinned",
                        "SNAPSHOT_RELPATH": relpath,
                        "PVC_NAME": pvc_name,
                    },
                )
                dl_res = subprocess.run(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "--network",
                        net_name,
                        "--read-only",
                        "--user",
                        f"{init_c['securityContext']['runAsUser']}:{init_c['securityContext']['runAsGroup']}",
                        "--cap-drop=ALL",
                        "--tmpfs",
                        "/tmp:rw,nosuid,size=64m",
                        "-v",
                        f"{scratch_vol}:/scratch",
                        "-v",
                        f"{scripts_vol}:/scripts:ro",
                        *dl_env,
                        "--entrypoint",
                        init_c["command"][0],
                        init_c["image"],
                        *init_c["command"][1:],
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(dl_res.returncode, 0, f"{pvc_name} init failed:\n{dl_res.stdout}\n{dl_res.stderr}")
                self.assertIn(f"version={expected_vid}", dl_res.stdout)

                vf_env = _render_env(verify_c, {"PVC_NAME": pvc_name})
                vf_res = subprocess.run(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "--read-only",
                        "--user",
                        f"{verify_c['securityContext']['runAsUser']}:{verify_c['securityContext']['runAsGroup']}",
                        "--cap-drop=ALL",
                        "--tmpfs",
                        "/tmp:rw,nosuid,size=64m",
                        "-v",
                        f"{scratch_vol}:/scratch",
                        "-v",
                        f"{scripts_vol}:/scripts:ro",
                        *vf_env,
                        "--entrypoint",
                        verify_c["command"][0],
                        verify_c["image"],
                        *verify_c["command"][1:],
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(vf_res.returncode, 0, f"{pvc_name} verify failed:\n{vf_res.stdout}\n{vf_res.stderr}")
                report = json.loads(vf_res.stdout)
                self.assertEqual(report["pvc"], pvc_name)
                self.assertTrue(report["version_id_pinned"])
                self.assertEqual(report["s3_version_id"], expected_vid)
                self.assertTrue(report["sha256_matched"])
                self.assertTrue(report["bytes_matched"])
                self.assertEqual(report["integrity_check"], "ok")
                self.assertEqual(report["quick_check"], "ok")
                self.assertEqual(report["scratch_dir"], "/scratch/work/verified")
                if pvc_name == "frigate-config":
                    self.assertIn("vec_thumbnails", report["vec0_tables"])
                    self.assertEqual(report["tables"]["vec_thumbnails"], 2)
                else:
                    self.assertEqual(report["tables"], {"states": 1})

                # Verify exact ownership & permissions on /scratch and its private child tree
                inspect_py = (
                    "import json, os, stat\n"
                    "info = {}\n"
                    "for p in ('/scratch', '/scratch/work', '/scratch/work/set', '/scratch/work/verified', '/scratch/work/verified/restore-check-report.json'):\n"
                    "    st = os.stat(p)\n"
                    "    info[p] = {'uid': st.st_uid, 'gid': st.st_gid, 'mode': oct(stat.S_IMODE(st.st_mode))}\n"
                    "print(json.dumps(info))\n"
                )
                ins_res = subprocess.run(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "--user",
                        "0:0",
                        "-v",
                        f"{scratch_vol}:/scratch:ro",
                        "--entrypoint",
                        "/var/lang/bin/python3",
                        PINNED_SDK_IMAGE,
                        "-c",
                        inspect_py,
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(ins_res.returncode, 0, ins_res.stderr)
                fs_info = json.loads(ins_res.stdout)
                self.assertEqual(fs_info["/scratch"], {"uid": 0, "gid": 1000, "mode": "0o770"})
                self.assertEqual(fs_info["/scratch/work"]["uid"], 1000)
                self.assertEqual(fs_info["/scratch/work"]["mode"], "0o700")
                self.assertEqual(fs_info["/scratch/work/set"]["uid"], 1000)
                self.assertEqual(fs_info["/scratch/work/set"]["mode"], "0o700")
                self.assertEqual(fs_info["/scratch/work/verified"]["uid"], 1000)
                self.assertEqual(fs_info["/scratch/work/verified"]["mode"], "0o700")
                self.assertEqual(fs_info["/scratch/work/verified/restore-check-report.json"]["uid"], 1000)
        finally:
            subprocess.run(["docker", "rm", "-f", mock_name], capture_output=True)
            for sv in scratch_vols:
                subprocess.run(["docker", "volume", "rm", "-f", sv], capture_output=True)
            subprocess.run(["docker", "volume", "rm", "-f", scripts_vol], capture_output=True)
            subprocess.run(["docker", "network", "rm", net_name], capture_output=True)


if __name__ == "__main__":
    unittest.main()
