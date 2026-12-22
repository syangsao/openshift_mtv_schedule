#!/usr/bin/env python3
"""
mtv_tui - Terminal UI for per-VM warm-migration cutovers (MTV / Forklift).

Wraps the workflow documented in the repository README:
  * list migration plans and per-VM sync/cutover status
  * start a plan (cold: immediately; warm: optional scheduled cutover);
    plans with no migration yet show status "NotStarted"
  * cut over one or more VMs of a warm plan, immediately or scheduled
  * inspect provider health and run the repo's detect.sh / fix.sh remediation

Design notes:
  * Reads use plain ``kubectl get <crd> -o json`` (stable Kubernetes contract).
    The ``oc mtv get ... --vms`` table output is ANSI-colored and not
    machine-readable, so we query the Forklift CRDs directly and replicate
    the status semantics of kubectl-mtv's pkg/cmd/get/plan/status package:
      - plan Ready     : some status.conditions[type=Ready].status == "True"
      - plan status    : first condition (in array order) whose type is one of
                         Failed/Succeeded/Canceled/Running/Executing and whose
                         status is "True"; "-" otherwise. Plans with no
                         Migration object at all render as "NotStarted"
      - migration type : spec.type if set, else legacy spec.warm boolean
      - running migr.  : migrations whose spec.plan.uid matches the plan UID;
                         the first with conditions[type=Running].status=="True"
                         wins (matching upstream GetRunningMigration)
      - per-VM phase   : migration status.vms[].phase; completion outcome from
                         its conditions (Succeeded/Failed/Canceled/Completed)
      - disk progress  : sum of pipeline[name=DiskTransfer*].progress over all
                         VMs, in MiB (upstream divides by 1024 for GB)
  * Writes go through ``oc mtv start plan`` / ``oc mtv cutover plan`` - the
    documented, supported interface.
  * Provider remediation reuses scripts/detect.sh and scripts/fix.sh verbatim.

Usage:
  mtv_tui.py [-n NAMESPACE] [--context CTX] [-A] [--mock]
             [--auto-refresh SECS] [--timeout SECS]

Environment:
  MTV_KUBECTL, MTV_OC    override the kubectl / oc binaries (default: PATH)
  MTV_TUI_NAMESPACE      default namespace (default: openshift-mtv)
  KUBECONFIG             inherited by all child processes, as usual
"""

import argparse
import curses
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field

PLANS_GVR = "plans.forklift.konveyor.io"
MIGRATIONS_GVR = "migrations.forklift.konveyor.io"
PROVIDERS_GVR = "providers.forklift.konveyor.io"

# Condition types that convey plan status, checked in conditions-array order
# (mirrors kubectl-mtv GetPlanStatus).
STATUS_COND_TYPES = ("Failed", "Succeeded", "Canceled", "Running", "Executing")
# Condition types that convey a VM's terminal outcome (GetVMCompletionStatus).
COMPLETION_COND_TYPES = ("Succeeded", "Failed", "Canceled", "Completed")

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULT_NAMESPACE = "openshift-mtv"


class ClusterError(Exception):
    """Any failure talking to the cluster (bad context, timeout, RBAC...)."""


# --------------------------------------------------------------------------
# Parsing helpers (mirror kubectl-mtv status semantics)
# --------------------------------------------------------------------------

def _get(d, *path):
    """Walk a nested dict; return None if any level is missing/not a dict."""
    cur = d
    for k in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur


def _cond_true(conditions, ctype):
    if not isinstance(conditions, list):
        return False
    return any(isinstance(c, dict) and c.get("type") == ctype
               and c.get("status") == "True" for c in conditions)


def _first_true_condition(conditions, types):
    """First condition of one of `types` with status True, else None."""
    if not isinstance(conditions, list):
        return None
    for c in conditions:
        if isinstance(c, dict) and c.get("status") == "True" \
                and c.get("type") in types:
            return c["type"]
    return None


def _safe_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def plan_status_from_conditions(conditions):
    t = _first_true_condition(conditions, STATUS_COND_TYPES)
    return t if t else "-"


def migration_type_of(plan_obj):
    """spec.type if set, else legacy spec.warm boolean; 'warm' or 'cold'."""
    t = _get(plan_obj, "spec", "type")
    if isinstance(t, str) and t:
        return t
    if _get(plan_obj, "spec", "warm") is True:
        return "warm"
    return "cold"


@dataclass
class PlanRow:
    name: str
    namespace: str
    uid: str
    source: str
    target: str
    mtype: str            # warm | cold
    archived: bool
    ready: bool
    status: str           # Failed/Succeeded/Canceled/Running/Executing/-
    vms_total: int
    vms_completed: int
    vms_succeeded: int
    vms_failed: int
    vms_canceled: int
    disk_completed_mb: int
    disk_total_mb: int
    cutover: str          # display string: raw RFC3339 cutover, or "-"
    started: bool = False  # a Migration object exists for this plan
    spec_vms: list = field(default_factory=list)  # [{name, id}]


@dataclass
class MigrationObj:
    name: str
    uid: str
    plan_uid: str
    created: str
    conditions: list
    vms: list             # status.vms[] raw dicts
    running: bool
    cutover: str          # spec.cutover (RFC3339) when set


def parse_plans(text):
    obj = json.loads(text)
    rows = []
    for it in obj.get("items", []) or []:
        meta = it.get("metadata", {}) or {}
        conds = _get(it, "status", "conditions") or []
        spec_vms = _get(it, "spec", "vms") or []
        spec_vms = [v for v in spec_vms if isinstance(v, dict)]
        rows.append(PlanRow(
            name=meta.get("name", "?"),
            namespace=meta.get("namespace", ""),
            uid=meta.get("uid", ""),
            source=_get(it, "spec", "provider", "source", "name") or "-",
            target=_get(it, "spec", "provider", "destination", "name") or "-",
            mtype=migration_type_of(it),
            archived=bool(_get(it, "spec", "archived")),
            ready=_cond_true(conds, "Ready"),
            status=plan_status_from_conditions(conds),
            vms_total=len(spec_vms),
            vms_completed=0, vms_succeeded=0, vms_failed=0, vms_canceled=0,
            disk_completed_mb=0, disk_total_mb=0,
            cutover="-",
            spec_vms=spec_vms,
        ))
    return rows


def parse_migrations(text):
    obj = json.loads(text)
    out = []
    for it in obj.get("items", []) or []:
        meta = it.get("metadata", {}) or {}
        conds = _get(it, "status", "conditions") or []
        out.append(MigrationObj(
            name=meta.get("name", "?"),
            uid=meta.get("uid", ""),
            plan_uid=_get(it, "spec", "plan", "uid") or "",
            created=meta.get("creationTimestamp", "") or "",
            conditions=conds,
            vms=[v for v in (_get(it, "status", "vms") or []) if isinstance(v, dict)],
            running=_cond_true(conds, "Running"),
            cutover=_get(it, "spec", "cutover") or "",
        ))
    return out


def migration_for_plan(migrations, plan_uid):
    """Return (migration, is_running). Mirrors upstream GetRunningMigration:
    iterate in list order, remember the newest by creationTimestamp, and return
    immediately on the first migration whose Running condition is True."""
    latest, latest_created = None, ""
    for m in migrations:
        if m.plan_uid != plan_uid:
            continue
        if m.created >= latest_created:
            latest, latest_created = m, m.created
        if m.running:
            return m, True
    return latest, False


def vm_completion_result(vm):
    """Terminal outcome of a migration VM, from its conditions ('-' if none)."""
    if not vm:
        return "-"
    t = _first_true_condition(vm.get("conditions"), COMPLETION_COND_TYPES)
    return t if t else "-"


def vm_progress_display(vm):
    """Phase (+ aggregated pipeline %) for one migration VM; '-' if unknown."""
    if not vm:
        return "-"
    phase = vm.get("phase") or ""
    if not phase:
        return "-"
    res = vm_completion_result(vm)
    if res in ("Succeeded", "Completed"):
        return "Completed"
    if res in ("Failed", "Canceled"):
        return res
    completed = total = 0
    for p in vm.get("pipeline") or []:
        if not isinstance(p, dict):
            continue
        prog = p.get("progress")
        if not isinstance(prog, dict):
            continue
        completed += _safe_int(prog.get("completed"))
        total += _safe_int(prog.get("total"))
    if total > 0:
        pct = min(100.0, completed / total * 100.0)
        return "%s (%.0f%%)" % (phase, pct)
    return phase


def compute_vm_stats(migration):
    """(total, completed, succeeded, failed, canceled) - GetVMStats mirror."""
    if not migration:
        return (0, 0, 0, 0, 0)
    vms = migration.vms
    total = len(vms)
    completed = succeeded = failed = canceled = 0
    for v in vms:
        if v.get("phase") != "Completed":
            continue
        completed += 1
        conds = v.get("conditions") or []
        if _cond_true(conds, "Succeeded"):
            succeeded += 1
        elif _cond_true(conds, "Failed"):
            failed += 1
        elif _cond_true(conds, "Canceled"):
            canceled += 1
    return (total, completed, succeeded, failed, canceled)


def disk_progress_mb(migration):
    """(completed, total) in MiB across DiskTransfer pipeline phases."""
    if not migration:
        return (0, 0)
    completed = total = 0
    for v in migration.vms:
        for p in v.get("pipeline") or []:
            if not isinstance(p, dict):
                continue
            name = p.get("name") or ""
            if not name.startswith("DiskTransfer"):
                continue
            prog = p.get("progress")
            if not isinstance(prog, dict):
                continue
            completed += _safe_int(prog.get("completed"))
            total += _safe_int(prog.get("total"))
    return (completed, total)


def format_disk_progress(completed_mb, total_mb):
    if total_mb <= 0:
        return "-"
    pct = min(100.0, completed_mb / total_mb * 100.0)
    return "%.1f%% (%.1f/%.1f GB)" % (
        pct, completed_mb / 1024.0, total_mb / 1024.0)


def enrich_plans_with_migrations(plans, migrations):
    """Mutate PlanRows in place with migration-derived stats (list view).
    Mirrors kubectl-mtv's list rendering: VM counts and disk progress come
    from the migration; the CUTOVER column shows the migration's spec.cutover
    timestamp for warm plans with a running migration, else the type."""
    for p in plans:
        p.cutover = p.mtype
        m, running = migration_for_plan(migrations, p.uid)
        p.started = m is not None
        if m is None:
            # Never started: no Migration object exists (yet). Show an
            # explicit status instead of the ambiguous "-" the condition
            # walk alone would produce.
            p.status = "NotStarted"
            continue
        total, completed, succ, fail, canc = compute_vm_stats(m)
        p.vms_total = total or p.vms_total
        p.vms_completed, p.vms_succeeded = completed, succ
        p.vms_failed, p.vms_canceled = fail, canc
        p.disk_completed_mb, p.disk_total_mb = disk_progress_mb(m)
        if p.mtype == "warm" and running and m.cutover:
            p.cutover = m.cutover
    return plans


@dataclass
class ProviderRow:
    name: str
    namespace: str
    ptype: str
    ready: bool
    secret: str


def parse_providers(text):
    obj = json.loads(text)
    rows = []
    for it in obj.get("items", []) or []:
        meta = it.get("metadata", {}) or {}
        conds = _get(it, "status", "conditions") or []
        rows.append(ProviderRow(
            name=meta.get("name", "?"),
            namespace=meta.get("namespace", ""),
            ptype=_get(it, "spec", "type") or "-",
            ready=_cond_true(conds, "Ready"),
            secret=_get(it, "spec", "secret", "name") or "-",
        ))
    return rows


def parse_cutover_time(raw, now=None):
    """Parse a user-entered cutover time. Returns (rfc3339_string, error).

    Accepts:
      ""                      -> None (means "immediately" / CLI default)
      RFC3339                 -> normalized UTC, e.g. 2026-12-31T23:00:00Z
      "2026-12-31 23:00[:00]" -> treated as local time, converted to UTC
      "+<n>m|h|d"             -> n minutes/hours/days from now
    """
    raw = (raw or "").strip()
    if not raw:
        return None, None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    m = re.fullmatch(r"\+(\d+)\s*([mhd])", raw, re.IGNORECASE)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        delta = {"m": datetime.timedelta(minutes=n),
                 "h": datetime.timedelta(hours=n),
                 "d": datetime.timedelta(days=n)}[unit]
        return (now + delta).strftime("%Y-%m-%dT%H:%M:%SZ"), None
    # Relative-to-local naive datetimes with a space separator.
    txt = raw.replace(" ", "T", 1) if " " in raw and "T" not in raw else raw
    try:
        dt = datetime.datetime.fromisoformat(txt.replace("Z", "+00:00"))
    except ValueError:
        return None, "unrecognized time: %r (try RFC3339, 'YYYY-MM-DD HH:MM', or '+2h')" % raw
    if dt.tzinfo is None:
        dt = dt.astimezone()  # assume local timezone
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), None


# --------------------------------------------------------------------------
# Backends: live cluster vs. offline mock
# --------------------------------------------------------------------------

class Backend:
    """Interface implemented by LiveBackend and MockBackend."""

    def get_json(self, gvr, namespace=None, all_namespaces=False):
        raise NotImplementedError

    def start_plan(self, name, namespace, cutover=None):
        raise NotImplementedError

    def cutover_plan(self, name, namespace, vms=None, cutover=None):
        raise NotImplementedError

    def run_script(self, script_name):
        """Run scripts/<script_name>; returns (exit_code, combined_output)."""
        raise NotImplementedError


class LiveBackend(Backend):
    def __init__(self, kubectl=None, oc=None, context=None, timeout=30):
        self.kubectl = kubectl or os.environ.get("MTV_KUBECTL") \
            or shutil.which("kubectl")
        self.oc = oc or os.environ.get("MTV_OC") \
            or shutil.which("oc") or shutil.which("kubectl-mtv")
        if not self.kubectl:
            raise ClusterError("kubectl not found on PATH (set MTV_KUBECTL)")
        if not self.oc:
            raise ClusterError("oc / kubectl-mtv not found on PATH "
                               "(set MTV_OC or install kubectl-mtv)")
        self.context = context
        self.timeout = timeout

    def _ctx_flags(self):
        return ["--context", self.context] if self.context else []

    def _run(self, argv, timeout=None):
        try:
            p = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout or self.timeout)
        except FileNotFoundError:
            raise ClusterError("binary not found: %s" % argv[0])
        except subprocess.TimeoutExpired:
            raise ClusterError("timed out after %ss: %s"
                               % (timeout or self.timeout, " ".join(argv)))
        if p.returncode != 0:
            lines = [l for l in (p.stderr or p.stdout).strip().splitlines() if l.strip()]
            raise ClusterError(lines[-1] if lines
                               else "exit %d: %s" % (p.returncode, " ".join(argv)))
        return p.stdout

    def get_json(self, gvr, namespace=None, all_namespaces=False):
        argv = [self.kubectl, "get", gvr]
        if all_namespaces:
            argv.append("-A")
        elif namespace:
            argv += ["-n", namespace]
        argv += ["-o", "json"]
        argv += self._ctx_flags()
        try:
            return json.loads(self._run(argv))
        except json.JSONDecodeError as e:
            raise ClusterError("invalid JSON from %s: %s" % (gvr, e))

    def start_plan(self, name, namespace, cutover=None):
        argv = [self.oc, "mtv", "start", "plan", "--name", name, "-n", namespace]
        if cutover:
            argv += ["--cutover", cutover]
        argv += self._ctx_flags()
        return self._run(argv)

    def cutover_plan(self, name, namespace, vms=None, cutover=None):
        argv = [self.oc, "mtv", "cutover", "plan", "--name", name, "-n", namespace]
        if vms:
            argv += ["--vm", ",".join(vms)]
        if cutover:
            argv += ["--cutover", cutover]
        argv += self._ctx_flags()
        return self._run(argv)

    def run_script(self, script_name):
        # Invoke via bash explicitly: the repo does not guarantee the exec bit.
        path = os.path.join(REPO_ROOT, "scripts", script_name)
        if not os.path.isfile(path):
            raise ClusterError("script not found: %s" % path)
        bash = shutil.which("bash") or "/bin/bash"
        try:
            p = subprocess.run([bash, path], capture_output=True, text=True,
                               timeout=max(self.timeout * 4, 120),
                               cwd=REPO_ROOT)
        except subprocess.TimeoutExpired:
            raise ClusterError("%s timed out" % script_name)
        return p.returncode, (p.stdout or "") + (p.stderr or "")


# ---- Mock backend ---------------------------------------------------------

_MOCK_PLAN_UID = "11111111-2222-3333-4444-555555555555"
_MOCK_COLD_UID = "66666666-7777-8888-9999-aaaaaaaaaaaa"
_MOCK_COLD2_UID = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"


def _mock_fixture():
    """Three plans mirroring the lab scenario in README.md:
      single-vm-test      warm, running, 3 VMs at mixed phases
      warm-cutover-demo   warm, Ready, never started
      cold-migration      cold, Ready, never started
    """
    plans = {
        "apiVersion": "v1", "kind": "List",
        "items": [
            {
                "metadata": {"name": "single-vm-test", "namespace": "openshift-mtv",
                             "uid": _MOCK_PLAN_UID,
                             "creationTimestamp": "2026-12-15T09:00:00Z"},
                "spec": {
                    "type": "warm",
                    "provider": {"source": {"name": "my-vcenter"},
                                 "destination": {"name": "host"}},
                    "vms": [
                        {"name": "test-vm1", "id": "vm-1001"},
                        {"name": "test-vm2", "id": "vm-1002"},
                        {"name": "test-vm3", "id": "vm-1003"},
                    ],
                },
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            },
            {
                "metadata": {"name": "warm-cutover-demo", "namespace": "openshift-mtv",
                             "uid": _MOCK_COLD_UID,
                             "creationTimestamp": "2026-12-20T14:00:00Z"},
                "spec": {
                    "type": "warm",
                    "provider": {"source": {"name": "my-vcenter"},
                                 "destination": {"name": "host"}},
                    "vms": [{"name": "web-01", "id": "vm-2001"},
                            {"name": "web-02", "id": "vm-2002"}],
                },
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            },
            {
                "metadata": {"name": "cold-migration", "namespace": "openshift-mtv",
                             "uid": _MOCK_COLD2_UID,
                             "creationTimestamp": "2026-12-21T08:30:00Z"},
                "spec": {
                    "type": "cold",
                    "provider": {"source": {"name": "my-vcenter"},
                                 "destination": {"name": "host"}},
                    "vms": [{"name": "batch-01", "id": "vm-3001"}],
                },
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            },
        ],
    }
    migrations = {
        "apiVersion": "v1", "kind": "List",
        "items": [
            {
                "metadata": {"name": "single-vm-test-20261215",
                             "namespace": "openshift-mtv",
                             "uid": "mig-0001",
                             "creationTimestamp": "2026-12-15T09:00:05Z"},
                "spec": {"plan": {"name": "single-vm-test", "uid": _MOCK_PLAN_UID},
                         "type": "warm"},
                "status": {
                    "conditions": [{"type": "Running", "status": "True"}],
                    "vms": [
                        {"id": "vm-1001", "phase": "Completed",
                         "conditions": [{"type": "Succeeded", "status": "True"}],
                         "pipeline": []},
                        {"id": "vm-1002", "phase": "CopyingPaused",
                         "conditions": [],
                         "pipeline": [{"name": "DiskTransfer",
                                       "progress": {"completed": 153600, "total": 307200}}]},
                        {"id": "vm-1003", "phase": "PendingCopy",
                         "conditions": [],
                         "pipeline": []},
                    ],
                },
            },
        ],
    }
    providers = {
        "apiVersion": "v1", "kind": "List",
        "items": [
            {"metadata": {"name": "my-vcenter", "namespace": "openshift-mtv",
                          "uid": "prov-1"},
             "spec": {"type": "vsphere",
                      "secret": {"name": "my-vcenter-secret"}},
             "status": {"conditions": [{"type": "Ready", "status": "True"}]}},
            {"metadata": {"name": "host", "namespace": "openshift-mtv",
                          "uid": "prov-2"},
             "spec": {"type": "openshift",
                      "secret": {"name": "host-secret"}},
             "status": {"conditions": [{"type": "Ready", "status": "True"}]}},
            {"metadata": {"name": "broken-vcenter", "namespace": "openshift-mtv",
                          "uid": "prov-3"},
             "spec": {"type": "vsphere",
                      "secret": {"name": "broken-vcenter-secret"}},
             "status": {"conditions": []}},
        ],
    }
    return plans, migrations, providers


class MockBackend(Backend):
    """Offline stand-in with realistic mutation semantics, so the whole UI
    (including the cutover phase progression) can be exercised without a
    cluster. Every mutation is also recorded in .actions for tests."""

    def __init__(self):
        self.plans_doc, self.migs_doc, self.prov_doc = _mock_fixture()
        self.actions = []

    # -- read path ----------------------------------------------------------
    def get_json(self, gvr, namespace=None, all_namespaces=False):
        self._advance_phases()
        if gvr == PLANS_GVR:
            return json.loads(json.dumps(self.plans_doc))
        if gvr == MIGRATIONS_GVR:
            return json.loads(json.dumps(self.migs_doc))
        if gvr == PROVIDERS_GVR:
            return json.loads(json.dumps(self.prov_doc))
        raise ClusterError("unknown GVR: %s" % gvr)

    def _find_plan(self, name):
        for p in self.plans_doc["items"]:
            if p["metadata"]["name"] == name:
                return p
        raise ClusterError("plan '%s' not found" % name)

    def _find_migration(self, plan):
        for m in self.migs_doc["items"]:
            if _get(m, "spec", "plan", "uid") == plan["metadata"]["uid"]:
                return m
        return None

    def _advance_phases(self):
        """Each read moves in-flight VMs one step along their cutover chain."""
        for m in self.migs_doc["items"]:
            for v in m.get("status", {}).get("vms", []):
                pending = v.pop("_pending", None)
                if not pending:
                    continue
                nxt = pending[0]
                v["phase"] = nxt
                if nxt == "Completed":
                    conds = v.setdefault("conditions", [])
                    if not any(c.get("type") == "Succeeded" for c in conds):
                        conds.append({"type": "Succeeded", "status": "True"})
                if pending:
                    pending.pop(0)
                    v["_pending"] = pending

    # -- write path ---------------------------------------------------------
    def start_plan(self, name, namespace, cutover=None):
        plan = self._find_plan(name)
        if self._find_migration(plan) is not None:
            raise ClusterError("a migration already exists for plan '%s'" % name)
        mig = {
            "metadata": {"name": "%s-mock" % name, "namespace": namespace,
                         "uid": "mig-%s" % name,
                         "creationTimestamp":
                             datetime.datetime.now(datetime.timezone.utc)
                             .strftime("%Y-%m-%dT%H:%M:%SZ")},
            "spec": {"plan": {"name": name, "uid": plan["metadata"]["uid"]},
                     "type": migration_type_of(plan)},
            "status": {"conditions": [{"type": "Running", "status": "True"}],
                       "vms": []},
        }
        if cutover:
            mig["spec"]["cutover"] = cutover
        for sv in _get(plan, "spec", "vms") or []:
            mig["status"]["vms"].append(
                {"id": sv.get("id", "?"), "phase": "PendingCopy",
                 "conditions": [], "pipeline": [],
                 "_pending": ["CopyingPaused"]})
        self.migs_doc["items"].append(mig)
        self.actions.append(("start", name, cutover))
        return "Successfully started plan '%s'\n" % name

    def cutover_plan(self, name, namespace, vms=None, cutover=None):
        plan = self._find_plan(name)
        if migration_type_of(plan) != "warm":
            raise ClusterError("plan '%s' is not configured for warm migration" % name)
        mig = self._find_migration(plan)
        if mig is None:
            raise ClusterError("no running migration found for plan '%s'" % name)
        if cutover:
            mig["spec"]["cutover"] = cutover
        targets = set(vms) if vms else None
        touched = 0
        for v in mig["status"]["vms"]:
            vid = v.get("id", "")
            named = any(sv.get("id") == vid for sv in _get(plan, "spec", "vms") or [])
            nm = next((sv.get("name") for sv in _get(plan, "spec", "vms") or []
                       if sv.get("id") == vid), None)
            if targets and not ((nm in targets) or (vid in targets)):
                continue
            v["phase"] = "AddFinalCheckpoint"
            v["_pending"] = ["Finalize", "ConvertGuest", "Completed"]
            touched += 1
        if touched == 0:
            raise ClusterError("no matching VMs in plan '%s'" % name)
        self.actions.append(("cutover", name, sorted(targets) if targets else "*", cutover))
        return "Successfully set cutover time for %d VM(s) in plan '%s'\n" % (touched, name)

    def run_script(self, script_name):
        if script_name == "detect.sh":
            return 1, ("[MOCK] == Providers missing the Ready condition ==\n"
                       "openshift-mtv/broken-vcenter\ttype=vsphere\tsecret=broken-vcenter-secret\n\n"
                       "[MOCK] == Plans/NetworkMaps/Migrations with stale NotReady conditions ==\n"
                       "(none)\n")
        if script_name == "fix.sh":
            self.actions.append(("fix", None, None))
            # Simulate the repair: restore the Ready condition.
            for p in self.prov_doc["items"]:
                conds = p.get("status", {}).get("conditions")
                if conds is None:
                    p["status"]["conditions"] = []
                if not _cond_true(p["status"]["conditions"], "Ready"):
                    p["status"]["conditions"].append(
                        {"type": "Ready", "status": "True"})
            return 0, ("[MOCK] ==> Triggering reconcile for "
                       "openshift-mtv/broken-vcenter (secret/broken-vcenter-secret)\n"
                       "[MOCK] Waiting for conditions to return (up to 120s)...\n"
                       "== Final provider status ==\n"
                       "openshift-mtv/my-vcenter: [Ready=True]\n"
                       "openshift-mtv/host: [Ready=True]\n"
                       "openshift-mtv/broken-vcenter: [Ready=True]\n")
        raise ClusterError("unknown script: %s" % script_name)


# --------------------------------------------------------------------------
# Curses application
# --------------------------------------------------------------------------

C_OK, C_WARN, C_ERR, C_INFO, C_DIM, C_HDR = range(6)


class App:
    VIEW_PLANS = "plans"
    VIEW_DETAIL = "detail"
    VIEW_PROVIDERS = "providers"

    def __init__(self, scr, cfg, backend, mock=False):
        self.scr = scr
        self.cfg = cfg
        self.backend = backend
        self.mock = mock

        self.view = self.VIEW_PLANS
        self.plans = []
        self.migrations = []
        self.providers = []
        self.sel_plan = None          # name of plan shown in detail view
        self.cursor = 0
        self.scroll = 0
        self.sel_vms = set()          # selected VM ids (detail view)
        self.msg = ("Welcome - press ? for help", False)
        self.error_screen = None
        self.fatal = None
        self.loaded_at = None
        self.next_tick = time.time() + cfg.auto_refresh
        self.attrs = {C_HDR: curses.A_REVERSE}
        self._init_colors()

        self.H, self.W = scr.getmaxyx()

    # -- colors ------------------------------------------------------------
    def _init_colors(self):
        self.attrs = {C_HDR: curses.A_REVERSE}
        if not curses.has_colors():
            return
        curses.start_color()
        try:
            curses.use_default_colors()
        except curses.error:
            return
        for pair, color in ((C_OK, curses.COLOR_GREEN), (C_WARN, curses.COLOR_YELLOW),
                            (C_ERR, curses.COLOR_RED), (C_INFO, curses.COLOR_CYAN),
                            (C_DIM, curses.COLOR_WHITE)):
            try:
                curses.init_pair(pair, color, -1)
                self.attrs[pair] = curses.color_pair(pair)
            except curses.error:
                pass
        self.attrs[C_DIM] |= curses.A_DIM

    # -- data ---------------------------------------------------------------
    def refresh(self):
        try:
            plans_doc = self.backend.get_json(
                PLANS_GVR, self.cfg.namespace, self.cfg.all_namespaces)
            self.plans = parse_plans(json.dumps(plans_doc))
            migs_doc = self.backend.get_json(
                MIGRATIONS_GVR, self.cfg.namespace, self.cfg.all_namespaces)
            self.migrations = parse_migrations(json.dumps(migs_doc))
            enrich_plans_with_migrations(self.plans, self.migrations)
            self.providers = parse_providers(json.dumps(
                self.backend.get_json(PROVIDERS_GVR, None, True)))
            self.loaded_at = time.time()
            self.error_screen = None
            # Re-resolve cursors/selection against fresh data.
            if self.sel_plan and not any(p.name == self.sel_plan for p in self.plans):
                self.sel_plan = None
                if self.view == self.VIEW_DETAIL:
                    self.view = self.VIEW_PLANS
            self.cursor = max(0, min(self.cursor, len(self.plans) - 1))
        except ClusterError as e:
            self.msg = ("refresh failed: %s" % e, True)
            if not self.plans:
                self.error_screen = str(e)

    def migration_for_current_plan(self):
        plan = self.current_plan()
        if plan is None:
            return None
        m, _ = migration_for_plan(self.migrations, plan.uid)
        return m

    def current_plan(self):
        if not self.sel_plan:
            return None
        for p in self.plans:
            if p.name == self.sel_plan:
                return p
        return None

    def vms_of_current_plan(self):
        """[(name, id, phase_display, result)] for the selected plan."""
        plan = self.current_plan()
        if plan is None:
            return []
        mig = self.migration_for_current_plan()
        by_id = {}
        if mig:
            for v in mig.vms:
                if v.get("id"):
                    by_id[v["id"]] = v
        rows = []
        for sv in plan.spec_vms:
            vid = sv.get("id", "")
            mv = by_id.get(vid)
            rows.append({
                "name": sv.get("name", vid or "?"),
                "id": vid,
                "phase": vm_progress_display(mv),
                "result": vm_completion_result(mv),
            })
        return rows

    # -- rendering ----------------------------------------------------------
    def _addstr(self, y, x, text, attr=0, maxlen=None):
        if y < 0 or y >= self.H or x >= self.W:
            return
        if maxlen is None:
            maxlen = self.W - x
        if maxlen <= 0:
            return
        try:
            self.scr.addstr(y, x, text[:maxlen], attr)
        except curses.error:
            pass

    def draw(self):
        self.H, self.W = self.scr.getmaxyx()
        self.scr.erase()
        if self.fatal:
            self._draw_fatal()
        else:
            self._draw_title()
            if self.error_screen and not self.plans:
                self._draw_error_body()
            elif self.view == self.VIEW_PLANS:
                self._draw_plans()
            elif self.view == self.VIEW_DETAIL:
                self._draw_detail()
            else:
                self._draw_providers()
            self._draw_message()
            self._draw_hints()
        self.scr.refresh()

    def _draw_title(self):
        bits = ["MTV Cutover Console"]
        if self.mock:
            bits.append("[MOCK]")
        if self.cfg.all_namespaces:
            bits.append("ns=*")
        else:
            bits.append("ns=%s" % self.cfg.namespace)
        if self.cfg.context:
            bits.append("ctx=%s" % self.cfg.context)
        if self.auto_refresh_on():
            bits.append("auto=%ds" % self.cfg.auto_refresh)
        if self.loaded_at:
            bits.append("loaded=%s" % time.strftime("%H:%M:%S",
                                                    time.localtime(self.loaded_at)))
        title = " " + "  ".join(bits) + " "
        self._addstr(0, 0, title.ljust(self.W), self.attrs[C_HDR])

    def auto_refresh_on(self):
        return self.cfg.auto_refresh > 0

    def _draw_error_body(self):
        self._addstr(2, 2, "Cannot reach the cluster:", self.attrs[C_ERR] | curses.A_BOLD)
        for i, line in enumerate(self.error_screen.splitlines()[:8]):
            self._addstr(3 + i, 4, line, self.attrs[C_ERR])
        self._addstr(12, 2, "Check: kubectl config current-context   /   KUBECONFIG   /   oc whoami",
                     self.attrs[C_DIM])
        self._addstr(13, 2, "Then press r to retry, q to quit.", self.attrs[C_DIM])

    def _draw_fatal(self):
        self._addstr(1, 2, "INTERNAL ERROR", self.attrs[C_ERR] | curses.A_BOLD)
        for i, line in enumerate(str(self.fatal).splitlines()[:6]):
            self._addstr(3 + i, 2, line, self.attrs[C_ERR])
        self._addstr(10, 2, "Press q to quit.", self.attrs[C_DIM])

    def _draw_message(self):
        text, is_err = self.msg
        attr = self.attrs[C_ERR] if is_err else self.attrs[C_INFO]
        self._addstr(self.H - 2, 0, " " + text, attr, maxlen=self.W - 1)

    def _draw_hints(self):
        hints = {
            self.VIEW_PLANS: "j/k:move  Enter:open  S:start  c:cancel-plan  p:providers  r:refresh  a:auto  ?:help  q:quit",
            self.VIEW_DETAIL: "j/k:move  Space:select VM  c:cutover  s:schedule  S:start  Esc:back  r:refresh  ?:help  q:quit",
            self.VIEW_PROVIDERS: "j/k:move  d:detect  f:fix  Esc:back  r:refresh  ?:help  q:quit",
        }
        self._addstr(self.H - 1, 0, " " + hints[self.view], self.attrs[C_DIM],
                     maxlen=self.W - 1)

    def _table(self, y, headers, rows, widths, flex, cursor=None,
               sel_prefix_fn=None, cell_attr_fn=None):
        """Generic table renderer. rows = list of list[str]."""
        avail = self.W - 2
        widths = list(widths)
        total = sum(widths)
        if flex is not None and total < avail:
            widths[flex] += avail - total
        elif total > avail:
            # Shrink the flexible column first, then truncate overall.
            deficit = total - avail
            shrink = min(deficit, max(0, widths[flex] - 8))
            widths[flex] -= shrink
            total = sum(widths)
            if total > avail:
                scale = avail / total
                widths = [max(4, int(w * scale)) for w in widths]
        xs, x = [], 1
        for w in widths:
            xs.append(x)
            x += w + 1
        # header
        for i, h in enumerate(headers):
            self._addstr(y, xs[i], h.upper(), curses.A_BOLD, maxlen=widths[i])
        y += 1
        for ri, row in enumerate(rows):
            attr = curses.A_REVERSE if ri == cursor else 0
            prefix = ""
            if sel_prefix_fn:
                prefix = sel_prefix_fn(ri)
            for ci, cell in enumerate(row):
                if ci >= len(widths):
                    break
                text = (prefix + cell) if (prefix and ci == 0) else cell
                a = attr
                if cell_attr_fn:
                    ca = cell_attr_fn(ri, ci, cell)
                    if ca:
                        a = attr | ca
                self._addstr(y + ri, xs[ci], text, a, maxlen=widths[ci])
        return y + len(rows)

    def _visible_window(self, n_rows, y_start=2, y_end=None):
        """Return (scroll_offset, visible_count) keeping cursor on screen."""
        y_end = y_end or (self.H - 3)
        cap = max(1, y_end - y_start)
        self.scroll = max(0, min(self.scroll, max(0, n_rows - 1)))
        if self.cursor < self.scroll:
            self.scroll = self.cursor
        elif self.cursor >= self.scroll + cap:
            self.scroll = self.cursor - cap + 1
        return self.scroll, cap

    # -- views ---------------------------------------------------------------
    def _draw_plans(self):
        if not self.plans:
            self._addstr(2, 2, "No migration plans in namespace '%s'." % self.cfg.namespace,
                         self.attrs[C_DIM])
            self._addstr(4, 2, "Create one with:", self.attrs[C_DIM])
            self._addstr(5, 4, "oc mtv create plan --name my-plan --source my-vcenter "
                               "--vms \"where name ~= '^vm'\" --migration-type warm -n %s"
                         % self.cfg.namespace, self.attrs[C_INFO])
            return
        headers = ["NAME", "TYPE", "SOURCE", "TARGET", "VMS", "STATUS", "PROGRESS", "CUTOVER"]
        widths = [24, 6, 14, 12, 9, 11, 24, 20]
        if self.cfg.all_namespaces:
            headers.insert(1, "NAMESPACE")
            widths.insert(1, 14)
        rows = []
        for p in self.plans:
            vms = "%d/%d" % (p.vms_completed, p.vms_total) if p.vms_total else "-"
            if p.vms_total:
                extra = []
                if p.vms_failed:
                    extra.append("F:%d" % p.vms_failed)
                if p.vms_canceled:
                    extra.append("X:%d" % p.vms_canceled)
                if extra:
                    vms += " (%s)" % ",".join(extra)
            row = [p.name, p.mtype, p.source, p.target, vms, p.status,
                   format_disk_progress(p.disk_completed_mb, p.disk_total_mb),
                   p.cutover]
            if self.cfg.all_namespaces:
                row.insert(1, p.namespace)
            rows.append(row)

        def cell_attr(ri, ci, cell):
            if ci == 0:
                return curses.A_BOLD
            header = headers[ci]
            if header == "TYPE" and cell == "warm":
                return self.attrs[C_INFO]
            if header == "STATUS":
                return {"Failed": self.attrs[C_ERR], "Succeeded": self.attrs[C_OK],
                        "Canceled": self.attrs[C_WARN],
                        "Running": self.attrs[C_INFO],
                        "Executing": self.attrs[C_INFO],
                        "NotStarted": self.attrs[C_WARN]}.get(cell)
            if header == "VMS" and cell.startswith("-"):
                return self.attrs[C_DIM]
            return None

        scroll, cap = self._visible_window(len(rows))
        end = self._table(2, headers, rows[scroll:scroll + cap], widths,
                          flex=0, cursor=self.cursor - scroll)
        if end < self.H - 2:
            pass  # leave blank; fine

    def _draw_detail(self):
        plan = self.current_plan()
        if plan is None:
            self._addstr(2, 2, "Plan vanished (deleted or renamed?). Press Esc.",
                         self.attrs[C_ERR])
            return
        mig = self.migration_for_current_plan()
        mtype = plan.mtype
        y = 2
        info = "PLAN: %s   TYPE: %s   %s -> %s   STATUS: %s   READY: %s" % (
            plan.name, mtype, plan.source, plan.target, plan.status,
            "yes" if plan.ready else "no")
        self._addstr(y, 1, info[:self.W - 2], curses.A_BOLD)
        y += 1
        mig_line = "MIGRATION: %s" % (mig.name if mig else "-")
        if mig and mig.running:
            mig_line += "   (running)"
        if plan.mtype == "warm" and mig is not None and mig.cutover:
            mig_line += "   CUTOVER: %s" % mig.cutover
        if plan.archived:
            mig_line += "   [ARCHIVED]"
        self._addstr(y, 1, mig_line[:self.W - 2], self.attrs[C_INFO])
        y += 1
        if mig is None and not plan.archived:
            self._addstr(y, 1, "Not started yet - press S to start this plan.",
                         self.attrs[C_INFO])
            y += 1
        y += 1

        rows = self.vms_of_current_plan()
        if not rows:
            self._addstr(y, 2, "No VMs in this plan yet (check spec.vms).",
                         self.attrs[C_DIM])
            return
        headers = ["VM", "ID", "PHASE / PROGRESS", "RESULT"]
        widths = [24, 12, 34, 12]
        scroll, cap = self._visible_window(len(rows), y_start=y + 1)
        visible = rows[scroll:scroll + cap]
        # _table consumes list-of-lists; project the dicts into row tuples.
        visible_rows = [[r["name"], r["id"], r["phase"], r["result"]]
                        for r in visible]

        def sel_prefix(ri):
            rid = visible[ri]["id"]
            return "* " if rid in self.sel_vms else "  "

        def cell_attr(ri, ci, cell):
            row = visible[ri]
            if ci == 0:
                return curses.A_BOLD
            if ci == 2:
                phase = cell.split(" ")[0]
                if cell == "Completed":
                    return self.attrs[C_OK]
                if cell == "Failed":
                    return self.attrs[C_ERR]
                if cell == "Canceled":
                    return self.attrs[C_WARN]
                if phase in ("PendingCopy", "WaitingForStartup"):
                    return self.attrs[C_DIM]
                if phase in ("CopyingPaused", "Running", "Executing",
                             "AddFinalCheckpoint", "Finalize", "ConvertGuest",
                             "WaitForPowerOff", "WaitForPenultimateSnapshotRemoval"):
                    return self.attrs[C_INFO]
                return None
            if ci == 3:
                return {"Succeeded": self.attrs[C_OK], "Failed": self.attrs[C_ERR],
                        "Canceled": self.attrs[C_WARN],
                        "Completed": self.attrs[C_OK]}.get(cell)
            return None

        self._table(y, headers, visible_rows, widths, flex=2,
                    cursor=self.cursor - scroll if self.cursor < len(rows) else None,
                    sel_prefix_fn=sel_prefix, cell_attr_fn=cell_attr)
        n_sel = len(self.sel_vms)
        self._addstr(self.H - 3, 1,
                     ("%d VM(s) selected - Space toggles, c cuts over" % n_sel
                      if n_sel else "Space selects VMs for cutover")[:self.W - 2],
                     self.attrs[C_DIM])

    def _draw_providers(self):
        if not self.providers:
            self._addstr(2, 2, "No providers found (all namespaces).", self.attrs[C_DIM])
            return
        headers = ["NAME", "NAMESPACE", "TYPE", "READY", "SECRET"]
        widths = [26, 18, 14, 8, 30]
        rows = [[p.name, p.namespace, p.ptype,
                 "yes" if p.ready else "NO", p.secret] for p in self.providers]
        scroll, cap = self._visible_window(len(rows))

        def cell_attr(ri, ci, cell):
            if ci == 3:
                return self.attrs[C_OK] if cell == "yes" else \
                    (self.attrs[C_ERR] | curses.A_BOLD)
            if ci == 0:
                return curses.A_BOLD
            return None

        self._table(2, headers, rows[scroll:scroll + cap], widths,
                    flex=0, cursor=self.cursor - scroll, cell_attr_fn=cell_attr)

    # -- dialogs -------------------------------------------------------------
    @staticmethod
    def _dispose(win):
        """This Python build lacks curses.delwin; clear the dialog window and
        let GC reclaim it. The next full-screen redraw repaints those cells."""
        try:
            win.erase()
            win.refresh()
        except curses.error:
            pass

    def _dialog_win(self, h, w):
        y = max(0, (self.H - h) // 2)
        x = max(0, (self.W - w) // 2)
        win = curses.newwin(h, w, y, x)
        win.box()
        return win

    def _dialog_lines(self, win, title, lines, attr=0):
        h, w = win.getmaxyx()
        try:
            win.addstr(0, max(1, (w - len(title)) // 2), " " + title + " ",
                       curses.A_REVERSE | curses.A_BOLD)
        except curses.error:
            pass
        for i, line in enumerate(lines[:h - 3]):
            try:
                win.addstr(2 + i, 2, line[:w - 4], attr)
            except curses.error:
                pass
        win.refresh()
        win.nodelay(False)

    def info_dialog(self, title, lines, attr=0):
        w = min(max(40, max((len(l) for l in lines), default=20) + 6), self.W - 2)
        h = min(len(lines) + 4, self.H - 2)
        win = self._dialog_win(h, w)
        self._dialog_lines(win, title, lines, attr)
        while True:
            ch = win.getch()
            if ch in (27, ord('q'), ord('Q'), 10, 13, ord(' ')):
                break
        self._dispose(win)
        self.draw()

    def confirm_dialog(self, title, lines):
        h = min(len(lines) + 5, self.H - 2)
        w = min(max(44, max((len(l) for l in lines), default=20) + 6), self.W - 2)
        win = self._dialog_win(h, w)
        self._dialog_lines(win, title, lines + ["", "  [y]es   [n]o / Esc"])
        while True:
            ch = win.getch()
            if ch in (ord('y'), ord('Y')):
                self._dispose(win)
                return True
            if ch in (27, ord('n'), ord('N'), ord('q'), 10, 13):
                self._dispose(win)
                return False

    def prompt_dialog(self, title, initial="", hint=""):
        """Editable single-line input. Returns the string on Enter, None on
        Esc. 'q' etc. are typed literally - only Esc cancels."""
        buf = list(initial)
        while True:
            h = 6
            w = min(max(50, self.W - 10), self.W - 2)
            win = self._dialog_win(h, w)
            try:
                win.addstr(0, max(1, (w - len(title)) // 2), " " + title + " ",
                           curses.A_REVERSE | curses.A_BOLD)
                win.addstr(2, 2, ("".join(buf) + "_")[:w - 4])
                if hint:
                    win.addstr(3, 2, hint[:w - 4], self.attrs[C_DIM])
                win.refresh()
            except curses.error:
                pass
            ch = win.getch()
            if ch in (10, 13):
                self._dispose(win)
                return "".join(buf).strip()
            if ch == 27:
                self._dispose(win)
                return None
            if ch in (8, curses.KEY_BACKSPACE, 127, 263):  # backspaces
                if buf:
                    buf.pop()
            elif ch == 21:  # Ctrl-U clear
                buf.clear()
            elif 32 <= ch < 127:
                buf.append(chr(ch))
            # ignore other keys

    def help_dialog(self):
        lines = [
            "WORKFLOW (per README.md):",
            "  warm-migrate VMs in ONE plan, then cut over",
            "  VMs one at a time while the rest keep syncing.",
            "",
            "PLANS VIEW",
            "  Enter   open selected plan (per-VM status)",
            "  S       start the selected plan",
            "          (never-started plans show status",
            "           'NotStarted'; warm plans ask for a",
            "           cutover time, empty = CLI default +1h;",
            "           already-started plans are refused)",
            "  p       providers view (health + fix.sh flow)",
            "",
            "PLAN DETAIL VIEW",
            "  Space   select/deselect VMs for cutover",
            "  c       cut over selected VMs (or whole plan)",
            "          immediately; the dialog offers scheduling",
            "  s       schedule cutover (+Nh, or RFC3339)",
            "  S       start this plan (when NotStarted)",
            "  Esc     back to plan list",
            "",
            "PROVIDERS VIEW",
            "  d       run scripts/detect.sh (read-only)",
            "  f       run scripts/fix.sh (annotates provider",
            "          secrets to force reconciliation)",
            "",
            "GLOBAL   r:refresh  a:toggle auto-refresh  ?:help  q:quit",
            "",
            "Reads: kubectl get <crd> -o json   Writes: oc mtv ...",
        ]
        self.info_dialog("HELP", lines)

    # -- actions -------------------------------------------------------------
    def do_refresh(self):
        self.refresh()
        self.next_tick = time.time() + self.cfg.auto_refresh

    def do_start_plan(self, plan):
        if plan is None:
            return
        if plan.archived:
            self.msg = ("plan '%s' is archived - unarchive it before starting"
                        % plan.name, True)
            return
        if plan.started:
            self.msg = ("plan '%s' is already started - a migration exists, "
                        "nothing to start" % plan.name, True)
            return
        cutover = None
        if plan.mtype == "warm":
            ans = self.prompt_dialog(
                "Start warm plan '%s'" % plan.name,
                hint="cutover time: RFC3339, +Nh, or empty (= server default +1h)")
            if ans is None:
                return
            cutover, err = parse_cutover_time(ans)
            if err:
                self.msg = (err, True)
                return
        else:
            if not self.confirm_dialog("Start cold plan '%s'" % plan.name,
                                       ["Cold migration begins immediately.",
                                        "Source VMs are powered off during copy.",
                                        ""]):
                return
        try:
            out = self.backend.start_plan(plan.name, self.cfg.namespace, cutover)
            self.msg = (("started plan '%s'%s" % (
                plan.name, " (cutover %s)" % cutover if cutover else "")), False)
            self.do_refresh()
        except ClusterError as e:
            self.msg = ("start failed: %s" % e, True)

    def do_cutover(self, schedule=False):
        plan = self.current_plan()
        if plan is None:
            return
        if plan.mtype != "warm":
            self.msg = ("plan '%s' is cold - cutover applies to warm "
                        "migrations only" % plan.name, True)
            return
        rows = self.vms_of_current_plan()
        sel = [r for r in rows if r["id"] in self.sel_vms]
        if not sel:
            if not self.confirm_dialog(
                    "Cutover ENTIRE plan?",
                    ["No VMs selected - this would stop ALL source VMs",
                     "in plan '%s' and complete their migration." % plan.name,
                     "Tip: Esc, select specific VMs with Space, then press c.",
                     ""]):
                return
            vms = None
        else:
            vms = [r["name"] for r in sel]
        ans = self.prompt_dialog(
            ("Schedule cutover" if schedule else "Cutover now") + " - plan '%s'" % plan.name,
            initial="+1h" if schedule else "",
            hint="time: empty = immediate, or RFC3339 / +Nh" +
                 (" (pre-filled +1h; clear for immediate)" if schedule else ""))
        if ans is None:
            return
        cutover, err = parse_cutover_time(ans)
        if err:
            self.msg = (err, True)
            return
        what = ("VMs: %s" % ", ".join(vms)) if vms else "ALL VMs in the plan"
        if not self.confirm_dialog(
                "Confirm cutover - plan '%s'" % plan.name,
                [what,
                 "when: %s" % (cutover or "immediately"),
                 "",
                 "Source VMs are stopped and the final sync runs.",
                 "Not-yet-cut-over VMs keep syncing (warm).",
                 ""]):
            return
        try:
            self.backend.cutover_plan(plan.name, self.cfg.namespace,
                                      vms=vms, cutover=cutover)
            self.sel_vms.clear()
            self.msg = (("cutover triggered for %s%s" % (
                ", ".join(vms) if vms else "whole plan",
                " at %s" % cutover if cutover else " (immediately)")), False)
            self.do_refresh()
        except ClusterError as e:
            self.msg = ("cutover failed: %s" % e, True)

    def do_run_script(self, script):
        label = {"detect.sh": "detect", "fix.sh": "fix"}[script]
        if script == "fix.sh":
            if not self.confirm_dialog(
                    "Run fix.sh?",
                    ["Annotates provider Secrets to force re-reconciliation,",
                     "then waits (up to 120s) for Ready conditions to return.",
                     "This MUTATES Secret annotations (marker removed after).",
                     ""]):
                return
        try:
            rc, out = self.backend.run_script(script)
        except ClusterError as e:
            self.msg = ("%s failed: %s" % (label, e), True)
            return
        lines = ([l for l in out.splitlines() if l.strip()][:18]
                 or ["(no output)"])
        if rc != 0:
            lines.append("")
            lines.append("(%s exited %d%s)" % (
                script, rc,
                " - issues remain, see output" if script == "fix.sh" else ""))
        self.info_dialog("%s.sh result" % label, lines,
                         attr=self.attrs[C_OK] if rc == 0 else self.attrs[C_WARN])
        if script == "fix.sh" and rc == 0:
            self.do_refresh()

    # -- key handling ---------------------------------------------------------
    def handle_key(self, ch):
        """Returns False to quit."""
        if ch == ord('?'):
            self.help_dialog()
            return True
        if ch in (ord('q'), ord('Q')):
            return False
        if ch == ord('r'):
            self.do_refresh()
            return True
        if ch == ord('a'):
            if self.auto_refresh_on():
                self.cfg.auto_refresh = 0
                self.msg = ("auto-refresh OFF", False)
            else:
                self.cfg.auto_refresh = 15
                self.next_tick = time.time() + 15
                self.msg = ("auto-refresh ON (15s)", False)
            return True
        if ch == curses.KEY_RESIZE:
            self.H, self.W = self.scr.getmaxyx()
            return True

        if self.view == self.VIEW_PLANS:
            return self._key_plans(ch)
        if self.view == self.VIEW_DETAIL:
            return self._key_detail(ch)
        return self._key_providers(ch)

    def _key_plans(self, ch):
        n = len(self.plans)
        if ch in (ord('k'), curses.KEY_UP) and self.cursor > 0:
            self.cursor -= 1
        elif ch in (ord('j'), curses.KEY_DOWN) and self.cursor < n - 1:
            self.cursor += 1
        elif ch in (10, 13) and n:
            self.sel_plan = self.plans[self.cursor].name
            self.view = self.VIEW_DETAIL
            self.cursor = 0
            self.scroll = 0
            self.sel_vms.clear()
        elif ch == ord('S') and n:
            self.do_start_plan(self.plans[self.cursor])
        elif ch == ord('p'):
            self.view = self.VIEW_PROVIDERS
            self.cursor = 0
            self.scroll = 0
            self.do_refresh()
        return True

    def _key_detail(self, ch):
        n = len(self.vms_of_current_plan())
        if ch in (27, ord('b'), ord('B')):
            self.view = self.VIEW_PLANS
            self.sel_plan = None
            self.cursor = 0
            self.scroll = 0
            self.sel_vms.clear()
        elif ch in (ord('k'), curses.KEY_UP) and self.cursor > 0:
            self.cursor -= 1
        elif ch in (ord('j'), curses.KEY_DOWN) and self.cursor < n - 1:
            self.cursor += 1
        elif ch == ord(' '):
            rows = self.vms_of_current_plan()
            if 0 <= self.cursor < len(rows):
                vid = rows[self.cursor]["id"]
                if vid in self.sel_vms:
                    self.sel_vms.discard(vid)
                else:
                    self.sel_vms.add(vid)
        elif ch == ord('c'):
            self.do_cutover(schedule=False)
        elif ch == ord('s'):
            self.do_cutover(schedule=True)
        elif ch == ord('S'):
            self.do_start_plan(self.current_plan())
        return True

    def _key_providers(self, ch):
        n = len(self.providers)
        if ch == 27:
            self.view = self.VIEW_PLANS
            self.cursor = 0
            self.scroll = 0
        elif ch in (ord('k'), curses.KEY_UP) and self.cursor > 0:
            self.cursor -= 1
        elif ch in (ord('j'), curses.KEY_DOWN) and self.cursor < n - 1:
            self.cursor += 1
        elif ch == ord('d'):
            self.do_run_script("detect.sh")
        elif ch == ord('f'):
            self.do_run_script("fix.sh")
        return True

    # -- main loop -----------------------------------------------------------
    def run(self):
        self.scr.keypad(True)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if hasattr(curses, "set_escdelay"):
            try:
                curses.set_escdelay(50)  # don't stall waiting for Esc sequences
            except curses.error:
                pass
        if self.H < 12 or self.W < 50:
            self._too_small()
            return
        self.refresh()
        while True:
            try:
                self.draw()
                self.scr.timeout(250)
                ch = self.scr.getch()
                if ch == curses.ERR:
                    if self.auto_refresh_on() and time.time() >= self.next_tick:
                        self.do_refresh()
                    continue
                if not self.handle_key(ch):
                    return
            except KeyboardInterrupt:
                return
            except curses.error as e:
                self.fatal = "curses: %s" % e
                self._fatal_loop()
                return
            except Exception as e:  # keep the TUI alive on logic errors
                self.fatal = "%s: %s" % (type(e).__name__, e)
                self._fatal_loop()
                return

    def _fatal_loop(self):
        while True:
            self.draw()
            self.scr.timeout(500)
            ch = self.scr.getch()
            if ch in (ord('q'), 27):
                return

    def _too_small(self):
        while True:
            self.scr.erase()
            self._addstr(1, 1, "Terminal too small (%dx%d); need at least 50x12."
                         % (self.W, self.H), self.attrs[C_ERR])
            self._addstr(3, 1, "Resize the terminal, or press q to quit.",
                         self.attrs[C_DIM])
            self.scr.refresh()
            self.scr.timeout(500)
            ch = self.scr.getch()
            if ch in (ord('q'), 27):
                return


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

class Config:
    def __init__(self, args):
        self.namespace = args.namespace
        self.context = args.context
        self.all_namespaces = args.all_namespaces
        self.auto_refresh = args.auto_refresh
        self.timeout = args.timeout


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        prog="mtv-tui",
        description="Terminal UI for MTV per-VM warm-migration cutovers.")
    ap.add_argument("-n", "--namespace",
                    default=os.environ.get("MTV_TUI_NAMESPACE", DEFAULT_NAMESPACE),
                    help="namespace holding the plans (default: %(default)s)")
    ap.add_argument("--context", default=None,
                    help="kubeconfig context (passed through to kubectl/oc)")
    ap.add_argument("-A", "--all-namespaces", action="store_true",
                    help="list plans across all namespaces")
    ap.add_argument("--mock", action="store_true",
                    help="use built-in sample data (no cluster required)")
    ap.add_argument("--auto-refresh", type=int, default=15, metavar="SECS",
                    help="auto-refresh interval in seconds, 0 disables (default: 15)")
    ap.add_argument("--timeout", type=int, default=30, metavar="SECS",
                    help="per-command timeout in seconds (default: 30)")
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    cfg = Config(args)
    if args.mock:
        backend = MockBackend()
    else:
        try:
            backend = LiveBackend(context=args.context, timeout=args.timeout)
        except ClusterError as e:
            print("error: %s" % e, file=sys.stderr)
            print("hint: check 'kubectl config current-context', KUBECONFIG,",
                  "or use --mock for a demo without a cluster.", file=sys.stderr)
            return 2
    try:
        return curses.wrapper(lambda scr: App(scr, cfg, backend,
                                              mock=args.mock).run())
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())