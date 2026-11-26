import json
import os
import secrets
from dataclasses import dataclass, fields
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict


class Models(BaseModel):
    brain: str = "glm-5.3-flash"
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


def _default_data_dir() -> Path:
    sprite_dir = Path("/data/ibid")
    return sprite_dir if sprite_dir.is_dir() else Path("./.data")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="IBID_", env_nested_delimiter="__")

    data_dir: Path = _default_data_dir()
    sprite_url: str = ""
    models: Models = Models()
    thresholds: Thresholds = Thresholds()
    pinecone_index: str = "ibid-stories"
    connection_ids: dict[str, str] = {}


@lru_cache
def get_settings() -> Settings:
    return Settings()


@dataclass(frozen=True)
class Secrets:
    llm: str
    wake: str
    admin: str
    init: str


def load_secrets(data_dir: Path) -> Secrets:
    path = data_dir / "secrets.json"
    stored: dict[str, str] = {}
    if path.exists():
        stored = json.loads(path.read_text(encoding="utf-8"))
    names = [f.name for f in fields(Secrets)]
    values = {n: stored.get(n) or secrets.token_urlsafe(32) for n in names}
    if values != {n: stored.get(n) for n in names}:
        _write_private(path, json.dumps(values))
    return Secrets(**values)


def _write_private(path: Path, content: str) -> None:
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
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if os.name == "posix" and path.stat().st_mode & 0o777 != 0o600:
        raise RuntimeError(f"{path} must have mode 0600")
