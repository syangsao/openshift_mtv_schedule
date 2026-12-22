"""Unit tests for the parsing/status semantics of tui/mtv_tui.py.

Fixtures mirror real Kubernetes List JSON for the Forklift CRDs, shaped after
the field accessors used by kubectl-mtv's pkg/cmd/get/plan/status package.
"""

import datetime
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tui"))

import mtv_tui  # noqa: E402


def list_doc(items):
    return json.dumps({"apiVersion": "v1", "kind": "List", "items": items})


def plan_item(name="p1", uid="uid-1", ns="openshift-mtv", mtype=None,
              warm=False, conditions=None, vms=None, archived=False):
    spec = {"provider": {"source": {"name": "src-vcenter"},
                         "destination": {"name": "host"}},
            "vms": vms if vms is not None else [{"name": "vm-a", "id": "id-a"}]}
    if mtype is not None:
        spec["type"] = mtype
    if warm:
        spec["warm"] = True
    if archived:
        spec["archived"] = True
    return {
        "metadata": {"name": name, "namespace": ns, "uid": uid,
                     "creationTimestamp": "2026-12-15T09:00:00Z"},
        "spec": spec,
        "status": {"conditions": conditions if conditions is not None
                   else [{"type": "Ready", "status": "True"}]},
    }


def mig_item(name="mig-1", uid="m-1", plan_uid="uid-1",
             created="2026-12-15T09:00:05Z", conditions=None, vms=None,
             cutover=None):
    spec = {"plan": {"name": "p1", "uid": plan_uid}}
    if cutover:
        spec["cutover"] = cutover
    return {
        "metadata": {"name": name, "namespace": "openshift-mtv", "uid": uid,
                     "creationTimestamp": created},
        "spec": spec,
        "status": {"conditions": conditions if conditions is not None
                   else [{"type": "Running", "status": "True"}],
                   "vms": vms if vms is not None else []},
    }


class TestPlanParsing(unittest.TestCase):
    def test_basic_fields(self):
        doc = list_doc([plan_item(mtype="warm")])
        plans = mtv_tui.parse_plans(doc)
        self.assertEqual(len(plans), 1)
        p = plans[0]
        self.assertEqual(p.name, "p1")
        self.assertEqual(p.namespace, "openshift-mtv")
        self.assertEqual(p.uid, "uid-1")
        self.assertEqual(p.source, "src-vcenter")
        self.assertEqual(p.target, "host")
        self.assertEqual(p.mtype, "warm")
        self.assertTrue(p.ready)
        self.assertFalse(p.archived)
        self.assertEqual(len(p.spec_vms), 1)

    def test_legacy_warm_boolean(self):
        doc = list_doc([plan_item(warm=True)])
        self.assertEqual(mtv_tui.parse_plans(doc)[0].mtype, "warm")

    def test_type_field_wins_over_legacy(self):
        doc = list_doc([plan_item(mtype="cold", warm=True)])
        self.assertEqual(mtv_tui.parse_plans(doc)[0].mtype, "cold")

    def test_default_cold(self):
        doc = list_doc([plan_item()])
        self.assertEqual(mtv_tui.parse_plans(doc)[0].mtype, "cold")

    def test_ready_requires_true_condition(self):
        doc = list_doc([plan_item(conditions=[{"type": "Ready", "status": "False"}])])
        self.assertFalse(mtv_tui.parse_plans(doc)[0].ready)

    def test_status_follows_condition_array_order(self):
        # Upstream GetPlanStatus returns the FIRST condition (in array order)
        # whose type matches and status is True - NOT a fixed precedence.
        conds = [
            {"type": "Ready", "status": "True"},
            {"type": "Running", "status": "True"},
            {"type": "Failed", "status": "True"},
        ]
        doc = list_doc([plan_item(conditions=conds)])
        self.assertEqual(mtv_tui.parse_plans(doc)[0].status, "Running")

        # Same two conditions, opposite order -> opposite result, proving the
        # outcome is driven by array position, not by type precedence.
        conds2 = [
            {"type": "Failed", "status": "True"},
            {"type": "Running", "status": "True"},
        ]
        doc = list_doc([plan_item(conditions=conds2)])
        self.assertEqual(mtv_tui.parse_plans(doc)[0].status, "Failed")

        conds3 = [
            {"type": "Running", "status": "True"},
            {"type": "Failed", "status": "True"},
        ]
        doc = list_doc([plan_item(conditions=conds3)])
        self.assertEqual(mtv_tui.parse_plans(doc)[0].status, "Running")

    def test_status_dash_when_only_ready(self):
        doc = list_doc([plan_item(conditions=[{"type": "Ready", "status": "True"}])])
        self.assertEqual(mtv_tui.parse_plans(doc)[0].status, "-")

    def test_empty_list(self):
        self.assertEqual(mtv_tui.parse_plans(list_doc([])), [])

    def test_archived_flag(self):
        doc = list_doc([plan_item(archived=True)])
        self.assertTrue(mtv_tui.parse_plans(doc)[0].archived)


class TestMigrationMatching(unittest.TestCase):
    def _migs(self):
        return mtv_tui.parse_migrations(list_doc([
            mig_item(name="older", uid="m-old", created="2026-12-14T09:00:00Z"),
            mig_item(name="newer", uid="m-new", created="2026-12-15T09:00:00Z"),
        ]))

    def test_matches_by_plan_uid(self):
        migs = self._migs()
        m, running = mtv_tui.migration_for_plan(migs, "uid-1")
        self.assertIsNotNone(m)
        self.assertTrue(running)  # fixture defaults to Running=True

    def test_no_match_returns_none(self):
        m, running = mtv_tui.migration_for_plan(self._migs(), "other-uid")
        self.assertIsNone(m)
        self.assertFalse(running)

    def test_latest_wins_without_running(self):
        migs = mtv_tui.parse_migrations(list_doc([
            mig_item(name="older", uid="m-old", created="2026-12-14T09:00:00Z",
                     conditions=[]),
            mig_item(name="newer", uid="m-new", created="2026-12-15T09:00:00Z",
                     conditions=[]),
        ]))
        m, running = mtv_tui.migration_for_plan(migs, "uid-1")
        self.assertEqual(m.name, "newer")
        self.assertFalse(running)

    def test_first_running_wins_even_if_older(self):
        # Mirrors upstream GetRunningMigration: early-returns on the first
        # Running=True even when a newer migration exists later in the list.
        migs = mtv_tui.parse_migrations(list_doc([
            mig_item(name="running-old", uid="m-old",
                     created="2026-12-14T09:00:00Z",
                     conditions=[{"type": "Running", "status": "True"}]),
            mig_item(name="newer-not-running", uid="m-new",
                     created="2026-12-15T09:00:00Z", conditions=[]),
        ]))
        m, running = mtv_tui.migration_for_plan(migs, "uid-1")
        self.assertEqual(m.name, "running-old")
        self.assertTrue(running)


class TestVMStats(unittest.TestCase):
    def test_counts(self):
        vms = [
            {"id": "1", "phase": "Completed",
             "conditions": [{"type": "Succeeded", "status": "True"}]},
            {"id": "2", "phase": "Completed",
             "conditions": [{"type": "Failed", "status": "True"}]},
            {"id": "3", "phase": "Completed",
             "conditions": [{"type": "Canceled", "status": "True"}]},
            {"id": "4", "phase": "CopyingPaused", "conditions": []},
        ]
        m = mtv_tui.MigrationObj(name="m", uid="u", plan_uid="p", created="",
                                 conditions=[], vms=vms, running=True, cutover="")
        self.assertEqual(mtv_tui.compute_vm_stats(m), (4, 3, 1, 1, 1))

    def test_disk_progress_sums_disktransfer_phases(self):
        vms = [
            {"id": "1", "phase": "x", "pipeline": [
                {"name": "DiskTransfer", "progress": {"completed": 100, "total": 300}},
                {"name": "ImageConversion", "progress": {"completed": 9, "total": 9}},
            ]},
            {"id": "2", "phase": "y", "pipeline": [
                {"name": "DiskTransfer-other", "progress": {"completed": 50, "total": 100}},
            ]},
        ]
        m = mtv_tui.MigrationObj(name="m", uid="u", plan_uid="p", created="",
                                 conditions=[], vms=vms, running=True, cutover="")
        self.assertEqual(mtv_tui.disk_progress_mb(m), (150, 400))

    def test_format_disk_progress(self):
        self.assertEqual(mtv_tui.format_disk_progress(153600, 307200),
                         "50.0% (150.0/300.0 GB)")
        self.assertEqual(mtv_tui.format_disk_progress(0, 0), "-")

    def test_completion_result(self):
        vm = {"conditions": [{"type": "Succeeded", "status": "True"}]}
        self.assertEqual(mtv_tui.vm_completion_result(vm), "Succeeded")
        self.assertEqual(mtv_tui.vm_completion_result(None), "-")
        self.assertEqual(mtv_tui.vm_completion_result({"conditions": []}), "-")

    def test_progress_display(self):
        m = mtv_tui.MigrationObj
        vm_done = {"phase": "Completed",
                   "conditions": [{"type": "Succeeded", "status": "True"}]}
        self.assertEqual(mtv_tui.vm_progress_display(vm_done), "Completed")
        vm_prog = {"phase": "CopyingPaused", "conditions": [],
                   "pipeline": [{"name": "DiskTransfer",
                                "progress": {"completed": 153600, "total": 307200}}]}
        self.assertEqual(mtv_tui.vm_progress_display(vm_prog), "CopyingPaused (50%)")
        vm_bare = {"phase": "PendingCopy", "conditions": []}
        self.assertEqual(mtv_tui.vm_progress_display(vm_bare), "PendingCopy")
        self.assertEqual(mtv_tui.vm_progress_display(None), "-")

    def test_enrich_cutover_column(self):
        plans = mtv_tui.parse_plans(list_doc([
            plan_item(name="warm-run", uid="u1", mtype="warm"),
            plan_item(name="warm-idle", uid="u2", mtype="warm"),
            plan_item(name="cold1", uid="u3", mtype="cold"),
        ]))
        migs = mtv_tui.parse_migrations(list_doc([
            mig_item(name="mr", uid="m1", plan_uid="u1",
                     cutover="2026-12-31T23:00:00Z"),
            mig_item(name="mi", uid="m2", plan_uid="u2",
                     conditions=[], cutover="2026-12-31T23:00:00Z"),
        ]))
        mtv_tui.enrich_plans_with_migrations(plans, migs)
        by_name = {p.name: p for p in plans}
        # warm + running + spec.cutover -> timestamp shown
        self.assertEqual(by_name["warm-run"].cutover, "2026-12-31T23:00:00Z")
        # warm + NOT running -> type only, even though migration carries cutover
        self.assertEqual(by_name["warm-idle"].cutover, "warm")
        self.assertEqual(by_name["cold1"].cutover, "cold")


class TestNotStartedStatus(unittest.TestCase):
    def test_no_migration_renders_not_started(self):
        plans = mtv_tui.parse_plans(list_doc([
            plan_item(name="fresh", uid="u1",
                      conditions=[{"type": "Ready", "status": "True"}]),
        ]))
        self.assertEqual(plans[0].status, "-")   # pre-enrich: condition-derived
        mtv_tui.enrich_plans_with_migrations(plans, [])
        self.assertFalse(plans[0].started)
        self.assertEqual(plans[0].status, "NotStarted")

    def test_migration_marks_started_and_keeps_condition(self):
        plans = mtv_tui.parse_plans(list_doc([
            plan_item(name="go", uid="u1",
                      conditions=[{"type": "Running", "status": "True"}]),
        ]))
        migs = mtv_tui.parse_migrations(list_doc([
            mig_item(name="mg", uid="m1", plan_uid="u1",
                     conditions=[{"type": "Running", "status": "True"}]),
        ]))
        mtv_tui.enrich_plans_with_migrations(plans, migs)
        self.assertTrue(plans[0].started)
        self.assertEqual(plans[0].status, "Running")

    def test_existing_migration_but_not_running_is_still_started(self):
        # A migration that exists but whose Running condition is absent (e.g.
        # finished or stalled) still counts as "started"; the status column
        # keeps whatever the conditions say.
        plans = mtv_tui.parse_plans(list_doc([
            plan_item(name="done", uid="u1", conditions=[]),
        ]))
        migs = mtv_tui.parse_migrations(list_doc([
            mig_item(name="mg", uid="m1", plan_uid="u1", conditions=[]),
        ]))
        mtv_tui.enrich_plans_with_migrations(plans, migs)
        self.assertTrue(plans[0].started)
        self.assertEqual(plans[0].status, "-")


class TestProviderParsing(unittest.TestCase):
    def test_ready_and_secret(self):
        doc = list_doc([
            {"metadata": {"name": "pv1", "namespace": "ns1", "uid": "x"},
             "spec": {"type": "vsphere", "secret": {"name": "sec"}},
             "status": {"conditions": [{"type": "Ready", "status": "True"}]}},
            {"metadata": {"name": "pv2", "namespace": "ns1", "uid": "y"},
             "spec": {"type": "openshift"},
             "status": {"conditions": []}},
        ])
        provs = mtv_tui.parse_providers(doc)
        self.assertEqual(len(provs), 2)
        self.assertTrue(provs[0].ready)
        self.assertEqual(provs[0].secret, "sec")
        self.assertFalse(provs[1].ready)
        self.assertEqual(provs[1].secret, "-")


class TestCutoverTimeParsing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tz_saved = os.environ.get("TZ")
        os.environ["TZ"] = "UTC"
        time.tzset()

    @classmethod
    def tearDownClass(cls):
        if cls.tz_saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = cls.tz_saved
        time.tzset()

    def test_empty_means_default(self):
        val, err = mtv_tui.parse_cutover_time("")
        self.assertIsNone(val)
        self.assertIsNone(err)
        val, err = mtv_tui.parse_cutover_time("   ")
        self.assertIsNone(val)

    def test_rfc3339_z(self):
        val, err = mtv_tui.parse_cutover_time("2026-12-31T23:00:00Z")
        self.assertEqual(val, "2026-12-31T23:00:00Z")
        self.assertIsNone(err)

    def test_rfc3339_offset_normalized_to_utc(self):
        val, err = mtv_tui.parse_cutover_time("2026-12-31T23:00:00+02:00")
        self.assertEqual(val, "2026-12-31T21:00:00Z")
        self.assertIsNone(err)

    def test_naive_local_treated_as_local(self):
        # TZ=UTC in this process, so local == UTC here.
        val, err = mtv_tui.parse_cutover_time("2026-12-31 23:30:00")
        self.assertEqual(val, "2026-12-31T23:30:00Z")
        self.assertIsNone(err)

    def test_relative_forms(self):
        now = datetime.datetime(2026, 12, 22, 12, 0, 0,
                               tzinfo=datetime.timezone.utc)
        val, err = mtv_tui.parse_cutover_time("+90m", now=now)
        self.assertEqual(val, "2026-12-22T13:30:00Z")
        val, err = mtv_tui.parse_cutover_time("+2h", now=now)
        self.assertEqual(val, "2026-12-22T14:00:00Z")
        val, err = mtv_tui.parse_cutover_time("+1d", now=now)
        self.assertEqual(val, "2026-12-23T12:00:00Z")

    def test_invalid_rejected(self):
        val, err = mtv_tui.parse_cutover_time("tomorrow-ish")
        self.assertIsNone(val)
        self.assertIn("unrecognized time", err)

    def test_garbage_offset_rejected(self):
        val, err = mtv_tui.parse_cutover_time("2026-13-99T99:99:99Z")
        self.assertIsNone(val)
        self.assertIsNotNone(err)


if __name__ == "__main__":
    unittest.main()