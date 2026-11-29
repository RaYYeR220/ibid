import json
import re
import sqlite3
from dataclasses import dataclass, fields
from typing import Any, Literal

from ibid.familyfile import HOUSEHOLD_RELATION
from ibid.models import Claim, Family, Narrator, Story


def _row(conn: sqlite3.Connection, table: str, row_id: int) -> sqlite3.Row:
    row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone()
    if row is None:
        raise LookupError(f"{table} {row_id} not found")
    return row


def _known(cls: type, row: sqlite3.Row) -> dict[str, Any]:
    names = {f.name for f in fields(cls)}
    return {k: row[k] for k in row.keys() if k in names}


GUESTBOOK_SLUG = "guestbook"


def guestbook_id(conn: sqlite3.Connection) -> int | None:
    """The family every guest call is filed under (slug 'guestbook'); None when it has not been created."""
    row = conn.execute("SELECT id FROM families WHERE slug=?", (GUESTBOOK_SLUG,)).fetchone()
    return None if row is None else int(row[0])


def is_guestbook(family: Family) -> bool:
    return family.slug == GUESTBOOK_SLUG


def load_family(conn: sqlite3.Connection, family_id: int) -> Family:
    r = _row(conn, "families", family_id)
    return Family(
        r["id"], r["slug"], r["name"], r["box_folder_id"], r["pinecone_ns"], bool(r["public"]), r["label"],
        r["home_place"],
    )


def load_narrator(conn: sqlite3.Connection, narrator_id: int) -> Narrator:
    return Narrator(**_known(Narrator, _row(conn, "narrators", narrator_id)))


def load_story(conn: sqlite3.Connection, story_id: int) -> Story:
    return Story(**_known(Story, _row(conn, "stories", story_id)))


def load_claim(conn: sqlite3.Connection, claim_id: int) -> Claim:
    return Claim(**_known(Claim, _row(conn, "claims", claim_id)))


def phone_key(number: str | None) -> str:
    """A phone number reduced to digits and '+', the form caller-ID matching compares."""
    return re.sub(r"[^\d+]", "", number or "")


DENIED_PREFIX = "phone.denied:"
PAUSED_PREFIX = "phone.paused:"
UNCONFIRMED_PREFIX = "phone.unconfirmed:"


def denied_key(narrator_id: int) -> str:
    """kv note: the person who answered Ibid's call to this narrator's number said they were someone else."""
    return f"{DENIED_PREFIX}{narrator_id}"


def paused_key(narrator_id: int) -> str:
    """kv: Ibid stopped calling this narrator after identity calls that never confirmed the number."""
    return f"{PAUSED_PREFIX}{narrator_id}"


def unconfirmed_key(narrator_id: int) -> str:
    """kv: the identity calls in a row to this narrator's number that ended neither confirmed nor denied."""
    return f"{UNCONFIRMED_PREFIX}{narrator_id}"


PARKED_PREFIX = "call.parked:"
PARKED_FOR_PREFIX = "call.parked_for:"
UNPARKED_PREFIX = "call.unparked:"


def parked_key(conv_id: str) -> str:
    """kv: why a call was set aside (parked) instead of being filed under a narrator."""
    return f"{PARKED_PREFIX}{conv_id}"


def parked_for_key(conv_id: str) -> str:
    """kv: whose a parked call may be (family and narrator when known, and what kind of park), as JSON."""
    return f"{PARKED_FOR_PREFIX}{conv_id}"


def unparked_key(conv_id: str) -> str:
    """kv: the narrator the operator filed a parked call under; ingest then skips the identity check."""
    return f"{UNPARKED_PREFIX}{conv_id}"


@dataclass(frozen=True)
class Parked:
    conv_id: str
    reason: str
    kind: str | None = None
    family_id: int | None = None
    narrator_id: int | None = None
    started_at: str | None = None
    direction: str | None = None


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parked_calls(conn: sqlite3.Connection) -> list[Parked]:
    """Every call set aside and not filed yet, oldest key first."""
    out: list[Parked] = []
    rows = conn.execute("SELECT key, value FROM kv WHERE substr(key, 1, ?) = ? ORDER BY key", (len(PARKED_PREFIX), PARKED_PREFIX))
    for r in rows.fetchall():
        conv_id = str(r[0])[len(PARKED_PREFIX) :]
        raw = conn.execute("SELECT value FROM kv WHERE key=?", (parked_for_key(conv_id),)).fetchone()
        try:
            meta = json.loads(raw[0]) if raw is not None and raw[0] else {}
        except ValueError:
            meta = {}
        meta = meta if isinstance(meta, dict) else {}
        call = conn.execute(
            "SELECT started_at, direction FROM calls WHERE el_conversation_id=?", (conv_id,)
        ).fetchone()
        kind = meta.get("kind")
        out.append(
            Parked(
                conv_id,
                str(r[1] or ""),
                kind if isinstance(kind, str) else None,
                _int(meta.get("family_id")),
                _int(meta.get("narrator_id")),
                None if call is None else call[0],
                None if call is None else call[1],
            )
        )
    return out


@dataclass(frozen=True)
class PhoneMatch:
    """Whose number a caller has. narrator: one narrator with a verified number; shared: several narrators
    of one family share it (verified); unverified: nobody has confirmed the number on a call Ibid placed;
    families: narrators in more than one family hold it; none: nobody holds it."""

    kind: Literal["none", "narrator", "shared", "unverified", "families"]
    narrator_id: int | None = None
    family_id: int | None = None
    families: int = 0


def match_phone(conn: sqlite3.Connection, number: str | None) -> PhoneMatch:
    """Whose number this is. Narrators in the guestbook never count: nobody is phoned from it and its
    family.md is not read, so a number left on such a row is stale and must not name anyone."""
    phone = phone_key(number)
    if not phone:
        return PhoneMatch("none")
    rows = conn.execute(
        "SELECT n.id, n.family_id, n.phone_e164, n.phone_verified_at FROM narrators n JOIN families f ON f.id = n.family_id "
        "WHERE n.phone_e164 IS NOT NULL AND f.slug != ? ORDER BY n.id",
        (GUESTBOOK_SLUG,),
    ).fetchall()
    matches = [r for r in rows if phone_key(r["phone_e164"]) == phone]
    if not matches:
        return PhoneMatch("none")
    families = {int(r["family_id"]) for r in matches}
    if len(families) > 1:
        return PhoneMatch("families", families=len(families))
    family_id = families.pop()
    if not any(r["phone_verified_at"] for r in matches):
        return PhoneMatch("unverified", family_id=family_id)
    if len(matches) == 1:
        return PhoneMatch("narrator", narrator_id=int(matches[0]["id"]), family_id=family_id)
    return PhoneMatch("shared", family_id=family_id)


def household_id(conn: sqlite3.Connection, family_id: int) -> int | None:
    """The narrator standing for a family's shared line, if Ibid has created it."""
    row = conn.execute(
        "SELECT id FROM narrators WHERE family_id=? AND relation=? ORDER BY id LIMIT 1", (family_id, HOUSEHOLD_RELATION)
    ).fetchone()
    return None if row is None else int(row[0])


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
