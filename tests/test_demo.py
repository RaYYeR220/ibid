import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml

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


def test_personas_load_and_match_the_brief() -> None:
    assert SHEET.family.slug == "hallorans" and SHEET.family.public
    assert SHEET.family.name == "Halloran"
    assert "Fictional demo family" in SHEET.family.label
    assert [n.name for n in SHEET.narrators] == ["Walt", "June", "Gene"]
    assert [(s.narrator, s.topic) for s in SHEET.plan] == [
        ("walt", "flood"), ("walt", "thanksgiving"), ("june", "met"), ("walt", "flood-retold"), ("gene", "flood"),
    ]
    assert SHEET.narrator("walt").born == 1944 and SHEET.narrator("june").born == 1947
    assert "Connie had already filled the creek" in SHEET.narrator("walt").topics["flood-retold"]


def test_every_fact_is_tagged_and_sourced() -> None:
    for n in SHEET.narrators:
        for f in n.facts:
            assert f.tag in ("real", "fictional") and f.row.strip() and f.text.strip()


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
    assert cost.cap() == 1.50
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
    assert ctx.conn.execute("SELECT COUNT(*) FROM narrators WHERE phone_e164 IS NOT NULL").fetchone()[0] == 0
    box = ctx.box
    assert box.folders[family["box_folder_id"]] == ("0", "Ibid — The Hallorans (fictional demo)")
    files = {f["name"]: f["data"].decode() for f in box.files.values()}
    assert "- Walt (grandfather)" in files["family.md"] and "Fictional demo family" in files["family.md"]
    assert "- [ ] @Walt Ask about the first car he owned" in files["questions.md"]
    queued = ctx.conn.execute("SELECT text, source FROM questions").fetchall()
    assert [tuple(q) for q in queued] == [("Ask about the first car he owned", "family")]
    assert (summary.stories, summary.merged_retellings, summary.two_versions) == (5, 5, 0)
    assert summary.footnotes == {"supports": 5}
    assert {"family.md", "questions.md", "review.md"} <= {f.split("/")[-1] for f in summary.box_files}
    text = "\n".join(lines)
    assert "stories (active): 5" in text and "footnotes by verdict: 5 supports" in text and "Book.pdf" in text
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


async def test_seed_refuses_missing_or_unlabelled_transcripts(ctx: Ctx, folder: Path) -> None:
    (folder / "03-june-met.json").unlink()
    with pytest.raises(seed.SeedError, match="03-june-met.json"):
        await seed.seed(ctx, SHEET, folder, say=lambda _: None)
    write_transcripts(folder)
    doc = json.loads((folder / "01-walt-flood.json").read_text("utf-8"))
    doc["simulated"] = False
    (folder / "01-walt-flood.json").write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(seed.SeedError, match="simulated"):
        await seed.seed(ctx, SHEET, folder, say=lambda _: None)
    assert ctx.conn.execute("SELECT COUNT(*) FROM families").fetchone()[0] == 0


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


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    tables = ("families", "narrators", "calls", "stories", "tellings", "claims", "footnotes", "decisions", "questions", "jobs")
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}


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

    assert ctx.conn.execute("SELECT COUNT(*) FROM stories WHERE family_id=?", (family_id,)).fetchone()[0] == 0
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
    assert summary.stories == 5
    assert ctx.conn.execute("SELECT COUNT(*) FROM families").fetchone()[0] == 1


# drain


async def test_drain_runs_the_queue_and_waits_out_a_retry(ctx: Ctx, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[int] = []

    async def flaky(ctx: Ctx, payload: dict[str, Any]) -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("try again")

    monkeypatch.setitem(seed.worker.HANDLERS, jobs.CHAPTER, flaky)
    jobs.enqueue(ctx.conn, jobs.CHAPTER, {"story_id": 1})
    now = [0.0]

    async def sleep(s: float) -> None:
        now[0] += s
        clock.advance(s * 60)  # the 30 s backoff passes in one poll

    assert await seed.drain(ctx, 900, lambda: now[0], sleep)
    assert len(attempts) == 2
    assert ctx.conn.execute("SELECT status FROM jobs").fetchone()[0] == "done"


async def test_drain_stops_at_the_cap(ctx: Ctx, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    async def always(ctx: Ctx, payload: dict[str, Any]) -> None:
        raise RuntimeError("never")

    monkeypatch.setitem(seed.worker.HANDLERS, jobs.CHAPTER, always)
    jobs.enqueue(ctx.conn, jobs.CHAPTER, {"story_id": 1})
    now = [0.0]

    async def sleep(s: float) -> None:
        now[0] += s

    assert await seed.drain(ctx, 20, lambda: now[0], sleep) is False


def test_family_md_parses_with_no_phones() -> None:
    from ibid import familyfile

    parsed = familyfile.parse_family(seed.family_md(SHEET))
    assert [(n.name, n.relation, n.phone_e164) for n in parsed.narrators] == [
        ("Walt", "grandfather", None), ("June", "grandmother", None), ("Gene", "Walt's brother", None),
    ]
    assert parsed.unparsed == []
