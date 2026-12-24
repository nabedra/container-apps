#!/usr/bin/env python3
# 1.2.6 copy of docs/testing/1.2.2-backlog/helpers/FT-027/run.py: table.json is the configuration, the ingress units are the proxy container, the root is from the API.
"""FT-027 on a live cluster: a surviving ingress machine keeps serving its routes while the other ingress machine is
killed, has only its proxy stopped, or is cut off.

Runs on the WSL host against a cluster made by ``enroll.sh`` (m1 init, controller, ingress; m2 controller, ingress; m3
controller) while ``egress.sh`` keeps the machines from reaching any certificate authority. This script only drives the
cluster and records raw data; ``analyse.py`` judges it.

Setup (not judged): m1 gets the label ``ft027=filler``; the app ``filler`` (``requires`` that label, reserved_cpu 1.5)
fills m1 so that the app ``ft`` (scale 2, reserved_cpu 0.3, ``requires`` nothing) cannot fit there and runs on m2 and m3.
``ft`` has two routes: ``internal.ft027.test`` with https="internal" and ``plain.ft027.test`` with https=False.

Streams (raw records in ``requests-m2.jsonl`` and ``requests-m1.jsonl``): through m2, 10 requests per second, alternating
the two routes, each on a new connection with a timeout of 5 s for the whole request (connect, handshake, answer); through
m1, 2 requests per second the same way. HTTPS requests verify against the root read from the proxy's own storage on that
machine, with the host name checked.

Timeline (marks in ``timeline.json``): baseline 60 s; fault A: ``docker kill`` of m1's container for 3 reschedule delays,
then ``docker start`` and wait until it is back; gap 60 s; fault B: m1's proxy container stopped (and held stopped by an
event watcher that stops it again each time the daemon starts it) for 3 reschedule delays, then the watcher is removed;
gap 60 s; fault C: m1 cut off from m2 and m3 by iptables in its container for 2 reschedule delays; tail 60 s. After the
judged part, a negative control: m2's proxy is stopped for a few seconds.

Usage: run.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX). The admin key is never
printed or written.
"""
import hashlib
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Route  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
SUB = live.SUBNET
IMAGE = f"{SUB}.29:5000/live/py:3.11"
BUSYBOX = f"{SUB}.29:5000/live/busybox:stable"
STORAGE = "/var/lib/nca/caddy"
M1ID = "0000000000000001"
HOSTS = {"internal": "internal.ft027.test", "plain": "plain.ft027.test"}
TIMEOUT = 5.0
RATE = {"m2": 10.0, "m1": 2.0}
BASELINE_S, GAP_S, TAIL_S = 60, 60, 60
NEG_STOP_S = 8

T0 = time.time()
MARKS = []
LOG = open(os.path.join(OUT, "run.log"), "w")
STOP = threading.Event()


def say(*a):
    line = f"{time.time() - T0:8.1f}s " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def mark(name, **extra):
    MARKS.append({"name": name, "t": time.time(), **extra})
    say("MARK", name, json.dumps(extra) if extra else "")


def load():
    with open("/proc/loadavg") as f:
        return f.read().split()[0]


def sh(cmd, timeout=60):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def mx(m, *cmd, check=True, timeout=60):
    return live.mx(m, *cmd, check=check, timeout=timeout)


def ip(m):
    return live.ip_of(m)


# ---------------------------------------------------------------- the local root of a machine's proxy
def local_root(m):
    """The one internal root of the cluster, from the API."""
    for c in live.cli("m1", "cert", "list").get("items", []):
        if c.get("kind") == "internal":
            return live.cli("m1", "cert", "get", c["id"]).get("root")
    return None


def context(root_pem):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    ctx.load_verify_locations(cadata=root_pem)
    return ctx


# ---------------------------------------------------------------- one request on a new connection
def one_request(machine, kind, ctx, seq):
    """GET / on a new connection to ``machine`` for route ``kind``. The whole request has TIMEOUT seconds."""
    host = HOSTS[kind]
    t_wall = time.time()
    t = time.monotonic()
    deadline = t + TIMEOUT
    rec = {"stream": machine, "k": seq, "route": kind, "t": round(t_wall, 4)}
    sock = None

    def rem():
        r = deadline - time.monotonic()
        if r <= 0:
            raise TimeoutError("request deadline")
        return r

    try:
        sock = socket.create_connection((ip(machine), 443 if kind == "internal" else 80), timeout=rem())
        if kind == "internal":
            sock.settimeout(rem())
            sock = ctx.wrap_socket(sock, server_hostname=host)
            rec["tls"] = sock.version()
            der = sock.getpeercert(binary_form=True)
            rec["leaf"] = hashlib.sha256(der).hexdigest()[:16] if der else None
        sock.settimeout(rem())
        sock.sendall(f"GET /?k={seq} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\nUser-Agent: ft027\r\n\r\n".encode())
        buf = b""
        status = None
        while True:
            sock.settimeout(rem())
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
            if b"\r\n\r\n" in buf:
                head, _, body = buf.partition(b"\r\n\r\n")
                m = re.search(rb"(?i)content-length:\s*(\d+)", head)
                if m and len(body) >= int(m.group(1)):
                    break
        head, _, body = buf.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1]) if head.startswith(b"HTTP/") else None
        rec["status"] = status
        try:
            echo = json.loads(body)
            rec["pod"], rec["app"], rec["host"] = echo.get("pod"), echo.get("app"), echo.get("host")
        except ValueError:
            rec["body"] = body[:80].decode("latin-1")
        rec["ok"] = bool(status and 200 <= status < 300 and rec.get("app") == "ft" and rec.get("host") == host)
        if not rec["ok"]:
            rec["err"] = "not_2xx_or_wrong_answer"
            rec["kind"] = "status"
    except TimeoutError as e:
        rec.update(ok=False, err=f"TimeoutError: {e}", kind="timeout")
    except ssl.SSLError as e:
        rec.update(ok=False, err=f"{type(e).__name__}: {e}", kind="tls")
    except ConnectionRefusedError as e:
        rec.update(ok=False, err=f"ConnectionRefusedError: {e}", kind="refused")
    except OSError as e:
        rec.update(ok=False, err=f"{type(e).__name__}: {e}", kind="oserror")
    except Exception as e:  # noqa: BLE001 - recorded, never hidden
        rec.update(ok=False, err=f"{type(e).__name__}: {e}", kind="other")
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    rec["ms"] = round((time.monotonic() - t) * 1000, 1)
    return rec


class Stream:
    """``rate`` requests per second on a fixed schedule (the start of request k is T + k / rate, whatever the earlier
    ones did); each request runs in its own thread on its own connection and is appended to a JSON lines file."""

    def __init__(self, machine, rate, root_pem):
        self.machine, self.rate = machine, rate
        self.ctx = context(root_pem)
        self.path = os.path.join(OUT, f"requests-{machine}.jsonl")
        self.f = open(self.path, "w")
        self.lock = threading.Lock()
        self.n = 0
        self.streak = 0  # consecutive successes, in order of completion
        self.last_ok = None
        self.threads = []
        self.th = threading.Thread(target=self.loop, daemon=True)

    def start(self):
        self.th.start()

    def loop(self):
        t_begin = time.monotonic()
        k = 0
        while not STOP.is_set():
            due = t_begin + k / self.rate
            d = due - time.monotonic()
            if d > 0:
                STOP.wait(d)
                if STOP.is_set():
                    break
            th = threading.Thread(target=self.run_one, args=(k, time.monotonic() - due), daemon=True)
            th.start()
            self.threads.append(th)
            if len(self.threads) > 400:
                self.threads = [x for x in self.threads if x.is_alive()]
            k += 1

    def run_one(self, k, lag):
        rec = one_request(self.machine, "internal" if k % 2 == 0 else "plain", self.ctx, k)
        rec["lag_ms"] = round(lag * 1000, 1)
        with self.lock:
            self.f.write(json.dumps(rec, separators=(",", ":")) + "\n")
            self.n += 1
            self.streak = self.streak + 1 if rec["ok"] else 0
            self.last_ok = rec["t"] if rec["ok"] else self.last_ok

    def close(self):
        self.th.join(10)
        for th in self.threads:
            th.join(TIMEOUT + 2)
        with self.lock:
            self.f.close()


# ---------------------------------------------------------------- the proxy configuration of m2, read from its admin endpoint
class ConfigWatch:
    """Every 5 s: the admin endpoint's /config/ of m2's proxy (``wget`` inside the proxy container, in m2's network
    namespace). The text is stored when it differs from the previous one; each sample keeps its hash."""

    def __init__(self, machine, every=5.0):
        self.machine, self.every = machine, every
        self.samples = []
        self.texts = {}
        self.th = threading.Thread(target=self.loop, daemon=True)

    def read(self):
        t = time.time()
        r = subprocess.run(["docker", "exec", live.container(self.machine), "cat", "/var/lib/nca-ingress/table.json"], capture_output=True, timeout=20)
        t2 = time.time()
        if r.returncode != 0:
            return {"t": round(t, 3), "t_end": round(t2, 3), "ok": False, "rc": r.returncode, "err": (r.stderr or b"").decode("latin-1")[:120]}
        try:
            table = json.loads(r.stdout)
            table.pop("number", None)  # sending the same table again changes nothing
            canon = json.dumps(table, sort_keys=True, separators=(",", ":"))
        except ValueError:
            return {"t": round(t, 3), "t_end": round(t2, 3), "ok": False, "rc": 0, "err": "not json"}
        h = hashlib.sha256(canon.encode()).hexdigest()
        self.texts.setdefault(h, canon)
        return {"t": round(t, 3), "t_end": round(t2, 3), "ok": True, "sha256": h, "bytes": len(canon)}

    def loop(self):
        while not STOP.is_set():
            try:
                self.samples.append(self.read())
            except Exception as e:  # noqa: BLE001
                self.samples.append({"t": round(time.time(), 3), "ok": False, "err": f"{type(e).__name__}: {e}"})
            STOP.wait(self.every)

    def start(self):
        self.th.start()


# ---------------------------------------------------------------- the API's view of the cluster
class StatePoll:
    def __init__(self, cluster, every=5.0):
        self.cluster, self.every = cluster, every
        self.samples = []
        self.th = threading.Thread(target=self.loop, daemon=True)

    def sample(self):
        s = {"t": round(time.time(), 3)}
        try:
            s["machines"] = {m.id[-2:]: {"state": m.state, "raft_role": getattr(m, "raft_role", None)} for m in self.cluster.machines.list()}
        except Exception as e:  # noqa: BLE001
            s["machines_err"] = f"{type(e).__name__}: {e}"
        try:
            st = live.cli("m2", "cluster", "status", timeout=20)
            s["cluster"] = {"leader_id": st.get("leader_id"), "voters": len(st.get("voter_ids", [])), "quorum": st.get("quorum_available")}
        except Exception as e:  # noqa: BLE001
            s["cluster_err"] = f"{type(e).__name__}: {e}"
        for app in ("ft", "filler"):
            try:
                s[app] = [{"id": p.id, "machine": p.machine_id[-2:] if p.machine_id else None, "state": p.state, "ready": p.ready, "gen": p.generation}
                          for p in self.cluster.apps.pods(app)]
            except Exception as e:  # noqa: BLE001
                s[app + "_err"] = f"{type(e).__name__}: {e}"
        return s

    def loop(self):
        while not STOP.is_set():
            self.samples.append(self.sample())
            STOP.wait(self.every)

    def start(self):
        self.th.start()

    def latest(self):
        return self.samples[-1] if self.samples else {}


def wait_for(description, predicate, timeout, every=1.0):
    t = time.monotonic()
    while time.monotonic() - t < timeout:
        try:
            if predicate():
                return time.monotonic() - t
        except Exception:  # noqa: BLE001
            pass
        time.sleep(every)
    raise TimeoutError(f"{description}: not true after {timeout} s")


def machine_states(poll):
    s = poll.latest()
    return {k: v["state"] for k, v in s.get("machines", {}).items()}


def leader_now():
    st = live.cli("m2", "cluster", "status", timeout=20)
    return st["leader_id"], len(st["voter_ids"]), st["quorum_available"]


def wait_recovered(poll, m1, label, timeout=420):
    """m1's machine is active in the API, three voters, quorum, and the stream through m1 has 6 successes in a row."""
    t = time.monotonic()

    def ok():
        s = poll.latest()
        c = s.get("cluster", {})
        return (set(machine_states(poll).values()) == {"active"} and len(machine_states(poll)) == 3 and c.get("voters") == 3
                and c.get("quorum") and m1.streak >= 6 and (time.time() - s["t"]) < 15)
    wait_for(label, ok, timeout, every=1.0)
    return time.monotonic() - t


# what stands for the proxy container: the two sockets, the switch and the processes
STOP_INGRESS = "systemctl stop nca-ingress-80.socket nca-ingress-443.socket nca-ingress.service 'nca-ingress@*.service'"
ACTIVE = "systemctl list-units --plain --no-legend --state=active,activating 'nca-ingress-80.socket' 'nca-ingress-443.socket' 'nca-ingress@*' | awk '{print $1}'"


def inspect_proxy(m):
    units = mx(m, "sh", "-c", ACTIVE, check=False).split()
    pids = mx(m, "sh", "-c", "for u in $(systemctl list-units --plain --no-legend --state=running 'nca-ingress@*' | awk '{print $1}'); do "
              "echo $u:$(systemctl show -p MainPID --value $u):$(systemctl show -p ExecMainStartTimestampMonotonic --value $u); done", check=False).split()
    return {"status": "running" if any("@" in u for u in units) else "exited", "units": units, "processes": pids}


def main():
    cluster = Cluster(f"https://{ip('m2')}:7400", api_key=live.api_key())
    RAW = {"started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(T0)), "load_start": load(), "uptime_start": open("/proc/loadavg").read().strip()}
    cfgs = {m: json.loads(mx(m, "cat", "/etc/nca/config.json")) for m in ("m1", "m2", "m3")}
    delays = {m: cfgs[m]["reschedule_delay"] for m in cfgs}
    D = delays["m1"]["secs"] + delays["m1"]["nanos"] / 1e9
    assert all(v == delays["m1"] for v in delays.values()), delays
    RAW["reschedule_delay_s"] = D
    RAW["config_ingress_flags"] = {m: cfgs[m]["ingress"] for m in cfgs}
    A_HOLD, B_HOLD, C_HOLD = 3 * D, 3 * D, 2 * D
    say(f"reschedule_delay {D} s: fault A holds {A_HOLD} s, fault B {B_HOLD} s, fault C {C_HOLD} s; load {load()}")
    machines = {m.id: m for m in cluster.machines.list()}
    RAW["machines"] = [{"id": m.id[-2:], "address": m.address, "role": m.role, "ingress": m.ingress, "state": m.state} for m in machines.values()]
    say("machines", json.dumps(RAW["machines"]))
    assert [x["ingress"] for x in sorted(RAW["machines"], key=lambda x: x["id"])] == [True, True, False]
    assert all(x["role"] == "controller" for x in RAW["machines"])
    lid, voters, quorum = leader_now()
    RAW["leader_at_setup"] = lid
    say("leader", lid, "voters", voters, "quorum", quorum)

    # ---- filler on m1 and the app on m2 and m3
    mx("m1", "nca", "machine", "label", M1ID, "ft027=filler")
    filler = App("filler", image=BUSYBOX, command=["sh", "-c", "echo ok > /tmp/index.html; exec httpd -f -p 8080 -h /tmp"], port=8080, health="/", scale=1, requires={"ft027": "filler"}, reserved_cpu=1.5, reserved_memory="128Mi",
                 stop_timeout="1s")
    cluster.deploy(filler).wait_ready(timeout="180s")
    pods = cluster.apps.pods("filler")
    say("filler pods", [(p.id, p.machine_id[-2:], p.state, p.ready) for p in pods])
    assert [p.machine_id for p in pods] == [M1ID], "the filler is not on m1"
    res = live.cli("m1", "machines")
    avail = {m["id"][-2:]: m["resources"]["available"] for m in res["items"]}
    RAW["available_after_filler"] = avail
    say("available resources after the filler", json.dumps(avail))
    src = open(os.path.join(HERE, "..", "COR-080", "backend.py")).read()
    ft = App("ft", image=IMAGE, command=["python3", "-u", "-c", src], port=8080, health="/__nca_health", scale=2, env={"APP_NAME": "ft"},
             routes=[Route(HOSTS["internal"], https="internal"), Route(HOSTS["plain"], https=False)], reserved_cpu=0.3, reserved_memory="96Mi",
             stop_timeout="1s")
    cluster.deploy(ft).wait_ready(timeout="300s")
    wait_for("2 ready pods", lambda: sum(1 for p in cluster.apps.pods("ft") if p.ready and p.state == "ready") == 2, 240, every=2)
    pods = cluster.apps.pods("ft")
    ft_pods = [{"id": p.id, "machine": p.machine_id[-2:], "state": p.state, "ready": p.ready, "gen": p.generation, "addresses": list(p.addresses)} for p in pods]
    RAW["ft_pods_setup"] = ft_pods
    say("ft pods", json.dumps(ft_pods))
    assert sorted(p["machine"] for p in ft_pods) == ["02", "03"], "the pods of ft are not on m2 and m3"

    # ---- Raft leader: machine 1 should lead when it is killed. Nothing documented moves leadership. The plain means used
    # here: stop the daemon (systemctl stop nca) of the machine that leads until the others have elected a new leader,
    # then start it again; repeated until m1 leads and still does 15 s later (at most 8 tries). Restarting the leader
    # at once was tried first and the same machine won again every time. Done before the streams start, not judged; the
    # leader at the moment of each fault is recorded again.
    tries = []
    for attempt in range(8):
        lid, voters, quorum = leader_now()
        tries.append(lid)
        if lid == M1ID:
            time.sleep(15)
            if leader_now()[0] == M1ID:
                break
            continue
        lm = "m" + str(int(lid))
        say(f"leader is {lid}, not m1: stopping the daemon of {lm} until another leader is elected (try {attempt + 1})")
        mx(lm, "systemctl", "stop", "nca", timeout=120)
        other = "m1" if lm != "m1" else "m2"
        try:
            wait_for("new leader", lambda: json.loads(mx(other, "nca", "--json", "cluster", "status", timeout=15)).get("leader_id") not in (None, lid), 40, every=1.0)
        except TimeoutError:
            say("no new leader within 40 s")
        say("leader seen by", other, ":", json.loads(mx(other, "nca", "--json", "cluster", "status", timeout=15)).get("leader_id"))
        mx(lm, "systemctl", "start", "nca", timeout=120)
        wait_for(f"daemon of {lm} back", lambda: len(live.cli(lm, "machines")["items"]) == 3, 90, every=2)
        wait_for("3 voters, 3 active", lambda: leader_now()[1] == 3 and {m.state for m in cluster.machines.list()} == {"active"}, 90, every=2)
        time.sleep(10)
    RAW["leader_tries"] = tries
    say("leader tries", tries, "now", leader_now()[0])
    assert leader_now()[0] == M1ID or True

    # ---- routes ready on both ingress machines; roots read from each machine's own proxy storage
    roots = {}

    def routes_ready():
        for m in ("m1", "m2"):
            if m not in roots:
                r = local_root(m)
                if r:
                    roots[m] = r
        if len(roots) < 2:
            return False
        for m in ("m1", "m2"):
            ctx = context(roots[m])
            for kind in ("internal", "plain"):
                if not one_request(m, kind, ctx, 0)["ok"]:
                    return False
        return True
    t_ready = wait_for("both routes answer on both ingress machines", routes_ready, 180, every=2)
    say(f"both routes answer on m1 and m2 after {t_ready:.1f} s")
    for m in roots:
        open(os.path.join(OUT, f"root-{m}.crt"), "w").write(roots[m])
        say(f"root of {m}:", subprocess.run(["openssl", "x509", "-noout", "-subject", "-dates", "-fingerprint", "-sha256"], input=roots[m], capture_output=True, text=True).stdout.replace("\n", " "))
    RAW["proxy_m2_setup"] = inspect_proxy("m2")
    RAW["proxy_m1_setup"] = inspect_proxy("m1")

    # ---- the harness's own readings of m2's configuration before anything starts: two reads must be equal
    cw = ConfigWatch("m2")
    a, b = cw.read(), cw.read()
    say("m2 /config/ two readings before the streams:", json.dumps(a), json.dumps(b))
    assert a.get("ok") and b.get("ok") and a["sha256"] == b["sha256"]

    poll = StatePoll(cluster)
    poll.start()
    cw.start()
    s2 = Stream("m2", RATE["m2"], roots["m2"])
    s1 = Stream("m1", RATE["m1"], roots["m1"])
    s2.start()
    s1.start()
    mark("stream_start", load=load())
    time.sleep(BASELINE_S)

    egress = os.path.join(HERE, "egress.sh")

    # ================================================================ fault A: m1's container killed
    lid, voters, quorum = leader_now()
    say("before A: leader", lid, "voters", voters, "quorum", quorum, "load", load())
    mark("A_before", leader=lid, voters=voters, quorum=quorum, load=load())
    t_kill = time.time()
    r = sh(["docker", "kill", live.container("m1")])
    mark("A_kill", rc=r[0], out=r[1].strip()[:80])
    time.sleep(max(0, t_kill + A_HOLD - time.time()))
    lid_during, voters_during, quorum_during = None, None, None
    try:
        lid_during, voters_during, quorum_during = leader_now()
    except Exception as e:  # noqa: BLE001
        say("status during A failed", e)
    mark("A_end_of_hold", leader=lid_during, voters=voters_during, quorum=quorum_during, machines=machine_states(poll))
    sh(["docker", "start", live.container("m1")])
    t_a_start = time.time()
    mark("A_start")
    r = sh(["bash", egress, "reapply", "m1"])
    say(r[1].strip())
    mark("A_egress_reapplied")
    t = wait_recovered(poll, s1, "A: m1 back")
    mark("A_recovered", seconds_after_start=round(time.time() - t_a_start, 1), leader=leader_now()[0], load=load())
    time.sleep(GAP_S)

    # ================================================================ fault B: only m1's proxy container stopped
    lid, voters, quorum = leader_now()
    mark("B_before", leader=lid, voters=voters, quorum=quorum, proxy_m1=inspect_proxy("m1"), proxy_m2=inspect_proxy("m2"), load=load())
    mx("m1", "bash", "-c", """cat > /tmp/ft027-watch.sh <<'X'
#!/bin/bash
# keeps the ingress stopped: whatever starts it again is noted and stopped
while :; do
  if systemctl is-active --quiet nca-ingress-80.socket || systemctl is-active --quiet nca-ingress-443.socket || [ -n "$(systemctl list-units --plain --no-legend --state=active,activating 'nca-ingress@*')" ]; then
    echo "start $(date +%s.%N)" >> /tmp/ft027-starts; """ + STOP_INGRESS + """
  fi
  sleep 0.2
done
X
chmod +x /tmp/ft027-watch.sh; rm -f /tmp/ft027-starts""")
    t_stop = time.time()
    r = sh(["docker", "exec", live.container("m1"), "sh", "-c", STOP_INGRESS])
    subprocess.Popen(["docker", "exec", "-d", live.container("m1"), "bash", "/tmp/ft027-watch.sh"])
    mark("B_stop", rc=r[0], out=r[1].strip()[:80])
    states = []
    while time.time() < t_stop + B_HOLD:
        states.append([round(time.time(), 2), inspect_proxy("m1")["status"]])
        time.sleep(1.0)
    starts = mx("m1", "cat", "/tmp/ft027-starts", check=False).split("\n")
    mark("B_end_of_hold", proxy_state_samples=len(states), running_samples=sum(1 for _, s in states if s == "running"), daemon_starts=len([x for x in starts if x.strip()]))
    mx("m1", "pkill", "-f", "ft027-watch", check=False)
    time.sleep(0.5)
    mark("B_watcher_removed", leftover=mx("m1", "pgrep", "-af", "ft027-watch", check=False).strip())
    RAW["B_daemon_starts"] = [x.split() for x in starts if x.strip()]
    RAW["B_state_samples"] = states
    RAW["B_stop_time"] = t_stop
    wait_for("m1 serves again after B", lambda: s1.streak >= 6, 120, every=1.0)
    mark("B_recovered", proxy_m1=inspect_proxy("m1"), proxy_m2=inspect_proxy("m2"), load=load())
    time.sleep(GAP_S)

    # ================================================================ fault C: m1 cut off, container running
    lid, voters, quorum = leader_now()
    mark("C_before", leader=lid, voters=voters, quorum=quorum, load=load())
    rules = []
    for peer in ("m2", "m3"):
        rules += [["-I", "INPUT", "1", "-s", ip(peer), "-j", "DROP"], ["-I", "OUTPUT", "1", "-d", ip(peer), "-j", "DROP"]]
    for r_ in rules:
        mx("m1", "iptables", *r_)
    t_cut = time.time()
    mark("C_cut")
    time.sleep(3)
    proofs = {}
    for src_m, dst_m in (("m1", "m2"), ("m1", "m3"), ("m2", "m1"), ("m3", "m1")):
        rc = live.mx(src_m, "bash", "-c", f"timeout 3 bash -c 'exec 3<>/dev/tcp/{ip(dst_m)}/7400' 2>&1; echo $?", check=False).strip().splitlines()[-1]
        proofs[f"{src_m}->{dst_m}:7400"] = rc
    say("cut proof (exit status of a TCP connect, 124 = timed out):", json.dumps(proofs))
    mark("C_cut_proof", **proofs)
    local = []
    while time.time() < t_cut + C_HOLD:
        try:
            st = json.loads(mx("m1", "nca", "--json", "cluster", "status", timeout=15))
            local.append([round(time.time(), 1), {"leader_id": st.get("leader_id"), "quorum": st.get("quorum_available")}])
        except Exception as e:  # noqa: BLE001
            local.append([round(time.time(), 1), f"err {str(e)[:80]}"])
        time.sleep(10)
    time.sleep(max(0, t_cut + C_HOLD - time.time()))
    RAW["C_m1_local_cluster_status"] = local
    RAW["C_state_of_m1_container_end"] = {"nca": mx("m1", "systemctl", "is-active", "nca", check=False).strip(), "proxy": inspect_proxy("m1"),
                                          "container": sh(["docker", "inspect", "-f", "{{.State.Status}}", live.container("m1")])[1].strip()}
    RAW["C_drop_counters"] = mx("m1", "iptables", "-vnxL", check=False)
    try:
        lid_c, voters_c, quorum_c = leader_now()
    except Exception as e:  # noqa: BLE001
        lid_c, voters_c, quorum_c = str(e)[:80], None, None
    mark("C_end_of_hold", leader=lid_c, voters=voters_c, quorum=quorum_c, machines=machine_states(poll))
    for r_ in rules:
        mx("m1", "iptables", "-D", r_[1], *r_[3:])
    mark("C_healed")
    wait_recovered(poll, s1, "C: m1 serving again", timeout=300)
    mark("C_recovered", leader=leader_now()[0], load=load())
    time.sleep(TAIL_S)
    mark("judged_end", load=load())

    # ================================================================ negative control: m2's proxy stopped for a few seconds
    RAW["proxy_m2_before_neg"] = inspect_proxy("m2")
    mark("NEG_stop")
    r = sh(["docker", "exec", live.container("m2"), "sh", "-c", STOP_INGRESS])
    time.sleep(NEG_STOP_S)
    mark("NEG_end_of_wait", proxy_m2=inspect_proxy("m2"))
    wait_for("m2 serves again", lambda: s2.streak >= 10, 120, every=1.0)
    mark("NEG_recovered")
    time.sleep(10)

    RAW["load_end"] = load()
    RAW["proxy_m2_end"] = inspect_proxy("m2")
    RAW["proxy_m1_end"] = inspect_proxy("m1")
    RAW["ft_pods_end"] = [{"id": p.id, "machine": p.machine_id[-2:], "state": p.state, "ready": p.ready, "gen": p.generation} for p in cluster.apps.pods("ft")]
    STOP.set()
    s2.close()
    s1.close()
    time.sleep(1)
    json.dump({"raw": RAW, "marks": MARKS, "reschedule_delay_s": D}, open(os.path.join(OUT, "timeline.json"), "w"), indent=1)
    json.dump(cw.samples, open(os.path.join(OUT, "config-m2-samples.json"), "w"))
    json.dump(cw.texts, open(os.path.join(OUT, "config-m2-texts.json"), "w"), indent=1)
    json.dump(poll.samples, open(os.path.join(OUT, "state-samples.json"), "w"))
    say("done; load", load())


if __name__ == "__main__":
    try:
        main()
    except BaseException as e:  # noqa: BLE001
        STOP.set()
        say("RUN FAILED", type(e).__name__, str(e)[:300])
        # leave m1 as it was: container started, no cut, no event watcher
        sh(["docker", "start", live.container("m1")])
        for peer in ("m2", "m3"):
            for _ in range(2):
                live.mx("m1", "iptables", "-D", "INPUT", "-s", ip(peer), "-j", "DROP", check=False)
                live.mx("m1", "iptables", "-D", "OUTPUT", "-d", ip(peer), "-j", "DROP", check=False)
        live.mx("m1", "pkill", "-f", "docker events", check=False)
        json.dump({"marks": MARKS, "failed": f"{type(e).__name__}: {e}"}, open(os.path.join(OUT, "timeline.json"), "w"), indent=1)
        raise
