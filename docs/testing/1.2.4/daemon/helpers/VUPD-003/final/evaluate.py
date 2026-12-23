#!/usr/bin/env python3
"""Judges the records of run.sh against EXPECTED.md.

    evaluate.py OUT CASES_DIR [--cases c1 ...] [--good]

Prints `met` or `NOT MET` per case and expectation and writes OUT/results.json. Exit 1 when an
expectation is not met.
"""
import argparse
import json
import pathlib
import re
import sys

MACHINES = ["m1", "m2", "m3"]
ORDER = ["c1", "c2", "c3", "c4", "c5", "c6a", "c6b", "c7", "c8", "c9"]
MOVES = ("update.started", "update.machine_updated", "update.finished")
SIGNATURE = r"the signature of release\.json did not verify against any key this nca trusts"
EXPECT = {  # case: (last_check.result, pattern)
    "c1": ("refused", SIGNATURE),
    "c2": ("refused", SIGNATURE),
    "c3": ("refused", r"the source has no signature file \(release\.json\.sig\) beside release\.json"),
    "c4": ("update", r"the SHA-256 of nca-linux-amd64 is not the one release\.json names"),
    "c5": ("update", r"nca-linux-amd64 (at the source has {half} bytes and release\.json names {full}"
                     r"|is cut short: {half} of the {full} bytes release\.json names)"),
    "c6a": ("refused", r"release 1\.2\.4 is not higher than nca 1\.2\.5, which runs here"),
    "c6b": ("up_to_date", r"the cluster is up to date: every machine runs nca 1\.2\.5, the version "
                          r"the source offers"),
    "c7": ("refused", r"release 1\.2\.6 can't take over from nca 1\.2\.5: its updates_from lists 1\.2\.4"),
    "c8": ("refused", r"the source redirects release\.json to another host \(172\.31\.203\.41\), "
                      r"which is not followed"),
    "c9": ("refused", r"release\.json at the source is larger than 65536 bytes"),
}


def load(path):
    return json.loads(path.read_text())


def lines(path):
    out = []
    for line in path.read_text(errors="replace").splitlines():
        if line.startswith("{"):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def events(path):
    return {e["id"]: e for e in lines(path) if e.get("kind") == "event"}


def deploy_of(path):
    for line in lines(path):
        if "deploy_ok" in line and "n" in line:
            return line
    return {}


def status_of(path):
    return lines(path)[-1]["update"]


def since_publish(log, name):
    """The access log's lines from the last publication of the directory `name` on."""
    entries = lines(log)
    for i in range(len(entries) - 1, -1, -1):
        e = entries[i]
        if e.get("phase") == "published" and e.get("served", "").endswith("-" + name):
            return entries[i:]
    return []


def kib(path):
    values = dict(re.findall(r"^(VmRSS|VmHWM):\s+(\d+) kB", path.read_text(), re.M))
    return {k: int(v) * 1024 for k, v in values.items()}


def judge(out, cases, name, previous):
    d = out / name
    base = load(out / "baseline" / "observe.json")["machines"]
    after = load(d / "after" / "observe.json")["machines"]
    status = status_of(d / "status.json")
    start = lines(d / "start.json")
    start = start[-1] if start else {"ok": False, "error": (d / "start.json").read_text()[-500:]}
    now = events(d / "timeline.jsonl")
    new = [now[i] for i in now if i not in previous]
    want, pattern = EXPECT[name]
    sizes = load(cases / "sizes.json")
    if name == "c5":
        pattern = pattern.format(**sizes)
    found = {}
    last = status.get("last_check") or {}
    reasons = [str(e.get("data", {}).get("reason")) for e in new
               if e["type"] in ("update.stopped", "update.machine_failed")]
    machine_reasons = [m["reason"] for m in status["machines"] if m.get("reason")]

    if name == "c8":
        mine = lines(d / "source-access.log")
        answered = [e for e in since_publish(d / "other-access.log", "c1")[1:] if e.get("client")]
        redirected = [e for e in mine if e.get("phase") == "start" and e.get("status") == 302
                      and e.get("t", 0) >= start.get("wall", 0) - 1]
        machines_ips = {f"172.31.203.{n}" for n in (11, 12, 13)}
        ok = bool(redirected) and not [e for e in answered if e["client"] in machines_ips]
        found["served"] = (ok, f"source answered 302 to {sorted({e['path'] for e in redirected})}; "
                               f"requests of machines at the other host: "
                               f"{len([e for e in answered if e['client'] in machines_ips])}")
    else:
        asked = [e for e in since_publish(d / "source-access.log", name)[1:]
                 if e.get("phase") == "end" and e.get("client", "").endswith((".11", ".12", ".13"))]
        summary = sorted({(e["client"], e["path"], e["status"], e["sent"]) for e in asked})
        found["served"] = (bool(asked), "; ".join(f"{c} {p} {s} sent {n}" for c, p, s, n in summary))

    found["call"] = (bool(start.get("ok")), start.get("error") or f"answered in {start.get('seconds')} s")

    if name in ("c4", "c5"):
        failed = [m for m in status["machines"] if m["state"] == "failed"]
        ok = (any(re.search(pattern, m["reason"] or "") for m in failed)
              and bool(re.search(pattern, status.get("reason") or "")))
    else:
        ok = bool(re.search(pattern, last.get("message") or ""))
    called = (start.get("update") or {}).get("last_check") or {}
    result = last.get("result")
    found["status"] = (ok and result == want,
                       f"state {status['state']}, target {status['target']}, result {result} "
                       f"(the call answered {called.get('result')}), message: {last.get('message')!r}, "
                       f"reason: {status.get('reason')!r}, machine reasons: {machine_reasons}")
    holding = [e["type"] for e in new if re.search(pattern, str(e.get("data", {}).get("reason")))
               and e["type"] in ("update.stopped", "update.machine_failed")]
    found["event"] = (bool(holding), f"new events: {[e['type'] for e in new]}; with the reason: {holding}")
    said = [status.get("reason"), last.get("message"), *machine_reasons, *reasons]
    bad = [s for s in said if s and "unknown" in s.lower()]
    found["no_unknown"] = (not bad and any(said), f"texts with 'unknown': {bad}")

    hashes = {m: (base[m]["sha256"], after[m]["sha256"]) for m in MACHINES}
    found["binary"] = (all(a == b for a, b in hashes.values()),
                       ", ".join(f"{m} {b[:12]}" + ("" if a == b else f" (was {a[:12]})")
                                 for m, (a, b) in hashes.items()))
    keys = ("pid", "process_start", "restarts")
    changed = {m: {k: (base[m].get(k), after[m].get(k)) for k in keys if base[m].get(k) != after[m].get(k)}
               for m in MACHINES}
    gaps = {m: len(after[m]["daemon_gaps"]) for m in MACHINES}
    found["process"] = (not any(changed.values()) and not any(gaps.values()),
                        ", ".join(f"{m} pid {after[m].get('pid')} started {after[m].get('process_start')}"
                                  for m in MACHINES) + f"; changed {changed}; daemon stops in journals {gaps}")
    dep = deploy_of(d / "deploy.txt")
    found["deploy"] = (bool(dep.get("deploy_ok") and dep.get("ready")),
                       f"call {dep.get('deploy_ms')} ms, ready {dep.get('ready')} after {dep.get('ready_ms')} ms "
                       f"{dep.get('error') or dep.get('ready_error') or ''}")
    versions = {m["machine_id"][-4:]: m["version"] for m in status["machines"]}
    found["version"] = (len(versions) == 3 and set(versions.values()) == {"1.2.5"} and status["version"] == "1.2.5",
                        f"status version {status['version']}, machines {versions}")
    forbidden = MOVES[1:] if name in ("c4", "c5") else MOVES
    moved = [e["type"] for e in new if e["type"] in forbidden]
    files = {m: after[m]["files"] for m in MACHINES if after[m]["files"]}
    found["no_move"] = (not moved, f"new events of a move: {moved}; update files on machines: {files}")

    if name == "c9":
        found["time"] = (start.get("seconds", 1e9) <= 30, f"the call took {start.get('seconds')} s")
        for m in MACHINES:
            b, a = kib(d / f"rss-before.{m}"), kib(d / f"rss-after.{m}")
            rss, peak = a["VmRSS"] - b["VmRSS"], a["VmHWM"] - b["VmRSS"]
            reset = "clear_refs=ok" in (d / f"rss-before.{m}").read_text()
            found[f"memory_{m}"] = (rss < 20_000_000 and peak < 20_000_000 and reset,
                                    f"RSS {b['VmRSS']} -> {a['VmRSS']} bytes (+{rss}), peak {a['VmHWM']} "
                                    f"(+{peak} over the RSS before), peak reset: {reset}")
    return found, now


def judge_good(out, previous):
    d = out / "good"
    after = load(d / "after" / "observe.json")["machines"]
    status = status_of(d / "status.json")
    now = events(d / "timeline.jsonl")
    new = [now[i] for i in now if i not in previous]
    wait = lines(d / "wait.json")[-1]
    start = lines(d / "start.json")[-1]
    import hashlib
    b = hashlib.sha256(pathlib.Path.home().joinpath("nca127/rel/updF/B").read_bytes()).hexdigest()
    types = [e["type"] for e in new]
    found = {
        "installed": (all(after[m]["sha256"] == b for m in MACHINES)
                      and all("1.2.6" in after[m]["version"] for m in MACHINES),
                      ", ".join(f"{m} {after[m]['sha256'][:12]} {after[m]['version']}" for m in MACHINES)),
        "events": (types.count("update.started") == 1 and types.count("update.machine_updated") == 3
                   and types.count("update.finished") == 1 and types.index("update.started")
                   < types.index("update.machine_updated") and types[-1] == "update.finished", str(types)),
        "time": (wait.get("result") == "updated", f"{wait}; call {start.get('seconds')} s"),
        "status": (status["state"] == "idle" and status["target"] is None and status["version"] == "1.2.6",
                   f"state {status['state']}, target {status['target']}, version {status['version']}"),
    }
    return found


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=pathlib.Path)
    parser.add_argument("cases_dir", type=pathlib.Path)
    parser.add_argument("--cases", nargs="+", default=ORDER)
    parser.add_argument("--good", action="store_true")
    args = parser.parse_args()
    results, previous = {}, events(args.out / "baseline" / "timeline.jsonl")
    for name in args.cases:
        found, previous = judge(args.out, args.cases_dir, name, previous)
        results[name] = found
    if args.good:
        results["good"] = judge_good(args.out, previous)
    failed = 0
    for name, found in results.items():
        for key, (ok, detail) in found.items():
            failed += not ok
            print(f"{name:5} {key:11} {'met    ' if ok else 'NOT MET'} {detail}")
    (args.out / "results.json").write_text(json.dumps(
        {n: {k: {"met": ok, "observed": d} for k, (ok, d) in f.items()} for n, f in results.items()}, indent=1) + "\n")
    print(f"not met: {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
