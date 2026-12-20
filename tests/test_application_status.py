"""Read-only application queries against isolated launch and lease records."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from test_cli_context import invoke
from test_on_demand import ready
from unifier import cli, install
from unifier.on_demand import LaunchGroup


class ApplicationQueries(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "应用 root"
        self.service, self.runtime = ready(self.root)
        self.launch = self.service.show_app("notes")
        self.group = LaunchGroup(self.service, "debian13")
        self.runtime.events.clear()

    def query(self, *args):
        with patch.object(cli, "service_factory", return_value=self.service):
            code, out, err = invoke(["app", *args])
        self.assertEqual((code, err), (0, ""), (out, err))
        payload = json.loads(out)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["state_root"], str(self.root))
        return payload

    def test_catalog_is_sorted_filtered_and_does_not_leak_launch_values(self):
        self.service.store.save_launch({**self.launch, "id": "alpha", "user_alias": "editor",
                                        "env": {"SECRET": "private"}, "argv": ["private"]})
        self.service.store.save_launch({"id": "legacy", "environment_id": "arch"})
        payload = self.query("list", "--json")
        rows = payload["applications"]
        self.assertEqual([r["id"] for r in rows], ["alpha", "legacy", "notes"])
        self.assertEqual([r["user_alias"] for r in rows], ["editor", "legacy", "notes"])
        self.assertNotIn("private", json.dumps(payload))
        self.assertEqual(self.query("list", "--env", "debian13")["applications"],
                         [rows[0], rows[2]])
        self.assertEqual(self.query("list", "--env", "arch")["applications"], [rows[1]])
        self.assertEqual(self.runtime.events, [])

    def test_idle_has_no_runtime_traffic_or_lease_writes(self):
        directory = self.group.path.parent
        directory.rename(directory.with_name("initial-leases"))
        before = set(self.root.rglob("*"))
        with patch.object(self.runtime, "inspect", side_effect=AssertionError("inspect")):
            result = self.query("status", "notes", "--json")
            with patch.object(cli, "service_factory", return_value=self.service):
                self.assertEqual(invoke(["app", "leases", "debian13"])[0], 0)
        self.assertEqual((result["state"], result["leases"]), ("idle", []))
        self.assertEqual(result["application"]["environment_binding"], self.launch["environment_binding"])
        self.assertEqual(set(self.root.rglob("*")), before)
        self.assertEqual(self.runtime.events, [])

    def test_live_unknown_and_exited_tokens_never_trigger_recovery(self):
        token = self.group.acquire("notes", owned_execution=True)
        other = self.group.acquire_project("other", expected_binding=self.launch["environment_binding"])
        self.assertEqual(self.query("status", "notes")["state"], "starting")
        self.group.update_execution(token, state="running", guest={"pid": 24, "start": 56})
        self.runtime.events.clear()
        receipt = {"pid": 24, "start": 56, "token": token, "state": "running",
                   "ownership": "subreaper-v1"}
        before = self.group.path.read_bytes()
        with patch.object(self.runtime, "observe_application", return_value=receipt):
            result = self.query("status", "notes")
            self.assertEqual(result["state"], "running")
            self.assertEqual([r["token"] for r in result["leases"]], [token])
            receipt["start"] += 1
            self.assertEqual(self.query("status", "notes")["state"], "unknown")
            receipt.update(state="exited", start=56, all_children_reaped=True, exit_code=17)
            result = self.query("status", "notes")
            self.assertEqual(result["leases"][0]["state"], "exited")
            self.assertEqual(result["leases"][0]["exit_code"], 17)
        self.assertEqual(before, self.group.path.read_bytes())
        self.assertFalse(any(e[0] in {"start", "stop", "remove"} for e in self.runtime.events))
        self.assertIn(other, self.group.read()["leases"])

    def test_lease_for_replaced_app_or_legacy_lease_cannot_prove_liveness(self):
        token = self.group.acquire("notes", owned_execution=True)
        self.group.update_execution(token, state="running")
        self.service.store.save_launch({**self.launch, "app_instance_uuid": str(uuid.uuid4())})
        with patch.object(self.runtime, "observe_application", side_effect=AssertionError("guest")) as probe:
            replaced = self.query("status", "notes")
            self.assertEqual(replaced["state"], "unknown")
            self.assertEqual(replaced["leases"][0]["reason_code"], "APP_INSTANCE_MISMATCH")
            self.group.save({"leases": {"legacy": {"app_id": "notes", "pid": 99999999, "stamp": 1}}})
            legacy = self.query("status", "notes")
            self.assertEqual(legacy["state"], "unknown")
            self.assertEqual(legacy["leases"][0]["reason_code"], "UNPINNED_LEASE")
            probe.assert_not_called()

    def test_stopped_guest_with_dead_worker_leaves_recoverable_lease(self):
        token = self.group.acquire("notes", owned_execution=True)
        self.group.update_execution(token, state="recovery-required")
        state = self.group.read()
        state["leases"][token].update(pid=99999999, stamp=1)
        self.group.save(state)
        self.service.stop("debian13")
        self.runtime.events.clear()
        with patch.object(self.runtime, "observe_application") as probe:
            report = self.query("status", "notes")
            self.assertEqual(report["state"], "needs-recovery")
            self.assertEqual(report["leases"][0]["state"], "exited")
            probe.assert_not_called()
        self.assertIn(token, self.group.read()["leases"])
        self.assertNotIn("start", [event[0] for event in self.runtime.events])

    def test_unmanaged_legacy_and_rebound_launch_do_not_report_idle(self):
        for difference, reason in (({"on_demand": False}, "UNMANAGED_APPLICATION"),
                                   ({"environment_binding": None}, "UNPINNED_APPLICATION"),
                                   ({"generation": 2}, "BINDING_MISMATCH")):
            with self.subTest(reason=reason):
                self.service.store.save_launch({**self.launch, **difference})
                result = self.query("status", "notes")
                self.assertEqual((result["state"], result["reason_code"]), ("unknown", reason))
        self.assertEqual(self.runtime.events, [])

    def test_changed_lease_during_observation_discards_the_result(self):
        token = self.group.acquire("notes", owned_execution=True)
        self.group.update_execution(token, state="running", guest={"pid": 24, "start": 56})

        def changed(*args, **kwargs):
            self.group.update_execution(token, state="recovery-required")
            return {"pid": 24, "start": 56, "token": token, "state": "running",
                    "ownership": "subreaper-v1"}

        with patch.object(self.runtime, "observe_application", side_effect=changed):
            report = self.query("status", "notes")
        self.assertEqual((report["state"], report["reason_code"]), ("unknown", "STATE_CHANGED"))
        self.assertIsNone(report["leases"])
        self.assertIn(token, self.group.read()["leases"])

    def test_copied_root_cannot_probe_the_original_container(self):
        token = self.group.acquire("notes", owned_execution=True)
        self.group.update_execution(token, state="running")
        record = self.service.store.load("debian13")
        record["runtime"]["project"] = "/another/root"
        self.service.store.save(record, None)
        with patch.object(self.runtime, "inspect") as inspect:
            result = self.query("status", "notes")
            self.assertEqual(result["state"], "unknown")
            self.assertEqual(result["reason_code"], "BINDING_MISMATCH")
            inspect.assert_not_called()

    def test_malformed_runtime_is_not_an_idle_application(self):
        record = self.service.store.load("debian13")
        record["runtime"] = ["invalid"]
        self.service.store.save(record, None)
        result = self.query("status", "notes")
        self.assertEqual(result["state"], "unknown")
        self.assertEqual(result["reason_code"], "BINDING_MISMATCH")

    def test_corrupt_records_fail_closed_without_mutation(self):
        self.group.path.write_text("{")
        with patch.object(cli, "service_factory", return_value=self.service):
            for args, expected in ((["status", "notes"], 1), (["status", "../leak"], 2),
                                   (["list", "--env", "../x"], 2)):
                code, out, err = invoke(["app", *args])
                self.assertEqual(code, expected, err)
                self.assertNotIn("Traceback", err)
            self.assertEqual(self.group.path.read_text(), "{")
            self.group.path.write_text('{"schema_version": 3}')
            self.assertEqual(invoke(["app", "status", "notes"])[0], 1)
            self.service.store.launch_path("broken").write_text("{")
            code, out, err = invoke(["app", "list"])
            self.assertNotEqual(code, 0)
            self.assertIn("broken", err)
        self.assertEqual(self.runtime.events, [])

    def test_ambiguous_default_roots_need_explicit_selection(self):
        other = self.root.parent / "data/unifier"
        ready(other)
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(other.parent)}), \
                patch.object(install, "code_root", return_value=self.root), \
                patch.object(install, "load_catalog", return_value=({}, {})):
            os.environ.pop("UNIFIER_HOME", None)
            for args in (["app", "list"], ["app", "status", "notes"]):
                code, out, err = invoke(args)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("--state-root", err)
                self.assertEqual(invoke([*args, "--help"])[0], 0)
                code, out, err = invoke(["--state-root", str(other), *args])
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["state_root"], str(other))
            os.environ["UNIFIER_HOME"] = str(self.root)
            self.assertEqual(json.loads(invoke(["app", "list"])[1])["state_root"], str(self.root))
