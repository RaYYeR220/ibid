"""The decision ledger and the connector log.

Decisions: anonymous viewers get only rows whose subject resolves to the public demo family and is not, and
does not hang off, a story that is held back (private or merged).
Connector log: anonymous viewers get only rows stamped with the public family's id (rows with no family never
show), and of those only paths that name nothing private: no Box, Fly Machines, ElevenLabs conversations,
outbound calls or phone numbers, Pinecone only in the public namespace; opaque ids in paths are replaced by
":id". The admin bearer sees every row as logged (query strings are never stored or shown).
"""

import re
from typing import Any

from fastapi import APIRouter, Request, Response

from ibid.routes import ctx_of
from ibid.routes.families import is_admin, not_found, ok, private_subject, subject_family, visible_family

router = APIRouter()
DEFAULT_LIMIT = 50
_NAMESPACE = re.compile(r"/namespaces/([^/]+)")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_OPAQUE = re.compile(r"^[A-Za-z0-9_-]{16,}$")
FAMILY_SPECIFIC = frozenset({"box", "flymachines"})
ELEVENLABS_PRIVATE = ("/conversations", "/outbound-call", "/phone-numbers")
MAX_LIMIT = 200
SCAN = 1000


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


def redact_path(path: str) -> str:
    """Replace path segments that look like ids (all digits, UUIDs, 16+ opaque characters) with ':id'."""
    parts = path.split("/")
    return "/".join(
        ":id" if p and (p.isdigit() or _UUID.match(p) or _OPAQUE.match(p)) else p for p in parts
    )


def anonymous_gateway_ok(provider: str, path: str, public_namespaces: set[str]) -> bool:
    if provider in FAMILY_SPECIFIC:
        return False
    if provider == "elevenlabs" and any(marker in path for marker in ELEVENLABS_PRIVATE):
        return False
    ns = _NAMESPACE.search(path)
    return ns is None or ns.group(1) in public_namespaces


@router.get("/api/ledger/gateway")
async def gateway(request: Request, limit: int = DEFAULT_LIMIT) -> Response:
    """Anonymous viewers see only calls stamped with the public family's id: rows made for another family or
    with no family at all stay hidden."""
    ctx = ctx_of(request)
    admin = is_admin(request)
    n = clamp(limit)
    where = "" if admin else " WHERE family_id IN (SELECT id FROM families WHERE public=1)"
    rows = ctx.conn.execute(
        "SELECT provider, method, path, status, ms, created_at FROM gateway_log"
        f"{where} ORDER BY id DESC LIMIT ?",
        (n if admin else SCAN,),
    ).fetchall()
    public_ns = {
        r[0] for r in ctx.conn.execute("SELECT pinecone_ns FROM families WHERE public=1 AND pinecone_ns IS NOT NULL")
    }
    out: list[dict[str, Any]] = []
    for r in rows:
        path = str(r["path"]).split("?", 1)[0]
        if not admin:
            if not anonymous_gateway_ok(r["provider"], path, public_ns):
                continue
            path = redact_path(path)
        out.append({**dict(r), "path": path})
        if len(out) == n:
            break
    return ok(out)
