"""Client and credential-free node transport for the real VRLT-007 check."""

import collections
import concurrent.futures
import http.client
import json
import os
from pathlib import Path
import re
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
DOMAIN = "vrlt007.test"
IMAGE = "docker.io/library/busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
VOTERS, OLD, NEW = (2, 3, 4), (5, 6, 7), (8, 9, 10)
NODE_SOURCE = ROOT / "aws-handler/stacks/node.py"
NODE = runpy.run_path(str(NODE_SOURCE))
OBS = []
IDS = {}
STOP = threading.Event()
LOCK = threading.Lock()
DEADLINE = time.monotonic() + 45 * 60
PHASE = "before replacement"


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
    run("scp", "-q", "-o", "BatchMode=yes", os.environ["NCA_BIN"], f"m{n}:/tmp/vrlt007-nca", timeout=240)
    remote(n, "sudo", "install", "-m", "0755", "/tmp/vrlt007-nca", "/usr/local/bin/nca")
    run("scp", "-q", "-o", "BatchMode=yes", NODE_SOURCE, f"m{n}:/tmp/vrlt007-node.py")
    remote(n, "sudo", "docker", "pull", IMAGE, timeout=180)
    image = json.loads(remote(n, "sudo", "docker", "image", "inspect", IMAGE).stdout)[0]
    return remote(n, "sha256sum", "/usr/local/bin/nca").stdout.split()[0], any(
        digest.endswith("@" + IMAGE.split("@")[1]) for digest in image["RepoDigests"])


def provider_on_node(n, function, *args, check=True, timeout=230):
    if function not in ("room", "ready"):
        raise RuntimeError("unsupported node fixture function")
    source = ("import runpy,sys; f=runpy.run_path('/tmp/vrlt007-node.py')[sys.argv[1]]; "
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


def phase(value):
    global PHASE
    with LOCK:
        PHASE = value


class Traffic:
    def __init__(self, endpoints, context):
        self.endpoints = endpoints
        self.context = context
        self.summaries = {label: {"attempts": 0, "failures": 0, "first_at": None, "last_at": None, "max_gap_s": 0,
                                  "phases": {}, "errors": []} for label in endpoints}
        self.workers = []
        self.stopped_at = None

    def get(self, address):
        with socket.create_connection((address, 443), timeout=5) as conn:
            with self.context.wrap_socket(conn, server_hostname=DOMAIN) as tls:
                tls.settimeout(5)
                serial = int(tls.getpeercert()["serialNumber"], 16)
                tls.sendall(f"GET / HTTP/1.1\r\nHost: {DOMAIN}\r\nConnection: close\r\n\r\n".encode())
                response = http.client.HTTPResponse(tls)
                response.begin()
                return response.status, response.read().strip() == b"ok", serial

    def worker(self, label, address):
        while not STOP.is_set():
            with LOCK:
                current = PHASE
            start = time.time()
            try:
                code, body, serial = self.get(address)
                expected = code == 200 and body and serial in (1, 2)
                error = None if expected else f"HTTP {code}, body={body}, serial={serial}"
            except Exception as exc:
                serial, error = None, type(exc).__name__
            with LOCK:
                row = self.summaries[label]
                if row["first_at"] is None:
                    row["first_at"] = start
                if row["last_at"] is not None:
                    row["max_gap_s"] = max(row["max_gap_s"], start - row["last_at"])
                row["last_at"] = start
                row["attempts"] += 1
                counts = row["phases"].setdefault(current, {"attempts": 0, "failures": 0, "serials": {}})
                counts["attempts"] += 1
                if serial is not None:
                    key = str(serial)
                    counts["serials"][key] = counts["serials"].get(key, 0) + 1
                if error:
                    counts["failures"] += 1
                    row["failures"] += 1
                    if len(row["errors"]) < 30:
                        row["errors"].append({"at": start, "phase": current, "error": error})
            STOP.wait(.2)

    def start(self):
        for label, address in self.endpoints.items():
            worker = threading.Thread(target=self.worker, args=(label, address), daemon=True)
            self.workers.append(worker)
            worker.start()
        wait_for("all continuous paths sampled", lambda: all(r["attempts"] >= 5 for r in self.summaries.values()))

    def save(self):
        with LOCK:
            (OUT / "traffic.json").write_text(json.dumps(self.summaries, indent=2) + "\n")

    def stop(self):
        if self.stopped_at is not None:
            return
        self.stopped_at = time.time()
        STOP.set()
        for worker in self.workers:
            worker.join(timeout=15)
        self.save()

    def mark(self, value):
        phase(value)
        wait_for("all continuous paths sampled new phase", lambda: all(value in r["phases"] for r in self.summaries.values()))

    def certificate_paths(self, serial, hosts):
        paths = {**self.endpoints, **{f"m{n}": IPS[n] for n in hosts}}
        def verify(pair):
            label, address = pair
            def probe():
                result = self.get(address)
                return result if result == (200, True, serial) else None
            return label, wait_for(f"certificate on {label}", probe, seconds=180)
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(paths)) as pool:
            values = dict(pool.map(verify, paths.items()))
        note(f"trusted certificate serial {serial} through serving paths", values,
             set(values) == set(paths) and set(values.values()) == {(200, True, serial)})


class Hosts:
    def __init__(self, work):
        self.work = work
        self.facts = None
        self.cluster_id = None
        self.client = None
        self.traffic = None
        self.retired = set()
        self.drained = set()
        self.enrolled = set()
        self.negative = None

    def bootstrap(self, request):
        self.facts = request["facts"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            self.metadata = dict(zip(range(1, 11), pool.map(metadata, range(1, 11))))
        facts = self.facts["hosts"]
        rows = {f"m{n}": {"zone": doc["availabilityZone"], "type": doc["instanceType"], "public_ipv4": facts[str(n)]["public_ipv4"]}
                for n, doc in self.metadata.items()}
        note("ten real EC2 instances in three ordered zones and private inside SG", rows,
             len(IPS) == len(self.metadata) == 10 and all(doc["privateIp"] == IPS[n] == facts[str(n)]["ip"] and
                 doc["availabilityZone"] == facts[str(n)]["zone"] and doc["region"] == "us-east-1"
                 for n, doc in self.metadata.items()) and
             self.facts["controller_slots"] == {"cA": 2, "cB": 3, "cC": 4} and
             self.facts["old_slots"] == {"wA": 5, "wB": 6, "wC": 7} and
             self.facts["new_slots"] == {"wA": 8, "wB": 9, "wC": 10} and
             len(set(self.facts["zones"].values())) == 3)
        with concurrent.futures.ThreadPoolExecutor(max_workers=9) as pool:
            installed = list(pool.map(install, VOTERS + OLD + NEW))
        expected = (OUT / "binary.aws.sha256").read_text().strip()
        matching = all(h == expected and pin for h, pin in installed)
        note("same product binary and pinned workload image on nine NCA hosts", {"hosts": len(installed), "all_match": matching}, matching)

        setup = cli(VOTERS[0], "setup", "--name", "vrlt007", "--advertise", f"{IPS[VOTERS[0]]}:7400")
        self.cluster_id = setup["cluster_id"]
        self.client = Cluster(f"https://{IPS[VOTERS[0]]}:7400", api_key=setup["api_key"], timeout=15)
        IDS[VOTERS[0]] = status(VOTERS[0], self.cluster_id)["machine"]
        self.client.deploy(Updates(automatic=False))
        for n in VOTERS[1:]:
            join(n, self.cluster_id, "controller")
        expected_voters = {IDS[n] for n in VOTERS}
        def voters_ready():
            rows = {n: status(n, self.cluster_id) for n in VOTERS}
            return rows if all(r["quorum"] and r["role"] == "voter" and set(r["voters"]) == expected_voters for r in rows.values()) else None
        votes = wait_for("three controller votes", voters_ready)
        note("all three actual controllers have same quorum and membership", {f"m{n}": len(r["voters"]) for n, r in votes.items()}, len(votes) == 3)
        for n in OLD:
            join(n, self.cluster_id, "worker")
        # The runner has already placed the fixed fleet in real zones and no
        # autoscaling helper may create more EC2 instances. The provider's room
        # gate uses these worker bounds; actual zone coverage is checked below
        # and against ELB target health throughout the replacement sequence.
        self.client.deploy(MachineScale(min=3, max=6))
        inventory = []
        for n in OLD:
            wait_for("private proxy readiness before app", lambda: ready(n) == (200, 0))
            bindings = [line.split()[3] for line in remote(n, "ss", "-H", "-lnt").stdout.splitlines()
                        if line.split()[3].endswith(":7401")]
            get_status, post_status, root_status = ready(n), ready(n, "POST"), ready(n, path="/")
            inventory.append({"host": n, "GET": get_status, "POST": post_status, "root": root_status,
                              "bound_only_private": bindings == [f"{IPS[n]}:7401"]})
        rows = {n: cli(VOTERS[0], "machine", "get", IDS[n]) for n in VOTERS + OLD}
        role_ok = all(rows[n]["cloud"] == "aws" and rows[n]["zone"] == self.metadata[n]["availabilityZone"] and
                      rows[n]["instance_id"] == self.metadata[n]["instanceId"] and
                      rows[n]["role"] == ("controller" if n in VOTERS else "worker") and
                      (n in VOTERS or rows[n]["ingress"]) for n in rows)
        note("actual NCA inventory and app-independent private readiness before any app", inventory,
             role_ok and not list(self.client.apps.list()) and all(i["GET"] == (200, 0) and i["POST"][0] == 404 and
                                                                  i["root"][0] == 404 and i["bound_only_private"] for i in inventory))
        return {"cluster": self.cluster_id, "machines": {str(n): ident for n, ident in IDS.items()}}

    def certificate(self, number):
        ca, cakey = self.work / "ca.pem", self.work / "ca.key"
        if number == 1:
            run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "4", "-subj", "/CN=VRLT007 test CA",
                "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                "-keyout", cakey, "-out", ca)
        leaf, key, csr, ext = (self.work / f"app.{kind}" for kind in ("pem", "key", "csr", "ext"))
        ext.write_text(f"basicConstraints=critical,CA:FALSE\nsubjectAltName=DNS:{DOMAIN}\n"
                       "extendedKeyUsage=serverAuth\nkeyUsage=critical,digitalSignature,keyEncipherment\n")
        run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={DOMAIN}", "-keyout", key, "-out", csr)
        run("openssl", "x509", "-req", "-in", csr, "-CA", ca, "-CAkey", cakey, "-set_serial", str(number),
            "-days", str(number), "-extfile", ext, "-out", leaf)
        self.client.certificates.add(leaf, key, ca)
        return ssl.create_default_context(cafile=str(ca))

    def start_traffic(self, request):
        context = self.certificate(1)
        app = App("web", image=IMAGE, port=8080, health="/", scale=3, routes=[Route(DOMAIN, https=True)],
                  command=["sh", "-c", "echo ok >/tmp/index.html; exec httpd -f -p 8080 -h /tmp"],
                  reserved_cpu=.1, reserved_memory="32Mi", stop_timeout="1s")
        deployment = self.client.deploy(app).wait_ready(timeout="180s")
        note("resilient app deployed before replacements", {"replicas": 3, "deployment": deployment.state}, deployment.state.lower() == "ready")
        endpoints = {"regional": self.facts["dns"], **self.facts["zone_dns"]}
        self.traffic = Traffic(endpoints, context)
        self.traffic.certificate_paths(1, request["hosts"])
        self.traffic.start()
        return {}

    def enroll(self, request):
        n = request["host"]
        if n not in NEW or n in self.enrolled or request["cluster"] != self.cluster_id:
            raise RuntimeError("unexpected replacement enrollment")
        self.traffic.mark(f"rotation-{self.metadata[n]['availabilityZone']}")
        answer = join(n, self.cluster_id, "worker")
        record = cli(VOTERS[0], "machine", "get", IDS[n])
        note(f"replacement m{n} has real AWS worker identity", {"role": answer["role"], "zone": record["zone"], "ingress": record["ingress"]},
             answer["role"] == "member" and record["ingress"] and record["cloud"] == "aws" and
             record["zone"] == self.metadata[n]["availabilityZone"] and record["instance_id"] == self.metadata[n]["instanceId"])
        self.enrolled.add(n)
        if request["hold_unready"]:
            if n != NEW[0] or self.negative is not None:
                raise RuntimeError("unexpected negative worker")
            remote(n, "sudo", "systemctl", "stop", "nca")
            offline = wait_for("replacement proxy stopped", lambda: ready(n)[0] == -1)
            self.negative = n
            self.traffic.mark("negative unready")
            note("negative replacement proxy deliberately unready", {"host": n, "readiness": ready(n)}, offline)
        return answer

    def node_operation(self, request):
        operation, n, args = request["operation"], request["host"], request["args"]
        if request["cluster"] != self.cluster_id or n not in IDS:
            raise RuntimeError("invalid node request")
        if operation == "status":
            return status(n, self.cluster_id)
        if operation == "room":
            if n not in VOTERS or args:
                raise RuntimeError("invalid capacity request")
            provider_on_node(n, "room")
            return {}
        if operation == "ready":
            if n not in OLD + NEW or args != {"ip": IPS[n]}:
                raise RuntimeError("invalid readiness request")
            result = provider_on_node(n, "ready", IPS[n], check=False)
            if result.returncode:
                if n != self.negative:
                    raise RuntimeError("provider readiness failed on serving proxy")
                note("actual provider readiness refused the stopped proxy", {"host": n, "returncode": result.returncode, "private_probe": ready(n)},
                     ready(n)[0] == -1)
                raise NegativeReady()
            note(f"provider readiness completed on m{n}", {"private_probe": ready(n)}, ready(n) == (200, 0))
            return {}
        if n not in VOTERS or set(args) != {"machine"}:
            raise RuntimeError("invalid retirement request")
        matches = [host for host in OLD if IDS[host] == args["machine"]]
        if len(matches) != 1:
            raise RuntimeError("retirement is limited to the old worker")
        host = matches[0]
        if operation == "drain":
            if host in self.drained:
                raise RuntimeError("duplicate old worker drain")
            cli(n, "machine", "drain", args["machine"], "--timeout", "5m", timeout=330)
            self.drained.add(host)
        elif operation == "remove":
            if host in self.retired or host not in self.drained:
                raise RuntimeError("duplicate or premature old worker removal")
            cli(n, "machine", "remove", args["machine"])
            self.retired.add(host)
        else:
            raise RuntimeError("unknown provider operation")
        note(f"old worker m{host} {operation} completed", {"voter": n}, True)
        return {}

    def recover(self, request):
        n = request["host"]
        if n != self.negative:
            raise RuntimeError("unexpected negative recovery")
        remote(n, "sudo", "systemctl", "start", "nca")
        wait_for("negative worker proxy restarted", lambda: ready(n) == (200, 0))
        note("same replacement identity recovered and proxy ready", {"host": n, "probe": ready(n)},
             status(n, self.cluster_id)["machine"] == IDS[n])
        self.traffic.mark("rotation-A resumed")
        return {}

    def renew(self, request):
        self.traffic.mark("certificate renewal during interrupted rotation-A")
        self.certificate(2)
        self.traffic.certificate_paths(2, request["hosts"])
        self.traffic.mark("certificate renewed")
        return {}

    def rotation_complete(self, request):
        slot = request["slot"]
        n = OLD["ABC".index(slot[-1])]
        if n not in self.retired:
            raise RuntimeError("rotation complete before daemon membership removal")
        self.traffic.certificate_paths(2, request["hosts"])
        note(f"completed rotation {slot} and retained every HTTPS path", {"serving_hosts": request["hosts"]}, True)
        return {}

    def finish(self, request):
        self.traffic.stop()
        trace = get("trace.json")
        if not isinstance(trace, list):
            raise RuntimeError("missing real AWS controller trace")
        note("real three-zone provider sequencing and interruption verdict", request["controller"], all(request["controller"].values()))
        note("exactly three old ingress members drained and removed and replacements enrolled",
             {"drained": sorted(self.drained), "old": sorted(self.retired), "new": sorted(self.enrolled)},
             self.drained == self.retired == set(OLD) and self.enrolled == set(NEW))
        summaries = self.traffic.summaries
        per_path = {label: {"attempts": row["attempts"], "failures": row["failures"], "max_gap_s": row["max_gap_s"],
                            "phases": sorted(row["phases"])} for label, row in summaries.items()}
        required_phases = {"before replacement", "negative unready", "rotation-A resumed", "certificate renewed",
                           "certificate renewal during interrupted rotation-A"} | {
                               f"rotation-{self.metadata[n]['availabilityZone']}" for n in NEW}
        # A phase transition occurs when a new rotation starts. The stream never
        # pauses for any adapter operation or for the controller process restart.
        rotations = {f"rotation-{self.metadata[n]['availabilityZone']}" for n in NEW[1:]}
        note("continuous HTTPS zero failures through every regional and zonal NLB path", per_path,
             set(summaries) == {"regional", "A", "B", "C"} and all(row["attempts"] > 20 and row["failures"] == 0 and
                 row["max_gap_s"] < 6 and self.traffic.stopped_at - row["last_at"] < 6 and required_phases <= set(row["phases"]) and
                 all(set(row["phases"][p]["serials"]) == {"2"} for p in rotations | {"certificate renewed"})
                 for row in summaries.values()))
        return {}

    def dispatch(self, request):
        op = request["operation"]
        if op == "bootstrap" and self.facts is None:
            return self.bootstrap(request)
        if op == "start-traffic" and self.traffic is None:
            return self.start_traffic(request)
        if op == "enroll-worker":
            return self.enroll(request)
        if op in ("room", "ready", "status", "drain", "remove"):
            return self.node_operation(request)
        if op == "renew":
            return self.renew(request)
        if op == "recover":
            return self.recover(request)
        if op == "rotation-complete":
            return self.rotation_complete(request)
        if op == "finish":
            return self.finish(request)
        raise RuntimeError("unexpected controller command")


class NegativeReady(Exception):
    pass


def serve(hosts):
    sequence = 1
    while time.monotonic() < DEADLINE:
        if get("abort.json") is not None:
            raise RuntimeError("local NLB controller aborted")
        request = get(f"requests/{sequence:06}.json")
        if request is None:
            time.sleep(1)
            continue
        if request["sequence"] != sequence:
            raise RuntimeError("mailbox sequence mismatch")
        try:
            reply = {"sequence": sequence, "ok": True, "result": hosts.dispatch(request)}
        except NegativeReady:
            reply = {"sequence": sequence, "ok": False, "result": {}}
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
            return 1
        finally:
            if hosts.traffic:
                hosts.traffic.stop()
            if hosts.client:
                hosts.client.close()


if __name__ == "__main__":
    raise SystemExit(main())
