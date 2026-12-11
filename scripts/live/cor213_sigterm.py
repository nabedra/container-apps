"""cor213_sigterm.py: the checks of COR-213 item (11), on one scale-down of an app whose process traps SIGTERM.

  cor213_sigterm.py check  --flow F --prefix P --watch W --pod POD --sigfile S --events E --name N --t0 MS [--controls]
  cor213_sigterm.py ignore --events E --name N --t0 MS --t1 MS

Every time is on the BOOTTIME clock (the clock behind /proc/uptime, the one every container of the host shares):
  * the pod writes `sigterm <seconds>` to its file from its own /proc/uptime when its trap runs;
  * bt_stream.py (the 20-requests-per-second client) stamps the start and end of each request in ms and keeps the answer,
    which names the answering pod (`<app>-<hostname>`);
  * bt_watch.py (the pod list, every 0.1 s) stamps each reading with the status of each pod;
  * the events file holds one line per Docker container event of the machine, `<seconds> <action> <container name> sig=<n>`,
    stamped from /proc/uptime when the line arrives;
  * T0 is the BOOTTIME ms just before the scale-down command was sent, T1 the moment it returned.

`check` evaluates four conditions of the record for the victim pod and prints one `COND name 0|1 detail` line each:
  sigline    the file holds exactly one `sigterm <time>` line written after T0
  draining   the pod read `draining` in a pod-list reading at or before that time
  gone       the container's `destroy` event came within 10 s of T0
  norequest  no request that started after that time was answered by the pod (and the pod had answered at least 50 before,
             so the condition is not vacuous)
and `RESULT pass|fail`. With --controls it also evaluates the same history with the SIGTERM line removed (what a daemon that
sends SIGKILL at once leaves: the process never ran its trap) and with the line moved 5 s earlier; both must fail, the first
on `sigline`, the second on `norequest`; it prints `CONTROL name failed=cond,cond` and `CONTROLS ok|bad`.
`ignore` prints the times of the kill (SIGTERM, SIGKILL), die and destroy events of the victim relative to T0 and T1 and exits
0 when the container is gone between 28 s after T1 and 45 s after T0 (the record's bounds)."""
import argparse
import sys


def read_flow(path):
    rows = []
    for line in open(path):
        p = line.split()
        if len(p) < 8:
            continue
        rows.append((int(p[0]), int(p[1]), int(p[4]), p[6], p[7]))
    return rows


def read_watch(path, pod):
    out = []
    for line in open(path):
        p = line.split()
        if len(p) < 6 or p[1] == "error":
            continue
        for item in p[5].split(","):
            f = item.split("|")
            if len(f) >= 4 and f[0] == pod:
                out.append((int(p[0]), f[2]))
    return out


def read_events(path, name, since_ms):
    """The events of the container called `name` that arrived at or after SINCE_MS (a slot's container keeps its name from one
    instance to the next, so the events of an earlier instance must not count)."""
    ev = {}
    for line in open(path):
        p = line.split()
        if len(p) < 3 or p[2] != name or int(float(p[0]) * 1000) < since_ms:
            continue
        sig = p[3] if len(p) > 3 else ""
        ev.setdefault(p[1] + (":" + sig if p[1] == "kill" else ""), []).append(int(float(p[0]) * 1000))
    return ev


def read_sig(path, t0):
    lines = []
    try:
        for line in open(path):
            p = line.split()
            if len(p) == 2 and p[0] == "sigterm":
                lines.append(int(float(p[1]) * 1000))
    except OSError:
        pass
    return [t for t in lines if t >= t0 - 10], lines


def evaluate(flow, watch, sig_after, events, prefix, t0):
    c = {}
    detail = {}
    c["sigline"] = len(sig_after) == 1
    detail["sigline"] = "%d line(s) after the command at %s" % (len(sig_after), ",".join("T0%+d ms" % (t - t0) for t in sig_after) or "none")
    st = min(sig_after) if sig_after else None
    if st is None:
        c["draining"] = False
        detail["draining"] = "no sigterm line to compare with"
    else:
        d = [t for t, s in watch if s == "draining"]
        first = min(d) if d else None
        c["draining"] = first is not None and first <= st
        detail["draining"] = "first reading draining at %s, sigterm line at T0%+d ms" % (("T0%+d ms" % (first - t0)) if first is not None else "never", st - t0)
    dest = events.get("destroy", [])
    gone = (min(dest) - t0) if dest else None
    c["gone"] = gone is not None and gone <= 10000
    detail["gone"] = "destroy event %s after the command (limit 10000 ms)" % ("%d ms" % gone if gone is not None else "never")
    mine = [r for r in flow if r[4].startswith(prefix)]
    if st is None:
        c["norequest"] = False
        detail["norequest"] = "no sigterm line to compare with"
    else:
        after = [r for r in mine if r[0] > st]
        before = [r for r in mine if r[0] <= st]
        last = max((r[0] for r in before), default=None)
        c["norequest"] = not after and len(before) >= 50
        detail["norequest"] = "%d requests started after the line were answered by the pod, %d before it; the pod's last answer started %s ms before the line" % (
            len(after), len(before), ("%d" % (st - last)) if last is not None else "-")
    return c, detail


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode")
    ap.add_argument("--flow")
    ap.add_argument("--prefix")
    ap.add_argument("--watch")
    ap.add_argument("--pod")
    ap.add_argument("--sigfile")
    ap.add_argument("--events")
    ap.add_argument("--name")
    ap.add_argument("--t0", type=int)
    ap.add_argument("--t1", type=int)
    ap.add_argument("--controls", action="store_true")
    a = ap.parse_args()
    events = read_events(a.events, a.name, a.t0 - 200)
    if a.mode == "ignore":
        dest = events.get("destroy", [])
        k15 = events.get("kill:sig=15", [])
        k9 = events.get("kill:sig=9", [])
        die = events.get("die", [])
        g = min(dest) if dest else None
        print("KILL15 %s" % (("T0%+d ms" % (min(k15) - a.t0)) if k15 else "none"))
        print("KILL9 %s" % (("T0%+d ms" % (min(k9) - a.t0)) if k9 else "none"))
        print("DIE %s" % (("T0%+d ms" % (min(die) - a.t0)) if die else "none"))
        print("DESTROY %s" % (("T0%+d ms T1%+d ms" % (g - a.t0, g - a.t1)) if g is not None else "none"))
        if k15 and k9:
            print("SIGKILL_AFTER_SIGTERM %d ms" % (min(k9) - min(k15)))
        ok = g is not None and g - a.t1 >= 28000 and g - a.t0 <= 45000
        print("RESULT %s" % ("pass" if ok else "fail"))
        return 0 if ok else 1
    flow = read_flow(a.flow)
    watch = read_watch(a.watch, a.pod)
    sig_after, sig_all = read_sig(a.sigfile, a.t0)
    c, detail = evaluate(flow, watch, sig_after, events, a.prefix, a.t0)
    for k in ("sigline", "draining", "gone", "norequest"):
        print("COND %s %d %s" % (k, 1 if c[k] else 0, detail[k]))
    k15 = events.get("kill:sig=15", [])
    k9 = events.get("kill:sig=9", [])
    die = events.get("die", [])
    print("INFO file lines %d (before the command %d); kill sig=15 event %s; kill sig=9 event %s; die event %s; the line is %s the SIGTERM event" % (
        len(sig_all), len(sig_all) - len(sig_after),
        ("T0%+d ms" % (min(k15) - a.t0)) if k15 else "none", ("T0%+d ms" % (min(k9) - a.t0)) if k9 else "none",
        ("T0%+d ms" % (min(die) - a.t0)) if die else "none",
        ("%+d ms from" % (min(sig_after) - min(k15))) if k15 and sig_after else "not comparable with"))
    ok = all(c.values())
    print("RESULT %s" % ("pass" if ok else "fail"))
    bad = False
    if a.controls:
        c1, _ = evaluate(flow, watch, [], events, a.prefix, a.t0)
        f1 = [k for k, v in c1.items() if not v]
        print("CONTROL sigkill_at_once failed=%s" % ",".join(f1))
        c2, _ = evaluate(flow, watch, [t - 5000 for t in sig_after], events, a.prefix, a.t0)
        f2 = [k for k, v in c2.items() if not v]
        print("CONTROL line_5s_early failed=%s" % ",".join(f2))
        bad = "sigline" not in f1 or "norequest" not in f2
        print("CONTROLS %s" % ("bad" if bad else "ok"))
    return 0 if ok and not bad else 1


sys.exit(main())
