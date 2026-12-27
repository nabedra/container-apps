"""Client and credential-free node transport for the real VRLT-008 check."""

import concurrent.futures
import http.client
import json
import os
from pathlib import Path
import runpy
import shlex
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import traceback

from nabedra_container_apps import App, Cluster, MachineScale, Route, Updates


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[5]
OUT = Path(os.environ["RECORD_OUT"])
SIGNAL = os.environ["NCA_TEST_CONTROL"].rstrip("/")
IPS = dict(enumerate(os.environ["NCA_MACHINES"].split(), 1))
DOMAIN = "vrlt008.test"
IMAGE = "docker.io/library/python@sha256:8c37df459620ab644e3142a181e01740087b8ad1b0fe52b82529949098fb8e10"
VOTERS, WORKERS = (2, 3, 4), (5, 6, 7)
NODE_SOURCE = ROOT / "aws-handler/stacks/node.py"
NODE = runpy.run_path(str(NODE_SOURCE))
OBS = []
IDS = {}
DEADLINE = time.monotonic() + 45 * 60


def note(label, value, passed):
    row = {"at": time.time(), "check": label, "observed": value, "pass": bool(passed)}
    OBS.append(row)
    (OUT / "observations.aws.json").write_text(json.dumps(OBS, indent=2) + "\n")
    print("PASS" if passed else "FAIL", label, json.dumps(value), flush=True)
    if not passed:
        raise RuntimeError(label)


def run(*args, data=None, timeout=120, check=True):
    result = subprocess.run([str(x) for x in args], input=data, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"{Path(str(args[0])).name} exited {result.returncode}")
    return result


def remote(n, *args, data=None, timeout=120, check=True):
    if n == 1:
        return run(*args, data=data, timeout=timeout, check=check)
    return run("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", f"m{n}",
               shlex.join(str(a) for a in args), data=data, timeout=timeout, check=check)


def cli(n, *args, data=None, timeout=180):
    raw = remote(n, "sudo", "nca", "--context", "local", "--json", *args, data=data, timeout=timeout).stdout
    return json.loads(raw[raw.index("{"):]) if raw.strip() else None


def get(name):
    result = run("aws", "--region", "us-east-1", "s3", "cp", "--quiet", SIGNAL + "/" + name, "-",
                 timeout=30, check=False)
    return json.loads(result.stdout) if result.returncode == 0 else None


def put(name, value):
    run("aws", "--region", "us-east-1", "s3", "cp", "--quiet", "-", SIGNAL + "/" + name,
        data=json.dumps(value), timeout=30)


def wait_for(label, predicate, seconds=150):
    deadline = min(time.monotonic() + seconds, DEADLINE)
    error = None
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except Exception as exc:
            error = type(exc).__name__
        time.sleep(2)
    raise RuntimeError(f"{label}: deadline ({error or 'predicate false'})")


def metadata(n):
    source = r"""
set -eu
base=http://169.254.169.254/latest
token=$(curl --noproxy '*' -fsS --max-time 4 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' "$base/api/token")
get() { curl --noproxy '*' -fsS --max-time 4 -H "X-aws-ec2-metadata-token: $token" "$base/$1"; }
get dynamic/instance-identity/document
"""
    return json.loads(remote(n, "bash", "-s", data=source, timeout=30).stdout)


def install(n):
    run("scp", "-q", "-o", "BatchMode=yes", os.environ["NCA_BIN"], f"m{n}:/tmp/vrlt008-nca", timeout=240)
    remote(n, "sudo", "install", "-m", "0755", "/tmp/vrlt008-nca", "/usr/local/bin/nca")
    run("scp", "-q", "-o", "BatchMode=yes", NODE_SOURCE, f"m{n}:/tmp/vrlt008-node.py")
    remote(n, "sudo", "docker", "pull", IMAGE, timeout=180)
    image = json.loads(remote(n, "sudo", "docker", "image", "inspect", IMAGE).stdout)[0]
    return remote(n, "sha256sum", "/usr/local/bin/nca").stdout.split()[0], any(
        digest.endswith("@" + IMAGE.split("@")[1]) for digest in image["RepoDigests"])


def provider_on_node(n, function, *args, check=True, timeout=230):
    if function not in ("room", "ready"):
        raise RuntimeError("unsupported node fixture function")
    source = ("import runpy,sys; f=runpy.run_path('/tmp/vrlt008-node.py')[sys.argv[1]]; "
              "f(*sys.argv[2:])")
    return remote(n, "sudo", "python3", "-c", source, function, *args, check=check, timeout=timeout)


def status(n, cluster):
    return NODE["status"](cli(n, "status", timeout=45), cluster)


def ready(n, method="GET", path="/ready"):
    conn = http.client.HTTPConnection(IPS[n], 7401, timeout=3)
    try:
        conn.request(method, path)
        response = conn.getresponse()
        return response.status, len(response.read())
    except (OSError, http.client.HTTPException):
        return -1, 0
    finally:
        conn.close()


def join(n, cluster, role):
    invitation = cli(VOTERS[0], "machine", "invite", "--role", role, "--max-uses", "1", "--expires-in", "5m")["value"]
    ingress = ["--ingress", "--ingress-ready", f"{IPS[n]}:7401"] if role == "worker" else []
    cli(n, "join", "--peer", f"{IPS[VOTERS[0]]}:7400", "--advertise", f"{IPS[n]}:7400",
        "--token-stdin", *ingress, data=invitation + "\n", timeout=300)
    answer = wait_for("enrolled machine status", lambda: status(n, cluster))
    IDS[n] = answer["machine"]
    wait_for("machine active", lambda: cli(VOTERS[0], "machine", "get", IDS[n])["state"] == "active")
    return answer


APP_SOURCE = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    def do_GET(self):
        body = b'nca-app'
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *_):
        pass
ThreadingHTTPServer(('0.0.0.0', 8080), Handler).serve_forever()
"""


def https_socket(address, context):
    conn = socket.create_connection((address, 443), timeout=5)
    try:
        tls = context.wrap_socket(conn, server_hostname=DOMAIN)
    except Exception:
        conn.close()
        raise
    tls.settimeout(4)
    return tls


def response(tls, keep_alive=True):
    connection = "keep-alive" if keep_alive else "close"
    tls.sendall(f"GET / HTTP/1.1\r\nHost: {DOMAIN}\r\nConnection: {connection}\r\n\r\n".encode())
    answer = http.client.HTTPResponse(tls)
    try:
        answer.begin()
        body = answer.read()
        if keep_alive and answer.will_close:
            raise RuntimeError("HTTPS peer closed the keep-alive connection")
        return answer.status, body
    finally:
        answer.close()


class Held:
    """A single verified TLS socket with no reconnect, one HTTP request per second."""

    def __init__(self, path, address, context):
        self.path = path
        self.address = address
        self.context = context
        self.stop_event = threading.Event()
        self.started = threading.Event()
        self.samples = []
        self.errors = []
        self.thread = threading.Thread(target=self.worker, daemon=True)
        self.thread.start()
        if not self.started.wait(60):
            self.stop()
            raise RuntimeError("could not select NCA target on shared NLB")
        if not self.samples or self.errors:
            self.stop()
            raise RuntimeError("held HTTPS connection could not begin")

    def worker(self):
        try:
            deadline = time.monotonic() + 55
            tls = None
            while time.monotonic() < deadline and not self.stop_event.is_set():
                candidate = https_socket(self.address, self.context)
                try:
                    value = response(candidate)
                    if value == (200, b"nca-app"):
                        tls = candidate
                        break
                    if value != (200, b"foreign-app"):
                        raise RuntimeError("unexpected HTTPS response")
                except Exception:
                    candidate.close()
                    raise
                candidate.close()
            if tls is None:
                raise RuntimeError("NCA target unavailable")
            with tls:
                self.samples.append(time.monotonic())
                self.started.set()
                while not self.stop_event.wait(.65):
                    if response(tls) != (200, b"nca-app"):
                        raise RuntimeError("held socket lost its HTTPS app")
                    self.samples.append(time.monotonic())
        except Exception as error:
            self.errors.append(type(error).__name__)
            self.started.set()

    def drain(self):
        begin = time.monotonic()
        deadline = begin + 32
        while time.monotonic() < deadline:
            if self.errors:
                break
            time.sleep(.2)
        post = [sample for sample in self.samples if sample >= begin]
        self.stop()
        duration = round(post[-1] - begin, 3) if post else 0
        summary = {"one_tls_socket": True, "total_responses": len(self.samples),
                   "post_detach_responses": len(post), "seconds_after_deregister": duration,
                   "errors": self.errors, "completed": not self.thread.is_alive()}
        note(f"{self.path} real HTTPS connection held after deregistration", summary,
             duration >= 30 and len(post) >= 20 and not self.errors and not self.thread.is_alive())
        return summary

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=8)


class Hosts:
    def __init__(self, work):
        self.work = work
        self.client = None
        self.context = None
        self.cluster_id = None
        self.held = {}
        self.retired = set()
        self.drained = set()

    def bootstrap(self, request):
        self.facts = request["facts"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            self.metadata = dict(zip(range(1, 9), pool.map(metadata, range(1, 9))))
        facts = self.facts["hosts"]
        rows = {f"m{n}": {"zone": doc["availabilityZone"], "type": doc["instanceType"],
                          "public_ipv4": facts[str(n)]["public_ipv4"]} for n, doc in self.metadata.items()}
        note("eight real EC2 instances across three zones", rows,
             len(IPS) == len(self.metadata) == 8 and all(doc["privateIp"] == IPS[n] == facts[str(n)]["ip"]
                 and doc["availabilityZone"] == facts[str(n)]["zone"] and doc["region"] == "us-east-1"
                 for n, doc in self.metadata.items()) and self.facts["controller_slots"] == {"cA": 2, "cB": 3, "cC": 4}
                 and self.facts["worker_slots"] == {"wA": 5, "wB": 6, "wC": 7}
                 and len(set(self.facts["zones"].values())) == 3)
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            installed = list(pool.map(install, VOTERS + WORKERS))
        expected = (OUT / "binary.aws.sha256").read_text().strip()
        note("same product binary and pinned workload image on six NCA hosts",
             {"hosts": len(installed), "all_match": all(h == expected and pin for h, pin in installed)},
             all(h == expected and pin for h, pin in installed))
        setup = cli(VOTERS[0], "setup", "--name", "vrlt008", "--advertise", f"{IPS[VOTERS[0]]}:7400")
        self.cluster_id = setup["cluster_id"]
        self.client = Cluster(f"https://{IPS[VOTERS[0]]}:7400", api_key=setup["api_key"], timeout=15)
        IDS[VOTERS[0]] = status(VOTERS[0], self.cluster_id)["machine"]
        self.client.deploy(Updates(automatic=False))
        for n in VOTERS[1:]:
            join(n, self.cluster_id, "controller")
        expected_voters = {IDS[n] for n in VOTERS}

        def all_voters():
            rows = {n: status(n, self.cluster_id) for n in VOTERS}
            return rows if all(r["quorum"] and r["role"] == "voter" and set(r["voters"]) == expected_voters
                               for r in rows.values()) else None

        votes = wait_for("three controller votes", all_voters)
        note("three committed NCA voters", {"count": len(votes)}, len(votes) == 3)
        for n in WORKERS:
            join(n, self.cluster_id, "worker")
        self.client.deploy(MachineScale(min=1, max=3))
        inventory = []
        for n in WORKERS:
            wait_for("private proxy readiness", lambda: ready(n) == (200, 0))
            bindings = [line.split()[3] for line in remote(n, "ss", "-H", "-lnt").stdout.splitlines()
                        if line.split()[3].endswith(":7401")]
            inventory.append({"host": n, "GET": ready(n), "POST": ready(n, "POST"),
                              "root": ready(n, path="/"), "bound_only_private": bindings == [f"{IPS[n]}:7401"]})
        rows = {n: cli(VOTERS[0], "machine", "get", IDS[n]) for n in VOTERS + WORKERS}
        role_ok = all(rows[n]["cloud"] == "aws" and rows[n]["zone"] == self.metadata[n]["availabilityZone"]
                      and rows[n]["instance_id"] == self.metadata[n]["instanceId"]
                      and rows[n]["role"] == ("controller" if n in VOTERS else "worker")
                      and (n in VOTERS or rows[n]["ingress"]) for n in rows)
        note("only three actual EC2 ingress workers eligible and private app-independent readiness", inventory,
             role_ok and not list(self.client.apps.list()) and all(i["GET"] == (200, 0) and i["POST"][0] == 404
             and i["root"][0] == 404 and i["bound_only_private"] for i in inventory))
        return {"cluster": self.cluster_id, "machines": {str(n): ident for n, ident in IDS.items()}}

    def certificate(self, label, serial):
        ca, cakey = self.work / "ca.pem", self.work / "ca.key"
        if not ca.exists():
            run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "4", "-subj",
                "/CN=VRLT008 test CA", "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", cakey, "-out", ca)
        leaf, key, csr, ext = (self.work / f"{label}.{kind}" for kind in ("pem", "key", "csr", "ext"))
        ext.write_text(f"basicConstraints=critical,CA:FALSE\nsubjectAltName=DNS:{DOMAIN}\n"
                       "extendedKeyUsage=serverAuth\nkeyUsage=critical,digitalSignature,keyEncipherment\n")
        run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={DOMAIN}", "-keyout", key, "-out", csr)
        run("openssl", "x509", "-req", "-in", csr, "-CA", ca, "-CAkey", cakey, "-set_serial", str(serial),
            "-days", "3", "-extfile", ext, "-out", leaf)
        return leaf, key, ca

    def start_services(self):
        leaf, key, ca = self.certificate("app", 1)
        self.client.certificates.add(leaf, key, ca)
        self.context = ssl.create_default_context(cafile=str(ca))
        app = App("web", image=IMAGE, port=8080, health="/", scale=1, routes=[Route(DOMAIN, https=True)],
                  command=["python", "-u", "-c", APP_SOURCE], reserved_cpu=.1, reserved_memory="64Mi", stop_timeout="1s")
        deployment = self.client.deploy(app).wait_ready(timeout="180s")
        note("real HTTPS workload deployed", {"deployment": deployment.state}, deployment.state.lower() == "ready")
        for n in WORKERS:
            self.wait_https(IPS[n], b"nca-app")
        leaf, key, _ = self.certificate("foreign", 2)
        for source, name in ((HERE / "server.py", "server.py"), (leaf, "foreign.pem"), (key, "foreign.key")):
            run("scp", "-q", "-o", "BatchMode=yes", source, f"m8:/tmp/vrlt008-{name}")
        remote(8, "sudo", "systemd-run", "--unit=vrlt008-foreign", "python3", "/tmp/vrlt008-server.py",
               IPS[8], "/tmp/vrlt008-foreign.pem", "/tmp/vrlt008-foreign.key")
        wait_for("foreign private readiness", lambda: ready(8) == (200, 0))
        self.wait_https(IPS[8], b"foreign-app")
        note("independent foreign target private readiness and trusted TLS", {"host": 8, "readiness": ready(8)}, True)
        return {}

    def wait_https(self, addr, body, timeout=100):
        def probe():
            with https_socket(addr, self.context) as tls:
                return response(tls, keep_alive=False) == (200, body)
        return wait_for("trusted HTTPS application response", probe, timeout)

    def node_operation(self, request):
        n, op, args = request["host"], request["operation"], request["args"]
        if request["cluster"] != self.cluster_id or n not in IDS:
            raise RuntimeError("invalid node request")
        if op == "status" and not args:
            return status(n, self.cluster_id)
        if op == "ready" and n in WORKERS and args == {"ip": IPS[n]}:
            provider_on_node(n, "ready", IPS[n])
            note(f"actual provider private readiness on m{n}", {"readiness": ready(n)}, ready(n) == (200, 0))
            return {}
        if n not in VOTERS or set(args) != {"machine"}:
            raise RuntimeError("invalid retirement request")
        matches = [host for host in (5, 6) if IDS[host] == args["machine"]]
        if len(matches) != 1:
            raise RuntimeError("retirement limited to an original path worker")
        host = matches[0]
        if op == "drain" and host not in self.drained:
            cli(n, "machine", "drain", args["machine"], "--timeout", "5m", timeout=330)
            self.drained.add(host)
        elif op == "remove" and host in self.drained and host not in self.retired:
            cli(n, "machine", "remove", args["machine"])
            self.retired.add(host)
        else:
            raise RuntimeError("unexpected retirement operation")
        note(f"old path worker m{host} membership {op} completed", {"voter": n}, True)
        return {}

    def dispatch(self, request):
        op = request["operation"]
        if op == "bootstrap":
            return self.bootstrap(request)
        if op == "start-services":
            return self.start_services()
        if op in ("status", "ready", "drain", "remove"):
            return self.node_operation(request)
        path = request.get("path")
        if path not in ("installer", "customer") and op != "finish":
            raise RuntimeError("unknown fixture path")
        if op == "positive":
            addr = self.facts["dns"][path]
            self.wait_https(addr, b"nca-app")
            note(f"{path} load balancer returned a trusted HTTPS app response", {"status": 200, "body": "nca-app"}, True)
            return {}
        if op == "held-start":
            self.held[path] = Held(path, self.facts["dns"][path], self.context)
            return {}
        if op == "held-draining":
            return self.held[path].drain()
        if op == "foreign-only":
            self.wait_https(self.facts["dns"][path], b"foreign-app")
            note("customer NLB serves independent foreign HTTPS app after NCA detachment",
                 {"status": 200, "body": "foreign-app"}, True)
            return {}
        if op == "finish":
            trace = get("trace.json")
            if not isinstance(trace, list):
                raise RuntimeError("missing AWS provider trace")
            (OUT / "provider.aws.json").write_text(json.dumps(trace, indent=2) + "\n")
            note("both original ingress machines drained and removed; all remote assertions completed",
                 {"drained": sorted(self.drained), "removed": sorted(self.retired), "controller": request["controller"]},
                 self.drained == self.retired == {5, 6} and all(request["controller"].values()))
            return {}
        raise RuntimeError("unexpected controller request")


def serve(hosts):
    sequence = 1
    while time.monotonic() < DEADLINE:
        if get("abort.json") is not None:
            trace = get("trace.json")
            if isinstance(trace, list):
                (OUT / "provider.aws.json").write_text(json.dumps(trace, indent=2) + "\n")
            raise RuntimeError("local NLB controller aborted")
        request = get(f"requests/{sequence:06}.json")
        if request is None:
            time.sleep(.6)
            continue
        if request["sequence"] != sequence:
            raise RuntimeError("mailbox sequence mismatch")
        try:
            reply = {"sequence": sequence, "ok": True, "result": hosts.dispatch(request)}
        except Exception:
            put(f"replies/{sequence:06}.json", {"sequence": sequence, "ok": False, "result": {}})
            raise
        put(f"replies/{sequence:06}.json", reply)
        if request["operation"] == "finish":
            return
        sequence += 1
    raise RuntimeError("runner mailbox deadline")


def main():
    with tempfile.TemporaryDirectory() as work:
        hosts = Hosts(Path(work))
        try:
            serve(hosts)
            return 0
        except Exception as exc:
            frame = traceback.extract_tb(exc.__traceback__)[-1]
            print("FAIL AWS check interrupted", type(exc).__name__, Path(frame.filename).name, frame.lineno, flush=True)
            # The local controller publishes its sanitized trace even on failure.
            for _ in range(12):
                trace = get("trace.json")
                if isinstance(trace, list):
                    (OUT / "provider.aws.json").write_text(json.dumps(trace, indent=2) + "\n")
                    break
                time.sleep(1)
            return 1
        finally:
            for held in hosts.held.values():
                held.stop()
            if hosts.client:
                hosts.client.close()


if __name__ == "__main__":
    raise SystemExit(main())
