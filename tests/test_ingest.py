import sqlite3
from dataclasses import replace
from typing import Any

import httpx
import pytest
import respx

from ibid import calltoken, db, jobs, worker
from ibid.context import Ctx
from ibid.models import Claim
from ibid.pipeline import ingest, publishing
from ibid.pipeline.rows import survivor
from ibid.providers.elevenlabs import Conversation, ConvSummary, Turn
from ibid.providers.ollama import LLMFormatError
from ibid.providers.pinecone import Hit
from ibid.sources import LOOKUPS, Found, SourceDeps, SourceError
from tests.conftest import JUNE_FLOOD
from tests.fakes import FakeClock, call_token, signed_call

BARN = (
    "My father built the barn on Mill Road in the spring of 1951 and every Saturday night that "
    "summer the whole valley came out to dance there until the lamps ran dry."
)
FLOOD = (
    "The flood came in August 1955 when the Brodhead Creek rose over the bridge and we watched "
    "the Henry house float past from the bridge while it rained eighty millimetres in one day."
)
ERA5 = Found(
    source="era5",
    url="https://archive-api.open-meteo.com/v1/archive?latitude=41&longitude=-75",
    title="ERA5 daily reanalysis, Stroudsburg, PA",
    published="1955-08-18",
    excerpt="1955-08-18: precipitation 80.1 mm. ERA5 daily reanalysis for Stroudsburg, PA.",
    image_url=None,
    raw={"lat": 41.0},
)
RAIN_CLAIM = {
    "text": "It rained about 80 mm in one day in August 1955",
    "kind": "weather",
    "when_text": "1955-08-18",
    "where_text": "Stroudsburg, PA",
}


def conversation(
    conv_id: str,
    stories: list[str],
    dynamic_vars: dict[str, Any] | None = None,
    caller: str | None = None,
) -> Conversation:
    turns: list[Turn] = []
    for i, text in enumerate(stories):
        turns.append(Turn("agent", "Tell me more about that.", i * 40.0))
        turns.append(Turn("user", text, i * 40.0 + 5))
    return Conversation(conv_id, turns, dynamic_vars or {}, caller, "done")


def units(*titles_and_starts: tuple[str, float]) -> list[dict[str, Any]]:
    return [
        {"title": t, "text": "...", "start_s": s - 1, "end_s": s + 1} for t, s in titles_and_starts
    ]


def count(conn: sqlite3.Connection, table: str, where: str = "1=1", args: tuple = ()) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", args).fetchone()[0]


def snapshot(conn: sqlite3.Connection) -> dict[str, int]:
    tables = ["calls", "narrators", "stories", "tellings", "details", "disagreements", "claims",
              "reviews", "jobs", "decisions", "evidence", "footnotes"]
    return {t: count(conn, t) for t in tables}


async def drain(ctx: Ctx) -> None:
    for _ in range(50):
        if not await worker.step(ctx):
            return
    raise AssertionError("job queue did not drain")


@pytest.fixture
def fake_pdf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(publishing.typeset, "build", lambda name, chapters: f"%PDF {len(chapters)}".encode())


async def test_ingest_end_to_end_with_fakes(
    ctx: Ctx, halloran: dict[str, int], monkeypatch: pytest.MonkeyPatch, fake_pdf: None
) -> None:
    ctx.elevenlabs.add(conversation("conv_a", [BARN, FLOOD], signed_call(ctx, 1), "+15705550101"))
    ctx.pinecone.by_query = {FLOOD: [Hit("telling-5", 0.8, {"story_id": 10})]}
    ctx.jev.answers.update(
        {"privacy": 0.1, "retell_": 0.9, "two_versions_": 0.9, "route": ("weather", 0.9),
         "verdict_e": ("supports", 0.9)}
    )
    ctx.ollama.queue(
        units(("The barn dance", 5), ("The flood again", 45)),
        [],
        {"details": ["The Henry house floated past."]},
        [{"field": "where they watched from", "version_a": "the hill", "version_b": "the bridge"}],
        [RAIN_CLAIM],
        BARN,
        FLOOD,
    )

    async def era5(claim: Claim, deps: SourceDeps) -> list[Found]:
        return [ERA5]

    monkeypatch.setitem(LOOKUPS, "weather", era5)

    call_id = await ingest.ingest_conversation(ctx, "conv_a")

    call = ctx.conn.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
    assert (call["narrator_id"], call["status"], call["el_conversation_id"]) == (1, "ingested", "conv_a")
    assert (ctx.data_dir / "calls" / "conv_a.json").read_text(encoding="utf-8")
    assert (ctx.data_dir / "calls" / "conv_a.mp3").read_bytes() == b"ID3fake"
    assert call["transcript_path"].endswith("conv_a.json") and call["audio_path"].endswith("conv_a.mp3")
    stories = ctx.conn.execute("SELECT * FROM stories ORDER BY id").fetchall()
    assert [(s["id"], s["title"], s["status"]) for s in stories] == [
        (10, "The '55 flood", "active"),
        (11, "The barn dance", "active"),
    ]
    assert stories[1]["created_call_id"] == call_id
    assert count(ctx.conn, "tellings", "story_id=10") == 2
    assert count(ctx.conn, "tellings", "story_id=11") == 1
    merged = ctx.conn.execute("SELECT * FROM tellings WHERE story_id=10 AND call_id=?", (call_id,)).fetchone()
    assert (merged["narrator_id"], merged["text"]) == (1, FLOOD)
    detail = ctx.conn.execute("SELECT * FROM details").fetchone()
    assert (detail["story_id"], detail["telling_id"], detail["first_seen_call_id"]) == (10, merged["id"], call_id)
    dis = ctx.conn.execute("SELECT * FROM disagreements").fetchone()
    assert (dis["story_a"], dis["story_b"], dis["telling_a"], dis["telling_b"]) == (10, None, 5, merged["id"])
    assert (dis["version_a"], dis["version_b"]) == ("the hill", "the bridge")
    claim = ctx.conn.execute("SELECT * FROM claims").fetchone()
    assert (claim["story_id"], claim["telling_id"], claim["kind"]) == (10, merged["id"], "weather")
    assert [u[1][0]["story_id"] for u in ctx.pinecone.upserts] == [11, 10]
    assert ctx.checkpoint.comments == [f"before:ingest:{call_id}", f"after-call:{call_id}"]
    queued = [(r["kind"], r["payload_json"]) for r in ctx.conn.execute("SELECT * FROM jobs ORDER BY id")]
    assert [k for k, _ in queued] == ["research", "chapter", "chapter"]

    await drain(ctx)

    assert count(ctx.conn, "jobs", "status!='done'") == 0
    assert tuple(ctx.conn.execute("SELECT status, route FROM claims").fetchone()) == ("done", "weather")
    assert count(ctx.conn, "evidence") == 1
    assert count(ctx.conn, "footnotes") >= 1
    box = ctx.box
    chapters = {f["name"]: f["data"].decode() for f in box.files.values() if f["name"].endswith(".md")}
    assert set(chapters) == {"010-the-55-flood.md", "011-the-barn-dance.md"}
    flood_md = chapters["010-the-55-flood.md"]
    assert "[^1]:" in flood_md and "ERA5" in flood_md
    assert "June remembers where they watched from as the hill. Walt remembers it as the bridge." in flood_md
    assert "Walt & June" in flood_md or "June & Walt" in flood_md
    assert "The Henry house floated past." in flood_md
    assert any(f["name"] == "Book.pdf" for f in box.files.values())


async def test_ingest_idempotent(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.elevenlabs.add(conversation("conv_b", [BARN], signed_call(ctx, 1)))
    ctx.jev.answers["privacy"] = 0.1
    ctx.ollama.queue(units(("The barn dance", 5)), [])
    first = await ingest.ingest_conversation(ctx, "conv_b")
    before = snapshot(ctx.conn)
    assert before["stories"] == 2 and before["tellings"] == 2
    second = await ingest.ingest_conversation(ctx, "conv_b")
    assert second == first
    assert snapshot(ctx.conn) == before
    assert ctx.elevenlabs.fetched == ["conv_b"]
    assert len(ctx.pinecone.upserts) == 1


async def test_ingest_resumes_mid_call_without_duplicates(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.elevenlabs.add(conversation("conv_c", [BARN, FLOOD], signed_call(ctx, 1)))
    ctx.pinecone.by_query = {FLOOD: [Hit("telling-5", 0.8, {"story_id": 10})]}
    ctx.jev.answers.update({"privacy": 0.1, "retell_": 0.6})
    ctx.ollama.queue(units(("The barn dance", 5), ("The flood again", 45)), [], "not json at all")
    with pytest.raises(LLMFormatError):
        await ingest.ingest_conversation(ctx, "conv_c")
    call = ctx.conn.execute("SELECT * FROM calls WHERE el_conversation_id='conv_c'").fetchone()
    assert call["status"] == "ingesting"
    assert count(ctx.conn, "stories") == 2 and count(ctx.conn, "reviews") == 1

    ctx.ollama.queue([])
    assert await ingest.ingest_conversation(ctx, "conv_c") == call["id"]

    assert count(ctx.conn, "stories") == 3
    assert count(ctx.conn, "tellings", "call_id=?", (call["id"],)) == 2
    reviews = ctx.conn.execute("SELECT * FROM reviews").fetchall()
    assert len(reviews) == 1 and reviews[0]["telling_id"] is not None
    assert ctx.elevenlabs.fetched == ["conv_c"]
    assert ctx.checkpoint.comments == [f"before:ingest:{call['id']}", f"after-call:{call['id']}"]
    assert ctx.conn.execute("SELECT status FROM calls WHERE id=?", (call["id"],)).fetchone()[0] == "ingested"
    assert count(ctx.conn, "kv", "key LIKE 'ingest.%'") == 0
    assert {u[1][0]["story_id"] for u in ctx.pinecone.upserts} == {11, 12}


async def test_ingest_waits_for_unfinished_conversation(ctx: Ctx, halloran: dict[str, int]) -> None:
    conv = conversation("conv_p", [BARN], signed_call(ctx, 1))
    ctx.elevenlabs.add(Conversation(conv.id, conv.transcript, conv.dynamic_vars, None, "processing"))
    with pytest.raises(ingest.ConversationNotReady):
        await ingest.ingest_conversation(ctx, "conv_p")
    assert count(ctx.conn, "calls", "el_conversation_id='conv_p'") == 0


async def test_ingest_rejects_unsafe_conversation_id(ctx: Ctx) -> None:
    with pytest.raises(ValueError):
        await ingest.ingest_conversation(ctx, "../../etc/passwd")


async def test_guest_call_goes_to_guestbook_family(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute(
        "INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns, public) "
        "VALUES(2, 'guestbook', 'Guestbook', '0', 'guestbook', 1)"
    )
    ctx.elevenlabs.add(conversation("conv_g", [BARN], caller="+19995550000"))
    ctx.jev.answers["privacy"] = 0.1
    ctx.ollama.queue(units(("The barn dance", 5)), [])
    call_id = await ingest.ingest_conversation(ctx, "conv_g")
    guest = ctx.conn.execute("SELECT * FROM narrators WHERE relation='guest'").fetchone()
    assert (guest["name"], guest["family_id"], guest["phone_e164"]) == ("Guest", 2, None)
    assert ctx.conn.execute("SELECT narrator_id FROM calls WHERE id=?", (call_id,)).fetchone()[0] == guest["id"]
    story = ctx.conn.execute("SELECT * FROM stories WHERE created_call_id=?", (call_id,)).fetchone()
    assert story["family_id"] == 2
    assert ctx.pinecone.searches == []
    assert ctx.pinecone.upserts[0][0] == "guestbook"


async def test_caller_phone_matches_narrator(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute("UPDATE narrators SET phone_verified_at='2026-11-01T16:00:00Z' WHERE id=1")
    ctx.elevenlabs.add(conversation("conv_w", [BARN], caller="+1 570-555-0101"))
    ctx.jev.answers["privacy"] = 0.1
    ctx.ollama.queue(units(("The barn dance", 5)), [])
    call_id = await ingest.ingest_conversation(ctx, "conv_w")
    assert ctx.conn.execute("SELECT narrator_id FROM calls WHERE id=?", (call_id,)).fetchone()[0] == 1
    assert count(ctx.conn, "narrators") == 2


async def test_ask_creates_provisional_story_and_links_review(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.elevenlabs.add(conversation("conv_k", [FLOOD], signed_call(ctx, 1)))
    ctx.pinecone.by_query = {FLOOD: [Hit("telling-5", 0.8, {"story_id": 10})]}
    ctx.jev.answers.update({"privacy": 0.1, "retell_": 0.6})
    ctx.ollama.queue(units(("The flood again", 5)), [])
    call_id = await ingest.ingest_conversation(ctx, "conv_k")
    story = ctx.conn.execute("SELECT * FROM stories WHERE created_call_id=?", (call_id,)).fetchone()
    assert (story["title"], story["status"]) == ("The flood again", "active")
    telling = ctx.conn.execute("SELECT * FROM tellings WHERE story_id=?", (story["id"],)).fetchone()
    review = ctx.conn.execute("SELECT * FROM reviews").fetchone()
    assert (review["telling_id"], review["candidate_story_id"], review["status"]) == (telling["id"], 10, "open")
    assert review["prompt"] == "Is Walt's \"The flood again\" the same story as \"The '55 flood\"? (p=0.60)"
    assert count(ctx.conn, "tellings", "story_id=10") == 1
    assert ctx.pinecone.upserts[0][1][0]["story_id"] == story["id"]


async def test_private_story_is_held_with_review(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.elevenlabs.add(conversation("conv_h", [BARN], signed_call(ctx, 1)))
    ctx.jev.answers["privacy"] = 0.8
    ctx.ollama.queue(units(("The barn dance", 5)), [])
    call_id = await ingest.ingest_conversation(ctx, "conv_h")
    story = ctx.conn.execute("SELECT * FROM stories WHERE created_call_id=?", (call_id,)).fetchone()
    assert story["status"] == "private"
    decision = ctx.conn.execute("SELECT * FROM decisions WHERE kind='privacy'").fetchone()
    assert (decision["subject_type"], decision["subject_id"], decision["action"]) == ("story", story["id"], "hold")
    review = ctx.conn.execute("SELECT * FROM reviews").fetchone()
    assert review["prompt"] == 'Keep "The barn dance" out of the family book? (p=0.80)'
    assert review["box_line_key"] == f"privacy-{decision['id']}"
    assert review["candidate_story_id"] == story["id"] and review["decision_id"] == decision["id"]


async def test_merge_into_private_story_skips_gate(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute("UPDATE stories SET status='private' WHERE id=10")
    ctx.elevenlabs.add(conversation("conv_m", [FLOOD], signed_call(ctx, 2)))
    ctx.pinecone.by_query = {FLOOD: [Hit("telling-5", 0.8, {"story_id": 10})]}
    ctx.jev.answers.update({"retell_": 0.95})
    ctx.ollama.queue(units(("The flood again", 5)), {"details": []}, [])
    await ingest.ingest_conversation(ctx, "conv_m")
    assert count(ctx.conn, "decisions", "kind='privacy'") == 0
    assert count(ctx.conn, "tellings", "story_id=10") == 2
    assert count(ctx.conn, "disagreements") == 0


async def test_failed_source_marks_job_failed_no_footnote(
    ctx: Ctx, halloran: dict[str, int], clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx.conn.execute(
        "INSERT INTO claims(id, story_id, telling_id, text, kind, when_text, where_text, status) "
        "VALUES(1, 10, 5, 'It rained 80 mm', 'weather', '1955-08-18', 'Stroudsburg, PA', 'pending')"
    )
    ctx.jev.answers.update({"route": ("weather", 0.9), "verdict_e": ("supports", 0.9)})

    async def down(claim: Claim, deps: SourceDeps) -> list[Found]:
        raise SourceError("era5", 503, "archive unavailable")

    monkeypatch.setitem(LOOKUPS, "weather", down)
    jid = jobs.enqueue(ctx.conn, "research", {"claim_id": 1})
    for attempt in (1, 2, 3):
        assert await worker.step(ctx) is True
        claim = ctx.conn.execute("SELECT * FROM claims WHERE id=1").fetchone()
        assert claim["status"] == "error" and "archive unavailable" in claim["error"]
        clock.advance(30 * attempt)
    job = ctx.conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    assert (job["status"], job["attempts"]) == ("failed", 3)
    assert "archive unavailable" in job["error"]
    assert count(ctx.conn, "evidence") == 0 and count(ctx.conn, "footnotes") == 0
    assert count(ctx.conn, "decisions", "kind='route'") == 1
    assert count(ctx.conn, "decisions", "kind LIKE 'verdict%'") == 0
    assert count(ctx.conn, "jobs", "kind='chapter'") == 0


async def test_research_skip_route(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute(
        "INSERT INTO claims(id, story_id, telling_id, text, kind, status) VALUES(1, 10, 5, 'Mom was kind', 'web', 'pending')"
    )
    ctx.jev.answers["route"] = ("skip", 0.9)
    await ingest.research(ctx, 1)
    claim = ctx.conn.execute("SELECT * FROM claims WHERE id=1").fetchone()
    assert (claim["status"], claim["route"]) == ("skipped", "skip")
    assert count(ctx.conn, "jobs") == 0


async def test_research_low_confidence_route_skips(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute(
        "INSERT INTO claims(id, story_id, telling_id, text, kind, status) VALUES(1, 10, 5, 'x', 'web', 'pending')"
    )
    ctx.jev.answers["route"] = ("web", 0.59)
    await ingest.research(ctx, 1)
    claim = ctx.conn.execute("SELECT * FROM claims WHERE id=1").fetchone()
    assert (claim["status"], claim["route"], claim["route_p"]) == ("skipped", "web", 0.59)


async def test_research_writes_evidence_and_footnote_with_real_name(
    ctx: Ctx, halloran: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx.conn.execute(
        "INSERT INTO claims(id, story_id, telling_id, text, kind, when_text, where_text, status) "
        "VALUES(1, 10, 5, 'It rained 30 mm', 'weather', '1955-08-18', 'Stroudsburg, PA', 'pending')"
    )
    ctx.jev.answers.update({"route": ("weather", 0.9), "verdict_e": ("contradicts", 0.9)})

    async def era5(claim: Claim, deps: SourceDeps) -> list[Found]:
        return [ERA5]

    monkeypatch.setitem(LOOKUPS, "weather", era5)
    await ingest.research(ctx, 1)
    ev = ctx.conn.execute("SELECT * FROM evidence").fetchone()
    assert (ev["claim_id"], ev["source"], ev["url"], ev["published"], ev["image_path"]) == (
        1, "era5", ERA5.url, "1955-08-18", None)
    assert ev["raw_json"] == '{"lat": 41.0}'
    fn = ctx.conn.execute("SELECT * FROM footnotes").fetchone()
    assert (fn["claim_id"], fn["evidence_id"], fn["verdict"]) == (1, ev["id"], "contradicts")
    assert "June remembers it differently." in fn["text"]
    assert ctx.conn.execute("SELECT status FROM claims WHERE id=1").fetchone()[0] == "done"
    assert [r["kind"] for r in ctx.conn.execute("SELECT kind FROM jobs")] == ["chapter"]


GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
STROUDSBURG = {"results": [{"name": "Stroudsburg", "latitude": 40.98686, "longitude": -75.19463, "admin1": "Pennsylvania"}]}
THANKSGIVING_1971 = {
    "daily": {
        "time": ["1971-11-24", "1971-11-25", "1971-11-26"],
        "precipitation_sum": [0.3, 47.2, 1.1],
        "snowfall_sum": [0.0, 0.0, 0.0],
        "temperature_2m_max": [6.1, 2.0, 3.4],
        "temperature_2m_min": [-1.0, 1.1, -0.5],
    }
}
HOME = "Stroudsburg, Pennsylvania"


def thanksgiving_claim(conn: sqlite3.Connection, where: str | None = None, route: str = "weather") -> None:
    """June's claim (telling 5) about Thanksgiving 1971; she named no town unless where is given."""
    conn.execute(
        "INSERT INTO claims(id, story_id, telling_id, text, kind, when_text, where_text, route, route_p, status) "
        "VALUES(1, 10, 5, 'It rained so hard the power went out', 'weather', 'Thanksgiving 1971', ?, ?, 0.9, 'pending')",
        (where, route),
    )


@pytest.mark.parametrize(
    ("verdict", "opening"),
    [("supports", "ERA5 reanalysis (Open-Meteo archive), 1971-11-24: "), ("contradicts", "The record says: ")],
)
async def test_research_weather_without_a_place_uses_the_family_home_and_says_so(
    ctx: Ctx, halloran: dict[str, int], verdict: str, opening: str
) -> None:
    ctx.conn.execute("UPDATE families SET home_place=? WHERE id=1", (HOME,))
    thanksgiving_claim(ctx.conn)
    ctx.jev.answers["verdict_e"] = (verdict, 0.95)
    with respx.mock:
        geo = respx.get(GEOCODE).mock(return_value=httpx.Response(200, json=STROUDSBURG))
        respx.get(ARCHIVE).mock(return_value=httpx.Response(200, json=THANKSGIVING_1971))
        async with httpx.AsyncClient() as http:
            ctx.source_deps = SourceDeps(http=http)
            await ingest.research(ctx, 1)
    assert geo.calls[0].request.url.params["name"] == "Stroudsburg"
    ev = ctx.conn.execute("SELECT * FROM evidence WHERE claim_id=1").fetchone()
    assert ev["excerpt"].startswith(f"{HOME} (the family's home in family.md):\n1971-11-24: precipitation 0.3 mm")
    fn = ctx.conn.execute("SELECT * FROM footnotes WHERE claim_id=1").fetchone()
    assert fn["verdict"] == verdict
    assert fn["text"].startswith(f"{opening}{HOME} (the family's home in family.md): 1971-11-24: precipitation 0.3 mm")
    assert "1971-11-25: precipitation 47.2 mm, snowfall 0.0 cm" in fn["text"]
    claim = ctx.conn.execute("SELECT where_text, status FROM claims WHERE id=1").fetchone()
    assert tuple(claim) == (None, "done")
    assert [r["kind"] for r in ctx.conn.execute("SELECT kind FROM jobs")] == ["chapter"]


async def test_research_place_the_narrator_named_wins_over_home(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute("UPDATE families SET home_place=? WHERE id=1", (HOME,))
    thanksgiving_claim(ctx.conn, where="Scranton, PA")
    scranton = {"results": [{"name": "Scranton", "latitude": 41.41, "longitude": -75.66, "admin1": "Pennsylvania"}]}
    ctx.jev.answers["verdict_e"] = ("supports", 0.95)
    with respx.mock:
        geo = respx.get(GEOCODE).mock(return_value=httpx.Response(200, json=scranton))
        respx.get(ARCHIVE).mock(return_value=httpx.Response(200, json=THANKSGIVING_1971))
        async with httpx.AsyncClient() as http:
            ctx.source_deps = SourceDeps(http=http)
            await ingest.research(ctx, 1)
    assert [c.request.url.params["name"] for c in geo.calls] == ["Scranton"]
    fn = ctx.conn.execute("SELECT text FROM footnotes WHERE claim_id=1").fetchone()[0]
    assert "family.md" not in fn and "Stroudsburg" not in fn


@pytest.mark.parametrize("label", ["newspaper", "web", "place", "price"])
async def test_research_home_reaches_only_the_weather_route(
    ctx: Ctx, halloran: dict[str, int], monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    ctx.conn.execute("UPDATE families SET home_place=? WHERE id=1", (HOME,))
    thanksgiving_claim(ctx.conn, route=label)
    seen: list[SourceDeps] = []

    async def record(claim: Claim, deps: SourceDeps) -> list[Found]:
        seen.append(deps)
        return []

    monkeypatch.setitem(LOOKUPS, label, record)
    await ingest.research(ctx, 1)
    assert seen == [ctx.source_deps] and seen[0] is ctx.source_deps and seen[0].home_place is None


async def test_research_weather_without_home_or_in_the_guestbook_is_unchanged(
    ctx: Ctx, halloran: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str | None, SourceDeps]] = []

    async def record(claim: Claim, deps: SourceDeps) -> list[Found]:
        seen.append((claim.where_text, deps))
        return []

    monkeypatch.setitem(LOOKUPS, "weather", record)
    thanksgiving_claim(ctx.conn)
    await ingest.research(ctx, 1)
    ctx.conn.execute(
        "INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns, public, home_place) "
        "VALUES(2, 'guestbook', 'Guestbook', '0', 'guestbook', 1, 'Stroudsburg, Pennsylvania')"
    )
    ctx.conn.execute("INSERT INTO stories(id, family_id, title) VALUES(20, 2, 'A guest Thanksgiving')")
    ctx.conn.execute(
        "INSERT INTO claims(id, story_id, text, kind, when_text, route, route_p, status) "
        "VALUES(2, 20, 'It snowed', 'weather', 'Thanksgiving 1971', 'weather', 0.9, 'pending')"
    )
    await ingest.research(ctx, 2)
    assert seen == [(None, ctx.source_deps), (None, ctx.source_deps)]
    assert all(deps is ctx.source_deps for _, deps in seen)
    rows = ctx.conn.execute("SELECT status FROM claims ORDER BY id").fetchall()
    assert [r[0] for r in rows] == ["done", "done"]
    assert count(ctx.conn, "evidence") == 0 and count(ctx.conn, "footnotes") == 0 and count(ctx.conn, "jobs") == 0


async def test_poll_enqueues_new_done_conversations(ctx: Ctx, halloran: dict[str, int]) -> None:
    db.kv_set(ctx.conn, "elevenlabs.agent_id", "agent_1")
    db.kv_set(ctx.conn, "poll.since_unix", "1000")
    ctx.elevenlabs.summaries = [
        ConvSummary("conv_new", "done", 1100),
        ConvSummary("conv_old", "done", 1200),
        ConvSummary("conv_live", "in-progress", 1080),
        ConvSummary("conv_bad", "failed", 1050),
        ConvSummary("conv_ancient", "done", 900),
    ]
    assert await ingest.poll(ctx) == ["conv_new"]
    assert ctx.elevenlabs.listed == [("agent_1", 1000)]
    job = ctx.conn.execute("SELECT * FROM jobs").fetchone()
    assert (job["kind"], job["payload_json"], job["dedupe_key"]) == ("ingest", '{"conv_id": "conv_new"}', "ingest:conv_new")
    assert db.kv_get(ctx.conn, "poll.since_unix") == "1079"

    assert await ingest.poll(ctx) == []
    assert ctx.elevenlabs.listed[-1] == ("agent_1", 1079)
    assert count(ctx.conn, "jobs") == 1

    ctx.elevenlabs.summaries[2] = ConvSummary("conv_live", "done", 1080)
    assert await ingest.poll(ctx) == ["conv_live"]
    assert db.kv_get(ctx.conn, "poll.since_unix") == "1200"


async def test_poll_without_agent_is_noop(ctx: Ctx) -> None:
    assert await ingest.poll(ctx) == []
    assert ctx.elevenlabs.listed == []


async def test_ingest_job_dispatch(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.elevenlabs.add(conversation("conv_j", [BARN], signed_call(ctx, 1)))
    ctx.jev.answers["privacy"] = 0.1
    ctx.ollama.queue(units(("The barn dance", 5)), [])
    jid = jobs.enqueue(ctx.conn, "ingest", {"conv_id": "conv_j"}, dedupe_key="ingest:conv_j")
    await worker.step(ctx)
    assert ctx.conn.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()[0] == "done"
    assert count(ctx.conn, "calls", "el_conversation_id='conv_j' AND status='ingested'") == 1



def add_public_family(ctx: Ctx) -> None:
    ctx.conn.execute(
        "INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns, public) "
        "VALUES(2, 'guestbook', 'Guestbook', '0', 'guestbook', 1)"
    )


async def ingest_barn(ctx: Ctx, conv_id: str, dynamic_vars: dict[str, Any], caller: str | None = None) -> sqlite3.Row:
    ctx.elevenlabs.add(conversation(conv_id, [BARN], dynamic_vars, caller))
    ctx.jev.answers["privacy"] = 0.1
    ctx.ollama.queue(units(("The barn dance", 5)), [])
    call_id = await ingest.ingest_conversation(ctx, conv_id)
    return ctx.conn.execute(
        "SELECT n.* FROM calls c JOIN narrators n ON n.id = c.narrator_id WHERE c.id=?", (call_id,)
    ).fetchone()


async def test_ingest_ignores_client_narrator_id(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_public_family(ctx)
    guest = calltoken.issue_guest(calltoken.derive_key(ctx.secrets.init), int(ctx.clock().timestamp()))
    narrator = await ingest_barn(ctx, "conv_x", {"narrator_id": 1, "direction": "outbound", "ibid_call": guest})
    assert (narrator["name"], narrator["relation"], narrator["family_id"]) == ("Guest", "guest", 2)
    call = ctx.conn.execute("SELECT direction FROM calls WHERE el_conversation_id='conv_x'").fetchone()
    assert call["direction"] == "browser"
    assert count(ctx.conn, "stories", "family_id=1") == 1


async def test_ingest_trusts_signed_call_token(ctx: Ctx, halloran: dict[str, int]) -> None:
    narrator = await ingest_barn(ctx, "conv_s", signed_call(ctx, 2))
    assert narrator["id"] == 2
    assert count(ctx.conn, "narrators") == 2


async def test_signed_token_wins_over_caller_phone(ctx: Ctx, halloran: dict[str, int]) -> None:
    narrator = await ingest_barn(ctx, "conv_t", signed_call(ctx, 2), caller="+15705550101")
    assert narrator["id"] == 2


def barn_call(ctx: Ctx, conv_id: str, token: str, start_unix: int | None) -> None:
    conv = conversation(conv_id, [BARN], {"ibid_call": token})
    ctx.elevenlabs.add(replace(conv, start_unix=start_unix))


async def test_ingest_parks_expired_token_at_call_time(
    ctx: Ctx, halloran: dict[str, int], clock: FakeClock
) -> None:
    add_public_family(ctx)
    now = int(clock.now.timestamp())
    issued = now - 3600
    barn_call(ctx, "conv_late", call_token(ctx, 1, issued, ttl_s=600), start_unix=issued + 300)
    ctx.jev.answers["privacy"] = 0.1
    ctx.ollama.queue(units(("The barn dance", 5)), [])
    late = await ingest.ingest_conversation(ctx, "conv_late")
    row = ctx.conn.execute("SELECT narrator_id, status FROM calls WHERE id=?", (late,)).fetchone()
    assert (row["narrator_id"], row["status"]) == (1, "ingested")

    before = snapshot(ctx.conn)
    barn_call(ctx, "conv_exp", call_token(ctx, 1, issued, ttl_s=600), start_unix=issued + 900)
    parked = await ingest.ingest_conversation(ctx, "conv_exp")
    row = ctx.conn.execute("SELECT narrator_id, status FROM calls WHERE id=?", (parked,)).fetchone()
    assert (row["narrator_id"], row["status"]) == (None, "parked")
    assert db.kv_get(ctx.conn, "call.parked:conv_exp") == "expired token"
    after = snapshot(ctx.conn)
    assert after["calls"] == before["calls"] + 1
    assert {k: v for k, v in after.items() if k != "calls"} == {k: v for k, v in before.items() if k != "calls"}
    assert count(ctx.conn, "narrators", "relation='guest'") == 0


async def test_ingest_cleans_guest_steer_keys(ctx: Ctx, halloran: dict[str, int], clock: FakeClock) -> None:
    add_public_family(ctx)
    key = calltoken.derive_key(ctx.secrets.init)
    guest = calltoken.issue_guest(key, int(clock.now.timestamp()))
    other = calltoken.issue_guest(key, int(clock.now.timestamp()))
    for token in (guest, other):
        ref = calltoken.ref(token)
        db.kv_set(ctx.conn, f"brain.steer:{ref}", '{"next_question": null}')
        db.kv_set(ctx.conn, f"brain.asked:{ref}", "[]")
    narrator = await ingest_barn(ctx, "conv_guest", {"ibid_call": guest})
    assert (narrator["relation"], narrator["family_id"]) == ("guest", 2)
    gone = calltoken.ref(guest)
    assert db.kv_get(ctx.conn, f"brain.steer:{gone}") is None
    assert db.kv_get(ctx.conn, f"brain.asked:{gone}") is None
    kept = calltoken.ref(other)
    assert db.kv_get(ctx.conn, f"brain.steer:{kept}") is not None


@pytest.mark.parametrize("variant", ["no_start_time", "unknown_narrator"])
async def test_ingest_parks_signed_token_it_cannot_use(
    ctx: Ctx, halloran: dict[str, int], clock: FakeClock, variant: str
) -> None:
    add_public_family(ctx)
    now = int(clock.now.timestamp())
    if variant == "no_start_time":
        barn_call(ctx, "conv_v", call_token(ctx, 1, now - 3600, ttl_s=600), start_unix=None)
    else:
        barn_call(ctx, "conv_v", call_token(ctx, 99, now), start_unix=now)
    call_id = await ingest.ingest_conversation(ctx, "conv_v")
    row = ctx.conn.execute("SELECT narrator_id, status FROM calls WHERE id=?", (call_id,)).fetchone()
    assert (row["narrator_id"], row["status"]) == (None, "parked")
    assert db.kv_get(ctx.conn, "call.parked:conv_v")
    assert count(ctx.conn, "narrators", "relation='guest'") == 0
    assert ctx.ollama.calls == []


async def test_ask_with_private_candidate_creates_private_story(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute("UPDATE stories SET status='private' WHERE id=10")
    ctx.elevenlabs.add(conversation("conv_q", [FLOOD], signed_call(ctx, 1)))
    ctx.pinecone.by_query = {FLOOD: [Hit("telling-5", 0.8, {"story_id": 10})]}
    ctx.jev.answers.update({"retell_": 0.6})
    ctx.ollama.queue(units(("The flood again", 5)), [])
    call_id = await ingest.ingest_conversation(ctx, "conv_q")
    story = ctx.conn.execute("SELECT * FROM stories WHERE created_call_id=?", (call_id,)).fetchone()
    assert story["status"] == "private"
    assert count(ctx.conn, "decisions", "kind='privacy'") == 0
    privacy = ctx.conn.execute("SELECT * FROM reviews WHERE box_line_key LIKE 'privacy-%'").fetchone()
    assert privacy["candidate_story_id"] == story["id"] and privacy["status"] == "open"
    assert privacy["prompt"] == 'Keep "The flood again" out of the family book? (p=1.00)'
    assert privacy["box_line_key"] == f"privacy-story-{story['id']}"
    ask = ctx.conn.execute("SELECT * FROM reviews WHERE box_line_key LIKE 'review-%'").fetchone()
    assert ask["candidate_story_id"] == 10 and ask["telling_id"] is not None


async def test_ask_with_private_candidate_inherits_its_privacy_p(ctx: Ctx, halloran: dict[str, int]) -> None:
    cur = ctx.conn.execute(
        "INSERT INTO decisions(kind, subject_type, subject_id, p, action) VALUES('privacy', 'story', 10, 0.73, 'hold')"
    )
    ctx.conn.execute(
        "INSERT INTO reviews(decision_id, prompt, box_line_key, status, candidate_story_id) VALUES(?, 'k', ?, 'open', 10)",
        (cur.lastrowid, f"privacy-{cur.lastrowid}"),
    )
    ctx.conn.execute("UPDATE stories SET status='private' WHERE id=10")
    ctx.elevenlabs.add(conversation("conv_q2", [FLOOD], signed_call(ctx, 1)))
    ctx.pinecone.by_query = {FLOOD: [Hit("telling-5", 0.8, {"story_id": 10})]}
    ctx.jev.answers.update({"retell_": 0.6})
    ctx.ollama.queue(units(("The flood again", 5)), [])
    await ingest.ingest_conversation(ctx, "conv_q2")
    prompts = [r["prompt"] for r in ctx.conn.execute("SELECT prompt FROM reviews WHERE box_line_key LIKE 'privacy-story-%'")]
    assert prompts == ['Keep "The flood again" out of the family book? (p=0.73)']


async def test_ask_gate_sees_candidate_tellings(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.elevenlabs.add(conversation("conv_g2", [FLOOD], signed_call(ctx, 1)))
    ctx.pinecone.by_query = {FLOOD: [Hit("telling-5", 0.8, {"story_id": 10})]}
    ctx.jev.answers.update({"privacy": 0.1, "retell_": 0.6})
    ctx.ollama.queue(units(("The flood again", 5)), [])
    await ingest.ingest_conversation(ctx, "conv_g2")
    gate = next(c for c in ctx.jev.calls if "privacy" in c["questions"])
    assert JUNE_FLOOD in gate["state"]["text"] and FLOOD in gate["state"]["text"]
    assert gate["state"]["title"] == "The flood again"


async def test_research_skips_private_story(
    ctx: Ctx, halloran: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx.conn.execute("UPDATE stories SET status='private' WHERE id=10")
    ctx.conn.execute(
        "INSERT INTO claims(id, story_id, telling_id, text, kind, when_text, where_text, status) "
        "VALUES(1, 10, 5, 'It rained 80 mm', 'weather', '1955-08-18', 'Stroudsburg, PA', 'pending')"
    )

    async def must_not_run(claim: Claim, deps: SourceDeps) -> list[Found]:
        raise AssertionError("a private story's claim reached an external source")

    monkeypatch.setitem(LOOKUPS, "weather", must_not_run)
    await ingest.research(ctx, 1)
    claim = ctx.conn.execute("SELECT * FROM claims WHERE id=1").fetchone()
    assert (claim["status"], claim["route"]) == ("skipped_private", None)
    assert ctx.jev.calls == [] and count(ctx.conn, "decisions") == 0
    assert count(ctx.conn, "evidence") == 0 and count(ctx.conn, "jobs") == 0
    ctx.conn.execute("UPDATE stories SET status='active' WHERE id=10")
    ctx.jev.answers["route"] = ("skip", 0.9)
    await ingest.research(ctx, 1)
    assert ctx.conn.execute("SELECT status FROM claims WHERE id=1").fetchone()[0] == "skipped"


def merge_story_10_into_11(conn: sqlite3.Connection, status: str = "active") -> None:
    conn.execute("INSERT INTO stories(id, family_id, title, status) VALUES(11, 1, 'The big flood', ?)", (status,))
    conn.execute("UPDATE tellings SET story_id=11 WHERE id=5")
    conn.execute("UPDATE stories SET status='merged', merged_into=11 WHERE id=10")


async def test_ingest_follows_merged_into_for_candidates(ctx: Ctx, halloran: dict[str, int]) -> None:
    merge_story_10_into_11(ctx.conn)
    ctx.elevenlabs.add(conversation("conv_mi", [FLOOD], signed_call(ctx, 1)))
    ctx.pinecone.by_query = {FLOOD: [Hit("telling-5", 0.8, {"story_id": 10}), Hit("telling-9", 0.7, {"story_id": 11})]}
    ctx.jev.answers.update({"privacy": 0.1, "retell_": 0.95, "two_versions_": 0.1})
    ctx.ollama.queue(units(("The flood again", 5)), {"details": []}, [], [])
    call_id = await ingest.ingest_conversation(ctx, "conv_mi")
    retell_call = next(c for c in ctx.jev.calls if any(q.startswith("retell_") for q in c["questions"]))
    assert list(retell_call["questions"]) == ["retell_s11"]
    telling = ctx.conn.execute("SELECT story_id FROM tellings WHERE call_id=?", (call_id,)).fetchone()
    assert telling["story_id"] == 11
    assert count(ctx.conn, "stories") == 2 and count(ctx.conn, "tellings", "story_id=10") == 0
    assert ("chapter", '{"story_id": 11}') in [
        (r["kind"], r["payload_json"]) for r in ctx.conn.execute("SELECT * FROM jobs")
    ]


async def test_ingest_merged_candidate_uses_survivor_privacy(ctx: Ctx, halloran: dict[str, int]) -> None:
    merge_story_10_into_11(ctx.conn, status="private")
    ctx.elevenlabs.add(conversation("conv_mp", [FLOOD], signed_call(ctx, 1)))
    ctx.pinecone.by_query = {FLOOD: [Hit("telling-5", 0.8, {"story_id": 10})]}
    ctx.jev.answers.update({"privacy": 0.1, "retell_": 0.6})
    ctx.ollama.queue(units(("The flood again", 5)), [])
    call_id = await ingest.ingest_conversation(ctx, "conv_mp")
    story = ctx.conn.execute("SELECT * FROM stories WHERE created_call_id=?", (call_id,)).fetchone()
    assert story["status"] == "private"
    ask = ctx.conn.execute("SELECT * FROM reviews WHERE box_line_key LIKE 'review-%'").fetchone()
    assert ask["candidate_story_id"] == 11
    assert count(ctx.conn, "decisions", "kind='privacy'") == 0


async def test_ingest_with_open_review_enqueues_boxsync(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.elevenlabs.add(conversation("conv_bs", [FLOOD], signed_call(ctx, 1)))
    ctx.pinecone.by_query = {FLOOD: [Hit("telling-5", 0.8, {"story_id": 10})]}
    ctx.jev.answers.update({"privacy": 0.1, "retell_": 0.6})
    ctx.ollama.queue(units(("The flood again", 5)), [])
    await ingest.ingest_conversation(ctx, "conv_bs")
    kinds = [r["kind"] for r in ctx.conn.execute("SELECT kind FROM jobs WHERE status='queued'")]
    assert kinds.count("boxsync") == 1


def test_survivor_follows_chain_and_guards_cycles(conn: sqlite3.Connection, halloran: dict[str, int]) -> None:
    conn.executemany(
        "INSERT INTO stories(id, family_id, title, status) VALUES(?, 1, ?, 'active')",
        [(11, "b"), (12, "c"), (20, "x"), (21, "y")],
    )
    conn.execute("UPDATE stories SET status='merged', merged_into=11 WHERE id=10")
    conn.execute("UPDATE stories SET status='merged', merged_into=12 WHERE id=11")
    conn.execute("UPDATE stories SET status='merged', merged_into=21 WHERE id=20")
    conn.execute("UPDATE stories SET status='merged', merged_into=20 WHERE id=21")
    assert (survivor(conn, 10), survivor(conn, 12), survivor(conn, 20), survivor(conn, 99)) == (12, 12, None, None)


async def test_ingest_shared_phone_goes_to_household(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute("UPDATE narrators SET phone_e164='+1 570 555 0101' WHERE id=2")
    ctx.conn.execute("UPDATE narrators SET phone_verified_at='2026-11-01T16:00:00Z' WHERE id=1")
    ctx.jev.answers["privacy"] = 0.1
    for conv_id in ("conv_hh1", "conv_hh2"):
        ctx.elevenlabs.add(conversation(conv_id, [BARN], caller="+15705550101"))
        ctx.ollama.queue(units(("The barn dance", 5)), [])
    first = await ingest.ingest_conversation(ctx, "conv_hh1")
    second = await ingest.ingest_conversation(ctx, "conv_hh2")
    household = ctx.conn.execute("SELECT * FROM narrators WHERE relation='household'").fetchall()
    assert len(household) == 1
    h = household[0]
    assert (h["name"], h["family_id"], h["phone_e164"]) == ("Halloran household", 1, None)
    narrators = [ctx.conn.execute("SELECT narrator_id FROM calls WHERE id=?", (c,)).fetchone()[0] for c in (first, second)]
    assert narrators == [h["id"], h["id"]]
    assert count(ctx.conn, "narrators", "relation='guest'") == 0


async def test_ingest_cross_family_duplicate_parks_call(ctx: Ctx, halloran: dict[str, int]) -> None:
    ctx.conn.execute(
        "INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns, public) "
        "VALUES(2, 'guestbook', 'Guestbook', '0', 'guestbook', 1)"
    )
    ctx.conn.execute("INSERT INTO families(id, slug, name) VALUES(3, 'other', 'Other')")
    ctx.conn.execute("INSERT INTO narrators(id, family_id, name, phone_e164) VALUES(9, 3, 'Otto', '+15705550101')")
    ctx.elevenlabs.add(conversation("conv_pk", [BARN], caller="+1 570 555 0101"))
    before = snapshot(ctx.conn)

    call_id = await ingest.ingest_conversation(ctx, "conv_pk")

    call = ctx.conn.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
    assert (call["status"], call["narrator_id"], call["el_conversation_id"]) == ("parked", None, "conv_pk")
    note = db.kv_get(ctx.conn, "call.parked:conv_pk")
    assert note is not None and "2 families" in note
    after = snapshot(ctx.conn)
    assert after["calls"] == before["calls"] + 1
    assert {k: v for k, v in after.items() if k != "calls"} == {k: v for k, v in before.items() if k != "calls"}
    assert ctx.ollama.calls == [] and ctx.pinecone.upserts == []

    assert await ingest.ingest_conversation(ctx, "conv_pk") == call_id
    assert ctx.elevenlabs.fetched == ["conv_pk"]
    db.kv_set(ctx.conn, "elevenlabs.agent_id", "agent_1")
    ctx.elevenlabs.summaries = [ConvSummary("conv_pk", "done", 1100)]
    assert await ingest.poll(ctx) == []


@pytest.mark.parametrize("variant", ["none", "forged", "raw_init_secret", "garbage", "expired_guest"])
async def test_browser_call_without_a_signed_guest_token_is_parked(
    ctx: Ctx, halloran: dict[str, int], clock: FakeClock, variant: str
) -> None:
    add_public_family(ctx)
    now = int(clock.now.timestamp())
    key = calltoken.derive_key(ctx.secrets.init)
    tokens = {
        "none": {},
        "forged": {"ibid_call": calltoken.issue("not-the-secret", 1, now)},
        "raw_init_secret": {"ibid_call": calltoken.issue(ctx.secrets.init, 1, now)},
        "garbage": {"ibid_call": "none"},
        "expired_guest": {"ibid_call": calltoken.issue_guest(key, now - 5 * 3600)},
    }
    conv = conversation(f"conv_{variant}", [BARN], tokens[variant])
    ctx.elevenlabs.add(replace(conv, start_unix=now))
    call_id = await ingest.ingest_conversation(ctx, f"conv_{variant}")
    row = ctx.conn.execute("SELECT narrator_id, status FROM calls WHERE id=?", (call_id,)).fetchone()
    assert (row["narrator_id"], row["status"]) == (None, "parked")
    assert db.kv_get(ctx.conn, ingest.parked_key(f"conv_{variant}")) == ingest.UNSIGNED_NOTE
    assert count(ctx.conn, "narrators", "relation='guest'") == 0
    assert ctx.ollama.calls == []


async def test_browser_call_with_a_signed_guest_token_is_a_guest(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_public_family(ctx)
    guest = calltoken.issue_guest(calltoken.derive_key(ctx.secrets.init), int(ctx.clock().timestamp()))
    narrator = await ingest_barn(ctx, "conv_signed", {"ibid_call": guest})
    assert (narrator["relation"], narrator["family_id"]) == ("guest", 2)


async def test_phone_call_from_an_unknown_number_is_still_a_guest(ctx: Ctx, halloran: dict[str, int]) -> None:
    add_public_family(ctx)
    narrator = await ingest_barn(ctx, "conv_phone", {}, caller="+19995550000")
    assert (narrator["relation"], narrator["family_id"]) == ("guest", 2)
