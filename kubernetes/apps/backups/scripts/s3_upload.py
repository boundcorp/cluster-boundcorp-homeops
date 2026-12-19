#!/usr/bin/env python3
"""Immutable S3 uploader using conditional aws s3api puts and exact VersionIds.

Replaces mutable `aws s3 sync`/`aws s3 cp` uploads with:
- Content-addressed non-DB file blobs (`content/sha256/<hex>`) uploaded once with
  `--if-none-match "*"` and full SHA-256 verification, avoiding 30-day
  NoncurrentVersionExpiration data loss while deduplicating unchanged files.
- Run-addressed per-PVC file indexes (`sets/<date>/<run_id>/files-index/<pvc>.json`),
  verified snapshots (`sets/<date>/<run_id>/snapshots/<pvc>/...`), finalized
  `manifest.json`, and `status/runs/<run_id>.json` uploaded with strict
  `--if-none-match "*"` (fail closed on any collision/overwrite race).
- Optimistic concurrency (`--if-none-match "*"` or `--if-match <etag>`) on the
  mutable convenience pointer `status/latest-complete.json`, updated only when
  zero staging and zero upload errors occurred.
"""
from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

DEFAULT_SINGLE_PUT_MAX_BYTES = 256 * 1024 * 1024  # 256 MiB (S3 single PUT max is 5 GiB)
DEFAULT_MULTIPART_PART_BYTES = 64 * 1024 * 1024  # 64 MiB


class S3PreconditionError(RuntimeError):
    """Raised when S3 returns 412 PreconditionFailed or 409 ConditionalRequestConflict."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


class S3NotFoundError(RuntimeError):
    """Raised when S3 head-object reports the key does not exist."""


def parse_s3_uri(s3_uri: str) -> tuple[str, str]:
    """Split s3://bucket/prefix into (bucket, stripped_prefix)."""
    if not s3_uri.startswith("s3://"):
        raise ValueError(f"Invalid S3 URI: {s3_uri!r}")
    rest = s3_uri[len("s3://") :].strip("/")
    if not rest or "/" not in rest:
        if not rest:
            raise ValueError(f"Missing bucket in S3 URI: {s3_uri!r}")
        return rest, ""
    bucket, prefix = rest.split("/", 1)
    return bucket, prefix.strip("/")


def join_key(prefix: str, *parts: str) -> str:
    cleaned = [p.strip("/") for p in (prefix, *parts) if p and p.strip("/")]
    return "/".join(cleaned)


def sha256_b64_and_hex(path: Path) -> tuple[str, str, int]:
    """Return (hex_sha256, base64_sha256, byte_size) for a regular file."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    raw = digest.digest()
    return raw.hex(), base64.b64encode(raw).decode("ascii"), size


def composite_sha256_b64(part_raw_digests: list[bytes]) -> str:
    """Compute S3 COMPOSITE SHA-256 base64 digest from raw binary part digests."""
    outer = hashlib.sha256()
    for d in part_raw_digests:
        outer.update(d)
    return base64.b64encode(outer.digest()).decode("ascii")


def _run_aws_json(args: list[str]) -> dict[str, object]:
    cmd = ["aws", *args, "--output", "json"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        if "412" in err or "PreconditionFailed" in err:
            raise S3PreconditionError(err, code="412")
        if "409" in err or "ConditionalRequestConflict" in err:
            raise S3PreconditionError(err, code="409")
        if "404" in err or "Not Found" in err or "NotFound" in err or "NoSuchKey" in err:
            raise S3NotFoundError(err)
        raise RuntimeError(f"aws {' '.join(args[:2])} failed (rc={proc.returncode}): {err}")
    out = proc.stdout.strip()
    if not out:
        return {}
    return json.loads(out)


def head_object(bucket: str, key: str) -> dict[str, object] | None:
    """Return head-object metadata (with ChecksumSHA256) or None if 404."""
    try:
        return _run_aws_json(
            ["s3api", "head-object", "--bucket", bucket, "--key", key, "--checksum-mode", "ENABLED"]
        )
    except S3NotFoundError:
        return None


def _verify_upload_response(
    resp: dict[str, object],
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


def _verify_existing_object(
    head: dict[str, object],
    key: str,
    expected_bytes: int,
    expected_b64: str,
    expected_composite_b64: str | None = None,
    expected_part_count: int = 1,
) -> tuple[str, str]:
    version_id = str(head.get("VersionId") or "").strip()
    etag = str(head.get("ETag") or "").strip().strip('"')
    content_len = head.get("ContentLength")
    checksum = head.get("ChecksumSHA256")

    if not version_id:
        raise RuntimeError(f"Existing object {key} missing VersionId")
    if content_len is None or int(content_len) != expected_bytes:
        raise RuntimeError(
            f"Existing object {key} ContentLength mismatch: got {content_len!r}, expected {expected_bytes}"
        )
    allowed_checksums = {expected_b64}
    if expected_composite_b64:
        allowed_checksums.add(expected_composite_b64)
        allowed_checksums.add(f"{expected_composite_b64}-{expected_part_count}")
    if not checksum or str(checksum) not in allowed_checksums:
        raise RuntimeError(
            f"Existing object {key} ChecksumSHA256 missing or mismatched: got {checksum!r}"
        )
    return version_id, etag


def _compute_multipart_composite(path: Path, part_size: int) -> tuple[str, int, int]:
    """Return (composite_b64, part_count, total_bytes) without buffering full file."""
    part_digests: list[bytes] = []
    total_bytes = 0
    with path.open("rb") as fh:
        while True:
            remaining = part_size
            part_hash = hashlib.sha256()
            part_bytes = 0
            while remaining > 0:
                chunk = fh.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                part_hash.update(chunk)
                part_bytes += len(chunk)
                remaining -= len(chunk)
            if part_bytes == 0:
                break
            part_digests.append(part_hash.digest())
            total_bytes += part_bytes
    if not part_digests:
        part_digests.append(hashlib.sha256(b"").digest())
    return composite_sha256_b64(part_digests), len(part_digests), total_bytes


def _put_single_object(
    bucket: str,
    key: str,
    path: Path,
    b64_sha256: str,
    expected_bytes: int,
    if_none_match: str | None = "*",
    if_match: str | None = None,
) -> tuple[str, str]:
    args = [
        "s3api",
        "put-object",
        "--bucket",
        bucket,
        "--key",
        key,
        "--body",
        str(path),
        "--checksum-algorithm",
        "SHA256",
        "--checksum-sha256",
        b64_sha256,
    ]
    if if_none_match is not None:
        args.extend(["--if-none-match", if_none_match])
    if if_match is not None:
        args.extend(["--if-match", if_match])

    resp = _run_aws_json(args)
    if path.stat().st_size != expected_bytes:
        raise RuntimeError(f"Source file {path} size changed during upload")
    return _verify_upload_response(resp, key=key, expected_b64=b64_sha256)


def _put_multipart_object(
    bucket: str,
    key: str,
    path: Path,
    expected_bytes: int,
    part_size: int,
) -> tuple[str, str, str, int]:
    """Upload large object via multipart upload with IfNoneMatch: * on completion.

    Never invokes multipart abort (bucket lifecycle handles cleanup).
    Returns (version_id, etag, composite_b64, part_count).
    """
    create_resp = _run_aws_json(
        [
            "s3api",
            "create-multipart-upload",
            "--bucket",
            bucket,
            "--key",
            key,
            "--checksum-algorithm",
            "SHA256",
            "--checksum-type",
            "COMPOSITE",
        ]
    )
    upload_id = str(create_resp.get("UploadId") or "").strip()
    if not upload_id:
        raise RuntimeError(f"create-multipart-upload for {key} returned no UploadId")

    parts_payload: list[dict[str, object]] = []
    part_digests: list[bytes] = []
    total_read = 0

    with tempfile.TemporaryDirectory(prefix="s3part-") as tmp_raw:
        os.chmod(tmp_raw, 0o700)
        part_file = Path(tmp_raw) / "part.bin"
        with path.open("rb") as src:
            part_num = 1
            while True:
                part_hash = hashlib.sha256()
                part_len = 0
                with part_file.open("wb") as dst:
                    while part_len < part_size:
                        chunk = src.read(min(1024 * 1024, part_size - part_len))
                        if not chunk:
                            break
                        dst.write(chunk)
                        part_hash.update(chunk)
                        part_len += len(chunk)
                if part_len == 0:
                    break
                part_raw = part_hash.digest()
                part_b64 = base64.b64encode(part_raw).decode("ascii")
                part_resp = _run_aws_json(
                    [
                        "s3api",
                        "upload-part",
                        "--bucket",
                        bucket,
                        "--key",
                        key,
                        "--upload-id",
                        upload_id,
                        "--part-number",
                        str(part_num),
                        "--body",
                        str(part_file),
                        "--checksum-algorithm",
                        "SHA256",
                        "--checksum-sha256",
                        part_b64,
                    ]
                )
                part_etag = str(part_resp.get("ETag") or "").strip()
                if not part_etag:
                    raise RuntimeError(f"upload-part {part_num} for {key} missing ETag")
                parts_payload.append(
                    {
                        "PartNumber": part_num,
                        "ETag": part_etag,
                        "ChecksumSHA256": part_b64,
                    }
                )
                part_digests.append(part_raw)
                total_read += part_len
                part_num += 1

    if total_read != expected_bytes:
        raise RuntimeError(f"Source file {path} size changed during multipart upload ({total_read} != {expected_bytes})")

    comp_b64 = composite_sha256_b64(part_digests)
    complete_resp = _run_aws_json(
        [
            "s3api",
            "complete-multipart-upload",
            "--bucket",
            bucket,
            "--key",
            key,
            "--upload-id",
            upload_id,
            "--multipart-upload",
            json.dumps({"Parts": parts_payload}),
            "--checksum-type",
            "COMPOSITE",
            "--checksum-sha256",
            comp_b64,
            "--mpu-object-size",
            str(expected_bytes),
            "--if-none-match",
            "*",
        ]
    )
    version_id, etag = _verify_upload_response(
        complete_resp,
        key=key,
        expected_b64=comp_b64,
        is_multipart=True,
        part_count=len(parts_payload),
    )
    return version_id, etag, comp_b64, len(parts_payload)


def put_run_immutable_object(
    bucket: str,
    key: str,
    path: Path,
    expected_sha256_hex: str,
    expected_bytes: int,
    single_put_max_bytes: int = DEFAULT_SINGLE_PUT_MAX_BYTES,
    multipart_part_bytes: int = DEFAULT_MULTIPART_PART_BYTES,
) -> tuple[str, str]:
    """Upload a run-addressed immutable object; fail closed on collision (412/409) or mismatch."""
    actual_hex, actual_b64, actual_bytes = sha256_b64_and_hex(path)
    if actual_bytes != expected_bytes or actual_hex != expected_sha256_hex:
        raise RuntimeError(
            f"Staged artifact {path.name} failed pre-upload checksum/size check "
            f"(got {actual_hex}/{actual_bytes}, expected {expected_sha256_hex}/{expected_bytes})"
        )

    if actual_bytes <= single_put_max_bytes:
        return _put_single_object(
            bucket=bucket,
            key=key,
            path=path,
            b64_sha256=actual_b64,
            expected_bytes=actual_bytes,
            if_none_match="*",
        )
    version_id, etag, _comp_b64, _parts = _put_multipart_object(
        bucket=bucket,
        key=key,
        path=path,
        expected_bytes=actual_bytes,
        part_size=multipart_part_bytes,
    )
    return version_id, etag


def ensure_content_addressed_object(
    bucket: str,
    key: str,
    path: Path,
    expected_hex: str,
    expected_b64: str,
    expected_bytes: int,
    single_put_max_bytes: int = DEFAULT_SINGLE_PUT_MAX_BYTES,
    multipart_part_bytes: int = DEFAULT_MULTIPART_PART_BYTES,
) -> tuple[str, str, bool]:
    """Ensure content-addressed blob exists on S3 with verified size/SHA-256.

    Returns (version_id, etag, uploaded_new). Fails closed on checksum/size mismatch.
    """
    comp_b64: str | None = None
    part_count = 1
    if expected_bytes > single_put_max_bytes:
        comp_b64, part_count, _ = _compute_multipart_composite(path, multipart_part_bytes)

    existing = head_object(bucket, key)
    if existing is not None:
        vid, etag = _verify_existing_object(
            existing,
            key=key,
            expected_bytes=expected_bytes,
            expected_b64=expected_b64,
            expected_composite_b64=comp_b64,
            expected_part_count=part_count,
        )
        return vid, etag, False

    for attempt in range(3):
        try:
            if expected_bytes <= single_put_max_bytes:
                vid, etag = _put_single_object(
                    bucket=bucket,
                    key=key,
                    path=path,
                    b64_sha256=expected_b64,
                    expected_bytes=expected_bytes,
                    if_none_match="*",
                )
            else:
                vid, etag, comp_b64, part_count = _put_multipart_object(
                    bucket=bucket,
                    key=key,
                    path=path,
                    expected_bytes=expected_bytes,
                    part_size=multipart_part_bytes,
                )
            return vid, etag, True
        except S3PreconditionError as exc:
            if exc.code == "412":
                raced = head_object(bucket, key)
                if raced is None:
                    raise RuntimeError(f"412 on {key} but subsequent head-object returned 404") from exc
                vid, etag = _verify_existing_object(
                    raced,
                    key=key,
                    expected_bytes=expected_bytes,
                    expected_b64=expected_b64,
                    expected_composite_b64=comp_b64,
                    expected_part_count=part_count,
                )
                return vid, etag, False
            if exc.code == "409" and attempt < 2:
                time.sleep(0.25 * (attempt + 1))
                raced = head_object(bucket, key)
                if raced is not None:
                    vid, etag = _verify_existing_object(
                        raced,
                        key=key,
                        expected_bytes=expected_bytes,
                        expected_b64=expected_b64,
                        expected_composite_b64=comp_b64,
                        expected_part_count=part_count,
                    )
                    return vid, etag, False
                continue
            raise

    raise RuntimeError(f"Exhausted retries uploading content-addressed object {key}")


def update_latest_complete_pointer(bucket: str, key: str, path: Path) -> tuple[str, str]:
    """Update mutable convenience pointer status/latest-complete.json with optimistic concurrency."""
    _hex, b64_sha256, size = sha256_b64_and_hex(path)
    head = head_object(bucket, key)
    if head is None:
        return _put_single_object(
            bucket=bucket,
            key=key,
            path=path,
            b64_sha256=b64_sha256,
            expected_bytes=size,
            if_none_match="*",
        )
    etag = str(head.get("ETag") or "").strip().strip('"')
    if not etag:
        raise RuntimeError(f"Existing pointer {key} missing ETag for IfMatch update")
    return _put_single_object(
        bucket=bucket,
        key=key,
        path=path,
        b64_sha256=b64_sha256,
        expected_bytes=size,
        if_none_match=None,
        if_match=etag,
    )


def _is_excluded(rel_path: str, filename: str, excludes: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel_path, pat) or fnmatch.fnmatch(filename, pat) for pat in excludes)


def _upload_pvc_non_db_files(
    bucket: str,
    prefix: str,
    pvc_name: str,
    pvc_dir: Path,
    excludes: list[str],
    staging_dir: Path,
    set_key_prefix: str,
    run_id: str,
    single_put_max_bytes: int,
    multipart_part_bytes: int,
) -> dict[str, object]:
    entries: list[dict[str, object]] = []
    total_bytes = 0
    uploaded_new = 0
    dedup_reused = 0

    all_files: list[tuple[str, Path]] = []
    for dirpath, _dirnames, filenames in os.walk(pvc_dir, followlinks=False):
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

    for rel_path, full in all_files:
        hex_digest, b64_digest, size = sha256_b64_and_hex(full)
        blob_key = join_key(prefix, "content", "sha256", hex_digest)
        vid, etag, is_new = ensure_content_addressed_object(
            bucket=bucket,
            key=blob_key,
            path=full,
            expected_hex=hex_digest,
            expected_b64=b64_digest,
            expected_bytes=size,
            single_put_max_bytes=single_put_max_bytes,
            multipart_part_bytes=multipart_part_bytes,
        )
        if is_new:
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
        bucket=bucket,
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
    bucket: str,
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
        bucket=bucket,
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

    upload_errors = 0
    upload_ok = 0
    failed_items: list[str] = []

    pvc_dirs = sorted(p for p in pvcs_root.iterdir() if p.is_dir() and not p.is_symlink())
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
                bucket=bucket,
                prefix=prefix,
                pvc_name=name,
                pvc_dir=pvc_dir,
                excludes=excludes,
                staging_dir=staging_dir,
                set_key_prefix=set_key_prefix,
                run_id=run_id,
                single_put_max_bytes=single_put_max_bytes,
                multipart_part_bytes=multipart_part_bytes,
            )
            manifest.setdefault("pvcs", {}).setdefault(name, {})["files_index"] = idx_meta
            upload_ok += 1
        except Exception as exc:
            print(f"ERROR: Failed non-DB upload for {name}: {exc}", file=sys.stderr)
            upload_errors += 1
            failed_items.append(name)

    for pvc_name, rec in sorted(manifest.get("pvcs", {}).items()):
        if rec.get("status") != "ok" or "snapshot" not in rec:
            continue
        snap = rec["snapshot"]
        print(f"--- Uploading verified snapshot for {pvc_name} with IfNoneMatch=* ---")
        try:
            _upload_snapshot_artifact(
                bucket=bucket,
                set_key_prefix=set_key_prefix,
                staging_dir=staging_dir,
                artifact=snap,
                single_put_max_bytes=single_put_max_bytes,
                multipart_part_bytes=multipart_part_bytes,
            )
            for comp in snap.get("companions", []):
                _upload_snapshot_artifact(
                    bucket=bucket,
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
            bucket=bucket,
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
            bucket=bucket,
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
            update_latest_complete_pointer(bucket=bucket, key=latest_complete_key, path=run_status_path)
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
    )


if __name__ == "__main__":
    raise SystemExit(main())
