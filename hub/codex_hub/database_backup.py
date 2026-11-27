"""Create and verify a daily SQLite snapshot while Hub continues serving."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile

from .migration import _online_database_backup

BACKUP_NAME = re.compile(r"hub-database-\d{8}\.db")


def daily_backup(source: Path, directory: Path, status_file: Path, *, now=None) -> dict:
    current = now or datetime.now(timezone.utc)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if directory.is_symlink() or source.is_symlink():
        raise ValueError("Backup paths must be ordinary files and directories")
    if shutil.disk_usage(directory).free < source.stat().st_size * 2 + 1024 ** 3:
        raise ValueError("Insufficient free space for a verified backup")
    target = directory / ("hub-database-" + current.strftime("%Y%m%d") + ".db")
    with tempfile.NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False) as handle:
        pending = Path(handle.name)
    try:
        _online_database_backup(source, pending)
        connection = sqlite3.connect(pending.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Backup integrity check failed")
        finally:
            connection.close()
        digest = hashlib.sha256()
        with pending.open("rb+") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
            os.fsync(handle.fileno())
        os.chmod(pending, 0o600)
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
    report = {"collected_at": current.isoformat(), "verified": True, "scope": "database_only",
              "filename": target.name, "bytes": target.stat().st_size, "sha256": digest.hexdigest()}
    status_file.parent.mkdir(parents=True, exist_ok=True)
    interim = status_file.with_suffix(".tmp")
    interim.write_text(json.dumps(report), encoding="utf-8")
    os.chmod(interim, 0o644)
    interim.replace(status_file)
    backups = sorted((p for p in directory.iterdir() if BACKUP_NAME.fullmatch(p.name)
                      and p.is_file() and not p.is_symlink()), reverse=True)
    for old in backups[7:]:
        old.unlink()
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--status-file", type=Path, required=True)
    args = parser.parse_args()
    report = daily_backup(args.source, args.directory, args.status_file)
    print(json.dumps({"database_backup": "verified", "bytes": report["bytes"]}))


if __name__ == "__main__":
    main()
