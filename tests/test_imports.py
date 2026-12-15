# tests/test_imports.py
"""Tests for the package's import structure."""

import ast
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

import pytest

import rbc

PACKAGE_DIR = Path(rbc.__file__).parent


def test_no_import_cycles() -> None:
    """Failure path: modules importing each other at the top fail when one goes first."""
    modules: dict[str, Path] = {}  # e.g. 'rbc.energy.utils.processing' → its file
    for path in PACKAGE_DIR.rglob("*.py"):
        parts = path.relative_to(PACKAGE_DIR.parent).with_suffix("").parts
        modules[".".join(parts).removesuffix(".__init__")] = path

    graph: dict[str, set[str]] = {}
    for module, path in modules.items():
        graph[module] = set()
        for node in ast.parse(path.read_text()).body:  # top level: runs on import
            if isinstance(node, ast.ImportFrom) and str(node.module).startswith("rbc"):
                names = [f"{node.module}.{alias.name}" for alias in node.names]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            for name in names:
                while name and name not in modules:  # 'rbc.x.CONST' → 'rbc.x'
                    name = name.rpartition(".")[0]
                if name and name != module:
                    graph[module].add(name)

    try:
        TopologicalSorter(graph).prepare()
    except CycleError as e:
        pytest.fail(f"Import cycle: {' → '.join(e.args[1])}")
