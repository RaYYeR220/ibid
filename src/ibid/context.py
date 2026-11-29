import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

from ibid import sprite
from ibid.config import Secrets, Settings, Thresholds
from ibid.dbwriter import Writer
from ibid.gateway import GatewayClient
from ibid.providers.apify import Apify
from ibid.providers.box import Box
from ibid.providers.elevenlabs import ElevenLabs
from ibid.providers.flymachines import FlyMachines
from ibid.providers.jev import Jev
from ibid.providers.ollama import Ollama
from ibid.providers.pinecone import Pinecone
from ibid.sources import SourceDeps


def utcnow() -> datetime:
    return datetime.now(UTC)


async def take_checkpoint(comment: str) -> str | None:
    return await sprite.checkpoint(comment)


@dataclass
class Ctx:
    conn: sqlite3.Connection
    settings: Settings
    gw: GatewayClient | None
    ollama: Ollama
    jev: Jev
    pinecone: Pinecone
    box: Box
    apify: Apify | None
    elevenlabs: ElevenLabs
    source_deps: SourceDeps
    thresholds: Thresholds
    data_dir: Path
    secrets: Secrets = field(repr=False)
    clock: Callable[[], datetime] = utcnow
    checkpoint: Callable[[str], Awaitable[str | None]] = take_checkpoint
    writer: Writer | None = None
    fly: FlyMachines | None = None


def build_ctx(
    settings: Settings,
    conn: sqlite3.Connection,
    gw: GatewayClient,
    http: httpx.AsyncClient,
    secrets: Secrets,
) -> Ctx:
    apify = Apify(gw)
    return Ctx(
        conn=conn,
        settings=settings,
        gw=gw,
        ollama=Ollama(gw, {settings.models.brain: settings.models.brain_reasoning}),
        jev=Jev(gw, conn),
        pinecone=Pinecone(gw, settings.pinecone_index),
        box=Box(gw),
        apify=apify,
        elevenlabs=ElevenLabs(gw),
        source_deps=SourceDeps(http=http, apify=apify),
        thresholds=settings.thresholds,
        data_dir=settings.data_dir,
        secrets=secrets,
        fly=FlyMachines(gw),
    )
