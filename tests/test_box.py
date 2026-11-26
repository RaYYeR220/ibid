import json

import httpx
import pytest
import respx

from ibid.gateway import GATEWAY_BASE, GatewayClient
from ibid.providers.box import Box, BoxConflict, BoxDownloadError

B = f"{GATEWAY_BASE}/box/bx1"
ENTRY = {"entries": [{"id": "9", "name": "c.md", "type": "file", "sha1": "abc", "etag": "3"}]}


@pytest.fixture
async def box():
    async with GatewayClient(ids={"box": "bx1"}) as gw:
        yield Box(gw)


@respx.mock
async def test_box_list_parses_sha1(box: Box) -> None:
    route = respx.get(f"{B}/2.0/folders/5/items").respond(
        200, json={"total_count": 1, **ENTRY}
    )
    items = await box.list_folder("5")
    assert items[0].sha1 == "abc" and items[0].etag == "3" and items[0].name == "c.md"
    assert route.calls[0].request.url.params["fields"] == "id,name,type,sha1,etag"


@respx.mock
async def test_box_list_paginates(box: Box) -> None:
    def page(request: httpx.Request) -> httpx.Response:
        off = int(request.url.params["offset"])
        e = [{"id": str(off), "name": f"n{off}", "type": "file"}]
        return httpx.Response(200, json={"total_count": 2, "entries": e})

    respx.get(f"{B}/2.0/folders/5/items").mock(side_effect=page)
    assert [i.id for i in await box.list_folder("5")] == ["0", "1"]


@respx.mock
async def test_box_upload_multipart_attributes_first(box: Box) -> None:
    route = respx.post(f"{B}/upload/files/content").respond(201, json=ENTRY)
    item = await box.upload("5", "c.md", b"hello")
    req = route.calls[0].request
    assert req.headers["content-type"].startswith("multipart/form-data; boundary=")
    body = req.content
    assert body.index(b'name="attributes"') < body.index(b'name="file"')
    assert b'{"name": "c.md", "parent": {"id": "5"}}' in body
    assert b"hello" in body
    assert item.id == "9"


@respx.mock
async def test_box_upload_version_sends_if_match(box: Box) -> None:
    route = respx.post(f"{B}/upload/files/9/content").respond(201, json=ENTRY)
    await box.upload_version("9", b"new", if_match_etag="3")
    req = route.calls[0].request
    assert req.headers["if-match"] == "3"
    assert req.content.index(b'name="attributes"') < req.content.index(b'name="file"')


@respx.mock
async def test_box_upload_version_412_raises_conflict(box: Box) -> None:
    respx.post(f"{B}/upload/files/9/content").respond(412, json={"message": "etag"})
    with pytest.raises(BoxConflict):
        await box.upload_version("9", b"new", if_match_etag="2")


@respx.mock
async def test_box_download_follows_signed_redirect_without_auth(box: Box) -> None:
    respx.get(f"{B}/2.0/files/9/content").respond(
        302, headers={"Location": "https://dl.boxcloud.com/signed?x=1"}
    )
    dl = respx.get("https://dl.boxcloud.com/signed?x=1").respond(200, content=b"bytes")
    assert await box.download("9") == b"bytes"
    assert "authorization" not in dl.calls[0].request.headers


@respx.mock
async def test_box_download_direct_body(box: Box) -> None:
    respx.get(f"{B}/2.0/files/9/content").respond(200, content=b"direct")
    assert await box.download("9") == b"direct"


@respx.mock
async def test_box_ensure_folder_existing_and_create(box: Box) -> None:
    respx.get(f"{B}/2.0/folders/0/items").respond(
        200, json={"entries": [{"id": "7", "name": "Ibid", "type": "folder"}]}
    )
    assert await box.ensure_folder("0", "Ibid") == "7"
    create = respx.post(f"{B}/2.0/folders").respond(201, json={"id": "8"})
    assert await box.ensure_folder("0", "Other") == "8"
    assert json.loads(create.calls[0].request.content) == {"name": "Other", "parent": {"id": "0"}}


@respx.mock
async def test_box_ensure_folder_409_relists(box: Box) -> None:
    calls = {"n": 0}

    def listing(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        e = [] if calls["n"] == 1 else [{"id": "7", "name": "Ibid", "type": "folder"}]
        return httpx.Response(200, json={"entries": e})

    respx.get(f"{B}/2.0/folders/0/items").mock(side_effect=listing)
    respx.post(f"{B}/2.0/folders").respond(409, json={"message": "conflict"})
    assert await box.ensure_folder("0", "Ibid") == "7"


@respx.mock
@pytest.mark.parametrize("loc", ["http://dl.boxcloud.com/signed", "ftp://x/y"])
async def test_box_download_rejects_non_https_redirect(box: Box, loc: str) -> None:
    respx.get(f"{B}/2.0/files/9/content").respond(302, headers={"Location": loc})
    with pytest.raises(BoxDownloadError):
        await box.download("9")


@respx.mock
async def test_box_download_rejects_relative_redirect(box: Box) -> None:
    respx.get(f"{B}/2.0/files/9/content").respond(302, headers={"Location": "/signed?x=1"})
    with pytest.raises(BoxDownloadError):
        await box.download("9")


@respx.mock
async def test_box_download_wraps_signed_fetch_errors(box: Box) -> None:
    respx.get(f"{B}/2.0/files/9/content").respond(302, headers={"Location": "https://dl.boxcloud.com/s"})
    respx.get("https://dl.boxcloud.com/s").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(BoxDownloadError):
        await box.download("9")


@respx.mock
async def test_box_upload_version_without_name_does_not_rename(box: Box) -> None:
    route = respx.post(f"{B}/upload/files/9/content").respond(201, json=ENTRY)
    await box.upload_version("9", b"new")
    body = route.calls[0].request.content
    CRLF = b"\r\n"
    _, _, rest = body.partition(b'name="attributes"' + CRLF + CRLF)
    assert rest.split(CRLF, 1)[0] == b"{}"
