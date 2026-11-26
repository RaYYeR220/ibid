"""Shared plumbing for the eval runners: cost cap, retry, JSON files, the live context."""

import json
import math
import os
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from ibid import db
from ibid.config import get_settings, load_secrets
from ibid.context import Ctx, build_ctx
from ibid.gateway import GatewayClient, GatewayError
from ibid.providers.jev import JevFormatError
from ibid.providers.ollama import LLMFormatError
from ibid.providers.pinecone import EMBED_MODEL, VERSION_HEADER
from ibid.providers.pinecone import PROVIDER as PINECONE
from ibid.sources import SourceError

DEFAULT_MAX_USD = 2.00
PILOT_ITEMS = 3

# Rough per-call spend estimates in USD. They drive the cap and the pilot's full-run estimate; the provider
# dashboards hold the real numbers.
RATES = {"ollama_per_1k_tokens": 0.001, "jev_call": 0.005, "embed_call": 0.0002, "apify_run": 0.03}
PAID_LOOKUPS = frozenset({"newspaper", "web", "place"})
ERRORS = (GatewayError, LLMFormatError, JevFormatError, SourceError, httpx.HTTPError)


def est_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4))


@dataclass
class CostMeter:
    cap_usd: float = DEFAULT_MAX_USD
    spent: float = 0.0
    by_kind: dict[str, float] = field(default_factory=dict)
    items: list[tuple[str, float]] = field(default_factory=list)
    _mark: float = 0.0

    def charge(self, kind: str, usd: float) -> None:
        self.spent += usd
        self.by_kind[kind] = self.by_kind.get(kind, 0.0) + usd

    def llm(self, prompt: str, reply_tokens: int = 80) -> None:
        self.charge("ollama", (est_tokens(prompt) + reply_tokens) / 1000 * RATES["ollama_per_1k_tokens"])

    def over(self) -> bool:
        return self.spent >= self.cap_usd

    def end_item(self, group: str) -> None:
        self.items.append((group, self.spent - self._mark))
        self._mark = self.spent

    def estimate_full(self, group_counts: dict[str, int]) -> float:
        """Per-group mean item cost from what ran, times the full dataset's group sizes."""
        if not self.items:
            return 0.0
        overall = sum(c for _, c in self.items) / len(self.items)
        total = 0.0
        for group, count in group_counts.items():
            costs = [c for g, c in self.items if g == group]
            total += count * (sum(costs) / len(costs) if costs else overall)
        return total

    def report(self) -> dict[str, Any]:
        return {
            "estimated_usd": round(self.spent, 4),
            "cap_usd": self.cap_usd,
            "by_kind": {k: round(v, 4) for k, v in sorted(self.by_kind.items())},
        }


def cap_from_env() -> float:
    raw = os.environ.get("IBID_EVAL_MAX_USD")
    if raw is None or not raw.strip():
        return DEFAULT_MAX_USD
    value = float(raw)
    if value <= 0:
        raise ValueError("IBID_EVAL_MAX_USD must be positive")
    return value


async def retry_on_timeout[T](fn: Callable[[], Awaitable[T]]) -> T:
    """Paid calls are never retried blindly: one retry, and only after a timeout."""
    try:
        return await fn()
    except (httpx.TimeoutException, TimeoutError):
        return await fn()


def load_rows(path: Path, limit: int | None = None) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return rows if limit is None else rows[:limit]


def pilot_rows(rows: list[dict[str, Any]], n: int, group: Callable[[dict[str, Any]], str]) -> list[dict[str, Any]]:
    """n rows, one per group first (round robin), so a pilot touches every kind of lookup."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        buckets.setdefault(group(r), []).append(r)
    out: list[dict[str, Any]] = []
    while len(out) < n and any(buckets.values()):
        for key in list(buckets):
            if buckets[key] and len(out) < n:
                out.append(buckets[key].pop(0))
    return out


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


class PineconeEmbedder:
    """Pinecone inference /embed through the gateway: passage embeddings for a list of texts."""

    def __init__(self, gw: GatewayClient) -> None:
        self.gw = gw

    async def embed(self, texts: list[str]) -> list[list[float]]:
        body = {
            "model": EMBED_MODEL,
            "parameters": {"input_type": "passage", "truncate": "END"},
            "inputs": [{"text": t} for t in texts],
        }
        resp = await self.gw.request(PINECONE, "POST", "/embed", json=body, headers=VERSION_HEADER)
        return [[float(v) for v in d["values"]] for d in resp.json()["data"]]


@asynccontextmanager
async def live_ctx() -> AsyncIterator[Ctx]:
    """Live adapters exactly as the worker builds them, on a scratch database (eval.db) so eval decisions and
    gateway rows never mix with the family's ibid.db."""
    settings = get_settings()
    conn: sqlite3.Connection = db.connect(settings.data_dir / "eval.db")
    db.migrate(conn)
    try:
        async with (
            httpx.AsyncClient(timeout=30.0, follow_redirects=True, headers={"User-Agent": "ibid-eval/0.1"}) as http,
            GatewayClient(conn=conn, ids=settings.connection_ids) as gw,
        ):
            try:
                await gw.discover()
            except GatewayError:
                pass
            yield build_ctx(settings, conn, gw, http, load_secrets(settings.data_dir))
    finally:
        conn.close()
