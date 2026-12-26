#!/usr/bin/env python3
"""VRLT-013: live operator-managed Small-to-Resilient migration on AWS."""
import collections
import concurrent.futures
import csv
import gzip
import hashlib
import http.client
import json
import os
import shlex
import socket
import sqlite3
import ssl
import subprocess
import tempfile
import threading
import traceback
import time
import urllib.request
from pathlib import Path

from nabedra_container_apps import App, Cluster, Job, MachineScale, Route, Updates, aws

HERE = Path(__file__).parent.resolve()
OUT = Path(os.environ["RECORD_OUT"])
IPS = dict(zip(range(1, 9), os.environ["NCA_MACHINES"].split(), strict=True))
SMALL, VOTERS, WORKERS = 2, (3, 4, 5), (6, 7, 8)
NODES = (SMALL,) + VOTERS + WORKERS
PROD, TEST = "serving.vrlt013.test", "replacement.vrlt013.test"
PAIR_HOST = {n: f"without-m{n}.vrlt013.test" for n in WORKERS}
REGISTRY = "vrlt002-registry:5000"
HELPER = "sha256:26542596c7ac75578db4308185f1e5c58703f6550465fef873d8b8428bb45d1e"
SSM = "ssm.us-east-1.amazonaws.com"
OBS = []
AZ, INSTANCE, MID, API = {}, {}, {}, {}
LOCK = threading.Lock()
STOP = threading.Event()
PHASE = "small"
OWNER = None
IMAGE = None
SSL = None
DATA = None
LB_SOCKET = None


class CriterionError(Exception):
    pass


class CommandFailure(RuntimeError):
    def __init__(self, tool, code):
        self.tool = Path(str(tool)).name
        self.code = code
        super().__init__(self.tool, self.code)


def note(name, data, passed=None):
    row = {"at": time.time(), "check": name, "observed": data}
    if passed is not None:
        row["pass"] = bool(passed)
    with LOCK:
        OBS.append(row)
        (OUT / "observations.json").write_text(json.dumps(OBS, indent=2) + "\n")
    print("STEP" if passed is None else "PASS" if passed else "FAIL", name, json.dumps(data), flush=True)
    return passed


def require(name, data, condition):
    if not note(name, data, condition):
        raise CriterionError(name)


def run(*args, data=None, timeout=60, check=True):
    result = subprocess.run([str(x) for x in args], input=data, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise CommandFailure(args[0], result.returncode)
    return result


def remote(n, *args, data=None, timeout=60, check=True):
    return run("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", f"m{n}",
               shlex.join(str(a) for a in args), data=data, timeout=timeout, check=check)


def cli(n, *args, data=None):
    answer = remote(n, "sudo", "nca", "--context", "local", "--json", *args, data=data, timeout=180).stdout
    return json.loads(answer[answer.index("{"):])


def cloud(*args):
    return json.loads(run("aws", "--region", "us-east-1", "--output", "json", "ec2", *args).stdout)


def wait_for(test, seconds=120, every=1, description=None):
    end = time.monotonic() + seconds
    last_error = None
    while time.monotonic() < end:
        try:
            if answer := test():
                return answer
            last_error = None
        except Exception as error:
            last_error = type(error).__name__
        time.sleep(every)
    note("observation deadline", {"description": description, "seconds": seconds, "last_exception": last_error})
    raise TimeoutError("observation deadline")


def inventory():
    command = ('set -e; token=$(curl -fsS -X PUT -H "X-aws-ec2-metadata-token-ttl-seconds: 60" '
               'http://169.254.169.254/latest/api/token); curl -fsS -H "X-aws-ec2-metadata-token: $token" '
               'http://169.254.169.254/latest/dynamic/instance-identity/document')
    for node in range(1, 9):
        result = run("bash", "-c", command) if node == 1 else remote(node, "bash", "-c", command)
        INSTANCE[node] = json.loads(result.stdout)["instanceId"]
    rows = cloud("describe-instances", "--instance-ids", *INSTANCE.values())
    found = {i["InstanceId"]: i for r in rows["Reservations"] for i in r["Instances"]}
    marks, subnets, hosts = set(), set(), []
    valid = len(found) == 8
    for node, identity in INSTANCE.items():
        i = found[identity]
        tags = {t["Key"]: t["Value"] for t in i["Tags"]}
        marks.add(tags.get("run"))
        subnets.add(i["SubnetId"])
        AZ[node] = i["Placement"]["AvailabilityZone"]
        has_public = bool(i.get("PublicIpAddress") or any(v.get("Association", {}).get("PublicIp") for v in i["NetworkInterfaces"]))
        hosts.append({"host": f"m{node}", "zone": AZ[node], "type": i["InstanceType"], "public_ipv4": has_public})
        valid &= (i["PrivateIpAddress"] == IPS[node] and tags.get("record") == "VRLT-013"
                  and tags.get("nca-test") == "1" and i["State"]["Name"] == "running"
                  and has_public == (node not in WORKERS))
    valid &= len(marks) == 1 and None not in marks and len(subnets) == 3
    valid &= len({AZ[n] for n in VOTERS}) == 3 and {AZ[n] for n in VOTERS} == {AZ[n] for n in WORKERS}
    require("actual AWS fleet and private ingress machines", hosts, valid)
    return sorted(subnets)


def docker_registry_config():
    code = """
import json, sys
from pathlib import Path
hosts = Path('/etc/hosts')
hosts.write_text(hosts.read_text()+'\\n'+sys.argv[1]+' vrlt002-registry\\n')
config = Path('/etc/docker/daemon.json')
data = json.loads(config.read_text()) if config.exists() else {}
entries = data.setdefault('insecure-registries', [])
if sys.argv[2] not in entries: entries.append(sys.argv[2])
config.write_text(json.dumps(data))
"""
    run("sudo", "python3", "-", IPS[1], REGISTRY, data=code)
    run("sudo", "systemctl", "restart", "docker")
    def configure(n):
        remote(n, "sudo", "python3", "-", IPS[1], REGISTRY, data=code)
        remote(n, "sudo", "systemctl", "restart", "docker")
    with concurrent.futures.ThreadPoolExecutor() as pool:
        list(pool.map(configure, NODES))


def manifest(repository, reference):
    headers = {"Accept": ", ".join(("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"))}
    req = urllib.request.Request(f"http://{IPS[1]}:5000/v2/{repository}/manifests/{reference}", headers=headers)
    with urllib.request.urlopen(req, timeout=10) as response:
        digest = "sha256:" + hashlib.sha256(response.read()).hexdigest()
        if response.headers.get("Docker-Content-Digest") != digest:
            raise RuntimeError("actual registry manifest digest mismatch")
        return digest


def ensure_nft(work):
    missing = [n for n in NODES if remote(n, "sudo", "nft", "--version", check=False).returncode]
    for node in [n for n in missing if n not in WORKERS]:
        remote(node, "sudo", "apt-get", "install", "-y", "-qq", "nftables", timeout=180)
    for node in [n for n in missing if n in WORKERS]:
        cache = work / f"nft-m{node}"
        cache.mkdir()
        (cache / "status").write_text(remote(node, "cat", "/var/lib/dpkg/status").stdout)
        run("sudo", "apt-get", "-o", f"Dir::State::status={cache / 'status'}",
            "-o", f"Dir::Cache::archives={cache}", "-o", "Dir::Cache::pkgcache=",
            "-o", "Acquire::Retries=3", "--download-only", "--no-install-recommends", "install", "-y", "-q", "nftables", timeout=180)
        for package in cache.glob("*.deb"):
            run("scp", "-q", package, f"m{node}:/tmp/{package.name}")
        packages = [f"/tmp/{package.name}" for package in cache.glob("*.deb")]
        remote(node, "sudo", "dpkg", "-i", *packages, timeout=180)
    require("nftables ready on all NCA hosts", {"offline_installs": sum(n in WORKERS for n in missing)},
            all(remote(n, "sudo", "nft", "--version", check=False).returncode == 0 for n in NODES))


def prepare(work):
    global IMAGE
    ensure_nft(work)
    docker_registry_config()
    run("sudo", "docker", "run", "-d", "--name", "vrlt013-registry", "-p", f"{IPS[1]}:5000:5000", "registry:2.8.3", timeout=180)
    wait_for(lambda: urllib.request.urlopen(f"http://{IPS[1]}:5000/v2/", timeout=3).status == 200)
    run("python3", "docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/image/images.py", "push", f"{IPS[1]}:5000", timeout=480)
    require("registry serves exact inactive AWS responder manifest", {"digest": HELPER}, manifest("nca-aws", HELPER) == HELPER)
    run("sudo", "docker", "pull", "python:3.12-alpine", timeout=180)
    base = json.loads(run("sudo", "docker", "image", "inspect", "python:3.12-alpine").stdout)[0]["RepoDigests"][0]
    build = work / "image"
    build.mkdir()
    (build / "app.py").write_bytes((HERE / "app.py").read_bytes())
    (build / "Dockerfile").write_text(f"FROM {base}\nCOPY app.py /app.py\nENTRYPOINT [\"python3\", \"/app.py\"]\n")
    tag = REGISTRY + "/migration-app:trial"
    run("sudo", "docker", "build", "-t", tag, build, timeout=240)
    run("sudo", "docker", "push", tag, timeout=240)
    app_digest = manifest("migration-app", "trial")
    IMAGE = REGISTRY + "/migration-app@" + app_digest
    require("pinned app manifest exists by digest", {"digest": app_digest, "base_digest": base.split("@")[-1]},
            manifest("migration-app", app_digest) == app_digest)

    def install(n):
        run("scp", "-q", os.environ["NCA_BIN_zoneproduct"], f"m{n}:/tmp/vrlt013-nca", timeout=180)
        remote(n, "sudo", "install", "-m", "755", "/tmp/vrlt013-nca", "/usr/local/bin/nca")
        remote(n, "sudo", "docker", "pull", IMAGE, timeout=180)
        image = json.loads(remote(n, "sudo", "docker", "image", "inspect", IMAGE).stdout)[0]
        return remote(n, "sha256sum", "/usr/local/bin/nca").stdout.split()[0], IMAGE in image["RepoDigests"]

    with concurrent.futures.ThreadPoolExecutor() as pool:
        hashes = list(pool.map(install, NODES))
    expected = (OUT / "binary.sha256").read_text().strip()
    require("identical product binary and actual pinned image on every NCA host", {"hosts": len(hashes)},
            all(h == expected and pin for h, pin in hashes))


def certificates(work):
    global SSL
    ca, ca_key = work / "ca.pem", work / "ca.key"
    key, cert, csr, ext = (work / f"app.{kind}" for kind in ("key", "crt", "csr", "ext"))
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=VRLT013 Test CA",
        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign", "-out", ca, "-keyout", ca_key)
    names = ",".join("DNS:" + host for host in (PROD, TEST, *PAIR_HOST.values()))
    ext.write_text(f"basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName={names}\n")
    run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={PROD}", "-keyout", key, "-out", csr)
    run("openssl", "x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key, "-CAcreateserial", "-days", "2", "-extfile", ext, "-out", cert)
    SSL = ssl.create_default_context(cafile=str(ca))


def app(name, path, *, scale=1, routes=(), stamp="fixed", requires=None):
    return App(name, image=IMAGE, command=["python3", "/app.py"],
               env={"MIGRATION_PATH": path, "DATA_ENDPOINT": f"http://{IPS[1]}:18080", "STAMP": stamp},
               port=8080, health="/ready", routes=[Route(host, https=True) for host in routes],
               scale=scale, requires=requires or {}, reserved_cpu=.1, max_cpu=.5,
               reserved_memory="64Mi", max_memory="128Mi", stop_timeout="1s")


def cluster(path):
    endpoint, key = API[path]
    return Cluster(endpoint, api_key=key, timeout=15)


def setup(node, path, work):
    c = cli(node, "setup", "--name", "vrlt013-" + path, "--advertise", f"{IPS[node]}:7400",
            "--pod-cidr", "100.64.0.0/11" if path == "small" else "100.96.0.0/11")
    API[path] = (f"https://{IPS[node]}:7400", c["api_key"])
    MID[node] = cli(node, "status")["local"]["machine"]
    with cluster(path) as client:
        client.deploy(Updates(automatic=False))
        client.certificates.add(work / "app.crt", work / "app.key", work / "ca.pem")


def join(node):
    primary = VOTERS[0]
    role = "controller" if node in VOTERS else "worker"
    invitation = cli(primary, "machine", "invite", "--role", role, "--max-uses", "1", "--expires-in", "5m")["value"]
    ingress = ["--ingress", "--ingress-ready", f"{IPS[node]}:7401"] if node in WORKERS else []
    cli(node, "join", "--peer", f"{IPS[primary]}:7400", "--advertise", f"{IPS[node]}:7400", "--token-stdin", *ingress, data=invitation + "\n")
    MID[node] = cli(node, "status")["local"]["machine"]


# Status text can include addresses, machine IDs and image names. Record only
# categories drawn from our static vocabulary, along with counts and wire states.
def reason_flags(message):
    value = (message or "").lower()
    return [word for word in ("architecture", "capacity", "certificate", "container", "cpu",
                             "deadline", "docker", "exit", "failed", "health", "image",
                             "memory", "network", "pending", "placement", "pull",
                             "quota", "readiness", "ready", "liveness", "restart", "running", "scheduled",
                             "start", "timeout", "unavailable") if word in value]


def app_status(status):
    return {"state": status.state, "desired": status.desired_pods, "ready": status.ready_pods,
            "running": status.running_pods, "pending": status.pending_pods,
            "reason": reason_flags(status.reason), "message": reason_flags(status.message)}


def http_status(node, url):
    answer = remote(node, "curl", "--noproxy", "*", "-sS", "--max-time", "5",
                    "--output", "/dev/null", "--write-out", "%{http_code}", url, check=False)
    return {"exit": answer.returncode, "http": answer.stdout if answer.stdout.isdigit() else "000"}


def owner_path_checks():
    # The same immutable image, on each host's normal Docker bridge, must be able
    # to read the independently running owner. Real NCA pods and HTTPS are checked
    # separately because their network and routing differ from this preflight.
    code = ("import json,sys,urllib.request; "
            "response=json.load(urllib.request.urlopen(sys.argv[1],timeout=5)); "
            "assert response['seed']=='original-0' and bool(response['owner'])")
    def probe(n):
        url = f"http://{IPS[1]}:18080/health"
        host = http_status(n, url)
        result = remote(n, "sudo", "docker", "run", "--rm", "--entrypoint", "python3",
                        IMAGE, "-c", code, url, timeout=30, check=False)
        return f"m{n}", {"host": host, "pinned_image_owner_read_exit": result.returncode}
    with concurrent.futures.ThreadPoolExecutor() as pool:
        probes = dict(pool.map(probe, NODES))
    note("host and pinned-image writer preflight", probes)
    require("writer reachable from the fixture hosts and pinned image", probes,
            all(p["host"]["http"] == "200" and p["pinned_image_owner_read_exit"] == 0 for p in probes.values()))


def rollout_diagnostics(c, spec, deployment):
    observed = {}
    if deployment is not None:
        try:
            s = deployment.status()
            observed["deployment"] = {"state": s.state, "reason": reason_flags(s.message),
                                      "targets": [app_status(a) for a in s.apps]}
        except Exception as error:
            observed["deployment_query_error"] = type(error).__name__
    try:
        observed["app"] = app_status(c.apps.status(spec.id))
    except Exception as error:
        observed["app_query_error"] = type(error).__name__
    try:
        observed["pods"] = []
        for pod in c.apps.pods(spec.id):
            node = next((n for n, mid in MID.items() if mid == pod.machine_id), None)
            item = {"host": f"m{node}" if node else None, "state": pod.state, "ready": pod.ready,
                    "image_matches_pin": pod.image == IMAGE, "reason": reason_flags(pod.message)}
            if node and pod.addresses:
                item["local_readiness"] = http_status(node, f"http://{pod.addresses[0]}:8080/ready?probe=ready")
                item["local_liveness"] = http_status(node, f"http://{pod.addresses[0]}:8080/ready?probe=live")
                item["local_writer_health"] = http_status(node, f"http://{pod.addresses[0]}:8080/health")
                item["host_writer_health"] = http_status(node, f"http://{IPS[1]}:18080/health")
            observed["pods"].append(item)
    except Exception as error:
        observed["pod_query_error"] = type(error).__name__
    note("rollout diagnostics", observed)


def ready(c, spec):
    deployment = None
    try:
        deployment = c.deploy(spec)
        result = deployment.wait_ready(timeout="180s")
        return result.state.lower() == "ready"
    except Exception:
        rollout_diagnostics(c, spec, deployment)
        raise


def start_owner(work):
    global OWNER, DATA
    DATA = work / "persistent"
    DATA.mkdir(mode=0o700)
    process = subprocess.Popen(["python3", str(HERE / "owner.py"), IPS[1], str(DATA)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    def health():
        with urllib.request.urlopen(f"http://{IPS[1]}:18080/health", timeout=3) as response:
            return json.load(response)
    first = wait_for(health)
    OWNER = first["owner"]
    # The second real server must fail before it can acquire write authority.
    conflict = run("python3", HERE / "owner.py", IPS[1], DATA, check=False, timeout=5).returncode
    require("persistent writer on m1 holds exclusive process lock", {"second_writer_exit": conflict, "seed": first["seed"], "process_alive": process.poll() is None},
            conflict == 73 and process.poll() is None and first["seed"] == "original-0")
    return process


def start_lb(work):
    global LB_SOCKET
    run("sudo", "apt-get", "-qq", "update", timeout=180)
    run("sudo", "env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", "-qq", "haproxy", timeout=180)
    LB_SOCKET = work / "haproxy.sock"
    conf = work / "haproxy.cfg"
    lines = ["global", "  maxconn 1024", f"  stats socket {LB_SOCKET} mode 666 level admin",
             "defaults", "  mode tcp", "  timeout connect 3s", "  timeout client 30s", "  timeout server 30s",
             "frontend serving", "  bind 127.0.0.1:443", "  default_backend production",
             "frontend verification", "  bind 127.0.0.2:443", "  default_backend replacement",
             "frontend approved_ssm_only", f"  bind {IPS[1]}:443", "  default_backend ssm_endpoint",
             "backend ssm_endpoint", f"  server aws {SSM}:443",
             "backend production", "  balance roundrobin", "  option httpchk",
             f"  http-check send meth GET uri /health ver HTTP/1.1 hdr Host {PROD}"]
    def target(node, weight, domain):
        return (f"  server m{node} {IPS[node]}:443 weight {weight} check check-ssl check-sni {domain} "
                f"verify required ca-file {work / 'ca.pem'} verifyhost {domain} inter 500ms fall 2 rise 2")
    lines.append(target(SMALL, 3, PROD))
    lines.extend(target(n, 0, PROD) for n in WORKERS)
    lines.extend(("backend replacement", "  balance roundrobin", "  option httpchk",
                  f"  http-check send meth GET uri /health ver HTTP/1.1 hdr Host {TEST}"))
    lines.extend(target(n, 1, TEST) for n in WORKERS)
    conf.write_text("\n".join(lines) + "\n")
    run("sudo", "haproxy", "-c", "-f", conf)
    note("HAProxy config parsed", {"production_tls_passthrough": True, "replacement_tls_passthrough": True, "fixed_ssm_tls_passthrough": True})
    run("sudo", "haproxy", "-D", "-f", conf, "-p", work / "haproxy.pid")
    wait_for(lambda: LB_SOCKET.exists())


def lb(command):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(4)
        conn.connect(str(LB_SOCKET))
        conn.sendall((command + "\n").encode())
        conn.shutdown(socket.SHUT_WR)
        chunks = []
        while data := conn.recv(65536):
            chunks.append(data)
    return b"".join(chunks).decode()


def stats(backend="production"):
    rows = csv.DictReader(lb("show stat").removeprefix("# ").splitlines())
    return {r["svname"]: {"weight": int(r["weight"]), "state": r["status"], "active": int(r["scur"]), "total": int(r["stot"])}
            for r in rows if r["pxname"] == backend and r["svname"].startswith("m")}


def set_weight(backend, node, weight):
    result = lb(f"set weight {backend}/m{node} {weight}")
    if result.strip():
        raise RuntimeError("HAProxy refused weight update")


def map_ssm(node):
    remote(node, "sudo", "tee", "-a", "/etc/hosts", data=f"{IPS[1]} {SSM}\n")


def fault_ssm(node):
    # The approved SSM endpoint is the fixed private TCP relay on m1:443.
    # Reject only traffic to that endpoint on the chosen private worker.
    # Leave DNS, ingress traffic, the registry and the data owner alone.
    resolved = remote(node, "getent", "ahostsv4", SSM).stdout.splitlines()
    require("fault target resolves to the approved private SSM relay", {"host": f"m{node}"},
            bool(resolved) and all(line.split()[0] == IPS[1] for line in resolved))
    table = "vrlt013_ssm_fault"
    if remote(node, "sudo", "nft", "list", "table", "inet", table, check=False).returncode == 0:
        raise RuntimeError("unexpected existing fixture fault table")
    rules = (f"add table inet {table}\n"
             f"add chain inet {table} output {{ type filter hook output priority -5; policy accept; }}\n"
             f"add rule inet {table} output ip daddr {IPS[1]} tcp dport 443 counter reject with tcp reset\n")
    remote(node, "sudo", "nft", "-f", "-", data=rules)
    note("approved SSM dependency fault installed", {"host": f"m{node}", "only_fixed_relay_tls": True})


def fault_hits(node):
    result = remote(node, "sudo", "nft", "-j", "list", "chain", "inet", "vrlt013_ssm_fault", "output")
    rules = [item["rule"] for item in json.loads(result.stdout)["nftables"] if "rule" in item]
    return sum(expr["counter"]["packets"] for rule in rules for expr in rule["expr"] if "counter" in expr)


def clear_ssm_fault(node):
    remote(node, "sudo", "nft", "delete", "table", "inet", "vrlt013_ssm_fault")
    note("approved SSM dependency fault removed", {"host": f"m{node}"})


def https(host=PROD, path="/health", address=None, *, hold=False):
    # Fixed local DNS overrides for the two TCP listeners. TLS SNI,
    # hostname verification and the HTTP Host field use the real test name.
    addr = address or ("127.0.0.1" if host == PROD else "127.0.0.2")
    conn = socket.create_connection((addr, 443), timeout=5)
    tls, reply = None, None
    keep_open = False
    try:
        tls = SSL.wrap_socket(conn, server_hostname=host)
        tls.settimeout(15 if hold else 8)
        tls.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
        reply = http.client.HTTPResponse(tls)
        reply.begin()
        if hold:
            keep_open = True
            return tls, reply
        if reply.status != 200:
            return {}
        return json.loads(reply.read())
    finally:
        if not keep_open:
            if reply is not None:
                reply.close()
            (tls if tls is not None else conn).close()


def health(path, host=PROD, address=None, *, stamp="fixed"):
    response = https(host, address=address)
    return (response.get("path") == path and response.get("stamp") == stamp
            and response.get("owner") == OWNER and response.get("seed") == "original-0")


def ssm_probe(node):
    answer = remote(node, "curl", "--noproxy", "*", "-sS", "--max-time", "8", "--output", "/dev/null", "--write-out", "%{http_code}",
                    "https://" + SSM + "/", timeout=12, check=False)
    return {"curl_exit": answer.returncode, "http_status": answer.stdout if answer.stdout.isdigit() else "000"}


def probe_worker(node):
    ssm = ssm_probe(node)
    readiness = run("curl", "-fsS", "--max-time", "4", f"http://{IPS[node]}:7401/ready", check=False).returncode == 0
    try:
        direct = health("resilient", TEST, IPS[node])
    except (OSError, ValueError, http.client.HTTPException):
        direct = False
    return {"zone": AZ[node], "ingress_ready": readiness, "direct_https": direct,
            "ssm_tls": ssm["curl_exit"] == 0 and ssm["http_status"][0] in "234", **ssm}


def owner_snapshot():
    with sqlite3.connect(f"file:{DATA / 'records.sqlite'}?mode=ro", uri=True) as db:
        authority = db.execute("SELECT owner FROM authority").fetchall()
        owners = db.execute("SELECT DISTINCT owner FROM writes").fetchall()
        seeds = db.execute("SELECT key, value FROM writes WHERE path='seed' ORDER BY key").fetchall()
        count = db.execute("SELECT COUNT(*) FROM writes").fetchone()[0]
    return {"authorities": len(authority), "distinct_write_owners": len(owners), "owner_same": authority == owners == [(OWNER,)],
            "original_records_present": seeds == [(f"seed-{n}", f"original-{n}") for n in range(10)], "rows": count}


def request_load():
    rows = []
    start = time.monotonic()
    def one(n, due, phase):
        began = time.monotonic()
        result = {"number": n, "phase": phase, "at_s": round(began - start, 3), "lag_s": round(began - due, 3)}
        try:
            response = https(path=f"/record/{n}")
            result["path"] = response.get("path")
            result["ok"] = (response.get("owner") == OWNER and response.get("stamp") == "fixed"
                            and response.get("key") == str(n)
                            and response.get("value") == f"record-{n}" and result["path"] in ("small", "resilient"))
        except Exception as exc:
            result.update(ok=False, error=type(exc).__name__)
        result["elapsed_s"] = round(time.monotonic() - began, 3)
        rows.append(result)
    n = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=60) as pool:
        while not STOP.wait(max(0, start + n / 10 - time.monotonic())):
            pool.submit(one, n, start + n / 10, PHASE)
            n += 1
    rows.sort(key=lambda r: r["number"])
    with gzip.open(OUT / "requests.jsonl.gz", "wt") as output:
        for row in rows:
            output.write(json.dumps(row, separators=(",", ":")) + "\n")
    require("every scheduled HTTPS write accounted for", {"scheduled": n, "results": len(rows)}, len(rows) == n)
    return rows


def deploy_load():
    rows = []
    start = time.monotonic()
    def one(n, due, phase, path):
        began = time.monotonic()
        row = {"number": n, "phase": phase, "path": path, "at_s": round(began - start, 3), "lag_s": round(began - due, 3)}
        try:
            with cluster(path) as c:
                deployment = c.deploy(app(f"copy-{n % 24}", path, stamp=str(n)))
                row["committed"] = True
                row["state"] = deployment.wait_ready(timeout="100s").state
                row["ok"] = row["state"].lower() == "ready"
        except Exception as exc:
            row.update(ok=False, error=type(exc).__name__)
            if hasattr(exc, "targets"):
                row["targets"] = [app_status(status) for status in exc.targets]
                row["state"] = exc.state
        row["elapsed_s"] = round(time.monotonic() - began, 3)
        rows.append(row)
    n = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
        while not STOP.wait(max(0, start + 5 * n - time.monotonic())):
            phase = PHASE
            path = "small" if phase in ("small", "building", "negative", "verifying") else "resilient"
            if phase.startswith("shift") and n % 2 == 0:
                path = "small"
            pool.submit(one, n, start + 5 * n, phase, path)
            n += 1
    rows.sort(key=lambda r: r["number"])
    (OUT / "deployments.json").write_text(json.dumps(rows, indent=2) + "\n")
    require("every scheduled deploy accounted for", {"scheduled": n, "results": len(rows)}, len(rows) == n)
    return rows


def placement(c, name="web"):
    pods = [p for p in c.apps.pods(name) if p.ready]
    locations = {MID[n]: n for n in WORKERS}
    return {"ready_zones": sorted(AZ[locations[p.machine_id]] for p in pods if p.machine_id in locations),
            "all_pinned": bool(pods) and all(p.image == IMAGE for p in pods), "ready": len(pods)}


def scale_view(c):
    value = c._transport.request("GET", "/v3/machine-scale")
    return {"zones": value.get("zones"), "impaired": value.get("impaired_zones"), "spread": value.get("spread"),
            "votes": value.get("votes"), "web": value.get("apps", {}).get("web"), "workers": value.get("workers")}


def verify_peers(c, small_id):
    rows = {m.id: m for m in c.machines.list()}
    status = c.status()
    observed = []
    valid = len(rows) == 6 and status.id != small_id and status.quorum_available and set(status.voter_ids) == {MID[n] for n in VOTERS}
    for node in VOTERS + WORKERS:
        m = rows[MID[node]]
        expected = "controller" if node in VOTERS else "worker"
        same = m.zone == AZ[node] and m.instance_id == INSTANCE[node] and m.cloud == "aws"
        observed.append({"host": f"m{node}", "zone": m.zone, "role": m.role, "voter": m.id in status.voter_ids,
                         "ingress": m.ingress, "active": m.state == "active", "matches_aws_identity": same})
        valid &= same and m.role == expected and m.state == "active" and (node not in WORKERS or m.ingress)
    require("distinct resilient cluster and three real voting controllers and ingress workers", observed, valid)


def placed_on(c, name, nodes):
    view = placement(c, name)
    if view["ready_zones"] == sorted(AZ[n] for n in nodes) and view["ready"] == len(nodes) and view["all_pinned"]:
        return view


def capacity(c):
    """Each pair gets a fresh deployment. A rollout of web must preserve its existing healthy zones."""
    for excluded, host in PAIR_HOST.items():
        pair = [n for n in WORKERS if n != excluded]
        name = f"without-m{excluded}"
        spec = app(name, "resilient", scale=2, routes=(host,), stamp=name, requires={name: "yes"})
        require("pair workload deployed", {"app": name, "host": host, "digest": IMAGE.split("@")[-1]}, ready(c, spec))
        placed = wait_for(lambda: placed_on(c, name, pair), 150, description=f"{name} pinned pair placement")
        # Give route publication time to reach both ingress machines before
        # opening the measured interval. These direct probes bypass HAProxy.
        wait_for(lambda: all(health("resilient", host, IPS[n], stamp=name) for n in pair),
                 90, description=f"{name} direct HTTPS on both ingress workers")
        set_weight("replacement", excluded, 0)
        try:
            def active_pair():
                view = stats("replacement")
                if view[f"m{excluded}"]["weight"] == 0 and all(
                    view[f"m{n}"]["state"].startswith("UP") and view[f"m{n}"]["weight"] == 1 for n in pair
                ):
                    return view

            before = wait_for(active_pair, 30, description=f"{name} test ingress weights")

            def one():
                began = time.monotonic()
                try:
                    return began, health("resilient", host, stamp=name)
                except Exception:
                    return began, False

            with concurrent.futures.ThreadPoolExecutor(max_workers=30) as pool:
                futures = []
                start = time.monotonic()
                for i in range(100):
                    time.sleep(max(0, start + i / 10 - time.monotonic()))
                    futures.append(pool.submit(one))
                times, outcomes = zip(*(f.result() for f in futures))
            after = stats("replacement")
        finally:
            set_weight("replacement", excluded, 1)
        sessions = {m: after[m]["total"] - row["total"] for m, row in before.items()}
        primary = placed_on(c, "web", WORKERS)
        still_placed = placed_on(c, name, pair) == placed
        primary_https = health("resilient", TEST)
        require("two actual zones carry the 10 GET/s peak", {
            "app": name, "host": host, "excluded": f"m{excluded}", "placement": placed,
            "successful_matching_stamp_and_owner": sum(outcomes), "scheduled": len(times),
            "dispatch_span_s": round(max(times) - min(times), 4),
            "max_dispatch_lag_s": round(max(t - start - i / 10 for i, t in enumerate(times)), 4),
            "ingress_sessions": sessions, "excluded_ingress_weight": after[f"m{excluded}"]["weight"],
            "primary": primary, "primary_https": primary_https, "pair_still_placed": still_placed},
            all(outcomes) and sum(sessions.values()) == 100 and sessions[f"m{excluded}"] == 0
            and all(sessions[f"m{n}"] > 0 for n in pair) and after[f"m{excluded}"]["weight"] == 0
            and primary is not None and still_placed and primary_https)


def resilient(work, subnets, small_id):
    global PHASE
    PHASE = "building"
    setup(VOTERS[0], "resilient", work)
    for node in VOTERS[1:] + WORKERS:
        join(node)
    with cluster("resilient") as c:
        wait_for(lambda: len(c.machines.list()) == 6 and all(m.state == "active" for m in c.machines.list()) and len(c.status().voter_ids) == 3, 180)
        verify_peers(c, small_id)
        helper = aws.Machines("m7i.large", subnets=subnets, private=True).to_dict()
        helper["on"] = ["capacity.needed"]
        c.deploy(MachineScale(min=3, max=3, zones=sorted({AZ[n] for n in WORKERS})), Job.from_dict(helper)).wait_ready(timeout="120s")
        for node in WORKERS:
            c.machines.label(MID[node], {f"without-m{excluded}": "yes" for excluded in WORKERS if node != excluded})
        wait_for(lambda: not scale_view(c)["impaired"], 120, description="initial healthy zones before web placement")
        require("candidate deploy with same image", {"digest": IMAGE.split("@")[-1]},
                ready(c, app("web", "resilient", scale=3, routes=(PROD, TEST))))
        try:
            wait_for(lambda: health("resilient", TEST), 120, description="replacement HTTPS on original writer")
            wait_for(lambda: all(stats("replacement")[f"m{n}"]["state"].startswith("UP") for n in WORKERS), 30,
                     description="all replacement HAProxy backends ready")
            wait_for(lambda: not scale_view(c)["impaired"], 100, description="all three AWS egress zones healthy")
            initial_web = wait_for(lambda: placed_on(c, "web", WORKERS), 150, description="initial three-zone web")
            note("primary before failed verification", initial_web)
        except Exception:
            rollout_diagnostics(c, app("web", "resilient", scale=3, routes=(PROD, TEST)), None)
            note("replacement ingress diagnostics", {f"m{n}": probe_worker(n) for n in WORKERS})
            note("replacement ingress and zone state", {"weights": stats("replacement"), "zone_policy": scale_view(c)})
            raise
        # The chosen worker loses its only approved SSM TLS path. Wait for
        # fresh dependency probes and the product's zone policy to agree
        # before judging verification. Neither DNS expiry nor an old
        # healthy probe can determine this negative control.
        PHASE = "negative"
        faulted = WORKERS[-1]
        negative_before = owner_snapshot()
        weights_before = stats()
        fault_ssm(faulted)
        try:
            def failed_verification():
                probes = {f"m{node}": probe_worker(node) for node in WORKERS}
                policy = scale_view(c)
                note("replacement dependency fault sample", {"probes": probes, "zone_policy": policy})
                survivors_ready = all(probes[f"m{n}"]["ingress_ready"] and probes[f"m{n}"]["direct_https"]
                                      and probes[f"m{n}"]["ssm_tls"] for n in WORKERS[:-1])
                if not probes[f"m{faulted}"]["ssm_tls"] and survivors_ready and policy["impaired"] == [AZ[faulted]]:
                    return probes, policy
                return None

            probes, negative_policy = wait_for(failed_verification, 120, every=5,
                                              description="fresh failed SSM dependency and matching impaired zone")
            verified = not negative_policy["impaired"] and all(
                p["ingress_ready"] and p["direct_https"] and p["ssm_tls"] for p in probes.values())
            old = health("small")
            time.sleep(10)
            # Sample again at the end of the rejection window while the
            # targeted fault remains installed.
            final_negative = failed_verification()
            rejected_packets = fault_hits(faulted)
            negative_after = owner_snapshot()
            view = stats()
            require("failed replacement verification precedes any traffic change",
                    {"probes": probes, "verification_passed": verified, "production_health": old,
                     "weights_before": weights_before, "weights": view, "zone_policy": negative_policy,
                     "fault_still_observed": final_negative is not None, "fault_rejected_packets": rejected_packets,
                     "data_before": negative_before,
                     "data_after": negative_after},
                    not verified and final_negative is not None and rejected_packets > 0 and old and health("small")
                    and view["m2"]["weight"] == weights_before["m2"]["weight"] > 0
                    and all(view[f"m{n}"]["weight"] == weights_before[f"m{n}"]["weight"] == 0
                            and view[f"m{n}"]["total"] == weights_before[f"m{n}"]["total"] == 0 for n in WORKERS)
                    and negative_after["rows"] > negative_before["rows"]
                    and all(x["owner_same"] and x["original_records_present"] for x in (negative_before, negative_after)))
        finally:
            clear_ssm_fault(faulted)
        PHASE = "verifying"

        def restored_probes():
            probes = {f"m{node}": probe_worker(node) for node in WORKERS}
            policy = scale_view(c)
            note("replacement dependency restoration probe", {"probes": probes, "zone_policy": policy})
            if not policy["impaired"] and all(p["ingress_ready"] and p["direct_https"] and p["ssm_tls"] for p in probes.values()):
                return probes, policy
            return None

        probes, policy = wait_for(restored_probes, 120, every=5,
                                 description="fresh replacement TLS, ingress and writer after restoring SSM")
        require("approved real SSM TLS and HTTPS on every private ingress",
                {"probes": probes, "zone_policy": policy},
                not policy["impaired"] and all(p["ingress_ready"] and p["direct_https"] and p["ssm_tls"] for p in probes.values()))
        restored = wait_for(lambda: placed_on(c, "web", WORKERS), 150, description="primary rebalance after fault")
        note("primary restored before independent pair tests", restored)
        capacity(c)
        zones = sorted({AZ[n] for n in WORKERS})
        expected = wait_for(lambda: placed_on(c, "web", WORKERS), 150, description="web still on three zones")
        zone_status = wait_for(lambda: s if (s := scale_view(c))["spread"] == "covered" and s["votes"] == {"available": 3, "total": 3} else None, 90)
        weights = stats()
        data = owner_snapshot()
        serving = {"small": health("small"), "replacement": health("resilient", TEST)}
        direct = {f"m{n}": health("resilient", PROD, IPS[n]) for n in WORKERS}
        require("verified both paths before traffic shift", {"placement": expected, "zone_policy": zone_status,
                "data": data, "weights": weights, "https": serving, "production_host_on_workers": direct},
                all(serving.values()) and all(direct.values()) and zone_status["zones"] == zones and zone_status["workers"] == 3
                and not zone_status["impaired"] and data["owner_same"] and data["original_records_present"]
                and weights["m2"]["weight"] > 0 and all(weights[f"m{n}"]["weight"] == weights[f"m{n}"]["total"] == 0
                                                        for n in WORKERS))


def shift():
    global PHASE
    for label, small_weight in (("shift-25", 9), ("shift-50", 3), ("shift-75", 1)):
        PHASE = label
        set_weight("production", SMALL, small_weight)
        for node in WORKERS:
            set_weight("production", node, 1)
        view = stats()
        require("traffic manager " + label, view, view["m2"]["weight"] == small_weight
                and all(view[f"m{n}"]["weight"] == 1 and view[f"m{n}"]["state"].startswith("UP") for n in WORKERS))
        time.sleep(20)
        after = stats()
        sessions = {m: after[m]["total"] - row["total"] for m, row in view.items()}
        require("served production traffic " + label, {"sessions": sessions}, all(n > 0 for n in sessions.values()))
    # Open a real long HTTPS response routed to Small. Leave it in flight while the traffic
    # manager drains that backend. All extra probes must complete successfully as well.
    held = []
    sampled = collections.Counter()
    def consume(responses):
        for tls, reply, origin in responses:
            try:
                value = json.loads(reply.read())
                if (value.get("owner") != OWNER or value.get("path") != origin or value.get("stamp") != "fixed"
                        or value.get("seed") != "original-0"):
                    raise CriterionError("long HTTPS response changed owner or route")
            finally:
                reply.close()
                tls.close()

    for _ in range(3):
        # A concurrent batch covers the equal-weight backends without periodic sampling of the
        # same backend. The normal 10 GET/s stream continues across these additional probes.
        responses = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            candidates = [pool.submit(https, path="/hold", hold=True) for _ in range(12)]
            for future in concurrent.futures.as_completed(candidates):
                tls, reply = future.result()
                origin = reply.getheader("X-Migration-Path")
                if reply.status != 200 or origin not in ("small", "resilient"):
                    tls.close()
                    raise CriterionError("long HTTPS response failed")
                sampled[origin] += 1
                responses.append((tls, reply, origin))
        if any(origin == "small" for _, _, origin in responses):
            held = responses
            break
        consume(responses)
    if not held:
        raise CriterionError("old connection could not be observed before drain")
    before = stats()
    # `drain` disables new balancing decisions but permits existing TCP sessions to finish.
    if lb("set server production/m2 state drain").strip():
        raise RuntimeError("HAProxy refused drain")
    set_weight("production", SMALL, 0)
    PHASE = "drain"
    during = stats()
    draining = time.monotonic()
    consume(held)
    completion_s = time.monotonic() - draining
    after = wait_for(lambda: s if (s := stats())["m2"]["active"] == 0 else None, 30)
    require("drain lets existing old HTTPS response finish", {"long_probes": dict(sampled), "before": before, "during": during, "after": after,
            "all_held_responses_completed_with_original_owner": True, "completion_after_drain_s": round(completion_s, 3)},
            before["m2"]["active"] > 0 and during["m2"]["active"] > 0 and during["m2"]["weight"] == 0
            and after["m2"]["active"] == 0 and sampled["small"] > 0)
    PHASE = "replacement-only"
    time.sleep(30)
    final = stats()
    new_healthy = health("resilient")
    old_healthy = health("small", address=IPS[SMALL])
    require("rollback window retains old cluster, routes new only", {"before": after, "after": final,
            "new_healthy": new_healthy, "old_still_healthy_direct": old_healthy},
            final["m2"]["total"] == after["m2"]["total"] and final["m2"]["active"] == 0 and new_healthy and old_healthy)


def final_data(requests):
    snapshot = owner_snapshot()
    with sqlite3.connect(f"file:{DATA / 'records.sqlite'}?mode=ro", uri=True) as db:
        authority = db.execute("SELECT owner, started FROM authority").fetchall()
        rows = db.execute("SELECT key, value, path, owner FROM writes ORDER BY key").fetchall()
        with sqlite3.connect(DATA / "backup.sqlite") as backup:
            db.backup(backup)
    with sqlite3.connect(f"file:{DATA / 'backup.sqlite'}?mode=ro", uri=True) as backup:
        authority_matches = authority == backup.execute("SELECT owner, started FROM authority").fetchall()
        integrity = backup.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        restored = backup.execute("SELECT key, value, path, owner FROM writes ORDER BY key").fetchall()
    actual = {key: (value, path) for key, value, path, _ in rows}
    expected = {str(r["number"]): (f"record-{r['number']}", r["path"]) for r in requests if r["ok"]}
    expected.update({f"seed-{i}": (f"original-{i}", "seed") for i in range(10)})
    digest = hashlib.sha256(json.dumps(sorted(actual.items()), separators=(",", ":")).encode()).hexdigest()
    require("durable data and backup contain every observed write with one original authority", {**snapshot, "expected_rows": len(expected),
            "contents_sha256": digest, "backup_matches": rows == restored, "authority_matches": authority_matches,
            "backup_integrity": integrity, "writes_by_path": dict(collections.Counter(v[1] for v in actual.values()))},
            snapshot["owner_same"] and snapshot["original_records_present"] and actual == expected
            and rows == restored and authority_matches and integrity and all(owner == OWNER for _, _, _, owner in rows))


def summaries(requests, deploys):
    def cadence(rows):
        times = sorted(r["at_s"] for r in rows)
        intervals = [b - a for a, b in zip(times, times[1:])]
        elapsed = times[-1] - times[0] if len(times) > 1 else 0
        return {"dispatch_elapsed_s": round(elapsed, 3), "actual_dispatches_per_s": round((len(times) - 1) / elapsed, 5) if elapsed else None,
                "max_actual_dispatch_interval_s": round(max(intervals), 3) if intervals else None,
                "max_dispatch_lag_s": max((r["lag_s"] for r in rows), default=0)}

    def counts(rows):
        result = collections.defaultdict(collections.Counter)
        for row in rows:
            result[row["phase"]][row.get("path", "missing") if row["ok"] else "failed"] += 1
        return {phase: dict(counter) for phase, counter in result.items()}
    traffic = counts(requests)
    deployments = counts(deploys)
    complete_requests = [r["number"] for r in requests] == list(range(len(requests)))
    complete_deploys = [r["number"] for r in deploys] == list(range(len(deploys)))
    require("uninterrupted 10 GET/s stream through build, rejected verification, shift, and drain",
            {"scheduled": len(requests), "contiguous_dispatches": complete_requests, "phases": traffic,
            "failed": sum(not r["ok"] for r in requests), **cadence(requests),
            "max_latency_s": max((r["elapsed_s"] for r in requests), default=0)},
            complete_requests and all(r["ok"] for r in requests) and bool(requests) and all(traffic.get(p, {}).get("small", 0) > 0 for p in ("building", "negative", "verifying"))
            and all(traffic.get(p, {}).get("small", 0) > 0 and traffic.get(p, {}).get("resilient", 0) > 0 for p in ("shift-25", "shift-50", "shift-75"))
            and traffic.get("drain", {}).get("resilient", 0) > 0 and traffic.get("replacement-only", {}).get("resilient", 0) > 0
            and not traffic.get("replacement-only", {}).get("small", 0))
    require("deploy every five seconds during migration, every deploy Ready", {"scheduled": len(deploys), "contiguous_dispatches": complete_deploys, "phases": deployments,
            "failed": sum(not r["ok"] for r in deploys), **cadence(deploys),
            "max_ready_s": max((r["elapsed_s"] for r in deploys), default=0)},
            complete_deploys and bool(deploys) and all(r["ok"] and r.get("committed") for r in deploys) and deployments.get("building", {}).get("small", 0) > 0
            and deployments.get("negative", {}).get("small", 0) > 0 and deployments.get("replacement-only", {}).get("resilient", 0) > 0
            and deployments.get("drain", {}).get("resilient", 0) > 0
            and all(deployments.get(p, {}).get("small", 0) > 0 and deployments.get(p, {}).get("resilient", 0) > 0
                    for p in ("shift-25", "shift-50", "shift-75")))


def main():
    with tempfile.TemporaryDirectory(prefix="vrlt013-") as temp:
        work = Path(temp)
        subnets = inventory()
        prepare(work)
        certificates(work)
        owner = start_owner(work)
        try:
            owner_path_checks()
            start_lb(work)
            for node in WORKERS:
                map_ssm(node)
            setup(SMALL, "small", work)
            with cluster("small") as c:
                initial = wait_for(lambda: v if (v := c.status()).quorum_available else None, 90)
                machines = wait_for(lambda: rows if len(rows := c.machines.list()) == 1 and rows[0].instance_id == INSTANCE[SMALL] else None, 90)
                require("initial Small combined NCA machine", {"machines": len(machines), "voters": len(initial.voter_ids),
                        "actual_instance_match": len(machines) == 1 and machines[0].instance_id == INSTANCE[SMALL]},
                        len(machines) == 1 and initial.voter_ids == [MID[SMALL]] and machines[0].ingress and machines[0].instance_id == INSTANCE[SMALL])
                require("Small pinned app deployed and serving", {"digest": IMAGE.split("@")[-1]}, ready(c, app("web", "small", routes=(PROD,))))
            try:
                wait_for(lambda: health("small", address=IPS[SMALL]), 120,
                         description="Small direct HTTPS with actual original writer")
                wait_for(lambda: stats()["m2"]["state"].startswith("UP"), 60,
                         description="production HAProxy health")
                wait_for(lambda: health("small"), 120, description="Small HTTPS via traffic manager")
            except Exception:
                with cluster("small") as c:
                    rollout_diagnostics(c, app("web", "small", routes=(PROD,)), None)
                note("production ingress health", stats())
                raise
            with cluster("small") as c:
                rollout_diagnostics(c, app("web", "small", routes=(PROD,)), None)
            require("Small direct and traffic-manager HTTPS read the original writer",
                    {"writes": owner_snapshot(), "production_weights": stats()},
                    health("small", address=IPS[SMALL]) and health("small") and owner_snapshot()["owner_same"])
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                requests = pool.submit(request_load)
                deploys = pool.submit(deploy_load)
                try:
                    time.sleep(15)
                    resilient(work, subnets, initial.id)
                    shift()
                finally:
                    STOP.set()
                    request_rows, deploy_rows = requests.result(), deploys.result()
                    # Preserve the data audit even when a verification gate stops the switch.
                    final_data(request_rows)
                    require("writer process survived the observation window", {"same_process_alive": owner.poll() is None}, owner.poll() is None)
            summaries(request_rows, deploy_rows)
        finally:
            owner.terminate()
            owner.wait(timeout=10)
            if (work / "haproxy.pid").exists():
                run("sudo", "kill", (work / "haproxy.pid").read_text().strip(), check=False)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # Product response text, API keys, host IDs and temporary certificates are excluded.
        frames = traceback.extract_tb(error.__traceback__)
        trace = [{"file": Path(at.filename).name, "function": at.name, "line": at.lineno} for at in frames[-5:]]
        details = {"error": type(error).__name__, "phase": PHASE, "trace": trace}
        if isinstance(error, CommandFailure):
            details.update(tool=error.tool, exit=error.code)
        if isinstance(error, CriterionError):
            details.update(criterion=str(error))
        note("check stopped", details, False)
        raise SystemExit(1)
