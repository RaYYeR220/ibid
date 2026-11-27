"""Ibid's side of a call: the weekly outbound call, the answer to ElevenLabs' question about who is calling
in, and browser sessions for the public demo line.

Identity always rides on a token Ibid signs (dynamic variable ibid_call). A narrator token goes out only on
a call Ibid places to that narrator, or to an inbound caller whose number a narrator confirmed on such a
call; everyone else gets a guest token, which reaches only the guestbook family (slug 'guestbook').

Honest limits:
- The init webhook is necessarily a narrator-token oracle for verified numbers: whoever calls Ibid's number
  from a verified number (caller ID can be spoofed) is greeted as that narrator and gets their live context.
- Verification confirms the name, not the family: a person who says "yes, this is Walt" proves they answer
  to that name at that number, not that they are the Walt the family meant.
"""

import json
import logging
import sqlite3
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ibid import calltoken, db, familyfile, jobs, schedule
from ibid.context import Ctx
from ibid.gateway import GatewayError
from ibid.pipeline.rows import guestbook_id, household_id, is_guestbook, load_family, load_narrator, match_phone
from ibid.providers.elevenlabs import Conversation, ElevenLabsCallFailed
from ibid.voice import agentcfg
from ibid.voice.agentcfg import Opening

log = logging.getLogger(__name__)

AGENT_KEY = "elevenlabs.agent_id"
PHONE_NUMBER_KEY = "elevenlabs.phone_number_id"
LLM_SECRET_KEY = "elevenlabs.llm_secret_id"
UNCERTAIN_PREFIX = "outbound.uncertain:"
CALL_TOKEN_TTL_S = 2 * 3600
MAX_LATE_S = 2 * 3600
GUEST_NAME = "there"
INIT_TYPE = "conversation_initiation_client_data"
TITLE_CHARS = 120
DAY_S = 86400.0


class NotConfigured(Exception):
    """The ElevenLabs agent or phone number has not been set up (POST /api/setup/agent)."""


def _now(ctx: Ctx) -> int:
    return int(ctx.clock().timestamp())


def uncertain_key(narrator_id: int) -> str:
    """kv note: an outbound call may or may not have rung (the request failed after it was sent)."""
    return f"{UNCERTAIN_PREFIX}{narrator_id}"


def variables(token: str, kind: Opening, name: str, family: str, last_topic: str = "") -> dict[str, str]:
    """The dynamic variables for one call; every call sends all of them (ElevenLabs requires each one the
    agent defines). Only ibid_call identifies anyone, and only because Ibid signed it. An identity call
    (verify) carries the narrator's and family's names only, never a story title."""
    named = kind in ("narrator", "verify")
    return {
        "ibid_call": token,
        "narrator_name": familyfile.flat(name) if named else GUEST_NAME,
        "family_name": "" if kind == "guest" else familyfile.flat(family),
        "verify_name": "1" if kind == "verify" else "0",
        "last_topic": "" if kind in ("guest", "verify") else familyfile.flat(last_topic)[:TITLE_CHARS],
        "opening": agentcfg.opening(kind, name, family),
    }


def guest_variables(ctx: Ctx) -> dict[str, str]:
    token = calltoken.issue_guest(calltoken.derive_key(ctx.secrets.init), _now(ctx))
    return variables(token, "guest", GUEST_NAME, "")


def narrator_token(ctx: Ctx, narrator_id: int) -> str:
    """Short-lived: calls start at once, and ingest checks expiry against the call's start."""
    return calltoken.issue(calltoken.derive_key(ctx.secrets.init), narrator_id, _now(ctx), CALL_TOKEN_TTL_S)


def last_topic(conn: sqlite3.Connection, narrator_id: int) -> str:
    """Title of the latest story this narrator told that the family book may show (never a held one)."""
    row = conn.execute(
        "SELECT s.title FROM tellings t JOIN stories s ON s.id = t.story_id "
        "WHERE t.narrator_id=? AND s.status='active' ORDER BY t.id DESC LIMIT 1",
        (narrator_id,),
    ).fetchone()
    return "" if row is None else str(row[0])


# outbound


def _mark(conn: sqlite3.Connection, narrator_id: int, record: dict[str, Any]) -> None:
    db.kv_set(conn, schedule.placed_key(narrator_id), json.dumps(record))


def _definitely_refused(exc: Exception) -> bool:
    """ElevenLabs or the gateway answered that the call was not placed (nothing rang)."""
    if isinstance(exc, ElevenLabsCallFailed):
        return True
    return isinstance(exc, GatewayError) and 400 <= exc.status < 500


async def place_outbound(ctx: Ctx, narrator_id: int, due_unix: int | None = None) -> str | None:
    """Phone a narrator for their weekly call; returns the conversation id, or None when the call is no
    longer due (too late, no number, already called this week), was placed without an id, or may have rung.

    A number nobody has confirmed yet gets the identity opening ("Hi, is this Walt?") and verify_name=1;
    ingest then asks Jev whether the person who answered confirmed it.

    Never rings twice: kv outbound.placed:<id> is written as "dialing" before the request, so a retry or a
    worker that died mid-request finds the narrator recently called. Only a definite refusal (a 4xx, or
    ElevenLabs saying it did not place the call) removes the marker and fails the job for a retry. A
    timeout, 5xx or transport error after sending leaves the marker, records outbound.uncertain:<id> and
    ends the job: a missed week is better than a second ring."""
    conn = ctx.conn
    now = ctx.clock()
    if due_unix is not None and now.timestamp() - due_unix > MAX_LATE_S:
        log.warning("outbound call to narrator %s skipped: due at %s, too late now", narrator_id, due_unix)
        return None
    if conn.execute("SELECT 1 FROM narrators WHERE id=?", (narrator_id,)).fetchone() is None:
        log.warning("outbound call skipped: narrator %s is gone", narrator_id)
        return None
    narrator = load_narrator(conn, narrator_id)
    if not narrator.phone_e164 or str(narrator.relation or "").casefold() in familyfile.RESERVED_RELATIONS:
        log.info("outbound call to narrator %s skipped: no number to call", narrator_id)
        return None
    if schedule.recently_called(conn, narrator_id, now):
        log.info("outbound call to narrator %s skipped: called in the last six days", narrator_id)
        return None
    if schedule.paused(conn, narrator_id):
        log.info("outbound call to narrator %s skipped: paused until the family edits their line", narrator_id)
        return None
    if is_guestbook(load_family(conn, narrator.family_id)):
        log.info("outbound call to narrator %s skipped: nobody is phoned from the guestbook", narrator_id)
        return None
    agent_id = db.kv_get(conn, AGENT_KEY)
    number_id = db.kv_get(conn, PHONE_NUMBER_KEY)
    if not agent_id or not number_id:
        raise NotConfigured("no ElevenLabs agent or phone number set up; run POST /api/setup/agent first")
    family = load_family(conn, narrator.family_id)
    kind: Opening = "narrator" if narrator.phone_verified_at else "verify"
    sent = variables(
        narrator_token(ctx, narrator.id), kind, narrator.name, family.name, last_topic(conn, narrator.id)
    )
    at = schedule.as_utc(now).isoformat()
    _mark(conn, narrator.id, {"state": "dialing", "at": at})
    try:
        conv_id = await ctx.elevenlabs.outbound_call(agent_id, number_id, narrator.phone_e164, sent)
    except Exception as exc:
        if _definitely_refused(exc):
            db.kv_delete(conn, schedule.placed_key(narrator.id))
            raise
        log.warning("outbound call to narrator %s may have rung, not retrying: %s", narrator.id, exc)
        _mark(conn, narrator.id, {"state": "uncertain", "at": at})
        db.kv_set(conn, uncertain_key(narrator.id), json.dumps({"at": at, "error": jobs.describe(exc)}))
        return None
    _mark(conn, narrator.id, {"state": "placed", "at": at, "conv_id": conv_id})
    log.info("outbound call placed to narrator %s (%s)", narrator.id, conv_id)
    return conv_id


# inbound: ElevenLabs conversation-initiation webhook


@dataclass(frozen=True)
class InitRequest:
    """What ElevenLabs sends when a Twilio call comes in."""

    caller_id: str | None = None
    called_number: str | None = None
    agent_id: str | None = None
    call_sid: str | None = None
    conversation_id: str | None = None

    @classmethod
    def parse(cls, body: dict[str, Any]) -> "InitRequest":
        def text(name: str) -> str | None:
            value = body.get(name)
            if not isinstance(value, str):
                return None
            return value.strip() or None

        return cls(
            caller_id=text("caller_id"),
            called_number=text("called_number"),
            agent_id=text("agent_id"),
            call_sid=text("call_sid"),
            conversation_id=text("conversation_id"),
        )


def init_data(dynamic_variables: dict[str, str]) -> dict[str, Any]:
    return {"type": INIT_TYPE, "dynamic_variables": dynamic_variables}


def _caller_variables(ctx: Ctx, req: InitRequest) -> dict[str, str] | None:
    conn = ctx.conn
    ours = db.kv_get(conn, AGENT_KEY)
    if ours and req.agent_id and req.agent_id != ours:
        log.warning("init webhook for agent %s, not Ibid's; answering as a guest", req.agent_id)
        return None
    match = match_phone(conn, req.caller_id)
    kind: Opening
    if match.kind == "narrator" and match.narrator_id is not None:
        narrator_id, kind = match.narrator_id, "narrator"
    elif match.kind == "shared" and match.family_id is not None:
        found = household_id(conn, match.family_id)
        if found is None:
            return None
        narrator_id, kind = found, "household"
    else:
        return None
    narrator = load_narrator(conn, narrator_id)
    family = load_family(conn, narrator.family_id)
    return variables(narrator_token(ctx, narrator_id), kind, narrator.name, family.name, last_topic(conn, narrator_id))


def init_response(ctx: Ctx, req: InitRequest) -> dict[str, Any]:
    """Who is calling in, from reads only (ElevenLabs waits on this while the phone rings).

    A number a narrator confirmed → that narrator's token; a family's confirmed shared line → its household
    narrator's token (once Ibid has created it); anything else, unconfirmed or ambiguous numbers included,
    → a guest token. Ingest then files the call by its own rules, parking unconfirmed numbers."""
    try:
        found = _caller_variables(ctx, req)
    except Exception:
        log.exception("init webhook could not identify the caller, answering as a guest")
        found = None
    return init_data(found if found is not None else guest_variables(ctx))


# browser sessions for the public demo line


def guestbook_family_id(conn: sqlite3.Connection) -> int | None:
    """The family guests are filed under: the one with slug 'guestbook', never just any public family."""
    return guestbook_id(conn)


async def browser_session(ctx: Ctx, agent_id: str) -> dict[str, Any]:
    """A signed ElevenLabs URL plus a fresh guest token: the caller can only reach the guestbook family."""
    signed_url = await ctx.elevenlabs.signed_url(agent_id)
    return {"signed_url": signed_url, "dynamic_variables": guest_variables(ctx)}


class SessionLimiter:
    """In-memory limits on browser sessions. Per client address, counted when the request passes the check:
    per_ip per window_s and per_ip_daily per day. In total: daily sessions that actually opened (spend()
    after success), so failures upstream do not use up the day."""

    MAX_TRACKED = 10_000

    def __init__(
        self,
        per_ip: int = 10,
        window_s: float = 60.0,
        per_ip_daily: int = 20,
        daily: int = 200,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.per_ip = per_ip
        self.window_s = window_s
        self.per_ip_daily = per_ip_daily
        self.daily = daily
        self.clock = clock
        self._minute: dict[str, deque[float]] = {}
        self._ip_day: dict[str, deque[float]] = {}
        self._spent: deque[float] = deque()

    @staticmethod
    def _expire(seen: deque[float], before: float) -> None:
        while seen and seen[0] <= before:
            seen.popleft()

    def _sweep(self, table: dict[str, deque[float]], before: float) -> None:
        for addr in list(table):
            self._expire(table[addr], before)
            if not table[addr]:
                del table[addr]

    def allow(self, ip: str) -> bool:
        """The cheap check, before any work: False when the day's sessions are spent or this address is
        over its limits; otherwise the request counts against the address."""
        now = self.clock()
        self._expire(self._spent, now - DAY_S)
        if len(self._spent) >= self.daily:
            return False
        self._sweep(self._minute, now - self.window_s)
        if len(self._ip_day) >= self.MAX_TRACKED:
            self._sweep(self._ip_day, now - DAY_S)
        if ip not in self._ip_day and len(self._ip_day) >= self.MAX_TRACKED:
            return False
        minute = self._minute.setdefault(ip, deque())
        day = self._ip_day.setdefault(ip, deque())
        self._expire(day, now - DAY_S)
        if len(minute) >= self.per_ip or len(day) >= self.per_ip_daily:
            return False
        minute.append(now)
        day.append(now)
        return True

    def spend(self) -> None:
        """A session opened: it counts against the day's total."""
        self._spent.append(self.clock())


# transcripts for web pages


def public_conversation(conv: Conversation) -> dict[str, Any]:
    """A conversation as a web page may show it: no dynamic variables (ibid_call is a bearer credential)
    and no phone number."""
    return {
        "id": conv.id,
        "status": conv.status,
        "start_unix": conv.start_unix,
        "transcript": [{"role": t.role, "text": t.text, "t_s": t.t_s} for t in conv.transcript],
    }
