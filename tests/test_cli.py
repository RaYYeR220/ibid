import json
import os
import stat
from pathlib import Path

import pytest

from ibid import calltoken, cli
from ibid.config import get_settings, load_secrets


def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data = tmp_path / "data"
    monkeypatch.setenv("IBID_DATA", str(data))
    monkeypatch.setenv("IBID_SPRITE_URL", "https://ibid-x.sprites.app")
    get_settings.cache_clear()
    return data


def test_cli_init_idempotent_and_prints_steps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _env(tmp_path, monkeypatch)
    try:
        assert cli.main(["init"]) == 0
        first = capsys.readouterr().out
        stored = json.loads((data / "secrets.json").read_text(encoding="utf-8"))
        assert (data / "ibid.db").exists()
        assert cli.main(["init"]) == 0
        capsys.readouterr()
        assert json.loads((data / "secrets.json").read_text(encoding="utf-8")) == stored
        el = calltoken.derive_key(stored["init"], calltoken.WEBHOOK_LABEL)
        assert f"Bearer {el}" in first
        assert "/hooks/el-init" in first and "https://ibid-x.sprites.app" in first
        assert str(data / "secrets.json") in first
        for secret in (stored["admin"], stored["init"], stored["llm"], stored["wake"]):
            assert secret not in first
        assert load_secrets(data).admin == stored["admin"]
        if os.name == "posix":
            assert stat.S_IMODE((data / "secrets.json").stat().st_mode) == 0o600
    finally:
        get_settings.cache_clear()


def test_cli_init_second_run_prints_no_secret(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _env(tmp_path, monkeypatch)
    try:
        cli.main(["init"])
        capsys.readouterr()
        stored = json.loads((data / "secrets.json").read_text(encoding="utf-8"))
        el = calltoken.derive_key(stored["init"], calltoken.WEBHOOK_LABEL)
        assert cli.main(["init"]) == 0
        second = capsys.readouterr().out
        assert el not in second and "Bearer <" in second and "Bearer " + el[:8] not in second
        assert "/api/setup/el-init-secret" in second
        assert cli.main(["init", "--show-el-init"]) == 0
        assert f"Bearer {el}" in capsys.readouterr().out
    finally:
        get_settings.cache_clear()


def test_cli_unknown_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["nope"]) == 2
