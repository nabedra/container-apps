#!/usr/bin/env python3
"""PYCMP-004: runs the end-to-end script of PYCMP-005 (e2e.py, unchanged) and then records sys.modules, in one process.

    python -I -B -X utf8 insuite.py --e2e PATH/e2e.py --out E2E.json --modules MODULES.json --log LOG
                                    [--redirect HOST:PORT=HOST:PORT] [--selftest-only]

Runs inside the venv under test. Order of events, all in this one process:

  1. SNAP0: the names in sys.modules before anything of the SDK or the suite is imported (what the interpreter and the
     .pth files of the venv loaded at start-up).
  2. A self-test of the classifier below on a made-up sys.modules (it must flag `requests`; it must not flag the
     rest). The run stops with exit 4 when the self-test is wrong.
  3. Optional: --redirect makes `socket.socket.connect`/`connect_ex` to the first address connect to the second one. The
     TLS layer, the server name that is verified and the SDK are not touched; only the TCP destination changes (used on
     Windows, where the cluster's address is not routable; see EXPECTATIONS.txt, W1).
  4. e2e.py is loaded from its path as the module `e2e` (the suite's own module) and its main() runs with
     `--out E2E.json`. Its exit code is this script's exit code (3 when the module cannot even be imported).
  5. The recorder: every name in sys.modules is classified (rules below) and written to MODULES.json. Also a static
     scan of every import statement of every .py of the installed package, in every function body too.

Classes of a name in sys.modules (fixed before the first run):
  package   `nabedra_container_apps` or a submodule of it, with its file under the package directory that
            importlib.metadata reports for the installed distribution
  stdlib    the part before the first dot is in sys.stdlib_module_names (built-in and frozen modules too: their names
            are in that set, e.g. `sys`, `_frozen_importlib`, `nt`), and the module has no file under the venv
  main      `__main__` (this script)
  suite     `e2e` (the suite's own module, loaded by step 4)
  other     everything else. Reported with its file and whether it was already in SNAP0.
The sentence "every module is from the package or in sys.stdlib_module_names" holds when `other` has no member that is
absent from SNAP0 and no `package` or `stdlib` name is wrong (file outside the package, or a stdlib name in the venv).
The `other` names that were already in SNAP0 are listed by name in any case.
The key is read from NCA_API_KEY; every line of the log is filtered so that no part of it is written.
"""

from __future__ import annotations

import sys

SNAP0 = frozenset(sys.modules)

import argparse
import ast
import importlib.metadata
import importlib.util
import io
import json
import os
import socket
import traceback
from pathlib import Path

PKG = "nabedra_container_apps"
SUITE = "e2e"


class Filter(io.TextIOBase):
    """Writes to FILE, replacing every secret and every masked path. Utf-8, "\\n" line ends, flushed at each write."""

    def __init__(self, path: str, secrets: list[str], masks: list[tuple[str, str]]) -> None:
        self._f = open(path, "w", encoding="utf-8", newline="\n")
        self._secrets = sorted({s for s in secrets if s}, key=len, reverse=True)
        self._masks = sorted(masks, key=lambda m: len(m[0]), reverse=True)

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        for secret in self._secrets:
            text = text.replace(secret, "<redacted>")
        for old, new in self._masks:
            text = text.replace(old, new)
        self._f.write(text)
        self._f.flush()
        return len(text)

    def flush(self) -> None:
        self._f.flush()


def secrets_from_env() -> list[str]:
    value = os.environ.get("NCA_API_KEY", "").strip()
    out = [value] if value else []
    out += [part for part in value.split(".") if len(part) >= 16]
    return out


def masks_from_env() -> list[tuple[str, str]]:
    """PYCMP4_MASK="old=new;old2=new2": each old text is replaced by new, also with / and doubled \\ separators."""
    out: list[tuple[str, str]] = []
    for item in os.environ.get("PYCMP4_MASK", "").split(";"):
        if "=" not in item:
            continue
        old, new = item.split("=", 1)
        if not old:
            continue
        for form in {old, old.replace("\\", "/"), old.replace("\\", "\\\\")}:
            out.append((form, new))
    return out


def classify(modules: dict, snap0: frozenset, package_dir: Path | None, venv: Path) -> dict:
    stdlib = sys.stdlib_module_names
    result: dict = {"package": [], "stdlib": [], "main": [], "suite": [], "other": [], "problems": []}
    for name in sorted(modules):
        module = modules[name]
        file = getattr(module, "__file__", None) if module is not None else None
        top = name.split(".")[0]
        if name == "__main__":
            result["main"].append(name)
        elif name == SUITE:
            result["suite"].append(name)
        elif top == PKG:
            result["package"].append(name)
            if package_dir is None or file is None or not Path(file).resolve().is_relative_to(package_dir):
                result["problems"].append(f"{name}: package name but file {file}")
        elif top in stdlib:
            result["stdlib"].append(name)
            if file is not None and "site-packages" in Path(file).parts:
                result["problems"].append(f"{name}: stdlib name but file {file}")
            elif file is not None and venv != Path(sys.base_prefix).resolve() and Path(file).resolve().is_relative_to(venv):
                result["problems"].append(f"{name}: stdlib name but file {file}")
        else:
            spec = getattr(module, "__spec__", None)
            result["other"].append({"name": name, "file": str(file), "origin": getattr(spec, "origin", None),
                                    "in_snap0": name in snap0})
    return result


def selftest() -> dict:
    class M:
        def __init__(self, file=None):
            self.__file__ = file

    fake = {"os": M("/x/lib/os.py"), "os.path": M("/x/lib/posixpath.py"), "encodings.utf_8": M(), "sys": M(), "__main__": M(),
            "e2e": M(), "nabedra_container_apps": M("/p/nabedra_container_apps/__init__.py"),
            "nabedra_container_apps.errors": M("/p/nabedra_container_apps/errors.py"), "_frozen_importlib": M(), "nt": M(),
            "requests": M("/v/site-packages/requests/__init__.py"), "requests.adapters": M(), "urllib3": M(), "numpy": M()}
    got = classify(fake, frozenset(), Path("/p/nabedra_container_apps").resolve(), Path("/v").resolve())
    other = sorted(o["name"] for o in got["other"])
    ok = other == ["numpy", "requests", "requests.adapters", "urllib3"] and not got["problems"] \
        and got["package"] == ["nabedra_container_apps", "nabedra_container_apps.errors"] and got["main"] == ["__main__"] \
        and got["suite"] == ["e2e"] and len(got["stdlib"]) == 6
    return {"ok": ok, "flagged": other, "stdlib": got["stdlib"]}


def static_scan(package_dir: Path) -> dict:
    """Every import in every .py of the package, at any depth (function bodies, try blocks, TYPE_CHECKING blocks)."""
    names: dict[str, list[str]] = {}
    dynamic: list[str] = []
    for path in sorted(package_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(package_dir).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    names.setdefault(alias.name.split(".")[0], []).append(f"{rel}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.setdefault(node.module.split(".")[0], []).append(f"{rel}:{node.lineno}")
            elif isinstance(node, ast.Call):
                f = node.func
                called = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
                if called in ("__import__", "import_module"):
                    dynamic.append(f"{rel}:{node.lineno}")
    outside = {n: where for n, where in names.items() if n not in sys.stdlib_module_names and n != PKG and n != "__future__"}
    return {"files": len(list(package_dir.rglob("*.py"))), "top_level_names": sorted(names),
            "outside_stdlib": outside, "dynamic_imports": dynamic}


def install_redirect(spec: str) -> dict:
    """spec = "H:P=H2:P2". Returns a counter dict."""
    left, right = spec.split("=")
    (src_host, src_port), (dst_host, dst_port) = (left.rsplit(":", 1), right.rsplit(":", 1))
    source, target = (src_host, int(src_port)), (dst_host, int(dst_port))
    count = {"redirected_connects": 0}
    original_ex, original = socket.socket.connect_ex, socket.socket.connect

    def route(address):
        if isinstance(address, tuple) and tuple(address[:2]) == source:
            count["redirected_connects"] += 1
            return target
        return address

    socket.socket.connect_ex = lambda self, address: original_ex(self, route(address))  # type: ignore[method-assign]
    socket.socket.connect = lambda self, address: original(self, route(address))  # type: ignore[method-assign]
    return count


def run_subset(module, ids: list[str], out: str) -> int:
    """W3: the checks of e2e.py that need no cluster, called one by one, then one status() attempt as e2e.py's conn() makes it.
    The checks are the suite's own functions, unchanged; only the driver differs. The outcome of the attempt is recorded, not judged."""
    wanted = module.instrument()
    functions = {f.__name__.upper(): f for f in module.STEPS}
    print(f"SUBSET {ids} of {len(module.PLAN)} checks; {len(wanted)} public calls wrapped")
    tokens: dict[str, str] = {}
    failed: dict[str, str] = {}
    for cid in ids:
        try:
            tokens[cid] = functions[cid]() or ""
            print(f"CHECK {cid} PASS {tokens[cid]}", flush=True)
        except BaseException as error:  # noqa: BLE001
            failed[cid] = f"{type(error).__name__}: {error}"[:300]
            print(f"CHECK {cid} FAIL {failed[cid]}", flush=True)
    attempt: dict = {}
    try:
        with module.conn() as cluster:
            attempt["status"] = "ok"
            attempt["machine_count"] = cluster.status().machine_count
    except BaseException as error:  # noqa: BLE001
        attempt = {"status": "raised", "type": type(error).__name__, "message": str(error)[:300]}
    print("ATTEMPT status(): " + json.dumps(attempt, sort_keys=True))
    summary = {"python": sys.version.split()[0], "mode": "offline-subset", "plan": len(ids), "passed": len(tokens), "ids_passed": sorted(tokens),
               "tokens": tokens, "failed": failed, "not_run": [], "attempt": attempt}
    Path(out).write_text(json.dumps(summary, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print("SUMMARY " + json.dumps({k: summary[k] for k in ("python", "mode", "plan", "passed", "failed", "attempt")}, sort_keys=True))
    return 0 if len(tokens) == len(ids) else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--e2e", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--modules", required=True)
    parser.add_argument("--log", required=True)
    parser.add_argument("--redirect")
    parser.add_argument("--label", default="")
    parser.add_argument("--only", help="offline subset (EXPECTATIONS.txt, W3): run only these checks of e2e.py (E00,E01,...), then one status() attempt")
    args = parser.parse_args()

    log = Filter(args.log, secrets_from_env(), masks_from_env())
    sys.stdout = sys.stderr = log  # type: ignore[assignment]
    report: dict = {"label": args.label, "python": sys.version.split()[0], "platform": sys.platform,
                    "executable_in_venv": Path(sys.executable).resolve().is_relative_to(Path(sys.prefix).resolve()),
                    "snap0": sorted(SNAP0)}
    check = selftest()
    report["classifier_selftest"] = check
    print(f"CLASSIFIER selftest ok={check['ok']} flagged={check['flagged']}")
    if not check["ok"]:
        Path(args.modules).write_text(json.dumps(report, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        return 4
    counter = install_redirect(args.redirect) if args.redirect else None
    report["redirect"] = args.redirect or None

    rc = 3
    module = None
    try:
        spec = importlib.util.spec_from_file_location(SUITE, args.e2e)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[SUITE] = module
        spec.loader.exec_module(module)
        report["suite_loaded"] = True
        if args.only:
            rc = run_subset(module, args.only.split(","), args.out)
        else:
            sys.argv = [args.e2e, "--out", args.out]
            rc = module.main()
    except BaseException:  # noqa: BLE001
        report["suite_loaded"] = module is not None and hasattr(module, "main")
        traceback.print_exc()
        rc = 3
    report["suite_exit_code"] = rc

    package_dir = None
    try:
        dist = importlib.metadata.distribution("nabedra-container-apps")
        package_dir = Path(dist.locate_file(PKG)).resolve()
        report["package_dir"] = str(package_dir)
    except Exception as error:  # noqa: BLE001
        report["package_dir_error"] = repr(error)
    got = classify(dict(sys.modules), SNAP0, package_dir, Path(sys.prefix).resolve())
    report["counts"] = {k: len(v) for k, v in got.items()}
    report["modules"] = {"package": got["package"], "stdlib": got["stdlib"], "main": got["main"], "suite": got["suite"]}
    report["other"] = got["other"]
    report["problems"] = got["problems"]
    report["other_after_snap0"] = [o["name"] for o in got["other"] if not o["in_snap0"]]
    report["other_in_snap0"] = [o["name"] for o in got["other"] if o["in_snap0"]]
    report["modules_loaded_total"] = len(sys.modules)
    report["builtin_or_frozen"] = sorted(n for n, m in sys.modules.items()
                                         if getattr(getattr(m, "__spec__", None), "origin", None) in ("built-in", "frozen"))
    report["recorder_holds"] = report.get("suite_loaded", False) and not report["other_after_snap0"] and not got["problems"]
    if package_dir is not None:
        report["static_scan"] = static_scan(package_dir)
    if counter is not None:
        report["redirect_counter"] = counter
    print("RECORDER " + json.dumps({"loaded": len(sys.modules), **report["counts"], "other_after_snap0": report["other_after_snap0"],
                                    "other_in_snap0": report["other_in_snap0"], "holds": report["recorder_holds"]}, sort_keys=True))
    if "static_scan" in report:
        print("STATIC " + json.dumps({"files": report["static_scan"]["files"], "outside_stdlib": report["static_scan"]["outside_stdlib"],
                                      "dynamic_imports": report["static_scan"]["dynamic_imports"]}, sort_keys=True))
    Path(args.modules).write_text(json.dumps(report, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
