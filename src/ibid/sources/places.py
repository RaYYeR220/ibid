from typing import Any

from ibid.models import Claim
from ibid.sources import Found, SourceDeps, run_actor


def _status(item: dict[str, Any]) -> str:
    """Closed when a flag says so; open only when both flags say it is not; otherwise unknown."""
    if item.get("permanentlyClosed") is True:
        return "permanently closed"
    if item.get("temporarilyClosed") is True:
        return "temporarily closed"
    if item.get("permanentlyClosed") is False and item.get("temporarilyClosed") is False:
        return "open"
    return "status unknown"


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
