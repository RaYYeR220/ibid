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


def _families(data: Path) -> list[dict[str, object]]:
    import sqlite3

    conn = sqlite3.connect(data / "ibid.db")
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM families ORDER BY id")]
    finally:
        conn.close()


def test_cli_init_creates_the_guestbook_family_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _env(tmp_path, monkeypatch)
    try:
        assert cli.main(["init"]) == 0
        first = capsys.readouterr().out
        assert cli.main(["init"]) == 0
        second = capsys.readouterr().out
        [row] = _families(data)
        assert (row["slug"], row["name"], row["public"], row["pinecone_ns"]) == ("guestbook", "Guestbook", 1, "guestbook")
        assert row["label"] == cli.GUESTBOOK_LABEL and row["box_folder_id"] is None
        for out in (first, second):
            assert "family add guestbook" in out and "--create-box-folder" in out
        assert cli.main(["init", "--box-folder", "555"]) == 0
        assert _families(data)[0]["box_folder_id"] == "555"
        capsys.readouterr()
        assert cli.main(["init"]) == 0
        assert "Box folder 555" in capsys.readouterr().out
    finally:
        get_settings.cache_clear()


def test_cli_family_add_is_idempotent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _env(tmp_path, monkeypatch)
    try:
        args = ["family", "add", "hallorans", "Halloran", "--public", "--label", "Fictional demo", "--box-folder", "123"]
        assert cli.main(args) == 0
        assert cli.main(args) == 0
        [row] = _families(data)
        assert (row["slug"], row["name"], row["public"], row["label"]) == ("hallorans", "Halloran", 1, "Fictional demo")
        assert (row["pinecone_ns"], row["box_folder_id"]) == ("hallorans", "123")
        assert cli.main(["family", "add", "hallorans", "Halloran", "--box-folder", "456"]) == 1
        assert "already has Box folder 123" in capsys.readouterr().err
        assert _families(data)[0]["box_folder_id"] == "123"
        assert cli.main(["family", "add", "smiths", "Smith"]) == 0
        smiths = _families(data)[1]
        assert (smiths["public"], smiths["pinecone_ns"], smiths["box_folder_id"]) == (0, "smiths", None)
        capsys.readouterr()
        assert cli.main(["family", "list"]) == 0
        listed = capsys.readouterr().out
        assert "hallorans" in listed and "smiths" in listed and "123" in listed
    finally:
        get_settings.cache_clear()


def test_cli_family_add_creates_the_box_folder_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _env(tmp_path, monkeypatch)
    made: list[str] = []

    async def fake_folder(settings: object, conn: object, name: str) -> str:
        made.append(name)
        return "999"

    monkeypatch.setattr(cli, "create_box_folder", fake_folder)
    try:
        assert cli.main(["family", "add", "guestbook", "Guestbook", "--public", "--create-box-folder"]) == 0
        assert cli.main(["family", "add", "guestbook", "Guestbook", "--public", "--create-box-folder"]) == 0
        assert made == ["Ibid — Guestbook"]
        assert _families(data)[0]["box_folder_id"] == "999"
    finally:
        get_settings.cache_clear()


def test_cli_family_add_sets_the_home(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _env(tmp_path, monkeypatch)
    try:
        args = ["family", "add", "hallorans", "Halloran", "--home", "  Stroudsburg ,Pennsylvania "]
        assert cli.main(args) == 0
        assert cli.main(args) == 0
        [row] = _families(data)
        assert row["home_place"] == "Stroudsburg, Pennsylvania"
        assert "home Stroudsburg, Pennsylvania" in capsys.readouterr().out
        assert cli.main(["family", "add", "hallorans", "Halloran"]) == 0
        assert _families(data)[0]["home_place"] == "Stroudsburg, Pennsylvania"
        assert cli.main(["family", "add", "hallorans", "Halloran", "--home", "Scranton, PA"]) == 0
        assert _families(data)[0]["home_place"] == "Scranton, PA"
        assert cli.main(["family", "add", "smiths", "Smith"]) == 0
        assert _families(data)[1]["home_place"] is None
        assert "home not set" in capsys.readouterr().out
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    "args",
    [
        ["family", "add", "Bad Slug", "X"],
        ["family", "add", "ok", ""],
        ["family", "add", "ok", "X", "--box-folder", "1", "--create-box-folder"],
        ["family", "add", "ok", "X", "--box-folder", "abc/../1"],
        ["family", "add", "ok", "X", "--home", ""],
        ["family", "add", "ok", "X", "--home", "12 Main Street, Stroudsburg"],
        ["family", "add", "guestbook", "Guestbook", "--home", "Stroudsburg, Pennsylvania"],
        ["family"],
    ],
)
def test_cli_family_add_rejects_bad_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    data = _env(tmp_path, monkeypatch)
    try:
        assert cli.main(args) == 2
        assert not (data / "ibid.db").exists() or _families(data) == []
    finally:
        get_settings.cache_clear()
