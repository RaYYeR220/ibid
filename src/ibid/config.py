import json
import os
import secrets
from dataclasses import dataclass, field, fields
from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Models(BaseModel):
    brain: str = "glm-5.3-flash"
    # Sent as reasoning_effort on the brain's streamed turns ("" sends nothing). Measured live on 29 Nov 2026
    # through the gateway: first spoken word 0.44 s with "none" against 1.0-1.5 s with the model's default.
    brain_reasoning: str = "none"
    extract: str = "gpt-oss:120b"
    write: str = "kimi-k3"


class Thresholds(BaseModel):
    retell_auto: float = 0.85
    retell_ask: float = 0.50
    two_versions: float = 0.80
    route_confidence: float = 0.60
    verdict_supports: float = 0.70
    verdict_contradicts: float = 0.85
    privacy_hold: float = 0.50
    wrap_up: float = 0.75
    retell_candidate_min_score: float = 0.35
    retell_candidate_stories: int = 5
    identity_confirm: float = 0.85
    identity_wrong_number: float = 0.85
    identity_deny_max_confirm: float = 0.50
    identity_attempts: int = 3


def _default_data_dir() -> Path:
    sprite_dir = Path("/data/ibid")
    return sprite_dir if sprite_dir.is_dir() else Path("./.data")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="IBID_", env_nested_delimiter="__", populate_by_name=True)

    data_dir: Path = Field(default_factory=_default_data_dir, validation_alias=AliasChoices("IBID_DATA", "IBID_DATA_DIR"))
    sprite_url: str = ""
    models: Models = Models()
    thresholds: Thresholds = Thresholds()
    pinecone_index: str = "ibid-stories"
    connection_ids: dict[str, str] = {}
    voice_id: str = ""
    fly_org: str = ""
    trust_proxy_ip: bool = False
    # The one header the proxy in front of the app overwrites: Sprite-Client-IP on a Sprite URL,
    # Fly-Client-IP behind Fly's edge. Only this header is read, so a caller cannot pick another one.
    proxy_ip_header: str = "sprite-client-ip"


@lru_cache
def get_settings() -> Settings:
    return Settings()


@dataclass(frozen=True)
class Secrets:
    llm: str = field(repr=False)
    wake: str = field(repr=False)
    admin: str = field(repr=False)
    init: str = field(repr=False)


def _read_stored(path: Path) -> dict[str, str] | None:
    try:
        stored: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    return stored


def load_secrets(data_dir: Path) -> Secrets:
    """Ibid's own secrets, created on first use.

    The web process and the worker start together on first boot; the first one to create the file
    wins and the other reads the winner's values back, so both hold the same secrets."""
    path = data_dir / "secrets.json"
    names = [f.name for f in fields(Secrets)]
    stored = _read_stored(path)
    if stored is None:
        fresh = {n: secrets.token_urlsafe(32) for n in names}
        if _write_private(path, json.dumps(fresh), replace=False):
            return Secrets(**fresh)
        stored = _read_stored(path) or {}
    values = {n: stored.get(n) or secrets.token_urlsafe(32) for n in names}
    if values != {n: stored.get(n) for n in names}:
        _write_private(path, json.dumps(values))
    return Secrets(**values)


def _write_private(path: Path, content: str, replace: bool = True) -> bool:
    """Write content to path with mode 0600, atomically. With replace=False the file is only created:
    False when it already exists (nothing written)."""
    data_dir = path.parent
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        data_dir.chmod(0o700)
    except OSError:
        pass
    tmp = data_dir / f".{path.name}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if replace:
            os.replace(tmp, path)
        else:
            try:
                os.link(tmp, path)
            except FileExistsError:
                return False
            finally:
                tmp.unlink(missing_ok=True)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if os.name == "posix" and path.stat().st_mode & 0o777 != 0o600:
        raise RuntimeError(f"{path} must have mode 0600")
    return True
