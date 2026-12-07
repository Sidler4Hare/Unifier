"""Bounded, repository-backed repair of undeclared ELF dependencies.

Inspect data with readelf, never execute a vendor binary/ldd as root. This
checks installed package ELF objects (including dlopen-loaded plugins), not
arbitrary library names constructed at runtime, ABI versions or GUI behavior.

The evidence is static: SONAME/NEEDED edges, the ldconfig name snapshot and
direct matches in literal absolute RPATH/RUNPATH directories. No loader is
invoked. Search order, dynamic tokens, symbol versions and dlopen are unverified.
"""
from __future__ import annotations
from pathlib import PurePosixPath
import re
import xml.etree.ElementTree as ET

from unifier.errors import UnifierError
from unifier.packages import (
    driver_for, inventory_has, package_command, parse_package_files, validate_package_name,
)


SCAN = r'''
set -eu
for file do
    [ -f "$file" ] || continue
    magic=$(head -c 4 -- "$file")
    [ "$magic" = "$(printf '\177ELF')" ] || continue
    if ! command -v readelf >/dev/null; then
        printf '%s\n' UNIFIER_READELF_REQUIRED >&2
        exit 86
    fi
    printf 'UNIFIER_ELF\t%s\n' "$file"
    readelf -W -h -d -- "$file"
done
printf 'UNIFIER_SCAN_DONE\n'
'''

CACHE = r'''
set -eu
cache=$(/sbin/ldconfig -p)
printf '%s\n' "$cache" | while IFS= read -r line; do
    case "$line" in
        *'x86-64'*' => '*) path=${line##* => }; [ -r "$path" ] && printf '%s\n' "$line" ;;
    esac
    :
done
'''

ELF_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,254}\Z")
LIBRARY = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,160}\.so(?:\.[A-Za-z0-9_.+-]+)?\Z")


def validate_library(name: str) -> str:
    if not isinstance(name, str) or not LIBRARY.fullmatch(name):
        raise UnifierError(f"unsupported shared library name: {name!r}")
    return name


def provider_command(target: str, library: str) -> list[str]:
    library = validate_library(library)
    pattern = re.escape(library)
    if target == "debian13":
        return ["apt-file", "--architecture", "amd64", "--package-only", "--regexp",
                "search", r"^(usr/)?lib/(x86_64-linux-gnu/)?" + pattern + "$" ]
    if target == "fedora44":
        return ["dnf", "--quiet", "repoquery", "--available", "--arch=x86_64,noarch",
                "--whatprovides", library + "()(64bit)", "--queryformat", "%{name}"]
    if target == "opensuse-leap161":
        return ["zypper", "--non-interactive", "--xmlout", "search", "--details", "--type",
                "package", "--provides", "--match-exact", "--case-sensitive", library + "()(64bit)"]
    if target == "arch":
        return ["pacman", "-F", "--machinereadable", "--regex", "^usr/lib/" + pattern + "$" ]
    raise UnifierError(f"no dependency provider adapter for {target}")


def _zypper_providers(output: str, exit_code: int) -> list[str]:
    if len(output) > 2 * 1024 * 1024 or "<!" in output:
        raise UnifierError("unexpected zypper XML declaration or output size")
    try:
        root = ET.fromstring(output)
    except ET.ParseError as exc:
        raise UnifierError("invalid zypper provider XML") from exc
    if root.tag != "stream" or any(m.get("type") in {"warning", "error"}
                                   for m in root.iter("message")):
        raise UnifierError("zypper provider search did not finish cleanly")
    lists = root.findall("./search-result/solvable-list")
    if exit_code == 104 and not lists and any(
            m.get("type") == "info" and m.text == "No matching items found."
            for m in root.findall("message")):
        return []
    if len(lists) != 1 or exit_code != 0:
        raise UnifierError("unexpected zypper search result or exit code")
    names = set()
    for row in lists[0]:
        if row.tag != "solvable" or not all(row.get(k) for k in ("name", "kind", "arch")):
            raise UnifierError("invalid zypper solvable record")
        repo = row.get("repository", "")
        if not repo and row.get("status") != "installed":
            raise UnifierError("zypper provider has no repository")
        if (row.get("kind") == "package" and row.get("arch") in {"x86_64", "noarch"}
                and repo and repo.strip("()").casefold() not in {"@system", "system packages"}):
            names.add(validate_package_name(row.get("name")))
    return sorted(names)


def provider_names(target: str, output: str, *, exit_code: int = 0) -> list[str]:
    if target == "opensuse-leap161":
        return _zypper_providers(output, exit_code)
    names = set()
    for line in output.splitlines():
        if not line.strip():
            continue
        if target == "arch":
            fields = line.split("\0")
            if len(fields) != 4 or fields[0] not in {"core", "extra", "multilib"}:
                raise UnifierError("unexpected pacman file-provider record")
            name = fields[1]
        else:
            name = line.strip()
        names.add(validate_package_name(name))
    return sorted(names)


def parse_scan(output: str) -> list[dict]:
    lines = output.removesuffix("\n").split("\n")
    if lines[-1] != "UNIFIER_SCAN_DONE" or lines.count("UNIFIER_SCAN_DONE") != 1:
        raise UnifierError("ELF inspection did not complete")
    prefix, *blocks = re.split(r"(?m)^UNIFIER_ELF\t", "\n".join(lines[:-1]))
    if prefix.strip():
        raise UnifierError("unexpected ELF inspection output")
    objects = []
    for block in blocks:
        path, _, body = block.partition("\n")
        if not path.startswith("/") or any(ord(c) < 32 or ord(c) == 127 for c in path):
            raise UnifierError("ambiguous ELF inspection path")
        if not re.search(r"(?m)^\s*Class:\s+ELF64\s*$", body) or not re.search(
                r"(?m)^\s*Machine:\s+Advanced Micro Devices X86-64\s*$", body):
            raise UnifierError(f"dependency inspection supports x86_64 ELF64 only: {path}")
        needed = re.findall(r"\(NEEDED\).*?Shared library: \[([^\]]+)\]", body)
        sonames = re.findall(r"\(SONAME\).*?Library soname: \[([^\]]+)\]", body)
        rpath = re.findall(r'\(RPATH\).*?Library rpath: \[([^\]]*)\]', body)
        runpath = re.findall(r'\(RUNPATH\).*?Library runpath: \[([^\]]*)\]', body)
        if len(rpath) > 1 or len(runpath) > 1:
            raise UnifierError('ambiguous ELF search path tags')
        for name in (*needed, *sonames):
            if not ELF_NAME.fullmatch(name):
                raise UnifierError(f"unsupported ELF dynamic name: {name!r}")
        objects.append({"path": path, "needed": needed, "sonames": sonames,
                        "architecture": "x86_64", "origin": str(PurePosixPath(path).parent),
                        "rpath": rpath[0].split(':') if rpath else [],
                        "runpath": runpath[0].split(':') if runpath else []})
    return objects


def _literal_search_dirs(obj: dict) -> set[str]:
    """Compare manifest paths lexically. Never open a path supplied by an ELF tag."""
    # A present but empty DT_RUNPATH also supersedes DT_RPATH.
    return {path.rstrip('/') or '/' for path in obj['runpath'] or obj['rpath']
            if path.startswith('/') and '$' not in path and '..' not in path.split('/')}


class DependencyRepair:
    def __init__(self, service, record: dict, transaction: dict):
        self.service, self.record, self.txn = service, record, transaction
        self.driver = driver_for(record)
        self.target = record["target"]
        self.report = {"status": "checking", "scope": "package-elf-needed",
                       "objects": 0, "rounds": [], "unresolved": [],
                       "unresolvable": {"absent": [], "ambiguous": []},
                       "bundled_candidates": [], "installed": [],
                       "runtime_loading": "unverified", "workflow": "unverified",
                       "elf_objects": [], "dependency_edges": [],
                       "static_resolution": {"status": "checking", "scope": "names-only"},
                       "evidence_scope": {"search_paths": "literal-direct-candidates-only",
                           "origin": "lexical-path-only", "runpath_transitivity": "unverified",
                           "symbol_versions": "unverified", "dlopen": "unverified",
                           "wrapper_environment": "unverified"}}
        transaction["dependency_repair"] = self.report

    def capture(self, argv: list[str], *, accepted=(0,), timeout=120):
        exec_fn = getattr(self.service, "exec_record", None) or getattr(self.service, "_exec_record")
        result = exec_fn(self.record, argv, timeout=timeout, native=True)
        if result.returncode not in accepted:
            raise UnifierError("dependency query failed: " + " ".join(argv[:3]) + ": "
                               + (result.stderr or result.stdout)[-1500:])
        return result

    def change(self, steps):
        run_fn = getattr(self.service, "run_native", None) or getattr(self.service, "_run_native")
        run_fn(self.record, self.txn, steps)
        if self.txn["failure_phase"] is not None:
            raise UnifierError("native dependency installation failed or was declined")

    def run(self, packages: list[str], libraries: list[str] = ()) -> dict:
        try:
            return self._run(packages, libraries)
        except Exception as exc:
            self.report["status"] = "unresolved"
            self.report['static_resolution']['status'] = 'unresolved'
            self.report["error"] = str(exc)
            raise

    def inspect_packages(self, packages: list[str]) -> list[dict]:
        files = set()
        for package in packages:
            package = validate_package_name(package)
            argv = self.driver.package_files(package)
            files.update(parse_package_files(package, self.capture(argv).stdout))
        # Package file lists are data, passed as literal arguments in chunks.
        paths = sorted(files)
        if any(any(ord(c) < 32 or ord(c) == 127 for c in path) for path in paths):
            raise UnifierError("ambiguous package file list")
        objects = []
        for start in range(0, len(paths), 128):
            chunk = paths[start:start + 128]
            argv = ["/bin/sh", "-c", SCAN, "unifier-elf", *chunk]
            result = self.capture(argv, timeout=180, accepted=(0, 86))
            if result.returncode:
                if result.stderr.strip() != "UNIFIER_READELF_REQUIRED":
                    raise UnifierError("ELF inspection failed: " + result.stderr[-1500:])
                self.change(self.driver.install(["binutils"]))
                result = self.capture(argv, timeout=180)
            inspected = parse_scan(result.stdout)
            if any(obj["path"] not in chunk for obj in inspected):
                raise UnifierError("ELF inspection returned an unrequested path")
            objects.extend(inspected)
        return objects

    def _read_loader_cache(self, required: set[str]) -> tuple[set[str], dict[str, list[str]]]:
        if not required:
            return set(), {}
        cache = self.capture(["/bin/sh", "-c", CACHE, "unifier-cache"]).stdout
        available = {line.split()[0] for line in cache.splitlines() if " => " in line}
        cache_paths: dict[str, list[str]] = {}
        for line in cache.splitlines():
            if ' => ' not in line:
                continue
            name, path = line.split()[0], line.rsplit(' => ', 1)[1].strip()
            if not path.startswith('/') or any(ord(c) < 32 for c in path):
                raise UnifierError('invalid loader cache path')
            cache_paths.setdefault(name, []).append(path)
        return available, cache_paths

    def _record_dependency_edges(self, objects: list[dict], cache_paths: dict[str, list[str]]) -> None:
        by_name: dict[str, set[str]] = {}
        exact: dict[str, set[str]] = {}
        for candidate in objects:
            path = candidate['path']
            filename = PurePosixPath(path).name
            for name in {*candidate['sonames'], filename}:
                by_name.setdefault(name, set()).add(path)
            if candidate['sonames'] == [filename]:
                exact.setdefault(filename, set()).add(path)
        self.report['dependency_edges'] = [{
            'object': obj['path'], 'needed': name,
            'cache_candidates': sorted(cache_paths.get(name, [])),
            'bundled_candidates': sorted(by_name.get(name, ())),
            'direct_path_candidates': sorted(
                path for path in exact.get(name, ())
                if str(PurePosixPath(path).parent) in _literal_search_dirs(obj)),
            'rpath': obj['rpath'], 'runpath': obj['runpath'], 'origin': obj['origin'],
            'loader_resolution': 'unverified',
        } for obj in objects for name in obj['needed']]

    def _ensure_provider_index(self) -> None:
        if self.target == "debian13":
            probe = self.capture(["/bin/sh", "-c", "command -v apt-file"], accepted=(0, 1, 127))
            if probe.returncode:
                self.change(self.driver.install(["apt-file"]))
            self.change([(["apt-file", "update"], 900)])
        elif self.target == "arch":
            self.change([(["pacman", "-Fy"], 900)])

    def _resolve_round_providers(self, missing: list[str], repository_missing: list[str]) -> list[str]:
        resolution = {"missing": missing, "providers": {}, "selected": [], "queries": {}, "unselectable": []}
        self.report["rounds"].append(resolution)
        for library in repository_missing:
            leap = self.target == "opensuse-leap161"
            argv = package_command(provider_command(self.target, library), interactive=False,
                                   offline=self.record.get("runtime", {}).get("network") == "none")
            result = self.capture(argv, accepted=(0, 104) if leap else (0, 1), timeout=180)
            resolution["queries"][library] = {"exit_code": result.returncode,
                                               "stderr_tail": result.stderr[-1500:]}
            if not leap and result.returncode and result.stdout.strip():
                raise UnifierError("dependency provider query failed with partial output: "
                                   + library + ": " + result.stderr[-1500:])
            candidates = provider_names(self.target, result.stdout, exit_code=result.returncode)
            resolution["providers"][library] = candidates
            if len(candidates) == 1:
                resolution["selected"].extend(candidates)
            else:
                # Zero or several repository providers cannot be selected
                # automatically, but that must not discard the providers
                # resolved for the other missing libraries of this round.
                resolution["unselectable"].append({"library": library, "providers": len(candidates)})
        self.report["unresolvable"].update({
            "absent": sorted(item["library"] for item in resolution["unselectable"] if not item["providers"]),
            "ambiguous": sorted(item["library"] for item in resolution["unselectable"] if item["providers"] > 1)})
        selected = sorted(set(resolution["selected"]))
        if not selected:
            blocked = resolution["unselectable"][0]
            raise UnifierError(f"dependency {blocked['library']} has {blocked['providers']} "
                               "repository providers; automatic selection is unresolved")
        return selected

    def _existing_private_providers(self, pending: list[str], hints: set[str]) -> set[str]:
        """Scan installed private providers before considering another native write."""
        resolution = self.report['rounds'][-1]
        # An unrelated private dependency must not suppress repair of a
        # library missing from the default search path or a runtime log.
        ordinary = hints | {edge['needed'] for edge in self.report['dependency_edges']
                            if not _literal_search_dirs(edge)}
        eligible = set(pending)
        for name, providers in resolution['providers'].items():
            if name in ordinary:
                eligible.difference_update(providers)
        if not eligible:
            return set()
        inventory = self.capture(self.driver.inventory()).stdout
        present = {package for package in eligible if inventory_has(inventory, package)}
        resolution['already_installed'] = sorted(present)
        return present

    def _run(self, packages: list[str], libraries) -> dict:
        hints = {validate_library(name) for name in libraries}
        packages = {validate_package_name(package) for package in packages}
        # A provider's SONAME alone cannot mask an ineffective installation.
        # An explicit runtime failure still requires a cache entry.
        repository_required = set(hints)
        inspected_providers = set()
        provider_ready = False
        for attempt in range(3):
            # Native installation may upgrade original files, and providers
            # can themselves have undeclared dependencies. Re-read both.
            scope = sorted(packages | inspected_providers)
            objects = self.inspect_packages(scope)
            self.report.update(elf_objects=objects, objects=len(objects), packages=scope)
            required = hints | {name for obj in objects for name in obj["needed"]}
            bundled = {name for obj in objects for name in obj["sonames"]}
            bundled.update(PurePosixPath(obj["path"]).name for obj in objects)
            available, cache_paths = self._read_loader_cache(required)
            self._record_dependency_edges(objects, cache_paths)
            # A private library can be absent from ldconfig. Every direct
            # consumer must name a directory containing the exact scanned ELF.
            edges = self.report['dependency_edges']
            unmatched = {e['needed'] for e in edges if not e['direct_path_candidates']}
            direct = {e['needed'] for e in edges} - unmatched - hints
            candidates = (bundled - repository_required) | direct
            self.report["bundled_candidates"] = sorted((required - available) & candidates)
            missing = sorted(required - available - candidates)
            self.report["unresolved"] = missing
            repository_missing = [name for name in missing if LIBRARY.fullmatch(name)]
            unsupported = sorted(set(missing) - set(repository_missing))
            if unsupported:
                self.report["unresolvable"]["unsupported"] = unsupported
            else:
                self.report["unresolvable"].pop("unsupported", None)
            if not missing:
                state = 'bundled-candidates-unverified' if self.report['bundled_candidates'] else None
                self.report['status'] = state or ('repaired' if self.report['installed'] else 'no-missing-elf-dependencies')
                self.report['static_resolution']['status'] = state or 'names-accounted-for'
                return self.report
            if attempt == 2:
                raise UnifierError("dependency repair did not converge: " + ", ".join(missing))
            if not repository_missing:
                raise UnifierError("unresolved ELF dependencies outside repository lookup: "
                                   + ", ".join(unsupported))
            repository_required.update(repository_missing)
            if not provider_ready:
                self._ensure_provider_index()
                provider_ready = True
            selected = self._resolve_round_providers(missing, repository_missing)
            pending = sorted(set(selected) - inspected_providers)
            if not pending:
                raise UnifierError("installed provider did not satisfy the missing library")
            inspected_providers.update(pending)
            present = self._existing_private_providers(pending, hints)
            pending = [p for p in pending if p not in present]
            if pending:
                self.service.log("automatic dependency repair: " + ", ".join(pending))
                self.change(self.driver.install(pending))
                self.report["installed"].extend(pending)
        raise AssertionError("bounded dependency repair")
