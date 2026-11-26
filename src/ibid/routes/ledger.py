"""The decision ledger and the connector log. Anonymous viewers get only rows that belong to the public demo
family's calls, claims and stories (decisions) or that cannot name any family (connector log)."""

from typing import Any

from fastapi import APIRouter, Request, Response

from ibid.routes import ctx_of
from ibid.routes.families import is_admin, not_found, ok, private_subject, subject_family, visible_family

router = APIRouter()
DEFAULT_LIMIT = 50
MAX_LIMIT = 200


def clamp(limit: int) -> int:
    return max(1, min(limit, MAX_LIMIT))


@router.get("/api/ledger/decisions")
async def decisions(request: Request, limit: int = DEFAULT_LIMIT, family: str | None = None) -> Response:
    ctx = ctx_of(request)
    admin = is_admin(request)
    conn = ctx.conn
    where = ["1=1"]
    args: list[Any] = []
    fam = f"({subject_family('d')})"
    if family is not None:
        found = visible_family(conn, family, admin)
        if found is None:
            return not_found()
        where.append(f"{fam}=?")
        args.append(found["id"])
    if not admin:
        where.append(f"{fam} IN (SELECT id FROM families WHERE public=1)")
        where.append(f"NOT {private_subject('d')}")
    rows = conn.execute(
        "SELECT d.id, d.kind, d.subject_type, d.subject_id, d.p, d.confidence, d.action, d.created_at "
        f"FROM decisions d WHERE {' AND '.join(where)} ORDER BY d.id DESC LIMIT ?",
        [*args, clamp(limit)],
    ).fetchall()
    return ok([dict(r) for r in rows])


@router.get("/api/ledger/gateway")
async def gateway(request: Request, limit: int = DEFAULT_LIMIT) -> Response:
    """Anonymous viewers see only calls stamped with the public family's id: rows made for another family or
    with no family at all stay hidden."""
    ctx = ctx_of(request)
    admin = is_admin(request)
    where = "" if admin else " WHERE family_id IN (SELECT id FROM families WHERE public=1)"
    rows = ctx.conn.execute(
        "SELECT provider, method, path, status, ms, created_at FROM gateway_log"
        f"{where} ORDER BY id DESC LIMIT ?",
        (clamp(limit),),
    ).fetchall()
    return ok([{**dict(r), "path": str(r["path"]).split("?", 1)[0]} for r in rows])
