"""Public CLI entry points, root precedence and guest argv boundaries."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from unifier import cli, install
from unifier.errors import UnifierError


ROOT = Path(__file__).resolve().parents[1]


def invoke(argv):
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


class CommandRoot(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "隔离 root"
        self.other = Path(temporary.name) / "other"
        env = patch.dict(os.environ, {"UNIFIER_HOME": str(self.other)})
        env.start()
        self.addCleanup(env.stop)

    def test_installed_and_legacy_entry_points_resolve_both_command_types(self):
        # A bad inherited value must not be evaluated ahead of an explicit root.
        env = {**os.environ, "UNIFIER_HOME": "relative", "PYTHONPATH": str(ROOT / "src")}
        entries = [[str(ROOT / "bin/unifier")], [sys.executable, "-m", "unifier"],
                   [sys.executable, "-m", "multilinux"],
                   [sys.executable, str(ROOT / "tools/unifier.py")],
                   [sys.executable, str(ROOT / "tools/ml.py")]]
        for entry in entries:
            with self.subTest(entry=entry):
                args = [*entry, "--state-root", str(self.root)]
                result = subprocess.run([*args, "language", "zh-CN"], env=env,
                                        cwd=self.root.parent, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads((self.root / "settings.json").read_text())["language"], "zh-CN")
                help_text = subprocess.check_output([*args, "--help"], env=env, cwd=self.root.parent,
                                                    text=True, timeout=10)
                self.assertIn("用法", help_text)
                self.assertIn("--state-root", help_text)
                result = subprocess.run([*args, "app", "list"], cwd=self.root.parent, env=env,
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)["state_root"], str(self.root))
        self.assertFalse(self.other.exists())
        self.assertFalse((self.root / ".lab").exists())

    def test_root_selection_is_scoped_and_worker_receives_selected_root(self):
        with patch("unifier.on_demand.subprocess.Popen") as popen:
            from unifier.on_demand import supervised_open
            popen.return_value.wait.return_value = 0

            def worker(args):
                service = cli.service_factory()
                self.assertEqual(service.root, self.root)
                self.assertEqual(install.installation_root(), self.root)
                self.assertEqual(os.environ["UNIFIER_HOME"], str(self.other))
                with patch.object(service, "validate_app_binding"):
                    supervised_open(service, args.id, ["--help"])
                raise UnifierError("stop here")

            with patch.object(cli, "cmd_app_open", worker):
                code, _, err = invoke([f"--state-root={self.root}", "app", "open", "notes"])
            self.assertEqual(code, 1, err)
            self.assertIn("stop here", err)
            self.assertEqual(popen.call_args.kwargs["env"]["UNIFIER_HOME"], str(self.root))
        self.assertEqual(install.state_root(), self.other)
        self.assertEqual(install.installation_root(), self.other)

    def test_bad_paths_and_duplicate_root_fail_before_dispatch(self):
        with patch.object(cli, "service_factory", side_effect=AssertionError("dispatched")):
            for args in (["--state-root"], ["--state-root="], ["--state-root", "../outside"],
                         ["--state-root", "/a\nb"], ["--state-root", str(self.root),
                                                       "--state-root=/other"]):
                with self.subTest(args=args):
                    code, out, err = invoke([*args, "env", "list"])
                    self.assertEqual((code, out), (2, ""))
                    self.assertIn("--state-root", err)
        self.assertFalse(self.root.exists())

    def test_default_roots_stay_distinct_for_legacy_and_installed_dispatch(self):
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(self.root)}), \
                patch.object(install, "code_root", return_value=self.other), \
                patch.object(cli, "cmd_list", side_effect=lambda args: install.state_root()):
            os.environ.pop("UNIFIER_HOME", None)
            self.assertEqual(cli.main(["env", "list"]), self.other)
            self.assertEqual(cli.main(["env", "list"], installed=True), self.root / "unifier")
            self.assertNotIn("UNIFIER_HOME", os.environ)
            self.assertEqual(install.state_root(), self.other)

    def test_environment_guest_argv_and_return_code_survive_global_options(self):
        guest = ["printf", "", "--state-root", "/guest", "--json", "--help", "--"]
        with patch.object(cli, "service_factory") as factory:
            factory.return_value.run.return_value = 17
            self.assertEqual(cli.main(["--state-root", str(self.root), "env", "run",
                                       "demo", "--env", "LANG", "--", *guest]), 17)
            factory.return_value.run.assert_called_once_with("demo", guest, workdir=None, env_keys=["LANG"])


class DomainHelp(unittest.TestCase):
    def test_help_matches_special_run_parsers_and_respects_boundaries(self):
        with patch.object(cli, "service_factory", side_effect=AssertionError("runtime")), \
                patch.object(cli, "session_factory", side_effect=AssertionError("session")):
            for path in (["env", "run"], ["project", "run"], ["pkg", "recover"],
                         ["project", "session", "show"], ["status"]):
                with self.subTest(path=path):
                    code, help_text, err = invoke(["help", *path])
                    self.assertEqual((code, err), (0, ""))
                    self.assertTrue(help_text)
                    self.assertEqual(invoke([*path, "--help"]), (0, help_text, ""))
                    if path[-1] == "run":
                        self.assertEqual(invoke([*path, "demo", "--help"]), (0, help_text, ""))
            self.assertIn("--integration", invoke(["help", "project", "run"])[1])
            self.assertNotIn("_worker", invoke(["help", "app"])[1])

    def test_project_integration_is_checked_before_running_exact_argv(self):
        guest = ["cmd", "", "--state-root", "/guest", "--help", "--"]
        with patch.object(cli, "session_factory") as sessions, \
                patch.object(cli, "integration_factory") as integrations:
            sessions.return_value.projects.show.return_value = {"project_uuid": "p"}
            sessions.return_value.run.return_value = {"returncode": 19}
            args = ["project", "run", "doc", "--integration", "abc", "--", *guest]
            self.assertEqual(invoke(args), (19, "", ""))
            integrations.return_value.validate_launcher.assert_called_once_with(
                "abc", project_uuid="p", app_id=None)
            sessions.return_value.run.assert_called_once_with(
                "doc", guest, cwd=None, env_keys=[], tty=False, integration_uuid="abc")
            integrations.return_value.validate_launcher.side_effect = UnifierError("revoked")
            self.assertEqual(invoke(args)[0], 1)
            self.assertEqual(sessions.return_value.run.call_count, 1)
