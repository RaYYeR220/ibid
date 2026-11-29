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
HOME_NOTE = "the family's home in family.md"

STATE_ABBR = {
    "al": "alabama", "ak": "alaska", "az": "arizona", "ar": "arkansas", "ca": "california",
    "co": "colorado", "ct": "connecticut", "de": "delaware", "fl": "florida", "ga": "georgia",
    "hi": "hawaii", "id": "idaho", "il": "illinois", "in": "indiana", "ia": "iowa", "ks": "kansas",
    "ky": "kentucky", "la": "louisiana", "me": "maine", "md": "maryland", "ma": "massachusetts",
    "mi": "michigan", "mn": "minnesota", "ms": "mississippi", "mo": "missouri", "mt": "montana",
    "ne": "nebraska", "nv": "nevada", "nh": "new hampshire", "nj": "new jersey", "nm": "new mexico",
    "ny": "new york", "nc": "north carolina", "nd": "north dakota", "oh": "ohio", "ok": "oklahoma",
    "or": "oregon", "pa": "pennsylvania", "ri": "rhode island", "sc": "south carolina",
    "sd": "south dakota", "tn": "tennessee", "tx": "texas", "ut": "utah", "vt": "vermont",
    "va": "virginia", "wa": "washington", "wv": "west virginia", "wi": "wisconsin", "wy": "wyoming",
    "dc": "district of columbia",
}
US_STATES = frozenset(STATE_ABBR.values())


def parse_place(where_text: str) -> tuple[str, str | None]:
    parts = [p.strip() for p in where_text.split(",") if p.strip()]
    if len(parts) >= 2:
        tail = parts[-1].replace(".", "").strip().lower()
        state = STATE_ABBR.get(tail, tail if tail in US_STATES else None)
        if state:
            return parts[0], state
    return where_text.strip(), None


def _num(v: Any) -> str:
    return "n/a" if v is None else f"{v:.1f}"


def _has_data(daily: Any) -> bool:
    if not isinstance(daily, dict) or not daily.get("time"):
        return False
    return any(
        v is not None
        for key in ("precipitation_sum", "snowfall_sum", "temperature_2m_max", "temperature_2m_min")
        for v in daily.get(key) or []
    )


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
        return "\n".join(lines) + "\n" + head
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
    return ", ".join(parts) + "\n" + head


def _check(resp: httpx.Response) -> None:
    if resp.status_code >= 400:
        raise SourceError("era5", resp.status_code, resp.text[:200])


async def lookup(claim: Claim, deps: SourceDeps) -> list[Found]:
    """ERA5 days around the claim's date at the place it names. A claim that names no place is looked up at the
    family's Home (deps.home_place), and the excerpt opens by saying the place came from family.md, not from the
    call; a place the narrator named is never replaced."""
    window = resolve_when(claim.when_text)
    named = (claim.where_text or "").strip()
    where = named or (deps.home_place or "").strip()
    if window is None or not where:
        return []
    start, end = window
    city, state = parse_place(where)
    params: dict[str, str | int] = {
        "name": city,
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
    if str(hit.get("name", "")).strip().lower() != city.lower():
        return []
    if state and str(hit.get("admin1", "")).strip().lower() != state:
        return []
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
    if not _has_data(body.get("daily")):
        return []
    place = ", ".join(str(hit[k]) for k in ("name", "admin1", "country") if hit.get(k))
    excerpt = _excerpt(place, lat, lon, start, end, body.get("daily") or {})
    if not named:
        town = ", ".join(str(hit[k]) for k in ("name", "admin1") if hit.get(k))
        excerpt = f"{town} ({HOME_NOTE}):\n{excerpt}"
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
