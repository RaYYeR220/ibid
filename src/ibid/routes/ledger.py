"""The decision ledger and the connector log. Anonymous viewers get only rows that belong to the public demo
family's calls, claims and stories (decisions) or that cannot name any family (connector log)."""

import re
from typing import Any

from fastapi import APIRouter, Request, Response

from ibid.routes.families import is_admin, not_found, ok, subject_family, visible_family
from ibid.routes import ctx_of

router = APIRouter()
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
GATEWAY_SCAN = 1000
_NAMESPACE = re.compile(r"/namespaces/([^/]+)")
FAMILY_SPECIFIC = {"box", "flymachines"}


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
        where.append(
            "NOT (d.subject_type='claim' AND EXISTS (SELECT 1 FROM claims c JOIN stories s ON s.id=c.story_id "
            "WHERE c.id=d.subject_id AND s.status!='active'))"
        )
    rows = conn.execute(
        "SELECT d.id, d.kind, d.subject_type, d.subject_id, d.p, d.confidence, d.action, d.created_at "
        f"FROM decisions d WHERE {' AND '.join(where)} ORDER BY d.id DESC LIMIT ?",
        [*args, clamp(limit)],
    ).fetchall()
    return ok([dict(r) for r in rows])


def anonymous_gateway_ok(provider: str, path: str, public_namespaces: set[str]) -> bool:
    """Whether a connector call says nothing about a private family: no Box folders, Fly apps or ElevenLabs
    conversations, and Pinecone only inside the public namespace."""
    if provider in FAMILY_SPECIFIC:
        return False
    if provider == "elevenlabs" and ("/conversations" in path or "outbound-call" in path):
        return False
    ns = _NAMESPACE.search(path)
    return ns is None or ns.group(1) in public_namespaces


@router.get("/api/ledger/gateway")
async def gateway(request: Request, limit: int = DEFAULT_LIMIT) -> Response:
    ctx = ctx_of(request)
    admin = is_admin(request)
    n = clamp(limit)
    rows = ctx.conn.execute(
        "SELECT provider, method, path, status, ms, created_at FROM gateway_log ORDER BY id DESC LIMIT ?",
        (n if admin else GATEWAY_SCAN,),
    ).fetchall()
    public_ns = {
        r[0] for r in ctx.conn.execute("SELECT pinecone_ns FROM families WHERE public=1 AND pinecone_ns IS NOT NULL")
    }
    out: list[dict[str, Any]] = []
    for r in rows:
        path = str(r["path"]).split("?", 1)[0]
        if not admin and not anonymous_gateway_ok(r["provider"], path, public_ns):
            continue
        out.append({**dict(r), "path": path})
        if len(out) == n:
            break
    return ok(out)
