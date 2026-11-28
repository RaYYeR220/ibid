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


def test_services_script_is_idempotent_and_runs_from_the_venv() -> None:
    text = (ROOT / "deploy" / "services.sh").read_text(encoding="utf-8")
    assert 'sprite-env services delete "$svc" >/dev/null 2>&1 || true' in text
    assert "grep -q" not in text and "uv run" not in text
    assert '.venv/bin/python' in text
    # sprite-env rejects the `--args=value` form; the value is passed as its own word (dash-led values parse fine).
    assert '--args "-m,uvicorn,ibid.server:app,--host,0.0.0.0,--port,8080"' in text and '--args "-m,ibid.worker"' in text
    assert "--args=" not in text and "--no-stream" in text


def test_setup_script_has_no_early_exit_pipe_and_writes_version() -> None:
    text = (ROOT / "deploy" / "setup_sprite.sh").read_text(encoding="utf-8")
    assert "| grep -q" not in text
    assert "IBID_VERSION" in text


def test_deploy_runs_init_before_the_services_start() -> None:
    text = (ROOT / "deploy" / "deploy.sh").read_text(encoding="utf-8")
    init = text.find("python -m ibid.cli init")
    services = text.find('"$HERE/services.sh" "$NAME"')
    assert 0 < init < services
    assert ". /data/ibid/ibid.env" in text
