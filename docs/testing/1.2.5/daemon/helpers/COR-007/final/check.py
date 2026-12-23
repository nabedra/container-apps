#!/usr/bin/env python3
"""COR-007 on a GitHub-hosted runner: `sudo nca setup` on the runner itself. Records what EXPECTED.md lists.
A copy of ../runner/check.py with S13r and two time stamps (EXPECTED.md says which).

    check.py OUTDIR      after run.sh has installed /usr/local/bin/nca; COR007_WORK is its work directory

The API key lives in memory and in KEY_FILE (tmpfs, 0600, removed at the end). Every line written is scrubbed.
"""
import base64
import gzip
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SHARED = os.path.normpath(os.path.join(HERE, "../../shared"))
ROOT = os.path.normpath(os.path.join(HERE, "../../../../../../.."))
WORK = os.environ["COR007_WORK"]
IMAGE = "busybox:stable"
METADATA = "169.254.169.254"
PCAP = "/var/tmp/cor007.pcap"
TRACER = "nca-o3b-tracer"
CLIENT = "nca-o3b-client"
CLIENT_IMAGE = "python:3.11-slim-bookworm"
KEY_FILE = "/dev/shm/cor007-o3b-key"
ENGINE = ("dockerd", "containerd", "containerd-shim", "docker-proxy")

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


def save_gz(name, text):
    with gzip.open(os.path.join(OUT, name), "wt") as file:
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


def sudo(*cmd, **kwargs):
    return run(["sudo", *cmd], **kwargs)


def sh(script, **kwargs):
    return run(["sudo", "sh", "-c", script], **kwargs)


def nca_json(*args):
    done = sudo("nca", "--json", *args)
    try:
        return done, json.loads(done.stdout)
    except ValueError:
        return done, None


def docker(*args, **kwargs):
    done = run(["docker", *args], **kwargs)
    if done.returncode:
        raise RuntimeError(f"docker {' '.join(args[:3])}: exit {done.returncode}: {scrub(done.stderr)[:300]}")
    return done


def client(script, endpoint, timeout=150):
    """A script in the client container, with only the URL and the key in its environment."""
    env = dict(os.environ, NCA_API_KEY=KEY, NCA_ENDPOINT=endpoint, NCA_FIXTURE_IMAGE=IMAGE)
    return run(["docker", "exec", "-i", "-e", "NCA_API_KEY", "-e", "NCA_ENDPOINT", "-e", "NCA_FIXTURE_IMAGE",
                "-e", "PYTHONPATH=/sdk/src", "-e", "PYTHONDONTWRITEBYTECODE=1", CLIENT,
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


def datagram(port):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.sendto(b"cor007", ("127.0.0.1", port))


# ── the addresses of this machine ───────────────────────────────────────────────────────────────

def addresses():
    """(own addresses, subnets of the bridges and other local links, default interface, router)."""
    route = run(["ip", "-4", "route", "show", "default"]).stdout.split()
    device, router = route[route.index("dev") + 1], route[route.index("via") + 1]
    own, local = set(), set()
    for line in run(["ip", "-o", "addr"]).stdout.splitlines():
        m = re.match(r"\d+:\s+(\S+)\s+inet6? (\S+)", line)
        if not m:
            continue
        interface = ipaddress.ip_interface(m[2])
        own.add(str(interface.ip))
        if m[1] not in (device, "lo") and not interface.ip.is_link_local:
            local.add(interface.network)
    return own, local, device, router


def kind_of(target, own, local):
    try:
        address = ipaddress.ip_address(target)
    except ValueError:
        return "unparsed"
    if address.version == 6 and address.ipv4_mapped:
        address = address.ipv4_mapped
    if address.is_loopback:
        return "loopback"
    if address.is_unspecified:
        return "unspecified"
    if str(address) == METADATA:
        return "cloud-metadata"
    if str(address) in own:
        return "own"
    if address.is_multicast or str(address) == "255.255.255.255":
        return "multicast-broadcast"
    if any(address in net for net in local if net.version == address.version):
        return "local-container"
    return "remote"


# ── the check ───────────────────────────────────────────────────────────────────────────────────

def main():
    global KEY, LOG
    os.makedirs(OUT, exist_ok=True)
    LOG = open(os.path.join(OUT, "run.log"), "w")
    say(f"COR-007 check on the runner; {time.strftime('%Y-%m-%dT%H:%M:%S%z')}")
    say(f"uptime at the start: {uptime()}")
    say("binary sha256: " + run(["sha256sum", "/usr/local/bin/nca"]).stdout.split()[0])
    say("nca version: " + run(["nca", "version"]).stdout.strip())
    say("Docker: " + docker("version", "--format", "{{.Server.Version}}").stdout.strip())
    say("sudo: " + run(["sudo", "-V"]).stdout.splitlines()[0])
    say("HOME under sudo: " + sh("echo $HOME").stdout.strip())

    own, local, device, router = addresses()
    route = run(["ip", "-4", "route", "get", "1.1.1.1"]).stdout.split()
    ip = route[route.index("src") + 1]
    say(f"default interface {device}, router {router}, advertise address {ip}; own addresses {sorted(own)}; "
        f"local subnets {sorted(map(str, local))}")

    # S0
    residue = sh("echo \"units: $(systemctl list-unit-files 'nca*' --no-legend | tr '\\n' ' ')\"; "
                 "for d in /etc/nca /var/lib/nca /run/nca; do if [ -e $d ]; then echo \"$d: present\"; "
                 "else echo \"$d: absent\"; fi; done; echo \"nft: $(nft list tables | grep -i nca | tr '\\n' ' ')\"; "
                 "echo \"links: $(ip -o link | grep -o 'nca[^:@ ]*' | tr '\\n' ' ')\"; "
                 "echo \"containers: $(docker ps -a --format '{{.Names}}' | tr '\\n' ' ')\"").stdout
    images = docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}").stdout.split()
    save("residue-before.txt", residue + "images: " + " ".join(images) + "\n")
    say(residue.rstrip())
    say(f"images before setup: {images}")
    proc = run(["pgrep", "-x", "nca"])
    before = sudo("nca", "cluster", "status")
    say(f"before setup: pgrep -x nca exit {proc.returncode}; `sudo nca cluster status` exit {before.returncode}: "
        f"{before.stderr.strip()[:200]}")
    observe("S0", "Docker and the binary, in no cluster, no daemon installed",
            "/etc/nca: absent" in residue and "/var/lib/nca: absent" in residue
            and re.search(r"^units: *$", residue, re.M) is not None and re.search(r"^nft: *$", residue, re.M) is not None
            and proc.returncode != 0 and before.returncode != 0
            and not any(i.split(":")[0] in ("caddy", "coredns/coredns", "busybox", "nginx") for i in images),
            residue.strip().replace("\n", "; "))

    # the tracer and the capture
    docker("build", "-q", "-t", TRACER, "-f", os.path.join(HERE, "Dockerfile.tracer"), HERE, timeout=600)
    trace = os.path.join(WORK, "trace")
    os.makedirs(trace, exist_ok=True)
    events_path = os.path.join(trace, "events.txt")
    docker("run", "-d", "--name", TRACER, "--privileged", "--pid=host", "--network", "none",
           "-e", "BPFTRACE_PERF_RB_PAGES=4096", "-v", "/sys:/sys", "-v", "/lib/modules:/lib/modules:ro",
           "-v", f"{HERE}:/bt:ro", "-v", f"{trace}:/t", TRACER, "sh", "-c",
           "mountpoint -q /sys/kernel/tracing || mount -t tracefs tracefs /sys/kernel/tracing; umask 022; "
           "exec bpftrace -B line /bt/send.bt >/t/events.txt 2>/t/errors.txt")

    def read(path):
        try:
            with open(path, errors="replace") as file:
                return file.read()
        except OSError:
            return ""

    for _ in range(120):
        if "READY" in read(events_path):
            break
        time.sleep(1)
    else:
        say("tracer errors:\n" + read(os.path.join(trace, "errors.txt"))[:3000])
        say(docker("logs", TRACER).stderr[-2000:])
        raise SystemExit("harness: the tracer did not attach; nothing was run")
    say("tracer attached: " + docker("exec", TRACER, "bpftrace", "--version").stdout.strip())

    wait_for_load()
    others = [n for n in docker("ps", "--format", "{{.Names}}").stdout.split()]
    say(f"containers running during setup: {others}")

    tcpdump = subprocess.Popen(["sudo", "tcpdump", "-i", "any", "-nn", "-U", "-s", "256", "-Z", "root", "-w", PCAP],
                               stdout=subprocess.DEVNULL, stderr=open(os.path.join(OUT, "tcpdump.stderr.txt"), "w"))
    for _ in range(60):
        if os.path.exists(PCAP) and os.path.getsize(PCAP) > 0:
            break
        time.sleep(0.25)
    time.sleep(1)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.connect_ex(("127.0.0.1", 12))

    # the command
    command = ["sudo", "nca", "setup", "--name", "prod", "--advertise", f"{ip}:7400"]
    say(f"== {' '.join(command)}   ({uptime()})")
    datagram(9)
    t0 = time.monotonic()
    t0_wall = time.time()
    setup = run(command, timeout=200)
    setup_seconds = time.monotonic() - t0
    datagram(10)
    found = re.findall(r"nca_v1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+", setup.stdout + "\n" + setup.stderr)
    KEY = found[0] if found else ""
    if KEY:
        with open(os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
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

    # S7, S8: the reads on the machine
    status_done, status = nca_json("cluster", "status")
    status_at = time.monotonic() - t0
    say(f"cluster status --json (finished {status_at:.2f} s after T0): {status_done.stdout.strip()}")
    machine_done, machine = nca_json("machine", "get", machine_id or "0000000000000001")
    machine_at = time.monotonic() - t0
    brief = {k: v for k, v in (machine or {}).items() if k != "resources"}
    say(f"machine get --json (finished {machine_at:.2f} s after T0): {json.dumps(brief)}")
    save("machine-get.json", machine_done.stdout)
    plain = sudo("nca", "cluster", "status")
    plain_at = time.monotonic() - t0
    say(f"cluster status, plain (finished {plain_at:.2f} s after T0):\n{plain.stdout.rstrip()}")
    status, machine = status or {}, machine or {}

    # S13: the window ends at least 12 s after T0, before the client is there
    time.sleep(max(0.0, 12.0 - (time.monotonic() - t0)))
    datagram(11)
    captured_for = time.monotonic() - t0
    time.sleep(1)
    own2, local2, _, _ = addresses()
    own |= own2
    local |= local2
    sudo("pkill", "-INT", "-x", "tcpdump")
    tcpdump.wait(timeout=30)
    docker("kill", "-s", "INT", TRACER)
    docker("wait", TRACER, timeout=60)
    say(f"window closed {captured_for:.1f} s after T0; own addresses now: {sorted(own)}; local subnets "
        f"{sorted(map(str, local))}")

    # S9: the client container
    docker("run", "-d", "--name", CLIENT, "-v", f"{ROOT}/sdk/python:/sdk:ro", CLIENT_IMAGE, "sleep", "infinity")
    answer = client("""
import json, os
from nabedra_container_apps import Cluster
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as c:
    s = c.status()
print(json.dumps({"name": s.name, "id": s.id, "leader": s.leader_id, "voters": s.voter_ids,
                  "machines": s.machine_count, "apps": s.app_count, "pods": s.pod_count, "endpoint": c.endpoint}))
""", f"https://{ip}:7400")
    sdk_at = time.monotonic() - t0
    sdk = as_json(answer)
    say(f"client container {docker('inspect', CLIENT, '--format', '{{json .NetworkSettings.Networks}}').stdout.strip()[:200]}")
    say(f"client container, Cluster(url, api_key=key).status() (finished {sdk_at:.2f} s after T0, exit "
        f"{answer.returncode}): {answer.stdout.strip()} {answer.stderr.strip()[-400:]}")

    # ── what the tracer and the capture saw
    raw = read(events_path)
    errors = read(os.path.join(trace, "errors.txt"))
    save_gz("trace-events.txt.gz", raw)
    save("trace-errors.txt", errors)
    events = []
    for line in raw.splitlines():
        parts = line.split("\t")
        if len(parts) == 9 and parts[0] == "E":
            events.append({"ns": int(parts[1]), "pid": int(parts[2]), "fam": parts[3] == "1", "process": parts[4],
                           "thread": parts[5], "proto": parts[6].replace("kprobe:", "").replace("_sendmsg", ""),
                           "to": parts[7], "port": int(parts[8])})
    events.sort(key=lambda e: e["ns"])
    markers = {e["port"]: e["ns"] for e in events
               if e["pid"] == os.getpid() and e["to"] == "127.0.0.1" and e["port"] in (9, 10, 11)}
    selftest = any(e["pid"] == os.getpid() and e["port"] == 12 and e["proto"] == "tcp" for e in events)
    lost = [l for l in (raw + "\n" + errors).splitlines() if re.search(r"\bLost \d+", l)]
    alive = selftest and {9, 10, 11} <= set(markers) and not lost
    say(f"tracer: {len(events)} events, markers {sorted(markers)}, self-test seen {selftest}, lost lines {lost[:3]}; "
        f"errors: {errors.strip()[:500]!r}")
    begin, end = markers.get(9, 0), markers.get(11, 0)
    window = [e for e in events if begin <= e["ns"] <= end and e["pid"] != os.getpid()]

    def summary(chosen):
        grouped = {}
        for e in chosen:
            key = (e["process"], e["proto"], e["to"], e["port"])
            first, count = grouped.get(key, ((e["ns"] - begin) / 1e9, 0))
            grouped[key] = (first, count + 1)
        return [f"{p} {proto} {to}:{port} x{count} first at {first:.2f} s"
                for (p, proto, to, port), (first, count) in sorted(grouped.items(), key=lambda kv: kv[1][0])]

    fam = [e for e in window if e["fam"]]
    engine = [e for e in window if not e["fam"] and e["process"].startswith(ENGINE)]
    rest = [e for e in window if not e["fam"] and not e["process"].startswith(ENGINE)]
    counted_nca = [e for e in fam if e["proto"] != "packet" and kind_of(e["to"], own, local) in ("remote", "unparsed")]
    counted_engine = [e for e in engine
                      if e["proto"] != "packet" and kind_of(e["to"], own, local) in ("remote", "unparsed")]
    say(f"window: {len(window)} events; of nca processes {len(fam)}, of the Docker engine {len(engine)}, of others "
        f"{len(rest)}; marker 'setup returned' at {(markers.get(10, begin) - begin) / 1e9:.2f} s")
    say("every send and connect of nca processes in the window:")
    for line in summary(fam):
        say("  nca  " + line)
    say("of the Docker engine:")
    for line in summary(engine)[:60]:
        say("  engine  " + line)
    say(f"counted to another machine: nca {len(counted_nca)}, engine {len(counted_engine)}")
    for line in summary(counted_nca):
        say("  contact nca  " + line)
    for line in summary(counted_engine)[:40]:
        say("  contact engine  " + line)
    say("other processes, to another machine (not counted):")
    for line in summary([e for e in rest if e["proto"] != "packet" and kind_of(e["to"], own, local) == "remote"])[:40]:
        say("  other  " + line)

    capture = sudo("tcpdump", "-nn", "-tt", "-r", PCAP, timeout=300)
    save_gz("packets.txt.gz", capture.stdout)
    arps, names, out = [], set(), {}
    for line in capture.stdout.splitlines():
        m = re.match(r"^(\d+\.\d+)\s+(\S+)\s+(In|Out|B|M|P)\s+(.*)$", line)
        if not m:
            continue
        at, interface, direction, text = float(m[1]) - t0_wall, m[2], m[3], m[4]
        if not -0.5 <= at <= captured_for:
            continue
        query = re.search(r"> \S+\.53: .*? (?:A|AAAA|SRV|TXT)\? (\S+)", text)
        if query:
            names.add(query[1])
        if interface != device or direction == "In":
            continue
        arp = re.match(r"ARP, Request who-has (\S+?)(?: \([^)]*\))? tell ", text)
        if arp and arp[1] not in own and arp[1] != router:
            arps.append(line)
        ipline = re.match(r"IP6? \S+ > (\S+?): ", text)
        if ipline:
            out[ipline[1]] = out.get(ipline[1], 0) + 1
    say(f"capture: DNS names asked in the window (any process): {sorted(names)}")
    say(f"capture: ARP requests out of {device} for other than own and router: {len(arps)}")
    for line in arps[:10]:
        say("  " + line)
    say(f"capture: destinations of packets out of {device} in the window (all processes): "
        f"{sorted(out.items(), key=lambda kv: -kv[1])[:30]}")
    pulls = run(["docker", "events", "--since", f"{t0_wall:.3f}", "--until", f"{time.time():.3f}",
                 "--filter", "type=image", "--format", "{{.TimeNano}} {{.Action}} {{.Actor.ID}}"], timeout=60).stdout
    say("Docker image events after T0: " + ", ".join(
        f"{a} {i} at {int(t) / 1e9 - t0_wall:.2f} s" for t, a, i in
        (l.split(" ", 2) for l in pulls.splitlines() if l.count(" ") >= 2)))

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
              and machine.get("address") == f"{ip}:7400" and machine.get("id") == machine_id)
    fields = f"state {machine.get('state')!r}, last_seen {machine.get('last_seen')}, address {machine.get('address')}, " \
             f"role {machine.get('role')}, raft_role {machine.get('raft_role')}, ingress {machine.get('ingress')}"
    observe("S4", "the machine's record is active and reachable (state active, last_seen set)", record, fields)
    observe("S8", "`nca machine get` showed it within 30 s", record and machine_at <= 30, f"at {machine_at:.2f} s")
    observe("S9", "Cluster(url, api_key=key).status() from the client container, over TLS, within 30 s",
            answer.returncode == 0 and sdk.get("name") == "prod" and sdk.get("id") == cluster_id and sdk_at <= 30,
            f"{sdk} at {sdk_at:.2f} s")
    if alive:
        observe("S13", "setup contacted no other machine (nca processes, the Docker engine, ARP)",
                setup.returncode == 0 and not counted_nca and not counted_engine and not arps,
                f"to another machine: nca {len(counted_nca)} {sorted({e['to'] for e in counted_nca})}, engine "
                f"{len(counted_engine)} {sorted({e['to'] for e in counted_engine})[:8]}, ARP {len(arps)}; window "
                f"{captured_for:.1f} s")
        observe("S13n", "nca's own processes contacted no other machine (beside the record)",
                bool(fam) and not counted_nca, f"{len(fam)} events of nca processes, {len(counted_nca)} counted")
        pulled = sorted({l.split(" ", 2)[2] for l in pulls.splitlines() if l.count(" ") >= 2
                         and l.split(" ", 2)[1] == "pull" and l.split(" ", 2)[2] != CLIENT_IMAGE})
        ingress = {"caddy:2.11.3", "coredns/coredns:1.13.1"}
        other = [e for e in counted_engine if not (e["proto"] == "tcp" and e["port"] == 443)]
        first = min(((e["ns"] - begin) / 1e9 for e in counted_engine), default=None)
        observe("S13r", "setup contacted no other machine of a cluster; Docker fetching the two ingress images is not "
                "counted (READINGS.md)",
                setup.returncode == 0 and bool(fam) and not counted_nca and not arps and not other
                and set(pulled) <= ingress and (not counted_engine or bool(pulled)),
                f"nca {len(counted_nca)}, ARP {len(arps)}, engine {len(counted_engine)} of which not TCP 443: "
                f"{len(other)}; images pulled after the marker {pulled}; first engine connect "
                f"{'none' if first is None else f'{first:.2f} s'} after the marker before setup, setup returned at "
                f"{(markers.get(10, begin) - begin) / 1e9:.2f} s")
    else:
        say("NOT OBSERVED S13: the tracer's self-test or markers are missing, or events were lost")
    observe("S14", "setup succeeded with no other container running but the tracer",
            setup.returncode == 0 and others == [TRACER], f"running: {others}")

    # S3, S5: CA, keys, the admin key
    db = ("import sqlite3; c = sqlite3.connect('file:/var/lib/nca/local.db?mode=ro', uri=True); ")
    names_db = sudo("python3", "-I", "-c",
                    db + "print(*[r[0] for r in c.execute('SELECT key FROM identity ORDER BY key')])").stdout.split()
    say(f"names in the identity table of local.db (values not read): {names_db}")
    disk_ca = sudo("python3", "-I", "-c",
                   db + "print(c.execute(\"SELECT CAST(value AS TEXT) FROM identity WHERE key = 'ca.pem'\")"
                        ".fetchone()[0])").stdout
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
            wanted <= set(names_db) and printed != "" and printed == disk_print == key_print,
            f"missing names {sorted(wanted - set(names_db))}; fingerprints equal {printed == disk_print == key_print}")
    tokens_done, tokens = nca_json("token", "list")
    say(f"token list --json: {tokens_done.stdout.strip()}")
    items = (tokens or {}).get("items", []) if isinstance(tokens, dict) else (tokens or [])
    sys.path.insert(0, SHARED)
    info = {}
    try:
        from clients import Direct
        info = Direct(KEY_FILE, [ip]).json("GET", "/v3/info")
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
    say("images before the deploy: " + docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}").stdout.replace("\n", " "))
    present = run(["docker", "image", "inspect", IMAGE]).returncode == 0
    say(f"{IMAGE} on the machine before the deploy: {present}")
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
            ready_at = time.time()
            break
        time.sleep(0.5)
    s = c.status()
print(json.dumps({"ready_at": ready_at if ready else None, "apps_has_deploy": literal, "deployment": d.id, "revision": d.revision, "action": d.action,
                  "answered": round(answered, 2), "ready_after": None if ready is None else round(ready, 2),
                  "pods": [{"id": p.id, "machine": p.machine_id, "state": p.state, "ready": p.ready,
                            "addresses": p.addresses} for p in pods],
                  "app_count": s.app_count, "pod_count": s.pod_count}))
""", f"https://{ip}:7400")
    dep = as_json(answer)
    say(f"deploy: exit {answer.returncode}; {answer.stdout.strip()} {answer.stderr.strip()[-600:]}")
    containers = docker("ps", "--format", "{{.Names}} {{.Image}} {{.Status}}").stdout.strip()
    say(f"docker ps on the runner:\n{containers}")
    get_at = time.time()
    route = run(["docker", "exec", CLIENT, "python3", "-c",
                 "import urllib.request as u; r=u.urlopen(u.Request('http://%s/', headers={'Host': 'web.test'}), "
                 "timeout=10); print(r.status, r.read().decode().strip())" % ip], timeout=30)
    say(f"GET http://{ip}/ with Host web.test from the client: {route.stdout.strip()} {route.stderr.strip()[-200:]}")
    if dep.get("ready_at"):
        say(f"that GET: `docker exec` started {get_at - dep['ready_at']:.2f} s after the client saw the pod ready, "
            f"answered {time.time() - dep['ready_at']:.2f} s after")
    pods = dep.get("pods") or []
    # `docker ps` names an image that was pulled by digest by its ID, so the image is asked of the engine.
    pod_container = []
    for line in containers.splitlines():
        if not line.startswith("nca-web-"):
            continue
        image_id = docker("inspect", line.split()[0], "--format", "{{.Image}}").stdout.strip()
        refs = docker("image", "inspect", image_id, "--format",
                      "{{join .RepoTags \" \"}} {{join .RepoDigests \" \"}}").stdout.split()
        say(f"  {line.split()[0]}: image {image_id[:19]} is {refs}")
        if any("busybox" in ref for ref in refs):
            pod_container.append(line)
    observe("S10", "deploying a one-pod app returns a deployment with a revision",
            bool(dep.get("deployment")) and isinstance(dep.get("revision"), int) and dep["revision"] >= 1,
            f"id {dep.get('deployment')}, revision {dep.get('revision')}, action {dep.get('action')}, answered after "
            f"{dep.get('answered')} s")
    observe("S11", "its one pod is ready on this machine within 60 s",
            len(pods) == 1 and pods[0]["ready"] and pods[0]["state"] == "ready" and pods[0]["machine"] == machine_id
            and dep.get("ready_after") is not None and dep["ready_after"] <= 60 and len(pod_container) == 1,
            f"ready after {dep.get('ready_after')} s (image on the machine before: {present}), pods "
            f"{[(p['id'], p['machine'], p['state']) for p in pods]}, its containers in docker ps: {pod_container}")
    observe("S12", "`cluster.apps.deploy` exists as the specification writes it", dep.get("apps_has_deploy") is True,
            f"hasattr(cluster.apps, 'deploy') = {dep.get('apps_has_deploy')}; deployed with "
            f"{'cluster.apps.deploy' if dep.get('apps_has_deploy') else 'cluster.deploy'}(app)")

    # S6: printed once
    say("== the key afterwards")
    shown = []
    for words in (["status"], ["status", "--json"], ["cluster", "status"], ["cluster", "status", "--json"],
                  ["machines"], ["machines", "--json"], ["machine", "get", machine_id or "-"], ["context", "list"],
                  ["context", "list", "--json"], ["token", "list"], ["apps"], ["setup"], ["setup", "--json"]):
        done = sudo("nca", *words)
        hit = bool(KEY) and (KEY in done.stdout or KEY in done.stderr or KEY.split(".")[2] in done.stdout + done.stderr)
        say(f"nca {' '.join(words)}: exit {done.returncode}, {len(done.stdout)} bytes of stdout, shows the key: {hit}")
        if words[0] == "setup":
            say(f"  {done.stdout.strip()[:300]} {done.stderr.strip()[:200]}")
        if hit:
            shown.append(" ".join(words))

    def files_with_key(*paths):
        done = sudo("grep", "-rlaF", "-D", "skip", "--exclude-dir=target", "--exclude-dir=.cargo",
                    "--exclude-dir=.rustup", "-f", "-", *paths, stdin=KEY + "\n", timeout=600)
        return done.stdout.split()

    in_data = files_with_key("/etc/nca", "/var/lib/nca", "/run/nca") if KEY else ["no key"]
    journal = sudo("journalctl", "--no-pager", "-o", "cat", timeout=300).stdout
    elsewhere = files_with_key("/root", "/etc", "/var/log", "/var/tmp", "/tmp", "/home") if KEY else []
    modes = sh("stat -c '%a %U %n' /root/.config/nca/* /home/*/.config/nca/* 2>/dev/null").stdout.strip()
    say(f"files under /etc/nca, /var/lib/nca, /run/nca with the key: {in_data}; journal {len(journal)} bytes, holds the "
        f"key: {bool(KEY) and KEY in journal}; files of /root /etc /var/log /var/tmp /tmp /home with the key: {elsewhere}; {modes}")
    observe("S6", "the key was printed once",
            in_stdout == 1 and in_stderr == 0 and not shown and not in_data and KEY not in journal and len(journal) > 0,
            f"setup stdout {in_stdout}, stderr {in_stderr}; later commands showing it {shown}; data files {in_data}; "
            f"journal {KEY in journal}; other files {elsewhere}")

    listing = sh("systemctl is-active nca; systemctl is-enabled nca; systemctl list-unit-files 'nca*' --no-legend").stdout
    say("units afterwards: " + listing.strip().replace("\n", " | "))
    say("daemon journal, warnings and errors:")
    for line in sh("journalctl -u nca --no-pager -o cat | grep -E 'WARN|ERROR' | head -30").stdout.splitlines():
        say("  " + line[:300])
    save_gz("journal-nca.txt.gz", sudo("journalctl", "-u", "nca", "--no-pager", timeout=300).stdout)
    say(f"uptime at the end: {uptime()}")
    save("result.json", json.dumps(RESULTS, indent=1))
    say("observed false: " + str([r["id"] for r in RESULTS if not r["observed"]]))


if __name__ == "__main__":
    try:
        main()
    finally:
        if os.path.exists(KEY_FILE):
            os.remove(KEY_FILE)
