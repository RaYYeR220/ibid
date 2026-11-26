import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _bash_works() -> bool:
    if shutil.which("bash") is None:
        return False
    return subprocess.run(["bash", "-c", "true"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _bash_works(), reason="bash missing")
@pytest.mark.parametrize("name", ["setup_sprite.sh", "deploy.sh", "services.sh"])
def test_deploy_scripts_parse(name: str) -> None:
    script = ROOT / "deploy" / name
    assert script.exists()
    result = subprocess.run(["bash", "-n", script.as_posix()], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    text = script.read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env bash") and "set -euo pipefail" in text
    assert "\r" not in text


def test_runbook_exists_without_secrets() -> None:
    text = (ROOT / "deploy" / "README.md").read_text(encoding="utf-8")
    assert "Bearer <" in text
