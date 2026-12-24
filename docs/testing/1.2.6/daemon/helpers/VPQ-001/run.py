#!/usr/bin/env python3
"""VPQ-001 on one test machine. EXPECTED.md says what counts; this observes it and judges.

  run.py control OLD OUT [--upd DIR]     a cluster of the release before, never updated: (1) and (4) must
                                         fail there, and connections between pods live through 10 quiet minutes
  run.py product OLD NEW OUT --upd DIR   a cluster of OLD that updates itself to NEW, then a fourth machine
                                         joins and leaves: sentences (1) to (7)
  run.py smoke OLD NEW OUT --upd DIR     not the check: the same parts once, to see that each observation
                                         finds what it reads. Judges nothing

DIR holds A, release-A (OLD) and, for `product`, B, release-B (NEW), signed with a test key (aws.sh).
Machines are the containers of the 1.2.4 update fixture. No key is printed or written to OUT.
"""
import argparse
import base64
import itertools
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[5]
FIX = ROOT / "docs/testing/1.2.4/daemon/helpers/shared/final"
sys.path.insert(0, str(HERE))
import tlsread  # noqa: E402

PY_POD = "python:3.12-alpine"
MACHINE_IMAGE = "nca-live-machine:1"
CHROMIUM_IMAGE = "nca-vpq-chromium:1"
MLKEM = "X25519MLKEM768"
DOMAIN = "q.test"
QUIET_SECONDS = int(os.environ.get("VPQ_QUIET", "600"))

parser = argparse.ArgumentParser()
parser.add_argument("mode", choices=["control", "product", "smoke"])
parser.add_argument("binaries", nargs="+")
parser.add_argument("--upd", required=True)
args = parser.parse_args()
SMOKE = args.mode == "smoke"
PARTS = SMOKE and os.environ.get("VPQ_SMOKE") == "67"  # the smoke run of the parts of (6) and (7)
PRODUCT = args.mode != "control"
if PRODUCT:
    OLD, NEW, out = args.binaries
else:
    OLD, out = args.binaries
    NEW = OLD
OUT = pathlib.Path(out).resolve()
OUT.mkdir(parents=True, exist_ok=True)
UPD = pathlib.Path(args.upd).resolve()
PREFIX = "nca-vpqp" if PRODUCT else "nca-vpqc"
SUBNET = "172.31.212" if PRODUCT else "172.31.211"
WORK = pathlib.Path.home() / "nca127" / f"live-{PREFIX}"
PRIV = WORK / "private"
CORPUS = PRIV / "corpus"  # searched for the secrets, never copied out
ENV = dict(os.environ, FIX_PREFIX=PREFIX, FIX_SUBNET=SUBNET, FIX_WORK=str(WORK), FIX_UPD=str(UPD))
NET = f"{PREFIX}-net"


def ip(n):
    return f"{SUBNET}.{10 + int(n[1:])}"


CLI_IP, PROBER_IP, BROWSER_IP, SDK_IP = (f"{SUBNET}.{n}" for n in (31, 32, 33, 30))
LOG = open(OUT / f"log-{args.mode}.txt", "w", buffering=1)


def say(text):
    line = f"[{time.strftime('%H:%M:%S', time.gmtime())} {args.mode}] {text}"
    print(line, flush=True)
    LOG.write(line + "\n")


RESULTS = {}


def result(sentence, verdict, detail):
    """verdict: True, False or None (not observed). A False is never turned back."""
    old = RESULTS.get(sentence)
    if old and old[0] is False:
        verdict = False
    RESULTS[sentence] = (verdict, detail)
    if SMOKE:
        say(f"seen ({sentence}), not judged: {detail}")
    else:
        say(f"{'PASS' if verdict else 'FAIL' if verdict is False else 'NOT OBSERVED'} ({sentence}) {detail}")


FIELDS = {}  # what the smoke run is for: did each observation find what it reads


def field(name, found, what=""):
    FIELDS[name] = bool(found)
    if SMOKE:
        say(f"SMOKE {name}: {'found' if found else 'MISSING'} {what}")


def sh(*command, input=None, timeout=300, check=True, env=None):
    done = subprocess.run([str(c) for c in command], input=input, capture_output=True, timeout=timeout, env=env)
    out, err = done.stdout.decode(errors="replace"), done.stderr.decode(errors="replace")
    if check and done.returncode:
        raise RuntimeError(f"{' '.join(map(str, command[:6]))}: exit {done.returncode}: {(err or out).strip()[-600:]}")
    return done.returncode, out, err


def on(m, *command, input=None, timeout=300, check=True):
    """A command in a machine or in one of the check's containers; its output."""
    flags = ["-i"] if input is not None else []
    return sh("docker", "exec", *flags, f"{PREFIX}-{m}", *command,
              input=input.encode() if isinstance(input, str) else input, timeout=timeout, check=check)[1]


def nca(m, *command, input=None, timeout=300):
    return json.loads(on(m, "nca", "--json", *command, input=input, timeout=timeout))


def fix(script, *command, timeout=900):
    code, out, err = sh("bash", FIX / script, *command, env=ENV, timeout=timeout, check=False)
    with open(OUT / f"fixture-{args.mode}.log", "a") as log:
        log.write(f"$ {script} {' '.join(map(str, command))} -> {code}\n{redact(out)}{redact(err)}")
    if code:
        raise RuntimeError(f"{script} {command[0]}: exit {code}: {redact(err or out)[-800:]}")
    return out


def redact(text):
    return re.sub(r"nca(_v1|j_|l_)[A-Za-z0-9_.=-]+", "<token>", text)


def until(seconds, what, test, step=2):
    """test() until it is truthy; its value, or None after `seconds`. Errors count as not yet."""
    end, last = time.monotonic() + seconds, None
    while True:
        try:
            value = test()
            if value:
                return value
        except Exception as e:  # a daemon that restarts answers nothing for a moment
            last = e
        if time.monotonic() > end:
            say(f"waited {seconds} s in vain: {what}" + (f" ({redact(str(last))[:300]})" if last else ""))
            return None
        time.sleep(step)


MACHINES = ["m1", "m2", "m3"]
STAMPS = {}


def stamp(name):
    STAMPS[name] = time.time()
    return STAMPS[name]


# ── capture ──────────────────────────────────────────────────────────────────────────────────────


class Capture:
    def __init__(self):
        sh("docker", "network", "create", "--subnet", f"{SUBNET}.0/24", "--gateway", f"{SUBNET}.1", NET)
        self.bridge = "br-" + sh("docker", "network", "inspect", "-f", "{{.Id}}", NET)[1][:12]
        self.pcap, self.err = PRIV / "capture.pcap", PRIV / "tcpdump.err"
        # Through pipes: tcpdump's AppArmor profile limits the files it may write itself.
        self.process = subprocess.Popen(
            ["sudo", "tcpdump", "-i", self.bridge, "-n", "-s", "0", "-B", "131072", "-U", "-w", "-", "tcp"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.copies = [threading.Thread(target=self.copy, args=a, daemon=True)
                       for a in ((self.process.stdout, self.pcap), (self.process.stderr, self.err))]
        for thread in self.copies:
            thread.start()
        if not until(30, "tcpdump listening", lambda: "listening on" in self.err.read_text()):
            raise RuntimeError("tcpdump did not start: " + self.err.read_text()[-300:])

    @staticmethod
    def copy(source, path):
        with open(path, "wb", buffering=0) as out:
            while block := source.read1(1 << 16):
                out.write(block)

    def stop(self):
        time.sleep(3)  # tcpdump is handed packets in blocks: the last ones are still on their way
        sh("sudo", "pkill", "-INT", "-f", f"tcpdump -i {self.bridge} ", check=False)
        self.process.wait(60)
        for thread in self.copies:
            thread.join(60)
        text = self.err.read_text()
        dropped = re.search(r"(\d+) packets dropped by kernel", text)
        return int(dropped.group(1)) if dropped else None


# ── the cluster ──────────────────────────────────────────────────────────────────────────────────


def outsiders():
    """Containers on the cluster's network that are no machines: the CLI, a prober with OpenSSL, a browser."""
    for name, address, image in (("cli", CLI_IP, MACHINE_IMAGE), ("prober", PROBER_IP, MACHINE_IMAGE),
                                 ("browser", BROWSER_IP, CHROMIUM_IMAGE)):
        sh("docker", "run", "-d", "--name", f"{PREFIX}-{name}", "--network", NET, "--ip", address,
           "--entrypoint", "sleep", image, "infinity")
    sh("docker", "cp", NEW_BUILD, f"{PREFIX}-cli:/usr/local/bin/nca")


def calibrate():
    """The reader has to see both groups and a retry on handshakes whose outcome is known."""
    on("cli", "sh", "-c", "cd /root && openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes "
       "-days 1 -subj /CN=cal -keyout cal.key -out cal.crt 2>/dev/null")
    for port, groups in ((4431, "X25519MLKEM768:X25519"), (4432, "X25519MLKEM768")):
        sh("docker", "exec", "-d", f"{PREFIX}-cli", "openssl", "s_server", "-accept", str(port), "-groups", groups,
           "-cert", "/root/cal.crt", "-key", "/root/cal.key", "-www")
    time.sleep(2)
    for port, groups in ((4431, "X25519"), (4431, "X25519MLKEM768"), (4432, "X25519:X25519MLKEM768")):
        on("prober", "sh", "-c", f"echo | timeout 10 openssl s_client -connect {CLI_IP}:{port} -groups {groups} "
           ">/dev/null 2>&1", check=False)


def form():
    say(f"cluster of {OLD} (3 controllers, ingress as setup leaves it)")
    fix("cluster.sh", "up", "--binary", UPD / "A", "--serve", UPD / "release-A", "--controllers", "3",
        "--workers", "0", "--ingress", "none", "--manual")
    stamp("formed")
    for line in fix("cluster.sh", "endpoints").splitlines():
        say("machine " + line)
        fields = line.split("\t")
        if len(fields) >= 2:
            FACTS.setdefault("ids", {})[fields[0]] = fields[1]
        if len(fields) >= 5 and fields[4] == "ingress":
            FACTS.setdefault("ingress", []).append(fields[0])
    FACTS["leader"] = fix("cluster.sh", "leader").split("\t")[0]


FACTS = {}
PODS = {}  # machine -> (container, address)


def deploy():
    push = (WORK / "registry-push-ref").read_text().strip().rsplit("/live/", 1)[0]
    sh("docker", "tag", PY_POD, f"{push}/live/python:alpine")
    sh("docker", "push", f"{push}/live/python:alpine")
    sys.path.insert(0, str(ROOT / "sdk/python/src"))
    from nabedra_container_apps import App, Route

    probe = App("probe", image=f"{SUBNET}.29:5000/live/python:alpine", port=8080, scale=3,
                command=["python", "-u", "-c", (HERE / "pod.py").read_text(), "serve"],
                reserved_cpu=0.05, max_cpu=1, reserved_memory="48Mi", max_memory="192Mi", stop_timeout="1s")
    web = App("web", image=f"{SUBNET}.29:5000/live/busybox:stable", port=8080, scale=1,
              command=["sh", "-c", "echo vpq-ok > /tmp/index.html; exec httpd -f -p 8080 -h /tmp"],
              routes=[Route(DOMAIN, https="internal")], reserved_cpu=0.05, max_cpu=1,
              reserved_memory="32Mi", max_memory="64Mi", stop_timeout="1s")
    body = json.dumps({"resources": [{"kind": "app", "spec": a.to_dict()} for a in (probe, web)]})
    on("m1", "sh", "-c", "cat >/root/apps.json", input=body)
    nca("m1", "deploy", "-f", "/root/apps.json")
    if not until(300, "three ready pods of probe and one of web",
                 lambda: sum(p["ready"] for p in nca("m1", "app", "pods", "probe")["items"]) == 3
                 and sum(p["ready"] for p in nca("m1", "app", "pods", "web")["items"]) == 1):
        raise RuntimeError("apps not ready")
    for m in MACHINES:
        found = [line.split()[0] for line in
                 on(m, "docker", "ps", "--filter", "label=nca.alloc", "--format",
                    '{{.ID}} {{.Label "nca.alloc"}}').splitlines() if line.split()[1].startswith("probe/")]
        if len(found) != 1:
            raise RuntimeError(f"probe has {len(found)} pods on {m}, not one on each machine")
        address = on(m, "docker", "inspect", "-f", '{{index .Config.Labels "nca.ip"}}', found[0]).strip()
        if not address or address == "<no value>":
            address = on(m, "docker", "inspect", "-f",
                         "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", found[0]).split()[0]
        PODS[m] = (found[0], address)
        say(f"probe pod on {m}: container {found[0]} address {address}")


def pod(m, *command, input=None, check=True, detach=False):
    flags = ["-d"] if detach else ["-i"] if input is not None else []
    return on(m, "docker", "exec", *flags, PODS[m][0], *command, input=input, check=check)


LINKS = [("m1", "m2"), ("m2", "m3"), ("m3", "m1")]  # one connection over every pair of machines


def connect():
    for a, b in LINKS:
        pod(a, "sh", "-c", "cat >/tmp/pod.py", input=(HERE / "pod.py").read_text())
        pod(a, "python", "-u", "/tmp/pod.py", "send", PODS[b][1], "/tmp/conn.log", detach=True)
    stamp("connected")
    ok = until(60, "all connections carry messages", lambda: all(echoed(a) > 20 for a, _ in LINKS))
    say(f"connections {LINKS} open and carrying messages: {bool(ok)}")


def echoed(a):
    return int(pod(a, "sh", "-c", "grep -c '^r ' /tmp/conn.log || true").strip() or 0)


def disconnect():
    """Stop the senders and judge what each connection did."""
    for a, _ in LINKS:
        pod(a, "touch", "/tmp/stop", check=False)
    out = {}
    for a, b in LINKS:
        until(60, f"sender on {a} to finish", lambda: "\nend " in pod(a, "cat", "/tmp/conn.log"))
        text = pod(a, "cat", "/tmp/conn.log", check=False)
        (OUT / f"conn-{args.mode}-{a}-{b}.log").write_text(text)
        sent, back, broke, end = {}, [], [], None
        for line in text.splitlines():
            f = line.split()
            if f[0] == "s":
                sent[int(f[1])] = float(f[2])
            elif f[0] == "r":
                back.append((int(f[1]), float(f[2])))
            elif f[0] == "x":
                broke.append(line)
            elif f[0] == "end":
                end = f
        times = [t for _, t in back]
        seconds = (max(sent.values()) - min(sent.values())) if sent else 0.0
        info = {
            "sent": len(sent), "back": len(back), "seconds": round(seconds, 1), "broke": broke,
            "in_order_and_complete": [n for n, _ in back] == list(range(1, len(sent) + 1)),
            "open_at_end": bool(end) and end[3] == "open",
            "longest_gap_between_echoes_s": round(max((y - x for x, y in zip(times, times[1:])), default=999.0), 3),
            "longest_round_trip_s": round(max((t - sent[n] for n, t in back if n in sent), default=999.0), 3),
            "rate_per_s": round(len(sent) / seconds, 2) if seconds else 0,
        }
        info["held"] = (info["open_at_end"] and not broke and info["in_order_and_complete"] and info["rate_per_s"] >= 9)
        say(f"connection {a}->{b}: {json.dumps(info)}")
        out[f"{a}->{b}"] = info
    return out


# ── WireGuard ────────────────────────────────────────────────────────────────────────────────────


KEYS = {}  # preshared key (base64) -> the pair of machines that hold it; values are never printed


WG_SEEN = {}  # (machine, peer) -> what the last look saw
DERIVED = {}  # the keys this check derived itself (base64) -> the pair
SECRET = []  # the cluster's secret, once opened


def derive(secret, secret_id, a, b):
    """The key of two machines, by the product's published derivation (state the inputs, not ask the product)."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    low, high = sorted((int(FACTS["ids"][a], 16), int(FACTS["ids"][b], 16)))
    info = b"nca wireguard pair 1" + secret_id.encode() + low.to_bytes(8, "big") + high.to_bytes(8, "big")
    return base64.b64encode(HKDF(hashes.SHA256(), 32, b"", info).derive(secret)).decode()


def compare_derived(machines):
    """(pairs on which both ends hold the derived key, pairs); the derived keys go into DERIVED."""
    opened = cluster_secret()
    pairs = list(itertools.combinations(machines, 2))
    if not opened:
        return 0, len(pairs)
    secret, secret_id = opened
    SECRET[:] = [secret]
    equal = 0
    for a, b in pairs:
        key = derive(secret, secret_id, a, b)
        DERIVED[key] = frozenset((a, b))
        equal += WG_SEEN.get((a, b)) == key and WG_SEEN.get((b, a)) == key
    return equal, len(pairs)


REQUIRED_LINE = "connections between machines require the key exchange against quantum computers"
LEADER_LINE = "the keys between them get a protection against quantum computers"


def journal_has(m, line, since=0):
    return line in on(m, "journalctl", "-u", "nca", "--no-pager", f"--since=@{int(since)}", "-o", "cat", check=False)


def wg(m, what):
    return dict(line.split("\t", 1) for line in on(m, "wg", "show", "nca-wg", what).splitlines() if "\t" in line)


def preshared(machines):
    """What `wg show nca-wg preshared-keys` says on every machine: (ok, facts), and the keys into KEYS."""
    public = {m: on(m, "wg", "show", "nca-wg", "public-key").strip() for m in machines}
    owner = {v: k for k, v in public.items()}
    seen, facts = {}, []
    for m in machines:
        peers = wg(m, "preshared-keys")
        others = {owner.get(p) for p in peers}
        if others != set(machines) - {m}:
            facts.append(f"{m} has peers {sorted(map(str, others))}")
        for peer, key in peers.items():
            if key != "(none)" and owner.get(peer):
                seen[(m, owner[peer])] = key
    WG_SEEN.clear()
    WG_SEEN.update(seen)
    want = len(machines) * (len(machines) - 1)
    pairs = {frozenset(k) for k in seen}
    both = [p for p in pairs if len({seen.get((a, b)) for a in p for b in p if a != b}) == 1
            and all((a, b) in seen for a in p for b in p if a != b)]
    distinct = len({seen[tuple(sorted(p))] for p in both})
    for p in both:
        KEYS[seen[tuple(sorted(p))]] = p
    n = len(machines) * (len(machines) - 1) // 2
    facts.append(f"{len(seen)} of {want} (machine, peer) have a key; {len(both)} of {n} pairs the same on both ends; "
                 f"{distinct} different keys")
    ok = len(seen) == want and len(both) == n and distinct == n and len(facts) == 1
    return ok, "; ".join(facts)


def shaken_after(machines, when):
    return all(len(h) == len(machines) - 1 and all(int(t) > when for t in h.values())
               for h in (wg(m, "latest-handshakes") for m in machines))


def protection(machines, label, wait_keys):
    """Wait for the keys and for a handshake made with them, then judge (4)."""
    # The product tries a key 150 s after it was stored (210 s after a session made with it), one side
    # twice as long.
    got = until(wait_keys, f"a preshared key on every pair ({label})", lambda: preshared(machines)[0], step=3)
    keyed = stamp(f"keys-{label}")
    ok, facts = preshared(machines)
    if PRODUCT:
        try:
            equal, pairs = compare_derived(machines)
        except Exception as e:
            equal, pairs = 0, len(machines) * (len(machines) - 1) // 2
            say(f"the derived keys could not be made: {redact(str(e))[:300]}")
        facts += f"; {equal} of {pairs} pairs hold the key this check derived from the cluster's secret"
        lines = [m for m in machines if journal_has(m, REQUIRED_LINE)]
        leader_said = [m for m in MACHINES if journal_has(m, LEADER_LINE)]
        facts_journal = f"journal: the required-exchange line on {lines}, the leader's line on {leader_said}"
        say(f"{label}: {facts_journal}")
        field(f"preshared keys on every pair ({label})", got, facts)
        field(f"derived keys equal what wg shows ({label})", equal == pairs, f"{equal} of {pairs}")
        field(f"journal lines ({label})", lines and leader_said, facts_journal)
    say(f"preshared keys, {label}: {facts}")
    proven = False
    if got:
        # WireGuard uses a new key from its next handshake: at most 180 s after the start of the last one.
        proven = bool(until(400, f"a handshake of every pair after the keys ({label})",
                            lambda: shaken_after(machines, keyed), step=5))
        say(f"every pair made a new handshake after it had its key, {label}: {proven} "
            f"({time.time() - keyed:.0f} s after)")
    return ok, proven, facts


# ── the fourth machine ───────────────────────────────────────────────────────────────────────────


def fourth_machine():
    m = "m4"
    sh("docker", "run", "-d", "--name", f"{PREFIX}-{m}", "--hostname", m, "--privileged", "--cgroupns=private",
       "--cpus", "2", "--memory", "3g", "--network", NET, "--ip", ip(m), "--tmpfs", "/run", "--tmpfs", "/run/lock",
       "--tmpfs", "/tmp", "-v", f"{PREFIX}-{m}-docker:/var/lib/docker", "-v", "/lib/modules:/lib/modules:ro",
       MACHINE_IMAGE)
    until(60, "systemd on m4", lambda: on(m, "systemctl", "is-active", "multi-user.target").strip() == "active")
    config = json.loads(on(m, "cat", "/etc/docker/daemon.json"))
    config["insecure-registries"] = [f"{SUBNET}.29:5000"]
    on(m, "sh", "-c", "cat >/etc/docker/daemon.json", input=json.dumps(config))
    on(m, "sh", "-c", "mkdir -p /var/log/journal && journalctl --flush && systemctl restart docker")
    fix("source.sh", "trust", f"{PREFIX}-{m}")
    sh("docker", "cp", NEW_BUILD, f"{PREFIX}-{m}:/usr/local/bin/nca")
    token = nca("m1", "machine", "invite", "--role", "worker")["value"]
    stamp("join")
    on(m, "nca", "join", "--peer", f"{ip('m1')}:7400", "--token-stdin", "--advertise", f"{ip(m)}:7400",
       input=token + "\n", timeout=300)


def pod_on_fourth():
    """A machine has WireGuard peers only for the apps its pods reach: give the fourth one a pod that reaches
    `probe`, which has a pod on each of the other three."""
    from nabedra_container_apps import App

    if not until(180, "four active machines", lambda: active(4)):
        raise RuntimeError("the fourth machine did not become active")
    known = {v for k, v in FACTS["ids"].items() if k != "m4"}
    new = [i["id"] for i in nca("m1", "machines")["items"] if i["id"] not in known]
    if len(new) != 1:
        raise RuntimeError(f"{len(new)} new machines listed")
    FACTS["ids"]["m4"] = new[0]
    on("m1", "nca", "machine", "label", new[0], "vpq=four")
    extra = App("extra", image=f"{SUBNET}.29:5000/live/busybox:stable", scale=1, requires={"vpq": "four"},
                port=None, connects_to=["probe"],  # no port: no readiness check to pass
                command=["sh", "-c", "while true; do sleep 3600; done"], reserved_cpu=0.05, max_cpu=1,
                reserved_memory="32Mi", max_memory="64Mi", stop_timeout="1s")
    on("m1", "sh", "-c", "cat >/root/extra.json", input=json.dumps({"resources": [{"kind": "app",
                                                                                 "spec": extra.to_dict()}]}))
    nca("m1", "deploy", "-f", "/root/extra.json")
    if not until(300, "a ready pod on m4", lambda: sum(p["ready"] for p in nca("m1", "app", "pods", "extra")["items"]) == 1
                 and "extra/" in on("m4", "docker", "ps", "--format", '{{.Label "nca.alloc"}}')):
        for p in nca("m1", "app", "pods", "extra")["items"]:
            say(f"pod of extra: {redact(json.dumps(p))[:900]}")
        say(f"m4 as listed: {redact(json.dumps(nca('m1', 'machine', 'get', new[0])))[:900]}")
        for line in on("m4", "sh", "-c", "journalctl -u nca --no-pager -o cat | grep -E 'WARN|ERROR' | tail -8; "
                       "docker ps -a --format '{{.Image}} {{.Status}} {{.Label \"nca.alloc\"}}'; docker info 2>&1 | "
                       "grep -A4 -i 'insecure'; journalctl -u docker --no-pager -o cat | grep -i error | tail -5",
                       check=False).splitlines():
            say("m4: " + redact(line)[:400])
        raise RuntimeError("no pod on the fourth machine")
    return True


def remove_extra():
    on("m1", "nca", "app", "remove", "extra")
    until(120, "the pod of extra gone", lambda: "extra/" not in on("m4", "docker", "ps", "--format",
                                                                   '{{.Label "nca.alloc"}}'))


def active(count):
    items = nca("m1", "machines")["items"]
    return len(items) == count and all(i["state"] == "active" for i in items)


# ── the update ───────────────────────────────────────────────────────────────────────────────────


def update_status():
    for m in ("m2", "m3", "m1"):
        try:
            return nca(m, "update", "status", timeout=30)
        except Exception:
            continue
    raise RuntimeError("no machine answers `nca update status`")


def version_of(m):
    return on(m, "/usr/local/bin/nca", "--version").split()[-1]


def started_after(m, when):
    for line in on(m, "journalctl", "-u", "nca", "-o", "json", "--no-pager").splitlines():
        entry = json.loads(line)
        t = int(entry["__REALTIME_TIMESTAMP"]) / 1e6
        if t > when and "daemon started" in str(entry.get("MESSAGE")):
            return t
    return None


def reach_each_other():
    """Sentence (7), with one machine still on the release before."""
    versions = {m: version_of(m) for m in MACHINES}
    old = [m for m, v in versions.items() if v == OLD_VERSION]
    say(f"mixed cluster: versions {versions}")
    if len(old) != 1:
        result(7, None, f"not one machine on {OLD_VERSION}: {versions}")
        return
    problems, checked = [], 0
    for m in MACHINES:
        try:
            listed = nca(m, "machines", timeout=60)["items"]
            if sum(i["state"] == "active" for i in listed) != 3:
                problems.append(f"`nca machines` on {m}: {[i['state'] for i in listed]}")
            nca(m, "secret", "set", f"vpq-{m}", "--value-stdin", input="v", timeout=60)
            checked += 2
        except Exception as e:
            problems.append(f"{m}: {redact(str(e))[:200]}")
    for m in MACHINES:
        try:
            names = json.dumps(nca(m, "secret", "list", timeout=60))
            missing = [o for o in MACHINES if f"vpq-{o}" not in names]
            checked += 1
            if missing:
                problems.append(f"{m} does not list the secrets written on {missing}")
        except Exception as e:
            problems.append(f"{m}: {redact(str(e))[:200]}")
        for o in MACHINES:
            if o == m:
                continue
            # TCP only: a TLS client of this check would look like a daemon in the capture.
            code = sh("docker", "exec", f"{PREFIX}-{m}", "timeout", "10", "bash", "-c",
                      f"exec 3<>/dev/tcp/{ip(o)}/7400", check=False)[0]
            checked += 1
            if code:
                problems.append(f"{m} cannot connect to port 7400 of {o}")
            answer = pod(m, "python", "-c", "import socket,sys; s=socket.create_connection((sys.argv[1],8080),5); "
                         "s.sendall(b'x\\n'); print(s.recv(9))", PODS[o][1], check=False)
            checked += 1
            if "b'x" not in answer:
                problems.append(f"the pod on {m} does not reach the pod on {o}")
    before = {a: echoed(a) for a, _ in LINKS}
    time.sleep(3)
    after = {a: echoed(a) for a, _ in LINKS}
    checked += len(LINKS)
    problems += [f"the open connection from {a} stood still" for a in before if after[a] <= before[a]]
    still = [m for m in MACHINES if version_of(m) == OLD_VERSION]
    if still != old:
        problems.append(f"the machine on {OLD_VERSION} moved during the looks")
    result(7, not problems, f"{old[0]} still on {OLD_VERSION}, the others on {NEW_VERSION}; {checked} looks, "
           f"problems: {problems or 'none'}")


def update():
    fix("source.sh", "publish", UPD / "release-B")
    leader = fix("cluster.sh", "leader").split("\t")[0]
    stamp("update")
    nca("m1", "update")
    if not SMOKE or PARTS:
        # The leader moves last and downloads for itself then: without the source it stays on the old version.
        on(leader, "nft", "-f", "-", input=f"""table inet vpq_block {{
    chain out {{
        type filter hook output priority -10
        ip daddr {SUBNET}.40 meta l4proto tcp reject with tcp reset
    }}
}}
""")
        say(f"update started; the source is closed for {leader}, the leader now")
        stopped = until(600, "the update to stop at the leader's download",
                        lambda: update_status()["state"] == "stopped" and update_status(), step=3)
        if stopped:
            say(f"update stopped: {stopped.get('reason')}")
            time.sleep(20)
            try:
                reach_each_other()
            except Exception as e:
                result(7, None, f"the looks failed: {redact(str(e))[:400]}")
        else:
            result(7, None, "the update never stood with one machine on the old version")
        on(leader, "nft", "delete", "table", "inet", "vpq_block")
        nca("m1" if leader != "m1" else "m2", "update")
    done = until(900, "every machine on the new version", lambda: (
        (s := update_status())["state"] == "idle" and s["target"] is None
        and all(x["version"] == NEW_VERSION and x["state"] == "updated" for x in s["machines"])), step=3)
    stamp("updated")
    for m in MACHINES:
        FACTS.setdefault("new_since", {})[m] = started_after(m, STAMPS["update"])
    say(f"update finished: {bool(done)}; daemons of {NEW_VERSION} since "
        f"{ {m: round(t - STAMPS['update'], 1) if t else None for m, t in FACTS['new_since'].items()} } s after it began")
    return bool(done)


# ── clients and probes ───────────────────────────────────────────────────────────────────────────


def api_key():
    return (WORK / "api_key").read_text().strip()


def cli_calls():
    """`nca` from a host that is no machine, to every controller."""
    ran, failed = 0, []
    stamp("cli")
    for m in MACHINES:
        on("cli", "nca", "context", "add", m, "--endpoint", f"https://{ip(m)}:7400", "--api-key-stdin",
           input=api_key() + "\n")
        for command in (["machines"], ["events"], ["apps"], ["cluster", "status"], ["secret", "list"],
                        ["update", "status"]):
            code, out, err = sh("docker", "exec", f"{PREFIX}-cli", "nca", "--context", m, "--json", *command,
                                check=False, timeout=60)
            (CORPUS / f"cli-{m}-{'-'.join(command)}.txt").write_text(out + err)
            ran += 1
            if code:
                failed.append(f"{m} {' '.join(command)}: {redact(err)[:150]}")
    say(f"nca from another host: {ran} commands, failed: {failed or 'none'}")
    return not failed


def ingress_moved():
    """1.2.6 moves a machine from Caddy to its own ingress by itself, after the update; (2) is about that one."""
    def look():
        place = json.loads(on("m1", "cat", "/var/lib/nca/ingress.json"))
        FACTS["place"] = {k: place.get(k) for k in ("phase", "caddy", "note")}
        return place.get("phase") == "ours"

    ours = bool(until(600, "the ingress of m1 to be ours", look, step=5))
    units = on("m1", "sh", "-c", "systemctl list-units --no-legend --plain 'nca-ingress*' | awk '{print $1\"=\"$3}'",
               check=False).split()
    say(f"ingress of m1: {FACTS.get('place')}; units {units}")
    field("phase of the ingress", "place" in FACTS, f"{FACTS.get('place')}; units {units}")
    FACTS["ours"] = ours


def ingress_clients():
    """Sentence (2). Judged from the capture; what the clients got back is recorded here."""
    ingress = (FACTS.get("ingress") or ["m1"])[0]
    address = ip(ingress)
    FACTS["ingress_ip"] = address
    version = on("prober", "openssl", "version").strip()
    request = f"printf 'GET / HTTP/1.1\\r\\nHost: {DOMAIN}\\r\\nConnection: close\\r\\n\\r\\n'"
    base = f"openssl s_client -connect {address}:443 -servername {DOMAIN} -quiet -ign_eof"

    def fetch(extra):
        return on("prober", "sh", "-c", f"{request} | timeout 15 {base} {extra} 2>/dev/null", check=False)

    until(120, "HTTPS answers on the ingress", lambda: "vpq-ok" in fetch(""))
    stamp("ingress")
    FACTS["openssl"] = (version, "vpq-ok" in fetch(""))
    FACTS["x25519_only"] = "vpq-ok" in fetch("-groups X25519")
    browser = on("browser", "sh", "-c", "chromium --version; timeout 60 chromium --headless=new --no-sandbox "
                 "--disable-gpu --disable-quic --ignore-certificate-errors --user-data-dir=/tmp/c "
                 f"--host-resolver-rules='MAP {DOMAIN} {address}' --dump-dom https://{DOMAIN}/ 2>/dev/null",
                 check=False, timeout=90)
    FACTS["browser"] = (browser.splitlines()[0] if browser else "none", "vpq-ok" in browser)
    say(f"ingress {ingress}: {version} got the page {FACTS['openssl'][1]}; X25519 only got the page "
        f"{FACTS['x25519_only']}; {FACTS['browser'][0]} got the page {FACTS['browser'][1]}")


def probes():
    """Sentence (3): offers of X25519 only to the machine port, as a peer."""
    for key, file in (("cert.pem", "peer.crt"), ("key.pem", "peer.key")):
        # Through the pipe: /tmp of a machine is a tmpfs, which `docker cp` cannot read.
        pem = on("m2", "sqlite3", "-readonly", "/var/lib/nca/local.db",
                 f"SELECT CAST(value AS TEXT) FROM identity WHERE key='{key}'")
        if "-----BEGIN" not in pem:
            raise RuntimeError(f"no {key} in local.db of m2")
        on("prober", "sh", "-c", f"umask 077; cat >/root/{file}", input=pem)
    cert = "-cert /root/peer.crt -key /root/peer.key"
    forms = {"names nca-peer": "-servername nca-peer", "presents a machine's certificate": f"-noservername {cert}",
             "names nca-peer and presents the certificate": f"-servername nca-peer {cert}"}
    request = "printf 'GET /v3/info HTTP/1.1\\r\\nHost: x\\r\\nConnection: close\\r\\n\\r\\n'"

    def offer(m, groups, flags):
        code, out, err = sh("docker", "exec", f"{PREFIX}-prober", "sh", "-c",
                            f"{request} | timeout 15 openssl s_client -connect {ip(m)}:7400 -groups {groups} "
                            f"{flags} -ign_eof", check=False, timeout=30)
        status = re.search(r"HTTP/1\.1 (\d{3})", out)
        alert = re.search(r"alert[^\n]*?number \d+|alert [a-z ]+", err)
        refusal = alert.group(0) if alert else None
        # The product may also drop the connection on the first message: connected, and not one byte back.
        if not refusal and "CONNECTED(" in out and "SSL handshake has read 0 bytes" in out:
            refusal = "closed before any answer to the first message"
        return status.group(1) if status else None, refusal

    if PRODUCT:  # the daemons just restarted: each says when it refuses the old exchange again
        said = [m for m in MACHINES
                if until(60, f"the required-exchange line on {m}", lambda: journal_has(m, REQUIRED_LINE, STAMPS.get("restart", 0)))]
        say(f"required-exchange line since the restart on {said}")
    stamp("probes")
    bad, controls, lines = [], [], []
    for m in MACHINES:
        for label, flags in forms.items():
            status, alert = offer(m, "X25519", flags)
            control = offer(m, MLKEM, flags)
            lines.append(f"{m}, {label}: X25519 only -> {'answer ' + status if status else 'refused, ' + str(alert)}; "
                         f"{MLKEM} -> {'answer ' + str(control[0]) if control[0] else 'no answer, ' + str(control[1])}")
            if status:
                bad.append(f"{m} {label}")
            elif not alert:
                controls.append(f"{m} {label}: no answer and no refusal")
            if not control[0]:
                controls.append(f"{m} {label}: the same with {MLKEM} got no answer")
    bare = offer("m1", "X25519", "-noservername")
    for line in lines:
        say("probe " + line)
    say(f"probe for information: X25519 only, no name, no certificate (a client) -> {bare}")
    field("every offer to port 7400 ends in an answer or a refusal", not controls, f"unclear: {controls or 'none'}")
    if bad:
        result(3, False, f"answered although only X25519 was offered: {bad}")
    else:
        result(3, None if controls else True, f"{len(lines)} offers of X25519 only refused in the handshake, each "
               f"beside the same offer with {MLKEM} that was answered; unclear: {controls or 'none'}")


# ── the secrets ──────────────────────────────────────────────────────────────────────────────────


def forms_of(raw):
    b64, url = base64.b64encode(raw), base64.urlsafe_b64encode(raw)
    return {raw, raw.hex().encode(), raw.hex().upper().encode(), b64, b64.rstrip(b"="), url, url.rstrip(b"="),
            ",".join(map(str, raw)).encode(), ", ".join(map(str, raw)).encode()}


def with_tables(path):
    """A database as bytes, and every value of every table as text: a value can lie across two pages."""
    data = path.read_bytes()
    if not data.startswith(b"SQLite format 3"):
        return data
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.text_factory = bytes
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            for row in conn.execute(f'SELECT * FROM "{table.decode()}"'):
                for value in row:
                    if isinstance(value, bytes):
                        data += b"\n" + value
        conn.close()
    except sqlite3.Error as e:
        say(f"could not read the tables of {path.name}: {e}")
    return data


def cluster_secret():
    """The secret the cluster made, opened with the data key of m1: nothing else can be searched for."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    on("m1", "sh", "-c", "rm -rf /tmp/dbs; mkdir /tmp/dbs; cp /var/lib/nca/*.db* /tmp/dbs/")
    rows = on("m1", "sqlite3", "/tmp/dbs/state.db", "SELECT id || ' ' || hex(sealed) FROM pair_secret",
              check=False).splitlines()
    key = on("m1", "sqlite3", "/tmp/dbs/local.db", "SELECT hex(value) FROM identity WHERE key='data_key'").strip()
    on("m1", "rm", "-rf", "/tmp/dbs")
    if len(rows) != 1 or not key:
        say(f"cluster secret: {len(rows)} rows in pair_secret")
        return None
    secret_id, sealed = rows[0].split()
    sealed, key = bytes.fromhex(sealed), bytes.fromhex(key)
    if len(key) != 32:  # the daemon takes 32 raw bytes or their base64, and writes the latter
        key = base64.b64decode(key.strip())
    secret = AESGCM(key).decrypt(sealed[:12], sealed[12:], None)
    say(f"cluster secret: one sealed row of {len(sealed)} bytes, opened to {len(secret)} bytes")
    return secret, secret_id


def collect(machines):
    """Everything where a secret must not be, into CORPUS; each machine's files into PRIV/files/mN."""
    for m in machines:
        (CORPUS / f"journal-{m}.export").write_bytes(
            subprocess.run(["docker", "exec", f"{PREFIX}-{m}", "journalctl", "--no-pager", "-o", "export"],
                           capture_output=True, timeout=300).stdout)
        for extra, label in (([], "events"), (["--daemon"], "events-daemon")):
            code, out, err = sh("docker", "exec", f"{PREFIX}-{m}", "nca", "--context", "local", "--json", "events",
                                *extra, check=False)
            (CORPUS / f"{label}-{m}.txt").write_text(out + err)
        logs = on(m, "sh", "-c", "for c in $(docker ps -aq); do echo \"== $c\"; docker logs $c 2>&1; "
                  "docker inspect $c; done", check=False)
        (CORPUS / f"containers-{m}.txt").write_text(logs)
        files = PRIV / "files" / m
        files.mkdir(parents=True, exist_ok=True)
        for path in ("/var/lib/nca", "/etc/nca", "/var/lib/nca-ingress", "/var/log"):
            sh("docker", "cp", f"{PREFIX}-{m}:{path}", files / path.strip("/").replace("/", "-"), check=False)
        # /run is a tmpfs, which `docker cp` cannot read.
        stream = subprocess.run(["docker", "exec", f"{PREFIX}-{m}", "sh", "-c",
                                 "test ! -d /run/nca-ingress || tar -C /run -cf - nca-ingress"],
                                capture_output=True, timeout=300).stdout
        if stream:
            (files / "run").mkdir(exist_ok=True)
            subprocess.run(["tar", "-C", str(files / "run"), "-xf", "-"], input=stream, check=True, timeout=300)


def api_answers():
    """Every read of the API, some errors, and a backup, as a client sees them."""
    key = api_key()
    paths = ["/v3/info", "/v3/machines", "/v3/apps", "/v3/apps/probe", "/v3/apps/probe/status",
             "/v3/apps/probe/pods", "/v3/events", "/v3/secrets", "/v3/certificates", "/v3/cluster/status",
             "/v3/update", "/v3/tokens", "/v3/volumes", "/v3/jobs", "/v3/runs", "/v3/webhooks", "/v3/links",
             "/v3/quotas", "/v3/machine-scale", "/v3/usage-webhook", "/v3/backup", "/v3/nothing"]
    paths += [f"/v3/machines/000000000000000{n}" for n in (1, 2, 3)]
    body, count = b"", 0

    def call(*extra, with_key=True):
        header = [f"-HAuthorization: Bearer {key if with_key else 'nca_v1.wrong.wrong'}", "-HX-NCA-API-Version: 3"]
        return subprocess.run(["docker", "exec", f"{PREFIX}-prober", "curl", "-sk", "-m", "30", "-i", *header, *extra],
                              capture_output=True, timeout=60).stdout

    for m in MACHINES:
        for path in paths:
            body += f"\n== {m} {path}\n".encode() + call(f"https://{ip(m)}:7400{path}")
            count += 1
        body += call(f"https://{ip(m)}:7400/v3/info", with_key=False)
        body += call("-XPOST", "-d", "{broken", f"https://{ip(m)}:7400/v3/deploy")
        body += call("-XPOST", "-HContent-Type: application/json", "-d", '{"resources":[{"kind":"x"}]}',
                     f"https://{ip(m)}:7400/v3/deploy")
        count += 3
    (CORPUS / "api-answers.bin").write_bytes(body)
    ok = body.count(b"HTTP/1.1 200") + body.count(b"HTTP/2 200")
    say(f"API: {count} requests, {ok} answered 200, {len(body)} bytes")


def search(machines):
    """Sentence (5). The needles are the keys this check derived; what `wg` showed is added should it differ."""
    secret = SECRET[0] if SECRET else None
    needles = {f"pair key of {'-'.join(sorted(pair))}": (forms_of(base64.b64decode(key)), pair)
               for key, pair in DERIVED.items()}
    odd_keys = {k: p for k, p in KEYS.items() if k not in DERIVED}
    needles.update({f"a key wg showed for {'-'.join(sorted(pair))}, not the derived one":
                    (forms_of(base64.b64decode(key)), pair) for key, pair in odd_keys.items()})
    if secret:
        needles["the cluster secret"] = (forms_of(secret), None)
    if not needles:
        result(5, None, "there is no secret to search for")
        return
    hits, own, searched, size = [], {m: set() for m in machines}, 0, 0
    for path in sorted(CORPUS.rglob("*")):
        if path.is_file():
            data = path.read_bytes()
            searched, size = searched + 1, size + len(data)
            hits += [f"{label} in {path.name}" for label, (forms, _) in needles.items() if any(f in data for f in forms)]
    for m in machines:
        for path in sorted((PRIV / "files" / m).rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            data = with_tables(path)
            searched, size = searched + 1, size + len(data)
            local = path.name.startswith("local.db")
            for label, (forms, pair) in needles.items():
                if not any(f in data for f in forms):
                    continue
                if local and pair and m in pair:
                    own[m].add(label)  # its own pair, in its own view: that is where it belongs
                else:
                    hits.append(f"{label} in {path.relative_to(PRIV / 'files')}")
    blind = [m for m in machines if m != "m4" and not own[m]]
    field("own pair keys found in local.db", not blind and DERIVED, f"{ {m: len(v) for m, v in own.items()} }")
    detail = (f"{len(needles)} secrets ({len(DERIVED)} derived pair keys, {len(odd_keys)} others `wg` showed, cluster secret {'opened' if secret else 'NOT obtained'}), "
              f"{searched} files, {size} bytes; own pair keys found in local.db: "
              f"{ {m: len(v) for m, v in own.items()} }; hits: {sorted(set(hits)) or 'none'}")
    if hits:
        result(5, False, detail)
    elif not secret or blind or odd_keys:
        result(5, None, detail + (f"; no own key seen in local.db of {blind}: the form it is kept in is unknown"
                                  if blind else ""))
    else:
        result(5, True, detail)


# ── the capture, judged ──────────────────────────────────────────────────────────────────────────


def judge_capture(dropped):
    connections, facts = tlsread.read(CAPTURE.pcap)
    machine_of = {ip(m): m for m in ("m1", "m2", "m3", "m4")}
    new_since = FACTS.get("new_since", {})
    calibration = [c for c in connections if c["dst"] == CLI_IP and c["dport"] in (4431, 4432)]
    seen = [(c["dport"], c["group"], c["retry"]) for c in calibration]
    reader_ok = (seen == [(4431, "x25519", False), (4431, MLKEM, False), (4432, MLKEM, True)])
    say(f"reader calibration (x25519, {MLKEM}, a retry): {seen} -> {'ok' if reader_ok else 'WRONG'}")

    def on_new(address, t):
        if not PRODUCT:
            return True  # the control judges the release before as it judges the product
        m = machine_of.get(address)
        if m is None:
            return address == CLI_IP
        if m == "m4":
            return True
        return bool(new_since.get(m)) and t >= new_since[m]

    rows, totals, judged, odd, incomplete = [], {}, [], [], []
    for c in connections:
        src, dst = c["src"], c["dst"]
        if dst in machine_of and src in machine_of:
            kind = "machine"
        elif dst in machine_of and src == CLI_IP:
            kind = "cli"
        elif dst in machine_of:
            kind = {SDK_IP: "sdk", PROBER_IP: "probe", BROWSER_IP: "browser"}.get(src, "other-to-machine")
        else:
            kind = "not-to-a-machine"
        both_new = kind in ("machine", "cli") and on_new(src, c["t"]) and on_new(dst, c["t"])
        key = f"{kind}{' both new' if both_new else ''} port {c['dport']} {c['kind']} {c['group']}"
        totals[key] = totals.get(key, 0) + 1
        rows.append([f"{c['t']:.3f}", machine_of.get(src, src), str(c["sport"]), machine_of.get(dst, dst),
                     str(c["dport"]), kind, str(int(both_new)), c["kind"], str(c["group"]), "+".join(c["shares"]),
                     str(int(c["retry"])), str(c["sni"]), str(c["alert"])])
        # Plain HTTP between machines (the ingress's probes on port 80) is no handshake; on the TLS ports
        # anything unreadable is.
        if kind in ("machine", "cli") and (c["kind"] in ("midstream", "tls-truncated")
                                           or c["kind"] == "not-tls" and c["dport"] in (443, 7400)):
            odd.append(rows[-1])
        if not both_new:
            continue
        if c["kind"] == "tls":
            judged.append((kind, c))
        elif c["kind"] == "tls-no-answer":
            incomplete.append((kind, c))
    header = "time source sport destination dport class both_new kind group shares retry sni alert".split()
    (OUT / f"connections-{args.mode}.tsv").write_text("\n".join("\t".join(r) for r in [header] + rows) + "\n")
    say(f"capture: {facts}, {len(connections)} TCP connections, dropped by the kernel: {dropped}")
    for key in sorted(totals):
        say(f"  {totals[key]:6} {key}")

    wrong = [c for _, c in judged if c["group"] != MLKEM]
    old_only = [c for _, c in incomplete if MLKEM not in c["groups"]]
    dialled = {machine_of.get(c["src"]) for k, c in judged if k == "machine"}
    listened = {machine_of.get(c["dst"]) for k, c in judged if k == "machine"}
    join = [c for k, c in judged if machine_of.get(c["src"]) == "m4"]
    cli = [c for k, c in judged if k == "cli"]
    missing = []
    if PRODUCT:
        if not {"m1", "m2", "m3"} <= dialled or not {"m1", "m2", "m3"} <= listened:
            missing.append(f"machine handshakes only from {sorted(dialled)} to {sorted(listened)}")
        if not join:
            missing.append("no handshake of the joining machine")
    if not cli:
        missing.append("no handshake of `nca` from another host")
    field("reader calibration", reader_ok)
    if not PARTS:  # those parts run no `nca` from another host and no ingress client
        field("handshakes between machines and of nca read", dialled and cli, f"from {sorted(map(str, dialled))}")
    retried = sum(c["retry"] for _, c in judged)
    detail = (f"{len(judged)} handshakes judged ({len(judged) - len(cli)} between machines, {len(join)} of them by the "
              f"joining machine, {len(cli)} of nca), {len(judged) - len(wrong)} chose {MLKEM}, {len(wrong)} chose "
              f"{sorted({str(c['group']) for c in wrong})}; {retried} after a retry; {len(incomplete)} without a "
              f"ServerHello ({len(old_only)} of them offered no {MLKEM}); unreadable or begun before the capture: "
              f"{len(odd)}; missing: {missing or 'none'}")
    for row in odd[:5]:
        say("  not judged: " + " ".join(row))
    if wrong or old_only:
        result(1, False, detail)
    elif missing or odd or dropped != 0 or facts["cut_short"] or not reader_ok:
        result(1, None, detail)
    else:
        result(1, True, detail)

    ingress = [c for c in connections if c["dst"] == FACTS.get("ingress_ip") and c["dport"] == 443
               and c["src"] in (PROBER_IP, BROWSER_IP) and c["kind"] == "tls"]
    openssl = [c for c in ingress if c["src"] == PROBER_IP and MLKEM in c["groups"]]
    plain = [c for c in ingress if c["src"] == PROBER_IP and c["groups"] == ["x25519"]]
    browser = [c for c in ingress if c["src"] == BROWSER_IP]
    version, got = FACTS.get("openssl", ("none", False))
    agent, loaded = FACTS.get("browser", ("none", False))
    detail = (f"{version}: {sorted({str(c['group']) for c in openssl})}, page {got}; {agent} offering key shares "
              f"{sorted({'+'.join(c['shares']) for c in browser})}: {sorted({str(c['group']) for c in browser})}, page "
              f"{loaded}; X25519 only: {sorted({str(c['group']) for c in plain})}, page {FACTS.get('x25519_only')}")
    new_openssl = re.match(r"OpenSSL (\d+)\.(\d+)", version)
    if PRODUCT:
        detail += f"; ingress of m1 {FACTS.get('place')}"
    if not PARTS:  # those parts run no `nca` from another host and no ingress client
        field("handshakes of the ingress clients", openssl and browser and plain,
              f"openssl {len(openssl)}, browser {len(browser)}, x25519 only {len(plain)}")
    if PRODUCT and not FACTS.get("ours"):
        result(2, None, detail + "; the ingress did not become ours")
    elif not (openssl and browser and plain and new_openssl and tuple(map(int, new_openssl.groups())) >= (3, 5)):
        result(2, None, detail)
    else:
        result(2, all(c["group"] == MLKEM for c in openssl + browser) and got and loaded and FACTS["x25519_only"],
               detail)


# ── the run ──────────────────────────────────────────────────────────────────────────────────────


def step(name, function, *a):
    try:
        say(f"── {name}")
        return function(*a)
    except Exception as e:
        say(f"STEP FAILED {name}: {redact(str(e))[:900]}")
        return None


def judge_connections(connections, phases):
    """Sentence (6)."""
    say(f"phases the connections were open through: {phases}")
    broken = [k for k, v in connections.items() if not v["held"]]
    detail = (f"{len(connections)} connections, a message every 100 ms for "
              f"{[v['seconds'] for v in connections.values()]} s; sent {[v['sent'] for v in connections.values()]}, "
              f"back {[v['back'] for v in connections.values()]}; longest gap "
              f"{[v['longest_gap_between_echoes_s'] for v in connections.values()]} s; broken or short: "
              f"{broken or 'none'}; phases: {phases}")
    if broken:
        result(6, False, detail)
    else:
        result(6, True if connections and all(phases.values()) else None, detail)


def restart_daemons():
    """New connections of every kind between daemons that all run the new version."""
    stamp("restart")
    for m in MACHINES:
        on(m, "systemctl", "restart", "nca")
        time.sleep(5)
        until(120, f"all active after restarting {m}", lambda: active(3))
    time.sleep(20)


sh("sudo", "rm", "-rf", PRIV)
os.umask(0o077)
CORPUS.mkdir(parents=True, exist_ok=True)
NEW_BUILD = UPD / ("B" if PRODUCT else "A")
OLD_VERSION = sh(UPD / "A", "--version")[1].split()[-1]
NEW_VERSION = sh(NEW_BUILD, "--version")[1].split()[-1]
say(f"release before {OLD_VERSION}, product {NEW_VERSION}" if PRODUCT else f"control: {OLD_VERSION}")
CAPTURE = Capture()
connections = {}
try:
    form()
    step("outsiders", outsiders)
    step("reader calibration", calibrate)
    step("apps", deploy)
    if not SMOKE or PARTS:
        step("connections between pods", connect)
    if PARTS:
        updated = step("update", update)
        field("update to the product", updated)
        field("looks while one machine is on the release before", RESULTS.get(7, (None, ""))[0] is not None)
        ok = step("switching the protection on", protection, MACHINES, "3 machines", 600)
        step("join of a fourth machine", fourth_machine)
        step("a pod on the fourth machine", pod_on_fourth)
        four = step("keys with four machines", protection, MACHINES + ["m4"], "4 machines", 600)
        step("remove the pod of the fourth machine", remove_extra)
        step("the fourth machine leaves", on, "m4", "nca", "machine", "leave")
        stamp("leave")
        left = step("three machines again", until, 180, "m4 gone, two peers everywhere",
                    lambda: active(3) and all(len(wg(m, "preshared-keys")) == 2 for m in MACHINES))
        time.sleep(30)
        connections = step("stop the connections", disconnect) or {}
        phases = {"update": bool(updated), "protection": bool(ok and ok[0] and ok[1]),
                  "join": bool(four), "leave": bool(left)}
        judge_connections(connections, phases)
        field("connections open through update, switching on, join and leave", connections and all(phases.values()),
              f"{phases}")
    elif SMOKE:
        field("fixture comes up with the release before", PODS, f"pods on {sorted(PODS)}")
        updated = step("update", update)
        field("update to the product", updated)
        step("switching the protection on", protection, MACHINES, "3 machines", 600)
        step("join of a fourth machine", fourth_machine)
        field("a fourth machine with a pod", step("a pod on the fourth machine", pod_on_fourth))
        step("keys with four machines", protection, MACHINES + ["m4"], "4 machines", 600)
        step("what m4 holds, while it is a member", collect, ["m4"])
        step("remove the pod of the fourth machine", remove_extra)
        step("the fourth machine leaves", on, "m4", "nca", "machine", "leave")
        field("fourth machine gone", step("three machines again", until, 180, "m4 gone", lambda: active(3)))
        step("new connections of every daemon", restart_daemons)
        step("the ingress is ours", ingress_moved)
        step("nca from another host", cli_calls)
        step("clients of the ingress", ingress_clients)
        step("offers of X25519 only", probes)
        step("API answers, errors, backup", api_answers)
        step("a backup from the command line", on, "m1", "sh", "-c",
             "nca --context local --json cluster backup --out /var/log/vpq.backup")
        step("collect", collect, MACHINES)
        step("search for the secrets", search, MACHINES + ["m4"])
    elif PRODUCT:
        updated = step("update", update)
        ok = step("switching the protection on", protection, MACHINES, "3 machines", 600)
        if ok:
            keys_ok, proven, facts = ok
            result(4, keys_ok and proven, f"3 machines: {facts}; a handshake with them on every pair: {proven}")
        else:
            result(4, None, "the keys could not be read")
        phases = {"update": bool(updated), "protection": bool(ok and ok[0] and ok[1])}
        step("join of a fourth machine", fourth_machine)
        joined = step("four active machines", until, 180, "four active machines", lambda: active(4))
        step("a pod on the fourth machine", pod_on_fourth)
        four = step("keys with four machines", protection, MACHINES + ["m4"], "4 machines",
                    600 if phases["protection"] else 30) if joined else None
        if joined and four:
            say(f"with four machines: {four[2]}")
            if phases["protection"] and not (four[0] and four[1]):
                result(4, False, f"4 machines: {four[2]}; a handshake with them on every pair: {four[1]}")
        phases["join"] = bool(joined)
        collect_now = step("what m4 holds, while it is a member", collect, ["m4"])
        step("remove the pod of the fourth machine", remove_extra)
        step("the fourth machine leaves", on, "m4", "nca", "machine", "leave")
        stamp("leave")
        phases["leave"] = bool(step("three machines again", until, 180, "m4 gone, two peers everywhere",
                                    lambda: active(3) and all(len(wg(m, "preshared-keys")) == 2 for m in MACHINES)))
        time.sleep(30)
        connections = step("stop the connections", disconnect) or {}
        judge_connections(connections, phases)
        step("new connections of every daemon", restart_daemons)
        step("the ingress is ours", ingress_moved)
        step("nca from another host", cli_calls)
        step("clients of the ingress", ingress_clients)
        step("offers of X25519 only", probes)
        step("API answers, errors, backup", api_answers)
        step("a backup from the command line", on, "m1", "sh", "-c",
             "nca --context local --json cluster backup --out /var/log/vpq.backup")
        step("collect", collect, MACHINES)
        step("search for the secrets", search, MACHINES + ["m4"])
    else:
        quiet = stamp("quiet")
        say(f"quiet for {QUIET_SECONDS} s with the connections open")
        time.sleep(QUIET_SECONDS)
        connections = step("stop the connections", disconnect) or {}
        held = [k for k, v in connections.items() if v["held"] and v["seconds"] >= QUIET_SECONDS]
        result("quiet", len(held) == len(LINKS), f"{len(held)} of {len(LINKS)} connections held, none lost a message, "
               f"through {QUIET_SECONDS} quiet seconds")
        ok = step("preshared keys", protection, MACHINES, "3 machines", 10)
        if ok:
            result(4, ok[0] and ok[1], f"3 machines: {ok[2]}")
        step("new connections of every daemon", restart_daemons)
        step("nca from another host", cli_calls)
        step("clients of the ingress", ingress_clients)
        step("offers of X25519 only", probes)
finally:
    dropped = step("stop the capture", CAPTURE.stop)
    step("judge the capture", judge_capture, dropped)
    step("remove the cluster", fix, "cluster.sh", "down")
    sh("sudo", "rm", "-rf", PRIV, check=False)

if SMOKE:
    missing = [k for k, v in FIELDS.items() if not v]
    say(f"SMOKE result: {len(FIELDS) - len(missing)} of {len(FIELDS)} observations found what they read; missing: {missing or 'none'}")
    sys.exit(1 if missing else 0)
for sentence in ([1, 2, 3, 4, 5, 6, 7] if PRODUCT else [1, 4, "quiet"]):
    if sentence not in RESULTS:
        result(sentence, None, "the step was not reached")
(OUT / f"result-{args.mode}.json").write_text(
    json.dumps({str(k): {"verdict": v, "detail": d} for k, (v, d) in RESULTS.items()}, indent=1) + "\n")
if PRODUCT:
    sys.exit(0 if all(RESULTS[s][0] is True for s in (1, 2, 3, 4, 5, 6, 7)) else 1)
sys.exit(0 if RESULTS[1][0] is False and RESULTS[4][0] is False and RESULTS["quiet"][0] is True else 1)
