#!/usr/bin/env python3
"""Isolated non-production SQLite snapshot restore verification.

Downloads a single completed snapshot artifact + manifest.json from a dated
backup set into a private (0700) ephemeral scratch directory using a persistent
`boto3`/`botocore` S3 client with exact pinned S3 `VersionId` (`get_object` with
`VersionId` and `ChecksumMode="ENABLED"`), verifies SHA-256 and byte size
against the manifest, extracts offline if archived, runs SQLite
integrity_check (with pinned vec0.so when required) and schema table-name +
row-count checks only (no row contents or PII), and preserves the scratch
directory without deleting restored files.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import tarfile
import zipfile

from pvc_backup import _ensure_within_dir, _is_safe_regular_file, sha256_file, verify_sqlite_offline
from s3_upload import S3Client, join_key, parse_s3_uri


def _validate_staged_relpath(staged_relpath: object, pvc_name: str, local_set_dir: Path | None) -> Path:
    """Validate manifest staged_relpath against path traversal, symlinks, and PVC scope."""
    if not isinstance(staged_relpath, str) or not staged_relpath:
        raise ValueError(f"Invalid staged_relpath: {staged_relpath!r}")
    if "\\" in staged_relpath or "\x00" in staged_relpath or staged_relpath.startswith("/"):
        raise ValueError(f"Unsafe staged_relpath: {staged_relpath!r}")
    parts = Path(staged_relpath).parts
    if len(parts) < 3 or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"Unsafe staged_relpath segments: {staged_relpath!r}")
    if parts[0] != "snapshots" or parts[1] != pvc_name:
        raise ValueError(
            f"staged_relpath {staged_relpath!r} must reside under snapshots/{pvc_name}/"
        )
    if local_set_dir is not None:
        resolved = _ensure_within_dir(local_set_dir, staged_relpath)
        if not _is_safe_regular_file(local_set_dir, local_set_dir / staged_relpath):
            raise ValueError(f"staged_relpath is symlink or non-regular file: {staged_relpath!r}")
        return resolved
    return Path(staged_relpath)


def _fetch_local_file(relpath: str, dest: Path, local_set_dir: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = _ensure_within_dir(local_set_dir, relpath)
    if not _is_safe_regular_file(local_set_dir, local_set_dir / relpath):
        raise ValueError(f"Refusing symlink or missing local backup artifact: {relpath!r}")
    shutil.copy2(src, dest)
    return dest


def _extract_db_from_artifact(
    artifact_path: Path,
    strategy: str,
    db_member: str | None,
    scratch_extract_dir: Path,
) -> Path:
    scratch_extract_dir.mkdir(parents=True, exist_ok=True)
    if strategy == "app_export_tar":
        with tarfile.open(artifact_path, "r:*") as outer:
            inner_name = next((n for n in outer.getnames() if n.lstrip("./") == "homeassistant.tar.gz"), None)
            if inner_name is None:
                raise ValueError("Missing homeassistant.tar.gz inside backup tar")
            fh = outer.extractfile(outer.getmember(inner_name))
            if fh is None:
                raise ValueError("Cannot read homeassistant.tar.gz inside backup tar")
            inner_tmp = scratch_extract_dir / "homeassistant.tar.gz"
            with inner_tmp.open("wb") as out:
                shutil.copyfileobj(fh, out)
        assert db_member is not None
        with tarfile.open(inner_tmp, "r:gz") as inner:
            member = next((m for m in inner.getmembers() if m.name.lstrip("./") == db_member and m.isfile()), None)
            if member is None:
                raise ValueError(f"Missing {db_member} inside homeassistant.tar.gz")
            dest_db = _ensure_within_dir(scratch_extract_dir, "restored.db")
            fh = inner.extractfile(member)
            if fh is None:
                raise ValueError(f"Cannot extract {db_member}")
            with dest_db.open("wb") as out:
                shutil.copyfileobj(fh, out)
        return dest_db

    if strategy == "app_export_zip":
        if db_member is None:
            raise ValueError("Selected PVC snapshot does not contain an embedded SQLite DB")
        with zipfile.ZipFile(artifact_path, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise ValueError(f"Corrupt ZIP member {bad}")
            matched = next((n for n in zf.namelist() if n.lstrip("./") == db_member), None)
            if matched is None:
                raise ValueError(f"Missing {db_member} inside {artifact_path.name}")
            dest_db = _ensure_within_dir(scratch_extract_dir, "restored.db")
            with zf.open(matched, "r") as src, dest_db.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        return dest_db

    dest_db = _ensure_within_dir(scratch_extract_dir, "restored.db")
    shutil.copy2(artifact_path, dest_db)
    return dest_db


def download_snapshot_set(
    pvc_name: str,
    set_prefix: str,
    scratch_set_dir: Path,
    *,
    manifest_version_id: str | None = None,
    expected_relpath: str | None = None,
    allow_partial: bool = False,
    require_version_id: bool = True,
    endpoint_url: str | None = None,
    region: str | None = None,
    max_bandwidth: str = "20MB/s",
) -> dict[str, object]:
    """Download manifest.json and pinned-VersionId snapshot artifacts into scratch_set_dir."""
    scratch_set_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(scratch_set_dir, 0o700)

    s3_bucket, s3_set_key_prefix = parse_s3_uri(set_prefix)
    eff_region = region or os.environ.get("AWS_DEFAULT_REGION") or os.environ.get("AWS_REGION") or "eu-north-1"
    s3 = S3Client(
        bucket=s3_bucket,
        region=eff_region,
        endpoint_url=endpoint_url,
        max_bandwidth=max_bandwidth,
    )
    try:
        manifest_dest = scratch_set_dir / "manifest.json"
        manifest_key = join_key(s3_set_key_prefix, "manifest.json")
        m_resp = s3.get_object_to_file(
            key=manifest_key,
            dest=manifest_dest,
            version_id=manifest_version_id,
        )
        resolved_manifest_vid = str(m_resp.get("VersionId") or "").strip() or None

        manifest = json.loads(manifest_dest.read_text(encoding="utf-8"))
        allowed_statuses = ("succeeded", "partial") if allow_partial else ("succeeded",)
        if manifest.get("status") not in allowed_statuses:
            raise ValueError(f"Refusing to download incomplete/failed backup set status={manifest.get('status')!r}")

        pvc_rec = manifest.get("pvcs", {}).get(pvc_name)
        if not pvc_rec or pvc_rec.get("status") != "ok" or "snapshot" not in pvc_rec:
            raise ValueError(f"No verified snapshot recorded for PVC {pvc_name!r} in manifest")

        snap = pvc_rec["snapshot"]
        staged_relpath = str(snap["staged_relpath"])
        _validate_staged_relpath(staged_relpath, pvc_name=pvc_name, local_set_dir=None)
        if expected_relpath is not None and staged_relpath != expected_relpath:
            raise ValueError(f"Manifest staged_relpath {staged_relpath!r} != {expected_relpath!r}")

        expected_sha256 = str(snap["sha256"])
        expected_bytes = int(snap["bytes"])
        raw_vid = snap.get("s3_version_id")
        expected_version_id = str(raw_vid).strip() if isinstance(raw_vid, str) else ""
        if require_version_id and not expected_version_id:
            raise ValueError(f"Snapshot for {pvc_name!r} missing required s3_version_id in manifest")

        expected_key = join_key(s3_set_key_prefix, staged_relpath)
        snap_s3_key = snap.get("s3_key")
        if snap_s3_key is not None and str(snap_s3_key) != expected_key:
            raise ValueError(
                f"Manifest s3_key {snap_s3_key!r} does not match expected set path {expected_key!r}"
            )

        dest = _ensure_within_dir(scratch_set_dir, staged_relpath)
        s3.get_object_to_file(
            key=expected_key,
            dest=dest,
            version_id=expected_version_id or None,
            expected_bytes=expected_bytes,
            expected_sha256_hex=expected_sha256,
        )
        actual_sha256, actual_bytes = sha256_file(dest)
        if actual_bytes != expected_bytes or actual_sha256 != expected_sha256:
            raise ValueError(
                f"Downloaded snapshot verification failed for {staged_relpath!r}: "
                f"got {actual_sha256}/{actual_bytes}, expected {expected_sha256}/{expected_bytes}"
            )

        for comp in snap.get("companions", []):
            comp_rel = str(comp["staged_relpath"])
            _validate_staged_relpath(comp_rel, pvc_name=pvc_name, local_set_dir=None)
            comp_vid = str(comp.get("s3_version_id") or "").strip()
            if require_version_id and not comp_vid:
                raise ValueError(f"Companion {comp_rel!r} missing required s3_version_id in manifest")
            comp_key = join_key(s3_set_key_prefix, comp_rel)
            if comp.get("s3_key") is not None and str(comp["s3_key"]) != comp_key:
                raise ValueError(f"Companion s3_key {comp['s3_key']!r} != {comp_key!r}")
            comp_dest = _ensure_within_dir(scratch_set_dir, comp_rel)
            s3.get_object_to_file(
                key=comp_key,
                dest=comp_dest,
                version_id=comp_vid or None,
                expected_bytes=int(comp["bytes"]),
                expected_sha256_hex=str(comp["sha256"]),
            )

        return {
            "pvc": pvc_name,
            "run_id": manifest.get("run_id"),
            "scratch_set_dir": str(scratch_set_dir),
            "manifest_version_id": resolved_manifest_vid,
            "s3_key": expected_key,
            "s3_version_id": expected_version_id or None,
            "staged_relpath": staged_relpath,
            "bytes": actual_bytes,
            "sha256": actual_sha256,
        }
    finally:
        s3.close()


def verify_isolated_restore(
    pvc_name: str,
    scratch_dir: Path,
    set_prefix: str | None = None,
    local_set_dir: Path | None = None,
    db_member_override: str | None = None,
    allow_partial: bool = False,
    manifest_version_id: str | None = None,
    require_version_id: bool = True,
    endpoint_url: str | None = None,
    region: str | None = None,
    max_bandwidth: str = "20MB/s",
) -> dict[str, object]:
    """Download and verify one snapshot into private scratch_dir without deleting it."""
    if (set_prefix is None) == (local_set_dir is None):
        raise ValueError("Specify exactly one of set_prefix or local_set_dir")

    scratch_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(scratch_dir, 0o700)

    resolved_manifest_vid: str | None = manifest_version_id
    s3_set_key_prefix: str | None = None
    effective_local_dir: Path

    if local_set_dir is not None:
        effective_local_dir = local_set_dir
    else:
        assert set_prefix is not None
        _bucket, s3_set_key_prefix = parse_s3_uri(set_prefix)
        downloaded_set_dir = scratch_dir / "set"
        dl_info = download_snapshot_set(
            pvc_name=pvc_name,
            set_prefix=set_prefix,
            scratch_set_dir=downloaded_set_dir,
            manifest_version_id=manifest_version_id,
            allow_partial=allow_partial,
            require_version_id=require_version_id,
            endpoint_url=endpoint_url,
            region=region,
            max_bandwidth=max_bandwidth,
        )
        resolved_manifest_vid = str(dl_info.get("manifest_version_id") or "").strip() or None
        effective_local_dir = downloaded_set_dir

    manifest_dest = scratch_dir / "manifest.json"
    _fetch_local_file("manifest.json", manifest_dest, effective_local_dir)

    manifest = json.loads(manifest_dest.read_text(encoding="utf-8"))
    allowed_statuses = ("succeeded", "partial") if allow_partial else ("succeeded",)
    if manifest.get("status") not in allowed_statuses:
        raise ValueError(f"Refusing to verify incomplete/failed backup set status={manifest.get('status')!r}")

    pvc_rec = manifest.get("pvcs", {}).get(pvc_name)
    if not pvc_rec or pvc_rec.get("status") != "ok" or "snapshot" not in pvc_rec:
        raise ValueError(f"No verified snapshot recorded for PVC {pvc_name!r} in manifest")

    snap = pvc_rec["snapshot"]
    staged_relpath = snap["staged_relpath"]
    _validate_staged_relpath(staged_relpath, pvc_name=pvc_name, local_set_dir=effective_local_dir)
    expected_sha256 = str(snap["sha256"])
    expected_bytes = int(snap["bytes"])
    strategy = str(pvc_rec["strategy"])

    raw_vid = snap.get("s3_version_id")
    expected_version_id = str(raw_vid).strip() if isinstance(raw_vid, str) else ""
    if require_version_id and not expected_version_id:
        raise ValueError(f"Snapshot for {pvc_name!r} missing required s3_version_id in manifest")

    snap_s3_key = snap.get("s3_key")
    if s3_set_key_prefix is not None:
        expected_key = join_key(s3_set_key_prefix, str(staged_relpath))
        if snap_s3_key is not None and str(snap_s3_key) != expected_key:
            raise ValueError(
                f"Manifest s3_key {snap_s3_key!r} does not match expected set path {expected_key!r}"
            )
        snap_s3_key = expected_key
    elif snap_s3_key is not None and not str(snap_s3_key).endswith(staged_relpath):
        raise ValueError(f"Manifest s3_key {snap_s3_key!r} does not match staged_relpath {staged_relpath!r}")

    downloaded = _ensure_within_dir(scratch_dir / "downloaded", Path(staged_relpath).name)
    _fetch_local_file(staged_relpath, downloaded, effective_local_dir)

    actual_sha256, actual_bytes = sha256_file(downloaded)
    if actual_bytes != expected_bytes:
        raise ValueError(
            f"Downloaded byte size mismatch for {downloaded.name}: got {actual_bytes}, manifest {expected_bytes}"
        )
    if actual_sha256 != expected_sha256:
        raise ValueError(
            f"Downloaded SHA-256 mismatch for {downloaded.name}: got {actual_sha256}, manifest {expected_sha256}"
        )

    default_member = {
        "home-assistant-config": "data/home-assistant_v2.db",
        "radarr-config": "radarr.db",
    }.get(pvc_name)
    db_member = db_member_override if db_member_override is not None else default_member
    restored_db = _extract_db_from_artifact(
        downloaded, strategy=strategy, db_member=db_member, scratch_extract_dir=scratch_dir / "extracted"
    )
    restored_check = verify_sqlite_offline(restored_db, require_vec0=(pvc_name == "frigate-config"))

    manifest_ver = snap.get("verification", {})
    if manifest_ver.get("tables") and restored_check["tables"] != manifest_ver["tables"]:
        raise ValueError(
            f"Restored table counts differ from manifest: restored={restored_check['tables']} manifest={manifest_ver['tables']}"
        )

    report: dict[str, object] = {
        "pvc": pvc_name,
        "run_id": manifest.get("run_id"),
        "scratch_dir": str(scratch_dir),
        "scratch_retained": True,
        "artifact_name": downloaded.name,
        "s3_key": snap_s3_key,
        "s3_version_id": expected_version_id or None,
        "manifest_version_id": resolved_manifest_vid,
        "version_id_pinned": bool(expected_version_id),
        "sha256_matched": True,
        "sha256": actual_sha256,
        "bytes_matched": True,
        "bytes": actual_bytes,
        "integrity_check": restored_check["integrity_check"],
        "quick_check": restored_check["quick_check"],
        "table_count": restored_check["table_count"],
        "tables": restored_check["tables"],
    }
    if "vec0_tables" in restored_check:
        report["vec0_tables"] = restored_check["vec0_tables"]
        report["vec0_version"] = restored_check.get("vec0_version")

    report_path = scratch_dir / "restore-check-report.json"
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated offline SQLite restore verification.")
    parser.add_argument("--pvc", required=True, help="PVC name in manifest (e.g. home-assistant-config)")
    parser.add_argument("--scratch-dir", type=Path, required=True, help="Private scratch dir (preserved after run)")
    parser.add_argument("--set-prefix", default=None, help="S3 dated set prefix URI")
    parser.add_argument("--local-set-dir", type=Path, default=None, help="Local dated set directory for offline tests")
    parser.add_argument("--db-member", default=None, help="Override DB member path inside tar/zip archive")
    parser.add_argument("--manifest-version-id", default=None, help="Optional pinned S3 VersionId for manifest.json")
    parser.add_argument("--expected-relpath", default=None, help="Optional manifest staged_relpath assertion")
    parser.add_argument(
        "--download-only",
        action="store_true",
        help="Download manifest and pinned-VersionId snapshot into --scratch-dir without SQLite verification.",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Allow verifying an individual ok snapshot from a partial backup set.",
    )
    parser.add_argument(
        "--no-require-version-id",
        action="store_true",
        help="Allow local offline verification of manifests lacking s3_version_id.",
    )
    parser.add_argument("--endpoint-url", default=os.environ.get("AWS_ENDPOINT_URL_S3", ""))
    parser.add_argument("--region", default="")
    parser.add_argument("--max-bandwidth", default=os.environ.get("S3_MAX_BANDWIDTH", "20MB/s"))
    args = parser.parse_args(argv)

    if args.download_only:
        if not args.set_prefix:
            raise ValueError("--download-only requires --set-prefix")
        info = download_snapshot_set(
            pvc_name=args.pvc,
            set_prefix=args.set_prefix,
            scratch_set_dir=args.scratch_dir,
            manifest_version_id=args.manifest_version_id or None,
            expected_relpath=args.expected_relpath or None,
            allow_partial=args.allow_partial,
            require_version_id=not args.no_require_version_id,
            endpoint_url=args.endpoint_url or None,
            region=args.region or None,
            max_bandwidth=args.max_bandwidth,
        )
        print(json.dumps(info, indent=2, sort_keys=True))
        return 0

    report = verify_isolated_restore(
        pvc_name=args.pvc,
        scratch_dir=args.scratch_dir,
        set_prefix=args.set_prefix,
        local_set_dir=args.local_set_dir,
        db_member_override=args.db_member,
        allow_partial=args.allow_partial,
        manifest_version_id=args.manifest_version_id or None,
        require_version_id=not args.no_require_version_id,
        endpoint_url=args.endpoint_url or None,
        region=args.region or None,
        max_bandwidth=args.max_bandwidth,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
