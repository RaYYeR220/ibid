"""The agent's computer: what the Sprite is doing, in numbers. Names and counts only, no connection ids.
Anonymous viewers get a minimal, briefly cached view; the admin bearer gets the full one."""

import json
import os
import time
from typing import Any

from fastapi import APIRouter, Request, Response

from ibid import db, sprite
from ibid.gateway import IDS_KEY
from ibid.routes import ctx_of
from ibid.routes.families import is_admin, ok
from ibid.schedule import WAKE_KEY
from ibid.worker import ACTIVITY_KEY

router = APIRouter()
CHECKPOINTS_SHOWN = 10
ANONYMOUS_CACHE_S = 5.0


def _unix(raw: str | None) -> int | None:
    try:
        return int(float(raw)) if raw else None
    except ValueError:
        return None


async def _checkpoints() -> list[sprite.CheckpointInfo]:
    found = await sprite.list_checkpoints()
    return sorted(found, key=lambda c: c.created_at or "", reverse=True)


@router.get("/api/computer")
async def computer(request: Request) -> Response:
    ctx = ctx_of(request)
    admin = is_admin(request)
    cache: dict[str, Any] | None = getattr(request.app.state, "computer_cache", None)
    if cache is None:
        cache = request.app.state.computer_cache = {}
    if not admin and cache and time.monotonic() - cache["at"] < ANONYMOUS_CACHE_S:
        return ok(cache["body"])
    conn = ctx.conn
    checkpoints = await _checkpoints()
    by_status: dict[str, int] = {}
    by_kind: dict[str, dict[str, int]] = {}
    for r in conn.execute("SELECT kind, status, COUNT(*) AS n FROM jobs GROUP BY kind, status ORDER BY kind, status"):
        by_status[r["status"]] = by_status.get(r["status"], 0) + r["n"]
        by_kind.setdefault(r["kind"], {})[r["status"]] = r["n"]
    try:
        ids = json.loads(db.kv_get(conn, IDS_KEY) or "{}")
    except ValueError:
        ids = {}
    base: dict[str, Any] = {
        "sprite": {"url": ctx.settings.sprite_url or None, "name": os.environ.get("SPRITE_NAME") or None},
        "last_wake_unix": _unix(db.kv_get(conn, WAKE_KEY)),
        "providers": sorted(ids) if isinstance(ids, dict) else [],
        "version": os.environ.get("IBID_VERSION", "dev"),
    }
    if admin:
        return ok(
            {
                **base,
                "checkpoints": [
                    {"id": c.id, "created_at": c.created_at, "comment": c.comment}
                    for c in checkpoints[:CHECKPOINTS_SHOWN]
                ],
                "jobs": {"by_status": by_status, "by_kind": by_kind},
                "last_brain_activity_unix": _unix(db.kv_get(conn, ACTIVITY_KEY)),
            }
        )
    body = {
        **base,
        "checkpoints": {"count": len(checkpoints), "times": [c.created_at for c in checkpoints[:CHECKPOINTS_SHOWN]]},
        "jobs": {"queued_or_running": by_status.get("queued", 0) + by_status.get("running", 0)},
    }
    cache.update(at=time.monotonic(), body=body)
    return ok(body)
