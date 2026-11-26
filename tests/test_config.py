from pathlib import Path

import pytest

from ibid.config import Settings


def test_unprefixed_data_dir_env_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.delenv("IBID_DATA", raising=False)
    monkeypatch.delenv("IBID_DATA_DIR", raising=False)
    assert Settings().data_dir != tmp_path / "elsewhere"


def test_ibid_data_env_and_keyword(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IBID_DATA", str(tmp_path / "a"))
    assert Settings().data_dir == tmp_path / "a"
    assert Settings(data_dir=tmp_path / "b").data_dir == tmp_path / "b"
