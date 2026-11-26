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
        for token, expected in ((call_token(ctx, 1), 1), (calltoken.issue_guest(calltoken.derive_key(ctx.secrets.init), int(ctx.clock().timestamp())), 2), ("junk", 2)):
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
