import pytest

from ibid.pipeline import book

CH = (
    "# The Flood\n\n*Rosa · told 2 times*\n\n"
    "The river rose.[^1] We **carried** the piano.\n\n"
    "### Told again\n\n- The dog was Biscuit.\n\n"
    "> **Two versions.** Rosa remembers the year as 1952. Max remembers it as 1953. Both kept.\n\n"
    "[^1]: A crest was recorded. [Evening Star](https://loc.gov/x)\n\n"
    "<!-- ibid:story=1 sha=abc -->\n"
)


def test_book_builds_pdf() -> None:
    pdf = book.build("Fox", [CH, CH.replace("Flood", "Fire")])
    assert pdf.startswith(b"%PDF")


def test_book_with_no_chapters_and_clippings() -> None:
    assert book.build("Fox", [], {"clip.png": b"x"}).startswith(b"%PDF")


def test_book_escapes_typst_specials() -> None:
    nasty = "# Cost $5 #1 _a_ @b <c> [d] `e` \\f *g*\n\nPrice: $5 #tag @home <x> \\n\n\n[^1]: Note #1 $ _\n"
    assert book.build("O'Brien #1 $", [nasty]).startswith(b"%PDF")


def test_markup_conversion() -> None:
    out = book.chapter_to_typst(CH)
    assert "= The Flood" in out
    assert '#footnote[A crest was recorded. #link("https://loc.gov/x")[Evening Star]]' in out
    assert "#strong[carried]" in out
    assert "#quote(block: true)" in out
    assert "ibid:story" not in out
    assert "[^1]" not in out


def test_escape() -> None:
    assert book.escape("a#b$c*d_e@f<g>h[i]j\\k`l") == "a\\#b\\$c\\*d\\_e\\@f\\<g\\>h\\[i\\]j\\\\k\\`l"


@pytest.mark.parametrize("bad", ["= x", "- x", "+ x", "/ x", "1. x", "// x"])
def test_line_start_markers_are_neutralised(bad: str) -> None:
    assert book.build("Fox", [f"# T\n\n{bad}\n"]).startswith(b"%PDF")


def test_book_skips_held_placeholder() -> None:
    placeholder = "# Secret\n\n*This chapter is held for family review.*\n\n<!-- ibid:story=3 held -->\n"
    assert book.chapter_to_typst(placeholder) == ""
    with_ph = book.build("Fox", [CH, placeholder])
    without = book.build("Fox", [CH])
    assert with_ph.startswith(b"%PDF")
    assert book.is_held(placeholder) and not book.is_held(CH)


def test_held_chapter_absent_from_compiled_source(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_compile(path: str) -> bytes:
        seen.append(open(path, encoding="utf-8").read())
        return b"%PDF-fake"

    monkeypatch.setattr(book.typst, "compile", fake_compile)
    placeholder = "# Secret Title\n\n*This chapter is held for family review.*\n\n<!-- ibid:story=3 held -->\n"
    book.build("Fox", [CH, placeholder])
    assert "The Flood" in seen[0]
    assert "Secret Title" not in seen[0] and "held for family review" not in seen[0]


def test_book_title_page_prints_label(monkeypatch: pytest.MonkeyPatch) -> None:
    label = "Fictional demo family: every person and line is invented"
    seen: list[tuple[str, str]] = []

    def fake_compile(path: str) -> bytes:
        root = path.rsplit("main.typ", 1)[0]
        seen.append((open(path, encoding="utf-8").read(), open(root + "template.typ", encoding="utf-8").read()))
        return b"%PDF-fake"

    monkeypatch.setattr(book.typst, "compile", fake_compile)
    book.build("Halloran", [CH], None, label)
    main, template = seen[0]
    assert f'label: "{label}"' in main
    assert "#label" in template  # printed on the title page
    book.build("Fox", [CH])
    assert "label: none" in seen[1][0]


def test_book_with_label_compiles() -> None:
    assert book.build("Halloran", [CH], None, 'Fictional "demo" #1 $5').startswith(b"%PDF")
