# MTV: scheduled warm migrations with per-VM cutover

Warm-migrate a set of VMs in **one** migration plan, then cut over the VMs
**one at a time**: each cutover stops only the selected source VM(s) and runs
their final sync, while the remaining VMs keep syncing in the background.

This requires **MTV 5.0+** — the upgrade to `mtv-operator.v5.0.0` is what made
per-VM cutover (`oc mtv cutover plan --vm ...`) available; earlier versions
could only cut over an entire plan at once.

## Live example — luke-syangsao-net (validated 2026-12-15)

The pattern was demonstrated on the luke cluster with plan `single-vm-test`
(namespace `openshift-mtv`): a **warm** migration of three VMs
(`test-vm1`, `test-vm2`, `test-vm3`) from `vcenter01` to the OpenShift
`host` provider. After the initial copy completed (300/300 GB, all VMs
`CopyingPaused`), `test-vm1` was cut over alone while the other two kept
syncing:

```bash
oc mtv get plan --name single-vm-test -n openshift-mtv          # plan summary
oc mtv get plan --name single-vm-test --vms -n openshift-mtv    # per-VM phases
oc mtv cutover plan --name single-vm-test --vm test-vm1 -n openshift-mtv
```

Result: `test-vm1` walked `CreateFinalSnapshot → Finalize → ConvertGuest →
Completed` in ~5 min (pipeline phases Cutover, ImageConversion,
VirtualMachineCreation and WaitForFinalSnapshotConsolidation all succeeded),
while `test-vm2`/`test-vm3` stayed `CopyingPaused` throughout — untouched by
the single-VM cutover.

Two notes from this run:

- The source VM was already **powered off** on vCenter before the migration
  (no power events anywhere in vCenter's 8 h event timeline), so the
  destination VM was created `Stopped` — a faithful reproduction of the
  source power state, not a failure to auto-start. To boot it:
  `kubectl patch vm test-vm1 -n virt-linux --type=merge -p '{"spec":{"running":true}}'`
- Because the source was off, this run exercised the cutover mechanics but
  not the warm-sync benefit; for a true low-downtime test, cut over a VM
  that is powered on and syncing.

## Prerequisites

- [`kubectl-mtv`](https://github.com/kubev2v/mtv-skills/tree/main#prerequisites) —
  the `oc mtv` / `kubectl-mtv` plugin. On this workstation it is installed in
  `/home/syangsao/bin`, which is on `PATH`.
- A healthy MTV 5.0+ installation. Note the 5.0 upgrade itself had a failure
  mode (provider inventory unreachable until a reconcile is re-triggered),
  documented in [docs/incident-2026-12-15-vcenter-inventory-unreachable.md](docs/incident-2026-12-15-vcenter-inventory-unreachable.md).

## Create and run a warm plan

Example — environment variables `$PLAN`, `$SOURCE`, `$NS`; the `--vms` argument
is a TSL query selecting VMs by name:

```bash
# 1. Create a warm migration plan for all VMs whose name starts with "yzamir"
#    (TSL query used for VM selection)
oc mtv create plan --name "$PLAN" --source "$SOURCE" \
  --vms "where name ~= '^yzamir'" \
  --migration-type warm \
  -n "$NS"

# 2. Verify the plan was accepted and is ready
oc mtv get plan --name "$PLAN" -n "$NS"

# 3. Start the (warm) migration — initial copy + background syncs
oc mtv start plan --name "$PLAN" -n "$NS"

# ... wait until the plan reaches the "cutover" pending state (warm migration syncs in background) ...

# 4. Cut over just the yzamir-01 VM to now
#    (--vm limits the cutover to specific VM(s); omitting --cutover defaults to current time)
oc mtv cutover plan --name "$PLAN" --vm yzamir-01 -n "$NS"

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

<details>
<summary><code>oc mtv cutover plan --help</code></summary>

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

</details>

## Recorded incidents

- [2026-12-15 — vSphere provider inventory unreachable after 5.0 operator upgrade](docs/incident-2026-12-15-vcenter-inventory-unreachable.md)
  — root cause, diagnosis commands, secret-touch fix, and recovery verification.