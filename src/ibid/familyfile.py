"""The family's own files in Box: family.md, questions.md and review.md (parse and render)."""

import re
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

FAMILY_FILE = "family.md"
QUESTIONS_FILE = "questions.md"
REVIEW_FILE = "review.md"

DAYS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6,
}
NAME_STOP = set("()[]{}<>@+#|") | set("0123456789")
SEPARATORS = " \t—–-,;:"
MAX_NAME_CHARS = 40
MAX_NAME_WORDS = 4
MAX_RELATION_CHARS = 30
GUEST_RELATION = "guest"
HOUSEHOLD_RELATION = "household"
RESERVED_RELATIONS = frozenset({GUEST_RELATION, HOUSEHOLD_RELATION})
PHONE_CHARS = re.compile(r"^\+?[\d\s().\-]+$")
MAX_HOME_CHARS = 80
HOME_EXAMPLE = "Stroudsburg, Pennsylvania"
PLACE_PUNCTUATION = frozenset(" ,.'’-")

_BULLET = re.compile(r"^\s*[-*+]\s+(?P<body>.*?)\s*$")
_HOME = re.compile(r"^\s*(?:[-*+]\s+)?[*_]*\s*home\s*[*_]*\s*:(?P<place>.*)$", re.IGNORECASE)
_CALLS = re.compile(r"\bcalls?\b", re.IGNORECASE)
_WHEN = re.compile(
    r"^(?P<day>[A-Za-z]+)\.?,?\s+(?:at\s+)?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*"
    r"(?P<ampm>[ap]\.?m\.?)?\s+(?P<tz>[A-Za-z][A-Za-z0-9_+\-]*(?:/[A-Za-z0-9_+\-]+)*)$",
    re.IGNORECASE,
)
_CHECKBOX = re.compile(r"^(?P<lead>\s*[-*+]\s*)\[(?P<mark>[^\]]?)\](?P<rest>.*)$")
_ASKED_SUFFIX = re.compile(r"\s*\(asked [^)]*\)\s*$", re.IGNORECASE)
_MARKER = re.compile(r"^\s*<!--\s*ibid:review=(\d+)\s*-->\s*$")
_TICK = re.compile(r"^\s*[-*+]?\s*\[(?P<mark>[^\]]?)\]\s*(?P<label>yes|no)\b", re.IGNORECASE)
NOTES_HEADING = "## Notes from Ibid"
_NOTES = re.compile(r"^\s*#{1,6}\s*notes from ibid\s*$", re.IGNORECASE)
_MARKDOWN = re.compile(r"([\\`*_\[\]<>#|])")

QUESTIONS_TEMPLATE = (
    "# Questions for the next call\n\n"
    "One question per line. Start with @Name to ask one person; without a name, Ibid asks everyone.\n\n"
    "<!-- - [ ] @Walt What did the bridge look like before the flood? -->\n"
)
REVIEW_HEADER = (
    "# For the family to check\n\n"
    "Ibid asks here when it is not sure. Tick yes or no under each question; Ibid reads your answers "
    "on its next visit and clears them from this page.\n\n"
    "<!-- Example: Is this the same story as \"The '55 flood\"?  - [x] yes  - [ ] no -->\n"
)

Answer = Literal["yes", "no"]


@dataclass(frozen=True)
class NarratorLine:
    name: str
    relation: str | None
    phone_e164: str | None
    tz: str | None
    call_day: int | None
    call_hour: int | None
    line: str = field(default="", compare=False)


@dataclass(frozen=True)
class FamilyFile:
    narrators: list[NarratorLine]
    unparsed: list[str]
    home: str | None = None


@dataclass(frozen=True)
class QuestionLine:
    index: int
    asked: bool
    narrator: str | None
    text: str


def flat(text: str) -> str:
    return " ".join(text.split())


def family_template(family_name: str, home: str | None = None) -> str:
    """family.md as Ibid first writes it, with the family's Home line when Ibid already knows it."""
    place = home_place(home or "")
    home_line = f"Home: {place}" if place else f"<!-- Home: {HOME_EXAMPLE} -->"
    return (
        f"# The {flat(family_name)} family\n\n"
        "Who Ibid calls, one person per line. The phone number and the call time are optional.\n\n"
        "<!-- - Walt (grandfather) +1 570 555 0101 — calls Sunday 16:00 America/New_York -->\n\n"
        "The town the family calls home, on a line of its own: when a story names no place, Ibid looks up the "
        "weather there.\n\n"
        f"{home_line}\n"
    )


GUESTBOOK_TEMPLATE = (
    "# The Ibid guestbook\n\n"
    "Stories from callers to Ibid's public demo line. Ibid never phones anyone from this folder, so it reads "
    "no names or numbers from this file.\n"
)


def visible_lines(text: str) -> list[str]:
    """Each line of text with HTML comments (also multi-line ones) removed."""
    out: list[str] = []
    in_comment = False
    for line in text.splitlines():
        kept: list[str] = []
        pos = 0
        while pos <= len(line):
            if in_comment:
                end = line.find("-->", pos)
                if end < 0:
                    break
                in_comment, pos = False, end + 3
            else:
                start = line.find("<!--", pos)
                if start < 0:
                    kept.append(line[pos:])
                    break
                kept.append(line[pos:start])
                in_comment, pos = True, start + 4
        out.append("".join(kept))
    return out


def normalise_phone(raw: str) -> str | None:
    s = raw.strip()
    if not s or not PHONE_CHARS.match(s) or "+" in s[1:]:
        return None
    digits = re.sub(r"\D", "", s)
    if s.startswith("+") or s.startswith("00"):
        if s.startswith("00"):
            digits = digits[2:]
        ok = 8 <= len(digits) <= 15 and not digits.startswith("0")
        return f"+{digits}" if ok else None
    if len(digits) == 10 and digits[0] not in "01":
        return f"+1{digits}"
    if len(digits) == 11 and digits[0] == "1" and digits[1] not in "01":
        return f"+{digits}"
    return None


def _day(word: str) -> int | None:
    w = word.lower().rstrip(".")
    if w.endswith("s") and w[:-1] in DAYS:
        w = w[:-1]
    if w in DAYS:
        return DAYS[w]
    hits = [n for d, n in DAYS.items() if len(w) >= 3 and d.startswith(w)]
    return hits[0] if len(hits) == 1 else None


def _zone(name: str) -> str | None:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None
    return name


def _when(text: str) -> tuple[int, int, str] | None:
    m = _WHEN.match(text.strip())
    if not m:
        return None
    day = _day(m.group("day"))
    hour, minute = int(m.group("hour")), int(m.group("minute") or 0)
    ampm = (m.group("ampm") or "").lower().replace(".", "")
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    zone = _zone(m.group("tz"))
    if day is None or hour > 23 or minute > 59 or zone is None:
        return None
    return day, hour, zone


def _narrator(body: str) -> NarratorLine | None:
    call = None
    found = _CALLS.search(body)
    head = body
    if found:
        head, call = body[: found.start()], body[found.end() :]
    head = head.strip().rstrip(SEPARATORS).strip()
    end = 0
    while end < len(head) and head[end] not in NAME_STOP:
        end += 1
    name = head[:end].strip().rstrip(SEPARATORS).strip()
    if not name or not any(c.isalpha() for c in name):
        return None
    if len(name) > MAX_NAME_CHARS or len(name.split()) > MAX_NAME_WORDS:
        return None
    rest = head[end:].strip()
    relation = None
    if rest.startswith("("):
        close = rest.find(")")
        inner = rest[1:close] if close > 0 else ""
        if close > 0 and not any(c.isdigit() for c in inner):
            relation = flat(inner) or None
            if relation and (len(relation) > MAX_RELATION_CHARS or relation.casefold() in RESERVED_RELATIONS):
                return None
            rest = rest[close + 1 :].strip()
    rest = rest.strip(SEPARATORS)
    phone = None
    if rest:
        phone = normalise_phone(rest)
        if phone is None:
            return None
    day = hour = zone = None
    if call is not None:
        when = _when(call.lstrip(" :"))
        if when is None:
            return None
        day, hour, zone = when
    return NarratorLine(flat(name), relation, phone, zone, day, hour)


def home_place(text: str) -> str | None:
    """A town Ibid can look the weather up for, tidied (one space, ", " between the parts), else None.
    Letters, spaces and . , ' - only: a street number, zip code, phone number or markup is refused."""
    parts = [flat(p) for p in flat(text.strip(" *_")).split(",")]
    place = ", ".join(p for p in parts if p)
    if not place or len(place) > MAX_HOME_CHARS or not any(c.isalpha() for c in place):
        return None
    if any(not (c.isalpha() or c in PLACE_PUNCTUATION) for c in place):
        return None
    return place


def parse_family(text: str) -> FamilyFile:
    """Narrator lines (bullets) and the family's Home line. Only the first usable Home line counts; a Home
    line Ibid cannot use, or a second one, is returned as unparsed like any other line."""
    narrators: list[NarratorLine] = []
    unparsed: list[str] = []
    home: str | None = None
    for line in visible_lines(text):
        found = _HOME.match(line)
        if found:
            place = home_place(found.group("place"))
            if place is None or home is not None:
                unparsed.append(line.strip())
            else:
                home = place
            continue
        m = _BULLET.match(line)
        if not m or not m.group("body"):
            continue
        parsed = _narrator(m.group("body"))
        if parsed is None:
            unparsed.append(line.strip())
        else:
            narrators.append(replace(parsed, line=line.strip()))
    return FamilyFile(narrators, unparsed, home)


def normalise_question(text: str) -> str:
    return flat(text).lower().rstrip(" ?.!")


def _target(body: str, names: list[str]) -> tuple[str | None, str] | None:
    if not body.startswith("@"):
        return None, body
    rest = body[1:]
    for name in sorted(names, key=len, reverse=True):
        n = len(name)
        if rest[:n].casefold() == name.casefold() and (len(rest) == n or not rest[n].isalnum()):
            return name, rest[n:].lstrip(SEPARATORS)
    return None


def parse_questions(text: str, names: list[str]) -> tuple[list[QuestionLine], list[str]]:
    """Checkbox lines of questions.md; an @Name that matches no narrator is returned as unparsed."""
    out: list[QuestionLine] = []
    unparsed: list[str] = []
    for index, line in enumerate(visible_lines(text)):
        m = _CHECKBOX.match(line)
        if not m:
            continue
        body = m.group("rest").strip()
        asked = bool(m.group("mark").strip())
        if asked:
            body = _ASKED_SUFFIX.sub("", body)
        if not body:
            continue
        target = _target(body, names)
        if target is None or not target[1].strip():
            unparsed.append(line.strip())
            continue
        out.append(QuestionLine(index, asked, target[0], flat(target[1])))
    return out, unparsed


def mark_asked(text: str, marks: dict[int, str]) -> str:
    """Tick the given (unticked) question lines and note the date each was asked."""
    lines = text.splitlines(keepends=True)
    for index, when in marks.items():
        raw = lines[index]
        body = raw.rstrip("\r\n")
        ending = raw[len(body) :]
        m = _CHECKBOX.match(body)
        if m is None or m.group("mark").strip():
            continue
        lines[index] = f"{m.group('lead')}[x]{m.group('rest').rstrip()} (asked {when}){ending}"
    return "".join(lines)


def prompt_line(prompt: str) -> str:
    """One line that cannot open or close an HTML comment (which would hide the tick boxes)."""
    return flat(prompt.replace("<!--", " ").replace("-->", " "))


def same_prompt(shown: str, prompt: str) -> bool:
    """The family was shown this prompt (ignoring case, spacing, quote style, punctuation and Unicode
    compatibility forms such as ligatures or full-width digits an editor may substitute)."""

    def key(text: str) -> str:
        return re.sub(r"\W+", "", unicodedata.normalize("NFKC", text).casefold())

    return key(shown) == key(prompt_line(prompt))


def note_line(note: str) -> str:
    """A note as one inert line: no HTML comment, no markup (a line from a family file could carry tick boxes,
    review markers or HTML), so it can never be read back as an answer."""
    return _MARKDOWN.sub(r"\\\1", prompt_line(note))


def render_review(items: list[tuple[int, str]], notes: list[str] | tuple[str, ...] = ()) -> str:
    """review.md: the open questions, then (when there are any) Ibid's notes for the family, each once.
    Answers are read only above the notes heading."""
    blocks = [f"<!-- ibid:review={rid} -->\n{prompt_line(prompt)}\n- [ ] yes\n- [ ] no\n" for rid, prompt in items]
    lines = [line for line in dict.fromkeys(note_line(n) for n in notes) if line]
    if lines:
        blocks.append(f"{NOTES_HEADING}\n\n" + "".join(f"- {line}\n" for line in lines))
    return "\n".join([REVIEW_HEADER, *blocks])


def _answer_lines(text: str) -> list[tuple[str, str]]:
    """(raw, visible) lines of review.md above Ibid's notes heading."""
    out: list[tuple[str, str]] = []
    for raw, line in zip(text.splitlines(), visible_lines(text)):
        if _NOTES.match(line):
            break
        out.append((raw, line))
    return out


def review_prompts(text: str) -> dict[int, str]:
    """The question line shown under each review marker (the first other line before its tick boxes)."""
    out: dict[int, str] = {}
    current: int | None = None
    for raw, line in _answer_lines(text):
        marker = _MARKER.match(raw)
        if marker:
            current = int(marker.group(1))
            continue
        if current is not None and current not in out and line.strip():
            if _TICK.match(line):
                current = None
            else:
                out[current] = flat(line)
    return out


def parse_review(text: str) -> dict[int, Answer | None]:
    """Answer per review block: exactly one of yes/no ticked, else None. Nothing below the notes heading counts."""
    ticks: dict[int, set[str]] = {}
    current: int | None = None
    for raw, line in _answer_lines(text):
        marker = _MARKER.match(raw)
        if marker:
            current = int(marker.group(1))
            ticks.setdefault(current, set())
            continue
        m = _TICK.match(line)
        if current is not None and m and m.group("mark").strip():
            ticks[current].add(m.group("label").lower())
    out: dict[int, Answer | None] = {}
    for rid, labels in ticks.items():
        out[rid] = ("yes" if "yes" in labels else "no") if len(labels) == 1 else None
    return out
