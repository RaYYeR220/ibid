"""Seed the fictional Halloran family on this Sprite.

    uv run python -m demo.seed [--reset]

For re-ingesting transcripts already saved in demo/transcripts/ (demo.run is the normal way to build the demo:
it simulates and ingests the conversations one at a time). Creates or updates the public demo family and its
narrators (no phones), makes the Box folder and its family.md / questions.md, ingests the saved transcripts in
plan order (skipping any already ingested), then runs the demo family's own jobs in this process (research,
chapters, book) until none are left or the time cap is hit. Other families' jobs are never touched.
--reset first deletes only the demo family's database rows, cached chapter text and file records, and starts a
new Box folder ("... — reset N"): the connector cannot delete Box files, so the old folder is left as it was and
never read again. Ids are never handed out twice (see reserve_ids).
"""

import argparse
import asyncio
import json
import sqlite3
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from demo import cost, personas
from demo.family import NS_GEN_KEY, ensure_family, generation
from demo.personas import Hallorans
from ibid import boxsync, db, familyfile, jobs, worker
from ibid.context import Ctx
from ibid.gateway import current_family
from ibid.pipeline import chapter as chapter_md
from ibid.pipeline import ingest
from ibid.pipeline.publishing import BASELINE_FOLDER, BOOK_NAME, blocked_key, book_key, shown_key
from ibid.pipeline.rows import load_family
from ibid.providers.box import BoxConflict
from ibid.providers.elevenlabs import Turn
from ibid.routes.families import BOX_FILE_URL

DRAIN_CAP_S = 15 * 60
RETRY_POLL_S = 5.0
BOX_ROOT = "0"
ROLES = {"user", "agent"}
RESERVED_TITLE = "(ids held by a demo reset)"
ID_TABLES = ("stories", "tellings", "calls", "claims", "reviews", "decisions", "questions")
FAMILY_KV = (
    "questions.marked:{id}",
    "memory.reupsert:{id}",
    "book.blocked:{id}",
    "boxsync.report:{id}",
    "boxsync.family_text:{id}",
)

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]


class SeedError(RuntimeError):
    pass


@dataclass
class Summary:
    family_id: int
    stories: int = 0
    merged_retellings: int = 0
    two_versions: int = 0
    footnotes: dict[str, int] = field(default_factory=dict)
    box_files: list[str] = field(default_factory=list)
    book_url: str | None = None
    jobs_failed: int = 0
    jobs_waiting: int = 0
    drained: bool = True

    def lines(self) -> list[str]:
        notes = ", ".join(f"{v} {k}" for k, v in sorted(self.footnotes.items())) or "none"
        out = [
            "Demo seed summary",
            f"  stories (active): {self.stories}",
            f"  merged retellings: {self.merged_retellings}",
            f"  two-versions: {self.two_versions}",
            f"  footnotes by verdict: {notes}",
            f"  Box files: {', '.join(self.box_files) if self.box_files else 'none'}",
            f"  {BOOK_NAME}: {self.book_url or 'not built yet'}",
        ]
        if not self.drained:
            out.append(f"  WARNING: stopped at the time cap with {self.jobs_waiting} jobs still queued")
        if self.jobs_failed:
            out.append(f"  WARNING: {self.jobs_failed} jobs failed (see the jobs table)")
        return out


# transcripts


@dataclass(frozen=True)
class Saved:
    step: personas.PlanStep
    ref: str
    turns: list[Turn]
    started_at: str


def read_transcript(path: Path, step: personas.PlanStep) -> Saved:
    doc: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or doc.get("simulated") is not True:
        raise SeedError(f"{step.file} is not labelled simulated")
    turns = [Turn(str(t["role"]), str(t["text"]), float(t["t_s"])) for t in doc["transcript"]]
    if not turns or any(t.role not in ROLES for t in turns):
        raise SeedError(f"{step.file} has no usable transcript")
    return Saved(step, Path(step.file).stem, turns, str(doc.get("started_at") or step.started_at))


def load_transcripts(sheet: Hallorans, folder: Path) -> list[Saved]:
    """The saved transcripts that exist, in plan order. Every file must be labelled simulated."""
    out = [read_transcript(folder / s.file, s) for s in sheet.plan if (folder / s.file).is_file()]
    if not out:
        raise SeedError(f"no transcripts in {folder}; run demo.run (or demo.simulate) first")
    return out


def is_ingested(conn: sqlite3.Connection, ref: str) -> bool:
    row = conn.execute(
        "SELECT status FROM calls WHERE el_conversation_id=?", (f"{ingest.SIMULATED_PREFIX}{ref}",)
    ).fetchone()
    return row is not None and row["status"] == ingest.INGESTED


def ensure_idle(conn: sqlite3.Connection) -> None:
    """Refuse to run next to a live worker: it would race this process for the same queue."""
    busy = conn.execute("SELECT kind FROM jobs WHERE status='running' LIMIT 1").fetchone()
    if busy is not None:
        raise SeedError(
            f"a worker is running a {busy['kind']} job right now. Stop it first "
            "(`sprite-env services stop worker`), run the demo, then start it again."
        )


# reset


def high_water(conn: sqlite3.Connection) -> dict[str, int]:
    return {t: int(conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM {t}").fetchone()[0]) for t in ID_TABLES}


def reserve_ids(conn: sqlite3.Connection, family_id: int, marks: dict[str, int]) -> None:
    """Keep each table's highest id taken after the demo's rows are deleted.

    SQLite gives a new row max(id) + 1, so deleting the rows at the top would hand their ids to the next
    story, telling or review, and with them everything keyed by an id outside these rows: cached chapter
    text, chapters/NNN- files and their trailers in Box, review.md markers, shared /api/stories links. One
    placeholder row per table at the old highest id (hidden everywhere: a merged story, closed review, call
    with no narrator) keeps every old id retired. The next reset deletes the story-bound ones with the
    family's rows and puts them back at the new highest ids."""
    now = high_water(conn)
    lowered = [t for t in ID_TABLES if marks[t] and now[t] < marks[t]]
    if not lowered:
        return
    story_id = marks["stories"] if "stories" in lowered else None
    anchor = int(
        conn.execute(
            "INSERT INTO stories(id, family_id, title, status) VALUES(?, ?, ?, 'merged')",
            (story_id, family_id, RESERVED_TITLE),
        ).lastrowid
        or 0
    )
    rows = {
        "tellings": ("INSERT INTO tellings(id, story_id, text) VALUES(?, ?, '')", (anchor,)),
        "claims": ("INSERT INTO claims(id, story_id, text, status) VALUES(?, ?, '', 'skipped')", (anchor,)),
        "reviews": (
            "INSERT INTO reviews(id, prompt, box_line_key, status, candidate_story_id) "
            "VALUES(?, '', 'superseded-reset', 'no', ?)",
            (anchor,),
        ),
        "decisions": ("INSERT INTO decisions(id, kind, subject_type, subject_id) VALUES(?, 'reset', 'story', ?)", (anchor,)),
        "calls": (
            "INSERT INTO calls(id, narrator_id, el_conversation_id, direction, status) "
            "VALUES(?, NULL, NULL, 'simulated', 'archived')",
            (),
        ),
        "questions": ("INSERT INTO questions(id, narrator_id, text, source) VALUES(?, NULL, '', 'agent')", ()),
    }
    for table in lowered:
        if table in rows:
            sql, args = rows[table]
            conn.execute(sql, (marks[table], *args))


def _forget_chapters(
    conn: sqlite3.Connection, family_id: int, stories: list[int], tellings: list[int], data_dir: Path | None
) -> None:
    """Cached chapter text and state, Ibid's record of the family's Box files, and kept chapter baselines."""
    for telling_id in tellings:
        db.kv_delete(conn, f"chapter.body:{telling_id}")
    for story_id in stories:
        for key in (shown_key(story_id), chapter_md.family_owned_key(story_id), blocked_key(story_id)):
            db.kv_delete(conn, key)
        for folder in (chapter_md.CHAPTERS_FOLDER, chapter_md.HELD_FOLDER):
            prefix = f"{folder}/{story_id:03d}-"
            conn.execute("DELETE FROM box_files WHERE substr(path, 1, ?) = ?", (len(prefix), prefix))
    prefix = book_key(family_id, "")
    conn.execute("DELETE FROM box_files WHERE substr(path, 1, ?) = ?", (len(prefix), prefix))
    for key in FAMILY_KV:
        db.kv_delete(conn, key.format(id=family_id))
    if data_dir is not None:
        folder = data_dir / BASELINE_FOLDER
        for story_id in stories:
            chapter_md.baseline_path(folder, story_id).unlink(missing_ok=True)


def reset(conn: sqlite3.Connection, family_id: int, data_dir: Path | None = None) -> None:
    """Delete the demo family's rows (stories, calls, claims, jobs and what hangs off them), their cached
    chapter text, file records and saved baselines (under data_dir), without freeing their ids. The family and
    narrator rows stay; the memory namespace and the Box folder move on (the family's box_folder_id is
    cleared, so the next prepare makes a new folder), so old vectors and old Box files are never read. No
    Box call."""
    water = high_water(conn)
    narrators = [r[0] for r in conn.execute("SELECT id FROM narrators WHERE family_id=?", (family_id,))]
    marks = ",".join("?" * len(narrators)) or "NULL"
    calls = [r[0] for r in conn.execute(f"SELECT id FROM calls WHERE narrator_id IN ({marks})", narrators)]
    stories = [r[0] for r in conn.execute("SELECT id FROM stories WHERE family_id=?", (family_id,))]
    claims = [
        r[0] for r in conn.execute("SELECT c.id FROM claims c JOIN stories s ON s.id=c.story_id WHERE s.family_id=?", (family_id,))
    ]

    def ids(values: list[int]) -> tuple[str, list[int]]:
        return ",".join("?" * len(values)) or "NULL", values

    s_in, s_ids = ids(stories)
    c_in, c_ids = ids(claims)
    k_in, k_ids = ids(calls)
    tellings = [r[0] for r in conn.execute(f"SELECT id FROM tellings WHERE story_id IN ({s_in})", s_ids)]
    doomed_jobs = [
        r["id"] for r in conn.execute("SELECT id, payload_json FROM jobs")
        if worker.job_family(conn, json.loads(r["payload_json"] or "{}")) == family_id
    ]
    with db.transaction(conn):
        conn.execute(f"DELETE FROM footnotes WHERE claim_id IN ({c_in})", c_ids)
        conn.execute(f"DELETE FROM evidence WHERE claim_id IN ({c_in})", c_ids)
        conn.execute(f"DELETE FROM reviews WHERE candidate_story_id IN ({s_in})", s_ids)
        conn.execute(f"DELETE FROM reviews WHERE telling_id IN (SELECT id FROM tellings WHERE story_id IN ({s_in}))", s_ids)
        conn.execute(f"DELETE FROM disagreements WHERE story_a IN ({s_in}) OR story_b IN ({s_in})", s_ids + s_ids)
        conn.execute(f"DELETE FROM claims WHERE story_id IN ({s_in})", s_ids)
        conn.execute(f"DELETE FROM details WHERE story_id IN ({s_in})", s_ids)
        conn.execute(f"DELETE FROM tellings WHERE story_id IN ({s_in})", s_ids)
        conn.execute(f"UPDATE questions SET asked_call_id=NULL WHERE asked_call_id IN ({k_in})", k_ids)
        conn.execute(f"DELETE FROM questions WHERE narrator_id IN ({marks})", narrators)
        conn.execute("DELETE FROM stories WHERE family_id=?", (family_id,))
        conn.execute(
            "DELETE FROM decisions WHERE "
            f"(subject_type='story' AND subject_id IN ({s_in})) OR (subject_type='claim' AND subject_id IN ({c_in})) "
            f"OR (subject_type='call' AND subject_id IN ({k_in}))",
            s_ids + c_ids + k_ids,
        )
        for call_id in calls:
            conn.execute("DELETE FROM kv WHERE key LIKE ?", (f"ingest.unit:{call_id}:%",))
            conn.execute("DELETE FROM kv WHERE key = ?", (ingest._units_key(call_id),))
        conn.execute(f"DELETE FROM calls WHERE id IN ({k_in})", k_ids)
        if doomed_jobs:
            conn.execute(f"DELETE FROM jobs WHERE id IN ({','.join('?' * len(doomed_jobs))})", doomed_jobs)
        _forget_chapters(conn, family_id, stories, tellings, data_dir)
        reserve_ids(conn, family_id, water)
        conn.execute("UPDATE families SET box_folder_id=NULL WHERE id=?", (family_id,))
        db.kv_set(conn, NS_GEN_KEY, str(generation(conn) + 1))


# Box


async def ensure_box(ctx: Ctx, sheet: Hallorans, family_id: int) -> None:
    """The family's Box folder, and family.md / questions.md with the demo's contents (only over the empty
    templates: a file the family has edited is left alone). Then one sync so the rows exist."""
    spec = sheet.family
    conn = ctx.conn
    family = load_family(conn, family_id)
    if not family.box_folder_id:
        root = await ctx.box.ensure_folder(BOX_ROOT, box_folder_name(conn, sheet))
        conn.execute("UPDATE families SET box_folder_id=? WHERE id=?", (root, family_id))
        family = load_family(conn, family_id)
    folder = await boxsync.ensure_family_folder(ctx, family)
    wanted = {
        familyfile.FAMILY_FILE: family_md(sheet),
        familyfile.QUESTIONS_FILE: familyfile.QUESTIONS_TEMPLATE + f"- [ ] {spec.question}\n",
    }
    templates = {
        familyfile.FAMILY_FILE: boxsync.family_file_template(family),
        familyfile.QUESTIONS_FILE: familyfile.QUESTIONS_TEMPLATE,
    }
    for name, text in wanted.items():
        item = folder.files.get(name)
        if item is None:
            continue
        current = (await ctx.box.download(item.id)).decode("utf-8", errors="replace")
        if current == text or current != templates[name]:
            continue
        try:
            await ctx.box.upload_version(item.id, text.encode("utf-8"), if_match_etag=item.etag)
        except BoxConflict:
            continue
    await boxsync.sync(ctx, load_family(conn, family_id))


def box_folder_name(conn: sqlite3.Connection, sheet: Hallorans) -> str:
    """The demo's Box folder for the current reset generation: a reset never writes into an older folder."""
    gen = generation(conn)
    return sheet.family.box_folder if gen == 0 else f"{sheet.family.box_folder} — reset {gen}"


def family_md(sheet: Hallorans) -> str:
    """The demo's family.md: its narrators (no phones) and, when the sheet gives one, the family's Home line."""
    lines = "".join(f"- {n.name} ({n.relation})\n" for n in sheet.narrators)
    home = f"\nHome: {sheet.family.home.text}\n" if sheet.family.home else ""
    return (
        f"# The {sheet.family.name} family\n\n"
        f"> {sheet.family.label}\n\n"
        "Who Ibid calls, one person per line. The phone number and the call time are optional.\n\n"
        f"{lines}{home}"
    )


# queue


def family_jobs(conn: sqlite3.Connection, family_id: int, statuses: tuple[str, ...]) -> list[jobs.Job]:
    marks = ",".join("?" * len(statuses))
    rows = conn.execute(
        f"SELECT id, kind, payload_json, attempts FROM jobs WHERE status IN ({marks}) ORDER BY id", statuses
    ).fetchall()
    found = [jobs.Job(int(r[0]), str(r[1]), json.loads(r[2] or "{}"), int(r[3])) for r in rows]
    return [j for j in found if worker.job_family(conn, j.payload) == family_id]


async def drain(
    ctx: Ctx,
    family_id: int,
    cap_s: float = DRAIN_CAP_S,
    now: Clock = time.monotonic,
    sleep: Sleep = asyncio.sleep,
) -> bool:
    """Run the demo family's queued jobs through the worker's own run_job until none are left or cap_s
    passes. Jobs of any other family are never claimed. A job waiting out its retry backoff is waited for.
    True when the demo family has nothing left to do."""
    conn = ctx.conn
    deadline = now() + cap_s
    while now() < deadline:
        mine = {j.id for j in family_jobs(conn, family_id, ("queued",))}
        ready = next((j for j in jobs.due(conn, ctx.clock()) if j.id in mine), None)
        claimed = jobs.claim_job(conn, ready.id) if ready is not None else None
        if claimed is not None:
            await worker.run_job(ctx, claimed)
            continue
        if ready is None and not mine:
            return True
        await sleep(min(RETRY_POLL_S, max(0.0, deadline - now())))
    return not family_jobs(conn, family_id, ("queued", "running"))


# summary


async def summarise(ctx: Ctx, family_id: int, drained: bool) -> Summary:
    conn = ctx.conn
    family = load_family(conn, family_id)
    out = Summary(family_id, drained=drained)
    out.stories = conn.execute(
        "SELECT COUNT(*) FROM stories WHERE family_id=? AND status='active'", (family_id,)
    ).fetchone()[0]
    out.merged_retellings = conn.execute(
        "SELECT COUNT(*) FROM tellings t JOIN stories s ON s.id=t.story_id WHERE s.family_id=? AND EXISTS("
        "SELECT 1 FROM tellings o WHERE o.story_id=t.story_id AND o.narrator_id=t.narrator_id AND o.id<t.id)",
        (family_id,),
    ).fetchone()[0]
    out.two_versions = conn.execute(
        "SELECT COUNT(*) FROM disagreements d JOIN stories s ON s.id=d.story_a WHERE s.family_id=?", (family_id,)
    ).fetchone()[0]
    rows = conn.execute(
        "SELECT f.verdict, COUNT(*) FROM footnotes f JOIN claims c ON c.id=f.claim_id "
        "JOIN stories s ON s.id=c.story_id WHERE s.family_id=? GROUP BY f.verdict",
        (family_id,),
    ).fetchall()
    out.footnotes = {r[0]: r[1] for r in rows}
    out.jobs_failed = len(family_jobs(conn, family_id, ("failed",)))
    out.jobs_waiting = len(family_jobs(conn, family_id, ("queued", "running")))
    if family.box_folder_id:
        top = await ctx.box.list_folder(family.box_folder_id)
        names = [i.name for i in top if i.type == "file"]
        for folder in (i for i in top if i.type == "folder"):
            names += [f"{folder.name}/{i.name}" for i in await ctx.box.list_folder(folder.id) if i.type == "file"]
        out.box_files = sorted(names)
    book = conn.execute("SELECT box_id FROM box_files WHERE path=?", (book_key(family_id, BOOK_NAME),)).fetchone()
    if book is not None and book["box_id"]:
        out.book_url = BOX_FILE_URL.format(id=book["box_id"])
    return out


# run


async def prepare(
    ctx: Ctx, sheet: Hallorans, do_reset: bool = False, say: Callable[[str], None] = print
) -> tuple[int, dict[str, int]]:
    """Family, narrators, Box folder, family.md and the queued question: everything a call needs to exist."""
    conn = ctx.conn
    ensure_idle(conn)
    family_id, ids = ensure_family(conn, sheet)
    if do_reset:
        reset(conn, family_id, ctx.data_dir)
        say("reset: deleted the demo family's database rows; a new Box folder is used (the old one is left as it was)")
        family_id, ids = ensure_family(conn, sheet)
    await ensure_box(ctx, sheet, family_id)
    return family_id, ids


async def seed(
    ctx: Ctx,
    sheet: Hallorans,
    transcripts: Path = personas.TRANSCRIPTS_DIR,
    do_reset: bool = False,
    cap_s: float = DRAIN_CAP_S,
    now: Clock = time.monotonic,
    sleep: Sleep = asyncio.sleep,
    say: Callable[[str], None] = print,
) -> Summary:
    loaded = load_transcripts(sheet, transcripts)
    cost.guard(cost.seed_estimate(len(loaded)), "the demo seed")
    ensure_idle(ctx.conn)
    family_id = ensure_family(ctx.conn, sheet)[0]
    marker = current_family.set(family_id)
    try:
        family_id, ids = await prepare(ctx, sheet, do_reset, say)
        for item in loaded:
            if is_ingested(ctx.conn, item.ref):
                say(f"skipped {item.step.file}: already ingested")
                continue
            call_id = await ingest.ingest_transcript(
                ctx, item.turns, ids[item.step.narrator], item.started_at, item.ref
            )
            say(f"ingested {item.step.file} as call {call_id}")
        jobs.enqueue(ctx.conn, jobs.BOXSYNC, {"family_id": family_id}, dedupe_key=f"boxsync:{family_id}")
        drained = await drain(ctx, family_id, cap_s, now, sleep)
    finally:
        current_family.reset(marker)
    summary = await summarise(ctx, family_id, drained)
    for line in summary.lines():
        say(line)
    return summary


def _args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="demo.seed", description=__doc__)
    p.add_argument("--reset", action="store_true", help="delete the demo family's database rows first and use a new Box folder")
    p.add_argument("--transcripts", type=Path, default=personas.TRANSCRIPTS_DIR)
    return p.parse_args(argv)


async def amain(args: argparse.Namespace) -> int:
    from demo.runtime import live_ctx

    sheet = personas.load()
    async with live_ctx() as ctx:
        await seed(ctx, sheet, args.transcripts, args.reset)
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(amain(_args(argv)))
    except (personas.PersonaError, SeedError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
