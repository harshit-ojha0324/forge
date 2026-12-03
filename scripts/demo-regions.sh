#!/usr/bin/env bash
# Two regions, one entry point: take out every model backend in region a
# mid-load, watch the load balancer move its traffic to region b, then bring
# it back. Region a's gateway stays up throughout, so /healthz says "ok" the
# whole time; only /readyz knows the region can't serve.
set -euo pipefail
cd "$(dirname "$0")/../deploy/local"

DURATION=${DURATION:-75}
KILL_AT=${KILL_AT:-20}
REVIVE_AT=${REVIVE_AT:-45}
KEY="Authorization: Bearer forge-loadtest-localdev-key"

dc() { docker compose -f regions.yml "$@"; }
# Which regions the load balancer is using right now: "ab", "a" or "b".
regions_in_use() {
  for _ in $(seq 20); do
    curl -s -o /dev/null -w '%header{x-forge-region}\n' localhost:8090/v1/models
  done | sort -u | tr -d '\n'
}
trap 'echo "==> removing the two-region stack"; dc down --timeout 2 2> /dev/null' EXIT

echo "==> starting two regions behind a load balancer"
dc up -d --build --quiet-pull

echo "==> waiting for the load balancer to use both regions"
tries=60
until [ "$(regions_in_use)" = ab ]; do
  ((tries--)) || { echo "FAILED: both regions never became healthy"; dc logs --tail 30; exit 1; }
  sleep 1
done

echo "==> ${DURATION}s of load; region a fails at t=${KILL_AT}s and returns at t=${REVIVE_AT}s"
python3 ../../loadtest/loadgen.py --url http://localhost:8090 \
  --duration "$DURATION" --concurrency 12 &
LOADGEN_PID=$!

sleep "$KILL_AT"
echo "==> REGION A LOSES BOTH BACKENDS"
dc stop -t 0 vllm-a gemini-a 2> /dev/null

sleep 3
echo "==> region a  /healthz: $(curl -s -o /dev/null -w '%{http_code}' localhost:8091/healthz)" \
  " /readyz: $(curl -s -o /dev/null -w '%{http_code}' localhost:8091/readyz)"

sleep $((REVIVE_AT - KILL_AT - 3))
DURING=$(regions_in_use)
echo "==> REGION A RETURNS"
dc start vllm-a gemini-a 2> /dev/null

wait "$LOADGEN_PID"
AFTER=$(regions_in_use)

echo
echo "==> regions serving during the outage: $DURING (want b), after it: $AFTER (want ab)"
echo "    The 5xx above are the seconds before the health check failed twice (5s apart)."
[ "$DURING" = b ] && [ "$AFTER" = ab ] || { echo "FAILED: traffic did not move as expected"; exit 1; }

echo
echo "==> each region meters separately and enforces half of the 5,000,000-token quota"
for region in a:8091 b:8092; do
  echo "  ${region%%:*}: $(curl -s -H "$KEY" "localhost:${region##*:}/v1/usage")"
done
