"""Post-call ingest: who was on the call, then stories, details, claims and reviews from the transcript.

Who was on the call comes from a token Ibid signed, else from caller ID, else the caller is a guest of the
guestbook family (slug 'guestbook', never another public family). Caller ID only counts for numbers a narrator confirmed: a number in family.md starts
unverified, and becomes verified only when Ibid placed a call to it for that narrator and Jev, reading the
whole call, judges that the person who answered confirmed being that narrator (confirm_identity p >=
identity_confirm). The number is dropped only on a clear wrong number: someone said the narrator cannot be
reached there (wrong_number p >= identity_wrong_number) and nobody confirmed being them (confirm_identity p <
identity_deny_max_confirm). Then the number is cleared, the call is parked (its files kept for the operator,
never ingested) and the family gets a note. A spouse or carer answering, voicemail, or a puzzled "who?" is
not a wrong number. Everything else leaves the number unverified and the call is ingested normally: Ibid
itself dialled that number for that narrator at the family's request, so what was said belongs to that
family's archive. An inbound call from an unverified number is parked, never filed in the guestbook.
After identity_attempts such calls in a row to the same number with no result (voicemail every week), Ibid
pauses that narrator until the family edits their line in family.md.

Honest limit: verification confirms the name, not the family. Someone who answers "yes, this is Walt" at
the number the family gave proves they answer to that name there, not that they are the family's Walt.
"""

import json
import logging
import re
import sqlite3
from dataclasses import asdict, replace
from datetime import UTC, datetime
from typing import Any

from ibid import calltoken, db, familyfile, jobs
from ibid.context import Ctx
from ibid.db import transaction
from ibid.gateway import GatewayError
from ibid.models import Family, Narrator
from ibid.pipeline import claims, memory, privacy, retell, route, segment, verify
from ibid.pipeline.memory import Candidate
from ibid.pipeline.rows import (
    denied_key,
    parked_for_key,
    parked_key,
    unparked_key,
    guestbook_id,
    household_id,
    is_guestbook,
    load_claim,
    load_family,
    load_narrator,
    load_story,
    match_phone,
    paused_key,
    phone_key,
    survivor,
    teller_name,
    unconfirmed_key,
)
from ibid.pipeline.segment import StoryUnit
from ibid.providers.elevenlabs import Conversation, Turn
from ibid.providers.jev import JevFormatError, NoulResult
from ibid.voice import context as voice_context

log = logging.getLogger(__name__)

INGESTING = "ingesting"
INGESTED = "ingested"
PARKED = "parked"
UNPARKED = "unparked"
NOT_READY = frozenset({"initiated", "in-progress", "processing"})
FINISHED = frozenset({"done", "failed"})
SIMULATED_PREFIX = "sim:"
SIMULATED_DIRECTION = "simulated"
GUEST_NAME = "Guest"
GUEST_RELATION = familyfile.GUEST_RELATION
HOUSEHOLD_RELATION = familyfile.HOUSEHOLD_RELATION
EARLIER_TELLINGS = 5
PHONE_DIRECTIONS = ("inbound", "outbound")
CALL_TOKEN_VAR = "ibid_call"
AGENT_KEY = "elevenlabs.agent_id"
POLL_MARK_KEY = "poll.since_unix"
VERIFY_VAR = "verify_name"
IDENTITY_QUESTION = "confirm_identity"
IDENTITY_INSTRUCTIONS = "Did the person who answered confirm that they are the person named in state.expected_name?"
WRONG_NUMBER_QUESTION = "wrong_number"
WRONG_NUMBER_INSTRUCTIONS = (
    "Did someone on the call say that the person named in state.expected_name does not live at or cannot be "
    "reached at this number (a wrong number)? Being out, busy, asleep, ill or unavailable right now, someone "
    "else answering for them, a voicemail greeting, or not knowing who is calling does NOT count."
)
IDENTITY_TURNS = 40
IDENTITY_TURN_CHARS = 500
DENIED_NOTE = "a wrong number: the person who answered said the narrator cannot be reached at this number"
UNVERIFIED_NOTE = "the caller's number is not verified: no narrator has confirmed it on a call Ibid placed"
UNSIGNED_NOTE = "unsigned session"
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def is_safe_id(value: str) -> bool:
    """A conversation id Ibid will use in a file name and an API path."""
    return bool(_SAFE_ID.match(value))


class ConversationNotReady(Exception):
    pass


class CallParked(Exception):
    """Ibid cannot tell whose the call is; nobody's archive gets it until the operator files it. family_id and
    narrator_id say whose it may be (for the family's note and the operator), when Ibid knows."""

    def __init__(
        self, reason: str, kind: str = "other", family_id: int | None = None, narrator_id: int | None = None
    ) -> None:
        super().__init__(reason)
        self.kind = kind
        self.family_id = family_id
        self.narrator_id = narrator_id


def _record_park(
    conn: sqlite3.Connection, conv_id: str, reason: str, kind: str, family_id: int | None, narrator_id: int | None
) -> None:
    db.kv_set(conn, parked_key(conv_id), reason)
    db.kv_set(
        conn, parked_for_key(conv_id), json.dumps({"kind": kind, "family_id": family_id, "narrator_id": narrator_id})
    )


def _family_of(conn: sqlite3.Connection, narrator_id: int) -> int | None:
    row = conn.execute("SELECT family_id FROM narrators WHERE id=?", (narrator_id,)).fetchone()
    return None if row is None else int(row[0])


def _units_key(call_id: int) -> str:
    return f"ingest.units:{call_id}"


def _unit_key(call_id: int, index: int) -> str:
    return f"ingest.unit:{call_id}:{index}"


def _direction(conv: Conversation) -> str:
    if not conv.caller:
        return "browser"
    if conv.direction in PHONE_DIRECTIONS:
        return conv.direction
    given = conv.dynamic_vars.get("direction")
    return given if isinstance(given, str) and given in PHONE_DIRECTIONS else "inbound"


def _started_at(conv: Conversation) -> str | None:
    if conv.start_unix is None:
        return None
    return datetime.fromtimestamp(conv.start_unix, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _household(conn: sqlite3.Connection, family_id: int) -> int:
    """The narrator standing for a family's shared line (several narrators, one number)."""
    found = household_id(conn, family_id)
    if found is not None:
        return found
    name = conn.execute("SELECT name FROM families WHERE id=?", (family_id,)).fetchone()[0]
    cur = conn.execute(
        "INSERT INTO narrators(family_id, name, relation) VALUES(?,?,?)",
        (family_id, f"{name} household", HOUSEHOLD_RELATION),
    )
    return int(cur.lastrowid or 0)


def _call_time(ctx: Ctx, conv: Conversation) -> int:
    """When the call started (tokens are checked against this), else now."""
    return conv.start_unix or int(ctx.clock().timestamp())


def _resolve_narrator(conn: sqlite3.Connection, conv: Conversation, key: str, started: int) -> int:
    """Signed call token, else caller ID on a phone call, else a guest of the guestbook family.

    Plain dynamic variables are client-controlled on browser calls, so only a token Ibid signed counts. A
    browser call (no caller) is a guest only with a guest token Ibid signed that was valid when the call
    started (an /api/call/session, or a test call from the dashboard, without one is parked as an
    unsigned session).
    A token Ibid signed that had expired when the call started, or names a narrator that is gone,
    parks the call: it belongs to some family, never to the guestbook. Without a guestbook family a guest
    call raises LookupError (retried later); it never falls back to another family. Caller ID counts only for
    verified numbers: a number shared inside one family maps to that family's household narrator; an
    unverified number, or one held in several families, raises CallParked.
    """
    token = conv.dynamic_vars.get(CALL_TOKEN_VAR)
    signed = calltoken.read(key, token) if isinstance(token, str) else None
    if signed is not None:
        family_id = _family_of(conn, signed.narrator_id)
        if started >= signed.expires:
            known = signed.narrator_id if family_id is not None else None
            raise CallParked("expired token", "expired", family_id, known)
        if family_id is None:
            raise CallParked("token names an unknown narrator")
        return signed.narrator_id
    guest = calltoken.read_guest(key, token) if isinstance(token, str) else None
    if token is not None and guest is None:
        log.info("ignoring a call token Ibid did not sign")
    if not conv.caller and (guest is None or started >= guest.expires):
        raise CallParked(UNSIGNED_NOTE, "unsigned")
    match = match_phone(conn, conv.caller)
    if match.kind == "families":
        raise CallParked(f"the caller's number belongs to narrators in {match.families} families")
    if match.kind == "unverified":
        raise CallParked(UNVERIFIED_NOTE, "unverified", match.family_id)
    if match.kind == "narrator" and match.narrator_id is not None:
        return match.narrator_id
    if match.kind == "shared" and match.family_id is not None:
        return _household(conn, match.family_id)
    family_id = guestbook_id(conn)
    if family_id is None:
        raise LookupError("no guestbook family to receive a guest call")
    cur = conn.execute(
        "INSERT INTO narrators(family_id, name, relation) VALUES(?,?,?)",
        (family_id, GUEST_NAME, GUEST_RELATION),
    )
    return int(cur.lastrowid or 0)


async def _save_files(ctx: Ctx, conv_id: str, conv: Conversation) -> tuple[str, str | None]:
    folder = ctx.data_dir / "calls"
    folder.mkdir(parents=True, exist_ok=True)
    transcript = folder / f"{conv_id}.json"
    transcript.write_text(json.dumps(asdict(conv), ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        audio = await ctx.elevenlabs.get_audio(conv_id)
    except GatewayError as exc:
        if exc.status != 404:
            raise
        log.warning("no audio for conversation %s", conv_id)
        return str(transcript), None
    audio_path = folder / f"{conv_id}.mp3"
    audio_path.write_bytes(audio)
    return str(transcript), str(audio_path)


def _open_call(
    ctx: Ctx,
    conv_id: str,
    conv: Conversation,
    existing: sqlite3.Row | None,
    transcript_path: str,
    audio_path: str | None,
    chosen: int | None = None,
) -> tuple[int, bool]:
    """The call row, and whether the call was parked instead of being given to a narrator. chosen: the
    narrator the operator filed a parked call under."""
    conn = ctx.conn
    key = calltoken.derive_key(ctx.secrets.init)
    started = _call_time(ctx, conv)
    with transaction(conn):
        if chosen is not None:
            load_narrator(conn, chosen)
            narrator_id = chosen
        elif existing is not None and existing["narrator_id"] is not None:
            narrator_id = int(existing["narrator_id"])
        else:
            try:
                narrator_id = _resolve_narrator(conn, conv, key, started)
            except CallParked as exc:
                _record_park(conn, conv_id, str(exc), exc.kind, exc.family_id, exc.narrator_id)
                return _park(conn, conv_id, conv, existing, transcript_path, audio_path), True
        if existing is None:
            cur = conn.execute(
                "INSERT INTO calls(narrator_id, el_conversation_id, direction, status, started_at, transcript_path, "
                "audio_path) VALUES(?,?,?,?,?,?,?)",
                (narrator_id, conv_id, _direction(conv), INGESTING, _started_at(conv), transcript_path, audio_path),
            )
            call_id = int(cur.lastrowid or 0)
        else:
            conn.execute(
                "UPDATE calls SET narrator_id=?, status=?, started_at=COALESCE(started_at, ?), transcript_path=?, "
                "audio_path=? WHERE id=?",
                (narrator_id, INGESTING, _started_at(conv), transcript_path, audio_path, existing["id"]),
            )
            call_id = int(existing["id"])
        _settle_brain_state(conn, conv, call_id, narrator_id, key, started)
        return call_id, False


def _forget_brain_state(conn: sqlite3.Connection, ref: str) -> None:
    db.kv_delete(conn, voice_context.asked_key(ref))
    db.kv_delete(conn, voice_context.steer_key(ref))


def _settle_brain_state(
    conn: sqlite3.Connection, conv: Conversation, call_id: int, narrator_id: int, key: str, started: int
) -> None:
    """Hand the live brain's per-call kv state to the ingested call, then drop it.

    A guest token Ibid signed: its steer/asked keys are deleted. A narrator token valid when the call
    started: the questions the brain asked (kv brain.asked:<ref>) are marked asked by this call, only
    questions of the call's family."""
    token = conv.dynamic_vars.get(CALL_TOKEN_VAR)
    if not isinstance(token, str):
        return
    ref = calltoken.ref(token)
    if calltoken.read_guest(key, token) is not None:
        _forget_brain_state(conn, ref)
        return
    signed = calltoken.read(key, token)
    if signed is None or started >= signed.expires:
        return
    ids = sorted(voice_context.asked_ids(conn, ref))
    if ids:
        marks = ",".join("?" * len(ids))
        conn.execute(
            f"UPDATE questions SET asked_call_id=? WHERE asked_call_id IS NULL AND id IN ({marks}) "
            "AND narrator_id IN (SELECT id FROM narrators WHERE family_id = "
            "(SELECT family_id FROM narrators WHERE id=?))",
            (call_id, *ids, narrator_id),
        )
    _forget_brain_state(conn, ref)


def _park(
    conn: sqlite3.Connection,
    conv_id: str,
    conv: Conversation,
    existing: sqlite3.Row | None,
    transcript_path: str,
    audio_path: str | None,
) -> int:
    if existing is None:
        cur = conn.execute(
            "INSERT INTO calls(narrator_id, el_conversation_id, direction, status, started_at, transcript_path, "
            "audio_path) VALUES(NULL,?,?,?,?,?,?)",
            (conv_id, _direction(conv), PARKED, _started_at(conv), transcript_path, audio_path),
        )
        return int(cur.lastrowid or 0)
    conn.execute(
        "UPDATE calls SET narrator_id=NULL, status=?, transcript_path=?, audio_path=? WHERE id=?",
        (PARKED, transcript_path, audio_path, existing["id"]),
    )
    return int(existing["id"])


def _call_narrator(conn: sqlite3.Connection, call_id: int) -> Narrator:
    row = conn.execute("SELECT narrator_id FROM calls WHERE id=?", (call_id,)).fetchone()
    return load_narrator(conn, int(row[0]))


def _stamp(ctx: Ctx) -> str:
    return ctx.clock().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _identity_pending(conv: Conversation, narrator: Narrator) -> bool:
    """Ibid dialled this narrator and opened by asking for them (verify_name=1), and the number it dialled
    is not already confirmed for them."""
    if not conv.caller or conv.dynamic_vars.get(VERIFY_VAR) != "1":
        return False
    if str(narrator.relation or "").casefold() in familyfile.RESERVED_RELATIONS:
        return False
    confirmed = bool(narrator.phone_verified_at) and phone_key(narrator.phone_e164) == phone_key(conv.caller)
    return not confirmed


def _identity_state(narrator: Narrator, conv: Conversation) -> dict[str, Any]:
    turns = [
        {"role": t.role, "text": familyfile.flat(t.text)[:IDENTITY_TURN_CHARS]}
        for t in conv.transcript[:IDENTITY_TURNS]
    ]
    return {"expected_name": narrator.name, "turns": turns}


async def _identity_ps(
    ctx: Ctx, call_id: int, narrator: Narrator, conv: Conversation
) -> dict[str, tuple[float, int]] | None:
    """Jev's p and decision id for confirm_identity and wrong_number (asked once per call, over the whole
    call); None when nobody said anything to judge."""
    names = (IDENTITY_QUESTION, WRONG_NUMBER_QUESTION)
    found: dict[str, tuple[float, int]] = {}
    for name in names:
        row = ctx.conn.execute(
            "SELECT id, p FROM decisions WHERE kind=? AND subject_type='call' AND subject_id=? AND p IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (name, call_id),
        ).fetchone()
        if row is not None:
            found[name] = (float(row["p"]), int(row["id"]))
    if len(found) == len(names):
        return found
    state = _identity_state(narrator, conv)
    if not any(t["role"] == "user" and t["text"] for t in state["turns"]):
        return None
    questions = {
        IDENTITY_QUESTION: {"type": "noul", "instructions": IDENTITY_INSTRUCTIONS},
        WRONG_NUMBER_QUESTION: {"type": "noul", "instructions": WRONG_NUMBER_INSTRUCTIONS},
    }
    answers = await ctx.jev.ask_many(questions, state, ("call", call_id))
    out: dict[str, tuple[float, int]] = {}
    for name in names:
        answer = answers[name]
        if not isinstance(answer, NoulResult):
            raise JevFormatError(f"answer '{name}' is not a noul")
        out[name] = (answer.p, answer.decision_id)
    return out


def _deny(ctx: Ctx, conv_id: str, call_id: int, narrator: Narrator, caller: str, decisions: list[int]) -> None:
    """A wrong number: stop using it, park the call (its transcript and audio stay on disk for the operator,
    who can file it under a narrator; it is never ingested otherwise), un-mark questions the brain thought it
    asked, and leave the family a note (under "Notes from Ibid" in review.md from the next Box sync)."""
    conn = ctx.conn
    with transaction(conn):
        if phone_key(narrator.phone_e164) == phone_key(caller):
            conn.execute("UPDATE narrators SET phone_e164=NULL, phone_verified_at=NULL WHERE id=?", (narrator.id,))
            db.kv_set(conn, denied_key(narrator.id), json.dumps({"phone": phone_key(caller), "at": _stamp(ctx)}))
        conn.execute("UPDATE questions SET asked_call_id=NULL WHERE asked_call_id=?", (call_id,))
        conn.execute("UPDATE calls SET narrator_id=NULL, status=? WHERE id=?", (PARKED, call_id))
        conn.executemany("UPDATE decisions SET action='hold' WHERE id=?", [(d,) for d in decisions])
        _record_park(conn, conv_id, DENIED_NOTE, "denied", narrator.family_id, narrator.id)


def _load_json(conn: sqlite3.Connection, key: str) -> dict[str, Any]:
    try:
        data = json.loads(db.kv_get(conn, key) or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _identity_settled(conn: sqlite3.Connection, narrator_id: int) -> None:
    """A result (confirmed or wrong number) ends the run of unconfirmed identity calls."""
    db.kv_delete(conn, unconfirmed_key(narrator_id))
    db.kv_delete(conn, paused_key(narrator_id))


def _identity_unsettled(ctx: Ctx, conv_id: str, narrator: Narrator, caller: str) -> None:
    """One more identity call to this number that ended without a result; counted once per call. After
    identity_attempts in a row the narrator is paused (no more calls) until the family edits their line."""
    phone = phone_key(caller)
    if phone != phone_key(narrator.phone_e164):
        return
    conn = ctx.conn
    seen = _load_json(conn, unconfirmed_key(narrator.id))
    prior = seen.get("calls") if seen.get("phone") == phone else None
    tried = [str(c) for c in prior] if isinstance(prior, list) else []
    if conv_id in tried:
        return
    tried.append(conv_id)
    with transaction(conn):
        if len(tried) >= ctx.thresholds.identity_attempts:
            paused = {"phone": phone, "count": len(tried), "at": _stamp(ctx)}
            db.kv_set(conn, paused_key(narrator.id), json.dumps(paused))
            db.kv_delete(conn, unconfirmed_key(narrator.id))
            log.warning("narrator %s paused: %d identity calls without a result", narrator.id, len(tried))
        else:
            db.kv_set(conn, unconfirmed_key(narrator.id), json.dumps({"phone": phone, "calls": tried}))


async def _confirm_identity(ctx: Ctx, conv_id: str, conv: Conversation, call_id: int) -> bool:
    """On a call Ibid placed to an unverified number: verify it, or park the call on a clear wrong number.
    True when the call was parked."""
    narrator = _call_narrator(ctx.conn, call_id)
    if not _identity_pending(conv, narrator):
        return False
    judged = await _identity_ps(ctx, call_id, narrator, conv)
    if judged is None:
        log.info("call %s: nobody answered the identity question; the number stays unverified", conv_id)
        _identity_unsettled(ctx, conv_id, narrator, conv.caller or "")
        return False
    (confirm, confirm_id), (wrong, wrong_id) = judged[IDENTITY_QUESTION], judged[WRONG_NUMBER_QUESTION]
    t = ctx.thresholds
    if wrong >= t.identity_wrong_number and confirm < t.identity_deny_max_confirm:
        _deny(ctx, conv_id, call_id, narrator, conv.caller or "", [confirm_id, wrong_id])
        _identity_settled(ctx.conn, narrator.id)
        return True
    ctx.jev.record_action(wrong_id, "skip")
    if confirm >= t.identity_confirm:
        ctx.jev.record_action(confirm_id, "auto")
        if phone_key(narrator.phone_e164) == phone_key(conv.caller):
            ctx.conn.execute(
                "UPDATE narrators SET phone_verified_at=? WHERE id=? AND phone_verified_at IS NULL",
                (_stamp(ctx), narrator.id),
            )
        _identity_settled(ctx.conn, narrator.id)
        return False
    ctx.jev.record_action(confirm_id, "skip")
    _identity_unsettled(ctx, conv_id, narrator, conv.caller or "")
    return False


def _saved_units(conn: sqlite3.Connection, call_id: int) -> list[StoryUnit] | None:
    raw = db.kv_get(conn, _units_key(call_id))
    return None if raw is None else [StoryUnit(**u) for u in json.loads(raw)]


def _survivors(conn: sqlite3.Connection, found: list[Candidate]) -> list[Candidate]:
    """Candidates whose story was merged stand for the story they were merged into."""
    best: dict[int, float] = {}
    for c in found:
        sid = survivor(conn, c.story_id)
        if sid is not None:
            best[sid] = max(best.get(sid, c.score), c.score)
    return [Candidate(s, score) for s, score in sorted(best.items(), key=lambda kv: -kv[1])]


def _has_open_reviews(conn: sqlite3.Connection, family_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM reviews r JOIN stories s ON s.id = r.candidate_story_id "
        "WHERE s.family_id=? AND r.status='open' LIMIT 1",
        (family_id,),
    ).fetchone()
    return row is not None


def _telling_texts(conn: sqlite3.Connection, story_id: int) -> list[str]:
    return [r[0] for r in conn.execute("SELECT text FROM tellings WHERE story_id=? ORDER BY id", (story_id,))]


def _drop_orphan_reviews(conn: sqlite3.Connection, call_id: int) -> None:
    """A unit interrupted after its retell decision leaves an unlinked review; the redo asks again."""
    conn.execute(
        "DELETE FROM reviews WHERE telling_id IS NULL AND box_line_key LIKE 'review-%' AND decision_id IN "
        "(SELECT id FROM decisions WHERE subject_type='call' AND subject_id=?)",
        (call_id,),
    )


def _chosen(conn: sqlite3.Connection, conv_id: str, narrator_id: int | None) -> int | None:
    """The narrator the operator filed this call under (the job's own, else the one recorded at un-park)."""
    if narrator_id is not None:
        return narrator_id
    raw = db.kv_get(conn, unparked_key(conv_id))
    return int(raw) if raw is not None and raw.isdigit() else None


async def ingest_conversation(ctx: Ctx, conv_id: str, narrator_id: int | None = None) -> int:
    """Ingest one ElevenLabs conversation. narrator_id: the narrator the operator filed a parked call under
    (POST /api/admin/calls/<id>/unpark); such a call skips caller identification and the identity check."""
    if not _SAFE_ID.match(conv_id):
        raise ValueError(f"refusing unsafe conversation id {conv_id!r}")
    conn = ctx.conn
    row = conn.execute("SELECT * FROM calls WHERE el_conversation_id=?", (conv_id,)).fetchone()
    if row is not None and row["status"] in (INGESTED, PARKED):
        return int(row["id"])
    chosen = _chosen(conn, conv_id, narrator_id)
    resuming = row is not None and row["status"] == INGESTING
    units = _saved_units(conn, int(row["id"])) if resuming else None
    if units is None:
        conv = await ctx.elevenlabs.get_conversation(conv_id)
        if conv.status in NOT_READY:
            raise ConversationNotReady(f"conversation {conv_id} is still {conv.status}")
        transcript_path, audio_path = await _save_files(ctx, conv_id, conv)
        if resuming:
            call_id = int(row["id"])
        else:
            call_id, parked = _open_call(ctx, conv_id, conv, row, transcript_path, audio_path, chosen)
            if parked:
                log.warning("call %s parked: %s", conv_id, db.kv_get(conn, parked_key(conv_id)))
                return call_id
        if chosen is None and await _confirm_identity(ctx, conv_id, conv, call_id):
            log.warning("call %s parked: %s", conv_id, DENIED_NOTE)
            return call_id
        if not resuming:
            await ctx.checkpoint(f"before:ingest:{call_id}")
        units = await segment.split(
            ctx.ollama, ctx.settings.models.extract, conv.transcript, _call_narrator(conn, call_id)
        )
        db.kv_set(conn, _units_key(call_id), json.dumps([asdict(u) for u in units]))
    else:
        call_id = int(row["id"])
    return await _finish(ctx, call_id, units)


async def _finish(ctx: Ctx, call_id: int, units: list[StoryUnit]) -> int:
    """Everything after the transcript is split: each unit's story, then the chapter jobs and the call's end."""
    conn = ctx.conn
    narrator = _call_narrator(conn, call_id)
    family = load_family(conn, narrator.family_id)
    _drop_orphan_reviews(conn, call_id)
    touched: list[int] = []
    for index, unit in enumerate(units):
        story_id = await _ingest_unit(ctx, call_id, index, unit, narrator, family)
        if story_id not in touched:
            touched.append(story_id)
    for story_id in touched:
        jobs.enqueue(conn, jobs.CHAPTER, {"story_id": story_id}, dedupe_key=f"chapter:{story_id}")
    if family.box_folder_id and _has_open_reviews(conn, family.id):
        jobs.enqueue(conn, jobs.BOXSYNC, {"family_id": family.id}, dedupe_key=f"boxsync:{family.id}")
    await ctx.checkpoint(f"after-call:{call_id}")
    with transaction(conn):
        conn.execute("UPDATE calls SET status=? WHERE id=?", (INGESTED, call_id))
        conn.execute("DELETE FROM kv WHERE key LIKE ?", (f"ingest.unit:{call_id}:%",))
        db.kv_delete(conn, _units_key(call_id))
    return call_id


async def ingest_transcript(
    ctx: Ctx, transcript: list[Turn], narrator_id: int, started_at: str, ref: str
) -> int:
    """Ingest a transcript that did not come from ElevenLabs (the demo's simulated narrators) through the
    same pipeline as ingest_conversation, from the split step on. The call row is "sim:<ref>", direction
    'simulated'; running it again for the same ref returns the same call and writes nothing new. Nothing here
    talks to ElevenLabs, and the call is always filed under the narrator given (no identity check)."""
    if not _SAFE_ID.match(ref):
        raise ValueError(f"refusing unsafe transcript ref {ref!r}")
    conn = ctx.conn
    conv_id = f"{SIMULATED_PREFIX}{ref}"
    row = conn.execute("SELECT * FROM calls WHERE el_conversation_id=?", (conv_id,)).fetchone()
    if row is not None and row["status"] in (INGESTED, PARKED):
        return int(row["id"])
    units = _saved_units(conn, int(row["id"])) if row is not None else None
    if units is None:
        narrator = load_narrator(conn, narrator_id)
        folder = ctx.data_dir / "calls"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"sim-{ref}.json"
        body = {"simulated": True, "ref": ref, "narrator_id": narrator_id, "started_at": started_at,
                "transcript": [asdict(t) for t in transcript]}
        path.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
        if row is None:
            with transaction(conn):
                cur = conn.execute(
                    "INSERT INTO calls(narrator_id, el_conversation_id, direction, status, started_at, "
                    "transcript_path, audio_path) VALUES(?,?,?,?,?,?,NULL)",
                    (narrator_id, conv_id, SIMULATED_DIRECTION, INGESTING, started_at, str(path)),
                )
                call_id = int(cur.lastrowid or 0)
            await ctx.checkpoint(f"before:ingest:{call_id}")
        else:
            call_id = int(row["id"])
        units = await segment.split(ctx.ollama, ctx.settings.models.extract, transcript, narrator)
        db.kv_set(conn, _units_key(call_id), json.dumps([asdict(u) for u in units]))
    else:
        call_id = int(row["id"])
    return await _finish(ctx, call_id, units)


async def _ingest_unit(
    ctx: Ctx, call_id: int, index: int, unit: StoryUnit, narrator: Narrator, family: Family
) -> int:
    """One story unit: merged into a story the family already has, asked about, or a new story. In the
    guestbook every unit is a new story: guests are strangers to each other, so one guest's telling is never
    merged with, or set against, another's."""
    conn = ctx.conn
    done = db.kv_get(conn, _unit_key(call_id, index))
    if done is not None:
        mark = json.loads(done)
        await memory.remember(ctx.pinecone, family, unit.text, mark["story_id"], mark["telling_id"], narrator.id)
        return int(mark["story_id"])

    model = ctx.settings.models.extract
    found: list[Candidate] = []
    if not is_guestbook(family):
        found = _survivors(conn, await memory.candidates(ctx.pinecone, family, unit.text, ctx.thresholds))
    decision = await retell.decide(conn, ctx.jev, ctx.thresholds, unit, found, narrator, call_id)
    existing_id: int | None = None
    details: list[str] = []
    disagreements: list[retell.Disagreement] = []
    other_telling: int | None = None
    title, status, combined = unit.title, "active", unit.text
    inherited_p: float | None = None
    if decision.kind == "ask":
        assert decision.candidate_story_id is not None
        candidate = load_story(conn, decision.candidate_story_id)
        if candidate.status == "private":
            status, inherited_p = "private", privacy.held_p(conn, candidate.id)
        else:
            combined = "\n\n".join([*_telling_texts(conn, candidate.id), unit.text])
    elif decision.kind == "merge":
        assert decision.story_id is not None
        story = load_story(conn, decision.story_id)
        existing_id, title, status = story.id, story.title, story.status
        earlier = conn.execute(
            "SELECT id, text, narrator_id FROM tellings WHERE story_id=? ORDER BY id", (story.id,)
        ).fetchall()
        details = await retell.new_details(
            ctx.ollama, model, unit, [t["text"] for t in earlier[-EARLIER_TELLINGS:]]
        )
        other = next(
            (t for t in reversed(earlier) if t["narrator_id"] is not None and t["narrator_id"] != narrator.id),
            None,
        )
        if other is not None:
            other_telling = int(other["id"])
            disagreements = await retell.two_versions(
                ctx.ollama, ctx.jev, model, ctx.thresholds,
                other["text"], load_narrator(conn, int(other["narrator_id"])),
                unit.text, narrator, call_id,
            )
        combined = "\n\n".join([*(t["text"] for t in earlier), unit.text])
    gate = None
    if status == "active":
        gate = await privacy.gate(ctx.jev, ctx.thresholds, title, combined, ("call", call_id))
    drafts = await claims.extract(ctx.ollama, model, unit.text, narrator.name, None)

    with transaction(conn):
        if existing_id is None:
            cur = conn.execute(
                "INSERT INTO stories(family_id, title, status, created_call_id) VALUES(?,?,?,?)",
                (family.id, title, status, call_id),
            )
            story_id = int(cur.lastrowid or 0)
        else:
            story_id = existing_id
        cur = conn.execute(
            "INSERT INTO tellings(story_id, call_id, narrator_id, text, start_s, end_s) VALUES(?,?,?,?,?,?)",
            (story_id, call_id, narrator.id, unit.text, unit.start_s, unit.end_s),
        )
        telling_id = int(cur.lastrowid or 0)
        if decision.kind == "ask":
            assert decision.review_id is not None
            retell.link_review(conn, decision.review_id, telling_id)
        if existing_id is not None and status == "private":
            privacy.rotate_open(conn, story_id)
        conn.executemany(
            "INSERT INTO details(story_id, telling_id, text, first_seen_call_id) VALUES(?,?,?,?)",
            [(story_id, telling_id, d, call_id) for d in details],
        )
        conn.executemany(
            "INSERT INTO disagreements(story_a, story_b, field, version_a, version_b, p, telling_a, telling_b) "
            "VALUES(?,NULL,?,?,?,?,?,?)",
            [(story_id, d.field, d.version_a, d.version_b, d.p, other_telling, telling_id) for d in disagreements],
        )
        if gate is not None:
            conn.execute(
                "UPDATE decisions SET subject_type='story', subject_id=? WHERE id=?", (story_id, gate.decision_id)
            )
            if gate.held:
                conn.execute("UPDATE stories SET status='private' WHERE id=?", (story_id,))
                conn.execute(
                    "INSERT INTO reviews(decision_id, prompt, box_line_key, status, candidate_story_id) "
                    "VALUES(?,?,?,'open',?)",
                    (gate.decision_id, privacy.prompt(title, gate.p), f"privacy-{gate.decision_id}", story_id),
                )
        if inherited_p is not None:
            conn.execute(
                "INSERT INTO reviews(decision_id, prompt, box_line_key, status, candidate_story_id) "
                "VALUES(NULL,?,?,'open',?)",
                (privacy.prompt(title, inherited_p), f"privacy-story-{story_id}", story_id),
            )
        for d in drafts:
            cur = conn.execute(
                "INSERT INTO claims(story_id, telling_id, text, kind, when_text, where_text, status) "
                "VALUES(?,?,?,?,?,?,'pending')",
                (story_id, telling_id, d.text, d.kind, d.when_text, d.where_text),
            )
            claim_id = int(cur.lastrowid or 0)
            jobs.enqueue(conn, jobs.RESEARCH, {"claim_id": claim_id}, dedupe_key=f"research:{claim_id}")
        db.kv_set(conn, _unit_key(call_id, index), json.dumps({"story_id": story_id, "telling_id": telling_id}))
    await memory.remember(ctx.pinecone, family, unit.text, story_id, telling_id, narrator.id)
    return story_id


def _home_place(conn: sqlite3.Connection, family_id: int) -> str | None:
    """The family's Home from family.md; the guestbook has none (its guests come from anywhere)."""
    family = load_family(conn, family_id)
    return None if is_guestbook(family) else family.home_place


async def research(ctx: Ctx, claim_id: int) -> None:
    """Route the claim, look it up and judge the evidence. Only the weather route is given the family's Home,
    for a claim whose narrator named no place (sources.weather says so in the excerpt)."""
    conn = ctx.conn
    claim = load_claim(conn, claim_id)
    if claim.status in ("done", "skipped"):
        return
    story = load_story(conn, claim.story_id)
    if story.status == "private":
        conn.execute("UPDATE claims SET status='skipped_private' WHERE id=?", (claim_id,))
        return
    subject = ("claim", claim_id)
    if claim.route is None or claim.route_p is None:
        chosen = await route.choose(ctx.jev, ctx.thresholds, claim, subject)
        label, act = chosen.label, chosen.act
        conn.execute(
            "UPDATE claims SET route=?, route_p=? WHERE id=?", (chosen.label, chosen.confidence, claim_id)
        )
    else:
        label, act = claim.route, route.acts(claim.route, claim.route_p, ctx.thresholds)
    if not act:
        conn.execute("UPDATE claims SET status='skipped', error=NULL WHERE id=?", (claim_id,))
        return
    name = teller_name(conn, claim.telling_id) or "The narrator"
    home = _home_place(conn, story.family_id) if label == "weather" else None
    deps = replace(ctx.source_deps, home_place=home) if home else ctx.source_deps
    try:
        found, draft = await verify.check_claim(
            ctx.jev, ctx.thresholds, claim, label, deps, subject, narrator_name=name
        )
    except Exception as exc:
        conn.execute("UPDATE claims SET status='error', error=? WHERE id=?", (jobs.describe(exc), claim_id))
        raise
    with transaction(conn):
        evidence_ids: list[int] = []
        for f in found:
            cur = conn.execute(
                "INSERT INTO evidence(claim_id, source, url, title, published, excerpt, image_path, raw_json) "
                "VALUES(?,?,?,?,?,?,NULL,?)",
                (claim_id, f.source, f.url, f.title, f.published, f.excerpt, json.dumps(f.raw, ensure_ascii=False)),
            )
            evidence_ids.append(int(cur.lastrowid or 0))
        if draft is not None:
            conn.execute(
                "INSERT INTO footnotes(claim_id, evidence_id, verdict, p, text) VALUES(?,?,?,?,?)",
                (claim_id, evidence_ids[draft.found_index], draft.verdict, draft.p, draft.text),
            )
            jobs.enqueue(
                conn, jobs.CHAPTER, {"story_id": claim.story_id}, dedupe_key=f"chapter:{claim.story_id}"
            )
        conn.execute("UPDATE claims SET status='done', error=NULL WHERE id=?", (claim_id,))


def _seen(conn: sqlite3.Connection, conv_id: str) -> bool:
    if conn.execute(
        "SELECT 1 FROM calls WHERE el_conversation_id=? AND status IN (?, ?)", (conv_id, INGESTED, PARKED)
    ).fetchone():
        return True
    return (
        conn.execute(
            "SELECT 1 FROM jobs WHERE kind=? AND dedupe_key=? AND status IN ('queued','running')",
            (jobs.INGEST, f"ingest:{conv_id}"),
        ).fetchone()
        is not None
    )


async def poll(ctx: Ctx) -> list[str]:
    conn = ctx.conn
    agent_id = db.kv_get(conn, AGENT_KEY)
    if not agent_id:
        return []
    since = int(db.kv_get(conn, POLL_MARK_KEY) or 0)
    convs = await ctx.elevenlabs.list_conversations(agent_id, since)
    queued: list[str] = []
    for c in sorted(convs, key=lambda c: (c.start_unix, c.id)):
        if c.status != "done" or _seen(conn, c.id):
            continue
        if not _SAFE_ID.match(c.id):
            log.warning("skipping conversation with unexpected id %r", c.id)
            continue
        jobs.enqueue(conn, jobs.INGEST, {"conv_id": c.id}, dedupe_key=f"ingest:{c.id}")
        queued.append(c.id)
    unfinished = [c.start_unix for c in convs if c.status not in FINISHED]
    if unfinished:
        mark = min(unfinished) - 1
    else:
        mark = max((c.start_unix for c in convs), default=since)
    db.kv_set(conn, POLL_MARK_KEY, str(max(since, mark)))
    return queued
