"""Hardware report and stopped-instance device/portal bridge configuration."""

from __future__ import annotations

import os
from pathlib import Path

from unifier.camera_device import require_no_native_camera, resolve_camera, validate_saved_camera_mounts
from unifier.environment_contract import validate_env_id
from unifier.errors import UnifierError
from unifier.file_chooser import MODE_KEY, PORTAL_MODES
from unifier.hardware_report import hardware_report, registered_render_nodes
from unifier.identity import binding_for
from unifier.operation_lock import management_lock
from unifier.portal_mount import PORTAL_GUEST, resolve_portal_mount, validate_saved_portal_mounts
from unifier.render_node import (
    FULL_CID,
    STOPPED,
    RenderNodeAccessError,
    render_node_identity,
    require_no_native_drm,
    require_stopped,
    resolve_render_node,
    validate_saved_mounts,
)
from unifier.view_state import assert_no_active_views


def hardware_status(service, env_id: str, *, evidence=(),
                    resolve_node=resolve_render_node,
                    node_identity=render_node_identity) -> dict:
    """Describe registered hardware and check its binding without starting it."""
    record = service.store.load(validate_env_id(env_id))
    try:
        expected = binding_for(record)
        info = service.require_owned(record)
    except (KeyError, TypeError, UnifierError):
        return hardware_report(record, evidence=evidence)
    observed = {**expected, "container_id": info.container_id}
    observations = []
    device_errors = {}
    paths = registered_render_nodes(record["runtime"]) if expected == observed else ()
    for path in paths:
        key = "render-node", path
        try:
            node = resolve_node(path)
        except FileNotFoundError:
            device_errors[key] = "device-missing"
        except (RenderNodeAccessError, PermissionError):
            device_errors[key] = "device-unreadable"
        except (OSError, ValueError):
            device_errors[key] = "device-unobserved"
        else:
            try:
                identity = node_identity(node)
                boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            except (OSError, ValueError):
                device_errors[key] = "device-unobserved"
                continue
            observations.append({
                "kind": "render-node", "selector": path, "boot_id": boot_id,
                "device_identity": identity,
                "backend": "kernel-drm", "backend_version": os.uname().release,
            })
    return hardware_report(record, observed_binding=observed, observations=observations,
                           evidence=evidence, device_errors=device_errors)


def portal_directory(root: Path, env_id: str) -> Path:
    return root.resolve() / ".lab" / "desktop" / env_id


def create_portal_directory(root: Path, uid: int, directory: Path) -> None:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(root.resolve(), flags)
    try:
        for component in directory.relative_to(root.resolve()).parts:
            try:
                os.mkdir(component, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            metadata = os.fstat(fd)
            if metadata.st_uid != uid or metadata.st_mode & 0o022:
                raise ValueError("Portal bridge directory must be under host-owned directories")
    finally:
        os.close(fd)


def resolve_managed_portal_mount(root: Path, uid: int, record: dict):
    directory = portal_directory(root, record["id"])
    settings = record["desktop"]["portal_proxy"]
    if settings.get("directory") != str(directory) or settings.get("container") != PORTAL_GUEST:
        raise ValueError("Portal bridge path does not match the registered environment")
    return resolve_portal_mount(directory, uid)


def prepare_managed_portal_bridge(root: Path, uid: int, env_id: str, mounts) -> dict:
    validate_saved_portal_mounts(mounts)
    directory = portal_directory(root, env_id)
    create_portal_directory(root, uid, directory)
    resolve_portal_mount(directory, uid)
    return {"directory": str(directory), "container": PORTAL_GUEST, "managed_mount": True}


def _require_rootless_desktop_podman(record: dict, label: str, *, forbid_cuda: bool = False) -> None:
    runtime = record["runtime"]
    if (not record.get("desktop") or runtime.get("backend") != "podman"
            or runtime.get("rootless") is not True or (forbid_cuda and runtime.get("cuda"))):
        raise ValueError(f"{label} configuration requires a rootless Podman desktop environment")


def require_portal_bridge_environment(record: dict, info) -> None:
    _require_rootless_desktop_podman(record, "Portal bridge")
    runtime = record["runtime"]
    if (not FULL_CID.fullmatch(info.container_id) or info.running or info.pid not in (0, None)
            or info.status not in STOPPED):
        raise ValueError("Portal bridge configuration requires a stopped container with a full ID")
    if info.container_id != runtime.get("container_id"):
        raise ValueError("container identity differs from the recorded container ID")


def require_camera_environment(record: dict, info) -> None:
    _require_rootless_desktop_podman(record, "camera", forbid_cuda=True)
    runtime = record["runtime"]
    if (not FULL_CID.fullmatch(info.container_id) or info.running or info.pid not in (0, None)
            or info.status not in STOPPED or info.bind_mounts is None):
        raise ValueError("camera configuration requires a stopped container with a full ID and known mounts")
    if info.container_id != runtime.get("container_id"):
        raise ValueError("container identity differs from the recorded container ID")
    require_no_native_camera(info)


def require_render_node_environment(record: dict, info) -> None:
    _require_rootless_desktop_podman(record, "render-node")
    runtime = record["runtime"]
    require_stopped(info)
    if info.container_id != runtime.get("container_id"):
        raise ValueError("container identity differs from the recorded container ID")
    if runtime.get("devices") or runtime.get("cuda"):
        raise ValueError("container already has devices configured at creation")
    require_no_native_drm(info)


def configure_portal_bridge(service, env_id: str, mode: str | None = None) -> bool:
    """Configure the next start of an existing desktop container."""
    from unifier.on_demand import LaunchGroup

    env_id = validate_env_id(env_id)
    if mode is None:
        desktop = service.store.load(env_id).get("desktop") or {}
        return bool(desktop.get("portal_proxy"))
    if mode not in ("enable", "disable"):
        raise UnifierError(f"unknown Portal bridge mode: {mode}")
    group = LaunchGroup(service, env_id)
    with (management_lock(service.root), group.locked(),
          service.package_operation_lock(env_id, blocking=False),
          service.lifecycle_lock(env_id)):
        state = group.read()
        if state["leases"] or state["bridge"] is not None:
            raise UnifierError(f"cannot configure Portal bridge for {env_id} while it has leases or bridge state")
        assert_no_active_views(service.root, env_id)
        record = service.store.load(env_id)
        info = service.require_owned(record)
        try:
            require_portal_bridge_environment(record, info)
            desktop = record["desktop"]
            bridge = desktop.get("portal_proxy")
            if bridge and bridge.get("managed_mount") is not True:
                if mode == "disable":
                    raise ValueError("the Portal bridge was mounted at creation and cannot be removed in place")
                return True
            if mode == "enable":
                if bridge:
                    mount = resolve_managed_portal_mount(service.root, service.uid, record)
                    validate_saved_portal_mounts(info.mounts, mount.path)
                    return True
                desktop["portal_proxy"] = prepare_managed_portal_bridge(
                    service.root, service.uid, env_id, info.mounts)
            elif bridge:
                apps = [launch["id"] for launch in service.store.launches_for(env_id)
                        if launch["env"].get(MODE_KEY) in PORTAL_MODES]
                if apps:
                    raise ValueError(
                        "reset the following applications with app file-chooser APP native first: "
                        + ", ".join(apps))
                del desktop["portal_proxy"]
            else:
                return False
        except (OSError, ValueError) as exc:
            raise UnifierError(f"cannot configure Portal bridge for {env_id}: {exc}") from exc
        record["updated_at"] = service.clock()
        service.store.save(record, None)
    return mode == "enable"


def configure_render_node(service, env_id: str, path: str | None, *,
                          resolve_node=resolve_render_node,
                          node_identity=render_node_identity) -> str | None:
    """Record one optional DRM render bind for a stopped desktop environment."""
    from unifier.on_demand import LaunchGroup

    env_id = validate_env_id(env_id)
    group = LaunchGroup(service, env_id)
    with (group.locked(),
          service.package_operation_lock(env_id, blocking=False),
          service.lifecycle_lock(env_id)):
        if group.read()["leases"]:
            raise UnifierError(f"cannot configure render node for {env_id} while it has active leases")
        assert_no_active_views(service.root, env_id)
        record = service.store.load(env_id)
        runtime = record["runtime"]
        info = service.require_owned(record)
        try:
            require_render_node_environment(record, info)
            current = runtime.get("render_node")
            selection = None
            if path is not None:
                selection = node_identity(resolve_node(path))
                validate_saved_mounts(info.mounts, current if current == path else None)
            elif current is not None:
                validate_saved_mounts(info.mounts, current)
        except (OSError, ValueError) as exc:
            raise UnifierError(f"cannot configure render node for {env_id}: {exc}") from exc
        if current != path or selection != runtime.get("render_node_identity"):
            if path is None:
                runtime.pop("render_node", None)
                runtime.pop("render_node_identity", None)
            else:
                runtime["render_node"] = path
                runtime["render_node_identity"] = selection
            record["updated_at"] = service.clock()
            service.store.save(record, None)
    return path


def configure_camera(service, env_id: str, path: str | None, *,
                     camera_resolver=resolve_camera) -> str | None:
    """Select or clear one camera for all apps in a stopped desktop guest."""
    from unifier.on_demand import LaunchGroup

    env_id = validate_env_id(env_id)
    group = LaunchGroup(service, env_id)
    with (management_lock(service.root), group.locked(),
          service.package_operation_lock(env_id, blocking=False), service.lifecycle_lock(env_id)):
        state = group.read()
        if state["leases"] or state["bridge"] is not None:
            raise UnifierError(f"cannot configure camera for {env_id} while it has leases or bridge state")
        assert_no_active_views(service.root, env_id)
        record = service.store.load(env_id)
        runtime = record["runtime"]
        info = service.require_owned(record)
        current = runtime.get("camera")
        try:
            require_camera_environment(record, info)
            validate_saved_camera_mounts(info.mounts, (current or {}).get("path"))
            selection = camera_resolver(path).selection if path is not None else None
        except (OSError, ValueError) as exc:
            raise UnifierError(f"cannot configure camera for {env_id}: {exc}") from exc
        if path is None:
            if current is None:
                return None
            del runtime["camera"]
        else:
            candidate = {"path": path, "selection": selection}
            if candidate == current:
                return path
            runtime["camera"] = candidate
        record["updated_at"] = service.clock()
        service.store.save(record, None)
    return path
