import asyncio
import json
import sqlite3
import time
from contextvars import ContextVar
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import httpx

GATEWAY_BASE = "https://api.sprites.dev/v1/gateway"
IDS_KEY = "gateway.connection_ids"
DEFAULT_TIMEOUT = 60.0
RETRY_DELAYS: tuple[float, ...] = (0.3, 0.8)
RETRY_STATUSES = frozenset({502, 503, 504})
_LIST_KEYS = ("connected", "connectors", "connections", "data")


class GatewayError(Exception):
    def __init__(self, provider: str, status: int, message: str) -> None:
        super().__init__(f"{provider} {status}: {message}")
        self.provider = provider
        self.status = status
        self.message = message


class GatewayUnauthorized(GatewayError):
    pass


class GatewayDenied(GatewayError):
    pass


class GatewayUpstreamError(GatewayError):
    pass


def _error_for(provider: str, status: int, message: str) -> GatewayError:
    if status == 401:
        return GatewayUnauthorized(provider, status, message)
    if status == 403:
        return GatewayDenied(provider, status, message)
    if status >= 500:
        return GatewayUpstreamError(provider, status, message)
    return GatewayError(provider, status, message)


def _message(resp: httpx.Response) -> str:
    text = resp.text.strip()
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        for key in ("error", "message", "detail"):
            val = body.get(key)
            if isinstance(val, str) and val:
                text = val
                break
            if val:
                text = json.dumps(val)
                break
    return text[:500]


def _last_segment(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    parts = [p for p in urlsplit(url).path.split("/") if p]
    return parts[-1] if parts else None


def parse_connections(payload: Any) -> dict[str, str]:
    items: Any = payload
    if isinstance(payload, dict):
        items = []
        for key in _LIST_KEYS:
            if isinstance(payload.get(key), list):
                items = payload[key]
                break
    found: dict[str, str] = {}
    if not isinstance(items, list):
        return found
    for item in items:
        if not isinstance(item, dict):
            continue
        provider = item.get("provider") or item.get("slug") or item.get("name")
        cid = (
            item.get("connection_id")
            or item.get("id")
            or _last_segment(item.get("gateway_base_url"))
        )
        if isinstance(provider, str) and provider and cid:
            found[provider] = str(cid)
    return found


LogRow = tuple[str, str, str, int, int, int | None]

# The family whose work a gateway call is part of (set per job by the worker and per turn by the brain);
# None when it is not known, which keeps the row out of every anonymous view.
current_family: ContextVar[int | None] = ContextVar("ibid_current_family", default=None)


def write_log(conn: sqlite3.Connection, row: LogRow) -> None:
    """One gateway_log row: provider, method, path without query string, status, ms, family."""
    conn.execute("INSERT INTO gateway_log(provider, method, path, status, ms, family_id) VALUES(?,?,?,?,?,?)", row)


class GatewayClient:
    def __init__(
        self,
        base: str = GATEWAY_BASE,
        conn: sqlite3.Connection | None = None,
        ids: dict[str, str] | None = None,
        http: httpx.AsyncClient | None = None,
        log_sink: Callable[[LogRow], None] | None = None,
    ) -> None:
        self.base = base.rstrip("/")
        self.conn = conn
        self.log_sink = log_sink
        self._explicit = dict(ids or {})
        self.ids: dict[str, str] = {**self._load_stored(), **self._explicit}
        self._owns_http = http is None
        self._http = http or httpx.AsyncClient(timeout=DEFAULT_TIMEOUT)

    async def __aenter__(self) -> "GatewayClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    def _load_stored(self) -> dict[str, str]:
        if self.conn is None:
            return {}
        try:
            row = self.conn.execute("SELECT value FROM kv WHERE key=?", (IDS_KEY,)).fetchone()
            data = json.loads(row[0]) if row and row[0] else {}
        except (sqlite3.Error, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v) for k, v in data.items()}

    def _store(self, found: dict[str, str]) -> None:
        if self.conn is None:
            return
        self.conn.execute(
            "INSERT INTO kv(key, value, updated_at) VALUES(?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now')) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (IDS_KEY, json.dumps(found, sort_keys=True)),
        )

    def _log(self, provider: str, method: str, path: str, status: int, started: float) -> None:
        ms = max(0, int((time.monotonic() - started) * 1000))
        row: LogRow = (provider, method.upper(), path.split("?", 1)[0], status, ms, current_family.get())
        try:
            if self.log_sink is not None:
                self.log_sink(row)
            elif self.conn is not None:
                write_log(self.conn, row)
        except Exception:
            pass

    def _url(self, provider: str, path: str) -> str:
        cid = self.ids.get(provider)
        if not cid:
            raise GatewayError(provider, 0, f"no connection for provider '{provider}'")
        if not path.startswith("/"):
            path = "/" + path
        return f"{self.base}/{provider}/{cid}{path}"

    async def discover(self) -> dict[str, str]:
        started = time.monotonic()
        try:
            resp = await self._http.get(f"{self.base}/list", timeout=DEFAULT_TIMEOUT)
        except httpx.HTTPError as exc:
            self._log("gateway", "GET", "/list", 0, started)
            raise GatewayUpstreamError("gateway", 0, f"{type(exc).__name__}: {exc}") from exc
        self._log("gateway", "GET", "/list", resp.status_code, started)
        if resp.status_code >= 400:
            raise _error_for("gateway", resp.status_code, _message(resp))
        try:
            payload = resp.json()
        except ValueError as exc:
            raise GatewayError("gateway", resp.status_code, "the connection list is not JSON") from exc
        found = parse_connections(payload)
        self._store(found)
        self.ids = {**found, **self.ids, **self._explicit}
        return found

    async def request(
        self,
        provider: str,
        method: str,
        path: str,
        *,
        json: Any = None,
        content: bytes | str | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        idempotent: bool = False,
    ) -> httpx.Response:
        url = self._url(provider, path)
        # The gateway now and then answers with a 502/503/504 or drops the connection. A GET is safe to repeat,
        # and so is a POST the caller marks idempotent (a search); anything else is not (an upload or an
        # outbound call could happen twice).
        delays = RETRY_DELAYS if method.upper() == "GET" or idempotent else ()
        for attempt in range(len(delays) + 1):
            started = time.monotonic()
            try:
                resp = await self._http.request(
                    method,
                    url,
                    json=json,
                    content=content,
                    params=params,
                    headers=_without_auth(headers),
                    timeout=timeout,
                )
            except httpx.HTTPError as exc:
                self._log(provider, method, path, 0, started)
                if attempt < len(delays):
                    await asyncio.sleep(delays[attempt])
                    continue
                raise GatewayUpstreamError(provider, 0, f"{type(exc).__name__}: {exc}") from exc
            self._log(provider, method, path, resp.status_code, started)
            if resp.status_code in RETRY_STATUSES and attempt < len(delays):
                await asyncio.sleep(delays[attempt])
                continue
            if resp.status_code >= 400:
                raise _error_for(provider, resp.status_code, _message(resp))
            return resp
        raise AssertionError("unreachable")

    @asynccontextmanager
    async def stream(
        self,
        provider: str,
        method: str,
        path: str,
        json: Any = None,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> AsyncIterator[httpx.Response]:
        url = self._url(provider, path)
        started = time.monotonic()
        status = 0
        opened = False
        try:
            async with self._http.stream(
                method,
                url,
                json=json,
                params=params,
                headers=_without_auth(headers),
                timeout=timeout,
            ) as resp:
                opened = True
                status = resp.status_code
                if status >= 400:
                    await resp.aread()
                    raise _error_for(provider, status, _message(resp))
                yield resp
        except httpx.HTTPError as exc:
            if opened and not isinstance(exc, httpx.TransportError):
                raise
            raise GatewayUpstreamError(provider, status, f"{type(exc).__name__}: {exc}") from exc
        finally:
            self._log(provider, method, path, status, started)


def _without_auth(headers: dict[str, str] | None) -> dict[str, str] | None:
    if not headers:
        return None
    return {k: v for k, v in headers.items() if k.lower() != "authorization"}
