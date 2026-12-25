#!/usr/bin/env python3
"""Immutable S3 uploader using a persistent boto3/botocore client and exact VersionIds.

Replaces per-file `aws` CLI invocations with a single persistent
`boto3`/`botocore` S3 client (connection pooling, standard retries, timeouts,
bounded concurrency, and token-bucket bandwidth throttling):
- Content-addressed non-DB file blobs (`content/sha256/<hex>`) verified via
  `HeadObject(..., ChecksumMode="ENABLED")` (with full-byte streaming
  `safehashget` fallback whenever `FULL_OBJECT` SHA-256 is absent or
  `COMPOSITE`) and uploaded once with `IfNoneMatch="*"` and full SHA-256
  verification, avoiding 30-day `NoncurrentVersionExpiration` data loss while
  deduplicating unchanged files.
- Run-addressed per-PVC file indexes (`sets/<date>/<run_id>/files-index/<pvc>.json`),
  verified snapshots (`sets/<date>/<run_id>/snapshots/<pvc>/...`), finalized
  `manifest.json`, and `status/runs/<run_id>.json` uploaded with strict
  `IfNoneMatch="*"` (fail closed on any collision/overwrite race).
- Streaming multipart uploads (`> single_put_max_bytes`, default 64 MiB in
  16 MiB parts) using `ChecksumAlgorithm="SHA256"`, `ChecksumType="COMPOSITE"`,
  `MpuObjectSize`, `IfNoneMatch="*"` on completion, and post-completion
  full-byte `safehashget` verification, with zero remote `DELETE` /
  `AbortMultipartUpload` calls.
- Optimistic concurrency (`IfNoneMatch="*"` or `IfMatch=<etag>`) on the mutable
  convenience pointer `status/latest-complete.json`, updated only when zero
  staging and zero upload errors occurred.
"""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import fnmatch
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import threading
import time
from typing import Any
import uuid

try:
    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError
except ImportError:  # pragma: no cover - allows offline import in non-boto3 verify container
    boto3 = None  # type: ignore[assignment]
    Config = None  # type: ignore[assignment,misc]
    BotoCoreError = Exception  # type: ignore[assignment,misc]
    ClientError = Exception  # type: ignore[assignment,misc]

CHUNK_BYTES = 1024 * 1024
DEFAULT_SINGLE_PUT_MAX_BYTES = 64 * 1024 * 1024  # 64 MiB
DEFAULT_MULTIPART_PART_BYTES = 16 * 1024 * 1024  # 16 MiB
DEFAULT_HEAD_CONCURRENCY = 24
DEFAULT_UPLOAD_CONCURRENCY = 8
DEFAULT_MAX_BANDWIDTH = "20MB/s"
DEFAULT_DEADLINE_SECONDS = 5400
RETRYABLE_HTTP_STATUS = frozenset({408, 429, 500, 502, 503, 504})


class S3PreconditionError(RuntimeError):
    """Raised when S3 returns 412 PreconditionFailed or 409 ConditionalRequestConflict."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


class S3NotFoundError(RuntimeError):
    """Raised when S3 reports the key or version does not exist."""


def parse_s3_uri(s3_uri: str) -> tuple[str, str]:
    """Split s3://bucket/prefix into (bucket, stripped_prefix)."""
    if not s3_uri.startswith("s3://"):
        raise ValueError(f"Invalid S3 URI: {s3_uri!r}")
    rest = s3_uri[len("s3://") :].strip("/")
    if not rest:
        raise ValueError(f"Missing bucket in S3 URI: {s3_uri!r}")
    if "/" not in rest:
        return rest, ""
    bucket, prefix = rest.split("/", 1)
    return bucket, prefix.strip("/")


def join_key(prefix: str, *parts: str) -> str:
    cleaned = [p.strip("/") for p in (prefix, *parts) if p and p.strip("/")]
    return "/".join(cleaned)


def check_deadline(deadline_mono: float | None, stage: str) -> None:
    if deadline_mono is not None and time.monotonic() >= deadline_mono:
        raise RuntimeError(f"Backup deadline exceeded during {stage}; failing closed")


def parse_bandwidth_bytes_per_sec(spec: str) -> int:
    """Parse bandwidth spec like '20MB/s', '20MiB/s', '500KB/s', or '0' (unlimited)."""
    raw = spec.strip().lower()
    if raw in ("", "0", "unlimited", "none"):
        return 0
    if raw.endswith("/s"):
        raw = raw[:-2].strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kmgt]i?b?|b)?", raw)
    if not m:
        raise ValueError(f"Unsupported bandwidth specification: {spec!r}")
    num = float(m.group(1))
    unit = m.group(2) or "b"
    multipliers = {
        "b": 1,
        "k": 1000,
        "kb": 1000,
        "ki": 1024,
        "kib": 1024,
        "m": 1000**2,
        "mb": 1000**2,
        "mi": 1024**2,
        "mib": 1024**2,
        "g": 1000**3,
        "gb": 1000**3,
        "gi": 1024**3,
        "gib": 1024**3,
        "t": 1000**4,
        "tb": 1000**4,
        "ti": 1024**4,
        "tib": 1024**4,
    }
    return max(1, int(num * multipliers[unit]))


class TokenBucketLimiter:
    """Thread-safe byte-rate limiter using a simple token bucket."""

    def __init__(self, bytes_per_sec: int) -> None:
        self.rate = float(bytes_per_sec)
        self.capacity = float(max(bytes_per_sec, CHUNK_BYTES)) if bytes_per_sec > 0 else 0.0
        self.tokens = self.capacity
        self.updated = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, num_bytes: int) -> None:
        if self.rate <= 0 or num_bytes <= 0:
            return
        remaining = float(num_bytes)
        while remaining > 0:
            take = min(remaining, self.capacity)
            with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self.updated)
                self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
                self.updated = now
                if self.tokens >= take:
                    self.tokens -= take
                    remaining -= take
                    continue
                wait_sec = (take - self.tokens) / self.rate
            time.sleep(min(wait_sec, 0.25))


class _RateLimitedStream:
    """Seekable file-like wrapper enforcing TokenBucketLimiter and deadline checks on reads."""

    def __init__(
        self,
        raw_stream: Any,
        size: int,
        limiter: TokenBucketLimiter,
        deadline_mono: float | None = None,
        stage: str = "upload",
    ) -> None:
        self._raw = raw_stream
        self._size = int(size)
        self._limiter = limiter
        self._deadline_mono = deadline_mono
        self._stage = stage

    def read(self, n: int = -1) -> bytes:
        check_deadline(self._deadline_mono, self._stage)
        data = self._raw.read(n)
        if data:
            self._limiter.acquire(len(data))
        return data

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._raw.seek(offset, whence)

    def tell(self) -> int:
        return self._raw.tell()

    def __len__(self) -> int:
        return self._size


def sha256_file_stable(path: Path) -> tuple[str, str, int, int]:
    """Return (hex_sha256, base64_sha256, byte_size, mtime_ns) verifying lstat stability."""
    for attempt in range(3):
        st1 = os.lstat(path)
        if stat.S_ISLNK(st1.st_mode) or not stat.S_ISREG(st1.st_mode):
            raise RuntimeError(f"Unsupported non-regular or symlinked path: {path}")
        digest = hashlib.sha256()
        total = 0
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
                total += len(chunk)
        st2 = os.lstat(path)
        if (st1.st_size, st1.st_mtime_ns) == (st2.st_size, st2.st_mtime_ns) and total == st1.st_size:
            raw = digest.digest()
            return raw.hex(), base64.b64encode(raw).decode("ascii"), st1.st_size, st1.st_mtime_ns
        if attempt < 2:
            time.sleep(0.5)
    raise RuntimeError(f"Source file mutated during read (partial-write guard): {path}")


def sha256_b64_and_hex(path: Path) -> tuple[str, str, int]:
    """Return (hex_sha256, base64_sha256, byte_size) for a regular file."""
    hex_digest, b64_digest, size, _mtime_ns = sha256_file_stable(path)
    return hex_digest, b64_digest, size


def copy_and_hash_file(src: Path, dest: Path) -> tuple[str, str, int, int]:
    """Copy a regular file to `dest` while hashing and checking source lstat stability."""
    for attempt in range(3):
        st1 = os.lstat(src)
        if stat.S_ISLNK(st1.st_mode) or not stat.S_ISREG(st1.st_mode):
            raise RuntimeError(f"Unsupported non-regular or symlinked path: {src}")
        digest = hashlib.sha256()
        total = 0
        with src.open("rb") as sfh, dest.open("wb") as dfh:
            while True:
                chunk = sfh.read(CHUNK_BYTES)
                if not chunk:
                    break
                dfh.write(chunk)
                digest.update(chunk)
                total += len(chunk)
        st2 = os.lstat(src)
        if (st1.st_size, st1.st_mtime_ns) == (st2.st_size, st2.st_mtime_ns) and total == st1.st_size:
            raw = digest.digest()
            return raw.hex(), base64.b64encode(raw).decode("ascii"), st1.st_size, st1.st_mtime_ns
        if attempt < 2:
            time.sleep(0.5)
    raise RuntimeError(f"Source mutated during staging copy: {src}")


def composite_sha256_b64(part_raw_digests: list[bytes]) -> str:
    """Compute S3 COMPOSITE SHA-256 base64 digest from raw binary part digests."""
    outer = hashlib.sha256()
    for d in part_raw_digests:
        outer.update(d)
    return base64.b64encode(outer.digest()).decode("ascii")


def _client_http_status(exc: ClientError) -> int:
    return int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0)


def _client_error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code") or "")


def _is_precondition_error(exc: ClientError) -> tuple[bool, str]:
    status = _client_http_status(exc)
    code = _client_error_code(exc)
    if status == 412 or code == "PreconditionFailed":
        return True, "412"
    if status == 409 or code == "ConditionalRequestConflict":
        return True, "409"
    return False, ""


def _verify_upload_response(
    resp: dict[str, Any],
    key: str,
    expected_b64: str,
    is_multipart: bool = False,
    part_count: int = 1,
) -> tuple[str, str]:
    version_id = str(resp.get("VersionId") or "").strip()
    etag = str(resp.get("ETag") or "").strip().strip('"')
    if not version_id:
        raise RuntimeError(f"S3 response for {key} missing VersionId (bucket versioning required)")
    if not etag:
        raise RuntimeError(f"S3 response for {key} missing ETag")

    returned_checksum = resp.get("ChecksumSHA256")
    if returned_checksum is not None:
        valid = {expected_b64}
        if is_multipart:
            valid.add(f"{expected_b64}-{part_count}")
        if str(returned_checksum) not in valid:
            raise RuntimeError(
                f"S3 ChecksumSHA256 mismatch for {key}: got {returned_checksum!r}, expected {expected_b64!r}"
            )
    return version_id, etag


class S3Client:
    """Persistent boto3/botocore S3 client with pooling, standard retries, and throttling.

    Never defines or invokes remote DELETE or AbortMultipartUpload operations.
    """

    def __init__(
        self,
        bucket: str,
        region: str,
        *,
        endpoint_url: str | None = None,
        max_bandwidth: str = DEFAULT_MAX_BANDWIDTH,
        connect_timeout: int = 15,
        read_timeout: int = 60,
        max_attempts: int | None = None,
        max_pool_connections: int = 16,
        deadline_mono: float | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        session_token: str | None = None,
    ) -> None:
        if boto3 is None or Config is None:
            raise RuntimeError("boto3 and botocore are required for S3 transport")
        self.bucket = bucket
        self.region = region
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.max_attempts = (
            max_attempts if max_attempts is not None else int(os.environ.get("AWS_MAX_ATTEMPTS", "5"))
        )
        self.deadline_mono = deadline_mono
        self._limiter = TokenBucketLimiter(parse_bandwidth_bytes_per_sec(max_bandwidth))
        self._incomplete_lock = threading.Lock()
        self.incomplete_uploads: list[dict[str, Any]] = []

        ep = (endpoint_url or os.environ.get("AWS_ENDPOINT_URL_S3") or "").strip() or None
        self.endpoint_url = ep

        session_kwargs: dict[str, Any] = {"region_name": region}
        eff_access = access_key if access_key is not None else os.environ.get("AWS_ACCESS_KEY_ID")
        eff_secret = secret_key if secret_key is not None else os.environ.get("AWS_SECRET_ACCESS_KEY")
        eff_token = session_token if session_token is not None else os.environ.get("AWS_SESSION_TOKEN")
        if eff_access is not None:
            session_kwargs["aws_access_key_id"] = eff_access
        if eff_secret is not None:
            session_kwargs["aws_secret_access_key"] = eff_secret
        if eff_token is not None:
            session_kwargs["aws_session_token"] = eff_token

        self._session = boto3.session.Session(**session_kwargs)
        creds = self._session.get_credentials()
        if creds is None:
            raise RuntimeError("Missing AWS credentials for S3Client")

        cfg = Config(
            region_name=region,
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            retries={"max_attempts": max(1, self.max_attempts), "mode": "standard"},
            max_pool_connections=max(10, int(max_pool_connections)),
            s3={"addressing_style": "path" if ep else "virtual"},
        )
        self._client = self._session.client("s3", endpoint_url=ep, config=cfg)

    @property
    def client(self) -> Any:
        return self._client

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

    def record_incomplete_upload(
        self,
        *,
        key: str,
        upload_id: str,
        parts_uploaded: int,
        bytes_uploaded: int,
        reason: str,
    ) -> None:
        record = {
            "key": key,
            "upload_id": upload_id,
            "parts_uploaded": parts_uploaded,
            "bytes_uploaded": bytes_uploaded,
            "reason": reason,
            "remote_abort_called": False,
            "lifecycle_implication": (
                "No remote AbortMultipartUpload/DELETE executed under no-delete policy; "
                "object key remains uncommitted/invisible and staged parts expire via bucket "
                "AbortIncompleteMultipartUpload (7 days) lifecycle rule."
            ),
        }
        with self._incomplete_lock:
            self.incomplete_uploads.append(record)
        print(json.dumps({"warning": "incomplete_multipart_upload", **record}, sort_keys=True), file=sys.stderr)

    def head_object(self, key: str, *, version_id: str | None = None) -> dict[str, Any] | None:
        check_deadline(self.deadline_mono, f"head_object:{key}")
        kwargs: dict[str, Any] = {"Bucket": self.bucket, "Key": key, "ChecksumMode": "ENABLED"}
        if version_id is not None:
            kwargs["VersionId"] = version_id
        try:
            resp = self._client.head_object(**kwargs)
        except ClientError as exc:
            status = _client_http_status(exc)
            err_code = _client_error_code(exc)
            if status == 404 or err_code in ("404", "NoSuchKey", "NotFound", "NoSuchVersion"):
                return None
            raise RuntimeError(f"S3 HEAD {key} failed with HTTP {status} ({err_code}): {exc}") from exc
        except BotoCoreError as exc:
            raise RuntimeError(f"S3 HEAD {key} transport/SDK error: {exc}") from exc
        return {
            "VersionId": str(resp.get("VersionId") or "").strip(),
            "ETag": str(resp.get("ETag") or "").strip().strip('"'),
            "ContentLength": resp.get("ContentLength"),
            "ChecksumSHA256": resp.get("ChecksumSHA256"),
            "ChecksumType": resp.get("ChecksumType"),
            "Metadata": resp.get("Metadata") or {},
        }

    def put_object_file(
        self,
        local_path: Path,
        key: str,
        size: int,
        sha256_hex: str,
        sha256_b64: str,
        *,
        if_none_match: str | None = "*",
        if_match: str | None = None,
    ) -> dict[str, Any]:
        check_deadline(self.deadline_mono, f"put_object:{key}")
        try:
            with local_path.open("rb") as fh:
                body: Any = (
                    b""
                    if size == 0
                    else _RateLimitedStream(fh, size, self._limiter, self.deadline_mono, f"put_object:{key}")
                )
                kwargs: dict[str, Any] = {
                    "Bucket": self.bucket,
                    "Key": key,
                    "Body": body,
                    "ContentLength": int(size),
                    "ChecksumAlgorithm": "SHA256",
                    "ChecksumSHA256": sha256_b64,
                    "Metadata": {"sha256": sha256_hex},
                }
                if if_none_match is not None:
                    kwargs["IfNoneMatch"] = if_none_match
                if if_match is not None:
                    kwargs["IfMatch"] = if_match
                return self._client.put_object(**kwargs)
        except ClientError as exc:
            is_pre, code = _is_precondition_error(exc)
            if is_pre:
                raise S3PreconditionError(
                    f"S3 PUT {key} precondition conflict ({code} {_client_error_code(exc)}): {exc}",
                    code=code,
                ) from exc
            raise RuntimeError(
                f"S3 PUT {key} failed with HTTP {_client_http_status(exc)} ({_client_error_code(exc)}): {exc}"
            ) from exc
        except BotoCoreError as exc:
            raise RuntimeError(f"S3 PUT {key} transport/SDK error: {exc}") from exc

    def create_multipart_upload(self, key: str, sha256_hex: str) -> str:
        check_deadline(self.deadline_mono, f"create_multipart_upload:{key}")
        try:
            resp = self._client.create_multipart_upload(
                Bucket=self.bucket,
                Key=key,
                ChecksumAlgorithm="SHA256",
                ChecksumType="COMPOSITE",
                Metadata={"sha256": sha256_hex},
            )
        except ClientError as exc:
            raise RuntimeError(
                f"S3 CreateMultipartUpload {key} failed ({_client_http_status(exc)} {_client_error_code(exc)}): {exc}"
            ) from exc
        except BotoCoreError as exc:
            raise RuntimeError(f"S3 CreateMultipartUpload {key} transport/SDK error: {exc}") from exc
        upload_id = str(resp.get("UploadId") or "").strip()
        if not upload_id:
            raise RuntimeError(f"CreateMultipartUpload for {key} returned no UploadId")
        return upload_id

    def upload_part(
        self,
        key: str,
        upload_id: str,
        part_number: int,
        part_bytes: bytes,
        part_b64: str,
    ) -> dict[str, Any]:
        check_deadline(self.deadline_mono, f"upload_part:{key}:{part_number}")
        bio = io.BytesIO(part_bytes)
        body = _RateLimitedStream(
            bio, len(part_bytes), self._limiter, self.deadline_mono, f"upload_part:{key}:{part_number}"
        )
        try:
            resp = self._client.upload_part(
                Bucket=self.bucket,
                Key=key,
                UploadId=upload_id,
                PartNumber=part_number,
                Body=body,
                ContentLength=len(part_bytes),
                ChecksumAlgorithm="SHA256",
                ChecksumSHA256=part_b64,
            )
        except ClientError as exc:
            raise RuntimeError(
                f"S3 UploadPart {part_number} for {key} failed ({_client_http_status(exc)} {_client_error_code(exc)}): {exc}"
            ) from exc
        except BotoCoreError as exc:
            raise RuntimeError(f"S3 UploadPart {part_number} for {key} transport/SDK error: {exc}") from exc
        etag = str(resp.get("ETag") or "").strip()
        if not etag:
            raise RuntimeError(f"upload_part {part_number} for {key} missing ETag")
        returned_chk = resp.get("ChecksumSHA256")
        if returned_chk is not None and str(returned_chk) != part_b64:
            raise RuntimeError(
                f"upload_part {part_number} for {key} ChecksumSHA256 mismatch: {returned_chk!r} != {part_b64!r}"
            )
        return {
            "PartNumber": part_number,
            "ETag": etag if etag.startswith('"') else f'"{etag}"',
            "ChecksumSHA256": str(returned_chk or part_b64),
        }

    def complete_multipart_upload(
        self,
        key: str,
        upload_id: str,
        parts: list[dict[str, Any]],
        total_size: int,
        comp_b64: str,
        *,
        if_none_match: str | None = "*",
    ) -> dict[str, Any]:
        check_deadline(self.deadline_mono, f"complete_multipart_upload:{key}")
        kwargs: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": key,
            "UploadId": upload_id,
            "MultipartUpload": {"Parts": parts},
            "ChecksumType": "COMPOSITE",
            "ChecksumSHA256": comp_b64,
            "MpuObjectSize": int(total_size),
        }
        if if_none_match is not None:
            kwargs["IfNoneMatch"] = if_none_match
        try:
            return self._client.complete_multipart_upload(**kwargs)
        except ClientError as exc:
            is_pre, code = _is_precondition_error(exc)
            if is_pre:
                raise S3PreconditionError(
                    f"S3 CompleteMultipartUpload {key} precondition conflict ({code} {_client_error_code(exc)}): {exc}",
                    code=code,
                ) from exc
            raise RuntimeError(
                f"S3 CompleteMultipartUpload {key} failed ({_client_http_status(exc)} {_client_error_code(exc)}): {exc}"
            ) from exc
        except BotoCoreError as exc:
            raise RuntimeError(f"S3 CompleteMultipartUpload {key} transport/SDK error: {exc}") from exc

    def get_object_sha256_and_size(
        self,
        key: str,
        *,
        version_id: str | None = None,
    ) -> tuple[str, str, int, str]:
        """safehashget: stream GET in memory chunks and return (hex, b64, size, version_id)."""
        last_exc: Exception | None = None
        for attempt in range(max(1, self.max_attempts)):
            check_deadline(self.deadline_mono, f"safehashget:{key}")
            hasher = hashlib.sha256()
            total = 0
            body = None
            try:
                kwargs: dict[str, Any] = {"Bucket": self.bucket, "Key": key, "ChecksumMode": "ENABLED"}
                if version_id is not None:
                    kwargs["VersionId"] = version_id
                resp = self._client.get_object(**kwargs)
                got_vid = str(resp.get("VersionId") or "").strip()
                if not got_vid:
                    raise RuntimeError(f"S3 GET {key} missing VersionId (bucket versioning required)")
                if version_id is not None and got_vid != version_id:
                    raise RuntimeError(f"S3 VersionId mismatch for {key}: got {got_vid!r}, expected {version_id!r}")
                body = resp["Body"]
                for chunk in body.iter_chunks(chunk_size=CHUNK_BYTES):
                    check_deadline(self.deadline_mono, f"safehashget:{key}")
                    if not chunk:
                        continue
                    self._limiter.acquire(len(chunk))
                    hasher.update(chunk)
                    total += len(chunk)
                cl = resp.get("ContentLength")
                if cl is not None and int(cl) != total:
                    raise RuntimeError(f"safehashget truncated read for {key}: {total} != {cl}")
                raw = hasher.digest()
                return hasher.hexdigest(), base64.b64encode(raw).decode("ascii"), total, got_vid
            except ClientError as exc:
                status = _client_http_status(exc)
                err_code = _client_error_code(exc)
                if status == 404 or err_code in ("404", "NoSuchKey", "NoSuchVersion"):
                    raise S3NotFoundError(f"S3 GET {key} (version_id={version_id!r}) not found: {exc}") from exc
                if status in RETRYABLE_HTTP_STATUS and attempt + 1 < self.max_attempts:
                    last_exc = exc
                    time.sleep(min(0.2 * (2**attempt), 4.0))
                    continue
                raise RuntimeError(f"S3 GET {key} failed ({status} {err_code}): {exc}") from exc
            except (BotoCoreError, OSError, TimeoutError) as exc:
                last_exc = exc
                if attempt + 1 < self.max_attempts:
                    time.sleep(min(0.2 * (2**attempt), 4.0))
                    continue
                raise RuntimeError(f"S3 GET {key} streaming error: {exc}") from exc
            finally:
                if body is not None:
                    try:
                        body.close()
                    except Exception:
                        pass
        raise RuntimeError(f"safehashget exhausted retries for {key}: {last_exc}")

    def get_object_to_file(
        self,
        key: str,
        dest: Path,
        *,
        version_id: str | None = None,
        expected_bytes: int | None = None,
        expected_sha256_hex: str | None = None,
    ) -> dict[str, Any]:
        """Download an exact VersionId object atomically and verify size + SHA-256."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.tmp-{uuid.uuid4().hex}")
        last_exc: Exception | None = None
        try:
            for attempt in range(max(1, self.max_attempts)):
                check_deadline(self.deadline_mono, f"get_object:{key}")
                hasher = hashlib.sha256()
                total = 0
                body = None
                try:
                    kwargs: dict[str, Any] = {"Bucket": self.bucket, "Key": key, "ChecksumMode": "ENABLED"}
                    if version_id is not None:
                        kwargs["VersionId"] = version_id
                    resp = self._client.get_object(**kwargs)
                    got_vid = str(resp.get("VersionId") or "").strip()
                    if not got_vid:
                        raise ValueError(f"S3 get-object response for {key} missing VersionId")
                    if version_id is not None and got_vid != version_id:
                        raise ValueError(
                            f"S3 VersionId mismatch for {key}: got {got_vid!r}, expected {version_id!r}"
                        )
                    content_len = resp.get("ContentLength")
                    if expected_bytes is not None and content_len is not None and int(content_len) != expected_bytes:
                        raise ValueError(
                            f"S3 ContentLength mismatch for {key}: got {content_len!r}, expected {expected_bytes}"
                        )
                    if expected_sha256_hex is not None and resp.get("ChecksumSHA256"):
                        got_chk = str(resp["ChecksumSHA256"])
                        chk_type = str(resp.get("ChecksumType") or "")
                        expected_b64 = base64.b64encode(bytes.fromhex(expected_sha256_hex)).decode("ascii")
                        if chk_type != "COMPOSITE" and "-" not in got_chk and got_chk != expected_b64:
                            raise ValueError(
                                f"S3 ChecksumSHA256 mismatch for {key}: got {got_chk!r}, expected {expected_b64!r}"
                            )

                    body = resp["Body"]
                    with tmp.open("wb") as fh:
                        for chunk in body.iter_chunks(chunk_size=CHUNK_BYTES):
                            check_deadline(self.deadline_mono, f"get_object:{key}")
                            if not chunk:
                                continue
                            self._limiter.acquire(len(chunk))
                            fh.write(chunk)
                            hasher.update(chunk)
                            total += len(chunk)
                    if content_len is not None and int(content_len) != total:
                        raise ValueError(f"Truncated S3 GET for {key}: {total} != {content_len}")
                    got_hex = hasher.hexdigest()
                    if expected_bytes is not None and total != expected_bytes:
                        raise ValueError(f"Downloaded byte size mismatch for {key}: {total} != {expected_bytes}")
                    if expected_sha256_hex is not None and got_hex != expected_sha256_hex:
                        raise ValueError(
                            f"Downloaded SHA-256 mismatch for {key}: {got_hex} != {expected_sha256_hex}"
                        )
                    os.replace(tmp, dest)
                    return {
                        "VersionId": got_vid,
                        "ETag": str(resp.get("ETag") or "").strip().strip('"'),
                        "ContentLength": total,
                        "ChecksumSHA256": resp.get("ChecksumSHA256"),
                        "sha256": got_hex,
                    }
                except ClientError as exc:
                    status = _client_http_status(exc)
                    err_code = _client_error_code(exc)
                    if status in RETRYABLE_HTTP_STATUS and attempt + 1 < self.max_attempts:
                        last_exc = exc
                        time.sleep(min(0.2 * (2**attempt), 4.0))
                        continue
                    raise RuntimeError(
                        f"S3 get-object failed for {key} (version_id={version_id!r}, {status} {err_code}): {exc}"
                    ) from exc
                except (BotoCoreError, OSError, TimeoutError) as exc:
                    last_exc = exc
                    if attempt + 1 < self.max_attempts:
                        time.sleep(min(0.2 * (2**attempt), 4.0))
                        continue
                    raise RuntimeError(f"S3 GET {key} streaming error: {exc}") from exc
                finally:
                    if body is not None:
                        try:
                            body.close()
                        except Exception:
                            pass
            raise RuntimeError(f"get_object_to_file exhausted retries for {key}: {last_exc}")
        finally:
            if tmp.exists():
                tmp.unlink()


def verify_existing_object(
    s3: S3Client,
    key: str,
    expected_bytes: int,
    expected_hex: str,
    expected_b64: str,
) -> tuple[str, str] | None:
    """Verify existing S3 object by HeadObject; fallback to safehashget if COMPOSITE or missing checksum.

    Returns (version_id, etag) if present and verified, or None if 404.
    Never trusts ContentLength or COMPOSITE headers alone.
    """
    head = s3.head_object(key)
    if head is None:
        return None
    version_id = str(head.get("VersionId") or "").strip()
    etag = str(head.get("ETag") or "").strip().strip('"')
    content_len = head.get("ContentLength")

    if not version_id:
        raise RuntimeError(f"Existing object {key} missing VersionId")
    if not etag:
        raise RuntimeError(f"Existing object {key} missing ETag")
    if content_len is None or int(content_len) != expected_bytes:
        raise RuntimeError(
            f"Existing object {key} ContentLength mismatch: got {content_len!r}, expected {expected_bytes}"
        )

    checksum = head.get("ChecksumSHA256")
    checksum_type = str(head.get("ChecksumType") or "")
    if checksum and checksum_type != "COMPOSITE" and "-" not in str(checksum):
        if str(checksum) != expected_b64:
            raise RuntimeError(
                f"Existing object {key} ChecksumSHA256 mismatch: got {checksum!r}, expected {expected_b64!r}"
            )
        return version_id, etag

    got_hex, _got_b64, got_bytes, got_vid = s3.get_object_sha256_and_size(key, version_id=version_id)
    if got_vid != version_id or got_bytes != expected_bytes or got_hex != expected_hex:
        raise RuntimeError(
            f"Existing object {key} full-byte safehashget verification failed: "
            f"got size={got_bytes} sha256={got_hex} vid={got_vid}, "
            f"expected size={expected_bytes} sha256={expected_hex} vid={version_id}"
        )
    return version_id, etag


def _put_single_object(
    s3: S3Client,
    key: str,
    path: Path,
    expected_hex: str,
    expected_b64: str,
    expected_bytes: int,
    *,
    if_none_match: str | None = "*",
    if_match: str | None = None,
    stage_copy: bool = False,
) -> tuple[str, str]:
    upload_path = path
    staged_tmp: Path | None = None
    try:
        if stage_copy:
            fd, tmp_name = tempfile.mkstemp(prefix="s3stage-", suffix=".blob")
            os.close(fd)
            staged_tmp = Path(tmp_name)
            os.chmod(staged_tmp, 0o600)
            copy_hex, copy_b64, copy_size, _mtime = copy_and_hash_file(path, staged_tmp)
            if copy_hex != expected_hex or copy_b64 != expected_b64 or copy_size != expected_bytes:
                raise RuntimeError(f"Source file {path} changed before/during staging upload")
            upload_path = staged_tmp

        resp = s3.put_object_file(
            upload_path,
            key,
            expected_bytes,
            expected_hex,
            expected_b64,
            if_none_match=if_none_match,
            if_match=if_match,
        )
        if not stage_copy:
            st_after = os.lstat(path)
            if st_after.st_size != expected_bytes:
                raise RuntimeError(f"Source file {path} size changed during upload")
        return _verify_upload_response(resp, key=key, expected_b64=expected_b64)
    finally:
        if staged_tmp is not None and staged_tmp.exists():
            staged_tmp.unlink()


def _put_multipart_object(
    s3: S3Client,
    key: str,
    path: Path,
    expected_hex: str,
    expected_bytes: int,
    part_size: int,
) -> tuple[str, str, str, int]:
    """Upload large object via streaming multipart upload with IfNoneMatch: * on completion.

    Never invokes multipart abort (bucket lifecycle handles cleanup).
    Verifies full-byte SHA-256 and size via safehashget post-completion.
    """
    st_before = os.lstat(path)
    if stat.S_ISLNK(st_before.st_mode) or not stat.S_ISREG(st_before.st_mode):
        raise RuntimeError(f"Unsupported non-regular or symlinked path: {path}")
    if st_before.st_size != expected_bytes:
        raise RuntimeError(f"Source file {path} size changed before multipart upload started")

    upload_id = s3.create_multipart_upload(key, expected_hex)
    completed = False
    parts_payload: list[dict[str, Any]] = []
    part_digests: list[bytes] = []
    total_read = 0
    failure_reason = "aborted_before_completion"

    try:
        full_hasher = hashlib.sha256()
        part_num = 0
        with path.open("rb") as src:
            while True:
                check_deadline(s3.deadline_mono, f"multipart_read:{key}")
                part_bytes = src.read(part_size)
                if not part_bytes:
                    break
                part_num += 1
                full_hasher.update(part_bytes)
                total_read += len(part_bytes)
                part_raw = hashlib.sha256(part_bytes).digest()
                part_b64 = base64.b64encode(part_raw).decode("ascii")
                parts_payload.append(s3.upload_part(key, upload_id, part_num, part_bytes, part_b64))
                part_digests.append(part_raw)

        if not parts_payload:
            part_num = 1
            part_raw = hashlib.sha256(b"").digest()
            part_b64 = base64.b64encode(part_raw).decode("ascii")
            parts_payload.append(s3.upload_part(key, upload_id, part_num, b"", part_b64))
            part_digests.append(part_raw)

        st_after = os.lstat(path)
        if (
            (st_before.st_size, st_before.st_mtime_ns) != (st_after.st_size, st_after.st_mtime_ns)
            or total_read != expected_bytes
            or full_hasher.hexdigest() != expected_hex
        ):
            failure_reason = "source_mutated_during_multipart_stream"
            raise RuntimeError(
                f"Source file {path} mutated during multipart upload ({total_read} vs {expected_bytes})"
            )

        comp_b64 = composite_sha256_b64(part_digests)
        try:
            complete_resp = s3.complete_multipart_upload(
                key,
                upload_id,
                parts_payload,
                total_read,
                comp_b64,
                if_none_match="*",
            )
            completed = True
        except S3PreconditionError:
            failure_reason = "precondition_failed_or_conflict"
            s3.record_incomplete_upload(
                key=key,
                upload_id=upload_id,
                parts_uploaded=len(parts_payload),
                bytes_uploaded=total_read,
                reason=failure_reason,
            )
            completed = True
            raise
    except Exception as exc:
        if not completed and failure_reason == "aborted_before_completion":
            failure_reason = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if not completed:
            s3.record_incomplete_upload(
                key=key,
                upload_id=upload_id,
                parts_uploaded=len(parts_payload),
                bytes_uploaded=total_read,
                reason=failure_reason,
            )

    version_id, etag = _verify_upload_response(
        complete_resp,
        key=key,
        expected_b64=comp_b64,
        is_multipart=True,
        part_count=len(parts_payload),
    )
    # Full-byte verification of assembled multipart object on S3 (never trust COMPOSITE alone).
    expected_b64 = base64.b64encode(bytes.fromhex(expected_hex)).decode("ascii")
    verified = verify_existing_object(
        s3,
        key=key,
        expected_bytes=expected_bytes,
        expected_hex=expected_hex,
        expected_b64=expected_b64,
    )
    if verified is None or verified[0] != version_id:
        raise RuntimeError(f"Post-multipart verification failed for {key} (vid={version_id})")
    return version_id, etag, comp_b64, len(parts_payload)


def put_run_immutable_object(
    s3: S3Client,
    key: str,
    path: Path,
    expected_sha256_hex: str,
    expected_bytes: int,
    single_put_max_bytes: int = DEFAULT_SINGLE_PUT_MAX_BYTES,
    multipart_part_bytes: int = DEFAULT_MULTIPART_PART_BYTES,
) -> tuple[str, str]:
    """Upload a run-addressed immutable object; fail closed on collision (412/409) or mismatch."""
    actual_hex, actual_b64, actual_bytes, _mtime = sha256_file_stable(path)
    if actual_bytes != expected_bytes or actual_hex != expected_sha256_hex:
        raise RuntimeError(
            f"Staged artifact {path.name} failed pre-upload checksum/size check "
            f"(got {actual_hex}/{actual_bytes}, expected {expected_sha256_hex}/{expected_bytes})"
        )

    if actual_bytes <= single_put_max_bytes:
        return _put_single_object(
            s3=s3,
            key=key,
            path=path,
            expected_hex=actual_hex,
            expected_b64=actual_b64,
            expected_bytes=actual_bytes,
            if_none_match="*",
        )
    version_id, etag, _comp_b64, _parts = _put_multipart_object(
        s3=s3,
        key=key,
        path=path,
        expected_hex=actual_hex,
        expected_bytes=actual_bytes,
        part_size=multipart_part_bytes,
    )
    return version_id, etag


def _upload_missing_content_addressed_object(
    s3: S3Client,
    key: str,
    path: Path,
    expected_hex: str,
    expected_b64: str,
    expected_bytes: int,
    single_put_max_bytes: int = DEFAULT_SINGLE_PUT_MAX_BYTES,
    multipart_part_bytes: int = DEFAULT_MULTIPART_PART_BYTES,
) -> tuple[str, str, bool]:
    """Upload a content-addressed blob using IfNoneMatch='*' and resolve 412/409 races safely."""
    for attempt in range(3):
        try:
            if expected_bytes <= single_put_max_bytes:
                vid, etag = _put_single_object(
                    s3=s3,
                    key=key,
                    path=path,
                    expected_hex=expected_hex,
                    expected_b64=expected_b64,
                    expected_bytes=expected_bytes,
                    if_none_match="*",
                    stage_copy=True,
                )
            else:
                vid, etag, _comp_b64, _part_count = _put_multipart_object(
                    s3=s3,
                    key=key,
                    path=path,
                    expected_hex=expected_hex,
                    expected_bytes=expected_bytes,
                    part_size=multipart_part_bytes,
                )
            return vid, etag, True
        except S3PreconditionError as exc:
            if exc.code == "412":
                raced = verify_existing_object(
                    s3,
                    key=key,
                    expected_bytes=expected_bytes,
                    expected_hex=expected_hex,
                    expected_b64=expected_b64,
                )
                if raced is None:
                    raise RuntimeError(f"412 on {key} but subsequent head-object returned 404") from exc
                return raced[0], raced[1], False
            if exc.code == "409" and attempt < 2:
                time.sleep(0.25 * (attempt + 1))
                raced = verify_existing_object(
                    s3,
                    key=key,
                    expected_bytes=expected_bytes,
                    expected_hex=expected_hex,
                    expected_b64=expected_b64,
                )
                if raced is not None:
                    return raced[0], raced[1], False
                continue
            raise

    raise RuntimeError(f"Exhausted retries uploading content-addressed object {key}")


def ensure_content_addressed_object(
    s3: S3Client,
    key: str,
    path: Path,
    expected_hex: str,
    expected_b64: str,
    expected_bytes: int,
    single_put_max_bytes: int = DEFAULT_SINGLE_PUT_MAX_BYTES,
    multipart_part_bytes: int = DEFAULT_MULTIPART_PART_BYTES,
) -> tuple[str, str, bool]:
    """Ensure content-addressed blob exists on S3 with verified size/SHA-256."""
    existing = verify_existing_object(
        s3,
        key=key,
        expected_bytes=expected_bytes,
        expected_hex=expected_hex,
        expected_b64=expected_b64,
    )
    if existing is not None:
        return existing[0], existing[1], False
    return _upload_missing_content_addressed_object(
        s3=s3,
        key=key,
        path=path,
        expected_hex=expected_hex,
        expected_b64=expected_b64,
        expected_bytes=expected_bytes,
        single_put_max_bytes=single_put_max_bytes,
        multipart_part_bytes=multipart_part_bytes,
    )


def update_latest_complete_pointer(s3: S3Client, key: str, path: Path) -> tuple[str, str]:
    """Update mutable convenience pointer status/latest-complete.json with optimistic concurrency."""
    hex_digest, b64_sha256, size = sha256_b64_and_hex(path)
    head = s3.head_object(key)
    if head is None:
        return _put_single_object(
            s3=s3,
            key=key,
            path=path,
            expected_hex=hex_digest,
            expected_b64=b64_sha256,
            expected_bytes=size,
            if_none_match="*",
        )
    etag = str(head.get("ETag") or "").strip().strip('"')
    if not etag:
        raise RuntimeError(f"Existing pointer {key} missing ETag for IfMatch update")
    return _put_single_object(
        s3=s3,
        key=key,
        path=path,
        expected_hex=hex_digest,
        expected_b64=b64_sha256,
        expected_bytes=size,
        if_none_match=None,
        if_match=etag,
    )


def _is_excluded(rel_path: str, filename: str, excludes: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel_path, pat) or fnmatch.fnmatch(filename, pat) for pat in excludes)


def _upload_pvc_non_db_files(
    s3: S3Client,
    prefix: str,
    pvc_name: str,
    pvc_dir: Path,
    excludes: list[str],
    staging_dir: Path,
    set_key_prefix: str,
    run_id: str,
    single_put_max_bytes: int,
    multipart_part_bytes: int,
    head_concurrency: int,
    upload_concurrency: int,
    run_blob_cache: dict[str, tuple[str, str, int, str]],
) -> dict[str, object]:
    entries: list[dict[str, object]] = []
    total_bytes = 0
    uploaded_new = 0
    dedup_reused = 0

    all_files: list[tuple[str, Path]] = []
    for dirpath, _dirnames, filenames in os.walk(pvc_dir, followlinks=False):
        check_deadline(s3.deadline_mono, f"walk:{pvc_name}")
        rel_dir = Path(dirpath).relative_to(pvc_dir)
        for fname in filenames:
            full = Path(dirpath) / fname
            if full.is_symlink() or not full.is_file():
                continue
            rel_path = (rel_dir / fname).as_posix() if str(rel_dir) != "." else fname
            if _is_excluded(rel_path, fname, excludes):
                continue
            all_files.append((rel_path, full))

    all_files.sort(key=lambda item: item[0])

    scanned: list[tuple[str, Path, str, str, int, str]] = []
    unique_order: list[str] = []
    first_by_blob: dict[str, tuple[Path, str, str, int]] = {}
    for rel_path, full in all_files:
        check_deadline(s3.deadline_mono, f"hash:{pvc_name}")
        hex_digest, b64_digest, size = sha256_b64_and_hex(full)
        blob_key = join_key(prefix, "content", "sha256", hex_digest)
        scanned.append((rel_path, full, hex_digest, b64_digest, size, blob_key))
        if blob_key not in first_by_blob:
            first_by_blob[blob_key] = (full, hex_digest, b64_digest, size)
            unique_order.append(blob_key)

    blob_results: dict[str, tuple[str, str, bool]] = {}
    to_head: list[str] = []
    for bkey in unique_order:
        cached = run_blob_cache.get(bkey)
        if cached is not None:
            c_vid, c_etag, c_size, c_hex = cached
            _, hex_d, _, size_d = first_by_blob[bkey]
            if c_size == size_d and c_hex == hex_d:
                blob_results[bkey] = (c_vid, c_etag, False)
                continue
        to_head.append(bkey)

    missing_blobs: list[str] = []
    batch_size = 1024
    if to_head:
        with ThreadPoolExecutor(max_workers=max(1, head_concurrency)) as pool:
            for start in range(0, len(to_head), batch_size):
                batch = to_head[start : start + batch_size]
                futs = {
                    pool.submit(
                        verify_existing_object,
                        s3,
                        bkey,
                        first_by_blob[bkey][3],
                        first_by_blob[bkey][1],
                        first_by_blob[bkey][2],
                    ): bkey
                    for bkey in batch
                }
                for fut in as_completed(futs):
                    bkey = futs[fut]
                    verified = fut.result()
                    if verified is not None:
                        vid, etag = verified
                        blob_results[bkey] = (vid, etag, False)
                        _, hex_d, _, size_d = first_by_blob[bkey]
                        run_blob_cache[bkey] = (vid, etag, size_d, hex_d)
                    else:
                        missing_blobs.append(bkey)

    if missing_blobs:
        missing_set = set(missing_blobs)
        ordered_missing = [b for b in unique_order if b in missing_set]
        with ThreadPoolExecutor(max_workers=max(1, upload_concurrency)) as pool:
            for start in range(0, len(ordered_missing), batch_size):
                batch = ordered_missing[start : start + batch_size]
                futs = {}
                for bkey in batch:
                    fpath, hex_d, b64_d, size_d = first_by_blob[bkey]
                    futs[
                        pool.submit(
                            _upload_missing_content_addressed_object,
                            s3,
                            bkey,
                            fpath,
                            hex_d,
                            b64_d,
                            size_d,
                            single_put_max_bytes,
                            multipart_part_bytes,
                        )
                    ] = bkey
                for fut in as_completed(futs):
                    bkey = futs[fut]
                    vid, etag, is_new = fut.result()
                    blob_results[bkey] = (vid, etag, is_new)
                    _, hex_d, _, size_d = first_by_blob[bkey]
                    run_blob_cache[bkey] = (vid, etag, size_d, hex_d)

    counted_new_keys: set[str] = set()
    for rel_path, _full, hex_digest, _b64_digest, size, blob_key in scanned:
        vid, etag, is_new = blob_results[blob_key]
        if is_new and blob_key not in counted_new_keys:
            counted_new_keys.add(blob_key)
            uploaded_new += 1
        else:
            dedup_reused += 1
        total_bytes += size
        entries.append(
            {
                "relpath": rel_path,
                "sha256": hex_digest,
                "bytes": size,
                "s3_key": blob_key,
                "s3_version_id": vid,
                "etag": etag,
            }
        )

    index_dir = staging_dir / "files-index"
    index_dir.mkdir(parents=True, exist_ok=True)
    index_path = index_dir / f"{pvc_name}.json"
    index_doc = {
        "schema_version": 1,
        "run_id": run_id,
        "pvc": pvc_name,
        "file_count": len(entries),
        "total_bytes": total_bytes,
        "files": entries,
    }
    index_path.write_text(json.dumps(index_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    idx_hex, _idx_b64, idx_bytes = sha256_b64_and_hex(index_path)
    idx_rel = f"files-index/{pvc_name}.json"
    idx_key = join_key(set_key_prefix, idx_rel)
    idx_vid, idx_etag = put_run_immutable_object(
        s3=s3,
        key=idx_key,
        path=index_path,
        expected_sha256_hex=idx_hex,
        expected_bytes=idx_bytes,
        single_put_max_bytes=single_put_max_bytes,
        multipart_part_bytes=multipart_part_bytes,
    )
    return {
        "staged_relpath": idx_rel,
        "s3_key": idx_key,
        "s3_version_id": idx_vid,
        "etag": idx_etag,
        "sha256": idx_hex,
        "bytes": idx_bytes,
        "file_count": len(entries),
        "total_bytes": total_bytes,
        "uploaded_new_blobs": uploaded_new,
        "reused_blobs": dedup_reused,
    }


def _upload_snapshot_artifact(
    s3: S3Client,
    set_key_prefix: str,
    staging_dir: Path,
    artifact: dict[str, object],
    single_put_max_bytes: int,
    multipart_part_bytes: int,
) -> None:
    relpath = str(artifact["staged_relpath"])
    local_path = (staging_dir / relpath).resolve()
    staging_resolved = staging_dir.resolve()
    if staging_resolved not in local_path.parents or local_path.is_symlink() or not local_path.is_file():
        raise RuntimeError(f"Unsafe or missing staged snapshot path: {relpath!r}")

    key = join_key(set_key_prefix, relpath)
    vid, etag = put_run_immutable_object(
        s3=s3,
        key=key,
        path=local_path,
        expected_sha256_hex=str(artifact["sha256"]),
        expected_bytes=int(artifact["bytes"]),
        single_put_max_bytes=single_put_max_bytes,
        multipart_part_bytes=multipart_part_bytes,
    )
    artifact["s3_key"] = key
    artifact["s3_version_id"] = vid
    artifact["etag"] = etag


def run_upload(
    pvcs_root: Path,
    staging_dir: Path,
    s3_bucket_uri: str,
    run_date: str,
    run_id: str,
    stage_errors: int,
    single_put_max_bytes: int = DEFAULT_SINGLE_PUT_MAX_BYTES,
    multipart_part_bytes: int = DEFAULT_MULTIPART_PART_BYTES,
    head_concurrency: int = DEFAULT_HEAD_CONCURRENCY,
    upload_concurrency: int = DEFAULT_UPLOAD_CONCURRENCY,
    max_bandwidth: str = DEFAULT_MAX_BANDWIDTH,
    deadline_seconds: int = DEFAULT_DEADLINE_SECONDS,
    endpoint_url: str | None = None,
    region: str | None = None,
) -> int:
    manifest_path = staging_dir / "manifest.json"
    sync_pvcs_path = staging_dir / "sync-pvcs.txt"
    if not manifest_path.is_file() or not sync_pvcs_path.is_file():
        print(f"ERROR: Missing staged manifest.json or sync-pvcs.txt in {staging_dir}", file=sys.stderr)
        return 2

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("run_id") != run_id:
        raise RuntimeError(f"Manifest run_id {manifest.get('run_id')!r} != RUN_ID {run_id!r}")

    bucket, prefix = parse_s3_uri(s3_bucket_uri)
    set_key_prefix = join_key(prefix, "sets", run_date, run_id)
    run_status_key = join_key(prefix, "status", "runs", f"{run_id}.json")
    latest_complete_key = join_key(prefix, "status", "latest-complete.json")

    sync_pvcs = set(line.strip() for line in sync_pvcs_path.read_text(encoding="utf-8").splitlines() if line.strip())
    eff_region = region or os.environ.get("AWS_DEFAULT_REGION") or os.environ.get("AWS_REGION") or "eu-north-1"
    deadline_mono = (time.monotonic() + int(deadline_seconds)) if deadline_seconds and deadline_seconds > 0 else None
    max_pool = max(16, int(head_concurrency) + int(upload_concurrency) + 4)

    s3 = S3Client(
        bucket=bucket,
        region=eff_region,
        endpoint_url=endpoint_url,
        max_bandwidth=max_bandwidth,
        max_pool_connections=max_pool,
        deadline_mono=deadline_mono,
    )

    try:
        upload_errors = 0
        upload_ok = 0
        failed_items: list[str] = []
        run_blob_cache: dict[str, tuple[str, str, int, str]] = {}

        # Phase 1: Upload verified DB/app snapshots first so critical state is
        # protected before walking large non-DB PVC trees.
        for pvc_name, rec in sorted(manifest.get("pvcs", {}).items()):
            if rec.get("status") != "ok" or "snapshot" not in rec:
                continue
            snap = rec["snapshot"]
            print(f"--- Uploading verified snapshot for {pvc_name} with IfNoneMatch=* ---")
            try:
                _upload_snapshot_artifact(
                    s3=s3,
                    set_key_prefix=set_key_prefix,
                    staging_dir=staging_dir,
                    artifact=snap,
                    single_put_max_bytes=single_put_max_bytes,
                    multipart_part_bytes=multipart_part_bytes,
                )
                for comp in snap.get("companions", []):
                    _upload_snapshot_artifact(
                        s3=s3,
                        set_key_prefix=set_key_prefix,
                        staging_dir=staging_dir,
                        artifact=comp,
                        single_put_max_bytes=single_put_max_bytes,
                        multipart_part_bytes=multipart_part_bytes,
                    )
                upload_ok += 1
            except Exception as exc:
                print(f"ERROR: Failed snapshot upload for {pvc_name}: {exc}", file=sys.stderr)
                upload_errors += 1
                failed_items.append(f"snapshot:{pvc_name}")

        # Phase 2: Upload immutable content-addressed non-DB files, deferring
        # large media/metadata trees (e.g., jellyfin-config) until smaller PVCs complete.
        pvc_dirs = sorted(
            (p for p in pvcs_root.iterdir() if p.is_dir() and not p.is_symlink()),
            key=lambda p: (p.name == "jellyfin-config", p.name),
        )
        for pvc_dir in pvc_dirs:
            name = pvc_dir.name
            if name not in sync_pvcs:
                print(f"SKIP: non-DB upload disabled for {name} (staging SQLite safety guard)")
                continue
            excludes_file = staging_dir / "excludes" / f"{name}.txt"
            excludes = (
                [ln for ln in excludes_file.read_text(encoding="utf-8").splitlines() if ln]
                if excludes_file.is_file()
                else []
            )
            print(f"--- Uploading immutable content-addressed non-DB files for {name} ---")
            try:
                idx_meta = _upload_pvc_non_db_files(
                    s3=s3,
                    prefix=prefix,
                    pvc_name=name,
                    pvc_dir=pvc_dir,
                    excludes=excludes,
                    staging_dir=staging_dir,
                    set_key_prefix=set_key_prefix,
                    run_id=run_id,
                    single_put_max_bytes=single_put_max_bytes,
                    multipart_part_bytes=multipart_part_bytes,
                    head_concurrency=head_concurrency,
                    upload_concurrency=upload_concurrency,
                    run_blob_cache=run_blob_cache,
                )
                manifest.setdefault("pvcs", {}).setdefault(name, {})["files_index"] = idx_meta
                upload_ok += 1
            except Exception as exc:
                print(f"ERROR: Failed non-DB upload for {name}: {exc}", file=sys.stderr)
                upload_errors += 1
                failed_items.append(name)

        def _compute_statuses(u_err: int) -> tuple[str, bool, str]:
            tot = stage_errors + u_err
            if tot == 0 and upload_ok > 0:
                return "succeeded", True, "succeeded"
            if upload_ok > 0:
                return "partial", False, ("partial" if u_err > 0 else "succeeded")
            return "failed", False, "failed"

        final_status, final_complete, upload_status = _compute_statuses(upload_errors)
        manifest["complete"] = final_complete
        manifest["status"] = final_status
        manifest["upload_status"] = upload_status
        manifest["upload_errors"] = upload_errors
        manifest["upload_failed_pvcs"] = failed_items
        manifest["incomplete_multipart_uploads"] = list(s3.incomplete_uploads)

        # Allow finalizing manifest/status even if upload phase hit deadline shortly before.
        s3.deadline_mono = None

        manifest_key = join_key(set_key_prefix, "manifest.json")
        manifest_text = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        tmp_manifest = staging_dir / ".manifest.final.json.tmp"
        tmp_manifest.write_text(manifest_text, encoding="utf-8")
        tmp_manifest.replace(manifest_path)

        manifest_vid: str | None = None
        manifest_etag: str | None = None
        try:
            m_hex, _m_b64, m_bytes = sha256_b64_and_hex(manifest_path)
            manifest_vid, manifest_etag = put_run_immutable_object(
                s3=s3,
                key=manifest_key,
                path=manifest_path,
                expected_sha256_hex=m_hex,
                expected_bytes=m_bytes,
                single_put_max_bytes=single_put_max_bytes,
                multipart_part_bytes=multipart_part_bytes,
            )
        except Exception as exc:
            print(f"ERROR: Failed to upload manifest.json: {exc}", file=sys.stderr)
            upload_errors += 1
            failed_items.append("manifest.json")
            final_status, final_complete, upload_status = _compute_statuses(upload_errors)
            manifest["complete"] = final_complete
            manifest["status"] = final_status
            manifest["upload_status"] = upload_status
            manifest["upload_errors"] = upload_errors
            manifest["upload_failed_pvcs"] = failed_items
            manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        run_status_doc = dict(manifest)
        if manifest_vid is not None:
            run_status_doc["manifest_s3_key"] = manifest_key
            run_status_doc["manifest_s3_version_id"] = manifest_vid
            run_status_doc["manifest_etag"] = manifest_etag
        run_status_path = staging_dir / "run-status.json"
        run_status_path.write_text(json.dumps(run_status_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        try:
            r_hex, _r_b64, r_bytes = sha256_b64_and_hex(run_status_path)
            put_run_immutable_object(
                s3=s3,
                key=run_status_key,
                path=run_status_path,
                expected_sha256_hex=r_hex,
                expected_bytes=r_bytes,
                single_put_max_bytes=single_put_max_bytes,
                multipart_part_bytes=multipart_part_bytes,
            )
        except Exception as exc:
            print(f"ERROR: Failed to upload run status marker: {exc}", file=sys.stderr)
            upload_errors += 1

        total_errors = stage_errors + upload_errors
        if total_errors == 0 and final_status == "succeeded":
            try:
                update_latest_complete_pointer(s3=s3, key=latest_complete_key, path=run_status_path)
            except Exception as exc:
                print(f"ERROR: Failed to update latest-complete.json: {exc}", file=sys.stderr)
                upload_errors += 1
        else:
            print(
                f"WARN: Leaving latest-complete.json untouched "
                f"(status={final_status} stage_errors={stage_errors} upload_errors={upload_errors})"
            )

        total_errors = stage_errors + upload_errors
        print(
            f"=== Backup upload finished - status={final_status} "
            f"stage_errors={stage_errors} upload_errors={upload_errors} ==="
        )
        return 0 if total_errors == 0 else 1
    finally:
        s3.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Upload HomeOps backups conditionally with VersionId capture.")
    parser.add_argument("--pvcs-root", type=Path, required=True)
    parser.add_argument("--staging-dir", type=Path, required=True)
    parser.add_argument("--s3-bucket", required=True)
    parser.add_argument("--run-date", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--stage-errors", type=int, default=0)
    parser.add_argument(
        "--single-put-max-bytes",
        type=int,
        default=int(os.environ.get("S3_SINGLE_PUT_MAX_BYTES", DEFAULT_SINGLE_PUT_MAX_BYTES)),
    )
    parser.add_argument(
        "--multipart-part-bytes",
        type=int,
        default=int(os.environ.get("S3_MULTIPART_PART_BYTES", DEFAULT_MULTIPART_PART_BYTES)),
    )
    parser.add_argument(
        "--head-concurrency",
        type=int,
        default=int(os.environ.get("S3_HEAD_CONCURRENCY", DEFAULT_HEAD_CONCURRENCY)),
    )
    parser.add_argument(
        "--upload-concurrency",
        type=int,
        default=int(os.environ.get("S3_UPLOAD_CONCURRENCY", DEFAULT_UPLOAD_CONCURRENCY)),
    )
    parser.add_argument(
        "--max-bandwidth",
        default=os.environ.get("S3_MAX_BANDWIDTH", DEFAULT_MAX_BANDWIDTH),
    )
    parser.add_argument(
        "--deadline-seconds",
        type=int,
        default=int(os.environ.get("S3_DEADLINE_SECONDS", DEFAULT_DEADLINE_SECONDS)),
    )
    parser.add_argument("--endpoint-url", default=os.environ.get("AWS_ENDPOINT_URL_S3", ""))
    parser.add_argument("--region", default="")
    args = parser.parse_args(argv)
    return run_upload(
        pvcs_root=args.pvcs_root,
        staging_dir=args.staging_dir,
        s3_bucket_uri=args.s3_bucket,
        run_date=args.run_date,
        run_id=args.run_id,
        stage_errors=args.stage_errors,
        single_put_max_bytes=args.single_put_max_bytes,
        multipart_part_bytes=args.multipart_part_bytes,
        head_concurrency=args.head_concurrency,
        upload_concurrency=args.upload_concurrency,
        max_bandwidth=args.max_bandwidth,
        deadline_seconds=args.deadline_seconds,
        endpoint_url=args.endpoint_url or None,
        region=args.region or None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
