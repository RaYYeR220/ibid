import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ibid import config, db

SPEC_TABLES = {
    "families", "narrators", "calls", "stories", "tellings", "details",
    "disagreements", "claims", "evidence", "footnotes", "decisions", "reviews",
    "questions", "box_files", "gateway_log", "jobs", "kv",
}


def test_migrate_creates_all_tables(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    assert {r["name"] for r in rows} == SPEC_TABLES


def test_migrate_is_idempotent(conn: sqlite3.Connection) -> None:
    db.migrate(conn)


def test_conversation_id_unique(conn: sqlite3.Connection) -> None:
    sql = "INSERT INTO calls(el_conversation_id, direction, status) VALUES (?, 'inbound', 'done')"
    conn.execute(sql, ("conv_1",))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, ("conv_1",))


def test_connect_pragmas(conn: sqlite3.Connection) -> None:
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_thresholds_defaults() -> None:
    t = config.Thresholds()
    assert t.retell_auto == 0.85
    assert t.retell_ask == 0.50
    assert t.two_versions == 0.80
    assert t.route_confidence == 0.60
    assert t.verdict_supports == 0.70
    assert t.verdict_contradicts == 0.85
    assert t.privacy_hold == 0.50
    assert t.wrap_up == 0.75


def test_settings_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IBID_THRESHOLDS__RETELL_AUTO", "0.9")
    monkeypatch.setenv("IBID_MODELS__BRAIN", "other-model")
    s = config.Settings()
    assert s.thresholds.retell_auto == 0.9
    assert s.models.brain == "other-model"
    assert s.models.extract == "gpt-oss:120b"
    assert s.models.write == "kimi-k3"
    assert s.pinecone_index == "ibid-stories"


def test_load_secrets_generates_and_persists(tmp_path: Path) -> None:
    first = config.load_secrets(tmp_path)
    for v in (first.llm, first.wake, first.admin, first.init):
        assert isinstance(v, str) and len(v) >= 32
    assert len({first.llm, first.wake, first.admin, first.init}) == 4
    assert config.load_secrets(tmp_path) == first


def test_load_secrets_fills_missing_key(tmp_path: Path) -> None:
    first = config.load_secrets(tmp_path)
    path = tmp_path / "secrets.json"
    data = json.loads(path.read_text())
    del data["wake"]
    path.write_text(json.dumps(data))
    second = config.load_secrets(tmp_path)
    assert second.llm == first.llm and second.admin == first.admin and second.init == first.init
    assert second.wake and second.wake != first.wake
    assert json.loads(path.read_text())["wake"] == second.wake


def test_load_secrets_first_boot_race_reads_the_winner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    winner = config.load_secrets(tmp_path)
    real = config._read_stored
    seen: list[Path] = []

    def racing(path: Path) -> dict[str, str] | None:
        seen.append(path)
        return None if len(seen) == 1 else real(path)

    monkeypatch.setattr(config, "_read_stored", racing)
    assert config.load_secrets(tmp_path) == winner
    assert len(seen) == 2
    assert [p.name for p in tmp_path.iterdir()] == ["secrets.json"]


def test_identity_thresholds_defaults() -> None:
    t = config.Thresholds()
    assert (t.identity_confirm, t.identity_wrong_number, t.identity_deny_max_confirm) == (0.85, 0.85, 0.50)


def test_narrator_phone_verified_column_on_old_db(tmp_path: Path) -> None:
    old = db.connect(tmp_path / "old.db")
    old.execute(
        "CREATE TABLE narrators (id INTEGER PRIMARY KEY, family_id INTEGER NOT NULL, name TEXT NOT NULL, "
        "relation TEXT, phone_e164 TEXT, tz TEXT, call_day INTEGER, call_hour INTEGER, voice_hint TEXT)"
    )
    old.execute("INSERT INTO narrators(id, family_id, name, phone_e164) VALUES(1, 1, 'Walt', '+15705550101')")
    db.migrate(old)
    db.migrate(old)
    row = old.execute("SELECT phone_e164, phone_verified_at FROM narrators WHERE id=1").fetchone()
    assert tuple(row) == ("+15705550101", None)
    old.close()


def test_kv_stamp_matches_sqlite_format(conn: sqlite3.Connection) -> None:
    db.kv_set(conn, "k", "v")
    stored = conn.execute("SELECT updated_at FROM kv WHERE key='k'").fetchone()[0]
    stamp = db.kv_stamp(datetime(2026, 11, 26, 12, 0, 5, 123456, tzinfo=UTC))
    assert stamp == "2026-11-26T12:00:05.123Z" and len(stamp) == len(stored)


def test_load_secrets_atomic_no_temp_left(tmp_path: Path) -> None:
    config.load_secrets(tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["secrets.json"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes only")
def test_load_secrets_mode_0600(tmp_path: Path) -> None:
    config.load_secrets(tmp_path)
    assert (tmp_path / "secrets.json").stat().st_mode & 0o777 == 0o600


def test_reviews_link_columns_on_fresh_and_old_db(conn: sqlite3.Connection, tmp_path: Path) -> None:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(reviews)")}
    assert {"telling_id", "candidate_story_id"} <= cols
    old = db.connect(tmp_path / "old.db")
    old.execute(
        "CREATE TABLE reviews (id INTEGER PRIMARY KEY, decision_id INTEGER, prompt TEXT NOT NULL, "
        "box_line_key TEXT, status TEXT NOT NULL DEFAULT 'open', resolved_at TEXT)"
    )
    db.migrate(old)
    db.migrate(old)
    cols = {r["name"] for r in old.execute("PRAGMA table_info(reviews)")}
    assert {"telling_id", "candidate_story_id"} <= cols
    old.close()


def test_candidate_threshold_defaults() -> None:
    t = config.Thresholds()
    assert t.retell_candidate_min_score == 0.35
    assert t.retell_candidate_stories == 5


def test_pipeline_columns_on_old_db(tmp_path: Path) -> None:
    old = db.connect(tmp_path / "old.db")
    old.execute(
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload_json TEXT, "
        "status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0, run_after TEXT, error TEXT)"
    )
    old.execute("CREATE TABLE claims (id INTEGER PRIMARY KEY, story_id INTEGER NOT NULL, text TEXT NOT NULL, status TEXT)")
    old.execute(
        "CREATE TABLE disagreements (id INTEGER PRIMARY KEY, story_a INTEGER NOT NULL, story_b INTEGER, "
        "field TEXT NOT NULL, version_a TEXT, version_b TEXT, p REAL)"
    )
    old.execute(
        "CREATE TABLE stories (id INTEGER PRIMARY KEY, family_id INTEGER NOT NULL, title TEXT NOT NULL, "
        "summary TEXT, status TEXT NOT NULL DEFAULT 'active', created_call_id INTEGER)"
    )
    db.migrate(old)
    db.migrate(old)

    def cols(table: str) -> set[str]:
        return {r["name"] for r in old.execute(f"PRAGMA table_info({table})")}

    assert "dedupe_key" in cols("jobs")
    assert "error" in cols("claims")
    assert {"telling_a", "telling_b"} <= cols("disagreements")
    assert "merged_into" in cols("stories")
    indexes = {r["name"] for r in old.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"jobs_ready", "jobs_dedupe"} <= indexes
    old.close()


def test_transaction_rolls_back_and_kv_roundtrip(conn: sqlite3.Connection) -> None:
    db.kv_set(conn, "a", "1")
    db.kv_set(conn, "a", "2")
    assert db.kv_get(conn, "a") == "2"
    with pytest.raises(RuntimeError):
        with db.transaction(conn):
            db.kv_set(conn, "b", "x")
            raise RuntimeError("boom")
    assert db.kv_get(conn, "b") is None and not conn.in_transaction
    db.kv_delete(conn, "a")
    assert db.kv_get(conn, "a") is None


def test_details_source_column_on_fresh_and_old_db(conn: sqlite3.Connection, tmp_path: Path) -> None:
    conn.execute("INSERT INTO families(id, slug, name) VALUES(1, 'f', 'F')")
    conn.execute("INSERT INTO stories(id, family_id, title) VALUES(1, 1, 'S')")
    conn.execute("INSERT INTO details(story_id, text) VALUES(1, 'a')")
    conn.execute("INSERT INTO details(story_id, text, source) VALUES(1, 'b', 'family')")
    assert [r[0] for r in conn.execute("SELECT source FROM details ORDER BY id")] == ["agent", "family"]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO details(story_id, text, source) VALUES(1, 'c', 'someone')")
    old = db.connect(tmp_path / "old.db")
    old.execute(
        "CREATE TABLE details (id INTEGER PRIMARY KEY, story_id INTEGER NOT NULL, telling_id INTEGER, "
        "text TEXT NOT NULL, first_seen_call_id INTEGER)"
    )
    old.execute("INSERT INTO details(story_id, text) VALUES(1, 'old')")
    db.migrate(old)
    db.migrate(old)
    assert old.execute("SELECT source FROM details").fetchone()[0] == "agent"
    with pytest.raises(sqlite3.IntegrityError):
        old.execute("INSERT INTO details(story_id, text, source) VALUES(1, 'c', 'someone')")
    old.close()
