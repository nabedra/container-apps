#!/usr/bin/env python3
"""FT-028, second attempt: what ``analyse.py`` does not print. Changes no judgement of ``analyse.py``.

    python3 extra.py OUTDIR [NAME ...]

For every repetition (crash-*, cut-*, crashreturn-*): requests sent in the window of ``analyse.py``
(fault - 30 s up to the end of the load), requests that failed, the time of the last failure after the fault, and
for each failed request the stalls of the host and of m1 (``stall-host.txt``, ``stall-m1.txt``: oversleeps above
200 ms of a 50 ms sleep) that overlap it. A request is "in a stall" when a stalled interval [wake - oversleep, wake]
intersects [sent, ended]; "near a stall" when it intersects [sent - 3 s, ended]. Failures in a stall are listed as
such; none is left out of a count.
The daemon's reachability lines (``daemon-m1.txt``, ``daemon-m2.txt``): when m3 was left out and taken back, relative
to the fault and to the end of the fault (``t_heal``), and every such line about a machine other than m3.
The way back (cut, crashreturn): from ``t_heal`` on, the requests sent, failed and slower than 0.5 s, the first answer
of the lost pod (``main-1``) and the failures in the 30 s after it.
For ``quiet-*``: requests, failures, stalls, and the leave-out lines of every machine (false alarms).
"""
import csv
import json
import os
import re
import sys


def rows_of(path):
    out = []
    with open(path) as f:
        for r in csv.DictReader(f):
            out.append({"seq": int(r["seq"]), "send": float(r["t_send"]), "end": float(r["t_end"]), "lat": float(r["latency_s"]),
                        "kind": r["kind"], "status": int(r["status"]), "served": r["served"]})
    return out


def stalls_of(path):
    out, summary = [], ""
    if not os.path.exists(path):
        return out, "missing"
    for line in open(path):
        if line.startswith("#"):
            summary = line.strip()
            continue
        parts = line.split()
        if len(parts) == 2:
            wake, over = float(parts[0]), float(parts[1])
            out.append((wake - over, wake, over))
    return out, summary


def hit(stalls, a, b):
    return [s for s in stalls if s[0] <= b and s[1] >= a]


def daemon_events(path):
    ev = []
    if not os.path.exists(path):
        return ev
    for line in open(path):
        parts = line.split(None, 1)
        try:
            t = float(parts[0])
        except (ValueError, IndexError):
            continue
        m = re.search(r"machine=(\S+)", line)
        kind = ("out" if "does not answer over the overlay" in line else
                "back" if "answers over the overlay again" in line else "other")
        ev.append({"t": t, "machine": m.group(1) if m else "?", "kind": kind, "line": line.strip()[:200]})
    return ev


def fmt_stall(ss):
    return ", ".join(f"{s[1]:.2f}(-{s[2]:.2f})" for s in ss) or "none"


def one(d, out):
    name = os.path.basename(d)
    p = out.append
    if os.path.exists(os.path.join(d, "quiet.json")):
        info = json.load(open(os.path.join(d, "quiet.json")))
        rows = rows_of(os.path.join(d, "requests.csv"))
        sh, ssh = stalls_of(os.path.join(d, "stall-host.txt"))
        sm, ssm = stalls_of(os.path.join(d, "stall-m1.txt"))
        p(f"## {name} (no fault, {info['seconds']} s requested, {info['t_stop'] - info['t_start']:.0f} s of load)")
        p(f"load average at start {info['loadavg_start']}, every 30 s {info['loadavg_every_30s']}, at the end {info['loadavg_end']}")
        fails = [r for r in rows if r["kind"] != "ok"]
        p(f"requests sent {len(rows)}, not 2xx {len(fails)}; slower than 0.5 s: {len([r for r in rows if r['kind'] == 'ok' and r['lat'] > 0.5])}; max latency {max(r['lat'] for r in rows):.4f} s")
        p(f"stalls above 200 ms: host {len(sh)} ({ssh}), inside m1 {len(sm)} ({ssm})")
        for s in sh:
            p(f"  host stall woke {s[1] - info['t_start']:+.2f} s, {s[2]:.3f} s")
        for s in sm:
            p(f"  m1 stall woke {s[1] - info['t_start']:+.2f} s, {s[2]:.3f} s")
        for r in fails:
            p(f"  FAIL seq {r['seq']} {r['kind']} sent {r['send'] - info['t_start']:+.3f} ended {r['end'] - info['t_start']:+.3f} host stall {fmt_stall(hit(sh, r['send'], r['end']))} m1 stall {fmt_stall(hit(sm, r['send'], r['end']))}")
        t0 = info["t_start"]
        evs = []
        for m in ("m1", "m2"):
            for e in daemon_events(os.path.join(d, f"daemon-{m}.txt")):
                if e["t"] >= t0:
                    evs.append((m, e))
        outs = [(m, e) for m, e in evs if e["kind"] == "out"]
        p(f"daemon lines 'does not answer over the overlay' (a machine left out) during the load: {len(outs)}; 'answers again': {len([1 for m, e in evs if e['kind'] == 'back'])}; "
          f"'cannot update the proxy': {len([1 for m, e in evs if e['kind'] == 'other'])}")
        for m, e in evs:
            p(f"  {m} {e['t'] - t0:+.2f} s {e['kind']} machine={e['machine']}")
        p(f"RESULT {name}: leave-out events {len(outs)}, failed requests {len(fails)}")
        p("")
        return
    info = json.load(open(os.path.join(d, "rep.json")))
    f = info["t_fault"]
    heal = info.get("t_heal")
    rows = rows_of(os.path.join(d, "requests.csv"))
    sh, ssh = stalls_of(os.path.join(d, "stall-host.txt"))
    sm, ssm = stalls_of(os.path.join(d, "stall-m1.txt"))
    w0, w1 = f - 30.0, info["t_stop"]
    win = [r for r in rows if w0 <= r["send"] <= w1]
    after = [r for r in win if r["send"] >= f]
    fails = [r for r in win if r["kind"] != "ok"]
    fa = [r for r in fails if r["send"] >= f]
    p(f"## {name} ({info['mode']})")
    p(f"load average at start {info['loadavg_start']}, at the fault {info['loadavg_fault']}, at the end {info['loadavg_end']}")
    p(f"requests sent in the window (fault-30 s to end) {len(win)}, of them after the fault {len(after)}; not 2xx in the window {len(fails)} (before the fault {len(fails) - len(fa)}, after {len(fa)})")
    if fa:
        last = max(fa, key=lambda r: r["send"])
        p(f"last failed request after the fault: sent {last['send'] - f:+.3f} s, ended {last['end'] - f:+.3f} s ({last['kind']})")
    else:
        p("last failed request after the fault: none")
    p(f"failures sent within 10 s of the fault: {len([r for r in fa if r['send'] - f <= 10])}; after 10 s: {len([r for r in fa if r['send'] - f > 10])}")
    p(f"stalls above 200 ms in the whole run: host {len(sh)} ({ssh}), inside m1 {len(sm)} ({ssm})")
    for s in sh + sm:
        p(f"  {'host' if s in sh else 'm1'} stall woke {s[1] - f:+.2f} s, {s[2]:.3f} s")
    in_stall = 0
    for r in fails:
        h, m = hit(sh, r["send"], r["end"]), hit(sm, r["send"], r["end"])
        hn, mn = hit(sh, r["send"] - 3, r["end"]), hit(sm, r["send"] - 3, r["end"])
        tag = "IN A STALL" if (h or m) else ("near a stall" if (hn or mn) else "no stall")
        if h or m:
            in_stall += 1
        p(f"  FAIL seq {r['seq']} {r['kind']} sent {r['send'] - f:+.3f} ended {r['end'] - f:+.3f} lat {r['lat']:.3f}: {tag}; host {fmt_stall(hn)}; m1 {fmt_stall(mn)}")
    p(f"failed requests in a stall (during): {in_stall} of {len(fails)}; counts above include all of them")
    # daemon lines
    for m in ("m1", "m2"):
        for e in daemon_events(os.path.join(d, f"daemon-{m}.txt")):
            if e["t"] < f - 30:
                continue
            ref = f"{e['t'] - f:+.2f} s after the fault"
            if heal:
                ref += f", {e['t'] - heal:+.2f} s after the end of the fault"
            p(f"  daemon {m}: {e['kind']} machine={e['machine']} at {ref}")
    if heal:
        back = [r for r in rows if r["send"] >= heal]
        bf = [r for r in back if r["kind"] != "ok"]
        slow = [r for r in back if r["kind"] == "ok" and r["lat"] > 0.5]
        # the lost pod answers to /hostname as main-<slot>
        lost = [x for x in info["pods_pre_fault"] if x["machine"] == "0000000000000003"]
        lname = "main-%s" % lost[0]["id"].split(":")[1] if lost else None
        first = next((r for r in sorted(back, key=lambda r: r["send"]) if r["kind"] == "ok" and r["served"] == lname), None)
        p(f"way back: the fault ended at {heal - f:+.1f} s after the fault; requests sent from then to the end {len(back)}, not 2xx {len(bf)}, 2xx slower than 0.5 s {len(slow)}")
        if first:
            p(f"  first answer of {lname!r} (the pod of m3) sent {first['send'] - heal:+.3f} s after the end of the fault")
            late = [r for r in back if r["kind"] != "ok" and r["send"] >= first["send"]]
            p(f"  failures sent after that first answer: {len(late)}")
        else:
            p(f"  {lname!r} did not answer again before the end of the load")
        for r in bf:
            h, m = hit(sh, r["send"], r["end"]), hit(sm, r["send"], r["end"])
            p(f"  FAIL seq {r['seq']} {r['kind']} sent {r['send'] - heal:+.3f} after the end of the fault, lat {r['lat']:.3f}: host stall {fmt_stall(h)}; m1 stall {fmt_stall(m)}")
        cnt = {}
        for r in back:
            if r["kind"] == "ok":
                cnt[r["served"]] = cnt.get(r["served"], 0) + 1
        p(f"  answered after the end of the fault: {dict(sorted(cnt.items()))}")
    p("")


def main():
    out_dir = sys.argv[1]
    names = sys.argv[2:] or sorted(n for n in os.listdir(out_dir)
                                   if os.path.exists(os.path.join(out_dir, n, "rep.json")) or os.path.exists(os.path.join(out_dir, n, "quiet.json")))
    out = []
    for n in names:
        one(os.path.join(out_dir, n), out)
    print("\n".join(out))


if __name__ == "__main__":
    main()
