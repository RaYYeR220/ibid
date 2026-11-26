from typing import Any

import httpx

from ibid.gateway import GatewayClient, GatewayError

FLY_PROVIDER = "flymachines"
APPS_PATH = "/v1/apps"
MACHINES_PATH = "/v1/apps/{app}/machines"
MACHINE_PATH = "/v1/apps/{app}/machines/{id}"
WAKER_NAME = "ibid-waker"
WAKER_IMAGE = "curlimages/curl:latest"
EXISTS_STATUSES = (409, 422)


def waker_cmd(url: str, secret: str) -> list[str]:
    return ["-fsS", "-X", "POST", url, "-H", f"Authorization: Bearer {secret}"]


def waker_config(url: str, secret: str, schedule: str) -> dict[str, Any]:
    return {
        "image": WAKER_IMAGE,
        "schedule": schedule,
        "init": {"entrypoint": ["curl"], "cmd": waker_cmd(url, secret)},
        "restart": {"policy": "no"},
        "guest": {"cpu_kind": "shared", "cpus": 1, "memory_mb": 256},
        "metadata": {"ibid": "waker"},
    }


class FlyMachines:
    def __init__(self, gw: GatewayClient) -> None:
        self.gw = gw

    async def _ensure_app(self, app: str, org_slug: str) -> None:
        try:
            await self.gw.request(
                FLY_PROVIDER, "POST", APPS_PATH, json={"app_name": app, "org_slug": org_slug}
            )
        except GatewayError as exc:
            if exc.status in EXISTS_STATUSES and "exist" in exc.message.lower():
                return
            raise

    async def _write(
        self, secret: str, method: str, path: str, body: dict[str, Any]
    ) -> httpx.Response:
        try:
            return await self.gw.request(FLY_PROVIDER, method, path, json=body)
        except GatewayError as exc:
            if not secret or secret not in exc.message:
                raise
            raise type(exc)(exc.provider, exc.status, exc.message.replace(secret, "***")) from None

    async def ensure_waker(
        self, app: str, org_slug: str, url: str, secret: str, schedule: str = "hourly"
    ) -> str:
        await self._ensure_app(app, org_slug)
        resp = await self.gw.request(FLY_PROVIDER, "GET", MACHINES_PATH.format(app=app))
        config = waker_config(url, secret, schedule)
        for m in resp.json():
            mc = m.get("config") or {}
            if (mc.get("metadata") or {}).get("ibid") != "waker":
                continue
            same = (mc.get("init") or {}).get("cmd") == config["init"]["cmd"] and mc.get(
                "schedule"
            ) == schedule
            if not same:
                await self._write(
                    secret, "POST", MACHINE_PATH.format(app=app, id=m["id"]), {"config": config}
                )
            return str(m["id"])
        created = await self._write(
            secret,
            "POST",
            MACHINES_PATH.format(app=app),
            {"name": WAKER_NAME, "config": config},
        )
        return str(created.json()["id"])
