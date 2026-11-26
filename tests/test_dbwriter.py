import sqlite3
import threading
from pathlib import Path

import pytest

from ibid import db
from ibid.dbwriter import Writer


async def test_writer_uses_its_own_thread_and_connection(conn: sqlite3.Connection) -> None:
    writer = Writer.for_conn(conn)
    try:
        seen: list[tuple[int, sqlite3.Connection]] = []

        def write(c: sqlite3.Connection) -> int:
            seen.append((threading.get_ident(), c))
            db.kv_set(c, "k", "v")
            return 7

        assert await writer.run(write) == 7
        writer.submit(lambda c: db.kv_set(c, "k2", "v2"))
        await writer.flush()
        assert seen[0][0] != threading.get_ident() and seen[0][1] is not conn
        assert db.kv_get(conn, "k") == "v" and db.kv_get(conn, "k2") == "v2"
    finally:
        writer.close()


async def test_writer_submit_failure_is_logged_not_raised(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    writer = Writer.for_conn(conn)
    try:
        writer.submit(lambda c: c.execute("INSERT INTO nowhere VALUES(1)"))
        await writer.flush()
        with pytest.raises(sqlite3.OperationalError):
            await writer.run(lambda c: c.execute("INSERT INTO nowhere VALUES(1)"))
        db.kv_set(conn, "after", "ok")
    finally:
        writer.close()
    assert any("background write failed" in r.message for r in caplog.records)


def test_writer_needs_a_file_database(tmp_path: Path) -> None:
    mem = sqlite3.connect(":memory:")
    with pytest.raises(ValueError):
        Writer.for_conn(mem)
    mem.close()
