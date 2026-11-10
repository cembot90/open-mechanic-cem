"""Backup and restore of all personal data (scans, logbook, profile, packs...).

The backup is a ZIP of ``local_data/`` (active vehicle) and ``local_vehicles/``
(other vehicles and shared settings). The ``.env`` file with the API key is
deliberately *not* included. Restoring never writes outside those two folders.
"""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

from open_mechanic.local_store import LOCAL_DATA_DIR
from open_mechanic.vehicles import VEHICLES_DIR

ROOTS = (LOCAL_DATA_DIR, VEHICLES_DIR)

MANIFEST = "open-mechanic-backup.json"


class BackupError(ValueError):
    pass


def backup_bytes() -> bytes:
    buffer = io.BytesIO()
    files = [
        (root, path)
        for root in ROOTS
        if root.exists()
        for path in sorted(p for p in root.rglob("*") if p.is_file())
    ]
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            MANIFEST,
            json.dumps(
                {"created_at": datetime.now().isoformat(timespec="seconds"), "files": len(files)},
                indent=2,
            ),
        )
        for root, path in files:
            archive.write(path, PurePosixPath(root.name, *path.relative_to(root).parts).as_posix())
    return buffer.getvalue()


def create_backup(target: Path | None = None) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = target or Path(f"open-mechanic-backup-{stamp}.zip")
    path.write_bytes(backup_bytes())
    return path


def _safe_member(name: str) -> PurePosixPath | None:
    member = PurePosixPath(name)
    if member.is_absolute() or ".." in member.parts or "\\" in name:
        return None
    if len(member.parts) < 2 or member.parts[0] not in {root.name for root in ROOTS}:
        return None
    return member


def restore_backup(source: Path) -> int:
    """Extract an open-mechanic backup into ``local_data/``; returns the number of files."""
    try:
        archive = zipfile.ZipFile(source)
    except (OSError, zipfile.BadZipFile) as exc:
        raise BackupError(f"{source} ist keine gültige ZIP-Datei") from exc
    with archive:
        if MANIFEST not in archive.namelist():
            raise BackupError(f"{source} ist kein open-mechanic Backup")
        restored = 0
        for info in archive.infolist():
            if info.is_dir() or info.filename == MANIFEST:
                continue
            member = _safe_member(info.filename)
            if member is None:
                raise BackupError(f"Unsicherer Pfad im Backup: {info.filename}")
            target = Path(*member.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(info))
            restored += 1
    return restored
