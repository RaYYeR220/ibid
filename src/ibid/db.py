import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS families (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    box_folder_id TEXT,
    pinecone_ns TEXT,
    public INTEGER NOT NULL DEFAULT 0,
    label TEXT,
    home_place TEXT
);
CREATE TABLE IF NOT EXISTS narrators (
    id INTEGER PRIMARY KEY,
    family_id INTEGER NOT NULL REFERENCES families(id),
    name TEXT NOT NULL,
    relation TEXT,
    phone_e164 TEXT,
    tz TEXT,
    call_day INTEGER,
    call_hour INTEGER,
    voice_hint TEXT,
    phone_verified_at TEXT
);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    narrator_id INTEGER REFERENCES narrators(id),
    el_conversation_id TEXT UNIQUE,
    direction TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT,
    ended_at TEXT,
    transcript_path TEXT,
    audio_path TEXT
);
CREATE TABLE IF NOT EXISTS stories (
    id INTEGER PRIMARY KEY,
    family_id INTEGER NOT NULL REFERENCES families(id),
    title TEXT NOT NULL,
    summary TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','private','merged')),
    created_call_id INTEGER REFERENCES calls(id),
    merged_into INTEGER REFERENCES stories(id)
);
CREATE TABLE IF NOT EXISTS tellings (
    id INTEGER PRIMARY KEY,
    story_id INTEGER NOT NULL REFERENCES stories(id),
    call_id INTEGER REFERENCES calls(id),
    narrator_id INTEGER REFERENCES narrators(id),
    text TEXT NOT NULL,
    start_s REAL,
    end_s REAL
);
CREATE TABLE IF NOT EXISTS details (
    id INTEGER PRIMARY KEY,
    story_id INTEGER NOT NULL REFERENCES stories(id),
    telling_id INTEGER REFERENCES tellings(id),
    text TEXT NOT NULL,
    first_seen_call_id INTEGER REFERENCES calls(id),
    source TEXT NOT NULL DEFAULT 'agent' CHECK (source IN ('agent','family'))
);
CREATE TABLE IF NOT EXISTS disagreements (
    id INTEGER PRIMARY KEY,
    story_a INTEGER NOT NULL REFERENCES stories(id),
    story_b INTEGER REFERENCES stories(id),
    field TEXT NOT NULL,
    version_a TEXT,
    version_b TEXT,
    p REAL,
    telling_a INTEGER REFERENCES tellings(id),
    telling_b INTEGER REFERENCES tellings(id)
);
CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY,
    story_id INTEGER NOT NULL REFERENCES stories(id),
    telling_id INTEGER REFERENCES tellings(id),
    text TEXT NOT NULL,
    kind TEXT CHECK (kind IN ('weather','newspaper','web','place','price')),
    when_text TEXT,
    where_text TEXT,
    route TEXT,
    route_p REAL,
    status TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY,
    claim_id INTEGER NOT NULL REFERENCES claims(id),
    source TEXT NOT NULL,
    url TEXT,
    title TEXT,
    published TEXT,
    excerpt TEXT,
    image_path TEXT,
    raw_json TEXT
);
CREATE TABLE IF NOT EXISTS footnotes (
    id INTEGER PRIMARY KEY,
    claim_id INTEGER NOT NULL REFERENCES claims(id),
    evidence_id INTEGER REFERENCES evidence(id),
    verdict TEXT NOT NULL CHECK (verdict IN ('supports','contradicts','context')),
    p REAL,
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    subject_type TEXT,
    subject_id INTEGER,
    request_json TEXT,
    response_json TEXT,
    p REAL,
    confidence REAL,
    action TEXT CHECK (action IN ('auto','ask','skip','hold')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY,
    decision_id INTEGER REFERENCES decisions(id),
    prompt TEXT NOT NULL,
    box_line_key TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','yes','no')),
    resolved_at TEXT,
    telling_id INTEGER REFERENCES tellings(id),
    candidate_story_id INTEGER REFERENCES stories(id)
);
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY,
    narrator_id INTEGER REFERENCES narrators(id),
    text TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('family','agent')),
    asked_call_id INTEGER REFERENCES calls(id)
);
CREATE TABLE IF NOT EXISTS box_files (
    path TEXT PRIMARY KEY,
    box_id TEXT,
    etag TEXT,
    sha1 TEXT,
    last_seen_text_hash TEXT,
    synced_at TEXT
);
CREATE TABLE IF NOT EXISTS gateway_log (
    id INTEGER PRIMARY KEY,
    provider TEXT NOT NULL,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    status INTEGER,
    ms INTEGER,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    family_id INTEGER
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    payload_json TEXT,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    run_after TEXT,
    error TEXT,
    dedupe_key TEXT
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT
);
"""


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


REVIEW_LINK_COLUMNS = {
    "telling_id": "INTEGER REFERENCES tellings(id)",
    "candidate_story_id": "INTEGER REFERENCES stories(id)",
}
ADDED_COLUMNS: dict[str, dict[str, str]] = {
    "reviews": REVIEW_LINK_COLUMNS,
    "stories": {"merged_into": "INTEGER REFERENCES stories(id)"},
    "disagreements": {
        "telling_a": "INTEGER REFERENCES tellings(id)",
        "telling_b": "INTEGER REFERENCES tellings(id)",
    },
    "claims": {"error": "TEXT"},
    "families": {"label": "TEXT", "home_place": "TEXT"},
    "details": {"source": "TEXT NOT NULL DEFAULT 'agent' CHECK (source IN ('agent','family'))"},
    "jobs": {"dedupe_key": "TEXT"},
    "narrators": {"phone_verified_at": "TEXT"},
    "gateway_log": {"family_id": "INTEGER"},
}
INDEXES = """
CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(status, run_after);
CREATE INDEX IF NOT EXISTS jobs_dedupe ON jobs(kind, dedupe_key, status);
"""


def add_column(conn: sqlite3.Connection, table: str, name: str, decl: str) -> None:
    """ALTER TABLE ... ADD COLUMN, where a column another process added a moment ago is not an error."""
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise


def migrate(conn: sqlite3.Connection) -> None:
    """Create what is missing. A fresh database gets every column from SCHEMA; ADDED_COLUMNS brings an older
    one up to the same shape (the web app and the worker may both run this at start)."""
    conn.executescript(SCHEMA)
    for table, columns in ADDED_COLUMNS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns.items():
            if name not in have:
                add_column(conn, table, name, decl)
    conn.executescript(INDEXES)


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE .. COMMIT on an autocommit connection; joins an already open transaction."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def kv_stamp(when: datetime) -> str:
    """A time in the form kv.updated_at is stored in (strftime('%Y-%m-%dT%H:%M:%fZ')), so the two compare as text."""
    utc = when.astimezone(UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def kv_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return None if row is None else row[0]


def kv_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now')) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value),
    )


def kv_delete(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM kv WHERE key=?", (key,))
