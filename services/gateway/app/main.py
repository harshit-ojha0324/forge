import asyncio
import contextlib
import logging

import httpx
import redis.asyncio as aioredis
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from .admission import AdmissionController
from .backends import Backend
from .breaker import CircuitBreaker
from .cache import ResponseCache
from .config import Settings, get_settings, load_tenants, tenants_fingerprint
from .quotas import QuotaManager
from .routes import router
from .tracing import setup_tracing


log = logging.getLogger("forge.main")


def reload_tenants(state) -> bool:
    """Swap in tenants_file if its content changed; True if it did.

    A file that fails to parse keeps the current tenants: a bad Secret
    edit must not lock every tenant out."""
    path = state.settings.tenants_file
    try:
        fingerprint = tenants_fingerprint(path)
        if fingerprint == state.tenants_fingerprint:
            return False
        tenants = load_tenants(path, state.settings.quota_regions)
    except Exception as exc:
        log.error("tenants reload failed, keeping current config: %r", exc)
        return False
    state.tenants = tenants  # single assignment: requests see old or new, never half
    state.tenants_fingerprint = fingerprint
    log.info("tenants reloaded (%d tenants)", len(tenants))
    return True


async def _watch_tenants(state, interval_s: float) -> None:
    while True:
        await asyncio.sleep(interval_s)
        reload_tenants(state)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.tenants = load_tenants(
            settings.tenants_file, settings.quota_regions
        )
        app.state.tenants_fingerprint = tenants_fingerprint(settings.tenants_file)
        app.state.redis = aioredis.from_url(settings.redis_url, decode_responses=True)
        app.state.http = httpx.AsyncClient(
            timeout=httpx.Timeout(
                settings.request_timeout_s, connect=settings.connect_timeout_s
            ),
            limits=httpx.Limits(max_connections=settings.max_concurrency * 2),
        )
        app.state.primary = Backend(
            "vllm",
            settings.primary_base_url,
            settings.primary_api_key,
            settings.primary_model,
            app.state.http,
        )
        app.state.fallback = Backend(
            "gemini",
            settings.fallback_base_url,
            settings.fallback_api_key,
            settings.fallback_model,
            app.state.http,
        )
        app.state.quotas = QuotaManager(app.state.redis)
        app.state.cache = ResponseCache(
            app.state.redis, settings.cache_ttl_s, settings.cache_enabled
        )
        app.state.admission = AdmissionController(
            settings.max_concurrency,
            settings.queue_max_waiting,
            settings.queue_wait_timeout_s,
        )
        app.state.breaker = CircuitBreaker(
            settings.breaker_failure_threshold, settings.breaker_cooldown_s
        )
        app.state.tracer = setup_tracing(
            settings.otel_service_name, settings.otel_exporter_otlp_endpoint
        )
        # queue/in-flight gauges are maintained by AdmissionController
        watcher = (
            asyncio.create_task(_watch_tenants(app.state, settings.tenants_reload_s))
            if settings.tenants_reload_s > 0
            else None
        )
        yield
        if watcher:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
        await app.state.http.aclose()
        await app.state.redis.aclose()

    app = FastAPI(title="Forge Gateway", version="1.2.0", lifespan=lifespan)
    app.include_router(router)

    @app.get("/metrics")
    def metrics_endpoint() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app


app = create_app()
