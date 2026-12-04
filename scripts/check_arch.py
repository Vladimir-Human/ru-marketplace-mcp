#!/usr/bin/env python3
"""Production structure gate and optional local T7 report.
START_MODULE_CONTRACT
PURPOSE: Gate import boundaries, measured size caps and pure modules in lint.
SCOPE: packages/*/src/**/*.py; --exempt waives only size overruns; only --report runs git.
DEPENDS: Standard-library argparse, ast, json, pathlib, subprocess; source registry data.
LINKS: M-ARCH-GATE, R-ARCH-GATE.
START_MODULE_MAP
  imports: Measure scoped def nodes and resolve registry-backed dynamic imports.
  main: Check measured sizes, baseline freshness, boundaries and purity.
  report: Print T7 counts and the non-release multi-package commit share.
END_MODULE_MAP
END_MODULE_CONTRACT
"""

import argparse
import ast
import json
from pathlib import Path

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
BANNED = (
    "asyncio",
    "httpx",
    "fastmcp",
    "subprocess",
    "socket",
    "playwright",
    "curl_cffi",
    "websockets",
    "urllib.request",
    "http.client",
    "requests",
    "aiohttp",
    "os",
    "pathlib",
    "importlib",
    "mcp_core.transport",
    "mcp_core.http",
    "mcp_core.official_api",
)
_PURE_BANNED_BUILTINS = frozenset({"open", "eval", "exec", "compile", "__import__"})
_PURE_BANNED_TIME_CALLS = frozenset(
    {"time", "time_ns", "monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns", "sleep"}
)
_PURE_BANNED_DATE_CALLS = frozenset({"now", "utcnow", "today"})

# START_BLOCK_CHECKER


def imports(node, package, registry, env, scope=""):
    def resolve(value):
        if isinstance(value, ast.Name):
            return env.get(value.id, "")
        if isinstance(value, (ast.Attribute, ast.Subscript)):
            base = resolve(value.value)
            if base == "@registry" or (base == "mcp_core" and getattr(value, "attr", "") == "sources"):
                return "@registry"
            return f"{base}.import_module" if base and getattr(value, "attr", "") == "import_module" else ""
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            return value.value
        if isinstance(value, ast.Call) and ast.unparse(value.func) in {"list", "tuple"}:
            return resolve(value.args[0]) if value.args else ""
        return ""

    def bind(target, value):
        names = (n for n in ast.walk(target) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
        env.update((n.id, value) for n in names)

    if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
        scope = f"{scope}.{node.name}" if scope else node.name
        if isinstance(node, FUNCTIONS):
            yield node, [scope], None
    if isinstance(node, (*FUNCTIONS, ast.ClassDef, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        helper = isinstance(node, FUNCTIONS) and env.get("_SELFCHECKS") == "@registry"
        helper = helper and node.name == "_run_one_selfcheck"
        if helper:
            env[node.name] = "@selfcheck"
        env = env.copy()
        if isinstance(node, FUNCTIONS):
            env.update((n.arg, "") for n in ast.walk(node.args) if isinstance(n, ast.arg))
            if helper:
                env["module_path"] = "@registry"  # Stop: existing registry-fed CLI helper.
        for generator in getattr(node, "generators", []):
            bind(generator.target, resolve(generator.iter))
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        base = getattr(node, "module", "") or ""
        if isinstance(node, ast.ImportFrom) and node.level:
            prefix = ".".join(package.split(".")[: len(package.split(".")) - node.level + 1])
            base = ".".join(filter(None, (prefix, base)))
        names = [(base + "." if base else "") + a.name for a in node.names]
        for alias, name in zip(node.names, names, strict=True):
            value = name if alias.asname or isinstance(node, ast.ImportFrom) else name.split(".")[0]
            env[alias.asname or alias.name.split(".")[0]] = (
                "@registry" if value == "mcp_core.sources" or value.startswith("mcp_core.sources.") else value
            )
        yield node, names, True
    elif isinstance(node, (ast.Assign, ast.AnnAssign)):
        value = resolve(node.value)
        # Stop: accept only an exact AST match to the registry's mount rows.
        if package == "marketplace_connector" and node.value and ast.dump(node.value) == registry:
            value = "@registry"
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            bind(target, value)
    elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
        bind(node.target, resolve(node.iter))
    elif isinstance(node, ast.Call):
        func = resolve(node.func)
        if func in {"importlib.import_module", "__import__", "@selfcheck"}:
            index = 1 if func == "@selfcheck" else 0
            arguments = node.args[index:] + [k.value for k in node.keywords if k.arg in {"name", "module_path"}]
            value = resolve(arguments[0]) if arguments else ""
            backed = value == "@registry" and (func != "__import__" or package == "marketplace_connector")
            yield node, ["" if value == "@registry" else value], not backed
    for child in ast.iter_child_nodes(node):
        yield from imports(child, package, registry, env, scope)


def _source_mount_pair(call: ast.Call) -> tuple[str, str] | None:
    values: dict[str, str] = {}
    for kw in call.keywords:
        if kw.arg in {"mount", "module"}:
            try:
                value = ast.literal_eval(kw.value)
            except (TypeError, ValueError):
                return None
            if isinstance(value, str):
                values[kw.arg] = value
    mount, module = values.get("mount"), values.get("module")
    return (mount, module) if mount and module else None


def _purity_violations(tree: ast.AST, path: str) -> list[tuple[str, str, str]]:
    """Detect non-import impurity constructs in a module listed under baseline['pure']."""
    found: list[tuple[str, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Await):
            found.append((f"{path}:{node.lineno}", "purity", "await in pure module"))
        elif isinstance(node, ast.Attribute) and node.attr == "environ":
            found.append((f"{path}:{node.lineno}", "purity", f"forbidden env access {ast.unparse(node)}"))
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in _PURE_BANNED_BUILTINS:
                found.append((f"{path}:{node.lineno}", "purity", f"forbidden call {func.id}()"))
            elif isinstance(func, ast.Attribute):
                attr = func.attr
                base = ast.unparse(func.value)
                if attr in _PURE_BANNED_BUILTINS and base in {"builtins", "io"}:
                    found.append((f"{path}:{node.lineno}", "purity", f"forbidden call {base}.{attr}()"))
                elif (attr in _PURE_BANNED_TIME_CALLS and base == "time") or (
                    attr in _PURE_BANNED_DATE_CALLS
                    and (base in {"datetime", "date"} or base.endswith(".datetime") or base.endswith(".date"))
                ):
                    found.append((f"{path}:{node.lineno}", "purity", f"forbidden wall-clock call {base}.{attr}()"))
                elif attr == "import_module":
                    found.append((f"{path}:{node.lineno}", "purity", f"forbidden dynamic import {base}.{attr}()"))
    return found


def _collect_registry_mounts(root: Path) -> str | None:
    """Resolve (mount, module) pairs in unified SOURCES order across sources.py and sibling sources_*.py."""
    registry_path = root / "packages/mcp-core/src/mcp_core/sources.py"
    if not registry_path.exists():
        return None
    tree = ast.parse(registry_path.read_text(encoding="utf-8"))
    imported_consts: dict[str, tuple[Path, str]] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module:
            mod = node.module.split(".")[-1]
            if mod.startswith("sources_"):
                sibling = registry_path.with_name(f"{mod}.py")
                if sibling.is_file():
                    for alias in node.names:
                        imported_consts[alias.asname or alias.name] = (sibling, alias.name)

    sibling_cache: dict[Path, dict[str, list[tuple[str, str]]]] = {}

    def _sibling_pairs(path: Path, name: str) -> list[tuple[str, str]]:
        if path not in sibling_cache:
            sib_tree = ast.parse(path.read_text(encoding="utf-8"))
            mapping: dict[str, list[tuple[str, str]]] = {}
            for item in sib_tree.body:
                target_id: str | None = None
                value: ast.expr | None = None
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    target_id, value = item.target.id, item.value
                elif isinstance(item, ast.Assign) and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name):
                    target_id, value = item.targets[0].id, item.value
                if target_id and isinstance(value, (ast.Tuple, ast.List)):
                    mapping[target_id] = [
                        pair
                        for elt in value.elts
                        if isinstance(elt, ast.Call)
                        and ast.unparse(elt.func) == "SourceSpec"
                        and (pair := _source_mount_pair(elt)) is not None
                    ]
            sibling_cache[path] = mapping
        return sibling_cache[path].get(name, [])

    sources_value: ast.expr | None = None
    for item in tree.body:
        if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name) and item.target.id == "SOURCES":
            sources_value = item.value
            break
        if isinstance(item, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "SOURCES" for t in item.targets):
            sources_value = item.value
            break

    pairs: list[tuple[str, str]] = []
    if isinstance(sources_value, (ast.Tuple, ast.List)):
        for elt in sources_value.elts:
            if isinstance(elt, ast.Starred) and isinstance(elt.value, ast.Name) and elt.value.id in imported_consts:
                sib_path, sib_name = imported_consts[elt.value.id]
                pairs.extend(_sibling_pairs(sib_path, sib_name))
            elif (
                isinstance(elt, ast.Call)
                and ast.unparse(elt.func) == "SourceSpec"
                and (pair := _source_mount_pair(elt)) is not None
            ):
                pairs.append(pair)
    else:
        rows = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and ast.unparse(n.func) == "SourceSpec"]
        pairs = [pair for n in rows if (pair := _source_mount_pair(n)) is not None]
    registry = tuple(pairs)
    return ast.dump(ast.parse(repr(registry), mode="eval").body) if registry else None


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--exempt", action="store_true")
    parser.add_argument("--report", action="store_true")
    root = (args := parser.parse_args()).root.resolve()
    baseline = json.loads((root / "scripts/arch_baseline.json").read_text(encoding="utf-8"))
    files, functions, failures = {}, {}, []
    registry = _collect_registry_mounts(root)
    for source in sorted(root.glob("packages/*/src/**/*.py")):
        path = source.relative_to(root).as_posix()
        tree = ast.parse(text := source.read_text(encoding="utf-8"), filename=path)
        files[path] = (len(text.splitlines()), None)
        package = ".".join(source.relative_to(root).parts[3:-1])
        owner = next((p for p in package.split(".") if p == "mcp_core" or p.endswith("_connector")), "")
        for node, names, unbound in imports(tree, package, registry, {"__import__": "__import__"}):
            if unbound is None:
                functions[f"{path}::{names[0]}"] = (node.end_lineno - node.lineno + 1, node.lineno)
                continue
            for name in names:
                foreign = any(p.endswith("_connector") and p != owner for p in name.split("."))
                allowed = not unbound and owner in {"compare_connector", "marketplace_connector"}
                if (foreign or not name) and not allowed:
                    failures.append((f"{path}:{node.lineno}", "boundary", f"load {name or ast.unparse(node)}"))
                if path in baseline["pure"] and any(name == b or name.startswith(b + ".") for b in BANNED):
                    failures.append((f"{path}:{node.lineno}", "purity", f"forbidden import {name}"))
        if path in baseline["pure"]:
            failures.extend(_purity_violations(tree, path))
    for kind, measured, limit, slack in (("files", files, 1200, 100), ("functions", functions, 150, 20)):
        for key, (size, line) in measured.items():
            path = key.split("::")[0] + (f":{line}" if line else "")
            cap = baseline[kind].get(key, limit)
            if size > cap or (key in baseline[kind] and cap - size > slack):
                failures.append((path, "size" if size > cap else "slack", f"{key}: {size} lines, cap {cap}"))
        for key in baseline[kind].keys() - measured.keys():
            failures.append((key.split("::")[0], "missing", f"removed: {key}"))
    failures.extend((p, "missing", "pure-list module no longer exists") for p in baseline["pure"] if p not in files)
    for path, rule, detail in failures:
        print(f"{'warning: ' if args.exempt and rule == 'size' else ''}{path}: {rule}: {detail}")
    if args.report:
        report(root, files, functions)
    return int(any(not (args.exempt and rule == "size") for _, rule, _ in failures))


# END_BLOCK_CHECKER
# START_BLOCK_REPORT


def report(root, files, functions):
    import subprocess

    for label, measured, limit in (("files", files, 1200), ("functions", functions, 150)):
        oversized = {path: size for path, (size, _) in measured.items() if size > limit}
        print(f"{label} over {limit}: {len(oversized)}")
        for path, size in sorted(oversized.items()):
            print(f"  {path}: {size}")
        largest = max(measured, key=lambda key: measured[key][0], default=None)
        print(f"largest {label[:-1]}: {largest}: {measured[largest][0]}" if largest else f"largest {label[:-1]}: none")
    conformance = root / "packages/marketplace-connector/tests/conformance"
    tests = sum(
        isinstance(n, FUNCTIONS) and n.name.startswith("test_")
        for p in conformance.rglob("*.py")
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8")))
    )
    print(f"conformance tests: {tests}")
    try:
        tags = subprocess.run(
            ["git", "tag", "--list", "v*", "--sort=-creatordate"],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.splitlines()
        if not tags:
            print("non-release changes touching >=3 packages: unavailable (no v* tag)")
            return
        history = subprocess.run(
            ["git", "log", "--format=%x1e%s", "--name-only", f"{tags[0]}..HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout
        total = wide = 0
        for record in history.split("\x1e")[1:]:
            subject, *paths = record.splitlines()
            if subject.startswith("release:"):
                continue
            total += 1
            packages = {p.split("/")[1] for p in paths if p.startswith("packages/") and len(p.split("/")) >= 3}
            wide += len(packages) >= 3
        share = f"{wide / total:.1%}" if total else "0.0%"
        print(f"non-release changes touching >=3 packages: {wide}/{total} ({share}) since {tags[0]}")
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"non-release changes touching >=3 packages: unavailable ({exc})")


# END_BLOCK_REPORT
if __name__ == "__main__":
    raise SystemExit(main())
