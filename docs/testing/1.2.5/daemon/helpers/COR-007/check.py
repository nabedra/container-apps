#!/usr/bin/env python3
"""COR-007 on 1.2.5: `nca setup` on a bare machine makes a one-voter cluster. Records what EXPECTED.md lists.

    check.py OUTDIR          after `cluster.sh machines 1`, with FIX_PREFIX, FIX_SUBNET and FIX_WORK set (run.sh)

The API key lives in memory and in $FIX_WORK/api_key (0600, removed by `cluster.sh down`). Every line written
is scrubbed of it.
"""
import base64
import gzip
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SHARED = os.path.normpath(os.path.join(HERE, "../shared"))
PREFIX = os.environ["FIX_PREFIX"]
SUBNET = os.environ["FIX_SUBNET"]
WORK = os.environ["FIX_WORK"]
M1_IP = f"{SUBNET}.11"
ROUTER = f"{SUBNET}.2"
IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"
METADATA = "169.254.169.254"
PCAP = "/var/lib/nca-live/cor007.pcap"

OUT = sys.argv[1]
KEY = ""
RESULTS = []
LOG = None


def scrub(text):
    if KEY:
        text = text.replace(KEY, "<admin key>")
        for part in KEY.split(".")[1:]:
            text = text.replace(part, "<key part>")
    return re.sub(r"nca_v1\.[A-Za-z0-9_.=-]{8,}", "<admin key>", text)


def say(message=""):
    line = scrub(str(message))
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def save(name, text):
    with open(os.path.join(OUT, name), "w") as file:
        file.write(scrub(text))


def observe(sid, what, ok, detail=""):
    RESULTS.append({"id": sid, "what": what, "observed": bool(ok), "detail": scrub(str(detail))})
    say(f"OBSERVED {sid} {'true ' if ok else 'FALSE'} {what}" + (f" :: {detail}" if detail != "" else ""))
    return bool(ok)


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def run(cmd, timeout=180, stdin=None, env=None):
    began = time.monotonic()
    done = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
                          input=stdin if stdin is not None else "", env=env)
    done.seconds = time.monotonic() - began
    return done


def cluster(*args, **kwargs):
    return run(["bash", os.path.join(SHARED, "cluster.sh"), *args], **kwargs)


def mx(*cmd, **kwargs):
    return cluster("mx", "m1", *cmd, **kwargs)


def nca_json(*args):
    done = mx("nca", "--json", *args)
    try:
        return done, json.loads(done.stdout)
    except ValueError:
        return done, None


def container(name):
    return f"{PREFIX}-{name}"


def docker(*args, **kwargs):
    done = run(["docker", *args], **kwargs)
    if done.returncode:
        raise RuntimeError(f"docker {' '.join(args[:3])}: exit {done.returncode}: {scrub(done.stderr)[:300]}")
    return done


def running():
    names = docker("ps", "--format", "{{.Names}}").stdout.split()
    return sorted(n for n in names if n.startswith(PREFIX + "-"))


def client(script, endpoint, timeout=150):
    """A script in the client container, with only the URL and the key in its environment."""
    env = dict(os.environ, NCA_API_KEY=KEY, NCA_ENDPOINT=endpoint, NCA_FIXTURE_IMAGE=IMAGE)
    return run(["docker", "exec", "-i", "-e", "NCA_API_KEY", "-e", "NCA_ENDPOINT", "-e", "NCA_FIXTURE_IMAGE",
                "-e", "PYTHONPATH=/sdk/src", "-e", "PYTHONDONTWRITEBYTECODE=1", container("client"),
                "python3", "-"], stdin=script, env=env, timeout=timeout)


def as_json(done):
    try:
        return json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {}


def wait_for_load(limit=8.0, minutes=30):
    deadline = time.monotonic() + minutes * 60
    while os.getloadavg()[0] >= limit and time.monotonic() < deadline:
        say(f"waiting for load below {limit}: {uptime()}")
        time.sleep(30)
    say(f"load gate: {'below' if os.getloadavg()[0] < limit else 'NOT below (ran anyway)'} {limit}; {uptime()}")


# ── the capture ─────────────────────────────────────────────────────────────────────────────────

LINE = re.compile(r"^(?P<t>\d+\.\d+)\s+(?P<if>\S+)\s+(?P<dir>In|Out|B|M|P)\s+(?P<rest>.*)$")


def address_of(endpoint):
    """`1.2.3.4.567` -> `1.2.3.4`; `fe80::1.546` -> `fe80::1`."""
    endpoint = endpoint.rstrip(":")
    for text in (endpoint, endpoint.rsplit(".", 1)[0]):
        try:
            return ipaddress.ip_address(text)
        except ValueError:
            continue
    return None


def analyse(text, own):
    """Every packet that left eth0, sorted into what counts as contacting another machine and what does not."""
    counted, listed, unparsed, lines = [], [], [], 0
    for line in text.splitlines():
        m = LINE.match(line)
        if not m:
            continue
        lines += 1
        rest = m["rest"]
        if m["if"] != "eth0" or m["dir"] == "In":
            continue
        arp = re.match(r"ARP, Request who-has (\S+?)(?: \([^)]*\))? tell (\S+?),", rest)
        if arp:
            target = ipaddress.ip_address(arp[1])
            if str(target) in own:
                listed.append(("arp-own", str(target), line))
            elif str(target) == ROUTER:
                listed.append(("arp-router", str(target), line))
            else:
                counted.append(("arp", str(target), line))
            continue
        if rest.startswith("ARP, Reply"):
            listed.append(("arp-reply", "", line))
            continue
        ip = re.match(r"IP6? (\S+) > (\S+?): ", rest)
        if not ip:
            unparsed.append(line)
            continue
        target = address_of(ip[2])
        if target is None:
            unparsed.append(line)
        elif target.is_multicast or str(target) in ("255.255.255.255", f"{SUBNET}.255"):
            listed.append(("multicast-broadcast", str(target), line))
        elif str(target) == METADATA:
            listed.append(("cloud-metadata", str(target), line))
        elif str(target) in own:
            listed.append(("own", str(target), line))
        else:
            counted.append(("ip", str(target), line))
    return {"lines": lines, "counted": counted, "listed": listed, "unparsed": unparsed}


# ── the check ───────────────────────────────────────────────────────────────────────────────────

def main():
    global KEY, LOG
    os.makedirs(OUT, exist_ok=True)
    LOG = open(os.path.join(OUT, "run.log"), "w")
    say(f"COR-007 check; prefix {PREFIX}, subnet {SUBNET}.0/24; {time.strftime('%Y-%m-%dT%H:%M:%S%z')}")
    say(f"uptime at the start: {uptime()}")
    say("binary sha256: " + open(os.path.join(WORK, "candidate.sha256")).read().split()[0])
    say("nca version on m1: " + mx("nca", "version").stdout.strip())
    say("Docker on m1: " + mx("docker", "version", "--format", "{{.Server.Version}}").stdout.strip())

    # S0: a machine with Docker and the binary that is in no cluster
    residue = cluster("residue", "m1").stdout
    save("residue-before.txt", residue)
    say(residue.rstrip())
    proc = mx("pgrep", "-x", "nca")
    before = mx("nca", "cluster", "status")
    say(f"before setup: pgrep -x nca exit {proc.returncode}; `nca cluster status` exit {before.returncode}: "
        f"{before.stderr.strip()[:200]}")
    docker_ok = mx("docker", "info", "--format", "{{.ServerVersion}}").returncode == 0
    observe("S0", "Docker and the binary, in no cluster, no daemon installed",
            docker_ok and "/etc/nca: absent" in residue and "/var/lib/nca: absent" in residue
            and re.search(r"^units: *$", residue, re.M) is not None and proc.returncode != 0 and before.returncode != 0)
    sudo = mx("sh", "-c", "command -v sudo")
    prefix = ["sudo"] if sudo.returncode == 0 else []
    say(f"sudo on m1: {sudo.stdout.strip() or 'none: the command runs as root without it'}")
    say(f"whoami on m1: {mx('id', '-un').stdout.strip()}; host name: {mx('cat', '/proc/sys/kernel/hostname').stdout.strip()}")

    wait_for_load()

    # S14: nothing else runs but the router
    for name in ("web", "registry", "client"):
        docker("stop", "-t", "2", container(name))
    others = [n for n in running() if n != container("m1")]
    say(f"other containers of the fixture running during setup: {others}")

    own = set(re.findall(r"inet6? ([0-9a-f.:]+)/", mx("ip", "-o", "addr").stdout))
    say(f"m1's addresses before setup: {sorted(own)}")
    say("m1's routes before setup: " + mx("ip", "-4", "route").stdout.strip().replace("\n", " | "))
    docker("exec", "-d", container("m1"), "tcpdump", "-i", "any", "-nn", "-U", "-Z", "root", "-w", PCAP)
    for _ in range(40):
        if mx("test", "-s", PCAP).returncode == 0:
            break
        time.sleep(0.25)
    mx("bash", "-c", "echo marker > /dev/udp/127.0.0.1/9")
    time.sleep(1)

    # the command
    command = [*prefix, "nca", "setup", "--name", "prod", "--advertise", f"{M1_IP}:7400"]
    say(f"== {' '.join(command)}   ({uptime()})")
    t0 = time.monotonic()
    t0_wall = time.time()
    setup = mx(*command, timeout=200)
    setup_seconds = time.monotonic() - t0
    found = re.findall(r"nca_v1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+", setup.stdout + "\n" + setup.stderr)
    KEY = found[0] if found else ""
    if KEY:
        with open(os.open(os.path.join(WORK, "api_key"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
            file.write(KEY + "\n")
    save("setup.stdout.txt", setup.stdout)
    save("setup.stderr.txt", setup.stderr)
    say(f"exit {setup.returncode} after {setup_seconds:.2f} s\n--- stdout\n{setup.stdout.rstrip()}\n--- stderr\n"
        f"{setup.stderr.rstrip()}\n---")
    cluster_id = (re.search(r"^cluster\s+\S+ \(id ([0-9a-f-]{36})\)", setup.stdout, re.M) or [None, ""])[1]
    machine_id = (re.search(r"^machine\s+(\S+) at (\S+)", setup.stdout, re.M) or [None, ""])[1]
    fingerprint = (re.search(r"^ca fingerprint\s+([0-9a-fA-F:]+)", setup.stdout, re.M) or [None, ""])[1]
    in_stdout, in_stderr = (setup.stdout.count(KEY), setup.stderr.count(KEY)) if KEY else (0, 0)
    say(f"parsed: cluster id {cluster_id}, machine {machine_id}, ca fingerprint {fingerprint}; key occurrences: "
        f"stdout {in_stdout}, stderr {in_stderr}; `nca_v1.` in stdout {setup.stdout.count('nca_v1.')}")

    # S7, S8: the reads on m1
    status_done, status = nca_json("cluster", "status")
    status_at = time.monotonic() - t0
    say(f"cluster status --json (finished {status_at:.2f} s after T0): {status_done.stdout.strip()}")
    machine_done, machine = nca_json("machine", "get", machine_id or "0000000000000001")
    machine_at = time.monotonic() - t0
    brief = {k: v for k, v in (machine or {}).items() if k != "resources"}
    say(f"machine get --json (finished {machine_at:.2f} s after T0): {json.dumps(brief)}")
    save("machine-get.json", machine_done.stdout)
    plain = mx("nca", "cluster", "status")
    plain_at = time.monotonic() - t0
    say(f"cluster status, plain (finished {plain_at:.2f} s after T0):\n{plain.stdout.rstrip()}")
    status, machine = status or {}, machine or {}

    # S13: the capture ends at least 12 s after T0, before the client is back
    time.sleep(max(0.0, 12.0 - (time.monotonic() - t0)))
    own |= set(re.findall(r"inet6? ([0-9a-f.:]+)/", mx("ip", "-o", "addr").stdout))
    mx("pkill", "-INT", "-x", "tcpdump")
    captured_for = time.monotonic() - t0
    time.sleep(1)
    say(f"capture stopped {captured_for:.1f} s after T0; m1's addresses now: {sorted(own)}")

    # S9: the client container
    docker("start", container("client"))
    answer = client("""
import json, os
from nabedra_container_apps import Cluster
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    s = c.status()
print(json.dumps({"name": s.name, "id": s.id, "leader": s.leader_id, "voters": s.voter_ids,
                  "machines": s.machine_count, "apps": s.app_count, "pods": s.pod_count, "endpoint": c.endpoint}))
""", f"https://{M1_IP}:7400")
    sdk_at = time.monotonic() - t0
    sdk = as_json(answer)
    say(f"client container, Cluster(url, api_key=key).status() (finished {sdk_at:.2f} s after T0, exit "
        f"{answer.returncode}): {answer.stdout.strip()} {answer.stderr.strip()[-400:]}")

    capture = mx("tcpdump", "-nn", "-tt", "-r", PCAP)
    with gzip.open(os.path.join(OUT, "m1-packets.txt.gz"), "wt") as file:
        file.write(scrub(capture.stdout))
    net = analyse(capture.stdout, own)
    # Docker redirects the resolver's port, so the DNS decoder has to be forced onto these packets.
    dns = mx("tcpdump", "-nn", "-r", PCAP, "-T", "domain", "udp and host 127.0.0.11")
    net["dns_names"] = sorted(set(re.findall(r" (?:A|AAAA|SRV|TXT)\? (\S+)", dns.stdout)))
    marker = next((float(m[1]) for m in re.finditer(r"^(\d+\.\d+) lo .* > 127\.0\.0\.1\.9: ", capture.stdout, re.M)), None)
    kinds = {}
    for kind, target, _ in net["listed"]:
        kinds[f"{kind} {target}".strip()] = kinds.get(f"{kind} {target}".strip(), 0) + 1
    say(f"capture: {net['lines']} packets on all interfaces, the marker sent on lo {t0_wall - marker if marker else float('nan'):.1f} s "
        f"before T0; out of eth0 counted as contact: {len(net['counted'])}; not counted: {kinds}; unparsed on eth0: "
        f"{len(net['unparsed'])}; DNS names asked of the local resolver: {net['dns_names']}")
    for kind, target, line in net["counted"][:40]:
        say(f"  contact: {line}")
    for line in net["unparsed"][:20]:
        say(f"  unparsed: {line}")

    one_voter = len(status.get("voter_ids") or []) == 1 and status["voter_ids"][0] == status.get("leader_id")
    observe("S1", "exit 0 and a new cluster whose id the status shows",
            setup.returncode == 0 and cluster_id != "" and status.get("id") == cluster_id,
            f"exit {setup.returncode}, printed id {cluster_id}, status id {status.get('id')}")
    observe("S2", "exactly one voter, equal to the leader and to this machine",
            one_voter and status["voter_ids"][0] == machine_id,
            f"voters {status.get('voter_ids')}, leader {status.get('leader_id')!r}, machine {machine_id}")
    observe("S7", "name prod, one voter equal to the leader, 1 machine, 0 apps, 0 pods, within 30 s",
            status.get("name") == "prod" and one_voter and status.get("machine_count") == 1
            and status.get("app_count") == 0 and status.get("pod_count") == 0 and "prod" in plain.stdout
            and status_at <= 30,
            f"name {status.get('name')!r}, voters {status.get('voter_ids')}, leader {status.get('leader_id')!r}, machines "
            f"{status.get('machine_count')}, apps {status.get('app_count')}, pods {status.get('pod_count')}, plain "
            f"output shows prod {'prod' in plain.stdout}, at {status_at:.2f} s")
    record = (machine.get("state") == "active" and machine.get("last_seen") is not None
              and machine.get("address") == f"{M1_IP}:7400" and machine.get("id") == machine_id)
    fields = f"state {machine.get('state')!r}, last_seen {machine.get('last_seen')}, address {machine.get('address')}, " \
             f"role {machine.get('role')}, raft_role {machine.get('raft_role')}, ingress {machine.get('ingress')}"
    observe("S4", "the machine's record is active and reachable (state active, last_seen set)", record, fields)
    observe("S8", "`nca machine get` showed it within 30 s", record and machine_at <= 30, f"at {machine_at:.2f} s")
    observe("S9", "Cluster(url, api_key=key).status() from the client container, over TLS, within 30 s",
            answer.returncode == 0 and sdk.get("name") == "prod" and sdk.get("id") == cluster_id and sdk_at <= 30,
            f"{sdk} at {sdk_at:.2f} s")
    observe("S13", "setup contacted no other machine (nothing left eth0 for another address)",
            marker is not None and marker < t0_wall and not net["counted"] and not net["unparsed"],
            f"{len(net['counted'])} packets counted, targets {sorted({t for _, t, _ in net['counted']})}; "
            f"{len(net['unparsed'])} unparsed; {net['lines']} packets captured over {captured_for:.1f} s")
    observe("S14", "setup succeeded with no other container running but the router",
            setup.returncode == 0 and others == [container("fw")], f"running besides m1: {others}")

    # S3, S5: CA, keys, the admin key
    names = mx("sqlite3", "-readonly", "/var/lib/nca/local.db", "SELECT key FROM identity ORDER BY key").stdout.split()
    say(f"names in the identity table of local.db (values not read): {names}")
    disk_ca = mx("sqlite3", "-readonly", "/var/lib/nca/local.db",
                 "SELECT CAST(value AS TEXT) FROM identity WHERE key = 'ca.pem'").stdout
    der_of = lambda pem: base64.b64decode("".join(re.search(r"-----BEGIN CERTIFICATE-----(.*?)-----END", pem, re.S)[1].split()))
    disk_print = hashlib.sha256(der_of(disk_ca)).hexdigest() if "BEGIN CERTIFICATE" in disk_ca else ""
    meta, parts = {}, KEY.split(".")
    if len(parts) == 3:
        meta = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    ca_text = meta.get("ca_certificate", "")
    key_der = (der_of(ca_text) if "BEGIN" in ca_text else base64.b64decode("".join(ca_text.split()))) if ca_text else b""
    key_print = hashlib.sha256(key_der).hexdigest() if key_der else ""
    printed = fingerprint.replace(":", "").lower()
    say(f"CA fingerprints: printed {printed}, of ca.pem on disk {disk_print}, of the CA in the key {key_print}")
    wanted = {"ca.pem", "ca.key", "worker_ca.pem", "worker_ca.key", "data_key", "cert.pem", "key.pem"}
    observe("S3", "the cluster CA and keys exist, and the printed fingerprint is that CA's",
            wanted <= set(names) and printed != "" and printed == disk_print == key_print,
            f"missing names {sorted(wanted - set(names))}; fingerprints equal {printed == disk_print == key_print}")
    tokens_done, tokens = nca_json("token", "list")
    say(f"token list --json: {tokens_done.stdout.strip()}")
    items = (tokens or {}).get("items", []) if isinstance(tokens, dict) else (tokens or [])
    sys.path.insert(0, SHARED)
    info = {}
    try:
        from clients import Direct
        info = Direct(os.path.join(WORK, "api_key"), [M1_IP]).json("GET", "/v3/info")
    except Exception as error:  # noqa: BLE001
        say(f"GET /v3/info: {error}")
    say(f"GET /v3/info with the key: {json.dumps(info)}")
    say(f"the key: {len(parts)} parts, prefix {parts[0]!r}, {len(KEY)} characters, metadata fields {sorted(meta)}")
    observe("S5", "one admin API key, a self-contained nca_v1 credential",
            len(parts) == 3 and parts[0] == "nca_v1" and meta.get("cluster_id") == cluster_id and key_print != ""
            and len(items) == 1 and items[0].get("scope") == "admin" and items[0].get("id") == meta.get("token_id")
            and info.get("scope") == "admin",
            f"{len(items)} API keys listed, scopes {[i.get('scope') for i in items]}, /v3/info scope {info.get('scope')!r}, "
            f"metadata cluster id equals printed {meta.get('cluster_id') == cluster_id}")

    # S10-S12: deploy
    docker("start", container("registry"))
    wait_for_load()
    say(f"== deploy a one-pod app from the client container ({uptime()})")
    answer = client("""
import json, os, time
from nabedra_container_apps import App, Cluster, Route
app = App("web", image=os.environ["NCA_FIXTURE_IMAGE"], port=8080, scale=1, health="/",
          command=["sh", "-c", 'echo "ok one" > /tmp/index.html; exec httpd -f -p 8080 -h /tmp'],
          routes=[Route("web.test", https=False)], reserved_cpu=0.05, reserved_memory="32Mi", max_memory="64Mi",
          stop_timeout="1s")
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    literal = callable(getattr(c.apps, "deploy", None))
    began = time.monotonic()
    d = c.apps.deploy(app) if literal else c.deploy(app)
    answered = time.monotonic() - began
    pods, ready = [], None
    while time.monotonic() - began < 90:
        pods = c.apps.pods("web")
        if len(pods) == 1 and pods[0].state == "ready" and pods[0].ready:
            ready = time.monotonic() - began
            break
        time.sleep(0.5)
    s = c.status()
print(json.dumps({"apps_has_deploy": literal, "deployment": d.id, "revision": d.revision, "action": d.action,
                  "answered": round(answered, 2), "ready_after": None if ready is None else round(ready, 2),
                  "pods": [{"id": p.id, "machine": p.machine_id, "state": p.state, "ready": p.ready,
                            "addresses": p.addresses} for p in pods],
                  "app_count": s.app_count, "pod_count": s.pod_count}))
""", f"https://{M1_IP}:7400")
    dep = as_json(answer)
    say(f"deploy: exit {answer.returncode}; {answer.stdout.strip()} {answer.stderr.strip()[-600:]}")
    containers = mx("docker", "ps", "--format", "{{.Names}} {{.Image}} {{.Status}}").stdout.strip()
    say(f"docker ps on m1:\n{containers}")
    route = run(["docker", "exec", container("client"), "python3", "-c",
                 "import urllib.request as u; r=u.urlopen(u.Request('http://%s/', headers={'Host': 'web.test'}), "
                 "timeout=10); print(r.status, r.read().decode().strip())" % M1_IP], timeout=30)
    say(f"GET http://{M1_IP}/ with Host web.test from the client: {route.stdout.strip()} {route.stderr.strip()[-200:]}")
    pods = dep.get("pods") or []
    pod_container = [c for c in containers.splitlines() if c.startswith("nca-web-") and IMAGE.rsplit(":", 1)[0] in c]
    observe("S10", "deploying a one-pod app returns a deployment with a revision",
            bool(dep.get("deployment")) and isinstance(dep.get("revision"), int) and dep["revision"] >= 1,
            f"id {dep.get('deployment')}, revision {dep.get('revision')}, action {dep.get('action')}, answered after "
            f"{dep.get('answered')} s")
    observe("S11", "its one pod is ready on this machine within 60 s",
            len(pods) == 1 and pods[0]["ready"] and pods[0]["state"] == "ready" and pods[0]["machine"] == machine_id
            and dep.get("ready_after") is not None and dep["ready_after"] <= 60 and len(pod_container) == 1,
            f"ready after {dep.get('ready_after')} s, pods {[(p['id'], p['machine'], p['state']) for p in pods]}, "
            f"its containers in docker ps: {pod_container}")
    observe("S12", "`cluster.apps.deploy` exists as the specification writes it", dep.get("apps_has_deploy") is True,
            f"hasattr(cluster.apps, 'deploy') = {dep.get('apps_has_deploy')}; deployed with "
            f"{'cluster.apps.deploy' if dep.get('apps_has_deploy') else 'cluster.deploy'}(app)")

    # S6: printed once
    say("== the key afterwards")
    shown = []
    for words in (["status"], ["status", "--json"], ["cluster", "status"], ["cluster", "status", "--json"],
                  ["machines"], ["machines", "--json"], ["machine", "get", machine_id or "-"], ["context", "list"],
                  ["context", "list", "--json"], ["token", "list"], ["apps"], ["setup"], ["setup", "--json"]):
        done = mx("nca", *words)
        hit = bool(KEY) and (KEY in done.stdout or KEY in done.stderr or KEY.split(".")[2] in done.stdout + done.stderr)
        say(f"nca {' '.join(words)}: exit {done.returncode}, {len(done.stdout)} bytes of stdout, shows the key: {hit}")
        if words[0] == "setup":
            say(f"  {done.stdout.strip()[:300]} {done.stderr.strip()[:200]}")
        if hit:
            shown.append(" ".join(words))

    def files_with_key(*paths):
        done = run(["docker", "exec", "-i", container("m1"), "grep", "-rlaF", "-D", "skip", "-f", "-", *paths],
                   stdin=KEY + "\n", timeout=300)
        return done.stdout.split()

    in_data = files_with_key("/etc/nca", "/var/lib/nca", "/run/nca") if KEY else ["no key"]
    journal = mx("journalctl", "--no-pager", "-o", "cat", timeout=300).stdout
    elsewhere = files_with_key("/root", "/etc", "/var/log", "/var/tmp", "/tmp", "/home") if KEY else []
    modes = mx("sh", "-c", "stat -c '%a %U %n' /root/.config/nca/* 2>/dev/null").stdout.strip()
    say(f"files under /etc/nca, /var/lib/nca, /run/nca with the key: {in_data}; journal {len(journal)} bytes, holds the "
        f"key: {bool(KEY) and KEY in journal}; files of /root /etc /var/log /var/tmp /tmp /home with the key: {elsewhere}; {modes}")
    observe("S6", "the key was printed once",
            in_stdout == 1 and in_stderr == 0 and not shown and not in_data and KEY not in journal and len(journal) > 0,
            f"setup stdout {in_stdout}, stderr {in_stderr}; later commands showing it {shown}; data files {in_data}; "
            f"journal {KEY in journal}; other files {elsewhere}")

    listing = mx("sh", "-c", "systemctl is-active nca; systemctl is-enabled nca; ls /etc/systemd/system/nca* ").stdout
    say("units afterwards: " + listing.strip().replace("\n", " "))
    say("daemon journal, warnings and errors:")
    for line in mx("sh", "-c", "journalctl -u nca --no-pager -o cat | grep -E 'WARN|ERROR' | head -30").stdout.splitlines():
        say("  " + line[:300])
    save("journal-nca.txt", mx("journalctl", "-u", "nca", "--no-pager", timeout=300).stdout)
    say(f"uptime at the end: {uptime()}")
    save("result.json", json.dumps(RESULTS, indent=1))
    say("observed false: " + str([r["id"] for r in RESULTS if not r["observed"]]))


if __name__ == "__main__":
    main()
