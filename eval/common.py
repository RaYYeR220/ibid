"""Shared plumbing for the eval runners: cost cap, retry, JSON files, the live context."""

import json
import math
import os
import sqlite3
from collections.abc import AsyncIterator, Callable, Sequence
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
from ibid.redact import mask_text
from ibid.sources import SourceError

DEFAULT_MAX_USD = 2.00
PILOT_ITEMS = 3

# Rough per-call spend estimates in USD. They drive the cap and the pilot's full-run estimate; the provider
# dashboards hold the real numbers.
RATES = {"ollama_per_1k_tokens": 0.001, "jev_call": 0.005, "embed_call": 0.0002, "apify_run": 0.03}
PAID_LOOKUPS = frozenset({"newspaper", "web", "place"})
ERRORS = (
    GatewayError, LLMFormatError, JevFormatError, SourceError, httpx.HTTPError, KeyError, ValueError, AssertionError
)
MAX_ERROR_MESSAGE = 160
BUDGET_FILE = Path("results/.eval-budget.json")

_SECRETS: list[str] = []


def set_secrets(values: Sequence[str]) -> None:
    """Strings (connection ids, Ibid secrets) that must never appear in a stored error."""
    _SECRETS[:] = [v for v in values if v]


def masked(text: str) -> str:
    return mask_text(text, _SECRETS)


def describe_error(exc: BaseException) -> dict[str, Any]:
    """{type, provider, status, message} with the message short and masked; never the raw str(exc)."""
    provider = getattr(exc, "provider", None) or getattr(exc, "source", None)
    status = getattr(exc, "status", None)
    response = getattr(exc, "response", None)
    if status is None and response is not None:
        status = getattr(response, "status_code", None)
    message = getattr(exc, "message", None)
    if not isinstance(message, str):
        message = str(exc)
    return {
        "type": type(exc).__name__,
        "provider": provider if isinstance(provider, str) else None,
        "status": status if isinstance(status, int) else None,
        "message": masked(" ".join(message.split())[:MAX_ERROR_MESSAGE]),
    }


def reason(exc: BaseException) -> str:
    e = describe_error(exc)
    return f"{e['type']}: {e['message']}"


class BudgetError(Exception):
    pass


@dataclass
class Ledger:
    """One spend budget shared by both runners, kept in results/.eval-budget.json per run id."""

    path: Path
    cap_usd: float
    run_id: str
    spent: float = 0.0
    by_runner: dict[str, float] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path, cap_usd: float, run_id: str) -> "Ledger":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            data = {}
        if data.get("run_id") != run_id:
            return cls(path, cap_usd, run_id)
        return cls(path, cap_usd, run_id, float(data.get("spent_usd", 0.0)), dict(data.get("by_runner", {})))

    def remaining(self) -> float:
        return max(0.0, self.cap_usd - self.spent)

    def add(self, runner: str, usd: float) -> None:
        self.spent += usd
        self.by_runner[runner] = self.by_runner.get(runner, 0.0) + usd
        write_json(
            self.path,
            {"run_id": self.run_id, "cap_usd": self.cap_usd, "spent_usd": round(self.spent, 6),
             "by_runner": {k: round(v, 6) for k, v in self.by_runner.items()}},
        )

    def require(self, need_usd: float) -> None:
        if self.remaining() < need_usd:
            raise BudgetError(
                f"budget left ${self.remaining():.2f} of ${self.cap_usd:.2f} is below the estimated need ${need_usd:.2f}"
            )


def preflight(ledger: Ledger, pilot_path: Path, full_run: bool) -> None:
    """A full run starts only when the pilot's full-run estimate fits in what is left of the shared budget."""
    if ledger.remaining() <= 0:
        raise BudgetError("the shared budget is spent")
    if not full_run:
        return
    try:
        need = float(json.loads(pilot_path.read_text(encoding="utf-8"))["estimated_full_run_usd"])
    except (FileNotFoundError, KeyError, ValueError) as exc:
        raise BudgetError(f"run --pilot first: no usable estimate in {pilot_path}") from exc
    ledger.require(need)


def run_id_from_env() -> str:
    return os.environ.get("IBID_EVAL_RUN_ID", "default")


def default_out(name: str, args: Any) -> Path:
    """Complete runs write results/<name>.json; --limit and --pilot runs go to scratch files the README never reads."""
    if args.pilot:
        return Path(f"results/scratch-pilot-{name}.json")
    if args.limit is not None:
        return Path(f"results/scratch-{name}.json")
    return Path(f"results/{name}.json")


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
            secrets = load_secrets(settings.data_dir)
            set_secrets([*gw.ids.values(), secrets.llm, secrets.wake, secrets.admin, secrets.init])
            yield build_ctx(settings, conn, gw, http, secrets)
    finally:
        conn.close()
