import difflib
import hashlib
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ibid import db
from ibid.gateway import GatewayError
from ibid.models import Family, Story, Telling
from ibid.pipeline.retell import Disagreement
from ibid.pipeline.verify import FootnoteDraft
from ibid.providers.box import Box, BoxConflict, BoxItem
from ibid.providers.ollama import Ollama

CHAPTERS_FOLDER = "chapters"
HELD_FOLDER = "Held for review"
_FILLER = re.compile(r"\b(?:um+|uh+|erm|er)\b[,.]?\s*", re.IGNORECASE)
_SENTENCE_END = re.compile(r"[.!?]+[\"'”)]*(?=\s|$)")
_CLAUSE_END = re.compile(r"[,;:\u2013\u2014]|\s-{1,2}\s|--")
_CAP = re.compile(r"(^|[.!?]\s+)([a-z])")
_FOOTNOTE_REF = re.compile(r"\[\^(\d+)\]")
_TRAILER_LINE = re.compile(r"^<!--\s*ibid:.*-->$")

EDIT_INSTRUCTIONS = (
    "Lightly edit this spoken story for reading. Remove filler words (um, uh, you know), false "
    "starts and repeated words, and fix punctuation. Keep it in the first person and keep the "
    "speaker's own wording. Add nothing: no new facts, names, numbers or sentences. "
    "Reply with the edited text only."
)


class HumanEditPending(Exception):
    def __init__(self, path: str) -> None:
        super().__init__(f"a person has edited or created {path}; Ibid will not overwrite it")
        self.path = path


class HumanRemoved(HumanEditPending):
    pass


FILLERS = {"um", "uh", "er", "erm", "hmm", "ah", "oh"}
COMMA_FILLERS = {"like", "well"}
FILLER_BIGRAMS = {("you", "know"), ("i", "mean")}
NUMBER_WORDS = {
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
    "nineteen", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety",
    "hundred", "thousand",
}
NEGATIONS = {"not", "no", "never", "nothing", "nobody", "none", "nor"}
JOINERS = {"and", "or", "but", "nor", "then", "with", "so", "plus"}
MAX_FALSE_START = 4
MIN_FALSE_START_CAP = 4
FALSE_START_SHARE = 0.10
_WORD = re.compile(r"[\w']+", re.UNICODE)


@dataclass
class _Scan:
    """Source tokens with, per token: filler or not, its sentence and its clause (sentences split further
    at , ; : and dashes)."""

    tokens: list[str]
    filler: list[bool]
    sentence: list[int]
    clause: list[int]


def _word_spans(text: str) -> list[tuple[str, int, int]]:
    out: list[tuple[str, int, int]] = []
    for m in _WORD.finditer(text.lower().replace("\u2019", "'")):
        word = m.group().strip("'")
        if word:
            out.append((word, m.start(), m.end()))
    return out


def _tokens(text: str) -> list[str]:
    return [w for w, _, _ in _word_spans(text)]


def _scan(text: str) -> _Scan:
    """like/well count as fillers only when set off by commas on both sides ("it was, like, cold"), or as
    "Well," opening a sentence; "the well, and" keeps its noun."""
    spans = _word_spans(text)
    tokens = [w for w, _, _ in spans]
    ends = [m.end() for m in _SENTENCE_END.finditer(text)]
    breaks = sorted(ends + [m.end() for m in _CLAUSE_END.finditer(text)])
    filler = [t in FILLERS for t in tokens]
    sentence: list[int] = []
    clause: list[int] = []
    for k, (w, start, end) in enumerate(spans):
        sentence.append(sum(1 for e in ends if e <= start))
        clause.append(sum(1 for e in breaks if e <= start))
        if w in COMMA_FILLERS:
            before = text[:start].rstrip()[-1:] == ","
            after = text[end:].lstrip()[:1] == ","
            opens = w == "well" and (k == 0 or sentence[k] != sentence[k - 1])
            filler[k] = after and (before or opens)
    for k in range(len(tokens) - 1):
        if (tokens[k], tokens[k + 1]) in FILLER_BIGRAMS:
            filler[k] = filler[k + 1] = True
    return _Scan(tokens, filler, sentence, clause)


def _protected(token: str) -> bool:
    return (
        any(c.isdigit() for c in token)
        or token in NUMBER_WORDS
        or token in NEGATIONS
        or token.endswith("n't")
    )


def _next_kept(scan: _Scan, k: int) -> int | None:
    k += 1
    while k < len(scan.tokens) and scan.filler[k]:
        k += 1
    return k if k < len(scan.tokens) else None


def _deletion(scan: _Scan, i1: int, i2: int) -> int | None:
    """Tokens dropped as false starts if the run src[i1:i2] may be removed, else None.

    A repeated single word ("the the") may go when the copy that stays is in the same sentence as the run
    ("Ed. Ed was tall" keeps both). A run that is not an immediate repeat may go only as a false start: at
    most MAX_FALSE_START words, no joiners, followed in the same clause by the word it started with ("My
    brother, my cousin" is a list, not a false start)."""
    src = scan.tokens
    rest = [src[k] for k in range(i1, i2) if not scan.filler[k]]
    if any(_protected(t) for t in rest):
        return None
    if not rest:
        return 0
    run_sentences = {scan.sentence[k] for k in range(i1, i2) if not scan.filler[k]}
    neighbours: set[str] = set()
    if i1 > 0 and {scan.sentence[i1 - 1]} == run_sentences:
        neighbours.add(src[i1 - 1])
    if i2 < len(src) and {scan.sentence[i2]} == run_sentences:
        neighbours.add(src[i2])
    if len(set(rest)) == 1 and rest[0] in neighbours:
        return 0
    segments: list[list[int]] = [[]]
    for k in range(i1, i2):
        if scan.filler[k]:
            if segments[-1]:
                segments.append([])
        else:
            segments[-1].append(k)
    total = 0
    for seg in (s for s in segments if s):
        words = [src[k] for k in seg]
        first = seg[0]
        if len(seg) <= MAX_FALSE_START and src[max(0, first - len(seg)) : first] == words:
            total += len(seg)
            continue
        nxt = _next_kept(scan, seg[-1])
        if (
            len(seg) > MAX_FALSE_START
            or any(w in JOINERS for w in words)
            or nxt is None
            or src[nxt] != words[0]
            or len({scan.sentence[k] for k in seg}) != 1
            or scan.sentence[nxt] != scan.sentence[seg[-1]]
            or len({scan.clause[k] for k in (*seg, nxt)}) != 1
        ):
            return None
        total += len(seg)
    return total


def words_preserved(edited: str, source: str) -> bool:
    scan = _scan(source)
    ed = _tokens(edited)
    substantive = sum(1 for f in scan.filler if not f)
    if not substantive:
        return not ed
    if not ed:
        return False
    removed = 0
    matcher = difflib.SequenceMatcher(None, scan.tokens, ed, autojunk=False)
    for tag, i1, i2, _, _ in matcher.get_opcodes():
        if tag in ("insert", "replace"):
            return False
        if tag == "delete":
            dropped = _deletion(scan, i1, i2)
            if dropped is None:
                return False
            removed += dropped
    return removed <= max(MIN_FALSE_START_CAP, FALSE_START_SHARE * substantive)


def clean_words(source: str) -> str:
    text = _FILLER.sub("", source)
    text = re.sub(r"\s+", " ", text).strip()
    return _CAP.sub(lambda m: m.group(1) + m.group(2).upper(), text)


async def edit_words(ollama: Ollama, model: str, source_text: str) -> str:
    messages = [
        {"role": "system", "content": EDIT_INSTRUCTIONS},
        {"role": "user", "content": source_text},
    ]
    try:
        edited = (await ollama.chat(messages, model)).strip()
    except Exception:
        return clean_words(source_text)
    if edited and words_preserved(edited, source_text):
        return edited
    return clean_words(source_text)


def _content_tokens(text: str) -> set[str]:
    return {
        t for t in _tokens(text) if len(t) >= 4 or any(c.isdigit() for c in t)
    }


def _sentence_spans(body: str) -> list[tuple[int, int]]:
    ends = [m.end() for m in _SENTENCE_END.finditer(body)]
    last = len(body.rstrip())
    if last and (not ends or ends[-1] < last):
        ends.append(last)
    spans: list[tuple[int, int]] = []
    start = 0
    for end in ends:
        spans.append((start, end))
        start = end
    return spans


def _place_markers(body: str, claims: list[str], start: int = 1) -> str:
    if not claims:
        return body
    spans = _sentence_spans(body)
    end_of_body = len(body.rstrip())
    inserts: dict[int, str] = {}
    for n, claim in enumerate(claims, start=start):
        want = _content_tokens(claim)
        best_end, best_score = end_of_body, 0
        for start, end in spans:
            score = len(want & _content_tokens(body[start:end]))
            if score > best_score:
                best_end, best_score = end, score
        inserts[best_end] = inserts.get(best_end, "") + f"[^{n}]"
    out = body
    for pos in sorted(inserts, reverse=True):
        out = out[:pos] + inserts[pos] + out[pos:]
    return out


def _flat(text: str) -> str:
    return " ".join(text.split())


SHORT_VERSION_WORDS = 6


def _two_versions_line(field: str, name_a: str, version_a: str, name_b: str, version_b: str) -> str:
    """Short versions read as one sentence ("Rosa remembers the year as 1952"); whole remembered sentences are
    quoted as each person said them, under the thing they differ on."""
    if field[:1].isupper() and not field[:2].isupper():
        field = field[:1].lower() + field[1:]
    if max(len(version_a.split()), len(version_b.split())) <= SHORT_VERSION_WORDS:
        return f"> **Two versions.** {name_a} remembers {field} as {version_a}. {name_b} remembers it as {version_b}. Both kept."
    a, b = version_a.rstrip(" ."), version_b.rstrip(" .")
    return f"> **Two versions: {field}.** {name_a}: “{a}.” {name_b}: “{b}.” Both kept."


def render(
    story: Story,
    narrator_name: str,
    body_by_telling: list[tuple[Telling, str]],
    details: list[str],
    footnotes: list[tuple[str, FootnoteDraft, str | None, str | None]],
    disagreements: list[tuple[Disagreement, str, str]],
) -> str:
    n = len(body_by_telling)
    title = _flat(story.title)
    narrator_name = _flat(narrator_name)
    details = [_flat(d) for d in details]
    body = ""
    if body_by_telling:
        body = max(body_by_telling, key=lambda tb: tb[0].id)[1].strip()
    body = _place_markers(body, [claim for claim, _, _, _ in footnotes])
    parts = [f"# {title}", f"*{narrator_name} · told {n} {'time' if n == 1 else 'times'}*", body]
    if details:
        parts.append("### Told again\n\n" + "\n".join(f"- {d}" for d in details))
    for d, name_a, name_b in disagreements:
        parts.append(
            _two_versions_line(_flat(d.field), _flat(name_a), _flat(d.version_a), _flat(name_b), _flat(d.version_b))
        )
    defs = _definitions(footnotes, 1)
    if defs:
        parts.append(defs)
    above = "\n\n".join(p for p in parts if p) + "\n\n"
    sha = hashlib.sha256(above.encode("utf-8")).hexdigest()
    return f"{above}<!-- ibid:story={story.id} sha={sha} -->\n"


def _definitions(footnotes: list[tuple[str, FootnoteDraft, str | None, str | None]], start: int) -> str:
    defs: list[str] = []
    for i, (_, draft, source, url) in enumerate(footnotes, start=start):
        line = f"[^{i}]: {_flat(draft.text)}"
        if url:
            line += f" [{_flat(source or url)}]({url})"
        defs.append(line)
    return "\n".join(defs)


def last_footnote_number(text: str) -> int:
    return max((int(n) for n in _FOOTNOTE_REF.findall(text)), default=0)


def added_section(
    since: str,
    tellings: list[tuple[str | None, str, list[tuple[str, FootnoteDraft, str | None, str | None]]]],
    earlier: list[tuple[str, FootnoteDraft, str | None, str | None]],
    first_number: int,
) -> str:
    """New material for a chapter the family has taken over, to go below their text.

    tellings: (teller, edited words, footnotes on that telling) for each new telling;
    earlier: new footnotes on tellings the family's text already covers.
    """
    parts = [f"### Added after {since}"]
    number = first_number
    ordered: list[tuple[str, FootnoteDraft, str | None, str | None]] = []
    for teller, body, notes in tellings:
        if teller:
            parts.append(f"*Told again by {_flat(teller)}.*")
        parts.append(_place_markers(body.strip(), [n[0] for n in notes], number))
        number += len(notes)
        ordered.extend(notes)
    if earlier:
        parts.append(
            "\n".join(f"- As told: {_flat(claim)}[^{number + i}]" for i, (claim, _, _, _) in enumerate(earlier))
        )
        ordered.extend(earlier)
    defs = _definitions(ordered, first_number)
    if defs:
        parts.append(defs)
    return "\n\n".join(p for p in parts if p)


def append_section(text: str, section: str) -> str:
    """text with section added at the end, above a closing Ibid trailer if there is one."""
    lines = text.rstrip().split("\n")
    if len(lines) > 1 and _TRAILER_LINE.match(lines[-1].strip()):
        head = "\n".join(lines[:-1]).rstrip()
        return f"{head}\n\n{section}\n\n{lines[-1].strip()}\n"
    return f"{text.rstrip()}\n\n{section}\n"


def unhold(text: str, story_id: int) -> str:
    """Turn Ibid's own held trailer for a story back into a plain one; the rest of the text is untouched."""
    held = re.compile(rf"^<!--\s*ibid:story={story_id}\s+held\s*-->(?=[ \t\r]*$)", re.MULTILINE)
    return held.sub(f"<!-- ibid:story={story_id} -->", text)


def family_owned_key(story_id: int) -> str:
    return f"chapter.family_owned:{story_id}"


def is_family_owned(conn: sqlite3.Connection, story_id: int) -> bool:
    return db.kv_get(conn, family_owned_key(story_id)) == "1"


def baseline_path(folder: Path, story_id: int) -> Path:
    return folder / f"{story_id}.md"


def save_baseline(folder: Path, story_id: int, md: str) -> None:
    """Keep the chapters/ text Ibid last published (or accepted from the family) for later diffs."""
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f".{story_id}.{os.getpid()}.tmp"
    tmp.write_text(md, encoding="utf-8", newline="")
    os.replace(tmp, baseline_path(folder, story_id))


def load_baseline(folder: Path, story_id: int) -> str | None:
    target = baseline_path(folder, story_id)
    return target.read_text(encoding="utf-8", newline="") if target.exists() else None


def slug(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", title.lower().replace("'", "")).strip("-")[:60].strip("-")
    return s or "story"


def track_file(
    conn: sqlite3.Connection, path: str, item: BoxItem, md: str, data: bytes, when: datetime | None = None
) -> None:
    """Record the version Ibid just wrote (or accepted) as the one it last saw."""
    conn.execute(
        "INSERT INTO box_files(path, box_id, etag, sha1, last_seen_text_hash, synced_at) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET box_id=excluded.box_id, "
        "etag=excluded.etag, sha1=excluded.sha1, last_seen_text_hash=excluded.last_seen_text_hash, "
        "synced_at=excluded.synced_at",
        (
            path,
            item.id,
            item.etag,
            hashlib.sha1(data).hexdigest(),
            hashlib.sha256(md.encode("utf-8")).hexdigest(),
            (when or datetime.now(UTC)).isoformat(),
        ),
    )


def placeholder(story: Story) -> str:
    return (
        f"# {_flat(story.title)}\n\n*This chapter is held for family review.*\n\n"
        f"<!-- ibid:story={story.id} held -->\n"
    )


def merged_placeholder(story: Story, survivor_title: str | None) -> str:
    into = f'"{_flat(survivor_title)}"' if survivor_title else "another chapter"
    return f"# {_flat(story.title)}\n\n*Merged into {into}.*\n\n<!-- ibid:story={story.id} held -->\n"


def file_name(story: Story) -> str:
    return f"{story.id:03d}-{slug(story.title)}.md"


async def replace_public_copy(
    box: Box,
    conn: sqlite3.Connection,
    family_folder: str,
    story: Story,
    md: str,
    baseline_dir: Path | None = None,
) -> bool:
    """Swap Ibid's own unedited chapters/ copy of a story for md.

    False when Ibid has no copy there (never published, or a person removed it);
    HumanEditPending when a person changed the copy or the family has taken the chapter over.
    """
    path = f"{CHAPTERS_FOLDER}/{file_name(story)}"
    row = conn.execute("SELECT box_id, etag, sha1 FROM box_files WHERE path=?", (path,)).fetchone()
    if row is None:
        return False
    folder_id = await box.ensure_folder(family_folder, CHAPTERS_FOLDER)
    remote = next((i for i in await box.list_folder(folder_id) if i.id == row["box_id"]), None)
    if remote is None:
        return False
    if is_family_owned(conn, story.id) or remote.sha1 != row["sha1"] or not row["etag"]:
        raise HumanEditPending(path)
    data = md.encode("utf-8")
    try:
        item = await box.upload_version(remote.id, data, if_match_etag=row["etag"])
    except BoxConflict as exc:
        raise HumanEditPending(path) from exc
    track_file(conn, path, item, md, data)
    if baseline_dir is not None:
        save_baseline(baseline_dir, story.id, md)
    return True


async def publish(
    box: Box,
    conn: sqlite3.Connection,
    family: Family,
    story: Story,
    md: str,
    held: bool,
    baseline_dir: Path | None = None,
) -> BoxItem:
    if not family.box_folder_id:
        raise ValueError("family has no Box folder")
    name = file_name(story)
    if held:
        await replace_public_copy(box, conn, family.box_folder_id, story, placeholder(story), baseline_dir)
    folder_name = HELD_FOLDER if held else CHAPTERS_FOLDER
    folder_id = await box.ensure_folder(family.box_folder_id, folder_name)
    path = f"{folder_name}/{name}"
    data = md.encode("utf-8")
    existing = await box.list_folder(folder_id)
    row = conn.execute("SELECT box_id, etag, sha1 FROM box_files WHERE path=?", (path,)).fetchone()
    if row is not None:
        remote = next((i for i in existing if i.id == row["box_id"]), None)
        if remote is None:
            raise HumanRemoved(path)
        owned = not held and is_family_owned(conn, story.id)
        if owned or remote.sha1 != row["sha1"] or not row["etag"]:
            raise HumanEditPending(path)
        try:
            item = await box.upload_version(remote.id, data, if_match_etag=row["etag"])
        except BoxConflict as exc:
            raise HumanEditPending(path) from exc
    else:
        if any(i.type == "file" and i.name == name for i in existing):
            raise HumanEditPending(path)
        try:
            item = await box.upload(folder_id, name, data)
        except GatewayError as exc:
            if exc.status == 409:
                raise HumanEditPending(path) from exc
            raise
    track_file(conn, path, item, md, data)
    if baseline_dir is not None and not held:
        save_baseline(baseline_dir, story.id, md)
    return item
