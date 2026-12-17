"""
Safe live backup and restore utility for Jellyfin configuration & user database.

Features:
- Uses Python's sqlite3 online backup API (via WAL-consistent temp copy) so
  live databases (jellyfin.db, library.db) are captured cleanly without stopping
  Jellyfin or corrupting open SQLite files.
- Skips volatile caches, logs, transcodes, and oversized metadata image caches
  while keeping users, passwords, API keys, watch history, XML configs, plugins,
  library definitions, and Server ID (device.txt).
- Stores compressed .tar.gz snapshots inside a dedicated MongoDB database via
  GridFS (`JELLYFIN_DATABASE`), rotating to keep the newest `MAX_BACKUPS` copies.
"""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import sqlite3
import tarfile
import tempfile
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorGridFSBucket

from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER

_DB_NAME = "telestream_jellyfin_backup"
_BUCKET_NAME = "jellyfin_configs"
MAX_BACKUPS = 3

# Top-level / relative directories inside Jellyfin /config that are huge or disposable
_EXCLUDE_DIRS = frozenset({
    "cache",
    "transcodes",
    "transcode",
    "log",
    "logs",
    "metadata",
    "lost+found",
})
_SQLITE_SIDECARS = (".db-wal", ".db-shm", ".db-journal")


def _resolve_backup_uri(uri: Optional[str] = None) -> str:
    val = (uri or SettingsManager.current().jellyfin_database or "").strip()
    return val


def _resolve_config_dir(config_dir: Optional[str] = None) -> str:
    val = (config_dir or SettingsManager.current().jellyfin_config_dir or "/jellyfin_config").strip()
    return os.path.abspath(val)


def _open_bucket(uri: str):
    if not uri or not uri.startswith(("mongodb://", "mongodb+srv://")):
        raise ValueError("Invalid JELLYFIN_DATABASE URI (must start with mongodb:// or mongodb+srv://).")
    client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=8000)
    bucket = AsyncIOMotorGridFSBucket(client[_DB_NAME], bucket_name=_BUCKET_NAME)
    return client, bucket


def _should_skip_rel(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").strip("/")
    if not norm:
        return False
    parts = norm.split("/")
    if any(p.lower() in _EXCLUDE_DIRS for p in parts):
        return True
    low = norm.lower()
    if low.endswith(_SQLITE_SIDECARS):
        return True
    return False


def _safe_sqlite_copy(src_db: str, dst_db: str) -> None:
    """
    Create a transactionally consistent copy of a SQLite database without
    needing write access to Jellyfin's live directory.
    """
    with tempfile.TemporaryDirectory(prefix="jf_sql_") as tmp:
        tmp_src = os.path.join(tmp, os.path.basename(src_db))
        shutil.copy2(src_db, tmp_src)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = src_db + suffix
            if os.path.exists(sidecar):
                try:
                    shutil.copy2(sidecar, tmp_src + suffix)
                except Exception:
                    pass

        src_conn = sqlite3.connect(tmp_src)
        dst_conn = sqlite3.connect(dst_db)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()


def _build_tar_gz_sync(config_dir: str) -> tuple[bytes, int, list[str]]:
    """Synchronously package Jellyfin configs and SQLite DBs into .tar.gz bytes."""
    if not os.path.isdir(config_dir):
        raise FileNotFoundError(f"Jellyfin config directory not found: {config_dir}")

    entries = os.listdir(config_dir)
    if not entries:
        raise ValueError(f"Jellyfin config directory is empty: {config_dir}")

    buf = io.BytesIO()
    file_count = 0
    db_files: list[str] = []

    with tempfile.TemporaryDirectory(prefix="jf_stage_") as stage_dir:
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for root, dirs, files in os.walk(config_dir):
                rel_root = os.path.relpath(root, config_dir)
                if rel_root == ".":
                    rel_root = ""

                # Prune excluded directories in-place so os.walk doesn't descend into them
                dirs[:] = [
                    d for d in dirs
                    if not _should_skip_rel(os.path.join(rel_root, d) if rel_root else d)
                ]

                for fname in files:
                    rel_path = os.path.join(rel_root, fname) if rel_root else fname
                    if _should_skip_rel(rel_path):
                        continue

                    full_path = os.path.join(root, fname)
                    arc_name = rel_path.replace("\\", "/")

                    if fname.lower().endswith(".db"):
                        staged_db = os.path.join(stage_dir, f"{file_count}_{fname}")
                        try:
                            _safe_sqlite_copy(full_path, staged_db)
                            tar.add(staged_db, arcname=arc_name)
                            db_files.append(arc_name)
                            file_count += 1
                            continue
                        except Exception as e:
                            LOGGER.warning(f"[JellyfinBackup] sqlite3 backup failed for {arc_name}, falling back to raw copy: {e}")

                    try:
                        tar.add(full_path, arcname=arc_name)
                        file_count += 1
                    except Exception as e:
                        LOGGER.debug(f"[JellyfinBackup] Skipping {arc_name}: {e}")

    if file_count == 0:
        raise ValueError(f"No Jellyfin configuration files found inside {config_dir}")

    return buf.getvalue(), file_count, db_files


def _extract_tar_gz_sync(archive_bytes: bytes, target_dir: str) -> int:
    """Safely extract a Jellyfin backup archive into `target_dir`."""
    os.makedirs(target_dir, exist_ok=True)
    target_abs = os.path.abspath(target_dir)

    # Clear stale SQLite WAL/SHM files before overwriting .db files
    for root, _, files in os.walk(target_abs):
        for fname in files:
            if fname.lower().endswith(_SQLITE_SIDECARS):
                try:
                    os.remove(os.path.join(root, fname))
                except Exception:
                    pass

    extracted = 0
    buf = io.BytesIO(archive_bytes)
    with tarfile.open(fileobj=buf, mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.name or not (member.isfile() or member.isdir()):
                continue
            dest_path = os.path.abspath(os.path.join(target_abs, member.name))
            if not (dest_path == target_abs or dest_path.startswith(target_abs + os.sep)):
                raise ValueError(f"Unsafe archive path detected: {member.name}")
            tar.extract(member, target_abs)
            if member.isfile():
                extracted += 1

    return extracted


async def _is_jellyfin_running() -> bool:
    """Best-effort check whether Jellyfin API is currently responding."""
    emby_base = SettingsManager.current().emby_url
    if not emby_base:
        return False
    url = f"{emby_base.rstrip('/')}/System/Info/Public"
    try:
        import httpx
        async with httpx.AsyncClient(timeout=2.5) as client:
            resp = await client.get(url)
            return resp.status_code < 500
    except Exception:
        return False


def _field(doc: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(doc, dict):
            if name in doc and doc[name] is not None:
                return doc[name]
        else:
            val = getattr(doc, name, None)
            if val is not None:
                return val
    return default


def _format_grid_doc(doc: Any) -> dict:
    doc_id = _field(doc, "_id")
    filename = _field(doc, "filename", default="jellyfin-backup.tar.gz")
    length = _field(doc, "length", default=0)
    meta = _field(doc, "metadata", default={}) or {}
    upload_dt = _field(doc, "upload_date", "uploadDate")
    if isinstance(upload_dt, datetime):
        if upload_dt.tzinfo is None:
            upload_dt = upload_dt.replace(tzinfo=timezone.utc)
        uploaded_iso = upload_dt.isoformat()
    elif upload_dt:
        uploaded_iso = str(upload_dt)
    else:
        uploaded_iso = meta.get("created_at")
    return {
        "id": str(doc_id),
        "filename": filename,
        "size_bytes": int(length or 0),
        "uploaded_at": uploaded_iso,
        "file_count": meta.get("file_count", 0),
        "db_files": meta.get("db_files", []),
    }


async def list_jellyfin_backups(uri: Optional[str] = None) -> List[dict]:
    uri = _resolve_backup_uri(uri)
    if not uri:
        return []
    client, bucket = _open_bucket(uri)
    try:
        cursor = bucket.find().sort("uploadDate", -1)
        docs = await cursor.to_list(length=20)
        return [_format_grid_doc(d) for d in docs]
    finally:
        client.close()


async def get_jellyfin_backup_status(
    uri: Optional[str] = None,
    config_dir: Optional[str] = None,
) -> dict:
    uri = _resolve_backup_uri(uri)
    cfg_dir = _resolve_config_dir(config_dir)
    dir_exists = os.path.isdir(cfg_dir) and bool(os.listdir(cfg_dir)) if os.path.isdir(cfg_dir) else False

    db_configured = bool(uri)
    db_connected = False
    db_error = None
    snapshots: List[dict] = []

    if db_configured:
        try:
            client, bucket = _open_bucket(uri)
            try:
                await client.admin.command("ping")
                db_connected = True
                cursor = bucket.find().sort("uploadDate", -1)
                docs = await cursor.to_list(length=20)
                snapshots = [_format_grid_doc(d) for d in docs]
            finally:
                client.close()
        except Exception as e:
            db_error = str(e)

    return {
        "db_configured": db_configured,
        "db_connected": db_connected,
        "db_error": db_error,
        "config_dir": cfg_dir,
        "config_dir_ready": dir_exists,
        "auto_backup": SettingsManager.current().jellyfin_auto_backup,
        "max_backups": MAX_BACKUPS,
        "snapshots": snapshots,
    }


async def create_jellyfin_backup(
    uri: Optional[str] = None,
    config_dir: Optional[str] = None,
    upload_to_db: bool = True,
) -> dict:
    cfg_dir = _resolve_config_dir(config_dir)
    archive_bytes, file_count, db_files = await asyncio.to_thread(_build_tar_gz_sync, cfg_dir)
    now_str = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    filename = f"jellyfin-backup-{now_str}.tar.gz"

    if not upload_to_db:
        return {
            "filename": filename,
            "size_bytes": len(archive_bytes),
            "file_count": file_count,
            "db_files": db_files,
            "bytes": archive_bytes,
        }

    uri = _resolve_backup_uri(uri)
    if not uri:
        raise ValueError("JELLYFIN_DATABASE is not configured. Save a MongoDB URI first.")

    client, bucket = _open_bucket(uri)
    try:
        metadata = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "file_count": file_count,
            "db_files": db_files,
            "source_dir": cfg_dir,
        }
        file_id = await bucket.upload_from_stream(
            filename,
            io.BytesIO(archive_bytes),
            metadata=metadata,
        )

        # Rotate snapshots: keep only newest MAX_BACKUPS
        cursor = bucket.find().sort("uploadDate", -1)
        all_docs = await cursor.to_list(length=50)
        pruned = 0
        for stale in all_docs[MAX_BACKUPS:]:
            stale_id = _field(stale, "_id")
            if stale_id is None:
                continue
            try:
                await bucket.delete(stale_id)
                pruned += 1
            except Exception as e:
                LOGGER.warning(f"[JellyfinBackup] Failed pruning old snapshot {stale_id}: {e}")

        LOGGER.info(
            f"[JellyfinBackup] Saved snapshot '{filename}' ({len(archive_bytes)} bytes, "
            f"{file_count} files, {pruned} old pruned)."
        )
        return {
            "status": "success",
            "id": str(file_id),
            "filename": filename,
            "size_bytes": len(archive_bytes),
            "file_count": file_count,
            "db_files": db_files,
            "pruned": pruned,
        }
    finally:
        client.close()


async def download_jellyfin_backup(
    snapshot_id: Optional[str] = None,
    uri: Optional[str] = None,
) -> tuple[str, bytes]:
    uri = _resolve_backup_uri(uri)
    if not uri:
        raise ValueError("JELLYFIN_DATABASE is not configured.")

    client, bucket = _open_bucket(uri)
    try:
        if snapshot_id:
            oid = ObjectId(snapshot_id)
            cursor = bucket.find({"_id": oid})
            docs = await cursor.to_list(length=1)
            if not docs:
                raise FileNotFoundError("Backup snapshot not found.")
            target = docs[0]
        else:
            cursor = bucket.find().sort("uploadDate", -1).limit(1)
            docs = await cursor.to_list(length=1)
            if not docs:
                raise FileNotFoundError("No Jellyfin backups stored in JELLYFIN_DATABASE yet.")
            target = docs[0]

        target_id = _field(target, "_id")
        target_name = _field(target, "filename", default="jellyfin-backup.tar.gz")
        out = io.BytesIO()
        await bucket.download_to_stream(target_id, out)
        return target_name, out.getvalue()
    finally:
        client.close()


async def delete_jellyfin_backup(snapshot_id: str, uri: Optional[str] = None) -> bool:
    uri = _resolve_backup_uri(uri)
    if not uri:
        raise ValueError("JELLYFIN_DATABASE is not configured.")
    client, bucket = _open_bucket(uri)
    try:
        await bucket.delete(ObjectId(snapshot_id))
        return True
    finally:
        client.close()


async def restore_jellyfin_backup(
    snapshot_id: Optional[str] = None,
    uri: Optional[str] = None,
    config_dir: Optional[str] = None,
    force: bool = False,
) -> dict:
    if not force and await _is_jellyfin_running():
        raise RuntimeError(
            "Jellyfin appears to be running! Stop Jellyfin first (e.g. `docker compose stop jellyfin`), "
            "run Restore, then start Jellyfin again (`docker compose start jellyfin`)."
        )

    cfg_dir = _resolve_config_dir(config_dir)
    filename, archive_bytes = await download_jellyfin_backup(snapshot_id=snapshot_id, uri=uri)
    extracted = await asyncio.to_thread(_extract_tar_gz_sync, archive_bytes, cfg_dir)
    LOGGER.info(f"[JellyfinBackup] Restored '{filename}' ({extracted} files) into {cfg_dir}.")
    return {
        "status": "success",
        "filename": filename,
        "target_dir": cfg_dir,
        "extracted_files": extracted,
    }


async def jellyfin_auto_backup_loop(interval_hours: int = 24) -> None:
    """Periodically backs up Jellyfin config to JELLYFIN_DATABASE when enabled."""
    await asyncio.sleep(90)
    while True:
        try:
            settings = SettingsManager.current()
            if settings.jellyfin_auto_backup and settings.jellyfin_database and os.path.isdir(settings.jellyfin_config_dir):
                should_run = True
                try:
                    existing = await list_jellyfin_backups(settings.jellyfin_database)
                    if existing and existing[0].get("uploaded_at"):
                        last_dt = datetime.fromisoformat(existing[0]["uploaded_at"].replace("Z", "+00:00"))
                        age_hours = (datetime.now(timezone.utc) - last_dt).total_seconds() / 3600.0
                        if age_hours < max(1, interval_hours) - 0.5:
                            should_run = False
                except Exception:
                    pass

                if should_run:
                    LOGGER.info("[JellyfinBackup] Running scheduled Jellyfin config backup...")
                    await create_jellyfin_backup(upload_to_db=True)
        except Exception as e:
            LOGGER.error(f"[JellyfinBackup] Auto-backup failed: {e}")

        await asyncio.sleep(max(1, interval_hours) * 3600)


if __name__ == "__main__":
    import sys

    action = sys.argv[1] if len(sys.argv) > 1 else "list"

    async def _cli():
        try:
            from Backend import db
            await db.connect()
            await SettingsManager.load(db)
        except Exception as e:
            LOGGER.debug(f"[JellyfinBackup CLI] DB settings load skipped: {e}")

        if action == "backup":
            print(await create_jellyfin_backup(upload_to_db=True))
        elif action == "restore":
            force_flag = "--force" in sys.argv[2:]
            sid = next((a for a in sys.argv[2:] if not a.startswith("--")), None)
            print(await restore_jellyfin_backup(snapshot_id=sid, force=force_flag))
        elif action == "list":
            print(await list_jellyfin_backups())
        else:
            print("Usage: python -m Backend.helper.jellyfin_backup [list|backup|restore [id] [--force]]")

    asyncio.run(_cli())
