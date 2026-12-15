#!/usr/bin/env bash
# Force re-reconciliation of every Provider that is missing its Ready condition.
#
# Mechanism: the provider controller watches Secrets; annotating the provider's
# secret makes it log "Detected Secret change" and re-run connection test,
# privilege validation, and inventory harvest. Idempotent: only touches providers
# that currently lack conditions, and removes its marker annotation afterwards.
#
# Usage: ./fix.sh [namespace]     # default: all namespaces
set -euo pipefail

get_providers() {
  if [ $# -gt 0 ] && [ -n "$1" ]; then
    kubectl get providers.forklift.konveyor.io -n "$1" -o json
  else
    kubectl get providers.forklift.konveyor.io -A -o json
  fi
}

affected=()
while read -r ns name secret; do
  affected+=("$ns|$name|$secret")
done < <(get_providers "${1:-}" | \
  jq -r '.items[]
         | select(([.status.conditions[]?.type] | index("Ready")) == null)
         | "\(.metadata.namespace) \(.metadata.name) \(.spec.secret.name // "-")"')

if [ ${#affected[@]} -eq 0 ]; then
  echo "No providers with missing conditions. Nothing to do."
  exit 0
fi

for entry in "${affected[@]}"; do
  IFS='|' read -r ns name secret <<<"$entry"
  if [ "$secret" = "-" ]; then
    echo "SKIP $ns/$name: no secret reference (nothing to trigger on)" >&2
    continue
  fi
  echo "==> Triggering reconcile for $ns/$name (secret/$secret)"
  kubectl annotate secret "$secret" -n "$ns" \
    "mtv.debug/retrigger=$(date +%s)" --overwrite >/dev/null
done

echo "Waiting for conditions to return (up to 120s)..."
deadline=$((SECONDS + 120))
while [ $SECONDS -lt $deadline ]; do
  pending=$(get_providers "${1:-}" | \
    jq '[.items[] | select(([.status.conditions[]?.type] | index("Ready")) == null)] | length')
  [ "$pending" = "0" ] && break
  sleep 5
done

echo
echo "== Final provider status =="
get_providers "${1:-}" | \
  jq -r '.items[] | "\(.metadata.namespace)/\(.metadata.name): [\([.status.conditions[]?.type + "=" + .status] | join(","))]"'

# Remove marker annotations
for entry in "${affected[@]}"; do
  IFS='|' read -r ns name secret <<<"$entry"
  [ "$secret" = "-" ] && continue
  kubectl annotate secret "$secret" -n "$ns" mtv.debug/retrigger- >/dev/null 2>&1 || true
done

if [ "${pending:-1}" != "0" ]; then
  echo "WARNING: some providers still lack conditions; check logs:" >&2
  echo "  kubectl logs deploy/forklift-controller -n openshift-mtv --all-containers --since=5m" >&2
  exit 1
fi