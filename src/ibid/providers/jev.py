import json
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ibid.gateway import GatewayClient

PROVIDER = "typesafe"
PATH = "/v1/systemone"
ACTIONS = ("auto", "ask", "skip", "hold")
DbRun = Callable[[Callable[[sqlite3.Connection], Any]], Awaitable[Any]]


class JevFormatError(Exception):
    pass


@dataclass(frozen=True)
class NoulResult:
    p: float
    decision_id: int


@dataclass(frozen=True)
class ChoiceResult:
    label: str
    probabilities: dict[str, float]
    confidence: float
    decision_id: int


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise JevFormatError(f"{what} is not a number: {value!r}")
    return float(value)


class Jev:
    def __init__(
        self, gw: GatewayClient, conn: sqlite3.Connection, model: str = "jev-latest", db_run: DbRun | None = None
    ) -> None:
        self.gw = gw
        self.conn = conn
        self.model = model
        self.db_run = db_run

    async def noul(
        self, name: str, instructions: str, state: Any, subject: tuple[str, int]
    ) -> NoulResult:
        res = await self.ask_many({name: {"type": "noul", "instructions": instructions}}, state, subject)
        out = res[name]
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
        res = await self.ask_many({name: question}, state, subject)
        out = res[name]
        assert isinstance(out, ChoiceResult)
        return out

    async def ask_many(
        self, questions: dict[str, dict[str, Any]], state: Any, subject: tuple[str, int]
    ) -> dict[str, NoulResult | ChoiceResult]:
        body = {"model": self.model, "state": state, "questions": questions}
        resp = await self.gw.request(PROVIDER, "POST", PATH, json=body)
        try:
            answers = resp.json()["answers"]
        except (ValueError, KeyError, TypeError) as exc:
            raise JevFormatError("response has no answers object") from exc
        if not isinstance(answers, dict):
            raise JevFormatError("response answers is not an object")

        parsed: dict[str, tuple[dict[str, Any], float, float | None]] = {}
        for name, question in questions.items():
            answer = answers.get(name)
            if not isinstance(answer, dict):
                raise JevFormatError(f"no answer for question '{name}'")
            parsed[name] = (answer, *self._parse(name, question, answer))

        results: dict[str, NoulResult | ChoiceResult] = {}
        request_json = json.dumps(body)
        rows = [
            (name, subject[0], subject[1], request_json, json.dumps(parsed[name][0]), parsed[name][1], parsed[name][2])
            for name in questions
        ]

        def insert(conn: sqlite3.Connection) -> list[int]:
            return [
                int(
                    conn.execute(
                        "INSERT INTO decisions(kind, subject_type, subject_id, request_json, response_json, p, "
                        "confidence) VALUES(?,?,?,?,?,?,?)",
                        row,
                    ).lastrowid
                    or 0
                )
                for row in rows
            ]

        ids = await self.db_run(insert) if self.db_run is not None else insert(self.conn)
        for (name, question), decision_id in zip(questions.items(), ids, strict=True):
            answer, p, confidence = parsed[name]
            if question["type"] == "noul":
                results[name] = NoulResult(p=p, decision_id=decision_id)
            else:
                results[name] = ChoiceResult(
                    label=str(answer["choice"]),
                    probabilities={k: float(v) for k, v in answer["probabilities"].items()},
                    confidence=float(confidence if confidence is not None else 0.0),
                    decision_id=decision_id,
                )
        return results

    def _parse(
        self, name: str, question: dict[str, Any], answer: dict[str, Any]
    ) -> tuple[float, float | None]:
        kind = question["type"]
        if answer.get("type") != kind:
            raise JevFormatError(f"answer '{name}' has type {answer.get('type')!r}, expected {kind!r}")
        if kind == "noul":
            return _number(answer.get("noul"), f"{name}.noul"), None
        if kind == "choice":
            label = answer.get("choice")
            probs = answer.get("probabilities")
            if not isinstance(label, str) or not isinstance(probs, dict) or label not in probs:
                raise JevFormatError(f"answer '{name}' has no usable choice/probabilities")
            for k, v in probs.items():
                _number(v, f"{name}.probabilities.{k}")
            return float(probs[label]), _number(answer.get("confidence"), f"{name}.confidence")
        raise JevFormatError(f"unsupported question type '{kind}'")

    def record_action(self, decision_id: int, action: str) -> None:
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {ACTIONS}, got {action!r}")
        self.conn.execute("UPDATE decisions SET action=? WHERE id=?", (action, decision_id))
