import asyncio
import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from ibid import db

log = logging.getLogger(__name__)

Write = Callable[[sqlite3.Connection], Any]


class Writer:
    """SQLite writes on one thread with its own connection, so an event loop never waits for a lock.

    Writes run one at a time in submission order; the connection is opened on the writer thread."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ibid-writer")
        self._conn: sqlite3.Connection | None = None
        self.closed = False

    @classmethod
    def for_conn(cls, conn: sqlite3.Connection) -> "Writer":
        for row in conn.execute("PRAGMA database_list"):
            if row[1] == "main" and row[2]:
                return cls(Path(row[2]))
        raise ValueError("a background writer needs a file-backed database")

    def _apply[T](self, fn: Callable[[sqlite3.Connection], T]) -> T:
        if self._conn is None:
            self._conn = db.connect(self.path)
        return fn(self._conn)

    def _apply_logged(self, fn: Write) -> None:
        try:
            self._apply(fn)
        except Exception:
            log.exception("background write failed")

    async def run[T](self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run fn on the writer thread and wait for its result without blocking the loop."""
        return await asyncio.get_running_loop().run_in_executor(self._pool, self._apply, fn)

    def submit(self, fn: Write) -> None:
        """Queue fn and return at once; a failure is logged, never raised."""
        try:
            self._pool.submit(self._apply_logged, fn)
        except RuntimeError:
            log.warning("background writer is closed; write dropped")

    async def flush(self) -> None:
        """Wait until every write submitted so far has finished (nothing to wait for once closed)."""
        if not self.closed:
            await self.run(lambda conn: None)

    def close(self) -> None:
        """Finish the queued writes, then close the connection. Blocks: call it off the loop."""
        self.closed = True

        def shut() -> None:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

        try:
            self._pool.submit(shut)
        except RuntimeError:
            return
        self._pool.shutdown(wait=True)


async def write[T](writer: Writer | None, conn: sqlite3.Connection, fn: Callable[[sqlite3.Connection], T]) -> T:
    """Through the writer when there is one (web process), else directly on conn (worker, tests)."""
    if writer is None:
        return fn(conn)
    return await writer.run(fn)
