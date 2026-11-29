import pytest

from ibid import familyfile
from ibid.familyfile import NarratorLine


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("+1 (570) 555-0101", "+15705550101"),
        ("570.555.0101", "+15705550101"),
        ("1-570-555-0101", "+15705550101"),
        ("+44 20 7946 0958", "+442079460958"),
        ("0044 20 7946 0958", "+442079460958"),
        ("12345", None),
        ("555-0101", None),
        ("+1 570 CALL NOW", None),
        ("+0 570 555 0101", None),
    ],
)
def test_normalise_phone(raw: str, want: str | None) -> None:
    assert familyfile.normalise_phone(raw) == want


def test_parse_family_line_forms() -> None:
    text = (
        "# The Halloran family\n\n"
        "- Walt (grandfather) +1 570 555 0101 — calls Sunday 16:00 America/New_York\n"
        "* Aunt May (great-aunt) - calls sat 10am America/Chicago\n"
        "- Ruth\n"
        "- Ed (cousin) 570 555 0177\n"
        "- Lou — calls Sundays at 4:30 pm UTC\n"
        "- Bo (brother) — calls Sunday 25:00 America/New_York\n"
        "- [ ] not a narrator\n"
        "plain prose with Walt (grandfather) in it\n"
    )
    parsed = familyfile.parse_family(text)
    assert parsed.narrators == [
        NarratorLine("Walt", "grandfather", "+15705550101", "America/New_York", 6, 16),
        NarratorLine("Aunt May", "great-aunt", None, "America/Chicago", 5, 10),
        NarratorLine("Ruth", None, None, None, None, None),
        NarratorLine("Ed", "cousin", "+15705550177", None, None, None),
        NarratorLine("Lou", None, None, "UTC", 6, 16),
    ]
    assert parsed.unparsed == [
        "- Bo (brother) — calls Sunday 25:00 America/New_York",
        "- [ ] not a narrator",
    ]


def test_parse_family_ignores_comments_and_template() -> None:
    template = familyfile.family_template("Halloran")
    assert "<!--" in template and "calls" in template
    assert familyfile.parse_family(template) == familyfile.FamilyFile([], [])
    multi = "<!--\n- Walt (grandfather)\n-->\n- June (grandmother)\n"
    assert [n.name for n in familyfile.parse_family(multi).narrators] == ["June"]


def test_parse_family_rejects_unknown_zone_and_bad_phone() -> None:
    text = "- Bo — calls Sunday 16:00 Mars/Olympus\n- Al 12345\n- Cy (uncle) 570 555 0101 calls Friday 9 America/Denver\n"
    parsed = familyfile.parse_family(text)
    assert [n.name for n in parsed.narrators] == ["Cy"]
    assert parsed.narrators[0].call_day == 4 and parsed.narrators[0].call_hour == 9
    assert len(parsed.unparsed) == 2


def test_parse_questions_targets_and_asked() -> None:
    text = (
        familyfile.QUESTIONS_TEMPLATE
        + "- [ ] @Walt What did the bridge look like?\n"
        "- [ ] @aunt may, Who taught you to dance?\n"
        "- [ ] What was your first car?\n"
        "- [x] Where were you born? (asked 2026-11-01)\n"
        "- [ ] @Nobody Who is this?\n"
        "- [ ]\n"
    )
    lines, unparsed = familyfile.parse_questions(text, ["Walt", "June", "Aunt May"])
    got = [(q.asked, q.narrator, q.text) for q in lines]
    assert got == [
        (False, "Walt", "What did the bridge look like?"),
        (False, "Aunt May", "Who taught you to dance?"),
        (False, None, "What was your first car?"),
        (True, None, "Where were you born?"),
    ]
    assert unparsed == ["- [ ] @Nobody Who is this?"]


def test_normalise_question() -> None:
    assert familyfile.normalise_question("  What  was your FIRST car? ") == "what was your first car"


def test_mark_asked_rewrites_only_given_lines() -> None:
    text = "# Q\r\n- [ ] One?\r\n- [ ] Two?\r\n"
    lines, _ = familyfile.parse_questions(text, [])
    two = next(q for q in lines if q.text == "Two?")
    out = familyfile.mark_asked(text, {two.index: "2026-11-29"})
    assert out == "# Q\r\n- [ ] One?\r\n- [x] Two? (asked 2026-11-29)\r\n"


def test_review_roundtrip_and_ticks() -> None:
    empty = familyfile.render_review([])
    assert familyfile.parse_review(empty) == {}
    md = familyfile.render_review([(3, 'Is this the same story as "The flood"?\n(p=0.60)'), (4, "Keep it?")])
    assert '<!-- ibid:review=3 -->\nIs this the same story as "The flood"? (p=0.60)\n- [ ] yes\n- [ ] no\n' in md
    assert familyfile.parse_review(md) == {3: None, 4: None}
    header, blocks = md.split("<!-- ibid:review=3 -->", 1)
    ticked = blocks.replace("- [ ] yes", "- [x] yes", 1).replace("- [ ] no", "* [X] No", 2)
    assert familyfile.parse_review(header + "<!-- ibid:review=3 -->" + ticked) == {3: None, 4: "no"}
    yes_only = blocks.replace("- [ ] yes", "- [✓] yes", 1)
    assert familyfile.parse_review(header + "<!-- ibid:review=3 -->" + yes_only) == {3: "yes", 4: None}
    in_comment = header.replace("[ ] no", "[x] no") + "<!-- ibid:review=3 -->" + blocks
    assert familyfile.parse_review(in_comment) == {3: None, 4: None}


def test_review_prompt_cannot_hide_tick_boxes() -> None:
    md = familyfile.render_review([(5, 'Is this the same story as "The <!-- flood"? (p=0.60)')])
    assert familyfile.parse_review(md.replace("- [ ] yes", "- [x] yes")) == {5: "yes"}


def test_mark_asked_line_with_trailing_comment() -> None:
    text = "- [ ] One? <!-- from June -->\n"
    lines, _ = familyfile.parse_questions(text, [])
    assert [q.text for q in lines] == ["One?"]
    assert familyfile.mark_asked(text, {0: "2026-11-29"}) == "- [x] One? <!-- from June --> (asked 2026-11-29)\n"



def test_family_md_prose_bullet_not_a_narrator() -> None:
    text = (
        "- Grandma loves the blue armchair by the window\n"
        "- Bartholomew Montgomery-Fitzgerald Smythe-Worthington (uncle)\n"
        "- Al (the one who always brings the potato salad)\n"
        "- Mary Ann Van Dyke (aunt)\n"
        "- Ruth (aunt)\n"
    )
    parsed = familyfile.parse_family(text)
    assert [n.name for n in parsed.narrators] == ["Mary Ann Van Dyke", "Ruth"]
    assert len(parsed.unparsed) == 3


def test_family_md_reserved_relations_unparsed() -> None:
    parsed = familyfile.parse_family("- Gus (Guest)\n- Home (household) +1 570 555 0199\n- Ruth (aunt)\n")
    assert [n.name for n in parsed.narrators] == ["Ruth"]
    assert parsed.unparsed == ["- Gus (Guest)", "- Home (household) +1 570 555 0199"]


def test_narrator_line_keeps_its_source_line() -> None:
    parsed = familyfile.parse_family("  - Ruth (aunt)  \n")
    assert parsed.narrators[0].line == "- Ruth (aunt)"


def test_family_md_home_line() -> None:
    parsed = familyfile.parse_family("# The Halloran family\n\n- Walt (grandfather)\n\nHome: Stroudsburg, Pennsylvania\n")
    assert parsed.home == "Stroudsburg, Pennsylvania"
    assert [n.name for n in parsed.narrators] == ["Walt"] and parsed.unparsed == []
    assert familyfile.parse_family("- Walt (grandfather)\n").home is None


@pytest.mark.parametrize(
    "line",
    [
        "home:Stroudsburg, Pennsylvania",
        "  HOME  :   Stroudsburg ,   Pennsylvania  ",
        "- Home: Stroudsburg, Pennsylvania",
        "* home : Stroudsburg,Pennsylvania",
        "**Home:** Stroudsburg, Pennsylvania",
        "Home: Stroudsburg, Pennsylvania <!-- where Walt and Gene grew up -->",
    ],
)
def test_family_md_home_line_tolerates_spacing_case_and_markup(line: str) -> None:
    parsed = familyfile.parse_family(f"- June (grandmother)\n{line}\n")
    assert parsed.home == "Stroudsburg, Pennsylvania"
    assert [n.name for n in parsed.narrators] == ["June"] and parsed.unparsed == []


@pytest.mark.parametrize(
    "line",
    [
        "Home:",
        "Home:   ",
        "Home: +1 570 555 0101",
        "Home: 12 Main Street, Stroudsburg, PA 18360",
        "Home: <b>Stroudsburg</b>",
        "Home: " + "Stroudsburg " * 10,
        "- Home: @#$%",
    ],
)
def test_family_md_home_line_it_cannot_use_is_listed(line: str) -> None:
    parsed = familyfile.parse_family(f"- June (grandmother)\n{line}\n")
    assert parsed.home is None
    assert parsed.unparsed == [line.strip()]
    assert [n.name for n in parsed.narrators] == ["June"]


def test_family_md_first_home_line_wins() -> None:
    parsed = familyfile.parse_family("Home: Bad 1\nHome: Stroudsburg, PA\nHome: Scranton, PA\n")
    assert parsed.home == "Stroudsburg, PA"
    assert parsed.unparsed == ["Home: Bad 1", "Home: Scranton, PA"]


def test_family_md_home_is_not_a_narrator_or_prose() -> None:
    parsed = familyfile.parse_family(
        "<!-- Home: Stroudsburg, Pennsylvania -->\n"
        "We always called the farm home: it is where the barn was.\n"
        "- Home (household) +1 570 555 0199\n"
    )
    assert parsed.home is None
    assert parsed.unparsed == ["- Home (household) +1 570 555 0199"]


def test_family_template_carries_the_home_when_known() -> None:
    known = familyfile.family_template("Halloran", "Stroudsburg, Pennsylvania")
    assert "\nHome: Stroudsburg, Pennsylvania\n" in known
    assert familyfile.parse_family(known) == familyfile.FamilyFile([], [], "Stroudsburg, Pennsylvania")
    unknown = familyfile.family_template("Halloran")
    assert "Home:" in unknown and familyfile.parse_family(unknown) == familyfile.FamilyFile([], [])
    assert unknown.endswith("\n") and known.endswith("\n")


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("Stroudsburg, Pennsylvania", "Stroudsburg, Pennsylvania"),
        ("  st. louis ,missouri ", "st. louis, missouri"),
        ("Wilkes-Barre, PA", "Wilkes-Barre, PA"),
        ("O'Fallon, Illinois", "O'Fallon, Illinois"),
        ("", None),
        (" , ", None),
        ("18360", None),
        ("Stroudsburg; DROP TABLE", None),
    ],
)
def test_home_place(raw: str, want: str | None) -> None:
    assert familyfile.home_place(raw) == want


def test_review_prompts_bind_answers_to_the_question_shown() -> None:
    md = familyfile.render_review([(3, 'Keep "The flood again" out of the family book? (p=0.80)'), (4, "Keep it?")])
    md = md.replace("<!-- ibid:review=4 -->\nKeep it?\n", "<!-- ibid:review=4 -->\n")
    shown = familyfile.review_prompts(md)
    assert shown == {3: 'Keep "The flood again" out of the family book? (p=0.80)'}
    assert familyfile.same_prompt("keep “The flood   again” out of the family book? (p=0.80)", shown[3])
    assert not familyfile.same_prompt(shown[3], 'Keep "The \'55 flood" out of the family book? (p=0.80)')
