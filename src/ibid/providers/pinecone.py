import json
from dataclasses import dataclass, field
from typing import Any

from ibid.gateway import GatewayClient, GatewayDenied

PROVIDER = "pinecone"
API_VERSION = "2025-04"
VERSION_HEADER = {"X-Pinecone-API-Version": API_VERSION}
UPSERT_PATH = "/indexes/{index}/records/namespaces/{ns}/upsert"
SEARCH_PATH = "/indexes/{index}/records/namespaces/{ns}/search"
INDEXES_PATH = "/indexes"
CREATE_PATH = "/indexes/create-for-model"
EMBED_MODEL = "llama-text-embed-v2"
RERANK_MODEL = "bge-reranker-v2-m3"
CLOUD = "aws"
REGION = "us-east-1"
FIELDS = ["text", "story_id", "telling_id", "narrator_id", "family_id"]


class PineconeSetupError(Exception):
    pass


@dataclass(frozen=True)
class Hit:
    id: str
    score: float
    fields: dict[str, Any] = field(default_factory=dict)


class Pinecone:
    def __init__(self, gw: GatewayClient, index: str) -> None:
        self.gw = gw
        self.index = index

    async def ensure_index(self) -> None:
        resp = await self.gw.request(PROVIDER, "GET", INDEXES_PATH, headers=VERSION_HEADER)
        names = {i.get("name") for i in resp.json().get("indexes", []) if isinstance(i, dict)}
        if self.index in names:
            return
        body = {
            "name": self.index,
            "cloud": CLOUD,
            "region": REGION,
            "embed": {"model": EMBED_MODEL, "field_map": {"text": "text"}},
        }
        try:
            await self.gw.request(PROVIDER, "POST", CREATE_PATH, json=body, headers=VERSION_HEADER)
        except GatewayDenied as exc:
            raise PineconeSetupError(
                f"the gateway may not create indexes: create the index '{self.index}' in the "
                f"Pinecone console with integrated embedding {EMBED_MODEL}, field 'text'"
            ) from exc

    async def upsert(self, ns: str, records: list[dict[str, Any]]) -> None:
        if not records:
            return
        body = "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n"
        await self.gw.request(
            PROVIDER,
            "POST",
            UPSERT_PATH.format(index=self.index, ns=ns),
            content=body.encode("utf-8"),
            headers={**VERSION_HEADER, "Content-Type": "application/x-ndjson"},
        )

    async def search(
        self,
        ns: str,
        text: str,
        top_k: int = 5,
        filter: dict[str, Any] | None = None,
        rerank: bool = True,
    ) -> list[Hit]:
        query: dict[str, Any] = {"inputs": {"text": text}, "top_k": top_k}
        if filter:
            query["filter"] = filter
        body: dict[str, Any] = {"query": query, "fields": FIELDS}
        if rerank:
            # The reranker scores each query+telling pair within 1024 tokens; a long telling is cut at its end
            # rather than failing the whole search.
            body["rerank"] = {
                "model": RERANK_MODEL,
                "rank_fields": ["text"],
                "top_n": top_k,
                "parameters": {"truncate": "END"},
            }
        resp = await self.gw.request(
            PROVIDER,
            "POST",
            SEARCH_PATH.format(index=self.index, ns=ns),
            json=body,
            headers=VERSION_HEADER,
            idempotent=True,
        )
        hits = resp.json().get("result", {}).get("hits", [])
        return [
            Hit(id=str(h["_id"]), score=float(h.get("_score", 0.0)), fields=dict(h.get("fields") or {}))
            for h in hits
        ]
