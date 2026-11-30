"""Lightweight concurrency smoke (SQLite) - verifies WAL/integrity under parallel writes."""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path


def test_sqlite_concurrent_writes_wal(tmp_path: Path) -> None:
    db = tmp_path / "concurrent.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, v INTEGER)")
    conn.commit()
    conn.close()

    errors: list[Exception] = []

    def worker(offset: int) -> None:
        try:
            c = sqlite3.connect(db, timeout=10)
            c.execute("PRAGMA journal_mode=WAL")
            for i in range(50):
                c.execute("INSERT INTO items(v) VALUES (?)", (offset + i,))
                c.commit()
            c.close()
        except Exception as e:  # noqa: BLE001 - test records failures
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n * 1000,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    c = sqlite3.connect(db)
    count = c.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    integrity = c.execute("PRAGMA integrity_check").fetchone()[0]
    c.close()
    assert count == 400
    assert integrity == "ok"
