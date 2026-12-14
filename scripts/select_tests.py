#!/usr/bin/env python3
"""Select the minimal set of pytest files affected by a git diff.

Used by `.github/workflows/ci.yml` to avoid running all 4,000+ tests (and
cross-OS runners) on focused PRs while guaranteeing zero loss of signal:
- Core/shared modules, build config, test harnesses, or deleted test files
  fall back to ``mode=full`` (with full coverage verification).
- Docs-only changes run only ``test_docs_consistency.py`` and
  ``test_docs_links.py`` (``mode=docs``).
- Otherwise, a static AST + ``@patch`` string-target reverse dependency graph
  selects every test file that imports or patches a changed module or any of
  its transitive dependents (stopping at lazy dispatch / facade seams).
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATCH_RE = re.compile(r"bambu_cli(?:\.[A-Za-z_][A-Za-z0-9_]*)+")

IGNORED_EXACT = {
    ".github/PULL_REQUEST_TEMPLATE.md",
}
IGNORED_PREFIXES = (
    "docs/plan/",
    ".github/ISSUE_TEMPLATE/",
)

CORE_FULL = {
    "pyproject.toml",
    "uv.lock",
    "tests/conftest.py",
    "tests/bambu_test_base.py",
    ".github/workflows/ci.yml",
    "scripts/select_tests.py",
    "bambu_cli/constants.py",
    "bambu_cli/errors.py",
    "bambu_cli/context.py",
    "bambu_cli/config.py",
    "bambu_cli/utils.py",
    "bambu_cli/logging_utils.py",
    "bambu_cli/jsonio.py",
    "bambu_cli/cli.py",
    "bambu_cli/cliparse.py",
    "bambu_cli/printer.py",
}

TUI_SHARED = {
    "bambu_cli/tui/app.py",
    "bambu_cli/tui/theme.py",
    "bambu_cli/tui/deps.py",
    "bambu_cli/tui/form_focus.py",
    "bambu_cli/tui/services.py",
}

CROSS_OS_EXACT = {
    "bambu_cli/bambu.py",
    "bambu_cli/config.py",
    "bambu_cli/paths.py",
    "bambu_cli/fsutil.py",
    "bambu_cli/job/support.py",
    "bambu_cli/netsafety.py",
    "bambu_cli/operation.py",
    "bambu_cli/ziputil.py",
    "bambu_cli/setup_cmd/common.py",
    "bambu_cli/setup_cmd/preflight.py",
    "bambu_cli/protocols/camera.py",
    "scripts/clean_artifacts.py",
    "pyproject.toml",
    "uv.lock",
    "MANIFEST.in",
    ".github/workflows/ci.yml",
    "tests/test_platform_paths.py",
    "tests/test_path_expansion_security.py",
    "tests/test_clean_artifacts.py",
    "tests/test_operation_progress_cancel.py",
}

PACKAGING_FILES = {
    "pyproject.toml",
    "MANIFEST.in",
    ".gitignore",
    "LICENSE",
    "README.md",
    "AGENTS.md",
    "docs/manual.md",
    "bambu_cli/constants.py",
    "tests/package_contents_smoke.py",
    "tests/release_readiness_smoke.py",
}

# Lazy dispatchers, facade barrels, and injected TUI seams: changing one leaf
# behind a barrel/dispatcher must not fan out to every sibling command/screen.
BARRIER_MODS = {
    "bambu_cli",
    "bambu_cli.bambu",
    "bambu_cli.cli",
    "bambu_cli.commands",
    "bambu_cli.contracts",
    "bambu_cli.interactive.core",
    "bambu_cli.mesh",
    "bambu_cli.tui",
    "bambu_cli.tui.app",
    "bambu_cli.tui.services",
    "bambu_cli.slicer",
    "bambu_cli.download",
    "bambu_cli.setup_cmd",
    "bambu_cli.job",
}

DOCS_TESTS = [
    "tests/test_docs_consistency.py",
    "tests/test_docs_links.py",
]

ALWAYS_AFFECTED_TESTS = {
    "tests/test_production_purity.py",
    "tests/test_check_layers.py",
}

SCRIPT_TO_TESTS = {
    "scripts/check_layers.py": ["tests/test_check_layers.py"],
    "scripts/clean_artifacts.py": ["tests/test_clean_artifacts.py"],
    "scripts/gen_schemas.py": ["tests/contracts/test_schema_validation.py"],
    "scripts/cli_help_smoke.py": ["tests/test_cli.py", "tests/test_cli_entry.py"],
    "scripts/syntax_smoke.py": ["tests/test_production_purity.py"],
    "scripts/bambu.py": ["tests/test_cli_entry.py"],
}


def _parse_refs(path: Path, root: Path) -> set[str]:
    text = path.read_text(encoding="utf-8", errors="ignore")
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set(PATCH_RE.findall(text))
    mods: set[str] = set()
    rel = path.relative_to(root).with_suffix("")
    pkg_parts = list(rel.parts[:-1])
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                prefix = ".".join(base + ([node.module] if node.module else []))
                for alias in node.names:
                    mods.add(prefix if alias.name == "*" else f"{prefix}.{alias.name}")
            elif node.module:
                for alias in node.names:
                    mods.add(node.module if alias.name == "*" else f"{node.module}.{alias.name}")
    mods.update(PATCH_RE.findall(text))
    return mods


def _build_graph(root: Path) -> tuple[dict[str, str], dict[str, set[str]], list[str], dict[str, set[str]]]:
    mod_to_file: dict[str, str] = {}
    file_to_mod: dict[str, str] = {}
    for p in sorted((root / "bambu_cli").rglob("*.py")):
        rel = p.relative_to(root).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        mod = ".".join(parts)
        rel_posix = p.relative_to(root).as_posix()
        mod_to_file[mod] = rel_posix
        file_to_mod[rel_posix] = mod

    def resolve_mod(ref: str) -> str | None:
        parts = ref.split(".")
        for i in range(len(parts), 0, -1):
            cand = ".".join(parts[:i])
            if cand in mod_to_file:
                return cand
        return None

    rev: dict[str, set[str]] = defaultdict(set)
    for rel_path, mod in file_to_mod.items():
        if mod in BARRIER_MODS:
            continue
        for ref in _parse_refs(root / rel_path, root):
            target = resolve_mod(ref)
            if target and target != mod and target != "bambu_cli":
                # Keep TUI screens decoupled from non-TUI reverse propagation;
                # TUI tests that directly import mesh/etc. still match via test_refs.
                if mod.startswith("bambu_cli.tui.screens.") and not target.startswith("bambu_cli.tui."):
                    continue
                rev[target].add(mod)

    test_files = sorted(
        p.relative_to(root).as_posix()
        for p in (root / "tests").rglob("test_*.py")
        if p.is_file()
    )
    test_refs: dict[str, set[str]] = defaultdict(set)
    for tf in test_files:
        for ref in _parse_refs(root / tf, root):
            if ref.startswith("bambu_cli"):
                target = resolve_mod(ref)
                if target and target != "bambu_cli":
                    test_refs[tf].add(target)

    return file_to_mod, rev, test_files, test_refs


def _is_ignored(path: str) -> bool:
    return path in IGNORED_EXACT or path.startswith(IGNORED_PREFIXES)


def _is_doc_file(path: str) -> bool:
    if path.startswith("docs/") and not path.startswith("docs/schemas/"):
        return True
    return path.endswith(".md") or path in {"LICENSE", ".gitignore"}


def classify_changes(
    changed_files: list[str],
    deleted_files: list[str] | None = None,
    root: Path = ROOT,
) -> dict[str, object]:
    deleted = set(deleted_files or [])
    files = sorted({f.strip() for f in changed_files if f.strip()})

    if not files:
        return {
            "mode": "full",
            "code_changed": True,
            "deps_changed": True,
            "packaging_changed": True,
            "cross_os_changed": True,
            "test_files": [],
            "test_count": 0,
        }

    if all(_is_ignored(f) for f in files):
        return {
            "mode": "skip",
            "code_changed": False,
            "deps_changed": False,
            "packaging_changed": False,
            "cross_os_changed": False,
            "test_files": [],
            "test_count": 0,
        }

    packaging_changed = any(
        f in PACKAGING_FILES or (f.startswith("bambu_cli/tui/") and f.endswith(".tcss"))
        for f in files
    )
    deps_changed = any(f in {"pyproject.toml", "uv.lock"} for f in files)
    cross_os_changed = any(f in CROSS_OS_EXACT or f.startswith("bambu_cli/slicer/") for f in files)

    if all(_is_doc_file(f) or _is_ignored(f) for f in files):
        docs_tests = [t for t in DOCS_TESTS if (root / t).is_file()]
        return {
            "mode": "docs",
            "code_changed": False,
            "deps_changed": False,
            "packaging_changed": packaging_changed,
            "cross_os_changed": False,
            "test_files": docs_tests,
            "test_count": len(docs_tests),
        }

    deleted_tests = any(Path(f).name.startswith("test_") and f.endswith(".py") for f in deleted)
    if deleted_tests or any(f in CORE_FULL for f in files):
        return {
            "mode": "full",
            "code_changed": True,
            "deps_changed": deps_changed,
            "packaging_changed": packaging_changed,
            "cross_os_changed": cross_os_changed,
            "test_files": [],
            "test_count": 0,
        }

    file_to_mod, rev, all_tests, test_refs = _build_graph(root)
    all_tests_set = set(all_tests)

    dirty: set[str] = set()
    queue: list[str] = []
    selected: set[str] = {t for t in ALWAYS_AFFECTED_TESTS if t in all_tests_set}

    for f in files:
        if f in file_to_mod:
            mod = file_to_mod[f]
            dirty.add(mod)
            queue.append(mod)
        elif f in all_tests_set:
            selected.add(f)
        elif f in SCRIPT_TO_TESTS:
            for t in SCRIPT_TO_TESTS[f]:
                if t in all_tests_set:
                    selected.add(t)

    while queue:
        cur = queue.pop()
        for parent in rev.get(cur, ()):
            if parent not in dirty:
                dirty.add(parent)
                queue.append(parent)

    for tf, refs in test_refs.items():
        if refs & dirty:
            selected.add(tf)

    if any(f in TUI_SHARED or (f.startswith("bambu_cli/tui/") and f.endswith(".tcss")) for f in files):
        selected.update(tf for tf in all_tests if Path(tf).name.startswith("test_tui"))

    if any(m.startswith("bambu_cli.contracts") for m in dirty) or any(f.startswith("docs/schemas/") for f in files):
        selected.update(tf for tf in all_tests if "contract" in tf or "schema" in tf)

    # Doc changes alongside code should still run doc consistency tests.
    if any(_is_doc_file(f) for f in files):
        selected.update(t for t in DOCS_TESTS if t in all_tests_set)

    # If >75% of test files are affected (or none), run the full suite with coverage.
    if not selected or (all_tests and len(selected) > int(0.75 * len(all_tests))):
        return {
            "mode": "full",
            "code_changed": True,
            "deps_changed": deps_changed,
            "packaging_changed": packaging_changed,
            "cross_os_changed": cross_os_changed,
            "test_files": [],
            "test_count": 0,
        }

    ordered = sorted(selected)
    return {
        "mode": "affected",
        "code_changed": True,
        "deps_changed": deps_changed,
        "packaging_changed": packaging_changed,
        "cross_os_changed": cross_os_changed,
        "test_files": ordered,
        "test_count": len(ordered),
    }


def _git_diff_names(base: str, head: str, extra_args: list[str] | None = None) -> list[str] | None:
    cmd_base = ["git", "diff", "--name-only", *(extra_args or [])]
    for rev_range in (f"{base}...{head}", f"{base}..{head}"):
        proc = subprocess.run([*cmd_base, rev_range], cwd=ROOT, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="Base commit/ref for git diff")
    parser.add_argument("--head", default="HEAD", help="Head commit/ref for git diff (default: HEAD)")
    parser.add_argument("--files", nargs="*", help="Explicit changed file paths (skips git diff)")
    parser.add_argument("--github-output", help="Path to $GITHUB_OUTPUT to append outputs")
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    args = parser.parse_args(argv)

    deleted_files: list[str] = []
    if args.files is not None:
        changed_files = list(args.files)
    elif args.base:
        diffed = _git_diff_names(args.base, args.head)
        if diffed is None:
            changed_files = []
        else:
            changed_files = diffed
            deleted_files = _git_diff_names(args.base, args.head, ["--diff-filter=D"]) or []
    else:
        changed_files = []

    result = classify_changes(changed_files, deleted_files=deleted_files, root=ROOT)

    if args.github_output:
        lines = [
            f"mode={result['mode']}",
            f"code_changed={'true' if result['code_changed'] else 'false'}",
            f"deps_changed={'true' if result['deps_changed'] else 'false'}",
            f"packaging_changed={'true' if result['packaging_changed'] else 'false'}",
            f"cross_os_changed={'true' if result['cross_os_changed'] else 'false'}",
            f"test_files={' '.join(result['test_files'])}",
            f"test_count={result['test_count']}",
        ]
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    if args.json or not args.github_output:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
