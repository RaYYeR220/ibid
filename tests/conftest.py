import sqlite3
from pathlib import Path

import pytest

from ibid import db


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "ibid.db")
    db.migrate(c)
    yield c
    c.close()
