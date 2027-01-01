#!/usr/bin/env python3
"""Offline-verified PVC and SQLite snapshot stager for HomeOps backups.

Reads mounted PVCs (read-only), enforces explicit per-PVC SQLite backup
policies (never raw-copying live SQLite/WAL/SHM files or opening live WAL
databases with immutable=1), verifies app-supported exported backups on an
ephemeral offline scratch copy, and writes a manifest with SHA-256 checksums,
byte sizes, integrity checks, and schema table counts (never row contents).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import zipfile

SQLITE_MAGIC = b"SQLite format 3\x00"
SQLITE_RAW_PATTERNS = (
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "*.db-journal",
    "*.sqlite",
    "*.sqlite-wal",
    "*.sqlite-shm",
    "*.sqlite-journal",
    "*.sqlite3",
    "*.sqlite3-wal",
    "*.sqlite3-shm",
    "*.sqlite3-journal",
)


@dataclass(frozen=True)
class PvcPolicy:
    """Declared backup handling policy for a single PVC mount."""

    name: str
    strategy: str  # sync | app_export_tar | app_export_zip | app_export_dir_sqlite | app_export_sqlite
    export_glob: str | None = None
    db_member: str | None = None
    wal_member: str | None = None
    max_age_hours: float = 36.0
    exclude_patterns: tuple[str, ...] = ()
    expected_live_dbs: tuple[str, ...] = ()
    require_vec0: bool = False
    note: str = ""


PVC_POLICIES: dict[str, PvcPolicy] = {
    "birdweather-media": PvcPolicy(
        name="birdweather-media",
        strategy="sync",
        note="Media files only; Birdweather structured state is in PostgreSQL.",
    ),
    "esphome-config": PvcPolicy(
        name="esphome-config",
        strategy="sync",
        exclude_patterns=(
            ".esphome/platformio/cache/*",
            ".esphome/build/*",
        ),
        note=(
            "YAML configs, git repo, and secrets; regenerable PlatformIO download cache "
            "(including JSON usage.db) and build artifacts excluded."
        ),
    ),
    "filebrowser-config": PvcPolicy(
        name="filebrowser-config",
        strategy="sync",
        note="PVC holds settings.json only; filebrowser.db (BoltDB) resides on ephemeral container rootfs.",
    ),
    "frigate-config": PvcPolicy(
        name="frigate-config",
        strategy="app_export_sqlite",
        export_glob="backups/frigate-*.db",
        max_age_hours=36.0,
        exclude_patterns=SQLITE_RAW_PATTERNS,
        expected_live_dbs=("frigate.db", "backup.db"),
        require_vec0=True,
        note=(
            "Uses daily home/frigate-backup CronJob (same-node sqlite3.backup() + vec0 integrity_check "
            "on nova) exported to /data/backups/frigate-*.db; excludes live *.db* from raw sync."
        ),
    ),
    "grafana": PvcPolicy(
        name="grafana",
        strategy="app_export_sqlite",
        export_glob="backups/grafana-*.db",
        max_age_hours=36.0,
        exclude_patterns=SQLITE_RAW_PATTERNS,
        expected_live_dbs=("grafana.db",),
        note=(
            "Uses daily monitoring/grafana-backup CronJob (same-node sqlite3.backup() on nova) "
            "exported to /var/lib/grafana/backups/grafana-*.db; excludes live grafana.db* from raw sync."
        ),
    ),
    "home-assistant-config": PvcPolicy(
        name="home-assistant-config",
        strategy="app_export_tar",
        export_glob="backups/Custom_backup_*.tar",
        db_member="data/home-assistant_v2.db",
        wal_member="data/home-assistant_v2.db-wal",
        max_age_hours=36.0,
        exclude_patterns=SQLITE_RAW_PATTERNS
        + (
            "home-assistant_v2.db.corrupt.*",
            "home-assistant_v2.db*.corrupt.*",
            "backups/Custom_backup_*.tar",
            "backups/*.tmp",
            "home-assistant.log*",
            ".storage/core.restore_state",
        ),
        expected_live_dbs=("home-assistant_v2.db",),
        note=(
            "Uses HA daily Custom_backup_*.tar created by recorder async_pre_backup lock_database(); "
            "stages latest verified tar and excludes live/corrupt DB files, active logs, and restore state from raw sync."
        ),
    ),
    "jellyfin-config": PvcPolicy(
        name="jellyfin-config",
        strategy="app_export_dir_sqlite",
        export_glob="backups/*/jellyfin.db",
        max_age_hours=36.0,
        exclude_patterns=SQLITE_RAW_PATTERNS + ("backups/*", "log/*"),
        expected_live_dbs=("data/jellyfin.db", "data/library.db.old"),
        note=(
            "Uses daily media/jellyfin-backup CronJob (.backup on nova) snapshots under backups/<date>/; "
            "excludes live data/*.db* and active server/ffmpeg logs from raw sync."
        ),
    ),
    "mosquitto-config": PvcPolicy(
        name="mosquitto-config",
        strategy="sync",
        note="Broker config/data directory; mosquitto.db uses Mosquitto binary persistence (non-SQLite).",
    ),
    "radarr-config": PvcPolicy(
        name="radarr-config",
        strategy="app_export_zip",
        export_glob="Backups/scheduled/radarr_backup_*.zip",
        db_member="radarr.db",
        max_age_hours=192.0,
        exclude_patterns=SQLITE_RAW_PATTERNS + ("Backups/scheduled/*.zip", "logs/*"),
        expected_live_dbs=("radarr.db", "logs.db"),
        note=(
            "Uses Radarr native scheduled backup zip (radarr.db + config.xml); excludes live "
            "radarr.db*, logs.db*, and active logs from raw sync."
        ),
    ),
    "recipes-media": PvcPolicy(
        name="recipes-media",
        strategy="sync",
        note="Media attachments only; Recipes structured DB is in PostgreSQL.",
    ),
    "recipes-static": PvcPolicy(
        name="recipes-static",
        strategy="sync",
        note="Collected static assets only; Recipes structured DB is in PostgreSQL.",
    ),
    "sabnzbd-config": PvcPolicy(
        name="sabnzbd-config",
        strategy="app_export_sqlite",
        export_glob="admin/backups/history1-*.db",
        max_age_hours=36.0,
        exclude_patterns=SQLITE_RAW_PATTERNS,
        expected_live_dbs=("admin/history1.db",),
        note=(
            "Uses daily media/sabnzbd-backup CronJob (same-node sqlite3.backup() on ziti) "
            "exported to /config/admin/backups/history1-*.db; excludes live history1.db* from raw sync."
        ),
    ),
    "satisfactory-backups": PvcPolicy(
        name="satisfactory-backups",
        strategy="sync",
        note="Game rolling save backups; no SQLite stores.",
    ),
    "satisfactory-saved": PvcPolicy(
        name="satisfactory-saved",
        strategy="sync",
        note="Game saves and blueprints; no SQLite stores.",
    ),
    "sonarr-config": PvcPolicy(
        name="sonarr-config",
        strategy="app_export_zip",
        export_glob="Backups/scheduled/sonarr_backup_*.zip",
        db_member=None,
        max_age_hours=192.0,
        exclude_patterns=SQLITE_RAW_PATTERNS + ("Backups/scheduled/*.zip", "logs/*"),
        expected_live_dbs=("sonarr.db", "logs.db"),
        note=(
            "Sonarr active DB is in PostgreSQL (backed up by pgBackRest); native backup zip holds "
            "config.xml + INFO. Legacy sonarr.db* (frozen 2026-02-08) and active logs excluded from raw sync."
        ),
    ),
    "speakr-instance": PvcPolicy(
        name="speakr-instance",
        strategy="sync",
        note="Instance directory (currently empty); Speakr DB is in PostgreSQL.",
    ),
    "speakr-uploads": PvcPolicy(
        name="speakr-uploads",
        strategy="sync",
        note="Audio uploads; Speakr structured DB is in PostgreSQL.",
    ),
    "syncthing-config": PvcPolicy(
        name="syncthing-config",
        strategy="sync",
        exclude_patterns=(
            "config/index-v2/*.db",
            "config/index-v2/*.db-wal",
            "config/index-v2/*.db-shm",
            "config/index-v2/*.db-journal",
            "config/index-v2/.tmp/*",
        ),
        expected_live_dbs=(
            "config/index-v2/main.db",
            "config/index-v2/folder.0001-dghhk3nk.db",
            "config/index-v2/folder.0002-mrkckn99.db",
        ),
        note=(
            "Syncthing config.xml and device keys are synced directly; index-v2/*.db are rebuildable "
            "WAL index caches excluded from raw copy."
        ),
    ),
    "zwave-js-ui-config": PvcPolicy(
        name="zwave-js-ui-config",
        strategy="sync",
        exclude_patterns=("*.lock/*", "logs/*.log"),
        note="JSONL and settings stores; transient *.lock directories and active logs excluded.",
    ),
}


def sha256_file(path: Path) -> tuple[str, int]:
    """Return (hex_sha256, byte_size) for a regular file."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _ensure_within_dir(base_dir: Path, member_name: str) -> Path:
    """Reject archive/manifest path traversal and return safe destination path."""
    if not member_name or "\x00" in member_name or "\\" in member_name or member_name.startswith("/"):
        raise ValueError(f"Unsafe path: {member_name!r}")
    parts = Path(member_name).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe path traversal segment: {member_name!r}")
    target = (base_dir / member_name).resolve()
    base_resolved = base_dir.resolve()
    if target != base_resolved and base_resolved not in target.parents:
        raise ValueError(f"Path escapes base root: {member_name!r}")
    return target


def _is_safe_regular_file(root: Path, path: Path) -> bool:
    """Return True only if path is a regular file inside root with no symlink components."""
    try:
        rel = path.relative_to(root)
    except ValueError:
        return False
    cur = root
    if cur.is_symlink():
        return False
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return False
    return path.is_file() and path.resolve().is_relative_to(root.resolve())


def _resolve_vec0_path(vec_ext_path: str | None = None) -> str | None:
    """Locate an installed pinned sqlite-vec (vec0) loadable extension without downloading."""
    explicit = vec_ext_path or os.environ.get("SQLITE_VEC_PATH")
    if explicit is not None:
        p = Path(explicit)
        if p.is_file() or p.with_suffix(".so").is_file():
            return str(p)
        raise ValueError(f"Configured vec0 extension path does not exist: {explicit!r}")

    pinned_frigate_vec0 = Path("/usr/local/lib/vec0.so")
    if pinned_frigate_vec0.is_file():
        return "/usr/local/lib/vec0"

    try:
        import sqlite_vec  # type: ignore[import-not-found]

        candidate = Path(sqlite_vec.loadable_path())
        if candidate.is_file() or candidate.with_suffix(".so").is_file():
            return str(candidate)
    except ImportError:
        pass
    return None


def verify_sqlite_offline(
    db_path: Path,
    require_vec0: bool = False,
    vec_ext_path: str | None = None,
) -> dict[str, object]:
    """Verify an offline SQLite file and return schema table names and row counts only.

    Never reads or returns row contents. Opens strictly with ?mode=ro on an
    offline scratch file that has no live WAL/SHM writers. Automatically loads
    the pinned vec0 extension when vec0 virtual tables exist or require_vec0 is
    set, and fails closed if the extension is missing.
    """
    if not db_path.is_file():
        raise ValueError(f"Missing SQLite file: {db_path}")
    size = db_path.stat().st_size
    if size < 100:
        raise ValueError(f"Truncated SQLite file ({size} bytes): {db_path.name}")
    with db_path.open("rb") as fh:
        header = fh.read(len(SQLITE_MAGIC))
    if header != SQLITE_MAGIC:
        raise ValueError(f"Invalid SQLite magic header in {db_path.name}")

    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        table_rows = conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name;"
        ).fetchall()
        tables = [row[0] for row in table_rows]
        vec0_tables = [
            name
            for name, sql in table_rows
            if sql and re.search(r"\bUSING\s+vec0\b", sql, re.IGNORECASE)
        ]

        vec0_version: str | None = None
        if vec0_tables or require_vec0:
            ext_path = _resolve_vec0_path(vec_ext_path)
            if not ext_path:
                raise ValueError(
                    f"SQLite database {db_path.name} requires vec0 extension (tables={vec0_tables}), "
                    "which is unavailable in this verifier runtime"
                )
            conn.enable_load_extension(True)
            try:
                conn.load_extension(ext_path)
            finally:
                conn.enable_load_extension(False)
            vec0_version = str(conn.execute("SELECT vec_version();").fetchone()[0])

        integrity = [row[0] for row in conn.execute("PRAGMA integrity_check;").fetchall()]
        if integrity != ["ok"]:
            raise ValueError(f"SQLite integrity_check failed for {db_path.name}: {integrity}")
        quick = [row[0] for row in conn.execute("PRAGMA quick_check;").fetchall()]
        if quick != ["ok"]:
            raise ValueError(f"SQLite quick_check failed for {db_path.name}: {quick}")

        table_counts: dict[str, int] = {}
        for table in tables:
            escaped = table.replace('"', '""')
            count = conn.execute(f'SELECT COUNT(*) FROM "{escaped}";').fetchone()[0]
            table_counts[table] = int(count)
            if table in vec0_tables:
                # Decode virtual-table vector blobs without retaining/returning row contents.
                cur = conn.execute(f'SELECT * FROM "{escaped}";')
                while cur.fetchmany(256):
                    pass
    except sqlite3.Error as exc:
        raise ValueError(f"SQLite verification failed for {db_path.name}: {exc}") from exc
    finally:
        conn.close()

    result: dict[str, object] = {
        "db_bytes": size,
        "integrity_check": "ok",
        "quick_check": "ok",
        "table_count": len(tables),
        "tables": table_counts,
    }
    if vec0_tables or require_vec0:
        result["vec0_tables"] = vec0_tables
        result["vec0_version"] = vec0_version
    return result


def _is_sqlite_file(path: Path) -> bool:
    """Return True if path is a SQLite database (by magic header) or WAL/SHM/journal sidecar.

    Fails closed (returns True) on unreadable/empty/truncated .db/.sqlite files so
    genuine SQLite stores are never silently treated as flat files, while
    non-SQLite binary or JSON files that happen to end in `.db` (e.g., Mosquitto
    binary persistence `mosquitto.db`) are not misclassified as SQLite.
    """
    fname = path.name
    if fname.endswith(("-wal", "-shm", "-journal")):
        return True
    try:
        with path.open("rb") as fh:
            header = fh.read(len(SQLITE_MAGIC))
    except OSError:
        return True
    if not header:
        return True
    if len(header) < len(SQLITE_MAGIC):
        return SQLITE_MAGIC.startswith(header)
    return header == SQLITE_MAGIC


def _find_unexpected_sqlite_files(root: Path, exclude_patterns: tuple[str, ...]) -> list[str]:
    """Scan a PVC tree for any SQLite/WAL/SHM files not matched by exclude_patterns."""
    found: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root)
        for fname in filenames:
            full = Path(dirpath) / fname
            if full.is_symlink():
                continue
            rel_path = (rel_dir / fname).as_posix() if str(rel_dir) != "." else fname
            if any(fnmatch.fnmatch(rel_path, pat) or fnmatch.fnmatch(fname, pat) for pat in exclude_patterns):
                continue
            if any(fnmatch.fnmatch(fname, pat) for pat in SQLITE_RAW_PATTERNS) and _is_sqlite_file(full):
                found.append(rel_path)
    return sorted(found)


def _select_newest(root: Path, pattern: str) -> Path | None:
    """Return newest non-empty regular file matching relative glob pattern."""
    candidates = [
        p
        for p in root.glob(pattern)
        if _is_safe_regular_file(root, p) and p.stat().st_size > 0
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p.stat().st_mtime, p.name))


def _check_freshness(path: Path, max_age_hours: float, now_ts: float) -> float:
    age_hours = max(0.0, (now_ts - path.stat().st_mtime) / 3600.0)
    if age_hours > max_age_hours:
        raise ValueError(
            f"Exported snapshot {path.name} is stale: {age_hours:.2f}h > {max_age_hours:.2f}h"
        )
    return round(age_hours, 2)


def _verify_ha_tar(tar_path: Path, db_member: str, wal_member: str | None, scratch_dir: Path) -> dict[str, object]:
    """Extract HA nested homeassistant.tar.gz DB member offline and verify SQLite integrity."""
    with tarfile.open(tar_path, "r:*") as outer:
        outer_names = outer.getnames()
        inner_member_name = next(
            (n for n in outer_names if n.lstrip("./") == "homeassistant.tar.gz"),
            None,
        )
        if inner_member_name is None:
            raise ValueError(f"Missing homeassistant.tar.gz inside {tar_path.name}")
        inner_member = outer.getmember(inner_member_name)
        if not inner_member.isfile():
            raise ValueError(f"homeassistant.tar.gz is not a regular file in {tar_path.name}")
        inner_fh = outer.extractfile(inner_member)
        if inner_fh is None:
            raise ValueError(f"Cannot read homeassistant.tar.gz in {tar_path.name}")
        inner_tmp = scratch_dir / "homeassistant.tar.gz"
        with inner_tmp.open("wb") as out:
            shutil.copyfileobj(inner_fh, out)

    with tarfile.open(inner_tmp, "r:gz") as inner:
        target_member = None
        for member in inner.getmembers():
            norm = member.name.lstrip("./")
            if norm == db_member and member.isfile():
                target_member = member
            elif wal_member and norm == wal_member and member.isfile() and member.size > 0:
                raise ValueError(
                    f"Non-empty WAL ({member.size} bytes) found inside {tar_path.name}; snapshot not checkpointed"
                )
        if target_member is None:
            raise ValueError(f"Missing {db_member} in {tar_path.name}")
        dest_db = _ensure_within_dir(scratch_dir, "extracted.db")
        fh = inner.extractfile(target_member)
        if fh is None:
            raise ValueError(f"Failed to extract {db_member} from {tar_path.name}")
        with dest_db.open("wb") as out:
            shutil.copyfileobj(fh, out)

    return verify_sqlite_offline(dest_db)


def _verify_zip_snapshot(zip_path: Path, db_member: str | None, scratch_dir: Path) -> dict[str, object] | None:
    """Validate zip archive integrity and verify embedded SQLite DB if expected."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise ValueError(f"Corrupt ZIP member {bad} in {zip_path.name}")
        names = zf.namelist()
        if db_member is None:
            return {"zip_members": sorted(names), "sqlite_verified": False}
        matched = next((n for n in names if n.lstrip("./") == db_member), None)
        if matched is None:
            raise ValueError(f"Missing {db_member} in {zip_path.name}")
        dest_db = _ensure_within_dir(scratch_dir, Path(db_member).name)
        with zf.open(matched, "r") as src, dest_db.open("wb") as dst:
            shutil.copyfileobj(src, dst)
    info = verify_sqlite_offline(dest_db)
    info["zip_members"] = sorted(names)
    return info


def _stage_artifact(src_file: Path, pvc_staging_dir: Path, rel_name: str | None = None) -> dict[str, object]:
    """Copy a verified artifact into staging and return SHA-256 + byte size metadata."""
    pvc_staging_dir.mkdir(parents=True, exist_ok=True)
    target_rel = rel_name or src_file.name
    dest = pvc_staging_dir / target_rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_dest = dest.with_name(f".{dest.name}.tmp")
    shutil.copy2(src_file, tmp_dest)
    digest, size = sha256_file(tmp_dest)
    tmp_dest.replace(dest)
    return {
        "staged_relpath": f"snapshots/{pvc_staging_dir.name}/{target_rel}",
        "source_relpath": str(src_file),
        "sha256": digest,
        "bytes": size,
    }


def stage_backups(
    pvcs_root: Path,
    staging_dir: Path,
    run_id: str,
    strict_all_sqlite: bool = False,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Inspect all mounted PVCs, verify snapshots offline, and write manifest.json."""
    now_val = time_now(now_ts)
    staging_dir.mkdir(parents=True, exist_ok=True)
    snapshots_dir = staging_dir / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)

    discovered = sorted(p.name for p in pvcs_root.iterdir() if p.is_dir() and not p.is_symlink())
    errors: list[str] = []
    unexported_stores: list[dict[str, object]] = []
    pvc_records: dict[str, dict[str, object]] = {}

    if not discovered:
        errors.append(f"No PVC directories discovered under {pvcs_root}")

    for name in discovered:
        pvc_dir = pvcs_root / name
        policy = PVC_POLICIES.get(name)
        if policy is None:
            unexpected = _find_unexpected_sqlite_files(pvc_dir, ())
            if unexpected:
                msg = f"{name}: unmapped PVC contains SQLite files {unexpected}"
                errors.append(msg)
                pvc_records[name] = {
                    "status": "failed",
                    "failure_reason": "unmapped_sqlite",
                    "error": msg,
                    "files": unexpected,
                    "exclude_patterns": list(SQLITE_RAW_PATTERNS),
                    "sync_non_db": False,
                }
            else:
                pvc_records[name] = {
                    "status": "ok",
                    "strategy": "sync",
                    "exclude_patterns": [],
                    "sync_non_db": True,
                }
            continue

        record: dict[str, object] = {
            "strategy": policy.strategy,
            "exclude_patterns": list(policy.exclude_patterns),
            "sync_non_db": True,
            "note": policy.note,
        }

        if policy.strategy == "sync":
            unexpected = _find_unexpected_sqlite_files(pvc_dir, policy.exclude_patterns)
            if unexpected:
                msg = f"{name}: unexpected SQLite files found in sync PVC: {unexpected}"
                errors.append(msg)
                record["status"] = "failed"
                record["failure_reason"] = "unexpected_sqlite"
                record["error"] = msg
                record["sync_non_db"] = False
            else:
                record["status"] = "ok"
            pvc_records[name] = record
            continue

        assert policy.export_glob is not None
        candidate = _select_newest(pvc_dir, policy.export_glob)
        if candidate is None:
            present_live = [
                rel for rel in policy.expected_live_dbs if (pvc_dir / rel).exists()
            ]
            if policy.strategy == "app_export_sqlite":
                msg = (
                    f"{name}: missing required app-exported snapshot matching {policy.export_glob} "
                    "(app exporter integration required)"
                )
                record["failure_reason"] = "missing_exporter"
                record["unexported_live_dbs"] = present_live
                unexported_stores.append({"pvc": name, "dbs": present_live, "note": policy.note})
            else:
                msg = f"{name}: no completed snapshot matching {policy.export_glob}"
                record["failure_reason"] = "missing_snapshot"
            errors.append(msg)
            record["status"] = "failed"
            record["error"] = msg
            pvc_records[name] = record
            continue

        try:
            age_hours = _check_freshness(candidate, policy.max_age_hours, now_val)
            with tempfile.TemporaryDirectory(prefix=f"verify-{name}-") as tmp_raw:
                os.chmod(tmp_raw, 0o700)
                scratch = Path(tmp_raw)
                if policy.strategy == "app_export_tar":
                    assert policy.db_member is not None
                    db_info = _verify_ha_tar(candidate, policy.db_member, policy.wal_member, scratch)
                    staged = _stage_artifact(candidate, snapshots_dir / name)
                elif policy.strategy == "app_export_zip":
                    db_info = _verify_zip_snapshot(candidate, policy.db_member, scratch)
                    staged = _stage_artifact(candidate, snapshots_dir / name)
                elif policy.strategy in ("app_export_dir_sqlite", "app_export_sqlite"):
                    offline_copy = scratch / candidate.name
                    shutil.copy2(candidate, offline_copy)
                    db_info = verify_sqlite_offline(offline_copy, require_vec0=policy.require_vec0)
                    rel_under_pvc = candidate.relative_to(pvc_dir).as_posix()
                    staged = _stage_artifact(candidate, snapshots_dir / name, rel_name=rel_under_pvc)
                    if policy.strategy == "app_export_dir_sqlite":
                        # Stage companion config snapshot files from the same per-run snapshot directory
                        companion_files: list[dict[str, object]] = []
                        for extra in sorted(candidate.parent.rglob("*")):
                            if extra != candidate and _is_safe_regular_file(pvc_dir, extra):
                                extra_rel = extra.relative_to(pvc_dir).as_posix()
                                companion_files.append(
                                    _stage_artifact(extra, snapshots_dir / name, rel_name=extra_rel)
                                )
                        if companion_files:
                            staged["companions"] = companion_files
                else:
                    raise ValueError(f"Unsupported strategy: {policy.strategy}")

            staged["source_relpath"] = candidate.relative_to(pvc_dir).as_posix()
            staged["age_hours"] = age_hours
            staged["verification"] = db_info
            record["status"] = "ok"
            record["snapshot"] = staged
        except Exception as exc:
            msg = f"{name}: offline snapshot verification failed for {candidate.name}: {exc}"
            errors.append(msg)
            record["status"] = "failed"
            record["failure_reason"] = "verification_failed"
            record["error"] = msg

        pvc_records[name] = record

    ok_count = sum(1 for rec in pvc_records.values() if rec.get("status") == "ok")
    if not errors:
        staging_status = "succeeded"
        initial_status = "staged"
    elif ok_count > 0:
        staging_status = "partial_failure"
        initial_status = "staged_partial_failure"
    else:
        staging_status = "failed"
        initial_status = "staged_failed"

    dt_utc = datetime.fromtimestamp(now_val, tz=timezone.utc)
    manifest = {
        "schema_version": 1,
        "run_id": run_id,
        "run_date_utc": dt_utc.strftime("%Y-%m-%d"),
        "generated_at_utc": dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "complete": False,
        "status": initial_status,
        "staging_status": staging_status,
        "upload_status": "pending",
        "upload_errors": 0,
        "upload_failed_pvcs": [],
        "retention": {
            "bucket_versioning": "enabled",
            "bucket_lifecycle_noncurrent_days": 30,
            "immutable_keys": True,
            "snapshots_key_mode": "run_addressed_if_none_match",
            "non_db_files_key_mode": "content_addressed_sha256_if_none_match",
            "latest_complete_pointer_mutable": True,
        },
        "errors": errors,
        "unexported_sqlite_stores": unexported_stores,
        "pvcs": pvc_records,
    }
    manifest_path = staging_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (staging_dir / "run.env").write_text(
        f"RUN_DATE={manifest['run_date_utc']}\n"
        f"RUN_ID={run_id}\n"
        f"STAGE_ERRORS={len(errors)}\n"
        f"STAGING_STATUS={staging_status}\n",
        encoding="utf-8",
    )

    # Emit exact per-PVC sync allowlist and exclude files so run_backup.sh isolates failures per PVC.
    sync_pvcs = sorted(name for name, rec in pvc_records.items() if rec.get("sync_non_db") is True)
    (staging_dir / "sync-pvcs.txt").write_text(
        "\n".join(sync_pvcs) + ("\n" if sync_pvcs else ""),
        encoding="utf-8",
    )
    excludes_dir = staging_dir / "excludes"
    excludes_dir.mkdir(parents=True, exist_ok=True)
    for name, rec in pvc_records.items():
        lines = list(rec.get("exclude_patterns", []))
        (excludes_dir / f"{name}.txt").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    return manifest


def time_now(override: float | None) -> float:
    return override if override is not None else datetime.now(tz=timezone.utc).timestamp()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage and verify HomeOps PVC/SQLite backups.")
    parser.add_argument("--pvcs-root", type=Path, default=Path("/pvcs"))
    parser.add_argument("--staging-dir", type=Path, default=Path("/staging"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--strict-all-sqlite", action="store_true")
    parser.add_argument(
        "--fail-on-error",
        action="store_true",
        help="Exit non-zero immediately on staging errors (omit when upload container handles status reporting).",
    )
    args = parser.parse_args(argv)

    manifest = stage_backups(
        pvcs_root=args.pvcs_root,
        staging_dir=args.staging_dir,
        run_id=args.run_id,
        strict_all_sqlite=args.strict_all_sqlite,
    )
    print(f"Staging complete: status={manifest['status']} errors={len(manifest['errors'])}")
    for err in manifest["errors"]:
        print(f"ERROR: {err}", file=sys.stderr)
    for item in manifest["unexported_sqlite_stores"]:
        print(f"ERROR: missing_exporter for {item['pvc']}: {item['dbs']}", file=sys.stderr)
    if args.fail_on_error and manifest["errors"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
