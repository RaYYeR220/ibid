from ibid.models import Claim
from ibid.sources import Found, SourceDeps, run_actor

EXCERPT_CHARS = 1200


async def lookup(claim: Claim, deps: SourceDeps) -> list[Found]:
    items = await run_actor("web", deps, "apify/rag-web-browser", {"query": claim.text, "maxResults": 3})
    out: list[Found] = []
    for item in items:
        meta = item.get("metadata") or {}
        url = meta.get("url")
        markdown = str(item.get("markdown") or "").strip()
        if not url or not markdown:
            continue
        out.append(
            Found(
                source="web",
                url=str(url),
                title=str(meta.get("title") or url),
                published=None,
                excerpt=markdown[:EXCERPT_CHARS],
                image_url=None,
                raw=item,
            )
        )
    return out
