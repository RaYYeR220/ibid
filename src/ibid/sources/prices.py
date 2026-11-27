import csv
import re
from functools import lru_cache
from importlib import resources

from ibid.models import Claim
from ibid.sources import Found, SourceDeps

BASE_YEAR = 2025
FIRST_YEAR = 1913
SERIES_URL = "https://fred.stlouisfed.org/series/CPIAUCNS"

_SCALE = r"(?:\s*(?:million|billion|trillion|thousand|grand|k)\b)"
_DOLLARS = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)(" + _SCALE + r")?", re.I)
_CENTS = re.compile(r"(\d+(?:\.\d+)?)(" + _SCALE + r")?\s*(?:cents?\b|¢)", re.I)
_COINS = re.compile(r"\ba (quarter|dime|nickel|penny|dollar)\b", re.I)
_COIN_VALUE = {"quarter": 0.25, "dime": 0.10, "nickel": 0.05, "penny": 0.01, "dollar": 1.0}
_CONTEXT_AFTER = frozenset(
    "for each apiece cost costs was were paid bought buy buys got gallon ticket".split()
)
_FRACTION_FOLLOWERS = frozenset("of hour mile inch century pound".split())
_CONTEXT_BEFORE = frozenset("cost costs paid was were".split())
_WORD = re.compile(r"[a-z']+")
_YEAR = re.compile(r"(?<![\d$.,])(19\d\d|20[0-2]\d)(?!\d)")


@lru_cache(maxsize=1)
def load_cpi() -> dict[int, float]:
    text = resources.files("ibid.sources").joinpath("data/cpi_u_annual.csv").read_text(encoding="utf-8")
    rows = [line for line in text.splitlines() if not line.startswith("#")]
    return {int(r["year"]): float(r["cpi"]) for r in csv.DictReader(rows)}


def _coin_is_price(text: str, start: int, end: int) -> bool:
    after = _WORD.findall(text[end:].lower())[:3]
    if after[:2] == ["a", "dozen"] or after[:1] and after[0] in _FRACTION_FOLLOWERS:
        return False
    before = _WORD.findall(text[:start].lower())[-2:]
    return bool(set(after) & _CONTEXT_AFTER or set(before) & _CONTEXT_BEFORE)


def parse_amount(text: str) -> float | None:
    found: set[float] = set()
    for m in _DOLLARS.finditer(text):
        if m[2]:
            return None
        found.add(round(float(m[1].replace(",", "")), 4))
    for m in _CENTS.finditer(text):
        if m[2]:
            return None
        found.add(round(float(m[1]) / 100, 4))
    for m in _COINS.finditer(text):
        if _coin_is_price(text, m.start(), m.end()):
            found.add(_COIN_VALUE[m[1].lower()])
    if len(found) != 1:
        return None
    return found.pop()


def parse_year(*texts: str | None) -> int | None:
    for text in texts:
        for m in _YEAR.finditer(text or ""):
            if FIRST_YEAR <= int(m[1]) <= BASE_YEAR:
                return int(m[1])
    return None


async def lookup(claim: Claim, deps: SourceDeps) -> list[Found]:
    amount = parse_amount(claim.text)
    year = parse_year(claim.when_text, claim.text)
    table = load_cpi()
    if amount is None or year is None or year not in table:
        return []
    today = amount * table[BASE_YEAR] / table[year]
    return [
        Found(
            source="bls_cpi",
            url=SERIES_URL,
            title="CPI-U annual average (BLS)",
            published=str(year),
            excerpt=f"${amount:,.2f} in {year} ≈ ${today:,.2f} in {BASE_YEAR} dollars (CPI-U annual averages)",
            image_url=None,
            raw={
                "amount": amount,
                "year": year,
                "cpi_year": table[year],
                "cpi_base": table[BASE_YEAR],
                "today": today,
            },
        )
    ]
