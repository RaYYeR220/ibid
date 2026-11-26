import re
from datetime import date
from typing import Any

import httpx

from ibid.models import Claim
from ibid.sources import Found, SourceDeps, SourceError
from ibid.sources.dates import resolve_when

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
DAILY = "precipitation_sum,snowfall_sum,temperature_2m_max,temperature_2m_min"
SUMMARY_OVER_DAYS = 7

US_STATES = frozenset(
    [
        "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut",
        "delaware", "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa",
        "kansas", "kentucky", "louisiana", "maine", "maryland", "massachusetts", "michigan",
        "minnesota", "mississippi", "missouri", "montana", "nebraska", "nevada", "new hampshire",
        "new jersey", "new mexico", "new york", "north carolina", "north dakota", "ohio",
        "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina", "south dakota",
        "tennessee", "texas", "utah", "vermont", "virginia", "washington", "west virginia",
        "wisconsin", "wyoming", "district of columbia",
        "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id", "il", "in", "ia",
        "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms", "mo", "mt", "ne", "nv", "nh", "nj",
        "nm", "ny", "nc", "nd", "oh", "ok", "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt",
        "va", "wa", "wv", "wi", "wy", "dc",
    ]
)


def search_name(where_text: str) -> str:
    parts = [p.strip() for p in where_text.split(",") if p.strip()]
    if len(parts) >= 2 and parts[-1].replace(".", "").strip().lower() in US_STATES:
        return parts[0]
    return where_text.strip()


def _num(v: Any) -> str:
    return "n/a" if v is None else f"{v:.1f}"


def _excerpt(place: str, lat: float, lon: float, start: date, end: date, daily: dict[str, list[Any]]) -> str:
    times: list[str] = daily.get("time", [])
    precip = daily.get("precipitation_sum", [])
    snow = daily.get("snowfall_sum", [])
    tmax = daily.get("temperature_2m_max", [])
    tmin = daily.get("temperature_2m_min", [])
    head = f"ERA5 reanalysis for {place} ({lat:.4f}, {lon:.4f}), {start.isoformat()} to {end.isoformat()}."
    if len(times) <= SUMMARY_OVER_DAYS:
        lines = [
            f"{t}: precipitation {_num(precip[i])} mm, snowfall {_num(snow[i])} cm, "
            f"max {_num(tmax[i])} °C, min {_num(tmin[i])} °C"
            for i, t in enumerate(times)
        ]
        return head + "\n" + "\n".join(lines)
    p_vals = [(v, i) for i, v in enumerate(precip) if v is not None]
    s_vals = [(v, i) for i, v in enumerate(snow) if v is not None]
    parts = [
        f"total precipitation {sum(v for v, _ in p_vals):.1f} mm",
        f"total snowfall {sum(v for v, _ in s_vals):.1f} cm",
    ]
    if p_vals:
        v, i = max(p_vals)
        parts.append(f"wettest day {times[i]} ({v:.1f} mm)")
    if s_vals:
        v, i = max(s_vals)
        parts.append(f"snowiest day {times[i]} ({v:.1f} cm)")
    return head + "\n" + ", ".join(parts)


def _check(resp: httpx.Response) -> None:
    if resp.status_code >= 400:
        raise SourceError("era5", resp.status_code, resp.text[:200])


async def lookup(claim: Claim, deps: SourceDeps) -> list[Found]:
    window = resolve_when(claim.when_text)
    if window is None or not claim.where_text or not claim.where_text.strip():
        return []
    start, end = window
    params: dict[str, str | int] = {
        "name": search_name(claim.where_text),
        "count": 1,
        "language": "en",
        "format": "json",
    }
    if deps.country_code:
        params["countryCode"] = deps.country_code
    geo = await deps.http.get(GEOCODE_URL, params=params)
    _check(geo)
    results = geo.json().get("results") or []
    if not results:
        return []
    hit = results[0]
    lat, lon = float(hit["latitude"]), float(hit["longitude"])
    req = deps.http.build_request(
        "GET",
        ARCHIVE_URL,
        params={
            "latitude": lat,
            "longitude": lon,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "daily": DAILY,
            "timezone": "auto",
        },
    )
    resp = await deps.http.send(req)
    _check(resp)
    body = resp.json()
    place = ", ".join(str(hit[k]) for k in ("name", "admin1", "country") if hit.get(k))
    excerpt = _excerpt(place, lat, lon, start, end, body.get("daily") or {})
    return [
        Found(
            source="era5",
            url=str(req.url),
            title="ERA5 reanalysis (Open-Meteo archive)",
            published=start.isoformat(),
            excerpt=excerpt,
            image_url=None,
            raw=body,
        )
    ]
