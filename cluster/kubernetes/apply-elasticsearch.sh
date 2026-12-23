#!/usr/bin/env bash
# Apply the Elasticsearch cluster with a node count, memory limit and heap, and wait
# until it runs them.
set -euo pipefail

NODES="" MEMORY="" HEAP=""
while [ $# -gt 0 ]; do
  case "$1" in
    --nodes) NODES=$2 ;;
    --memory) MEMORY=$2 ;;
    --heap) HEAP=$2 ;;
    *) echo "Unknown option $1" >&2; exit 2 ;;
  esac
  shift 2
done
# A default for one missing option would silently resize a running cluster
if [ -z "$NODES$MEMORY$HEAP" ]; then
  NODES=4 MEMORY=2Gi HEAP=1g
elif [ -z "$NODES" ] || [ -z "$MEMORY" ] || [ -z "$HEAP" ]; then
  echo "Give --nodes, --memory and --heap together, or none for 4 nodes, 2Gi and 1g" >&2
  exit 2
fi

SSH_OPTS=(-o StrictHostKeyChecking=accept-new -o ConnectTimeout=10)

cd "$(dirname "$0")"
TOOLING_PUBLIC=$(tofu -chdir=../opentofu output -raw tooling_public_ip)
VMS=$(tofu -chdir=../opentofu output -json data_private_ips |
  python3 -c 'import json, sys; print(len(json.load(sys.stdin)))')
# Each node needs its own data VM (pod anti-affinity)
if [ "$NODES" -gt "$VMS" ]; then
  echo "--nodes $NODES is more than the $VMS data VMs" >&2
  exit 1
fi
SPEC=$(python3 render-elasticsearch.py --nodes "$NODES" --memory "$MEMORY" --heap "$HEAP")
# shellcheck disable=SC2029
tooling() { ssh "${SSH_OPTS[@]}" "ubuntu@$TOOLING_PUBLIC" "$@"; }

echo "==> Applying elasticsearch.yaml: $NODES nodes, memory $MEMORY, heap $HEAP"
tooling sudo k3s kubectl apply -f - <<< "$SPEC"

echo "==> Waiting for ECK to run it"
tooling bash -s -- "$NODES" <<'REMOTE'
set -euo pipefail
k() { sudo k3s kubectl "$@"; }
want=$1
for attempt in $(seq 1 90); do
  read -r gen seen phase health nodes <<< "$(k get elasticsearch hons -o jsonpath='{.metadata.generation} {.status.observedGeneration} {.status.phase} {.status.health} {.status.availableNodes}')" || true
  if [ "$gen" = "$seen" ] && [ "$phase" = Ready ] && [ "$health" = green ] && [ "$nodes" = "$want" ]; then
    k get elasticsearch hons
    k get pods -l elasticsearch.k8s.elastic.co/cluster-name=hons -o wide
    exit 0
  fi
  echo "  not yet (attempt $attempt): phase=${phase:-?} health=${health:-?} nodes=${nodes:-0}/$want"
  sleep 20
done
echo "Gave up after 30 minutes" >&2
exit 1
REMOTE
