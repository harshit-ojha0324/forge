import asyncio
import json

import httpx
import pytest
import respx
from prometheus_client import REGISTRY

from app import routes
from conftest import AUTH, AUTH_BETA, auth_sub, chat_request, completion_body

PRIMARY = "http://primary.test/v1/chat/completions"
FALLBACK = "http://fallback.test/v1/chat/completions"


async def test_rejects_missing_api_key(client):
    r = await client.post("/v1/chat/completions", json=chat_request())
    assert r.status_code == 401
    assert r.json()["error"]["type"] == "invalid_api_key"


@respx.mock
async def test_unary_happy_path_serves_from_primary(client):
    route = respx.post(PRIMARY).respond(json=completion_body())
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)
    assert r.status_code == 200
    assert r.headers["x-forge-backend"] == "vllm"
    assert r.json()["choices"][0]["message"]["content"] == "hello from model"
    # gateway rewrote the public alias to the backend's real model
    sent = json.loads(route.calls.last.request.content)
    assert sent["model"] == "test-primary-model"

    usage = await client.get("/v1/usage", headers=AUTH)
    assert usage.json()["used_tokens"] == 30


@respx.mock
async def test_failover_to_gemini_on_primary_error(client):
    respx.post(PRIMARY).respond(status_code=500)
    respx.post(FALLBACK).respond(json=completion_body(content="gemini says hi"))
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)
    assert r.status_code == 200  # client never sees the primary failure
    assert r.headers["x-forge-backend"] == "gemini"


@respx.mock
async def test_failover_on_connect_error(client):
    respx.post(PRIMARY).mock(side_effect=httpx.ConnectError("refused"))
    respx.post(FALLBACK).respond(json=completion_body())
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)
    assert r.status_code == 200
    assert r.headers["x-forge-backend"] == "gemini"


@respx.mock
async def test_breaker_opens_then_recovers(client):
    primary = respx.post(PRIMARY).respond(status_code=500)
    respx.post(FALLBACK).respond(json=completion_body())

    # threshold is 2: two failing requests trip the breaker
    for _ in range(2):
        r = await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)
        assert r.status_code == 200
    assert primary.call_count == 2

    # breaker OPEN: primary is not attempted at all
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)
    assert r.headers["x-forge-backend"] == "gemini"
    assert primary.call_count == 2

    # after the cooldown, one probe goes through and closes the breaker
    await asyncio.sleep(0.25)
    primary.respond(json=completion_body(content="primary recovered"))
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)
    assert r.headers["x-forge-backend"] == "vllm"
    assert r.json()["choices"][0]["message"]["content"] == "primary recovered"


@respx.mock
async def test_garbage_2xx_probe_reopens_breaker_instead_of_wedging(client):
    primary = respx.post(PRIMARY).respond(status_code=500)
    respx.post(FALLBACK).respond(json=completion_body())
    for _ in range(2):
        await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)

    # the half-open probe gets a 200 that isn't JSON: fail over, count it
    await asyncio.sleep(0.25)
    primary.respond(status_code=200, text="<html>bad gateway</html>")
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)
    assert r.status_code == 200
    assert r.headers["x-forge-backend"] == "gemini"

    # the probe resolved, so the next cooldown lets a new probe through
    await asyncio.sleep(0.25)
    primary.respond(json=completion_body())
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)
    assert r.headers["x-forge-backend"] == "vllm"


@respx.mock
async def test_quota_exhaustion_returns_429(client):
    respx.post(PRIMARY).respond(
        json=completion_body(prompt_tokens=30, completion_tokens=30)
    )
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH_BETA)
    assert r.status_code == 200  # 60 tokens consumed of a 50-token quota

    r = await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH_BETA)
    assert r.status_code == 429
    assert r.json()["error"]["type"] == "quota_exhausted"
    assert "Retry-After" in r.headers


@respx.mock
async def test_deterministic_requests_are_cached(client):
    route = respx.post(PRIMARY).respond(json=completion_body())
    body = chat_request(temperature=0)

    r1 = await client.post("/v1/chat/completions", json=body, headers=AUTH)
    assert r1.headers["x-forge-cache"] == "miss"
    r2 = await client.post("/v1/chat/completions", json=body, headers=AUTH)
    assert r2.headers["x-forge-cache"] == "hit"
    assert r2.headers["x-forge-backend"] == "cache"
    assert route.call_count == 1
    assert r1.json()["choices"] == r2.json()["choices"]


@respx.mock
async def test_sampling_requests_are_not_cached(client):
    route = respx.post(PRIMARY).respond(json=completion_body())
    body = chat_request(temperature=0.9)
    await client.post("/v1/chat/completions", json=body, headers=AUTH)
    await client.post("/v1/chat/completions", json=body, headers=AUTH)
    assert route.call_count == 2


@respx.mock
async def test_queue_sheds_load_beyond_capacity(client):
    async def slow_response(request):
        await asyncio.sleep(0.3)
        return httpx.Response(200, json=completion_body())

    respx.post(PRIMARY).mock(side_effect=slow_response)

    # capacity 2 + queue 2 => firing 6 concurrently must shed at least 2
    tasks = [
        client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)
        for _ in range(6)
    ]
    responses = await asyncio.gather(*tasks)
    codes = sorted(r.status_code for r in responses)
    assert codes.count(200) == 4
    assert codes.count(429) == 2
    shed = [r for r in responses if r.status_code == 429]
    assert all(r.json()["error"]["type"] == "queue_full" for r in shed)
    assert all("Retry-After" in r.headers for r in shed)


@respx.mock
async def test_upstream_4xx_passes_through_without_failover(client):
    fallback = respx.post(FALLBACK).respond(json=completion_body())
    respx.post(PRIMARY).respond(
        status_code=400, json={"error": {"message": "context too long", "type": "bad_request"}}
    )
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)
    assert r.status_code == 400
    assert fallback.call_count == 0  # 4xx is the caller's fault; no failover


@respx.mock
async def test_upstream_auth_rejection_fails_over_and_trips_breaker(client):
    primary = respx.post(PRIMARY).respond(status_code=401)  # gateway's vLLM key is wrong
    respx.post(FALLBACK).respond(json=completion_body())
    for _ in range(3):  # breaker threshold is 2
        r = await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)
        assert r.status_code == 200
        assert r.headers["x-forge-backend"] == "gemini"
    assert primary.call_count == 2  # breaker opened; third request skipped vllm


@respx.mock
async def test_all_backends_down_returns_502(client):
    respx.post(PRIMARY).respond(status_code=500)
    respx.post(FALLBACK).mock(side_effect=httpx.ConnectError("down"))
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)
    assert r.status_code == 502
    assert r.json()["error"]["type"] == "all_backends_failed"


@pytest.mark.parametrize(
    ("primary", "fallback", "expected"),
    [(200, 200, 200), (None, 200, 200), (200, 401, 200), (None, 500, 503), (None, None, 503)],
)
@respx.mock
async def test_readyz_fails_only_when_no_backend_can_serve(client, primary, fallback, expected):
    for host, status in (("primary", primary), ("fallback", fallback)):
        route = respx.get(f"http://{host}.test/v1/models")
        if status is None:
            route.mock(side_effect=httpx.ConnectError("down"))
        else:
            route.respond(status_code=status)
    assert (await client.get("/readyz")).status_code == expected
    assert (await client.get("/healthz")).status_code == 200  # never restart the pod for it


@respx.mock
async def test_unexpected_exception_is_counted_for_the_slo_alert(client):
    labels = {"tenant": "alpha", "backend": "none", "outcome": "error"}
    before = REGISTRY.get_sample_value("forge_requests_total", labels) or 0
    respx.post(PRIMARY).mock(side_effect=RuntimeError("bug"))
    with pytest.raises(RuntimeError):  # ASGITransport re-raises the 500's cause
        await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)
    assert REGISTRY.get_sample_value("forge_requests_total", labels) == before + 1


def sse_body(chunks, usage=None):
    lines = []
    for text in chunks:
        payload = {"choices": [{"index": 0, "delta": {"content": text}}]}
        lines.append(f"data: {json.dumps(payload)}\n\n")
    if usage:
        lines.append(f"data: {json.dumps({'choices': [], 'usage': usage})}\n\n")
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


@respx.mock
async def test_streaming_passthrough(client):
    respx.post(PRIMARY).respond(
        content=sse_body(
            ["Hel", "lo"], usage={"prompt_tokens": 5, "completion_tokens": 2}
        ),
        headers={"content-type": "text/event-stream"},
    )
    r = await client.post(
        "/v1/chat/completions", json=chat_request(stream=True), headers=AUTH
    )
    assert r.status_code == 200
    assert r.headers["x-forge-backend"] == "vllm"
    assert "Hel" in r.text and "[DONE]" in r.text

    await asyncio.sleep(0.05)  # let the finalize task record usage
    usage = await client.get("/v1/usage", headers=AUTH)
    assert usage.json()["used_tokens"] == 7
    assert not routes._background_tasks  # finished tasks are released


@respx.mock
async def test_a_finished_deterministic_stream_is_cached_for_both_kinds_of_client(client):
    route = respx.post(PRIMARY).respond(
        content=sse_body(["Hel", "lo"]), headers={"content-type": "text/event-stream"}
    )
    body = chat_request(stream=True, temperature=0)
    first = await client.post("/v1/chat/completions", json=body, headers=AUTH)
    assert first.headers["x-forge-cache"] == "miss"
    await asyncio.sleep(0.05)  # the finalize task stores it

    again = await client.post("/v1/chat/completions", json=body, headers=AUTH)
    assert again.headers["x-forge-cache"] == "hit" and again.headers["x-forge-backend"] == "cache"
    assert again.headers["content-type"].startswith("text/event-stream")
    assert '"content": "Hello"' in again.text and again.text.rstrip().endswith("data: [DONE]")

    unary = await client.post("/v1/chat/completions", json=chat_request(temperature=0), headers=AUTH)
    assert unary.headers["x-forge-cache"] == "hit"
    assert unary.json()["choices"][0]["message"]["content"] == "Hello"
    assert route.call_count == 1


@respx.mock
async def test_a_cut_off_stream_is_not_cached(client):
    chunk = json.dumps({"choices": [{"index": 0, "delta": {"content": "Half an ans"}}]})
    route = respx.post(PRIMARY).respond(
        content=f"data: {chunk}\n\n".encode(), headers={"content-type": "text/event-stream"}
    )
    body = chat_request(stream=True, temperature=0)
    await client.post("/v1/chat/completions", json=body, headers=AUTH)
    await asyncio.sleep(0.05)
    again = await client.post("/v1/chat/completions", json=body, headers=AUTH)
    assert again.headers["x-forge-cache"] == "miss"
    assert route.call_count == 2


@respx.mock
async def test_a_sampled_stream_is_not_cached(client):
    route = respx.post(PRIMARY).respond(
        content=sse_body(["Hi"]), headers={"content-type": "text/event-stream"}
    )
    body = chat_request(stream=True, temperature=0.7)
    first = await client.post("/v1/chat/completions", json=body, headers=AUTH)
    assert first.headers["x-forge-cache"] == "bypass"
    await asyncio.sleep(0.05)
    await client.post("/v1/chat/completions", json=body, headers=AUTH)
    assert route.call_count == 2


@respx.mock
async def test_streaming_fails_over_before_first_token(client):
    respx.post(PRIMARY).respond(status_code=503)
    respx.post(FALLBACK).respond(
        content=sse_body(["fallback stream"]),
        headers={"content-type": "text/event-stream"},
    )
    r = await client.post(
        "/v1/chat/completions", json=chat_request(stream=True), headers=AUTH
    )
    assert r.status_code == 200
    assert r.headers["x-forge-backend"] == "gemini"
    assert "fallback stream" in r.text


@respx.mock
async def test_stream_without_usage_chunk_still_meters_the_prompt(client):
    respx.post(PRIMARY).respond(
        content=sse_body(["12345678"]), headers={"content-type": "text/event-stream"}
    )
    body = chat_request(stream=True, content="x" * 400)
    await client.post("/v1/chat/completions", json=body, headers=AUTH)
    await asyncio.sleep(0.05)  # let the finalize task record usage
    usage = await client.get("/v1/usage", headers=AUTH)
    # ~100 prompt tokens estimated from the 400-char message, 2 completion
    assert usage.json()["used_tokens"] > 100


async def test_models_endpoint_advertises_alias(client):
    r = await client.get("/v1/models")
    assert r.json()["data"][0]["id"] == "forge-default"


async def test_metrics_endpoint_exposes_forge_metrics(client):
    r = await client.get("/metrics")
    assert r.status_code == 200
    assert "forge_requests_total" in r.text


@respx.mock
async def test_streaming_4xx_passes_through_without_failover(client):
    fallback = respx.post(FALLBACK).respond(json=completion_body())
    respx.post(PRIMARY).respond(
        status_code=400, json={"error": {"message": "bad stream request", "type": "bad_request"}}
    )
    r = await client.post(
        "/v1/chat/completions", json=chat_request(stream=True), headers=AUTH
    )
    assert r.status_code == 400
    assert fallback.call_count == 0


@respx.mock
async def test_streaming_4xx_probe_does_not_wedge_half_open_breaker(client):
    """Regression: a HALF_OPEN probe that is a streaming request answered
    with 4xx must resolve the probe (upstream is alive), not leave the
    breaker wedged with the primary permanently disabled."""
    primary = respx.post(PRIMARY).respond(status_code=500)
    respx.post(FALLBACK).respond(json=completion_body())
    for _ in range(2):  # trip the breaker (threshold 2)
        await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)

    await asyncio.sleep(0.25)  # cooldown -> next request becomes the probe
    primary.respond(
        status_code=400, json={"error": {"message": "ctx too long", "type": "bad_request"}}
    )
    r = await client.post(
        "/v1/chat/completions", json=chat_request(stream=True), headers=AUTH
    )
    assert r.status_code == 400  # the probe's 4xx reaches the client

    # breaker must be CLOSED now (4xx proves the upstream is alive):
    # a recovered primary serves the very next request.
    primary.respond(json=completion_body(content="primary recovered"))
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=AUTH)
    assert r.headers["x-forge-backend"] == "vllm"


class _ExplodingRedis:
    """Every operation raises like a dead Redis connection."""

    def __getattr__(self, name):
        import redis.exceptions

        def sync_boom(*args, **kwargs):
            raise redis.exceptions.ConnectionError("redis down")

        async def boom(*args, **kwargs):
            raise redis.exceptions.ConnectionError("redis down")

        if name == "pipeline":
            return sync_boom
        return boom


@respx.mock
async def test_redis_outage_fails_open(client):
    """Regression: quotas and cache are conveniences — a dead Redis must
    degrade metering, not turn every request into a 500."""
    respx.post(PRIMARY).respond(json=completion_body())
    state = client.forge_app.state
    exploding = _ExplodingRedis()
    state.quotas._redis = exploding
    state.cache._redis = exploding

    r = await client.post(
        "/v1/chat/completions", json=chat_request(temperature=0), headers=AUTH
    )
    assert r.status_code == 200
    assert r.headers["x-forge-backend"] == "vllm"


async def test_usage_returns_503_not_500_when_redis_down(client):
    import redis.exceptions

    class Exploding:
        async def get(self, *a, **kw):
            raise redis.exceptions.ConnectionError("redis down")

    client.forge_app.state.quotas._redis = Exploding()
    r = await client.get("/v1/usage", headers=AUTH)
    assert r.status_code == 503
    assert r.json()["error"]["type"] == "usage_unavailable"


async def test_rotated_tenant_keys_apply_without_restart(client, tenants_file):
    from pathlib import Path

    from app.main import reload_tenants

    state = client.forge_app.state
    Path(tenants_file).write_text(
        "tenants:\n"
        "  - name: alpha\n"
        "    api_key: rotated-key-alpha\n"
        "    daily_token_quota: 100000\n"
    )
    assert reload_tenants(state) is True
    old = await client.get("/v1/usage", headers=AUTH)
    new = await client.get("/v1/usage", headers={"Authorization": "Bearer rotated-key-alpha"})
    assert old.status_code == 401
    assert new.status_code == 200
    assert reload_tenants(state) is False  # unchanged file is a no-op


async def test_each_region_enforces_its_share_of_the_quota(settings, tenants_file, client):
    """Two regions with separate Redis must not hand out twice the quota,
    including after a key rotation reloads the file."""
    from app.config import load_tenants
    from app.main import reload_tenants

    assert load_tenants(tenants_file, 2)["test-key-alpha"].daily_token_quota == 50_000

    settings.quota_regions = 2
    with open(tenants_file, "a") as f:
        f.write("\n# rotated\n")
    assert reload_tenants(client.forge_app.state) is True
    usage = await client.get("/v1/usage", headers=AUTH)
    assert usage.json()["daily_token_quota"] == 50_000


async def test_malformed_tenants_file_keeps_current_config(client, tenants_file):
    from pathlib import Path

    from app.main import reload_tenants

    Path(tenants_file).write_text("tenants: [this is: not valid")
    assert reload_tenants(client.forge_app.state) is False
    r = await client.get("/v1/usage", headers=AUTH)
    assert r.status_code == 200  # still serving on the last good config


@respx.mock
async def test_delegate_subtenants_have_separate_quotas(client):
    respx.post(PRIMARY).respond(
        json=completion_body(prompt_tokens=30, completion_tokens=30)
    )
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=auth_sub("w1"))
    assert r.status_code == 200  # 60 tokens consumed of a 50-token quota
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=auth_sub("w1"))
    assert r.status_code == 429

    # w2 is on the same key but has its own budget, and appears unprovisioned
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=auth_sub("w2"))
    assert r.status_code == 200
    usage = await client.get("/v1/usage", headers=auth_sub("w1"))
    assert usage.json()["tenant"] == "hub/w1"
    assert usage.json()["used_tokens"] == 60
    assert usage.json()["daily_token_quota"] == 50


@respx.mock
async def test_delegate_subtenants_have_separate_caches(client):
    route = respx.post(PRIMARY).respond(json=completion_body())
    body = chat_request(temperature=0)
    for sub, expected in [("w1", "miss"), ("w1", "hit"), ("w2", "miss")]:
        r = await client.post("/v1/chat/completions", json=body, headers=auth_sub(sub))
        assert r.headers["x-forge-cache"] == expected, sub
    assert route.call_count == 2


@respx.mock
async def test_delegate_subtenants_have_separate_queues(client):
    release = asyncio.Event()

    async def slow(_request):
        await release.wait()
        return httpx.Response(200, json=completion_body())

    respx.post(PRIMARY).mock(side_effect=slow)
    post = lambda sub: client.post(
        "/v1/chat/completions", json=chat_request(), headers=auth_sub(sub)
    )
    # w1 takes both slots and fills its own queue of two
    flood = [asyncio.create_task(post("w1")) for _ in range(4)]
    await asyncio.sleep(0.05)
    assert (await post("w1")).status_code == 429

    # w2 still gets a place in a queue of its own
    other = asyncio.create_task(post("w2"))
    await asyncio.sleep(0.05)
    assert not other.done()
    release.set()
    assert (await other).status_code == 200
    assert [r.status_code for r in await asyncio.gather(*flood)] == [200] * 4


@respx.mock
async def test_subtenants_share_the_delegates_metric_label(client):
    respx.post(PRIMARY).respond(json=completion_body())
    labels = {"tenant": "hub", "backend": "vllm", "outcome": "ok"}
    before = REGISTRY.get_sample_value("forge_requests_total", labels) or 0
    for sub in ("metric-w1", "metric-w2"):
        await client.post("/v1/chat/completions", json=chat_request(), headers=auth_sub(sub))
    assert REGISTRY.get_sample_value("forge_requests_total", labels) == before + 2
    assert "metric-w1" not in (await client.get("/metrics")).text


async def test_only_delegates_can_name_a_subtenant(client):
    for path, call in [("/v1/usage", client.get), ("/v1/chat/completions", client.post)]:
        kwargs = {"json": chat_request()} if call == client.post else {}
        r = await call(path, headers={**AUTH, "X-Forge-Subtenant": "w1"}, **kwargs)
        assert r.status_code == 403
        assert r.json()["error"]["type"] == "subtenant_forbidden"


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": "Bearer test-key-hub"},  # would pool every customer's budget
        auth_sub(""),
        auth_sub("a/b"),
        auth_sub("a:b"),
        auth_sub("x" * 65),
    ],
)
async def test_delegate_needs_a_valid_subtenant(client, headers):
    r = await client.post("/v1/chat/completions", json=chat_request(), headers=headers)
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "invalid_subtenant"
