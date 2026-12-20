"""Read-only views of registrations and supervised application executions."""

from pathlib import Path

from unifier import install
from unifier.application_leases import observe_lease
from unifier.desktop import validate_app_id
from unifier.environment_contract import validate_env_id
from unifier.errors import ERR_BINDING_MISMATCH, ERR_RECOVERY_REQUIRED, UnifierError
from unifier.on_demand import LaunchGroup
from unifier.process_identity import process_stamp
from unifier.schema import require_dict


def application_root() -> Path:
    """New queries must not silently choose between two existing catalogs."""
    explicit = install.environment_root()
    if explicit is not None:
        return explicit
    user, checkout = install.installation_root(), install.code_root()
    roots = [root for root in dict.fromkeys((user, checkout))
             if any((root / ".lab/state/launches").glob("*.json"))]
    if len(roots) > 1:
        raise UnifierError(
            f"both {user} and {checkout} contain application records; specify --state-root PATH")
    return roots[0] if roots else user


def _summary(launch):
    app_id = validate_app_id(launch.get("id"))
    return {
        "id": app_id,
        "user_alias": launch.get("user_alias") or app_id,
        "environment_id": validate_env_id(launch.get("environment_id")),
        "app_instance_uuid": launch.get("app_instance_uuid"),
        "environment_binding": launch.get("environment_binding"),
        "executable": launch.get("executable"),
        "on_demand": launch.get("on_demand", False),
        "exported": bool(launch.get("export")),
    }


def list_apps(service, env_id=None):
    if env_id is not None:
        validate_env_id(env_id)
    rows = [_summary(launch) for launch in service.store.all_launches(strict=True)
            if env_id is None or launch.get("environment_id") == env_id]
    return {"schema_version": 1, "state_root": str(service.root), "environment_id": env_id,
            "state": "ok", "reason_code": None, "applications": rows}


def _app_leases(group, app_id):
    return {token: entry for token, entry in group.read()["leases"].items()
            if entry.get("kind") != "project-session" and entry.get("app_id") == app_id}


def _execution(group, launch, token, entry):
    row = {"token": token, "state": "unknown", "exit_code": None, "reason_code": None}
    if not entry.get("app_instance_uuid") or not entry.get("environment_binding"):
        return {**row, "reason_code": "UNPINNED_LEASE"}
    if entry["app_instance_uuid"] != launch["app_instance_uuid"]:
        return {**row, "reason_code": "APP_INSTANCE_MISMATCH"}
    if entry["environment_binding"] != launch["environment_binding"]:
        return {**row, "reason_code": ERR_BINDING_MISMATCH}

    pid, stamp = entry.get("pid"), entry.get("stamp")
    worker_live = type(pid) is int and pid > 0 and type(stamp) is int and process_stamp(pid) == stamp
    execution = require_dict(entry.get("execution", {}), "invalid application execution record")
    if worker_live and execution.get("state") == "not-started":
        return {**row, "state": "starting"}

    # Use the same CID and supervisor evidence as recovery, without releasing
    # the lease. An old worker PID or a recorded 'running' flag is insufficient.
    observed = observe_lease(group, token, entry)
    state = observed.get("state")
    if state not in ("running", "exited"):
        return {**row, "reason_code": "EXECUTION_UNVERIFIED", "reason": observed.get("reason")}
    if state == "exited":
        row["exit_code"] = observed.get("exit_code")
        if not worker_live:
            row["reason_code"] = ERR_RECOVERY_REQUIRED
    row["state"] = state
    return row


def _overall(rows):
    if not rows:
        return "idle", "NO_MANAGED_LEASES"
    if any(item["state"] == "running" for item in rows):
        return "running", None
    for item in rows:
        if item["state"] == "unknown":
            return "unknown", item["reason_code"]
    if any(item["reason_code"] == ERR_RECOVERY_REQUIRED for item in rows):
        return "needs-recovery", ERR_RECOVERY_REQUIRED
    if any(item["state"] == "starting" for item in rows):
        return "starting", None
    return "exited", None


def app_status(service, app_id):
    launch = require_dict(service.show_app(app_id), "invalid application record")
    if launch.get("id") != app_id:
        raise UnifierError(f"application record {app_id} has a mismatched id")
    app = _summary(launch)
    report = {"schema_version": 1, "state_root": str(service.root), "application": app,
              "state": "unknown", "leases": None}
    if not app["environment_binding"] or not app["app_instance_uuid"]:
        return {**report, "reason_code": "UNPINNED_APPLICATION"}
    if not app["on_demand"]:
        return {**report, "reason_code": "UNMANAGED_APPLICATION"}

    env_id = app["environment_id"]
    group = LaunchGroup(service, env_id, create=False)
    record = require_dict(service.store.load(env_id), "invalid environment record")
    try:
        service.recorded_launch_binding(launch, record)
    except UnifierError as exc:
        return {**report, "reason_code": ERR_BINDING_MISMATCH, "reason": str(exc)}
    entries = _app_leases(group, app_id)
    rows = [_execution(group, launch, token, entry) for token, entry in entries.items()]
    # Atomic record replacements can race the guest probe. Discard observations
    # if they no longer refer to this registration and set of executions.
    if (service.show_app(app_id) != launch or service.store.load(env_id) != record
            or _app_leases(group, app_id) != entries):
        return {**report, "reason_code": "STATE_CHANGED"}
    state, reason = _overall(rows)
    return {**report, "state": state, "reason_code": reason, "leases": rows}
