#!/usr/bin/env python3
"""FT-205 driver: a client that disconnects does not interrupt convergence.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh and EXPECTATIONS.md).

    driver.py OUT_DIR setup                    images t0..t40, the apps at t0, the job, the CLI container
    driver.py OUT_DIR trials [--only r1-a ...] [--variants base,a,b,c,d] [--rounds 5]
    driver.py OUT_DIR cleanup                  remove the CLI container (``live clean`` removes the rest)

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE, NCA_BIN (for the CLI container), PYTHONPATH with the SDK.
The admin key is read by live.py and handed to the client container through the environment only; it is never printed.
"""
import argparse
import gzip
import json
import os
import random
import shlex
import subprocess
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, HERE)
import fixtures as fx  # noqa: E402
import live  # noqa: E402

from nabedra_container_apps import Cluster  # noqa: E402

PREFIX = live.PREFIX
SUBNET = live.SUBNET
NET = f"{PREFIX}-net"
CLIENT = f"{PREFIX}-client"
CLI = f"{PREFIX}-cli"
CLIENT_IP = f"{SUBNET}.30"
CLI_IP = f"{SUBNET}.31"
CONTROLLERS = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
MASTER_SEED = 205
TAGS = 40
LOAD_LIMIT = 8.0
ROLLOUT_TIMEOUT = int(os.environ.get("FT205_ROLLOUT_TIMEOUT", "240"))   # how long a trial waits for the rollouts (the control uses 120)
RELEASE_WINDOW = 150
WATCHES = [None, None, ["app.*"], ["pod.*"], ["app.*", "pod.*"]]
REPO = fx.REPO
OUT = None


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def sh(*cmd, input=None, timeout=120, check=True):
    r = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd[:4])} exited {r.returncode}: {r.stderr.strip()[:300]}")
    return r


def uptime():
    return sh("uptime").stdout.strip()


def load1():
    with open("/proc/loadavg") as f:
        return float(f.read().split()[0])


def wait_quiet():
    """QUIET.md: wait for a 1 minute load average below 8, every 30 s, at most 30 min."""
    start = time.time()
    first = load1()
    while load1() >= LOAD_LIMIT:
        if time.time() - start > 1800:
            log(f"load still {load1():.1f} after 30 min: running anyway")
            return {"waited": round(time.time() - start), "ran_anyway": True, "load_at_start": first}
        time.sleep(30)
    return {"waited": round(time.time() - start), "ran_anyway": False, "load_at_start": first}


# ------------------------------------------------------------------ registry and images

def registry_port():
    return sh("docker", "port", f"{PREFIX}-registry", "5000/tcp").stdout.strip()


ACCEPT = ("application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, "
          "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json")


def digest_of(tag):
    req = urllib.request.Request(f"http://{registry_port()}/v2/live/ft205/manifests/{tag}", method="HEAD",
                                 headers={"Accept": ACCEPT})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.headers["Docker-Content-Digest"]


def ref_of(tag):
    return f"{REPO}@{digest_of(tag)}"


# ------------------------------------------------------------------ the stream sampler

class Sampler:
    """Each second, on every machine, the ESTABLISHED connections that have port 7400 on either end."""

    SCRIPT = ('rm -f /tmp/ft205.stop; while [ ! -e /tmp/ft205.stop ]; do echo "T $(date +%s.%N)"; '
              "ss -tnH state established '( sport = :7400 or dport = :7400 )'; sleep 1; done")

    def __init__(self):
        self.samples = []   # (machine, ts, total, {peer_ip: n} for the connections whose local port is 7400)
        self.lock = threading.Lock()
        self.procs = []
        for m in MACHINES:
            p = subprocess.Popen(["docker", "exec", f"{PREFIX}-{m}", "timeout", "10800", "sh", "-c", self.SCRIPT],
                                 stdout=subprocess.PIPE, text=True)
            self.procs.append(p)
            threading.Thread(target=self.read, args=(m, p), daemon=True).start()

    def read(self, machine, p):
        ts, total, peers = None, 0, {}
        for line in p.stdout:
            f = line.split()
            if not f:
                continue
            if f[0] == "T":
                if ts is not None:
                    with self.lock:
                        self.samples.append((machine, ts, total, peers))
                ts, total, peers = float(f[1]), 0, {}
            elif len(f) >= 4:
                total += 1
                local, peer = f[-2], f[-1]
                if local.endswith(":7400"):
                    ip = peer.rsplit(":", 1)[0]
                    peers[ip] = peers.get(ip, 0) + 1

    def window(self, t0, t1):
        with self.lock:
            return [s for s in self.samples if t0 <= s[1] <= t1]

    def count(self, ip):
        """(connections from ``ip`` by the latest sample of each machine, machines with a sample of the last 5 s)."""
        now = time.time()
        with self.lock:
            latest = {}
            for s in self.samples[-400:]:
                if s[0] not in latest or s[1] > latest[s[0]][1]:
                    latest[s[0]] = s
        fresh = [s for s in latest.values() if now - s[1] < 5]
        return sum(s[3].get(ip, 0) for s in fresh), len(fresh)

    def totals(self):
        with self.lock:
            latest = {}
            for s in self.samples[-400:]:
                if s[0] not in latest or s[1] > latest[s[0]][1]:
                    latest[s[0]] = s
        return {m: s[2] for m, s in latest.items()}

    def stop(self):
        for m in MACHINES:
            subprocess.run(["docker", "exec", f"{PREFIX}-{m}", "touch", "/tmp/ft205.stop"], capture_output=True)
        for p in self.procs:
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()


def release_time(samples, ip, t_ref):
    """(seconds from ``t_ref`` to the first sample after which no machine shows a connection from ``ip`` any more,
    the count just before ``t_ref``). The first is None when a machine still shows one at its last sample."""
    per = {}
    for m, ts, total, peers in samples:
        per.setdefault(m, []).append((ts, peers.get(ip, 0)))
    before = 0
    release = t_ref
    for m, rows in per.items():
        rows.sort()
        before += next((n for ts, n in reversed(rows) if ts <= t_ref), 0)
        after = [(ts, n) for ts, n in rows if ts > t_ref]
        if not after:
            return None, before
        if after[-1][1]:
            return None, before
        anchor = max((ts for ts, n in after if n), default=t_ref)
        release = max(release, min(ts for ts, n in after if ts > anchor))
    return round(release - t_ref, 2), before


# ------------------------------------------------------------------ the cluster as the observer sees it

def cluster_at(machine):
    return Cluster(f"https://{live.ip_of(machine)}:7400", api_key=live.api_key())


def events_after(c, cursor, types=None):
    query = [("cursor", cursor)]
    if types:
        query.append(("types", ",".join(types)))
    return list(c._transport.iter_pages("/v3/events", query=query, limit=1000))


def pod_row(p):
    return {"id": p.id, "gen": p.generation, "state": p.state, "ready": p.ready, "image": p.image, "machine": p.machine_id}


GROUPS = {"a4": [fx.A4], "batch": fx.BATCH}


class Observer(threading.Thread):
    """Polls the pods of the four apps, their history and the deployments about once a second."""

    def __init__(self, c, new_ref, hist_before):
        super().__init__(daemon=True)
        self.c, self.new_ref, self.hist_before = c, new_ref, hist_before
        self.deployments = {}                # name -> deployment id (filled in once known)
        self.stop_event = threading.Event()
        self.rows = []
        self.latest = {}
        self.t_commit = {}                   # group -> first sweep that saw its new history entry
        self.t_new = {}                      # group -> first sweep where every pod of the group is new and ready
        self.errors = 0
        self.min_ready = {}
        self.dep_states = {}

    def run(self):
        while not self.stop_event.is_set():
            t_sweep = time.time()
            row = {"t": t_sweep, "apps": {}}
            try:
                ends = {}
                for a in fx.ROLLED:
                    pods = self.c.apps.pods(a)
                    ends[a] = time.time()
                    row["apps"][a] = [pod_row(p) for p in pods]
                    ready = sum(1 for p in pods if p.ready and p.state == "ready")
                    self.min_ready[a] = min(self.min_ready.get(a, 99), ready)
                for g, apps in GROUPS.items():
                    if g not in self.t_commit:
                        h = self.c.apps.history(apps[0], limit=1)
                        if h and h[0].id > self.hist_before[apps[0]]:
                            self.t_commit[g] = time.time()
                    if g not in self.t_new and g in self.t_commit and all(self.is_new(a, row["apps"][a]) for a in apps):
                        self.t_new[g] = max(ends[a] for a in apps)
                self.latest = row
            except Exception as e:  # noqa: BLE001
                self.errors += 1
                row["error"] = f"{type(e).__name__}: {str(e)[:120]}"
            for g, did in list(self.deployments.items()):
                try:
                    st = self.c._transport.request("GET", f"/v3/deployments/{did}")
                    state = st.get("state")
                except Exception as e:  # noqa: BLE001
                    state = f"error {type(e).__name__}"
                row.setdefault("deployments", {})[g] = state
                self.dep_states.setdefault(g, set()).add(state)
            self.rows.append(row)
            time.sleep(max(0.0, 1.0 - (time.time() - t_sweep)))

    def is_new(self, app, pods):
        return len(pods) == fx.SCALES[app] and all(p["image"] == self.new_ref and p["ready"] and p["state"] == "ready" for p in pods)

    def old_pods(self):
        return sum(1 for pods in self.latest.get("apps", {}).values() for p in pods if p["image"] != self.new_ref)

    def stop(self):
        self.stop_event.set()
        self.join(15)


# ------------------------------------------------------------------ clients

class SdkClient:
    def __init__(self, endpoint_ip, tag, run_id):
        cfg = {"endpoint": f"https://{endpoint_ip}:7400", "tag": tag, "run_id": run_id, "watches": WATCHES}
        env = dict(os.environ, NCA_API_KEY=live.api_key())
        self.events = []
        self.p = subprocess.Popen(
            ["docker", "exec", "-i", "-e", "NCA_API_KEY", "-e", "PYTHONPATH=/sdk/src", "-e", "PYTHONDONTWRITEBYTECODE=1",
             CLIENT, "python3", "-u", "/ft205/client.py", json.dumps(cfg)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.p.stdout:
            line = line.strip()
            try:
                ev = json.loads(line)
            except ValueError:
                ev = {"ev": "raw", "line": line[:300]}
            ev["rt"] = time.time()
            self.events.append(ev)

    def send(self, **cmd):
        try:
            self.p.stdin.write(json.dumps(cmd) + "\n")
            self.p.stdin.flush()
        except (BrokenPipeError, ValueError, OSError):
            pass

    def wait_for(self, name, timeout):
        end = time.time() + timeout
        while True:
            for e in list(self.events):
                if e.get("ev") == name:
                    return e
            if time.time() >= end:
                return None
            time.sleep(0.2)

    def kill_inner(self, pid):
        sh("docker", "exec", CLIENT, "sh", "-c", f"kill -9 {int(pid)} 2>/dev/null; true", check=False)

    def last_ids(self):
        last = {}
        for e in list(self.events):
            if e.get("ev") == "w":
                last[e["k"]] = max(last.get(e["k"], 0), e["id"])
        return last

    def end(self):
        try:
            self.p.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.p.wait(10)
        except subprocess.TimeoutExpired:
            self.p.kill()


def cli_exec(*cmd, input=None, timeout=60, check=True):
    return sh("docker", "exec", "-i", CLI, *cmd, input=input, timeout=timeout, check=check)


class CliSet:
    """The ten stream processes and the two deploys of the CLI container (variant d)."""

    def __init__(self, ctx, run_id, a4_file, batch_file):
        cli_exec("sh", "-c", "rm -rf /tmp/ft205 && mkdir -p /tmp/ft205")
        self.ctx, self.run_id, self.a4_file, self.batch_file = ctx, run_id, a4_file, batch_file

    def spawn(self, name, *args):
        script = f"echo $$ > /tmp/ft205/{name}.pid; exec nca --context {self.ctx} {shlex.join(args)} > /tmp/ft205/{name}.out 2>&1"
        sh("docker", "exec", "-d", CLI, "sh", "-c", script)

    def start_streams(self):
        logs = [("log0", ["app", "logs", fx.A4, "-f"]), ("log1", ["app", "logs", fx.BATCH[0], "-f"]),
                ("log2", ["app", "logs", "ft205-s1", "-f"]), ("log3", ["job", "run", "logs", self.run_id, "-f"]),
                ("log4", ["job", "run", "logs", self.run_id, "-f"])]
        evs = [("watch0", ["events", "-f", "--json"]), ("watch1", ["events", "-f", "--json"]),
               ("watch2", ["events", "-f", "--json", "--types", "app.*"]),
               ("watch3", ["events", "-f", "--json", "--types", "pod.*"]),
               ("watch4", ["events", "-f", "--json", "--types", "app.*,pod.*"])]
        for name, args in logs + evs:
            self.spawn(name, *args)

    def start_deploys(self):
        self.spawn("deploy_a4", "deploy", "-f", self.a4_file, "--wait", "10m", "--json")
        self.spawn("deploy_batch", "deploy", "-f", self.batch_file, "--wait", "10m", "--json")

    def pids(self):
        out = cli_exec("sh", "-c", "for f in /tmp/ft205/*.pid; do echo $(basename $f .pid) $(cat $f); done", check=False).stdout
        return {l.split()[0]: int(l.split()[1]) for l in out.splitlines() if len(l.split()) == 2}

    def alive(self, pids):
        r = cli_exec("sh", "-c", "for p in " + " ".join(str(p) for p in pids.values()) + "; do kill -0 $p 2>/dev/null && echo $p; done", check=False)
        up = {int(x) for x in r.stdout.split()}
        return sorted(n for n, p in pids.items() if p in up)

    def sigint(self, pids):
        cli_exec("sh", "-c", "kill -INT " + " ".join(str(p) for p in pids.values()) + "; true", check=False)

    def kill_all(self, pids):
        if pids:
            cli_exec("sh", "-c", "kill -9 " + " ".join(str(p) for p in pids.values()) + " 2>/dev/null; true", check=False)

    def last_event_ids(self):
        out = {}
        for i in range(5):
            text = cli_exec("sh", "-c", f"cat /tmp/ft205/watch{i}.out", check=False).stdout
            last = 0
            for line in text.splitlines():
                try:
                    last = max(last, int(json.loads(line)["id"]))
                except Exception:  # noqa: BLE001
                    pass
            out[f"watch{i}"] = last
        return out

    def outputs(self):
        return cli_exec("sh", "-c", "for f in /tmp/ft205/*.out; do echo \"== $f $(wc -c < $f) bytes\"; tail -c 300 $f; echo; done",
                        check=False).stdout


# ------------------------------------------------------------------ one trial

def is_steady(c, prev_ref):
    for a, n in {**fx.SCALES, **fx.BYSTANDERS}.items():
        pods = c.apps.pods(a)
        if len(pods) != n or not all(p.ready and p.state == "ready" for p in pods):
            return False
        if a in fx.SCALES and any(p.image != prev_ref for p in pods):
            return False
    return True


def wait_steady(c, prev_ref, timeout):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if is_steady(c, prev_ref):
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    return False


def resume(c, types, last, page):
    """``watch(cursor=last)`` until it has delivered the last event of ``page`` (at most 25 s)."""
    got, err = [], None
    w = c.watch(events=types, cursor=last)

    def run():
        nonlocal err
        try:
            for e in w:
                got.append(e.id)
                if page and e.id >= page[-1]:
                    return
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {str(e)[:120]}"

    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(25)
    w.close()
    th.join(5)
    return got, err


def trial(name, kind, seed, state, sampler):
    rng = random.Random(seed)
    res = {"trial": name, "kind": kind, "seed": seed, "issues": []}
    res["wait_quiet"] = wait_quiet()
    res["uptime_start"] = uptime()
    tag_prev, tag = state["current"], f"t{state['next']}"
    state["next"] += 1
    prev_ref, new_ref = ref_of(tag_prev), ref_of(tag)
    res.update(tag_prev=tag_prev, tag=tag, prev_ref=prev_ref, new_ref=new_ref)
    ep_name = rng.choice(CONTROLLERS)
    obs_name = rng.choice([m for m in CONTROLLERS if m != ep_name])
    res.update(client_endpoint=ep_name, observer_endpoint=obs_name)
    c = cluster_at(obs_name)
    st = c.status()
    res["leader"] = st.leader_id
    res["revision_before"] = st.revision
    if not wait_steady(c, prev_ref, 60):
        res["repaired"] = True
        for a in fx.ROLLED:                        # a rollout that did not finish: a new generation of the same declaration
            c.apps.restart(a)
        if not wait_steady(c, prev_ref, 400):
            res["issues"].append("harness: cluster not steady before the trial")
        st = c.status()
        res["revision_before"] = st.revision
    hist_before = {a: c.apps.history(a, limit=1)[0].id for a in fx.ROLLED}
    hist_len_before = {a: len(c.apps.history(a)) for a in fx.ROLLED}
    by_before = {a: sorted((p.id, p.generation) for p in c.apps.pods(a)) for a in fx.BYSTANDERS}
    ev0 = events_after(c, state["events"])
    e0 = ev0[-1]["id"] if ev0 else state["events"]
    res.update(events_before=e0, hist_before=hist_before, hist_len_before=hist_len_before, bystanders_before=by_before)
    run = c.jobs.run(fx.JOB)
    end = time.time() + 120
    while time.time() < end and c.jobs.runs.get(run.id).state != "running":
        time.sleep(1)
    res["run_id"] = run.id
    res["run_state"] = c.jobs.runs.get(run.id).state
    time.sleep(3)
    client_ip = CLI_IP if kind == "d" else CLIENT_IP
    res["client_ip"] = client_ip
    res["conns_before_streams"] = {"client": sampler.count(client_ip), "total_by_machine": sampler.totals()}
    t_trial0 = time.time()
    observer = Observer(c, new_ref, hist_before)
    client = cliset = None
    cli_pids = {}
    t_issue = None
    t_wait_end = None
    pid = None
    try:
        if kind == "d":
            a4, batch = fx.rolled(tag)
            files = {}
            for nm, spec in (("a4", [a4]), ("batch", batch)):
                path = f"/tmp/ft205-{nm}-{tag}.json"
                cli_exec("sh", "-c", f"cat > {path}", input=json.dumps({"resources": [{"kind": "app", "spec": s.to_dict()} for s in spec]}))
                files[nm] = path
            cliset = CliSet(f"ctx-{ep_name}", run.id, files["a4"], files["batch"])
            cliset.start_streams()
            time.sleep(6)
            res["conns_streams_open"] = {"client": sampler.count(client_ip)}
            cli_pids = cliset.pids()
            res["cli_pids"] = cli_pids
            observer.start()
            k = state["dep"]
            observer.deployments.update({"d1": f"d-{k + 1}", "d2": f"d-{k + 2}"})
            state["dep"] = k + 2
            cliset.start_deploys()
            end = time.time() + 90
            while time.time() < end and not ("a4" in observer.t_commit and "batch" in observer.t_commit):
                time.sleep(0.2)
            if "a4" not in observer.t_commit or "batch" not in observer.t_commit:
                res["issues"].append("harness: the CLI deploys were not committed within 90 s")
            cli_pids = cliset.pids()               # the ten stream processes and the two deploys
            res["cli_pids"] = cli_pids
        else:
            client = SdkClient(live.ip_of(ep_name), tag, run.id)
            ready = client.wait_for("ready", 90)
            if not ready:
                res["issues"].append("harness: client never ready: " + json.dumps(client.events[-3:])[:300])
                raise RuntimeError("client not ready")
            pid = ready["pid"]
            time.sleep(3)
            res["conns_streams_open"] = {"client": sampler.count(client_ip)}
            res["client_ready"] = ready
            observer.start()
            client.send(cmd="deploy")
            committed = client.wait_for("committed", 90)
            if not committed:
                res["issues"].append("harness: no commit: " + json.dumps(client.events[-3:])[:300])
                raise RuntimeError("no commit")
            res["committed"] = committed
            observer.deployments.update({"a4": committed["dep_a4"], "batch": committed["dep_batch"]})
            state["dep"] += 2
        t_commit = time.time()
        res["t_commit_driver"] = t_commit
        # ---- the disconnect
        res["delay"] = delay = round(rng.uniform(3, 15), 2)
        if kind == "base":
            client.send(cmd="finish")
        else:
            time.sleep(delay)
            end = time.time() + 10
            while time.time() < end and observer.old_pods() < 1:
                time.sleep(0.3)
            res["old_pods_before_issue"] = observer.old_pods()
            res["last_ids_before_issue"] = client.last_ids() if client else None
            t_issue = time.time()
            if kind == "a":
                how = "close" if state["a_count"] % 2 == 0 else "exc"
                state["a_count"] += 1
                res["how"] = how
                client.send(cmd="close", how=how)
            elif kind == "b":
                client.kill_inner(pid)
            elif kind == "c":
                sh("docker", "network", "disconnect", NET, CLIENT)
            elif kind == "d":
                cliset.sigint(cli_pids)
            res["t_issue"], res["t_done"] = t_issue, time.time()
            time.sleep(0.3)
            after = {a: [pod_row(p) for p in c.apps.pods(a)] for a in fx.ROLLED}
            res["old_pods_after_issue"] = sum(1 for pods in after.values() for p in pods if p["image"] != new_ref)
        # ---- wait for convergence and for the streams to go
        end_roll = t_commit + ROLLOUT_TIMEOUT
        end_rel = (t_issue or t_commit) + RELEASE_WINDOW
        released_at = None
        while True:
            now = time.time()
            rolled = "a4" in observer.t_new and "batch" in observer.t_new
            n_conn, n_mach = sampler.count(client_ip)
            gone = (t_issue is not None) or (client is not None and any(e.get("ev") == "exit" for e in client.events))
            if released_at is None and gone and n_mach == len(MACHINES) and n_conn == 0:
                released_at = now
            if (rolled or now > end_roll) and ((released_at is not None and now - released_at > 3) or now > end_rel):
                break
            time.sleep(1)
        t_wait_end = time.time()
        res["rolled"] = {g: round(t - t_commit, 2) for g, t in observer.t_new.items()}
        res["rollout_timeout"] = not ("a4" in observer.t_new and "batch" in observer.t_new)
    except Exception as e:  # noqa: BLE001
        res["issues"].append(f"harness: {type(e).__name__}: {str(e)[:300]}")
    finally:
        t_wait_end = t_wait_end or time.time()
        observer.stop()
        res["t_commit_obs"] = dict(observer.t_commit)
        res["t_new_obs"] = dict(observer.t_new)
        res["observer_errors"] = observer.errors
        res["min_ready"] = observer.min_ready
        res["deployment_states_seen"] = {g: sorted(s) for g, s in observer.dep_states.items()}
        if client and kind == "c" and t_issue:
            # second attempt: where the cut fell, counted from the last line or event of each stream
            client.send(cmd="lasts")
            got = client.wait_for("lasts", 10)
            if got:
                res["stream_last_item"] = got["last"]
                res["cut_after_last_item_s"] = {k: round(t_issue - v, 2) for k, v in got["last"].items()}
            else:
                res["issues"].append("harness: the client did not answer the `lasts` command after the cut")
        if client:
            res["last_ids"] = client.last_ids()
            res["client_events"] = client.events
            if pid:
                client.kill_inner(pid)
            client.end()
        if kind == "c":
            sh("docker", "network", "connect", "--ip", CLIENT_IP, NET, CLIENT, check=False)
        if cliset:
            time.sleep(5)
            res["cli_alive_5s_after_issue"] = cliset.alive(cli_pids)
            res["last_ids"] = cliset.last_event_ids()
            res["cli_outputs"] = cliset.outputs()
            cliset.kill_all(cli_pids)
    # ---- the release of the streams, from the samples taken before the client was cleaned up
    t_ref = t_issue
    if kind == "base" and client:
        closed = next((e for e in client.events if e.get("ev") == "closed"), None)
        t_ref = (closed["t"] - closed["took"]) if closed else None
    res["release_ref"] = t_ref
    if t_ref:
        res["release_s"], res["conns_before_issue"] = release_time(sampler.window(t_trial0 - 2, t_wait_end), client_ip, t_ref)
    with gzip.open(os.path.join(OUT, f"{name}-conns.json.gz"), "wt") as f:
        json.dump([list(s) for s in sampler.window(t_trial0 - 2, time.time() + 1)], f)
    # ---- the state after
    try:
        time.sleep(2)
        c2 = cluster_at(obs_name)
        res["revision_after"] = c2.status().revision
        res["hist_len_after"] = {a: len(c2.apps.history(a)) for a in fx.ROLLED}
        res["resolved_after"] = {a: c2.apps.history(a)[0].resolved_images for a in fx.ROLLED}
        res["pods_after"] = {a: [pod_row(p) for p in c2.apps.pods(a)] for a in fx.ROLLED}
        res["bystanders_after"] = {a: sorted((p.id, p.generation) for p in c2.apps.pods(a)) for a in fx.BYSTANDERS}
        res["deployments_final"] = {g: c2._transport.request("GET", f"/v3/deployments/{d}").get("state") for g, d in observer.deployments.items()}
        try:
            c2.jobs.runs.cancel(run.id)
        except Exception as e:  # noqa: BLE001
            res["run_cancel"] = f"{type(e).__name__}: {str(e)[:100]}"
        evs = events_after(c2, e0)
        e1 = evs[-1]["id"] if evs else e0
        res["events_window"] = [e0, e1]
        res["events"] = [{"id": e.get("id"), "type": e.get("type"), "app_id": e.get("app_id"), "data": e.get("data")} for e in evs]
        state["events"] = e1
        last = res.get("last_ids") or {}
        resumed = {}
        for i, types in enumerate(WATCHES):
            k = f"watch{i}"
            if k not in last:
                resumed[k] = {"error": "no last id from the client"}
                continue
            page = [e["id"] for e in events_after(c2, last[k], types)]
            got, err = resume(c2, types, last[k], page)
            resumed[k] = {"last": last[k], "types": types, "page": page, "resumed": got, "error": err}
        res["resumed"] = resumed
    except Exception as e:  # noqa: BLE001
        res["issues"].append(f"harness after: {type(e).__name__}: {str(e)[:300]}")
    res["observer_rows"] = observer.rows
    res["uptime_end"] = uptime()
    state["current"] = tag
    return res


def save_result(name, res):
    rows = res.pop("observer_rows", None)
    with gzip.open(os.path.join(OUT, f"{name}.json.gz"), "wt") as f:
        json.dump(res, f, default=str)
    if rows is not None:
        with gzip.open(os.path.join(OUT, f"{name}-observer.json.gz"), "wt") as f:
            json.dump(rows, f)


# ------------------------------------------------------------------ setup and the run

def load_state():
    return json.load(open(os.path.join(OUT, "state.json")))


def save_state(state):
    json.dump(state, open(os.path.join(OUT, "state.json"), "w"))


def setup():
    log("setup: images")
    shared = os.path.join(HERE, "..", "shared", "fleet.sh")
    for tag in [f"t{i}" for i in range(TAGS + 1)] + ["by"]:
        sh("bash", shared, "push-image", f"ft205:{tag}", timeout=300)
    log("setup: client container files")
    sh("docker", "exec", CLIENT, "mkdir", "-p", "/ft205")
    for f in ("client.py", "fixtures.py"):
        sh("docker", "cp", os.path.join(HERE, f), f"{CLIENT}:/ft205/{f}")
    log("setup: CLI container")
    sh("docker", "rm", "-f", CLI, check=False)
    sh("docker", "run", "-d", "--name", CLI, "--network", NET, "--ip", CLI_IP, "--cpus", "1", "--memory", "512m",
       "--entrypoint", "sleep", "nca-live-machine:1", "infinity")
    sh("docker", "cp", os.environ["NCA_BIN"], f"{CLI}:/usr/local/bin/nca")
    sh("docker", "exec", CLI, "chmod", "755", "/usr/local/bin/nca")
    for m in CONTROLLERS:
        cli_exec("nca", "context", "add", f"ctx-{m}", "--endpoint", f"https://{live.ip_of(m)}:7400", "--api-key-stdin", input=live.api_key())
    log("setup: apps at t0")
    c = cluster_at("m2")
    a4, batch = fx.rolled("t0")
    d = c.deploy(a4, *batch, *fx.bystanders(), fx.job())
    d.wait_ready(timeout="5m")
    st = c.status()
    save_state({"current": "t0", "next": 1, "events": 0, "a_count": 0, "dep": int(d.id.split("-")[1])})
    log(f"setup done: revision {st.revision}, leader {st.leader_id}, deployment {d.id}; CLI container: "
        + cli_exec("nca", "--version").stdout.strip())


def trials(args):
    state = load_state()
    sampler = Sampler()
    time.sleep(3)
    plan = []
    for r in range(1, args.rounds + 1):
        order = list(args.variants)
        random.Random(MASTER_SEED * 10 + r).shuffle(order)
        for kind in order:
            plan.append((f"r{r}-{kind}", kind, MASTER_SEED * 1000 + len(plan) + 1))
    log("plan:", [(p[0], p[2]) for p in plan])
    for name, kind, seed in plan:
        if args.only and name not in args.only:
            continue
        log(f"=== trial {name} seed {seed} load {load1():.1f}")
        res = trial(name, kind, seed, state, sampler)
        save_result(name, res)
        save_state(state)
        log(f"=== {name}: rolled {res.get('rolled')} release_s {res.get('release_s')} issues {res.get('issues')} load {load1():.1f}")
    sampler.stop()


def main():
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("action", choices=["setup", "trials", "cleanup"])
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--variants", default="base,a,b,c,d")
    ap.add_argument("--rounds", type=int, default=5)
    args = ap.parse_args()
    args.variants = args.variants.split(",")
    OUT = os.path.abspath(args.out)
    os.makedirs(OUT, exist_ok=True)
    if args.action == "setup":
        setup()
    elif args.action == "trials":
        trials(args)
    else:
        sh("docker", "rm", "-f", CLI, check=False)


if __name__ == "__main__":
    main()
