import json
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
        data_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(values), encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
    return Secrets(**values)
