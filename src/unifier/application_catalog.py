"""Application registration, execution preparation and desktop menu export."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from pathlib import Path
import pwd
import re
import sys
import uuid

from unifier import package_recovery
from unifier.app_entries import desktop_exec_argv, desktop_menu_fields, package_entry_kind
from unifier.desktop import (
    MIME_TYPE,
    add_mime_association,
    desktop_id,
    remove_mime_association,
    render_desktop_entry,
    render_mime_xml,
    validate_app_id,
)
from unifier.environment_contract import validate_env_id
from unifier.errors import UnifierError
from unifier.file_chooser import (
    MODE_KEY,
    PORTAL_MODES,
    configured_environment,
    default_portal_profile,
    launch_environment,
)
from unifier.handlers import execution_fingerprint as app_execution_fingerprint
from unifier.identity import binding_for, identity, schema_version, validate_binding
from unifier.input_method import apply_input_method, validate_input_method
from unifier.install import ROOT_ENVIRONMENT, code_root
from unifier.operation_lock import management_lock
from unifier.packages import driver_for, local_package_path, parse_package_files, validate_package_name
from unifier.runtime import ExecResult


ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


@dataclass(frozen=True)
class AppAddSpec:
    """Parameters for registering a launchable application inside an environment."""

    env_id: str
    app_id: str
    executable: str
    argv: list[str]
    workdir: str | None = None
    env_overlay: dict | None = None
    as_host_user: bool = False
    on_demand: bool = False
    exit_policy: str = "wait"
    package_origin: dict | None = None
    desktop_required: bool = True
    alias: str | None = None


@dataclass(frozen=True)
class AppExportSpec:
    """Parameters for exporting an application desktop entry or file association."""

    app_id: str
    mime_type: str = "application/x-multilinux-note"
    extension: str = "mlnote"
    menu_only: bool = False
    display_name: str | None = None
    icon: str | None = None
    wm_class: str | None = None
    desktop_alias: str | None = None
    terminal: bool = False
    extra_fields: dict | None = None


class ApplicationCatalogMixin:
    """Application registration, execution preflight and desktop export methods."""

    def _validate_app_spec(self, app_id: str, alias: str | None, env_id: str,
                           executable: str, argv: list[str], package_origin: dict | None,
                           desktop_required: bool) -> tuple[str, str | None, dict, dict, dict | None, str]:
        app_id = validate_app_id(app_id)
        if alias is not None:
            alias = validate_app_id(alias)
        if self._launch_exists(app_id):
            raise UnifierError(f"application {app_id} already exists")
        record = self.store.load(validate_env_id(env_id))
        # New application records pin the exact environment instance. A legacy
        # environment must be migrated explicitly before it can gain new apps.
        binding = binding_for(record)
        desktop = record.get("desktop")
        if package_origin and package_origin.get("target") != record["target"]:
            candidates = package_origin.get("candidates") or []
            if package_origin.get("target") is None and len(candidates) > 1:
                raise UnifierError(
                    "package format matches more than one target: " + ", ".join(candidates))
            raise UnifierError("package format does not match the application environment")
        if not desktop and desktop_required:
            raise UnifierError(
                f"environment {record['id']} has no desktop session; create it with --desktop")
        executable = self._absolute_executable(executable)
        if not argv or argv[0] != executable:
            raise UnifierError("argv must start with the executable")
        if any(not isinstance(item, str) or item == "" for item in argv):
            raise UnifierError("argv must be a non-empty list of non-empty strings")
        return app_id, alias, record, binding, desktop, executable

    def _build_app_env_and_user(self, record: dict, desktop: dict | None, executable: str,
                                env_overlay: dict | None, *, as_host_user: bool,
                                on_demand: bool, desktop_required: bool) -> tuple[dict, str | None]:
        env = dict((desktop or {}).get("env") or {})
        for key, value in (env_overlay or {}).items():
            if not ENV_KEY.fullmatch(key) or not isinstance(value, str) or value == "" or "\n" in value:
                raise UnifierError(f"invalid application environment value: {key}")
            env[key] = value
        if on_demand and desktop_required and MODE_KEY not in env:
            env.update(default_portal_profile(record, executable))
        configured_environment(record, env, on_demand=on_demand)
        user = None
        if as_host_user:
            if record["runtime"].get("user_namespace") != "keep-id":
                raise UnifierError("--as-host-user requires an environment created with --userns keep-id")
            user = f"{self.uid}:{self.gid}"
            home = f"/home/multilinux-{self.uid}"
            try:
                username = pwd.getpwuid(self.uid).pw_name
            except KeyError:
                username = f"multilinux-{self.uid}"
            env.update(HOME=home, USER=username, LOGNAME=username)
        return env, user

    def _prepare_guest_app_runtime(self, record: dict, desktop: dict | None,
                                   executable: str, user: str | None, env: dict) -> None:
        was_running = self._ensure_running(record["id"])
        try:
            if user is not None:
                # These are container directories, not the mounted session sockets.
                runtime_dir = ((desktop or {}).get("env") or {}).get(
                    "XDG_RUNTIME_DIR", f"/run/user/{self.uid}")
                directories = [env["HOME"], runtime_dir]
                if any(Path(directory).is_relative_to(item["container"])
                       for directory in directories for item in record["shared_mounts"]):
                    raise UnifierError("application home/runtime directory cannot be a shared mount")
                env["XDG_RUNTIME_DIR"] = runtime_dir
                prepared = self._exec_record(
                    self.store.load(record["id"]),
                    ["install", "-d", "-m", "700", "-o", str(self.uid), "-g", str(self.gid),
                     *directories], timeout=20, native=False)
                if prepared.returncode != 0:
                    raise UnifierError(f"cannot prepare application home/runtime: {prepared.stderr[-1500:]}")
            check = self._exec_record(self.store.load(record["id"]), ["test", "-x", executable],
                                      timeout=20, native=False)
            if check.returncode != 0:
                raise UnifierError(f"{executable} is not executable in {record['id']}")
        finally:
            if not was_running:
                with contextlib.suppress(Exception):
                    self.stop(record["id"])

    def _add_app_spec(self, spec: AppAddSpec) -> dict:
        self._validate_app_exit_policy(spec.exit_policy, spec.on_demand)
        app_id, alias, record, binding, desktop, executable = self._validate_app_spec(
            spec.app_id, spec.alias, spec.env_id, spec.executable, spec.argv,
            spec.package_origin, spec.desktop_required)
        workdir = self._shared_workdir(record, spec.workdir)
        env, user = self._build_app_env_and_user(
            record, desktop, executable, spec.env_overlay,
            as_host_user=spec.as_host_user, on_demand=spec.on_demand,
            desktop_required=spec.desktop_required)
        self._prepare_guest_app_runtime(record, desktop, executable, user, env)
        record = self.store.load(record["id"])
        launch = {
            "schema_version": 2,
            "id": app_id,
            "user_alias": alias or app_id,
            "app_instance_uuid": str(uuid.uuid4()),
            "environment_id": record["id"],
            "environment_uuid": binding["environment_uuid"],
            "generation": binding["generation"],
            "container_id": binding["container_id"],
            "environment_binding": binding,
            "executable": executable,
            "argv": list(spec.argv),
            "workdir": workdir,
            "env": env,
            "user": user,
            "on_demand": spec.on_demand,
            "package_origin": spec.package_origin,
            "mounts": list((desktop or {}).get("mounts") or []),
            "export": None,
            "created_at": self.clock(),
            "updated_at": self.clock(),
        }
        if spec.exit_policy != "wait":
            launch["exit_policy"] = spec.exit_policy
        self.store.save_launch(launch)
        return launch

    def show_app(self, app_id: str) -> dict:
        return self.store.load_launch(validate_app_id(app_id))

    def app_by_alias(self, env_id: str, alias: str) -> dict:
        """Resolve the user-facing alias inside one environment.

        New launches keep a namespaced internal id and a per-target
        ``user_alias``.  Legacy launches have no alias field, so their old id
        remains the accepted alias.  Two matches are ambiguous and refused.
        """
        env_id = validate_env_id(env_id)
        alias = validate_app_id(alias)
        matches = []
        for launch in self.store.launches_for(env_id):
            if launch.get("user_alias") == alias:
                matches.append(launch)
            elif not launch.get("user_alias") and launch.get("id") == alias:
                matches.append(launch)
        if not matches:
            raise UnifierError(f"application {alias} does not exist in {env_id}")
        if len(matches) > 1:
            raise UnifierError(
                f"application alias {alias} is ambiguous in {env_id}; "
                "remove the duplicate launch record explicitly")
        return matches[0]

    def open_app(self, app_id: str, extra: list[str] | None = None, *,
                 expected_app_instance_uuid: str | None = None,
                 expected_execution_fingerprint: str | None = None,
                 integration_uuid: str | None = None,
                 project_uuid: str | None = None) -> ExecResult:
        """Open one recorded application.

        On-demand applications take the lease in a supervised worker instead of
        this short-lived CLI process, so killing the launcher cannot lose
        automatic stop ownership; manual (non on-demand) apps stay unmanaged.
        A desktop launcher passes the journaled integration and exact app
        instance pins; the detached worker repeats the same checks itself.
        """
        launch = self.show_app(app_id)
        if integration_uuid is not None:
            self.validate_integration_launch(
                integration_uuid, app_id=app_id, project_uuid=project_uuid,
                app_instance_uuid=expected_app_instance_uuid,
                execution_fingerprint=expected_execution_fingerprint)
        if launch.get("on_demand"):
            from unifier.on_demand import supervised_open
            pins = {}
            if expected_app_instance_uuid is not None:
                pins["expected_app_instance_uuid"] = expected_app_instance_uuid
            if expected_execution_fingerprint is not None:
                pins["expected_execution_fingerprint"] = expected_execution_fingerprint
            if integration_uuid is not None:
                pins["integration_uuid"] = integration_uuid
            if project_uuid is not None:
                pins["project_uuid"] = project_uuid
            return supervised_open(self, app_id, extra or [], **pins)
        return self._open_app_unmanaged(
            app_id, extra,
            expected_app_instance_uuid=expected_app_instance_uuid,
            expected_execution_fingerprint=expected_execution_fingerprint)

    def _open_app_unmanaged(self, app_id: str, extra: list[str] | None = None, *,
                            expected_app_instance_uuid: str | None = None,
                            expected_execution_fingerprint: str | None = None) -> ExecResult:
        launch = self.show_app(app_id)
        argv = list(launch["argv"])
        for item in extra or []:
            if item == "":
                continue
            argv.append(item)
        return self.exec_app(
            app_id, argv, capture=False, timeout=None,
            expected_app_instance_uuid=expected_app_instance_uuid,
            expected_execution_fingerprint=expected_execution_fingerprint)

    def validate_app_binding(self, app_id: str) -> dict:
        """Read-only preflight used before a supervisor is spawned."""
        launch = self.show_app(app_id)
        self._require_app_execution(launch)
        self._validate_launch_binding(launch)
        return launch

    def set_app_file_chooser(self, app_id: str, mode: str) -> dict:
        with management_lock(self.root):
            launch = self.show_app(app_id)
            record = self.store.load(launch["environment_id"])
            self._validate_launch_binding(launch, record=record)
            env = dict(launch["env"])
            env[MODE_KEY] = mode
            configured_environment(record, env, on_demand=launch.get("on_demand"))
            if mode == "native":
                env.pop(MODE_KEY)
            if env != launch["env"]:
                launch["env"] = env
                self.store.save_launch(launch)
            return launch

    def set_app_input_method(self, app_id: str, mode: str) -> dict:
        with management_lock(self.root):
            launch = self.show_app(app_id)
            record = self.store.load(launch["environment_id"])
            self._validate_launch_binding(launch, record=record)
            validate_input_method(record, launch["env"], mode)
            # This preference selects a toolkit frontend on an existing X11
            # connection. It grants no new mount or D-Bus access, and does
            # not rewrite the launch environment pinned by desktop handlers.
            if mode != launch.get("input_method", "auto"):
                if mode == "auto":
                    launch.pop("input_method", None)
                else:
                    launch["input_method"] = mode
                self.store.save_launch(launch)
            return launch

    def validate_integration_launch(self, integration_uuid: str, *, app_id=None,
                                    project_uuid=None, app_instance_uuid=None,
                                    execution_fingerprint=None) -> dict:
        """Validate the journaled desktop integration that launched this argv.

        The journal's stored desktop path is authoritative for an explicitly
        installed entry; it need not live under this process's default
        HostDesktop directories.
        """
        from unifier.desktop_launch import integration_collection, validate_launcher
        from unifier.projects import ProjectRegistry

        return validate_launcher(
            integration_collection(self.root), ProjectRegistry(self.root).show, self,
            integration_uuid, project_uuid=project_uuid, app_id=app_id,
            app_instance_uuid=app_instance_uuid,
            execution_fingerprint=execution_fingerprint)

    @staticmethod
    def _validate_app_exit_policy(policy, on_demand):
        if policy not in ("wait", "stop-children"):
            raise UnifierError("unknown application exit policy")
        if policy != "wait" and not on_demand:
            raise UnifierError("stop-children exit policy requires an on-demand application")

    def _require_app_execution(self, launch: dict, *, app_instance_uuid=None,
                               execution_fingerprint=None) -> None:
        """Recheck the authorized app instance/config at a mutation boundary."""
        self._validate_app_exit_policy(launch.get("exit_policy", "wait"),
                                       launch.get("on_demand"))
        if app_instance_uuid is not None:
            actual = launch.get("app_instance_uuid")
            if not isinstance(actual, str) or actual != app_instance_uuid:
                raise UnifierError(
                    "application instance changed; re-register the handler explicitly")
        if execution_fingerprint is not None:
            actual = app_execution_fingerprint(launch)
            if not isinstance(execution_fingerprint, str) or actual != execution_fingerprint:
                raise UnifierError(
                    "application execution configuration changed; "
                    "re-register the handler explicitly")

    def _require_record_binding(self, record: dict, binding: dict) -> None:
        """Compare the persisted environment instance with an application pin."""
        validate_binding(binding)
        if record.get("id") != binding["environment_id"]:
            raise UnifierError("application binding names a different environment")
        identity(record, required=True)
        schema_version(record)
        if record.get("environment_uuid") != binding["environment_uuid"]:
            raise UnifierError(
                "application binding is stale: the environment UUID was replaced; "
                "re-register the application explicitly")
        if record.get("generation") != binding["generation"]:
            raise UnifierError(
                "application binding is stale: the environment generation changed; "
                "re-register the application explicitly")
        runtime = record.get("runtime") or {}
        if runtime.get("container_id") != binding["container_id"]:
            raise UnifierError(
                "application binding is stale: the environment container instance changed; "
                "re-register the application explicitly")

    def _validate_launch_binding(self, launch: dict, *, record: dict | None = None) -> dict:
        binding = launch.get("environment_binding")
        if binding is None:
            raise UnifierError(
                f"application {launch.get('id')} has a legacy launch record without a "
                "versioned environment binding; re-register it explicitly with app remove/add")
        validate_binding(binding)
        environment_id = launch.get("environment_id")
        if environment_id != binding["environment_id"]:
            raise UnifierError("launch record and environment binding disagree")
        for key in ("environment_uuid", "generation", "container_id"):
            if key in launch and launch[key] != binding[key]:
                raise UnifierError(
                    f"launch record {key} disagrees with its environment binding; "
                    "re-register the application explicitly")
        if record is None:
            record = self.store.load(validate_env_id(environment_id))
        self._require_record_binding(record, binding)
        self._require_host_compatibility(record)
        runtime = record["runtime"]
        info = self.runtime.inspect(runtime["container_name"])
        if info is None:
            raise UnifierError(
                f"application {launch.get('id')} is bound to a container that no longer "
                "exists; re-register the application explicitly")
        if not self._matches(info, record) or info.container_id != binding["container_id"]:
            raise UnifierError(
                "application binding is stale: the current container does not match "
                "the recorded environment instance; re-register the application explicitly")
        return binding

    def exec_app(self, app_id: str, argv: list[str], *, capture: bool = False,
                 timeout: int | None = None, workdir: str | None = None,
                 expected_app_instance_uuid: str | None = None,
                 expected_execution_fingerprint: str | None = None) -> ExecResult:
        record, launch, effective_workdir, env = self._prepare_app_execution(
            app_id, argv, workdir=workdir,
            expected_app_instance_uuid=expected_app_instance_uuid,
            expected_execution_fingerprint=expected_execution_fingerprint)
        runtime = record["runtime"]
        user_options = {"user": launch["user"]} if launch.get("user") else {}
        argv = self._launch_argv(record, launch, argv, environment=env)
        return self.runtime.exec(
            runtime["container_name"], argv, project=runtime["project"], env_id=record["id"],
            workdir=effective_workdir, env=env, capture=capture,
            timeout=timeout, **user_options)

    def start_app_execution(self, app_id, argv, *, token, workdir=None,
                            expected_app_instance_uuid=None,
                            expected_execution_fingerprint=None):
        try:
            if not callable(getattr(self.runtime, "start_application_exec", None)):
                raise UnifierError("runtime cannot supervise application descendants")
            record, launch, effective_workdir, env = self._prepare_app_execution(
                app_id, argv, workdir=workdir,
                expected_app_instance_uuid=expected_app_instance_uuid,
                expected_execution_fingerprint=expected_execution_fingerprint)
            argv = self._launch_argv(record, launch, argv, environment=env)
        except (UnifierError, OSError, ValueError) as exc:
            # This path has not submitted a guest application to the runtime.
            exc.execution_started = False
            raise
        runtime = record["runtime"]
        policy = launch.get("exit_policy", "wait")
        options = {"exit_policy": policy} if policy != "wait" else {}
        return self.runtime.start_application_exec(
            runtime["container_id"], argv, token=token, project=runtime["project"],
            env_id=record["id"], workdir=effective_workdir, env=env,
            user=launch.get("user"), interactive=False, tty=False, **options)

    def _prepare_app_execution(self, app_id, argv, *, workdir=None,
                               expected_app_instance_uuid=None,
                               expected_execution_fingerprint=None):
        if not argv or any(not isinstance(item, str) or item == "" for item in argv):
            raise UnifierError("argv must be a non-empty list of non-empty strings")
        launch = self.show_app(app_id)
        self._require_app_execution(
            launch, app_instance_uuid=expected_app_instance_uuid,
            execution_fingerprint=expected_execution_fingerprint)
        binding = self._validate_launch_binding(launch)
        record = self.store.load(launch["environment_id"])
        self._preflight_picker(record, launch)
        workdir_override = None
        if workdir is not None:
            workdir_override = self._shared_workdir(record, workdir)
        # The lifecycle lock rechecks the binding and app instance before start.
        self.start(
            record["id"], expected_binding=binding,
            expected_app={
                "app_id": app_id,
                "app_instance_uuid": expected_app_instance_uuid,
                "execution_fingerprint": expected_execution_fingerprint,
            })
        record = self.store.load(record["id"])
        self._require_record_binding(record, binding)
        runtime = record["runtime"]
        info = self._require_owned(record)
        if info.container_id != binding["container_id"] or not info.running:
            raise UnifierError(
                "application binding changed before execution; refusing to run")
        # Re-read the launch at the exec boundary so a concurrent change to
        # env/user/workdir cannot use stale authorization.
        launch = self.show_app(app_id)
        self._require_app_execution(
            launch, app_instance_uuid=expected_app_instance_uuid,
            execution_fingerprint=expected_execution_fingerprint)
        self._preflight_picker(record, launch)
        effective_workdir = workdir_override if workdir is not None else launch.get("workdir")
        bridge = (record.get("desktop") or {}).get("portal_proxy") or {}
        options = {}
        if bridge.get("managed_mount") is True and launch["env"].get(MODE_KEY) in PORTAL_MODES:
            try:
                mount = self.resolve_managed_portal_mount(record)
                self._verify_active_portal_mount(info.pid, mount)
            except (OSError, ValueError) as exc:
                raise UnifierError(f"cannot verify the active Portal bridge for {record['id']}: {exc}") from exc
            options["verified_portal_mount"] = mount.path
        env = launch_environment(record, launch, getattr(info, "mounts", ()), self.root, **options)
        apply_input_method(record, env, info.mounts, argv, mode=launch.get("input_method", "auto"))
        return record, launch, effective_workdir, env

    def _export_app_spec(self, spec: AppExportSpec) -> dict:
        if spec.menu_only:
            return self._export_menu_app(
                spec.app_id, spec.display_name, spec.icon, spec.wm_class, spec.desktop_alias,
                terminal=spec.terminal, extra_fields=spec.extra_fields)
        if not MIME_TYPE.fullmatch(spec.mime_type):
            raise UnifierError(
                "file association type must look like application/x-multilinux-note")
        launch = self.show_app(spec.app_id)
        self._validate_launch_binding(launch)
        if launch.get("export"):
            raise UnifierError(f"application {launch['id']} is already exported")
        xml = render_mime_xml(spec.mime_type, spec.extension)
        record = self.store.load(launch["environment_id"])
        project = record["runtime"]["project"]
        name = desktop_id(self.root, launch["id"])
        desktop_name = name + ".desktop"
        launcher = self._desktop_launcher(launch["id"])
        text = render_desktop_entry(
            launcher=launcher, app_id=launch["id"], environment_id=launch["environment_id"],
            project=project, mime_type=spec.mime_type, name=f"Multilinux {launch['id']}")
        desktop_path = self.host_desktop.applications / desktop_name
        mime_path = self.host_desktop.mime_packages / f"{name}.xml"
        mimeapps = self.host_desktop.mimeapps
        previous = mimeapps.read_text(encoding="utf-8") if mimeapps.is_file() else None
        desktop_path.parent.mkdir(parents=True, exist_ok=True)
        mime_path.parent.mkdir(parents=True, exist_ok=True)
        desktop_path.write_text(text, encoding="utf-8")
        mime_path.write_text(xml, encoding="utf-8")
        mimeapps.write_text(add_mime_association(previous, spec.mime_type, desktop_name), encoding="utf-8")
        try:
            self.host_desktop.refresh(self.cache_runner)
        except Exception:
            desktop_path.unlink(missing_ok=True)
            mime_path.unlink(missing_ok=True)
            if previous is None:
                mimeapps.unlink(missing_ok=True)
            else:
                mimeapps.write_text(previous, encoding="utf-8")
            raise
        launch["export"] = {
            "desktop_id": name,
            "desktop_path": str(desktop_path),
            "mime_package": str(mime_path),
            "mime_type": spec.mime_type,
            "extension": spec.extension,
            "mimeapps_existed": previous is not None,
            "mimeapps_previous": previous,
        }
        launch["updated_at"] = self.clock()
        self.store.save_launch(launch)
        return launch

    def _desktop_launcher(self, app_id):
        return ["/usr/bin/env", f"{ROOT_ENVIRONMENT}={self.root}", sys.executable,
                str(code_root() / "tools/unifier.py"), "app", "open", app_id, "--"]

    def _export_menu_app(self, app_id, display_name, icon, wm_class, desktop_alias,
                         terminal=False, extra_fields=None):
        launch = self.show_app(app_id)
        exported = launch.get("export")
        if exported:
            stale = (exported.get("mode") == "menu"
                     and not Path(exported.get("desktop_path") or "").is_file())
            if not stale:
                raise UnifierError(f"application {app_id} is already exported")
            # The recorded menu entry was removed outside Unifier; re-register it.
            launch["export"] = None
        name = validate_app_id(desktop_alias) if desktop_alias else desktop_id(self.root, app_id)
        path = self.host_desktop.applications / (name + ".desktop")
        if path.exists():
            raise UnifierError(f"refusing to replace an existing desktop entry: {path}")
        record = self.store.load(launch["environment_id"])
        text = render_desktop_entry(
            launcher=self._desktop_launcher(app_id),
            app_id=app_id, environment_id=record["id"], project=record["runtime"]["project"],
            mime_type=None, name=display_name or app_id, icon=icon, wm_class=wm_class,
            terminal=bool(terminal), extra_fields=extra_fields)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        try:
            self.host_desktop.refresh_applications(self.cache_runner)
        except Exception:
            path.unlink(missing_ok=True)
            raise
        launch["export"] = {"mode": "menu", "desktop_id": name, "desktop_path": str(path)}
        launch["updated_at"] = self.clock()
        self.store.save_launch(launch)
        return launch

    def unexport_app(self, app_id: str) -> dict:
        launch = self.show_app(app_id)
        exported = launch.get("export")
        if not exported:
            return launch
        desktop_path = Path(exported["desktop_path"])
        if exported.get("mode") == "menu":
            self._remove_our_desktop_file(desktop_path, launch)
            self.host_desktop.refresh_applications(self.cache_runner)
            launch["export"] = None
            launch["updated_at"] = self.clock()
            self.store.save_launch(launch)
            return launch
        mime_path = Path(exported["mime_package"])
        self._remove_our_desktop_file(desktop_path, launch)
        mime_path.unlink(missing_ok=True)
        mimeapps = self.host_desktop.mimeapps
        if mimeapps.is_file():
            updated = remove_mime_association(
                mimeapps.read_text(encoding="utf-8"), exported["mime_type"],
                Path(exported["desktop_path"]).name)
            if updated:
                mimeapps.write_text(updated, encoding="utf-8")
            elif not exported.get("mimeapps_existed"):
                mimeapps.unlink(missing_ok=True)
            else:
                mimeapps.write_text(updated, encoding="utf-8")
        with contextlib.suppress(UnifierError):
            self.host_desktop.refresh(self.cache_runner)
        launch["export"] = None
        launch["updated_at"] = self.clock()
        self.store.save_launch(launch)
        return launch

    def remove_app(self, app_id: str) -> None:
        if self._launch_exists(validate_app_id(app_id)):
            self.unexport_app(app_id)
        self.store.delete_launch(app_id)

    def _capture_discovery(self, env_id: str, argv: list[str], *,
                           timeout: int = 60) -> ExecResult:
        """Run one discovery query and release only a runtime started here."""
        was_running = self._ensure_running(env_id)
        try:
            return self._exec_record(
                self.store.load(env_id), argv, timeout=timeout, native=False)
        finally:
            if not was_running:
                with contextlib.suppress(Exception):
                    self.stop(env_id)

    def list_package_files(self, env_id: str, package: str) -> dict:
        """List files owned by one installed package with fixed native argv.

        No shell is involved and the package name is validated by the same
        rules as the native transaction.  This is used only to suggest
        application entries; it is not an authority to run the package.
        """
        name = validate_package_name(package)
        record = self.store.load(validate_env_id(env_id))
        argv = driver_for(record).package_files(name)
        result = self._capture_discovery(record["id"], argv)
        if result.returncode != 0:
            return {
                "package": name, "present": False, "files": [],
                "error": package_recovery.output_tail((result.stderr or result.stdout or "").strip(), 1500),
            }
        return {"package": name, "present": True,
                "files": parse_package_files(name, result.stdout or ""), "error": None}

    def local_package_name(self, env_id: str, host_file: str) -> str:
        """Read package identity with the selected guest's native reader."""
        env_id = validate_env_id(env_id)
        record = self.store.load(env_id)
        self._require_host_compatibility(record)
        local = local_package_path(record["target"], host_file)
        with self.package_operation_lock(env_id):
            was_running = self._ensure_running(env_id)
            try:
                record = self.store.load(env_id)
                incoming = self._stage_local(record, local)
                argv = driver_for(record).local_name(incoming)
                result = self._exec_record(record, argv, timeout=60, native=True)
                if result.returncode:
                    raise UnifierError(
                        "native package metadata query failed: "
                        + (result.stderr or result.stdout or "unknown error")[-1500:])
                words = result.stdout.strip().split()
                if not words:
                    raise UnifierError("native package metadata has no package name")
                return validate_package_name(words[0])
            finally:
                if not was_running:
                    self.stop(env_id, package_lock_held=True)

    def resolve_executable(self, env_id: str, executable: str) -> str:
        """Resolve an explicit guest command to an absolute path.

        A bare name is resolved by the guest shell's ``command -v``; no other
        user-controlled shell text is accepted.  The result must be absolute.
        """
        if not isinstance(executable, str) or not executable or "\x00" in executable:
            raise UnifierError("executable must be a non-empty string")
        if executable.startswith("/"):
            return self._absolute_executable(executable)
        if not re.fullmatch(r"[A-Za-z0-9._+-]+", executable):
            raise UnifierError(
                "executable must be an absolute path or a plain command name")
        record = self.store.load(validate_env_id(env_id))
        result = self._capture_discovery(
            record["id"],
            ["/bin/sh", "-c", 'command -v -- "$1"', "unifier-which", executable])
        resolved = (result.stdout or "").strip()
        if result.returncode != 0 or not resolved.startswith("/"):
            detail = (result.stderr or result.stdout or "").strip()[-1000:]
            raise UnifierError(
                f"command {executable!r} was not found in {record['id']}: {detail}")
        return resolved

    def discover_app_entries(self, env_id: str, packages: list[str]) -> list[dict]:
        """Suggest entries from installed package files and .desktop files.

        Candidates are data, never executed during discovery.  A desktop
        candidate keeps the complete literal Exec argv (minus file/URL/icon
        field codes), so two components sharing one executable (for example
        Writer and Sheets both using the same binary with different switches)
        remain distinct identities.  Unsupported shell/wrapper entries are
        omitted; the caller must then ask for an explicit --exec instead of
        receiving a wrong launch.
        """
        candidates = {}
        for package in packages:
            if not package:
                continue
            listing = self.list_package_files(env_id, package)
            for path in listing.get("files") or []:
                kind = package_entry_kind(path)
                if kind == "executable":
                    argv, source = [path], f"package-file:{package}"
                    desktop_id_value, menu = None, None
                elif kind == "desktop":
                    record = self.store.load(validate_env_id(env_id))
                    result = self._capture_discovery(record["id"], ["cat", path], timeout=30)
                    if result.returncode != 0:
                        continue
                    argv = desktop_exec_argv(result.stdout or "")
                    if not argv:
                        continue
                    if not argv[0].startswith("/"):
                        try:
                            argv[0] = self.resolve_executable(env_id, argv[0])
                        except UnifierError:
                            continue
                    source, desktop_id_value = f"desktop:{path}", Path(path).stem
                    menu = desktop_menu_fields(result.stdout or "")
                else:
                    continue
                # First occurrence wins the launch identity. A later desktop
                # file with the same argv still supplies the menu name.
                key = tuple(argv)
                current = candidates.get(key)
                if current is None:
                    candidates[key] = {
                        "argv": list(argv), "executable": argv[0], "source": source,
                        "path": path, "desktop_id": desktop_id_value,
                        "menu": menu if kind == "desktop" else None,
                    }
                elif kind == "desktop" and not current.get("menu"):
                    current["menu"] = menu
                    current["menu_desktop_id"] = desktop_id_value
        return list(candidates.values())
