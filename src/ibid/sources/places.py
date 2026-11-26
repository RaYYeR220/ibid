from typing import Any

from ibid.models import Claim
from ibid.sources import Found, SourceDeps, run_actor


def _status(item: dict[str, Any]) -> str:
    if item.get("permanentlyClosed"):
        return "permanently closed"
    if item.get("temporarilyClosed"):
        return "temporarily closed"
    return "open"


async def lookup(claim: Claim, deps: SourceDeps) -> list[Found]:
    if not claim.where_text or not claim.where_text.strip():
        return []
    items = await run_actor(
        "places",
        deps,
        "compass/crawler-google-places",
        {"searchStringsArray": [claim.where_text], "maxCrawledPlacesPerSearch": 1, "language": "en"},
    )
    out: list[Found] = []
    for item in items:
        url = item.get("url")
        title = item.get("title")
        if not url or not title:
            continue
        out.append(
            Found(
                source="places",
                url=str(url),
                title=str(title),
                published=None,
                excerpt=f"{title} — {item.get('address') or 'address unknown'} — {_status(item)}",
                image_url=None,
                raw=item,
            )
        )
    return out
