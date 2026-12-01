"""Offline checks for supported entry points and known product dependencies."""

import ast
import json
from importlib.util import resolve_name


def load_contract(root):
    return json.loads((root / "config/repository-contract.json").read_text(encoding="utf-8"))


def verify_entrypoints(root, contract):
    missing = []
    aliases = set(contract["legacy_aliases"]["modules"])
    alias_dir = root / "src/multilinux"
    for module in sorted(aliases):
        for path in (alias_dir / f"{module}.py", root / "src/unifier" / f"{module}.py"):
            if not path.is_file():
                missing.append(f"legacy alias multilinux.{module} requires {path.relative_to(root)}")
    discovered = {path.stem for path in alias_dir.glob("*.py")} - {"__init__", "__main__"}
    for module in sorted(discovered - aliases):
        missing.append(f"legacy alias multilinux.{module} is not registered")

    for entry in contract["entrypoints"]:
        context = f"{entry['name']} ({', '.join(entry['callers'])})"
        for name in entry["files"] + entry["callers"] + entry["tests"]:
            if not (root / name).is_file():
                missing.append(f"{context} requires {name}")
        inputs = [root / name for name in entry.get("candidate_inputs", [])]
        if any(path.exists() or path.is_symlink() for path in inputs):
            for path in inputs:
                if not path.is_file():
                    missing.append(f"{context} has incomplete candidate inputs: {path.relative_to(root)}")
    if missing:
        raise ValueError("\n".join(missing))
    print(f"PASS entry-point inventory: {len(contract['entrypoints'])} entries, "
          f"{len(aliases)} legacy aliases", flush=True)


def imported_names(module, tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            package = node.module or ""
            if node.level:
                package = resolve_name("." * node.level + package, module.rpartition(".")[0])
            if package not in {"tools", "multilinux"}:
                yield package
            if package.partition(".")[0] in {"unifier", "tools", "multilinux"}:
                yield from (f"{package}.{alias.name}" for alias in node.names)


def reachable(graph, start):
    visited = set()
    pending = [start]
    while pending:
        module = pending.pop()
        if module not in visited:
            visited.add(module)
            pending.extend(graph[module] - visited)
    return visited


def verify_import_directions(trees, contract):
    graph = {module: set() for module in trees}
    outward = set()
    for module, tree in trees.items():
        for name in imported_names(module, tree):
            if name.partition(".")[0] in {"tools", "multilinux"}:
                outward.add((module, ".".join(name.split(".")[:2])))
            else:
                dependency = name if name in graph else f"{name}.__init__"
                if dependency in graph and dependency != module:
                    graph[module].add(dependency)

    reach = {module: reachable(graph, module) for module in graph}
    cyclic = {(module, dependency) for module, dependencies in graph.items()
              for dependency in dependencies if module in reach[dependency]}
    baseline = contract["import_baseline"]
    new_outward = outward - {tuple(edge) for edge in baseline["outward"]}
    new_cycles = cyclic - {tuple(edge) for edge in baseline["cyclic"]}
    if new_outward or new_cycles:
        details = [f"new product import: {left} -> {right}" for left, right in sorted(new_outward)]
        details.extend(f"new cycle edge: {left} -> {right}" for left, right in sorted(new_cycles))
        raise ValueError("\n".join(details))
    print(f"PASS import directions: {len(outward)} existing outward imports, "
          f"{len(cyclic)} existing cycle edges", flush=True)


MAX_FUNCTION_LINES = 120
MAX_CYCLOMATIC_COMPLEXITY = 30
MAX_FUNCTION_ARGS = 9
_ALLOWED_PRIVATE_RECEIVERS = frozenset({"self", "cls", "os", "sys"})


def private_access_counts(trees):
    counts = {}
    for module, tree in sorted(trees.items()):
        count = 0
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute)
                    and node.attr.startswith("_")
                    and not node.attr.startswith("__")
                    and isinstance(node.value, ast.Name)
                    and node.value.id not in _ALLOWED_PRIVATE_RECEIVERS):
                count += 1
        if count:
            counts[module] = count
    return counts


def verify_private_access_ratchet(trees, contract):
    baseline = contract.get("private_access_baseline")
    if baseline is None:
        return
    counts = private_access_counts(trees)
    violations = []
    for module, count in sorted(counts.items()):
        allowed = baseline.get(module, 0)
        if count > allowed:
            violations.append(
                f"private access count increased in {module}: {count} > {allowed}")
    if violations:
        raise ValueError("\n".join(violations))
    print(f"PASS private-access ratchet: {sum(counts.values())} cross-object accesses "
          f"across {len(counts)} modules", flush=True)


def _cyclomatic_complexity(node):
    complexity = 1
    match_case = getattr(ast, "match_case", None)
    for child in ast.walk(node):
        if isinstance(child, (ast.If, ast.For, ast.AsyncFor, ast.While,
                              ast.ExceptHandler, ast.IfExp, ast.comprehension)):
            complexity += 1
        elif match_case is not None and isinstance(child, match_case):
            complexity += 1
        elif isinstance(child, ast.BoolOp):
            complexity += len(child.values) - 1
    return complexity


def complexity_hotspots(trees):
    hotspots = {}
    for module, tree in sorted(trees.items()):
        def visit_scope(body, prefix):
            for node in body:
                if isinstance(node, ast.ClassDef):
                    visit_scope(node.body, f"{prefix}:{node.name}")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    lines = (node.end_lineno or node.lineno) - node.lineno + 1
                    cc = _cyclomatic_complexity(node)
                    args = node.args
                    nargs = (len(args.posonlyargs + args.args + args.kwonlyargs)
                             + (1 if args.vararg else 0) + (1 if args.kwarg else 0))
                    if (lines > MAX_FUNCTION_LINES or cc > MAX_CYCLOMATIC_COMPLEXITY
                            or nargs > MAX_FUNCTION_ARGS):
                        hotspots[f"{prefix}:{node.name}"] = {
                            "lines": lines, "cc": cc, "args": nargs}
                    visit_scope(node.body, f"{prefix}:{node.name}")

        visit_scope(tree.body, module)
    return hotspots


def verify_complexity_ratchet(trees, contract):
    baseline = contract.get("complexity_baseline")
    if baseline is None:
        return
    hotspots = complexity_hotspots(trees)
    violations = []
    for qualname, metrics in sorted(hotspots.items()):
        if qualname not in baseline:
            violations.append(
                f"new complexity hotspot {qualname}: "
                f"lines={metrics['lines']} cc={metrics['cc']} args={metrics['args']}")
            continue
        allowed = baseline[qualname]
        for key in ("lines", "cc", "args"):
            if metrics[key] > allowed[key]:
                violations.append(
                    f"complexity regression in {qualname} ({key}): "
                    f"{metrics[key]} > {allowed[key]}")
    if violations:
        raise ValueError("\n".join(violations))
    print(f"PASS complexity ratchet: {len(hotspots)} tracked hotspots within baseline",
          flush=True)


def verify_tool_imports(root):
    tools_dir = root / "tools"
    paths = sorted(tools_dir.glob("*.py")) if tools_dir.is_dir() else []
    violations = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        relative = path.relative_to(root)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] == "multilinux":
                        violations.append(f"{relative}:{node.lineno}: forbidden import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and not node.level:
                module = node.module or ""
                if module.split(".")[0] == "multilinux":
                    violations.append(f"{relative}:{node.lineno}: forbidden import from {module}")
    if violations:
        raise SystemExit("\n".join(violations))
    print(f"PASS tool imports: {len(paths)} files", flush=True)
