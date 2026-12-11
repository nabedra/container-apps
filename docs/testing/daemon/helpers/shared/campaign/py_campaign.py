#!/usr/bin/env python3
"""The Python half of the campaign runner: the SDK suite (one process per test file and
interpreter), the AWS handler suite (pytest), and the rerun of failed tests of either.
Called by run_sdk.sh, run_handler.sh and rerun_failed.sh; read README.md first.

  sdk-run      run sdk/python/tests (not tests/live) once per interpreter
  handler-run  run aws-handler/tests with pytest in the moto virtualenv
  rerun        run each failed or timed-out SDK or handler test once more, alone, as attempt 2
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import campaign_lib as lib  # noqa: E402

PLAN_HEADER = ["suite", "file", "test", "ignored", "reason"]
DRIVER = Path(__file__).resolve().parent / "sdk_driver.py"
DEFAULT_VENV = "/home/dev/nca110/tw-scripts/venv"


def run_process(cmd: list[str], cwd: Path, env: dict, logp: Path, header: str, timeout: int) -> tuple[int | None, bool, float]:
    """Runs cmd with stdout and stderr in logp (header first, footer last). Returns (exit code, timed out, seconds)."""
    logp.parent.mkdir(parents=True, exist_ok=True)
    timed_out = False
    with open(logp, "wb") as lf:
        lf.write(header.encode())
        lf.flush()
        t0 = time.monotonic()
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT,
                             start_new_session=True)
        try:
            rc = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(p.pid, sig)
                except ProcessLookupError:
                    pass
                try:
                    p.wait(timeout=5)
                    break
                except subprocess.TimeoutExpired:
                    pass
            rc = p.wait()
        seconds = time.monotonic() - t0
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    with open(logp, "ab") as lf:
        lf.write(f"\n### nca-campaign exit={rc} timed_out={int(timed_out)} seconds={seconds:.3f} finished={lib.now_iso()}\n".encode())
    return rc, timed_out, seconds


def py_env() -> tuple[dict, list[str]]:
    env = dict(os.environ)
    stripped = lib.strip_env(env)
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # the tests must not dirty the tree with caches
    return env, stripped


def sdk_env(base: dict, settings: dict, full: bool) -> dict:
    """The environment of an SDK test process: the knobs the SDK tests read (NCA_SLOW, NCA_MYPY, NCA_PYTHONS,
    NCA_OLD_PYTHON) are set only from the run's options; --slow is the `full` setting."""
    env = dict(base)
    if full:
        env["NCA_SLOW"] = "1"
    for key, name in (("mypy", "NCA_MYPY"), ("pythons", "NCA_PYTHONS"), ("old_python", "NCA_OLD_PYTHON")):
        if settings.get(key):
            env[name] = settings[key]
    return env


def settings_file(out: Path) -> Path:
    return out / "sdk-settings.json"


def interp_info(py: str) -> str:
    r = subprocess.run([py, "-c", "import platform,sys;print(platform.python_implementation()+' '+platform.python_version())"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"campaign: cannot run interpreter {py}: {r.stderr.strip()}")
    return r.stdout.strip()


def variant_of(info: str) -> str:
    impl, ver = info.split()
    return ver if impl == "CPython" else f"{impl}-{ver}"


def split_id(tid: str) -> tuple[str, str]:
    """`test_apps.Class.method` -> (`test_apps.py`, `Class.method`)."""
    mod, _, rest = tid.partition(".")
    return mod + ".py", rest or mod


def sdk_files(repo: Path) -> list[str]:
    return sorted(p.stem for p in (repo / "sdk" / "python" / "tests").glob("test_*.py"))


def interpreters_file(out: Path) -> Path:
    return out / "interpreters.tsv"


def sdk_plan(out: Path, repo: Path, py: str, env: dict) -> list[str]:
    tests_dir = repo / "sdk" / "python" / "tests"
    rows, ids = [], []
    for mod in sdk_files(repo):
        r = subprocess.run([py, str(DRIVER), "--list", mod], cwd=tests_dir, env=env, capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            sys.exit(f"campaign: listing {mod} failed: {r.stderr[-500:]}")
        for tid in r.stdout.split():
            f, t = split_id(tid)
            rows.append(["sdk", f, t, 0, ""])
            ids.append(tid)
    with lib.locked(out):
        lib.write_tsv_atomic(out / "plan-sdk.tsv", PLAN_HEADER, rows)
    print(f"plan: {len(ids)} SDK tests in {len(sdk_files(repo))} files -> {out / 'plan-sdk.tsv'}")
    return ids


def cmd_sdk_run(a) -> None:
    out, repo = Path(a.out).resolve(), Path(a.repo).resolve()
    commit = lib.commit_label(repo) if not a.list_only else lib.head_commit(repo)
    env, stripped = py_env()
    full = bool(a.slow)
    settings = {"mypy": a.mypy, "pythons": a.pythons, "old_python": a.old_python}
    env = sdk_env(env, settings, full)
    interps = a.python or ["python3"]
    variants = {}
    for py in interps:
        v = variant_of(interp_info(py))
        if v in variants:
            sys.exit(f"campaign: two interpreters are version {v}")
        variants[v] = py
    first_py = next(iter(variants.values()))
    sdk_plan(out, repo, first_py, env)
    if a.list_only:
        return
    plan = lib.read_tsv(out / "plan-sdk.tsv")
    planned_by_file: dict[str, list[str]] = {}
    for r in plan:
        if not a.only or re.search(a.only, r["file"][:-3]):
            planned_by_file.setdefault(r["file"], []).append(r["test"])
    other = {r["commit"] for r in lib.read_rows(out)} - {commit}
    if other:
        sys.exit(f"campaign: results.tsv already holds rows of other commits {sorted(other)}; use a new out-dir")
    done = {(r["file"], r["test"], r.get("variant", "")) for r in lib.read_rows(out)
            if r["suite"] == "sdk" and r["commit"] == commit and r["full"] == str(int(full))}
    settings_file(out).write_text(json.dumps(settings))
    with lib.locked(out):
        with open(interpreters_file(out), "a") as fh:
            for v, py in variants.items():
                fh.write(f"{v}\t{py}\n")
    tests_dir = repo / "sdk" / "python" / "tests"
    lib.update_run_json(out, lambda d: d.setdefault("runs", []).append({
        "suite": "sdk", "started": lib.now_iso(), "full": int(full), "settings": settings, "interpreters": {v: interp_info(p) for v, p in variants.items()},
        "command": a.command_line, "resume": bool(a.resume), "timeout_secs": a.timeout_secs, "env_removed": stripped}))
    counts: dict[str, int] = {}
    for v, py in variants.items():
        for f, tests in planned_by_file.items():
            mod = f[:-3]
            have = [t for t in tests if (f, t, v) in done]
            if have and not a.resume:
                sys.exit(f"campaign: {f} already has rows for interpreter {v} at this commit; use --resume (a test runs once)")
            if len(have) == len(tests):
                continue
            rel = f"logs/sdk/{v}/{mod}.full{int(full)}.log"
            jsonl = out / "logs" / "sdk" / v / f"{mod}.full{int(full)}.jsonl"
            jsonl.parent.mkdir(parents=True, exist_ok=True)
            jsonl.unlink(missing_ok=True)
            cmd = [py, str(DRIVER), "--jsonl", str(jsonl), mod]
            header = (f"### nca-campaign suite=sdk file={f} interpreter={v} attempt=1 full={int(full)} settings={json.dumps(settings)}\n### command: cd {tests_dir} && {' '.join(cmd)}\n"
                      f"### commit: {commit}\n### timeout: {a.timeout_secs}s\n### started: {lib.now_iso()}\n")
            rc, timed_out, secs = run_process(cmd, tests_dir, env, out / rel, header, a.timeout_secs)
            seen = {}
            if jsonl.exists():
                for line in jsonl.read_text().splitlines():
                    if line.strip():
                        j = json.loads(line)
                        seen[j["id"]] = j
            ids = {f"{mod}.{t}": t for t in tests}
            for tid, j in seen.items():
                ff, t = split_id(tid)
                if ff != f:  # a class-level holder, e.g. "setUpClass (test_x.Cls)": keep it, under this file
                    ff, t = f, tid
                if (ff, t, v) in done:
                    continue
                lib.append_row(out, {"suite": "sdk", "file": ff, "test": t, "attempt": 1, "result": j["result"], "seconds": f"{j['seconds']:.3f}",
                                     "full": int(full), "reason": j["reason"], "log": rel, "commit": commit, "variant": v})
                counts[j["result"]] = counts.get(j["result"], 0) + 1
            for tid, t in ids.items():
                if tid in seen or (f, t, v) in done:
                    continue
                res = "timeout" if timed_out else "fail"
                why = f"no result: the process was killed after {a.timeout_secs} s" if timed_out else f"no result reported (exit {rc}; a setUpClass or an import failure?)"
                lib.append_row(out, {"suite": "sdk", "file": f, "test": t, "attempt": 1, "result": res, "seconds": f"{secs:.3f}",
                                     "full": int(full), "reason": why, "log": rel, "commit": commit, "variant": v})
                counts[res] = counts.get(res, 0) + 1
            print(f"[{v}] {f}: {len(seen)} reported, exit {rc}, {secs:.1f}s", flush=True)
    lib.update_run_json(out, lambda d: d["runs"][-1].update({"finished": lib.now_iso(), "counts": counts, "tree_dirty_after": bool(lib.tree_dirty(repo))}))
    print("sdk finished:", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))


# ------------------------------------------------------------------ handler (pytest)


def handler_python(a) -> tuple[str, dict]:
    venv = Path(a.venv)
    py = str(venv / "bin" / "python")
    if not os.access(py, os.X_OK):
        sys.exit(f"campaign: no interpreter at {py} (the moto virtualenv; see --venv)")
    env, _ = py_env()
    if a.pytest_path:
        env["PYTHONPATH"] = a.pytest_path + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    r = subprocess.run([py, "-c", "import pytest, moto, boto3"], capture_output=True, text=True, env=env)
    if r.returncode != 0:
        sys.exit("campaign: the handler needs pytest, moto and boto3 in the virtualenv "
                 f"({r.stderr.strip().splitlines()[-1] if r.stderr.strip() else 'import failed'}). "
                 "Install pytest into it, or pass --pytest-path DIR with a `pip install --target DIR pytest`.")
    return py, env


def junit_rows(path: Path) -> list[dict]:
    rows = []
    for tc in ET.parse(path).getroot().iter("testcase"):
        cls, name = tc.get("classname", ""), tc.get("name", "")
        parts = cls.split(".")
        mod_idx = next((i for i, p in enumerate(parts) if p.startswith("test_")), None)
        if mod_idx is None:
            file, test = (parts[-1] if parts else "") + ".py", name
        else:
            file = parts[mod_idx] + ".py"
            test = ".".join(parts[mod_idx + 1:] + [name])
        result, reason = "pass", ""
        for child in tc:
            tag = child.tag
            msg = (child.get("message") or (child.text or "")).strip().splitlines()
            reason = (msg[0] if msg else "")[:300]
            if tag in ("failure", "error"):
                result = "fail"
                break
            if tag == "skipped":
                if child.get("type") == "pytest.xfail" or "xfail" in (child.get("type") or ""):
                    result = "expected-failure"
                else:
                    result = "skipped"
        rows.append({"file": file, "test": test, "result": result, "reason": reason, "seconds": float(tc.get("time") or 0)})
    return rows


def handler_collect(py: str, env: dict, handler_dir: Path) -> list[dict]:
    r = subprocess.run([py, "-m", "pytest", "tests", "--collect-only", "-q", "-p", "no:cacheprovider"], cwd=handler_dir, env=env,
                       capture_output=True, text=True, timeout=600)
    rows = []
    for line in r.stdout.splitlines():
        m = re.match(r"tests/(\w+\.py)::(.+)$", line.strip())
        if m:
            rows.append({"file": m.group(1), "test": m.group(2).replace("::", "."), "ignored": 0, "reason": ""})
    return rows


def cmd_handler_run(a) -> None:
    out, repo = Path(a.out).resolve(), Path(a.repo).resolve()
    commit = lib.commit_label(repo) if not a.list_only else lib.head_commit(repo)
    py, env = handler_python(a)
    hdir = repo / "aws-handler"
    plan = handler_collect(py, env, hdir)
    with lib.locked(out):
        lib.write_tsv_atomic(out / "plan-handler.tsv", PLAN_HEADER, [["handler", r["file"], r["test"], 0, ""] for r in plan])
    print(f"plan: {len(plan)} handler tests -> {out / 'plan-handler.tsv'}")
    if a.list_only:
        return
    rows_now = lib.read_rows(out)
    if {r["commit"] for r in rows_now} - {commit}:
        sys.exit("campaign: results.tsv already holds rows of another commit; use a new out-dir")
    if any(r["suite"] == "handler" and r["commit"] == commit and r["attempt"] == "1" for r in rows_now):
        sys.exit("campaign: the handler suite already ran at this commit (a test runs once); see rerun_failed.sh")
    rel = "logs/handler/pytest.log"
    junit = out / "logs" / "handler" / "junit.xml"
    junit.parent.mkdir(parents=True, exist_ok=True)
    junit.unlink(missing_ok=True)
    cmd = [py, "-m", "pytest", "tests", "-v", f"--junitxml={junit}", "-p", "no:cacheprovider"]
    header = (f"### nca-campaign suite=handler attempt=1\n### command: cd {hdir} && {' '.join(cmd)}\n### commit: {commit}\n"
              f"### timeout: {a.timeout_secs}s\n### started: {lib.now_iso()}\n")
    lib.update_run_json(out, lambda d: d.setdefault("runs", []).append({
        "suite": "handler", "started": lib.now_iso(), "command": a.command_line, "venv": a.venv, "python": interp_info(py)}))
    rc, timed_out, secs = run_process(cmd, hdir, env, out / rel, header, a.timeout_secs)
    counts: dict[str, int] = {}
    seen = set()
    if junit.exists():
        for r in junit_rows(junit):
            seen.add((r["file"], r["test"]))
            lib.append_row(out, {"suite": "handler", "file": r["file"], "test": r["test"], "attempt": 1, "result": r["result"],
                                 "seconds": f"{r['seconds']:.3f}", "full": 0, "reason": r["reason"], "log": rel, "commit": commit})
            counts[r["result"]] = counts.get(r["result"], 0) + 1
    for r in plan:
        if (r["file"], r["test"]) not in seen:
            res = "timeout" if timed_out else "fail"
            lib.append_row(out, {"suite": "handler", "file": r["file"], "test": r["test"], "attempt": 1, "result": res,
                                 "seconds": f"{secs:.3f}", "full": 0, "log": rel, "commit": commit,
                                 "reason": "no result in junit.xml" + (f" (killed after {a.timeout_secs} s)" if timed_out else f" (exit {rc})")})
            counts[res] = counts.get(res, 0) + 1
    lib.update_run_json(out, lambda d: d["runs"][-1].update({"finished": lib.now_iso(), "exit": rc, "counts": counts,
                                                              "tree_dirty_after": bool(lib.tree_dirty(repo))}))
    print(f"handler finished: exit {rc}, {secs:.1f}s,", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))


# ------------------------------------------------------------------ rerun


def cmd_rerun(a) -> None:
    out, repo = Path(a.out).resolve(), Path(a.repo).resolve()
    commit = lib.commit_label(repo)
    rows = lib.read_rows(out)
    last: dict[tuple, dict] = {}
    for r in rows:
        if r["suite"] in ("sdk", "handler") and r["commit"] == commit:
            k = lib.key_of(r)
            if k not in last or int(r["attempt"]) >= int(last[k]["attempt"]):
                last[k] = r
    failed = [r for r in last.values() if r["result"] in lib.FAILED and (not a.only or re.search(a.only, f"{r['file']}::{r['test']}"))]
    refused = [r for r in failed if int(r["attempt"]) >= 2]
    todo = sorted((r for r in failed if int(r["attempt"]) == 1), key=lambda r: (r["suite"], r.get("variant", ""), r["file"], r["test"]))
    for r in refused:
        print(f"REFUSED  {r['suite']} {r['file']}::{r['test']}: already ran {r['attempt']} times and still {r['result']}; a third attempt is not allowed")
    print(f"rerun (sdk, handler): {len(todo)} failed or timed-out tests, one at a time; {len(refused)} refused", flush=True)
    if not todo:
        sys.exit(4 if refused else 0)
    env, _ = py_env()
    interp = {}
    if interpreters_file(out).exists():
        for line in interpreters_file(out).read_text().splitlines():
            v, _, p = line.partition("\t")
            interp[v] = p
    for r in todo:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", r["test"])
        if r["suite"] == "sdk":
            v, mod = r.get("variant", ""), r["file"][:-3]
            py = interp.get(v)
            if not py:
                print(f"SKIPPED  sdk {r['file']}::{r['test']}: interpreter {v} is not in interpreters.tsv")
                continue
            tests_dir = repo / "sdk" / "python" / "tests"
            rel = f"logs/sdk/{v}/{mod}.{safe}.full{r['full']}.a2.log"
            jsonl = out / "logs" / "sdk" / v / f"{mod}.{safe}.full{r['full']}.a2.jsonl"
            jsonl.unlink(missing_ok=True)
            cmd = [py, str(DRIVER), "--jsonl", str(jsonl), f"{mod}.{r['test']}"]
            cwd = tests_dir
            saved = json.loads(settings_file(out).read_text()) if settings_file(out).exists() else {}
            env = sdk_env(py_env()[0], saved, r["full"] == "1")
        else:
            py, env2 = handler_python(argparse.Namespace(venv=a.venv, pytest_path=a.pytest_path))
            env = env2
            rel = f"logs/handler/{r['file'][:-3]}.{safe}.a2.log"
            jsonl = out / "logs" / "handler" / f"{safe}.a2.xml"
            parts = r["test"].split(".")
            cmd = [py, "-m", "pytest", f"tests/{r['file']}::" + "::".join(parts), "-v", f"--junitxml={jsonl}", "-p", "no:cacheprovider"]
            cwd = repo / "aws-handler"
        header = (f"### nca-campaign suite={r['suite']} file={r['file']} test={r['test']} attempt=2 variant={r.get('variant', '')}\n"
                  f"### command: cd {cwd} && {' '.join(cmd)}\n### commit: {commit}\n### started: {lib.now_iso()}\n")
        rc, timed_out, secs = run_process(cmd, cwd, env, out / rel, header, a.timeout_secs)
        result, reason = ("timeout", f"killed after {a.timeout_secs} s") if timed_out else ("fail", f"no result reported (exit {rc})")
        if jsonl.exists():
            if r["suite"] == "sdk":
                for line in jsonl.read_text().splitlines():
                    j = json.loads(line)
                    result, reason, secs = j["result"], j["reason"], j["seconds"]
            else:
                jr = junit_rows(jsonl)
                if jr:
                    result, reason, secs = jr[0]["result"], jr[0]["reason"], jr[0]["seconds"]
        lib.append_row(out, {"suite": r["suite"], "file": r["file"], "test": r["test"], "attempt": 2, "result": result, "seconds": f"{secs:.3f}",
                             "full": int(r["full"]), "reason": reason, "log": rel, "commit": commit, "variant": r.get("variant", "")})
        print(f"{result.upper():8} {r['suite']} {r['file']}::{r['test']} attempt 2: {secs:.1f}s (attempt 1: {r['result']})", flush=True)
    sys.exit(4 if refused else 0)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--out", required=True)
        p.add_argument("--repo", default=str(lib.REPO))
        p.add_argument("--command-line", default="")
        p.add_argument("--timeout-secs", type=int, default=1800)
        p.add_argument("--heavy-timeout-secs", type=int, default=3600)

    p = sub.add_parser("sdk-run")
    common(p)
    p.add_argument("--python", action="append")
    p.add_argument("--slow", action="store_true", help="NCA_SLOW=1 (the 30 s and 45 s real waits); rows get full=1")
    p.add_argument("--mypy", default="", help="a mypy executable (NCA_MYPY)")
    p.add_argument("--pythons", default="", help="more interpreters for the install checks, os.pathsep separated (NCA_PYTHONS)")
    p.add_argument("--old-python", default="", help="NCA_OLD_PYTHON")
    p.add_argument("--only", default="", help="regular expression on the test file's name without .py")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--list-only", action="store_true")
    p.set_defaults(fn=cmd_sdk_run)
    p = sub.add_parser("handler-run")
    common(p)
    p.add_argument("--venv", default=os.environ.get("NCA_HANDLER_VENV", DEFAULT_VENV))
    p.add_argument("--pytest-path", default=os.environ.get("NCA_PYTEST_PATH", ""))
    p.add_argument("--list-only", action="store_true")
    p.set_defaults(fn=cmd_handler_run)
    p = sub.add_parser("rerun")
    common(p)
    p.add_argument("--only", default="")
    p.add_argument("--venv", default=os.environ.get("NCA_HANDLER_VENV", DEFAULT_VENV))
    p.add_argument("--pytest-path", default=os.environ.get("NCA_PYTEST_PATH", ""))
    p.set_defaults(fn=cmd_rerun)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
