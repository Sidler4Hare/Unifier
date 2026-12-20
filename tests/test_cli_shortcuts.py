"""Offline contracts for the user-facing shortcut CLI.

No test in this module talks to Podman, a registry, a package repository or
the real home directory.  A fake runtime implements the same narrow surface as
PodmanRuntime; the environment service itself remains the real implementation.
"""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import hashlib
import json
import os
import re
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

from unifier import cli, i18n, shortcuts
from unifier.errors import UnifierError
from unifier.guest_paths import list_guest_directories, open_guest_directory
from unifier.install import load_catalog, worker_environment
from unifier.desktop import HostDesktop
from unifier.packages import DPKG_PACKAGE_STATUS_FORMAT
from unifier.runtime import APPLICATION_PYTHON_CHECK, APPLICATION_PYTHON_MISSING, ExecResult
from test_env import FakeRuntime

CONFIG, LOCK = load_catalog()
HOST_FACTS = {
    "os_release": {"ID": "rhel", "VERSION_ID": "9"},
    "system": "Linux", "machine": "x86_64", "libc": "glibc",
}
SERVICE_KWARGS = {
    "host_kernel": "host-kernel", "host_facts": HOST_FACTS,
    "uid": 1000, "gid": 1000,
}


def isolated_desktop_kwargs(root):
    """Keep menu export inside the test root. The real host menu stays untouched."""
    root = Path(root)
    return {
        "host_desktop": HostDesktop(root / "host-applications", root / "host-mime"),
        "cache_runner": lambda argv: ExecResult(0, "", ""),
    }


class ShortcutRuntime(FakeRuntime):
    def __init__(self):
        super().__init__()
        self.images = set()
        self.pulls = []
        self.fail_create = set()
        self.exec_handler = None
        self.extra_inventory = ""
        self.package_files = {}
        self.desktop_files = {}
        self.python_ready = True

    def image_info(self, reference):
        if reference in self.images:
            return {"id": "image-" + reference[-8:],
                    "digest": reference.rsplit("@", 1)[1]}
        raise UnifierError("no such image: " + reference)

    def pull_image(self, reference, **kwargs):
        self.pulls.append(reference)
        self.images.add(reference)
        return self.image_info(reference)

    def create(self, spec):
        if spec.env_id in self.fail_create:
            raise UnifierError("simulated create failure for " + spec.env_id)
        container_id = super().create(spec)
        self.containers[spec.name] = replace(
            self.containers[spec.name],
            bind_mounts=tuple((host, guest, True) for host, guest in spec.mounts))
        return container_id

    def exec(self, name, argv, *, project, env_id, workdir, env, capture, timeout):
        if self.exec_handler is not None:
            result = self.exec_handler(name, list(argv), env_id)
            if result is not None:
                return result
        return super().exec(name, argv, project=project, env_id=env_id,
                            workdir=workdir, env=env, capture=capture,
                            timeout=timeout)

    def _captured(self, info, argv):
        if argv == ["/bin/sh", "-c", APPLICATION_PYTHON_CHECK]:
            marker = "" if self.python_ready else APPLICATION_PYTHON_MISSING + "\n"
            return ExecResult(0, marker, "")
        if argv[:2] == ["/bin/sh", "-c"] and len(argv) > 3 and argv[3] == "unifier-elf":
            # These discovery fixtures are shell entry points, not ELF objects.
            return ExecResult(0, "UNIFIER_SCAN_DONE\n", "")
        if argv[:2] == ["dpkg-query", "-L"] or argv[:2] == ["rpm", "-ql"]:
            return ExecResult(0, self.package_files.get(argv[2], ""), "")
        if (argv and argv[0] == "cat" and len(argv) == 2
                and argv[1].endswith(".desktop")):
            return ExecResult(0, self.desktop_files.get(argv[1], ""), "")
        if argv[:2] == ["/bin/sh", "-c"] and len(argv) >= 5:
            # command -v resolver in service.resolve_executable
            if "command -v" in argv[2]:
                return ExecResult(0, "/usr/bin/" + argv[-1] + "\n", "")
        if argv and argv[0] == "dpkg-query":
            return ExecResult(0, self.inventory, "")
        if argv and argv[0] in {"apt-get", "dnf", "pacman-key"}:
            return ExecResult(0, "", "")
        if argv[:2] in (["pacman", "-Syu"], ["pacman", "-S"]):
            return ExecResult(0, "", "")
        return super()._captured(info, argv)


def _literal(template):
    chunks = [c.strip() for c in re.split(r"\{[^}]*\}", template)]
    return max(chunks, key=len)


def localized(fragment, key=None):
    """Return the part of a user-facing message to expect in this test run.

    The CLI follows the host locale, so tests do the same instead of
    hard-coding English.  With ``key`` the translation of that catalog entry
    is used; otherwise ``fragment`` must identify exactly one English entry.
    """
    language = i18n.resolve(Path(os.devnull), os.environ, ())["language"]
    if language == "en":
        return fragment
    english = i18n._CATALOGS["en"]
    local = i18n._CATALOGS.get(language, english)
    if key is None:
        keys = [k for k, text in english.items() if fragment in text]
        if len(keys) != 1:
            raise AssertionError(
                f"{fragment!r} matches {len(keys)} message templates; pass key=")
        key = keys[0]
    if fragment not in english[key]:
        raise AssertionError(f"{key} does not contain {fragment!r}")
    return _literal(local.get(key, english[key]))


def context(root, runtime=None, *, isatty=False, input_fn=None,
            out=None, err=None, environ=None, locale_files=()):
    runtime = runtime or ShortcutRuntime()
    return shortcuts.build_context(
        root, runtime=runtime, config=CONFIG, lock=LOCK,
        stdin_isatty=isatty, input_fn=input_fn,
        out=out or StringIO(), err=err or StringIO(),
        environ=dict(os.environ) if environ is None else environ,
        locale_files=locale_files,
        service_kwargs={**SERVICE_KWARGS, **isolated_desktop_kwargs(root)})


def run_ctx(ctx, argv):
    out, err = StringIO(), StringIO()
    ctx.out, ctx.err = out, err
    code = shortcuts.main(argv, context=ctx)
    return code, out.getvalue(), err.getvalue()


def ready_context(root, targets=("debian13",), *, desktop=False):
    runtime = ShortcutRuntime()
    ctx = context(root, runtime)
    argv = ["init"]
    for target in targets:
        argv.extend(["--target", target])
    argv.append("--yes")
    code, out, err = run_ctx(ctx, argv)
    assert code == 0, (code, out, err)
    return ctx, runtime


class HelpAndLanguage(unittest.TestCase):
    def test_help_never_builds_runtime_and_writes_no_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            with mock.patch.dict(os.environ, {"UNIFIER_HOME": str(home)}), \
                    mock.patch.object(shortcuts, "build_context",
                                      side_effect=AssertionError("runtime context built")):
                for argv in (["--help"], ["help"], ["help", "init"],
                             ["install", "--help"]):
                    out, err = StringIO(), StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        code = cli.main(argv)
                    self.assertEqual(code, 0, (argv, out.getvalue(), err.getvalue()))
                    self.assertTrue(out.getvalue())
            self.assertFalse((home / "install-state.json").exists())
            self.assertFalse((home / ".lab").exists())
            with mock.patch.dict(os.environ, {"UNIFIER_HOME": str(home)}), \
                    mock.patch("unifier.runtime.PodmanRuntime",
                               side_effect=AssertionError("runtime constructed")):
                out, err = StringIO(), StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(["language", "--json"])
                self.assertEqual(code, 0, (out.getvalue(), err.getvalue()))

    def test_language_precedence_and_persistence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = {"LC_ALL": "zh_CN.UTF-8", "LC_MESSAGES": "en_US.UTF-8",
                   "LANG": "en_US.UTF-8"}
            ctx = context(root, environ=env, locale_files=())
            code, out, _ = run_ctx(ctx, ["language", "--json"])
            self.assertEqual(code, 0)
            first = json.loads(out)
            self.assertEqual((first["language"], first["source"]), ("zh-CN", "LC_ALL"))
            code, out, _ = run_ctx(ctx, ["language", "en"])
            self.assertEqual(code, 0)
            ctx._language = None
            code, out, _ = run_ctx(ctx, ["language", "--json"])
            second = json.loads(out)
            self.assertEqual((second["language"], second["source"]), ("en", "explicit"))
            # Explicit preference beats a Chinese LA_ALL even after a new context.
            ctx2 = context(root, environ={**env, "LC_ALL": "zh_CN.UTF-8"},
                           locale_files=())
            code, out, _ = run_ctx(ctx2, ["language", "--json"])
            self.assertEqual(json.loads(out)["language"], "en")
            # auto removes the preference and falls back through the locale order.
            code, out, _ = run_ctx(ctx2, ["language", "auto"])
            self.assertEqual(code, 0)
            ctx2._language = None
            code, out, _ = run_ctx(ctx2, ["language", "--json"])
            third = json.loads(out)
            self.assertEqual((third["language"], third["source"]),
                             ("zh-CN", "LC_ALL"))
            self.assertIsNone(third["preference"])
            # LC_MESSAGES is next when LC_ALL is empty.
            ctx3 = context(root, environ={"LC_ALL": "", "LC_MESSAGES": "zh_CN.UTF-8",
                                          "LANG": "en_US.UTF-8"}, locale_files=())
            code, out, _ = run_ctx(ctx3, ["language", "--json"])
            self.assertEqual(json.loads(out)["source"], "LC_MESSAGES")
            # LANG is next.
            ctx4 = context(root, environ={"LC_ALL": "", "LC_MESSAGES": "",
                                          "LANG": "zh_CN.UTF-8"}, locale_files=())
            code, out, _ = run_ctx(ctx4, ["language", "--json"])
            self.assertEqual(json.loads(out)["source"], "LANG")
            # Locale files are last before English.
            locale = root / "locale.conf"
            locale.write_text('LANG="zh_CN.UTF-8"\n', encoding="utf-8")
            ctx5 = context(root, environ={}, locale_files=(str(locale),))
            code, out, _ = run_ctx(ctx5, ["language", "--json"])
            self.assertEqual(json.loads(out)["language"], "zh-CN")
            self.assertEqual(json.loads(out)["source"], "locale.conf")

    def test_chinese_and_english_help_are_real_translations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            zh = context(root, environ={"LC_ALL": "zh_CN.UTF-8"}, locale_files=())
            code, out, _ = run_ctx(zh, ["help", "init"])
            self.assertEqual(code, 0)
            self.assertIn("选项", out)
            self.assertIn("--target", out)
            en = context(root, environ={"LC_ALL": "en_US.UTF-8"}, locale_files=())
            code, out, _ = run_ctx(en, ["help", "init"])
            self.assertIn("Options", out)
            self.assertNotIn("选项", out)

    def test_auto_persists_and_is_cleared_by_a_new_explicit_choice(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx = context(root, environ={"LANG": "zh_CN.UTF-8"}, locale_files=())
            run_ctx(ctx, ["language", "zh-CN"])
            self.assertEqual(i18n.read_preference(root), "zh-CN")
            run_ctx(ctx, ["language", "auto"])
            self.assertIsNone(i18n.read_preference(root))
            run_ctx(ctx, ["language", "en"])
            self.assertEqual(i18n.read_preference(root), "en")


class InitAndConfigure(unittest.TestCase):
    def test_invalid_selection_cannot_clear_enabled_targets(self):
        for command in ("init", "configure"):
            for raw in (", ,", "0,1", "1 0", "0,bad", "0,", "00"):
                with self.subTest(command=command, raw=raw), tempfile.TemporaryDirectory() as tmp:
                    ctx, runtime = ready_context(Path(tmp))
                    before = ctx.state.path.read_bytes()
                    runtime.events.clear()
                    runtime.pulls.clear()
                    ctx.stdin_isatty = True
                    ctx.input_fn = lambda _: raw
                    code, out, err = run_ctx(ctx, [command])
                    self.assertEqual(ctx.state.path.read_bytes(), before)
                    self.assertEqual(code, 1, (out, err))
                    self.assertIn(ctx.t("error.arguments", detail=raw), err)
                    self.assertEqual(runtime.events, [])
                    self.assertEqual(runtime.pulls, [])

    def test_interactive_selection_preserves_valid_choices(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = context(Path(tmp), isatty=True)
            for raw, expected in (("  ", ["arch"]), ("0", []),
                                  ("1, 1 2", ["debian13", "fedora44"])):
                with self.subTest(raw=raw):
                    ctx.input_fn = lambda _: raw
                    self.assertEqual(shortcuts._interactive_selection(ctx, ["arch"]), expected)

    def test_same_family_selection_refuses_before_image_or_container_side_effects(self):
        for distro, target in (("ubuntu", "debian13"), ("debian", "debian13"),
                               ("fedora", "fedora44"), ("arch", "arch")):
            with self.subTest(distro=distro), tempfile.TemporaryDirectory() as temporary:
                ctx = context(Path(temporary))
                ctx.service_kwargs = {**ctx.service_kwargs, "host_facts": {
                    **HOST_FACTS, "os_release": {"ID": distro}}}
                with mock.patch.object(ctx.runtime, "image_info",
                                       side_effect=AssertionError("image inspection reached")):
                    code, out, err = run_ctx(ctx, ["init", "--target", target, "--yes"])
                self.assertNotEqual(code, 0, (out, err))
                self.assertIn("same-family containers are forbidden", err)
                self.assertEqual(ctx.runtime.events, [])
                self.assertEqual(ctx.runtime.pulls, [])
                self.assertFalse(ctx.state.path.exists())
                self.assertFalse((Path(temporary) / "containers").exists())

    def test_interactive_selection_omits_host_family_and_keeps_legacy_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            ctx = context(Path(temporary), isatty=True, input_fn=lambda _: "1")
            ctx.service_kwargs = {**ctx.service_kwargs, "host_facts": {
                **HOST_FACTS, "os_release": {"ID": "ubuntu"}}}
            chosen = shortcuts._interactive_selection(ctx, ["debian13"])
            self.assertEqual(chosen, ["fedora44"])
            self.assertNotIn("Debian 13", ctx.out.getvalue())

    def test_start_cannot_acknowledge_an_already_running_same_family_environment(self):
        with tempfile.TemporaryDirectory() as temporary:
            ctx, runtime = ready_context(Path(temporary))
            service = ctx.service_for("debian13")
            service.start("debian13")
            facts = {**HOST_FACTS, "os_release": {"ID": "ubuntu"}}
            ctx.service_kwargs = {**ctx.service_kwargs, "host_facts": facts}
            service.host_facts = facts
            before = ctx.state.path.read_bytes()
            with mock.patch.object(runtime, "inspect", side_effect=AssertionError("runtime reached")):
                code, out, err = run_ctx(ctx, ["start", "debian13"])
            self.assertNotEqual(code, 0, (out, err))
            self.assertIn("same-family containers are forbidden", err)
            self.assertEqual(ctx.state.path.read_bytes(), before)
            code, out, err = run_ctx(ctx, ["status", "--json"])
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["blocked"], ["debian13"])
            self.assertEqual(payload["enabled"], [])
            self.assertEqual(payload["retained"], ["debian13"])
            self.assertEqual(payload["failed"], [])
            row = next(item for item in payload["targets"]
                       if item["target"] == "debian13")
            self.assertTrue(row["policy_blocked"])
            self.assertFalse(row["compatibility"]["allowed"])
            self.assertIn("same-family containers are forbidden", row["error"])
            self.assertEqual(ctx.state.path.read_bytes(), before)

    def test_selected_targets_are_the_only_images_pulled_and_environments_created(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = ShortcutRuntime()
            ctx = context(root, runtime)
            code, out, err = run_ctx(
                ctx, ["init", "--target", "debian13", "--target", "arch", "--yes"])
            self.assertEqual(code, 0, (out, err))
            pulled = [item.rsplit("@", 1)[0] for item in runtime.pulls]
            self.assertEqual([item.rsplit(":", 1)[0] for item in pulled],
                             ["docker.io/library/debian", "docker.io/library/archlinux"])
            state = json.loads((root / "install-state.json").read_text())
            self.assertEqual(state["enabled"], ["debian13", "arch"])
            self.assertEqual(state["targets"]["debian13"]["state"], "ready")
            self.assertEqual(state["targets"]["arch"]["state"], "ready")
            self.assertEqual(state["targets"]["fedora44"]["state"], "not_configured")
            self.assertFalse(any("fedora" in item for item in runtime.pulls))
            created = [event[1].env_id for event in runtime.events if event[0] == "create"]
            self.assertEqual(created, ["debian13", "arch"])
            # Re-running reuses records and never creates a duplicate container.
            runtime.events.clear()
            runtime.pulls.clear()
            code, out, err = run_ctx(
                ctx, ["init", "--target", "debian13", "--target", "arch", "--yes"])
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(runtime.events, [])
            self.assertEqual(runtime.pulls, [])
            self.assertEqual(len([event for event in runtime.events
                                  if event[0] == "create"]), 0)

    def test_none_is_an_explicit_empty_selection_without_runtime_calls(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = ShortcutRuntime()
            ctx = context(root, runtime)
            code, out, err = run_ctx(ctx, ["init", "--none", "--yes"])
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(runtime.events, [])
            self.assertEqual(runtime.pulls, [])
            state = json.loads((root / "install-state.json").read_text())
            self.assertTrue(state["initialized"])
            self.assertEqual(state["enabled"], [])
            self.assertEqual(state["targets"]["debian13"]["state"], "not_configured")

    def test_noninteractive_without_selection_fails_instead_of_waiting(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx = context(root, ShortcutRuntime(), isatty=False)
            code, out, err = run_ctx(ctx, ["init"])
            self.assertEqual(code, 1)
            self.assertIn("--target", err)
            self.assertFalse((root / "install-state.json").exists())

    def test_partial_failure_is_recorded_and_can_continue_without_redoing_ready_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = ShortcutRuntime()
            runtime.fail_create.add("arch")
            ctx = context(root, runtime)
            code, out, err = run_ctx(
                ctx, ["init", "--target", "debian13", "--target", "arch", "--yes"])
            self.assertEqual(code, 1)
            state = json.loads((root / "install-state.json").read_text())
            self.assertEqual(state["targets"]["debian13"]["state"], "ready")
            self.assertEqual(state["targets"]["arch"]["state"], "failed")
            self.assertIn("container-create",
                          state["targets"]["arch"]["failure"]["phase"])
            runtime.events.clear()
            runtime.fail_create.clear()
            code, out, err = run_ctx(
                ctx, ["init", "--target", "arch", "--yes"])
            self.assertEqual(code, 0, (out, err))
            created = [event[1].env_id for event in runtime.events
                       if event[0] == "create"]
            self.assertEqual(created, ["arch"])
            state = json.loads((root / "install-state.json").read_text())
            self.assertEqual(state["targets"]["arch"]["state"], "ready")

    def test_configure_disable_keeps_container_and_does_not_stop_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root, ("debian13", "arch"))
            runtime.events.clear()
            code, out, err = run_ctx(
                ctx, ["configure", "--target", "debian13", "--yes"])
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(runtime.events, [])
            state = json.loads((root / "install-state.json").read_text())
            self.assertFalse(state["targets"]["arch"]["selected"])
            self.assertEqual(state["targets"]["arch"]["state"], "ready")
            self.assertTrue((root / "containers/arch/files").is_dir())
            code, out, err = run_ctx(ctx, ["start", "arch"])
            self.assertEqual(code, 1)
            self.assertIn(localized("disabled", key="start.disabled"), err)
            # Stop is still allowed for a retained, disabled environment.
            code, out, err = run_ctx(ctx, ["stop", "arch"])
            self.assertEqual(code, 0, (out, err))

    def test_concurrent_init_creates_one_container_per_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = ShortcutRuntime()
            results = []

            def worker():
                ctx = context(root, runtime)
                results.append(run_ctx(
                    ctx, ["init", "--target", "debian13", "--yes"])[0])

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
                self.assertFalse(thread.is_alive())
            self.assertEqual(results, [0, 0])
            created = [event for event in runtime.events if event[0] == "create"]
            self.assertEqual(len(created), 1)

    def test_dirs_and_path_use_the_configured_root_and_do_not_start(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            runtime.events.clear()
            code, out, err = run_ctx(ctx, ["path", "debian13", "--files"])
            self.assertEqual(code, 0)
            self.assertEqual(out.strip(), str(root / "containers/debian13/files"))
            self.assertEqual(len(out.splitlines()), 1)
            code, out, err = run_ctx(ctx, ["dirs", "debian13", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out)
            row = payload["targets"][0]
            self.assertEqual(row["target"], "debian13")
            self.assertTrue(row["files_mounted"])
            self.assertEqual(row["directory"], str(root / "containers/debian13"))
            self.assertNotIn("start", [event[0] for event in runtime.events])
            code, out, err = run_ctx(ctx, ["dirs", "fedora44"])
            self.assertEqual(code, 1)
            self.assertIn(localized("not configured", key="dirs.not_configured"), err)


class SafeGuestListing(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / "usr/bin").mkdir(parents=True)
        (self.root / "etc").mkdir()
        (self.root / "tmp").mkdir()
        (self.root / "tmp/guest-only").mkdir()
        os.symlink("usr/bin", self.root / "bin")
        os.symlink("/etc", self.root / "absolute-etc")
        os.symlink("/../../etc", self.root / "escaping-etc")
        os.symlink("/tmp/guest-only", self.root / "host-tmp-link")

    def tearDown(self):
        self.temporary.cleanup()

    def test_absolute_and_dotdot_links_resolve_inside_the_view_not_the_host(self):
        with open_guest_directory(self.root, "/absolute-etc") as (_fd, canonical):
            self.assertEqual(canonical, "/etc")
        with open_guest_directory(self.root, "/escaping-etc") as (_fd, canonical):
            self.assertEqual(canonical, "/etc")
        listing = list_guest_directories(self.root, "/")
        self.assertIn("bin", listing["entries"])
        self.assertIn("absolute-etc", listing["entries"])
        self.assertIn("host-tmp-link", listing["entries"])
        # /tmp/guest-only exists in the view; the host's /tmp is irrelevant.
        linked = list_guest_directories(self.root, "/host-tmp-link")
        self.assertEqual(linked["entries"], [])

    def test_dotdot_is_clamped_at_the_view_root(self):
        with open_guest_directory(self.root, "/../../etc") as (_fd, canonical):
            self.assertEqual(canonical, "/etc")

    def test_path_join_bug_is_not_used_for_absolute_links(self):
        # A pathological Path(view)/'/usr' would discard the view prefix.  The
        # resolver must keep the guest root even when a host /usr exists.
        listing = list_guest_directories(self.root, "/")
        self.assertIn("usr", listing["entries"])


class LsCommand(unittest.TestCase):
    def test_running_uses_runtime_exec_argv_and_does_not_open_a_view(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            service = ctx.service_for("debian13")
            record = service.store.load("debian13")
            runtime.containers[record["runtime"]["container_name"]] = \
                runtime.containers[record["runtime"]["container_name"]].__class__(
                    **{**runtime.containers[record["runtime"]["container_name"]].__dict__,
                       "running": True, "status": "running", "pid": 22})
            seen = []

            def handler(name, argv, env_id):
                seen.append((name, argv))
                return ExecResult(0, "/\x00usr\x00etc\x00", "")

            runtime.exec_handler = handler
            manager = mock.Mock()
            ctx.view_managers[str(service.root)] = manager
            code, out, err = run_ctx(ctx, ["ls", "debian13"])
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(out.strip(), "etc  usr")
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0][1][0], "/bin/sh")
            self.assertIn("unifier-ls", seen[0][1])
            manager.open.assert_not_called()
            manager.revoke.assert_not_called()

    def test_stopped_opens_and_releases_only_its_own_view(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            mount = root / "view-mount"
            (mount / "usr").mkdir(parents=True)
            (mount / "etc").mkdir()
            manager = mock.Mock()
            manager.list.return_value = []
            manager.open.return_value = {
                "environment_id": "debian13", "view_uuid": "view-1",
                "mountpoint": str(mount), "state": "ready",
            }
            manager.revoke.return_value = {}
            ctx.view_managers[str(root)] = manager
            code, out, err = run_ctx(ctx, ["ls", "debian13", "/"])
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(out.strip(), "etc  usr")
            manager.open.assert_called_once_with("debian13")
            manager.revoke.assert_called_once_with("view-1")

    def test_existing_ready_view_is_used_and_never_revoked(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            mount = root / "view-mount"
            (mount / "usr").mkdir(parents=True)
            manager = mock.Mock()
            existing = {"environment_id": "debian13", "view_uuid": "someone-else",
                        "mountpoint": str(mount), "state": "ready"}
            manager.list.return_value = [existing]
            ctx.view_managers[str(root)] = manager
            with mock.patch.object(shortcuts, "_active_views", return_value=[existing]):
                code, out, err = run_ctx(ctx, ["ls", "debian13", "/"])
            self.assertEqual(code, 0, (out, err))
            manager.open.assert_not_called()
            manager.revoke.assert_not_called()

    def test_view_failure_reports_recovery_and_does_not_return_fake_empty_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            manager = mock.Mock()
            manager.list.return_value = [{"environment_id": "debian13",
                                          "view_uuid": "view-busy",
                                          "mountpoint": str(root / "busy"),
                                          "state": "starting"}]
            manager.open.side_effect = UnifierError("mount is busy (EBUSY)")
            ctx.view_managers[str(root)] = manager
            with mock.patch.object(shortcuts, "_active_views", return_value=[]):
                code, out, err = run_ctx(ctx, ["ls", "debian13"])
            self.assertEqual(code, 1)
            self.assertEqual(out, "")
            self.assertIn("view-busy", err)
            self.assertIn("view status", err)


class InstallAndRun(unittest.TestCase):
    def _runtime(self):
        runtime = ShortcutRuntime()
        runtime.inventory = "base\t1\nhello\t2\n"
        runtime.package_files = {
            "hello": "/usr/bin/hello\n/usr/share/applications/hello.desktop\n",
        }
        runtime.desktop_files = {
            "/usr/share/applications/hello.desktop":
                "[Desktop Entry]\nName=Hello\nName[zh_CN]=你好\n"
                "Icon=/usr/share/icons/hello.png\nExec=/usr/bin/hello %f\n",
        }
        return runtime

    def _service(self, root, runtime):
        from unifier.desktop import HostDesktop
        from unifier.service import EnvironmentService
        class StaticHost:
            def snapshot(self):
                return {"packages": {"available": True, "tool": "rpm",
                                     "sha256": "host", "count": 1, "error": None},
                        "entries": {"directory": "/tmp/apps", "names": []}}
        class Cached:
            returncode = 0
            stdout = ""
            stderr = ""
        # The menu entry must land in this private directory, never the
        # user's real application menu.
        desktop = HostDesktop(root / "host-applications", root / "host-mime")
        return EnvironmentService(
            root, runtime, CONFIG, LOCK, host_observer=StaticHost(),
            host_desktop=desktop, cache_runner=lambda _argv: Cached(),
            **SERVICE_KWARGS)

    def test_install_discovers_one_entry_and_run_reuses_the_same_instance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            ctx = context(root, runtime)
            code, out, err = run_ctx(
                ctx, ["init", "--target", "debian13", "--yes"])
            self.assertEqual(code, 0, (out, err))
            service = self._service(root, runtime)
            ctx.services[str(root)] = service
            code, out, err = run_ctx(ctx, ["install", "hello", "--json"])
            self.assertEqual(code, 0, (out, err))
            payload = json.loads(out)
            self.assertEqual(payload["target"], "debian13")
            self.assertEqual(payload["app"], "hello")
            self.assertEqual(payload["executable"], "/usr/bin/hello")
            self.assertEqual(payload["transaction"]["phase"], "completed")
            menu = Path(payload["menu"])
            self.assertTrue(menu.is_file())
            entry = menu.read_text(encoding="utf-8")
            self.assertIn("Name=Hello", entry)
            self.assertIn("Name[zh_CN]=你好", entry)
            self.assertNotIn("Icon=", entry)
            self.assertNotIn("MimeType=", entry)
            self.assertFalse((root / "host-applications" / "mimeapps.list").exists())
            record = service.store.load("debian13")
            first_cid = record["runtime"]["container_id"]
            code, out, err = run_ctx(ctx, ["install", "hello", "--json"])
            self.assertEqual(code, 0, (out, err))
            again = json.loads(out)
            self.assertEqual(again["menu"], str(menu))
            self.assertEqual(list((root / "host-applications").glob("*.desktop")), [menu])
            self.assertEqual(service.store.load("debian13")["runtime"]["container_id"],
                             first_cid)
            # run uses the registered launch record and exact environment.
            calls = []
            service.open_app = lambda app, extra: (
                calls.append((app, extra)) or ExecResult(23, "", ""))
            code, out, err = run_ctx(
                ctx, ["run", "--target", "debian13", "hello", "--", "--version"])
            self.assertEqual(code, 23)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], service.app_by_alias("debian13", "hello")["id"])
            self.assertEqual(calls[0][1], ["--version"])
            self.assertEqual(service.store.load("debian13")["runtime"]["container_id"],
                             first_cid)

    def test_register_only_retries_failed_menu_publication_without_installing_again(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            ctx = context(root, runtime)
            code, out, err = run_ctx(ctx, ["init", "--target", "debian13", "--yes"])
            self.assertEqual(code, 0, (out, err))
            service = self._service(root, runtime)
            ctx.services[str(root)] = service

            runtime.desktop_files["/usr/share/applications/hello.desktop"] = (
                "[Desktop Entry]\nName=Hello\nExec=/usr/bin/hello %F --from-desktop\n")
            runtime.package_files["hello"] = "/usr/share/applications/hello.desktop\n"
            flags = ["--target", "debian13", "--json", "hello", "--", "--literal", "two words"]
            with mock.patch.object(service, "cache_runner", return_value=ExecResult(1, "", "")):
                code, out, err = run_ctx(ctx, ["install", *flags])
            self.assertEqual(code, 1, (out, err))
            initial = json.loads(out)
            self.assertEqual(initial["transaction"]["phase"], "completed")
            self.assertIsNone(initial["menu"])
            self.assertEqual(list(service.host_desktop.applications.glob("*.desktop")), [])
            expected_argv = ["/usr/bin/hello", "--from-desktop", "--literal", "two words"]
            self.assertEqual(initial["argv"], expected_argv)
            initial_launch = service.show_app(initial["app_id"])
            name = service.store.load("debian13")["runtime"]["container_name"]
            self.assertFalse(runtime.containers[name].running)

            def installed(_container, argv, _env_id):
                if argv == ["dpkg-query", "-W", DPKG_PACKAGE_STATUS_FORMAT, "hello"]:
                    return ExecResult(0, "hello\t2\tinstalled\n", "")
                if argv[0] in {"apt-get", "dpkg"}:
                    self.fail(f"register-only unexpectedly ran {argv}")
                return None

            runtime.exec_handler = installed
            repair = ["install", "--register-only", *flags]
            code, out, err = run_ctx(ctx, repair)
            self.assertEqual(code, 0, (out, err))
            restored = json.loads(out)
            self.assertEqual(restored["app_id"], initial["app_id"])
            self.assertIsNone(restored["transaction"])
            self.assertEqual(restored["argv"], expected_argv)
            entry = Path(restored["menu"]).read_text(encoding="utf-8")
            self.assertIn("Name=Hello", entry)
            self.assertIn("app open " + initial["app_id"], entry)
            self.assertEqual(service.show_app(initial["app_id"])["argv"], initial_launch["argv"])
            self.assertEqual([txn["id"] for txn in service.transactions_for("debian13")],
                             [initial["transaction"]["id"]])
            self.assertFalse(runtime.containers[name].running)

            service.start("debian13")
            code, out, err = run_ctx(ctx, repair)
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(json.loads(out), restored)
            self.assertTrue(runtime.containers[name].running)

    def test_register_only_rejects_unconfigured_package_and_pending_transaction(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            ctx = context(root, runtime)
            code, out, err = run_ctx(ctx, ["init", "--target", "debian13", "--yes"])
            self.assertEqual(code, 0, (out, err))
            service = self._service(root, runtime)
            ctx.services[str(root)] = service
            query = ["dpkg-query", "-W", DPKG_PACKAGE_STATUS_FORMAT, "hello"]
            runtime.exec_handler = lambda _, argv, _env_id: (
                ExecResult(0, "hello\t2\tunpacked\n", "") if argv == query else None)
            command = ["install", "--register-only", "hello", "--json"]
            code, out, err = run_ctx(ctx, command)
            self.assertEqual(code, 1, (out, err))
            self.assertIsNone(json.loads(out)["transaction"])
            self.assertIn("hello", err)
            self.assertEqual(service.store.launches_for("debian13"), [])

            record = service.store.load("debian13")
            record["package_recovery_required"] = True
            service.store.save(record, None)
            runtime.events.clear()
            code, out, err = run_ctx(ctx, command)
            self.assertEqual(code, 1, (out, err))
            self.assertIn("pkg recover debian13", err)
            self.assertEqual(runtime.events, [])

    def test_local_app_install_adds_and_checks_missing_guest_python(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            ctx = context(root, runtime)
            self.assertEqual(run_ctx(ctx, ["init", "--target", "debian13", "--yes"])[0], 0)
            service = self._service(root, runtime)
            ctx.services[str(root)] = service
            runtime.python_ready = False
            runtime.copy_in = mock.Mock()
            package = root / "hello.deb"
            package.write_bytes(b"!<arch>\n")

            def simulate_install(_name, argv, _env_id):
                if argv[0] == "apt-get" and "install" in argv and "python3" in argv:
                    runtime.python_ready = True
                return None

            runtime.exec_handler = simulate_install
            argv = ["install", "--package", "hello", str(package), "--json"]
            code, out, err = run_ctx(ctx, argv)
            self.assertEqual(code, 0, (out, err))
            payload = json.loads(out)
            install = payload["transaction"]["native"][-1]["argv"]
            self.assertIn("python3", install)
            self.assertTrue(install[-1].endswith("/hello.deb"))
            self.assertTrue(Path(payload["menu"]).is_file())
            self.assertTrue(runtime.python_ready)

            code, out, err = run_ctx(ctx, argv)
            self.assertEqual(code, 0, (out, err))
            second = json.loads(out)
            self.assertEqual(second["app_id"], payload["app_id"])
            self.assertNotIn("python3", second["transaction"]["native"][-1]["argv"])

    def test_local_wps_install_provisions_hexdump_before_its_postinst(self):
        from test_desktop import SESSION

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            ctx = context(root, runtime)
            with mock.patch("unifier.service.discover_session", return_value=SESSION):
                self.assertEqual(run_ctx(ctx, [
                    "init", "--target", "debian13", "--desktop", "--no-portals", "--yes",
                ])[0], 0)
            ctx.services[str(root)] = self._service(root, runtime)
            runtime.copy_in = mock.Mock()
            package = root / "wps-office.deb"
            package.write_bytes(b"!<arch>\n")

            def simulate_install(_name, argv, _env_id):
                if argv[-1] == "/tmp/ml-incoming/wps-office.deb":
                    runtime.inventory += "wps-office\t12.1.2.29183\n"
                return None

            runtime.exec_handler = simulate_install
            code, out, err = run_ctx(ctx, [
                "install", "--package", "wps-office", "--exec", "/usr/bin/wps",
                "--gui", "--no-repair-deps", "--json", str(package),
            ])
            self.assertEqual(code, 0, (out, err))
            payload = json.loads(out)
            launch = ctx.services[str(root)].show_app(payload["app_id"])
            self.assertEqual(launch["exit_policy"], "stop-children")
            steps = [step["argv"] for step in payload["transaction"]["native"]]
            self.assertEqual(steps, [
                ["apt-get", "update"],
                ["apt-get", "install", "-y", "bsdextrautils", "libasound2t64",
                 "libcurl4t64", "libgbm1", "libgl1", "libgtk-3-0t64", "libnss3",
                 "libx11-xcb1", "libxtst6"],
                ["apt-get", "install", "-y", "/tmp/ml-incoming/wps-office.deb"],
            ])

    def test_tencent_meeting_installs_and_repairs_the_pipewire_client_runtime(self):
        from test_desktop import SESSION

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            ctx = context(root, runtime)
            with mock.patch("unifier.service.discover_session", return_value=SESSION):
                self.assertEqual(run_ctx(ctx, [
                    "init", "--target", "debian13", "--desktop", "--no-portals", "--yes",
                ])[0], 0)
            service = self._service(root, runtime)
            ctx.services[str(root)] = service
            runtime.copy_in = mock.Mock()
            package = root / "wemeet.deb"
            package.write_bytes(b"!<arch>\n")
            client_step = ["apt-get", "install", "-y", "--no-install-recommends", "pipewire-bin"]
            update = ["apt-get", "update"]

            def simulate_install(_name, argv, _env_id):
                if argv == client_step:
                    runtime.inventory += "pipewire-bin\t1.4.2-1\n"
                if argv[-1] == "/tmp/ml-incoming/wemeet.deb":
                    runtime.inventory += "wemeet\t3.26.10.401\n"
                return None

            runtime.exec_handler = simulate_install
            missing = service.repair_dependencies("debian13", ["wemeet"])
            self.assertEqual(missing["phase"], "failed", missing)
            self.assertEqual(missing["native"], [])
            code, out, err = run_ctx(ctx, [
                "install", "--package", "wemeet", "--exec", "/opt/wemeet/wemeetapp.sh",
                "--gui", "--no-repair-deps", "--json", str(package),
            ])
            self.assertEqual(code, 0, (out, err))
            txn = json.loads(out)["transaction"]
            self.assertEqual([step["argv"] for step in txn["native"]], [
                update, client_step, ["apt-get", "install", "-y", "/tmp/ml-incoming/wemeet.deb"],
            ])

            runtime.inventory = runtime.inventory.replace("pipewire-bin\t1.4.2-1\n", "")
            repaired = service.repair_dependencies("debian13", ["wemeet"])
            self.assertEqual(repaired["phase"], "completed", repaired)
            self.assertEqual([step["argv"] for step in repaired["native"]], [update, client_step])
            repeated = service.repair_dependencies("debian13", ["wemeet"])
            self.assertEqual(repeated["phase"], "completed", repeated)
            self.assertEqual(repeated["native"], [])

    def test_missing_guest_python_after_install_prevents_menu_registration(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            ctx = context(root, runtime)
            self.assertEqual(run_ctx(ctx, ["init", "--target", "debian13", "--yes"])[0], 0)
            service = self._service(root, runtime)
            ctx.services[str(root)] = service
            runtime.python_ready = False  # native exit 0 alone does not install the interpreter
            code, out, err = run_ctx(ctx, ["install", "hello", "--json"])
            self.assertEqual(code, 1, (out, err))
            verification = json.loads(out)["transaction"]
            self.assertEqual(verification["failure_phase"], "application-runtime")
            self.assertIn("python3", verification["native"][-1]["argv"])
            self.assertEqual(list((root / "host-applications").glob("*.desktop")), [])
            with self.assertRaises(UnifierError):
                service.app_by_alias("debian13", "hello")

    def test_desktop_application_install_provisions_fonts_when_missing(self):
        from test_desktop import SESSION

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            ctx = context(root, runtime)
            with mock.patch("unifier.service.discover_session", return_value=SESSION):
                code, _, _ = run_ctx(ctx, [
                    "init", "--target", "debian13", "--desktop", "--no-portals", "--yes",
                ])
            self.assertEqual(code, 0)
            ctx.services[str(root)] = self._service(root, runtime)
            ready = False

            def simulate_fonts(_name, argv, _env_id):
                nonlocal ready
                if argv[:2] == ["/bin/sh", "-c"] and "fc-match" in argv[2]:
                    return ExecResult(0 if ready else 1, "", "")
                if argv[:2] == ["apt-get", "install"] and "fonts-dejavu-core" in argv:
                    ready = True
                return None

            runtime.exec_handler = simulate_fonts
            cmd = ["install", "--gui", "--exec", "/usr/bin/hello", "--json", "hello"]
            code, out, err = run_ctx(ctx, cmd)
            self.assertEqual(code, 0, (out, err))
            steps = json.loads(out)["transaction"]["native"]
            self.assertIn("fontconfig", steps[-1]["argv"])
            self.assertIn("fonts-dejavu-core", steps[-1]["argv"])
            code, out, err = run_ctx(ctx, cmd)
            self.assertEqual(code, 0, (out, err))
            self.assertNotIn("fonts-dejavu-core", json.loads(out)["transaction"]["native"][-1]["argv"])

    def test_repair_installed_package_restores_application_runtime(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            ctx = context(root, runtime)
            self.assertEqual(run_ctx(ctx, ["init", "--target", "debian13", "--yes"])[0], 0)
            service = self._service(root, runtime)
            runtime.python_ready = False

            def simulate_install(_name, argv, _env_id):
                if argv[0] == "apt-get" and "install" in argv and "python3" in argv:
                    runtime.python_ready = True
                return None

            runtime.exec_handler = simulate_install
            missing = service.repair_dependencies("debian13", ["missing-app"])
            self.assertEqual(missing["phase"], "failed")
            self.assertEqual(missing["native"], [])
            self.assertFalse(runtime.python_ready)

            repaired = service.repair_dependencies("debian13", ["hello"])
            self.assertEqual(repaired["phase"], "completed", repaired)
            self.assertIn("python3", repaired["native"][-1]["argv"])
            self.assertTrue(runtime.python_ready)
            repeated = service.repair_dependencies("debian13", ["hello"])
            self.assertEqual(repeated["phase"], "completed", repeated)
            self.assertEqual(repeated["native"], [])

    def test_disabled_target_install_has_no_transaction_or_container_side_effect(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            ctx = context(root, runtime)
            code, out, err = run_ctx(
                ctx, ["init", "--target", "debian13", "--yes"])
            self.assertEqual(code, 0, (out, err))
            run_ctx(ctx, ["configure", "--target", "arch", "--yes"])
            runtime.events.clear()
            code, out, err = run_ctx(
                ctx, ["install", "--target", "debian13", "hello"])
            self.assertEqual(code, 1)
            self.assertIn(localized("disabled", key="install.target_disabled"), err)
            self.assertEqual(runtime.events, [])
            self.assertEqual(list((root / ".lab/state/transactions").glob("*.json"))
                             if (root / ".lab/state/transactions").exists() else [], [])

    def test_local_format_mismatch_is_refused_before_any_runtime_call(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            ctx = context(root, runtime)
            code, out, err = run_ctx(
                ctx, ["init", "--target", "debian13", "--yes"])
            self.assertEqual(code, 0, (out, err))
            package = root / "foreign.rpm"
            package.write_bytes(b"\xed\xab\xee\xdb" + b"0" * 32)
            runtime.events.clear()
            code, out, err = run_ctx(
                ctx, ["install", "--target", "debian13", str(package)])
            self.assertEqual(code, 1)
            self.assertIn(localized("not accepted"), err)
            self.assertEqual(runtime.events, [])

    def test_hidden_package_stays_out_of_the_application_menu(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            runtime.desktop_files["/usr/share/applications/hello.desktop"] = (
                "[Desktop Entry]\nName=Hello\nNoDisplay=true\nExec=/usr/bin/hello\n")
            ctx = context(root, runtime)
            self.assertEqual(run_ctx(ctx, ["init", "--target", "debian13", "--yes"])[0], 0)
            service = self._service(root, runtime)
            ctx.services[str(root)] = service
            code, out, err = run_ctx(ctx, ["install", "hello", "--json"])
            self.assertEqual(code, 0, (out, err))
            payload = json.loads(out)
            self.assertEqual(payload["app"], "hello")
            self.assertIsNone(payload["menu"])
            self.assertEqual(list((root / "host-applications").glob("*.desktop")), [])
            self.assertFalse((root / "host-applications" / "mimeapps.list").exists())

    def test_dotted_desktop_id_is_registered_under_a_store_safe_alias(self):
        # A vendor desktop id keeps dots; the record store does not. The alias
        # has to be folded at discovery time, not rejected later as a broken
        # entry (observed with com.alibabainc.dingtalk on Debian 13).
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            runtime.inventory = "base\t1\ncom.alibabainc.dingtalk\t2\n"
            runtime.package_files = {
                "com.alibabainc.dingtalk":
                    "/opt/apps/com.alibabainc.dingtalk/files/Elevator.sh\n"
                    "/usr/share/applications/com.alibabainc.dingtalk.desktop\n",
            }
            runtime.desktop_files = {
                "/usr/share/applications/com.alibabainc.dingtalk.desktop":
                    "[Desktop Entry]\nName=DingTalk\n"
                    "Exec=/opt/apps/com.alibabainc.dingtalk/files/Elevator.sh %U\n",
            }
            ctx = context(root, runtime)
            self.assertEqual(run_ctx(ctx, ["init", "--target", "debian13", "--yes"])[0], 0)
            service = self._service(root, runtime)
            ctx.services[str(root)] = service
            code, out, err = run_ctx(ctx, ["install", "com.alibabainc.dingtalk", "--json"])
            self.assertEqual(code, 0, (out, err))
            payload = json.loads(out)
            self.assertEqual(payload["app"], "com-alibabainc-dingtalk")
            self.assertEqual(payload["executable"],
                             "/opt/apps/com.alibabainc.dingtalk/files/Elevator.sh")
            launch = service.app_by_alias("debian13", "com-alibabainc-dingtalk")
            self.assertEqual(launch["id"], payload["app_id"])
            self.assertEqual(launch["argv"],
                             ["/opt/apps/com.alibabainc.dingtalk/files/Elevator.sh"])
            self.assertIn("Name=DingTalk", Path(payload["menu"]).read_text(encoding="utf-8"))

    def _repair_stuck_service(self, root, runtime, **updates):
        """Service whose package transaction installs the package but cannot finish repair."""
        service = self._service(root, runtime)
        real = service.install_packages

        def repair_stuck(env_id, items, **kwargs):
            # Debian 13 ships no provider at all for one SONAME the vendor
            # package needs, while the package transaction itself succeeded.
            txn = real(env_id, items, **kwargs)
            txn["phase"] = "failed"
            txn["failure_phase"] = "dependency-repair"
            txn["native_error"] = ("dependency liblber-2.4.so.2 has 0 repository "
                                   "providers; automatic selection is unresolved")
            txn["dependency_repair"].update(
                {"status": "unresolved", "unresolved": ["liblber-2.4.so.2"],
                 "unresolvable": {"absent": ["liblber-2.4.so.2"], "ambiguous": []}})
            txn.update(updates)
            return txn

        service.install_packages = repair_stuck
        return service

    def test_unresolved_runtime_libraries_still_register_the_software_list_entry(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            ctx = context(root, runtime)
            self.assertEqual(run_ctx(ctx, ["init", "--target", "debian13", "--yes"])[0], 0)
            service = self._repair_stuck_service(root, runtime)
            ctx.services[str(root)] = service
            code, out, err = run_ctx(ctx, ["install", "hello", "--json"])
            self.assertEqual(code, 1, (out, err))
            payload = json.loads(out)
            self.assertEqual(payload["transaction"]["phase"], "failed")
            self.assertEqual(payload["transaction"]["failure_phase"], "dependency-repair")
            self.assertEqual(payload["app"], "hello")
            menu = Path(payload["menu"])
            self.assertTrue(menu.is_file())
            self.assertIn("Name=Hello", menu.read_text(encoding="utf-8"))
            self.assertEqual(list((root / "host-applications").glob("*.desktop")), [menu])
            self.assertEqual(service.app_by_alias("debian13", "hello")["id"],
                             payload["app_id"])
            self.assertIn("liblber-2.4.so.2", out)
            # In machine mode the human summaries move to stderr.
            self.assertIn("liblber-2.4.so.2", err)
            self.assertIn(localized("did not converge", key="install.deps_unresolved"), err)
            self.assertNotIn(localized("completed", key="install.transaction_ok"), err)

    def test_unreconciled_dependency_failure_does_not_register(self):
        for updates in (
                {"phase": "needs-recovery", "recovery_required": True},
                {"inventory_status": "unknown"},
                {"verification": {"packages": {"hello": True},
                                  "isolation": ["peer changed"]}}):
            with self.subTest(updates=updates), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                runtime = self._runtime()
                ctx = context(root, runtime)
                self.assertEqual(run_ctx(ctx, ["init", "--target", "debian13", "--yes"])[0], 0)
                service = self._repair_stuck_service(root, runtime, **updates)
                ctx.services[str(root)] = service
                code, out, err = run_ctx(ctx, ["install", "hello", "--json"])
                self.assertEqual(code, 1, (out, err))
                self.assertNotIn("app", json.loads(out))
                self.assertEqual(list((root / "host-applications").glob("*.desktop")), [])
                with self.assertRaises(UnifierError):
                    service.app_by_alias("debian13", "hello")

    def test_dependency_scan_error_with_verified_install_still_exports_menu(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            ctx = context(root, runtime)
            self.assertEqual(run_ctx(ctx, ["init", "--target", "debian13", "--yes"])[0], 0)
            error = "ELF inspection did not complete"
            service = self._repair_stuck_service(
                root, runtime, native_error=error,
                dependency_repair={"scope": "package-elf-needed", "status": "unresolved",
                                   "error": error, "unresolved": []})
            ctx.services[str(root)] = service
            code, out, err = run_ctx(ctx, ["install", "hello", "--json"])
            self.assertEqual(code, 1, (out, err))
            payload = json.loads(out)
            self.assertEqual(payload["transaction"]["failure_phase"], "dependency-repair")
            self.assertEqual(payload["app"], "hello")
            self.assertIn("Name=Hello", Path(payload["menu"]).read_text(encoding="utf-8"))
            self.assertIn(error, err)

    def test_native_failure_without_an_installed_package_still_refuses_the_entry(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            ctx = context(root, runtime)
            self.assertEqual(run_ctx(ctx, ["init", "--target", "debian13", "--yes"])[0], 0)
            service = self._service(root, runtime)
            ctx.services[str(root)] = service
            real = service.install_packages

            def declined(env_id, items, **kwargs):
                txn = real(env_id, items, **kwargs)
                txn["phase"] = "failed"
                txn["failure_phase"] = "native-command"
                txn["native_error"] = "apt-get install was declined"
                txn["verification"] = {"ok": False, "packages": {}, "problems": ["declined"]}
                return txn

            service.install_packages = declined
            code, out, err = run_ctx(ctx, ["install", "hello", "--json"])
            self.assertEqual(code, 1, (out, err))
            self.assertEqual(list((root / "host-applications").glob("*.desktop")), [])
            with self.assertRaises(UnifierError):
                service.app_by_alias("debian13", "hello")
            self.assertNotIn(localized("did not converge", key="install.deps_unresolved"), err)


class MissingEnvironmentStatus(unittest.TestCase):
    def test_adopted_shared_path_requires_a_matching_bind_and_existing_directory(self):
        from unifier.service import EnvironmentService
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy = root / "legacy"
            shared = root / "documents"
            shared.mkdir()
            runtime = ShortcutRuntime()
            runtime.identities["legacy"] = dict(runtime.identities["debian13"])
            ctx = context(root / "new", runtime)
            service = EnvironmentService(legacy, runtime, CONFIG, LOCK, **SERVICE_KWARGS)
            record = service.create("debian13", "legacy", [str(shared)], "pasta")
            name = record["runtime"]["container_name"]
            self.assertEqual(run_ctx(ctx, [
                "adopt", "--target", "debian13", "--root", str(legacy),
                "--environment", "legacy"])[0], 0)
            runtime.events.clear()
            path_args = ["path", "debian13", "--files"]
            dirs_args = ["dirs", "debian13", "--json"]
            self.assertEqual(run_ctx(ctx, path_args)[:2], (0, f"{shared}\n"))
            row = json.loads(run_ctx(ctx, dirs_args)[1])["targets"][0]
            self.assertFalse(row["files_mounted"])
            self.assertEqual(row["shared_files_dir"], str(shared))

            info = runtime.containers[name]
            runtime.containers[name] = replace(
                info, bind_mounts=((str(shared), str(shared), False),))
            self.assertEqual(run_ctx(ctx, path_args + ["--writable"])[0], 1)
            self.assertEqual(run_ctx(ctx, path_args)[0], 0)

            runtime.containers[name] = replace(info, bind_mounts=())
            self.assertEqual(run_ctx(ctx, path_args)[0], 1)
            self.assertEqual(json.loads(run_ctx(ctx, dirs_args)[1])["targets"][0]
                             ["shared_directories"][0]["status"], "not-bound")

            runtime.containers[name] = info
            shared.rmdir()
            self.assertEqual(run_ctx(ctx, path_args)[0], 1)
            self.assertEqual(json.loads(run_ctx(ctx, dirs_args)[1])["targets"][0]
                             ["shared_directories"][0]["status"], "unavailable")
            self.assertEqual(runtime.events, [])

    def test_removed_environment_is_missing_not_ready_or_mounted(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            service = ctx.service_for("debian13")
            service.remove("debian13")
            runtime.events.clear()
            state_before = ctx.state.path.read_bytes()

            code, out, err = run_ctx(ctx, ["list", "--json"])
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            row = next(item for item in payload["targets"]
                       if item["target"] == "debian13")
            self.assertEqual(row["state"], "missing")
            self.assertTrue(row["selected"])
            self.assertTrue(row["configured"])
            self.assertFalse(row["files_mounted"])
            self.assertEqual(row["container_state"], "missing")
            self.assertEqual(row["container_label"], "—")
            self.assertIsNotNone(row["failure"])
            self.assertIn("missing", row["error"])
            self.assertEqual(payload["enabled"], ["debian13"])
            self.assertEqual(payload["retained"], [])
            self.assertEqual(payload["missing"], ["debian13"])
            self.assertEqual(payload["failed"], ["debian13"])
            # Listing is read-only; the stale installation selection is not
            # rewritten just to make the output look consistent.
            self.assertEqual(ctx.state.path.read_bytes(), state_before)

            code, out, err = run_ctx(ctx, ["dirs", "debian13", "--json"])
            self.assertEqual(code, 0, err)
            row = json.loads(out)["targets"][0]
            self.assertEqual(row["state"], "missing")
            self.assertFalse(row["files_mounted"])
            self.assertEqual(row["container_state"], "missing")
            self.assertEqual(row["container_label"], "—")

            code, out, err = run_ctx(ctx, ["dirs", "debian13"])
            self.assertEqual(code, 0, err)
            self.assertIn(localized("environment record missing", key="status.environment_missing"), out)
            self.assertIn(localized("NOT mounted", key="dirs.files_unmounted"), out)

            code, out, err = run_ctx(ctx, ["path", "debian13", "--files"])
            self.assertEqual(code, 1, (out, err))
            self.assertIn(localized("not configured", key="path.not_configured"), err)

            for argv in (["start", "debian13"],
                         ["install", "--target", "debian13", "jq"],
                         ["run", "--target", "debian13", "missing-app"],
                         ["ls", "debian13", "/"],
                         ["stop", "debian13"]):
                with self.subTest(argv=argv):
                    runtime.events.clear()
                    code, out, err = run_ctx(ctx, list(argv))
                    self.assertEqual(code, 1, (argv, out, err))
                    self.assertEqual(
                        [event for event in runtime.events
                         if event[0] in {"create", "start", "remove"}], [])

            code, out, err = run_ctx(ctx, ["list"])
            self.assertEqual(code, 0, err)
            self.assertIn(localized("environment record missing", key="status.environment_missing"), out)
            self.assertNotIn("\t" + localized("ready", key="status.ready") + "\t", out)

    def test_changed_container_id_cannot_stay_ready_or_mounted(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            service = ctx.service_for("debian13")
            record = service.store.load("debian13")
            record["runtime"]["container_id"] = "cid-forged"
            service.store.save(record, None)
            runtime.events.clear()
            state_before = ctx.state.path.read_bytes()

            code, out, err = run_ctx(ctx, ["list", "--json"])
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            row = next(item for item in payload["targets"]
                       if item["target"] == "debian13")
            self.assertEqual(row["state"], "failed")
            self.assertFalse(row["files_mounted"])
            self.assertIn("container id changed", row["error"])
            self.assertEqual(payload["retained"], [])
            self.assertEqual(payload["failed"], ["debian13"])
            self.assertEqual(ctx.state.path.read_bytes(), state_before)

            code, out, err = run_ctx(ctx, ["dirs", "debian13", "--json"])
            self.assertEqual(code, 0, err)
            row = json.loads(out)["targets"][0]
            self.assertEqual(row["state"], "failed")
            self.assertFalse(row["files_mounted"])

            runtime.events.clear()
            code, out, err = run_ctx(ctx, ["start", "debian13"])
            self.assertEqual(code, 1, (out, err))
            self.assertEqual(
                [event for event in runtime.events
                 if event[0] in {"create", "start", "remove"}], [])


class Adoption(unittest.TestCase):
    def test_adopt_reads_identity_without_modifying_legacy_state_and_reports_mount_truth(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy = root / "legacy-root"
            runtime = self._runtime()
            from unifier.service import EnvironmentService
            class StaticHost:
                def snapshot(self):
                    return {"packages": {"available": True, "tool": "rpm",
                                         "sha256": "host", "count": 1, "error": None},
                            "entries": {"directory": "/tmp/apps", "names": []}}
            legacy_service = EnvironmentService(
                legacy, runtime, CONFIG, LOCK, host_observer=StaticHost(),
                **SERVICE_KWARGS)
            runtime.identities["freecad"] = dict(runtime.identities["debian13"])
            old = legacy_service.create("debian13", "freecad", [], "pasta")
            before = (legacy / ".lab/state/environments/freecad.json").read_bytes()
            digest = hashlib.sha256(before).hexdigest()
            new_root = root / "new-root"
            ctx = context(new_root, runtime)
            files = new_root / "containers/debian13/files"
            files.mkdir(parents=True)
            os.symlink(str(files), legacy / "not-used")
            code, out, err = run_ctx(
                ctx, ["adopt", "--target", "debian13", "--root", str(legacy),
                      "--environment", "freecad", "--json"])
            self.assertEqual(code, 0, (out, err))
            payload = json.loads(out)
            self.assertEqual(payload["environment_uuid"], old["environment_uuid"])
            self.assertEqual(payload["container_id"], old["runtime"]["container_id"])
            self.assertFalse(payload["files_mounted"])
            after = (legacy / ".lab/state/environments/freecad.json").read_bytes()
            self.assertEqual(hashlib.sha256(after).hexdigest(), digest)
            state = json.loads((new_root / "install-state.json").read_text())
            self.assertEqual(state["targets"]["debian13"]["source"], "adopted")
            self.assertEqual(state["targets"]["debian13"]["source_environment"],
                             "freecad")
            code, out, err = run_ctx(ctx, ["dirs", "debian13", "--json"])
            self.assertEqual(code, 0, (out, err))
            row = json.loads(out)["targets"][0]
            self.assertFalse(row["files_mounted"])
            self.assertEqual(row["source_environment"], "freecad")

    def test_adopt_refuses_to_replace_a_new_environment(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = self._runtime()
            legacy = root / "legacy"
            from unifier.service import EnvironmentService
            class StaticHost:
                def snapshot(self):
                    return {"packages": {"available": True, "tool": "rpm",
                                         "sha256": "host", "count": 1, "error": None},
                            "entries": {"directory": "/tmp/apps", "names": []}}
            legacy_service = EnvironmentService(
                legacy, runtime, CONFIG, LOCK, host_observer=StaticHost(),
                **SERVICE_KWARGS)
            runtime.identities["freecad"] = dict(runtime.identities["debian13"])
            legacy_service.create("debian13", "freecad", [], "pasta")
            new_root = root / "new"
            ctx, _runtime = ready_context(new_root, ("debian13",))
            code, out, err = run_ctx(
                ctx, ["adopt", "--target", "debian13", "--root", str(legacy),
                      "--environment", "freecad"])
            self.assertEqual(code, 1)
            self.assertIn(localized("conflict", key="adopt.conflict"), err)

    def _runtime(self):
        runtime = ShortcutRuntime()
        runtime.inventory = "base\t1\n"
        return runtime


class WorkerRoot(unittest.TestCase):
    def test_worker_environment_pins_one_absolute_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = worker_environment(root, {"UNIFIER_HOME": "/somewhere/else",
                                            "PATH": "/bin"})
            self.assertEqual(env["UNIFIER_HOME"], str(root.resolve()))
            self.assertEqual(env["PATH"], "/bin")

    def test_file_worker_spawn_inherits_root(self):
        from unifier.file_routes import FileRoutes
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            service = SimpleNamespace(root=root)
            routes = FileRoutes(root, service)
            captured = {}

            class Process:
                def wait(self):
                    return 0
            def popen(command, **kwargs):
                captured.update(kwargs)
                return Process()
            with mock.patch("unifier.file_routes.subprocess.Popen", popen):
                routes._spawn_worker("/not/used", "edit")
            self.assertEqual(captured["env"]["UNIFIER_HOME"], str(root.resolve()))


class LabPullFilter(unittest.TestCase):
    def test_only_selected_targets_are_pulled(self):
        from tools import lab
        calls = []
        output = Path(tempfile.mkdtemp()) / "pull.json"
        with mock.patch("unifier.compatibility.observe_host", return_value=HOST_FACTS), \
                mock.patch.object(lab, "require_rootless", return_value={}), \
                mock.patch.object(lab, "command", side_effect=lambda argv, **kw: (
                    calls.append(argv) or
                    json.dumps([{"Id": "id-" + argv[-1][-8:], "Size": 1}]))):
            lab.pull_images(SimpleNamespace(target=["debian13"], output=output))
        pulled = [item[-1] for item in calls if item[:2] == ["podman", "pull"]]
        self.assertEqual(len(pulled), 1)
        self.assertIn("debian", pulled[0])
        self.assertNotIn("fedora", pulled[0])
        self.assertNotIn("archlinux", pulled[0])


class AdditionalContracts(unittest.TestCase):
    def test_low_level_help_is_reachable_without_a_runtime(self):
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch.dict(os.environ, {"UNIFIER_HOME": temporary}), \
                mock.patch("unifier.runtime.PodmanRuntime",
                           side_effect=AssertionError("runtime constructed")):
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["help", "env"])
            self.assertEqual(code, 0, (out.getvalue(), err.getvalue()))
            self.assertIn("env", out.getvalue())
            self.assertIn("create", out.getvalue())

    def test_argument_error_is_localized(self):
        with tempfile.TemporaryDirectory() as temporary:
            ctx = context(Path(temporary), environ={"LC_ALL": "zh_CN.UTF-8"},
                          locale_files=())
            code, out, err = run_ctx(ctx, ["path", "debian13"])
            self.assertEqual(code, 1)
            self.assertIn("参数错误", err)

    def test_init_json_stdout_is_one_document(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            ctx.json_mode = False
            code, out, err = run_ctx(
                ctx, ["init", "--target", "debian13", "--yes", "--json"])
            self.assertEqual(code, 0, (out, err))
            payload = json.loads(out)
            self.assertEqual(payload["enabled"], ["debian13"])

    def test_missing_local_package_is_refused_before_runtime(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            runtime.events.clear()
            code, out, err = run_ctx(ctx, ["install", str(root / "missing.deb")])
            self.assertEqual(code, 1)
            self.assertIn(localized("not a file"), err)
            self.assertEqual(runtime.events, [])

    def test_existing_headless_environment_is_not_silently_reused_as_desktop(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            runtime.events.clear()
            code, out, err = run_ctx(
                ctx, ["init", "--target", "debian13", "--desktop", "--yes"])
            self.assertEqual(code, 1)
            self.assertIn("desktop", err)
            self.assertEqual(runtime.events, [])

    def test_adoption_lists_other_legacy_containers_for_the_same_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy = root / "legacy"
            runtime = ShortcutRuntime()
            runtime.inventory = "base\t1\n"
            runtime.identities["freecad"] = dict(runtime.identities["debian13"])
            runtime.identities["notes"] = dict(runtime.identities["debian13"])
            from unifier.service import EnvironmentService
            class StaticHost:
                def snapshot(self):
                    return {"packages": {"available": True, "tool": "rpm",
                                         "sha256": "host", "count": 1, "error": None},
                            "entries": {"directory": "/tmp/apps", "names": []}}
            legacy_service = EnvironmentService(
                legacy, runtime, CONFIG, LOCK, host_observer=StaticHost(),
                **SERVICE_KWARGS)
            legacy_service.create("debian13", "freecad", [], "pasta")
            # Seed a historical duplicate that predates service-side uniqueness.
            with mock.patch.object(legacy_service, "_require_unique_target"):
                legacy_service.create("debian13", "notes", [], "pasta")
            ctx = context(root / "new", runtime)
            code, out, err = run_ctx(
                ctx, ["adopt", "--target", "debian13", "--root", str(legacy),
                      "--environment", "freecad", "--json"])
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(json.loads(out)["conflicts"], ["notes"])

    def test_installer_refuses_to_overwrite_an_unknown_file(self):
        from tools import install_unifier
        with tempfile.TemporaryDirectory() as temporary:
            bin_dir = Path(temporary)
            destination = bin_dir / "unifier"
            destination.write_text("#!/bin/sh\necho unknown\n", encoding="utf-8")
            destination.chmod(0o755)
            code = install_unifier.main(["--bin-dir", str(bin_dir)])
            self.assertEqual(code, 1)
            self.assertEqual(destination.read_text(encoding="utf-8"),
                             "#!/bin/sh\necho unknown\n")

    def test_supervised_open_worker_inherits_the_installation_root(self):
        from unifier import on_demand
        from unifier.service import EnvironmentService
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = ShortcutRuntime()
            runtime.inventory = "base\t1\n"
            class StaticHost:
                def snapshot(self):
                    return {"packages": {"available": True, "tool": "rpm",
                                         "sha256": "host", "count": 1, "error": None},
                            "entries": {"directory": "/tmp/apps", "names": []}}
            service = EnvironmentService(root, runtime, CONFIG, LOCK,
                                         host_observer=StaticHost(),
                                         **SERVICE_KWARGS)
            service.create("debian13", "debian13", [], "pasta")
            service.add_app("debian13", "hello", "/usr/bin/true",
                            ["/usr/bin/true"], on_demand=True,
                            desktop_required=False)
            captured = {}
            class Process:
                def wait(self):
                    return 0
            def popen(command, **kwargs):
                captured.update(kwargs)
                return Process()
            with mock.patch.object(on_demand.subprocess, "Popen", popen):
                result = on_demand.supervised_open(service, "hello", [])
            self.assertEqual(result.returncode, 0)
            self.assertEqual(captured["env"]["UNIFIER_HOME"], str(root.resolve()))
            self.assertEqual(captured["env"]["MULTILINUX_APP_WORKER"], "1")


    def test_install_refuses_ambiguous_multiple_environments_for_one_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = ShortcutRuntime()
            runtime.inventory = "base\t1\nhello\t2\n"
            ctx = context(root, runtime)
            code, out, err = run_ctx(
                ctx, ["init", "--target", "debian13", "--yes"])
            self.assertEqual(code, 0, (out, err))
            from unifier.service import EnvironmentService
            class StaticHost:
                def snapshot(self):
                    return {"packages": {"available": True, "tool": "rpm",
                                         "sha256": "host", "count": 1, "error": None},
                            "entries": {"directory": "/tmp/apps", "names": []}}
            service = EnvironmentService(root, runtime, CONFIG, LOCK,
                                         host_observer=StaticHost(),
                                         **SERVICE_KWARGS,
                                         **isolated_desktop_kwargs(root))
            runtime.identities["other"] = dict(runtime.identities["debian13"])
            # Old duplicate records must still be detected without making new ones legal.
            with mock.patch.object(service, "_require_unique_target"):
                service.create("debian13", "other", [], "pasta")
            ctx.services[str(root)] = service
            runtime.events.clear()
            code, out, err = run_ctx(ctx, ["install", "hello"])
            self.assertEqual(code, 1)
            self.assertIn(localized("multiple environment"), err)
            self.assertEqual(runtime.events, [])
            self.assertFalse((root / ".lab/state/transactions").exists())


class IsolatedRoot(unittest.TestCase):
    def test_low_level_control_state_is_written_under_unifier_home(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            data = home / "project-data"
            data.mkdir()
            with mock.patch.dict(os.environ, {"UNIFIER_HOME": str(home)}):
                out, err = StringIO(), StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(["root", "add", str(data)])
            self.assertEqual(code, 0, (out.getvalue(), err.getvalue()))
            record = json.loads(out.getvalue())
            self.assertEqual(record["locator"], str(data.resolve()))
            self.assertTrue((home / ".lab/state").is_dir())
            repo_state = ROOT / ".lab/state/data-roots.json"
            if repo_state.is_file():
                self.assertNotIn(record["root_uuid"],
                                 repo_state.read_text(encoding="utf-8"))


class RepairContracts(unittest.TestCase):
    def _static_service(self, root, runtime):
        from unifier.service import EnvironmentService
        class StaticHost:
            def snapshot(self):
                return {"packages": {"available": True, "tool": "rpm",
                                     "sha256": "host", "count": 1, "error": None},
                        "entries": {"directory": "/tmp/apps", "names": []}}
        return EnvironmentService(root, runtime, CONFIG, LOCK,
                                  host_observer=StaticHost(),
                                  **SERVICE_KWARGS,
                                  **isolated_desktop_kwargs(root))

    def _legacy(self, root, runtime, env_id="freecad"):
        runtime.identities[env_id] = dict(runtime.identities["debian13"])
        service = self._static_service(root, runtime)
        record = service.create("debian13", env_id, [], "pasta")
        return service, record

    def test_stopped_ls_requests_projected_link_semantics(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            mount = root / "view-mount"
            (mount / "bin").mkdir(parents=True)
            manager = mock.Mock()
            manager.list.return_value = []
            manager.open.return_value = {
                "environment_id": "debian13", "view_uuid": "view-p",
                "mountpoint": str(mount), "state": "ready",
            }
            manager.revoke.return_value = {}
            ctx.view_managers[str(root)] = manager
            seen = {}
            def fake(root_path, guest_path, *, projected=False):
                seen["projected"] = projected
                return {"path": guest_path, "entries": ["bin"]}
            with mock.patch.object(shortcuts, "list_guest_directories", fake):
                code, out, err = run_ctx(ctx, ["ls", "debian13", "/"])
            self.assertEqual(code, 0, (out, err))
            self.assertIs(seen.get("projected"), True)

    def test_adopt_rejects_stale_uuid_or_container_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = ShortcutRuntime()
            runtime.inventory = "base\t1\n"
            legacy = root / "legacy"
            legacy_service, old = self._legacy(legacy, runtime)
            ctx = context(root / "new", runtime)
            code, out, err = run_ctx(
                ctx, ["adopt", "--target", "debian13", "--root", str(legacy),
                      "--environment", "freecad", "--json"])
            self.assertEqual(code, 0, (out, err))
            legacy_service.remove("freecad")
            legacy_service.create("debian13", "freecad", [], "pasta")
            runtime.events.clear()
            code, out, err = run_ctx(ctx, ["start", "debian13"])
            self.assertEqual(code, 1)
            self.assertIn(localized("stale"), err)
            self.assertEqual(runtime.events, [])

    def test_adopt_requires_versioned_identity_and_proves_runtime(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = ShortcutRuntime()
            runtime.inventory = "base\t1\n"
            legacy = root / "legacy"
            legacy_service, record = self._legacy(legacy, runtime)
            record.pop("environment_uuid", None)
            record.pop("generation", None)
            record["schema_version"] = 1
            legacy_service.store.save(record, None)
            ctx = context(root / "new", runtime)
            code, out, err = run_ctx(
                ctx, ["adopt", "--target", "debian13", "--root", str(legacy),
                      "--environment", "freecad"])
            self.assertEqual(code, 1)
            self.assertIn("identity", err)
            # A removed runtime container is not accepted as an adopted identity.
            legacy_service, record = self._legacy(root / "legacy2", runtime,
                                                  env_id="notes")
            runtime.containers.pop(
                legacy_service.store.load("notes")["runtime"]["container_name"])
            ctx2 = context(root / "new2", runtime)
            code, out, err = run_ctx(
                ctx2, ["adopt", "--target", "debian13", "--root",
                       str(root / "legacy2"), "--environment", "notes"])
            self.assertEqual(code, 1)
            self.assertIn(localized("stale"), err)

    def test_exec_arguments_distinguish_components_and_are_registered_literally(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = ShortcutRuntime()
            runtime.inventory = "base\t1\nwps-office\t2\n"
            runtime.package_files = {
                "wps-office": ("/usr/share/applications/wps-writer.desktop\n"
                               "/usr/share/applications/wps-sheets.desktop\n"),
            }
            runtime.desktop_files = {
                "/usr/share/applications/wps-writer.desktop":
                    "[Desktop Entry]\nExec=/usr/bin/wps --component=writer %F\n",
                "/usr/share/applications/wps-sheets.desktop":
                    "[Desktop Entry]\nExec=/usr/bin/wps --component=sheets %U\n",
            }
            ctx = context(root, runtime)
            code, out, err = run_ctx(ctx, ["init", "--target", "debian13", "--yes"])
            self.assertEqual(code, 0, (out, err))
            service = self._static_service(root, runtime)
            ctx.services[str(root)] = service
            code, out, err = run_ctx(ctx, ["install", "wps-office"])
            self.assertEqual(code, 1)
            self.assertIn("--component=writer", err)
            self.assertIn("--component=sheets", err)
            ctx.stdin_isatty = True
            ctx.input_fn = lambda prompt="": "2"
            code, out, err = run_ctx(ctx, ["install", "wps-office", "--json"])
            self.assertEqual(code, 0, (out, err))
            payload = json.loads(out)
            self.assertEqual(payload["app"], "wps-sheets")
            launch = service.app_by_alias("debian13", "wps-sheets")
            self.assertEqual(launch["argv"],
                             ["/usr/bin/wps", "--component=sheets"])
            self.assertEqual(launch["user"], "1000:1000")

    def test_same_alias_is_namespaced_per_target_and_run_picks_the_right_instance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = ShortcutRuntime()
            runtime.inventory = "base\t1\nhello\t2\n"
            runtime.package_files = {"hello": "/usr/bin/hello\n"}
            ctx = context(root, runtime)
            code, out, err = run_ctx(
                ctx, ["init", "--target", "debian13", "--target", "fedora44",
                      "--yes"])
            self.assertEqual(code, 0, (out, err))
            code, out, err = run_ctx(
                ctx, ["install", "--target", "debian13", "hello", "--json"])
            self.assertEqual(code, 0, (out, err))
            debian = json.loads(out)
            code, out, err = run_ctx(
                ctx, ["install", "--target", "fedora44", "hello", "--json"])
            self.assertEqual(code, 0, (out, err))
            fedora = json.loads(out)
            self.assertEqual(debian["app"], "hello")
            self.assertEqual(fedora["app"], "hello")
            self.assertNotEqual(debian["app_id"], fedora["app_id"])
            state = json.loads((root / "install-state.json").read_text())
            deb = ctx.service_for("debian13", state)
            fed = ctx.service_for("fedora44", state)
            self.assertEqual(deb.app_by_alias("debian13", "hello")["id"],
                             debian["app_id"])
            self.assertEqual(fed.app_by_alias("fedora44", "hello")["id"],
                             fedora["app_id"])
            calls = []
            deb.open_app = lambda app, extra: (calls.append((app, extra))
                                               or ExecResult(0, "", ""))
            self.assertEqual(run_ctx(ctx, ["run", "--target", "debian13",
                                           "hello"])[0], 0)
            self.assertEqual(run_ctx(ctx, ["run", "--target", "fedora44",
                                           "hello"])[0], 0)
            self.assertEqual(calls, [
                (debian["app_id"], []),
                (fedora["app_id"], []),
            ])

    def test_help_anywhere_before_double_dash_has_no_runtime_and_respects_boundary(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            with mock.patch.dict(os.environ, {"UNIFIER_HOME": str(home)}), \
                    mock.patch("unifier.runtime.PodmanRuntime",
                               side_effect=AssertionError("runtime constructed")):
                out, err = StringIO(), StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(["install", "--target", "arch", "--help"])
                self.assertEqual(code, 0, (out.getvalue(), err.getvalue()))
                self.assertIn(localized("Usage", key="help.usage_prefix"), out.getvalue())
            self.assertFalse((home / "install-state.json").exists())
            self.assertFalse(shortcuts._wants_help(
                ["run", "--target", "arch", "hello", "--", "--help"]))
            self.assertTrue(shortcuts._wants_help(
                ["install", "--target", "arch", "--help"]))

    def test_json_stdout_has_no_progress_text(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = ShortcutRuntime()
            runtime.inventory = "base\t1\nhello\t2\n"
            runtime.package_files = {"hello": "/usr/bin/hello\n"}
            ctx = context(root, runtime)
            code, out, err = run_ctx(
                ctx, ["init", "--target", "debian13", "--yes"])
            self.assertEqual(code, 0, (out, err))
            ctx.services[str(root)] = self._static_service(root, runtime)
            code, out, err = run_ctx(ctx, ["install", "hello", "--json"])
            self.assertEqual(code, 0, (out, err))
            self.assertTrue(out.lstrip().startswith("{"))
            json.loads(out)
            self.assertIn(localized("installing", key="install.packages"), err)

    def test_reinit_and_install_refuse_a_record_with_the_wrong_target_or_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = ShortcutRuntime()
            runtime.inventory = "base\t1\nhello\t2\n"
            runtime.package_files = {"hello": "/usr/bin/hello\n"}
            ctx, _ = ready_context(root)
            service = self._static_service(root, runtime)
            ctx.services[str(root)] = service
            record = service.store.load("debian13")
            record["target"] = "fedora44"
            service.store.save(record, None)
            runtime.events.clear()
            code, out, err = run_ctx(ctx, ["install", "hello"])
            self.assertEqual(code, 1)
            self.assertIn("target", err)
            self.assertEqual(runtime.events, [])
            code, out, err = run_ctx(
                ctx, ["init", "--target", "debian13", "--yes"])
            self.assertEqual(code, 1)
            self.assertIn(localized("does not match", key="target.record_mismatch"), err)

    def test_stop_refuses_corrupt_or_live_occupancy_without_stopping(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            service = ctx.service_for("debian13")
            service.start("debian13")
            lease = root / ".lab/leases/debian13.json"
            lease.parent.mkdir(parents=True, exist_ok=True)
            lease.write_text("{not json", encoding="utf-8")
            runtime.events.clear()
            code, out, err = run_ctx(ctx, ["stop", "debian13"])
            self.assertEqual(code, 1)
            self.assertIn(localized("cannot be confirmed"), err)
            self.assertNotIn("stop", [event[0] for event in runtime.events])
            from unifier.on_demand import process_stamp
            lease.write_text(json.dumps({"leases": {"tok": {
                "pid": os.getpid(), "stamp": process_stamp(os.getpid()),
                "app_id": "hello"}}}), encoding="utf-8")
            runtime.events.clear()
            code, out, err = run_ctx(ctx, ["stop", "debian13"])
            self.assertEqual(code, 1)
            self.assertIn("hello", err)
            self.assertNotIn("stop", [event[0] for event in runtime.events])

    def test_stop_refuses_while_a_native_package_transaction_holds_the_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            service = ctx.service_for("debian13")
            service.start("debian13")
            entered, release = threading.Event(), threading.Event()
            original = service._package_transaction_locked

            def slow(*args, **kwargs):
                entered.set()
                release.wait(10)
                return {"phase": "completed"}

            service._package_transaction_locked = slow
            worker = threading.Thread(
                target=lambda: service.install_packages("debian13", ["hello"]))
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                runtime.events.clear()
                code, out, err = run_ctx(ctx, ["stop", "debian13"])
                self.assertEqual(code, 1)
                self.assertIn(localized("package transaction", key="stop.package_busy"), err)
                self.assertNotIn("stop", [event[0] for event in runtime.events])
            finally:
                release.set()
                worker.join(10)
                service._package_transaction_locked = original
            self.assertFalse(worker.is_alive())


    def test_desktop_exec_parser_keeps_component_arguments_and_literal_percent(self):
        from unifier.service import parse_desktop_exec
        parsed = parse_desktop_exec(
            '"/usr/bin/wps" --component=writer "100%%" %F')
        self.assertEqual(parsed["argv"],
                         ["/usr/bin/wps", "--component=writer", "100%"])
        with self.assertRaises(UnifierError):
            parse_desktop_exec('sh -c "wps %f"')
        with self.assertRaises(UnifierError):
            parse_desktop_exec('/usr/bin/app %z')

    def test_pacman_bin_directory_is_not_an_application_entry(self):
        from unifier.app_entries import package_entry_kind
        self.assertIsNone(package_entry_kind('/usr/bin/'))
        self.assertEqual(package_entry_kind('/usr/bin/example'), 'executable')

    def test_record_uuid_replacement_is_refused_before_start(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            service = ctx.service_for("debian13")
            record = service.store.load("debian13")
            record["environment_uuid"] = "00000000-0000-4000-8000-000000000001"
            service.store.save(record, None)
            runtime.events.clear()
            code, out, err = run_ctx(ctx, ["start", "debian13"])
            self.assertEqual(code, 1)
            self.assertIn("UUID", err)
            self.assertEqual(runtime.events, [])

    def test_service_stop_itself_refuses_an_active_package_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ctx, runtime = ready_context(root)
            service = ctx.service_for("debian13")
            service.start("debian13")
            runtime.events.clear()
            with service.package_operation_lock("debian13"):
                with self.assertRaisesRegex(UnifierError,
                                            "native package transaction"):
                    service.stop("debian13")
            self.assertNotIn("stop", [event[0] for event in runtime.events])


if __name__ == "__main__":
    unittest.main()
