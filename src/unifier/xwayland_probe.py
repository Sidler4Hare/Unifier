"""Best-effort XWayland client-machine evidence from a bounded X11 worker."""

import ctypes as C
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys

from .process_identity import process_stamp
from .resources import read_cgroup_path


_DISPLAY = re.compile(r"(?:unix(?:/)?)?:[0-9]{1,5}(?:\.[0-9]{1,3})?", re.ASCII)
_CID = re.compile(r"[0-9a-f]{64}", re.ASCII)
_HOSTNAME = re.compile(rb"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.?", re.ASCII)
_MAX_WINDOWS = 128
_MAX_MACHINE_BYTES = 255
_TIMEOUT = 3
_XA_STRING = 31
_XA_WINDOW = 33
_XA_WM_CLIENT_MACHINE = 36
_XRES_PID_MASK = 2


def _result(status, windows=None):
    return {"status": status, "windows": windows if windows is not None else []}


def probe_windows(container_pid: int, container_id: str) -> dict:
    """Read managed XWayland windows for a caller-verified container init PID."""
    display = os.environ.get("DISPLAY", "")
    if not display:
        return _result("no_display")
    if not _DISPLAY.fullmatch(display):
        return _result("non_local_display")
    if container_pid <= 0 or not _CID.fullmatch(container_id):
        return _result("identity_unavailable")
    init_stamp = process_stamp(container_pid)
    if init_stamp is None:
        return _result("identity_unavailable")
    # Explicit UNIX transport prevents hostname lookup or a TCP fallback.
    display = "unix/:" + display.split(":", 1)[1]
    environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    try:
        child = subprocess.run(
            [sys.executable, "-B", "-m", __name__, display, str(container_pid),
             container_id, str(init_stamp)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=_TIMEOUT, check=True, text=True, env=environment,
        )
        result = json.loads(child.stdout)
    except subprocess.TimeoutExpired:
        return _result("timeout")
    except (OSError, subprocess.CalledProcessError, ValueError):
        return _result("probe_failed")
    if process_stamp(container_pid) != init_stamp:
        return _result("identity_unavailable")
    return result


def _pid_namespace(pid):
    try:
        state = os.stat(f"/proc/{pid}/ns/pid")
        return state.st_dev, state.st_ino
    except OSError:
        return None


def _has_single_namespace_pid(pid, number):
    try:
        with Path(f"/proc/{pid}/status").open("rb") as status:
            field = next((line for line in status if line.startswith(b"NSpid:")), b"")
    except OSError:
        return False
    return field.split()[1:] == [str(number).encode("ascii")]


def _same_host_pid_namespace(peer_pid):
    peer_namespace = _pid_namespace(peer_pid)
    host_namespace = _pid_namespace("self")
    if peer_namespace is not None and host_namespace is not None:
        return peer_namespace == host_namespace
    # KWin may open the XWayland listener and be non-dumpable. A single NSpid
    # field on both processes proves the same view under the host procfs mount.
    return (_has_single_namespace_pid("self", os.getpid())
            and _has_single_namespace_pid(peer_pid, peer_pid))


def _cgroup(pid):
    group, _ = read_cgroup_path(pid)
    return group if group is not None and ".." not in group.parts else None


def _container_root(pid, container_id):
    group = _cgroup(pid)
    if group is None:
        return None
    names = {container_id, f"libpod-{container_id}.scope", f"libpod-{container_id}"}
    return next((path for path in (group, *group.parents) if path.name in names), None)


class _ContainerIdentity:
    def __init__(self, pid, container_id, stamp):
        self.pid = pid
        self.container_id = container_id
        self.stamp = stamp
        self.cgroup_root = _container_root(pid, container_id)
        self.host_namespace = _pid_namespace("self")
        self.init_namespace = _pid_namespace(pid)

    def current(self):
        return (self.cgroup_root is not None
                and _container_root(self.pid, self.container_id) == self.cgroup_root
                and process_stamp(self.pid) == self.stamp)

    def owns(self, pid):
        """Return True/False for proven ownership/exclusion, else None."""
        if self.cgroup_root is None:
            return None
        group = _cgroup(pid)
        if group is not None:
            return group.is_relative_to(self.cgroup_root)
        candidate = _pid_namespace(pid)
        if (None not in (self.host_namespace, self.init_namespace, candidate)
                and self.init_namespace != self.host_namespace):
            return candidate == self.init_namespace
        return None


class _ClientIdSpec(C.Structure):
    _fields_ = [("client", C.c_ulong), ("mask", C.c_uint)]


class _X11:
    def __init__(self):
        self.xlib = C.CDLL("libX11.so.6")
        self.xres = C.CDLL("libXRes.so.1")
        pointer = C.c_void_p
        atom = C.c_ulong
        integer = C.POINTER(C.c_int)
        callback = C.CFUNCTYPE(C.c_int, pointer, pointer)

        def bind(lib, name, result, *arguments):
            function = getattr(lib, name)
            function.restype = result
            function.argtypes = arguments
            return function

        xlib = self.xlib
        xres = self.xres
        self.open = bind(xlib, "XOpenDisplay", pointer, C.c_char_p)
        self.close = bind(xlib, "XCloseDisplay", C.c_int, pointer)
        self.root = bind(xlib, "XDefaultRootWindow", atom, pointer)
        self.connection_number = bind(xlib, "XConnectionNumber", C.c_int, pointer)
        self.query_extension = bind(
            xlib, "XQueryExtension", C.c_int, pointer, C.c_char_p, integer, integer, integer,
        )
        self.intern_atom = bind(xlib, "XInternAtom", atom, pointer, C.c_char_p, C.c_int)
        self.get_property = bind(
            xlib, "XGetWindowProperty", C.c_int, pointer, atom, atom, C.c_long,
            C.c_long, C.c_int, atom, C.POINTER(atom), integer, C.POINTER(C.c_ulong),
            C.POINTER(C.c_ulong), C.POINTER(pointer),
        )
        self.free = bind(xlib, "XFree", C.c_int, pointer)
        self.query_res_version = bind(xres, "XResQueryVersion", C.c_int, pointer, integer, integer)
        self.query_client_ids = bind(
            xres, "XResQueryClientIds", C.c_int, pointer, C.c_long, C.POINTER(_ClientIdSpec),
            C.POINTER(C.c_long), C.POINTER(pointer),
        )
        self.get_client_pid = bind(xres, "XResGetClientPid", C.c_int, pointer)
        self.destroy_client_ids = bind(xres, "XResClientIdsDestroy", None, C.c_long, pointer)
        self.error = False

        @callback
        def protocol_error(_display, _event):
            self.error = True
            return 0

        # Xlib retains this callback until the isolated worker exits.
        self.protocol_error = protocol_error
        bind(xlib, "XSetErrorHandler", pointer, callback)(self.protocol_error)

    def is_xwayland(self, display):
        opcode, event, error = C.c_int(), C.c_int(), C.c_int()
        return self.query_extension(
            display, b"XWAYLAND", C.byref(opcode), C.byref(event), C.byref(error),
        )

    def has_local_pid_view(self, display):
        """Require a UNIX peer that shares the caller's PID namespace."""
        try:
            fd = self.connection_number(display)
            # Inspect a duplicate, since Xlib owns the original descriptor.
            with socket.socket(fileno=os.dup(fd)) as peer:
                if peer.family != socket.AF_UNIX:
                    return False
                credentials = peer.getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"),
                )
            pid, _, _ = struct.unpack("3i", credentials)
        except OSError:
            return False
        stamp = process_stamp(pid) if pid > 0 else None
        if stamp is None:
            return False
        return _same_host_pid_namespace(pid) and process_stamp(pid) == stamp

    def has_xres_ids(self, display):
        major, minor = C.c_int(), C.c_int()
        return self.query_res_version(display, C.byref(major), C.byref(minor)) and (
            major.value, minor.value
        ) >= (1, 2)

    def client_pid(self, display, window):
        spec = _ClientIdSpec(window, _XRES_PID_MASK)
        count, data = C.c_long(), C.c_void_p()
        self.error = False
        status = self.query_client_ids(
            display, 1, C.byref(spec), C.byref(count), C.byref(data),
        )
        try:
            if status == 0 and not self.error and count.value == 1 and data:
                return self.get_client_pid(data)
            return -1
        finally:
            if data:
                self.destroy_client_ids(count, data)

    def property_values(self, display, window, prop, atom_type, fmt, words, maximum):
        """Return values and unread bytes. Missing properties return (None, 0)."""
        actual, actual_fmt = C.c_ulong(), C.c_int()
        count, after, data = C.c_ulong(), C.c_ulong(), C.c_void_p()
        self.error = False
        status = self.get_property(
            display, window, prop, 0, words, 0, atom_type, C.byref(actual),
            C.byref(actual_fmt), C.byref(count), C.byref(after), C.byref(data),
        )
        try:
            if status != 0 or self.error:
                raise ValueError("X11 property read failed")
            if actual.value == 0:
                return None, 0
            if (actual.value != atom_type or actual_fmt.value != fmt
                    or count.value > maximum or (count.value and not data)):
                raise ValueError("invalid X11 property result")
            if fmt == 32:
                return list(C.cast(data, C.POINTER(C.c_ulong))[:count.value]), after.value
            return C.string_at(data, count.value) if count.value else b"", after.value
        finally:
            if data:
                self.free(data)


def _client_machine(x11, display, window):
    # X11 property lengths are expressed in 32-bit units regardless of its format.
    machine, unread = x11.property_values(
        display, window, _XA_WM_CLIENT_MACHINE, _XA_STRING, 8,
        (_MAX_MACHINE_BYTES + 3) // 4, _MAX_MACHINE_BYTES,
    )
    if machine:
        machine = machine.removesuffix(b"\0")
    if not unread and machine and _HOSTNAME.fullmatch(machine):
        return machine.decode("ascii")
    return None


def _scan(x11, display, container):
    if not x11.is_xwayland(display):
        return _result("xwayland_unverified")
    if not x11.has_local_pid_view(display):
        return _result("x11_pid_view_unverified")
    if not x11.has_xres_ids(display):
        return _result("xres_unavailable")
    if not container.current():
        return _result("identity_unavailable")
    prop = x11.intern_atom(display, b"_NET_CLIENT_LIST", 1)
    if not prop:
        return _result("scan_incomplete")
    try:
        ids, unread = x11.property_values(
            display, x11.root(display), prop, _XA_WINDOW, 32, _MAX_WINDOWS, _MAX_WINDOWS,
        )
    except ValueError:
        return _result("scan_incomplete")
    if ids is None:
        return _result("scan_incomplete")

    windows = []
    incomplete = bool(unread)
    identity_unknown = False
    for window in dict.fromkeys(ids):
        if not 0 < window <= 0xFFFFFFFF:
            incomplete = True
            continue
        pid = x11.client_pid(display, window)
        if pid <= 0:
            incomplete = True
            continue
        stamp = process_stamp(pid)
        if stamp is None:
            identity_unknown = True
            continue
        owned = container.owns(pid)
        if owned is None:
            identity_unknown = True
        if not owned:
            continue
        try:
            machine = _client_machine(x11, display, window)
        except ValueError:
            incomplete = True
            continue
        if (x11.client_pid(display, window) != pid or container.owns(pid) is not True
                or process_stamp(pid) != stamp):
            identity_unknown = True
            continue
        windows.append({"id": hex(window), "client_machine": machine})

    if not container.current():
        return _result("identity_unavailable")
    if windows:
        return {**_result("observed", windows), "scan_complete": not (incomplete or identity_unknown)}
    if identity_unknown:
        return _result("identity_unavailable")
    return _result("scan_incomplete" if incomplete else "no_verified_window")


def _worker(display, pid, container_id, stamp):
    try:
        x11 = _X11()
    except (AttributeError, OSError):
        return _result("x11_libraries_unavailable")
    connection = x11.open(display.encode("ascii"))
    if not connection:
        return _result("display_unavailable")
    try:
        return _scan(x11, connection, _ContainerIdentity(pid, container_id, stamp))
    finally:
        x11.close(connection)


if __name__ == "__main__":
    display, pid, container_id, stamp = sys.argv[1:]
    if _DISPLAY.fullmatch(display) and display.startswith("unix/:") and _CID.fullmatch(container_id):
        print(json.dumps(_worker(display, int(pid), container_id, int(stamp))))
