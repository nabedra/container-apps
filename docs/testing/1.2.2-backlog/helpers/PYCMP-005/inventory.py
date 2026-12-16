#!/usr/bin/env python3
"""PYCMP-005: what the old live suite (sdk/python/tests/live) is on 1.2.2, module by module, without repairing it.

    python -I -B inventory.py TESTS_LIVE_DIR      (run in the venv that holds the installed wheel)

For every module: the tests it declares (read from the source), whether the module imports (the real import, the error
as raised), the names it takes from the package root that 1.2.2 no longer has, and the removed interface its text uses.
Nothing is run against the cluster here and nothing is edited.
"""

from __future__ import annotations

import ast
import importlib
import re
import sys
from pathlib import Path

import nabedra_container_apps as nca

REMOVED_NAMES = ["PodSpec", "Cron", "CronRun", "Handler", "Connection", "Credentials", "RegistryInfo", "MachineAutoscaling"]
PATTERNS = {
    "pod_spec= / PodSpec(": r"pod_spec\s*=|PodSpec\(",
    "Cron( / crons": r"\bCron\(|\.crons\b|own_cron|crons\.",
    "/v1 or /v2 path": r"/v[12]/",
    "expected_revision": r"expected_revision",
    "cpu= / memory= (renamed)": r"\bcpu=|\bmemory=",
    "apps.deploy / secrets.rotate (removed)": r"\bapps\.deploy\(|secrets\.rotate|machines\.status|machines\.resources",
}


def main() -> int:
    directory = Path(sys.argv[1]).resolve()
    top = directory.parent.parent
    sys.path.insert(0, str(top))
    modules = sorted(p for p in directory.glob("test_*.py"))
    print(f"package {nca.__file__} version {nca.__version__}")
    print(f"{len(modules)} test modules in {directory.name}")
    grand = 0
    for path in modules:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        tests = [f"{c.name}.{f.name}" for c in tree.body if isinstance(c, ast.ClassDef)
                 for f in c.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name.startswith("test")]
        grand += len(tests)
        wanted: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "nabedra_container_apps" and node.level == 0:
                wanted += [a.name for a in node.names]
        missing_root = sorted(n for n in set(wanted) if not hasattr(nca, n))
        text = path.read_text(encoding="utf-8")
        hits = {label: len(re.findall(pattern, text)) for label, pattern in PATTERNS.items()}
        name = f"tests.live.{path.stem}"
        try:
            importlib.import_module(name)
            result = "imports"
        except BaseException as error:  # noqa: BLE001 - recorded as it is
            result = f"IMPORT ERROR {type(error).__name__}: {error}"
        print(f"\n{path.name}: {len(tests)} tests")
        print(f"  import: {result}")
        print(f"  names of its own `from nabedra_container_apps import` lines that 1.2.2 lacks: {missing_root or 'none'}")
        print("  uses of the removed interface in its text: " + (", ".join(f"{k} x{v}" for k, v in hits.items() if v) or "none"))
        for test in tests:
            print(f"    - {test}")
    removed_present = [n for n in REMOVED_NAMES if hasattr(nca, n)]
    print(f"\ntotal tests declared: {grand}")
    print(f"removed names that the package root still exports: {removed_present or 'none'}")
    support = (directory / "support.py").read_text(encoding="utf-8")
    print("support.py imports from the root: " + ", ".join(sorted(set(re.findall(r"from nabedra_container_apps import ([^\n]+)", support)))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
