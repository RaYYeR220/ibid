import hashlib
import re
import sqlite3

import pytest

from ibid.gateway import GatewayError
from ibid.models import Family, Story, Telling
from ibid.pipeline import chapter
from ibid.pipeline.chapter import HumanEditPending
from ibid.pipeline.retell import Disagreement
from ibid.pipeline.verify import FootnoteDraft
from tests.fakes import FakeBox, FakeOllama

STORY = Story(id=3, family_id=1, title="The Flood of '52", summary="s")
T1 = Telling(id=1, story_id=3, text="old", narrator_id=1)
T2 = Telling(id=2, story_id=3, text="new", narrator_id=1)
BODY = "The river rose past the porch in March. We carried the piano upstairs. Dad cried."
FAMILY = Family(id=1, slug="f", name="Fox", box_folder_id="0")
PATH = "chapters/003-the-flood-of-52.md"


def draft(text: str = "A river crest was recorded.") -> FootnoteDraft:
    return FootnoteDraft("supports", 0.9, text, 0, 1)


def render(**kw: object) -> str:
    args: dict = dict(
        story=STORY,
        narrator_name="Rosa",
        body_by_telling=[(T1, "Old words."), (T2, BODY)],
        details=[],
        footnotes=[],
        disagreements=[],
    )
    args.update(kw)
    return chapter.render(**args)


def test_chapter_has_footnotes_and_trailer() -> None:
    md = render(footnotes=[("river rose in March", draft(), "Evening Star", "https://loc.gov/x")])
    lines = md.rstrip("\n").split("\n")
    assert lines[0] == "# The Flood of '52"
    assert "*Rosa · told 2 times*" in md
    assert "Old words." not in md
    assert "[^1]: A river crest was recorded. [Evening Star](https://loc.gov/x)" in md
    m = re.fullmatch(r"<!-- ibid:story=3 sha=([0-9a-f]{64}) -->", lines[-1])
    assert m
    above = md[: md.rindex("<!-- ibid:")]
    assert m.group(1) == hashlib.sha256(above.encode()).hexdigest()


def test_single_telling_byline_and_no_url_definition() -> None:
    md = render(body_by_telling=[(T2, BODY)], footnotes=[("porch", draft("Context."), None, None)])
    assert "*Rosa · told 1 time*" in md
    assert "[^1]: Context.\n" in md


def test_two_versions_block() -> None:
    d = Disagreement("the year", "1952", "1953", 0.9, 1)
    md = render(disagreements=[(d, "Rosa", "Max")])
    assert "> **Two versions.** Rosa remembers the year as 1952. Max remembers it as 1953. Both kept." in md


def test_told_again_details() -> None:
    md = render(details=["The dog was called Biscuit."])
    assert "### Told again\n\n- The dog was called Biscuit." in md
    assert "### Told again" not in render()


def test_footnote_marker_after_best_sentence() -> None:
    md = render(
        footnotes=[
            ("we carried the piano upstairs", draft("a"), None, None),
            ("completely unrelated zebra", draft("b"), None, None),
        ]
    )
    assert "We carried the piano upstairs.[^1] Dad cried.[^2]" in md


def test_footnote_marker_tie_goes_to_earlier_sentence() -> None:
    md = render(
        body_by_telling=[(T2, "Rain fell hard. Rain fell soft.")],
        footnotes=[("rain", draft(), None, None)],
    )
    assert "Rain fell hard.[^1] Rain fell soft." in md


def test_words_preserved_accepts_clean_edit() -> None:
    src = "Um, we, we went to the the lake in 1952, you know, and uh swam."
    assert chapter.words_preserved("We went to the lake in 1952 and swam.", src)


def test_words_preserved_rejects_invented_fact() -> None:
    src = "We went to the lake in 1952 and swam."
    assert not chapter.words_preserved(
        "We went to the lake in 1952 and swam. Grandfather bought a sailboat that summer.", src
    )


def test_words_preserved_rejects_changed_numbers() -> None:
    src = "We went to the lake in 1952 and swam."
    assert not chapter.words_preserved("We went to the lake in 1953 and swam.", src)


def test_clean_words() -> None:
    assert chapter.clean_words("um, we went   home. uh then  er we slept") == "We went home. Then we slept"


async def test_edit_words_uses_model_when_guard_passes() -> None:
    src = "Um we went to the lake, you know, in 1952."
    ollama = FakeOllama(["We went to the lake in 1952."])
    assert await chapter.edit_words(ollama, "m", src) == "We went to the lake in 1952."
    assert src in ollama.calls[0]["messages"][-1]["content"]


async def test_edit_words_falls_back_on_guard_failure() -> None:
    src = "um we went to the lake in 1952."
    ollama = FakeOllama(["We went to the lake in 1952 and found buried treasure with grandfather."])
    assert await chapter.edit_words(ollama, "m", src) == "We went to the lake in 1952."


async def test_edit_words_falls_back_on_model_error() -> None:
    class Boom(FakeOllama):
        async def chat(self, messages, model):  # type: ignore[no-untyped-def]
            raise GatewayError("ollama", 500, "down")

    assert await chapter.edit_words(Boom(), "m", "uh hello there friend") == "Hello there friend"


def row(conn: sqlite3.Connection, path: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM box_files WHERE path=?", (path,)).fetchone()


async def test_publish_uploads_new_and_records_row(conn: sqlite3.Connection) -> None:
    box = FakeBox()
    item = await chapter.publish(box, conn, FAMILY, STORY, "# hi\n", held=False)
    assert item.name == "003-the-flood-of-52.md"
    r = row(conn, PATH)
    assert r["box_id"] == item.id and r["etag"] == item.etag
    assert r["sha1"] == hashlib.sha1(b"# hi\n").hexdigest()
    assert r["last_seen_text_hash"] == hashlib.sha256(b"# hi\n").hexdigest()
    assert r["synced_at"]


async def test_private_story_goes_to_held_folder(conn: sqlite3.Connection) -> None:
    box = FakeBox()
    item = await chapter.publish(box, conn, FAMILY, STORY, "# hi\n", held=True)
    assert box.folders[box.files[item.id]["folder"]] == ("0", "Held for review")
    assert row(conn, "Held for review/003-the-flood-of-52.md")


async def test_publish_updates_version_with_if_match(conn: sqlite3.Connection) -> None:
    box = FakeBox()
    first = await chapter.publish(box, conn, FAMILY, STORY, "v1\n", held=False)
    second = await chapter.publish(box, conn, FAMILY, STORY, "v2\n", held=False)
    assert second.id == first.id and second.etag != first.etag
    assert box.files[first.id]["data"] == b"v2\n"
    assert row(conn, PATH)["etag"] == second.etag


async def test_publish_refuses_on_human_edit(conn: sqlite3.Connection) -> None:
    box = FakeBox()
    first = await chapter.publish(box, conn, FAMILY, STORY, "v1\n", held=False)
    await box.upload_version(first.id, b"edited by family\n")
    with pytest.raises(HumanEditPending) as ei:
        await chapter.publish(box, conn, FAMILY, STORY, "v2\n", held=False)
    assert ei.value.path == PATH
    assert box.files[first.id]["data"] == b"edited by family\n"


async def test_publish_refuses_unknown_existing_file(conn: sqlite3.Connection) -> None:
    box = FakeBox()
    folder = await box.ensure_folder("0", "chapters")
    await box.upload(folder, "003-the-flood-of-52.md", b"someone wrote this\n")
    with pytest.raises(HumanEditPending):
        await chapter.publish(box, conn, FAMILY, STORY, "v1\n", held=False)
    assert row(conn, PATH) is None


async def test_publish_maps_upload_409_to_pending(conn: sqlite3.Connection) -> None:
    class Racy(FakeBox):
        async def upload(self, folder_id, name, data):  # type: ignore[no-untyped-def]
            raise GatewayError("box", 409, "item with name already exists")

    with pytest.raises(HumanEditPending):
        await chapter.publish(Racy(), conn, FAMILY, STORY, "v1\n", held=False)


async def test_publish_maps_etag_conflict_to_pending(conn: sqlite3.Connection) -> None:
    box = FakeBox()
    first = await chapter.publish(box, conn, FAMILY, STORY, "v1\n", held=False)
    conn.execute("UPDATE box_files SET etag='stale' WHERE box_id=?", (first.id,))
    with pytest.raises(HumanEditPending):
        await chapter.publish(box, conn, FAMILY, STORY, "v2\n", held=False)
