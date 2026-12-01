from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from unifier import cli, xwayland_diagnostics as diagnostics
from unifier.service import EnvironmentService


class XWaylandDiagnosticsTests(unittest.TestCase):
    def test_matches_file_aliases_and_distinguishes_the_local_name(self):
        observation = {"status": "observed", "windows": [
            {"id": "0x10", "client_machine": "GUEST"},
            {"id": "0x11", "client_machine": "unresolved"},
            {"id": "0x12", "client_machine": "host"},
            {"id": "0x13", "client_machine": None},
        ]}
        with tempfile.TemporaryDirectory() as directory:
            hosts = Path(directory) / "hosts"
            hosts.write_text("192.0.2.1 canonical Guest # ignore unresolved\n"
                             "2001:db8::1 guest\ninvalid-address unresolved\n")
            with (patch.dict(os.environ, {"XDG_SESSION_TYPE": "wayland"}),
                  patch.object(diagnostics, "HOSTS_PATH", hosts),
                  patch.object(diagnostics, "probe_windows", return_value=observation),
                  patch.object(diagnostics, "_kwin", return_value={"status": "observed", "version": "6.8.2"}),
                  patch.object(diagnostics.socket, "gethostname", return_value="HOST")):
                result = diagnostics.describe_xwayland(200, "a" * 64)
            self.assertEqual(result["known_issue"], diagnostics.KWIN_ISSUE)
            resolutions = [window["local_resolution"] for window in result["windows"]]
            self.assertEqual(resolutions, [
                {"status": "hosts_entry", "addresses": ["192.0.2.1", "2001:db8::1"]},
                {"status": "no_hosts_entry", "addresses": []},
                {"status": "local_name"},
                {"status": "hostname_unverified"},
            ])

    def test_unreadable_hosts_and_unverified_compositor_remain_unknown(self):
        observation = {"status": "observed", "windows": [{"id": "0x10", "client_machine": "guest"}]}
        with (patch.dict(os.environ, {"XDG_SESSION_TYPE": "wayland"}),
              patch.object(diagnostics, "_hosts_addresses", return_value=None),
              patch.object(diagnostics, "probe_windows", return_value=observation),
              patch.object(diagnostics, "_kwin", return_value={"status": "unverified", "version": None})):
            result = diagnostics.describe_xwayland(200, "a" * 64)
        self.assertNotIn("known_issue", result)
        self.assertEqual(result["windows"][0]["local_resolution"]["status"], "hosts_unverified")

    def test_x11_session_does_not_query_windows_or_kwin(self):
        with (patch.dict(os.environ, {"XDG_SESSION_TYPE": "x11"}),
              patch.object(diagnostics, "probe_windows") as probe,
              patch.object(diagnostics, "_kwin") as kwin):
            self.assertEqual(diagnostics.describe_xwayland(200, "a" * 64)["status"], "not_wayland")
        probe.assert_not_called()
        kwin.assert_not_called()


class DesktopXWaylandEntryPointTests(unittest.TestCase):
    CID = "a" * 64

    def setUp(self):
        self.record = {"id": "debian13", "desktop": {"env": {}},
                       "environment_uuid": "12345678-1234-4abc-8476-123456789abc",
                       "generation": 1, "runtime": {"container_id": self.CID}}
        self.subject = SimpleNamespace(store=Mock(), _require_owned=Mock())
        self.subject.store.load.return_value = self.record
        self.subject._require_owned.return_value = SimpleNamespace(container_id=self.CID, running=True, pid=200)
        self.subject.desktop_xwayland = lambda env_id: EnvironmentService.desktop_xwayland(self.subject, env_id)
        self.subject.desktop_integration = Mock(return_value={"portal_bridge": "managed"})

    def invoke(self, *flags):
        output = io.StringIO()
        with patch.object(cli, "service_factory", return_value=self.subject), redirect_stdout(output):
            self.assertEqual(cli.main(["env", "desktop-integration", "debian13", *flags]), 0)
        return json.loads(output.getvalue())

    def test_explicit_cli_path_uses_exact_bound_container(self):
        with patch.object(diagnostics, "describe_xwayland", return_value={"status": "timeout", "windows": []}) as probe:
            self.assertEqual(self.invoke("--xwayland"), {
                "environment_id": "debian13", "status": "timeout", "windows": [],
            })
            self.assertEqual(self.invoke(), {"portal_bridge": "managed"})
        probe.assert_called_once_with(200, self.CID)

    def test_stopped_or_replaced_container_never_queries_windows(self):
        with patch.object(diagnostics, "describe_xwayland") as probe:
            self.subject._require_owned.return_value.running = False
            self.assertEqual(self.invoke("--xwayland")["status"], "container_stopped")
            self.subject._require_owned.return_value.container_id = "b" * 64
            self.assertEqual(self.invoke("--xwayland")["status"], "container_unverified")
        probe.assert_not_called()

    def test_observed_windows_are_discarded_when_environment_binding_changes(self):
        changed = {**self.record, "generation": 2}
        self.subject.store.load.side_effect = [self.record, changed]
        with patch.object(diagnostics, "describe_xwayland",
                          return_value={"status": "observed", "windows": [{"id": "0x10"}]}):
            self.assertEqual(self.invoke("--xwayland"), {
                "environment_id": "debian13", "status": "container_unverified", "windows": [],
            })

    def test_diagnostic_cannot_be_combined_with_install_or_repair(self):
        for action in (["--install", "qt6"], ["--repair"]):
            with self.subTest(action=action), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exc:
                    cli.main(["env", "desktop-integration", "debian13", "--xwayland", *action])
                self.assertEqual(exc.exception.code, 2)
