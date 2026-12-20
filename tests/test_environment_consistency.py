"""Offline regressions for shared environment lifetime and journal ownership."""

from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from test_env import _Result, _inspect_body, service_in
from test_file_operations import OperationFixture, _run_cli
from test_packages import PackageBoxes, make_env, package_service
from unifier.errors import UnifierError
from unifier.identity import binding_for
from unifier.on_demand import LaunchGroup
from unifier.runtime import PodmanRuntime


class EnvironmentConsistency(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.service, self.runtime = service_in(Path(temporary.name))
        self.runtime.identities["demo"] = self.runtime.identities["debian13"]
        self.record = self.service.create("debian13", "demo", [])
        self.name = self.record["runtime"]["container_name"]
        self.group = LaunchGroup(self.service, "demo")
        self.runtime.events.clear()

    def test_same_labels_different_id_never_reach_lifecycle_actions(self):
        self.runtime.containers[self.name] = replace(
            self.runtime.containers[self.name], container_id="replacement", running=True)
        for action in (self.service.start, self.service.stop, self.service.remove,
                       lambda env: self.service.run(env, ["true"], workdir=None, env_keys=[])):
            with self.assertRaises(UnifierError):
                action("demo")
        self.assertTrue(self.service.store.exists("demo"))
        self.assertFalse(any(event[0] in {"start", "remove", "exec", "stop"}
                             for event in self.runtime.events))

    def test_app_and_bridge_prevent_removal(self):
        for state in ({"leases": {"token": {"kind": "application"}}},
                      {"leases": {}, "bridge": {"pid": 1}}):
            self.group.save(state)
            with self.assertRaisesRegex(UnifierError, "leases or bridge"):
                self.service.remove("demo")
            self.assertTrue(self.service.store.exists("demo"))
            self.assertIn(self.name, self.runtime.containers)

    def test_incomplete_v3_lease_record_blocks_removal(self):
        self.group.save({"bridge": None})
        with self.assertRaisesRegex(UnifierError, "invalid lease set"):
            self.service.remove("demo")
        self.assertTrue(self.service.store.exists("demo"))
        self.assertIn(self.name, self.runtime.containers)

    def test_no_new_lease_during_temporary_package_start(self):
        with self.service.package_operation_lock("demo"):
            self.service.start("demo")
            with self.assertRaisesRegex(UnifierError, "transaction is in progress"):
                self.group.acquire_project("project", expected_binding=binding_for(self.record))
            self.assertEqual(self.group.read()["leases"], {})
            self.service.stop("demo", package_lock_held=True)
        token = self.group.acquire_project("project", expected_binding=binding_for(self.record))
        self.assertTrue(self.runtime.containers[self.name].running)
        self.group.release(token)
        self.assertFalse(self.runtime.containers[self.name].running)

    def test_inspect_failure_preserves_registration(self):
        for result in (_Result(125, "", "mount: no such file or directory"),
                       _Result(1, "", "Error: no such object: other"), _Result(0, "[]", "")):
            self.service.runtime = PodmanRuntime(lambda *a, **kw: result, check_rootless=False)
            with self.assertRaises(UnifierError):
                self.service.remove("demo")
            self.assertTrue(self.service.store.exists("demo"))

    def test_remove_pins_native_command_to_registered_cid(self):
        cid = "a" * 64
        self.record["runtime"]["container_id"] = cid
        self.service.store.save(self.record, None)
        body = _inspect_body(project=self.record["runtime"]["project"], env_id="demo")
        body["Id"] = cid
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            return _Result(0, json.dumps([body]), "")

        self.service.runtime = PodmanRuntime(runner, check_rootless=False)
        self.service.remove("demo")
        self.assertEqual(calls[-1], ["podman", "rm", "--force", cid])


class HistoryIsolation(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.service, runtime = package_service(Path(temporary.name), PackageBoxes())
        make_env(self.service, runtime, "debian13", "a")
        make_env(self.service, runtime, "fedora44", "b")
        self.store = self.service.store
        self.txn = self.service.install_packages("a", ["hello"])
        self.path = self.store.transaction_path(self.txn["id"])

    def test_old_instance_is_history_but_same_container_drift_blocks(self):
        self.txn.update(phase="running", recovery_required=True)
        self.txn["environment_binding"]["environment_uuid"] = str(uuid.uuid4())
        self.store.save_transaction(self.txn)
        with self.assertRaisesRegex(UnifierError, "recover"):
            self.service.install_packages("a", ["other"])
        self.txn["environment_binding"]["container_id"] = "previous"
        self.store.save_transaction(self.txn)
        before = self.path.read_bytes()
        self.assertEqual(self.service.install_packages("a", ["other"])["phase"], "completed")
        self.assertEqual(before, self.path.read_bytes())

    def test_broken_journal_isolated_only_with_known_owner(self):
        self.path.write_bytes(b"{")
        self.assertIn("transaction_error", self.service.inspect("a"))
        self.assertNotIn("transaction_error", self.service.inspect("b"))
        self.assertEqual(len(self.service.list_summaries()), 2)
        with self.assertRaisesRegex(UnifierError, "unreadable transaction"):
            self.service.install_packages("a", ["other"])
        self.assertEqual(self.service.install_packages("b", ["other"])["phase"], "completed")
        self.path.with_suffix(".owner").unlink()
        with self.assertRaisesRegex(UnifierError, "unknown"):
            self.service.install_packages("b", ["next"])


class RecoveryBoundaries(OperationFixture):
    def test_conflict_returns_failure(self):
        (self.target / "b.txt").write_text("existing")
        record = self.control.copy_file(self.source_root["root_uuid"], "a.txt",
                                        self.target_root["root_uuid"], "b.txt")
        code, output, _ = _run_cli(["file", "recover", record["operation_uuid"]], self.control)
        self.assertEqual(code, 1)
        self.assertIn("CONFLICT", output)

    def test_stage_descriptor_closed_on_journal_error(self):
        opened = []

        def fail(record, parent_fd, descriptor):
            opened.append(descriptor)
            raise OSError("journal failure")

        with patch.object(self.control.operations, "_record_stage", fail):
            self.control.copy_file(self.source_root["root_uuid"], "a.txt",
                                   self.target_root["root_uuid"], "b.txt")
        self.assertEqual(len(opened), 1)
        with self.assertRaises(OSError):
            os.fstat(opened[0])
