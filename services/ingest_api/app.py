"""Ingest Endpoint (ingest-api).

Validates Host Collector / Edge Collector payloads and publishes normalised
target events to the Message Broker (Redis Stream). Never touches master_db.

POST /v1/events   single event or {"collector_id": "...", "events": [...]}
GET  /healthz     liveness + broker reachability
"""
from __future__ import annotations

import hmac
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, Union

import redis.asyncio as aioredis
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from routing_common.config import env_int, env_str, redis_url
from routing_common.netutil import normalize_domain, parse_public_ip, parse_timestamp

log = logging.getLogger("ingest-api")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                    format="%(asctime)s %(levelname)s ingest-api: %(message)s")

STREAM = env_str("BROKER_STREAM", "routing:events")
STREAM_MAXLEN = env_int("BROKER_STREAM_MAXLEN", 1_000_000)
MAX_BATCH = env_int("INGEST_MAX_BATCH", 1000)
API_TOKEN = env_str("INGEST_API_TOKEN", "")


class TargetEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    destination_ip: str = Field(max_length=64)
    domain: str | None = Field(default=None, max_length=255)
    timestamp: Union[float, str, None] = None


class EventBatch(BaseModel):
    model_config = ConfigDict(extra="ignore")

    collector_id: str | None = Field(default=None, max_length=128)
    events: list[TargetEvent] = Field(min_length=1)

    @field_validator("events")
    @classmethod
    def _limit(cls, v):
        if len(v) > MAX_BATCH:
            raise ValueError(f"at most {MAX_BATCH} events per request")
        return v


broker: aioredis.Redis | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global broker
    broker = aioredis.from_url(redis_url(), decode_responses=True,
                               socket_timeout=5, socket_connect_timeout=5,
                               health_check_interval=30)
    yield
    await broker.aclose()


app = FastAPI(title="Ingest Endpoint", version="1.0.0", docs_url=None, redoc_url=None,
              lifespan=lifespan)


def require_token(authorization: str | None = Header(default=None)) -> None:
    if not API_TOKEN:
        return
    supplied = (authorization or "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(supplied.encode(), API_TOKEN.encode()):
        raise HTTPException(status_code=401, detail="invalid or missing bearer token")


def normalize(event: TargetEvent, collector_id: str | None) -> tuple[dict[str, str] | None, str | None]:
    ip = parse_public_ip(event.destination_ip)
    if ip is None:
        return None, "destination_ip is not a public unicast address"
    try:
        ts = parse_timestamp(event.timestamp)
    except (ValueError, OverflowError, OSError):
        return None, "invalid timestamp"
    fields = {"ip": str(ip), "ts": ts.isoformat()}
    domain = normalize_domain(event.domain)
    if domain:
        fields["domain"] = domain
    if collector_id:
        fields["collector"] = collector_id
    return fields, None


@app.post("/v1/events", status_code=202, dependencies=[Depends(require_token)])
async def ingest(payload: Union[EventBatch, TargetEvent]) -> dict[str, Any]:
    if isinstance(payload, TargetEvent):
        payload = EventBatch(events=[payload])
    accepted: list[dict[str, str]] = []
    rejected: list[dict[str, Any]] = []
    for idx, ev in enumerate(payload.events):
        fields, err = normalize(ev, payload.collector_id)
        if err:
            rejected.append({"index": idx, "destination_ip": ev.destination_ip, "error": err})
        else:
            accepted.append(fields)
    if accepted:
        try:
            async with broker.pipeline(transaction=False) as pipe:
                for fields in accepted:
                    pipe.xadd(STREAM, fields, maxlen=STREAM_MAXLEN, approximate=True)
                await pipe.execute()
        except aioredis.RedisError as exc:
            log.error("broker publish failed: %s", exc)
            raise HTTPException(status_code=503, detail="message broker unavailable") from exc
    return {"accepted": len(accepted), "rejected": len(rejected), "errors": rejected[:50]}


@app.get("/healthz")
async def healthz(response: Response) -> dict[str, str]:
    try:
        await broker.ping()
    except Exception:  # noqa: BLE001
        response.status_code = 503
        return {"status": "degraded", "broker": "unreachable"}
    return {"status": "ok", "broker": "ok"}
