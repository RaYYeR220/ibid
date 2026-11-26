import json
import os
import stat
from pathlib import Path

import pytest

from ibid import calltoken, cli
from ibid.config import get_settings, load_secrets


def test_cli_init_idempotent_and_prints_steps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    monkeypatch.setenv("IBID_DATA", str(data))
    monkeypatch.setenv("IBID_SPRITE_URL", "https://ibid-x.sprites.app")
    get_settings.cache_clear()
    try:
        assert cli.main(["init"]) == 0
        first = capsys.readouterr().out
        stored = json.loads((data / "secrets.json").read_text(encoding="utf-8"))
        assert (data / "ibid.db").exists()
        assert cli.main(["init"]) == 0
        second = capsys.readouterr().out
        assert json.loads((data / "secrets.json").read_text(encoding="utf-8")) == stored
        el = calltoken.derive_key(stored["init"], calltoken.WEBHOOK_LABEL)
        for out in (first, second):
            assert f"Bearer {el}" in out
            assert "/hooks/el-init" in out and "https://ibid-x.sprites.app" in out
            assert str(data / "secrets.json") in out
            for secret in (stored["admin"], stored["init"], stored["llm"], stored["wake"]):
                assert secret not in out
        assert load_secrets(data).admin == stored["admin"]
        if os.name == "posix":
            assert stat.S_IMODE((data / "secrets.json").stat().st_mode) == 0o600
    finally:
        get_settings.cache_clear()


def test_cli_unknown_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["nope"]) == 2
