from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from ibid.models import Claim
from ibid.providers.apify import Apify, ApifyRunFailed


@dataclass(frozen=True)
class Found:
    source: str
    url: str
    title: str
    published: str | None
    excerpt: str
    image_url: str | None
    raw: dict[str, Any]


@dataclass
class SourceDeps:
    """home_place: the family's Home from family.md, given only to the weather route; it looks there when a
    claim names no place."""

    http: httpx.AsyncClient
    apify: Apify | None = None
    country_code: str | None = "US"
    home_place: str | None = None


class SourceError(Exception):
    def __init__(self, source: str, status: int | None, message: str) -> None:
        super().__init__(f"{source} ({status}): {message}")
        self.source = source
        self.status = status
        self.message = message


async def run_actor(
    source: str, deps: SourceDeps, actor: str, payload: dict[str, Any]
) -> list[dict[str, Any]]:
    if deps.apify is None:
        raise SourceError(source, None, "no apify client configured")
    try:
        return await deps.apify.run(actor, payload)
    except ApifyRunFailed as e:
        raise SourceError(source, None, str(e)) from e


Lookup = Callable[[Claim, SourceDeps], Awaitable[list[Found]]]

from ibid.sources import newspapers, places, prices, weather, web  # noqa: E402

LOOKUPS: dict[str, Lookup] = {
    "weather": weather.lookup,
    "newspaper": newspapers.lookup,
    "web": web.lookup,
    "place": places.lookup,
    "price": prices.lookup,
}
