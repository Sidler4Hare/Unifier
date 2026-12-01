"""Offline regression for Leap target admission and its native commands."""

from pathlib import Path
import tempfile
import tomllib
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from unifier.catalog import require_runnable
from unifier.errors import UnifierError
from unifier.packages import DRIVERS, driver_for, explain_native_error, package_command
from unifier.package_transaction import run_native
from unifier.routing import route_package
from unifier.runtime import ExecResult


ROOT = Path(__file__).resolve().parents[1]
TARGET = "opensuse-leap161"


class LeapCandidate(unittest.TestCase):
    def test_registered_leap_routes_rpm_and_executes_only_the_pinned_target(self):
        fixture = tomllib.loads((ROOT / "fixtures/opensuse-leap161/target-candidate.toml").read_text())
        target = fixture["targets"][TARGET]
        fedora = tomllib.loads((ROOT / "config/targets.toml").read_text())["targets"]["fedora44"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "probe.rpm"
            path.write_bytes(b"\xed\xab\xee\xdb")
            routed = route_package(path, {"fedora44": fedora, TARGET: target})
            self.assertIsNone(routed["target"])
            self.assertEqual(routed["candidates"], ["fedora44", TARGET])
            self.assertEqual(route_package(path)["candidates"], ["fedora44", TARGET])
        self.assertEqual(require_runnable(TARGET, target)["family"], "suse")
        self.assertIs(driver_for({"target": TARGET, "system": target}), DRIVERS["zypper"])
        with self.assertRaises(UnifierError):
            require_runnable("opensuse-tumbleweed", target)

    def test_zypper_native_transactions_and_pty(self):
        driver = DRIVERS["zypper"]
        incoming = "/tmp/ml-incoming/vendor file.rpm"
        for steps, expected in (
            (driver.install(["hello"]), ["install", "hello"]),
            (driver.update(), ["update"]),
            (driver.remove(["hello"]), ["remove", "hello"]),
        ):
            with self.subTest(command=expected):
                self.assertEqual(len(steps), 1)
                argv, timeout = steps[0]
                self.assertGreater(timeout, 0)
                self.assertEqual(package_command(argv, interactive=False),
                                 ["zypper", "--non-interactive", *expected])
                self.assertEqual(package_command(argv, interactive=True), ["zypper", *expected])
        verify, install = driver.local(incoming, dependencies=["python3"])
        self.assertEqual(verify[0], ["rpmkeys", "--define", "_pkgverify_level all", "--checksig", incoming])
        self.assertEqual(package_command(install[0], offline=True, interactive=False),
                         ["zypper", "--non-interactive", "--no-remote", "install", "python3", incoming])
        self.assertEqual(package_command(["rpm", "-q", "--non-interactive"], interactive=True),
                         ["rpm", "-q", "--non-interactive"])

    def test_fedora_and_leap_share_rpm_queries(self):
        for driver in (driver_for("fedora44"), DRIVERS["zypper"]):
            with self.subTest(driver=driver.name):
                self.assertEqual(driver.package_files("hello"), ["rpm", "-ql", "hello"])
                self.assertEqual(driver.local_name("/tmp/a b.rpm"),
                                 ["rpm", "-qp", "--qf", "%{NAME}\\n", "/tmp/a b.rpm"])
                self.assertEqual(driver.database_audit(), ["rpm", "--verifydb"])
                self.assertEqual(driver.query("hello"), ["rpm", "-q", "--qf",
                                 "%{NAME}\t%{VERSION}-%{RELEASE}.%{ARCH}\n", "hello"])
                self.assertEqual(driver.inventory(), ["rpm", "-qa", "--qf",
                                 "%{NAME}\t%{VERSION}-%{RELEASE}.%{ARCH}\n"])

    def test_native_exit_diagnostics_follow_the_command(self):
        for command, code, detail in (
            ("install", 104, "capability"), ("remove", 104, "capability"),
            ("search", 104, "match"), ("info", 104, "match"),
            ("install", 105, "signal"), ("update", 106, "repository"),
            ("install", 107, "script"), ("needs-rebooting", 102, "reboot"),
            ("update", 103, "again"),
        ):
            for argv in (["zypper", command], ["zypper", "--non-interactive", command]):
                with self.subTest(argv=argv, code=code):
                    self.assertIn(detail, explain_native_error("", argv=argv, exit_code=code).lower())
        self.assertIsNone(explain_native_error("", argv=["rpm", "-q"], exit_code=104))
        self.assertIsNone(explain_native_error("", argv=["zypper", "remove"], exit_code=102))
        self.assertIsNone(explain_native_error("", argv=["zypper", "update"], exit_code=104))

    def test_script_failure_is_recorded_even_after_the_rpm_was_written(self):
        host = SimpleNamespace(
            runtime=object(), package_container_ref=Mock(return_value="test-container"),
            log=Mock(), store=Mock(),
            exec_record=Mock(return_value=ExecResult(107, "payload installed", "script failed")),
        )
        txn = {"native": [], "maintenance": {}, "failure_phase": None}
        driver = DRIVERS["zypper"]
        run_native(host, {"id": "candidate", "target": TARGET}, txn,
                   [*driver.install(["probe"]), *driver.update()])
        host.exec_record.assert_called_once()
        self.assertEqual(txn["failure_phase"], "native-command")
        self.assertIn("script failed", txn["native_error"])
        self.assertEqual(len(txn["native"]), 1)
        step = txn["native"][0]
        self.assertEqual(step["exit_code"], 107)
        self.assertEqual(step["stdout_tail"], "payload installed")
        self.assertEqual(step["stderr_tail"], "script failed")


class LeapIntegration(unittest.TestCase):
    def test_cpu_gate_and_native_rpm_handling(self):
        from unifier.compatibility import relationship_plan, _x86_64_v2
        from unifier.package_offer import admission
        facts = {"os_release": {"ID": "fedora"}, "system": "Linux", "machine": "x86_64", "libc": "glibc"}
        for flag in ({}, {"x86_64_v2": False}):
            self.assertIn("x86-64-v2", " ".join(relationship_plan({**facts, **flag}, TARGET)["reasons"]))
        facts["x86_64_v2"] = True
        self.assertTrue(relationship_plan(facts, TARGET)["allowed"])
        for distro in ("fedora", "rhel", "opensuse-leap", "opensuse-tumbleweed", "sles", "sled"):
            facts["os_release"] = {"ID": distro}
            self.assertFalse(admission({"format": "rpm", "candidates": ["fedora44", TARGET]}, facts)["enter"])
            if distro not in {"fedora", "rhel"}:
                self.assertFalse(relationship_plan(facts, TARGET)["allowed"])
        with tempfile.TemporaryDirectory() as tmp:
            cpu = Path(tmp) / "cpuinfo"
            flags = "flags : cx16 lahf_lm popcnt pni ssse3 sse4_1 sse4_2\n"
            cpu.write_text(flags * 2)
            self.assertTrue(_x86_64_v2(cpu))
            cpu.write_text(flags + "flags : cx16\n")
            self.assertFalse(_x86_64_v2(cpu))

    def test_provider_query_requires_complete_native_xml(self):
        from unifier.dependencies import provider_command, provider_names
        argv = provider_command(TARGET, "libexample.so.1")
        self.assertEqual(argv[-1], "libexample.so.1()(64bit)")
        self.assertIn("--case-sensitive", argv)
        rows = "".join(f'<solvable kind="package" arch="{arch}" name="{name}" repository="{repo}"/>'
                       for arch,name,repo in (("x86_64","example","oss"), ("i586","other","oss"),
                                             ("noarch","system-only","@System")))
        xml = '<stream><search-result><solvable-list>'+rows+'</solvable-list></search-result></stream>'
        self.assertEqual(provider_names(TARGET, xml), ["example"])
        empty = '<stream><message type="info">No matching items found.</message></stream>'
        self.assertEqual(provider_names(TARGET, empty, exit_code=104), [])
        for output, code in ((xml, 106), (xml, 104), ("<stream>", 0), (empty, 0),
                             ('<!DOCTYPE stream>' + xml, 0), ('<stream><message type="error"/></stream>',104)):
            with self.assertRaises(UnifierError):
                provider_names(TARGET, output, exit_code=code)

    def test_adapter_uses_pinned_catalog_and_signed_repo_client_packages(self):
        from unifier.install import load_catalog
        from unifier.desktop_clients import client_packages
        config, lock = load_catalog(ROOT)
        self.assertEqual(config["targets"][TARGET]["expected_id"], "opensuse-leap")
        self.assertEqual(lock["targets"][TARGET]["manifest_digest"],
                         "sha256:241056219dc4cc8b5c5e2b0192a1e6fba12f3df422e0789ea485623d04880f0d")
        self.assertEqual(client_packages(TARGET, ("gtk3","qt6","pipewire")),
                         {"gtk3":"libgtk-3-0", "qt6":"qt6-platformtheme-xdgdesktopportal",
                          "pipewire":"libpipewire-0_3-0"})
        self.assertEqual(driver_for(TARGET).application_python_package, "python3-base")

    def test_two_enabled_rpm_guests_require_a_noninteractive_selection(self):
        from unifier.application_install import InstallRequest, _resolve_target
        from unifier.install import load_catalog
        from unifier.shortcuts import Context, _choose_target
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = Context(root=root, stdin_isatty=False)
            ctx.config, ctx.lock = load_catalog(ROOT)
            package = root / "probe.rpm"
            package.write_bytes(b"\xed\xab\xee\xdb")
            req = InstallRequest([str(package)], [], None, None, None, None, False, False, {})
            choose = lambda candidates, flag: _choose_target(ctx, candidates, flag)
            with self.assertRaisesRegex(UnifierError, "--target"):
                _resolve_target(ctx, req, ["fedora44", TARGET], choose)
            for selected in ("fedora44", TARGET):
                req.target = selected
                self.assertEqual(_resolve_target(ctx, req, ["fedora44", TARGET], choose),
                                 (selected, str(package)))

    def test_legacy_installation_keeps_its_selected_targets(self):
        from unifier.install_state import InstallState
        from unifier.catalog import PREPARED
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            old = InstallState(path, ("debian13", "fedora44", "arch"))
            old.save(old.set_selection(old.load(), ["debian13", "arch"]))
            original = old.path.read_bytes()
            state = InstallState(path, PREPARED).load()
            self.assertEqual(state["enabled"], ["debian13", "arch"])
            self.assertFalse(state["targets"][TARGET]["selected"])
            self.assertEqual(old.path.read_bytes(), original)

    def test_shell_only_package_needs_no_readelf(self):
        import os
        import subprocess
        from unifier.dependencies import SCAN
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "head").symlink_to("/usr/bin/head")
            example = root / "example"
            argv = ["/bin/sh", "-c", SCAN, "unifier-elf", str(example)]
            env = {**os.environ, "PATH": str(root)}
            example.write_bytes(b"#!/bin/sh\n")
            run = subprocess.run(argv, env=env, capture_output=True, text=True)
            self.assertEqual((run.returncode, run.stdout), (0, "UNIFIER_SCAN_DONE\n"))
            example.write_bytes(b"\x7fELF")
            run = subprocess.run(argv, env=env, capture_output=True, text=True)
            self.assertEqual((run.returncode, run.stderr), (86, "UNIFIER_READELF_REQUIRED\n"))

    def test_zypper_solver_preserves_capability_and_guest_lookup(self):
        from unifier.package_install_diagnostics import native_findings, installation_guidance
        line = "- nothing provides 'libalternatives.so.1()(64bit)' needed by the to be installed alts-1.2.x86_64"
        findings = native_findings(TARGET, line, "")
        self.assertEqual(findings, [{"kind": "dependency-conflict", "name": "libalternatives.so.1()(64bit)"}])
        txn = {"phase": "failed", "environment_id": TARGET, "native_dependencies": findings}
        self.assertIn({"kind": "lookup-package", "argv": ["env", "run", TARGET, "--", "zypper",
                      "--non-interactive", "search", "--match-exact", "--provides", "libalternatives.so.1()(64bit)"]},
                      installation_guidance(txn, TARGET)["commands"])
