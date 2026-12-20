"""Subparser definitions for the Unifier CLI grouped by domain."""

import argparse

from unifier.catalog import PREPARED
from unifier.desktop_clients import CLIENTS
from unifier.errors import UnifierError
from unifier.native_io import add_package_arguments


def _add_agent_commands(commands, handlers: dict) -> None:
    agent = commands.add_parser("agent", help="host-issued, scoped guest requests")
    agent_ops = agent.add_subparsers(dest="operation", required=True)
    serve = agent_ops.add_parser("serve", help="serve a private host-issued policy")
    serve.add_argument("--policy", required=True)
    serve_mode = serve.add_mutually_exclusive_group()
    serve_mode.add_argument("--once", action="store_true")
    serve_mode.add_argument("--recover", action="store_true",
                            help="reconcile dead requests without starting a listener")
    serve.add_argument("--max-requests", type=int)
    serve.set_defaults(func=handlers["cmd_agent_serve"])
    request = agent_ops.add_parser("request", help="request one host-authorized action")
    request.add_argument("--socket", required=True)
    request.add_argument("--action", required=True)
    request.add_argument("--token-env", default="UNIFIER_AGENT_TOKEN")
    request.add_argument("--request-uuid")
    request.add_argument("--timeout", type=float, default=60.0)
    request.set_defaults(func=handlers["cmd_agent_request"])


def _add_compat_commands(commands, handlers: dict) -> None:
    compat = commands.add_parser("compat", help="inspect the distro family whitelist and host/guest relationships")
    compat_ops = compat.add_subparsers(dest="operation", required=True)
    families = compat_ops.add_parser("list", help="show explicit distro IDs, host profiles and prepared guests")
    families.set_defaults(func=handlers["cmd_compat_list"])
    check = compat_ops.add_parser("check", help="check host/guest policy without using the runtime")
    check.add_argument("--target", required=True)
    check.add_argument("--os-release", help="simulate a release file on the current machine/libc; policy only")
    check.set_defaults(func=handlers["cmd_compat_check"])
    matrix = compat_ops.add_parser("matrix", help="show current host relationships to all prepared guests")
    matrix.add_argument("--os-release", help="simulate a release file on the current machine/libc; policy only")
    matrix.set_defaults(func=handlers["cmd_compat_matrix"])


def _add_env_setup_commands(operations, handlers: dict) -> None:
    create = operations.add_parser("create", help="create a stopped environment from the locked image")
    create.add_argument("--target", required=True, help=", ".join(PREPARED))
    create.add_argument("--id", help="defaults to the target name")
    create.add_argument("--network", choices=("none", "pasta"), default="none",
                        help="none isolates the network (Leap can use local repositories); pasta enables network repositories")
    create.add_argument("--share", action="append", default=None,
                        help="absolute host directory, mounted at the same path; repeatable")
    create.add_argument("--share-label", choices=("preserve-host", "shared-relabel"),
                        default="preserve-host",
                        help="preserve-host (default) adds no :z and never relabels the host; "
                             "shared-relabel explicitly adds :z to ordinary shares")
    create.add_argument("--desktop", action="store_true",
                        help="mount the current Wayland, X11 and audio sockets")
    create.add_argument("--userns", choices=("rootless-default", "keep-id"), default="rootless-default",
                        help="keep-id allows applications to run with the host UID/GID")
    create.add_argument('--device', action='append', default=[],
                        help='explicit /dev/dri/renderDN for headless graphics/compute; '
                             '/dev/videoN and /dev/dri/cardN require --desktop')
    create.add_argument('--cuda-device', metavar='GPU-UUID',
                        help='attach one NVIDIA GPU by full UUID for headless CUDA')
    portals = create.add_mutually_exclusive_group()
    portals.add_argument('--portals', action='store_true', default=None,
                         help='use the legacy desktop Portal mount created with the container')
    portals.add_argument('--no-portals', dest='portals', action='store_false',
                         help='skip the managed Portal bridge that desktop environments get by default')
    create.add_argument('--gpu', action='store_true', help='passthrough host /dev/dri devices for hardware graphics and video; requires --desktop')
    create.add_argument('--ipc', choices=('private', 'host'), default=None, help='IPC namespace mode; desktop defaults to host')
    create.set_defaults(func=handlers["cmd_create"])

    listing = operations.add_parser("list", help="list environments recorded by this project")
    listing.set_defaults(func=handlers["cmd_list"])

    inspect = operations.add_parser("inspect", help="show one environment record and live runtime state")
    inspect.add_argument("id")
    inspect.set_defaults(func=handlers["cmd_inspect"])

    hardware = operations.add_parser("hardware", help="describe registered hardware without starting the environment")
    hardware.add_argument("id")
    hardware.add_argument("--evidence", action="append", default=[], metavar="RECEIPT",
                          help="classify a saved JSON probe receipt against observable hardware")
    hardware.set_defaults(func=handlers["cmd_hardware"])

    export = operations.add_parser("export", help="write the inspect record to a JSON file")
    export.add_argument("id")
    export.add_argument("--output", required=True)
    export.set_defaults(func=handlers["cmd_export"])

    start = operations.add_parser("start", help="start an environment's sleeper process")
    start.add_argument("id")
    start.set_defaults(func=handlers["cmd_start"])


def configure_env_run(parser):
    parser.description = ("Execute argv inside a started environment. "
                          "Write the command after --. The process sees that environment's files, not the host root.")
    parser.epilog = "Example: unifier env run debian13 --workdir /usr -- true"
    parser.add_argument("id")
    parser.add_argument("--workdir", help="absolute path inside the environment")
    parser.add_argument("--env", action="append", default=None, metavar="KEY",
                        help="pass this host variable; repeatable")
    return parser


def _add_env_management_commands(operations, handlers: dict) -> None:
    portal_bridge = operations.add_parser(
        "portal-bridge", help="show or configure the Portal bridge for an existing desktop")
    portal_bridge.add_argument("id")
    portal_bridge.add_argument("mode", nargs="?", choices=("enable", "disable"))
    portal_bridge.set_defaults(func=handlers["cmd_portal_bridge"])

    desktop_integration = operations.add_parser(
        "desktop-integration", help="show host Portal routing and install native desktop clients")
    desktop_integration.add_argument("id")
    desktop_actions = desktop_integration.add_mutually_exclusive_group()
    desktop_actions.add_argument(
        "--install", action="append", choices=CLIENTS, metavar="CLIENT",
        help="install a guest client through its native package manager (gtk3, qt6, pipewire); repeatable")
    desktop_actions.add_argument(
        "--repair", action="store_true",
        help="check and install missing GTK 3, Qt 6 and PipeWire clients in the recorded desktop")
    desktop_actions.add_argument(
        "--xwayland", action="store_true",
        help="check owned XWayland windows for the KWin hostname lookup issue (read-only)")
    desktop_integration.set_defaults(func=handlers["cmd_desktop_integration"])

    render_node = operations.add_parser(
        "render-node", help="configure one DRM render node for the next start of a stopped desktop")
    render_node.add_argument("id")
    node_choice = render_node.add_mutually_exclusive_group(required=True)
    node_choice.add_argument("path", nargs="?", metavar="/dev/dri/renderDN")
    node_choice.add_argument("--clear", action="store_true", help="remove the render-node setting")
    render_node.set_defaults(func=handlers["cmd_render_node"])

    camera = operations.add_parser(
        "camera", help="select one V4L2 capture node for the next start of a stopped desktop")
    camera.add_argument("id")
    camera_choice = camera.add_mutually_exclusive_group(required=True)
    camera_choice.add_argument("path", nargs="?", metavar="/dev/videoN")
    camera_choice.add_argument("--clear", action="store_true", help="remove the camera setting")
    camera.set_defaults(func=handlers["cmd_camera"])

    stop = operations.add_parser("stop", help="stop an environment without deleting it")
    stop.add_argument("id")
    stop.set_defaults(func=handlers["cmd_stop"])

    remove = operations.add_parser("remove", help="delete an environment and its writable root")
    remove.add_argument("id")
    remove.add_argument("--yes", action="store_true",
                        help="required; this permanently deletes the environment")
    remove.set_defaults(func=handlers["cmd_remove"])

    plan = operations.add_parser(
        "plan",
        help="show whether a change upgrades this environment or replaces it")
    plan.add_argument("id")
    plan.add_argument("--target", help="prepared target id to compare")
    plan.add_argument("--network", choices=("none", "pasta"))
    plan.add_argument("--userns", choices=("rootless-default", "keep-id"))
    plan.add_argument("--desktop", action=argparse.BooleanOptionalAction, default=None,
                      help="compare a desktop session; --no-desktop compares a headless one")
    plan.add_argument("--share", action="append", default=None,
                      help="absolute host directory; the whole set is compared")
    plan.add_argument("--share-label", choices=("preserve-host", "shared-relabel"),
                      help="compare a share-label policy change; it requires a new environment")
    plan.add_argument("--ipc", choices=("private", "host"))
    plan.set_defaults(func=handlers["cmd_plan"])

    migrate = operations.add_parser(
        "migrate",
        help="explicitly add versioned identity to one valid legacy record (no runtime calls)")
    migrate.add_argument("id")
    migrate.set_defaults(func=handlers["cmd_env_migrate"])

    # Parsed by cmd_run before this parser runs, so `unifier env -h` can still list it.
    run = operations.add_parser("run", help="execute argv in a started environment")
    configure_env_run(run)
    run.set_defaults(func=handlers["cmd_run_help"])


def _add_env_commands(commands, handlers: dict) -> None:
    env = commands.add_parser("env", help="create, inspect and run a project-owned environment")
    operations = env.add_subparsers(dest="operation", required=True)
    _add_env_setup_commands(operations, handlers)
    _add_env_management_commands(operations, handlers)


def _add_pkg_commands(commands, handlers: dict) -> None:
    pkg = commands.add_parser("pkg", help="query, install, update and remove native packages")
    pkg_ops = pkg.add_subparsers(dest="operation", required=True)
    route = pkg_ops.add_parser('route', help='identify the target environment for a local package')
    route.add_argument('file')
    route.set_defaults(func=handlers["cmd_pkg_route"])

    query = pkg_ops.add_parser("query", help="ask the environment's package database about one name")
    query.add_argument("id")
    query.add_argument("package")
    query.set_defaults(func=handlers["cmd_pkg_query"])

    install = pkg_ops.add_parser(
        "install", help="install repository packages, or one local file with --file")
    install.add_argument("id")
    install.add_argument("packages", nargs="*", help="repository package names")
    install.add_argument("--file", help="local .deb, .rpm or Arch package to copy in and install")
    install.add_argument("--package", help="package name expected in the inventory after --file")
    install.add_argument("--use-command", action="append", default=None, metavar="ARG",
                         help="argv checked after install; it must exit 0. Repeat for each argument")
    install.set_defaults(func=handlers["cmd_pkg_install"])
    add_package_arguments(install, repair=True)

    repair = pkg_ops.add_parser(
        "repair-deps", help="repair missing library providers and the named packages' application runtime")
    repair.add_argument("id")
    repair.add_argument("packages", nargs="*", help="installed packages whose ELF files are checked")
    repair.add_argument("--library", action="append", default=[], help="exact missing SONAME from a runtime error")
    repair.add_argument("--from-log", metavar="FILE",
                        help="extract exact missing SONAMEs from a saved loader/dlopen error log")
    repair.add_argument("--diagnose-only", action="store_true",
                        help="classify --from-log locally without accessing an environment or installing packages")
    add_package_arguments(repair)
    repair.set_defaults(func=handlers["cmd_pkg_repair"])

    recover = pkg_ops.add_parser("recover", help="audit and reconcile an interrupted package transaction")
    recover.add_argument("id")
    recover.add_argument("--maintenance-receipt", metavar="PATH",
                         help="Arch operator attestations from completed native maintenance")
    recover.set_defaults(func=handlers["cmd_pkg_recover"])
    storage_recover = pkg_ops.add_parser(
        'recover-storage',
        help='release one proven orphaned inventory storage reference without starting the environment')
    storage_recover.add_argument('id')
    storage_recover.set_defaults(func=handlers["cmd_pkg_recover_storage"])

    update = pkg_ops.add_parser("update", help="upgrade packages already installed in the environment")
    update.add_argument("id")
    update.add_argument("--use-command", action="append", default=None, metavar="ARG",
                        help="argv checked after update; it must exit 0. Repeat for each argument")
    update.set_defaults(func=handlers["cmd_pkg_update"])
    add_package_arguments(update)

    remove = pkg_ops.add_parser("remove", help="remove packages from the environment")
    remove.add_argument("id")
    remove.add_argument("packages", nargs="+")
    remove.add_argument("--use-command", action="append", default=None, metavar="ARG",
                        help="argv checked after remove; it must not exit 0. Repeat for each argument")
    remove.set_defaults(func=handlers["cmd_pkg_remove"])
    add_package_arguments(remove)

    log = pkg_ops.add_parser("log", help="list package transactions for an environment")
    log.add_argument("id")
    log.set_defaults(func=handlers["cmd_pkg_log"])

    show = pkg_ops.add_parser("show", help="print one package transaction")
    show.add_argument("transaction")
    show.set_defaults(func=handlers["cmd_pkg_show"])


def _id_argument(validate):
    def parse(value):
        try:
            return validate(value)
        except UnifierError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc
    return parse


def _add_app_commands(commands, handlers: dict) -> None:
    from unifier.desktop import validate_app_id
    from unifier.environment_contract import validate_env_id
    from unifier.file_chooser import MODES
    from unifier.input_method import MODES as INPUT_METHOD_MODES

    app = commands.add_parser("app", help="record and open an application inside an environment")
    app_ops = app.add_subparsers(dest="operation", required=True)
    add = app_ops.add_parser("add", help="record an executable that stays inside its environment")
    add.add_argument("environment")
    add.add_argument("id")
    add.add_argument("--exec", required=True, dest="executable")
    add.add_argument("--workdir", help="absolute path inside a shared mount")
    add.add_argument("--as-host-user", action="store_true",
                     help="run this application with the host UID/GID; requires --userns keep-id")
    add.add_argument('--on-demand', action='store_true', help='start its environment on open and stop after the last managed application exits')
    add.add_argument('--headless', action='store_true',
                     help='register a CLI application in an environment without desktop bindings')
    add.add_argument('--exit-policy', choices=('wait', 'stop-children'), default='wait',
                     help='on-demand only: stop-children terminates owned helpers after the foreground command exits; use only when that command waits for the UI')
    add.add_argument('--package-file', help='record package format, SHA-256 and target; the installer is not needed on subsequent opens')
    add.add_argument("--set", action="append", default=None, metavar="KEY=VALUE",
                     help="extra environment value stored in the launch record; repeatable")
    add.set_defaults(func=handlers["cmd_app_add"])
    listing = app_ops.add_parser("list", help="list saved applications without contacting the runtime",
                                 description="List application registrations in the selected state root. "
                                             "Reads local records only.")
    listing.add_argument("--env", metavar="ENV", type=_id_argument(validate_env_id),
                         help="filter by registered environment ID")
    listing.add_argument("--json", action="store_true", help="emit JSON (default)")
    listing.set_defaults(func=handlers["cmd_app_list"])
    status = app_ops.add_parser("status", help="check managed application executions",
                                description="Idle means there are no managed leases for this application. "
                                            "May inspect Podman "
                                            "and read supervisor receipts inside an already running container. "
                                            "Never starts a container or releases a lease.")
    status.add_argument("id", type=_id_argument(validate_app_id), help="application ID from app list")
    status.add_argument("--json", action="store_true", help="emit JSON (default)")
    status.set_defaults(func=handlers["cmd_app_status"])
    app_show = app_ops.add_parser("show", help="print one launch record")
    app_show.add_argument("id")
    app_show.set_defaults(func=handlers["cmd_app_show"])

    chooser = app_ops.add_parser("file-chooser", help="show or select the application's file chooser mode")
    chooser.add_argument("id")
    chooser.add_argument("mode", nargs="?", choices=MODES)
    chooser.set_defaults(func=handlers["cmd_app_file_chooser"])
    input_method = app_ops.add_parser("input-method", help="show or choose the application's input method mode")
    input_method.add_argument("id")
    input_method.add_argument("mode", nargs="?", choices=INPUT_METHOD_MODES)
    input_method.set_defaults(func=handlers["cmd_app_input_method"])
    leases = app_ops.add_parser('leases', help='inspect shared application and project leases')
    leases.add_argument('environment')
    leases.set_defaults(func=handlers["cmd_app_leases"])
    recover = app_ops.add_parser('recover', help='reconcile application leases using guest execution proof')
    recover.add_argument('environment')
    recover.add_argument('--token')
    recover.set_defaults(func=handlers["cmd_app_recover"])
    cancel = app_ops.add_parser('cancel', help='cancel one identity-bound application execution')
    cancel.add_argument('environment')
    cancel.add_argument('token')
    cancel.set_defaults(func=handlers["cmd_app_cancel"])
    opened = app_ops.add_parser("open", help="run the recorded argv; extra arguments follow --")
    opened.add_argument("id")
    opened.add_argument("--project", help="require this accepted project UUID pin")
    opened.add_argument("--integration",
                        help="require this installed desktop integration journal")
    opened.add_argument("--app-instance",
                        help="require the exact exported application instance")
    opened.add_argument("--execution-fingerprint",
                        help="require the exported application execution fingerprint")
    opened.set_defaults(func=handlers["cmd_app_open"])
    execute = app_ops.add_parser("exec", help="run another argv with the application's session environment")
    execute.add_argument("id")
    execute.set_defaults(func=handlers["cmd_app_exec"])
    exported = app_ops.add_parser("export", help="add a desktop entry and a private file association")
    exported.add_argument("id")
    exported.add_argument("--mime-type", default="application/x-multilinux-note")
    exported.add_argument("--extension", default="mlnote")
    exported.add_argument('--menu-only', action='store_true', help='register an application without changing file associations')
    exported.add_argument('--name', dest='display_name')
    exported.add_argument('--icon')
    exported.add_argument('--wm-class')
    exported.add_argument('--desktop-id', dest='desktop_alias')
    exported.set_defaults(func=handlers["cmd_app_export"])
    unexport = app_ops.add_parser("unexport", help="remove the desktop entry and file association")
    unexport.add_argument("id")
    unexport.set_defaults(func=handlers["cmd_app_unexport"])
    app_remove = app_ops.add_parser("remove", help="delete a launch record and its desktop entry")
    app_remove.add_argument("id")
    app_remove.set_defaults(func=handlers["cmd_app_remove"])


def _add_root_commands(commands, handlers: dict) -> None:
    root = commands.add_parser("root", help="register independent host data roots")
    root_ops = root.add_subparsers(dest="operation", required=True)
    root_add = root_ops.add_parser("add", help="register a local host directory; never mounts it")
    root_add.add_argument("path")
    root_add.add_argument("--backend", default="local-directory")
    root_add.add_argument("--domain", dest="management_domain", default="host-project")
    root_add.add_argument("--policy", dest="access_policy",
                          choices=("read-only", "read-write"),
                          help="defaults to read-write; a --source-view root is read-only")
    root_add.add_argument(
        "--cleanup-policy", choices=("retain", "controlled"), default="retain",
        help="retain never deletes a move source; controlled enables the bounded "
             "lease-and-quarantine move only with an explicit --cleanup-source")
    root_add.add_argument(
        "--source-view", dest="source_view_uuid",
        help="register a ready read-only C view mount as a read-only source root")
    root_add.set_defaults(func=handlers["cmd_root_add"])
    root_list = root_ops.add_parser("list", help="list data-root registrations")
    root_list.set_defaults(func=handlers["cmd_root_list"])
    root_show = root_ops.add_parser("show", help="show one registration by UUID or locator")
    root_show.add_argument("identifier")
    root_show.set_defaults(func=handlers["cmd_root_show"])
    root_remove = root_ops.add_parser(
        "remove", help="remove only the registration; the directory is never deleted")
    root_remove.add_argument("identifier")
    root_remove.set_defaults(func=handlers["cmd_root_remove"])
    root_match = root_ops.add_parser(
        "match", help="select the longest registered root for an absolute path")
    root_match.add_argument("path")
    root_match.set_defaults(func=handlers["cmd_root_match"])


def _add_file_commands(commands, handlers: dict) -> None:
    from unifier.file_access_cli import add_parser as add_access_parser

    file_command = commands.add_parser(
        "file", help="resolve a read-only FileRef inside a registered data root")
    file_ops = file_command.add_subparsers(dest="operation", required=True)
    file_resolve = file_ops.add_parser(
        "resolve", help="observe one regular file; symlinks are refused")
    file_resolve.add_argument("root", nargs="?", help="root UUID")
    file_resolve.add_argument("relative", nargs="?", help="path relative to that root")
    file_resolve.add_argument("--path", dest="absolute_path",
                              help="select the longest registered root for this absolute path")
    file_resolve.add_argument("--role", default="document",
                              help="bounded file-role label; never an interpreter selector")
    file_resolve.set_defaults(func=handlers["cmd_file_resolve"])

    for name, func_key, help_text in (
            ("copy", "cmd_file_copy",
             "copy one regular file between registered roots; never overwrites"),
            ("move", "cmd_file_move",
             "copy and, only with --cleanup-source plus a controlled source root, "
             "remove the original source; otherwise retain it and exit 1")):
        operation = file_ops.add_parser(name, help=help_text)
        operation.add_argument("source_root", help="registered source root UUID")
        operation.add_argument("source_relative", help="path relative to the source root")
        operation.add_argument("target_root", help="registered read-write target root UUID")
        operation.add_argument("target_relative", help="path relative to the target root")
        if name == "move":
            operation.add_argument(
                "--cleanup-source", action="store_true",
                help="explicitly authorize removal of this source after the target "
                     "is published, revalidated and registered; requires a "
                     "read-write local source root registered --cleanup-policy controlled")
        operation.set_defaults(func=handlers[func_key])
    file_status = file_ops.add_parser(
        "status", help="show one file operation or all recorded operations")
    file_status.add_argument("operation", nargs="?")
    file_status.set_defaults(func=handlers["cmd_file_status"])
    file_recover = file_ops.add_parser(
        "recover", help="idempotently recover one operation or all pending operations")
    file_recover.add_argument("operation", nargs="?")
    file_recover.set_defaults(func=handlers["cmd_file_recover"])
    file_list = file_ops.add_parser(
        "list", help="list file operation journals and their conservative states")
    file_list.set_defaults(func=handlers["cmd_file_list"])
    add_access_parser(file_ops, handlers["cmd_file_access"])
    file_plan = file_ops.add_parser(
        "plan", help="show the accepted project/handler route for one file")
    file_plan.add_argument("--path", required=True, dest="absolute_path")
    file_plan.add_argument("--intent", choices=("edit", "view"), default="edit")
    file_plan.set_defaults(func=handlers["cmd_file_plan"])
    file_open = file_ops.add_parser(
        "open", help="revalidate and run the accepted route for one file")
    file_open.add_argument("--path", required=True, dest="absolute_path")
    file_open.add_argument("--intent", choices=("edit", "view"), default="edit")
    file_open.set_defaults(func=handlers["cmd_file_open"])


def configure_project_run(parser):
    parser.description = "Run one command in a project session. Write the command and its arguments after --."
    parser.add_argument("project")
    parser.add_argument("--cwd")
    parser.add_argument("--env", action="append", default=[], metavar="KEY")
    parser.add_argument("--tty", action="store_true", help="allocate a TTY only on an actual terminal")
    parser.add_argument("--integration", help="require this installed desktop integration journal")
    return parser


def _add_project_commands(commands, handlers: dict) -> None:
    project = commands.add_parser("project", help="register a host project and its toolchain")
    project_ops = project.add_subparsers(dest="operation", required=True)
    project_add = project_ops.add_parser("add", help="explicitly accept a root and environment")
    project_add.add_argument("--root", required=True, help="registered data root UUID")
    project_add.add_argument("--environment", required=True, help="environment id")
    project_add.add_argument("--default-save-root",
                             help="absolute directory inside the root; defaults to the root")
    project_add.add_argument("--policy", choices=("read-only", "read-write"),
                             default="read-write")
    project_add.add_argument("--alias")
    project_add.add_argument("--handler", action="append", default=[], metavar="INTENT=UUID",
                             help="bind an existing handler; repeatable")
    project_add.set_defaults(func=handlers["cmd_project_add"])
    project_list = project_ops.add_parser("list", help="list project registrations")
    project_list.set_defaults(func=handlers["cmd_project_list"])
    project_show = project_ops.add_parser("show", help="show one project")
    project_show.add_argument("identifier")
    project_show.set_defaults(func=handlers["cmd_project_show"])
    project_remove = project_ops.add_parser(
        "remove", help="remove only the project registration; data and handlers stay")
    project_remove.add_argument("identifier")
    project_remove.set_defaults(func=handlers["cmd_project_remove"])
    project_plan = project_ops.add_parser(
        "plan", help="show the accepted project session pins without starting anything")
    project_plan.add_argument("project")
    project_plan.add_argument("--cwd", help="existing absolute project directory")
    project_plan.add_argument("--env", action="append", default=[], metavar="KEY",
                              help="host variable to allowlist explicitly; repeatable")
    project_plan.add_argument("--mode", choices=("run", "shell"), default="run")
    project_plan.set_defaults(func=handlers["cmd_project_plan"])
    project_run = project_ops.add_parser(
        "run", help="run one argv array in a project session; command follows --")
    configure_project_run(project_run)
    project_run.set_defaults(func=handlers["cmd_project_run"])
    project_shell = project_ops.add_parser(
        "shell", help="enter one project shell; later commands are ordinary guest commands")
    project_shell.add_argument("project")
    project_shell.add_argument("--cwd")
    project_shell.add_argument("--env", action="append", default=[], metavar="KEY")
    project_shell.add_argument("--tty", action=argparse.BooleanOptionalAction, default=None,
                               help="request a TTY; defaults to an actual interactive terminal")
    project_shell.add_argument("--integration",
                               help="require this installed desktop integration journal")
    project_shell.set_defaults(func=handlers["cmd_project_shell"])
    project_session = project_ops.add_parser(
        "session", help="inspect, recover or retire project session records")
    session_ops = project_session.add_subparsers(dest="session_operation", required=True)
    session_list = session_ops.add_parser("list", help="list project sessions and liveness")
    session_list.set_defaults(func=handlers["cmd_project_session_list"])
    session_show = session_ops.add_parser("show", help="show one session")
    session_show.add_argument("session")
    session_show.set_defaults(func=handlers["cmd_project_session_show"])
    session_recover = session_ops.add_parser(
        "recover", help="release only dead lease records; keep live/unresolved executions")
    session_recover.add_argument("session", nargs="?")
    session_recover.set_defaults(func=handlers["cmd_project_session_recover"])
    session_cancel = session_ops.add_parser(
        "cancel", help="signal one session worker/exact guest; never the shared container")
    session_cancel.add_argument("session")
    session_cancel.add_argument("--signal", dest="cancel_signal",
                                choices=("INT", "TERM", "HUP", "KILL"), default="TERM")
    session_cancel.set_defaults(func=handlers["cmd_project_session_cancel"])
    session_retire = session_ops.add_parser(
        "retire", help="retire a dead record; never deletes the environment")
    session_retire.add_argument("session")
    session_retire.set_defaults(func=handlers["cmd_project_session_retire"])
    project_export = project_ops.add_parser(
        "export", help="journal and install a reversible project/app desktop entry")
    project_export.add_argument("project")
    project_export.add_argument("--session", dest="session_uuid")
    project_export.add_argument("--app", dest="app_id")
    project_export.add_argument("--name", dest="display_name")
    project_export.add_argument("--icon")
    project_export.add_argument("--wm-class")
    project_export.add_argument("--mime-type")
    project_export.add_argument("--extension")
    project_export.add_argument("--desktop-id", dest="desktop_alias")
    project_export.add_argument("--menu-only", action="store_true")
    project_export.add_argument("--terminal", action=argparse.BooleanOptionalAction,
                                default=False)
    project_export.set_defaults(func=handlers["cmd_project_export"])
    project_revoke = project_ops.add_parser(
        "revoke", help="restore exact prior desktop bytes when our state is unchanged")
    project_revoke.add_argument("identifier")
    project_revoke.set_defaults(func=handlers["cmd_project_revoke"])
    project_integration = project_ops.add_parser(
        "integration", help="inspect or idempotently recover desktop integration journals")
    integration_ops = project_integration.add_subparsers(
        dest="integration_operation", required=True)
    integration_list = integration_ops.add_parser("list", help="list journals")
    integration_list.set_defaults(func=handlers["cmd_project_integration_list"])
    integration_show = integration_ops.add_parser("show", help="show one journal")
    integration_show.add_argument("identifier")
    integration_show.set_defaults(func=handlers["cmd_project_integration_show"])
    integration_recover = integration_ops.add_parser(
        "recover", help="reconcile journals without overwriting external edits")
    integration_recover.set_defaults(func=handlers["cmd_project_integration_recover"])


def _add_handler_commands(commands, handlers: dict) -> None:
    handler = commands.add_parser("handler", help="bind a stable handler to an environment app")
    handler_ops = handler.add_subparsers(dest="operation", required=True)
    handler_add = handler_ops.add_parser("add", help="register one app handler explicitly")
    handler_add.add_argument("app")
    handler_add.add_argument("--intent", choices=("edit", "view"), required=True)
    handler_add.add_argument("--provider", default="environment-app")
    handler_add.add_argument("--save-capability",
                             choices=("explicit-path", "dialog-adapter", "unknown"),
                             default="unknown")
    handler_add.add_argument("--alias")
    handler_add.add_argument("--argv-template", action="append", default=None,
                             metavar="ARG",
                             help="complete argv template containing exactly one {file}; "
                                  "repeat for each argument; default appends the file path")
    handler_add.set_defaults(func=handlers["cmd_handler_add"])
    handler_list = handler_ops.add_parser("list", help="list handler registrations")
    handler_list.set_defaults(func=handlers["cmd_handler_list"])
    handler_show = handler_ops.add_parser("show", help="show one handler")
    handler_show.add_argument("identifier")
    handler_show.set_defaults(func=handlers["cmd_handler_show"])
    handler_remove = handler_ops.add_parser(
        "remove", help="remove only the handler registration; app/environment/data stay")
    handler_remove.add_argument("identifier")
    handler_remove.set_defaults(func=handlers["cmd_handler_remove"])


def _add_view_commands(commands, handlers: dict) -> None:
    view = commands.add_parser(
        "view", help="manage read-only views of stopped environments")
    view_ops = view.add_subparsers(dest="operation", required=True)
    view_open = view_ops.add_parser("open", help="mount a read-only view without starting the environment")
    view_open.add_argument("environment")
    view_open.add_argument("--mountpoint",
                           help="new host mountpoint; defaults to a private directory under .lab/state/views")
    view_open.set_defaults(func=handlers["cmd_view_open"])
    view_list = view_ops.add_parser("list", help="list view leases and their liveness")
    view_list.set_defaults(func=handlers["cmd_view_list"])
    view_status = view_ops.add_parser("status", help="show one view or all views")
    view_status.add_argument("identifier", nargs="?")
    view_status.set_defaults(func=handlers["cmd_view_status"])
    view_revoke = view_ops.add_parser(
        "revoke", help="stop the worker/broker, unmount and release the view lease")
    view_revoke.add_argument("identifier")
    view_revoke.set_defaults(func=handlers["cmd_view_revoke"])
    view_recover = view_ops.add_parser(
        "recover", help="clean stale view records without lazy unmount")
    view_recover.add_argument("identifier", nargs="?")
    view_recover.set_defaults(func=handlers["cmd_view_recover"])
    view_readlink = view_ops.add_parser(
        "readlink-raw", help="return the raw stored symlink text through the view control socket")
    view_readlink.add_argument("identifier")
    view_readlink.add_argument("path")
    view_readlink.set_defaults(func=handlers["cmd_view_readlink_raw"])


def _add_res_commands(commands, handlers: dict) -> None:
    res = commands.add_parser("res", help="sample cgroup, PSS, disk and host resources")
    res_ops = res.add_subparsers(dest="operation", required=True)
    res_sample = res_ops.add_parser("sample", help="take one read-only resource sample")
    res_sample.add_argument("id")
    res_sample.add_argument("--output", help="write JSON here instead of standard output")
    res_sample.set_defaults(func=handlers["cmd_res_sample"])
    res_series = res_ops.add_parser("series", help="take a timed series and summarize it")
    res_series.add_argument("id")
    res_series.add_argument("--samples", type=int, default=10)
    res_series.add_argument("--interval", type=float, default=1.0,
                            help="seconds between samples")
    res_series.add_argument("--settle", type=float, default=0.0,
                            help="seconds to wait before the first sample")
    res_series.add_argument("--reset-peak", action="store_true",
                            help="reset memory.peak before sampling")
    res_series.add_argument("--output", help="write JSON here instead of standard output")
    res_series.set_defaults(func=handlers["cmd_res_series"])


def register_commands(commands, handlers: dict) -> None:
    """Register all Unifier CLI subcommands on ``commands``."""
    _add_agent_commands(commands, handlers)
    _add_compat_commands(commands, handlers)
    _add_env_commands(commands, handlers)
    _add_pkg_commands(commands, handlers)
    _add_app_commands(commands, handlers)
    _add_root_commands(commands, handlers)
    _add_file_commands(commands, handlers)
    _add_project_commands(commands, handlers)
    _add_handler_commands(commands, handlers)
    _add_view_commands(commands, handlers)
    _add_res_commands(commands, handlers)
