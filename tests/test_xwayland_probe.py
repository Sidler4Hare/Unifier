import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch

from unifier import xwayland_probe as probe


class XWaylandProbeTests(unittest.TestCase):
    def test_nonlocal_display_does_not_start_worker(self):
        with patch.dict(os.environ, {"DISPLAY": "localhost:10.0"}), patch.object(
            probe.subprocess, "run",
        ) as run:
            self.assertEqual(probe.probe_windows(200, "a" * 64)["status"], "non_local_display")
        run.assert_not_called()

    def test_timeout_is_reported_and_worker_uses_unix_transport(self):
        with patch.dict(os.environ, {"DISPLAY": ":10.0"}), patch.object(
            probe, "process_stamp", return_value=10,
        ), patch.object(
            probe.subprocess, "run", side_effect=subprocess.TimeoutExpired(["worker"], 3),
        ) as run:
            self.assertEqual(probe.probe_windows(200, "a" * 64)["status"], "timeout")
        self.assertIn("unix/:10.0", run.call_args.args[0])
        self.assertTrue(run.call_args.kwargs["env"]["PYTHONPATH"].endswith("/src"))

    def test_nondumpable_peer_requires_proven_host_pid_view(self):
        with patch.object(probe, "_pid_namespace", return_value=None), patch.object(
            probe, "_has_single_namespace_pid", side_effect=[True, True, True, False],
        ):
            self.assertTrue(probe._same_host_pid_namespace(200))
            self.assertFalse(probe._same_host_pid_namespace(200))

    def test_non_xwayland_never_reads_root_window_property(self):
        x11 = Mock()
        x11.is_xwayland.return_value = False
        self.assertEqual(probe._scan(x11, 1, Mock())["status"], "xwayland_unverified")
        x11.property_values.assert_not_called()

    def test_pid_namespace_or_exact_cgroup_subtree_required(self):
        cid = "a" * 64
        root = Path("/cgroup/user.slice", f"libpod-{cid}.scope")
        other = Path("/cgroup/other.slice", f"libpod-{cid}.scope")
        with (patch.object(probe, "_cgroup", side_effect=[root, None]),
              patch.object(probe, "_pid_namespace", side_effect=[(1, 2), (1, 3), (1, 2)])):
            self.assertFalse(probe._ContainerIdentity(200, cid, 12).owns(300))
        with (patch.object(probe, "_pid_namespace", return_value=None),
              patch.object(probe, "_cgroup", side_effect=[root, other / "child", root / "child"])):
            container = probe._ContainerIdentity(200, cid, 12)
            self.assertFalse(container.owns(301))
            self.assertTrue(container.owns(302))

    def test_stale_init_pid_without_bound_cgroup_cannot_authorize_window(self):
        with (patch.object(probe, "_cgroup", return_value=Path("/cgroup/other")),
              patch.object(probe, "_pid_namespace", return_value=(1, 2)),
              patch.object(probe, "process_stamp", return_value=12)):
            container = probe._ContainerIdentity(200, "a" * 64, 12)
            self.assertFalse(container.current())
            self.assertIsNone(container.owns(300))

    def test_reads_only_verified_owner_and_marks_truncated_scan(self):
        x11 = Mock()
        x11.client_pid.side_effect = [100, 200, 200]
        x11.property_values.side_effect = [([11, 22], 4), (b"guest.example", 0)]
        container = Mock()
        container.owns.side_effect = [False, True, True]

        with patch.object(probe, "process_stamp", return_value=12):
            result = probe._scan(x11, 1, container)
        self.assertEqual(result, {
            "status": "observed", "scan_complete": False,
            "windows": [{"id": "0x16", "client_machine": "guest.example"}],
        })
        self.assertEqual(
            [call.args[1] for call in x11.property_values.call_args_list],
            [x11.root.return_value, 22],
        )

    def test_reused_pid_discards_machine_value(self):
        x11 = Mock()
        x11.client_pid.return_value = 200
        x11.property_values.side_effect = [([22], 0), (b"guest.example", 0)]
        container = Mock()
        container.owns.return_value = True
        with patch.object(probe, "process_stamp", side_effect=[12, 13]):
            result = probe._scan(x11, 1, container)
        self.assertEqual(result, {"status": "identity_unavailable", "windows": []})
