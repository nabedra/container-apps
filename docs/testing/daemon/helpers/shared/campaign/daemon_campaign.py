#!/usr/bin/env python3
"""The daemon half of the campaign runner: plan, run and rerun. Called by run_daemon.sh and
rerun_failed.sh; read README.md first.

  plan         parse cargo's JSON build messages, list the tests of every binary, write plan-daemon.tsv
  plan-status  exit 0 when plan-daemon.tsv was built at HEAD and its binaries are unchanged
  run          run every test of the plan in its own process (N at a time), one results.tsv row each
  rerun        run each failed or timed-out test once more, alone, as attempt 2

It never calls cargo: the binaries are run directly.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import campaign_lib as lib  # noqa: E402

PLAN = "plan-daemon.tsv"
PLAN_HEADER = ["suite", "file", "test", "ignored", "reason", "binary", "crate", "size", "mtime_ns"]
DEFAULT_TIMEOUT = 1800
DEFAULT_HEAVY_TIMEOUT = 3600
PART_RE = re.compile(r"_part_[a-z]$")


# ------------------------------------------------------------------ environment of a test process


def package_env(daemon: Path) -> dict:
    """The CARGO_PKG_* variables cargo sets for a package, from daemon/Cargo.toml."""
    pkg = tomllib.loads((daemon / "Cargo.toml").read_text())["package"]
    version = pkg["version"]
    core, _, pre = version.partition("-")
    major, minor, patch = (core.split(".") + ["0", "0"])[:3]
    return {
        "CARGO_PKG_NAME": pkg["name"],
        "CARGO_PKG_VERSION": version,
        "CARGO_PKG_VERSION_MAJOR": major,
        "CARGO_PKG_VERSION_MINOR": minor,
        "CARGO_PKG_VERSION_PATCH": patch,
        "CARGO_PKG_VERSION_PRE": pre,
        "CARGO_PKG_AUTHORS": ":".join(pkg.get("authors", [])),
        "CARGO_PKG_DESCRIPTION": pkg.get("description", ""),
        "CARGO_PKG_HOMEPAGE": pkg.get("homepage", ""),
        "CARGO_PKG_REPOSITORY": pkg.get("repository", ""),
        "CARGO_PKG_LICENSE": pkg.get("license", ""),
        "CARGO_PKG_LICENSE_FILE": pkg.get("license-file", ""),
        "CARGO_PKG_RUST_VERSION": pkg.get("rust-version", ""),
        "CARGO_PKG_README": pkg.get("readme", ""),
    }


_SYSROOT: list[str] = []


def sysroot() -> str:
    if not _SYSROOT:
        _SYSROOT.append(lib.tool_version("rustc", "--print", "sysroot"))
    return _SYSROOT[0]


def ld_library_path(binary: Path, native_dirs: list[str]) -> str:
    """cargo's LD_LIBRARY_PATH for a test: the native build-script outputs, target/debug, target/debug/deps,
    the toolchain's rustlib and lib directories."""
    sr = sysroot()
    parts = sorted(native_dirs) + [str(binary.parent.parent), str(binary.parent)]
    if sr:
        parts += [str(p) for p in sorted(Path(sr, "lib", "rustlib").glob("*/lib"))] + [f"{sr}/lib"]
    return ":".join(parts)


def test_env(daemon: Path, binary: Path, bin_exe: str, native_dirs: list[str], full: bool) -> tuple[dict, list[str]]:
    """What `cargo test` gives a test binary (established with a cargo runner; see README), minus
    the knob variables, plus NCA_FULL when --full. Not copied: CARGO_HOME, CARGO_BUILD_JOBS,
    CARGO_INCREMENTAL, CARGO_PROFILE_* and RUSTUP_* (build settings the tests never read)."""
    env = dict(os.environ)
    stripped = lib.strip_env(env)
    env.update(package_env(daemon))
    env["CARGO_MANIFEST_DIR"] = str(daemon)
    env["CARGO_MANIFEST_PATH"] = str(daemon / "Cargo.toml")
    if sysroot():
        env["CARGO"] = f"{sysroot()}/bin/cargo"
    if bin_exe:
        env["CARGO_BIN_EXE_nca"] = bin_exe
    env["LD_LIBRARY_PATH"] = ld_library_path(binary, native_dirs)
    if full:
        env["NCA_FULL"] = "1"
    return env, stripped


# ------------------------------------------------------------------ plan


def parse_build(build_json: Path) -> tuple[dict, str, list[str]]:
    """{executable: (file, crate, src_path, kinds)} of the test harnesses, the path of the nca binary and
    the native library directories of the build scripts."""
    exes: dict[str, tuple] = {}
    bin_exe = ""
    native: list[str] = []
    for line in build_json.read_text(errors="replace").splitlines():
        if not line.startswith("{"):
            continue
        try:
            m = json.loads(line)
        except json.JSONDecodeError:
            continue
        if m.get("reason") == "build-script-executed" and m.get("linked_paths"):
            native.append(m["out_dir"])
        if m.get("reason") != "compiler-artifact" or not m.get("executable"):
            continue
        tgt, kinds = m["target"], m["target"]["kind"]
        if not (m.get("profile") or {}).get("test"):
            if "bin" in kinds and tgt["name"] == "nca":
                bin_exe = m["executable"]
            continue
        if "test" in kinds:
            file = tgt["name"]
        elif any(k in kinds for k in ("lib", "rlib", "cdylib", "dylib", "proc-macro")):
            file = "lib"
        else:
            file = "bin-" + tgt["name"]
        exes[m["executable"]] = (file, tgt["name"], tgt["src_path"], kinds)
    return exes, bin_exe, native


def list_tests(binary: str, daemon: Path, env: dict, ignored: bool) -> list[str]:
    cmd = [binary, "--list", "--format", "terse"] + (["--ignored"] if ignored else [])
    r = subprocess.run(cmd, cwd=daemon, env=env, capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        sys.exit(f"campaign: {' '.join(cmd)} failed ({r.returncode}): {r.stderr[-500:]}")
    return [l[: -len(": test")] for l in r.stdout.splitlines() if l.endswith(": test")]


def sources_for(kinds, src_path: str, daemon: Path) -> list[Path]:
    if "test" in kinds:
        return [Path(src_path)] + sorted((daemon / "tests" / "support").glob("*.rs")) + sorted((daemon / "tests").glob("support/**/*.rs"))
    return sorted((daemon / "src").rglob("*.rs"))


def cmd_plan(a) -> None:
    out, repo = Path(a.out).resolve(), Path(a.repo).resolve()
    daemon = repo / "daemon"
    exes, bin_exe, native = parse_build(Path(a.build_json))
    if not exes:
        sys.exit("campaign: the build messages name no test binary")
    rows, scan_cache = [], {}

    def listing(item):
        exe, (file, crate, src, kinds) = item
        env, _ = test_env(daemon, Path(exe), bin_exe, native, False)
        return exe, list_tests(exe, daemon, env, False), set(list_tests(exe, daemon, env, True))

    with cf.ThreadPoolExecutor(max_workers=4) as pool:
        listed = list(pool.map(listing, sorted(exes.items(), key=lambda kv: kv[1][0])))
    for exe, tests, ignored in listed:
        file, crate, src, kinds = exes[exe]
        st = os.stat(exe)
        for t in tests:
            reason, is_ign = "", t in ignored
            if is_ign:
                short = t.rsplit("::", 1)[-1]
                reason = "(ignored; no reason string found in the source)"
                for p in sources_for(kinds, src, daemon):
                    if p not in scan_cache:
                        scan_cache[p] = lib.scan_rust(p)
                    e = scan_cache[p].get(short)
                    if e and e["ignore"] is not None:
                        reason = e["ignore"] or "(bare #[ignore], no reason string)"
                        break
            rows.append(["daemon", file, t, int(is_ign), reason, exe, crate, st.st_size, st.st_mtime_ns])
    rows.sort(key=lambda r: (r[1], r[2]))
    with lib.locked(out):
        lib.write_tsv_atomic(out / PLAN, PLAN_HEADER, rows)

    def upd(d):
        d["daemon_plan"] = {
            "commit": lib.head_commit(repo),
            "built_at": lib.now_iso(),
            "binaries": len(exes),
            "tests": len(rows),
            "ignored": sum(r[3] for r in rows),
            "nca_binary": bin_exe,
            "native_dirs": native,
            "cargo_version": Path(a.cargo_version_file).read_text().strip() if a.cargo_version_file and Path(a.cargo_version_file).exists() else "",
            "build_command": a.build_command,
        }
    lib.update_run_json(out, upd)
    print(f"plan: {len(exes)} test binaries, {len(rows)} tests, {sum(r[3] for r in rows)} ignored -> {out / PLAN}")


def load_plan(out: Path) -> list[dict]:
    rows = lib.read_tsv(out / PLAN)
    for r in rows:
        r["ignored"] = r["ignored"] == "1"
    return rows


def cmd_plan_status(a) -> None:
    out, repo = Path(a.out).resolve(), Path(a.repo).resolve()
    try:
        meta = json.loads((out / "run.json").read_text())["daemon_plan"]
    except (OSError, KeyError, ValueError):
        sys.exit(1)
    if meta["commit"] != lib.head_commit(repo):
        sys.exit(1)
    for r in load_plan(out):
        try:
            st = os.stat(r["binary"])
        except OSError:
            sys.exit(1)
        if st.st_size != int(r["size"]) or st.st_mtime_ns != int(r["mtime_ns"]):
            sys.exit(1)


# ------------------------------------------------------------------ patterns


def read_patterns(path: Path) -> list[re.Pattern]:
    pats = []
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                pats.append(re.compile(line))
    return pats


def matches(pats, file: str, test: str) -> bool:
    name = f"{file}::{test}"
    return any(p.search(name) for p in pats)


# ------------------------------------------------------------------ one test


STOP = threading.Event()
LIVE: dict[int, subprocess.Popen] = {}
LIVE_LOCK = threading.Lock()
PRINT_LOCK = threading.Lock()


def kill_group(p: subprocess.Popen, sig) -> None:
    try:
        os.killpg(p.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name)


def run_one(ctx: dict, item: dict, attempt: int, timeout: int) -> dict | None:
    """Runs `<binary> --exact <test> --nocapture` once. Returns the results row, or None when the
    runner itself was interrupted (no row: --resume runs the test again)."""
    out: Path = ctx["out"]
    file, test, binary = item["file"], item["test"], item["binary"]
    full = ctx["full"]
    rel = f"logs/daemon/{file}/{safe(test)}.full{int(full)}.a{attempt}.log"
    logp = out / rel
    logp.parent.mkdir(parents=True, exist_ok=True)
    env, _ = test_env(ctx["daemon"], Path(binary), ctx["bin_exe"], ctx["native"], full)
    cmd = [binary, "--exact", test, "--nocapture"]
    header = (
        f"### nca-campaign suite=daemon file={file} test={test} attempt={attempt} full={int(full)}\n"
        f"### command: {' '.join(cmd)}\n### cwd: {ctx['daemon']}\n### commit: {ctx['commit']}\n"
        f"### timeout: {timeout}s\n### started: {lib.now_iso()}\n"
    )
    reason, result, rc, timed_out, too_big = "", "fail", None, False, False
    max_bytes = ctx["max_log_mb"] * 1024 * 1024
    with open(logp, "wb") as lf:
        lf.write(header.encode())
        lf.flush()
        t0 = time.monotonic()
        p = subprocess.Popen(cmd, cwd=ctx["daemon"], env=env, stdin=subprocess.DEVNULL, stdout=lf,
                             stderr=subprocess.STDOUT, start_new_session=True)
        with LIVE_LOCK:
            LIVE[p.pid] = p
        last_size_check = 0.0
        try:
            while True:
                try:
                    rc = p.wait(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    pass
                el = time.monotonic() - t0
                if STOP.is_set():
                    kill_group(p, signal.SIGKILL)
                    p.wait()
                    return None
                if el > timeout:
                    timed_out = True
                    kill_group(p, signal.SIGTERM)
                    try:
                        p.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    kill_group(p, signal.SIGKILL)
                    rc = p.wait()
                    break
                if el - last_size_check > 5:
                    last_size_check = el
                    if os.fstat(lf.fileno()).st_size > max_bytes:
                        too_big = True
                        kill_group(p, signal.SIGKILL)
                        rc = p.wait()
                        break
        finally:
            with LIVE_LOCK:
                LIVE.pop(p.pid, None)
        seconds = time.monotonic() - t0
        kill_group(p, signal.SIGKILL)  # nothing the test started outlives it
    with open(logp, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - 65536))
        tail = fh.read().decode("utf-8", "replace")
    m = re.findall(r"test result: (\w+)\. (\d+) passed; (\d+) failed; (\d+) ignored", tail)
    passed = int(m[-1][1]) if m else None
    pm = re.search(r"panicked at (\S+?):?\s", tail)
    if timed_out:
        result, reason = "timeout", f"killed after {timeout} s"
    elif too_big:
        result, reason = "fail", f"killed: log over {ctx['max_log_mb']} MB"
    elif rc == 0 and passed == 1:
        result = "pass"
        nr = re.search(r"^.*: NOT RUN \(.*$", tail, re.M)
        if nr:  # a later part of a seeded test: at default counts it only prints this and passes
            result, reason = "skipped", "the test ran nothing: " + nr.group(0).strip()[:250]
    elif rc == 0:
        reason = "exit 0 but libtest reports " + (f"{passed} passed (no test of this name ran?)" if m else "no result line")
    elif rc is not None and rc < 0:
        reason = f"killed by signal {-rc}"
    else:
        reason = f"exit {rc}" + (f"; panicked at {pm.group(1)}" if pm else "")
    footer = f"\n### nca-campaign result={result} exit={rc} seconds={seconds:.3f} finished={lib.now_iso()} {('reason=' + reason) if reason else ''}\n"
    with open(logp, "ab") as lf:
        lf.write(footer.encode())
    return {
        "suite": "daemon", "file": file, "test": test, "attempt": attempt, "result": result,
        "seconds": f"{seconds:.3f}", "full": int(full), "reason": reason, "log": rel, "commit": ctx["commit"],
    }


# ------------------------------------------------------------------ run


def make_ctx(a, out: Path, repo: Path, plan: list[dict]) -> dict:
    daemon = repo / "daemon"
    meta = json.loads((out / "run.json").read_text()).get("daemon_plan")
    if not meta:
        sys.exit("campaign: no plan in this out-dir (run run_daemon.sh first)")
    commit = lib.commit_label(repo)
    if meta["commit"] != lib.head_commit(repo):
        sys.exit(f"campaign: the plan was built at {meta['commit']}, HEAD is {lib.head_commit(repo)}; start a new out-dir")
    for r in plan:
        try:
            st = os.stat(r["binary"])
        except OSError:
            sys.exit(f"campaign: {r['binary']} is gone")
        if st.st_size != int(r["size"]) or st.st_mtime_ns != int(r["mtime_ns"]):
            sys.exit(f"campaign: {r['binary']} changed since the plan was made")
    other = {r["commit"] for r in lib.read_rows(out)} - {commit}
    if other:
        sys.exit(f"campaign: results.tsv already holds rows of other commits {sorted(other)}; use a new out-dir")
    return {"out": out, "repo": repo, "daemon": daemon, "bin_exe": meta.get("nca_binary", ""), "commit": commit,
            "native": meta.get("native_dirs", []),
            "max_log_mb": a.max_log_mb}


def timeout_for(a, file: str, test: str, heavy) -> int:
    if PART_RE.search(test) or matches(heavy, file, test):
        return a.heavy_timeout_secs
    return a.timeout_secs


def cmd_run(a) -> None:
    out, repo = Path(a.out).resolve(), Path(a.repo).resolve()
    plan = load_plan(out)
    ctx = make_ctx(a, out, repo, plan)
    ctx["full"] = bool(a.full)
    here = Path(__file__).resolve().parent
    excl_file = Path(os.environ.get("NCA_CAMPAIGN_EXCLUSIVE_FILE") or here / "exclusive.txt")  # the override is for demonstrations
    exclusive, heavy = read_patterns(excl_file), read_patterns(here / "heavy.txt")
    sel = [r for r in plan if not a.only or re.search(a.only, f"{r['file']}::{r['test']}")]
    if not sel:
        sys.exit("campaign: --only selects no test")
    done = {(r["file"], r["test"]) for r in lib.read_rows(out)
            if r["suite"] == "daemon" and r["commit"] == ctx["commit"] and r["full"] == str(int(ctx["full"]))}
    again = [r for r in sel if (r["file"], r["test"]) in done]
    if again and not a.resume:
        sys.exit(f"campaign: {len(again)} of the selected tests already have a row for this commit and these settings "
                 f"(first: {again[0]['file']}::{again[0]['test']}). A test runs once: use --resume to run only the rest.")
    todo = [r for r in sel if (r["file"], r["test"]) not in done]
    stripped = test_env(ctx["daemon"], Path(plan[0]["binary"]), ctx["bin_exe"], ctx["native"], False)[1]

    def start(d):
        d.setdefault("runs", []).append({
            "suite": "daemon", "started": lib.now_iso(), "full": int(ctx["full"]), "lanes": a.lanes, "only": a.only or "",
            "resume": bool(a.resume), "timeout_secs": a.timeout_secs, "heavy_timeout_secs": a.heavy_timeout_secs,
            "command": a.command_line, "selected": len(sel), "already_done": len(again), "to_run": len(todo),
            "env_removed": stripped, "exclusive_file": str(excl_file), "exclusive_patterns": [p.pattern for p in exclusive],
            "heavy_patterns": [p.pattern for p in heavy],
        })
    lib.update_run_json(out, start)

    counts: dict[str, int] = {}

    def record(row):
        lib.append_row(out, row)
        counts[row["result"]] = counts.get(row["result"], 0) + 1

    ign = [r for r in todo if r["ignored"]]
    for r in ign:
        record({"suite": "daemon", "file": r["file"], "test": r["test"], "attempt": 1, "result": "ignored", "seconds": "0",
                "full": int(ctx["full"]), "reason": r["reason"], "log": "", "commit": ctx["commit"]})
    runnable = [r for r in todo if not r["ignored"]]
    excl = [r for r in runnable if matches(exclusive, r["file"], r["test"])]
    pool_items = [r for r in runnable if r not in excl]
    pool_items.sort(key=lambda r: (not (PART_RE.search(r["test"]) or matches(heavy, r["file"], r["test"])), r["file"], r["test"]))
    total = len(runnable)
    n = [0]

    def work(r):
        if STOP.is_set():
            return
        row = run_one(ctx, r, 1, timeout_for(a, r["file"], r["test"], heavy))
        if row is None:
            return
        record(row)
        with PRINT_LOCK:
            n[0] += 1
            print(f"[{n[0]}/{total}] {row['result'].upper():8} {r['file']}::{r['test']} {row['seconds']}s {row['reason']}", flush=True)

    def on_signal(sig, frame):
        STOP.set()
        with LIVE_LOCK:
            for p in list(LIVE.values()):
                kill_group(p, signal.SIGKILL)

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    print(f"run: {len(todo)} tests to do ({len(ign)} ignored, {len(pool_items)} in {a.lanes} lanes, {len(excl)} exclusive), "
          f"{len(again)} already have a row; full={int(ctx['full'])}", flush=True)
    with cf.ThreadPoolExecutor(max_workers=a.lanes) as pool:
        list(pool.map(work, pool_items))
    for r in excl:  # alone, one at a time, with nothing of ours running
        work(r)

    def finish(d):
        run = d["runs"][-1]
        run["finished"] = lib.now_iso()
        run["interrupted"] = STOP.is_set()
        run["counts"] = counts
        run["tree_dirty_after"] = bool(lib.tree_dirty(repo))
    lib.update_run_json(out, finish)
    print("run finished:", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "nothing to run",
          "(interrupted)" if STOP.is_set() else "")
    sys.exit(130 if STOP.is_set() else 0)


# ------------------------------------------------------------------ rerun


def latest_by_key(rows: list[dict], suite: str, commit: str) -> dict:
    last: dict[tuple, dict] = {}
    for r in rows:
        if r["suite"] != suite or r["commit"] != commit:
            continue
        k = lib.key_of(r)
        if k not in last or int(r["attempt"]) >= int(last[k]["attempt"]):
            last[k] = r
    return last


def cmd_rerun(a) -> None:
    out, repo = Path(a.out).resolve(), Path(a.repo).resolve()
    plan = {(r["file"], r["test"]): r for r in load_plan(out)}
    ctx = make_ctx(a, out, repo, list(plan.values()))
    heavy = read_patterns(Path(__file__).resolve().parent / "heavy.txt")
    last = latest_by_key(lib.read_rows(out), "daemon", ctx["commit"])
    failed = [r for r in last.values() if r["result"] in lib.FAILED and (not a.only or re.search(a.only, f"{r['file']}::{r['test']}"))]
    refused = [r for r in failed if int(r["attempt"]) >= 2]
    todo = [r for r in failed if int(r["attempt"]) == 1]
    for r in refused:
        print(f"REFUSED  {r['file']}::{r['test']}: already ran {r['attempt']} times and still {r['result']}; a third attempt is not allowed")
    print(f"rerun: {len(todo)} failed or timed-out tests, one at a time; {len(refused)} refused", flush=True)
    todo.sort(key=lambda r: (r["file"], r["test"]))
    lib.update_run_json(out, lambda d: d.setdefault("runs", []).append({
        "suite": "daemon", "kind": "rerun", "started": lib.now_iso(), "command": a.command_line, "to_run": len(todo), "refused": len(refused)}))
    signal.signal(signal.SIGINT, lambda s, f: (STOP.set(), [kill_group(p, signal.SIGKILL) for p in list(LIVE.values())]))
    for r in todo:
        if STOP.is_set():
            break
        item = plan[(r["file"], r["test"])]
        ctx["full"] = r["full"] == "1"
        row = run_one(ctx, item, 2, timeout_for(a, r["file"], r["test"], heavy))
        if row is None:
            break
        lib.append_row(out, row)
        print(f"{row['result'].upper():8} {r['file']}::{r['test']} attempt 2: {row['seconds']}s {row['reason']} (attempt 1: {r['result']})", flush=True)
    lib.update_run_json(out, lambda d: d["runs"][-1].update({"finished": lib.now_iso(), "interrupted": STOP.is_set()}))
    sys.exit(4 if refused else (130 if STOP.is_set() else 0))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--out", required=True)
        p.add_argument("--repo", default=str(lib.REPO))

    p = sub.add_parser("plan")
    common(p)
    p.add_argument("--build-json", required=True)
    p.add_argument("--cargo-version-file", default="")
    p.add_argument("--build-command", default="")
    p.set_defaults(fn=cmd_plan)
    p = sub.add_parser("plan-status")
    common(p)
    p.set_defaults(fn=cmd_plan_status)
    for name, fn in (("run", cmd_run), ("rerun", cmd_rerun)):
        p = sub.add_parser(name)
        common(p)
        p.add_argument("--only", default="")
        p.add_argument("--timeout-secs", type=int, default=DEFAULT_TIMEOUT)
        p.add_argument("--heavy-timeout-secs", type=int, default=DEFAULT_HEAVY_TIMEOUT)
        p.add_argument("--max-log-mb", type=int, default=2048)
        p.add_argument("--command-line", default="")
        if name == "run":
            p.add_argument("--lanes", type=int, default=4)
            p.add_argument("--full", action="store_true")
            p.add_argument("--resume", action="store_true")
        p.set_defaults(fn=fn)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
