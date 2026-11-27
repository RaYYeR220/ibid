"""The demo family's database rows, created or updated in place (never duplicated)."""

import sqlite3

from demo.personas import Hallorans
from ibid import db

NS_GEN_KEY = "demo.pinecone_gen"


def generation(conn: sqlite3.Connection) -> int:
    """How many times the demo was reset (each reset gets its own memory namespace and Box folder)."""
    return int(db.kv_get(conn, NS_GEN_KEY) or 0)


def pinecone_ns(conn: sqlite3.Connection, slug: str) -> str:
    """Namespace for the family's memory; --reset moves to a fresh one so old vectors are never recalled."""
    gen = generation(conn)
    return slug if gen == 0 else f"{slug}-{gen}"


def ensure_family(conn: sqlite3.Connection, sheet: Hallorans) -> tuple[int, dict[str, int]]:
    """The public demo family and its narrators (no phone numbers). Returns (family id, narrator ids by key)."""
    spec = sheet.family
    ns = pinecone_ns(conn, spec.slug)
    with db.transaction(conn):
        row = conn.execute("SELECT id FROM families WHERE slug=?", (spec.slug,)).fetchone()
        if row is None:
            cur = conn.execute(
                "INSERT INTO families(slug, name, pinecone_ns, public, label) VALUES(?,?,?,?,?)",
                (spec.slug, spec.name, ns, int(spec.public), spec.label),
            )
            family_id = int(cur.lastrowid or 0)
        else:
            family_id = int(row["id"])
            conn.execute(
                "UPDATE families SET name=?, pinecone_ns=?, public=?, label=? WHERE id=?",
                (spec.name, ns, int(spec.public), spec.label, family_id),
            )
        ids: dict[str, int] = {}
        for n in sheet.narrators:
            found = conn.execute(
                "SELECT id FROM narrators WHERE family_id=? AND lower(name)=lower(?)", (family_id, n.name)
            ).fetchone()
            if found is None:
                cur = conn.execute(
                    "INSERT INTO narrators(family_id, name, relation) VALUES(?,?,?)",
                    (family_id, n.name, n.relation),
                )
                ids[n.key] = int(cur.lastrowid or 0)
            else:
                ids[n.key] = int(found["id"])
                conn.execute("UPDATE narrators SET relation=? WHERE id=?", (n.relation, ids[n.key]))
    return family_id, ids
