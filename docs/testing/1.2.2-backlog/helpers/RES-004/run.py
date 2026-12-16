#!/usr/bin/env python3
"""RES-004 on a live cluster: leave and uninstall leave no network residue.

Runs on the WSL host against a cluster that ``run.sh`` made: m1 (init, ingress), m2 (controller, ingress) and m3
(worker joined with --ingress); m4 is a fixture machine without the daemon. ``snap/m3-0-before-install.txt`` was
taken by run.sh before ``nca install`` on m3. Usage: ``run.py OUT_DIR product|control`` (PYTHONPATH=<clone>/sdk/python/src,
LIVE_PREFIX, LIVE_SUBNET_PREFIX). Exit status 1 when a check fails. The admin key and join tokens are never printed.

Fixed before the run (nothing is changed after seeing a result):
  1. Snapshot of m3 after the join (``1-joined``). Labels: m1 ``res004=m1``, m2 ``res004=m2``, m3 ``res004=m3`` and
     ``pool=tgt``. Apps (flat v3 declarations, ``connects_to`` is the 1.2 form of ``Connection``): ``t1`` (requires
     ``pool=tgt``, so it runs on m3), ``c1`` (requires ``res004=m1``, connects_to t1) and ``c2`` (requires ``res004=m2``,
     connects_to t1), all running agent.py. Precondition: t1's pod is on m3; from inside the pod of c1 (on m1) and of c2
     (on m2) 5 requests each to ``t1.internal:8080/id`` are answered with t1's identity (app, nonce read from inside t1's
     pod, own address = the pod address of the API); the source t1 saw is the caller's pod address.
  2. Snapshots ``2-precondition`` of m1, m2, m3. Pollers start in m1 and m2 (poll.sh, one cycle about every 0.15 s; m1 also
     mpoll.sh for the machine list) for every route, WireGuard allowed-ips line, WireGuard peer of m3's public key,
     neighbour entry and nftables line that mentions m3's block, plus the non-permanent bridge forwarding entries.
  3. ``pool=tgt`` is added to m1 (so t1 can move), ``nca machine drain`` of m3 (no deadline given, 600 s run limit), then
     ``nca machine leave`` on m3. The commit of the removal is the ``timestamp`` of the ``machine.left`` event (and the
     first poll of ``nca machines`` that no longer lists m3). The pollers run until 45 s after the commit.
     Pass: for m1 and m2 the entries (route, allowed-ips, peer of m3's key, neighbour) are gone, and stay gone, no later than 30 s
     after the commit; the poll cycle is at most 0.5 s in the window.
  4. Snapshots ``3-after-leave`` (m1, m2, m3), then ``nca uninstall --purge`` on m3 (exit status and answer), snapshot
     ``4-after-uninstall``. Compared with ``0-before-install`` of m3: bridge network and device, overlay device, routes (all
     tables), rules, neighbours, forwarding entries, WireGuard peers, nftables tables and iptables chains, sysctls, containers,
     units, files under /var/lib/nca, /etc/nca and /run/nca, listening sockets, processes; the binary is reported apart.
  5. m4 is enrolled (fresh worker token, label ``res004=m4``) and takes the freed block (lowest free block, machines.rs:36):
     ``t4`` (requires ``res004=m4``) is deployed, ``c1`` and ``c2`` get ``connects_to [t1, t4]``, and the callers on m1 and m2
     reach t4 (identity, source). The peer entries of the block on m1 and m2 name m4's key and endpoint, not m3's.
  6. m3 installs and joins again (fresh worker token, --ingress): ``active`` within 120 s, its block is recorded, label
     ``res004=m3``, ``t3`` (requires ``res004=m3``) reaches ready, ``c1`` (m1) reaches it. Snapshot ``5-rejoined``.
"""
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
MODE = sys.argv[2] if len(sys.argv) > 2 else "product"
os.makedirs(os.path.join(OUT, "snap"), exist_ok=True)
IMAGE = f"{live.SUBNET}.29:5000/live/py:3.11"
M3 = "0000000000000003"
WINDOW_AFTER_COMMIT = 45.0
BOUND = 30.0
T0 = time.monotonic()
CHECKS = []
RAW = {"mode": MODE}
LOG = open(os.path.join(OUT, "run.log"), "a")
AGENT = open(os.path.join(HERE, "agent.py")).read()


def say(*a):
    line = f"{time.monotonic() - T0:7.1f}s " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def check(name, ok, detail="", judged=True):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail, "judged": judged})
    say(("PASS " if ok else "FAIL ") + ("" if judged else "(observation) ") + name + (": " + detail if detail else ""))


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def uptime():
    return sh(["uptime"]).stdout.strip()


def nca(machine, *args, input=None, timeout=300, check_rc=True):
    """``nca <args>`` on a machine; stdout. Never log the stdout of invite or init (tokens, keys)."""
    return live.mx(machine, "nca", *args, input=input, timeout=timeout, check=check_rc)


def nca_json(machine, *args, **kw):
    return json.loads(nca(machine, "--json", *args, **kw))


# ---------------------------------------------------------------- snapshots
def snap(machine, label):
    src = open(os.path.join(HERE, "snap.sh")).read()
    r = subprocess.run(["docker", "exec", "-i", live.container(machine), "sh", "-s"], input=src,
                       capture_output=True, text=True, timeout=300)
    path = os.path.join(OUT, "snap", f"{machine}-{label}.txt")
    with open(path, "w") as f:
        f.write(r.stdout)
    say(f"snapshot {machine} {label}: {len(r.stdout.splitlines())} lines")
    return parse_snap(r.stdout)


def parse_snap(text):
    sections, name = {}, None
    for line in text.splitlines():
        if line.startswith("### "):
            name = line[4:].strip()
            sections[name] = []
        elif name is not None:
            sections[name].append(line)
    return {k: "\n".join(v) for k, v in sections.items()}


def read_snap(machine, label):
    with open(os.path.join(OUT, "snap", f"{machine}-{label}.txt")) as f:
        return parse_snap(f.read())


def norm_nft(text):
    text = re.sub(r"counter packets \d+ bytes \d+", "counter", text)
    text = re.sub(r"\[\d+:\d+\]", "[0:0]", text)
    text = re.sub(r"on \w+ \w+ +\d+ [\d:]+ \d+", "on DATE", text)
    text = re.sub(r"# (Generated|Completed).*", "", text)
    text = re.sub(r"(to :?|dnat to 127.0.0.11:|sport )\d{4,5}", r"\1PORT", text)
    text = re.sub(r"127\.0\.0\.11:\d{4,5}", "127.0.0.11:PORT", text)
    text = re.sub(r"--sport \d{4,5}|dport 53 -j DNAT --to-destination 127.0.0.11:\d+", "PORTLINE", text)
    return "\n".join(l.rstrip() for l in text.splitlines() if l.strip())


def lines(s):
    return [l for l in s.splitlines() if l.strip()]


# ---------------------------------------------------------------- cluster helpers
def machine_name(address):
    return "m" + str(int(address.split(":")[0].split(".")[3]) - 10)


def containers(machine):
    """{pod address: container id} of the machine's inner Docker."""
    out = live.mx(machine, "sh", "-c",
                  "ids=$(docker ps -q); [ -z \"$ids\" ] || docker inspect -f '{{.Id}} {{range $k,$v := .NetworkSettings.Networks}}{{$v.IPAddress}} {{end}}' $ids")
    found = {}
    for line in out.splitlines():
        parts = line.split()
        for a in parts[1:]:
            found[a] = parts[0]
    return found


def make_app(name, requires=None, connects_to=None):
    return App(name, image=IMAGE, command=["python3", "-u", "/app/agent.py"], port=8080, health="/__nca_health",
               scale=1, env={"APP": name}, requires=requires, connects_to=connects_to or None,
               files={"/app/agent.py": AGENT}, reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="1s")


def ready_pods(cluster, app):
    return [p for p in cluster.apps.pods(app) if p.ready and p.state == "ready"]


def machine_ids(cluster):
    return {m.id: (machine_name(m.address), m.state) for m in cluster.machines.list()}


def pod_ctr(machine, pod):
    ctrs = containers(machine)
    for a in pod.addresses:
        if a in ctrs:
            return ctrs[a]
    raise RuntimeError(f"no container of pod {pod.id} on {machine}")


def pod_identity(machine, pod):
    ctr = pod_ctr(machine, pod)
    return json.loads(live.mx(machine, "docker", "exec", ctr, "cat", "/tmp/agent.json"))


PROBE = r"""
import json, socket, sys, http.client
target, n = sys.argv[1], int(sys.argv[2])
out = {"target": target, "answers": [], "errors": []}
try:
    out["resolved"] = sorted(socket.gethostbyname_ex(target + ".internal")[2])
except Exception as e:
    out["resolved"] = repr(e)
for i in range(n):
    try:
        c = http.client.HTTPConnection(target + ".internal", 8080, timeout=10)
        c.request("GET", "/id")
        r = c.getresponse()
        out["answers"].append({"status": r.status, **json.loads(r.read())})
        c.close()
    except Exception as e:
        out["errors"].append(repr(e))
print(json.dumps(out))
"""


def probe(cluster, caller_app, caller_machine, target_app, target_machine, label, n=5):
    """5 requests from inside the caller's pod to <target>.internal:8080/id; judged against the target's own identity."""
    caller = ready_pods(cluster, caller_app)
    target = ready_pods(cluster, target_app)
    if len(caller) != 1 or len(target) != 1:
        check(f"{label}: one ready pod each", False, f"{caller_app} {len(caller)} {target_app} {len(target)}")
        return None
    cp, tp = caller[0], target[0]
    ident = pod_identity(target_machine, tp)
    ctr = pod_ctr(caller_machine, cp)
    r = subprocess.run(["docker", "exec", "-i", live.container(caller_machine), "docker", "exec", "-i", ctr, "python3", "-", target_app, str(n)],
                       input=PROBE, capture_output=True, text=True, timeout=300)
    if r.returncode:
        check(f"{label}: probe ran", False, r.stderr.strip()[:300])
        return None
    res = json.loads(r.stdout)
    answers = res["answers"]
    good = [a for a in answers if a["status"] == 200 and a["app"] == target_app and a["nonce"] == ident["nonce"]
            and sorted(a["own"]) == sorted(tp.addresses) and a["peer"] in cp.addresses]
    check(f"{label}: {n} of {n} requests answered with the identity of {target_app}'s pod ({tp.id} on {target_machine}, {tp.addresses[0]}); source seen = caller pod {cp.addresses[0]}",
          len(good) == n and not res["errors"], f"{len(good)} of {n}; errors {res['errors'][:2]}; resolved {res['resolved']}")
    RAW.setdefault("probes", []).append({"label": label, "caller": cp.id, "caller_machine": caller_machine, "caller_address": cp.addresses,
                                          "target": tp.id, "target_machine": target_machine, "target_address": tp.addresses,
                                          "target_nonce": ident["nonce"], "result": res})
    return res


def wait_ready(cluster, apps, timeout=240):
    live.wait_until(f"ready pods of {apps}", lambda: all(len(ready_pods(cluster, a)) == 1 for a in apps), timeout, every=2)


def block_of(machine):
    live.wait_until(f"nca0 on {machine}", lambda: live.mx(machine, "ip", "-4", "-o", "addr", "show", "dev", "nca0", check=False).strip() != "", 60, every=1)
    out = live.mx(machine, "sh", "-c", "ip -4 -o addr show dev nca0 | sed -E 's/ +/ /g' | cut -d' ' -f4").strip()
    return out  # e.g. 100.64.2.1/24


# ---------------------------------------------------------------- pollers
def start_pollers(prefix, key):
    for m in ("m1", "m2"):
        for f in ("poll.sh", "mpoll.sh") if m == "m1" else ("poll.sh",):
            subprocess.run(["docker", "cp", os.path.join(HERE, f), f"{live.container(m)}:/root/res004-{f}"], check=True, capture_output=True)
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "/root/res004-poll.sh", prefix, key], check=True)
    subprocess.run(["docker", "exec", "-d", live.container("m1"), "sh", "/root/res004-mpoll.sh", M3], check=True)
    subprocess.run(["docker", "exec", "-d", live.container("m1"), "sh", "-c",
                    "nca --json events --follow --types 'machine.*' 2>&1 | while IFS= read -r l; do printf '%s %s\\n' \"$(date +%s.%N)\" \"$l\"; done > /tmp/res004-events.log"], check=True)
    time.sleep(2)


def stop_pollers():
    for m in ("m1", "m2"):
        live.mx(m, "sh", "-c", "touch /tmp/res004-poll.stop /tmp/res004-mpoll.stop; pkill -f 'events --foll[o]w' || true")
    time.sleep(2)


def fetch(machine, path):
    return live.mx(machine, "cat", path, check=False)


def parse_poll(text):
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 7:
            continue
        d = {kv.split("=")[0]: int(kv.split("=")[1]) for kv in parts[1:]}
        d["t"] = float(parts[0])
        rows.append(d)
    return rows


def main():
    say("uptime at start:", uptime())
    RAW["uptime_start"] = uptime()
    cluster = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    ms = machine_ids(cluster)
    say("machines:", ms)
    check("precondition: m1, m2, m3 active", sorted(ms.values()) == [("m1", "active"), ("m2", "active"), ("m3", "active")], str(ms))
    mrec = {m.id: m for m in cluster.machines.list()}
    check("precondition: m3 is a worker joined with --ingress (machine record ingress true)", getattr(mrec[M3], "ingress", None) is True and getattr(mrec[M3], "role", None) == "worker",
          f"role {getattr(mrec[M3], 'role', None)} ingress {getattr(mrec[M3], 'ingress', None)}")

    snap("m3", "1-joined")
    for m, mid in (("m1", "0000000000000001"), ("m2", "0000000000000002"), ("m3", M3)):
        nca("m1", "machine", "label", mid, f"res004={m}")
    nca("m1", "machine", "label", M3, "pool=tgt")
    t = time.monotonic()
    cluster.deploy(make_app("t1", requires={"pool": "tgt"}), make_app("c1", requires={"res004": "m1"}, connects_to=["t1"]),
                   make_app("c2", requires={"res004": "m2"}, connects_to=["t1"])).wait_ready(timeout="300s")
    wait_ready(cluster, ["t1", "c1", "c2"])
    say(f"deployed t1, c1, c2; ready after {time.monotonic() - t:.1f} s")
    names = {mid: n for mid, (n, _) in machine_ids(cluster).items()}
    for a in ("t1", "c1", "c2"):
        for p in cluster.apps.pods(a):
            say(f"placement {a}: pod {p.id} on {names.get(p.machine_id)} addresses {p.addresses} state {p.state} ready {p.ready}")
    t1 = ready_pods(cluster, "t1")[0]
    check("precondition: t1's pod is on m3", names.get(t1.machine_id) == "m3", f"{names.get(t1.machine_id)} {t1.addresses}")
    RAW["t1_pod"] = {"id": t1.id, "addresses": t1.addresses}
    probe(cluster, "c1", "m1", "t1", "m3", "precondition c1 (m1) -> t1 (m3)")
    probe(cluster, "c2", "m2", "t1", "m3", "precondition c2 (m2) -> t1 (m3)")

    s3 = snap("m3", "2-precondition")
    s1 = snap("m1", "2-precondition")
    s2 = snap("m2", "2-precondition")
    own = block_of("m3")
    prefix = own.split("/")[0].rsplit(".", 1)[0] + "."  # "100.64.2."
    block = prefix + "0/24"
    RAW["block_m3"] = block
    say(f"m3's block: {block} (nca0 {own})")
    pub = live.mx("m3", "wg", "show", "nca-wg", "public-key").strip()
    RAW["m3_public_key"] = pub
    check("precondition m3: bridge device nca0 and overlay device nca-wg", "nca0" in s3["link-names"].split() and "nca-wg" in s3["link-names"].split(), s3["link-names"].replace("\n", " "))
    check("precondition m3: Docker network nca", any(l.startswith("nca ") for l in s3["docker-networks"].splitlines()), s3["docker-networks"].replace("\n", " | "))
    check("precondition m3: peer routes (routes towards the blocks of m1 and m2 over nca-wg)", len([l for l in s3["routes4-all"].splitlines() if "dev nca-wg" in l]) >= 2,
          "; ".join(l for l in s3["routes4-all"].splitlines() if "nca-wg" in l))
    check("precondition m3: WireGuard peers for m1 and m2", len(lines(s3["wireguard-allowed-ips"])) >= 3, s3["wireguard-allowed-ips"].replace("\n", " | "))
    check("precondition m3: firewall tables inet nca and inet nca_overlay_auth", "table inet nca" in s3["nft-tables"].splitlines() and "table inet nca_overlay_auth" in s3["nft-tables"].splitlines(), s3["nft-tables"].replace("\n", " | "))
    check("precondition m3: the ingress proxy container (nca-caddy) and its resolver", "nca-caddy " in s3["docker-containers"] and "nca-caddy-dns " in s3["docker-containers"], s3["docker-containers"].replace("\n", " | "))
    for m, s in (("m1", s1), ("m2", s2)):
        check(f"precondition {m}: route, WireGuard allowed-ips and peer for m3's block {block}", f"{prefix}0/24 dev nca-wg" in s["routes4-all"] and prefix in s["wireguard-allowed-ips"],
              "routes: " + "; ".join(l for l in s["routes4-all"].splitlines() if prefix in l) + " | allowed-ips: " + "; ".join(l for l in s["wireguard-allowed-ips"].splitlines() if prefix in l))
    RAW["pre_entries"] = {m: {"routes": [l for l in s["routes4-all"].splitlines() if prefix in l], "allowed": [l for l in s["wireguard-allowed-ips"].splitlines() if prefix in l],
                              "neigh": [l for l in s["neigh4"].splitlines() if prefix in l]} for m, s in (("m1", s1), ("m2", s2))}

    # ------------------------------------------------------------ drain, leave
    start_pollers(prefix, pub)
    nca("m1", "machine", "label", "0000000000000001", "pool=tgt")
    say("uptime before drain:", uptime())
    t_drain = time.time()
    r = sh(["docker", "exec", live.container("m1"), "nca", "--json", "machine", "drain", M3], timeout=600)
    say(f"drain m3: exit {r.returncode} after {time.time() - t_drain:.1f} s; {r.stdout.strip()[:200]} {r.stderr.strip()[:200]}")
    check("drain of m3 completes (exit 0)", r.returncode == 0, f"exit {r.returncode}")
    pods_after_drain = [(p.id, names.get(p.machine_id)) for p in cluster.apps.pods("t1")]
    say("t1 pods after drain:", pods_after_drain)
    t_leave = time.time()
    r = sh(["docker", "exec", live.container("m3"), "nca", "--json", "machine", "leave"], timeout=600)
    say(f"leave on m3: exit {r.returncode} after {time.time() - t_leave:.1f} s; {r.stdout.strip()[:300]} {r.stderr.strip()[:300]}")
    check("leave on m3 answers success (exit 0)", r.returncode == 0, f"exit {r.returncode}")
    live.wait_until("m3 gone from the machine list", lambda: M3 not in machine_ids(cluster), 180, every=1)
    say("m3's record is gone from nca machines")
    t_gone = time.time()
    say("uptime at the commit:", uptime())
    time.sleep(max(0.0, WINDOW_AFTER_COMMIT))
    events = nca_json("m1", "events", "--types", "machine.*", "--limit", "200")["items"]
    left = [e for e in events if e["type"] == "machine.left" and e.get("machine_id") == M3]
    RAW["events_machine"] = [{k: e[k] for k in ("id", "type", "machine_id", "timestamp")} for e in events]
    check("a machine.left event for m3 exists", len(left) == 1, f"{len(left)}")
    commit = left[0]["timestamp"] / 1000.0 if left else t_gone
    say(f"commit (machine.left timestamp) {commit:.3f}; record seen gone by this script at {t_gone:.3f} ({t_gone - commit:+.3f} s)")
    stop_pollers()
    polls = {m: parse_poll(fetch(m, "/tmp/res004-poll.log")) for m in ("m1", "m2")}
    mpoll = [(float(l.split()[0]), int(l.split()[1].split("=")[1])) for l in fetch("m1", "/tmp/res004-mpoll.log").splitlines() if l.strip()]
    evlog = fetch("m1", "/tmp/res004-events.log")
    for m in ("m1", "m2"):
        with open(os.path.join(OUT, f"poll-{m}.log"), "w") as f:
            f.write(fetch(m, "/tmp/res004-poll.log"))
    with open(os.path.join(OUT, "mpoll-m1.log"), "w") as f:
        f.write(fetch("m1", "/tmp/res004-mpoll.log"))
    with open(os.path.join(OUT, "events-follow-m1.log"), "w") as f:
        f.write(evlog)
    first_missing = next((t for t, v in mpoll if v == 0 and t >= t_leave), None)
    say(f"first poll of nca machines without m3: {first_missing:.3f}" if first_missing else "no poll of nca machines without m3")
    ev_recv = [float(l.split()[0]) for l in evlog.splitlines() if "machine.left" in l]
    say("machine.left received by the follower at", [f"{x:.3f}" for x in ev_recv])
    RAW["commit"] = {"event_timestamp": commit, "script_saw_gone": t_gone, "first_poll_without_m3": first_missing, "follower_received": ev_recv, "t_leave_call": t_leave}

    for m in ("m1", "m2"):
        rows = polls[m]
        win = [r for r in rows if commit - 10 <= r["t"] <= commit + 40]
        gaps = [b["t"] - a["t"] for a, b in zip(win, win[1:])] or [999.0]
        say(f"poll {m}: {len(rows)} samples in all, {len(win)} within -10/+40 s of the commit, longest gap {max(gaps):.3f} s, median {sorted(gaps)[len(gaps) // 2]:.3f} s")
        check(f"{m}: the entry poll cycle is at most 0.5 s everywhere in the window (-10 s to +40 s of the commit)", max(gaps) <= 0.5, f"longest {max(gaps):.3f} s over {len(gaps)} cycles")
        before = [r for r in rows if r["t"] < t_leave]
        check(f"{m}: before the leave the entries were present (R, W, K all above 0 in every sample)", bool(before) and all(r["R"] > 0 and r["W"] > 0 and r["K"] > 0 for r in before),
              f"{len(before)} samples; first {before[0] if before else None}")
        present = lambda r: r["R"] > 0 or r["W"] > 0 or r["K"] > 0 or r["N"] > 0
        last_present = max((r["t"] for r in rows if present(r)), default=None)
        after = [r for r in rows if r["t"] > commit]
        zero_from = None
        for r in rows:
            if r["t"] >= (last_present or 0) and not present(r):
                zero_from = r["t"]
                break
        nft_last = max((r["t"] for r in rows if r["T"] > 0), default=None)
        rel = lambda x: "none" if x is None else f"{x - commit:+.3f} s"
        say(f"poll {m}: last sample with a route, allowed-ips line, peer key or neighbour entry for the block at {rel(last_present)} from the commit; "
            f"first sample with none, and none later: {rel(zero_from)}; last sample with an nftables line for the block: {rel(nft_last)}")
        check(f"{m}: no route, WireGuard allowed-ips, peer or neighbour entry for m3's block within {BOUND:.0f} s of the commit, and none returns until +{WINDOW_AFTER_COMMIT:.0f} s",
              zero_from is not None and zero_from - commit <= BOUND and all(not present(r) for r in rows if r["t"] >= zero_from),
              f"first all-zero sample {rel(zero_from)} from the commit; samples after it: {len([r for r in rows if zero_from is not None and r['t'] >= zero_from])}")
        check(f"{m}: the last entry was removed after the leave call, not before (entries observed present until {rel(last_present)} from the commit)", last_present is not None and last_present >= t_leave, "")
        RAW.setdefault("poll_summary", {})[m] = {"samples": len(rows), "last_present_rel_commit": (last_present - commit) if last_present else None, "first_zero_rel_commit": (zero_from - commit) if zero_from else None,
                                                  "longest_gap": max(gaps), "nft_last_rel_commit": (nft_last - commit) if nft_last else None,
                                                  "F_values": sorted({r["F"] for r in rows})}

    s1 = snap("m1", "3-after-leave")
    s2 = snap("m2", "3-after-leave")
    s3l = snap("m3", "3-after-leave")
    after_uninstall_checks(read_snap("m3", "0-before-install"), s3l, prefix, tag="after leave (before uninstall)", judged=False)
    for m, s in (("m1", s1), ("m2", s2)):
        mention = [l for sec in ("routes4-all", "wireguard-allowed-ips", "neigh4", "nft-ruleset", "bridge-fdb") for l in s[sec].splitlines() if prefix in l]
        check(f"{m} after the leave: snapshot shows nothing that mentions {prefix}x (route, allowed-ips, neighbour, nftables, fdb)", not mention, "; ".join(mention)[:300])
        check(f"{m} after the leave: m3's WireGuard key is not a peer", pub not in live.mx(m, "wg", "show", "nca-wg", "peers"), "")

    # ------------------------------------------------------------ uninstall
    say("uptime before uninstall:", uptime())
    t_un = time.time()
    r = sh(["docker", "exec", live.container("m3"), "nca", "uninstall", "--purge"], timeout=600)
    say(f"uninstall --purge on m3: exit {r.returncode} after {time.time() - t_un:.1f} s\n{r.stdout.strip()[:1500]}\n{r.stderr.strip()[:500]}")
    check("nca uninstall --purge exits 0", r.returncode == 0, f"exit {r.returncode}")
    RAW["uninstall"] = {"exit": r.returncode, "stdout": r.stdout.strip()[:2000], "stderr": r.stderr.strip()[:500]}
    s0 = read_snap("m3", "0-before-install")
    s4 = snap("m3", "4-after-uninstall")
    jr = live.mx("m3", "sh", "-c", "journalctl -u nca --no-pager -o short-iso | grep -v openraft", check=False)
    with open(os.path.join(OUT, "m3-journal.txt"), "w") as f:
        f.write(jr)
    after_uninstall_checks(s0, s4, prefix)

    # ------------------------------------------------------------ reuse of the block: m4
    try:
        m4_takes_block(cluster, prefix, block, pub)
    except Exception as e:
        check("m4 takes the freed block (step ran to the end)", False, repr(e))
    try:
        m3_rejoins(cluster, prefix, block, pub)
    except Exception as e:
        check("m3 rejoins (step ran to the end)", False, repr(e))
    say("uptime at the end:", uptime())
    RAW["uptime_end"] = uptime()
    finish()


def after_uninstall_checks(s0, s4, prefix, tag="after uninstall", judged=True):
    ck = lambda name, ok, detail="": check(name.replace("after uninstall", tag), ok, detail, judged)
    def same(sec, f=lambda x: x):
        a, b = f(s0[sec]), f(s4[sec])
        return a == b, a, b

    names = s4["link-names"].split()
    ck("after uninstall: no bridge device nca0 and no overlay device nca-wg on m3", "nca0" not in names and "nca-wg" not in names, " ".join(names))
    ck("after uninstall: the set of network devices equals the one before the install", sorted(names) == sorted(s0["link-names"].split()), f"before {s0['link-names'].split()} after {names}")
    nets = [l.split()[0] for l in s4["docker-networks"].splitlines()]
    ck("after uninstall: `docker network ls` shows no network named nca", "nca" not in nets, " ".join(nets))
    ck("after uninstall: `docker network ls` equals the list before the install", same("docker-networks")[0], "")
    ck("after uninstall: no container of the product (ingress proxy, resolver) and none at all in the inner Docker", s4["docker-containers"].strip() == "" and "nca" not in s4["docker-containers"], repr(s4["docker-containers"]))
    ck("after uninstall: routes in every table (IPv4 and IPv6) equal those before the install", same("routes4-all")[0] and same("routes4-local-broadcast")[0] and same("routes6-all")[0],
          f"before {s0['routes4-all']!r} after {s4['routes4-all']!r}")
    ck("after uninstall: no route towards 100.64.0.0/10", "100.64." not in s4["routes4-all"] and "100.64." not in s4["routes4-local-broadcast"], "")
    ck("after uninstall: ip rules equal", same("rules4")[0] and same("rules6")[0], "")
    ck("after uninstall: no neighbour entry for a pod address, neighbour entries on eth0 only", "100.64." not in s4["neigh4"] and all(" dev eth0 " in l for l in s4["neigh4"].splitlines()), s4["neigh4"].replace("\n", " | "))
    ck("after uninstall: no bridge forwarding entry besides docker0's permanent ones (equal to before)", same("bridge-fdb")[0] and same("bridge-link")[0], f"{s4['bridge-fdb']!r}")
    ck("after uninstall: no WireGuard device and no peers", s4["wireguard"].strip() == "" and s4["wireguard-allowed-ips"].strip() == "", repr(s4["wireguard"]))
    ck("after uninstall: nftables tables equal those before the install (no inet nca*)", same("nft-tables")[0] and "nca" not in s4["nft-tables"], s4["nft-tables"].replace("\n", " | "))
    ck("after uninstall: the whole nftables ruleset equals the one before the install (counters and ports ignored)", norm_nft(s0["nft-ruleset"]) == norm_nft(s4["nft-ruleset"]), "")
    ck("after uninstall: iptables chains and rules (filter, nat, DOCKER-USER, IPv6) equal those before the install", norm_nft(s0["iptables-save"]) == norm_nft(s4["iptables-save"]) and norm_nft(s0["iptables-DOCKER-USER"]) == norm_nft(s4["iptables-DOCKER-USER"]),
          "")
    ck("after uninstall: no DOCKER-USER rule for nca-wg", "nca-wg" not in s4["iptables-DOCKER-USER"] and "nca-wg" not in s4["iptables-save"], "")
    ck("after uninstall: the sysctls the product sets (ip_forward, bridge-nf-call-iptables) equal those before the install", same("sysctls")[0], f"before {s0['sysctls']!r} after {s4['sysctls']!r}")
    ck("after uninstall: no systemd unit nca, not active, no unit file", s4["units"].split("-- active")[0].strip() == "" and "inactive" in s4["units"] and "nca" not in s4["units"].split("-- failed")[1], repr(s4["units"]))
    gone = all("No such file" in l for l in s4["files-nca"].splitlines() if l.strip())
    ck("after uninstall: /var/lib/nca, /etc/nca and /run/nca do not exist", gone and len(lines(s4["files-nca"])) == 3, repr(s4["files-nca"]))
    ck("after uninstall: no nca, caddy or coredns process", s4["nca-processes"].strip() == "", repr(s4["nca-processes"]))
    ck("after uninstall: listening sockets equal those before the install (Docker's own resolver ports ignored)",
          sorted(l for l in s4["listening"].splitlines() if "127.0.0." not in l) == sorted(l for l in s0["listening"].splitlines() if "127.0.0." not in l), s4["listening"].replace("\n", " | "))
    # everything else (reported, not judged as network): the file inventory and the binary
    b0 = set(lines(s0["files-system"]))
    b4 = set(lines(s4["files-system"]))
    added = sorted(b4 - b0)
    removed = sorted(b0 - b4)
    with open(os.path.join(OUT, "leftovers-files.txt"), "w") as f:
        f.write("# paths present after the uninstall and not before the install\n" + "\n".join(added) + "\n# paths present before and gone after\n" + "\n".join(removed) + "\n")
    say(f"files outside the network items: {len(added)} paths present after and not before, {len(removed)} gone; binary: before {s0['binary'].splitlines()[0]!r}, after {s4['binary'].splitlines()[0]!r}")
    RAW["leftover_files"] = added
    RAW["binary_after"] = s4["binary"]
    RAW["modules"] = {"before": s0["modules"], "after": s4["modules"]}


def m4_takes_block(cluster, prefix, block, pub):
    say("---- m4 takes the freed block")
    WORK = live.WORK
    subprocess.run(["docker", "cp", os.path.join(WORK, "nca"), f"{live.container('m4')}:/usr/local/bin/nca"], check=True, capture_output=True)
    live.mx("m4", "nca", "install")
    live.wait_until("socket on m4", lambda: sh(["docker", "exec", live.container("m4"), "test", "-S", "/run/nca/nca.sock"]).returncode == 0, 60, every=2)
    tok = json.loads(nca("m1", "--json", "machine", "invite", "--role", "worker"))["value"]
    live.mx("m4", "nca", "--json", "join", "--peer", f"{live.ip_of('m1')}:7400", "--token-stdin", "--advertise", f"{live.ip_of('m4')}:7400", input=tok + "\n")
    tok = None
    live.wait_until("m4 active", lambda: any(m.address.startswith(live.ip_of("m4")) and m.state == "active" for m in cluster.machines.list()), 120, every=2)
    m4 = next(m for m in cluster.machines.list() if m.address.startswith(live.ip_of("m4")))
    say(f"m4 joined as machine {m4.id}, state {m4.state}")
    own4 = block_of("m4")
    say(f"m4's block: nca0 {own4}")
    prefix4 = own4.split("/")[0].rsplit(".", 1)[0] + "."
    check("m4 takes the freed block of m3 at once (lowest free block)", prefix4 == prefix, f"m4 nca0 {own4}; m3's block was {block}", judged=False)
    RAW["m4"] = {"id": m4.id, "nca0": own4}
    nca("m1", "machine", "label", m4.id, "res004=m4")
    t = time.monotonic()
    cluster.deploy(make_app("t4", requires={"res004": "m4"}), make_app("c1", requires={"res004": "m1"}, connects_to=["t1", "t4"]),
                   make_app("c2", requires={"res004": "m2"}, connects_to=["t1", "t4"])).wait_ready(timeout="300s")
    wait_ready(cluster, ["t4", "c1", "c2"])
    say(f"t4 ready; c1 and c2 updated; {time.monotonic() - t:.1f} s")
    t4 = ready_pods(cluster, "t4")[0]
    check("t4's pod has an address in m4's block", t4.addresses[0].startswith(prefix4), str(t4.addresses))
    probe(cluster, "c1", "m1", "t4", "m4", f"block reuse: c1 (m1) -> t4 (m4, block {prefix4}0/24, m3's old block was {block})")
    probe(cluster, "c2", "m2", "t4", "m4", f"block reuse: c2 (m2) -> t4 (m4, block {prefix4}0/24, m3's old block was {block})")
    for m in ("m1", "m2"):
        allowed = live.mx(m, "wg", "show", "nca-wg", "allowed-ips")
        endpoints = live.mx(m, "wg", "show", "nca-wg", "endpoints")
        key = [l.split()[0] for l in allowed.splitlines() if prefix4 in l]
        eps = {l.split()[0]: l.split()[1] for l in endpoints.splitlines()}
        pub4 = live.mx("m4", "wg", "show", "nca-wg", "public-key").strip()
        check(f"{m}: the peer holding m4's block {prefix4}0/24 is m4 (its key, its endpoint {live.ip_of('m4')}), not m3's old key", len(key) == 1 and key[0] == pub4 and pub not in allowed + endpoints and eps.get(pub4, "").startswith(live.ip_of("m4") + ":"),
              f"holders {len(key)}, endpoint {eps.get(key[0]) if key else None}")
        route = live.mx(m, "sh", "-c", f"ip -4 route show table all | grep '{prefix4}'")
        check(f"{m}: route for m4's block goes over nca-wg", f"{prefix4}0/24 dev nca-wg" in route, route.strip())
    snap("m4", "5-block-taken")


def m3_rejoins(cluster, prefix, block, pub):
    say("---- m3 installs and joins again")
    live.mx("m3", "nca", "install")
    live.wait_until("socket on m3", lambda: sh(["docker", "exec", live.container("m3"), "test", "-S", "/run/nca/nca.sock"]).returncode == 0, 60, every=2)
    tok = json.loads(nca("m1", "--json", "machine", "invite", "--role", "worker"))["value"]
    t = time.monotonic()
    live.mx("m3", "nca", "--json", "join", "--peer", f"{live.ip_of('m1')}:7400", "--token-stdin", "--advertise", f"{live.ip_of('m3')}:7400", "--ingress", input=tok + "\n")
    tok = None
    live.wait_until("m3 active", lambda: any(m.address.startswith(live.ip_of("m3")) and m.state == "active" for m in cluster.machines.list()), 120, every=1)
    took = time.monotonic() - t
    m3 = next(m for m in cluster.machines.list() if m.address.startswith(live.ip_of("m3")))
    own3 = block_of("m3")
    check("m3 joined again with a fresh token reaches active (within 120 s)", m3.state == "active", f"machine {m3.id}, {took:.1f} s after the join call")
    say(f"m3 joined again as machine {m3.id}; block nca0 {own3}; the first was {block}; same block: {own3.startswith(prefix)}")
    RAW["m3_rejoin"] = {"id": m3.id, "nca0": own3, "same_block": own3.startswith(prefix), "took": took}
    nca("m1", "machine", "label", m3.id, "res004=m3")
    cluster.deploy(make_app("t3", requires={"res004": "m3"}), make_app("c1", requires={"res004": "m1"}, connects_to=["t1", "t4", "t3"]),
                   make_app("c2", requires={"res004": "m2"}, connects_to=["t1", "t4", "t3"])).wait_ready(timeout="300s")
    wait_ready(cluster, ["t3", "c1", "c2"])
    t3 = ready_pods(cluster, "t3")[0]
    names = {mid: n for mid, (n, _) in machine_ids(cluster).items()}
    check("a pod placed on the rejoined m3 reaches ready", names.get(t3.machine_id) == "m3" and t3.ready, f"pod {t3.id} on {names.get(t3.machine_id)} {t3.addresses}")
    probe(cluster, "c1", "m1", "t3", "m3", "rejoin: c1 (m1) -> t3 (m3)")
    probe(cluster, "c2", "m2", "t3", "m3", "rejoin: c2 (m2) -> t3 (m3)")
    probe(cluster, "c1", "m1", "t4", "m4", "rejoin: c1 (m1) -> t4 (m4) still")
    snap("m3", "6-rejoined")


def finish():
    with open(os.path.join(OUT, "checks.json"), "w") as f:
        json.dump(CHECKS, f, indent=1)
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, default=str)
    judged = [c for c in CHECKS if c["judged"]]
    failed = [c for c in judged if not c["ok"]]
    say(f"RESULT {MODE}: {len(judged) - len(failed)} of {len(judged)} judged checks hold; observations: {[(c['name'], c['ok']) for c in CHECKS if not c['judged']]}")
    for c in failed:
        say("  FAILS:", c["name"])
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
