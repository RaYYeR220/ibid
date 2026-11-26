import difflib
import hashlib
import re
import sqlite3
from datetime import UTC, datetime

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
_CAP = re.compile(r"(^|[.!?]\s+)([a-z])")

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


FILLERS = {"um", "uh", "er", "erm", "hmm", "ah", "oh", "like", "well"}
FILLER_BIGRAMS = {("you", "know"), ("i", "mean")}
NUMBER_WORDS = {
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
    "nineteen", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety",
    "hundred", "thousand",
}
NEGATIONS = {"not", "no", "never", "nothing", "nobody", "none", "nor"}
MAX_FALSE_START = 4
COVERAGE_FLOOR = 0.90
_WORD = re.compile(r"[\w']+", re.UNICODE)


class HumanRemoved(HumanEditPending):
    pass


def _tokens(text: str) -> list[str]:
    return [t.strip("'") for t in _WORD.findall(text.lower().replace("’", "'")) if t.strip("'")]


def _protected(token: str) -> bool:
    return (
        any(c.isdigit() for c in token)
        or token in NUMBER_WORDS
        or token in NEGATIONS
        or token.endswith("n't")
    )


def _filler_mask(tokens: list[str]) -> list[bool]:
    mask = [t in FILLERS for t in tokens]
    for i in range(len(tokens) - 1):
        if (tokens[i], tokens[i + 1]) in FILLER_BIGRAMS:
            mask[i] = mask[i + 1] = True
    return mask


def _deletion_ok(src: list[str], mask: list[bool], i1: int, i2: int) -> tuple[bool, int]:
    """Whether src[i1:i2] may be dropped; second value counts non-filler tokens dropped."""
    rest = [src[k] for k in range(i1, i2) if not mask[k]]
    if not rest:
        return True, 0
    if any(_protected(t) for t in rest):
        return False, 0
    neighbours = {src[i1 - 1]} if i1 > 0 else set()
    if i2 < len(src):
        neighbours.add(src[i2])
    if all(t in neighbours for t in rest):
        return True, len(rest)
    if len(rest) <= MAX_FALSE_START and i2 < len(src) and src[i2] == rest[0]:
        return True, len(rest)
    return False, 0


def words_preserved(edited: str, source: str) -> bool:
    src, ed = _tokens(source), _tokens(edited)
    if not src:
        return not ed
    mask = _filler_mask(src)
    substantive = [i for i, f in enumerate(mask) if not f]
    if not substantive:
        return not ed
    if not ed:
        return False
    matcher = difflib.SequenceMatcher(None, src, ed, autojunk=False)
    kept = 0
    explained = 0
    for tag, i1, i2, _, _ in matcher.get_opcodes():
        if tag in ("insert", "replace"):
            return False
        if tag == "delete":
            ok, dropped = _deletion_ok(src, mask, i1, i2)
            if not ok:
                return False
            explained += dropped
        elif tag == "equal":
            kept += sum(1 for i in range(i1, i2) if not mask[i])
    return kept >= COVERAGE_FLOOR * (len(substantive) - explained)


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


def _place_markers(body: str, claims: list[str]) -> str:
    if not claims:
        return body
    spans = _sentence_spans(body)
    end_of_body = len(body.rstrip())
    inserts: dict[int, str] = {}
    for n, claim in enumerate(claims, start=1):
        want = set(_tokens(claim))
        best_end, best_score = end_of_body, 0
        for start, end in spans:
            score = len(want & set(_tokens(body[start:end])))
            if score > best_score:
                best_end, best_score = end, score
        inserts[best_end] = inserts.get(best_end, "") + f"[^{n}]"
    out = body
    for pos in sorted(inserts, reverse=True):
        out = out[:pos] + inserts[pos] + out[pos:]
    return out


def _flat(text: str) -> str:
    return " ".join(text.split())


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
            f"> **Two versions.** {name_a} remembers {d.field} as {d.version_a}. "
            f"{name_b} remembers it as {d.version_b}. Both kept."
        )
    defs: list[str] = []
    for i, (_, draft, source, url) in enumerate(footnotes, start=1):
        line = f"[^{i}]: {_flat(draft.text)}"
        if url:
            line += f" [{_flat(source or url)}]({url})"
        defs.append(line)
    if defs:
        parts.append("\n".join(defs))
    above = "\n\n".join(p for p in parts if p) + "\n\n"
    sha = hashlib.sha256(above.encode("utf-8")).hexdigest()
    return f"{above}<!-- ibid:story={story.id} sha={sha} -->\n"


def slug(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", title.lower().replace("'", "")).strip("-")[:60].strip("-")
    return s or "story"


def _upsert_row(conn: sqlite3.Connection, path: str, item: BoxItem, md: str, data: bytes) -> None:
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
            datetime.now(UTC).isoformat(),
        ),
    )


def placeholder(story: Story) -> str:
    return (
        f"# {_flat(story.title)}\n\n*This chapter is held for family review.*\n\n"
        f"<!-- ibid:story={story.id} held -->\n"
    )


async def _replace_public_copy(
    box: Box, conn: sqlite3.Connection, family_folder: str, story: Story, name: str
) -> None:
    path = f"{CHAPTERS_FOLDER}/{name}"
    row = conn.execute("SELECT box_id, etag, sha1 FROM box_files WHERE path=?", (path,)).fetchone()
    if row is None:
        return
    folder_id = await box.ensure_folder(family_folder, CHAPTERS_FOLDER)
    remote = next((i for i in await box.list_folder(folder_id) if i.id == row["box_id"]), None)
    if remote is None:
        return
    if remote.sha1 != row["sha1"] or not row["etag"]:
        raise HumanEditPending(path)
    md = placeholder(story)
    data = md.encode("utf-8")
    try:
        item = await box.upload_version(remote.id, data, if_match_etag=row["etag"])
    except BoxConflict as exc:
        raise HumanEditPending(path) from exc
    _upsert_row(conn, path, item, md, data)


async def publish(
    box: Box, conn: sqlite3.Connection, family: Family, story: Story, md: str, held: bool
) -> BoxItem:
    if not family.box_folder_id:
        raise ValueError("family has no Box folder")
    name = f"{story.id:03d}-{slug(story.title)}.md"
    if held:
        await _replace_public_copy(box, conn, family.box_folder_id, story, name)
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
        if remote.sha1 != row["sha1"] or not row["etag"]:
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
    _upsert_row(conn, path, item, md, data)
    return item
