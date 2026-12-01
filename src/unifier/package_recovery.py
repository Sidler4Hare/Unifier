"""Reconcile interrupted package writes against their pinned native database."""

import hashlib
import json
import re

from unifier import package_journal, schema
from unifier.errors import UnifierError
from unifier.identity import binding_for, validate_binding
from unifier.package_context import PackageHost
from unifier.packages import driver_for
from unifier.runtime import PodmanRuntime
from unifier.view_state import assert_no_active_views


def output_tail(text: str, limit: int = 4000) -> str:
    if len(text) <= limit:
        return text
    return text[-limit:]


def arch_transaction_marker(stdout: str, stderr: str) -> bool:
    return any(marker in output.lower() for output in (stdout, stderr)
               for marker in ("running post-transaction hooks", "transaction completed"))


def arch_post_transaction_recovery(txn: dict) -> dict | None:
    for index, step in enumerate(txn.get("native", [])):
        if (step.get("argv") or [])[:2] not in (
                ["pacman", "-Syu"], ["pacman", "-U"], ["pacman", "-R"]):
            continue
        code = step.get("exit_code")
        state = step.get("state")
        if state == "finished" and code == 0:
            continue
        marker = step.get("transaction_marker") or arch_transaction_marker(
            step.get("stdout_tail") or "", step.get("stderr_tail") or "")
        if (marker or state in {"starting", "running", "interrupted"}
                or isinstance(code, int) and (code < 0 or 129 <= code <= 192)):
            return {"reason": "post-transaction-unverified", "native_step": index,
                    "commit_evidence": "marker-observed" if marker else "indeterminate"}
    return None


def _canonical_json_sha256(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


def _validate_maintenance_hook(hook, txn_id: str, names: set[str]) -> None:
    if not isinstance(hook, dict) or set(hook) != {"name", "status", "detail"}:
        raise UnifierError(f"invalid package maintenance receipt hook for {txn_id}")
    name, status, detail = hook["name"], hook["status"], hook["detail"]
    bad_msg = f"invalid or duplicate package maintenance receipt hook for {txn_id}"
    if (not isinstance(name, str) or len(name) > 255
            or not re.fullmatch(r"[^/\\\x00-\x1f\x7f]+\.hook", name)
            or name in names or status not in ("applied", "verified", "not-applicable")
            or not isinstance(detail, str) or not 1 <= len(detail) <= 2048
            or not detail.strip() or "\x00" in detail):
        raise UnifierError(bad_msg)
    names.add(name)


def _validate_maintenance_entry(entry, expected: dict, covered: dict) -> None:
    if (not isinstance(entry, dict) or set(entry) != {"id", "native_sha256", "hooks"}
            or not isinstance(entry["id"], str) or entry["id"] not in expected
            or entry["id"] in covered):
        raise UnifierError("invalid or duplicate package maintenance receipt transaction")
    txn_id = entry["id"]
    if entry["native_sha256"] != _canonical_json_sha256(expected[txn_id]["native"]):
        raise UnifierError(f"package maintenance receipt native SHA-256 does not match {txn_id}")
    hooks = entry["hooks"]
    if not isinstance(hooks, list) or not 1 <= len(hooks) <= 256:
        raise UnifierError(f"package maintenance receipt needs hook attestations for {txn_id}")
    names: set[str] = set()
    for hook in hooks:
        _validate_maintenance_hook(hook, txn_id, names)
    covered[txn_id] = entry


def _validate_arch_maintenance_receipt(receipt, binding: dict,
                                      blockers: list[dict]) -> tuple[dict, str]:
    schema.require_dict(receipt, "invalid package maintenance receipt schema")
    if set(receipt) != {"schema_version", "environment_binding", "inventory_sha256", "transactions"}:
        raise UnifierError("invalid package maintenance receipt schema")
    schema.check_schema_version(
        receipt["schema_version"], max_version=1, exact=True,
        type_message="invalid package maintenance receipt schema",
        range_message="invalid package maintenance receipt schema")
    if validate_binding(receipt["environment_binding"]) != binding:
        raise UnifierError("package maintenance receipt environment binding does not match")
    schema.require_sha256(
        receipt["inventory_sha256"],
        "invalid package maintenance receipt inventory SHA-256")
    expected = {txn["id"]: txn for txn in blockers}
    entries = receipt["transactions"]
    if not expected or not isinstance(entries, list) or len(entries) != len(expected):
        raise UnifierError("package maintenance receipt must cover every post-transaction blocker")
    covered = {}
    for entry in entries:
        _validate_maintenance_entry(entry, expected, covered)
    try:
        return covered, _canonical_json_sha256(receipt)
    except UnicodeEncodeError as exc:
        raise UnifierError("package maintenance receipt contains invalid Unicode") from exc


def maintenance_reconciled(record: dict, txn: dict) -> bool:
    evidence = txn.get("maintenance_reconciliation")
    return (record["target"] == "arch" and isinstance(evidence, dict)
            and evidence.get("receipt_sha256") in record.get("package_maintenance_receipts", [])
            and txn.get("environment_binding") == binding_for(record)
            and evidence.get("native_sha256") == _canonical_json_sha256(txn.get("native")))


def audit_package_database(host: PackageHost, record: dict, txn: dict) -> None:
    if record["target"] == "arch":
        # pacman -Dk checks DB consistency but succeeds with a stale db.lck.
        # Never erase that lock or clear recovery while it still exists.
        lock_argv = ["sh", "-c", "test ! -e /var/lib/pacman/db.lck && "
                     "test ! -L /var/lib/pacman/db.lck"]
        lock = host.exec_record(record, lock_argv, timeout=15, native=True,
                                pin_package=True)
        txn["database_lock"] = {"argv": lock_argv, "exit_code": lock.returncode}
        if lock.returncode:
            raise UnifierError("pacman database lock db.lck is present or cannot be "
                               "checked; explicit native recovery is required")
    argv = driver_for(record).database_audit()
    result = host.exec_record(record, argv, timeout=60, native=True, pin_package=True)
    txn["database_audit"] = {"argv": argv, "exit_code": result.returncode,
                             "stdout_tail": output_tail(result.stdout or ""),
                             "stderr_tail": output_tail(result.stderr or "")}
    if result.returncode or (record["target"] == "debian13" and result.stdout.strip()):
        raise UnifierError("native package database needs repair; inspect pkg show and "
                           "repair it inside this environment before pkg recover")


def native_package_journal(host: PackageHost, record, action, audit):
    runtime = record["runtime"]
    container = host.package_container_ref(record)
    info = host.require_owned(record)
    from unifier.inventory_backends import backend_for
    _, paths, _ = backend_for(record)
    for _, destination, _, _ in info.mounts:
        destination = destination.rstrip("/") or "/"
        if any(destination == "/" or destination == path
               or path.startswith(destination + "/") or destination.startswith(path + "/")
               for path in paths):
            raise UnifierError("mounted package database is unsupported")
    argv = ["sh", "-c", package_journal.SCRIPT, "unifier-package-journal",
            record["target"], action]
    options = {"project": runtime["project"], "env_id": record["id"],
               "env": driver_for(record).native_env(), "timeout": 30}
    if isinstance(host.runtime, PodmanRuntime) and action == "checkpoint":
        result = host.runtime.package_exec(container, argv, interactive=False,
                                           stream=False, **options)
    else:
        if isinstance(host.runtime, PodmanRuntime):
            options["user"] = "0"
        result = host.runtime.exec(container, argv, workdir=None, capture=True, **options)
    status = result.stdout.strip()
    audit.setdefault("database_journal", []).append({
        "action": action, "status": status, "exit_code": result.returncode,
        "stderr_tail": output_tail(result.stderr),
    })
    if result.returncode or status not in {"clean", "pending"}:
        raise UnifierError("could not reconcile the native package database journal")
    return status


def _probe_clean_stopped_inventory(host: PackageHost, record: dict, binding: dict) -> dict | None:
    observed, error = host.probe_inventory(record)
    if observed == record["package_inventory_sha256"] and error is None:
        return {"environment_id": record["id"], "status": "no-recovery-needed"}
    if error and not error.startswith(("dpkg database has pending updates",
                                        "RPM database has pending WAL/journal")):
        host.save_package_recovery_state(binding, status="unknown", required=True)
        raise UnifierError(f"stopped package inventory cannot be verified: {error}")
    return None


def _validate_pending_transactions(host: PackageHost, record: dict, info, pending: list[dict]) -> None:
    for txn in pending:
        host.require_record_binding(record, txn["environment_binding"])
        if info.container_id != txn["environment_binding"]["container_id"]:
            raise UnifierError("package recovery container identity changed")
        if info.running:
            for step in txn.get("native", []):
                if (step.get("state") not in {"starting", "running", "interrupted"}
                        or step.get("cleanup") in {"gone", "container-stopped"}):
                    continue
                raise UnifierError("package execution cleanup is unverified; explicitly stop "
                                   "this environment before package recovery")


def _collect_arch_post_transaction_blockers(host: PackageHost, record: dict, binding: dict,
                                            pending: list[dict]) -> tuple[list[dict], list[dict]]:
    post_transaction: list[dict] = []
    legacy_post_transaction: list[dict] = []
    if record["target"] != "arch":
        return post_transaction, legacy_post_transaction
    for txn in pending:
        evidence = arch_post_transaction_recovery(txn)
        if evidence:
            txn["post_transaction_recovery"] = evidence
            post_transaction.append(txn)
    pending_ids = {txn["id"] for txn in pending}
    for txn in host.store.transactions_for(record["id"]):
        if (txn["id"] in pending_ids or txn.get("environment_binding") != binding
                or not txn.get("recovered_at")
                or txn.get("inventory_status") != "verified"
                or maintenance_reconciled(record, txn)):
            continue
        evidence = arch_post_transaction_recovery(txn)
        if evidence:
            txn["post_transaction_recovery"] = evidence
            legacy_post_transaction.append(txn)
    return post_transaction, legacy_post_transaction


def _reconcile_journal_backend(host: PackageHost, record: dict, binding: dict, audit: dict,
                               *, started: bool, clean_record: bool, running: bool) -> dict | None:
    journal = host.native_package_journal(record, "probe", audit)
    if journal == "pending":
        if not started:
            raise UnifierError("stop the environment before recovering its native package database journal")
        host.save_package_recovery_state(binding, status="unknown", required=True)
        host.audit_package_database(record, audit)
        host.native_package_journal(record, "checkpoint", audit)
        if host.native_package_journal(record, "probe", audit) != "clean":
            raise UnifierError("native package database journal remains pending after recovery")
    elif clean_record and running:
        return {"environment_id": record["id"], "status": "no-recovery-needed"}
    return None


def _persist_recovery_failure(host: PackageHost, binding: dict, pending: list[dict],
                              legacy_post_transaction: list[dict], audit: dict) -> None:
    host.save_package_recovery_state(binding, status="unknown", required=True)
    for txn in pending:
        txn.update(phase="needs-recovery", recovery_required=True,
                   inventory_status="unknown", recovery_audit=audit)
        host.store.save_transaction(txn)
    for txn in legacy_post_transaction:
        # Preserve the legacy outcome and attach current evidence separately.
        txn["post_transaction_recovery"]["audit"] = audit
        host.store.save_transaction(txn)


def _ndb_running_or_damaged(host, record, binding, *, running, clean_record):
    if running:
        if clean_record:
            try:
                host.audit_package_database(record, {})
                inventory = host.read_inventory_record(record)
            except UnifierError:
                host.save_package_recovery_state(binding, status="unknown", required=True)
                raise
            if hashlib.sha256(inventory.encode()).hexdigest() == record["package_inventory_sha256"]:
                return {"environment_id": record["id"], "status": "no-recovery-needed"}
            host.save_package_recovery_state(binding, status="unknown", required=True)
        raise UnifierError("stop the Leap environment before verifying RPM NDB recovery")
    if not clean_record:
        _, error = host.probe_inventory(record)
        if error:
            host.save_package_recovery_state(binding, status="unknown", required=True)
            raise UnifierError(f"stopped RPM NDB cannot be verified before recovery: {error}")
    return None


def _recovery_preflight(host, record, binding, info, pending, *, journal_backend, ndb, clean_record):
    if ndb:
        early = _ndb_running_or_damaged(host, record, binding, running=info.running, clean_record=clean_record)
        if early:
            return early
    if clean_record and (ndb or journal_backend) and not info.running:
        early = _probe_clean_stopped_inventory(host, record, binding)
        if early:
            return early
    _validate_pending_transactions(host, record, info, pending)
    return None


def _verify_stopped_recovery(host, record, inventory, audit):
    observed, error = host.probe_inventory(record)
    native_hash = hashlib.sha256(inventory.encode()).hexdigest()
    if record["target"] == "opensuse-leap161":
        audit["stopped_ndb"] = {"native_sha256": native_hash, "stopped_sha256": observed, "error": error}
    if error or observed != native_hash:
        raise UnifierError("stopped package inventory does not match the native inventory"
                           + (f": {error}" if error else ""))


def recover_locked(host: PackageHost, env_id: str, maintenance_receipt=None) -> dict:
    with host.package_operation_lock(env_id, blocking=False):
        record = host.store.load(env_id)
        host.require_host_compatibility(record)
        if maintenance_receipt is not None and record["target"] != "arch":
            raise UnifierError("package maintenance receipts require an Arch environment")
        pending = host.pending_package_transactions(env_id)
        journal_backend = record["target"] in package_journal.TARGETS
        ndb = record["target"] == "opensuse-leap161"
        clean_record = not pending and not record.get("package_recovery_required")
        info = host.require_owned(record)
        binding = binding_for(record)
        early = _recovery_preflight(host, record, binding, info, pending, journal_backend=journal_backend,
                                    ndb=ndb, clean_record=clean_record)
        if early:
            return early
        post_transaction, legacy_post_transaction = _collect_arch_post_transaction_blockers(
            host, record, binding, pending)
        if maintenance_receipt is not None:
            return _reconcile_arch_maintenance(
                host, record, pending, post_transaction + legacy_post_transaction, maintenance_receipt)
        # Recheck Arch even without a pending journal: older recovery could
        # report success after -Dk while leaving the native lock behind.
        started = False
        audit = {}
        try:
            if not info.running:
                host.start(env_id, expected_binding=binding)
                started = True
            try:
                if journal_backend:
                    early = _reconcile_journal_backend(
                        host, record, binding, audit,
                        started=started, clean_record=clean_record, running=info.running)
                    if early is not None:
                        return early
                host.audit_package_database(record, audit)
                if post_transaction or legacy_post_transaction:
                    raise UnifierError("pacman post-transaction completion is unverified; "
                                       "explicit native recovery is required")
                inventory = host.read_inventory_record(record)
                if (journal_backend or ndb) and started:
                    host.stop(env_id, package_lock_held=True)
                    started = False
                    _verify_stopped_recovery(host, record, inventory, audit)
                record = host.commit_inventory(record, inventory, {"native": []})
                _save_recovered_transactions(host, pending, record, audit)
                host.save_package_recovery_state(binding, status="verified", required=False)
            except Exception:
                _persist_recovery_failure(host, binding, pending, legacy_post_transaction, audit)
                raise
            return {"environment_id": env_id, "status": "recovered",
                    "transactions": [txn["id"] for txn in pending],
                    **audit,
                    "package_inventory_sha256": record["package_inventory_sha256"]}
        finally:
            if started:
                host.stop(env_id, package_lock_held=True)


def _save_recovered_transactions(host: PackageHost, pending: list[dict], record: dict,
                                 audit: dict) -> None:
    for txn in pending:
        txn.update(phase="failed", failure_phase=txn.get("failure_phase") or "interrupted",
                   recovery_required=False, inventory_status="verified",
                   recovered_at=host.clock(), database_audit=audit["database_audit"],
                   revision_after={key: record[key] for key in (
                       "writable_revision", "content_revision", "package_inventory_sha256")})
        if "database_journal" in audit or "stopped_ndb" in audit:
            txn["recovery_audit"] = audit
        txn["finished_at"] = txn.get("finished_at") or host.clock()
        txn["verdict"] = "failed"
        host.store.save_transaction(txn)


def _reconcile_arch_maintenance(host: PackageHost, record: dict, pending: list[dict],
                              blockers: list[dict], receipt: dict) -> dict:
    env_id = record["id"]
    binding = binding_for(record)
    covered, receipt_hash = _validate_arch_maintenance_receipt(receipt, binding, blockers)
    inventory_hash = receipt["inventory_sha256"]
    audit = {}
    with host.lifecycle_lock(env_id):
        assert_no_active_views(host.root, env_id)
        record = host.store.load(env_id)
        host.require_record_binding(record, binding)
        container = host.package_container_ref(record)
        _require_stopped_maintenance_instance(host, record)
        record.update(package_inventory_status="unknown", package_recovery_required=True)
        host.store.save(record, None)
        project = record["runtime"]["project"]
        # Audit the pinned container under the lifecycle lock, leaving
        # the interrupted native journal untouched by ordinary stop.
        try:
            host.runtime.start(container, project=project, env_id=env_id)
            host.audit_package_database(record, audit)
            inventory = host.read_inventory_record(record)
            if hashlib.sha256(inventory.encode("utf-8")).hexdigest() != inventory_hash:
                raise UnifierError("package maintenance receipt inventory SHA-256 does not "
                                   "match the current native inventory")
        finally:
            info = host.runtime.inspect(container)
            if info is not None and info.container_id == binding["container_id"] and info.running:
                host.runtime.stop(container, project=project, env_id=env_id)
        _require_stopped_maintenance_instance(host, record)
        record = host.commit_inventory(record, inventory, {"native": []})
        stamp = host.clock()
        for txn_id, entry in covered.items():
            txn = host.store.load_transaction(txn_id)
            txn["maintenance_reconciliation"] = {
                "schema_version": 1, "accepted_at": stamp,
                "receipt_sha256": receipt_hash, "inventory_sha256": inventory_hash,
                "native_sha256": entry["native_sha256"], "hooks": entry["hooks"],
                "audit": audit,
            }
            host.store.save_transaction(txn)
        _save_recovered_transactions(
            host, [txn for txn in pending if txn["id"] not in covered], record, audit)
        # A partially saved batch cannot clear any blockers. Activate its
        # evidence in the same atomic record write as the screen clearance.
        record["package_maintenance_receipts"] = [
            *record.get("package_maintenance_receipts", []), receipt_hash]
        record.update(package_inventory_status="verified", package_recovery_required=False)
        host.store.save(record, None)
    return {"environment_id": env_id, "status": "recovered",
            "transactions": sorted(set(covered) | {txn["id"] for txn in pending}),
            "database_audit": audit["database_audit"],
            "package_inventory_sha256": inventory_hash,
            "maintenance_receipt_sha256": receipt_hash}


def _require_stopped_maintenance_instance(host: PackageHost, record: dict) -> None:
    info = host.require_owned(record)
    if (info.container_id != record["runtime"]["container_id"] or info.running
            or info.pid not in (0, None)
            or info.status not in {"configured", "created", "exited", "stopped"}):
        raise UnifierError("package maintenance receipts require the exact stopped Arch instance")
