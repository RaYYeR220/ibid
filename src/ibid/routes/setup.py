"""One-time provisioning, admin secret only: the ElevenLabs agent (and its phone number) and the hourly waker.
Both are idempotent: running them again updates what exists."""

import logging
import re
import sqlite3

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from ibid import db, dbwriter
from ibid.dbwriter import Write
from ibid.gateway import GatewayError
from ibid.routes import NO_STORE, authorized, ctx_of, error, json_object, unauthorized
from ibid.routes.hooks import webhook_secret
from ibid.voice import agentcfg, calls

log = logging.getLogger(__name__)

router = APIRouter()
WAKE_PATH = "/hooks/wake"
WAKER_APP_KEY = "waker.app"
WAKER_MACHINE_KEY = "waker.machine_id"
_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class AgentSetup(BaseModel):
    voice_id: str | None = None
    llm_secret_id: str | None = None
    phone_number_id: str | None = None
    sprite_url: str | None = None


class WakerSetup(BaseModel):
    org_slug: str | None = None
    app: str | None = None
    sprite_url: str | None = None


async def _body[T: BaseModel](request: Request, model: type[T]) -> T | None:
    raw = await json_object(request)
    if raw is None:
        return None
    try:
        return model.model_validate(raw)
    except ValidationError:
        return None


def _store(values: dict[str, str]) -> Write:
    def write(conn: sqlite3.Connection) -> None:
        for key, value in values.items():
            db.kv_set(conn, key, value)

    return write


@router.post("/api/setup/agent")
async def setup_agent(request: Request) -> Response:
    """Create or update Ibid's ElevenLabs agent and remember its id; with phone_number_id, point that
    imported number at the agent. llm_secret_id is the ElevenLabs workspace secret holding Ibid's LLM
    bearer secret (remembered once given)."""
    ctx = ctx_of(request)
    if not authorized(request, ctx.secrets.admin):
        return unauthorized()
    req = await _body(request, AgentSetup)
    if req is None:
        return error(400, "expected a JSON object with voice_id, llm_secret_id, phone_number_id, sprite_url")
    conn = ctx.conn
    voice = req.voice_id or ctx.settings.voice_id
    secret_id = req.llm_secret_id or db.kv_get(conn, calls.LLM_SECRET_KEY)
    if not voice or not secret_id:
        return error(400, "voice_id and llm_secret_id are required (in the body, or IBID_VOICE_ID)")
    if any(v and not _ID.match(v) for v in (voice, secret_id, req.phone_number_id)):
        return error(400, "ids may only contain letters, digits, '-' and '_'")
    try:
        cfg = agentcfg.build(ctx.settings, voice, req.sprite_url or ctx.settings.sprite_url, llm_secret_id=secret_id)
    except ValueError as exc:
        return error(400, str(exc))
    current = db.kv_get(conn, calls.AGENT_KEY)
    try:
        try:
            agent_id = await ctx.elevenlabs.upsert_agent(cfg, current)
        except GatewayError as exc:
            if current is None or exc.status != 404:
                raise
            log.warning("agent %s is gone at ElevenLabs; creating a new one", current)
            agent_id = await ctx.elevenlabs.upsert_agent(cfg, None)
        await dbwriter.write(ctx.writer, conn, _store({calls.AGENT_KEY: agent_id, calls.LLM_SECRET_KEY: secret_id}))
        number = db.kv_get(conn, calls.PHONE_NUMBER_KEY)
        assign = req.phone_number_id or (number if agent_id != current else None)
        if assign:
            await ctx.elevenlabs.assign_number(assign, agent_id)
            await dbwriter.write(ctx.writer, conn, _store({calls.PHONE_NUMBER_KEY: assign}))
            number = assign
    except GatewayError as exc:
        log.warning("agent setup failed at %s: %s", exc.provider, exc.status)
        return error(502, f"{exc.provider} refused the request (HTTP {exc.status})")
    return JSONResponse({"agent_id": agent_id, "phone_number_id": number}, headers=NO_STORE)


@router.get("/api/setup/el-init-secret")
async def el_init_secret(request: Request) -> Response:
    """The Authorization header value to give ElevenLabs for the init webhook: a subkey of the init secret,
    so the init secret (which also derives the call-token key) never leaves the Sprite."""
    ctx = ctx_of(request)
    if not authorized(request, ctx.secrets.admin):
        return unauthorized()
    return JSONResponse({"authorization": f"Bearer {webhook_secret(ctx.secrets.init)}"}, headers=NO_STORE)


@router.post("/api/setup/waker")
async def setup_waker(request: Request) -> Response:
    """Create (once) the Fly app and scheduled Machine that posts to /hooks/wake every hour."""
    ctx = ctx_of(request)
    if not authorized(request, ctx.secrets.admin):
        return unauthorized()
    req = await _body(request, WakerSetup)
    if req is None:
        return error(400, "expected a JSON object with org_slug, app, sprite_url")
    org = req.org_slug or ctx.settings.fly_org
    if not org or not _SLUG.match(org):
        return error(400, "a Fly org slug is required (org_slug in the body, or IBID_FLY_ORG)")
    app = req.app or f"ibid-waker-{org}"
    if not _SLUG.match(app):
        return error(400, "the app name may only contain lowercase letters, digits and '-'")
    try:
        url = agentcfg.sprite_base(req.sprite_url or ctx.settings.sprite_url) + WAKE_PATH
    except ValueError as exc:
        return error(400, str(exc))
    if ctx.fly is None:
        return error(503, "no Fly Machines connection")
    try:
        machine_id = await ctx.fly.ensure_waker(app, org, url=url, secret=ctx.secrets.wake)
    except GatewayError as exc:
        log.warning("waker setup failed at %s: %s", exc.provider, exc.status)
        return error(502, f"{exc.provider} refused the request (HTTP {exc.status})")
    await dbwriter.write(ctx.writer, ctx.conn, _store({WAKER_APP_KEY: app, WAKER_MACHINE_KEY: machine_id}))
    return JSONResponse({"app": app, "machine_id": machine_id}, headers=NO_STORE)
