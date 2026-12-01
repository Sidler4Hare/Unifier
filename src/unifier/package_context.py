"""Explicit collaborator interface between EnvironmentService and package workflows."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class PackageRequest:
    """Normalized inputs for one package transaction or repair run."""

    env_id: str
    operation: str
    packages: tuple[str, ...] = ()
    use_argv: list[str] | None = None
    local_file: str | None = None
    interactive: bool = False
    stream: bool = False
    repair_dependencies: bool = False
    libraries: tuple[str, ...] = ()
    dependency_input: dict | None = None
    application_runtime: bool = False
    desktop_clients: tuple[str, ...] = ()


@dataclass(frozen=True)
class PackageHost:
    """Explicit domain hooks required by package transaction and recovery flows."""

    root: Path
    store: Any
    runtime: Any
    clock: Callable[[], str]
    log: Callable[[str], None]
    host_observer: Any
    start: Callable[..., Any]
    stop: Callable[..., Any]
    package_operation_lock: Callable[..., Any]
    lifecycle_lock: Callable[[str], Any]
    require_host_compatibility: Callable[[dict], Any]
    package_container_ref: Callable[[dict], str]
    require_owned: Callable[[dict], Any]
    require_record_binding: Callable[[dict, dict], Any]
    ensure_running: Callable[[str], bool]
    exec_record: Callable[..., Any]
    run_native: Callable[[dict, dict, list], None]
    read_inventory_record: Callable[[dict], str]
    probe_inventory: Callable[..., tuple[str | None, str | None]]
    commit_inventory: Callable[[dict, str | None, dict], dict]
    verify: Callable[..., dict]
    finalize_package_transaction: Callable[..., None]
    finish_isolation: Callable[..., None]
    audit_package_database: Callable[[dict, dict], None]
    native_package_journal: Callable[[dict, str, dict], str]
    pending_package_transactions: Callable[[str], list[dict]]
    save_package_recovery_state: Callable[..., None]
    other_fingerprints: Callable[[str], dict]
    application_python_ready: Callable[[dict], bool]
    desktop_fonts_ready: Callable[[dict], bool]
    stage_local: Callable[[dict, Path], str]
    mark_keyring: Callable[[str], None]
