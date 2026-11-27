from typing import Any

from ibid import calltoken, jobs, server, worker
from ibid.context import Ctx
from ibid.gateway import current_family
from ibid.voice import brain
from tests.fakes import FakeOllama, call_token, content_chunk


async def test_gateway_rows_stamped_with_family_from_job_and_brain(ctx: Ctx, halloran: dict[str, int]) -> None:
    conn = ctx.conn
    conn.execute("INSERT INTO families(id, slug, name, pinecone_ns, public) VALUES(2, 'guestbook', 'G', 'guestbook', 1)")
    conn.execute("INSERT INTO claims(id, story_id, text, kind) VALUES(1, 10, 'rain', 'weather')")
    seen: dict[str, int | None] = {}

    def handler(name: str) -> Any:
        async def run(_: Ctx, payload: dict[str, Any]) -> None:
            seen[name] = current_family.get()

        return run

    cases = {
        "family": (jobs.BOXSYNC, {"family_id": 2}, 2),
        "claim": (jobs.RESEARCH, {"claim_id": 1}, 1),
        "story": (jobs.CHAPTER, {"story_id": 10}, 1),
        "narrator": (jobs.OUTBOUND, {"narrator_id": 2}, 1),
        "poll": (jobs.POLL, {}, None),
    }
    for name, (kind, payload, expected) in cases.items():
        job = jobs.Job(1, kind, payload, 1)
        await worker.execute(ctx, job, {kind: handler(name)})
        assert seen[name] == expected, name
    assert current_family.get() is None

    server.prepare(ctx)
    ctx.conn.execute("PRAGMA busy_timeout=200")
    observed: list[int | None] = []

    class Spy(FakeOllama):
        async def stream_chat(self, messages, model, tools=None):  # type: ignore[no-untyped-def]
            observed.append(current_family.get())
            async for c in super().stream_chat(messages, model, tools):
                yield c

    try:
        for token, expected in ((call_token(ctx, 1), 1), (calltoken.issue_guest(calltoken.derive_key(ctx.secrets.init), int(ctx.clock().timestamp())), 2), ("junk", None)):
            spy = Spy()
            spy.queue(content_chunk("Hi"))
            ctx.ollama = spy  # type: ignore[assignment]
            req = brain.ChatRequest(messages=[{"role": "system", "content": f"p [[ibid_call={token}]]"}, {"role": "user", "content": "hello"}])
            _ = [c async for c in brain.reply(ctx, req)]
            await brain.drain(ctx)
            assert observed[-1] == expected, token
    finally:
        if ctx.writer is not None:
            ctx.writer.close()


async def test_unsettled_call_job_unattributed(ctx: Ctx, halloran: dict[str, int]) -> None:
    conn = ctx.conn
    conn.execute("INSERT INTO families(id, slug, name, pinecone_ns, public) VALUES(2, 'guestbook', 'G', 'guestbook', 1)")
    conn.execute("INSERT INTO narrators(id, family_id, name, relation) VALUES(20, 2, 'Guest', 'guest')")
    conn.execute(
        "INSERT INTO calls(id, narrator_id, el_conversation_id, direction, status) VALUES"
        "(11, NULL, 'c_new', 'inbound', 'inbound'),"
        "(12, NULL, 'c_parked', 'inbound', 'parked'),"
        "(13, 20, 'c_guest', 'inbound', 'ingested'),"
        "(14, 2, 'c_june', 'outbound', 'inbound'),"
        "(15, NULL, 'c_unfiled', 'browser', 'ingested')"
    )
    expected = {"c_missing": None, "c_new": None, "c_parked": None, "c_guest": 2, "c_june": 1, "c_unfiled": None}
    for conv, family in expected.items():
        assert worker.job_family(conn, {"conv_id": conv}) == family, conv


async def test_brain_attributes_only_verified_or_guest_tokens(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute("INSERT INTO families(id, slug, name, pinecone_ns, public) VALUES(2, 'guestbook', 'G', 'guestbook', 1)")
    server.prepare(ctx)
    now = int(ctx.clock().timestamp())
    key = calltoken.derive_key(ctx.secrets.init)
    tokens = {
        "narrator": (call_token(ctx, 1), 1),
        "guest": (calltoken.issue_guest(key, now), 2),
        "expired": (call_token(ctx, 1, now=now - 10 * 24 * 3600), None),
        "forged": (call_token(ctx, 1)[:-4] + "0000", None),
        "none": ("", None),
    }
    observed: list[int | None] = []

    class Spy(FakeOllama):
        async def stream_chat(self, messages, model, tools=None):  # type: ignore[no-untyped-def]
            observed.append(current_family.get())
            async for c in super().stream_chat(messages, model, tools):
                yield c

    try:
        for name, (token, expected) in tokens.items():
            current_family.set(99)
            spy = Spy()
            spy.queue(content_chunk("Hi"))
            ctx.ollama = spy  # type: ignore[assignment]
            marker = f" [[ibid_call={token}]]" if token else ""
            req = brain.ChatRequest(messages=[{"role": "system", "content": "p" + marker}, {"role": "user", "content": "hello"}])
            _ = [c async for c in brain.reply(ctx, req)]
            await brain.drain(ctx)
            assert observed[-1] == expected, name
    finally:
        if ctx.writer is not None:
            ctx.writer.close()
