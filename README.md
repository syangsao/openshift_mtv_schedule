# MTV: scheduled warm migrations with per-VM cutover

Warm-migrate a set of VMs in **one** migration plan, then cut over the VMs
**one at a time**: each cutover stops only the selected source VM(s) and runs
their final sync, while the remaining VMs keep syncing in the background.

This requires **MTV 5.0+** — the upgrade to `mtv-operator.v5.0.0` is what made
per-VM cutover (`oc mtv cutover plan --vm ...`) available; earlier versions
could only cut over an entire plan at once.

## Live example — OpenShift lab cluster (validated 2026-12-15)

The pattern was demonstrated on our OpenShift lab cluster with plan
`single-vm-test` (namespace `openshift-mtv`): a **warm** migration of three
VMs (`test-vm1`, `test-vm2`, `test-vm3`) from the vCenter source to the
OpenShift `host` provider. After the initial copy completed (300/300 GB, all VMs
`CopyingPaused`), VMs were cut over one at a time while the rest kept
syncing:

```bash
oc mtv get plan --name single-vm-test -n openshift-mtv          # plan summary
oc mtv get plan --name single-vm-test --vms -n openshift-mtv    # per-VM phases
oc mtv cutover plan --name single-vm-test --vm test-vm1 -n openshift-mtv
```

All three runs finished `Succeeded`, and the not-yet-cut-over VMs stayed
`CopyingPaused` throughout — a single-VM cutover never touches them:

| Run | Source state at cutover | Cutover path | Outcome |
|---|---|---|---|
| `test-vm1` | powered off beforehand | `CreateFinalSnapshot → Finalize → ConvertGuest → Completed` | done in ~5 min; destination created **Stopped** (faithful to source) |
| `test-vm2` | **running**, guest online | `WaitForPowerOff → AddFinalCheckpoint → Finalize → ConvertGuest → Completed` | done in **4 min**; destination **auto-started, Ready 2 s after creation** |
| `test-vm3` | powered off beforehand | `WaitForPenultimateSnapshotRemoval → Finalize → ConvertGuest → Completed` | done in **~22 min** (residual-delta re-import dominated); destination **Stopped** (faithful) |

Findings:

- **MTV reproduces the source power state at the destination.** Powered-off
  source → destination created `Stopped`; running source → destination
  auto-starts. To boot a stopped migrated VM manually:
  `kubectl patch vm <name> -n virt-linux --type=merge -p '{"spec":{"running":true}}'`
- For a running source, cutover gracefully stops the guest first
  (`WaitForPowerOff`), snapshots the last delta (`AddFinalCheckpoint`), then
  converts and creates the destination. Of the 4-minute unavailability window,
  disk `ImageConversion` (~2.3 min) dominates; the guest was down ~3 min 40 s
  (source stopped → destination Ready).
- A messy initial copy makes for a slow cutover: `test-vm3`'s DataVolume had
  stalled `Paused` all day (its `DiskTransfer` only completed at 19:19 UTC),
  so the cutover re-imported the residual delta from a `checkpoint-snapshot`
  of the source disk — ~22 min end to end vs ~4–5 min for the clean copies.
  If a cutover looks slow, check the `importer-*-checkpoint-snapshot-*` pod
  and the DataVolume %: transferring slowly ≠ hung.
- `oc mtv` is just the `kubectl-mtv` plugin (kubev2v/forklift) discovered on
  PATH: `oc` and `kubectl` both exec `kubectl-mtv <args…>` with your
  kubeconfig identity — a thin client over the Forklift CRDs, no separate
  service. See [Prerequisites](#prerequisites).

## Prerequisites

- [`kubectl-mtv`](https://github.com/kubev2v/mtv-skills/tree/main#prerequisites) —
  the `oc mtv` / `kubectl-mtv` plugin. On this workstation it is installed in
  `~/bin`, which is on `PATH`.
- A healthy MTV 5.0+ installation. Note the 5.0 upgrade itself had a failure
  mode (provider inventory unreachable until a reconcile is re-triggered),
  documented in [docs/incident-2026-12-15-vcenter-inventory-unreachable.md](docs/incident-2026-12-15-vcenter-inventory-unreachable.md).

## Create and run a warm plan

Set the variables once — every step below, including the cutover, reuses
the same plan name (substitute your own values):

```bash
# Set once; every step below reuses them:
export NS=openshift-mtv           # namespace holding the providers
export SOURCE=my-vcenter          # source vCenter provider name
export PLAN=warm-cutover-demo     # one plan name, shared by every step

# 1. Create a warm migration plan for the selected VMs
#    (TSL query selects the VMs by name)
oc mtv create plan --name "$PLAN" --source "$SOURCE" \
  --vms "where name ~= '^test-vm'" \
  --migration-type warm \
  -n "$NS"

# 2. Verify the plan was accepted and is ready
oc mtv get plan --name "$PLAN" -n "$NS"

# 3. Start the (warm) migration — initial copy + background syncs
oc mtv start plan --name "$PLAN" -n "$NS"

# ... wait until the plan reaches the "cutover" pending state (warm migration syncs in background) ...

# 4. Cut over just one VM to now — same $PLAN as every step above
#    (--vm limits the cutover to specific VM(s); omitting --cutover defaults to current time)
oc mtv cutover plan --name "$PLAN" --vm test-vm1 -n "$NS"

# 5. Verify per-VM status
oc mtv get plan --name "$PLAN" --vms -n "$NS"
```

## Cut over VMs one at a time

Key mechanics (from the CLI help below):

- Cutover **stops the source VM(s)** and performs the final sync to complete
  their migration. Until a VM is cut over it keeps running on the source and
  syncs in the background (warm migration).
- `--vm` limits the cutover to specific VMs in the plan (by name or ID);
  **all listed VMs get the same cutover time**. Omit it to cut over the whole
  plan.
- `--cutover <RFC3339 timestamp>` schedules the cutover; omitting it defaults
  to immediately.

Reference — `oc mtv cutover plan --help`:

```text
Trigger cutover for warm migration plans.

Cutover stops the source VMs and performs the final sync to complete the migration.
Use this to manually trigger cutover for warm migrations, or to reschedule
a cutover time. If no cutover time is specified, it defaults to immediately.

Use --vm to limit the cutover to specific VMs in the plan (by name or ID)
instead of the whole plan. All listed VMs get the same cutover time.

Usage:
  kubectl-mtv cutover plan [flags]

Aliases:
  plan, plans

Examples:
  # Trigger immediate cutover
  kubectl-mtv cutover plan --name my-warm-migration

  # Schedule cutover for a specific time
  kubectl-mtv cutover plan --name my-warm-migration --cutover 2026-12-31T23:00:00Z

  # Schedule cutover for specific VMs only
  kubectl-mtv cutover plan --name my-warm-migration --cutover 2026-12-31T23:00:00Z --vm vm-1

  # Trigger immediate cutover for specific VMs only
  kubectl-mtv cutover plan --name my-warm-migration --vm vm-1,vm-2

  # Cutover all warm migration plans
  kubectl-mtv cutover plans --all

  # Cutover multiple plans
  kubectl-mtv cutover plans --name plan1,plan2,plan3
```

## Terminal UI

`tui/mtv_tui.py` wraps this workflow in a curses TUI — plan list, per-VM
cutover selection, scheduled/immediate cutover, plan start, and the provider
repair flow from `scripts/detect.sh` / `scripts/fix.sh`. Stdlib Python only
(3.8+), no dependencies:

```bash
python3 tui/mtv_tui.py                          # namespace defaults to openshift-mtv
python3 tui/mtv_tui.py -n my-ns --context lab   # explicit namespace/context
python3 tui/mtv_tui.py --mock                   # offline demo with sample data
```

| Key | Action |
|---|---|
| `Enter` | open selected plan → per-VM phase table |
| `Space` | select/deselect VMs for cutover |
| `c` | cut over selected VMs immediately (dialog offers scheduling) |
| `s` | schedule cutover (`+Nh`, RFC3339, or empty = now) |
| `S` | start the selected plan - unstarted plans show status `NotStarted`; already-started plans are refused; warm plans prompt for cutover time (list or detail view) |
| `p` | providers view: `d` runs detect.sh, `f` runs fix.sh |
| `r` / `a` | refresh / toggle 15s auto-refresh |
| `?` | help overlay |

Architecture notes:

- Reads go through `kubectl get <crd> -o json` against the Forklift CRDs —
  stable Kubernetes contract, no parsing of colored table output. Status
  semantics mirror `kubectl-mtv`'s `pkg/cmd/get/plan/status` package exactly
  (condition array order decides plan status; migrations link to plans via
  `spec.plan.uid`; disk progress sums `DiskTransfer*` pipeline phases).
- Writes go through `oc mtv start plan` / `oc mtv cutover plan` — the same
  documented interface as everywhere else in this repo.
- Provider repair shells out to `scripts/detect.sh` / `scripts/fix.sh`
  verbatim, so there is one source of truth for the remediation logic.
- `--mock` runs the whole UI against in-memory fixtures (including simulated
  cutover phase progression), which is also how the tests exercise it:

```bash
python3 -m unittest discover -s tests -v   # parser unit tests + PTY smoke tests
```

The smoke tests drive the real curses app in a pseudo-terminal with keystrokes
(`tests/test_smoke.py`), so they run anywhere Python does — no cluster needed.

## Recorded incidents

- [2026-12-15 — vSphere provider inventory unreachable after 5.0 operator upgrade](docs/incident-2026-12-15-vcenter-inventory-unreachable.md)
  — root cause, diagnosis commands, secret-touch fix, and recovery verification.