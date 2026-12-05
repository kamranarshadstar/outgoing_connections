"""Tiny env-var config helpers."""
from __future__ import annotations

import os


def env_str(name: str, default: str | None = None, *, required: bool = False) -> str | None:
    value = os.environ.get(name)
    if value is None or value == "":
        if required and default is None:
            raise RuntimeError(f"missing required environment variable {name}")
        return default
    return value


def env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    return int(value) if value not in (None, "") else default


def env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    return float(value) if value not in (None, "") else default


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value in (None, ""):
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def database_dsn() -> str:
    """Build a libpq DSN from DATABASE_URL or the POSTGRES_* variables."""
    url = env_str("DATABASE_URL")
    if url:
        return url
    from urllib.parse import quote

    user = quote(env_str("POSTGRES_USER", required=True), safe="")
    password = quote(env_str("POSTGRES_PASSWORD", required=True), safe="")
    host = env_str("POSTGRES_HOST", "master-db")
    port = env_int("POSTGRES_PORT", 5432)
    db = env_str("POSTGRES_DB", "master_db")
    return f"postgresql://{user}:{password}@{host}:{port}/{db}?application_name={env_str('SERVICE_NAME', 'routing')}"


def redis_url() -> str:
    url = env_str("REDIS_URL")
    if url:
        return url
    from urllib.parse import quote

    password = env_str("REDIS_PASSWORD", "")
    auth = f":{quote(password, safe='')}@" if password else ""
    return f"redis://{auth}{env_str('REDIS_HOST', 'broker')}:{env_int('REDIS_PORT', 6379)}/0"
