"""Private VCTL-008 machines, enrolment and authenticated worker protocol."""
import base64
import http.client
import json
import os
import ssl
import subprocess
import sys
import time
import traceback
import uuid

from nabedra_container_apps._key import ApiKey

subnet = os.environ["LIVE_SUBNET_PREFIX"]
prefix = os.environ["LIVE_PREFIX"]
clock = time.monotonic
started = clock()
version = "1.2.10"
key = None


def log(step, **values):
    print(json.dumps(dict(t=round(clock()-started, 3), step=step, **values)), flush=True)


def run(fn):
    try:
        fn()
    except Exception as exc:
        # Keep invitations, keys, command arguments and raw responses out of logs.
        log("error", kind=type(exc).__name__,
            frames=[(f.name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)],
            detail=str(exc) if type(exc) is RuntimeError else None)
        sys.exit(1)


def ip(n):
    return f"{subnet}.{10+n}"


def mx(n, *args, data="", timeout=90):
    res = subprocess.run(["docker", "exec", "-i", f"{prefix}-m{n}", *args], input=data,
                         capture_output=True, text=True, timeout=timeout)
    if res.returncode:
        raise RuntimeError(f"m{n} {args[0]} returned {res.returncode}")
    return res.stdout.strip()


def cli(n, *args, data=""):
    return json.loads(mx(n, "nca", "--context", "local", "--json", *args,
                         data=data, timeout=180) or "null")


def wait(description, fn, seconds=100):
    end = clock() + seconds
    while clock() < end:
        try:
            if value := fn():
                return value
        except (RuntimeError, OSError, http.client.HTTPException):
            pass
        time.sleep(0.25)
    raise RuntimeError("deadline waiting for " + description)


def request(n, path, body=None, token=None, tls=None, conn=None):
    admin = tls is None
    headers = {"Content-Type": "application/json", "X-NCA-Daemon-Version": version}
    if admin:
        tls = key.tls_context()
        headers.update({"Authorization": "Bearer " + (token or key.bearer()),
                        "X-NCA-API-Version": "3", "Idempotency-Key": str(uuid.uuid4())})
    c = conn or http.client.HTTPSConnection(ip(n), 7400, context=tls, timeout=8)
    try:
        c.request("GET" if body is None else "POST", path,
                  None if body is None else json.dumps(body), headers)
        res = c.getresponse()
        raw = res.read()
        if not 200 <= res.status < 300:
            raise RuntimeError(f"{path} HTTP {res.status}")
        return json.loads(raw)
    finally:
        if not conn:
            c.close()


def rows():
    return {int(m["address"].split(":")[0].split(".")[-1])-10: m
            for m in request(1, "/v3/machines?limit=100")["items"]}


def status():
    return request(1, "/v3/cluster/status")


def sql(n, query):
    return mx(n, "sqlite3", "-readonly", "/var/lib/nca/state.db", ".timeout 2000", query)


def invite(role):
    return cli(1, "machine", "invite", "--role", role)["value"]


def join(n, role, reserve="0.5"):
    cli(n, "join", "--peer", ip(1)+":7400", "--advertise", ip(n)+":7400",
        "--reserve-cpu", reserve, data=invite(role)+"\n")
    wait(f"m{n} joined", lambda: rows().get(n, {}).get("state") == "active")


def bootstrap():
    global key
    setup = cli(1, "setup", "--name", "vctl008", "--advertise", ip(1)+":7400")
    key = ApiKey.parse(setup["api_key"])
    wait("first voter", lambda: status()["voters_ready"] == 1)
    for n in (2, 3):
        join(n, "controller")
    wait("three voters", lambda: status()["voters_ready"] == 3)
    log("voters", ids=status()["voter_ids"])


class Worker:
    """Each idle worker has its own certificate and a real voter connection."""

    def __init__(self, n, role="worker", blocked=False):
        self.n = n
        self.conns = {}
        addr = ip(n)
        capacity = dict(cpu_milli=32000, memory_bytes=16 << 30, disk_bytes=100 << 30, gpu=0)
        facts = dict(cpu_milli=32000, memory_bytes=16 << 30, disk_bytes=100 << 30,
                     arch="amd64", cloud="aws", zone="C", instance_id=f"i-sim{n}", instance_type="local")
        info = dict(hostname=f"sim{n}", addresses=[addr], advertise=addr+":7400",
                    architecture="amd64", operating_system="linux", daemon_version=version,
                    capacity=capacity, allocatable=capacity, labels={}, cell=None, ingress=False)
        if role == "auto":
            info.update(facts=facts, reserve={"disk_bytes": 100 << 30 if blocked else 0})
        token = json.loads(base64.urlsafe_b64decode(invite(role).removeprefix("ncaj_")+"==="))
        # Anonymous in-memory files only. The client context owns the identity after load.
        p, c = os.memfd_create("worker"), os.memfd_create("chain")
        try:
            private = f"/proc/self/fd/{p}"
            csr = subprocess.run(["openssl", "req", "-new", "-newkey", "ec",
                                  "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                                  "-keyout", private, "-subj", "/CN=worker"], pass_fds=(p,),
                                 capture_output=True, check=True, text=True).stdout
            joined = request(1, "/v3/join", dict(install_id=str(uuid.uuid4()), info=info,
                                               csr_pem=csr), token["bearer"])
            assert "control_plane" not in joined
            self.mid = joined["machine"]
            os.write(c, (joined["cert_pem"]+"\n"+joined["worker_ca_pem"]).encode())
            self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            self.tls.load_verify_locations(cadata=joined["ca_pem"])
            self.tls.load_cert_chain(f"/proc/self/fd/{c}", private)
        finally:
            os.close(p)
            os.close(c)
        self.peer(1, "authorization", dict(boot_id=str(uuid.uuid4()), started_ms=1,
                                           challenge=str(uuid.uuid4()), roster_digest=None))
        wait("worker authorization", lambda: self.report(1) is not None, 25)

    def peer(self, n, name, body):
        if n not in self.conns:
            self.conns[n] = http.client.HTTPSConnection(ip(n), 7400, context=self.tls, timeout=6)
        c = self.conns[n]
        try:
            return request(n, "/peer/v1/"+name, body, tls=self.tls, conn=c)
        except Exception:
            self.conns.pop(n).close()
            raise

    def report(self, n, index=None):
        body = dict(machine=self.mid, resync=True, instances=[], machine_usage=None)
        if index is not None:
            body["view_loaded"] = index
        return self.peer(n, "status", body)["committed"]
