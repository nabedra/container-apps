#!/usr/bin/env python3
"""The order rule of COR-040 on poll logs (see observe.py for the log format). No cluster needed: ``python3 judge.py``
runs the self-test on synthetic logs, and ``python3 judge.py polls.jsonl.gz`` judges a saved log.

Pod states (``Pod.state`` in API v3, ``Pod.status`` in v2): ORDER is the documented sequence. ``failed`` and ``unknown``
are not part of it (see EXPECTATIONS.md): they are taken out of a sequence before the order is judged, and a pod is judged
only up to its first ``failed`` where the caller says so (the retry cycle after a failure is not part of the sequence).
Allowed backward step: ``ready`` to ``running`` (readiness fails). ``starting`` after ``running`` or ``ready`` is allowed
only when the caller says the container was restarted (``allow_restart``); no check of COR-040 restarts a container.
"""
import gzip
import json
import sys

ORDER = ["pending", "pulling", "starting", "running", "ready", "draining", "stopped"]
RANK = {s: i for i, s in enumerate(ORDER)}
OUT_OF_LINE = ("failed", "unknown")
KNOWN = set(ORDER) | set(OUT_OF_LINE)
ALLOWED_BACK = {("ready", "running")}


def read_log(path):
    with gzip.open(path, "rt") as f:
        return [json.loads(line) for line in f if line.strip()]


def timelines(lines, observer, subject):
    """{pod id: {"slot", "machine", "steps": [[t0, t1, state, ready]], "first", "last", "gone"}} from the run-length lines of
    one observer and subject. ``gone``: time of the first reading after the pod's last one (None: still listed at the end)."""
    mine = sorted((r for r in lines if r["o"] == observer and r["a"] == subject), key=lambda r: r["t0"])
    pods = {}
    for i, rec in enumerate(mine):
        for pid, slot, state, ready, machine, msg in rec["p"]:
            p = pods.setdefault(pid, {"slot": slot, "machine": machine, "steps": [], "first": rec["t0"], "last": rec["t1"],
                                      "gone": None, "messages": [], "last_idx": i})
            p["last"], p["last_idx"] = rec["t1"], i
            if msg and msg not in p["messages"]:
                p["messages"].append(msg)
            if p["steps"] and p["steps"][-1][2] == state and p["steps"][-1][3] == ready:
                p["steps"][-1][1] = rec["t1"]
            else:
                p["steps"].append([rec["t0"], rec["t1"], state, ready])
            if machine:
                p["machine"] = machine
    for p in pods.values():
        nxt = p["last_idx"] + 1
        p["gone"] = mine[nxt]["t0"] if nxt < len(mine) else None
    return pods


def sequence(steps):
    seq = []
    for _, _, state, _ in steps:
        if not seq or seq[-1] != state:
            seq.append(state)
    return seq


def violations(seq, allow_restart=False, until_failed=False):
    """Reasons a state sequence breaks the order rule (empty: it holds)."""
    bad = [f"unknown state name {s!r}" for s in seq if s not in KNOWN]
    if until_failed and "failed" in seq:
        seq = seq[:seq.index("failed")]
    core = []
    for s in seq:
        if s in OUT_OF_LINE or s not in KNOWN:
            continue
        if not core or core[-1] != s:
            core.append(s)
    for a, b in zip(core, core[1:]):
        if RANK[b] >= RANK[a]:
            continue
        if (a, b) in ALLOWED_BACK or (allow_restart and b == "starting" and a in ("running", "ready")):
            continue
        bad.append(f"{a} -> {b}")
    return bad


def ready_flag_faults(steps):
    """Steps where Pod.ready is not exactly (state == ready)."""
    return [(s[2], s[3]) for s in steps if bool(s[3]) != (s[2] == "ready")]


def is_subsequence(seq, order=ORDER):
    it = iter(order)
    return all(s in it for s in seq)


def _selftest():
    def rec(o, t0, t1, rows):
        return {"o": o, "a": "x", "t0": t0, "t1": t1, "n": 1, "p": rows}
    p = lambda pid, st, rd=0: [pid, 0, st, rd, "m", ""]  # noqa: E731
    good = ["pending", "pulling", "starting", "running", "ready", "draining"]
    assert violations(good) == []
    assert violations(["pending", "starting", "running", "ready", "running", "ready", "draining", "stopped"]) == []
    assert violations(["running", "ready", "unknown", "ready"]) == []
    assert violations(["pulling", "failed", "pulling", "failed"], until_failed=True) == []
    assert violations(["pulling", "failed", "pulling"]) == []  # failed is out of line
    assert violations(["pulling", "failed", "pending"], until_failed=True) == []
    assert violations(["pulling", "failed", "pending"]) == ["pulling -> pending"]
    assert violations(["running", "starting"]) == ["running -> starting"]
    assert violations(["running", "starting"], allow_restart=True) == []
    assert violations(["ready", "starting"]) == ["ready -> starting"]
    assert violations(["ready", "pulling"]) == ["ready -> pulling"]
    assert violations(["ready", "draining", "ready"]) == ["draining -> ready"]
    assert violations(["draining", "running"]) == ["draining -> running"]
    assert violations(["stopped", "draining"]) == ["stopped -> draining"]
    assert violations(["ready", "weird"]) == ["unknown state name 'weird'"]
    assert is_subsequence(good) and not is_subsequence(["ready", "running"])
    lines = [rec("leader", 0, 1, [p("a", "pending")]), rec("leader", 1.2, 2, [p("a", "ready", 1), p("b", "pending")]),
             rec("leader", 2.2, 3, [p("b", "running")]), rec("follower", 0, 3, [p("a", "ready", 1)])]
    tl = timelines(lines, "leader", "x")
    assert sequence(tl["a"]["steps"]) == ["pending", "ready"] and tl["a"]["gone"] == 2.2
    assert sequence(tl["b"]["steps"]) == ["pending", "running"] and tl["b"]["gone"] is None
    assert ready_flag_faults([[0, 1, "ready", 0]]) == [("ready", 0)]
    assert ready_flag_faults([[0, 1, "running", 0], [1, 2, "ready", 1]]) == []
    print("judge self-test ok")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        _selftest()
    else:
        lines = read_log(sys.argv[1])
        for obs, sub in sorted({(r["o"], r["a"]) for r in lines}):
            for pid, p in timelines(lines, obs, sub).items():
                seq = sequence(p["steps"])
                print(obs, sub, pid, "->".join(seq), violations(seq) or "ok")
