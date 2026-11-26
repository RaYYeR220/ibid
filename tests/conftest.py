import sqlite3
from pathlib import Path

import pytest

from ibid import db
from ibid.context import Ctx
from tests.fakes import FakeClock, make_ctx


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "ibid.db")
    db.migrate(c)
    yield c
    c.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def ctx(conn: sqlite3.Connection, tmp_path: Path, clock: FakeClock) -> Ctx:
    return make_ctx(conn, tmp_path / "data", clock)


JUNE_FLOOD = (
    "In August 1955 the creek took the bridge and I stood on the hill with Walt watching "
    "the Henry house go down the water while the rain kept coming all afternoon."
)


@pytest.fixture
def halloran(conn: sqlite3.Connection) -> dict[str, int]:
    """Family 1 (Box folder "0"), narrators Walt (1) and June (2), June's story 10 with telling 5."""
    conn.execute(
        "INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns, public) "
        "VALUES(1, 'halloran', 'Halloran', '0', 'halloran', 0)"
    )
    conn.execute(
        "INSERT INTO narrators(id, family_id, name, relation, phone_e164) VALUES"
        "(1, 1, 'Walt', 'grandfather', '+15705550101'), (2, 1, 'June', 'grandmother', '+15705550102')"
    )
    conn.execute(
        "INSERT INTO calls(id, narrator_id, el_conversation_id, direction, status) "
        "VALUES(1, 2, 'conv_old', 'outbound', 'ingested')"
    )
    conn.execute(
        "INSERT INTO stories(id, family_id, title, status, created_call_id) VALUES(10, 1, 'The ''55 flood', 'active', 1)"
    )
    conn.execute(
        "INSERT INTO tellings(id, story_id, call_id, narrator_id, text, start_s, end_s) VALUES(5, 10, 1, 2, ?, 0, 30)",
        (JUNE_FLOOD,),
    )
    return {"family": 1, "walt": 1, "june": 2, "story": 10, "telling": 5}
