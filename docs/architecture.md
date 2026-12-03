# Forge — Architecture

*Written as a customer-facing platform document: what you get, how it
behaves under failure, and what its limits are.*

## 1. What Forge is

Forge is a multi-tenant inference platform. Tenants (agent teams,
applications) get an OpenAI-compatible endpoint, an API key, and a daily
token budget. The platform decides which backend serves each request —
self-hosted vLLM on GPU when healthy, a hosted fallback (Gemini) when
not — and meters, traces, and dashboards everything.

## 2. Request path

```
client ── auth ── quota check ── cache lookup ── admission (queue) ── backend routing ── metering
                                     │ hit                                  │
                                     └─► response                    breaker CLOSED ─► vLLM ──► response
                                                                     breaker OPEN ───► Gemini ─► response
                                                                     vLLM fails ─────► Gemini (same request)
```

Ordering rationale:

1. **Auth before anything** — unauthenticated traffic never touches Redis
   or a backend.
2. **Quota before cache** — an exhausted tenant is out of tokens even for
   cached answers, keeping quota semantics predictable.
3. **Cache before admission** — a cache hit shouldn't consume a
   concurrency slot; during overload the cache still serves.
4. **Admission before backends** — concurrency to the GPU is the scarce
   resource; the queue protects vLLM's own scheduler from collapse.

## 3. The circuit breaker (the crown jewel)

States: `CLOSED → OPEN` after N consecutive failures; `OPEN → HALF_OPEN`
after a cooldown; one probe request decides `→ CLOSED` or back to `OPEN`.

Why not just retry each request against the primary first? Because during
an outage every request would pay the connect timeout before failing
over — with a 1s connect timeout and 8 concurrent slots, that's an extra
second of latency on 100% of traffic and slots held hostage. The breaker
converts "known dead" into a zero-cost routing decision, and the
half-open probe bounds recovery detection to one sacrificial request
instead of a thundering herd.

Failure taxonomy:

| Upstream behaviour | Breaker | Client sees |
|---|---|---|
| 2xx | success recorded, counter resets | response |
| 5xx / connect error / timeout | failure; failover in-request | response from fallback |
| 2xx with a non-JSON body | failure; failover in-request | response from fallback |
| 401 / 403 (the gateway's own upstream credentials rejected) | failure; failover in-request | response from fallback |
| other 4xx (bad request, ctx too long) | success (upstream is alive) | the 4xx, unchanged |
| both backends fail | — | 502 `all_backends_failed` |

Streaming: failover is possible until the upstream accepts the request.
After the first byte reaches the client, a failure terminates the stream —
replaying on the fallback would emit duplicate/partial output. This
boundary is measured: `forge_ttft_seconds` tells you how large that
window is in practice.

## 4. Admission control & per-tenant fairness

`max_concurrency` bounds slots running against backends globally (the
GPU's batch capacity is the resource being protected). Waiting happens
in **per-tenant bounded queues** (`queue_max_waiting` each): a tenant
that floods fills and sheds *its own* queue with 429 + `Retry-After`,
while other tenants' queues are untouched. A waiter that can't get a
slot within `queue_wait_timeout_s` gets 503.

Freed slots are granted across waiting tenants by **smooth weighted
round-robin** (the nginx algorithm): a `weight: 2` tenant gets ~2× the
slots of a weight-1 tenant under contention, interleaved (a,b,a — not
bursts), deterministic, O(active tenants) per grant. Measured effect:
a 40-worker flooder self-inflicts p50 3.4s while a 2-worker tenant
alongside it holds p50 ~0.8s, both at zero errors.

Shedding early is deliberate: queueing beyond capacity increases latency
for everyone and throughput for no one. The queue exists to absorb
sub-second bursts, not to hide sustained overload — sustained overload
is visible per tenant (`forge_queue_waiting{tenant}`, 429 outcomes) so
capacity/weight decisions get made.

Honest scope: fairness shares *slots*, not token cost — a tenant sending
4k-token prompts holds its slots longer. Cost-aware scheduling (deficit
accounting on estimated tokens) is the designed-for next step; the grant
loop is the insertion point.

## 5. Multi-tenancy

- **Identity**: API key → tenant, loaded from a Secret-mounted YAML.
- **Delegated customers**: a tenant marked `delegate: true` is a trusted
  service with customers of its own. Each request names one in
  `X-Forge-Subtenant`, and forge treats `<tenant>/<customer>` as a tenant
  with its own quota, cache and queue, sized by the delegate's
  `daily_token_quota` and `weight`. Nothing is provisioned per customer, so
  there is no file to edit and no reload to wait for. Forge trusts the
  delegate to name customers honestly; other keys get 403 for sending the
  header, and a delegate gets 400 for omitting it. Metrics stay labelled
  with the delegate, to keep series bounded; per-customer numbers come from
  `/v1/usage`, which honours the header.
- **Quotas**: daily token budgets in Redis (`forge:usage:{tenant}:{day}`),
  checked at admission, charged after the response when true usage is
  known. Concurrent requests can overshoot by up to `max_concurrency`
  requests — accepted; the alternative (pre-reserving unknown response
  lengths) rejects legitimate work.
- **Metering**: `forge_tokens_total{tenant,direction}` powers the
  per-tenant spend dashboard; `/v1/usage` lets tenants self-serve.
- **Isolation**: per-tenant bounded queues + weighted fair slot grants
  (§4) bound the noisy-neighbor blast radius; quotas bound daily spend.
  Remaining limits (honest): fairness is slot-based not token-cost-based,
  and there is no per-second rate limiter distinct from quotas.

## 6. Caching

Exact-match Redis cache, only for `temperature=0, stream=false` requests,
keyed per tenant on a hash of the whole request minus fields that can't
change the output (`stream`, `stream_options`, `user`, `metadata`), so an
unknown parameter costs a miss, never a wrong answer, and a hit never
reveals what another tenant asked. Sampled requests are never
cached — replaying one output for a distribution of valid outputs would
silently change behaviour. The interface is key/value so a semantic cache
(embed → ANN lookup) can replace `cache_key` without touching the flow.

## 7. Model naming

Clients send the public alias (`forge-default`). The gateway rewrites the
model per backend (`qwen2.5-3b-instruct` for vLLM, `gemini-2.0-flash` for
the fallback). Tenants can't tell which backend answered except via the
`x-forge-backend` debug header — model choice is a platform concern, so
swapping models requires no client change.

## 8. Observability

- **Metrics** (Prometheus): request rate by tenant/backend/outcome,
  latency + TTFT histograms, queue depth, in-flight, cache events,
  breaker state, shed count, failovers, tokens by tenant. GPU metrics via
  DCGM exporter when the GPU pool is up.
- **Traces** (OpenTelemetry → Jaeger): one span per request with tenant,
  backend, cache, and token attributes; agent traffic propagates context
  so a trace runs agent → gateway → backend.
- **Alerts** (SLOs): client-visible error rate > 1% (page; counts
  exhausted failover, queue-wait timeouts, broken streams and unexpected
  500s), p95 > 5s (page), breaker open > 1m (warn), a tenant's queue
  > 75% of its cap (warn). Alert text links the runbook. The rules and the
  dashboard live once in the gateway chart (a `PrometheusRule` and a
  sidecar ConfigMap); docker-compose mounts the same files.

## 9. Kubernetes & GitOps topology

- **Cluster**: zonal GKE, VPC-native, workload identity; custom VPC,
  Cloud NAT (nodes have no public IPs).
- **Node pools**: `services` (e2-standard-2, spot, 1–3) for everything
  stateless; `gpu-t4` (n1-standard-4 + T4, spot, **0–1**) exclusively for
  vLLM via taint + nodeSelector. Scheduling the vLLM pod is what scales
  the pool up; deleting the ArgoCD app returns it to zero.
- **GitOps**: ArgoCD app-of-apps. One manual `kubectl apply` of the root
  app; every service, chart bump, and config change after that ships by
  git push. `prune: true, selfHeal: true` means the cluster converges to
  git, including reverting drift.
- **Network**: NetworkPolicies admit only gateway pods to vLLM and Redis,
  so nothing in the cluster can skip auth, quotas or fair queueing (on
  EKS this needs the VPC CNI's `enableNetworkPolicy`, set in Terraform).
- **CI gate**: unit tests → boot the full stack in CI → 26-check eval run
  including a failover drill → only then are images pushed for ArgoCD to
  roll out.

## 10. Failure modes walked through

| Failure | What happens |
|---|---|
| vLLM pod OOM/crash | connect errors → breaker opens after 3 → all traffic on Gemini → probe closes it after recovery. Zero client 5xx. |
| Spot GPU node preempted | same as above, plus pod reschedules; pool may re-provision a node (minutes). Runbook: `docs/runbook-gpu-node-loss.md`. |
| Redis down | **fail open**: quota checks pass (unmetered), cache silently bypassed, `forge_redis_errors_total` counts every absorbed failure. Serving is unaffected; `/v1/usage` degrades. Fail-closed would only be right if quotas were hard billing guarantees. |
| Gemini down while vLLM healthy | invisible (fallback unused). If vLLM *also* fails: 502s, `ForgeErrorRateSLOBreach` pages. |
| Traffic spike 3x | queue absorbs the burst, then 429s with Retry-After; `ForgeTenantQueueSaturated` warns; dashboards show shed rate for the scaling decision. |
| Bad deploy of the gateway | eval gate blocks the image publish; if something ships anyway, ArgoCD rollback = git revert. |

## 11. More than one region

Simulated locally (`make demo-regions`), **not deployed**. Each region is a
complete Forge: gateway, Redis, vLLM, fallback. One entry point spreads
users across the healthy ones. On AWS that would be Global Accelerator in
front of an ALB per region; locally one HAProxy plays both.

- **Two levels of failover.** A dead primary stays in-region: the breaker
  moves to the fallback and clients see nothing. Traffic leaves a region
  only when neither backend answers, which is what `/readyz` reports (503).
  `/healthz` can't be used for this: it says ok as long as the process runs,
  and with it the demo never moves the traffic.
- **Detection costs errors.** The check runs every 5 s and needs two
  failures, the fastest an ALB allows. Until then the sick region's share
  of requests gets 502s. Nothing replays them in the other region, so
  clients need to retry.
- **Quotas are split, not shared.** Each region meters in its own Redis;
  `FORGE_QUOTA_REGIONS=2` makes each enforce half. The price: when one
  region is down, or a tenant only ever lands on one, that tenant gets half
  its quota.
- **The cache stays regional.** The only cost is a lower hit rate.
- **Don't expose `/readyz` or `/metrics`.** The load balancer forwards only
  `/v1/*`; each `/readyz` call makes two upstream requests.

What the simulation doesn't show: distance between regions, TLS, DNS,
Global Accelerator keeping existing connections on a region after it goes
unhealthy, and a provider-wide Gemini outage, which would hit every region's
fallback at once.

## 12. Known limitations (v1)

- Redis is single-node (lab-grade) — Memorystore or Redis Sentinel for
  real use; its failure degrades metering/caching (fail-open) rather
  than serving.
- Breaker state is per-gateway-replica, not shared; replicas discover a
  dead primary independently (bounded by threshold × replicas extra failures).
- Fair queueing shares slots, not token cost (§4); no per-second rate
  limiter distinct from daily quotas.
- Exact-match cache only; semantic cache is a drop-in upgrade point.
- Deployed as a single region with a single GPU node: no cross-zone HA for
  the primary model. Multi-region exists only as a local simulation (§11).
