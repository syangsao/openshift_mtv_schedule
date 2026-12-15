# MTV incident: vSphere provider inventory unreachable after operator upgrade

**Date:** 2026-12-15
**Cluster:** OpenShift `luke-syangsao-net` (API `api-luke-syangsao-net:6443`)
**Component:** Migration Toolkit for Virtualization (MTV / Forklift), namespace `openshift-mtv`
**Operator versions:** upgraded `mtv-operator.v2.12.11` → `mtv-operator.v5.0.0` (subscription channel `release-v5.0`) at ~15:22 UTC
**Repo:** [openshift_mtv_schedule](../README.md)

## Symptom

After the operator upgrade, the MTV console showed the vCenter provider's inventory as
unreachable ("cannot reach inventory server"). All plans and network maps referencing the
vCenter providers failed with:

```
Warning  SourceProviderNotReady      plan/test-vm-plans             The source provider does not have the Ready condition.
Warning  DestinationProviderNotReady networkmap/test-vm-vlan60      The destination provider does not have the Ready condition.
```

The inventory web API (route `forklift-inventory-openshift-mtv.apps...`) returned `404`
for every request against the vCenter provider UID:

```
GET /providers/vsphere/<provider-uid>/vms?detail=4       → 404
GET /providers/vsphere/<provider-uid>/datastores?detail=1 → 404
```

This was **not** a network, DNS, certificate, or credential problem — all of those were
verified healthy (see Diagnosis).

## Root cause

When the new 5.0.0 controller started (~15:23 UTC) it reconciled each Provider object and
**deleted the status conditions** (`Ready`, `ConnectionTestSucceeded`, `Validated`,
`InventoryCreated`) from the two vSphere providers, then ended the reconcile
(`reQ=0`) without re-running the connection test or inventory collection:

```
logger=provider|cf8b4 msg="Condition deleted." provider=vcenter01      type=Ready
logger=provider|cf8b4 msg="Condition deleted." provider=vcenter01      type=ConnectionTestSucceeded
logger=provider|cf8b4 msg="Condition deleted." provider=vcenter01      type=Validated
logger=provider|cf8b4 msg="Condition deleted." provider=vcenter01      type=InventoryCreated
logger=provider|cf8b4 msg="Reconcile ended."   provider=vcenter01      reQ=0
```

The OpenShift `host` provider recovered on its own (its collector reloads inline within
seconds), but the vSphere providers never reconnected: no inventory database was created
(`/var/cache/inventory/openshift-mtv/` contained only `host/<uid>.db`), so the inventory
service had nothing to serve → 404 → console reported the inventory server unreachable.

The vSphere providers only re-register when their reconcile is re-triggered by a **spec or
secret change**. Nothing triggers that automatically after an upgrade — hence the manual
fix below. This looks like an upgrade-path bug in 5.0.0; if it reproduces on a later
version, report it to Red Hat.

## Diagnosis

```bash
# 1. Providers missing conditions (the failure signature):
kubectl get providers.forklift.konveyor.io -A -o json | \
  jq -r '.items[] | select([.status.conditions[]?.type] | index("Ready") == null)
         | "\(.metadata.namespace)/\(.metadata.name)"'

# 2. Controller logs show the wipe and the dead-end reconcile:
kubectl logs deploy/forklift-controller -n openshift-mtv --all-containers --since=2h | \
  grep -iE "condition deleted|opening db|collector"

# 3. Inventory service has no DB for the provider:
kubectl exec -n openshift-mtv deploy/forklift-controller -c inventory -- \
  ls -laR /var/cache/inventory

# 4. Rule out connectivity (run from inside the cluster):
kubectl exec -n openshift-mtv deploy/forklift-controller -c main -- \
  getent hosts vcenter01.syangsao.lab          # resolves
kubectl exec -n openshift-mtv deploy/forklift-controller -c main -- \
  curl -sk -o /dev/null -w "%{http_code}\n" https://vcenter01.syangsao.lab/sdk   # any HTTP code = reachable

# 5. Rule out credentials (expect 201):
U=$(kubectl get secret <provider-secret> -n openshift-mtv -o jsonpath='{.data.user}' | base64 -d)
P=$(kubectl get secret <provider-secret> -n openshift-mtv -o jsonpath='{.data.password}' | base64 -d)
kubectl exec -i -n openshift-mtv deploy/forklift-controller -c main -- \
  sh -c 'IFS= read -r U; IFS= read -r P;
         curl -sk -o /dev/null -w "%{http_code}\n" -X POST -u "$U:$P" \
         https://vcenter01.syangsao.lab/api/session' <<< $'# U\n# P'
```

## Fix

Trigger a reconcile per affected provider by touching its secret (the provider controller
watches secrets; the change makes it log `Detected Secret change` and run connection test
+ privilege validation + inventory harvest):

```bash
NS=openshift-mtv
for SECRET in vcenter01-p74bh vcenter01-vddk-mtrcw; do   # one per affected provider
  kubectl annotate secret "$SECRET" -n "$NS" \
    mtv.debug/retrigger="$(date +%s)" --overwrite
done
```

Wait ~10 s, then confirm recovery:

```bash
kubectl get providers.forklift.konveyor.io -A -o json | \
  jq -r '.items[] | "\(.metadata.namespace)/\(.metadata.name): \
    [\(.status.conditions[]?.type + "=" + .status)] | join(",")"'
# expect: ...: ConnectionTestSucceeded=True,Validated=True,InventoryCreated=True,Ready=True

kubectl logs deploy/forklift-controller -n openshift-mtv --all-containers --since=2m | \
  grep -E "collector\|vsphere"   # "Harvest started." / "Run started." per provider
```

Clean up the marker annotation afterwards:

```bash
kubectl annotate secret "$SECRET" -n "$NS" mtv.debug/retrigger-
```

### Stale conditions on archived plans/migrations

Archived plans and canceled migrations keep their old `SourceProviderNotReady` /
`PlanNotReady` conditions forever (they are no longer reconciled). Clear them manually:

```bash
NS=openshift-mtv
for PLAN in test-vm-plans copy-of-test-vm-plans; do
  conds=$(kubectl get plans.forklift.konveyor.io "$PLAN" -n "$NS" -o json | \
    jq -c '[.status.conditions[] | select(.type != "SourceProviderNotReady")]')
  kubectl patch plans.forklift.konveyor.io "$PLAN" -n "$NS" --type=merge \
    --subresource=status -p "{\"status\":{\"conditions\":$conds}}"
done
# same for migrations: filter out "PlanNotReady"
```

Do **not** unarchive the plans to "refresh" them — that would restart real migrations.

## Scripts

- [`../scripts/detect.sh`](../scripts/detect.sh) — lists providers missing the `Ready`
  condition and plans/maps/migrations carrying stale `*NotReady` conditions, across all
  namespaces. Read-only.
- [`../scripts/fix.sh`](../scripts/fix.sh) — annotates each affected provider's secret to
  force a reconcile, waits for the conditions to return, and reports. Idempotent; cleans
  up its marker.

## Verification (2026-12-15, after fix)

| Check | Result |
|---|---|
| Providers with all 4 conditions True | 3/3 (`host`, `vcenter01`, `vcenter01-vddk`) |
| Inventory API `/providers/vsphere/<uid>/...` | 200 with datastore/network data |
| NetworkMaps | all `Ready=True` |
| Stale `NotReady` conditions on plans/migrations | removed |