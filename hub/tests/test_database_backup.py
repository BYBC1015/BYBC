from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3

import pytest

from codex_hub import database_backup as backup


def test_daily_backup_restores_committed_wal_and_rotates_only_owned_files(tmp_path):
    database = tmp_path / "source.db"
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE messages (body TEXT)")
    connection.execute("INSERT INTO messages VALUES ('committed')")
    connection.commit()
    folder = tmp_path / "daily"
    folder.mkdir()
    unrelated = folder / "old-project.db"
    unrelated.write_bytes(b"preserve")
    status = tmp_path / "status.json"
    now = datetime(2026, 11, 28, tzinfo=timezone.utc)
    for i in range(8):
        stamp = now - timedelta(days=8-i)
        (folder / ("hub-database-" + stamp.strftime("%Y%m%d") + ".db")).write_bytes(b"older")
    connection.execute("INSERT INTO messages VALUES ('uncommitted')")
    try:
        result = backup.daily_backup(database, folder, status, now=now)
    finally:
        connection.rollback()
        connection.close()
    assert result["scope"] == "database_only" and result["verified"]
    target = folder / result["filename"]
    restored = sqlite3.connect(target)
    assert restored.execute("SELECT body FROM messages").fetchall() == [("committed",)]
    restored.close()
    assert result["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
    assert len(list(folder.glob("hub-database-*.db"))) == 7
    assert unrelated.read_bytes() == b"preserve"
    assert json.loads(status.read_text()) == result


def test_failed_backup_preserves_previous_copy_status_and_retention(tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    source.write_bytes(b"source")
    folder = tmp_path / "daily"
    folder.mkdir()
    now = datetime(2026, 11, 28, tzinfo=timezone.utc)
    existing = folder / "hub-database-20261128.db"
    existing.write_bytes(b"previous verified copy")
    status = tmp_path / "status.json"
    status.write_text('{"verified":true}')
    def corrupt(source_path, target_path):
        target_path.write_bytes(b"broken database")
    monkeypatch.setattr(backup, "_online_database_backup", corrupt)
    with pytest.raises(sqlite3.DatabaseError):
        backup.daily_backup(source, folder, status, now=now)
    assert existing.read_bytes() == b"previous verified copy"
    assert status.read_text() == '{"verified":true}'
    assert not list(folder.glob("*.tmp"))
