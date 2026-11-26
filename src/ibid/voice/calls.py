"""Ibid's side of a call: the weekly outbound call, the answer to ElevenLabs' question about who is calling
in, and browser sessions for the public demo.

Identity always rides on a token Ibid signs (dynamic variable ibid_call). A narrator token goes out only on
a call Ibid places to that narrator, or to an inbound caller whose number a narrator confirmed on such a
call; everyone else gets a guest token, which reaches only the public demo family.
"""

import json
import logging
import sqlite3
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ibid import calltoken, db, familyfile, schedule
from ibid.context import Ctx
from ibid.pipeline.rows import household_id, load_family, load_narrator, match_phone
from ibid.providers.elevenlabs import Conversation
from ibid.voice import agentcfg
from ibid.voice.agentcfg import Opening

log = logging.getLogger(__name__)

AGENT_KEY = "elevenlabs.agent_id"
PHONE_NUMBER_KEY = "elevenlabs.phone_number_id"
LLM_SECRET_KEY = "elevenlabs.llm_secret_id"
CALL_TOKEN_TTL_S = 6 * 3600
MAX_LATE_S = 2 * 3600
GUEST_NAME = "there"
INIT_TYPE = "conversation_initiation_client_data"
TITLE_CHARS = 120
DAY_S = 86400.0


class NotConfigured(Exception):
    """The ElevenLabs agent or phone number has not been set up (POST /api/setup/agent)."""


def _now(ctx: Ctx) -> int:
    return int(ctx.clock().timestamp())


def variables(token: str, kind: Opening, name: str, family: str, last_topic: str = "") -> dict[str, str]:
    """The dynamic variables for one call; every call sends all of them (ElevenLabs requires each one the
    agent defines). Only ibid_call identifies anyone, and only because Ibid signed it."""
    named = kind in ("narrator", "verify")
    return {
        "ibid_call": token,
        "narrator_name": familyfile.flat(name) if named else GUEST_NAME,
        "family_name": "" if kind == "guest" else familyfile.flat(family),
        "verify_name": "1" if kind == "verify" else "0",
        "last_topic": "" if kind == "guest" else familyfile.flat(last_topic)[:TITLE_CHARS],
        "opening": agentcfg.opening(kind, name, family),
    }


def guest_variables(ctx: Ctx) -> dict[str, str]:
    token = calltoken.issue_guest(calltoken.derive_key(ctx.secrets.init), _now(ctx))
    return variables(token, "guest", GUEST_NAME, "")


def narrator_token(ctx: Ctx, narrator_id: int) -> str:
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


async def place_outbound(ctx: Ctx, narrator_id: int, due_unix: int | None = None) -> str | None:
    """Phone a narrator for their weekly call; returns the conversation id, or None when the call is no
    longer due (too late, no number, already called this week).

    A number nobody has confirmed yet gets the identity opening ("Hi, is this Walt?") and verify_name=1;
    ingest then asks Jev whether the person who answered confirmed it."""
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
    agent_id = db.kv_get(conn, AGENT_KEY)
    number_id = db.kv_get(conn, PHONE_NUMBER_KEY)
    if not agent_id or not number_id:
        raise NotConfigured("no ElevenLabs agent or phone number set up; run POST /api/setup/agent first")
    family = load_family(conn, narrator.family_id)
    kind: Opening = "narrator" if narrator.phone_verified_at else "verify"
    sent = variables(
        narrator_token(ctx, narrator.id), kind, narrator.name, family.name, last_topic(conn, narrator.id)
    )
    conv_id = await ctx.elevenlabs.outbound_call(agent_id, number_id, narrator.phone_e164, sent)
    placed = {"at": schedule.as_utc(now).isoformat(), "conv_id": conv_id}
    db.kv_set(conn, schedule.placed_key(narrator.id), json.dumps(placed))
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
    except sqlite3.OperationalError as exc:
        log.warning("init webhook could not read the database, answering as a guest: %s", exc)
        found = None
    return init_data(found if found is not None else guest_variables(ctx))


# browser sessions for the public demo


def public_family_id(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT id FROM families WHERE public=1 ORDER BY id LIMIT 1").fetchone()
    return None if row is None else int(row[0])


async def browser_session(ctx: Ctx, agent_id: str) -> dict[str, Any]:
    """A signed ElevenLabs URL plus a fresh guest token: the caller can only reach the public demo family."""
    signed_url = await ctx.elevenlabs.signed_url(agent_id)
    return {"signed_url": signed_url, "dynamic_variables": guest_variables(ctx)}


class SessionLimiter:
    """In-memory limit on browser sessions: per_ip per window_s for each client address, daily in total."""

    def __init__(
        self,
        per_ip: int = 10,
        window_s: float = 60.0,
        daily: int = 200,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.per_ip = per_ip
        self.window_s = window_s
        self.daily = daily
        self.clock = clock
        self._recent: dict[str, deque[float]] = {}
        self._day: deque[float] = deque()

    def allow(self, ip: str) -> bool:
        now = self.clock()
        while self._day and self._day[0] <= now - DAY_S:
            self._day.popleft()
        if len(self._day) >= self.daily:
            return False
        for addr in list(self._recent):
            seen = self._recent[addr]
            while seen and seen[0] <= now - self.window_s:
                seen.popleft()
            if not seen:
                del self._recent[addr]
        seen = self._recent.setdefault(ip, deque())
        if len(seen) >= self.per_ip:
            return False
        seen.append(now)
        self._day.append(now)
        return True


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
