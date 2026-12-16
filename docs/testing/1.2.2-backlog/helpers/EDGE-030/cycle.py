#!/usr/bin/env python3
"""EDGE-030, diagnosis of the stop/start assertions of check.py: what does `nca stop` + `nca start` change by itself?

check.py compares a machine before `nca stop` with the same machine after `nca start`, with two stopped restore attempts
in between, and finds differences in local.db, raft.db and usage.db (and their wal and shm files) and in the identity key
`last_leader`. This script makes the same cycle on a fresh cluster twice per machine, once with no attempt in between and
once with the same two stopped attempts (backup A and backup B), and lists the differences of each. The assertion is
fixed before the run: the differences of the cycle with attempts are a subset of the differences of the cycle without,
file by file and identity key by identity key, and the log prefix, the tls files, the other identity keys and the
containers are equal in both.
Usage: cycle.py OUTDIR   (machines of up.sh running; same environment as check.py)
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.argv[1] = os.path.join(sys.argv[1], "cycle")
import check as C  # noqa: E402  (reads argv[1] as its output directory)

NO_VOL = {"files": [], "identity": []}


def cycle(m, attempts):
    before = C.snapshot(m)
    r = C.nca(m, "stop", timeout=150)
    C.wait_until(60, lambda: C.mx(m, "systemctl", "is-active", "nca").stdout.strip() != "active", 2)
    mid_before = C.snapshot(m, daemon_up=False)
    codes = []
    if attempts:
        for tag in ("a", "b"):
            args = ["init", "--name", f"{C.P}-attempt", "--advertise", f"{C.IP[m]}:7400", "--restore", f"/srv/{tag}.db",
                    "--restore-authority", f"/srv/{tag}.auth", "--restore-authority-sha256", SHA[tag]]
            codes.append(C.nca(m, *args).returncode)
    mid_after = C.snapshot(m, upto=mid_before["db"].get("raft", {}).get("upto"), daemon_up=False)
    r2 = C.nca(m, "start", timeout=150)
    ok = C.wait_until(150, lambda: C.status_parts(m)["cluster_id"] == IDS["A"] and C.status_parts(m)["cluster"]["machine_count"] == 3
                      and len(C.status_parts(m)["cluster"]["voter_ids"]) == 3, 3)
    after = C.snapshot(m, upto=before["db"].get("raft", {}).get("upto"))
    d = dict((k, v) for k, v in C.compare(before, after, NO_VOL, daemon_same=False))
    stopped_diff = C.compare(mid_before, mid_after, NO_VOL, strict=True)
    return {"stop": r.returncode, "start": r2.returncode, "back": ok, "attempt_exit": codes, "diff": d,
            "diff_while_stopped": stopped_diff}


def main():
    global IDS, SHA
    C.say("uptime", C.uptime())
    IDS = {"A": C.nca_json("m1", "cluster", "status")["id"]}
    SHA = {}
    import hashlib
    import shutil
    import tempfile
    import subprocess
    work = tempfile.mkdtemp(dir=C.W)
    for tag, m in (("a", "m1"), ("b", "m4")):
        C.nca(m, "cluster", "backup", "--out", f"/srv/{tag}.db")
        C.nca(m, "cluster", "restore-authority", "--out", f"/srv/{tag}.auth")
        for f in (f"{tag}.db", f"{tag}.auth"):
            subprocess.run(["docker", "cp", f"{C.P}-{m}:/srv/{f}", work], capture_output=True)
        SHA[tag] = hashlib.sha256(open(os.path.join(work, f"{tag}.auth"), "rb").read()).hexdigest()
    for m in ("m1", "m2"):
        for f in ("a.db", "a.auth", "b.db", "b.auth"):
            subprocess.run(["docker", "cp", os.path.join(work, f), f"{C.P}-{m}:/srv/{f}"], capture_output=True)
    shutil.rmtree(work, ignore_errors=True)
    out = {}
    for m in ("m1", "m2"):
        for name, attempts in (("without attempts", False), ("with two stopped attempts", True)):
            res = cycle(m, attempts)
            out[(m, name)] = res
            C.say(f"{m} cycle {name}: stop {res['stop']}, start {res['start']}, back in cluster {res['back']}, "
                  f"attempt exits {res['attempt_exit']}; differences {res['diff']}; while stopped {res['diff_while_stopped']}")
    for m in ("m1", "m2"):
        a, b = out[(m, "without attempts")], out[(m, "with two stopped attempts")]
        fa, fb = set(a["diff"].get("files", [])), set(b["diff"].get("files", []))
        ka, kb = set(a["diff"].get("identity", [])), set(b["diff"].get("identity", []))
        other_b = {k: v for k, v in b["diff"].items() if k not in ("files", "identity")}
        other_a = {k: v for k, v in a["diff"].items() if k not in ("files", "identity")}
        C.record(f"{m}: both cycles end back in cluster A", a["back"] and b["back"], f"{a['back']}, {b['back']}")
        C.record(f"{m}: both attempts of the second cycle exit non-zero", all(c != 0 for c in b["attempt_exit"]), f"{b['attempt_exit']}")
        C.record(f"{m}: nothing changes while the daemon is stopped, attempts included", not a["diff_while_stopped"] and not b["diff_while_stopped"],
                 f"{a['diff_while_stopped']} / {b['diff_while_stopped']}")
        C.record(f"{m}: files and identity keys changed by the cycle with attempts are a subset of those changed with no attempt",
                 fb <= fa and kb <= ka, f"without {sorted(fa)} {sorted(ka)}; with {sorted(fb)} {sorted(kb)}")
        C.record(f"{m}: log prefix, tls, other identity keys and containers equal in both cycles", not other_a and not other_b, f"{other_a} / {other_b}")
    bad = [n for n, ok, _ in C.results if not ok]
    json.dump([{"name": n, "ok": ok, "detail": d} for n, ok, d in C.results], open(os.path.join(C.OUT, "results.json"), "w"), indent=1)
    C.say(f"{len(C.results) - len(bad)} of {len(C.results)} assertions hold; failing: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
