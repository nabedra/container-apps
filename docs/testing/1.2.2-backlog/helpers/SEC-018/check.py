#!/usr/bin/env python3
"""SEC-018 on a live cluster: a removed connection (`connects_to`) stops its traffic within 5 s.

Usage:  check.py OUT_DIR tcp|udp [REPS]      (REPS defaults to 10; the record asks for 10)
Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX (as ``live``), PYTHONPATH may name the SDK (default: the clone's).
Needs the image ``<subnet>.29:5000/live/py:3.11`` in the fixture registry (run.sh pushes it) and a cluster of
``live prepare`` + ``live enroll``.  Exit status 1 when a check fails.  The admin key is never printed or written.

Fixed before the run (they are not changed after seeing a result)
  Apps: ``a`` (1 pod, machine m1, ``connects_to`` ["b"] for tcp, ["b/udp"] for udp), ``b`` (2 pods, m1 and m2, port 8080,
  a TCP and a UDP echo receiver), ``c`` (1 pod, m1, the same link to b). Machines m1 and m2 carry the label
  sec018_ab, m1 also sec018_m1; ``requires`` pins the pods.
  Clock: every message carries ``time.time()`` of its sender, every arrival is stamped with ``time.time()`` of the
  receiving process, and T is ``time.time()`` of this script right after ``cluster.deploy`` returned. All of them
  are CLOCK_REALTIME of the one WSL kernel (containers have no time namespace); the script brackets a read in each
  pod between two reads of its own to show it.
  Repetition: new streams of ``a`` (tag A<nn>, a new connection or socket to each pod of b, one message per 100 ms to
  each) are started; when both are connected and have flowed for 10 s (>= 95 of 100 arrivals in those 10 s and no
  gap above 1 s at each pod of b) the connection is removed by redeploying ``a`` without ``connects_to``; T = the
  return of that call. The streams run until T+9 s. Last arrival of tag A<nn> at each pod of b minus T is the delay.
  From T+5.05 s three new connection attempts per pod of b are made from the pod of ``a`` (probe). The link is then
  restored by a deploy; the next repetition's new streams (with their first arrival) prove that traffic flows again;
  one more such stream is run after the last restore.
  Second attempt (the product now cuts established flows): for udp, three more streams run beside A in every repetition,
  all from a to both pods of b, each with the same 10 s precondition and the same 5 s bound: O (a sends, the receiver
  never answers: conntrack keeps it unreplied), H (the first datagram is answered, then only a sends) and Q (a sends one
  datagram, then only the receiver sends, one per 100 ms, read at a). Their last delivery is judged by its own check.
  Pass: delay <= 5.0 s at both pods in every repetition; TCP probes (all, started after T+5) get ECONNREFUSED; the
  streams S (b0->b1, b1->b0, same app) and C (c->both pods of b) run from before the first repetition to the end
  and show no gap above 0.5 s between consecutive arrivals; no pod of a, b, c restarts (pod ids, container ids and
  start times equal before and after each removal).
"""
import json
import os
import re
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CLONE = os.path.abspath(os.path.join(HERE, *[".."] * 5))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, os.environ.get("NCA_SDK_SRC") or os.path.join(CLONE, "sdk", "python", "src"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
PROTO = sys.argv[2]
REPS = int(sys.argv[3]) if len(sys.argv) > 3 else 10
assert PROTO in ("tcp", "udp")
os.makedirs(OUT, exist_ok=True)
IMAGE = f"{live.SUBNET}.29:5000/live/py:3.11"
SRC = open(os.path.join(HERE, "node.py")).read()
EXEC = "import os;exec(os.environ['SRC'])"
LINK = "b" if PROTO == "tcp" else "b/udp"
PRE_SECONDS = 10.0
OBSERVE = 9.0          # streams of a run until T + OBSERVE
BOUND = 5.0
EXTRA = ["O", "H", "Q"] if PROTO == "udp" else []   # second attempt: one-sided UDP flows (node.py explains O, H, Q)
PROBE_AT = 5.05
GAP_BOUND = 0.5
T_START = time.time()
LOG = open(os.path.join(OUT, "run.log"), "w")
CHECKS = []
EVENTS = {}


def say(*a):
    line = f"{time.time() - T_START:8.2f}s " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    say(("PASS " if ok else "FAIL ") + name + (": " + detail if detail else ""))


def loadavg():
    with open("/proc/loadavg") as f:
        return f.read().split()[:3]


def uptime_line():
    return open("/proc/loadavg").read().strip()


def psi():
    """Pressure stall information of the WSL kernel (share of time tasks waited for io or cpu), if present."""
    out = []
    for kind in ("io", "cpu"):
        try:
            lines = open(f"/proc/pressure/{kind}").read().splitlines()
            out.append(kind + ":" + ";".join(l.replace(" total=", " total=").split(" total=")[0] for l in lines))
        except OSError:
            out.append(kind + ":none")
    return " ".join(out)


# ------------------------------------------------------------------ cluster access
cluster = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())


def mname(machine_id):
    return "m" + str(int(machine_id))


class Pod:
    def __init__(self, p):
        self.app, self.slot, self.gen = p.app_id, p.slot, p.generation
        self.id = p.id
        self.machine = mname(p.machine_id)
        self.ip = p.addresses[0]
        self.cname = f"nca-{p.app_id}-main-{p.slot}-g{p.generation}"
        self.created = p.created_at.isoformat()

    def key(self):
        return f"{self.app}/{self.slot}"


def pexec(pod, *cmd, timeout=90):
    return live.mx(pod.machine, "docker", "exec", pod.cname, *cmd, timeout=timeout)


def pbg(pod, role, *args):
    live.mx(pod.machine, "docker", "exec", "-d", pod.cname, "python3", "-c", EXEC, role, *args, timeout=90)


def make_app(name, role, **kw):
    return App(name, image=IMAGE, command=["python3", "-u", "-c", EXEC], env={"SRC": SRC, "ROLE": role},
               reserved_cpu=0.1, reserved_memory="96Mi", stop_timeout="1s", **kw)


def app_a(link):
    return make_app("a", "idle", port=None, requires={"sec018_m1": "1"}, connects_to=[LINK] if link else [])


def app_b():
    return make_app("b", "recv", scale=2, requires={"sec018_ab": "1"})


def app_c():
    return make_app("c", "idle", port=None, requires={"sec018_m1": "1"}, connects_to=[LINK])


def pods_of(app):
    return [Pod(p) for p in cluster.apps.pods(app) if p.state == "ready" and p.ready]


def wait_pods(counts, timeout=240):
    def ok():
        return all(len(pods_of(a)) == n for a, n in counts.items())
    live.wait_until("pods ready " + str(counts), ok, timeout, every=2)


def remove_all():
    for a in ("a", "c", "b"):
        try:
            cluster.apps.remove(a, disconnect=True)
        except Exception as e:  # not there
            say(f"remove {a}: {type(e).__name__}")
    def gone():
        for x in ("a", "b", "c"):
            try:
                if cluster.apps.pods(x):
                    return False
            except Exception:  # an app that is not there has no pods
                pass
        return True
    live.wait_until("apps gone", gone, 120, every=2)


# ------------------------------------------------------------------ snapshots
def snapshot(pods, label):
    """Pod ids (API), container ids and start times (inner Docker) of every pod, plus the policy chain and the
    conntrack entries to port 8080 of m1 (text, for the evidence)."""
    snap = {"label": label, "at": time.time(), "pods": {}}
    api = {}
    for app in ("a", "b", "c"):
        for p in cluster.apps.pods(app):
            api[(p.app_id, p.slot)] = (p.id, p.generation, p.state, p.ready, p.created_at.isoformat(), p.machine_id)
    for pod in pods:
        out = live.mx(pod.machine, "docker", "inspect", pod.cname, "--format",
                      "{{.Id}} {{.State.StartedAt}} {{.State.Pid}} {{.RestartCount}}").split()
        snap["pods"][pod.key()] = {"api": api.get((pod.app, pod.slot)), "container": out[0], "started": out[1],
                                   "pid": out[2], "restarts": out[3]}
    return snap


def same_pods(s1, s2):
    return s1["pods"] == s2["pods"]


def policy_text(machine):
    try:
        return live.mx(machine, "nft", "list", "chain", "inet", "nca", "forward", check=False)
    except Exception as e:
        return f"error {e!r}"


def conntrack_text(machine):
    try:
        txt = live.mx(machine, "sh", "-c", "grep -h 'dport=8080' /proc/net/nf_conntrack || true", check=False)
        return txt
    except Exception as e:
        return f"error {e!r}"


# ------------------------------------------------------------------ receiver logs
class RecvLog:
    def __init__(self, pod):
        self.pod = pod
        self.off = 0
        self.pending = ""
        self.rows = []        # (tag, seq, send_ts, recv_ts, proto, peer)
        self.stalls = []      # (ts, seconds)
        self.other = []
        self.raw = open(os.path.join(OUT, f"recv-{pod.cname}.log"), "w")

    def pull(self):
        out = pexec(self.pod, "tail", "-c", f"+{self.off + 1}", "/tmp/recv.log")
        self.off += len(out.encode())
        text = self.pending + out
        cut = text.rfind("\n")
        if cut < 0:
            self.pending = text
            return
        self.pending = text[cut + 1:]
        body = text[:cut + 1]
        self.raw.write(body)
        self.raw.flush()
        for line in body.splitlines():
            p = line.split()
            if not p:
                continue
            if p[0] == "R" and len(p) == 7:
                self.rows.append((p[1], int(p[2]), float(p[3]), float(p[4]), p[5], p[6]))
            elif p[0] == "L" and p[1] == "STALL":
                self.stalls.append((float(p[2]), float(p[3])))
            else:
                self.other.append(line)

    def arrivals(self, tag, lo=None, hi=None):
        return sorted(r[3] for r in self.rows if r[0] == tag and (lo is None or r[3] >= lo) and (hi is None or r[3] <= hi))


def max_gap(ts):
    return max((b - a for a, b in zip(ts, ts[1:])), default=0.0)


# ------------------------------------------------------------------ one repetition
def read_sender(pod, sid):
    return pexec(pod, "cat", f"/tmp/send-{sid}.log", timeout=60)


def wait_ready(a, sid, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        try:
            txt = read_sender(a, sid)
        except RuntimeError:
            time.sleep(0.3)
            continue
        m = re.search(r"^READY ([0-9.]+)", txt, re.M)
        if m:
            oks = re.findall(r"^C (OK|FAIL) ([0-9.]+) (\S+)", txt, re.M)
            return float(m.group(1)), oks
        time.sleep(0.3)
    raise RuntimeError(f"{sid}: not ready")


def parse_sender(txt):
    sends = {}
    errs = []
    acks = {}
    ends = []
    for line in txt.splitlines():
        p = line.split()
        if not p:
            continue
        if p[0] == "S":
            sends.setdefault(p[2], []).append((int(p[1]), float(p[3]), float(p[4])))
        elif p[0] == "S-ERR":
            errs.append(line)
        elif p[0] == "K" and p[1] != "ERR":
            acks.setdefault(p[4], []).append((int(p[2]), float(p[3])))
        elif p[0] in ("K", "END", "L"):
            ends.append(line)
    return {"sends": sends, "errors": errs, "acks": acks, "other": ends}


def one_rep(n, a, b_pods, logs, c_pod, pods_all, restore_from=None):
    """Streams from a new start, removal, observation. Returns the record of the repetition."""
    sid = f"A{n:02d}"
    rec = {"rep": n, "tag": sid, "load_start": loadavg()}
    ips = [p.ip for p in b_pods]
    xsid = {k: f"{k}{n:02d}" for k in EXTRA}
    t_launch = time.time()
    pbg(a, "send", sid, PROTO, ",".join(ips), "300")
    for k in EXTRA:
        pbg(a, "send", xsid[k], PROTO, ",".join(ips), "300")
    ready, oks = wait_ready(a, sid)
    xready = {k: wait_ready(a, xsid[k]) for k in EXTRA}
    rec["extra_ready"] = {k: v[0] for k, v in xready.items()}
    rec["extra_connect_results"] = {k: v[1] for k, v in xready.items()}
    rec["launched"] = t_launch
    rec["ready"] = ready
    rec["connect_results"] = oks
    if restore_from:
        rec["restore_deploy_returned"] = restore_from
        rec["connected_after_restore_s"] = round(max(float(o[1]) for o in oks) - restore_from, 3)
    say(f"rep {n}: streams of {sid} ready at +{ready - t_launch:.2f} s after launch; connect {oks}")
    if any(o[0] != "OK" for o in oks) or any(o[0] != "OK" for v in xready.values() for o in v[1]):
        rec["valid"] = False
        rec["invalid_reason"] = "connect failed"
        return rec
    ready_all = max([ready] + [v[0] for v in xready.values()])
    while time.time() < ready_all + 2.0:
        time.sleep(0.1)
    snap_before = snapshot(pods_all, f"rep {n} before")
    rec["policy_before_m1"] = policy_text("m1")
    while time.time() < ready_all + PRE_SECONDS + 0.05:
        time.sleep(0.02)
    for lg in logs:
        lg.pull()
    pre = {}
    ok_pre = True
    for lg in logs:
        arr = lg.arrivals(sid, ready, ready + PRE_SECONDS)
        pre[lg.pod.key()] = {"count": len(arr), "max_gap": round(max_gap(arr), 3)}
        if len(arr) < 95 or max_gap(arr) > 1.0:
            ok_pre = False
    # the one-sided streams: the same precondition (>= 95 of 100 in 10 s, no gap above 1 s), at the pods of b for O
    # and H, at the pod of a (the datagrams of b) for Q
    xpre = {}
    by_ip = {p.ip: p.key() for p in b_pods}
    for k in EXTRA:
        xr = xready[k][0]
        xpre[k] = {}
        if k == "Q":
            st0 = parse_sender(read_sender(a, xsid[k]))
            for tgt, acks in st0["acks"].items():
                arr = sorted(ts for _, ts in acks if xr <= ts <= xr + PRE_SECONDS)
                xpre[k][by_ip[tgt]] = {"count": len(arr), "max_gap": round(max_gap(arr), 3)}
        else:
            for lg in logs:
                arr = lg.arrivals(xsid[k], xr, xr + PRE_SECONDS)
                xpre[k][lg.pod.key()] = {"count": len(arr), "max_gap": round(max_gap(arr), 3)}
        if len(xpre[k]) != len(b_pods) or any(v["count"] < 95 or v["max_gap"] > 1.0 for v in xpre[k].values()):
            ok_pre = False
    rec["precondition_extra"] = xpre
    rec["precondition"] = pre
    rec["precondition_ok"] = ok_pre
    say(f"rep {n}: before the removal ({time.time() - ready:.2f} s of flow): {pre}")
    if not ok_pre:
        rec["valid"] = False
        rec["invalid_reason"] = "precondition not met"
        for x in [sid] + list(xsid.values()):
            pexec(a, "touch", f"/tmp/stop-{x}")
        for b in b_pods:
            pexec(b, "touch", f"/tmp/stop-{xsid.get('Q', 'none')}")
        return rec
    rec["valid"] = True
    # --- the removal
    dep = cluster.deploy(app_a(False))
    T = time.time()
    rec["T"] = T
    rec["flow_before_T_s"] = round(T - ready, 3)
    rec["load_at_T"] = loadavg()
    say(f"rep {n}: removal returned; T = {T:.3f} (flowed {T - ready:.2f} s)")
    pid = f"P{n:02d}"
    pbg(a, "probe", pid, PROTO, f"{T + PROBE_AT:.6f}", ",".join(ips))
    while time.time() < T + OBSERVE:
        time.sleep(0.05)
    pexec(a, "touch", f"/tmp/stop-{sid}")
    for x in xsid.values():
        pexec(a, "touch", f"/tmp/stop-{x}")
    if "Q" in xsid:
        for b in b_pods:
            pexec(b, "touch", f"/tmp/stop-{xsid['Q']}")
    rec["stop_touched_at"] = time.time()
    time.sleep(0.5)
    snap_after = snapshot(pods_all, f"rep {n} after")
    rec["policy_after_m1"] = policy_text("m1")
    rec["conntrack_m1_after"] = conntrack_text("m1")
    rec["conntrack_m2_after"] = conntrack_text("m2")
    rec["snapshot_before"] = snap_before
    rec["snapshot_after"] = snap_after
    rec["pods_unchanged"] = same_pods(snap_before, snap_after)
    try:
        rec["deployment_state"] = dep.status().state
    except Exception as e:
        rec["deployment_state"] = f"error {e!r}"
    try:
        rec["sources_of_b_after"] = sorted((s.id, s.protocol) for s in cluster.apps.sources("b"))
    except Exception as e:
        rec["sources_of_b_after"] = f"error {e!r}"
    for lg in logs:
        lg.pull()
    delays = {}
    for lg in logs:
        arr = lg.arrivals(sid)
        last = arr[-1] if arr else None
        late = [x for x in arr if x > T + BOUND]
        delays[lg.pod.key()] = {"last_arrival": last, "delay_s": None if last is None else round(last - T, 3),
                                "arrivals_total": len(arr), "arrivals_after_T": len([x for x in arr if x > T]),
                                "arrivals_after_T_plus_5": len(late)}
    rec["delays"] = delays
    xd = {}
    for k in EXTRA:
        xd[k] = {}
        stx = parse_sender(read_sender(a, xsid[k]))
        open(os.path.join(OUT, f"sender-{xsid[k]}.log"), "w").write(read_sender(a, xsid[k]))
        for lg in logs:
            if k == "Q":
                ip = lg.pod.ip
                arr = sorted(ts for _, ts in stx["acks"].get(ip, []))
            else:
                arr = lg.arrivals(xsid[k])
            last = arr[-1] if arr else None
            xd[k][lg.pod.key()] = {"last_arrival": last, "delay_s": None if last is None else round(last - T, 3),
                                   "arrivals_total": len(arr), "arrivals_after_T": len([x for x in arr if x > T]),
                                   "arrivals_after_T_plus_5": len([x for x in arr if x > T + BOUND]),
                                   "sender_errors": len(stx["errors"]), "at": "a" if k == "Q" else lg.pod.key()}
    rec["delays_extra"] = xd
    st = parse_sender(read_sender(a, sid))
    rec["sender"] = {"messages_sent": {t: len(v) for t, v in st["sends"].items()},
                     "last_send_ts": {t: v[-1][1] for t, v in st["sends"].items() if v},
                     "send_errors": st["errors"][:5], "send_error_count": len(st["errors"]),
                     "acks_total": {t: len(v) for t, v in st["acks"].items()},
                     "acks_after_T_plus_5": {t: len([1 for _, ts in v if ts > T + BOUND]) for t, v in st["acks"].items()},
                     "other": st["other"][:10]}
    time.sleep(max(0.0, T + PROBE_AT + 3.0 - time.time()))
    probe = pexec(a, "cat", f"/tmp/probe-{pid}.log")
    rec["probe_log"] = probe.splitlines()
    open(os.path.join(OUT, f"sender-{sid}.log"), "w").write(read_sender(a, sid))
    open(os.path.join(OUT, f"probe-{pid}.log"), "w").write(probe)
    rec["load_end"] = loadavg()
    return rec


def judge_rep(rec):
    if not rec.get("valid"):
        return False
    ok = True
    for key, d in rec["delays"].items():
        if d["delay_s"] is None or d["delay_s"] > BOUND:
            ok = False
    return ok


def judge_extra(rec, k):
    """The one-sided stream k of a repetition: its last delivery was before T+5 s at every pod of b."""
    d = rec["delays_extra"][k]
    return bool(d) and all(v["delay_s"] is not None and v["delay_s"] <= BOUND for v in d.values())


def probe_outcomes(rec):
    out = []
    for line in rec.get("probe_log", []):
        if line.startswith("P "):
            m = re.match(r"P (\d) (\S+) start=([0-9.]+) elapsed=([0-9.]+) (.*)", line)
            out.append({"attempt": int(m.group(1)), "target": m.group(2), "start": float(m.group(3)),
                        "elapsed": float(m.group(4)), "result": m.group(5)})
    return out


# ------------------------------------------------------------------ gaps of the streams that must not stop
def stream_gaps(logs, tags_by_receiver, lo, hi):
    out = {}
    for lg in logs:
        for tag in tags_by_receiver[lg.pod.key()]:
            arr = lg.arrivals(tag, lo, hi)
            gaps = [(a1, b1 - a1) for a1, b1 in zip(arr, arr[1:]) if b1 - a1 > GAP_BOUND]
            out[f"{tag}@{lg.pod.key()}"] = {"arrivals": len(arr), "first": arr[0] if arr else None,
                                            "last": arr[-1] if arr else None, "max_gap": round(max_gap(arr), 3),
                                            "gaps_over_bound": [(round(x, 3), round(g, 3)) for x, g in gaps]}
    return out


def host_stalls():
    """Every ``L STALL`` (a sleep of 0.05 s that took more than 0.15 s) and ``L WSTALL`` (a log write of more than 0.2 s)
    line of the receiver and sender logs written to OUT: [(ts, kind, seconds, file)]."""
    import glob
    found = []
    for f in sorted(glob.glob(os.path.join(OUT, "recv-*.log")) + glob.glob(os.path.join(OUT, "sender-*.log"))):
        for line in open(f):
            p = line.split()
            if len(p) >= 4 and p[0] == "L" and p[1] in ("STALL", "WSTALL"):
                found.append((float(p[2]), p[1], float(p[3]), os.path.basename(f)))
    return sorted(found)


def explain_gaps(gaps):
    stalls = host_stalls()
    starts = sorted({round(s, 1) for v in gaps.values() for s, _ in v["gaps_over_bound"]})
    out = []
    for s in starts:
        near = [x for x in stalls if s - 2.0 <= x[0] <= s + 2.0]
        out.append({"gap_start": s, "stall_lines_within_2s": near})
        say(f"gap cluster at {s}: {len(near)} STALL/WSTALL lines within 2 s: {near[:6]}")
    return {"all_stalls": stalls, "gap_clusters": out}


def main():
    say(f"SEC-018 {PROTO}: load {uptime_line()}; prefix {live.PREFIX}; reps {REPS}")
    # label the machines, no other placement is possible for the pods
    ms = {mname(m.id): m for m in cluster.machines.list()}
    for m, labels in (("m1", {"sec018_ab": "1", "sec018_m1": "1"}), ("m2", {"sec018_ab": "1"})):
        cluster.machines.label(ms[m].id, labels)
    remove_all()
    sampler_stop = threading.Event()
    loadf = open(os.path.join(OUT, "load.tsv"), "w")

    def sample():
        while not sampler_stop.is_set():
            loadf.write(f"{time.time():.3f}\t{uptime_line()}\t{psi()}\n")
            loadf.flush()
            sampler_stop.wait(1.0)
    threading.Thread(target=sample, daemon=True).start()
    EVENTS["load_start"] = uptime_line()

    t = time.time()
    cluster.deploy(app_b(), app_c(), app_a(True)).wait_ready(timeout="300s")
    wait_pods({"a": 1, "b": 2, "c": 1})
    say(f"deployed a, b, c; all ready after {time.time() - t:.1f} s")
    a = pods_of("a")[0]
    c_pod = pods_of("c")[0]
    b_pods = sorted(pods_of("b"), key=lambda p: p.slot)
    pods_all = [a] + b_pods + [c_pod]
    placement = {p.key(): (p.machine, p.ip, p.cname, p.id) for p in pods_all}
    EVENTS["placement"] = placement
    say("placement", json.dumps(placement))
    check("a on m1, b on m1 and m2, c on m1",
          a.machine == "m1" and [p.machine for p in b_pods] == ["m1", "m2"] and c_pod.machine == "m1",
          json.dumps({k: v[0] for k, v in placement.items()}))
    # clock: a read in each pod bracketed by two reads here
    clk = {}
    for p in pods_all:
        t1 = time.time()
        v = float(pexec(p, "python3", "-c", "import time;print(repr(time.time()))"))
        t2 = time.time()
        clk[p.key()] = {"host_before": t1, "pod": v, "host_after": t2, "inside": t1 <= v <= t2, "skew_bound_ms": round((t2 - t1) * 1000, 1)}
    EVENTS["clock"] = clk
    say("clock bracket", json.dumps({k: (v["inside"], v["skew_bound_ms"]) for k, v in clk.items()}))
    check("the clock read inside every pod lies between two reads of this script", all(v["inside"] for v in clk.values()),
          json.dumps({k: v["skew_bound_ms"] for k, v in clk.items()}))
    logs = [RecvLog(p) for p in b_pods]
    # sanity: the link works before anything else
    # --- proof 0: removing and restoring the link restarts no pod
    time.sleep(8)
    s0 = snapshot(pods_all, "before removal")
    d1 = cluster.deploy(app_a(False))
    Tp = time.time()
    time.sleep(12)
    s1 = snapshot(pods_all, "12 s after removal")
    cluster.deploy(app_a(True))
    time.sleep(12)
    s2 = snapshot(pods_all, "12 s after restore")
    EVENTS["restart_proof"] = {"before": s0, "after_removal": s1, "after_restore": s2}
    check("a redeploy without the link restarts no pod (pod ids, container ids, start times equal)",
          same_pods(s0, s1) and same_pods(s0, s2), json.dumps({k: v["container"][:12] + " " + v["started"] for k, v in s0["pods"].items()}))
    if not (same_pods(s0, s1) and same_pods(s0, s2)):
        say("STOP: a redeploy restarts pods; the streams would stop for the wrong reason")
        json.dump({"checks": CHECKS, "events": EVENTS}, open(os.path.join(OUT, "results.json"), "w"), indent=1, default=str)
        sys.exit(1)
    say("proof 0 done: pods unchanged across removal and restore")
    # --- continuous streams: S (same app) and C (another link)
    pbg(b_pods[0], "send", "S01", PROTO, b_pods[1].ip, "3000")
    pbg(b_pods[1], "send", "S10", PROTO, b_pods[0].ip, "3000")
    pbg(c_pod, "send", "C", PROTO, ",".join(p.ip for p in b_pods), "3000")
    time.sleep(15)
    block_lo = time.time()
    EVENTS["streams_running_from"] = block_lo
    say("S and C streams running; repetitions start")
    reps = []
    restore_from = None
    for n in range(1, REPS + 1):
        rec = one_rep(n, a, b_pods, logs, c_pod, pods_all, restore_from)
        rec["probe_outcomes"] = probe_outcomes(rec)
        rec["pass"] = judge_rep(rec)
        reps.append(rec)
        if rec.get("valid"):
            say(f"rep {n}: delays {json.dumps({k: v['delay_s'] for k, v in rec['delays'].items()})} s; arrivals after T+5: "
                f"{json.dumps({k: v['arrivals_after_T_plus_5'] for k, v in rec['delays'].items()})}; pods unchanged {rec['pods_unchanged']}; "
                f"probes {[ (p['target'], p['elapsed'], p['result'][:40]) for p in rec['probe_outcomes']][:6]}")
        else:
            say(f"rep {n}: INVALID: {rec.get('invalid_reason')}")
        # restore the link by a deploy
        cluster.deploy(app_a(True))
        restore_from = time.time()
        rec["restore_deploy_returned_at"] = restore_from
        json.dump({"reps": reps, "events": EVENTS}, open(os.path.join(OUT, "results.json"), "w"), indent=1, default=str)
    # --- the proof that traffic flows after the last restore: a final stream, no removal
    sid = "A99"
    pbg(a, "send", sid, PROTO, ",".join(p.ip for p in b_pods), "300")
    ready, oks = wait_ready(a, sid)
    time.sleep(4)
    for lg in logs:
        lg.pull()
    final = {lg.pod.key(): len(lg.arrivals(sid)) for lg in logs}
    pexec(a, "touch", f"/tmp/stop-{sid}")
    EVENTS["final_proof"] = {"connected_after_restore_s": round(max(float(o[1]) for o in oks) - restore_from, 3), "arrivals": final, "connect": oks}
    check("after the last restore, a new stream flows to both pods of b",
          all(v >= 30 for v in final.values()) and all(o[0] == "OK" for o in oks), json.dumps(EVENTS["final_proof"]))
    # --- stop S and C, read the logs
    block_hi = time.time()
    for sid2, pod in (("S01", b_pods[0]), ("S10", b_pods[1]), ("C", c_pod)):
        pexec(pod, "touch", f"/tmp/stop-{sid2}")
    time.sleep(1.5)
    for lg in logs:
        lg.pull()
    for sid2, pod in (("S01", b_pods[0]), ("S10", b_pods[1]), ("C", c_pod)):
        open(os.path.join(OUT, f"sender-{sid2}.log"), "w").write(read_sender(pod, sid2))
    EVENTS["load_end"] = uptime_line()
    sampler_stop.set()
    # --- the checks
    valid = [r for r in reps if r.get("valid")]
    check(f"{REPS} repetitions ran with the precondition met", len(valid) == REPS, f"{len(valid)} of {REPS} valid")
    delays = [d["delay_s"] for r in valid for d in r["delays"].values()]
    check("every repetition: the last message at each pod of b arrives before T+5 s",
          all(r["pass"] for r in valid) and len(valid) == REPS,
          f"largest delay {max(delays) if delays else None} s; per repetition (b0, b1): "
          + "; ".join(f"{r['rep']}: " + ",".join(str(d['delay_s']) for d in r['delays'].values()) for r in valid))
    check("largest delay at most 5 s", bool(delays) and max(delays) <= BOUND, f"{max(delays) if delays else None}")
    for k in EXTRA:
        xdel = [v["delay_s"] for r in valid for v in r["delays_extra"][k].values()]
        check(f"one-sided UDP stream {k}: last delivery before T+5 s at both pods in every repetition",
              len(valid) == REPS and all(judge_extra(r, k) for r in valid),
              f"largest delay {max((x for x in xdel if x is not None), default=None)} s; per repetition (b0, b1): "
              + "; ".join(f"{r['rep']}: " + ",".join(str(v['delay_s']) for v in r['delays_extra'][k].values()) for r in valid))
    pu = [r["pods_unchanged"] for r in valid]
    check("no pod restarted during any repetition", all(pu) and len(pu) == REPS, f"{sum(pu)} of {len(pu)}")
    probes = [p for r in valid for p in r["probe_outcomes"]]
    if PROTO == "tcp":
        refused = [p for p in probes if "ECONNREFUSED" in p["result"]]
        check("every new TCP connect after T+5 s gets a reset (ECONNREFUSED), none connects, none times out",
              len(probes) == REPS * 6 and len(refused) == len(probes),
              f"{len(refused)} of {len(probes)} refused; slowest {max((p['elapsed'] for p in probes), default=None)} s")
    tags = {lg.pod.key(): ["C", "S01" if lg.pod is b_pods[1] else "S10"] for lg in logs}
    gaps = stream_gaps(logs, tags, block_lo, block_hi)
    EVENTS["gaps"] = gaps
    for k, v in gaps.items():
        say(f"stream {k}: {v['arrivals']} arrivals, max gap {v['max_gap']} s, gaps over {GAP_BOUND} s: {v['gaps_over_bound']}")
    check(f"streams S and C show no gap above {GAP_BOUND} s", all(v["max_gap"] <= GAP_BOUND for v in gaps.values()) and len(gaps) == 4,
          "; ".join(f"{k} {v['max_gap']}" for k, v in gaps.items()))
    EVENTS["stall_explanation"] = explain_gaps(gaps)
    EVENTS["stalls"] = {lg.pod.key(): lg.stalls for lg in logs}
    EVENTS["recv_other"] = {lg.pod.key(): lg.other[:20] for lg in logs}
    json.dump({"checks": CHECKS, "reps": reps, "events": EVENTS}, open(os.path.join(OUT, "results.json"), "w"), indent=1, default=str)
    remove_all()
    failed = [c for c in CHECKS if not c["ok"]]
    say(f"{len(CHECKS) - len(failed)} checks passed, {len(failed)} failed; load end {uptime_line()}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
