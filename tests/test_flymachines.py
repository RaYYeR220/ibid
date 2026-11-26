import json

import pytest
import respx

from ibid.gateway import GATEWAY_BASE, GatewayClient, GatewayError
from ibid.providers.flymachines import FlyMachines

F = f"{GATEWAY_BASE}/flymachines/fm1"
URL = "https://ibid.example/wake"
CMD = ["-fsS", "-X", "POST", URL, "-H", "Authorization: Bearer s3cret"]


@pytest.fixture
async def fly():
    async with GatewayClient(ids={"flymachines": "fm1"}) as gw:
        yield FlyMachines(gw)


def machine(cmd: list[str], schedule: str = "hourly", mid: str = "m1") -> dict:
    return {
        "id": mid,
        "config": {
            "metadata": {"ibid": "waker"},
            "schedule": schedule,
            "init": {"cmd": cmd},
        },
    }


@respx.mock
async def test_waker_machine_config(fly: FlyMachines) -> None:
    respx.post(f"{F}/v1/apps").respond(201, json={})
    respx.get(f"{F}/v1/apps/ibid-app/machines").respond(200, json=[])
    create = respx.post(f"{F}/v1/apps/ibid-app/machines").respond(200, json={"id": "m7"})
    assert await fly.ensure_waker("ibid-app", "personal", URL, "s3cret") == "m7"
    body = json.loads(create.calls[0].request.content)
    cfg = body["config"]
    assert body["name"] == "ibid-waker"
    assert cfg["schedule"] == "hourly"
    assert cfg["image"].startswith("curlimages/curl")
    assert URL in cfg["init"]["cmd"] and "Authorization: Bearer s3cret" in cfg["init"]["cmd"]
    assert cfg["init"]["entrypoint"] == ["curl"]
    assert cfg["metadata"] == {"ibid": "waker"} and cfg["restart"] == {"policy": "no"}
    assert cfg["guest"] == {"cpu_kind": "shared", "cpus": 1, "memory_mb": 256}


@respx.mock
async def test_waker_idempotent(fly: FlyMachines) -> None:
    app = respx.post(f"{F}/v1/apps").respond(422, json={"error": "app already exists"})
    respx.get(f"{F}/v1/apps/ibid-app/machines").respond(200, json=[machine(CMD)])
    writes = respx.post(f"{F}/v1/apps/ibid-app/machines")
    update = respx.post(f"{F}/v1/apps/ibid-app/machines/m1")
    assert await fly.ensure_waker("ibid-app", "personal", URL, "s3cret") == "m1"
    assert app.called and not writes.called and not update.called


@respx.mock
async def test_waker_updates_when_cmd_changed(fly: FlyMachines) -> None:
    respx.post(f"{F}/v1/apps").respond(409, json={"error": "already exists"})
    stale = machine(["-fsS", "-X", "POST", URL, "-H", "Authorization: Bearer old"])
    other = {"id": "m0", "config": {"metadata": {}}}
    respx.get(f"{F}/v1/apps/ibid-app/machines").respond(200, json=[other, stale])
    update = respx.post(f"{F}/v1/apps/ibid-app/machines/m1").respond(200, json={"id": "m1"})
    assert await fly.ensure_waker("ibid-app", "personal", URL, "s3cret") == "m1"
    assert json.loads(update.calls[0].request.content)["config"]["init"]["cmd"] == CMD


@respx.mock
async def test_waker_updates_when_schedule_changed(fly: FlyMachines) -> None:
    respx.post(f"{F}/v1/apps").respond(201, json={})
    respx.get(f"{F}/v1/apps/ibid-app/machines").respond(200, json=[machine(CMD, "daily")])
    update = respx.post(f"{F}/v1/apps/ibid-app/machines/m1").respond(200, json={"id": "m1"})
    await fly.ensure_waker("ibid-app", "personal", URL, "s3cret")
    assert json.loads(update.calls[0].request.content)["config"]["schedule"] == "hourly"


@respx.mock
async def test_app_other_errors_propagate(fly: FlyMachines) -> None:
    respx.post(f"{F}/v1/apps").respond(422, json={"error": "invalid org"})
    with pytest.raises(GatewayError):
        await fly.ensure_waker("ibid-app", "nope", URL, "s3cret")


@respx.mock
async def test_waker_error_message_redacts_secret(fly: FlyMachines) -> None:
    respx.post(f"{F}/v1/apps").respond(201, json={})
    respx.get(f"{F}/v1/apps/ibid-app/machines").respond(200, json=[])
    respx.post(f"{F}/v1/apps/ibid-app/machines").respond(
        422, json={"error": f"bad config: {CMD}"}
    )
    with pytest.raises(GatewayError) as info:
        await fly.ensure_waker("ibid-app", "personal", URL, "s3cret")
    assert "s3cret" not in str(info.value) and "s3cret" not in info.value.message
    assert "***" in info.value.message and info.value.status == 422
    assert info.value.provider == "flymachines"
