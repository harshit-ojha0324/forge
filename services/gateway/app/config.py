"""Gateway configuration.

Everything is driven by environment variables so the same image runs
locally (docker-compose) and on GKE (Helm values -> env).
"""
import hashlib
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings


class Tenant(BaseModel):
    name: str
    api_key: str
    daily_token_quota: int
    # Fair-queueing share under contention: weight 2 gets ~2x the slots
    # of weight 1 while both are queued. Slots, not tokens (see admission.py).
    weight: int = 1
    # A trusted service with customers of its own. Each request names one in
    # X-Forge-Subtenant and gets a quota, cache and queue of its own, sized by
    # daily_token_quota and weight above, with nothing to provision per customer.
    delegate: bool = False


class Settings(BaseSettings):
    # Backends (both speak the OpenAI chat-completions protocol).
    primary_base_url: str = "http://mock-vllm:8000/v1"
    primary_api_key: str = "not-needed"
    primary_model: str = "qwen2.5-3b-instruct"
    fallback_base_url: str = "http://mock-gemini:8000/v1"
    fallback_api_key: str = "not-needed"
    fallback_model: str = "gemini-2.0-flash"

    # Public alias clients use in the `model` field.
    model_alias: str = "forge-default"

    # Admission control.
    max_concurrency: int = 8
    queue_max_waiting: int = 32
    queue_wait_timeout_s: float = 10.0

    # Circuit breaker.
    breaker_failure_threshold: int = 3
    breaker_cooldown_s: float = 15.0

    # Upstream call behaviour.
    request_timeout_s: float = 60.0
    connect_timeout_s: float = 2.0

    # Response cache.
    cache_enabled: bool = True
    cache_ttl_s: int = 300

    redis_url: str = "redis://redis:6379/0"
    # How many regions serve the same tenants. Each counts usage in its own
    # Redis, so each enforces an equal share of the daily quota.
    # ponytail: fixed shares, so a tenant is capped at its share when traffic
    # lands on one region. Replicated per-region counters if that matters.
    quota_regions: int = Field(default=1, ge=1)
    tenants_file: str = "/etc/forge/tenants.yaml"
    # How often to re-read tenants_file. Kubernetes updates a mounted
    # Secret in place (~1 min), so key rotation needs no pod restart.
    # 0 disables the watcher.
    tenants_reload_s: float = 30.0

    otel_exporter_otlp_endpoint: str = ""
    otel_service_name: str = "forge-gateway"

    model_config = {"env_prefix": "FORGE_", "protected_namespaces": ()}


@lru_cache
def get_settings() -> Settings:
    return Settings()


def tenants_fingerprint(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_tenants(path: str, quota_regions: int = 1) -> dict[str, Tenant]:
    """Load tenants keyed by API key for O(1) auth lookup, each with this
    region's share of its daily quota."""
    raw = yaml.safe_load(Path(path).read_text())
    tenants = [Tenant(**t) for t in raw["tenants"]]
    for t in tenants:
        t.daily_token_quota //= quota_regions
    return {t.api_key: t for t in tenants}
