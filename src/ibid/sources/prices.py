import csv
import re
from functools import lru_cache
from importlib import resources

from ibid.models import Claim
from ibid.sources import Found, SourceDeps

BASE_YEAR = 2025
FIRST_YEAR = 1913
SERIES_URL = "https://fred.stlouisfed.org/series/CPIAUCNS"

_DOLLARS = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)")
_CENTS = re.compile(r"(\d+(?:\.\d+)?)\s*(?:cents?\b|¢)", re.I)
_COINS = re.compile(r"\ba (quarter|dime|nickel|penny|dollar)\b", re.I)
_COIN_VALUE = {"quarter": 0.25, "dime": 0.10, "nickel": 0.05, "penny": 0.01, "dollar": 1.0}
_YEAR = re.compile(r"(?<![\d$.,])(19\d\d|20[0-2]\d)(?!\d)")


@lru_cache(maxsize=1)
def load_cpi() -> dict[int, float]:
    text = resources.files("ibid.sources").joinpath("data/cpi_u_annual.csv").read_text(encoding="utf-8")
    return {int(r["year"]): float(r["cpi"]) for r in csv.DictReader(text.splitlines())}


def parse_amount(text: str) -> float | None:
    if m := _DOLLARS.search(text):
        return float(m[1].replace(",", ""))
    if m := _CENTS.search(text):
        return float(m[1]) / 100
    if m := _COINS.search(text):
        return _COIN_VALUE[m[1].lower()]
    return None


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
