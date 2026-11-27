"""Shared plumbing for the eval runners: cost cap, retry, JSON files, the live context."""

import json
import math
import os
import sqlite3
import subprocess
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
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
RUN_LOG = Path("results/eval-runs.jsonl")  # append-only and committed: every run start and finish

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
        "message": safe_message(message),
    }


def safe_message(message: str) -> str:
    """Mask the whole message first, then cut it (never mid-token), then mask again: a secret that straddles the
    cut can neither leak a prefix nor survive it."""
    text = masked(" ".join(message.split()))
    if len(text) > MAX_ERROR_MESSAGE:
        cut = text[:MAX_ERROR_MESSAGE]
        if not text[MAX_ERROR_MESSAGE].isspace():
            head, sep, _ = cut.rpartition(" ")
            cut = head if sep else cut
        text = cut.rstrip()
    return masked(text)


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


def preflight(ledger: Ledger, pilot_path: Path, full_run: bool, sha: str | None = None) -> None:
    """A full run starts only when a clean pilot (complete, same code version) estimates a cost that fits in what is
    left of the shared budget."""
    if ledger.remaining() <= 0:
        raise BudgetError("the shared budget is spent")
    if not full_run:
        return
    try:
        pilot = json.loads(pilot_path.read_text(encoding="utf-8"))
        need = float(pilot["estimated_full_run_usd"])
    except (FileNotFoundError, KeyError, ValueError) as exc:
        raise BudgetError(f"run --pilot first: no usable estimate in {pilot_path}") from exc
    if pilot.get("partial") or pilot.get("aborted") or not pilot.get("n"):
        raise BudgetError(f"the pilot in {pilot_path} did not complete cleanly: run --pilot again")
    current = sha if sha is not None else git_info()[0]
    if not same_commit(str(pilot.get("git_sha") or ""), current):
        raise BudgetError(f"the pilot in {pilot_path} was run on a different commit: run --pilot again")
    ledger.require(need)


MIN_SHA = 7


def same_commit(a: str, b: str) -> bool:
    """Equal when one is a prefix of the other and the shorter has at least 7 characters; unknown never matches."""
    a, b = a.strip().lower(), b.strip().lower()
    if a in ("", "unknown") or b in ("", "unknown"):
        return False
    short, long = sorted((a, b), key=len)
    return len(short) >= MIN_SHA and long.startswith(short)


def git_info() -> tuple[str, bool | None]:
    """HEAD and whether the tree is dirty. Without git (the Sprite runs a git archive) the deployed IBID_VERSION
    stands in and dirty is unknown (None)."""
    root = Path(__file__).resolve().parent.parent
    try:
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True).stdout.strip()
        dirty = bool(subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True, check=True).stdout.strip())
    except (OSError, subprocess.CalledProcessError):
        return os.environ.get("IBID_VERSION", "").strip() or "unknown", None
    return sha, dirty


class RerunError(Exception):
    pass


@dataclass
class RunInfo:
    runner: str
    run_id: str
    mode: str
    attempt: int | None
    prior_attempts: int
    rerun_reason: str | None
    git_sha: str
    git_dirty: bool | None

    def meta(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id, "attempt": self.attempt, "prior_attempts": self.prior_attempts,
            "rerun_reason": self.rerun_reason, "git_sha": self.git_sha, "git_dirty": self.git_dirty,
        }


def read_log(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def append_log(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def begin_run(
    path: Path, runner: str, run_id: str, mode: str, cap_usd: float, remaining: float, env: Mapping[str, str] | None = None
) -> RunInfo:
    """Log a run start. A second full run of the same runner needs IBID_EVAL_RERUN_REASON; the count comes from
    the log, so it survives a new run id or a reset budget."""
    env = os.environ if env is None else env
    prior = sum(1 for r in read_log(path) if r["event"] == "start" and r["runner"] == runner and r["mode"] == "full")
    reason = (env.get("IBID_EVAL_RERUN_REASON") or "").strip() or None
    if mode == "full" and prior and reason is None:
        raise RerunError(f"{runner} already has {prior} full run(s) in {path}: set IBID_EVAL_RERUN_REASON to run it again")
    sha, dirty = git_info()
    info = RunInfo(
        runner, run_id, mode, prior + 1 if mode == "full" else None, prior,
        reason if mode == "full" and prior else None, sha, dirty,
    )
    append_log(path, {
        "event": "start", "runner": runner, "run_id": run_id, "mode": mode, "started": now_iso(),
        "attempt": info.attempt, "rerun_reason": info.rerun_reason, "git_sha": sha, "git_dirty": dirty,
        "cap_usd": cap_usd, "remaining_at_start": remaining,
    })
    return info


def finish_run(path: Path, info: RunInfo, result: dict[str, Any], spent_usd: float) -> None:
    methods = result.get("methods", {})
    headline: dict[str, Any] = {"n": result.get("n")}
    if "ibid" in methods:
        for key in ("false_merge", "auto_recall", "false_contradicts", "supported_recall"):
            if key in methods["ibid"]:
                headline[f"ibid_{key}"] = methods["ibid"][key]
    append_log(path, {
        "event": "finish", "runner": info.runner, "run_id": info.run_id, "mode": info.mode, "finished": now_iso(),
        "partial": result.get("partial"), "aborted": result.get("aborted"), "spent_usd": round(spent_usd, 4),
        "git_sha": info.git_sha, "git_dirty": info.git_dirty, "headline": headline,
    })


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
    cap_usd: float = DEFAULT_MAX_USD  # what this run may still spend
    configured_cap: float | None = None  # the configured IBID_EVAL_MAX_USD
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
            "cap_usd": self.cap_usd if self.configured_cap is None else self.configured_cap,
            "remaining_at_start": self.cap_usd,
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
