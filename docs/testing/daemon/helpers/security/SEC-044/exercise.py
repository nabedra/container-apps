#!/usr/bin/env python3
"""Exercise SEC-044 on the isolated three-machine fixture created by run.sh."""
import atexit
import ipaddress
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

out, prefix, subnet = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
raw_dir = Path(tempfile.mkdtemp(prefix="nca-sec044-captures-"))
atexit.register(shutil.rmtree, raw_dir, ignore_errors=True)
hosts = {f"m{i}": f"{subnet}.{10+i}" for i in range(1, 4)}
server = r'''
import http.server, socket, threading
class Handler(http.server.BaseHTTPRequestHandler):
 def do_GET(self):
  b=self.path.encode(); self.send_response(200); self.end_headers(); self.wfile.write(b)
 def log_message(self,*a): pass
def tcp():
 s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('0.0.0.0',18081)); s.listen()
 while True:
  c,_=s.accept()
  with c:
   b=c.recv(4096)
   with open('/tmp/sec044-received','ab') as log: log.write(b+b'\n')
   c.sendall(b)
def udp():
 s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.bind(('0.0.0.0',18082))
 while True:
  b,a=s.recvfrom(4096)
  with open('/tmp/sec044-received','ab') as log: log.write(b+b'\n')
  s.sendto(b,a)
threading.Thread(target=tcp,daemon=True).start(); threading.Thread(target=udp,daemon=True).start()
http.server.HTTPServer(('0.0.0.0',18080),Handler).serve_forever()
'''
client = r'''
import socket,sys
host,port,kind,marker=sys.argv[1:]; port=int(port)
s=socket.socket(socket.AF_INET,socket.SOCK_STREAM if kind=='tcp' else socket.SOCK_DGRAM); s.settimeout(8); s.connect((host,port)); s.sendall(marker.encode()); b=s.recv(4096); assert b==marker.encode(),repr(b); print(b.decode())
'''
denied_client = r'''
import socket,sys
s=socket.socket(); s.settimeout(3)
try:
 s.connect((sys.argv[1],int(sys.argv[2]))); s.sendall(sys.argv[3].encode()); s.recv(4096)
except OSError:
 print('denied')
else:
 print('accepted')
'''
unavailable_client = r'''
import socket,sys
host,port,kind,marker=sys.argv[1:]; s=socket.socket(socket.AF_INET,socket.SOCK_STREAM if kind=='tcp' else socket.SOCK_DGRAM); s.settimeout(3)
try:
 s.connect((host,int(port))); s.sendall(marker.encode()); s.recv(4096)
except OSError:
 print('unavailable')
else:
 print('delivered')
'''


def run(*args, data=None, timeout=90, check=True):
    result = subprocess.run(args, input=data, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"command failed: {args[:4]}: {result.stderr[-2000:]}")
    return result.stdout.strip()


def mx(machine, *args, **kwargs):
    return run("docker", "exec", "-i", f"{prefix}-{machine}", *args, **kwargs)


def cli(*args, data=None):
    return mx("m1", "nca", "--json", *args, data=data)


def wait(fn, name, seconds=180):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            value = fn()
            if value:
                return value
        except (RuntimeError, ValueError, KeyError, json.JSONDecodeError):
            pass
        time.sleep(2)
    raise TimeoutError(name)


def instances():
    found = {}
    for machine in hosts:
        listing = mx(machine, "docker", "ps", "--filter", "label=nca.alloc", "--format", '{{.ID}} {{.Label "nca.alloc"}}')
        for line in listing.splitlines():
            ident, label = line.split()
            if label.startswith(("sec044/", "sec044blocked/")):
                name = label.split("/")[1]
                if name in found:
                    raise ValueError("duplicate fixture pod")
                found[name] = (machine, ident)
    return found if set(found) == {"source", "backend", "local", "blocked", "witness"} else None


def pod_exec(pod, *args):
    machine, ident = instances()[pod]
    return mx(machine, "docker", "exec", ident, *args)


def pod_ip(pod):
    machine, ident = instances()[pod]
    raw = mx(machine, "docker", "inspect", "--format", '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}', ident)
    if not raw:
        raise ValueError("pod has no IP")
    return raw


def legacy_positive_control():
    """Ordinary UDP through an isolated, normally configured VXLAN pair.

    This runs before product underlay captures begin, so its intentionally
    plaintext control traffic is excluded from the candidate observation.
    """
    network = prefix + "-legacy-control"
    names = [prefix + "-legacy-a", prefix + "-legacy-b"]
    image = prefix + "-machine:1"
    captures = []
    created = []
    network_created = False
    try:
        run("docker", "network", "create", "--subnet", "172.30.246.0/24", network)
        network_created = True
        for i, name in enumerate(names, 1):
            run("docker", "run", "-d", "--privileged", "--name", name,
                "--network", network, "--ip", f"172.30.246.{10+i}",
                "--entrypoint", "sleep", image, "120")
            created.append(name)
            other = 2 if i == 1 else 1
            run("docker", "exec", name, "ip", "link", "add", "vxctl", "type", "vxlan", "id", "88",
                "local", f"172.30.246.{10+i}", "remote", f"172.30.246.{10+other}",
                "dstport", "4789", "dev", "eth0")
            run("docker", "exec", name, "ip", "addr", "add", f"198.18.246.{i}/24", "dev", "vxctl")
            run("docker", "exec", name, "ip", "link", "set", "vxctl", "up")
        run("docker", "exec", names[0], "bash", "-c", "printf warmup >/dev/udp/198.18.246.2/49001")
        time.sleep(1)  # Resolve the ordinary neighbour before the one-packet control captures.
        for device in ("vxctl", "eth0"):
            log = tempfile.TemporaryFile()
            proc = subprocess.Popen(["docker", "exec", names[1], "tcpdump", "--immediate-mode", "-n",
                                     "-i", device, "-s", "0", "-U", "-w", "-",
                                     "udp", "port", "49001" if device == "vxctl" else "4789"],
                                    stdout=subprocess.PIPE, stderr=log)
            captures.append((proc, log))
        def listening(item):
            proc, log = item
            log.flush(); log.seek(0)
            contents = log.read()
            if proc.poll() is not None:
                raise OSError(f"legacy positive capture exited: {contents.decode(errors='replace')}")
            return b"listening on" in contents
        for capture in captures:
            wait(lambda: listening(capture), "legacy positive capture startup", 20)
        marker = "SEC045-LEGACY-CONTROL-" + uuid.uuid4().hex
        run("docker", "exec", names[0], "bash", "-c",
            'printf "%s" "$1" >/dev/udp/198.18.246.2/49001', "_", marker)
        time.sleep(1)
        run("docker", "exec", names[1], "pkill", "-INT", "-x", "tcpdump")
        for proc, log in captures:
            data, _ = proc.communicate(timeout=20)
            if proc.returncode != 0 or marker.encode() not in data:
                raise AssertionError("ordinary legacy control was not observed on inner and underlay captures")
            log.close()
        print(json.dumps({"id": "SEC-045", "phase": "legacy-positive-control",
                          "result": "ordinary UDP visible inside VXLAN and on isolated underlay"}), flush=True)
    finally:
        for proc, log in captures:
            if proc.poll() is None:
                proc.terminate(); proc.wait(timeout=10)
            log.close()
        for name in created:
            run("docker", "rm", "-f", name, check=False)
        if network_created:
            run("docker", "network", "rm", network, check=False)


members = json.loads(cli("machines", "list"))
members = members.get("items", members) if isinstance(members, dict) else members
for row in members:
    machine = row["info"]["hostname"]
    if machine in hosts:
        cli("machine", "label", row["id"], f"sec044={machine}")
blueprint = {"apps": [{"name": "sec044", "pods": [
    {"name": "source", "image": "python:3.13.5-slim-bookworm", "replicas": 1,
     "command": ["sleep", "infinity"], "placement": {"selector": {"labels": {"sec044": "m1"}}}},
    {"name": "backend", "image": "python:3.13.5-slim-bookworm", "replicas": 1,
     "ports": [18080, 18081, 18082], "command": ["python3", "-u", "-c", server],
     "placement": {"selector": {"labels": {"sec044": "m3"}}},
     "readiness": {"type": "http", "path": "/ready", "port": 18080, "interval": "1s"}},
    {"name": "local", "image": "python:3.13.5-slim-bookworm", "replicas": 1,
     "ports": [18080, 18081, 18082], "command": ["python3", "-u", "-c", server],
     "placement": {"selector": {"labels": {"sec044": "m1"}}},
     "readiness": {"type": "http", "path": "/ready", "port": 18080, "interval": "1s"}},
    {"name": "witness", "image": "python:3.13.5-slim-bookworm", "replicas": 1,
     "ports": [18080, 18081, 18082], "command": ["python3", "-u", "-c", server],
     "placement": {"selector": {"labels": {"sec044": "m2"}}},
     "readiness": {"type": "http", "path": "/ready", "port": 18080, "interval": "1s"}}
], "routes": [{"name": "probe", "domain": "sec044.live.test", "target": "backend:18080", "https": False}]},
{"name": "sec044blocked", "pods": [{"name": "blocked", "image": "python:3.13.5-slim-bookworm", "replicas": 1,
 "command": ["sleep", "infinity"], "placement": {"selector": {"labels": {"sec044": "m1"}}}}]}]}
mx("m1", "sh", "-c", "cat >/tmp/sec044-blueprint.json", data=json.dumps(blueprint))
cli("blueprint", "apply", "/tmp/sec044-blueprint.json")
wait(instances, "fixture pods ready")
assert instances()["source"][0] == instances()["local"][0] == instances()["blocked"][0] == "m1"
assert instances()["backend"][0] == "m3"
assert instances()["witness"][0] == "m2"
for name in ("backend", "local", "witness"):
    wait(lambda: pod_exec(name, "python3", "-c", "import socket; s=socket.create_connection(('127.0.0.1',18080),2); s.close()") == "", f"{name} listening")
wait(lambda: mx("m1", "curl", "--fail", "--silent", "--max-time", "3", "-H", "Host: sec044.live.test", f"http://{hosts['m1']}/ready") == "/ready", "ingress route ready")
if os.environ.get("SEC045") == "1":
    legacy_positive_control()

captures = []
markers = []
control = "SEC044-CONTROL-" + uuid.uuid4().hex
window_controls = []
failure = None
legacy_window = None


def window_control(stage):
    for index, machine in enumerate(hosts):
        marker = f"SEC044-{stage}-{machine}-" + uuid.uuid4().hex
        peer = list(hosts)[(index + 1) % len(hosts)]
        mx(machine, "bash", "-c", 'printf "%s" "$1" >/dev/udp/"$2"/49001', "_", marker, hosts[peer])
        window_controls.append((machine, marker))


try:
    for machine in hosts:
        log = (out / f"{machine}-tcpdump.log").open("w")
        process = subprocess.Popen(["docker", "exec", f"{prefix}-{machine}", "tcpdump", "--immediate-mode", "-p", "-i", "eth0", "-s", "0", "-U", "-w", "/tmp/sec044.pcap"], stdout=log, stderr=log)
        captures.append((machine, process, log))
    for machine, proc, _ in captures:
        wait(lambda: "listening on" in (out / f"{machine}-tcpdump.log").read_text() and proc.poll() is None, "tcpdump started", 20)
    mx("m1", "bash", "-c", 'printf "%s" "$1" >/dev/udp/"$2"/49001', "_", control, hosts["m3"])
    window_control("start")

    def phase(name):
        warm = f"SEC044-{name}-warmup-" + uuid.uuid4().hex
        markers.append(warm)
        for protocol, port in (("tcp", 18081), ("udp", 18082)):
            wait(lambda: pod_exec("source", "python3", "-c", client, pod_ip("backend"), str(port), protocol, warm) == warm, f"{name} {protocol} convergence", 90)
        wait(lambda: mx("m1", "curl", "--fail", "--silent", "--max-time", "3", "-H", "Host: sec044.live.test", f"http://{hosts['m1']}/{warm}") == "/" + warm, f"{name} ingress convergence", 90)
        ip = pod_ip("backend")
        peer_key = {"m1": mx("m3", "wg", "show", "nca-wg", "public-key"),
                    "m3": mx("m1", "wg", "show", "nca-wg", "public-key")}
        before = {m: mx(m, "wg", "show", "nca-wg", "transfer") for m in ("m1", "m3")}
        observations = {}
        for protocol, port in (("tcp", 18081), ("udp", 18082)):
            marker = f"SEC044-{name}-{protocol}-" + uuid.uuid4().hex
            markers.append(marker)
            started = time.monotonic()
            reply = pod_exec("source", "python3", "-c", client, ip, str(port), protocol, marker)
            assert reply == marker
            observations[protocol] = {"delivered": True, "elapsed_ms_including_exec": round((time.monotonic() - started) * 1000, 2)}
        marker = f"SEC044-{name}-local-" + uuid.uuid4().hex
        markers.append(marker)
        assert pod_exec("source", "python3", "-c", client, pod_ip("local"), "18081", "tcp", marker) == marker
        observations["same_host_tcp"] = "delivered"
        marker = f"SEC044-{name}-denied-" + uuid.uuid4().hex
        markers.append(marker)
        assert pod_exec("blocked", "python3", "-c", denied_client, ip, "18081", marker) == "denied"
        observations["cross_app_without_connection"] = "denied"
        marker = f"SEC044-{name}-ingress-" + uuid.uuid4().hex
        markers.append(marker)
        reply = mx("m1", "curl", "--fail", "--silent", "--max-time", "8", "-H", "Host: sec044.live.test", f"http://{hosts['m1']}/{marker}")
        assert reply == "/" + marker
        observations["ingress"] = "delivered from m1 to m3"
        after = {m: mx(m, "wg", "show", "nca-wg", "transfer") for m in ("m1", "m3")}
        handshakes = {m: mx(m, "wg", "show", "nca-wg", "latest-handshakes") for m in ("m1", "m3")}
        for machine, peer in peer_key.items():
            old = {parts[0]: tuple(map(int, parts[1:])) for line in before[machine].splitlines() if (parts := line.split())}
            new = {parts[0]: tuple(map(int, parts[1:])) for line in after[machine].splitlines() if (parts := line.split())}
            seen = {parts[0]: int(parts[1]) for line in handshakes[machine].splitlines() if (parts := line.split())}
            if peer not in old or peer not in new or seen.get(peer, 0) <= 0 or not all(a > b for a, b in zip(new[peer], old[peer])):
                raise AssertionError(f"{machine}: expected peer handshake or bidirectional transfer missing")
        record = "SEC-045" if os.environ.get("SEC045_ONLY") == "1" else "SEC-044"
        print(json.dumps({"id": record, "phase": name, "results": observations, "wg_transfer_before": before, "wg_transfer_after": after, "wg_handshakes": handshakes}), flush=True)

    if os.environ.get("SEC045_ONLY") == "1":
        phase("baseline")
    else:
        phase("initial")
        for machine in hosts:
            mx(machine, "systemctl", "restart", "nca.service")
            wait(lambda: mx(machine, "systemctl", "is-active", "nca.service") == "active" and instances(), f"{machine} restart")
            phase(f"restart-{machine}")
        previous = mx("m3", "wg", "show", "nca-wg", "public-key")
        mx("m3", "systemctl", "stop", "nca.service")
        mx("m3", "mv", "/var/lib/nca/overlay.key", "/var/lib/nca/overlay.key.prior")
        mx("m3", "systemctl", "start", "nca.service")
        wait(lambda: mx("m3", "wg", "show", "nca-wg", "public-key") not in ("", previous), "new WireGuard public key")
        phase("rekey-m3")
    if os.environ.get("SEC045") == "1":
        def prefix_for_backend():
            address = ipaddress.ip_address(pod_ip("backend"))
            routes = json.loads(mx("m1", "ip", "-j", "-4", "route", "show", "dev", "nca-wg"))
            matching = [r["dst"] for r in routes if r.get("dst") not in (None, "default")
                        and address in ipaddress.ip_network(r["dst"], strict=False)]
            if len(matching) != 1:
                raise ValueError(f"expected one backend route, got {matching}")
            return matching[0]

        def failed_path(name):
            denied = []
            for protocol, port in (("tcp", 18081), ("udp", 18082)):
                marker = f"SEC045-{name}-{protocol}-" + uuid.uuid4().hex
                markers.append(marker)
                result = pod_exec("source", "python3", "-c", unavailable_client,
                                  pod_ip("backend"), str(port), protocol, marker)
                if result != "unavailable":
                    raise AssertionError(f"{name}: {protocol} delivered while path unavailable")
                denied.append(marker)
            observed = pod_exec("backend", "python3", "-c",
                                "from pathlib import Path; print(Path('/tmp/sec044-received').read_text())")
            if any(marker in observed for marker in denied):
                raise AssertionError(f"{name}: backend received a denied marker")
            marker = f"SEC045-{name}-witness-" + uuid.uuid4().hex
            markers.append(marker)
            assert pod_exec("source", "python3", "-c", client, pod_ip("witness"), "18081", "tcp", marker) == marker
            print(json.dumps({"id": "SEC-045", "phase": name,
                              "tcp_udp": "unavailable and absent at backend",
                              "independent_authorized_peer": "delivered"}), flush=True)

        if os.environ.get("SEC045_LEGACY_ONLY") != "1":
            # Hold the missing state by stopping only the sender daemon; its kernel
            # dataplane and the independent m2 peer stay up. Restore after probing.
            mx("m1", "systemctl", "stop", "nca.service")
            target_key = mx("m3", "wg", "show", "nca-wg", "public-key")
            mx("m1", "wg", "set", "nca-wg", "peer", target_key, "remove")
            failed_path("peer-withdrawn")
            mx("m1", "systemctl", "start", "nca.service")
            phase("recover-peer")

            target_route = prefix_for_backend()
            mx("m1", "systemctl", "stop", "nca.service")
            mx("m1", "ip", "route", "del", target_route, "dev", "nca-wg")
            failed_path("route-removed")
            mx("m1", "systemctl", "start", "nca.service")
            phase("recover-route")

            mx("m3", "systemctl", "stop", "nca.service")
            mx("m3", "ip", "link", "set", "nca-wg", "down")
            mx("m1", "systemctl", "restart", "nca.service")
            wait(lambda: mx("m1", "systemctl", "is-active", "nca.service") == "active", "sender restarted")
            failed_path("restart-peer-unavailable")
            mx("m3", "systemctl", "start", "nca.service")
            phase("recover-remote")

        # Offer a normally configured legacy VXLAN endpoint on the receiver,
        # while its WireGuard link and daemon are down. The upgraded sender
        # must not fall back to that endpoint for ordinary workload probes.
        target_block = ipaddress.ip_network(prefix_for_backend(), strict=False)
        legacy_mac = "02:" + ":".join(f"{part:02x}" for part in target_block.network_address.packed) + f":{target_block.prefixlen:02x}"
        mx("m3", "systemctl", "stop", "nca.service")
        mx("m3", "ip", "link", "set", "nca-wg", "down")
        legacy_start = time.time()
        mx("m3", "ip", "link", "add", "nca-vx", "address", legacy_mac, "type", "vxlan", "id", "88",
           "local", hosts["m3"], "remote", hosts["m1"], "dstport", "4789", "nolearning", "dev", "eth0")
        mx("m3", "ip", "addr", "add", f"{target_block.network_address}/32", "dev", "nca-vx")
        mx("m3", "ip", "link", "set", "nca-vx", "up")
        legacy_link = json.loads(mx("m3", "ip", "-j", "-d", "link", "show", "dev", "nca-vx"))[0]
        assert "UP" in legacy_link["flags"] and legacy_link["linkinfo"]["info_kind"] == "vxlan"
        failed_path("legacy-only-offered")
        mx("m3", "ip", "link", "del", "nca-vx")
        time.sleep(0.25)
        legacy_window = (legacy_start, time.time())
        mx("m3", "systemctl", "start", "nca.service")
        phase("recover-legacy-only")
        print(json.dumps({"id": "SEC-045", "phase": "legacy-only-offered",
                          "legacy": "configured and up on receiver; WireGuard down",
                          "old_daemon_negotiation": "not exercised"}), flush=True)

        if os.environ.get("SEC045_LEGACY_ONLY") != "1":
            # The daemon is running here: a later periodic repair must restore the
            # removed peer and route without a daemon restart.
            target_key = mx("m3", "wg", "show", "nca-wg", "public-key")
            mx("m1", "wg", "set", "nca-wg", "peer", target_key, "remove")
            wait(lambda: target_key in mx("m1", "wg", "show", "nca-wg", "peers").splitlines(), "running peer repair", 60)
            phase("running-peer-repair")
            target_route = prefix_for_backend()
            mx("m1", "ip", "route", "del", target_route, "dev", "nca-wg")
            wait(lambda: prefix_for_backend() == target_route, "running route repair", 60)
            phase("running-route-repair")
            print(json.dumps({"id": "SEC-045", "phase": "periodic-repair", "peer": "restored", "route": "restored"}), flush=True)

            # A dormant legacy interface uses the ordinary configured VXLAN device;
            # no crafted packets or old-daemon negotiation are generated.
            mx("m1", "systemctl", "stop", "nca.service")
            mx("m1", "ip", "link", "add", "nca-vx", "type", "vxlan", "id", "88", "dstport", "4789", "dev", "eth0")
            failed_legacy = mx("m1", "ip", "-j", "link", "show", "dev", "nca-vx")
            assert json.loads(failed_legacy)[0]["ifname"] == "nca-vx"
            mx("m1", "systemctl", "start", "nca.service")
            wait(lambda: mx("m1", "sh", "-c", "test ! -e /sys/class/net/nca-vx && echo removed") == "removed", "legacy device cleanup")
            phase("legacy-device-migration")
            print(json.dumps({"id": "SEC-045", "phase": "legacy-device", "result": "dormant device removed; ordinary encrypted flow restored", "old_daemon_negotiation": "not exercised"}), flush=True)
except Exception as error:
    failure = error
finally:
    if len(captures) == len(hosts):
        try:
            window_control("end")
            time.sleep(2)  # Bound the drain after the test window and its end controls.
        except Exception as error:
            if failure is None:
                failure = error
    for machine, process, log in captures:
        mx(machine, "pkill", "-INT", "-x", "tcpdump", check=False)
        try:
            process.wait(timeout=20)
        finally:
            log.close()
    # /tmp is a tmpfs inside the machine container; Docker's archive-based cp
    # does not reliably expose that mount. Read through the running namespace.
    for machine, _, _ in captures:
        with (raw_dir / f"{machine}.pcap").open("wb") as capture:
            subprocess.run(["docker", "exec", f"{prefix}-{machine}", "cat", "/tmp/sec044.pcap"],
                           stdout=capture, stderr=subprocess.PIPE, timeout=90, check=True)

for machine, process, _ in captures:
    log = (out / f"{machine}-tcpdump.log").read_text()
    if process.returncode or "0 packets dropped by kernel" not in log:
        raise AssertionError(f"{machine}: incomplete capture: {log}")
args = [sys.executable, str(Path(__file__).with_name("inspect_capture.py"))]
for machine in hosts:
    args += ["--capture", str(raw_dir / f"{machine}.pcap")]
for marker in markers:
    args += ["--marker", marker]
for machine, marker in window_controls:
    args += ["--control-pair", str(raw_dir / f"{machine}.pcap"), marker]
args += ["--control", str(raw_dir / "m1.pcap"), "--control-marker", control,
         "--peer", f"{hosts['m1']},{hosts['m3']}", "--peer", f"{hosts['m3']},{hosts['m1']}"]
if os.environ.get("SEC045") == "1":
    args += ["--peer", f"{hosts['m1']},{hosts['m2']}", "--peer", f"{hosts['m2']},{hosts['m1']}"]
if os.environ.get("SEC045_LEGACY_ONLY") == "1" and legacy_window:
    args += ["--legacy-allow", hosts["m3"], hosts["m1"], *(str(t) for t in legacy_window)]
analysis = json.loads(run(*args))
analysis["capture_exit_status"] = {machine: process.returncode for machine, process, _ in captures}
(out / "capture-observations.json").write_text(json.dumps(analysis, indent=2) + "\n")
if failure:
    raise failure
print("Capture observations written; review all rubric criteria separately", flush=True)
