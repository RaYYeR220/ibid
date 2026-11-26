"""The agent's computer: what the Sprite is doing, in numbers. Names and counts only, no connection ids."""

import json
import os

from fastapi import APIRouter, Request, Response

from ibid import db, sprite
from ibid.gateway import IDS_KEY
from ibid.routes import ctx_of
from ibid.routes.families import ok
from ibid.schedule import WAKE_KEY
from ibid.worker import ACTIVITY_KEY

router = APIRouter()
CHECKPOINTS_SHOWN = 10


def _unix(raw: str | None) -> int | None:
    try:
        return int(float(raw)) if raw else None
    except ValueError:
        return None


@router.get("/api/computer")
async def computer(request: Request) -> Response:
    ctx = ctx_of(request)
    conn = ctx.conn
    checkpoints = await sprite.list_checkpoints()
    by_status: dict[str, int] = {}
    by_kind: dict[str, dict[str, int]] = {}
    for r in conn.execute("SELECT kind, status, COUNT(*) AS n FROM jobs GROUP BY kind, status ORDER BY kind, status"):
        by_status[r["status"]] = by_status.get(r["status"], 0) + r["n"]
        by_kind.setdefault(r["kind"], {})[r["status"]] = r["n"]
    try:
        ids = json.loads(db.kv_get(conn, IDS_KEY) or "{}")
    except ValueError:
        ids = {}
    return ok(
        {
            "sprite": {"url": ctx.settings.sprite_url or None, "name": os.environ.get("SPRITE_NAME") or None},
            "checkpoints": [
                {"id": c.id, "created_at": c.created_at, "comment": c.comment} for c in checkpoints[-CHECKPOINTS_SHOWN:]
            ],
            "jobs": {"by_status": by_status, "by_kind": by_kind},
            "last_wake_unix": _unix(db.kv_get(conn, WAKE_KEY)),
            "last_brain_activity_unix": _unix(db.kv_get(conn, ACTIVITY_KEY)),
            "providers": sorted(ids) if isinstance(ids, dict) else [],
            "version": os.environ.get("IBID_VERSION", "dev"),
        }
    )
