import json
import sqlite3

import pytest

from ibid.gateway import GatewayError
from ibid.providers.box import BoxConflict
from ibid.providers.ollama import LLMFormatError
from ibid.providers.pinecone import Hit
from tests.fakes import FakeBox, FakeJev, FakeOllama, FakePinecone


async def test_fakebox_upload_name_clash_raises_409() -> None:
    box = FakeBox()
    await box.upload("0", "a.txt", b"x")
    with pytest.raises(GatewayError) as exc:
        await box.upload("0", "a.txt", b"y")
    assert exc.value.status == 409
    assert len(box.files) == 1


async def test_fakebox_upload_version_skips_empty_etag() -> None:
    box = FakeBox()
    item = await box.upload("0", "a.txt", b"x")
    await box.upload_version(item.id, b"y", if_match_etag="")
    await box.upload_version(item.id, b"z", if_match_etag=None)
    with pytest.raises(BoxConflict):
        await box.upload_version(item.id, b"w", if_match_etag="1")


async def test_fakeollama_bad_reply_raises_llmformaterror() -> None:
    with pytest.raises(LLMFormatError) as exc:
        await FakeOllama(["not json at all"]).chat_json([], "m", list[int])
    assert exc.value.raw == "not json at all"
    assert await FakeOllama(["noise [1, 2] tail"]).chat_json([], "m", list[int]) == [1, 2]


async def test_fakejev_request_json_matches_real_shape(conn: sqlite3.Connection) -> None:
    jev = FakeJev(conn, {"q": 0.7})
    await jev.noul("q", "ins", {"a": 1}, ("call", 1))
    body = json.loads(conn.execute("SELECT request_json FROM decisions").fetchone()[0])
    assert set(body) == {"model", "state", "questions"}
    assert body["state"] == {"a": 1}
    assert body["questions"]["q"]["type"] == "noul"


async def test_fakepinecone_honours_namespace() -> None:
    pc = FakePinecone([Hit("d", 0.5, {})], by_ns={"a": [Hit("a1", 0.9, {})]})
    assert [h.id for h in await pc.search("a", "q")] == ["a1"]
    assert [h.id for h in await pc.search("b", "q")] == ["d"]
