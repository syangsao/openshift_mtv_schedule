#!/usr/bin/env bash
# Detect MTV providers whose status conditions were wiped (the signature of the
# post-operator-upgrade failure: controller deletes conditions on restart but never
# re-runs connection test / inventory collection), plus plans/network maps/migrations
# still carrying stale *NotReady conditions.
#
# Read-only. Exit code: 1 if anything affected was found, 0 otherwise.
set -euo pipefail

found=0

echo "== Providers missing the Ready condition =="
providers=$(kubectl get providers.forklift.konveyor.io -A -o json | \
  jq -r '.items[]
         | select(([.status.conditions[]?.type] | index("Ready")) == null)
         | "\(.metadata.namespace)/\(.metadata.name)\ttype=\(.spec.type)\tsecret=\(.spec.secret.name // "-")"')
if [ -n "$providers" ]; then
  echo "$providers"
  found=1
else
  echo "(none)"
fi

echo
echo "== Plans/NetworkMaps/Migrations with stale NotReady conditions =="
stale=$(kubectl get plans.forklift.konveyor.io,networkmaps.forklift.konveyor.io,migrations.forklift.konveyor.io -A -o json | \
  jq -r '.items[]
         | . as $i
         | [$i.status.conditions[]? | select(.type | test("NotReady")) |
            "\($i.kind)/\($i.metadata.namespace)/\($i.metadata.name) \(.type)"]
         | .[]')
if [ -n "$stale" ]; then
  echo "$stale"
  found=1
else
  echo "(none)"
fi

echo
echo "== Inventory caches present (one dir+db per healthy provider) =="
kubectl exec -n openshift-mtv deploy/forklift-controller -c inventory -- \
  sh -c 'ls /var/cache/inventory/*/ 2>/dev/null' 2>/dev/null || echo "(cannot read cache dir)"

exit "$found"