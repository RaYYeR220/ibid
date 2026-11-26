import asyncio
import hashlib
import json
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, TypeAdapter, ValidationError

from ibid import calltoken
from ibid.config import Secrets, Settings
from ibid.context import Ctx
from ibid.gateway import GatewayError
from ibid.providers.box import BoxConflict, BoxItem
from ibid.providers.elevenlabs import Conversation, ConvSummary
from ibid.providers.jev import ACTIONS, ChoiceResult, NoulResult
from ibid.providers.ollama import LLMFormatError, _json_candidates
from ibid.providers.pinecone import Hit
from ibid.sources import SourceDeps

Answer = float | tuple[str, float] | dict[str, float]
DbRun = Callable[[Callable[[sqlite3.Connection], Any]], Awaitable[Any]]


def content_chunk(text: str, finish_reason: str | None = None) -> dict[str, Any]:
    return {
        "id": "chatcmpl-fake",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": finish_reason}],
    }


def tool_call_chunk(name: str, arguments: dict[str, Any], call_id: str = "call_1") -> dict[str, Any]:
    function = {"name": name, "arguments": json.dumps(arguments)}
    call = {"index": 0, "id": call_id, "type": "function", "function": function}
    return {
        "id": "chatcmpl-fake",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"tool_calls": [call]}, "finish_reason": None}],
    }


@dataclass
class Stream:
    """A scripted streaming reply: chunk dicts in order; an exception in the list is raised at that point and a
    number pauses that many seconds. closed turns True once the consumer is done with the stream."""

    parts: list[dict[str, Any] | BaseException | float]
    delay_s: float = 0.0
    closed: bool = False


class FakeOllama:
    """Queued replies; chat_json validates each against the requested schema."""

    def __init__(self, responses: list[Any] | None = None) -> None:
        self.responses: list[Any] = list(responses or [])
        self.calls: list[dict[str, Any]] = []

    def queue(self, *responses: Any) -> None:
        self.responses.extend(responses)

    def _pop(self) -> Any:
        if not self.responses:
            raise AssertionError("FakeOllama: no queued response")
        return self.responses.pop(0)

    async def chat(self, messages: list[dict[str, Any]], model: str) -> str:
        self.calls.append({"messages": messages, "model": model, "schema": None})
        item = self._pop()
        if isinstance(item, str):
            return item
        if isinstance(item, BaseModel):
            return item.model_dump_json()
        return json.dumps(item)

    async def stream_chat(
        self, messages: list[dict[str, Any]], model: str, tools: list[dict[str, Any]] | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """A queued str streams as one content chunk; a queued Stream yields its chunks and raises its exceptions."""
        self.calls.append({"messages": messages, "model": model, "schema": None, "tools": tools, "stream": True})
        item = self._pop()
        if not isinstance(item, Stream):
            yield content_chunk(item if isinstance(item, str) else json.dumps(item))
            return
        try:
            for part in item.parts:
                if item.delay_s:
                    await asyncio.sleep(item.delay_s)
                if isinstance(part, BaseException):
                    raise part
                if isinstance(part, (int, float)):
                    await asyncio.sleep(part)
                    continue
                yield part
        finally:
            item.closed = True

    async def chat_json[T](self, messages: list[dict[str, Any]], model: str, schema: type[T]) -> T:
        self.calls.append({"messages": messages, "model": model, "schema": schema})
        item = self._pop()
        adapter: TypeAdapter[T] = TypeAdapter(schema)
        if isinstance(item, str):
            error = "no JSON object or array found in reply"
            for candidate in _json_candidates(item):
                try:
                    return adapter.validate_python(candidate)
                except ValidationError as exc:
                    error = str(exc)
            raise LLMFormatError(f"model reply did not match schema: {error}", item)
        if isinstance(item, BaseModel):
            item = item.model_dump()
        elif isinstance(item, list):
            item = [i.model_dump() if isinstance(i, BaseModel) else i for i in item]
        return adapter.validate_python(item)


class FakeJev:
    """Writes real decisions rows; answers maps a question name or name prefix to p or (label, p)."""

    def __init__(
        self, conn: sqlite3.Connection, answers: dict[str, Answer] | None = None, db_run: DbRun | None = None
    ) -> None:
        self.conn = conn
        self.answers: dict[str, Answer] = dict(answers or {})
        self.calls: list[dict[str, Any]] = []
        self.db_run = db_run

    def _lookup(self, name: str) -> Answer:
        if name in self.answers:
            return self.answers[name]
        prefixes = [k for k in self.answers if name.startswith(k)]
        if not prefixes:
            raise AssertionError(f"FakeJev: no answer configured for '{name}'")
        return self.answers[max(prefixes, key=len)]

    async def noul(
        self, name: str, instructions: str, state: Any, subject: tuple[str, int]
    ) -> NoulResult:
        out = (await self.ask_many({name: {"type": "noul", "instructions": instructions}}, state, subject))[name]
        assert isinstance(out, NoulResult)
        return out

    async def choice(
        self,
        name: str,
        instructions: str,
        criteria: dict[str, str],
        state: Any,
        subject: tuple[str, int],
    ) -> ChoiceResult:
        question = {"type": "choice", "instructions": instructions, "criteria": criteria}
        out = (await self.ask_many({name: question}, state, subject))[name]
        assert isinstance(out, ChoiceResult)
        return out

    async def ask_many(
        self, questions: dict[str, dict[str, Any]], state: Any, subject: tuple[str, int]
    ) -> dict[str, NoulResult | ChoiceResult]:
        self.calls.append({"questions": questions, "state": state, "subject": subject})
        results: dict[str, NoulResult | ChoiceResult] = {}
        request_json = json.dumps({"model": "jev-latest", "state": state, "questions": questions})
        decided: list[tuple[str, dict[str, Any], dict[str, Any], float, float | None]] = []
        for name, question in questions.items():
            answer = self._lookup(name)
            if question["type"] == "noul":
                p = float(answer[1] if isinstance(answer, tuple) else answer)  # type: ignore[arg-type]
                response: dict[str, Any] = {"type": "noul", "noul": p}
                confidence = None
            else:
                if isinstance(answer, dict):
                    probs = dict(answer)
                    label = max(probs, key=lambda k: probs[k])
                    p = probs[label]
                elif isinstance(answer, tuple):
                    label, p = answer
                    others = [c for c in question.get("criteria", {}) if c != label]
                    rest = (1.0 - p) / len(others) if others else 0.0
                    probs = {label: p, **{c: rest for c in others}}
                else:
                    raise AssertionError(f"FakeJev: choice '{name}' needs a (label, p) answer")
                confidence = p
                response = {"type": "choice", "choice": label, "probabilities": probs, "confidence": p}
            decided.append((name, question, response, p, confidence))

        def insert(conn: sqlite3.Connection) -> list[int]:
            return [
                int(
                    conn.execute(
                        "INSERT INTO decisions(kind, subject_type, subject_id, request_json, response_json, p, "
                        "confidence) VALUES(?,?,?,?,?,?,?)",
                        (name, subject[0], subject[1], request_json, json.dumps(response), p, confidence),
                    ).lastrowid
                    or 0
                )
                for name, _, response, p, confidence in decided
            ]

        ids = await self.db_run(insert) if self.db_run is not None else insert(self.conn)
        for (name, question, response, p, _), decision_id in zip(decided, ids, strict=True):
            if question["type"] == "noul":
                results[name] = NoulResult(p=p, decision_id=decision_id)
            else:
                results[name] = ChoiceResult(
                    label=response["choice"],
                    probabilities=response["probabilities"],
                    confidence=p,
                    decision_id=decision_id,
                )
        return results

    def record_action(self, decision_id: int, action: str) -> None:
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {ACTIONS}, got {action!r}")
        self.conn.execute("UPDATE decisions SET action=? WHERE id=?", (action, decision_id))


class FakePinecone:
    """Records upserts; returns configured hits (all queries, or per query text via by_query)."""

    def __init__(
        self,
        hits: list[Hit] | None = None,
        by_query: dict[str, list[Hit]] | None = None,
        by_ns: dict[str, list[Hit]] | None = None,
    ) -> None:
        self.hits = list(hits or [])
        self.by_query = dict(by_query or {})
        self.by_ns = dict(by_ns or {})
        self.upserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.searches: list[dict[str, Any]] = []
        self.delay_s = 0.0

    async def ensure_index(self) -> None:
        return None

    async def upsert(self, ns: str, records: list[dict[str, Any]]) -> None:
        if records:
            self.upserts.append((ns, list(records)))

    async def search(
        self,
        ns: str,
        text: str,
        top_k: int = 5,
        filter: dict[str, Any] | None = None,
        rerank: bool = True,
    ) -> list[Hit]:
        self.searches.append({"ns": ns, "text": text, "top_k": top_k, "filter": filter, "rerank": rerank})
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        pool = self.by_query.get(text, self.by_ns.get(ns, self.hits))
        return list(pool)[:top_k]


class FakeBox:
    """In-memory Box: folders and files with sha1 and a per-version etag."""

    ROOT = "0"

    def __init__(self) -> None:
        self._next = 1
        self.folders: dict[str, tuple[str, str]] = {self.ROOT: ("", "")}
        self.files: dict[str, dict[str, Any]] = {}
        self.downloads: list[str] = []
        self.uploads: list[tuple[str, str]] = []
        self.version_writes: list[tuple[str, str | None]] = []

    def _new_id(self) -> str:
        i = str(self._next)
        self._next += 1
        return i

    @staticmethod
    def _sha1(data: bytes) -> str:
        return hashlib.sha1(data).hexdigest()

    def _item(self, file_id: str) -> BoxItem:
        f = self.files[file_id]
        return BoxItem(id=file_id, name=f["name"], type="file", sha1=self._sha1(f["data"]), etag=str(f["version"]))

    async def list_folder(self, folder_id: str) -> list[BoxItem]:
        items = [
            BoxItem(id=i, name=name, type="folder")
            for i, (parent, name) in self.folders.items()
            if parent == folder_id and i != self.ROOT
        ]
        items += [self._item(i) for i, f in self.files.items() if f["folder"] == folder_id]
        return items

    async def ensure_folder(self, parent_id: str, name: str) -> str:
        for i, (parent, n) in self.folders.items():
            if parent == parent_id and n == name and i != self.ROOT:
                return i
        fid = self._new_id()
        self.folders[fid] = (parent_id, name)
        return fid

    async def download(self, file_id: str) -> bytes:
        self.downloads.append(file_id)
        return self.files[file_id]["data"]

    async def upload(self, folder_id: str, name: str, data: bytes) -> BoxItem:
        self.uploads.append((folder_id, name))
        if any(f["folder"] == folder_id and f["name"] == name for f in self.files.values()):
            raise GatewayError("box", 409, f"item with name '{name}' already exists")
        fid = self._new_id()
        self.files[fid] = {"folder": folder_id, "name": name, "data": data, "version": 1}
        return self._item(fid)

    async def upload_version(
        self, file_id: str, data: bytes, if_match_etag: str | None = None, name: str | None = None
    ) -> BoxItem:
        self.version_writes.append((file_id, if_match_etag))
        f = self.files[file_id]
        if if_match_etag and if_match_etag != str(f["version"]):
            raise BoxConflict(f"file {file_id} changed since etag {if_match_etag}")
        f["data"] = data
        f["version"] += 1
        if name:
            f["name"] = name
        return self._item(file_id)


class FakeApify:
    """run() returns the configured items for an actor, recording each call."""

    def __init__(self, items_by_actor: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.items_by_actor = dict(items_by_actor or {})
        self.runs: list[tuple[str, dict[str, Any]]] = []

    async def run(
        self,
        actor: str,
        input: dict[str, Any],
        *,
        poll_s: float = 3.0,
        max_wait_s: float = 240.0,
    ) -> list[dict[str, Any]]:
        self.runs.append((actor, input))
        return list(self.items_by_actor.get(actor, []))


class FakeElevenLabs:
    """Serves configured conversations, audio and conversation listings; records calls, sessions and agents."""

    def __init__(
        self,
        conversations: list[Conversation] | None = None,
        audio: dict[str, bytes] | None = None,
        summaries: list[ConvSummary] | None = None,
    ) -> None:
        self.conversations: dict[str, Conversation] = {c.id: c for c in conversations or []}
        self.audio: dict[str, bytes] = dict(audio or {})
        self.summaries: list[ConvSummary] = list(summaries or [])
        self.fetched: list[str] = []
        self.listed: list[tuple[str, int]] = []
        self.outbound: list[dict[str, Any]] = []
        self.outbound_error: BaseException | None = None
        self.outbound_ids: list[str | None] = []
        self.signed: list[str] = []
        self.signed_error: Exception | None = None
        self.agents: dict[str, dict[str, Any]] = {}
        self.upserts: list[tuple[str | None, dict[str, Any]]] = []
        self.assigned: list[tuple[str, str]] = []
        self.missing_agents: set[str | None] = set()

    def add(self, conv: Conversation, audio: bytes | None = b"ID3fake") -> None:
        self.conversations[conv.id] = conv
        if audio is not None:
            self.audio[conv.id] = audio

    async def get_conversation(self, conv_id: str) -> Conversation:
        self.fetched.append(conv_id)
        if conv_id not in self.conversations:
            raise GatewayError("elevenlabs", 404, f"conversation {conv_id} not found")
        return self.conversations[conv_id]

    async def get_audio(self, conv_id: str) -> bytes:
        if conv_id not in self.audio:
            raise GatewayError("elevenlabs", 404, f"no audio for {conv_id}")
        return self.audio[conv_id]

    async def list_conversations(self, agent_id: str, since_unix: int) -> list[ConvSummary]:
        self.listed.append((agent_id, since_unix))
        return [s for s in self.summaries if s.start_unix > since_unix]

    async def outbound_call(
        self, agent_id: str, phone_number_id: str, to_e164: str, dynamic_vars: dict[str, Any]
    ) -> str | None:
        """Records every request sent; outbound_error is raised after sending, outbound_ids overrides the ids."""
        self.outbound.append(
            {"agent_id": agent_id, "phone_number_id": phone_number_id, "to": to_e164, "vars": dict(dynamic_vars)}
        )
        if self.outbound_error is not None:
            raise self.outbound_error
        if self.outbound_ids:
            return self.outbound_ids.pop(0)
        return f"conv_out_{len(self.outbound)}"

    async def signed_url(self, agent_id: str) -> str:
        if self.signed_error is not None:
            raise self.signed_error
        self.signed.append(agent_id)
        return f"wss://api.elevenlabs.io/v1/convai/conversation?agent_id={agent_id}&conversation_signature=s{len(self.signed)}"

    async def upsert_agent(self, cfg: dict[str, Any], agent_id: str | None) -> str:
        self.upserts.append((agent_id, cfg))
        if agent_id in self.missing_agents:
            raise GatewayError("elevenlabs", 404, f"agent {agent_id} not found")
        if agent_id is None:
            agent_id = f"agent_{len(self.agents) + 1}"
        self.agents[agent_id] = cfg
        return agent_id

    async def assign_number(self, phone_number_id: str, agent_id: str) -> None:
        self.assigned.append((phone_number_id, agent_id))


class FakeFly:
    """Records ensure_waker calls; the waker machine is created once."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.machine_id: str | None = None

    async def ensure_waker(self, app: str, org_slug: str, url: str, secret: str, schedule: str = "hourly") -> str:
        self.calls.append({"app": app, "org_slug": org_slug, "url": url, "secret": secret, "schedule": schedule})
        if self.machine_id is None:
            self.machine_id = "m_waker1"
        return self.machine_id


class FakeClock:
    def __init__(self, now: datetime = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class CheckpointRecorder:
    def __init__(self) -> None:
        self.comments: list[str] = []

    async def __call__(self, comment: str) -> str | None:
        self.comments.append(comment)
        return f"v{len(self.comments)}"


TEST_SECRETS = Secrets(llm="test-llm", wake="test-wake", admin="test-admin", init="test-init")


def make_ctx(conn: sqlite3.Connection, data_dir: Path, clock: FakeClock | None = None) -> Ctx:
    settings = Settings(data_dir=data_dir)
    return Ctx(
        conn=conn,
        settings=settings,
        gw=None,
        ollama=FakeOllama(),  # type: ignore[arg-type]
        jev=FakeJev(conn),  # type: ignore[arg-type]
        pinecone=FakePinecone(),  # type: ignore[arg-type]
        box=FakeBox(),  # type: ignore[arg-type]
        apify=FakeApify(),  # type: ignore[arg-type]
        elevenlabs=FakeElevenLabs(),  # type: ignore[arg-type]
        source_deps=SourceDeps(http=None),  # type: ignore[arg-type]
        thresholds=settings.thresholds,
        data_dir=data_dir,
        secrets=TEST_SECRETS,
        clock=clock or FakeClock(),
        checkpoint=CheckpointRecorder(),
        fly=FakeFly(),  # type: ignore[arg-type]
    )


def signed_call(ctx: Ctx, narrator_id: int) -> dict[str, Any]:
    """Dynamic variables Ibid itself would attach to a call it placed or a signed URL it issued."""
    return {"ibid_call": call_token(ctx, narrator_id)}


def call_token(ctx: Ctx, narrator_id: int, now: int | None = None, ttl_s: int = calltoken.DEFAULT_TTL_S) -> str:
    issued = int(ctx.clock().timestamp()) if now is None else now
    return calltoken.issue(calltoken.derive_key(ctx.secrets.init), narrator_id, issued, ttl_s)
