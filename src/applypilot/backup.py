"""Backup and restore of everything the dashboard keeps under APPLYPILOT_DIR (/data on Railway).

Included: the SQLite database (a consistent snapshot via SQLite's backup API, safe while the app runs),
profile.json, resume.txt/pdf, searches.yaml, scheduler state, tailored resumes and cover letters.
Never included: .session_key, .env and anything else that holds secrets, plus locks and logs.
Restore verifies hashes and database integrity, and first saves the current data as pre-restore-<time>.zip.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from applypilot import config

DB_NAME = "applypilot.db"
FILES = ("profile.json", "resume.txt", "resume.pdf", "searches.yaml", "scheduler_state.json")
DIRS = ("tailored_resumes", "cover_letters")
BACKUP_DIR_NAME = "backups"
KEEP_AUTO = 7


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _db_snapshot() -> bytes | None:
    if not config.DB_PATH.exists():
        return None
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / DB_NAME
        src = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
        dst = sqlite3.connect(out)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        return out.read_bytes()


def _collect() -> dict[str, bytes]:
    items: dict[str, bytes] = {}
    db = _db_snapshot()
    if db is not None:
        items[DB_NAME] = db
    for name in FILES:
        p = config.APP_DIR / name
        if p.is_file():
            items[name] = p.read_bytes()
    for d in DIRS:
        base = config.APP_DIR / d
        if base.is_dir():
            for p in sorted(base.rglob("*")):
                if p.is_file():
                    items[f"{d}/{p.relative_to(base).as_posix()}"] = p.read_bytes()
    return items


def create_backup() -> bytes:
    """Return the backup as zip bytes."""
    items = _collect()
    manifest = {"created": datetime.now(UTC).isoformat(), "format": 1,
                "files": {k: {"sha256": _sha(v), "bytes": len(v)} for k, v in items.items()}}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, indent=1))
        for k, v in items.items():
            z.writestr(k, v)
    return buf.getvalue()


def write_backup(path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(create_backup())
    os.replace(tmp, path)
    return path


def snapshot_local(keep: int = KEEP_AUTO) -> Path:
    """Rolling on-volume snapshot (protects against bad edits/corruption; NOT against losing the volume)."""
    d = config.APP_DIR / BACKUP_DIR_NAME
    p = write_backup(d / f"auto-{datetime.now(UTC):%Y%m%dT%H%M%S}.zip")
    for old in sorted(d.glob("auto-*.zip"))[:-keep]:
        old.unlink(missing_ok=True)
    return p


def _allowed(name: str) -> bool:
    if name == DB_NAME or name in FILES:
        return True
    parts = Path(name).parts
    return len(parts) >= 2 and parts[0] in DIRS and ".." not in parts and not name.startswith("/")


def verify(data: bytes) -> dict[str, bytes]:
    """Validate a backup zip and return its files. Raises ValueError on anything suspicious."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        manifest = json.loads(z.read("manifest.json"))
    except (zipfile.BadZipFile, KeyError, ValueError) as e:
        raise ValueError(f"not a valid ApplyPilot backup: {e}") from e
    out: dict[str, bytes] = {}
    for name, meta in manifest.get("files", {}).items():
        if not _allowed(name):
            raise ValueError(f"unexpected path in backup: {name}")
        content = z.read(name)
        if _sha(content) != meta.get("sha256"):
            raise ValueError(f"checksum mismatch: {name}")
        out[name] = content
    if DB_NAME in out:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / DB_NAME
            p.write_bytes(out[DB_NAME])
            c = sqlite3.connect(p)
            try:
                ok = c.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                c.close()
        if ok != "ok":
            raise ValueError(f"database in backup failed integrity check: {ok}")
    return out


def restore_backup(data: bytes) -> dict:
    """Replace current data with the backup. Current data is saved first. Stop the app's writers before restoring."""
    files = verify(data)  # fully validated before anything on disk changes
    config.APP_DIR.mkdir(parents=True, exist_ok=True)
    saved = write_backup(config.APP_DIR / BACKUP_DIR_NAME / f"pre-restore-{datetime.now(UTC):%Y%m%dT%H%M%S}.zip")
    for name, content in files.items():
        dest = config.APP_DIR / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".restore-tmp")
        tmp.write_bytes(content)
        if name == DB_NAME:
            for suffix in ("-wal", "-shm"):
                Path(str(dest) + suffix).unlink(missing_ok=True)
        os.replace(tmp, dest)
    return {"restored": sorted(files), "previous_data_saved_to": str(saved)}
