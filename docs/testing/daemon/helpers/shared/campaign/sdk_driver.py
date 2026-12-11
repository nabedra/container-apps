#!/usr/bin/env python3
"""Runs unittest tests like `python -m unittest -v <names>` (same loader, same verbose text on
stderr) and writes one JSON line per test: id, result, reason, seconds.

  sdk_driver.py [--jsonl FILE] [--list] NAME...     NAME is a module, a class or a test id

Start it with the current directory set to the directory the tests are run from (the directory
is put first on sys.path, as `python -m unittest` does). Results: pass, fail (failure or error),
skipped (with its reason), expected-failure, unexpected-success. Standard library only.
"""
from __future__ import annotations

import argparse
import inspect
import json
import linecache
import os
import sys
import time
import unittest


def flatten(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from flatten(t)
        else:
            yield t


def last_line(err) -> str:
    import traceback

    text = "".join(traceback.format_exception_only(err[0], err[1])).strip().splitlines()
    return (text[-1] if text else str(err[1]))[:300]


def xfail_reason(test) -> str:
    """An expectedFailure has no reason string: use the docstring and the comment lines above it."""
    try:
        method = getattr(test, test._testMethodName)
        doc = (inspect.getdoc(method) or "").strip().splitlines()
        lines, start = inspect.getsourcelines(method)
        path = inspect.getsourcefile(method)
        above, i = [], start - 2
        all_lines = linecache.getlines(path)
        while i >= 0 and all_lines[i].strip().startswith("#"):
            above.append(all_lines[i].strip().lstrip("# ").strip())
            i -= 1
        bits = list(reversed(above)) + doc[:1]
        return " ".join(bits)[:400] or "expected failure (no reason in the source)"
    except Exception:  # noqa: BLE001 - the reason is a courtesy
        return "expected failure (reason not found in the source)"


def make_result(jsonl):
    class Rec(unittest.TextTestResult):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.rows: dict[str, dict] = {}
            self._t0: dict[str, float] = {}

        def _set(self, test, result, reason=""):
            tid = test.id()
            cur = self.rows.get(tid)
            if cur and cur["result"] == "fail":
                return  # a failure (also of a sub-test) is not overwritten
            self.rows[tid] = {"id": tid, "result": result, "reason": reason, "seconds": None}
            if not isinstance(test, unittest.TestCase):  # an _ErrorHolder (setUpClass...) never gets stopTest
                self._emit(tid, 0.0)

        def _emit(self, tid, seconds):
            row = self.rows[tid]
            row["seconds"] = round(seconds, 3)
            if jsonl:
                jsonl.write(json.dumps(row) + "\n")
                jsonl.flush()
                os.fsync(jsonl.fileno())

        def startTest(self, test):
            self._t0[test.id()] = time.monotonic()
            super().startTest(test)

        def stopTest(self, test):
            super().stopTest(test)
            tid = test.id()
            if tid in self.rows and self.rows[tid]["seconds"] is None:
                self._emit(tid, time.monotonic() - self._t0.get(tid, time.monotonic()))

        def addSuccess(self, test):
            super().addSuccess(test)
            self._set(test, "pass")

        def addFailure(self, test, err):
            super().addFailure(test, err)
            self._set(test, "fail", last_line(err))

        def addError(self, test, err):
            super().addError(test, err)
            self._set(test, "fail", "error: " + last_line(err))

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            self._set(test, "skipped", reason)

        def addExpectedFailure(self, test, err):
            super().addExpectedFailure(test, err)
            self._set(test, "expected-failure", xfail_reason(test))

        def addUnexpectedSuccess(self, test):
            super().addUnexpectedSuccess(test)
            self._set(test, "unexpected-success", "marked expectedFailure but passed")

        def addSubTest(self, test, subtest, err):
            super().addSubTest(test, subtest, err)
            if err is not None:
                self._set(test, "fail", "subtest: " + last_line(err))

    return Rec


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jsonl")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("names", nargs="+")
    a = ap.parse_args()
    sys.path.insert(0, os.getcwd())
    suite = unittest.defaultTestLoader.loadTestsFromNames(a.names)
    if a.list:
        for t in flatten(suite):
            print(t.id())
        return 0
    print(f"# python {sys.version.split()[0]} ({sys.executable}) cwd={os.getcwd()}", file=sys.stderr, flush=True)
    try:
        import nabedra_container_apps as pkg  # noqa: F401  (after the tests' own support shim ran)
        print(f"# package nabedra_container_apps from {pkg.__file__}", file=sys.stderr, flush=True)
    except Exception as e:  # noqa: BLE001 - informational; the tests import it themselves
        print(f"# package nabedra_container_apps not importable before the tests: {e}", file=sys.stderr, flush=True)
    jsonl = open(a.jsonl, "a", encoding="utf-8") if a.jsonl else None
    runner = unittest.TextTestRunner(verbosity=2, resultclass=make_result(jsonl), stream=sys.stderr)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
