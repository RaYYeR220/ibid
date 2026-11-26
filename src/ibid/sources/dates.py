import calendar
import re
from datetime import date, timedelta

MAX_RANGE_DAYS = 31

_ISO_DAY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_ISO_MONTH = re.compile(r"^(\d{4})-(\d{2})$")
_ISO_RANGE = re.compile(r"^(\d{4}-\d{2}-\d{2})/(\d{4}-\d{2}-\d{2})$")
_THANKSGIVING = re.compile(r"^thanksgiving(?: day)? (\d{4})$", re.I)
_CHRISTMAS = re.compile(r"^christmas(?: day)? (\d{4})$", re.I)
_CHRISTMAS_EVE = re.compile(r"^christmas eve (\d{4})$", re.I)
_NEW_YEAR = re.compile(r"^new year[’']?s day (\d{4})$", re.I)
_JULY_4 = re.compile(r"^(?:fourth of july|july 4(?:th)?),? (\d{4})$", re.I)


def _day(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _around(d: date | None) -> tuple[date, date] | None:
    if d is None:
        return None
    return d - timedelta(days=1), d + timedelta(days=1)


def _thanksgiving(year: int) -> date:
    first = date(year, 11, 1)
    return first + timedelta(days=(3 - first.weekday()) % 7 + 21)


def resolve_when(when_text: str | None) -> tuple[date, date] | None:
    if not when_text:
        return None
    t = when_text.strip()
    if m := _ISO_DAY.match(t):
        return _around(_day(int(m[1]), int(m[2]), int(m[3])))
    if m := _ISO_MONTH.match(t):
        y, mo = int(m[1]), int(m[2])
        if not 1 <= mo <= 12 or y < 1:
            return None
        return date(y, mo, 1), date(y, mo, calendar.monthrange(y, mo)[1])
    if m := _ISO_RANGE.match(t):
        try:
            start, end = date.fromisoformat(m[1]), date.fromisoformat(m[2])
        except ValueError:
            return None
        if end < start or (end - start).days + 1 > MAX_RANGE_DAYS:
            return None
        return start, end
    if m := _THANKSGIVING.match(t):
        return _around(_thanksgiving(int(m[1])))
    if m := _CHRISTMAS_EVE.match(t):
        return _around(_day(int(m[1]), 12, 24))
    if m := _CHRISTMAS.match(t):
        return _around(_day(int(m[1]), 12, 25))
    if m := _NEW_YEAR.match(t):
        return _around(_day(int(m[1]), 1, 1))
    if m := _JULY_4.match(t):
        return _around(_day(int(m[1]), 7, 4))
    return None
