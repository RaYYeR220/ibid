from datetime import date

import pytest

from ibid.sources.dates import resolve_when


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1955-08-18", (date(1955, 8, 17), date(1955, 8, 19))),
        ("1971-11", (date(1971, 11, 1), date(1971, 11, 30))),
        ("1971-02", (date(1971, 2, 1), date(1971, 2, 28))),
        ("1971-11-20/1971-11-30", (date(1971, 11, 20), date(1971, 11, 30))),
        ("Thanksgiving 1971", (date(1971, 11, 24), date(1971, 11, 26))),
        ("thanksgiving 2023", (date(2023, 11, 22), date(2023, 11, 24))),
        ("Christmas 1965", (date(1965, 12, 24), date(1965, 12, 26))),
        ("Christmas Eve 1965", (date(1965, 12, 23), date(1965, 12, 25))),
        ("New Year's Day 1970", (date(1969, 12, 31), date(1970, 1, 2))),
        ("Fourth of July 1969", (date(1969, 7, 3), date(1969, 7, 5))),
        ("July 4 1969", (date(1969, 7, 3), date(1969, 7, 5))),
    ],
)
def test_resolve_when_ok(text: str, expected: tuple[date, date]) -> None:
    assert resolve_when(text) == expected


def test_resolve_when_thanksgiving_1971() -> None:
    window = resolve_when("Thanksgiving 1971")
    assert window is not None
    start, end = window
    assert start <= date(1971, 11, 25) <= end


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "1971",
        "the summer of 1971",
        "a long time ago",
        "1971-01-01/1971-03-01",
        "1971-13",
        "1971-02-30",
    ],
)
def test_resolve_when_year_only_is_none(text: str | None) -> None:
    assert resolve_when(text) is None
