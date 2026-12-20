"""Command line for environment lifecycle and native package transactions."""

import argparse
import json
import os
import stat
import sys

from unifier import __version__, cli_parsers
from unifier.desktop_clients import desktop_provisioning_failure, desktop_repair_command
from unifier.errors import UnifierError
from unifier.native_io import package_options
from unifier.packages import transaction_verdict


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="unifier",
        description="Lifecycle, package, desktop and resource commands for "
                    "Debian, Fedora, Arch and openSUSE Leap environments.",
    )
    parser.add_argument("--version", action="version", version=f"Unifier {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    handlers = {name: obj for name, obj in globals().items() if name.startswith("cmd_") and callable(obj)}
    cli_parsers.register_commands(commands, handlers)
    return parser


def run_parser() -> argparse.ArgumentParser:
    return cli_parsers.configure_env_run(argparse.ArgumentParser(prog="unifier env run"))


def file_worker_parser() -> argparse.ArgumentParser:
    """Internal detached file supervisor; never listed by `file -h`."""
    parser = argparse.ArgumentParser(prog="unifier file _worker")
    parser.add_argument("--path", required=True, dest="absolute_path")
    parser.add_argument("--intent", choices=("edit", "view"), default="edit")
    return parser


def _parse_command_argv(parser, argv: list[str], label: str):
    options, command = _split_double_dash(argv)
    if not argv or "-h" in options or "--help" in options:
        parser.print_help()
        return None
    if "--" not in argv:
        raise UnifierError(f"{label} requires -- before the command argv")
    if not command:
        raise UnifierError(f"{label} requires the command argv after --")
    args = parser.parse_args(options)
    args.argv = command
    return args


def parse_run_args(argv: list[str]):
    return _parse_command_argv(run_parser(), argv, "run")


def project_run_parser() -> argparse.ArgumentParser:
    return cli_parsers.configure_project_run(argparse.ArgumentParser(prog="unifier project run"))


def parse_project_run_args(argv: list[str]):
    return _parse_command_argv(project_run_parser(), argv, "project run")


def project_worker_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="unifier project _worker")
    parser.add_argument("--session", required=True)
    return parser


def shortcut_context_factory(**kwargs):
    from unifier import shortcuts
    return shortcuts.build_context(**kwargs)


def default_service():
    from unifier.bootstrap import service_for_root

    return service_for_root()


def service_factory():
    return default_service()


def _state_root():
    from unifier.install import state_root
    return state_root()


def control_factory():
    from unifier.control import Control

    return Control(_state_root())


def routing_factory():
    from unifier.file_routes import FileRoutes

    return FileRoutes(_state_root(), service_factory())


def session_factory():
    from unifier.project_sessions import ProjectSessions

    return ProjectSessions(_state_root(), service_factory())


def integration_factory():
    from unifier.desktop_integrations import DesktopIntegrationManager

    return DesktopIntegrationManager(_state_root(), service_factory())


def view_factory():
    from unifier.views import ViewManager

    return ViewManager(_state_root(), service_factory())


def cmd_agent_serve(args) -> int:
    from unifier.agent_bridge import main as bridge_main

    argv = ["--policy", args.policy, "--root", str(_state_root())]
    if args.recover:
        if args.max_requests is not None:
            raise UnifierError("agent serve --recover does not accept --max-requests")
        argv.append("--recover")
    elif args.once:
        argv.append("--once")
    if args.max_requests is not None:
        argv.extend(["--max-requests", str(args.max_requests)])
    return bridge_main(argv)


def cmd_agent_request(args) -> int:
    from unifier.bridge_client import main as client_main

    argv = ["--socket", args.socket, "--action", args.action,
            "--token-env", args.token_env, "--timeout", str(args.timeout)]
    if args.request_uuid is not None:
        argv.extend(["--request-uuid", args.request_uuid])
    return client_main(argv)


def cmd_compat_list(args) -> int:
    from unifier.compatibility import family_catalog
    print(json.dumps(family_catalog(), ensure_ascii=False, indent=2))
    return 0


def _compat_plans(args) -> list[dict]:
    from pathlib import Path
    from unifier.compatibility import observe_host, relationship_plan
    from unifier.install import load_target_config

    config = load_target_config()
    facts = observe_host(Path(args.os_release) if args.os_release else None)
    targets = [args.target] if hasattr(args, "target") else list(config["targets"])
    return [relationship_plan(facts, name, config["targets"].get(name)) for name in targets]


def cmd_compat_check(args) -> int:
    plan = _compat_plans(args)[0]
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    return 0 if plan["allowed"] else 1


def cmd_compat_matrix(args) -> int:
    plans = _compat_plans(args)
    print(json.dumps(plans, ensure_ascii=False, indent=2))
    return 0 if any(plan["allowed"] for plan in plans) else 1


def cmd_create(args) -> int:
    options = {"user_namespace": args.userns} if args.userns != "rootless-default" else {}
    if args.device:
        options['devices'] = args.device
    if getattr(args, 'cuda_device', None) is not None:
        options['cuda_device'] = args.cuda_device
    if args.desktop or args.portals:
        options['portals'] = args.portals
    if args.desktop and args.portals is None and args.network == "pasta":
        options["provision_desktop_clients"] = True
    if args.gpu:
        options['gpu'] = True
    if args.ipc:
        options['ipc'] = args.ipc
    # The service default is already preserve-host. Only pass the keyword for
    # an explicit relabel request, keeping old callers/test doubles compatible.
    if args.share_label != "preserve-host":
        options = {**options, "share_label_policy": args.share_label}
    record = service_factory().create(
        args.target, args.id, args.share or [], args.network, desktop=args.desktop, **options)
    if failure := desktop_provisioning_failure(record):
        env_id = record["id"]
        detail = failure.get("detail") or failure["phase"]
        print(f"Environment {env_id} was created and retained. Desktop client "
              f"provisioning is incomplete ({detail}).", file=sys.stderr)
        if failure.get("recovery_required"):
            print(f"Run unifier pkg recover {env_id} first.", file=sys.stderr)
        print(f"Resume with {desktop_repair_command(env_id)}.", file=sys.stderr)
        return int(failure.get("exit_code") or 1)
    print(f"created {record['id']} ({record['target']}) {record['runtime_state']}")
    return 0


def cmd_list(args) -> int:
    print(json.dumps(service_factory().list_summaries(), ensure_ascii=False, indent=2))
    return 0


def cmd_inspect(args) -> int:
    print(json.dumps(service_factory().inspect(args.id), ensure_ascii=False, indent=2))
    return 0


def cmd_hardware(args) -> int:
    from unifier.hardware_report import read_receipt

    evidence = [read_receipt(path) for path in args.evidence]
    print(json.dumps(service_factory().hardware(args.id, evidence=evidence), ensure_ascii=False, indent=2))
    return 0


def cmd_export(args) -> int:
    service_factory().export(args.id, args.output)
    print(f"exported {args.id} {args.output}")
    return 0


def cmd_plan(args) -> int:
    desired = {}
    if args.target:
        desired["target"] = args.target
    if args.network:
        desired["network"] = args.network
    if args.userns:
        desired["user_namespace"] = args.userns
    if args.desktop is not None:
        desired["desktop"] = args.desktop
    if args.share is not None:
        desired["shares"] = list(args.share)
    if args.ipc:
        desired["ipc"] = args.ipc
    if args.share_label:
        desired["share_label_policy"] = args.share_label
    print(json.dumps(service_factory().change_plan(args.id, desired or None),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_env_migrate(args) -> int:
    print(json.dumps(service_factory().migrate_environment(args.id),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_start(args) -> int:
    view = service_factory().start(args.id)
    print(f"started {args.id} ({view['runtime_state']})")
    return 0


def cmd_render_node(args) -> int:
    node = service_factory().configure_render_node(args.id, args.path)
    if node is None:
        print(f"cleared render-node setting for {args.id}")
    else:
        print(f"configured {node} for the next start of {args.id}")
    return 0


def cmd_camera(args) -> int:
    path = service_factory().configure_camera(args.id, args.path)
    if path is None:
        print(f"cleared camera setting for {args.id}")
    else:
        print(f"configured {path} for apps in {args.id} on its next start")
    return 0


def cmd_portal_bridge(args) -> int:
    enabled = service_factory().configure_portal_bridge(args.id, args.mode)
    print("enabled" if enabled else "disabled")
    return 0


def cmd_desktop_integration(args) -> int:
    service = service_factory()
    if args.repair:
        txn = service.repair_desktop_clients(args.id)
        return _print_transaction(txn, root=getattr(service, "root", None))
    if args.install:
        txn = service.install_desktop_clients(args.id, args.install)
        return _print_transaction(txn, root=getattr(service, "root", None))
    report = (service.desktop_xwayland(args.id) if args.xwayland
              else service.desktop_integration(args.id))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def cmd_stop(args) -> int:
    view = service_factory().stop(args.id)
    print(f"stopped {args.id} ({view['runtime_state']})")
    return 0


def cmd_remove(args) -> int:
    if not args.yes:
        raise UnifierError("remove deletes the environment's writable root; pass --yes")
    service_factory().remove(args.id)
    print(f"removed {args.id}")
    return 0


def cmd_run_help(args) -> int:
    run_parser().print_help()
    return 0


def _print_transaction(txn: dict, *, root=None) -> int:
    print(json.dumps(txn, ensure_ascii=False, indent=2))
    from unifier.package_observation import warning
    if message := warning(txn):
        print(message, file=sys.stderr)
    if sys.stderr.isatty() and (guidance := txn.get("dependency_guidance")):
        from unifier import i18n
        from unifier.package_install_diagnostics import guidance_messages
        root = root or _state_root()
        language = i18n.resolve(root)["language"]
        for message in guidance_messages(
                lambda key, **values: i18n.translate(language, key, **values), guidance, root):
            print(message, file=sys.stderr)
    if (txn.get('dependency_repair') or {}).get('status') == 'bundled-candidates-unverified':
        print('unifier: bundled library candidates found; runtime loading and application '
              'workflow remain unverified.', file=sys.stderr)
    verdict = transaction_verdict(txn.get("phase"), txn.get("maintenance"))
    if verdict == "verified-with-warnings":
        items = (txn.get("maintenance") or {}).get("items") or []
        reasons = ", ".join(dict.fromkeys(
            str(item.get("reason")) for item in items if item.get("reason")))
        detail = f" ({reasons})" if reasons else ""
        failures = sum(int(item.get("count") or 1) for item in items)
        print(
            f"unifier: warning: {txn.get('id')}: the package changes are applied "
            f"(exit code 0), but {failures} maintenance hook failure(s){detail} "
            "were reported; system integration is unverified and may need a "
            "host step. "
            f"See 'unifier pkg show {txn.get('id')}' for the saved output.",
            file=sys.stderr)
        return 0
    return 0 if txn.get("phase") == "completed" else int(txn.get("exit_code") or 1)


def cmd_pkg_query(args) -> int:
    print(json.dumps(service_factory().query_package(args.id, args.package),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_pkg_install(args) -> int:
    service = service_factory()
    use = args.use_command or []
    options = package_options(args, repair=True)
    if args.file:
        if args.packages:
            raise UnifierError("pass either package names or --file")
        txn = service.install_local(args.id, args.file, package_name=args.package, use_argv=use, **options)
    else:
        if not args.packages:
            raise UnifierError("install requires package names or --file")
        txn = service.install_packages(args.id, args.packages, use_argv=use, **options)
    return _print_transaction(txn, root=getattr(service, "root", None))


def cmd_pkg_repair(args) -> int:
    diagnostic_path = getattr(args, "from_log", None)
    if getattr(args, "diagnose_only", False):
        if not diagnostic_path or args.packages or args.library:
            raise UnifierError("--diagnose-only requires --from-log without packages or --library")
        from unifier.dependency_diagnostics import read_diagnostics
        report = read_diagnostics(diagnostic_path)
        candidate = bool(report["libraries"]) and all(
            issue["kind"] == "missing-library" for issue in report["issues"])
        print(json.dumps({"mode": "diagnostic-only", "library_repair_candidate": candidate,
                          "provider_resolution": "not-run",
                          "runtime_loading": "unverified", "workflow": "unverified",
                          **report}, ensure_ascii=False, indent=2))
        return 0
    options = package_options(args)
    if diagnostic_path:
        options["diagnostics_path"] = diagnostic_path
    service = service_factory()
    txn = service.repair_dependencies(args.id, args.packages, libraries=args.library, **options)
    return _print_transaction(txn, root=getattr(service, "root", None))


def cmd_pkg_recover_storage(args) -> int:
    result = service_factory().recover_inventory_storage(args.id)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get('status') == 'unresolved' else 0


def _read_package_maintenance_receipt(path: str) -> dict:
    limit = 64 * 1024

    def unique_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON object key")
        return obj

    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise UnifierError("package maintenance receipt must be a regular file up to 64 KiB")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                data = stream.read(limit + 1)
        finally:
            os.close(descriptor)
        if len(data) > limit:
            raise UnifierError("package maintenance receipt exceeds 64 KiB")
        receipt = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object)
    except (OSError, ValueError, RecursionError) as exc:
        raise UnifierError("cannot read package maintenance receipt as UTF-8 JSON") from exc
    if not isinstance(receipt, dict):
        raise UnifierError("package maintenance receipt must be a JSON object")
    return receipt


def cmd_pkg_recover(args) -> int:
    path = getattr(args, "maintenance_receipt", None)
    options = ({"maintenance_receipt": _read_package_maintenance_receipt(path)}
               if path is not None else {})
    result = service_factory().recover_packages(args.id, **options)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_pkg_update(args) -> int:
    txn = service_factory().update_packages(args.id, use_argv=args.use_command or [],
                                           **package_options(args))
    return _print_transaction(txn)


def cmd_pkg_remove(args) -> int:
    txn = service_factory().remove_packages(args.id, args.packages, use_argv=args.use_command or [],
                                           **package_options(args))
    return _print_transaction(txn)


def cmd_pkg_log(args) -> int:
    rows = []
    for txn in service_factory().transactions_for(args.id):
        maintenance = txn.get("maintenance") or {}
        rows.append({
            "id": txn["id"],
            "operation": txn["operation"],
            "packages": txn.get("packages") or [],
            "phase": txn["phase"],
            "verdict": transaction_verdict(txn.get("phase"), txn.get("maintenance")),
            "maintenance": maintenance.get("status"),
            "failure_phase": txn.get("failure_phase"),
            "started_at": txn.get("started_at"),
            "finished_at": txn.get("finished_at"),
        })
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return 0


def _split_double_dash(argv: list[str]) -> tuple[list[str], list[str]]:
    if "--" not in argv:
        return argv, []
    split = argv.index("--")
    return argv[:split], argv[split + 1:]


def _set_overlay(items) -> dict[str, str]:
    overlay = {}
    for item in items or []:
        if "=" not in item:
            raise UnifierError("--set must look like KEY=VALUE")
        key, value = item.split("=", 1)
        overlay[key] = value
    return overlay


def cmd_app_add(args) -> int:
    from unifier.file_chooser import MODE_KEY

    argv = [args.executable, *list(getattr(args, "argv", None) or [])]
    options = {"as_host_user": True} if args.as_host_user else {}
    overlay = _set_overlay(args.set)
    if args.on_demand:
        options['on_demand'] = True
    if getattr(args, "headless", False):
        if overlay.get(MODE_KEY, "headless") != "headless":
            raise UnifierError("--headless conflicts with a graphical file chooser mode")
        overlay[MODE_KEY] = "headless"
        options["desktop_required"] = False
    if getattr(args, 'exit_policy', 'wait') != 'wait':
        options['exit_policy'] = args.exit_policy
    if args.package_file:
        options["package_origin"] = _route_package(args.package_file, env_id=args.environment)
    launch = service_factory().add_app(
        args.environment, args.id, args.executable, argv,
        workdir=args.workdir, env_overlay=overlay, **options)
    print(f"added {launch['id']} in {launch['environment_id']}")
    return 0


def cmd_app_list(args) -> int:
    from unifier.application_status import list_apps

    print(json.dumps(list_apps(service_factory(), args.env), ensure_ascii=False, indent=2))
    return 0


def cmd_app_status(args) -> int:
    from unifier.application_status import app_status

    print(json.dumps(app_status(service_factory(), args.id), ensure_ascii=False, indent=2))
    return 0


def cmd_app_show(args) -> int:
    print(json.dumps(service_factory().show_app(args.id), ensure_ascii=False, indent=2))
    return 0


def cmd_app_file_chooser(args) -> int:
    from unifier.file_chooser import MODE_KEY

    service = service_factory()
    if args.mode is not None:
        launch = service.set_app_file_chooser(args.id, args.mode)
    else:
        launch = service.show_app(args.id)
    print(launch["env"].get(MODE_KEY, "native"))
    return 0


def cmd_app_input_method(args) -> int:
    service = service_factory()
    if args.mode is None:
        launch = service.show_app(args.id)
    else:
        launch = service.set_app_input_method(args.id, args.mode)
    print(launch.get("input_method", "auto"))
    return 0


def _app_group(args, *, create=True):
    from unifier.on_demand import LaunchGroup
    from unifier.environment_contract import validate_env_id
    service = service_factory()
    env_id = validate_env_id(args.environment)
    service.store.load(env_id)
    return LaunchGroup(service, env_id, create=create)


def cmd_app_leases(args):
    state = _app_group(args, create=False).read()
    for lease in state['leases'].values():
        lease.setdefault('worker_version', None)
    bridge = state.get('bridge')
    delivery = bridge.get('file_delivery') if isinstance(bridge, dict) else None
    if isinstance(delivery, dict):
        delivery.setdefault('worker_version', None)
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return 0


def cmd_app_recover(args):
    result = _app_group(args).recover_applications(getattr(args, 'token', None))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if any(item['action'] in {'kept-unknown', 'recovery-required'} for item in result) else 0


def cmd_app_cancel(args):
    from unifier.application_leases import cancel_application
    print(json.dumps(cancel_application(_app_group(args), args.token), ensure_ascii=False, indent=2))
    return 0


def cmd_app_open(args) -> int:
    project = getattr(args, "project", None)
    integration = getattr(args, "integration", None)
    app_instance = getattr(args, "app_instance", None)
    fingerprint = getattr(args, "execution_fingerprint", None)
    if (app_instance is not None or fingerprint is not None) and integration is None:
        raise UnifierError(
            "application instance/fingerprint pins require a desktop integration")
    project_uuid = None
    if project:
        project_uuid = session_factory().projects.show(project)["project_uuid"]
    if integration:
        integration_factory().validate_launcher(
            integration, project_uuid=project_uuid, app_id=args.id,
            app_instance_uuid=app_instance,
            execution_fingerprint=fingerprint)
    if project:
        session_factory().validate_app_project(project, args.id)
    pins = {}
    if app_instance is not None:
        pins["expected_app_instance_uuid"] = app_instance
    if fingerprint is not None:
        pins["expected_execution_fingerprint"] = fingerprint
    if integration is not None:
        pins["integration_uuid"] = integration
    if project_uuid is not None:
        pins["project_uuid"] = project_uuid
    result = service_factory().open_app(
        args.id, list(getattr(args, "extra", None) or []), **pins)
    return result.returncode


def worker_parser() -> argparse.ArgumentParser:
    """Internal supervisor entry point; never listed by `unifier app -h`."""
    parser = argparse.ArgumentParser(prog="unifier app _worker")
    parser.add_argument("id")
    parser.add_argument("--integration")
    parser.add_argument("--app-instance", dest="app_instance")
    parser.add_argument("--execution-fingerprint", dest="execution_fingerprint")
    parser.add_argument("--project")
    return parser


def cmd_app_worker(args) -> int:
    from unifier.on_demand import managed_open
    pins = {}
    if getattr(args, 'integration', None) is not None:
        pins['integration_uuid'] = args.integration
    if getattr(args, 'app_instance', None) is not None:
        pins['expected_app_instance_uuid'] = args.app_instance
    if getattr(args, 'execution_fingerprint', None) is not None:
        pins['expected_execution_fingerprint'] = args.execution_fingerprint
    if getattr(args, 'project', None) is not None:
        pins['project_uuid'] = args.project
    result = managed_open(
        service_factory(), args.id, list(getattr(args, 'extra', None) or []), **pins)
    return result.returncode


def cmd_app_exec(args) -> int:
    argv = list(getattr(args, "argv", None) or [])
    if not argv:
        raise UnifierError("app exec requires argv after --")
    result = service_factory().exec_app(args.id, argv, capture=False, timeout=None)
    return result.returncode


def cmd_app_export(args) -> int:
    options = {}
    if args.menu_only:
        options = {key: getattr(args, key) for key in ('menu_only', 'display_name', 'icon', 'wm_class', 'desktop_alias')}
    launch = service_factory().export_app(
        args.id, mime_type=args.mime_type, extension=args.extension, **options)
    print(launch["export"]["desktop_path"])
    return 0


def _route_package(path: str, *, env_id: str | None = None) -> dict:
    from unifier.routing import route_package
    service = service_factory()
    route = route_package(path, service.config.get("targets"))
    if env_id and route["target"] is None:
        target = service.store.load(env_id)["target"]
        if target in route["candidates"]:
            route["target"] = target
    return route


def cmd_pkg_route(args):
    print(json.dumps(_route_package(args.file), ensure_ascii=False, indent=2))
    return 0


def cmd_app_unexport(args) -> int:
    service_factory().unexport_app(args.id)
    print(f"unexported {args.id}")
    return 0


def cmd_app_remove(args) -> int:
    service_factory().remove_app(args.id)
    print(f"removed {args.id}")
    return 0


def _emit_json(data: dict, output: str | None) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if output:
        from pathlib import Path
        target = Path(output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload, encoding="utf-8")
    else:
        print(payload, end="")


def _intent_handlers(items) -> dict:
    handlers = {}
    for item in items or []:
        if not isinstance(item, str) or "=" not in item:
            raise UnifierError("--handler must look like INTENT=UUID")
        intent, identifier = item.split("=", 1)
        if not intent or not identifier:
            raise UnifierError("--handler must look like INTENT=UUID")
        handlers[intent] = identifier
    return handlers


def cmd_project_add(args) -> int:
    record = routing_factory().add_project(
        args.root, args.environment, alias=args.alias,
        default_save_root=args.default_save_root, access_policy=args.policy,
        intent_handlers=_intent_handlers(args.handler))
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0


def cmd_project_list(args) -> int:
    print(json.dumps(routing_factory().list_projects(), ensure_ascii=False, indent=2))
    return 0


def cmd_project_show(args) -> int:
    print(json.dumps(routing_factory().show_project(args.identifier),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_project_remove(args) -> int:
    print(json.dumps(routing_factory().remove_project(args.identifier),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_project_plan(args) -> int:
    prepared = session_factory().prepare(
        args.project, cwd=args.cwd, argv=[], env_keys=args.env, mode=args.mode)
    print(json.dumps(prepared, ensure_ascii=False, indent=2))
    return 0


def _project_integration_pin(project_identifier: str, integration_uuid):
    if integration_uuid is None:
        return None
    sessions = session_factory()
    project = sessions.projects.show(project_identifier)
    integration_factory().validate_launcher(
        integration_uuid, project_uuid=project["project_uuid"], app_id=None)
    return integration_uuid


def cmd_project_run(args) -> int:
    integration = _project_integration_pin(
        args.project, getattr(args, "integration", None))
    result = session_factory().run(
        args.project, list(args.argv), cwd=args.cwd, env_keys=args.env,
        tty=bool(args.tty), integration_uuid=integration)
    return result["returncode"]


def cmd_project_shell(args) -> int:
    integration = _project_integration_pin(
        args.project, getattr(args, "integration", None))
    result = session_factory().shell(
        args.project, cwd=args.cwd, env_keys=args.env, tty=args.tty,
        integration_uuid=integration)
    return result["returncode"]


def cmd_project_session_list(args) -> int:
    print(json.dumps(session_factory().list(), ensure_ascii=False, indent=2))
    return 0


def cmd_project_session_show(args) -> int:
    print(json.dumps(session_factory().show(args.session),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_project_session_recover(args) -> int:
    print(json.dumps(session_factory().recover(args.session),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_project_session_cancel(args) -> int:
    import signal
    signum = getattr(signal, "SIG" + args.cancel_signal)
    print(json.dumps(session_factory().cancel(args.session, signum),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_project_session_retire(args) -> int:
    print(json.dumps(session_factory().retire(args.session),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_project_export(args) -> int:
    record = integration_factory().install(
        args.project, session_uuid=args.session_uuid, app_id=args.app_id,
        name=args.display_name, icon=args.icon, wm_class=args.wm_class,
        mime_type=args.mime_type, extension=args.extension,
        desktop_alias=args.desktop_alias, menu_only=args.menu_only,
        terminal=args.terminal)
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0


def cmd_project_revoke(args) -> int:
    result = integration_factory().revoke(args.identifier)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_project_integration_list(args) -> int:
    print(json.dumps(integration_factory().list(), ensure_ascii=False, indent=2))
    return 0


def cmd_project_integration_show(args) -> int:
    print(json.dumps(integration_factory().show(args.identifier),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_project_integration_recover(args) -> int:
    print(json.dumps(integration_factory().recover(), ensure_ascii=False, indent=2))
    return 0



def cmd_handler_add(args) -> int:
    record = routing_factory().add_handler(
        args.app, intent=args.intent, provider=args.provider,
        save_capability=args.save_capability, alias=args.alias,
        argv_template=args.argv_template)
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0


def cmd_handler_list(args) -> int:
    print(json.dumps(routing_factory().list_handlers(), ensure_ascii=False, indent=2))
    return 0


def cmd_handler_show(args) -> int:
    print(json.dumps(routing_factory().show_handler(args.identifier),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_handler_remove(args) -> int:
    print(json.dumps(routing_factory().remove_handler(args.identifier),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_file_plan(args) -> int:
    print(json.dumps(routing_factory().plan(args.absolute_path, args.intent),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_file_open(args) -> int:
    result = routing_factory().open(args.absolute_path, args.intent)
    return result.returncode


def cmd_file_worker(args) -> int:
    result = routing_factory().worker_open(args.absolute_path, args.intent)
    return result.returncode


def cmd_view_open(args) -> int:
    record = view_factory().open(args.environment, mountpoint=args.mountpoint)
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0


def cmd_view_list(args) -> int:
    print(json.dumps(view_factory().list(), ensure_ascii=False, indent=2))
    return 0


def cmd_view_status(args) -> int:
    print(json.dumps(view_factory().status(args.identifier),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_view_revoke(args) -> int:
    print(json.dumps(view_factory().revoke(args.identifier),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_view_recover(args) -> int:
    print(json.dumps(view_factory().recover(args.identifier),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_view_readlink_raw(args) -> int:
    print(json.dumps(view_factory().readlink_raw(args.identifier, args.path),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_root_add(args) -> int:
    options = {
        "backend": args.backend,
        "management_domain": args.management_domain,
        "cleanup_policy": args.cleanup_policy,
        "source_view_uuid": args.source_view_uuid,
    }
    if args.access_policy is not None:
        options["access_policy"] = args.access_policy
    record = control_factory().add_root(args.path, **options)
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0


def cmd_root_list(args) -> int:
    print(json.dumps(control_factory().list_roots(), ensure_ascii=False, indent=2))
    return 0


def cmd_root_show(args) -> int:
    print(json.dumps(control_factory().show_root(args.identifier),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_root_remove(args) -> int:
    print(json.dumps(control_factory().remove_root(args.identifier),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_root_match(args) -> int:
    record, relative = control_factory().match_root(args.path)
    print(json.dumps({"root": record, "relative_path": relative},
                     ensure_ascii=False, indent=2))
    return 0


def cmd_file_access(args) -> int:
    from unifier.file_access_cli import run
    return run(args, _state_root())


def cmd_file_resolve(args) -> int:
    control = control_factory()
    if args.absolute_path:
        if args.root or args.relative:
            raise UnifierError("pass either ROOT RELATIVE or --path, not both")
        reference = control.resolve_path(args.absolute_path, args.role)
    else:
        if not args.root or not args.relative:
            raise UnifierError("file resolve requires ROOT RELATIVE or --path")
        reference = control.resolve_file(args.root, args.relative, args.role)
    print(json.dumps(reference, ensure_ascii=False, indent=2))
    return 0


def cmd_file_copy(args) -> int:
    operation = control_factory().copy_file(
        args.source_root, args.source_relative,
        args.target_root, args.target_relative)
    print(json.dumps(operation, ensure_ascii=False, indent=2))
    return 0 if operation.get("complete") is True else 1


def cmd_file_move(args) -> int:
    operation = control_factory().move_file(
        args.source_root, args.source_relative,
        args.target_root, args.target_relative,
        cleanup_source=args.cleanup_source)
    print(json.dumps(operation, ensure_ascii=False, indent=2))
    return 0 if operation.get("complete") is True else 1


def cmd_file_status(args) -> int:
    control = control_factory()
    if args.operation:
        data = control.file_operation(args.operation)
    else:
        data = control.list_file_operations()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_file_recover(args) -> int:
    results = control_factory().recover_file_operations(args.operation)
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if all(item.get("complete") is True for item in results) else 1


def cmd_file_list(args) -> int:
    print(json.dumps(
        control_factory().list_file_operations(), ensure_ascii=False, indent=2))
    return 0


def cmd_res_sample(args) -> int:
    from unifier.resources import ResourceProbe
    data = ResourceProbe(service_factory()).sample(args.id)
    _emit_json(data, args.output)
    return 0


def cmd_res_series(args) -> int:
    from unifier.resources import ResourceProbe
    if args.samples > 1:
        print(f"sampling {args.id}: {args.samples} samples every {args.interval}s",
              file=sys.stderr, flush=True)
    data = ResourceProbe(service_factory()).series(
        args.id, samples=args.samples, interval=args.interval,
        settle=args.settle, reset_peak=args.reset_peak)
    _emit_json(data, args.output)
    return 0


def cmd_pkg_show(args) -> int:
    print(json.dumps(service_factory().show_transaction(args.transaction),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_run(argv: list[str]) -> int:
    args = parse_run_args(argv)
    if args is None:
        return 0
    return service_factory().run(args.id, args.argv, workdir=args.workdir,
                                 env_keys=args.env or [])


def _parse_root_option(argv):
    """Only the prefix is global. Guest argv and worker protocols remain opaque."""
    from unifier.install import parse_state_root

    if not argv or argv[0].partition("=")[0] != "--state-root":
        return None, argv
    _, equals, value = argv[0].partition("=")
    if equals:
        rest = argv[1:]
    else:
        if len(argv) < 2:
            raise UnifierError("--state-root requires an absolute path")
        value, rest = argv[1], argv[2:]
    if rest and rest[0].partition("=")[0] == "--state-root":
        raise UnifierError("specify --state-root only once")
    return parse_state_root(value), rest


def main(argv: list[str] | None = None, *, installed: bool = False) -> int:
    from unifier.install import command_root, installation_root

    try:
        root, argv = _parse_root_option(list(sys.argv[1:] if argv is None else argv))
    except (UnifierError, OSError, ValueError) as exc:
        print(f"unifier: {exc}", file=sys.stderr)
        return 2
    try:
        if (root is None and argv[:2] in (["app", "list"], ["app", "status"])
                and not {"--help", "-h"}.intersection(argv)):
            from unifier.application_status import application_root
            root = application_root()
        elif installed and root is None:
            root = installation_root()
        with command_root(root):
            return _dispatch(argv)
    except (UnifierError, OSError, ValueError) as exc:
        print(f"unifier: {exc}", file=sys.stderr)
        return 1


def _dispatch(argv: list[str]) -> int:
    from unifier import shortcuts

    if not argv or argv[0] in {"-h", "--help"}:
        return shortcuts.help_command([])
    if argv[0] == "help":
        return shortcuts.help_command(argv[1:], parser_factory=build_parser)
    if argv[0] in shortcuts.SHORTCUTS:
        return shortcuts.main(
            argv, context_factory=shortcut_context_factory)
    if argv[:2] == ["view", "_broker"]:
        from unifier.view_broker import main as broker_main
        return broker_main(argv[2:])
    if argv[:2] == ["view", "_fuse"]:
        from unifier.fuse_view import run_fuse
        return run_fuse(argv[2:])
    if argv[:2] == ["file", "_worker"]:
        args = file_worker_parser().parse_args(argv[2:])
        return cmd_file_worker(args)
    if argv[:2] == ["env", "run"]:
        return cmd_run(argv[2:])
    if argv[:2] == ["project", "_worker"]:
        args = project_worker_parser().parse_args(argv[2:])
        return session_factory().execute(args.session)
    if argv[:2] == ["project", "run"]:
        args = parse_project_run_args(argv[2:])
        if args is None:
            return 0
        return cmd_project_run(args)
    if argv[:2] == ["app", "_worker"]:
        # The supervised worker is an internal entry point. Parsing it here
        # keeps it out of `unifier app -h` while still accepting program argv.
        head, command = _split_double_dash(argv[2:])
        args = worker_parser().parse_args(head)
        args.extra = command
        return cmd_app_worker(args)
    if len(argv) >= 2 and argv[0] == "app" and argv[1] in {"add", "open", "exec"}:
        head, command = _split_double_dash(argv[2:])
        args = build_parser().parse_args([argv[0], argv[1], *head])
        if argv[1] == "open":
            args.extra = command
        else:
            args.argv = command
        return args.func(args)
    args = build_parser().parse_args(argv)
    return args.func(args)
