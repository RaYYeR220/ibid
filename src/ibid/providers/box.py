import json
import uuid
from urllib.parse import urlsplit
from dataclasses import dataclass
from typing import Any

import httpx

from ibid.gateway import GatewayClient, GatewayError

PROVIDER = "box"
FOLDER_ITEMS_PATH = "/2.0/folders/{id}/items"
FOLDERS_PATH = "/2.0/folders"
FILE_CONTENT_PATH = "/2.0/files/{id}/content"
UPLOAD_PATH = "/upload/files/content"
UPLOAD_VERSION_PATH = "/upload/files/{id}/content"
ITEM_FIELDS = "id,name,type,sha1,etag"
PAGE_LIMIT = 1000
REDIRECTS = (301, 302, 303, 307, 308)


class BoxConflict(Exception):
    pass


class BoxDownloadError(Exception):
    pass


@dataclass(frozen=True)
class BoxItem:
    id: str
    name: str
    type: str
    sha1: str | None = None
    etag: str | None = None


def _item(raw: dict[str, Any]) -> BoxItem:
    return BoxItem(
        id=str(raw["id"]),
        name=str(raw.get("name", "")),
        type=str(raw.get("type", "")),
        sha1=raw.get("sha1"),
        etag=raw.get("etag"),
    )


def build_multipart(attributes: dict[str, Any], name: str | None, data: bytes) -> tuple[bytes, str]:
    boundary = f"ibid{uuid.uuid4().hex}"
    attrs = json.dumps(attributes).encode("utf-8")
    quoted = (name or "file").replace("\\", "\\\\").replace('"', '\\"')
    parts = [
        f"--{boundary}".encode(),
        b'Content-Disposition: form-data; name="attributes"',
        b"",
        attrs,
        f"--{boundary}".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{quoted}"'.encode("utf-8"),
        b"Content-Type: application/octet-stream",
        b"",
        data,
        f"--{boundary}--".encode(),
        b"",
    ]
    return b"\r\n".join(parts), f"multipart/form-data; boundary={boundary}"


class Box:
    def __init__(self, gw: GatewayClient) -> None:
        self.gw = gw

    async def list_folder(self, folder_id: str) -> list[BoxItem]:
        items: list[BoxItem] = []
        offset = 0
        while True:
            resp = await self.gw.request(
                PROVIDER,
                "GET",
                FOLDER_ITEMS_PATH.format(id=folder_id),
                params={"fields": ITEM_FIELDS, "limit": PAGE_LIMIT, "offset": offset},
            )
            body = resp.json()
            entries = body.get("entries", [])
            items.extend(_item(e) for e in entries)
            total = body.get("total_count")
            offset += len(entries)
            if not entries or not isinstance(total, int) or offset >= total:
                return items

    async def _find_folder(self, parent_id: str, name: str) -> str | None:
        for item in await self.list_folder(parent_id):
            if item.type == "folder" and item.name == name:
                return item.id
        return None

    async def ensure_folder(self, parent_id: str, name: str) -> str:
        found = await self._find_folder(parent_id, name)
        if found:
            return found
        try:
            resp = await self.gw.request(
                PROVIDER, "POST", FOLDERS_PATH, json={"name": name, "parent": {"id": parent_id}}
            )
        except GatewayError as exc:
            if exc.status != 409:
                raise
            existing = await self._find_folder(parent_id, name)
            if existing:
                return existing
            raise
        return str(resp.json()["id"])

    async def download(self, file_id: str) -> bytes:
        resp = await self.gw.request(PROVIDER, "GET", FILE_CONTENT_PATH.format(id=file_id))
        location = resp.headers.get("location")
        if resp.status_code in REDIRECTS and location:
            if urlsplit(location).scheme != "https" or not urlsplit(location).netloc:
                raise BoxDownloadError(
                    f"refusing non-https or relative download redirect for file {file_id}"
                )
            try:
                async with httpx.AsyncClient(timeout=60.0) as plain:
                    got = await plain.get(location)
                got.raise_for_status()
            except httpx.HTTPError as exc:
                raise BoxDownloadError(
                    f"signed download for file {file_id} failed: {type(exc).__name__}"
                ) from exc
            return got.content
        return resp.content

    async def upload(self, folder_id: str, name: str, data: bytes) -> BoxItem:
        body, ctype = build_multipart({"name": name, "parent": {"id": folder_id}}, name, data)
        resp = await self.gw.request(
            PROVIDER, "POST", UPLOAD_PATH, content=body, headers={"Content-Type": ctype}
        )
        return _item(resp.json()["entries"][0])

    async def upload_version(
        self, file_id: str, data: bytes, if_match_etag: str | None = None, name: str | None = None
    ) -> BoxItem:
        body, ctype = build_multipart({"name": name} if name else {}, name, data)
        headers = {"Content-Type": ctype}
        if if_match_etag:
            headers["If-Match"] = if_match_etag
        try:
            resp = await self.gw.request(
                PROVIDER, "POST", UPLOAD_VERSION_PATH.format(id=file_id), content=body, headers=headers
            )
        except GatewayError as exc:
            if exc.status == 412:
                raise BoxConflict(f"file {file_id} changed since etag {if_match_etag}") from exc
            raise
        return _item(resp.json()["entries"][0])
