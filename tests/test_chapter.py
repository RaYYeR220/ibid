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


SRC_LONG = (
    "We had two brothers and a dog called Biscuit. We never went to the lake in winter. "
    "Dad drove us to the river every Sunday and we ate sandwiches on the bank."
)


@pytest.mark.parametrize(
    "edited",
    [
        SRC_LONG.replace("two brothers", "six brothers"),
        SRC_LONG + " Ed and May came too.",
        SRC_LONG.replace("never went", "went"),
        "We had two brothers and a dog called Biscuit. Dad drove us to the lake in winter. "
        "We never went to the river every Sunday and we ate sandwiches on the bank.",
        "Here is the edited text: " + SRC_LONG,
    ],
    ids=["number", "appended", "negation", "recombination", "preamble"],
)
def test_guard_rejects(edited: str) -> None:
    assert not chapter.words_preserved(edited, SRC_LONG)


def test_guard_rejects_number_change() -> None:
    assert not chapter.words_preserved("We had six brothers.", "We had two brothers.")
    assert not chapter.words_preserved("We had 2 brothers.", "We had two brothers.")


def test_guard_rejects_appended_sentence() -> None:
    assert not chapter.words_preserved("We swam. Ed and May came too.", "We swam.")


def test_guard_rejects_dropped_negation() -> None:
    assert not chapter.words_preserved("We went to the lake.", "We never went to the lake.")
    assert not chapter.words_preserved("We did go.", "We didn't go.")


def test_guard_rejects_recombination() -> None:
    assert not chapter.words_preserved("Dad cried. We left.", "We left. Dad cried.")


def test_guard_rejects_preamble() -> None:
    assert not chapter.words_preserved("Here is the edited text: We swam.", "We swam.")


def test_guard_rejects_non_ascii_invention() -> None:
    src = "Мы поехали на озеро летом."
    assert chapter.words_preserved(src, src)
    assert not chapter.words_preserved(src + " Дедушка купил лодку.", src)


def test_guard_rejects_truncated_summary() -> None:
    assert not chapter.words_preserved("We had two brothers and a dog.", SRC_LONG)
    assert not chapter.words_preserved("Ok.", SRC_LONG)
    assert not chapter.words_preserved("", SRC_LONG)


def test_guard_empty_source() -> None:
    assert chapter.words_preserved("", "")
    assert not chapter.words_preserved("Something.", "")


def test_guard_accepts_filler_and_false_start_removal() -> None:
    assert chapter.words_preserved(
        "We drove to the lake.", "We went um we went we drove to the the lake."
    )
    assert chapter.words_preserved("It was fine.", "Well, it was, I mean, fine.")


async def test_publish_refuses_when_family_removed_file(conn: sqlite3.Connection) -> None:
    box = FakeBox()
    first = await chapter.publish(box, conn, FAMILY, STORY, "v1\n", held=False)
    del box.files[first.id]
    with pytest.raises(chapter.HumanRemoved) as ei:
        await chapter.publish(box, conn, FAMILY, STORY, "v2\n", held=False)
    assert isinstance(ei.value, HumanEditPending) and ei.value.path == PATH
    assert box.files == {}


async def test_publish_refuses_without_stored_etag(conn: sqlite3.Connection) -> None:
    box = FakeBox()
    first = await chapter.publish(box, conn, FAMILY, STORY, "v1\n", held=False)
    conn.execute("UPDATE box_files SET etag='' WHERE box_id=?", (first.id,))
    with pytest.raises(HumanEditPending):
        await chapter.publish(box, conn, FAMILY, STORY, "v2\n", held=False)
    assert box.files[first.id]["data"] == b"v1\n"


async def test_publish_held_replaces_public_copy_with_placeholder(conn: sqlite3.Connection) -> None:
    box = FakeBox()
    public = await chapter.publish(box, conn, FAMILY, STORY, "# public secret\n", held=False)
    held = await chapter.publish(box, conn, FAMILY, STORY, "# full chapter\n", held=True)
    text = box.files[public.id]["data"].decode()
    assert "secret" not in text
    assert text == "# The Flood of '52\n\n*This chapter is held for family review.*\n\n<!-- ibid:story=3 held -->\n"
    assert box.files[held.id]["data"] == b"# full chapter\n"
    r = row(conn, PATH)
    assert r["sha1"] == hashlib.sha1(text.encode()).hexdigest()
    again = await chapter.publish(box, conn, FAMILY, STORY, "# back\n", held=False)
    assert again.id == public.id and box.files[public.id]["data"] == b"# back\n"


async def test_publish_held_refuses_when_public_copy_edited(conn: sqlite3.Connection) -> None:
    box = FakeBox()
    public = await chapter.publish(box, conn, FAMILY, STORY, "v1\n", held=False)
    await box.upload_version(public.id, b"family edit\n")
    with pytest.raises(HumanEditPending):
        await chapter.publish(box, conn, FAMILY, STORY, "full\n", held=True)
    assert box.files[public.id]["data"] == b"family edit\n"
    assert all(f["name"] != "003-the-flood-of-52.md" or f["data"] == b"family edit\n" for f in box.files.values())


def test_multiline_footnote_stays_in_footnote() -> None:
    story = Story(id=3, family_id=1, title="Two\nlines", summary=None)
    md = render(
        story=story,
        details=["first\nsecond"],
        footnotes=[("river", draft("note one\n\nnote two"), "Star\npaper", "https://x.org")],
    )
    assert "# Two lines\n" in md
    assert "- first second\n" in md
    assert "[^1]: note one note two [Star paper](https://x.org)\n" in md


def test_guard_rejects_coordination_drop() -> None:
    assert not chapter.words_preserved("My cousin fell in.", "My brother and my cousin fell in.")


def test_guard_rejects_list_item_drop() -> None:
    assert not chapter.words_preserved("Ed and May came.", "Ed and Sue and May came.")


def test_guard_rejects_sentence_drop() -> None:
    assert not chapter.words_preserved("We had two brothers.", "We had a dog. We had two brothers.")


def test_guard_counts_fillers_in_false_start() -> None:
    assert not chapter.words_preserved("Dad left.", "Dad hit him um uh hard. Dad left.")


def test_guard_like_as_content() -> None:
    assert not chapter.words_preserved("He was a father to me.", "He was like a father to me.")
    assert chapter.words_preserved("It was cold.", "It was, like, cold.")


def test_guard_well_as_content() -> None:
    assert not chapter.words_preserved("He fell in the.", "He fell in the well.")
    assert chapter.words_preserved("It was fine.", "Well, it was fine.")


def test_guard_false_start_cap() -> None:
    src = "We went we went to the lake and I saw I saw a boat and we sat we sat there."
    assert not chapter.words_preserved("We went to the lake and I saw a boat and we sat there.", src)
    assert chapter.words_preserved("We went to the lake and I saw I saw a boat and we sat there.", src)


def test_marker_ignores_stopwords_river() -> None:
    body = "We went to the store in the morning and it was the best. The Missouri flooded that year."
    md = render(
        body_by_telling=[(T2, body)],
        footnotes=[("The river flooded in 1952", draft(), None, None)],
    )
    assert "flooded that year.[^1]" in md and "best.[^1]" not in md


def test_marker_ignores_stopwords_barn() -> None:
    body = "Dad was in the army in the war. He came home and built the barn."
    md = render(
        body_by_telling=[(T2, body)],
        footnotes=[("Built barns were common after the war", draft(), None, None)],
    )
    assert "built the barn.[^1]" in md and "war.[^1]" not in md


def test_render_flattens_disagreement_and_narrator_fields() -> None:
    d = Disagreement("the\nyear", "19\n52", "1953", 0.9, 1)
    md = render(narrator_name="Ro\nsa", disagreements=[(d, "Ro\nsa", "M\nax")])
    assert "*Ro sa · told 2 times*" in md
    assert "> **Two versions.** Ro sa remembers the year as 19 52. M ax remembers it as 1953. Both kept." in md


def test_guard_rejects_dropping_a_comma_separated_list_item() -> None:
    src = "My brother, my cousin and my aunt came up the hill with us that night."
    assert not chapter.words_preserved("My cousin and my aunt came up the hill with us that night.", src)
    assert not chapter.words_preserved("We met; Ed came.", "We met; we sat, Ed came.")


def test_guard_like_and_well_are_fillers_only_when_set_off() -> None:
    src = "We went down to the well, and the water was black."
    assert not chapter.words_preserved("We went down to the, and the water was black.", src)
    assert not chapter.words_preserved("It was cold.", "It was like, cold.")
    assert not chapter.words_preserved("It was cold.", "It was, like cold.")
    assert chapter.words_preserved("It was cold.", "It was, like, cold.")
    assert chapter.words_preserved("It was fine. It rained.", "It was fine. Well, it rained.")
    assert not chapter.words_preserved("We drew water from the.", "We drew water from the well.")


def test_guard_single_token_repeat_stays_inside_its_sentence() -> None:
    src = "Ed. Ed was tall and he carried my sister up the hill."
    assert not chapter.words_preserved("Ed was tall and he carried my sister up the hill.", src)
    assert chapter.words_preserved("We drove to the lake.", "We drove to the the lake.")


def test_long_two_versions_are_quoted_under_the_field() -> None:
    from ibid.pipeline.chapter import _two_versions_line

    line = _two_versions_line(
        "Weather condition", "Walt", "It started snowing while we were eating.", "June",
        "It rained so hard that the power went out before the turkey was in the oven.",
    )
    assert line == (
        "> **Two versions: weather condition.** Walt: “It started snowing while we were eating.” "
        "June: “It rained so hard that the power went out before the turkey was in the oven.” Both kept."
    )
    assert _two_versions_line("the year", "Rosa", "1952", "Max", "1953") == (
        "> **Two versions.** Rosa remembers the year as 1952. Max remembers it as 1953. Both kept."
    )
