#!/usr/bin/env python3
"""FT-028 judge. Reads the repetitions written by run.py and prints, for each, the numbers the criteria name.

    python3 analyse.py OUTDIR [--judge crash-1 crash-2 ...] [--cut cut-6] [--control control]

Rules, fixed before the first run (rel = time of sending minus the time of the fault):
  window     requests sent from fault-30 s to (replacement ready + 30 s). With no replacement (a cut, or a failure):
             to the end of the run.
  A          every request that is not a 2xx (kind other than ``ok``) in the window has 0 <= rel <= 10 s.
  B          every request with rel > 10 s and sent inside the window is ``ok`` (100 %).
  C          the replacement became ready (two ready pods, none on m3, one of them new).
  rep passes when A and B and C hold. A request sent before the fault that fails is reported and fails A.
Also printed: every failure (kind, rel send, rel end, latency), latency of ok requests per 5 s bin, ok requests
slower than 0.5 s, who answered (container hostname) by phase, when m3 changed state and when the replacement
pod appeared and became ready (1 s polling).
"""
import argparse
import csv
import json
import os
import statistics
import sys


def load_rows(path):
    rows = []
    with open(path) as f:
        for r in csv.DictReader(f):
            rows.append({"seq": int(r["seq"]), "t_intended": float(r["t_intended"]), "t_send": float(r["t_send"]),
                         "lag_ms": float(r["lag_ms"]), "t_end": float(r["t_end"]), "latency": float(r["latency_s"]),
                         "status": int(r["status"]), "kind": r["kind"], "served": r["served"]})
    rows.sort(key=lambda r: r["seq"])
    return rows


def pct(vals, p):
    if not vals:
        return None
    vals = sorted(vals)
    k = min(len(vals) - 1, max(0, int(round(p / 100 * (len(vals) - 1)))))
    return vals[k]


def m3_hostnames(info):
    ids = set()
    for line in info["docker_ps_m3"]["output"].splitlines():
        parts = line.split()
        if len(parts) >= 3 and "busybox" in parts[2]:
            ids.add(parts[0])
    return ids


def judge(d, out):
    info = json.load(open(os.path.join(d, "rep.json")))
    rows = load_rows(os.path.join(d, "requests.csv"))
    tl = json.load(open(os.path.join(d, "timeline.json")))
    f = info["t_fault"]
    ready = info.get("t_ready")
    stop = info["t_stop"]
    w_start = f - 30.0
    w_end = (ready + 30.0) if ready else stop
    win = [r for r in rows if w_start <= r["t_send"] <= w_end]
    for r in rows:
        r["rel"] = r["t_send"] - f
        r["rel_end"] = r["t_end"] - f
    fails = [r for r in win if r["kind"] != "ok"]
    pre_fails = [r for r in fails if r["rel"] < 0]
    late_fails = [r for r in fails if r["rel"] > 10]
    in10 = [r for r in fails if 0 <= r["rel"] <= 10]
    after10 = [r for r in win if r["rel"] > 10]
    after10_bad = [r for r in after10 if r["kind"] != "ok"]
    A = not pre_fails and not late_fails
    B = not after10_bad
    C = ready is not None
    p = out.append
    p(f"## {info['name']} ({info['mode']})")
    p(f"load average at start {info['loadavg_start']}, at the fault {info['loadavg_fault']}, at the end {info['loadavg_end']}")
    p(f"placement before the fault (apps.pods): {[(x['id'], (x['machine'] or '--')[-2:], x['ready']) for x in info['pods_pre_fault']]}  ok={info['placement_ok']}")
    p(f"docker ps on m3 {info['docker_ps_m3']['seconds']} s, finished {f - info['docker_ps_m3']['at'] - info['docker_ps_m3']['seconds']:.2f} s before the fault call:")
    for line in info["docker_ps_m3"]["output"].splitlines():
        p(f"    {line}")
    p(f"fault: {info['fault']['kind']}, call returned after {info['fault']['returned_after_s']} s, rc {info['fault']['rc']}")
    # state changes of m3 and of the pods
    first_state = {}
    last = None
    seen_pods = {}
    for row in tl:
        st = row.get("machines", {}).get("03")
        if st is not None and st != last:
            first_state.setdefault(st, row["t"] - f)
            p(f"  machine m3 reads {st!r} at {row['t'] - f:+.1f} s")
            last = st
        for x in row.get("pods", []) or []:
            key = x["id"]
            sig = ((x["machine"] or "--")[-2:], x["ready"], x["state"])
            if seen_pods.get(key) != sig:
                seen_pods[key] = sig
                if row["t"] >= f - 1:
                    p(f"  pod {key} on m{int(x['machine'], 16) if x['machine'] else '-'} ready={x['ready']} state={x['state']} at {row['t'] - f:+.1f} s")
    p(f"replacement ready: {'%+.1f s' % (ready - f) if ready else 'never'}; window {-30:+.0f} s to {w_end - f:+.1f} s after the fault; {len(win)} requests in it")
    if rows:
        lags = [r["lag_ms"] for r in rows]
        p(f"requests sent {len(rows)}; achieved rate in window {len(win) / (w_end - w_start):.2f}/s; send lag max {max(lags):.1f} ms, p99 {pct(lags, 99):.1f} ms")
    p(f"failures in the window: {len(fails)}  (before the fault {len(pre_fails)}, within 10 s {len(in10)}, after 10 s {len(late_fails)})")
    for r in fails:
        p(f"  FAIL seq {r['seq']} kind {r['kind']} status {r['status']} sent {r['rel']:+.3f} s ended {r['rel_end']:+.3f} s latency {r['latency']:.3f} s")
    p(f"requests sent after 10 s and inside the window: {len(after10)}, not 2xx: {len(after10_bad)}")
    # latency of ok requests per 5 s bin
    p("latency of 2xx requests by send time (s after the fault; n, p50, p95, max, in seconds):")
    lo = -30
    hi = int((w_end - f) // 5 * 5) + 5
    b = lo
    while b < hi:
        v = [r["latency"] for r in rows if r["kind"] == "ok" and b <= r["rel"] < b + 5 and r["t_send"] <= w_end]
        fl = len([r for r in rows if r["kind"] != "ok" and b <= r["rel"] < b + 5 and r["t_send"] <= w_end])
        if v:
            p(f"  [{b:+4d},{b + 5:+4d}) n={len(v):3d} fail={fl:2d} p50={statistics.median(v):.4f} p95={pct(v, 95):.4f} max={max(v):.4f}")
        b += 5
    slow = [r for r in win if r["kind"] == "ok" and r["latency"] > 0.5]
    p(f"2xx requests slower than 0.5 s in the window: {len(slow)}")
    for r in slow[:40]:
        p(f"  slow seq {r['seq']} sent {r['rel']:+.3f} s latency {r['latency']:.3f} s served {r['served']}")
    allok = [r["latency"] for r in win if r["kind"] == "ok"]
    p(f"2xx latency in the window: n={len(allok)} p50={statistics.median(allok):.4f} p99={pct(allok, 99):.4f} max={max(allok):.4f}" if allok else "no 2xx")
    # who answered: the body of /hostname is the pod's hostname, which is its name main-<slot>; the replacement of
    # the lost pod gets the same name again, so the lost pod's answers are told apart by time
    lost = [x for x in info["pods_pre_fault"] if x["machine"] == "0000000000000003"]
    lost_name = "main-%s" % lost[0]["id"].split(":")[1] if lost else None
    t_rdy = (ready - f) if ready else float("inf")
    phases = {"before the fault": lambda r: r["rel"] < 0, "0 to 10 s": lambda r: 0 <= r["rel"] <= 10,
              "10 s to replacement ready": lambda r: 10 < r["rel"] < t_rdy, "replacement ready to end": lambda r: r["rel"] >= t_rdy}
    p(f"the lost pod answers to /hostname as {lost_name!r} (docker ps on m3 above lists its container)")
    for name, sel in phases.items():
        cnt = {}
        for r in win:
            if r["kind"] == "ok" and sel(r):
                cnt[r["served"]] = cnt.get(r["served"], 0) + 1
        p(f"  answered, sent {name}: {dict(sorted(cnt.items()))}")
    from_lost = [r for r in win if r["kind"] == "ok" and 10 < r["rel"] < t_rdy and r["served"] == lost_name]
    p(f"2xx answers named {lost_name!r} to requests sent after 10 s and before the replacement was ready: {len(from_lost)}")
    p(f"A (failures only within 10 s of the fault, none before it): {A}")
    p(f"B (all 2xx from 10 s after the fault to the end of the window): {B}")
    p(f"C (replacement ready observed): {C}")
    p(f"RESULT {info['name']}: {'PASS' if A and B and C else 'FAIL'}")
    p("")
    return {"name": info["name"], "A": A, "B": B, "C": C, "fails": len(fails), "late": len(late_fails), "pre": len(pre_fails),
            "ready_after": (ready - f) if ready else None, "requests": len(win)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("outdir")
    ap.add_argument("names", nargs="*")
    a = ap.parse_args()
    names = a.names or sorted(n for n in os.listdir(a.outdir) if os.path.exists(os.path.join(a.outdir, n, "rep.json")))
    out = []
    res = [judge(os.path.join(a.outdir, n), out) for n in names]
    print("\n".join(out))
    print("SUMMARY")
    for r in res:
        print(json.dumps(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
