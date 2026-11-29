"""Runtime configuration.

Everything is read from the environment. This process never holds a provider
API key: the Sprites connector gateway stores the credential and attaches it
to outbound requests, so the only provider-related values here are connector
IDs and model names.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

try:  # optional, only used for local development
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover - dotenv is not required in the Sprite
    pass


def _str(key: str, default: str = "") -> str:
    return (os.getenv(key) or default).strip()


def _int(key: str, default: int) -> int:
    try:
        return int(_str(key) or default)
    except ValueError:
        return default


def _float(key: str, default: float) -> float:
    try:
        return float(_str(key) or default)
    except ValueError:
        return default


def _bool(key: str, default: bool = False) -> bool:
    raw = _str(key).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _csv(key: str, default: str = "") -> list[str]:
    return [part.strip() for part in _str(key, default).split(",") if part.strip()]


@dataclass(frozen=True)
class Settings:
    # --- Sprites gateway -----------------------------------------------------
    gateway: str = field(default_factory=lambda: _str("SPRITE_GATEWAY", "https://api.sprites.dev/v1/gateway").rstrip("/"))
    ollama_connection_id: str = field(default_factory=lambda: _str("OLLAMA_CONNECTION_ID"))
    apify_connection_id: str = field(default_factory=lambda: _str("APIFY_CONNECTION_ID"))
    ollama_provider: str = field(default_factory=lambda: _str("OLLAMA_PROVIDER"))
    apify_provider: str = field(default_factory=lambda: _str("APIFY_PROVIDER"))

    # --- Models --------------------------------------------------------------
    chat_model: str = field(default_factory=lambda: _str("OLLAMA_CHAT_MODEL", "qwen3:32b"))
    embed_model: str = field(default_factory=lambda: _str("OLLAMA_EMBED_MODEL", "embeddinggemma:300m"))

    # --- Apify ---------------------------------------------------------------
    comments_actor: str = field(default_factory=lambda: _str("APIFY_COMMENTS_ACTOR", "apidojo~tweet-scraper"))
    topposts_actor: str = field(default_factory=lambda: _str("APIFY_TOPPOSTS_ACTOR", "apidojo~tweet-scraper"))
    apify_run_timeout: int = field(default_factory=lambda: _int("APIFY_RUN_TIMEOUT", 240))

    # --- Subject of study ----------------------------------------------------
    own_channels: list[str] = field(default_factory=lambda: _csv("OWN_CHANNELS"))
    rival_channels: list[str] = field(default_factory=lambda: _csv("RIVAL_CHANNELS"))
    niche: str = field(default_factory=lambda: _str("NICHE", "your niche"))

    # --- Behaviour -----------------------------------------------------------
    owner_token: str = field(default_factory=lambda: _str("AGENT_OWNER_TOKEN", "change-me-before-deploy"))
    cluster_threshold: float = field(default_factory=lambda: _float("CLUSTER_THRESHOLD", 0.72))
    min_cluster_size: int = field(default_factory=lambda: _int("MIN_CLUSTER_SIZE", 2))
    max_labelled_clusters: int = field(default_factory=lambda: _int("MAX_LABELLED_CLUSTERS", 12))
    mock_scrape: bool = field(default_factory=lambda: _bool("MOCK_SCRAPE", False))

    # --- public try-it ------------------------------------------------------
    public_try: bool = field(default_factory=lambda: _bool("PUBLIC_TRY_ENABLED", True))
    try_per_ip_per_hour: int = field(default_factory=lambda: _int("TRY_PER_IP_PER_HOUR", 6))
    try_global_per_hour: int = field(default_factory=lambda: _int("TRY_GLOBAL_PER_HOUR", 60))
    try_global_per_day: int = field(default_factory=lambda: _int("TRY_GLOBAL_PER_DAY", 300))
    cors_origins: list[str] = field(default_factory=lambda: _csv("CORS_ORIGINS"))
    mock_llm: bool = field(default_factory=lambda: _bool("MOCK_LLM", False))

    # --- Paths ---------------------------------------------------------------
    data_dir: Path = field(default_factory=lambda: Path(_str("DATA_DIR", "./data")).expanduser())
    log_level: str = field(default_factory=lambda: _str("LOG_LEVEL", "INFO").upper())

    @property
    def db_path(self) -> Path:
        return self.data_dir / "agent.db"

    @property
    def connector_cache(self) -> Path:
        return self.data_dir / "connectors.json"

    @property
    def gateway_list_url(self) -> str:
        return f"{self.gateway}/list"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_dirs()
    return settings
