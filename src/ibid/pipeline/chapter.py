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
PRESERVED_MIN = 0.95
_FILLER = re.compile(r"\b(?:um+|uh+|erm|er)\b[,.]?\s*", re.IGNORECASE)
_TOKEN = re.compile(r"[a-z']+|\d+")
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


def _tokens(text: str) -> list[str]:
    out: list[str] = []
    for raw in _TOKEN.findall(text.lower()):
        word = raw.strip("'")
        if word.isdigit() or len(word) >= 4:
            out.append(word)
    return out


def words_preserved(edited: str, source: str) -> bool:
    mine = _tokens(edited)
    if not mine:
        return True
    known = set(_tokens(source))
    return sum(1 for t in mine if t in known) / len(mine) >= PRESERVED_MIN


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


def render(
    story: Story,
    narrator_name: str,
    body_by_telling: list[tuple[Telling, str]],
    details: list[str],
    footnotes: list[tuple[str, FootnoteDraft, str | None, str | None]],
    disagreements: list[tuple[Disagreement, str, str]],
) -> str:
    n = len(body_by_telling)
    body = ""
    if body_by_telling:
        body = max(body_by_telling, key=lambda tb: tb[0].id)[1].strip()
    body = _place_markers(body, [claim for claim, _, _, _ in footnotes])
    parts = [f"# {story.title}", f"*{narrator_name} · told {n} {'time' if n == 1 else 'times'}*", body]
    if details:
        parts.append("### Told again\n\n" + "\n".join(f"- {d}" for d in details))
    for d, name_a, name_b in disagreements:
        parts.append(
            f"> **Two versions.** {name_a} remembers {d.field} as {d.version_a}. "
            f"{name_b} remembers it as {d.version_b}. Both kept."
        )
    defs: list[str] = []
    for i, (_, draft, source, url) in enumerate(footnotes, start=1):
        line = f"[^{i}]: {draft.text}"
        if url:
            line += f" [{source or url}]({url})"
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


async def publish(
    box: Box, conn: sqlite3.Connection, family: Family, story: Story, md: str, held: bool
) -> BoxItem:
    if not family.box_folder_id:
        raise ValueError("family has no Box folder")
    folder_name = HELD_FOLDER if held else CHAPTERS_FOLDER
    folder_id = await box.ensure_folder(family.box_folder_id, folder_name)
    name = f"{story.id:03d}-{slug(story.title)}.md"
    path = f"{folder_name}/{name}"
    data = md.encode("utf-8")
    existing = await box.list_folder(folder_id)
    row = conn.execute("SELECT box_id, etag, sha1 FROM box_files WHERE path=?", (path,)).fetchone()
    remote = next((i for i in existing if row and i.id == row["box_id"]), None)
    if remote is not None and row is not None:
        if remote.sha1 != row["sha1"]:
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
