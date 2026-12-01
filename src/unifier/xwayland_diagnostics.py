"""Host-side evidence for KWin's XWayland client hostname lookup."""

from ipaddress import ip_address
import os
from pathlib import Path
import re
import socket
import subprocess

from unifier.process_identity import process_stamp
from unifier.xwayland_probe import probe_windows


KWIN_ISSUE = "https://bugs.kde.org/show_bug.cgi?id=523909"
HOSTS_PATH = Path("/etc/hosts")
HOSTS_LIMIT = 256 * 1024
MAPS_LIMIT = 2 * 1024 * 1024
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"
KWIN_LIBRARY_VERSION = re.compile(rb"/libkwin\.so\.([0-9]+\.[0-9]+\.[0-9]+)(?: \(deleted\))?$", re.M)


def _query(argv):
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=2, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or len(result.stdout) > 512:
        return None
    return result.stdout.decode("ascii", errors="replace").strip()


def _kwin_version(pid):
    try:
        with Path(f"/proc/{pid}/maps").open("rb") as stream:
            data = stream.read(MAPS_LIMIT + 1)
    except OSError:
        return None
    if len(data) > MAPS_LIMIT:
        return None
    versions = set(KWIN_LIBRARY_VERSION.findall(data))
    return versions.pop().decode() if len(versions) == 1 else None


def _kwin():
    value = _query(["systemctl", "--user", "show", "plasma-kwin_wayland.service",
                    "--property=MainPID", "--value"])
    unknown = {"name": None, "version": None, "status": "unverified"}
    if value is None or not re.fullmatch(r"[1-9][0-9]{0,9}", value):
        return unknown
    pid = int(value)
    start = process_stamp(pid)
    try:
        if start is None or Path(f"/proc/{pid}/comm").read_text().strip() != "kwin_wayland":
            return unknown
    except OSError:
        return unknown
    version = _kwin_version(pid)
    installed = _query(["rpm", "-q", "--queryformat", "%{VERSION}-%{RELEASE}\n", "kwin"])
    if not installed or not re.fullmatch(rf"{VERSION}-[a-zA-Z0-9.+_~-]+", installed):
        installed = None
    if process_stamp(pid) != start:
        return unknown
    return {"name": "kwin_wayland", "status": "observed", "version": version,
            "installed_rpm_version": installed}


def _hosts_addresses(names, path):
    try:
        with path.open("rb") as stream:
            data = stream.read(HOSTS_LIMIT + 1)
    except OSError:
        return None
    if len(data) > HOSTS_LIMIT:
        return None
    addresses = {name: set() for name in names}
    for line in data.lower().splitlines():
        fields = line.split(b"#", 1)[0].split()
        matching = addresses.keys() & set(fields[1:])
        if not matching:
            continue
        try:
            address = str(ip_address(fields[0].decode("ascii")))
        except ValueError:
            continue
        for name in matching:
            addresses[name].add(address)
    return addresses


def _resolution(machine, host_name, addresses):
    if not machine:
        return {"status": "hostname_unverified"}
    if machine.lower() in {"localhost", host_name}:
        return {"status": "local_name"}
    if addresses is None:
        return {"status": "hosts_unverified"}
    found = sorted(addresses[machine.lower().encode("ascii")])
    return {"status": "hosts_entry" if found else "no_hosts_entry", "addresses": found}


def describe_xwayland(container_pid, container_id):
    """Read matched window properties and local host-file entries without DNS queries."""
    session = os.environ.get("XDG_SESSION_TYPE")
    if session != "wayland":
        status = "not_wayland" if session in {"x11", "tty"} else "session_unverified"
        return {"status": status, "windows": []}
    report = probe_windows(container_pid, container_id)
    compositor = _kwin()
    host_name = socket.gethostname().lower()
    names = {item["client_machine"].lower().encode("ascii")
             for item in report["windows"] if item["client_machine"]}
    addresses = _hosts_addresses(names, HOSTS_PATH) if names else {}
    windows = [{**item, "local_resolution": _resolution(item["client_machine"], host_name, addresses)}
               for item in report["windows"]]
    result = {**report, "compositor": compositor, "windows": windows}
    if compositor["status"] == "observed":
        result["known_issue"] = KWIN_ISSUE
    return result
