import importlib.util
import sys
from pathlib import Path
from typing import Any

from ibid.gateway import GatewayError

SPEC = importlib.util.spec_from_file_location("smoke", Path(__file__).resolve().parent.parent / "scripts" / "smoke.py")
assert SPEC and SPEC.loader
smoke: Any = importlib.util.module_from_spec(SPEC)
sys.modules["smoke"] = smoke
SPEC.loader.exec_module(smoke)


def test_mask() -> None:
    assert smoke.mask("conn_abcdef123456") == "****3456"
    assert smoke.mask("ab") == "****"
    text = "see conn_abcdef123456 and 0123456789abcdef0123456789abcdef"
    assert smoke.mask_text(text, ["conn_abcdef123456"]) == "see ****3456 and ****cdef"


async def test_run_checks_table_masking_and_failures() -> None:
    cid = "conn_secretid_9999"

    async def good() -> str:
        return "3 agents"

    async def bad() -> str:
        raise GatewayError("box", 403, f"denied for {cid}")

    async def boom() -> str:
        raise RuntimeError("kaput")

    checks = [
        smoke.Check("ollama", "chat", good, required=True),
        smoke.Check("box", "list root", bad, required=True),
        smoke.Check("apify", "rag-web-browser", boom, required=False),
    ]
    results = await smoke.run_checks(checks, secrets=[cid])
    table = smoke.render(results)
    for header in ("provider", "check", "status", "ms", "note"):
        assert header in table
    assert cid not in table and "****9999" in table
    assert {r.provider: r.status for r in results} == {"ollama": "ok", "box": "FAIL", "apify": "FAIL"}
    summary = smoke.summarise(results)
    assert "box" in summary and "denied for ****9999" in summary and cid not in summary
    assert smoke.exit_code(results) == 1
    assert smoke.exit_code([r for r in results if r.provider == "apify"]) == 0
    assert smoke.exit_code([r for r in results if r.provider == "ollama"]) == 0


def test_cloudflare_challenge_detection() -> None:
    assert smoke.is_challenge(403, {"cf-mitigated": "challenge"}, "")
    assert smoke.is_challenge(503, {}, "<title>Just a moment...</title>")
    assert not smoke.is_challenge(200, {}, "{}")


class FakeGw:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, str]] = []
        self.fail_delete = False

    async def request(self, provider: str, method: str, path: str, **_: Any) -> Any:
        self.requests.append((provider, method, path))
        if self.fail_delete and path.endswith("/delete"):
            raise GatewayError(provider, 404, "no such route")
        return None


async def test_smoke_write_cleans_up_pinecone_and_reuses_one_box_file(tmp_path: Path) -> None:
    from ibid.providers.pinecone import Hit
    from tests.fakes import FakeBox, FakePinecone, make_ctx
    from ibid import db

    conn = db.connect(tmp_path / "x.db")
    ctx = make_ctx(conn, tmp_path)
    ctx.gw = FakeGw()  # type: ignore[assignment]
    ctx.pinecone = FakePinecone(hits=[Hit("smoke-1", 0.9)])  # type: ignore[assignment]
    box = FakeBox()
    ctx.box = box  # type: ignore[assignment]
    for _ in range(2):
        checks = [c for c in smoke.build_checks(ctx, None, True) if c.provider in ("pinecone", "box")]  # type: ignore[arg-type]
        results = await smoke.run_checks(checks)
        assert [r.status for r in results] == ["ok", "ok"], [r.error for r in results]
    assert len([f for f in box.files.values() if f["name"] == "ibid-smoke.md"]) == 1
    assert len(box.folders) == 2
    deletes = [r for r in ctx.gw.requests if r[2].endswith("/delete")]  # type: ignore[attr-defined]
    assert len(deletes) == 2 and "namespaces/smoke/" in deletes[0][2]

    ctx.gw.fail_delete = True  # type: ignore[attr-defined]
    results = await smoke.run_checks([c for c in smoke.build_checks(ctx, None, True) if c.provider == "pinecone"])  # type: ignore[arg-type]
    assert results[0].status == "ok" and "cleanup" in results[0].note
    conn.close()
