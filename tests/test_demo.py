import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import TypeAdapter

from demo import cost, personas, seed, simulate
from demo.family import ensure_family
from ibid import jobs
from ibid.context import Ctx
from ibid.pipeline import ingest
from ibid.providers.elevenlabs import Turn
from ibid.providers.ollama import LLMFormatError
from ibid.voice import brain
from tests.fakes import FakeClock, FakeOllama, content_chunk

SHEET = personas.load()
FLOOD_WORDS = (
    "Well, the water came up in August of fifty-five, the night the creek went crazy, and we lived on Main Street "
    "in Stroudsburg then, so it came right up to the door and we had to leave the house in a hurry."
)


def raw_doc() -> dict[str, Any]:
    return yaml.safe_load(personas.PERSONA_FILE.read_text(encoding="utf-8"))


def check(doc: dict[str, Any]) -> list[str]:
    return personas.check_sheet(personas.Hallorans.model_validate(doc))


# personas


def test_personas_load() -> None:
    assert SHEET.family.slug == "hallorans" and SHEET.family.public
    assert SHEET.family.name == "Halloran"
    assert "Fictional demo family" in SHEET.family.label
    assert [n.name for n in SHEET.narrators] == ["Walt", "June", "Gene"]
    assert [(s.narrator, s.topic) for s in SHEET.plan] == [
        ("walt", "flood"), ("walt", "thanksgiving"), ("june", "met"), ("walt", "flood-retold"), ("gene", "flood"),
        ("june", "hard-winter"),
    ]
    assert len(SHEET.plan) == 6
    assert SHEET.narrator("walt").born == 1944 and SHEET.narrator("june").born == 1947
    assert "Connie had already filled the creek" in SHEET.narrator("walt").topics["flood-retold"]


def test_every_fact_is_tagged_and_sourced() -> None:
    for n in SHEET.narrators:
        for f in n.facts:
            assert f.tag in ("real", "fictional", "derived") and f.source.strip() and f.text.strip()


def test_untagged_fact_is_rejected() -> None:
    doc = raw_doc()
    del doc["narrators"][0]["facts"][0]["tag"]
    with pytest.raises(Exception):
        personas.Hallorans.model_validate(doc)
    doc = raw_doc()
    doc["narrators"][0]["facts"][0]["tag"] = "probably"
    with pytest.raises(Exception):
        personas.Hallorans.model_validate(doc)


@pytest.mark.parametrize(
    "needle", ["Connie", "Diane", "104.1", "80.1", "47.2", "31.1", "Grange", "church picnic", "Dixie Avenue", "snowed in"]
)
def test_required_facts_present(needle: str) -> None:
    text = " ".join(f.text for n in SHEET.narrators for f in n.facts)
    assert needle in text
    doc = raw_doc()
    for n in doc["narrators"]:
        n["facts"] = [f for f in n["facts"] if needle not in f["text"]]
    assert any(needle in p for p in check(doc))


def test_personas_have_no_catfish_or_scans() -> None:
    raw = personas.PERSONA_FILE.read_text(encoding="utf-8").lower()
    for word in personas.BANNED:
        assert word not in raw
    assert personas.check_text(raw) == []
    assert personas.check_text("Walt caught a catfish") != []
    assert personas.check_text("from the newspaper scan") != []


def test_prompt_hides_records_and_carries_the_hint() -> None:
    prompt = personas.system_prompt(SHEET, SHEET.narrator("walt"), "flood-retold")
    assert "Connie had already filled the creek" in prompt
    assert "104.1" not in prompt and "80.1" not in prompt and "31.1" not in prompt
    assert "twenty-nine cents" in prompt
    assert "Never break character" in prompt
    with pytest.raises(personas.PersonaError):
        personas.system_prompt(SHEET, SHEET.narrator("june"), "flood")


# simulate


class Scripted(FakeOllama):
    """Persona lines for chat(), brain replies for stream_chat(); follow-up generation always fails (it is optional)."""

    def __init__(self, persona: list[str], ibid: list[str]) -> None:
        super().__init__()
        self.persona, self.ibid = persona, ibid
        self.brain_messages: list[list[dict[str, Any]]] = []
        self.persona_messages: list[list[dict[str, Any]]] = []

    async def chat(self, messages: list[dict[str, Any]], model: str) -> str:
        self.persona_messages.append(messages)
        return self.persona.pop(0)

    async def stream_chat(self, messages: list[dict[str, Any]], model: str, tools: Any = None) -> Any:
        self.brain_messages.append(messages)
        yield content_chunk(self.ibid.pop(0))

    async def chat_json(self, messages: list[dict[str, Any]], model: str, schema: Any) -> Any:
        raise LLMFormatError("no follow-ups in this test", "")


def scripted(ctx: Ctx, persona: list[str], ibid: list[str]) -> Scripted:
    fake = Scripted(persona, ibid)
    ctx.ollama = fake  # type: ignore[assignment]
    ctx.jev.answers.update({"wrap_up": 0.1, "next_question": ("stay", 0.9)})
    return fake


async def test_simulate_runs_turns_and_labels_the_result(ctx: Ctx) -> None:
    fake = scripted(ctx, [FLOOD_WORDS, "Well, around two in the morning.", "Up the hill to the Millers'."],
                    ["Where were you that night?", "What time was it?"])
    out = await simulate.simulate(ctx, SHEET, "walt", "flood", 3, "2026-10-25T16:00:00Z")
    assert out["simulated"] is True and out["label"] == "simulated narrator"
    assert (out["narrator"], out["topic"], out["started_at"]) == ("walt", "flood", "2026-10-25T16:00:00Z")
    roles = [t["role"] for t in out["transcript"]]
    assert roles == ["agent", "user", "agent", "user", "agent", "user"]
    assert sum(r == "user" for r in roles) == 3
    times = [t["t_s"] for t in out["transcript"]]
    assert times == sorted(times) and times[0] == 0.0
    assert out["transcript"][0]["text"].startswith("Hi Walt, it's Ibid")
    assert out["transcript"][1]["text"] == FLOOD_WORDS
    assert out["transcript"][2]["text"] == "Where were you that night?"
    # the topic hint reaches the persona only, never Ibid
    hint = SHEET.narrator("walt").topics["flood"]
    assert hint in fake.persona_messages[0][0]["content"]
    assert all(hint not in json.dumps(m) for m in fake.brain_messages)


async def test_simulate_calls_the_real_brain_with_a_narrator_token(ctx: Ctx) -> None:
    fake = scripted(ctx, [FLOOD_WORDS, "Two a.m."], ["What time was it?"])
    await simulate.simulate(ctx, SHEET, "walt", "flood", 2, "2026-10-25T16:00:00Z")
    first = fake.brain_messages[0]
    notes = " ".join(m["content"] for m in first if m["role"] == "system")
    from ibid.voice import context

    # the marker is stripped before the model sees it; the note shows the token resolved to the narrator
    assert "[[ibid_call=" not in notes and "Identity check: 0" in notes
    assert context.GUEST_NOTE not in notes and "Walt" in notes
    assert [m["role"] for m in first if m["role"] != "system"] == ["assistant", "user"]
    assert simulate.system_message("TOK").endswith("[[ibid_call=TOK]]")


async def test_simulate_fails_loudly_on_a_brain_apology(ctx: Ctx) -> None:
    class Down(Scripted):
        async def stream_chat(self, messages: list[dict[str, Any]], model: str, tools: Any = None) -> Any:
            raise brain.UpstreamFailed("down")
            yield {}

    ctx.ollama = Down([FLOOD_WORDS, "more"], [])  # type: ignore[assignment]
    ctx.jev.answers.update({"wrap_up": 0.1})
    with pytest.raises(simulate.SimulationError):
        await simulate.simulate(ctx, SHEET, "walt", "flood", 2, "2026-10-25T16:00:00Z")


def test_persona_replies_are_trimmed_to_a_sentence() -> None:
    long = "Well that was a night. " * 40
    assert len(simulate._trim(long).split()) <= personas_limit()
    assert simulate._trim(long).endswith(".")


def personas_limit() -> int:
    return simulate.MAX_PERSONA_WORDS


# cost guard


def test_cost_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(cost.ENV_VAR, raising=False)
    assert cost.cap() == 2.50
    cost.guard(cost.seed_estimate(5), "the demo seed")
    monkeypatch.setenv(cost.ENV_VAR, "0.20")
    with pytest.raises(cost.OverBudget, match="IBID_DEMO_MAX_USD"):
        cost.guard(cost.seed_estimate(5), "the demo seed")
    monkeypatch.setenv(cost.ENV_VAR, "lots")
    with pytest.raises(cost.OverBudget):
        cost.cap()


# ingest_transcript


class NoElevenLabs:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"ElevenLabs was touched: {name}")


def turns() -> list[Turn]:
    return [Turn("agent", "Hi Walt, it's Ibid.", 0.0), Turn("user", FLOOD_WORDS, 5.0)]


def queue_one_story(ctx: Ctx) -> None:
    ctx.jev.answers.update({"privacy": 0.1})
    ctx.ollama.queue([{"title": "The flood", "text": "...", "start_s": 4.0, "end_s": 6.0}], [])


async def test_ingest_transcript_is_idempotent_and_never_calls_elevenlabs(
    ctx: Ctx, halloran: dict[str, int]
) -> None:
    ctx.elevenlabs = NoElevenLabs()  # type: ignore[assignment]
    queue_one_story(ctx)
    call_id = await ingest.ingest_transcript(ctx, turns(), 1, "2026-10-25T16:00:00Z", "01-walt-flood")
    call = ctx.conn.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
    assert (call["el_conversation_id"], call["narrator_id"], call["status"]) == ("sim:01-walt-flood", 1, "ingested")
    assert (call["direction"], call["started_at"]) == ("simulated", "2026-10-25T16:00:00Z")
    assert call["audio_path"] is None and json.loads(Path(call["transcript_path"]).read_text("utf-8"))["simulated"]
    before = {t: ctx.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("calls", "stories", "tellings", "claims", "jobs", "decisions")}
    assert before["stories"] == 2 and before["tellings"] == 2

    again = await ingest.ingest_transcript(ctx, turns(), 1, "2026-10-25T16:00:00Z", "01-walt-flood")

    assert again == call_id
    after = {t: ctx.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}
    assert after == before  # nothing queued, nothing asked: FakeOllama has no replies left to give


async def test_ingest_transcript_resumes_after_an_interrupted_run(ctx: Ctx, halloran: dict[str, int]) -> None:
    queue_one_story(ctx)
    real = ingest._ingest_unit

    async def boom(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("interrupted")

    ingest._ingest_unit = boom  # type: ignore[assignment]
    try:
        with pytest.raises(RuntimeError):
            await ingest.ingest_transcript(ctx, turns(), 1, "2026-10-25T16:00:00Z", "r1")
    finally:
        ingest._ingest_unit = real  # type: ignore[assignment]
    assert ctx.conn.execute("SELECT status FROM calls WHERE el_conversation_id='sim:r1'").fetchone()[0] == "ingesting"
    ctx.ollama.queue([])  # claims only: the saved split is reused
    call_id = await ingest.ingest_transcript(ctx, turns(), 1, "2026-10-25T16:00:00Z", "r1")
    assert ctx.conn.execute("SELECT status FROM calls WHERE id=?", (call_id,)).fetchone()[0] == "ingested"
    assert ctx.conn.execute("SELECT COUNT(*) FROM calls WHERE el_conversation_id='sim:r1'").fetchone()[0] == 1


async def test_ingest_transcript_rejects_unsafe_refs(ctx: Ctx, halloran: dict[str, int]) -> None:
    for bad in ("../x", "a b", "", "sim:x"):
        with pytest.raises(ValueError):
            await ingest.ingest_transcript(ctx, turns(), 1, "2026-10-25T16:00:00Z", bad)


# seed


def write_transcripts(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for step in SHEET.plan:
        doc = {
            "simulated": True, "label": "simulated narrator", "narrator": step.narrator, "topic": step.topic,
            "started_at": step.started_at,
            "transcript": [{"role": "agent", "text": "Hi.", "t_s": 0.0}, {"role": "user", "text": FLOOD_WORDS, "t_s": 3.0}],
        }
        (folder / step.file).write_text(json.dumps(doc), encoding="utf-8")


class Recorder:
    """Stands in for ingest_transcript: records the call order and files one story with a footnote."""

    def __init__(self, ctx: Ctx) -> None:
        self.ctx = ctx
        self.calls: list[tuple[str, int, str]] = []

    async def __call__(self, ctx: Ctx, transcript: list[Turn], narrator_id: int, started_at: str, ref: str) -> int:
        self.calls.append((ref, narrator_id, started_at))
        conn = ctx.conn
        done = conn.execute("SELECT id FROM calls WHERE el_conversation_id=?", (f"sim:{ref}",)).fetchone()
        if done is not None:
            return int(done[0])
        cur = conn.execute(
            "INSERT INTO calls(narrator_id, el_conversation_id, direction, status, started_at) VALUES(?,?,?,?,?)",
            (narrator_id, f"sim:{ref}", "simulated", "ingested", started_at),
        )
        call_id = int(cur.lastrowid or 0)
        family_id = conn.execute("SELECT family_id FROM narrators WHERE id=?", (narrator_id,)).fetchone()[0]
        story = conn.execute(
            "INSERT INTO stories(family_id, title, status, created_call_id) VALUES(?,?,'active',?)",
            (family_id, ref, call_id),
        ).lastrowid
        for _ in range(2):
            conn.execute("INSERT INTO tellings(story_id, call_id, narrator_id, text) VALUES(?,?,?,'t')", (story, call_id, narrator_id))
        claim = conn.execute("INSERT INTO claims(story_id, text, kind, status) VALUES(?,?,?,?)", (story, "c", "weather", "done")).lastrowid
        conn.execute("INSERT INTO footnotes(claim_id, verdict, p, text) VALUES(?,?,?,?)", (claim, "supports", 0.9, "n"))
        return call_id


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    write_transcripts(tmp_path / "transcripts")
    return tmp_path / "transcripts"


async def test_seed_order_box_folder_and_summary(
    ctx: Ctx, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = Recorder(ctx)
    monkeypatch.setattr(ingest, "ingest_transcript", rec)
    lines: list[str] = []

    summary = await seed.seed(ctx, SHEET, folder, say=lines.append)

    assert [c[0] for c in rec.calls] == [s.file.removesuffix(".json") for s in SHEET.plan]
    ids = ensure_family(ctx.conn, SHEET)[1]
    assert [c[1] for c in rec.calls] == [ids[s.narrator] for s in SHEET.plan]
    assert [c[2] for c in rec.calls] == [s.started_at for s in SHEET.plan]
    family = ctx.conn.execute("SELECT * FROM families WHERE slug='hallorans'").fetchone()
    assert family["public"] == 1 and family["box_folder_id"]
    assert family["label"] == SHEET.family.label
    assert ctx.conn.execute("SELECT COUNT(*) FROM narrators WHERE phone_e164 IS NOT NULL").fetchone()[0] == 0
    box = ctx.box
    assert box.folders[family["box_folder_id"]] == ("0", "Ibid — The Hallorans (fictional demo)")
    files = {f["name"]: f["data"].decode() for f in box.files.values()}
    assert "- Walt (grandfather)" in files["family.md"] and "Fictional demo family" in files["family.md"]
    assert "\nHome: Stroudsburg, Pennsylvania\n" in files["family.md"]
    assert family["home_place"] == "Stroudsburg, Pennsylvania"
    assert "- [ ] @Walt Ask about the first car he owned" in files["questions.md"]
    queued = ctx.conn.execute("SELECT text, source FROM questions").fetchall()
    assert [tuple(q) for q in queued] == [("Ask about the first car he owned", "family")]
    assert (summary.stories, summary.merged_retellings, summary.two_versions) == (6, 6, 0)
    assert summary.footnotes == {"supports": 6}
    assert {"family.md", "questions.md", "review.md"} <= {f.split("/")[-1] for f in summary.box_files}
    text = "\n".join(lines)
    assert "stories (active): 6" in text and "footnotes by verdict: 6 supports" in text and "Book.pdf" in text
    assert summary.drained


async def test_seed_twice_does_not_duplicate_the_family_or_rewrite_files(
    ctx: Ctx, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ingest, "ingest_transcript", Recorder(ctx))
    await seed.seed(ctx, SHEET, folder, say=lambda _: None)
    versions = list(ctx.box.version_writes)
    await seed.seed(ctx, SHEET, folder, say=lambda _: None)
    assert ctx.conn.execute("SELECT COUNT(*) FROM families").fetchone()[0] == 1
    assert ctx.conn.execute("SELECT COUNT(*) FROM narrators").fetchone()[0] == 3
    assert ctx.conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 1
    assert [v for v in ctx.box.version_writes if v not in versions] == []


async def test_seed_leaves_family_edited_files_alone(ctx: Ctx, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "ingest_transcript", Recorder(ctx))
    await seed.seed(ctx, SHEET, folder, say=lambda _: None)
    item = next(i for i, f in ctx.box.files.items() if f["name"] == "family.md")
    await ctx.box.upload_version(item, b"# edited by the family\n- Walt (grandfather)\n")
    await seed.seed(ctx, SHEET, folder, say=lambda _: None)
    assert ctx.box.files[item]["data"] == b"# edited by the family\n- Walt (grandfather)\n"


async def test_seed_processes_existing_transcripts_and_refuses_none_or_unlabelled(
    ctx: Ctx, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = Recorder(ctx)
    monkeypatch.setattr(ingest, "ingest_transcript", rec)
    (folder / "03-june-met.json").unlink()
    (folder / "05-gene-flood.json").unlink()
    await seed.seed(ctx, SHEET, folder, say=lambda _: None)
    assert [c[0] for c in rec.calls] == ["01-walt-flood", "02-walt-thanksgiving", "04-walt-flood-retold", "06-june-hard-winter"]
    empty = folder.parent / "empty"
    empty.mkdir()
    with pytest.raises(seed.SeedError, match="no transcripts"):
        await seed.seed(ctx, SHEET, empty, say=lambda _: None)
    doc = json.loads((folder / "01-walt-flood.json").read_text("utf-8"))
    doc["simulated"] = False
    (folder / "01-walt-flood.json").write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(seed.SeedError, match="simulated"):
        await seed.seed(ctx, SHEET, folder, say=lambda _: None)


async def test_seed_skips_refs_already_ingested(ctx: Ctx, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = Recorder(ctx)
    monkeypatch.setattr(ingest, "ingest_transcript", rec)
    await seed.seed(ctx, SHEET, folder, say=lambda _: None)
    assert len(rec.calls) == 6
    await seed.seed(ctx, SHEET, folder, say=lambda _: None)
    assert len(rec.calls) == 6


async def test_seed_refuses_next_to_a_running_worker(ctx: Ctx, folder: Path) -> None:
    ctx.conn.execute("INSERT INTO jobs(kind, status, payload_json) VALUES('poll_conversations','running','{}')")
    with pytest.raises(seed.SeedError, match="sprite-env services stop worker"):
        await seed.seed(ctx, SHEET, folder, say=lambda _: None)


async def test_seed_refuses_over_budget_before_touching_anything(
    ctx: Ctx, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(cost.ENV_VAR, "0.50")
    with pytest.raises(cost.OverBudget):
        await seed.seed(ctx, SHEET, folder, say=lambda _: None)
    assert ctx.conn.execute("SELECT COUNT(*) FROM families").fetchone()[0] == 0
    assert ctx.box.folders == {"0": ("", "")}


# reset scope


def other_family(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO families(id, slug, name, box_folder_id, pinecone_ns, public) VALUES(50,'other','Other','9','other',0)")
    conn.execute("INSERT INTO narrators(id, family_id, name) VALUES(60, 50, 'Ann')")
    conn.execute("INSERT INTO calls(id, narrator_id, el_conversation_id, direction, status) VALUES(70, 60, 'conv_x', 'inbound', 'ingested')")
    conn.execute("INSERT INTO stories(id, family_id, title, status, created_call_id) VALUES(80, 50, 'Ann story', 'active', 70)")
    conn.execute("INSERT INTO tellings(id, story_id, call_id, narrator_id, text) VALUES(90, 80, 70, 60, 'x')")
    conn.execute("INSERT INTO claims(id, story_id, text, kind, status) VALUES(100, 80, 'c', 'weather', 'done')")
    conn.execute("INSERT INTO footnotes(claim_id, verdict, p, text) VALUES(100, 'supports', 0.9, 'n')")
    conn.execute("INSERT INTO decisions(kind, subject_type, subject_id, p) VALUES('privacy','story',80,0.1)")
    conn.execute("INSERT INTO questions(narrator_id, text, source) VALUES(60, 'Q?', 'family')")
    jobs.enqueue(conn, jobs.CHAPTER, {"story_id": 80}, dedupe_key="chapter:80")


PLACEHOLDERS = {
    "calls": "status = 'archived'",
    "stories": f"title = '{seed.RESERVED_TITLE}'",
    "tellings": "text = ''",
    "claims": "text = ''",
    "decisions": "kind = 'reset'",
    "questions": "text = ''",
}


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Rows per table, leaving out the placeholders a reset keeps at the highest ids."""
    tables = ("families", "narrators", "calls", "stories", "tellings", "claims", "footnotes", "decisions", "questions", "jobs")
    out = {}
    for t in tables:
        where = f"WHERE NOT ({PLACEHOLDERS[t]})" if t in PLACEHOLDERS else ""
        out[t] = conn.execute(f"SELECT COUNT(*) FROM {t} {where}").fetchone()[0]
    return out


async def test_reset_deletes_only_the_demo_family_and_never_touches_box(
    ctx: Ctx, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other_family(ctx.conn)
    monkeypatch.setattr(ingest, "ingest_transcript", Recorder(ctx))
    await seed.seed(ctx, SHEET, folder, say=lambda _: None)
    family_id = ensure_family(ctx.conn, SHEET)[0]
    jobs.enqueue(ctx.conn, jobs.CHAPTER, {"story_id": ctx.conn.execute("SELECT id FROM stories WHERE family_id=?", (family_id,)).fetchone()[0]})
    box_before = (dict(ctx.box.files), dict(ctx.box.folders), list(ctx.box.uploads), list(ctx.box.version_writes))
    box_calls = len(ctx.box.downloads)
    other_before = counts(ctx.conn)

    seed.reset(ctx.conn, family_id)

    assert ctx.conn.execute(
        "SELECT COUNT(*) FROM stories WHERE family_id=? AND status != 'merged'", (family_id,)
    ).fetchone()[0] == 0
    assert ctx.conn.execute("SELECT COUNT(*) FROM calls WHERE el_conversation_id LIKE 'sim:%'").fetchone()[0] == 0
    assert ctx.conn.execute("SELECT COUNT(*) FROM questions WHERE narrator_id IN (SELECT id FROM narrators WHERE family_id=?)", (family_id,)).fetchone()[0] == 0
    assert ctx.conn.execute("SELECT COUNT(*) FROM jobs WHERE payload_json LIKE '%\"story_id\": 80%'").fetchone()[0] == 1
    after = counts(ctx.conn)
    assert after["families"] == other_before["families"] and after["narrators"] == other_before["narrators"]
    assert (after["calls"], after["stories"], after["tellings"], after["claims"], after["footnotes"]) == (1, 1, 1, 1, 1)
    assert after["questions"] == 1 and after["decisions"] == 1
    assert (dict(ctx.box.files), dict(ctx.box.folders), list(ctx.box.uploads), list(ctx.box.version_writes)) == box_before
    assert len(ctx.box.downloads) == box_calls
    ns = ctx.conn.execute("SELECT pinecone_ns FROM families WHERE id=?", (family_id,)).fetchone()[0]
    assert ns == "hallorans" or ns.startswith("hallorans")
    ensure_family(ctx.conn, SHEET)
    assert ctx.conn.execute("SELECT pinecone_ns FROM families WHERE id=?", (family_id,)).fetchone()[0] == "hallorans-1"


async def test_seed_with_reset_reseeds_cleanly(ctx: Ctx, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "ingest_transcript", Recorder(ctx))
    await seed.seed(ctx, SHEET, folder, say=lambda _: None)
    summary = await seed.seed(ctx, SHEET, folder, do_reset=True, say=lambda _: None)
    assert summary.stories == 6
    assert ctx.conn.execute("SELECT COUNT(*) FROM families").fetchone()[0] == 1


# drain


def demo_chapter_job(ctx: Ctx) -> tuple[int, int]:
    family_id = ensure_family(ctx.conn, SHEET)[0]
    story = ctx.conn.execute("INSERT INTO stories(family_id, title) VALUES(?, 'The flood')", (family_id,)).lastrowid
    jobs.enqueue(ctx.conn, jobs.CHAPTER, {"story_id": story}, dedupe_key=f"chapter:{story}")
    return family_id, int(story or 0)


async def test_drain_runs_the_queue_and_waits_out_a_retry(ctx: Ctx, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[int] = []

    async def flaky(ctx: Ctx, payload: dict[str, Any]) -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("try again")

    monkeypatch.setitem(seed.worker.HANDLERS, jobs.CHAPTER, flaky)
    family_id, _ = demo_chapter_job(ctx)
    now = [0.0]

    async def sleep(s: float) -> None:
        now[0] += s
        clock.advance(s * 60)  # the 30 s backoff passes in one poll

    assert await seed.drain(ctx, family_id, 900, lambda: now[0], sleep)
    assert len(attempts) == 2
    assert ctx.conn.execute("SELECT status FROM jobs").fetchone()[0] == "done"


async def test_drain_stops_at_the_cap(ctx: Ctx, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    async def always(ctx: Ctx, payload: dict[str, Any]) -> None:
        raise RuntimeError("never")

    monkeypatch.setitem(seed.worker.HANDLERS, jobs.CHAPTER, always)
    family_id, _ = demo_chapter_job(ctx)
    now = [0.0]

    async def sleep(s: float) -> None:
        now[0] += s

    assert await seed.drain(ctx, family_id, 20, lambda: now[0], sleep) is False


async def test_drain_never_runs_other_family_jobs(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    other_family(ctx.conn)
    ran: list[tuple[str, dict[str, Any]]] = []

    async def record(ctx: Ctx, payload: dict[str, Any]) -> None:
        ran.append(("job", payload))

    for kind in (jobs.CHAPTER, jobs.RESEARCH, jobs.BOXSYNC, jobs.BOOK):
        monkeypatch.setitem(seed.worker.HANDLERS, kind, record)
    jobs.enqueue(ctx.conn, jobs.RESEARCH, {"claim_id": 100}, dedupe_key="research:100")
    jobs.enqueue(ctx.conn, jobs.BOXSYNC, {"family_id": 50}, dedupe_key="boxsync:50")
    jobs.enqueue(ctx.conn, jobs.BOOK, {"family_id": 50}, dedupe_key="book:50")
    jobs.enqueue(ctx.conn, jobs.POLL, {})  # no family at all
    family_id, story = demo_chapter_job(ctx)

    assert await seed.drain(ctx, family_id, 60)

    assert ran == [("job", {"story_id": story})]
    left = ctx.conn.execute("SELECT kind, status FROM jobs WHERE status!='done' ORDER BY id").fetchall()
    assert [tuple(r) for r in left] == [("chapter", "queued"), ("research", "queued"), ("boxsync", "queued"), ("book", "queued"), ("poll_conversations", "queued")]


async def test_summary_counts_demo_family_only(ctx: Ctx, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other_family(ctx.conn)
    ctx.conn.execute("INSERT INTO jobs(kind, status, payload_json) VALUES('chapter','failed','{\"story_id\": 80}')")
    monkeypatch.setattr(ingest, "ingest_transcript", Recorder(ctx))
    summary = await seed.seed(ctx, SHEET, folder, say=lambda _: None)
    assert (summary.stories, summary.jobs_failed, summary.jobs_waiting) == (6, 0, 0)
    assert summary.footnotes == {"supports": 6}  # not 7: the other family's footnote is not counted


def test_family_md_parses_with_no_phones() -> None:
    from ibid import familyfile

    parsed = familyfile.parse_family(seed.family_md(SHEET))
    assert [(n.name, n.relation, n.phone_e164) for n in parsed.narrators] == [
        ("Walt", "grandfather", None), ("June", "grandmother", None), ("Gene", "Walt's brother", None),
    ]
    assert parsed.unparsed == []


def test_demo_family_sheet_carries_a_fictional_home() -> None:
    from ibid import familyfile

    home = SHEET.family.home
    assert home is not None and (home.tag, home.source, home.text) == ("fictional", "family sheet", "Stroudsburg, Pennsylvania")
    parsed = familyfile.parse_family(seed.family_md(SHEET))
    assert parsed.home == "Stroudsburg, Pennsylvania" and parsed.unparsed == []
    doc = raw_doc()
    doc["family"]["home"]["tag"] = "real"
    assert any("home" in p for p in check(doc))
    doc["family"]["home"] = {"tag": "fictional", "source": "family sheet", "text": "12 Main Street"}
    assert any("home" in p for p in check(doc))
    del doc["family"]["home"]
    assert check(doc) == [] and "Home:" not in seed.family_md(personas.Hallorans.model_validate(doc))


# persona hygiene (fix round)


def test_persona_prompt_has_no_fictional_word() -> None:
    for n in SHEET.narrators:
        for topic in n.topics:
            low = personas.system_prompt(SHEET, n, topic).lower()
            for word in ("fictional", "demo", "simulat"):
                assert word not in low
            assert "Your memories (notes, not lines to read):" in personas.system_prompt(SHEET, n, topic)


def test_persona_facts_first_person() -> None:
    for n in SHEET.narrators:
        for f in n.facts:
            if not f.tell:
                continue
            assert not f.text.startswith((f"{n.name} ", "He ", "She ", "His ", "Her ", "They "))
            assert "remembers" not in f.text and "He will tell" not in f.text
    bad = raw_doc()
    bad["narrators"][0]["facts"][1]["text"] = "Walt remembers the store."
    assert any("first person" in p for p in check(bad))


def _joined(*parts: str, sep: str = " ") -> str:
    """A phrase assembled from its words, so this file never matches the check it makes."""
    return sep.join(parts)


def test_persona_file_cites_sources_not_working_notes() -> None:
    import re

    notes = "br" + "ief"
    phrases = (
        _joined("facts", "pack"),
        _joined("design", notes, sep="-"),
        _joined("design", notes),
        _joined("section", "6"),
        "row" + ":",
    )
    for path in (personas.PERSONA_FILE, Path(personas.__file__)):
        text = path.read_text(encoding="utf-8").lower()
        for phrase in phrases:
            assert phrase not in text, (path.name, phrase)
        assert not re.search(r"\b6\.[0-9]\b", text), path.name


def test_persona_sheet_sticks_to_its_facts() -> None:
    raw = personas.PERSONA_FILE.read_text(encoding="utf-8")
    assert "Poconos" not in raw and "held both boys" not in raw
    gene = SHEET.narrator("gene")
    assert any(f.tag == "derived" and "1946" in f.text for f in gene.facts)
    june = " ".join(f.text for f in SHEET.narrator("june").facts)
    assert "day of the picnic" not in june and "yellow dress" in june


# run: interleave


class RunOllama(Scripted):
    """Persona and brain lines by role; the splitter returns one unit per conversation; claims and follow-ups are empty."""

    def __init__(self, events: list[str]) -> None:
        super().__init__([], [])
        self.events = events
        self.systems: list[str] = []
        self.n = 0

    async def chat(self, messages: list[dict[str, Any]], model: str) -> str:
        assert "Your memories" in messages[0]["content"]
        self.events.append("persona")
        self.n += 1
        return f"{FLOOD_WORDS} Number {self.n}."

    async def stream_chat(self, messages: list[dict[str, Any]], model: str, tools: Any = None) -> Any:
        self.systems.append(" ".join(m["content"] for m in messages if m["role"] == "system"))
        yield content_chunk("Tell me more about that.")

    async def chat_json(self, messages: list[dict[str, Any]], model: str, schema: Any) -> Any:
        name = str(schema)
        if "StoryUnitOut" in name:
            unit = [{"title": "The '55 flood", "text": "x", "start_s": 0.0, "end_s": 10000.0}]
            return TypeAdapter(schema).validate_python(unit)
        if "FollowUps" in name:
            raise LLMFormatError("none", "")
        return TypeAdapter(schema).validate_python([])


def run_setup(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from ibid.providers.pinecone import Hit

    events: list[str] = []
    ctx.ollama = RunOllama(events)  # type: ignore[assignment]
    ctx.jev.answers.update({"privacy": 0.1, "retell_": 0.1, "wrap_up": 0.1, "next_question": ("stay", 0.9)})
    ctx.pinecone.by_ns = {"hallorans": [Hit("telling-1", 0.9, {"story_id": 1})]}
    real = ingest.ingest_transcript

    async def spy(*args: Any, **kwargs: Any) -> int:
        events.append("ingest")
        return await real(*args, **kwargs)

    monkeypatch.setattr(ingest, "ingest_transcript", spy)

    async def chapter(ctx: Ctx, payload: dict[str, Any]) -> None:
        events.append("drain")

    for kind in (jobs.CHAPTER, jobs.RESEARCH, jobs.BOOK):
        monkeypatch.setitem(seed.worker.HANDLERS, kind, chapter)
    return events


def collapse(events: list[str]) -> list[str]:
    out: list[str] = []
    for e in events:
        if not out or out[-1] != e:
            out.append(e)
    return out


async def test_run_interleaves_simulate_ingest_drain(ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from demo import run as demo_run

    events = run_setup(ctx, monkeypatch)
    folder = tmp_path / "t"
    summary = await demo_run.run(ctx, SHEET, folder, turns=2, say=lambda _: None)

    assert collapse(events)[:9] == ["persona", "ingest", "drain", "persona", "ingest", "drain", "persona", "ingest", "drain"]
    assert collapse(events).count("ingest") == 6
    assert sorted(p.name for p in folder.iterdir()) == sorted(s.file for s in SHEET.plan)
    assert summary.drained
    systems = ctx.ollama.systems  # type: ignore[attr-defined]
    # conversation 1 (first brain call) knows nothing; conversation 4's brain recalls conversation 1's story
    assert "The '55 flood" not in systems[0]
    fourth = systems[3]  # one brain reply per conversation after the first narrator line (turns=2)
    assert "The '55 flood" in fourth


async def test_run_skips_done_refs(ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from demo import run as demo_run

    events = run_setup(ctx, monkeypatch)
    await demo_run.run(ctx, SHEET, tmp_path / "t", only=1, turns=2, say=lambda _: None)
    assert events.count("ingest") == 1
    personas_before = events.count("persona")
    await demo_run.run(ctx, SHEET, tmp_path / "t", only=1, turns=2, say=lambda _: None)
    assert events.count("ingest") == 1 and events.count("persona") == personas_before
    await demo_run.run(ctx, SHEET, tmp_path / "t", turns=2, say=lambda _: None)
    assert events.count("ingest") == 6  # conversation 1 was not redone
    assert ctx.conn.execute("SELECT COUNT(*) FROM calls WHERE el_conversation_id LIKE 'sim:%'").fetchone()[0] == 6


async def test_run_reuses_a_saved_transcript_instead_of_paying_again(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from demo import run as demo_run

    events = run_setup(ctx, monkeypatch)
    write_transcripts(tmp_path / "t")
    await demo_run.run(ctx, SHEET, tmp_path / "t", only=2, turns=2, say=lambda _: None)
    assert "persona" not in events and events.count("ingest") == 1


async def test_question_queued_before_first_call(ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from demo import run as demo_run

    seen: list[list[tuple[Any, ...]]] = []

    async def fake_simulate(ctx: Ctx, sheet: Any, narrator: str, topic: str, turns: int, started_at: str) -> dict[str, Any]:
        rows = ctx.conn.execute(
            "SELECT n.name, q.text, q.source FROM questions q JOIN narrators n ON n.id=q.narrator_id"
        ).fetchall()
        seen.append([tuple(r) for r in rows])
        return json.loads((FIXTURE / "x.json").read_text("utf-8"))

    write_transcripts(FIXTURE := tmp_path / "fx")
    (FIXTURE / "x.json").write_text((FIXTURE / "01-walt-flood.json").read_text("utf-8"), encoding="utf-8")
    run_setup(ctx, monkeypatch)
    ctx.ollama.queue()  # nothing: the simulator is faked
    await demo_run.run(ctx, SHEET, tmp_path / "out", only=1, simulate_fn=fake_simulate, say=lambda _: None)
    assert seen == [[("Walt", "Ask about the first car he owned", "family")]]


# cost rates and pilot (fix round 2)


def test_cost_rates_are_pessimistic_defaults() -> None:
    assert (cost.SIM_TURN_USD, cost.INGEST_USD, cost.DRAIN_USD) == (0.01, 0.12, 0.10)
    assert cost.DEFAULT_MAX_USD == 2.50
    assert "pilot" in (cost.__doc__ or "").lower()


def test_full_run_estimate_fits_default_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(cost.ENV_VAR, raising=False)
    full = 6 * (cost.simulate_estimate(12) + cost.seed_estimate(1))
    assert 2.0 < full <= cost.cap()
    cost.guard(full, "the demo run")


async def test_pilot_runs_only_first_conversation(ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from demo import run as demo_run

    events = run_setup(ctx, monkeypatch)
    ctx.ollama.usage = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}  # type: ignore[attr-defined]
    lines: list[str] = []
    await demo_run.run(ctx, SHEET, tmp_path / "t", pilot=True, turns=2, say=lines.append)
    assert events.count("ingest") == 1
    assert [p.name for p in (tmp_path / "t").iterdir()] == ["01-walt-flood.json"]
    assert any(line.startswith("pilot: estimated $") for line in lines)
    assert any("observed" in line for line in lines)
    assert "2.50" in demo_run.__doc__


# guard receives the real estimate (fix round 3)


async def test_run_guard_receives_full_estimate(ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from demo import run as demo_run

    run_setup(ctx, monkeypatch)
    seen: list[tuple[float, str]] = []
    monkeypatch.setattr(cost, "guard", lambda estimate, what: seen.append((estimate, what)))
    await demo_run.run(ctx, SHEET, tmp_path / "t", turns=2, say=lambda _: None)
    expected = 6 * (cost.simulate_estimate(2) + cost.seed_estimate(1))
    assert seen == [(pytest.approx(expected), "the demo run")]


async def test_run_refuses_when_estimate_exceeds_cap(ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from demo import run as demo_run

    events = run_setup(ctx, monkeypatch)
    monkeypatch.setenv(cost.ENV_VAR, "1.00")
    with pytest.raises(cost.OverBudget):
        await demo_run.run(ctx, SHEET, tmp_path / "t", turns=12, say=lambda _: None)
    assert events == []
    assert ctx.conn.execute("SELECT COUNT(*) FROM families").fetchone()[0] == 0
    assert ctx.box.folders == {"0": ("", "")} and ctx.box.uploads == []
    assert not (tmp_path / "t").exists()


async def test_usage_is_only_read_for_a_pilot(ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from demo import run as demo_run

    run_setup(ctx, monkeypatch)
    statements: list[str] = []
    ctx.conn.set_trace_callback(statements.append)
    try:
        await demo_run.run(ctx, SHEET, tmp_path / "t", only=1, turns=2, say=lambda _: None)
    finally:
        ctx.conn.set_trace_callback(None)
    assert not [s for s in statements if "gateway_log" in s]


# reset never hands old ids, cached text or Box files to new rows


def pilot_rows(conn: sqlite3.Connection, family_id: int, walt: int) -> tuple[int, int, int]:
    """One pilot call, story and telling (the highest ids in the database), with their cached chapter state."""
    from ibid import db

    call = conn.execute(
        "INSERT INTO calls(narrator_id, el_conversation_id, direction, status) VALUES(?, 'sim:01', 'simulated', 'ingested')",
        (walt,),
    ).lastrowid
    story = conn.execute("INSERT INTO stories(family_id, title) VALUES(?, 'The flood')", (family_id,)).lastrowid
    telling = conn.execute(
        "INSERT INTO tellings(story_id, call_id, narrator_id, text) VALUES(?, ?, ?, 'pilot words')", (story, call, walt)
    ).lastrowid
    db.kv_set(conn, f"chapter.body:{telling}", "PILOT BODY")
    db.kv_set(conn, f"chapter.shown:{story}", json.dumps({"tellings": [telling]}))
    db.kv_set(conn, f"chapter.family_owned:{story}", "1")
    db.kv_set(conn, f"chapter.blocked:{story}", "edited")
    return int(call or 0), int(story or 0), int(telling or 0)


def test_reset_never_reuses_ids_or_cached_chapter_text(ctx: Ctx) -> None:
    from ibid import db

    conn = ctx.conn
    family_id, ids = ensure_family(conn, SHEET)
    call, story, telling = pilot_rows(conn, family_id, ids["walt"])
    claim = conn.execute("INSERT INTO claims(story_id, text) VALUES(?, 'c')", (story,)).lastrowid
    review = conn.execute(
        "INSERT INTO reviews(prompt, box_line_key, status, candidate_story_id) VALUES('q', 'privacy-story-1', 'open', ?)",
        (story,),
    ).lastrowid
    decision = conn.execute("INSERT INTO decisions(kind, subject_type, subject_id) VALUES('privacy', 'story', ?)", (story,)).lastrowid

    seed.reset(conn, family_id, ctx.data_dir)

    call2 = conn.execute(
        "INSERT INTO calls(narrator_id, el_conversation_id, direction, status) VALUES(?, 'sim:01', 'simulated', 'ingesting')",
        (ids["walt"],),
    ).lastrowid
    story2 = conn.execute("INSERT INTO stories(family_id, title) VALUES(?, 'The flood (new)')", (family_id,)).lastrowid
    telling2 = conn.execute(
        "INSERT INTO tellings(story_id, call_id, narrator_id, text) VALUES(?, ?, ?, 'new words')", (story2, call2, ids["walt"])
    ).lastrowid
    claim2 = conn.execute("INSERT INTO claims(story_id, text) VALUES(?, 'c')", (story2,)).lastrowid
    review2 = conn.execute("INSERT INTO reviews(prompt, status) VALUES('q', 'open')").lastrowid
    decision2 = conn.execute("INSERT INTO decisions(kind) VALUES('privacy')").lastrowid
    assert (call2, story2, telling2) > (0, 0, 0)
    assert call2 > call and story2 > story and telling2 > telling
    assert claim2 > claim and review2 > review and decision2 > decision
    assert db.kv_get(conn, f"chapter.body:{telling2}") is None
    for key in ("shown", "family_owned", "blocked"):
        assert db.kv_get(conn, f"chapter.{key}:{story2}") is None
        assert db.kv_get(conn, f"chapter.{key}:{story}") is None
    assert db.kv_get(conn, f"chapter.body:{telling}") is None
    visible = conn.execute(
        "SELECT COUNT(*) FROM stories WHERE family_id=? AND status IN ('active', 'private')", (family_id,)
    ).fetchone()[0]
    assert visible == 1


def test_reset_drops_the_demo_familys_chapter_files_box_rows_and_notes(ctx: Ctx) -> None:
    from ibid import db
    from ibid.pipeline import chapter as chapter_md
    from ibid.pipeline.publishing import baselines

    conn = ctx.conn
    other_family(conn)
    family_id, ids = ensure_family(conn, SHEET)
    conn.execute("UPDATE families SET box_folder_id='77' WHERE id=?", (family_id,))
    _, story, _ = pilot_rows(conn, family_id, ids["walt"])
    folder = baselines(ctx)
    chapter_md.save_baseline(folder, story, "# The flood\n")
    chapter_md.save_baseline(folder, 80, "# Ann story\n")
    db.kv_set(conn, "chapter.shown:80", "{}")
    conn.executemany(
        "INSERT INTO box_files(path, box_id) VALUES(?, ?)",
        [
            (f"chapters/{story:03d}-the-flood.md", "1"),
            (f"Held for review/{story:03d}-the-flood.md", "2"),
            (f"family-{family_id}/review.md", "3"),
            ("chapters/080-ann-story.md", "4"),
            ("family-50/review.md", "5"),
        ],
    )
    for key in (f"questions.marked:{family_id}", f"memory.reupsert:{family_id}", f"book.blocked:{family_id}",
                f"boxsync.report:{family_id}", f"boxsync.family_text:{family_id}", "questions.marked:50"):
        db.kv_set(conn, key, "[1]")

    seed.reset(conn, family_id, ctx.data_dir)

    assert not chapter_md.baseline_path(folder, story).exists()
    assert chapter_md.baseline_path(folder, 80).exists()
    left = {r[0] for r in conn.execute("SELECT path FROM box_files")}
    assert left == {"chapters/080-ann-story.md", "family-50/review.md"}
    for key in (f"questions.marked:{family_id}", f"memory.reupsert:{family_id}", f"book.blocked:{family_id}",
                f"boxsync.report:{family_id}", f"boxsync.family_text:{family_id}"):
        assert db.kv_get(conn, key) is None, key
    assert db.kv_get(conn, "questions.marked:50") == "[1]" and db.kv_get(conn, "chapter.shown:80") == "{}"
    assert conn.execute("SELECT box_folder_id FROM families WHERE id=?", (family_id,)).fetchone()[0] is None
    assert conn.execute("SELECT box_folder_id FROM families WHERE id=50").fetchone()[0] == "9"


async def test_reset_writes_into_a_fresh_box_folder(ctx: Ctx, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "ingest_transcript", Recorder(ctx))
    await seed.seed(ctx, SHEET, folder, say=lambda _: None)
    first = ctx.conn.execute("SELECT box_folder_id FROM families WHERE slug='hallorans'").fetchone()[0]
    old_files = {i: dict(f) for i, f in ctx.box.files.items() if f["folder"] == first}

    await seed.seed(ctx, SHEET, folder, do_reset=True, say=lambda _: None)

    second = ctx.conn.execute("SELECT box_folder_id FROM families WHERE slug='hallorans'").fetchone()[0]
    assert second and second != first
    assert ctx.box.folders[second] == ("0", "Ibid — The Hallorans (fictional demo) — reset 1")
    assert {i: dict(f) for i, f in ctx.box.files.items() if f["folder"] == first} == old_files
    assert {f["name"] for f in ctx.box.files.values() if f["folder"] == second} >= {"family.md", "questions.md", "review.md"}
    family_md = next(f for f in ctx.box.files.values() if f["folder"] == second and f["name"] == "family.md")
    assert family_md["data"].decode("utf-8") == seed.family_md(SHEET)


def test_private_memory_is_junes_last_conversation() -> None:
    last = SHEET.plan[-1]
    assert (last.narrator, last.topic) == ("june", "hard-winter")
    june = SHEET.narrator("june")
    assert "hard winter" in june.topics["hard-winter"]
    private = [f for f in june.facts if "hospital" in f.text and "never told the children" in f.text]
    assert len(private) == 1 and private[0].tag == "fictional" and private[0].tell
