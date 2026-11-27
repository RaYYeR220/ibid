"""Read API for the family archive. Anonymous viewers see only public families (the guestbook and the
fictional demo family); anything else is a 404 (never a 403) unless the request carries the admin bearer
secret. Reads only, on the loop connection."""

import sqlite3
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ibid.familyfile import RESERVED_RELATIONS
from ibid.pipeline.publishing import BOOK_NAME, book_key
from ibid.routes import NO_STORE, authorized, ctx_of, error

router = APIRouter()
BOX_FILE_URL = "https://app.box.com/file/{id}"
GUEST_NAME = "Guest"

SUBJECT_FAMILY = """
CASE {a}.subject_type
  WHEN 'family' THEN {a}.subject_id
  WHEN 'narrator' THEN (SELECT family_id FROM narrators WHERE id={a}.subject_id)
  WHEN 'story' THEN (SELECT family_id FROM stories WHERE id={a}.subject_id)
  WHEN 'claim' THEN (SELECT s.family_id FROM claims c JOIN stories s ON s.id=c.story_id WHERE c.id={a}.subject_id)
  WHEN 'call' THEN (SELECT n.family_id FROM calls c JOIN narrators n ON n.id=c.narrator_id WHERE c.id={a}.subject_id)
END
"""


def subject_family(alias: str) -> str:
    return SUBJECT_FAMILY.format(a=alias)


PRIVATE_SUBJECT = """(
  ({a}.subject_type='story' AND EXISTS (SELECT 1 FROM stories s WHERE s.id={a}.subject_id AND s.status != 'active'))
  OR ({a}.subject_type='claim' AND EXISTS (SELECT 1 FROM claims c JOIN stories s ON s.id=c.story_id
        WHERE c.id={a}.subject_id AND s.status != 'active'))
  OR ({a}.subject_type='call' AND EXISTS (SELECT 1 FROM tellings t JOIN stories s ON s.id=t.story_id
        WHERE t.call_id={a}.subject_id AND s.status != 'active'))
  OR ({a}.subject_type='review' AND EXISTS (SELECT 1 FROM reviews r
        LEFT JOIN tellings t ON t.id=r.telling_id LEFT JOIN stories ts ON ts.id=t.story_id
        LEFT JOIN stories cs ON cs.id=r.candidate_story_id
        WHERE r.id={a}.subject_id AND (ts.status != 'active' OR cs.status != 'active')))
)"""


def private_subject(alias: str) -> str:
    """SQL: the decision's subject is, or hangs off, a story that is not active (private, merged)."""
    return PRIVATE_SUBJECT.format(a=alias)


def is_admin(request: Request) -> bool:
    return authorized(request, ctx_of(request).secrets.admin)


def not_found() -> Response:
    return error(404, "not found")


def ok(body: Any) -> Response:
    return JSONResponse(body, headers=NO_STORE)


def visible_family(conn: sqlite3.Connection, slug: str, admin: bool) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute("SELECT * FROM families WHERE slug=?", (slug,)).fetchone()
    return row if row is not None and (admin or row["public"]) else None


def story_filter(admin: bool) -> str:
    return "s.status IN ('active','private')" if admin else "s.status='active'"


def open_reviews(conn: sqlite3.Connection, family_id: int, admin: bool) -> list[sqlite3.Row]:
    held = (
        ""
        if admin
        else " AND COALESCE(r.box_line_key, '') NOT LIKE 'privacy-%'"
        " AND (r.telling_id IS NULL OR ts.status='active')"
        " AND (r.candidate_story_id IS NULL OR cs.status='active')"
        f" AND (d.id IS NULL OR NOT {private_subject('d')})"
    )
    rows: list[sqlite3.Row] = conn.execute(
        "SELECT r.id, r.prompt, d.p, "
        "COALESCE(ts.family_id, cs.family_id, " + subject_family("d") + ") AS family_id "
        "FROM reviews r LEFT JOIN decisions d ON d.id=r.decision_id "
        "LEFT JOIN tellings t ON t.id=r.telling_id LEFT JOIN stories ts ON ts.id=t.story_id "
        "LEFT JOIN stories cs ON cs.id=r.candidate_story_id "
        "WHERE r.status='open'" + held + " ORDER BY r.id"
    ).fetchall()
    return [r for r in rows if r["family_id"] == family_id]


@router.get("/api/families/{slug}")
async def family(request: Request, slug: str) -> Response:
    ctx = ctx_of(request)
    admin = is_admin(request)
    conn = ctx.conn
    fam = visible_family(conn, slug, admin)
    if fam is None:
        return not_found()
    fid = int(fam["id"])
    stand_ins = "" if admin else " AND lower(COALESCE(relation, '')) NOT IN (?, ?)"
    narrators = conn.execute(
        f"SELECT id, name, relation, call_day, call_hour, tz FROM narrators WHERE family_id=?{stand_ins} ORDER BY id",
        (fid,) if admin else (fid, *sorted(RESERVED_RELATIONS)),
    ).fetchall()
    stories = story_filter(admin)
    counts = conn.execute(
        f"SELECT (SELECT COUNT(*) FROM stories s WHERE s.family_id=? AND {stories}) AS stories, "
        f"(SELECT COUNT(*) FROM tellings t JOIN stories s ON s.id=t.story_id WHERE s.family_id=? AND {stories}) AS tellings, "
        f"(SELECT COUNT(*) FROM footnotes f JOIN claims c ON c.id=f.claim_id JOIN stories s ON s.id=c.story_id "
        f"WHERE s.family_id=? AND {stories}) AS footnotes",
        (fid, fid, fid),
    ).fetchone()
    book = conn.execute("SELECT box_id FROM box_files WHERE path=?", (book_key(fid, BOOK_NAME),)).fetchone()
    return ok(
        {
            "family": {"slug": fam["slug"], "name": fam["name"], "public": bool(fam["public"]), "label": fam["label"]},
            "narrators": [dict(n) for n in narrators],
            "counts": {
                "stories": counts["stories"],
                "tellings": counts["tellings"],
                "footnotes": counts["footnotes"],
                "open_reviews": len(open_reviews(conn, fid, admin)),
            },
            "book": None
            if book is None or not book["box_id"]
            else {"name": BOOK_NAME, "url": BOX_FILE_URL.format(id=book["box_id"])},
        }
    )


@router.get("/api/families/{slug}/stories")
async def stories(request: Request, slug: str) -> Response:
    ctx = ctx_of(request)
    admin = is_admin(request)
    fam = visible_family(ctx.conn, slug, admin)
    if fam is None:
        return not_found()
    rows = ctx.conn.execute(
        "SELECT s.id, s.title, s.status, "
        "(SELECT COUNT(*) FROM tellings t WHERE t.story_id=s.id) AS tellings, "
        "(SELECT COUNT(*) FROM footnotes f JOIN claims c ON c.id=f.claim_id WHERE c.story_id=s.id) AS footnotes, "
        "(SELECT MAX(c.started_at) FROM tellings t JOIN calls c ON c.id=t.call_id WHERE t.story_id=s.id) AS last_told "
        f"FROM stories s WHERE s.family_id=? AND {story_filter(admin)} ORDER BY s.id",
        (fam["id"],),
    ).fetchall()
    out = []
    for r in rows:
        names = ctx.conn.execute(
            "SELECT DISTINCT COALESCE(n.name, ?) AS name FROM tellings t LEFT JOIN narrators n ON n.id=t.narrator_id "
            "WHERE t.story_id=? ORDER BY 1",
            (GUEST_NAME, r["id"]),
        ).fetchall()
        out.append({**dict(r), "narrators": [n["name"] for n in names]})
    return ok(out)


@router.get("/api/stories/{story_id}")
async def story(request: Request, story_id: int) -> Response:
    ctx = ctx_of(request)
    admin = is_admin(request)
    conn = ctx.conn
    s = conn.execute(
        "SELECT s.id, s.family_id, s.title, s.summary, s.status, f.slug, f.public FROM stories s "
        "JOIN families f ON f.id=s.family_id WHERE s.id=?",
        (story_id,),
    ).fetchone()
    if s is None or s["status"] == "merged" or not (admin or (s["public"] and s["status"] == "active")):
        return not_found()
    tellings = conn.execute(
        "SELECT t.id, COALESCE(n.name, ?) AS narrator, c.started_at AS call_date, t.text, t.call_id "
        "FROM tellings t LEFT JOIN narrators n ON n.id=t.narrator_id LEFT JOIN calls c ON c.id=t.call_id "
        "WHERE t.story_id=? ORDER BY t.id",
        (GUEST_NAME, story_id),
    ).fetchall()
    details = conn.execute(
        "SELECT id, text, source FROM details WHERE story_id=? ORDER BY id", (story_id,)
    ).fetchall()
    claims = conn.execute(
        "SELECT id, text, kind, route, route_p, status FROM claims WHERE story_id=? ORDER BY id", (story_id,)
    ).fetchall()
    claim_ids = [int(c["id"]) for c in claims]
    marks = ",".join("?" * len(claim_ids))
    evidence: dict[int, list[dict[str, Any]]] = {}
    footnotes: list[dict[str, Any]] = []
    if claim_ids:
        for e in conn.execute(
            "SELECT id, claim_id, source, title, url, published, excerpt FROM evidence "
            f"WHERE claim_id IN ({marks}) ORDER BY id",
            claim_ids,
        ):
            evidence.setdefault(e["claim_id"], []).append(
                {k: e[k] for k in ("id", "source", "title", "url", "published", "excerpt")}
            )
        footnotes = [
            dict(f)
            for f in conn.execute(
                f"SELECT id, claim_id, verdict, p, text FROM footnotes WHERE claim_id IN ({marks}) ORDER BY id",
                claim_ids,
            )
        ]
    both_public = (
        ""
        if admin
        else " AND (x.story_b IS NULL OR EXISTS (SELECT 1 FROM stories b JOIN families bf ON bf.id=b.family_id "
        "WHERE b.id=x.story_b AND b.status='active' AND bf.public=1))"
        " AND EXISTS (SELECT 1 FROM stories a JOIN families af ON af.id=a.family_id "
        "WHERE a.id=x.story_a AND a.status='active' AND af.public=1)"
    )
    disagreements = conn.execute(
        "SELECT x.id, x.story_a, x.story_b, x.field, x.version_a, x.version_b, x.p FROM disagreements x "
        f"WHERE (x.story_a=? OR x.story_b=?){both_public} ORDER BY x.id",
        (story_id, story_id),
    ).fetchall()
    call_ids = sorted({int(t["call_id"]) for t in tellings if t["call_id"] is not None})
    subjects = [("story", story_id)] + [("claim", i) for i in claim_ids] + [("call", i) for i in call_ids]
    clause = " OR ".join("(subject_type=? AND subject_id=?)" for _ in subjects)
    hide = "" if admin else f" AND NOT {private_subject('decisions')}"
    decisions = conn.execute(
        f"SELECT id, kind, p, confidence, action FROM decisions WHERE ({clause}){hide} ORDER BY id",
        [v for pair in subjects for v in pair],
    ).fetchall()
    return ok(
        {
            "id": s["id"],
            "family": s["slug"],
            "title": s["title"],
            "summary": s["summary"],
            "status": s["status"],
            "tellings": [{k: t[k] for k in ("id", "narrator", "call_date", "text")} for t in tellings],
            "details": [dict(d) for d in details],
            "claims": [{**dict(c), "evidence": evidence.get(int(c["id"]), [])} for c in claims],
            "footnotes": footnotes,
            "disagreements": [dict(d) for d in disagreements],
            "decisions": [dict(d) for d in decisions],
        }
    )


@router.get("/api/reviews")
async def reviews(request: Request, family: str | None = None) -> Response:
    ctx = ctx_of(request)
    admin = is_admin(request)
    if family is None:
        rows = ctx.conn.execute("SELECT * FROM families" + ("" if admin else " WHERE public=1")).fetchall()
    else:
        found = visible_family(ctx.conn, family, admin)
        if found is None:
            return not_found()
        rows = [found]
    out: list[dict[str, Any]] = []
    for fam in rows:
        out += [
            {"id": r["id"], "family": fam["slug"], "prompt": r["prompt"], "p": r["p"]}
            for r in open_reviews(ctx.conn, int(fam["id"]), admin)
        ]
    return ok(sorted(out, key=lambda r: int(r["id"])))
