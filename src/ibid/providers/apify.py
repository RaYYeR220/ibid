import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from ibid.gateway import GatewayClient

PROVIDER = "apify"
TERMINAL = {"SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED"}


class ApifyRunFailed(Exception):
    def __init__(self, status: str, run_id: str) -> None:
        super().__init__(f"apify run {run_id} ended with status {status}")
        self.status = status
        self.run_id = run_id


class Apify:
    def __init__(
        self,
        gw: GatewayClient,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.gw = gw
        self.sleep = sleep

    async def run(
        self,
        actor: str,
        input: dict[str, Any],
        *,
        poll_s: float = 3.0,
        max_wait_s: float = 240.0,
    ) -> list[dict[str, Any]]:
        actor_id = actor.replace("/", "~")
        resp = await self.gw.request(PROVIDER, "POST", f"/v2/actors/{actor_id}/runs", json=input)
        data = resp.json()["data"]
        run_id = str(data["id"])
        status = str(data.get("status", ""))
        dataset_id = data.get("defaultDatasetId")
        waited = 0.0
        while status not in TERMINAL:
            if waited >= max_wait_s:
                raise ApifyRunFailed(status or "TIMED-OUT", run_id)
            await self.sleep(poll_s)
            waited += poll_s
            poll = await self.gw.request(PROVIDER, "GET", f"/v2/actor-runs/{run_id}")
            data = poll.json()["data"]
            status = str(data.get("status", ""))
            dataset_id = data.get("defaultDatasetId", dataset_id)
        if status != "SUCCEEDED":
            raise ApifyRunFailed(status, run_id)
        items = await self.gw.request(
            PROVIDER,
            "GET",
            f"/v2/datasets/{dataset_id}/items",
            params={"clean": "true", "format": "json"},
        )
        out = items.json()
        return out if isinstance(out, list) else []
