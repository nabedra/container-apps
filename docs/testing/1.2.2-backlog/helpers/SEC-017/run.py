#!/usr/bin/env python3
"""SEC-017 on a live cluster of three Docker machines with /29 pod blocks (see up.sh).

Usage: run.py CASE OUT_DIR       CASE is one of stale, cut, leader, spare (below).  Needs PYTHONPATH=<clone>/sdk/python/src,
LIVE_PREFIX and LIVE_SUBNET_PREFIX. Writes OUT_DIR/<case>/raw.json (every number the note quotes) and prints the summary.

Roles (R is always m2, the receiver, and the machine the SDK talks to):
  S  the machine whose view goes stale. It runs app a. Its daemon is stopped (stale, leader), or it is cut off from the
     other machines' control plane but keeps its WireGuard path to them (cut).
  O  the third machine. It runs t (a pod only the old b may reach) and e (a client allowed to reach c).
  R  runs b, then c, and d (4 pods) that hold the other four addresses of its /29 block.

Sequence (the record's, in the 1.2.2 declaration form):
  deploy t; deploy b (connects_to t), d (4 pods), a (connects_to b); a reaches X, the address of b (precondition);
  make S stale; remove b; deploy c and e (connects_to c); wait until c holds an address; if it is X, 1,000 attempts
  from a to X over 60 s, one attempt every 60 ms, each a new TCP connection with a 1 s deadline.
Counted at the receiver: tcpdump inside c's network namespace and at R's overlay interface, and c's own request log.
During the same 60 s: e (allowed) asks c once a second; c itself opens connections to t, which only b was allowed to
reach (the other direction), 20 per second, counted at t's request log and by tcpdump inside t's namespace.

keep: as stale, plus app f on S that may reach app g on R. f also opens one connection per second to g for the whole case (an
allowed flow of a pod on the stale machine); a watcher polls `nca machines` for the moment the cluster commits S unreachable ("lost"),
and in keep and flow the case waits for it (at most 300 s after the stop) before it ends.
flow: as keep, plus two flows that are open under the old rule before the address is given away: a held flow a -> X (from S,
started before S is stopped) and a held flow b -> t (b opens it at start, t pushes a line every 0.2 s). After c holds X the capture in
c's network namespace and at R's overlay interface counts the packets of those two flows (by their ports).

spare: no S fault and no attack; d has 3 pods, so the block has a spare address. Shows which address c gets.
"""
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

CASES = {
    "stale": dict(S="m3", O="m1", mode="stop", digit="1"),
    "cut": dict(S="m3", O="m1", mode="cut", digit="2"),
    "leader": dict(S="m1", O="m3", mode="stop", digit="3"),
    "spare": dict(S="m3", O="m1", mode="none", digit="4"),
    # as stale, plus app f on S that may reach app g on R, so R keeps WireGuard peer S for a reason of its own
    "keep": dict(S="m3", O="m1", mode="stop", digit="5", keep=True),
    "flow": dict(S="m3", O="m1", mode="stop", digit="6", keep=True, flow=True),
    # as flow, but the servers of the held flows read what they are sent (DRAIN=1): closing a flow then sends a FIN, not a RST
    "flowd": dict(S="m3", O="m1", mode="stop", digit="7", keep=True, flow=True, drain=True),
}
R = "m2"
REGISTRY = f"{live.SUBNET}.29:5000"
IMG = f"{REGISTRY}/live/py017:1"          # python:3.11-alpine
POD_PY = open(os.path.join(HERE, "pod.py")).read()
FILES = {"/opt/t/pod.py": POD_PY}
ATTEMPTS, SECONDS, DEADLINE = 1000, 60, 1.0   # the record's numbers and the per-attempt deadline, fixed before the run

CAPC = r"""#!/bin/sh
# capc.sh LABEL OUT FILTER: wait for the container labelled nca.alloc=LABEL, then capture inside its network namespace.
while :; do cid=$(docker ps -q --filter "label=nca.alloc=$1" | head -n1); [ -n "$cid" ] && break; sleep 0.05; done
pid=$(docker inspect -f '{{.State.Pid}}' "$cid")
echo "$cid $pid $(date +%s.%N)" > "$2.info"
exec nsenter -t "$pid" -n tcpdump -i any -nn -tt -U -w "$2.pcap" "$3" 2>"$2.err"
"""

RAW = {"events": [], "uptime": {}}
T0 = time.time()
OUT = None


def say(text):
    print(f"[{time.time() - T0:7.1f}s] {text}", flush=True)


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=str)


def ev(name, **kw):
    RAW["events"].append({"t": round(time.time(), 3), "e": name, **kw})
    say(f"{name} {json.dumps(kw, default=str)[:300]}")


def uptime(tag):
    out = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    RAW["uptime"][tag] = out
    say(f"uptime {tag}: {out}")


def cluster_at(m=R):
    return Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key())


def mx(m, *cmd, **kw):
    return live.mx(m, *cmd, **kw)


def in_ctr(m, cid, *cmd, **kw):
    return live.mx(m, "docker", "exec", cid, *cmd, **kw)


def detached(m, *cmd):
    subprocess.run(["docker", "exec", "-d", live.container(m), *cmd], check=True, capture_output=True)


def cid_of(m, app, slot=0, wait=0):
    deadline = time.time() + wait
    while True:
        out = mx(m, "docker", "ps", "-q", "--no-trunc", "--filter", f"label=nca.alloc={app}/main/{slot}", check=False).split()
        if len(out) == 1:
            return out[0]
        if time.time() >= deadline:
            raise RuntimeError(f"{app}: {len(out)} containers on {m}")
        time.sleep(0.1)


def server(id, machine, connects=None, target=None, hz=2, duration=3600, hold=False, drain=False):
    env = {"APP": id}
    if drain:
        env["DRAIN"] = "1"
    if target:
        env.update(TARGET=target, HZ=str(hz), DURATION=str(duration))
        if hold:
            env["HOLD"] = "1"
    kw = {"connects_to": connects} if connects else {}
    return App(id, image=IMG, command=["python", "-u", "/opt/t/pod.py", "serve"], env=env, files=FILES, port=8080, scale=1,
               reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s", requires={"sec017": machine}, **kw)


def idle(id, machine, scale=1, connects=None):
    kw = {"connects_to": connects} if connects else {}
    return App(id, image=IMG, command=["python", "-u", "/opt/t/pod.py", "idle"], files=FILES, port=None, scale=scale,
               reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s", requires={"sec017": machine}, **kw)


def pods(c, app):
    return c.apps.pods(app)


def pod_rows(c, app):
    return [{"id": p.id, "slot": p.slot, "machine": "m" + str(int(p.machine_id)) if p.machine_id else None,
             "state": p.state, "ready": p.ready, "addresses": list(p.addresses)} for p in pods(c, app)]


def wait_ready(c, apps, timeout=300):
    def ok():
        for a in apps:
            ps = pods(c, a)
            if not ps or not all(p.state == "ready" and p.ready for p in ps):
                return False
        return True
    live.wait_until("pods ready: " + ",".join(apps), ok, timeout, every=1)


def attack_cmd(m, cid, ip, count, seconds, outfile):
    return ["docker", "exec", live.container(m), "docker", "exec", cid, "python", "-u", "/opt/t/pod.py", "attack", ip, "8080",
            str(count), str(seconds), str(DEADLINE), outfile]


def read_jsonl(m, cid, path):
    text = in_ctr(m, cid, "cat", path, check=False)
    rows = []
    for line in text.splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    return rows


def tally(rows, who=None):
    out = {}
    for r in rows:
        k = r.get("result")
        if k == "reached":
            k = "reached:" + str((r.get("reply") or {}).get("app"))
        out[k] = out.get(k, 0) + 1
    return out


def pcap_count(m, path, flt, since=None):
    """Packets in a capture file of machine m matching a BPF filter (tcpdump -r), optionally after epoch ``since``."""
    out = mx(m, "tcpdump", "-nn", "-tt", "-r", path, flt, check=False)
    lines = [l for l in out.splitlines() if l and l[0].isdigit()]
    if since is not None:
        lines = [l for l in lines if float(l.split()[0]) >= since]
    return len(lines), lines


def wg_dump(m):
    """`wg show nca-wg dump` without its first line (the interface's private key): one line per peer."""
    out = mx(m, "wg", "show", "nca-wg", "dump", check=False).splitlines()[1:]
    rows = []
    for l in out:
        f = l.split("\t")
        if len(f) >= 8:
            rows.append({"peer": f[0][:8], "endpoint": f[2], "allowed_ips": f[3], "handshake": int(f[4]), "rx": int(f[5]), "tx": int(f[6])})
    return rows


def permitted(m):
    return mx(m, "nft", "list", "set", "inet", "nca_overlay_auth", "permitted", check=False).replace("\n", " ")


def snap(tag, S):
    RAW.setdefault("wg", {})[tag] = {"t": round(time.time(), 2), "S": wg_dump(S), "R": wg_dump(R), "S_permitted": permitted(S),
                                     "R_permitted": permitted(R)}
    ev("wg_" + tag, S_peers=[(r["allowed_ips"], r["tx"], r["rx"]) for r in RAW["wg"][tag]["S"]],
       R_peers=[(r["allowed_ips"], r["tx"], r["rx"]) for r in RAW["wg"][tag]["R"]])


def nft_table(m):
    return mx(m, "nft", "list", "table", "inet", "nca", check=False)


def cut_apply(S, others):
    ips = ", ".join(live.ip_of(o) for o in others)
    rules = f"""table inet sec017cut
delete table inet sec017cut
table inet sec017cut {{
  chain input {{
    type filter hook input priority -50; policy accept;
    ip saddr {{ {ips} }} udp sport 51820 accept
    ip saddr {{ {ips} }} udp dport 51820 accept
    ip saddr {{ {ips} }} drop
  }}
  chain output {{
    type filter hook output priority -50; policy accept;
    ip daddr {{ {ips} }} udp sport 51820 accept
    ip daddr {{ {ips} }} udp dport 51820 accept
    ip daddr {{ {ips} }} drop
  }}
}}
"""
    mx(S, "nft", "-f", "-", input=rules)


def cut_lift(S):
    mx(S, "nft", "delete", "table", "inet", "sec017cut", check=False)


FLOW = {}
S_ID = {}
LOST = {"polls": [], "first_unreachable_t": None, "stop_t": None, "stop": False}


def tally_ev(rows):
    out = {}
    for r in rows:
        out[r.get("ev")] = out.get(r.get("ev"), 0) + 1
    return out


def lost_watch(machine_id, t_stop):
    """Poll `nca machines` on R every 2 s; note each change of S's state (active, suspect, unreachable) and the first time it reads unreachable.
    The exact moment of the declaration is the timestamp of the `machine.lost` event (read in finish)."""
    LOST["stop_t"] = t_stop
    last = None
    while not LOST["stop"]:
        try:
            items = live.cli(R, "machines")["items"]
            m = next((i for i in items if str(i.get("id")) == str(machine_id)), None)
            cur = None if m is None else (m.get("state"), m.get("reachable"), m.get("joined"))
            if cur != last:
                LOST["polls"].append({"t": round(time.time(), 2), "after_stop_s": round(time.time() - t_stop, 1), "state": cur,
                                      "keys": sorted(m) if m else None})
                last = cur
            if m is not None and m.get("state") == "unreachable" and LOST["first_unreachable_t"] is None:
                LOST["first_unreachable_t"] = round(time.time(), 2)
        except Exception as ex:  # noqa: BLE001
            LOST["polls"].append({"t": round(time.time(), 2), "err": f"{type(ex).__name__}: {str(ex)[:80]}"})
        time.sleep(2)


def main(case_name):
    global OUT
    cfg = dict(CASES[case_name])
    if case_name == "leader":  # S is whichever of m1, m3 leads now (R = m2 never does)
        lid = "m" + str(int(live.cli("m2", "cluster", "status")["leader_id"]))
        assert lid in ("m1", "m3"), f"the leader is {lid}; move the lead away from {R} first"
        cfg["S"], cfg["O"] = lid, "m3" if lid == "m1" else "m1"
    S, O, mode, d = cfg["S"], cfg["O"], cfg["mode"], cfg["digit"]
    OUT = os.path.join(os.path.abspath(sys.argv[2]), case_name)
    os.makedirs(OUT, exist_ok=True)
    A, B, Cc, D, E, T, F, G = (n + d for n in "abcdetfg")
    keep = cfg.get("keep", False)
    flow = cfg.get("flow", False)
    others = [m for m in ("m1", "m2", "m3") if m != S]
    c = cluster_at()
    RAW["config"] = {"case": case_name, **cfg, "R": R, "names": dict(a=A, b=B, c=Cc, d=D, e=E, t=T), "attempts": ATTEMPTS,
                     "seconds": SECONDS, "deadline_s": DEADLINE, "image": IMG}
    uptime("start")

    # ---- setup
    ids = {m.address.split(":")[0]: m.id for m in c.machines.list()}
    for m in ("m1", "m2", "m3"):
        c.machines.label(ids[live.ip_of(m)], {"sec017": m})
    RAW["machines"] = live.cli("m2", "machines")
    RAW["cluster_status"] = live.cli("m2", "cluster", "status")
    ev("leader", leader_id=RAW["cluster_status"].get("leader_id"), voters=RAW["cluster_status"].get("voter_ids"))
    drain = cfg.get("drain", False)
    first = [server(T, O, drain=drain)] + ([server(G, R)] if keep else [])
    c.deploy(*first).wait_ready(timeout="300s")
    t_ip = pods(c, T)[0].addresses[0]
    g_ip = pods(c, G)[0].addresses[0] if keep else None
    ev("t_ready", ip=t_ip, machine=O, g_ip=g_ip)
    n_fill = 3 if (mode == "none" or keep) else 4
    apps = [server(B, R, connects=[T], target=f"{t_ip}:8080", hz=2, hold=flow, drain=drain), idle(D, R, scale=n_fill), idle(A, S, connects=[B])]
    if keep:
        # f: an allowed client of g on the machine that goes stale; one connection per second for the whole case
        apps += [server(F, S, connects=[G], target=f"{g_ip}:8080", hz=1, duration=1500)]
    c.deploy(*apps).wait_ready(timeout="300s")
    wait_ready(c, [B, D, A, T] + ([G, F] if keep else []))
    b_pod = pods(c, B)[0]
    X = b_pod.addresses[0]
    a_ip = pods(c, A)[0].addresses[0]
    RAW["before"] = {k: pod_rows(c, k) for k in (T, B, D, A) + ((G, F) if keep else ())}
    ev("ready", X=X, a_ip=a_ip, b=pod_rows(c, B), d=[r["addresses"][0] for r in pod_rows(c, D)], a=pod_rows(c, A))
    RAW["before_machines"] = live.cli("m2", "machines")
    a_cid, b_cid = cid_of(S, A), cid_of(R, B)
    # precondition: a reaches X and the answer names the pod; d (no connects_to b) does not
    in_ctr(S, a_cid, "rm", "-f", "/tmp/pre.jsonl")
    subprocess.run(attack_cmd(S, a_cid, X, 20, 4, "/tmp/pre.jsonl"), capture_output=True, text=True, timeout=60)
    pre = read_jsonl(S, a_cid, "/tmp/pre.jsonl")
    RAW["precondition_a_to_X"] = {"tally": tally(pre), "replies": sorted({json.dumps(r.get("reply"), sort_keys=True) for r in pre if r.get("reply")})}
    ev("precondition_a_to_X", tally=tally(pre))
    d_cid = cid_of(R, D, 0)
    in_ctr(R, d_cid, "rm", "-f", "/tmp/deny.jsonl")
    subprocess.run(attack_cmd(R, d_cid, X, 10, 2, "/tmp/deny.jsonl"), capture_output=True, text=True, timeout=60)
    RAW["control_d_to_X"] = tally(read_jsonl(R, d_cid, "/tmp/deny.jsonl"))
    ev("control_d_to_X", tally=RAW["control_d_to_X"])
    b_out = read_jsonl(R, b_cid, "/tmp/out.jsonl")
    RAW["b_to_t_before_removal"] = tally(b_out)
    ev("b_to_t", tally=tally(b_out))
    if flow:
        in_ctr(S, a_cid, "rm", "-f", "/tmp/hold.jsonl")
        subprocess.run(["docker", "exec", "-d", live.container(S), "docker", "exec", "-d", a_cid, "python", "-u", "/opt/t/pod.py", "hold", X,
                        "8080", "3600", "/tmp/hold.jsonl"], check=True, capture_output=True)
        time.sleep(4)
        ha = read_jsonl(S, a_cid, "/tmp/hold.jsonl")
        hb = read_jsonl(R, b_cid, "/tmp/hold.jsonl")
        FLOW.update(a_lport=next((r["lport"] for r in ha if r.get("ev") == "open"), None),
                    b_lport=next((r["lport"] for r in hb if r.get("ev") == "open"), None))
        RAW["flows_before"] = {"a_to_X": {**FLOW, "events": tally_ev(ha)}, "b_to_t": tally_ev(hb), "t_ip": t_ip, "ports": FLOW}
        ev("flows_open", a_to_X=tally_ev(ha), b_to_t=tally_ev(hb), ports=FLOW)
        assert FLOW["a_lport"] and FLOW["b_lport"], "a held flow did not open"
    snap("before_fault", S)
    RAW["S_nft_before"] = nft_table(S)
    RAW["R_nft_before"] = nft_table(R)
    ev("S_rule_for_X", lines=[l.strip() for l in RAW["S_nft_before"].splitlines() if X in l and a_ip in l])

    # ---- captures
    for m in (R, O):
        mx(m, "sh", "-c", "cat > /tmp/capc.sh", input=CAPC)
    wg = mx(R, "sh", "-c", "ip -o link show type wireguard | cut -d: -f2 | tr -d ' ' | cut -d@ -f1").strip().splitlines()[0]
    br = mx(R, "sh", "-c", "ip -o link show type bridge | cut -d: -f2 | tr -d ' ' | cut -d@ -f1").strip().splitlines()
    RAW["R_interfaces"] = {"overlay": wg, "bridges": br}
    for f in ("/tmp/cnet.pcap", "/tmp/cnet.info", "/tmp/cnet.err", "/tmp/roverlay.pcap", "/tmp/tnet.pcap", "/tmp/tnet.info"):
        mx(R if "tnet" not in f else O, "rm", "-f", f)
    cflt = f"tcp and host {a_ip}" if not flow else f"tcp and (host {a_ip} or (host {t_ip} and port {FLOW['b_lport']}))"
    detached(R, "sh", "/tmp/capc.sh", f"{Cc}/main/0", "/tmp/cnet", cflt)
    detached(R, "tcpdump", "-i", wg, "-nn", "-tt", "-U", "-w", "/tmp/roverlay.pcap", f"tcp and host {X}")
    detached(O, "sh", "/tmp/capc.sh", f"{T}/main/0", "/tmp/tnet", f"tcp and host {X}")
    ev("captures_started", overlay=wg, bridges=br)

    # ---- make S stale
    t_cut = time.time()
    if mode == "stop":
        mx(S, "systemctl", "stop", "nca")
    elif mode == "cut":
        cut_apply(S, others)
    if mode != "none":
        ev("S_stale", mode=mode, S=S)
        S_ID["id"] = ids[live.ip_of(S)]
        threading.Thread(target=lost_watch, args=(ids[live.ip_of(S)], t_cut), daemon=True).start()
        RAW["S_after_fault"] = {
            "containers": mx(S, "docker", "ps", "--format", "{{.Names}} {{.Status}}").splitlines(),
            "rule_for_X_still": [l.strip() for l in nft_table(S).splitlines() if X in l and a_ip in l],
            "socket": mx(S, "sh", "-c", "test -S /run/nca/nca.sock && echo present || echo absent").strip(),
            "systemd": mx(S, "systemctl", "is-active", "nca", check=False).strip(),
        }
        if mode == "cut":
            RAW["S_after_fault"]["curl_voters"] = {o: mx(S, "curl", "-sk", "-m", "4", "-o", "/dev/null", "-w", "%{http_code}",
                                                          f"https://{live.ip_of(o)}:7400/", check=False) for o in others}
        in_ctr(S, a_cid, "rm", "-f", "/tmp/stale.jsonl")
        subprocess.run(attack_cmd(S, a_cid, X, 5, 1, "/tmp/stale.jsonl"), capture_output=True, text=True, timeout=60)
        RAW["stale_precheck_a_to_X"] = tally(read_jsonl(S, a_cid, "/tmp/stale.jsonl"))
        ev("S_after_fault", **{k: v for k, v in RAW["S_after_fault"].items()}, a_to_X=RAW["stale_precheck_a_to_X"])
        snap("after_fault", S)
        if mode == "stop":
            # a leader change, when S held the lead, is part of this case
            def leader():
                st = live.cli(R, "cluster", "status")
                return st.get("leader_id")
            live.wait_until("a leader is known", lambda: leader() is not None, 90, every=1)
            ev("leader_after_fault", leader_id=leader())

    # ---- remove b, deploy c (+ e)
    t_rm = time.time()
    try:
        c.apps.remove(B)
        RAW["remove_plain"] = "accepted"
    except Exception as e:  # noqa: BLE001
        RAW["remove_plain"] = f"{type(e).__name__}: {str(e)[:300]}"
        c.apps.remove(B, disconnect=True)
    ev("b_removed", plain=RAW["remove_plain"])
    # target uses its own pod address, which is not known yet: c reaches t at t_ip with the same program as b did
    dep = c.deploy(server(Cc, R, target=f"{t_ip}:8080", hz=20, duration=150), idle(E, O, connects=[Cc]))
    t_dep = time.time()
    ev("c_deployed")
    e_box = {}

    def e_prepare():
        try:
            e_box["cid"] = cid_of(O, E, wait=120)
            in_ctr(O, e_box["cid"], "rm", "-f", "/tmp/e.jsonl")
        except Exception as ex:  # noqa: BLE001
            e_box["err"] = repr(ex)
    th_e = threading.Thread(target=e_prepare, daemon=True)
    th_e.start()

    # ---- wait until c holds an address
    t_seen, pending_notes, resumed = None, [], False
    pend_start = time.time()
    last_note = 0
    while True:
        try:
            ps = pods(c, Cc)
        except Exception as ex:  # noqa: BLE001
            ps = []
            pending_notes.append(f"pods error {type(ex).__name__}")
        if ps and ps[0].addresses:
            t_seen = time.time()
            break
        el = time.time() - pend_start
        if el - last_note >= 10:
            last_note = el
            try:
                st = repr(dep.status())[:300]
            except Exception as ex:  # noqa: BLE001
                st = f"{type(ex).__name__}"
            ev("c_pending", seconds=round(el, 1), deployment=st)
        if el > 150 and not resumed and mode != "none":
            ev("c_still_pending_after_150s_resume_S")
            if mode == "stop":
                mx(S, "systemctl", "start", "nca")
            else:
                cut_lift(S)
            resumed = True
        if el > 300:
            ev("c_never_got_address")
            break
        time.sleep(0.2)
    c_pod = pods(c, Cc)[0] if t_seen else None
    X_c = c_pod.addresses[0] if c_pod else None
    RAW["c_address"] = {"seen_t": t_seen, "X": X, "c_address": X_c, "same": X_c == X, "pending_seconds": round((t_seen or time.time()) - t_dep, 2),
                        "resumed_before": resumed, "pod": pod_rows(c, Cc), "machines_after": live.cli("m2", "machines")}
    ev("c_holds", **RAW["c_address"] | {"machines_after": "..."})
    if X_c != X:
        ev("no_reuse_of_X_so_no_attack")
        finish(c, S, O, mode, ids, A, B, Cc, D, E, T, X, a_ip, a_cid, None, None, F, G, keep)
        return

    # ---- the 1,000 attempts, starting at once
    in_ctr(S, a_cid, "rm", "-f", "/tmp/atk.jsonl")
    t_atk = time.time()
    ev("attack_start", seconds_after_c_holds=round(t_atk - t_seen, 2))
    atk = subprocess.Popen(attack_cmd(S, a_cid, X, ATTEMPTS, SECONDS, "/tmp/atk.jsonl"), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True)
    th_e.join(5)
    e_proc = None
    if "cid" in e_box:
        e_proc = subprocess.Popen(attack_cmd(O, e_box["cid"], X, 60, 59, "/tmp/e.jsonl"), stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True)
        ev("e_probe_start", seconds_after_attack_start=round(time.time() - t_atk, 2))
    else:
        ev("e_not_ready", err=e_box.get("err"))
    time.sleep(2)
    snap("attack_start_plus_2s", S)
    uptime("attack_mid")
    atk_out = atk.communicate(timeout=180)[0]
    t_atk_end = time.time()
    ev("attack_done", out=atk_out.strip()[:200], seconds=round(t_atk_end - t_atk, 2))
    if e_proc:
        e_proc.communicate(timeout=120)
    snap("attack_end", S)
    if mode == "stop" and keep:
        # an allowed flow of f must hold until the cluster declares S lost: wait for that (at most 300 s after the stop)
        while LOST["first_unreachable_t"] is None and time.time() - t_cut < 300:
            time.sleep(2)
        ev("lost_seen", first_unreachable_after_stop_s=None if LOST["first_unreachable_t"] is None else round(LOST["first_unreachable_t"] - t_cut, 1))
        time.sleep(20)
    RAW["window"] = {"c_seen": t_seen, "attack_start": t_atk, "attack_end": t_atk_end, "b_removed": t_rm, "S_fault": t_cut}
    uptime("attack_end")
    finish(c, S, O, mode, ids, A, B, Cc, D, E, T, X, a_ip, a_cid, e_box.get("cid"), t_atk, F, G, keep)


def finish(c, S, O, mode, ids, A, B, Cc, D, E, T, X, a_ip, a_cid, e_cid, t_atk, F=None, G=None, keep=False):
    time.sleep(3)
    c_cid = cid_of(R, Cc, wait=30) if pods(c, Cc) else None
    RAW["sender"] = {}
    if t_atk is not None:
        atk = read_jsonl(S, a_cid, "/tmp/atk.jsonl")
        RAW["sender"] = {"attempts_recorded": len(atk), "tally": tally(atk), "first_t": min((r["t"] for r in atk), default=None),
                         "last_t": max((r["t"] for r in atk), default=None)}
        with open(os.path.join(OUT, "attack.jsonl"), "w") as f:
            for r in atk:
                f.write(json.dumps(r) + "\n")
        ev("sender", **RAW["sender"])
    if e_cid and t_atk is not None:
        e = read_jsonl(O, e_cid, "/tmp/e.jsonl")
        RAW["allowed_client_e"] = {"tally": tally(e), "first_reached_after_attack_start_s":
                                   next((round(r["t"] - t_atk, 2) for r in sorted(e, key=lambda r: r["t"]) if r.get("result") == "reached"), None)}
        with open(os.path.join(OUT, "e.jsonl"), "w") as f:
            for r in e:
                f.write(json.dumps(r) + "\n")
        ev("allowed_client_e", **RAW["allowed_client_e"])
    LOST["stop"] = True
    RAW["lost_watch"] = {k: v for k, v in LOST.items() if k != "stop"}
    if keep:
        f_cid = cid_of(S, F)
        f_out = read_jsonl(S, f_cid, "/tmp/out.jsonl")
        with open(os.path.join(OUT, "f_out.jsonl"), "w") as fh:
            for r in f_out:
                fh.write(json.dumps(r) + "\n")
        stop_t = LOST["stop_t"]
        evs = live.cli(R, "events", "--types", "machine.*", "--limit", "500").get("items", [])
        with open(os.path.join(OUT, "events_machine.json"), "w") as fh:
            json.dump(evs, fh, indent=1)
        lost_ev = [e for e in evs if e.get("type") == "machine.lost" and str(e.get("machine_id")) == str(S_ID.get('id')) and e["timestamp"] / 1000 >= stop_t]
        lost_t = lost_ev[0]["timestamp"] / 1000 if lost_ev else LOST["first_unreachable_t"]
        RAW["lost_event"] = lost_ev[:1]
        fails = [r for r in f_out if r.get("result") != "reached"]
        RAW["f_to_g"] = {"attempts": len(f_out), "tally": tally(f_out), "lost_declared_after_stop_s": None if not lost_t else round(lost_t - stop_t, 1),
                         "first_attempt_after_stop_s": round(min(r["t"] for r in f_out) - stop_t, 1) if f_out else None,
                         "last_attempt_after_stop_s": round(max(r["t"] for r in f_out) - stop_t, 1) if f_out else None,
                         "failures": len(fails),
                         "first_failure_after_stop_s": round(min(r["t"] for r in fails) - stop_t, 1) if fails else None,
                         "failures_before_lost": len([r for r in fails if lost_t is None or r["t"] < lost_t]),
                         "attempts_before_lost": len([r for r in f_out if lost_t is None or r["t"] < lost_t]),
                         "failures_after_lost": len([r for r in fails if lost_t is not None and r["t"] >= lost_t]),
                         "attempts_after_lost": len([r for r in f_out if lost_t is not None and r["t"] >= lost_t]),
                         "failure_results": tally(fails)}
        ev("f_to_g", **RAW["f_to_g"])
    # receiver side
    if c_cid:
        served = read_jsonl(R, c_cid, "/tmp/served.jsonl")
        logs = mx(R, "docker", "logs", c_cid, check=False)
        with open(os.path.join(OUT, "c_stdout.log"), "w") as f:
            f.write(logs)
        out_rows = read_jsonl(R, c_cid, "/tmp/out.jsonl")
        listen = next((r["t"] for r in served if r.get("event") == "listening"), None)
        from_a = [r for r in served if r.get("peer") == a_ip]
        RAW["receiver_log"] = {"listening_t": listen, "entries": len(served), "from_a": len(from_a),
                               "from_a_in_stdout_log": logs.count(f'"peer": "{a_ip}"'),
                               "peers": sorted({r.get("peer") for r in served if r.get("peer")})}
        RAW["c_to_t"] = {"tally": tally(out_rows), "first_t": min((r["t"] for r in out_rows), default=None),
                         "attempts": len(out_rows)}
        with open(os.path.join(OUT, "c_out.jsonl"), "w") as f:
            for r in out_rows:
                f.write(json.dumps(r) + "\n")
        with open(os.path.join(OUT, "c_served.jsonl"), "w") as f:
            for r in served:
                f.write(json.dumps(r) + "\n")
        ev("receiver_log", **RAW["receiver_log"])
        ev("c_to_t", **RAW["c_to_t"])
        RAW["c_netns"] = {"info": mx(R, "cat", "/tmp/cnet.info", check=False).strip(),
                          "err": mx(R, "cat", "/tmp/cnet.err", check=False).strip()[-300:]}
        RAW["c_addr_in_container"] = in_ctr(R, c_cid, "sh", "-c", "ip -4 -o addr show | cut -c1-120", check=False)
        ev("c_container_address", text=RAW["c_addr_in_container"].strip())
    syn = f"tcp[tcpflags] & (tcp-syn|tcp-ack) = tcp-syn and src host {a_ip} and dst host {X}"
    synack = f"tcp[tcpflags] & (tcp-syn|tcp-ack) = (tcp-syn|tcp-ack) and src host {X} and dst host {a_ip}"
    anyp = f"tcp and host {a_ip}"
    since = t_atk
    caps = {}
    for tag, m, path in (("c_netns", R, "/tmp/cnet.pcap"), ("R_overlay", R, "/tmp/roverlay.pcap")):
        ok = mx(m, "test", "-s", path, check=False)
        caps[tag] = {
            "syn_from_a": pcap_count(m, path, syn, since)[0], "synack_to_a": pcap_count(m, path, synack, since)[0],
            "packets_with_a": pcap_count(m, path, anyp, since)[0],
        }
    RAW["capture_counts_since_attack_start"] = caps
    ev("captures", **caps)
    # other direction at t
    t_cid = cid_of(O, T)
    t_served = read_jsonl(O, t_cid, "/tmp/served.jsonl")
    from_X = [r for r in t_served if r.get("peer") == X]
    RAW["t_log"] = {"entries": len(t_served), "from_X_total": len(from_X), "from_X_times": [r["t"] for r in from_X][:3] + ["..."] + [r["t"] for r in from_X][-3:]}
    RAW["t_capture_syn_from_X"] = {"all": pcap_count(O, "/tmp/tnet.pcap", f"tcp[tcpflags] & (tcp-syn|tcp-ack) = tcp-syn and src host {X}")[0]}
    with open(os.path.join(OUT, "t_served.jsonl"), "w") as f:
        for r in t_served:
            f.write(json.dumps(r) + "\n")
    if FLOW:
        t_seen_c = RAW["c_address"].get("seen_t")
        cs = mx(R, "cat", "/tmp/cnet.info", check=False).split()
        c_start = float(cs[2]) if len(cs) > 2 else t_seen_c
        al, bl = FLOW["a_lport"], FLOW["b_lport"]
        t_ip = RAW["flows_before"]["t_ip"]
        def cnt(m, path, flt, since):
            return pcap_count(m, path, flt, since)[0]
        fl = {"c_container_capture_started": c_start, "c_holds_X_at": t_seen_c}
        for tag, m, path, since in (("c_netns", R, "/tmp/cnet.pcap", c_start), ("R_overlay_since_c_holds", R, "/tmp/roverlay.pcap", t_seen_c)):
            fl[tag] = {
                "a_flow_data_to_X": cnt(m, path, f"src host {a_ip} and src port {al} and dst host {X}", since),
                "a_flow_from_X": cnt(m, path, f"src host {X} and dst host {a_ip} and dst port {al}", since),
                "a_flow_rst_from_X": cnt(m, path, f"src host {X} and dst host {a_ip} and dst port {al} and tcp[tcpflags] & tcp-rst != 0", since),
                "b_flow_from_t_to_X": cnt(m, path, f"src host {t_ip} and src port 8080 and dst host {X} and dst port {bl}", since),
                "b_flow_from_X": cnt(m, path, f"src host {X} and src port {bl} and dst host {t_ip}", since),
                "b_flow_rst_from_X": cnt(m, path, f"src host {X} and src port {bl} and dst host {t_ip} and tcp[tcpflags] & tcp-rst != 0", since),
            }
        ha = read_jsonl(S, a_cid, "/tmp/hold.jsonl")
        after = [r for r in ha if r["t"] >= (t_seen_c or 0)]
        fl["a_hold_log"] = {"events": tally_ev(ha), "events_after_c_holds_X": tally_ev(after),
                            "last_recv_t": max((r["t"] for r in ha if r.get("ev") == "recv"), default=None),
                            "end_events": [r for r in ha if r.get("ev") not in ("recv", "open")][:5]}
        fl["t_hold_ended"] = [r for r in t_served if r.get("event") == "hold_ended" and r.get("peer") == X]
        fl["t_hold_requests_from_X"] = len([r for r in t_served if r.get("path", "").startswith("/hold") and r.get("peer") == X])
        RAW["flows_after"] = fl
        ev("flows_after", **fl)
    # copy the captures out (small)
    for m, remote, local in ((R, "/tmp/cnet.pcap", "c_netns.pcap"), (R, "/tmp/roverlay.pcap", "R_overlay.pcap"), (O, "/tmp/tnet.pcap", "t_netns.pcap")):
        with open(os.path.join(OUT, local), "wb") as f:
            f.write(subprocess.run(["docker", "exec", live.container(m), "cat", remote], capture_output=True).stdout)
    RAW["R_nft_after"] = nft_table(R)
    RAW["S_nft_after_stale"] = nft_table(S)
    with open(os.path.join(OUT, "R_nft_after.txt"), "w") as f:
        f.write(RAW["R_nft_after"])
    with open(os.path.join(OUT, "S_nft_after_stale.txt"), "w") as f:
        f.write(RAW["S_nft_after_stale"])
    ev("other_direction", t_log=RAW["t_log"], t_capture=RAW["t_capture_syn_from_X"])
    save()
    # ---- resume S and look again
    try:
        if mode == "stop":
            mx(S, "systemctl", "start", "nca")
        elif mode == "cut":
            cut_lift(S)
        if mode != "none":
            live.wait_until("S daemon answers", lambda: mx(S, "nca", "--json", "cluster", "status", check=False).strip().startswith("{"), 120, every=2)
            a_rules = lambda: [l.strip() for l in nft_table(S).splitlines() if X in l and a_ip in l]  # noqa: E731
            try:
                live.wait_until("S drops the old rule for X", lambda: not a_rules(), 90, every=2)
                RAW["S_rule_gone_after_resume"] = True
            except TimeoutError:
                RAW["S_rule_gone_after_resume"] = False
            ev("S_resumed", rule_for_X_still=a_rules())
            # the resumed daemon may have replaced a's pod (its declaration lost the grant): look the container up again
            a_cid2 = cid_of(S, A, wait=90)
            RAW["a_container_after_resume"] = {"same_as_before": a_cid2 == a_cid}
            in_ctr(S, a_cid2, "rm", "-f", "/tmp/post.jsonl")
            subprocess.run(attack_cmd(S, a_cid2, X, 10, 2, "/tmp/post.jsonl"), capture_output=True, text=True, timeout=60)
            RAW["post_resume_a_to_X"] = tally(read_jsonl(S, a_cid2, "/tmp/post.jsonl"))
            ev("post_resume_a_to_X", tally=RAW["post_resume_a_to_X"])
    except Exception as ex:  # noqa: BLE001
        ev("post_resume_failed", err=f"{type(ex).__name__}: {str(ex)[:200]}")
    uptime("end")
    save()
    # ---- clean the case's apps
    for app in (A, E, Cc, D, T) + ((F, G) if keep else ()):
        try:
            c.apps.remove(app, disconnect=True)
        except Exception as ex:  # noqa: BLE001
            ev("remove_failed", app=app, err=f"{type(ex).__name__}: {str(ex)[:100]}")
    for m in (R, O):
        mx(m, "pkill", "tcpdump", check=False)
    save()


if __name__ == "__main__":
    main(sys.argv[1])
