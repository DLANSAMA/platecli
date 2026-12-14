#!/usr/bin/env python3
"""Enforce the package's layer boundaries.

``bambu_cli`` is layered: a module may import from a *strictly lower* rank, and
from its own rank only when that rank is declared cohesive. The point is the
rule in AGENTS.md — a change to the OrcaSlicer runner or the Printables scraper
must not reach into the Bambu protocol code, and vice versa.

Directories alone never enforced this: ``protocols/``, ``slicer/`` and
``download/`` already existed as separate packages and drifted anyway (a slicer
module was importing a private FTPS helper). Hence a checker in the lint job.

Deferred (function-local) imports count. They break the *import* cycle but not
the *dependency* — a module that reaches for a collaborator inside a function
body is still coupled to it, and still untestable without it. They are reported
separately only so the output says which kind you are looking at.

Run:  python scripts/check_layers.py
Exit: 0 clean, 1 on any un-allowlisted violation.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "bambu_cli"

# ---------------------------------------------------------------------------
# The layering. Lower rank = more foundational.
# ---------------------------------------------------------------------------
# Ranks are spaced so a unit can be inserted without renumbering the world.
RANKS: dict[str, int] = {
    # 10 — primitives. No knowledge of config, transport, or commands.
    "constants": 10,
    "errors": 10,
    "operation": 10,
    "paths": 10,
    "logging_utils": 10,
    "argutils": 10,
    "jsonio": 10,
    "tlspin": 10,
    "fsutil": 10,
    "catalog": 10,
    "ziputil": 10,
    "textsafe": 10,
    "gcode_limits": 10,
    # The printer-model table and firmware-report readers: pure data and
    # functions, stdlib only, so every layer can ask what a model supports.
    "printer_models": 10,
    "report_compat": 10,
    "fault_catalog": 10,
    # Typed --json payload shapes. Pure data: stdlib only, imports nothing from
    # the package, and generates docs/schemas/. Any layer may build one.
    "contracts": 10,
    # 15 — pure geometry (mesh I/O, orientation, rendering). Stdlib only; the
    #      slicer, commands and TUI all read models through it.
    "mesh": 15,
    # 20 — core services: process-wide config/runtime state and shared helpers.
    "utils": 20,
    "config": 20,
    "context": 20,
    "netsafety": 20,
    "ams": 20,
    # 25 — the declarative argparse tree. Imports only constants/utils, so any
    #      layer may build a namespace from it without touching the entrypoint.
    "cliparse": 25,
    # 30 — adapters to the outside world. SIBLINGS MUST NOT IMPORT EACH OTHER.
    #      This is the boundary the whole refactor exists to protect.
    "protocols": 30,  # IoT: Bambu MQTT / FTPS / camera
    "slicer": 30,  # subprocess: OrcaSlicer
    "printables": 30,  # web: the undocumented Printables API
    # 35 — transport facade over protocols/.
    "printer": 35,
    # 40 — use cases.
    "download": 40,
    "setup_cmd": 40,
    # 45 — job orchestrates the use cases below it (download -> slice -> print).
    "job": 45,
    # 50 — user interfaces.
    "commands": 50,
    "interactive": 50,
    "tui": 50,
    # 70 — entrypoint. sys.exit lives here and nowhere else.
    "cli": 70,
    # 80 — the __main__ shim that console_scripts and `python -m` land on.
    "bambu": 80,
}

# Ranks whose members may import each other freely. Rank 30 is deliberately
# absent: adapter isolation is the invariant under protection.
COHESIVE_RANKS = {10, 20, 50}

# ---------------------------------------------------------------------------
# Accepted debt. Every entry is a real violation that predates this checker and
# is scheduled, not excused. Shrink this list; do not grow it. Empty: the last
# allowlisted edge (context -> printer) was replaced by a printer factory
# registered downward from bambu_cli.printer.
# ---------------------------------------------------------------------------
ALLOWED: dict[tuple[str, str], str] = {}


# ---------------------------------------------------------------------------
# Package internals that must not be imported from outside their own package.
# An adapter is only a sandbox if callers cannot reach past it.
# ---------------------------------------------------------------------------
SEALED: dict[str, str] = {
    "bambu_cli.printables.client": (
        "the raw Printables GraphQL wire format — import from bambu_cli.printables instead, "
        "so a schema change stays contained in the adapter"
    ),
    "bambu_cli.printables.adapter": ("internal; the public names are re-exported from bambu_cli.printables"),
}


def unit_of(module: str) -> str | None:
    """Map a dotted module path to the layer unit that owns it."""
    parts = module.split(".")
    if not parts or parts[0] != "bambu_cli":
        return None
    if len(parts) == 1:
        return None  # bare `import bambu_cli` — no edge
    return parts[1]


def source_unit(path: Path) -> str:
    rel = path.relative_to(PKG).parts
    return rel[0] if (PKG / rel[0]).is_dir() else path.stem


def iter_raw_imports():
    """Yield (file, lineno, dotted_module) for every bambu_cli import."""
    for file in sorted(PKG.rglob("*.py")):
        if "__pycache__" in file.parts:
            continue
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
        for node in ast.walk(tree):
            for target in import_targets(file, node):
                yield file, node.lineno, target


def sealed_violations():
    """Imports that reach into another package's sealed internals."""
    out = []
    for file, lineno, module in iter_raw_imports():
        for sealed, why in SEALED.items():
            if module == sealed or module.startswith(sealed + "."):
                owner = PKG / sealed.split(".")[1]
                if owner not in file.parents:
                    out.append((file, lineno, module, why))
    return out


def absolute_module(file: Path, node: ast.ImportFrom) -> str | None:
    """Resolve a relative ``from . import x`` to its absolute dotted path.

    Relative imports used to be skipped outright, on the assumption that they
    are "same unit by construction". That only holds for ``level=1`` inside a
    *top-level* module. From within a subpackage, ``from ..protocols.ftps
    import _x`` (level=2) crosses units and would sail straight past the
    checker -- exactly the slicer-reaches-into-FTPS breach this script exists
    to catch. Resolve them instead of trusting the shape.
    """
    if not node.level:
        return node.module
    # `.` is the containing package -- which is parts[:-1] for a plain module
    # and for an __init__.py alike. Each extra dot walks one package further up.
    pkg_parts = list(file.relative_to(ROOT).parts[:-1])
    ascend = node.level - 1
    if ascend:
        if ascend > len(pkg_parts):
            return None  # escapes the source tree; not our edge to police
        pkg_parts = pkg_parts[:-ascend]
    if not pkg_parts:
        return None
    return ".".join(pkg_parts + ([node.module] if node.module else []))


def import_targets(file: Path, node: ast.AST) -> list[str]:
    """Every dotted ``bambu_cli...`` path an import statement can bind.

    A ``from`` import names a base *and* a list of names, and a name can be a
    submodule: ``from bambu_cli import protocols`` binds ``bambu_cli.protocols``
    and ``from bambu_cli.printables import client`` binds the sealed
    ``bambu_cli.printables.client``. Judging the base alone let both sail past
    the checker (the base of the first is the bare package, which owns no
    unit). So yield the base and every ``base.name``; a name that is a plain
    function rather than a module still maps to the same unit as its base, so
    the extra candidates never invent an edge that does not exist.
    """
    if isinstance(node, ast.ImportFrom):
        base = absolute_module(file, node)
        if not base or not base.startswith("bambu_cli"):
            return []
        return [base] + [f"{base}.{alias.name}" for alias in node.names]
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names if alias.name.startswith("bambu_cli")]
    return []


def iter_edges():
    """Yield (src_unit, dst_unit, file, lineno, deferred)."""
    for file in sorted(PKG.rglob("*.py")):
        if "__pycache__" in file.parts:
            continue
        src = source_unit(file)
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))

        # Mark nodes that sit inside a function body: those are deferred imports.
        deferred_nodes: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for inner in ast.walk(node):
                    deferred_nodes.add(id(inner))

        for node in ast.walk(tree):
            seen: set[str] = set()
            for target in import_targets(file, node):
                dst = unit_of(target)
                if dst is None or dst == src or dst in seen:
                    continue
                seen.add(dst)
                yield src, dst, file, node.lineno, id(node) in deferred_nodes


def main() -> int:
    unknown: list[str] = []
    violations: list[tuple[str, str, Path, int, bool, str]] = []
    used_allowances: set[tuple[str, str]] = set()

    for src, dst, file, lineno, deferred in iter_edges():
        if src not in RANKS:
            note = f"unit {src!r} has no rank in scripts/check_layers.py"
            if note not in unknown:
                unknown.append(note)
            continue
        if dst not in RANKS:
            unknown.append(f"{file}:{lineno}: imports unranked unit {dst!r}")
            continue

        src_rank, dst_rank = RANKS[src], RANKS[dst]
        if src_rank > dst_rank:
            continue  # downward — always fine
        if src_rank == dst_rank and src_rank in COHESIVE_RANKS:
            continue

        if (src, dst) in ALLOWED:
            used_allowances.add((src, dst))
            continue

        if src_rank == dst_rank:
            why = f"sibling import at rank {src_rank} (adapters must stay isolated)"
        else:
            why = f"upward import: rank {src_rank} -> rank {dst_rank}"
        violations.append((src, dst, file, lineno, deferred, why))

    for message in unknown:
        print(f"UNRANKED  {message}")

    for src, dst, file, lineno, deferred, why in violations:
        kind = "deferred" if deferred else "module-level"
        rel = file.relative_to(ROOT)
        print(f"VIOLATION {rel}:{lineno}: {src} -> {dst} ({why}, {kind})")

    sealed = sealed_violations()
    for file, lineno, module, why in sealed:
        print(f"SEALED    {file.relative_to(ROOT)}:{lineno}: imports {module} — {why}")

    stale = set(ALLOWED) - used_allowances
    for src, dst in sorted(stale):
        print(f"STALE     allowance {src} -> {dst} is no longer needed; remove it from ALLOWED")

    failures = len(violations) + len(unknown) + len(stale) + len(sealed)
    if failures:
        print(f"\n{failures} layering problem(s). See the rank table in {Path(__file__).name}.")
        return 1

    allowed_note = f" ({len(ALLOWED)} allowlisted debt edge(s))" if ALLOWED else ""
    print(f"Layer boundaries OK{allowed_note}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
