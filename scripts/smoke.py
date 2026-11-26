"""Live check of every Sprites Connector, run inside the Sprite:

    uv run python scripts/smoke.py [--write]

Prints provider | check | status | ms | note for each check. Without --write nothing is created at a provider
(Pinecone upsert and Box upload are skipped), except that ensure_index may create the Pinecone index if it is
missing. With --write the Pinecone record is deleted again afterwards (best effort), and Box, which the
connector does not let us delete from, reuses one fixed folder and file (new versions only). Connection ids and long hex strings are masked to their last four
characters. Exit code 1 when a required check fails."""

import argparse
import asyncio
import re
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field

import httpx

from ibid import db
from ibid.config import get_settings
from ibid.context import Ctx, build_ctx
from ibid.gateway import GatewayClient, GatewayError
from ibid.config import load_secrets

MASK_KEEP = 4
_LONG_HEX = re.compile(r"\b[0-9a-fA-F]{32,}\b")
OPEN_METEO_ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
STROUDSBURG = (40.9865, -75.1946)
EXPECTED_MM = 80.1
LOC_URL = "https://www.loc.gov/collections/chronicling-america/"
SMOKE_NS = "smoke"
SMOKE_RECORD = "smoke-1"
SMOKE_FOLDER = "Ibid smoke"
SMOKE_FILE = "ibid-smoke.md"
PINECONE_TRIES = 6
PINECONE_WAIT_S = 3.0


def mask(value: str) -> str:
    return "****" + value[-MASK_KEEP:] if len(value) > MASK_KEEP else "****"


def mask_text(text: str, secrets: Sequence[str] = ()) -> str:
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(secret, mask(secret))
    return _LONG_HEX.sub(lambda m: mask(m.group(0)), text)


@dataclass
class Check:
    provider: str
    name: str
    run: Callable[[], Awaitable[str]]
    required: bool = True


@dataclass
class Result:
    provider: str
    check: str
    status: str
    ms: int
    note: str
    required: bool = True
    error: str = field(default="")


async def run_checks(checks: Sequence[Check], secrets: Sequence[str] = ()) -> list[Result]:
    results: list[Result] = []
    for c in checks:
        started = time.monotonic()
        try:
            note, error, status = await c.run(), "", "ok"
        except GatewayError as exc:
            note, error, status = "", f"{exc.provider} {exc.status}: {exc.message}", "FAIL"
        except Exception as exc:
            note, error, status = "", f"{type(exc).__name__}: {exc}", "FAIL"
        ms = int((time.monotonic() - started) * 1000)
        error = mask_text(error, secrets)
        results.append(
            Result(c.provider, c.name, status, ms, mask_text(note, secrets) if status == "ok" else error[:120], c.required, error)
        )
    return results


def render(results: Sequence[Result]) -> str:
    rows = [("provider", "check", "status", "ms", "note")] + [
        (r.provider, r.check, r.status, str(r.ms), r.note) for r in results
    ]
    widths = [max(len(row[i]) for row in rows) for i in range(4)]
    lines = [" | ".join(cell.ljust(widths[i]) for i, cell in enumerate(row[:4])) + " | " + row[4] for row in rows]
    lines.insert(1, "-+-".join("-" * w for w in widths) + "-+-----")
    return "\n".join(lines)


def summarise(results: Sequence[Result]) -> str:
    failed = [r for r in results if r.status != "ok"]
    if not failed:
        return "all checks passed"
    lines = [f"{len(failed)} check(s) failed:"]
    lines += [f"- {r.provider} / {r.check}{'' if r.required else ' (optional)'}: {r.error}" for r in failed]
    return "\n".join(lines)


def exit_code(results: Sequence[Result]) -> int:
    return 1 if any(r.status != "ok" and r.required for r in results) else 0


def is_challenge(status: int, headers: Mapping[str, str], body: str) -> bool:
    lowered = {k.lower(): v for k, v in headers.items()}
    if lowered.get("cf-mitigated", "").lower() == "challenge":
        return True
    return status in (403, 429, 503) and ("just a moment" in body.lower() or "cf-chl" in body.lower())


async def _delete_record(gw: GatewayClient, index: str) -> str:
    """Best effort: the smoke record has a fixed id in its own namespace, so a failed delete leaves one row."""
    try:
        await gw.request(
            "pinecone",
            "POST",
            f"/indexes/{index}/records/namespaces/{SMOKE_NS}/delete",
            json={"ids": [SMOKE_RECORD]},
            headers={"X-Pinecone-API-Version": "2025-04"},
        )
    except GatewayError as exc:
        return f"cleanup skipped ({exc.status}); record {SMOKE_RECORD} stays in namespace '{SMOKE_NS}'"
    return f"cleanup: deleted {SMOKE_RECORD}"


def build_checks(ctx: Ctx, http: httpx.AsyncClient, write: bool) -> list[Check]:
    gw = ctx.gw
    assert gw is not None
    models = ctx.settings.models

    async def gateway_list() -> str:
        found = await gw.discover()
        return f"{len(found)} connections: " + ", ".join(f"{p}={mask(i)}" for p, i in sorted(found.items()))

    async def ollama() -> str:
        started = time.monotonic()
        ttft: float | None = None
        text = ""
        messages = [{"role": "user", "content": "Reply with the single word: ready"}]
        async for chunk in ctx.ollama.stream_chat(messages, models.brain):
            delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
            if delta.get("content"):
                ttft = ttft if ttft is not None else time.monotonic() - started
                text += delta["content"]
        if ttft is None:
            raise RuntimeError("the model streamed no content")
        return f"{models.brain}: ttft {int(ttft * 1000)} ms, reply {text.strip()[:30]!r}"

    async def jev() -> str:
        out = await ctx.jev.noul("smoke", "Is the sky blue on a clear day?", {"note": "connector smoke test"}, ("family", 0))
        return f"p={out.p:.2f} (decision {out.decision_id})"

    async def pinecone() -> str:
        await ctx.pinecone.ensure_index()
        index = ctx.settings.pinecone_index
        if not write:
            return f"index {index} present (read-only; --write adds upsert+search)"
        record = {
            "_id": SMOKE_RECORD,
            "text": "The creek took the old bridge in the August flood.",
            "story_id": 0,
            "telling_id": 0,
            "narrator_id": 0,
            "family_id": 0,
        }
        await ctx.pinecone.upsert(SMOKE_NS, [record])
        found = ""
        try:
            for _ in range(PINECONE_TRIES):
                hits = await ctx.pinecone.search(SMOKE_NS, "flood that destroyed a bridge", top_k=1, rerank=False)
                if hits:
                    found = f"upsert + search round trip ok (top hit {hits[0].id}, score {hits[0].score:.2f})"
                    break
                await asyncio.sleep(PINECONE_WAIT_S)
        finally:
            cleanup = await _delete_record(gw, index)
        if not found:
            raise RuntimeError(f"upserted record not searchable after retries; {cleanup}")
        return f"{found}; {cleanup}"

    async def box() -> str:
        items = await ctx.box.list_folder("0")
        if not write:
            return f"root lists {len(items)} items (read-only; --write adds upload/download/version)"
        folder = await ctx.box.ensure_folder("0", SMOKE_FOLDER)
        existing = {i.name: i for i in await ctx.box.list_folder(folder)}
        first = b"# ibid smoke\nversion one\n"
        item = existing.get(SMOKE_FILE)
        item = await ctx.box.upload(folder, SMOKE_FILE, first) if item is None else await ctx.box.upload_version(item.id, first)
        if await ctx.box.download(item.id) != first:
            raise RuntimeError("downloaded content differs from what was uploaded")
        second = first + b"version two\n"
        newer = await ctx.box.upload_version(item.id, second, if_match_etag=item.etag)
        if await ctx.box.download(newer.id) != second:
            raise RuntimeError("new version content differs")
        return f"root {len(items)} items; upload, download and version ok in '{SMOKE_FOLDER}'"

    async def apify() -> str:
        if ctx.apify is None:
            raise RuntimeError("no apify client")
        items = await ctx.apify.run("apify/rag-web-browser", {"query": "https://example.com", "maxResults": 1})
        if not items:
            raise RuntimeError("the actor returned no results")
        return "1 result (billed per run, about a cent)"

    async def elevenlabs() -> str:
        agents = await gw.request("elevenlabs", "GET", "/v1/convai/agents", params={"page_size": 5})
        numbers = await ctx.elevenlabs.phone_numbers()
        listed = agents.json().get("agents", [])
        return f"{len(listed)} agents, {len(numbers)} phone numbers"

    async def fly() -> str:
        if not ctx.settings.fly_org:
            raise RuntimeError("IBID_FLY_ORG is not set (the Machines list needs the org slug)")
        resp = await gw.request("flymachines", "GET", "/v1/apps", params={"org_slug": ctx.settings.fly_org})
        data = resp.json()
        apps = data.get("apps", data) if isinstance(data, dict) else data
        return f"{len(apps)} apps in org {ctx.settings.fly_org}"

    async def open_meteo() -> str:
        lat, lon = STROUDSBURG
        resp = await http.get(
            OPEN_METEO_ARCHIVE,
            params={
                "latitude": lat,
                "longitude": lon,
                "start_date": "1955-08-18",
                "end_date": "1955-08-18",
                "daily": "precipitation_sum",
                "timezone": "America/New_York",
            },
        )
        resp.raise_for_status()
        mm = resp.json()["daily"]["precipitation_sum"][0]
        if mm is None or abs(float(mm) - EXPECTED_MM) > 0.05:
            raise RuntimeError(f"expected {EXPECTED_MM} mm on 1955-08-18, got {mm}")
        return f"1955-08-18 Stroudsburg = {mm} mm"

    async def loc() -> str:
        resp = await http.get(LOC_URL, params={"q": "flood", "fo": "json", "c": 1})
        challenged = is_challenge(resp.status_code, dict(resp.headers), resp.text[:2000])
        if challenged or resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}, Cloudflare challenge: {'yes' if challenged else 'no'}")
        return f"HTTP {resp.status_code}, Cloudflare challenge: no"

    return [
        Check("gateway", "list connections", gateway_list),
        Check("ollama", "tiny chat + ttft", ollama),
        Check("typesafe", "jev noul", jev),
        Check("pinecone", "ensure_index" + (" + upsert/search" if write else ""), pinecone),
        Check("box", "list root" + (" + upload/version" if write else ""), box),
        Check("apify", "rag-web-browser x1", apify),
        Check("elevenlabs", "agents + phone numbers", elevenlabs),
        Check("flymachines", "list apps", fly),
        Check("open-meteo", "archive 1955-08-18", open_meteo),
        Check("loc.gov", "reachability", loc, required=False),
    ]


async def main(write: bool) -> int:
    settings = get_settings()
    conn = db.connect(settings.data_dir / "ibid.db")
    db.migrate(conn)
    conn.execute("PRAGMA busy_timeout=5000")
    async with (
        httpx.AsyncClient(timeout=60.0, follow_redirects=True, headers={"User-Agent": "ibid-smoke/0.1"}) as http,
        GatewayClient(conn=conn, ids=settings.connection_ids) as gw,
    ):
        ctx = build_ctx(settings, conn, gw, http, load_secrets(settings.data_dir))
        try:
            await gw.discover()
        except GatewayError:
            pass
        results = await run_checks(build_checks(ctx, http, write), secrets=list(gw.ids.values()))
    conn.close()
    print(render(results))
    print()
    print(summarise(results))
    return exit_code(results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Live smoke test of every connector, run inside the Sprite.")
    parser.add_argument("--write", action="store_true", help="also create test data (Pinecone 'smoke' namespace, Box folder)")
    sys.exit(asyncio.run(main(parser.parse_args().write)))
