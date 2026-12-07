"""Missing plugin dependencies, repository ambiguity and transaction integrity."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from unifier.dependencies import CACHE, SCAN, parse_scan, provider_command, provider_names
from unifier.errors import UnifierError
from unifier.packages import package_command, package_environment, parse_package_files
from unifier.runtime import ExecResult
from test_packages import PackageBoxes, make_env, package_service


PLUGIN = """UNIFIER_ELF\t/opt/vendor/libframe.so
  Class:                             ELF64
  Machine:                           Advanced Micro Devices X86-64
 0x0000000000000001 (NEEDED) Shared library: [libasound.so.2]
UNIFIER_SCAN_DONE
"""


class PluginBoxes(PackageBoxes):
    def __init__(self):
        super().__init__()
        self.providers = "libasound2t64\n"
        self.repair_effective = True
        self.native_modes = []

    def package_exec(self, name, argv, *, project, env_id, env, interactive, stream, timeout):
        self.native_modes.append((argv, env, interactive, stream))
        # The fake models native confirmation separately from command policy.
        normalized = list(argv)
        if normalized[:3] == ["apt-get", "-o", "Dpkg::Use-Pty=0"]:
            normalized[1:3] = []
        if interactive and normalized[:2] == ["apt-get", "install"]:
            normalized.insert(2, "-y")
        return self.exec(name, normalized, project=project, env_id=env_id,
                         workdir=None, env=env, capture=True, timeout=timeout)

    def _answer(self, info, argv):
        if argv[:2] == ["dpkg-query", "-L"]:
            return ExecResult(0, "/opt/vendor/libframe.so\n", "")
        if argv[:2] == ["/bin/sh", "-c"]:
            if argv[2] == SCAN:
                return ExecResult(0, PLUGIN, "")
            if argv[2] == CACHE:
                installed = "libasound2t64" in self.installed.get(info.env_id, set())
                return ExecResult(0, "libasound.so.2 (libc6,x86-64) => /usr/lib/libasound.so.2\n"
                                  if installed and self.repair_effective else "", "")
            if argv[2] == "command -v readelf":
                return ExecResult(0, "/usr/bin/readelf\n", "")
        if argv[:2] == ["apt-file", "update"]:
            return ExecResult(0, "", "")
        if argv[:1] == ["apt-file"]:
            return ExecResult(0 if self.providers else 1, self.providers, "")
        return super()._answer(info, argv)


def elf_record(path, needed=(), sonames=()):
    return (f"UNIFIER_ELF\t{path}\n"
            "  Class:                             ELF64\n"
            "  Machine:                           Advanced Micro Devices X86-64\n"
            + "".join(f" (NEEDED) Shared library: [{name}]\n" for name in needed)
            + "".join(f" (SONAME) Library soname: [{name}]\n" for name in sonames))


class RecursivePluginBoxes(PluginBoxes):
    """Repository packages can themselves omit ELF dependencies."""

    package_paths = {"vendor": "/opt/vendor/libframe.so",
                     "libasound2t64": "/usr/lib/libasound.so.2",
                     "codec-runtime": "/usr/lib/libcodec.so.1"}

    def __init__(self):
        super().__init__()
        self.last_needed = []
        self.scans = []

    def _answer(self, info, argv):
        if argv[:2] == ["dpkg-query", "-L"]:
            path = self.package_paths.get(argv[2])
            return ExecResult(0, path + "\n" if path else "", "")
        if argv[:3] == ["/bin/sh", "-c", SCAN]:
            self.scans.append(argv[4:])
            records = {
                self.package_paths["vendor"]: elf_record(self.package_paths["vendor"], ["libasound.so.2"]),
                self.package_paths["libasound2t64"]: elf_record(
                    self.package_paths["libasound2t64"], ["libcodec.so.1"], ["libasound.so.2"]),
                self.package_paths["codec-runtime"]: elf_record(
                    self.package_paths["codec-runtime"], self.last_needed, ["libcodec.so.1"]),
            }
            return ExecResult(0, "".join(records[path] for path in argv[4:]) + "UNIFIER_SCAN_DONE\n", "")
        if argv[:3] == ["/bin/sh", "-c", CACHE]:
            installed = self.installed.get(info.env_id, set())
            return ExecResult(0, "".join(
                f"{library} (libc6,x86-64) => {self.package_paths[package]}\n"
                for package, library in (("libasound2t64", "libasound.so.2"),
                                         ("codec-runtime", "libcodec.so.1"))
                if package in installed and self.repair_effective), "")
        if argv[:1] == ["apt-file"] and argv[1:2] != ["update"]:
            package = "codec-runtime" if "libcodec" in argv[-1] else "libasound2t64"
            return ExecResult(0, package + "\n", "")
        return super()._answer(info, argv)


SPLIT = PLUGIN.replace(
    " 0x0000000000000001 (NEEDED) Shared library: [libasound.so.2]",
    " 0x0000000000000001 (NEEDED) Shared library: [libasound.so.2]\n"
    " 0x0000000000000001 (NEEDED) Shared library: [libghost.so.9]")


class PrivateLibraryBoxes(PluginBoxes):
    library = "libpulsecommon-17.0.so"
    directory = "/usr/lib64/pulseaudio"
    second_path = directory
    provider_soname = library
    provider_filename = library
    provider_installed = True

    def __init__(self):
        super().__init__()
        self.providers = "libpulse0\n"

    def _answer(self, info, argv):
        if self.provider_installed:
            self.installed.setdefault(info.env_id, set()).add("libpulse0")
        path = self.directory + "/" + self.provider_filename
        if argv[:2] == ["dpkg-query", "-L"]:
            files = [path] if argv[2] == "libpulse0" else ["/usr/bin/pactl", "/usr/bin/parec"]
            return ExecResult(0, "\n".join(files) + "\n", "")
        if argv[:3] == ["/bin/sh", "-c", SCAN]:
            records = {
                "/usr/bin/pactl": elf_record("/usr/bin/pactl", [self.library])
                + f" (RPATH) Library rpath: [{self.directory}]\n",
                "/usr/bin/parec": elf_record("/usr/bin/parec", [self.library])
                + f" (RPATH) Library rpath: [{self.directory}]\n"
                + f" (RUNPATH) Library runpath: [{self.second_path}]\n",
                path: elf_record(path, sonames=[self.provider_soname]),
            }
            return ExecResult(0, "".join(records[p] for p in argv[4:]) + "UNIFIER_SCAN_DONE\n", "")
        return super()._answer(info, argv)


class SplitProviderBoxes(PluginBoxes):
    """One missing library has exactly one provider, another has none."""

    def _answer(self, info, argv):
        if argv[:2] == ["/bin/sh", "-c"] and argv[2] == SCAN:
            return ExecResult(0, SPLIT, "")
        if argv[:1] == ["apt-file"] and argv[1:2] != ["update"]:
            if "libghost" in argv[-1]:
                return ExecResult(1, "", "")
            return ExecResult(0, "libasound2t64\n", "")
        return super()._answer(info, argv)


class DependencyTransactions(unittest.TestCase):
    def transaction(self, runtime, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        service, _ = package_service(Path(tmp.name), runtime)
        make_env(service, runtime, "debian13", "deps")
        return service, service.install_packages("deps", ["vendor"], repair_dependencies=True, **kwargs)

    def test_plugin_missing_undeclared_alsa_is_installed_and_rechecked(self):
        runtime = PluginBoxes()
        service, txn = self.transaction(runtime)
        self.assertEqual(txn["phase"], "completed", txn)
        report = txn["dependency_repair"]
        self.assertEqual(report["status"], "repaired")
        self.assertEqual(report["installed"], ["libasound2t64"])
        self.assertEqual(report["unresolved"], [])
        self.assertEqual(report["objects"], 1)
        self.assertNotEqual(txn["revision_before"], txn["revision_after"])
        self.assertEqual(service.show_transaction(txn["id"])["dependency_repair"], report)

    def test_node_soname_is_scanned_and_only_so_names_are_queried(self):
        class NodeBoxes(PluginBoxes):
            def __init__(self, bundled):
                super().__init__()
                self.bundled = bundled

            def _answer(self, info, argv):
                addon, entry = "/opt/vendor/ipc.node", "/opt/vendor/libframe.so"
                if argv[:2] == ["dpkg-query", "-L"] and argv[2] == "vendor":
                    return ExecResult(0, "\n".join([entry, addon] if self.bundled else [entry]), "")
                if argv[:3] == ["/bin/sh", "-c", SCAN]:
                    objects = {
                        addon: elf_record(addon, sonames=["ipc.node"]),
                        entry: elf_record(entry, needed=["ipc.node", "libasound.so.2"]),
                    }
                    return ExecResult(0, "".join(objects[path] for path in argv[4:])
                                      + "UNIFIER_SCAN_DONE\n", "")
                return super()._answer(info, argv)

        for bundled in (True, False):
            with self.subTest(bundled=bundled):
                _, txn = self.transaction(NodeBoxes(bundled))
                report = txn["dependency_repair"]
                self.assertEqual(report["installed"], ["libasound2t64"])
                self.assertEqual(set(report["rounds"][0]["queries"]), {"libasound.so.2"})
                if bundled:
                    self.assertEqual(txn["phase"], "completed", txn)
                    self.assertEqual(report["bundled_candidates"], ["ipc.node"])
                else:
                    self.assertEqual(txn["failure_phase"], "dependency-repair")
                    self.assertEqual(report["unresolvable"]["unsupported"], ["ipc.node"])
                    self.assertEqual(report["unresolved"], ["ipc.node"])

    def test_ambiguous_provider_is_reported_without_guessing(self):
        runtime = PluginBoxes()
        runtime.providers = "libasound2t64\nalternative-alsa\n"
        _, txn = self.transaction(runtime)
        self.assertEqual(txn["failure_phase"], "dependency-repair")
        self.assertIn("2 repository providers", txn["native_error"])
        self.assertNotIn("libasound2t64", runtime.installed["deps"])

    def test_unobtainable_library_does_not_cancel_the_other_repairs(self):
        # A vendor package can miss one library no repository ships, next to
        # others that do have a provider. The installable providers must still
        # land, and the remainder must stay visible as unobtainable.
        runtime = SplitProviderBoxes()
        _, txn = self.transaction(runtime)
        self.assertEqual(txn["failure_phase"], "dependency-repair", txn)
        self.assertIn("libghost.so.9", txn["native_error"])
        self.assertIn("libasound2t64", runtime.installed["deps"])
        report = txn["dependency_repair"]
        self.assertEqual(report["status"], "unresolved")
        self.assertEqual(report["installed"], ["libasound2t64"])
        self.assertEqual(report["unresolvable"],
                         {"absent": ["libghost.so.9"], "ambiguous": []})
        self.assertEqual(report["unresolved"], ["libghost.so.9"])
        self.assertLessEqual(len(report["rounds"]), 2)

    def test_absent_provider_and_ineffective_install_are_bounded_failures(self):
        for absent in (True, False):
            runtime = PluginBoxes()
            if absent:
                runtime.providers = ""
            else:
                runtime.repair_effective = False
            _, txn = self.transaction(runtime)
            self.assertEqual(txn["phase"], "failed")
            self.assertEqual(txn["dependency_repair"]["status"], "unresolved")
            self.assertLessEqual(len(txn["dependency_repair"]["rounds"]), 2)

    def test_interactive_repair_retains_native_questions(self):
        runtime = PluginBoxes()
        _, txn = self.transaction(runtime, interactive=True, stream=True)
        self.assertEqual(txn["phase"], "completed", txn)
        for argv, env, interactive, stream in runtime.native_modes:
            self.assertTrue(interactive and stream)
            self.assertNotIn("-y", argv)
            self.assertNotEqual(env.get("DEBIAN_FRONTEND"), "noninteractive")

    def test_failed_dependency_install_is_not_reported_as_success(self):
        runtime = PluginBoxes()
        runtime.fail_packages.add("libasound2t64")
        _, txn = self.transaction(runtime)
        self.assertEqual(txn["failure_phase"], "native-command")
        self.assertEqual(txn["dependency_repair"]["status"], "unresolved")

    def test_installed_provider_elf_dependencies_are_recursively_rechecked(self):
        runtime = RecursivePluginBoxes()
        service, txn = self.transaction(runtime)
        report = txn["dependency_repair"]
        self.assertEqual(txn["phase"], "completed", txn)
        self.assertEqual(report["installed"], ["libasound2t64", "codec-runtime"])
        self.assertEqual(report["objects"], 3)
        self.assertEqual([round_["missing"] for round_ in report["rounds"]],
                         [["libasound.so.2"], ["libcodec.so.1"]])
        self.assertEqual(runtime.scans[-1], sorted(runtime.package_paths.values()))
        self.assertEqual(service.show_transaction(txn["id"])["dependency_repair"], report)

    def test_recursive_repair_limit_keeps_the_last_missing_library(self):
        runtime = RecursivePluginBoxes()
        runtime.last_needed = ["libthird.so.1"]
        _, txn = self.transaction(runtime)
        self.assertEqual(txn["failure_phase"], "dependency-repair", txn)
        report = txn["dependency_repair"]
        self.assertEqual(report["status"], "unresolved")
        self.assertEqual(report["unresolved"], ["libthird.so.1"])
        self.assertEqual(len(report["rounds"]), 2)
        self.assertIn("did not converge", report["error"])

    def test_private_provider_is_a_static_candidate_for_each_direct_consumer(self):
        for present in (True, False):
            with self.subTest(present=present):
                runtime = PrivateLibraryBoxes()
                runtime.provider_installed = present
                _, txn = self.transaction(runtime)
                self.assertEqual(txn["phase"], "completed", txn["native_error"])
                report = txn["dependency_repair"]
                self.assertEqual(report["installed"], [] if present else ["libpulse0"])
                self.assertEqual(report["status"], "bundled-candidates-unverified")
                self.assertEqual(report["unresolved"], [])
                self.assertEqual(report["runtime_loading"], "unverified")
                self.assertEqual(report["workflow"], "unverified")
                self.assertEqual(report["bundled_candidates"], [runtime.library])
                for edge in report["dependency_edges"]:
                    self.assertEqual(edge["direct_path_candidates"], [runtime.directory + "/" + runtime.library])
                    self.assertEqual(edge["loader_resolution"], "unverified")

    def test_private_provider_requires_exact_file_soname_and_all_direct_edges(self):
        for field, value in (("second_path", "/usr/lib64/other"), ("second_path", ""),
                             ("second_path", "$ORIGIN"), ("provider_soname", "other.so"),
                             ("provider_filename", "other.so")):
            with self.subTest(field=field, value=value):
                runtime = PrivateLibraryBoxes()
                setattr(runtime, field, value)
                _, txn = self.transaction(runtime)
                self.assertEqual(txn["failure_phase"], "dependency-repair")
                self.assertIn(runtime.library, txn["dependency_repair"]["unresolved"])

    def test_private_path_candidate_cannot_override_a_reported_loading_failure(self):
        runtime = PrivateLibraryBoxes()
        service, _ = self.transaction(runtime)
        txn = service.repair_dependencies("deps", ["vendor"], libraries=[runtime.library])
        self.assertEqual(txn["failure_phase"], "dependency-repair")
        self.assertEqual(txn["dependency_repair"]["unresolved"], [runtime.library])
        self.assertEqual(txn["dependency_repair"]["bundled_candidates"], [])

    def test_new_provider_soname_cannot_hide_an_ineffective_install(self):
        runtime = RecursivePluginBoxes()
        runtime.repair_effective = False
        _, txn = self.transaction(runtime)
        self.assertEqual(txn["failure_phase"], "dependency-repair", txn)
        self.assertIn("libasound.so.2", txn["dependency_repair"]["unresolved"])

    def test_partial_provider_output_on_query_failure_is_never_installed(self):
        runtime = PluginBoxes()
        answer = runtime._answer

        def failed_query(info, argv):
            if argv[:1] == ["apt-file"] and argv[1:2] != ["update"]:
                return ExecResult(1, "libasound2t64\n", "Contents index could not be read")
            return answer(info, argv)

        with patch.object(runtime, "_answer", side_effect=failed_query):
            _, txn = self.transaction(runtime)
        self.assertEqual(txn["failure_phase"], "dependency-repair", txn)
        self.assertNotIn("libasound2t64", runtime.installed["deps"])
        self.assertIn("Contents index could not be read", txn["dependency_repair"]["error"])


class DependencyParsing(unittest.TestCase):
    def test_freecad_private_extension_is_a_valid_elf_name(self):
        data = elf_record("/usr/lib/freecad/lib/_PartDesign.so",
                          needed=["_PartDesign.so"], sonames=["_PartDesign.so"])
        objects = parse_scan(data + "UNIFIER_SCAN_DONE\n")
        self.assertEqual(objects[0]["needed"], ["_PartDesign.so"])
        self.assertEqual(objects[0]["sonames"], ["_PartDesign.so"])
        self.assertEqual(provider_command("arch", "_PartDesign.so")[-1],
                         r"^usr/lib/_PartDesign\.so$")

    def test_all_native_provider_commands_are_literal_and_architecture_scoped(self):
        for target in ("debian13", "fedora44", "arch"):
            argv = provider_command(target, "libasound.so.2")
            self.assertNotIn("sh", argv)
            with self.assertRaises(UnifierError):
                provider_command(target, "libasound.so.2;touch /tmp/pwn")
            with self.assertRaises(UnifierError):
                provider_command(target, "ipc.node")
        self.assertEqual(provider_names("arch", "\0".join(["extra", "alsa-lib", "1.2.14", "usr/lib/libasound.so.2"]) + "\n"), ["alsa-lib"])
        self.assertEqual(provider_names("fedora44", "alsa-lib\nalsa-lib\n"), ["alsa-lib"])

    def test_partial_scan_wrong_abi_and_untrusted_provider_output_fail(self):
        for output in (PLUGIN.replace("UNIFIER_SCAN_DONE", ""), PLUGIN.replace("ELF64", "ELF32")):
            with self.assertRaises(UnifierError):
                parse_scan(output)
        with self.assertRaises(UnifierError):
            provider_names("debian13", "-o APT::Get::AllowUnauthenticated=true")

    def test_scan_requires_exact_framing_and_complete_abi_fields(self):
        for output in ("unexpected output UNIFIER_SCAN_DONE\n",
                       "UNIFIER_SCAN_DONE\nUNIFIER_SCAN_DONE\n",
                       PLUGIN.replace("ELF64", "ELF640"),
                       PLUGIN.replace("X86-64", "X86-64-corrupt")):
            with self.subTest(output=output), self.assertRaises(UnifierError):
                parse_scan(output)

    def test_native_questions_and_noninteractive_modes_remain_distinct(self):
        self.assertEqual(package_command(["pacman", "-Syu", "--noconfirm", "foo"], interactive=True),
                         ["pacman", "-Syu", "foo"])
        self.assertEqual(package_environment("debian13", interactive=False)["DEBIAN_FRONTEND"], "noninteractive")
        self.assertEqual(package_environment("debian13", interactive=True)["DEBIAN_FRONTEND"], "readline")

    def test_arch_plugin_paths_keep_spaces(self):
        self.assertEqual(parse_package_files("vendor", "vendor /opt/vendor app/libframe.so\n"),
                         ["/opt/vendor app/libframe.so"])

    def test_apt_contents_paths_are_relative_before_regex_wrapping(self):
        # apt-file strips a leading ^/ itself. ^/? would leave an invalid
        # conditional group after its regexp rewrite (observed on Debian 13).
        pattern = provider_command("debian13", "libasound.so.2")[-1]
        self.assertFalse(pattern.startswith("^/"))
        import re
        self.assertIsNotNone(re.fullmatch(pattern, "usr/lib/x86_64-linux-gnu/libasound.so.2"))
        self.assertIsNone(re.fullmatch(pattern, "opt/vendor/libasound.so.2"))


if __name__ == "__main__":
    unittest.main()
