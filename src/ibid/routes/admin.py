"""Admin only (any other caller gets a 404): what Ibid set aside or would not overwrite, and filing a parked
call under a narrator the operator chooses."""

import json
import sqlite3
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ibid import boxsync, db, dbwriter, jobs
from ibid.pipeline import ingest
from ibid.pipeline.publishing import BOOK_BLOCKED_PREFIX, CHAPTER_BLOCKED_PREFIX
from ibid.pipeline.rows import load_family, parked_calls, parked_for_key, parked_key, unparked_key
from ibid.routes import NO_STORE, ctx_of, error, json_object
from ibid.routes.families import is_admin, not_found, ok
from ibid.voice.calls import UNCERTAIN_PREFIX

router = APIRouter()


def _prefixed(conn: sqlite3.Connection, prefix: str) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT key, value FROM kv WHERE substr(key, 1, ?) = ? ORDER BY key", (len(prefix), prefix)
    ).fetchall()
    return [(str(r[0])[len(prefix) :], str(r[1] or "")) for r in rows]


def _slugs(conn: sqlite3.Connection) -> dict[int, str]:
    return {int(r[0]): str(r[1]) for r in conn.execute("SELECT id, slug FROM families")}


@router.get("/api/admin/notes")
async def notes(request: Request) -> Response:
    """Parked calls, chapters and books Ibid would not overwrite, outbound calls that may have rung, and the
    notes each family sees at the end of its review.md."""
    if not is_admin(request):
        return not_found()
    conn = ctx_of(request).conn
    slugs = _slugs(conn)
    parked = [
        {
            "conv_id": p.conv_id,
            "reason": p.reason,
            "kind": p.kind,
            "family": slugs.get(p.family_id) if p.family_id is not None else None,
            "narrator_id": p.narrator_id,
            "started_at": p.started_at,
            "direction": p.direction,
        }
        for p in parked_calls(conn)
    ]
    chapters: list[dict[str, Any]] = []
    for story, reason in _prefixed(conn, CHAPTER_BLOCKED_PREFIX):
        row = conn.execute("SELECT family_id, title FROM stories WHERE id=?", (int(story),)).fetchone() if story.isdigit() else None
        chapters.append(
            {
                "story_id": int(story) if story.isdigit() else story,
                "family": None if row is None else slugs.get(int(row["family_id"])),
                "title": None if row is None else row["title"],
                "reason": reason,
            }
        )
    books = [
        {"family": slugs.get(int(fid)) if fid.isdigit() else None, "reason": reason}
        for fid, reason in _prefixed(conn, BOOK_BLOCKED_PREFIX)
    ]
    uncertain: list[dict[str, Any]] = []
    for nid, raw in _prefixed(conn, UNCERTAIN_PREFIX):
        try:
            data = json.loads(raw)
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        row = conn.execute("SELECT family_id FROM narrators WHERE id=?", (int(nid),)).fetchone() if nid.isdigit() else None
        uncertain.append(
            {
                "narrator_id": int(nid) if nid.isdigit() else nid,
                "family": None if row is None else slugs.get(int(row[0])),
                "at": data.get("at"),
                "error": data.get("error"),
            }
        )
    family_notes = {}
    for fid, slug in sorted(slugs.items()):
        found = boxsync.family_notes(conn, load_family(conn, fid))
        if found:
            family_notes[slug] = found
    return ok(
        {
            "parked_calls": parked,
            "blocked_chapters": sorted(chapters, key=lambda c: str(c["story_id"]).zfill(20)),
            "blocked_books": books,
            "uncertain_outbound": uncertain,
            "family_notes": family_notes,
        }
    )


@router.post("/api/admin/calls/{conv_id}/unpark")
async def unpark(request: Request, conv_id: str) -> Response:
    """File a parked call under the narrator in the body ({"narrator_id": <id>}): the ingest job runs as for
    any call, with that narrator and without the caller-ID or identity checks."""
    if not is_admin(request):
        return not_found()
    ctx = ctx_of(request)
    body = await json_object(request)
    chosen = None if body is None else body.get("narrator_id")
    if not isinstance(chosen, int) or isinstance(chosen, bool):
        return error(400, 'expected a JSON object {"narrator_id": <id>}')
    if not ingest.is_safe_id(conv_id):
        return error(400, "unexpected conversation id")

    def write(conn: sqlite3.Connection) -> tuple[int, str]:
        with db.transaction(conn):
            call = conn.execute("SELECT id, status FROM calls WHERE el_conversation_id=?", (conv_id,)).fetchone()
            if call is None:
                return 404, "no such call"
            if call["status"] != ingest.PARKED:
                return 409, f"the call is {call['status']}, not parked"
            if conn.execute("SELECT 1 FROM narrators WHERE id=?", (chosen,)).fetchone() is None:
                return 400, "no such narrator"
            conn.execute(
                "UPDATE calls SET narrator_id=?, status=? WHERE id=?", (chosen, ingest.UNPARKED, call["id"])
            )
            for key in (parked_key(conv_id), parked_for_key(conv_id)):
                db.kv_delete(conn, key)
            db.kv_set(conn, unparked_key(conv_id), str(chosen))
            job = jobs.enqueue(
                conn, jobs.INGEST, {"conv_id": conv_id, "narrator_id": chosen}, dedupe_key=f"ingest:{conv_id}"
            )
            return 202, str(job)

    status, detail = await dbwriter.write(ctx.writer, ctx.conn, write)
    if status != 202:
        return error(status, detail)
    return JSONResponse(
        {"conv_id": conv_id, "narrator_id": chosen, "job_id": int(detail)}, status_code=202, headers=NO_STORE
    )
