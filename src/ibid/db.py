import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS families (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    box_folder_id TEXT,
    pinecone_ns TEXT,
    public INTEGER NOT NULL DEFAULT 0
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
    voice_hint TEXT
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
    created_call_id INTEGER REFERENCES calls(id)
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
    first_seen_call_id INTEGER REFERENCES calls(id)
);
CREATE TABLE IF NOT EXISTS disagreements (
    id INTEGER PRIMARY KEY,
    story_a INTEGER NOT NULL REFERENCES stories(id),
    story_b INTEGER REFERENCES stories(id),
    field TEXT NOT NULL,
    version_a TEXT,
    version_b TEXT,
    p REAL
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
    status TEXT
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
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    payload_json TEXT,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    run_after TEXT,
    error TEXT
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


def migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    have = {r[1] for r in conn.execute("PRAGMA table_info(reviews)")}
    for name, decl in REVIEW_LINK_COLUMNS.items():
        if name not in have:
            conn.execute(f"ALTER TABLE reviews ADD COLUMN {name} {decl}")
