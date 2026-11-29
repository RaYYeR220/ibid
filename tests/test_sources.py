from dataclasses import replace
from typing import Any

import httpx
import pytest
import respx

from ibid.models import Claim
from ibid.providers.apify import ApifyRunFailed
from ibid.sources import LOOKUPS, Found, SourceDeps, SourceError, newspapers, places, prices, weather, web

GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
LOC = "https://www.loc.gov/collections/chronicling-america/"

STROUDSBURG_GEO = {
    "results": [
        {
            "id": 5211303,
            "name": "Stroudsburg",
            "latitude": 40.98686,
            "longitude": -75.19463,
            "country_code": "US",
            "admin1": "Pennsylvania",
        }
    ]
}
STROUDSBURG_1955 = {
    "latitude": 40.99,
    "longitude": -75.2,
    "generationtime_ms": 0.4,
    "utc_offset_seconds": -14400,
    "timezone": "America/New_York",
    "daily_units": {
        "time": "iso8601",
        "precipitation_sum": "mm",
        "snowfall_sum": "cm",
        "temperature_2m_max": "°C",
        "temperature_2m_min": "°C",
    },
    "daily": {
        "time": ["1955-08-17", "1955-08-18", "1955-08-19"],
        "precipitation_sum": [0.1, 80.1, 12.4],
        "snowfall_sum": [0.0, 0.0, 0.0],
        "temperature_2m_max": [27.5, 22.1, 20.3],
        "temperature_2m_min": [17.2, 17.9, 16.0],
    },
}


def claim(text: str = "claim", **kw: Any) -> Claim:
    return Claim(id=1, story_id=1, text=text, **kw)


class FakeApify:
    def __init__(self, items: list[dict[str, Any]] | None = None, exc: Exception | None = None) -> None:
        self.items = items or []
        self.exc = exc
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def run(self, actor: str, input: dict[str, Any], **kw: Any) -> list[dict[str, Any]]:
        self.calls.append((actor, input))
        if self.exc:
            raise self.exc
        return self.items


@pytest.fixture
async def http():
    async with httpx.AsyncClient() as c:
        yield c


def deps(http: httpx.AsyncClient, apify: FakeApify | None = None, cc: str | None = "US") -> SourceDeps:
    return SourceDeps(http=http, apify=apify, country_code=cc)  # type: ignore[arg-type]


def test_lookups_registry() -> None:
    assert set(LOOKUPS) == {"weather", "newspaper", "web", "place", "price"}
    assert LOOKUPS["weather"] is weather.lookup


# weather


@respx.mock
async def test_weather_excerpt_numbers(http: httpx.AsyncClient) -> None:
    geo = respx.get(GEOCODE).mock(return_value=httpx.Response(200, json=STROUDSBURG_GEO))
    arch = respx.get(ARCHIVE).mock(return_value=httpx.Response(200, json=STROUDSBURG_1955))
    out = await weather.lookup(claim(when_text="1955-08-18", where_text="Stroudsburg, PA"), deps(http))
    assert len(out) == 1
    f = out[0]
    assert isinstance(f, Found)
    assert f.source == "era5"
    assert f.title == "ERA5 reanalysis (Open-Meteo archive)"
    assert f.published == "1955-08-17"
    assert "1955-08-18: precipitation 80.1 mm, snowfall 0.0 cm, max 22.1 °C, min 17.9 °C" in f.excerpt
    assert "Stroudsburg" in f.excerpt and "40.9869" in f.excerpt
    assert f.excerpt.startswith("1955-08-17: precipitation") and f.excerpt.splitlines()[-1].startswith("ERA5 reanalysis for")
    assert f.raw == STROUDSBURG_1955
    assert f.url == str(arch.calls[0].request.url)
    assert f.url.startswith(ARCHIVE) and "start_date=1955-08-17" in f.url
    q = geo.calls[0].request.url.params
    assert q["name"] == "Stroudsburg" and q["countryCode"] == "US" and q["count"] == "1"
    aq = arch.calls[0].request.url.params
    assert aq["daily"] == "precipitation_sum,snowfall_sum,temperature_2m_max,temperature_2m_min"
    assert aq["timezone"] == "auto" and aq["end_date"] == "1955-08-19"


@respx.mock
async def test_weather_no_geocode_match_returns_empty(http: httpx.AsyncClient) -> None:
    respx.get(GEOCODE).mock(return_value=httpx.Response(200, json={"generationtime_ms": 0.2}))
    arch = respx.get(ARCHIVE).mock(return_value=httpx.Response(200, json=STROUDSBURG_1955))
    assert await weather.lookup(claim(when_text="1955-08-18", where_text="Nowhereville"), deps(http)) == []
    assert not arch.called


@respx.mock
async def test_weather_vague_date_or_no_place_returns_empty(http: httpx.AsyncClient) -> None:
    g = respx.get(GEOCODE).mock(return_value=httpx.Response(200, json=STROUDSBURG_GEO))
    assert await weather.lookup(claim(when_text="1955", where_text="Stroudsburg"), deps(http)) == []
    assert await weather.lookup(claim(when_text="1955-08-18", where_text=None), deps(http)) == []
    assert not g.called


def at_home(http: httpx.AsyncClient, home: str | None = "Stroudsburg, Pennsylvania") -> SourceDeps:
    return replace(deps(http), home_place=home)


@pytest.mark.parametrize("where", [None, "", "   "])
@respx.mock
async def test_weather_without_a_place_uses_the_family_home_and_says_so(
    http: httpx.AsyncClient, where: str | None
) -> None:
    geo = respx.get(GEOCODE).mock(return_value=httpx.Response(200, json=STROUDSBURG_GEO))
    respx.get(ARCHIVE).mock(return_value=httpx.Response(200, json=STROUDSBURG_1955))
    [f] = await weather.lookup(claim(when_text="1955-08-18", where_text=where), at_home(http))
    q = geo.calls[0].request.url.params
    assert q["name"] == "Stroudsburg"
    lines = f.excerpt.splitlines()
    assert lines[0] == "Stroudsburg, Pennsylvania (the family's home in family.md):"
    assert lines[1].startswith("1955-08-17: precipitation") and lines[-1].startswith("ERA5 reanalysis for Stroudsburg")
    assert "1955-08-18: precipitation 80.1 mm" in f.excerpt
    assert (f.source, f.title, f.published) == ("era5", "ERA5 reanalysis (Open-Meteo archive)", "1955-08-17")


@respx.mock
async def test_weather_place_the_narrator_named_wins_over_home(http: httpx.AsyncClient) -> None:
    scranton = {"results": [{"name": "Scranton", "latitude": 41.41, "longitude": -75.66, "admin1": "Pennsylvania"}]}
    geo = respx.get(GEOCODE).mock(return_value=httpx.Response(200, json=scranton))
    respx.get(ARCHIVE).mock(return_value=httpx.Response(200, json=STROUDSBURG_1955))
    [f] = await weather.lookup(claim(when_text="1955-08-18", where_text="Scranton, PA"), at_home(http))
    assert geo.calls[0].request.url.params["name"] == "Scranton"
    assert "family.md" not in f.excerpt and "Stroudsburg" not in f.excerpt
    assert f.excerpt.startswith("1955-08-17: precipitation")


@respx.mock
async def test_weather_home_that_does_not_geocode_finds_nothing(http: httpx.AsyncClient) -> None:
    respx.get(GEOCODE).mock(return_value=httpx.Response(200, json=STROUDSBURG_GEO))
    arch = respx.get(ARCHIVE).mock(return_value=httpx.Response(200, json=STROUDSBURG_1955))
    assert await weather.lookup(claim(when_text="1955-08-18"), at_home(http, "Stroudsburg, Ohio")) == []
    assert await weather.lookup(claim(when_text="1955-08-18"), at_home(http, None)) == []
    assert await weather.lookup(claim(when_text="1955", where_text=None), at_home(http)) == []
    assert not arch.called


@respx.mock
async def test_weather_month_summary(http: httpx.AsyncClient) -> None:
    days = [f"1971-11-{d:02d}" for d in range(1, 31)]
    precip = [1.0] * 30
    precip[9] = 25.0
    snow = [0.0] * 30
    snow[24] = 30.5
    body = {
        "latitude": 41.0,
        "longitude": -75.2,
        "daily": {
            "time": days,
            "precipitation_sum": precip,
            "snowfall_sum": snow,
            "temperature_2m_max": [5.0] * 30,
            "temperature_2m_min": [-1.0] * 30,
        },
    }
    respx.get(GEOCODE).mock(return_value=httpx.Response(200, json=STROUDSBURG_GEO))
    respx.get(ARCHIVE).mock(return_value=httpx.Response(200, json=body))
    out = await weather.lookup(claim(when_text="1971-11", where_text="Stroudsburg, PA"), deps(http))
    ex = out[0].excerpt
    assert "total precipitation 54.0 mm" in ex
    assert "total snowfall 30.5 cm" in ex
    assert "wettest day 1971-11-10 (25.0 mm)" in ex
    assert "snowiest day 1971-11-25 (30.5 cm)" in ex
    assert "1971-11-02:" not in ex


@respx.mock
async def test_weather_no_country_code_and_http_error(http: httpx.AsyncClient) -> None:
    geo = respx.get(GEOCODE).mock(return_value=httpx.Response(200, json=STROUDSBURG_GEO))
    respx.get(ARCHIVE).mock(return_value=httpx.Response(429, text="slow down"))
    with pytest.raises(SourceError) as ei:
        await weather.lookup(claim(when_text="1955-08-18", where_text="Stroudsburg"), deps(http, cc=None))
    assert ei.value.source == "era5" and ei.value.status == 429
    assert "countryCode" not in geo.calls[0].request.url.params


# newspapers

LOC_JSON = {
    "results": [
        {
            "url": "https://www.loc.gov/item/sn1/1955-08-19/ed-1/",
            "title": "The Daily Record",
            "date": "1955-08-19",
            "description": ["Flood waters rose along the Brodhead creek."],
            "image_url": ["https://tile.loc.gov/a.jpg", "https://tile.loc.gov/b.jpg"],
        },
        {"id": "https://www.loc.gov/item/sn2/", "title": "Another", "date": "1955-08-20", "snippet": "snip"},
    ]
}


@respx.mock
async def test_newspapers_after_1963_empty(http: httpx.AsyncClient) -> None:
    r = respx.get(LOC).mock(return_value=httpx.Response(200, json=LOC_JSON))
    assert await newspapers.lookup(claim("snow in town", when_text="1971-11-25"), deps(http)) == []
    assert await newspapers.lookup(claim("snow in town", when_text="1971"), deps(http)) == []
    assert not r.called


@respx.mock
async def test_newspapers_maps_results(http: httpx.AsyncClient) -> None:
    r = respx.get(LOC).mock(return_value=httpx.Response(200, json=LOC_JSON))
    out = await newspapers.lookup(
        claim("The flood hit Stroudsburg in the summer", when_text="1955-08-18"), deps(http)
    )
    assert [f.source for f in out] == ["loc", "loc"]
    assert out[0].url == "https://www.loc.gov/item/sn1/1955-08-19/ed-1/"
    assert out[0].published == "1955-08-19"
    assert out[0].excerpt == "Flood waters rose along the Brodhead creek."
    assert out[0].image_url == "https://tile.loc.gov/a.jpg"
    assert out[1].url == "https://www.loc.gov/item/sn2/" and out[1].excerpt == "snip"
    assert out[1].image_url is None
    p = r.calls[0].request.url.params
    assert p["dates"] == "1955/1955" and p["fo"] == "json" and p["c"] == "5"
    assert p["q"] == "flood hit Stroudsburg summer"


@respx.mock
async def test_newspapers_cloudflare_falls_back_to_apify(http: httpx.AsyncClient) -> None:
    respx.get(LOC).mock(return_value=httpx.Response(403, html="<html>Just a moment</html>"))
    ap = FakeApify([{"markdown": "x" * 2000, "metadata": {"url": "u"}}])
    out = await newspapers.lookup(claim("The flood hit Stroudsburg", when_text="1955-08-18"), deps(http, ap))
    assert len(out) == 1
    f = out[0]
    assert f.source == "loc_search" and f.image_url is None and f.published is None
    assert f.title == "Chronicling America search: flood hit Stroudsburg"
    assert len(f.excerpt) == 1200
    actor, inp = ap.calls[0]
    assert actor == "apify/rag-web-browser" and inp["maxResults"] == 1
    assert inp["query"].startswith(LOC) and "fo=json" not in inp["query"]
    assert "dates=1955%2F1955" in inp["query"] or "dates=1955/1955" in inp["query"]
    assert f.url == inp["query"]


@respx.mock
async def test_newspapers_html_200_falls_back(http: httpx.AsyncClient) -> None:
    respx.get(LOC).mock(
        return_value=httpx.Response(200, html="<html>challenge</html>", headers={"content-type": "text/html"})
    )
    ap = FakeApify([{"markdown": "page " * 60}])
    out = await newspapers.lookup(claim("flood", when_text="1955-08-18"), deps(http, ap))
    assert out[0].excerpt == ("page " * 60).strip()


@respx.mock
async def test_newspapers_no_apify_raises_when_blocked(http: httpx.AsyncClient) -> None:
    respx.get(LOC).mock(return_value=httpx.Response(403, html="<html>blocked</html>"))
    with pytest.raises(SourceError) as ei:
        await newspapers.lookup(claim("flood", when_text="1955-08-18"), deps(http))
    assert ei.value.source == "loc" and ei.value.status == 403
    assert "blocked and no fallback" in str(ei.value)


@respx.mock
async def test_newspapers_other_http_error_raises(http: httpx.AsyncClient) -> None:
    respx.get(LOC).mock(return_value=httpx.Response(500, text="boom"))
    with pytest.raises(SourceError) as ei:
        await newspapers.lookup(claim("flood", when_text="1955-08-18"), deps(http, FakeApify()))
    assert ei.value.status == 500


# web


async def test_web_maps_apify_items(http: httpx.AsyncClient) -> None:
    ap = FakeApify(
        [
            {"metadata": {"url": "https://a.example/1", "title": "A"}, "markdown": "a" * 1500},
            {"metadata": {"url": "https://b.example/2", "title": "B"}, "markdown": "bee"},
            {"metadata": {"title": "no url"}, "markdown": "skip me"},
        ]
    )
    out = await web.lookup(claim("Elvis played the Stroudsburg fair"), deps(http, ap))
    assert ap.calls == [("apify/rag-web-browser", {"query": "Elvis played the Stroudsburg fair", "maxResults": 3})]
    assert [(f.source, f.url, f.title, f.published, f.image_url) for f in out] == [
        ("web", "https://a.example/1", "A", None, None),
        ("web", "https://b.example/2", "B", None, None),
    ]
    assert len(out[0].excerpt) == 1200 and out[1].excerpt == "bee"


async def test_web_failures_raise(http: httpx.AsyncClient) -> None:
    with pytest.raises(SourceError):
        await web.lookup(claim("x"), deps(http))
    with pytest.raises(SourceError):
        await web.lookup(claim("x"), deps(http, FakeApify(exc=ApifyRunFailed("FAILED", "r1"))))


# places


async def test_places_maps_item(http: httpx.AsyncClient) -> None:
    ap = FakeApify(
        [{"url": "https://maps.google.com/?cid=1", "title": "Dairy Queen", "address": "1 Main St, Stroudsburg, PA"}]
    )
    out = await places.lookup(claim(where_text="Dairy Queen Stroudsburg"), deps(http, ap))
    assert ap.calls == [
        (
            "compass/crawler-google-places",
            {"searchStringsArray": ["Dairy Queen Stroudsburg"], "maxCrawledPlacesPerSearch": 1, "language": "en"},
        )
    ]
    f = out[0]
    assert f.source == "places" and f.url == "https://maps.google.com/?cid=1" and f.title == "Dairy Queen"
    assert f.excerpt == "Dairy Queen — 1 Main St, Stroudsburg, PA — status unknown"


async def test_places_status_closed(http: httpx.AsyncClient) -> None:
    base = {"url": "u", "title": "T", "address": "A"}
    out = await places.lookup(claim(where_text="T"), deps(http, FakeApify([{**base, "permanentlyClosed": True}])))
    assert out[0].excerpt == "T — A — permanently closed"
    out = await places.lookup(claim(where_text="T"), deps(http, FakeApify([{**base, "temporarilyClosed": True}])))
    assert out[0].excerpt == "T — A — temporarily closed"


async def test_places_open_only_with_both_closed_flags_false(http: httpx.AsyncClient) -> None:
    base = {"url": "u", "title": "T", "address": "A"}
    cases = [
        ({"permanentlyClosed": False, "temporarilyClosed": False}, "open"),
        ({"permanentlyClosed": False}, "status unknown"),
        ({"temporarilyClosed": False}, "status unknown"),
        ({"permanentlyClosed": None, "temporarilyClosed": False}, "status unknown"),
        ({}, "status unknown"),
    ]
    for flags, status in cases:
        out = await places.lookup(claim(where_text="T"), deps(http, FakeApify([{**base, **flags}])))
        assert out[0].excerpt == f"T — A — {status}", flags


def test_cpi_table_names_its_source() -> None:
    from importlib import resources

    first = resources.files("ibid.sources").joinpath("data/cpi_u_annual.csv").read_text(encoding="utf-8").splitlines()[0]
    assert first.startswith("#") and "CPIAUCNS" in first and "FRED" in first and "2025" in first
    table = prices.load_cpi()
    assert table[1913] == 9.88 and 2025 in table


async def test_places_no_where_or_no_apify(http: httpx.AsyncClient) -> None:
    assert await places.lookup(claim(where_text=None), deps(http, FakeApify())) == []
    assert await places.lookup(claim(where_text="T"), deps(http, FakeApify([]))) == []
    with pytest.raises(SourceError):
        await places.lookup(claim(where_text="T"), deps(http))


# prices


async def test_prices_inflation(http: httpx.AsyncClient) -> None:
    out = await prices.lookup(claim("A Coke cost 25¢", when_text="1960"), deps(http))
    f = out[0]
    assert f.source == "bls_cpi" and f.url == "https://fred.stlouisfed.org/series/CPIAUCNS"
    assert f.title == "CPI-U annual average (BLS)" and f.published == "1960"
    assert f.excerpt.startswith("$0.25 in 1960 ≈ $2.")
    assert f.excerpt.endswith("in 2025 dollars (CPI-U annual averages)")
    value = float(f.excerpt.split("≈ $")[1].split(" ")[0])
    assert 2.50 < value < 3.00


@pytest.mark.parametrize(
    ("text", "when", "amount"),
    [
        ("gas was $4 a gallon", "1980", 4.0),
        ("it cost $4.50", "1980", 4.5),
        ("a loaf was 25 cents in 1965", None, 0.25),
        ("candy was 5¢ in 1965", None, 0.05),
        ("a quarter bought a movie in 1955", None, 0.25),
        ("a soda was a dime in 1955", None, 0.10),
        ("candy cost a nickel in 1955", None, 0.05),
        ("a penny for a gumball in 1955", None, 0.01),
        ("a ticket was a dollar in 1955", None, 1.0),
    ],
)
async def test_prices_parses_amounts(http: httpx.AsyncClient, text: str, when: str | None, amount: float) -> None:
    out = await prices.lookup(claim(text, when_text=when), deps(http))
    assert out[0].raw["amount"] == amount


async def test_prices_missing_pieces_empty(http: httpx.AsyncClient) -> None:
    assert await prices.lookup(claim("it was cheap", when_text="1960"), deps(http)) == []
    assert await prices.lookup(claim("it cost $4"), deps(http)) == []
    assert await prices.lookup(claim("it cost $4", when_text="1850"), deps(http)) == []


def test_cpi_table_complete() -> None:
    t = prices.load_cpi()
    assert sorted(t) == list(range(1913, 2026))
    assert abs(t[1960] - 29.58) < 0.01


# fix round 1

SPRINGFIELD_MO = {
    "results": [
        {"name": "Springfield", "latitude": 37.2, "longitude": -93.3, "admin1": "Missouri", "country": "United States"}
    ]
}
PARIS_TX = {
    "results": [{"name": "Paris", "latitude": 33.6, "longitude": -95.5, "admin1": "Texas", "country": "United States"}]
}


@respx.mock
async def test_weather_state_mismatch_returns_empty(http: httpx.AsyncClient) -> None:
    respx.get(GEOCODE).mock(return_value=httpx.Response(200, json=SPRINGFIELD_MO))
    arch = respx.get(ARCHIVE).mock(return_value=httpx.Response(200, json=STROUDSBURG_1955))
    assert await weather.lookup(claim(when_text="1955-08-18", where_text="Springfield, IL"), deps(http)) == []
    assert not arch.called


@respx.mock
async def test_weather_state_match_ok(http: httpx.AsyncClient) -> None:
    respx.get(GEOCODE).mock(return_value=httpx.Response(200, json=SPRINGFIELD_MO))
    respx.get(ARCHIVE).mock(return_value=httpx.Response(200, json=STROUDSBURG_1955))
    out = await weather.lookup(claim(when_text="1955-08-18", where_text="Springfield, Missouri"), deps(http))
    assert len(out) == 1
    out = await weather.lookup(claim(when_text="1955-08-18", where_text="Springfield, MO"), deps(http))
    assert len(out) == 1


@respx.mock
async def test_weather_name_mismatch_without_state_returns_empty(http: httpx.AsyncClient) -> None:
    respx.get(GEOCODE).mock(return_value=httpx.Response(200, json=PARIS_TX))
    respx.get(ARCHIVE).mock(return_value=httpx.Response(200, json=STROUDSBURG_1955))
    assert await weather.lookup(claim(when_text="1955-08-18", where_text="Paris Plage"), deps(http, cc=None)) == []


@respx.mock
@pytest.mark.parametrize("daily", [None, {}, {"time": []}, "all-null"])
async def test_weather_all_null_daily_returns_empty(http: httpx.AsyncClient, daily: Any) -> None:
    if daily == "all-null":
        daily = {
            "time": ["1955-08-17", "1955-08-18"],
            "precipitation_sum": [None, None],
            "snowfall_sum": [None, None],
            "temperature_2m_max": [None, None],
            "temperature_2m_min": [None, None],
        }
    body = {"latitude": 41.0, "longitude": -75.2, "daily": daily}
    respx.get(GEOCODE).mock(return_value=httpx.Response(200, json=STROUDSBURG_GEO))
    respx.get(ARCHIVE).mock(return_value=httpx.Response(200, json=body))
    assert await weather.lookup(claim(when_text="1955-08-18", where_text="Stroudsburg, PA"), deps(http)) == []


@respx.mock
@pytest.mark.parametrize(
    "markdown",
    [
        "",
        "short",
        "Just a moment... " + "x" * 400,
        "y" * 400 + " cf-chl-bypass",
        "Enable JavaScript and cookies to continue " + "z" * 400,
    ],
)
async def test_newspapers_fallback_challenge_page_returns_empty(http: httpx.AsyncClient, markdown: str) -> None:
    respx.get(LOC).mock(return_value=httpx.Response(403, html="<html>Just a moment</html>"))
    out = await newspapers.lookup(claim("flood", when_text="1955-08-18"), deps(http, FakeApify([{"markdown": markdown}])))
    assert out == []


@respx.mock
async def test_newspapers_skips_empty_hits(http: httpx.AsyncClient) -> None:
    body = {
        "results": [
            {"url": "https://www.loc.gov/item/e/", "title": "", "date": "1955-08-19"},
            {"url": "https://www.loc.gov/item/ok/", "title": "T", "date": "1955-08-19"},
        ]
    }
    respx.get(LOC).mock(return_value=httpx.Response(200, json=body))
    out = await newspapers.lookup(claim("flood", when_text="1955-08-18"), deps(http))
    assert [f.url for f in out] == ["https://www.loc.gov/item/ok/"]


@respx.mock
async def test_newspapers_fallback_source_is_loc_search(http: httpx.AsyncClient) -> None:
    respx.get(LOC).mock(return_value=httpx.Response(403, html="<html>x</html>"))
    out = await newspapers.lookup(
        claim("flood", when_text="1955-08-18"), deps(http, FakeApify([{"markdown": "real page " * 40}]))
    )
    assert out[0].source == "loc_search" and out[0].raw == {"kind": "search_page"}


async def test_web_skips_empty_markdown(http: httpx.AsyncClient) -> None:
    ap = FakeApify(
        [
            {"metadata": {"url": "https://a.example", "title": "A"}, "markdown": "   "},
            {"metadata": {"url": "https://b.example", "title": "B"}},
            {"metadata": {"url": "https://c.example", "title": "C"}, "markdown": "content"},
        ]
    )
    out = await web.lookup(claim("x"), deps(http, ap))
    assert [f.url for f in out] == ["https://c.example"]


@pytest.mark.parametrize(
    "text",
    ["the house cost $4 million", "it sold for $4k in 1975", "a $4 billion deal in 1990", "$4 thousand in 1970"],
)
async def test_prices_scale_word_returns_empty(http: httpx.AsyncClient, text: str) -> None:
    assert await prices.lookup(claim(text, when_text="1980"), deps(http)) == []


@pytest.mark.parametrize(
    "text",
    ["it was $4 and 25 cents", "a dollar and a quarter in 1960", "25 cents or maybe 30 cents"],
)
async def test_prices_multiple_amounts_returns_empty(http: httpx.AsyncClient, text: str) -> None:
    assert await prices.lookup(claim(text, when_text="1960"), deps(http)) == []


async def test_prices_quarter_idiom_returns_empty(http: httpx.AsyncClient) -> None:
    assert await prices.lookup(claim("a quarter of the town came out", when_text="1960"), deps(http)) == []


async def test_prices_dime_a_dozen_returns_empty(http: httpx.AsyncClient) -> None:
    assert await prices.lookup(claim("those were a dime a dozen", when_text="1960"), deps(http)) == []
    assert await prices.lookup(claim("they cost a dime a dozen", when_text="1960"), deps(http)) == []


async def test_prices_quarter_of_them_were_returns_empty(http: httpx.AsyncClient) -> None:
    assert await prices.lookup(claim("a quarter of them were late", when_text="1960"), deps(http)) == []


async def test_prices_quarter_of_us_got_returns_empty(http: httpx.AsyncClient) -> None:
    assert await prices.lookup(claim("a quarter of us got sick", when_text="1960"), deps(http)) == []
    assert await prices.lookup(claim("a quarter of it was gone", when_text="1960"), deps(http)) == []


async def test_prices_quarter_hour_returns_empty(http: httpx.AsyncClient) -> None:
    assert await prices.lookup(claim("a quarter hour later it was over", when_text="1960"), deps(http)) == []
    assert await prices.lookup(claim("it was a quarter mile away", when_text="1960"), deps(http)) == []


def test_web_excerpt_is_readable_page_text() -> None:
    from ibid.sources.web import readable

    raw = (
        "Thanksgiving Day 1971 - Calendar-12.com [Skip to main content](https://x.test/#main) | "
        "[November 1971](https://x.test/1971/november/ \"1971 November\") | | | | |\n"
        "![logo](https://x.test/l.png)\n| Day | Date |\n|---|---|\n| **Thursday** | November 25, 1971 |"
    )
    out = readable(raw)
    assert "http" not in out and "Skip to" not in out and "|" not in out and "**" not in out
    assert "November 1971" in out and "Thursday" in out and "November 25, 1971" in out


def test_web_excerpt_starts_at_the_line_about_the_claim() -> None:
    from ibid.sources.web import focus

    page = "Calendar-12.com\nHolidays\nThanksgiving Day 1971 was on Thursday, November 25, 1971.\nMore holidays"
    assert focus(page, "Thanksgiving 1971 fell on Thursday, November 25").startswith("Thanksgiving Day 1971 was on")
    assert focus("Header\nNothing related", "Thanksgiving 1971") == "Header\nNothing related"


def test_web_readable_is_fast_on_hostile_pages() -> None:
    import time

    from ibid.sources.web import readable

    hostile = "\n" * 50_000 + " " * 50_000 + "|" * 50_000
    started = time.perf_counter()
    readable(hostile * 3)
    assert time.perf_counter() - started < 2.0
