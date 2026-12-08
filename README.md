# Forge, a multi-tenant LLM inference platform

[![CI](https://github.com/harshit-ojha0324/forge/actions/workflows/ci.yml/badge.svg)](https://github.com/harshit-ojha0324/forge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.12-blue)
![GitOps](https://img.shields.io/badge/deploys-ArgoCD-orange?logo=argo&logoColor=white)

An inference gateway + agent runtime on Kubernetes: one OpenAI-compatible
endpoint in front of self-hosted **vLLM** (spot GPU, scale-to-zero) with
**circuit-breaker failover to Gemini**, per-tenant API keys, token quotas,
**weighted fair queueing with per-tenant load shedding**, a Redis response
cache, and full observability. Provisioned by **Terraform** (built and
drilled on GKE in July 2026; now moving to **EKS + Karpenter**), deployed by
**ArgoCD** (a git push is the only deploy mechanism), with **keyless CI**
(OIDC federation, no credentials anywhere) gated by an **eval suite that
includes live failover and tenant-isolation drills**.

**Where it stands:** it runs locally today. The GKE build is archived and the
AWS port isn't applied yet, so nothing is deployed. The fallback in every run
below is a mock that speaks Gemini's OpenAI-compatible API; real Gemini is a
URL and a key away, but hasn't been tested here.

## The demo: kill the primary model server under load

![Failover demo, dashboard timelapse](docs/assets/failover-demo.gif)

*Timelapse of a real run: 12-way concurrent load at ~14 req/s. The primary
(vLLM) is killed mid-run, the breaker trips to OPEN (red), traffic shifts
to the Gemini backend (yellow area), and the client-visible error rate
stays pinned at 0.00%. When the primary comes back, a single half-open
probe closes the breaker and traffic returns home (blue).*

Numbers from that run (local stack, mock model backends, the same
gateway code that ran on GKE; the real-GPU drills are
[further down](#the-drill-repeated-for-real-up-to-a-genuine-spot-preemption)):

| Metric | Value |
|---|---|
| Requests completed | **1,649** |
| Served by fallback during the outage | 565 |
| Client-visible failures (5xx) | **0** |
| p50 / p95 latency | 892 ms / 1,166 ms |
| Recovery mechanism | 1 half-open probe (no thundering herd) |

Reproduce it yourself, no cloud, no GPU, no API keys needed. You need Docker
and Python 3.12:

```bash
python3.12 -m venv services/gateway/.venv   # used by make test and make evals
source services/gateway/.venv/bin/activate  # the demos' load generator needs httpx
pip install -r services/gateway/requirements-dev.txt

make up      # full stack on docker-compose: gateway, mock backends, redis,
             # prometheus, grafana, jaeger
make demo    # 60s load + kill + revive; watch localhost:3000/d/forge-overview
make evals   # the 26-check deploy gate, incl. the failover drill
make demo-regions  # two regions behind a load balancer; one loses every backend
```

`make demo-regions` is the next failure up: not a dead primary, but a region
where nothing can answer. Measured on a laptop with mock backends, 12
concurrent clients that never retry: region b took all the traffic after
about 10 seconds, and region a rejoined by itself about 10 seconds after its
backends came back. In the latest run (Dec 2026) 1,321 requests succeeded and
**129 failed**, all of them before the failover; an earlier run lost 144.
Unlike the in-region failover this one isn't free: see
[architecture.md §11](docs/architecture.md#11-more-than-one-region).

## Architecture

```mermaid
flowchart LR
    subgraph clients [Tenants]
        A["LangGraph agents<br/>(tenant #1)"]
        B["any OpenAI SDK<br/>(tenant #2..n)"]
    end

    A & B -->|"API key · OpenAI protocol"| G

    subgraph cluster ["Kubernetes, Terraform-provisioned · private nodes · Cloud NAT"]
        G["<b>Forge Gateway</b><br/>auth → quota → cache → queue → route"]
        R[("Redis<br/>quotas · response cache")]
        V["vLLM · Qwen2.5-3B<br/>spot T4 · scale-to-zero"]
        M["mock-gemini / Gemini<br/>OpenAI-compat fallback"]
        P["Prometheus"] --> GR["Grafana"]
        J["Jaeger"]
        CD["ArgoCD<br/>app-of-apps"]
    end

    G <--> R
    G -->|"primary (breaker CLOSED)"| V
    G -->|"failover / breaker OPEN"| M
    G -.->|"/metrics"| P
    G -.->|"OTLP traces"| J
    CD -->|"git pull → sync"| G & V & M
```

The request path is ordered deliberately: **auth → quota → cache →
fair admission (per-tenant weighted queueing) → breaker-routed backend →
metering**. Auth first so anonymous
traffic never touches Redis; quota before cache so an exhausted tenant is
out of tokens even for cached answers; cache before admission so hits
don't consume concurrency slots; admission before the backends because
GPU batch capacity is the scarce resource worth protecting.

### Design decisions worth arguing about

- **Breaker, not retries.** During an outage, retry-first makes every
  request pay the connect timeout before failing over. The breaker makes
  "known dead" a free routing decision, and its half-open state sends
  exactly one probe at recovery instead of a herd.
- **Streams fail over only before the first byte.** Once output reached
  the client, replaying on another backend would duplicate or diverge,
  so mid-stream failures terminate honestly and count against the breaker.
- **Shed early, queue small.** A bounded queue absorbs bursts; beyond it
  the gateway 429s immediately with `Retry-After`. Queueing past capacity
  adds latency, never throughput.
- **Noisy neighbors shed alone.** Every tenant gets its own bounded
  queue; freed slots are granted by smooth weighted round-robin, so a
  flooding tenant 429s itself while everyone else keeps their latency.
  Fairness is slot-based (honest limit: not token-cost-based, yet).
- **Services bring their own customers.** A tenant marked `delegate: true`
  names a customer per request in `X-Forge-Subtenant`, and each customer
  gets its own quota, cache and queue with nothing to provision. The trust
  is in the delegate's key, so only keys marked that way may send the
  header. Metrics stay per delegate to keep series bounded.
- **Caller errors never fail over.** A bad request (400, context too
  long) is the caller's fault and passes straight through. 5xx, transport
  errors, garbage 2xx bodies, and an upstream 401/403 (the *gateway's*
  credentials rejected) count against the breaker and fail over: client
  bugs shouldn't look like outages, and the gateway's misconfiguration
  shouldn't look like the client's bad key.
- **Only `temperature=0` is cached, per tenant.** Replaying one sample
  from a sampling distribution silently changes model behaviour. A
  streamed answer is stored once it finishes, and a hit is replayed as a
  stream to streaming clients. The key
  hashes the whole request (`tools`, `response_format`, `seed`, ...) and
  is scoped per tenant, so a hit can't reveal what another tenant asked.
- **Quota checks at admission, charges after the response.** Pre-reserving
  tokens for an unknown-length response rejects legitimate work; the
  bounded overshoot is documented instead.
- **Redis fails open.** Quotas and the cache are conveniences, not
  serving dependencies: if Redis dies, requests still serve (unmetered,
  uncached) and `forge_redis_errors_total` alerts operators, instead of
  a metering store outage becoming a client-facing one.
- **Spot GPU everywhere it's safe.** The breaker is precisely what makes
  a 30-second-notice spot T4 acceptable as the primary backend. Deleting
  the vLLM app scales the GPU pool, and its bill, to zero.

## The GKE build (July 2026, archived)

The platform ran on a GKE cluster provisioned entirely by
[Terraform](infra/gcp/): custom VPC, Cloud NAT, **nodes with no
public IPs**, workload identity (no key files anywhere), a spot CPU pool
for services and a spot T4 pool that autoscales 0→1 only when the vLLM
pod schedules.

Deployment was GitOps end-to-end, and the AWS port keeps it: one `kubectl apply` of the
[ArgoCD root app](deploy/argocd/root-app.yaml), and every service, chart
bump, and config change after that ships by git push (`prune` +
`selfHeal` keep the cluster converged to the repo).

First eval run against the live cluster, before the GPU stage was synced:

```
PASS  prompt/traffic-basic     2.05s via gemini
PASS  prompt/incident-summary  1.44s via gemini
...
24/24 checks passed
DEPLOY GATE: PASS
```

Every check served `via gemini` with `forge_breaker_state 2.0` (OPEN),
the primary backend *didn't exist on the cluster yet*, and no client ever
saw an error. The failover architecture validated itself on day one.

### The drill, repeated for real, up to a genuine spot preemption

The demo above mocks both backends; here the primary was real: the same
gateway on GKE, with actual vLLM serving Qwen2.5-3B on the spot T4. The
fallback was still `mock-gemini`, so these drills prove the failover path, not
Gemini's latency or rate limits. Two escalating drills:

**Drill 1, pod kill.** `kubectl delete pod --grace-period=0 --force`
mid-load, in-flight batched requests and all: 892 requests, 96 via vLLM
before the kill, 796 via the mock fallback after in-request failover, **0 × 5xx**,
p95 2.4 s.

**Drill 2, real preemption.** `gcloud compute instances
simulate-maintenance-event` on the spot node. On Spot VMs this triggers
an actual GCP preemption, so this exercises the whole reclaim path: node
dies, pods evicted, autoscaler provisions a *fresh* T4, driver install,
image pull, model download. Load generator ran **inside the cluster**
(pod-to-service networking, no tunnel in the measurement path):

| Metric | Value |
|---|---|
| Requests completed | 1,032 |
| Served by vLLM until the node was reclaimed | 264 |
| Served by the mock fallback after in-request failover | 768 |
| Client-visible failures (5xx) | **0** |
| p50 / p95 latency | 597 ms / 2.4 s |

The cluster's own Prometheus telling the story: three failover events
(the kill + two preemptions), and the client-visible error rate flat at
zero throughout:

![Cluster Prometheus during the drills](docs/assets/preemption-prometheus.png)

Recovery is hands-off both times: pod reschedules (or a fresh node
provisions), the model reloads, readiness passes, and the breaker's
half-open probe brings traffic home (~5–10 min pod-level, ~10–15 min
node-level; see the [runbook](docs/runbook-gpu-node-loss.md)).

### Moving to AWS (in progress)

The GKE build above is archived in [`infra/gcp/`](infra/gcp/). The AWS
port lives in [`infra/aws/`](infra/aws/) and is written, validated, and
documented, **but not yet applied**. Nothing below has drill numbers yet:

- **EKS 1.35** in a 3-AZ private-node VPC; a spot managed node group for
  services, and **Karpenter** for the GPU: a spot `g4dn.xlarge` (T4)
  that exists only while the vLLM pod is pending or running, capped at
  one GPU by the NodePool's limits.
- **Spot interruptions handled, not just survived**: EventBridge → SQS →
  Karpenter cordons and drains the GPU node inside AWS's 2-minute notice.
  The drill becomes a real **AWS FIS** spot interruption
  ([`fis.tf`](infra/aws/fis.tf)) instead of GCP's maintenance event.
- **Keyless everything**: GitHub OIDC → a push-only IAM role for CI; EKS
  Pod Identity for Karpenter; S3 state with native locking.
- Cost is the honest trade-off: unlike GKE's zonal free tier, the EKS
  control plane always bills, so idle is ~$5/day vs ~$1.60
  ([cost.md](docs/cost.md)).

Setup, GPU day, the FIS drill and teardown order: [docs/aws-setup.md](docs/aws-setup.md).

### CI: evals gate the deploy

[The pipeline](.github/workflows/ci.yml) runs unit tests → boots the full
compose stack → runs the 26-check eval suite **including a live failover
drill** → only then builds and pushes images, and a `promote` job
commits the new immutable tag into the Helm values, which is what ArgoCD
rolls out. CI never touches the cluster; every deploy is a revertable
commit. A gateway regression, a broken chart value, or a failed drill
blocks the artifact from ever existing.

Publishing and promoting are off until the AWS side exists (the `AWS_PUBLISH`
repo variable turns them on), so today CI stops after the evals. The two-region
demo isn't part of CI.

## Observability

The Grafana dashboard and the Prometheus SLO alert rules live once, in
the [gateway chart](deploy/helm/forge-gateway/): the cluster gets them as
a sidecar-labeled ConfigMap and a `PrometheusRule`, and the local stack
mounts the same files. The error-rate SLO (pages at >1%) counts every
client-visible failure: exhausted failover, admission-queue timeouts,
broken streams, unexpected 500s. Breaker-open and per-tenant queue
saturation warn. OpenTelemetry traces go to Jaeger.

| Breaker OPEN, fallback serving, 0.00% errors | Recovered, the full arc in one chart |
|---|---|
| ![Breaker open](docs/assets/dashboard-breaker-open.png) | ![Recovered](docs/assets/dashboard-recovered.png) |

## Multi-tenant fairness, measured

A 40-worker tenant floods the gateway (8 slots) while a 2-worker tenant
works alongside, same run, same 60 seconds. Re-measured in Oct 2026 on
the current code; it matches the original July run to within 2%:

| | flooder (40 workers) | light tenant (2 workers) |
|---|---|---|
| requests served | 681 | 148 |
| shed with 429 + `Retry-After` | 435 | 0 |
| p50 latency | **3,422 ms** (self-inflicted) | **780 ms** (≈ solo baseline) |
| p95 latency | 3,516 ms | 1,132 ms |
| 5xx errors | 0 | 0 |

The flooder's queue pins at its 32-request cap (red tile, yellow line in
*Admission Queue*) and sheds; the light tenant's queue (green) stays near
zero; the error rate holds 0.00% for both:

![Fairness under flood](docs/assets/fairness-demo.png)

The scheduler is smooth weighted round-robin over per-tenant queues:
`weight: 2` in a tenant's config buys ~2× the slot share under
contention, interleaved rather than bursty. The eval gate includes a
`fairness-isolation` check (victim tenant must go 5/5 during a flood),
so this property is CI-enforced, not aspirational.

## Hardening history (all of it real)

This platform has been externally code-reviewed and battle-tested; the
fixes are in git history with regression tests, and each one is teaching
material in [`curriculum/`](curriculum/):

- **Breaker HALF_OPEN wedge** (external review): a half-open probe that
  was a *streaming* request answered with 4xx never resolved the probe,
  leaving the primary permanently disabled. Fixed on both paths +
  regression test.
- **Redis fail-open**: v1.0 shipped with Redis as an accidental hard
  dependency; a dead metering store became a client-facing outage. Now
  quotas/cache degrade gracefully with `forge_redis_errors_total`.
- **`VLLM_PORT` service-link collision**: Kubernetes injects
  `VLLM_PORT=tcp://…` for a Service named `vllm`; vLLM parses it as
  config and crashes. `enableServiceLinks: false`.
- **Single-GPU rolling-update deadlock**: the new pod waits for a GPU
  the old pod won't release until the new one is ready. `strategy:
  Recreate`, failover absorbs the gap.
- **Eval load-profile recalibration**: the deploy gate correctly blocked
  when real-GPU latency breached an SLO calibrated on mocks; the
  harness was measuring 20-way queue latency, not serving latency. Evals
  now encode concurrency as part of the SLO.
- **Secrets hygiene**: tenant keys rotated to an out-of-band Secret
  (git carries only the reference); a committed `tfplan` purged.

**Second audit (Oct 2026).** A full correctness and security pass. Each
finding was confirmed before it was fixed (the gateway bugs by
reproducing them in a test), and the gateway fixes ship with regression
tests:

- **A garbage 2xx wedged the breaker**: a 200 whose body wasn't JSON (a
  proxy error page) escaped as an unhandled 500 with no failover; as a
  half-open probe it never resolved, so the primary stayed off until a
  restart. Now it's a backend failure that fails over.
- **Cross-tenant cache hits**: the key was global and hashed only seven
  fields, so tenant B got (and could detect, via `x-forge-cache: hit`)
  tenant A's answer, and requests differing only in `tools` or
  `response_format` shared an entry. Now per tenant, over the whole
  request.
- **Leaked concurrency slots**: a queued request cancelled in the same
  tick it was granted a slot kept it forever, shrinking capacity by one
  each time. Only on Python 3.11+, and the image runs 3.12.
- **Alerts that never reached the cluster**: the SLO rules were only
  mounted into docker-compose, and the error-rate rule counted on an
  outcome the gateway never emitted. Now a `PrometheusRule` that also counts
  queue timeouts and unexpected 500s.
- **A bypassable gateway**: any pod could call vLLM or Redis directly,
  skipping auth, quotas and fair queueing. NetworkPolicies now admit only
  the gateway, with the VPC CNI's enforcement switched on (EKS silently
  ignores NetworkPolicies otherwise).
- **Smaller ones**: upstream 401/403 fail over instead of telling clients
  their key is invalid; streamed prompts are metered when the upstream
  omits usage; fire-and-forget tasks keep strong references; every image
  runs non-root on a fully locked dependency set; CI actions are pinned
  to commit SHAs.

The same pass cut ~300 lines: one failover loop shared by the unary and
streaming paths, a single source for the dashboard and alert rules, and
dead config and wrappers.

## Repo map

| Path | What it is |
|---|---|
| [`services/gateway/`](services/gateway/) | The inference gateway (FastAPI), breaker, fair queueing, quotas, cache, failover. 55 unit tests. |
| [`services/mock-llm/`](services/mock-llm/) | OpenAI-compatible mock model server with failure injection (`POST /control`) |
| [`services/agent-demo/`](services/agent-demo/) | LangGraph smart-city agent running as tenant #1 |
| [`infra/aws/`](infra/aws/) | EKS, VPC/NAT, Karpenter (spot GPU + interruption queue), ECR, GitHub OIDC CI role, FIS spot drill |
| [`infra/gcp/`](infra/gcp/) | Archived GKE build the drills ran on: VPC/NAT, workload identity, spot node pools, Artifact Registry |
| [`deploy/helm/`](deploy/helm/) | Charts: gateway (+ the Grafana dashboard and SLO alert rules, shared with the local stack), vllm, redis, mock-llm |
| [`deploy/argocd/`](deploy/argocd/) | App-of-apps, the cluster's table of contents in git |
| [`deploy/karpenter/`](deploy/karpenter/) | GPU NodePool + EC2NodeClass (what Karpenter may launch) |
| [`deploy/local/`](deploy/local/) | docker-compose stack mirroring the cluster, and a two-region version (`regions.yml`) |
| [`evals/`](evals/) | The 20-prompt eval set + the deploy-gate script |
| [`loadtest/`](loadtest/) | Python load generator (drives `make demo` / `make loadgen`) |
| [`docs/`](docs/) | [Architecture](docs/architecture.md) · [GPU-loss runbook](docs/runbook-gpu-node-loss.md) · [Cost breakdown](docs/cost.md) · [AWS setup](docs/aws-setup.md) · [GCP setup (archived)](docs/gcp-setup.md) |
| [`curriculum/`](curriculum/) | Rebuild-and-defend learning program with teach-back question banks |

## Cost

Designed to be almost free: local stage is $0; the cloud footprint is
spot-everything and a GPU that only exists while a demo is running
(~$0.20/hr when on). On GKE the zonal control plane was free-tier
credited; on EKS it isn't (~$5/day idle), so the stack is torn down
between sessions. Full
breakdown and teardown discipline in [docs/cost.md](docs/cost.md).

## License

[MIT](LICENSE)
