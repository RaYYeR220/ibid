import re
import sqlite3
from dataclasses import fields
from typing import Any

from ibid.models import Claim, Family, Narrator, Story


def _row(conn: sqlite3.Connection, table: str, row_id: int) -> sqlite3.Row:
    row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone()
    if row is None:
        raise LookupError(f"{table} {row_id} not found")
    return row


def _known(cls: type, row: sqlite3.Row) -> dict[str, Any]:
    names = {f.name for f in fields(cls)}
    return {k: row[k] for k in row.keys() if k in names}


def load_family(conn: sqlite3.Connection, family_id: int) -> Family:
    r = _row(conn, "families", family_id)
    return Family(r["id"], r["slug"], r["name"], r["box_folder_id"], r["pinecone_ns"], bool(r["public"]))


def load_narrator(conn: sqlite3.Connection, narrator_id: int) -> Narrator:
    return Narrator(**_known(Narrator, _row(conn, "narrators", narrator_id)))


def load_story(conn: sqlite3.Connection, story_id: int) -> Story:
    return Story(**_known(Story, _row(conn, "stories", story_id)))


def load_claim(conn: sqlite3.Connection, claim_id: int) -> Claim:
    return Claim(**_known(Claim, _row(conn, "claims", claim_id)))


def phone_key(number: str | None) -> str:
    """A phone number reduced to digits and '+', the form caller-ID matching compares."""
    return re.sub(r"[^\d+]", "", number or "")


def survivor(conn: sqlite3.Connection, story_id: int) -> int | None:
    """The story a merged story now lives on (following merged_into); None if missing or cyclic."""
    seen: set[int] = set()
    current = story_id
    while current not in seen:
        seen.add(current)
        row = conn.execute("SELECT status, merged_into FROM stories WHERE id=?", (current,)).fetchone()
        if row is None:
            return None
        if row["status"] != "merged":
            return current
        if row["merged_into"] is None:
            return None
        current = int(row["merged_into"])
    return None


def teller_name(conn: sqlite3.Connection, telling_id: int | None) -> str | None:
    if telling_id is None:
        return None
    row = conn.execute(
        "SELECT n.name FROM tellings t JOIN narrators n ON n.id = t.narrator_id WHERE t.id=?", (telling_id,)
    ).fetchone()
    return None if row is None else str(row[0])
