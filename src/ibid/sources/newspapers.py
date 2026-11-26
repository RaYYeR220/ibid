import json
import re
from typing import Any

import httpx

from ibid.models import Claim
from ibid.sources import Found, SourceDeps, SourceError, run_actor
from ibid.sources.dates import resolve_when

LOC_URL = "https://www.loc.gov/collections/chronicling-america/"
LAST_YEAR = 1963
MAX_WORDS = 6
EXCERPT_CHARS = 1200
BLOCKED_STATUSES = {403, 503}
MIN_PAGE_CHARS = 200
CHALLENGE_MARKERS = ("just a moment", "cf-chl", "enable javascript and cookies")

STOPWORDS = frozenset(
    """a about after all also an and any are as at back be been before but by came can could did do
    down for from get got had has have he her him his how i if in into is it its just like me more
    my no not of off on one only or our out over said she so some than that the their them then
    there they this to up us was we were what when where which who will with would you your""".split()
)


def keywords(text: str) -> str:
    words = [w.strip(".,;:!?\"'()[]") for w in text.split()]
    kept = [w for w in words if w and w.lower() not in STOPWORDS]
    return " ".join(kept[:MAX_WORDS])


def _year(when_text: str | None) -> int | None:
    window = resolve_when(when_text)
    if window:
        return window[0].year
    m = re.search(r"\b(1[5-9]\d\d|20\d\d)\b", when_text or "")
    return int(m[1]) if m else None


def _first(v: Any) -> Any:
    if isinstance(v, list):
        return v[0] if v else None
    return v


def _looks_blocked(resp: httpx.Response) -> bool:
    if resp.status_code in BLOCKED_STATUSES:
        return True
    return "html" in resp.headers.get("content-type", "").lower() or resp.text.lstrip().startswith("<")


async def lookup(claim: Claim, deps: SourceDeps) -> list[Found]:
    year = _year(claim.when_text)
    if year is None or year > LAST_YEAR:
        return []
    q = keywords(claim.text)
    if not q:
        return []
    params = {"q": q, "dates": f"{year}/{year}", "c": 5}
    search_url = str(httpx.URL(LOC_URL, params=params))
    resp = await deps.http.get(LOC_URL, params={**params, "fo": "json"})
    if _looks_blocked(resp):
        return await _via_browser(q, search_url, deps, resp.status_code)
    if resp.status_code >= 400:
        raise SourceError("loc", resp.status_code, resp.text[:200])
    try:
        results = resp.json().get("results") or []
    except (json.JSONDecodeError, AttributeError):
        return await _via_browser(q, search_url, deps, resp.status_code)
    out: list[Found] = []
    for item in results:
        url = item.get("url") or item.get("id")
        if not url:
            continue
        title = str(item.get("title") or "").strip()
        excerpt = str(_first(item.get("description")) or item.get("snippet") or "").strip()
        if not title and not excerpt:
            continue
        out.append(
            Found(
                source="loc",
                url=str(url),
                title=title,
                published=item.get("date"),
                excerpt=excerpt,
                image_url=_first(item.get("image_url")),
                raw=item,
            )
        )
    return out


async def _via_browser(q: str, search_url: str, deps: SourceDeps, status: int) -> list[Found]:
    if deps.apify is None:
        raise SourceError("loc", status, "blocked and no fallback")
    items = await run_actor("loc", deps, "apify/rag-web-browser", {"query": search_url, "maxResults": 1})
    if not items:
        return []
    markdown = str(items[0].get("markdown") or "").strip()
    if len(markdown) < MIN_PAGE_CHARS or any(m in markdown.lower() for m in CHALLENGE_MARKERS):
        return []
    return [
        Found(
            source="loc_search",
            url=search_url,
            title=f"Chronicling America search: {q}",
            published=None,
            excerpt=markdown[:EXCERPT_CHARS],
            image_url=None,
            raw={"kind": "search_page"},
        )
    ]
