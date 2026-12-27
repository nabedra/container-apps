"""VCTL-002. Disposable machines only. Keep all credentials out of evidence."""
import base64
import http.client
import http.server
import json
import os
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from nabedra_container_apps import Cluster, Job, MachineScale, Secret, Webhook
from nabedra_container_apps._key import ApiKey


subnet = os.environ["LIVE_SUBNET_PREFIX"]
ip = [f"{subnet}.{i + 10}" for i in range(7)]
image = sys.argv[1]
responders_only = os.environ.get("CHECK_PART") == "responders"
failed = []
sensitive = set()
plans = []
webhooks = []
answers = {}
worker = "join-as-worker"
automatic = "join-auto"
controller = "join-as-controller"
invite = "/v3/machines:invite"
roles = ("auto", "controller")


def secret(value):
    sensitive.add(value.strip())
    return value


def record(step, ok, **details):
    if not ok:
        failed.append(step)
    print(json.dumps(dict(step=step, ok=bool(ok), **details)), flush=True)


def attempt(fn):
    try:
        fn()
    except Exception as exc:
        # Never log argument lists, locals, HTTPS bodies or subprocess output.
        lines = [frame.lineno for frame in traceback.extract_tb(exc.__traceback__)
                 if frame.filename == __file__]
        record(fn.__name__, False, error=type(exc).__name__, lines=lines)


def wait(fn, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if value := fn():
                return value
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(0.25)
    raise TimeoutError


def mx(i, *args, data="", check=True):
    name = f"{os.environ['LIVE_PREFIX']}-m{i}"
    return subprocess.run(["docker", "exec", "-i", name, *args], input=data,
                          capture_output=True, timeout=150, text=True, check=check)


def cli(i, *args, **kw):
    return json.loads(mx(i, "nca", "--context", "local", "--json", *args, **kw).stdout or "null")


def sql(i, query, db="state"):
    return mx(i, "sqlite3", "-readonly", f"/var/lib/nca/{db}.db",
              ".timeout 3000", query).stdout.strip()


def identity(i, name):
    return bytes.fromhex(sql(i, f"select hex(value) from identity where key='{name}'", "local")).decode()


def api(path, body=None, bearer=None, tls=None, method=None, discard=False):
    conn = http.client.HTTPSConnection(ip[1], 7400, context=tls or key.tls_context(), timeout=20)
    headers = {"X-NCA-API-Version": "3", "X-NCA-Daemon-Version": "1.2.10",
               "Accept": "application/json", "Content-Type": "application/json",
               "Idempotency-Key": str(uuid.uuid4()), "Connection": "close"}
    if not tls:
        headers["Authorization"] = "Bearer " + (key.bearer() if bearer is None else bearer)
    try:
        conn.request(method or ("GET" if body is None else "POST"), path,
                     None if body is None else json.dumps(body), headers)
        reply = conn.getresponse()
        return reply.status, None if discard else json.loads(reply.read() or b"null")
    finally:
        conn.close()


def ok(path, *args, **kw):
    status, obj = api(path, *args, **kw)
    if status // 100 != 2:
        record("unexpected HTTP", False, status=status)
        raise ValueError
    return obj


def row(i):
    return next((r for r in ok("/v3/machines")["items"] if r["address"] == ip[i] + ":7400"), {})


def registered(i):
    return wait(lambda: (r := row(i)) and r["state"] == "active" and r)


def remember(token):
    val = secret(token["value"])
    if val.startswith("ncaj_"):
        token["bearer"] = secret(json.loads(base64.urlsafe_b64decode(val[5:] + "==="))["bearer"])
        secret(token["bearer"][-43:])
    else:
        secret(val.split(".")[-1])
    return token


def issued(label, expected, *args, uses=1):
    token = remember(cli(1, "machine", "invite", *args))
    record(label, token["scope"] == expected and token["uses_left"] == uses,
           scope=token["scope"], uses=token["uses_left"])
    return token


def join(i, token, *args, reject=None):
    raw = mx(i, "nca", "--context", "local", "--json", "join", "--advertise", ip[i] + ":7400",
             *args, data=token["value"] + "\n", check=False)
    if reject:
        left = sql(1, f"select uses_left from token where id='{token['id']}'")
        refused = reject in (raw.stdout + raw.stderr)
        record(reject, raw.returncode and refused and left == "1" and not row(i),
               rc=raw.returncode, reason_matched=refused, remaining=left)
    else:
        if raw.returncode:
            record(f"join {i}", False, rc=raw.returncode)
            raise RuntimeError
        return registered(i)


def csr(private=None):
    signing = (serialization.load_pem_private_key(private.encode(), password=None) if private
               else ec.generate_private_key(ec.SECP256R1()))
    req = x509.CertificateSigningRequestBuilder().subject_name(
        x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "nca")]))
    return req.sign(signing, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode()


def defaults():
    global candidate, worker_grant, narrowed, required
    candidate = issued("owner default", automatic)
    worker_grant = issued("explicit worker", worker, "--role", "worker")
    narrowed = issued("explicit auto", automatic, "--role", "auto")
    required = issued("explicit controller", controller, "--role", "controller")
    issued("label default", worker, "--label", "pool=small")
    issued("multiple uses default", worker, "--max-uses", "2", uses=2)
    raw = remember(ok(invite, {}))
    record("v3 omitted", raw["scope"] == worker and raw["uses_left"] == 1, scope=raw["scope"])


def scope(name, bearer):
    advertised = ok(invite + "-default", bearer=bearer)["role"]
    default = remember(ok(invite, {}, bearer))
    denied = {role: api(invite, {"role": role}, bearer)[0] for role in roles}
    record(name, advertised == "worker" and default["scope"] == worker and
           all(v == 403 for v in denied.values()), advertised=advertised,
           default=default["scope"], denied=denied)


def infrastructure():
    token = remember(ok("/v3/tokens", {"scope": "infrastructure"}))
    ok(f"/v3/tokens/{token['id']}:confirm", {})
    scope("infrastructure", token["value"])


class Website(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        reply = {}
        if self.path == "/hook":
            webhooks.append((dict(self.headers.items()), raw.decode()))
        elif self.path == "/link":
            body = json.loads(raw)
            if not body.get("check"):
                secret(self.headers["Authorization"].split()[-1])
                for a in body.get("answers", []):
                    answers[a["id"]] = a
                now = int(time.time() * 1000)
                requests = [dict(id=k, before=now+120000, method="GET" if k == "default" else "POST",
                                 path=invite + ("-default" if k == "default" else ""),
                                 body=None if k == "default" else {} if k == "omit" else {"role": k})
                            for k in ("default", "omit", *roles) if k not in answers]
                reply = dict(now=now, requests=requests)
        data = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def linked():
    config = dict(url=url + "/link", code=secret(uuid.uuid4().hex), scope="admin")
    token = secret("ncal_" + base64.urlsafe_b64encode(json.dumps(config).encode()).decode().rstrip("="))
    link = ok("/v3/links", dict(token=token))
    wait(lambda: len(answers) == 4, 30)
    statuses = {k: a["status"] for k, a in answers.items()}
    policy = json.loads(answers["default"]["body"]).get("role")
    grant = remember(json.loads(answers["omit"]["body"]))
    record("admin link", policy == "worker" and grant["scope"] == worker and
           statuses == dict(default=200, omit=201, auto=403, controller=403),
           advertised=policy, default=grant["scope"], statuses=statuses)
    ok("/v3/links/" + link["id"], method="DELETE")


def configure():
    global hook_secret
    hook_secret = secret(uuid.uuid4().hex)
    cluster.secrets.set("hook-key", hook_secret)
    hook = Webhook("audit", url=url + "/hook", secret=Secret("hook-key"), events=["machine.joined"])
    job = Job("capacity", image=image, on=["capacity.needed"], infrastructure=True,
              command=["sleep", "180"], reserved_cpu=0.25, reserved_memory="64Mi")
    # A provisioner requires bounds. The shortfall here is intentional.
    preview = cluster.deploy(hook, job, MachineScale(min=1, max=32), dry_run=True)
    plans.append(repr(preview) + json.dumps(preview._commit()))
    cluster.deploy(preview)
    bounds = cluster.machine_scale.get()
    record("controller responder and ordinary webhook", bounds.min == 1 and bounds.max == 32,
           reserved_millicores=250, min_workers=bounds.min, max_workers=bounds.max)


def ordinary_hook():
    headers, body = wait(lambda: webhooks and webhooks[0], 25)
    lower = {k.lower(): v for k, v in headers.items()}
    # A non-responder receives an event signature, never an API key.
    denied = {r: api(invite, {"role": r}, hook_secret)[0] for r in roles}
    record("ordinary webhook", "x-nca-signature" in lower and "authorization" not in lower
           and "machine.joined" in body and "nca_v1." not in body and "ncaj_" not in body
           and all(v == 401 for v in denied.values()), signed="x-nca-signature" in lower,
           auth_header="authorization" in lower, denied=denied)


def capacity():
    # In a full run the previous worker grants can already cover the lower bound.
    if not responders_only:
        cluster.deploy(MachineScale(min=16, max=32))

    def running():
        for i in ((1,) if responders_only else (1, 2)):
            for container in mx(i, "docker", "ps", "-q").stdout.split():
                env = mx(i, "docker", "inspect", "-f", "{{json .Config.Env}}", container).stdout
                variables = dict(item.split("=", 1) for item in json.loads(env) if "=" in item)
                if "capacity.needed" in variables.get("NCA_EVENT", "") and variables.get("NCA_API_KEY"):
                    return variables["NCA_API_KEY"]

    try:
        bearer = secret(wait(running))
    except TimeoutError:
        record("capacity job diagnostics", False,
               needed=int(sql(1, "select count(*) from event where type='capacity.needed'")),
               runs=int(sql(1, "select count(*) from run")))
        raise
    secret(bearer.split(".")[-1])
    scope("live capacity job", bearer)


def registration_controls():
    info = json.loads(sql(1, "select info from machine order by id limit 1"))
    info.update(hostname="retry", addresses=[ip[6]], advertise=ip[6] + ":7400", ingress=False, labels={})
    install = str(uuid.uuid4())
    raw = dict(info=info, csr_pem=csr(), install_id=install, expected_role="worker")

    def denied(name, token, body=raw, expected=401):
        status, response = api("/v3/join", body, token)
        record(name, status == expected and "control_plane" not in response
               and "cert_pem" not in response, status=status)

    inactive = remember(ok(invite, dict(role="auto")))
    denied("unconfirmed", inactive["bearer"])
    expired = remember(ok(invite, dict(role="auto", expires_in=2000)))
    ok(f"/v3/tokens/{expired['id']}:confirm", {})
    revoked = remember(ok(invite, dict(role="auto")))
    ok(f"/v3/tokens/{revoked['id']}:confirm", {})
    result = ok(f"/v3/tokens/{revoked['id']}", method="DELETE")
    record("revoke", result["revoked"])
    denied("revoked", revoked["bearer"])
    time.sleep(max(0, expired["expires_at"]/1000 - time.time()) + 0.1)
    denied("expired", expired["bearer"])
    token = remember(ok(invite, dict(role="auto")))
    ok(f"/v3/tokens/{token['id']}:confirm", {})
    bearer = token["bearer"]
    denied("altered", bearer[:-2] + ("B" if bearer[-2] == "A" else "A") + bearer[-1])
    status, _ = api("/v3/join", raw, bearer, discard=True)
    query = ("select m.id,m.block,i.control_plane,exists(select 1 from machine_automatic a "
             "where a.machine=m.id),t.uses_left from machine m join machine_identity i on m.id=i.machine "
             f"join token t on t.id=m.token where m.install_id='{install}'")
    before = sql(1, query)
    denied("wrong recipient", bearer, dict(raw, csr_pem=csr()), 409)
    denied("spent token replay", bearer, dict(raw, install_id=str(uuid.uuid4()), csr_pem=csr()))
    response = ok("/v3/join", raw, bearer)
    after = sql(1, query)
    expected = f"{response['machine']}|{response['block']}|0|0|0"
    record("lost reply, same narrowed enrollment", status == 200 and after == before == expected
           and "control_plane" not in response and bool(response.get("cert_pem")),
           discarded_status=status, same=after == before, registrations=len(after.splitlines()),
           decision=after.split("|")[2:], privileged="control_plane" in response)


def key_count(i):
    return int(sql(i, "select count(*) from identity where key in ('ca.key','worker_ca.key','data_key')"
                      " and length(value)>0", "local"))


def peer(i):
    private = secret(identity(i, "key.pem"))
    ctx = ApiKey.parse(owner).tls_context()
    with tempfile.NamedTemporaryFile(mode="w", dir="/dev/shm") as pem:
        pem.write(identity(i, "cert.pem") + "\n" + private)
        pem.flush()
        ctx.load_cert_chain(pem.name)
    return ctx, dict(installation=identity(i, "install_id"), csr=csr(private))


def valid_worker():
    join(3, worker_grant, "--role", "controller", reject="does not allow the requested machine role")
    r = join(2, candidate)
    record("eligible, initially untrusted", r["role"] == "worker" and r["constraint"] == "auto"
           and not r["voter"] and not key_count(2), role=r["role"], constraint=r["constraint"])


def promotion():
    tls, body = peer(2)
    mid = row(2)["id"]
    path = "/peer/v1/controller-activation"
    query = f"select generation from machine_promotion where machine='{mid}'"
    trusted = f"select control_plane from machine_identity where machine='{mid}'"
    # Preserve SWIM liveness. Only this machine's outbound API calls are blocked.
    # Stand in for its renewal client with its original mTLS identity.
    rule = ["OUTPUT", "-p", "tcp", "-d", ip[1], "--dport", "7400", "-j", "REJECT"]
    mx(2, "iptables", "-I", *rule)
    try:
        r = join(3, worker_grant)
        record("valid use after conflict", r["role"] == r["constraint"] == "worker")
        generation = int(wait(lambda: sql(1, query), 28))
        body["generation"] = generation
        bad_recipient = api(path, dict(body, csr=csr()), tls=tls)[0]
        other_tls, other = peer(3)
        wrong_worker = api(path, dict(other, generation=generation), tls=other_tls)[0]
        record("promotion recipient and worker controls", bad_recipient == wrong_worker == 403,
               other_csr=bad_recipient, worker=wrong_worker)
        delivery = ok(path, body, tls=tls)
        material = delivery.pop("keys")
        complete = all(material[name] for name in ("ca_key_pem", "worker_ca_key_pem", "data_key"))
        del material
        current = int(sql(1, query))
        stale = api(path, body, tls=tls)[0]
        wrong = api(path, dict(body, installation=str(uuid.uuid4()), generation=current), tls=tls)[0]
        record("delivery interrupted before persistence", complete and current > generation and
               delivery["installation"] == body["installation"] and delivery["generation"] == generation
               and sql(1, trusted) == "1" and key_count(2) == 0, delivered=complete,
               consumed=generation, next_generation=current, trusted=int(sql(1, trusted)), stored=key_count(2))
        record("reject stale generation and wrong installation", stale == wrong == 403 and
               sql(1, query) == str(current), stale=stale, wrong_installation=wrong)
        mx(2, "systemctl", "restart", "nca")
        record("restart while isolated", sql(1, trusted) == "1" and sql(1, query) == str(current)
               and key_count(2) == 0 and identity(2, "install_id") == body["installation"],
               trusted=int(sql(1, trusted)), stored=key_count(2))
    finally:
        mx(2, "iptables", "-D", *rule)
    wait(lambda: not sql(1, query) and key_count(2) == 3 and row(2)["raft_role"] == "learner")
    confirms = int(sql(1, "select count(*) from log where cast(entry as text) like '%confirm_controller%'", "raft"))
    record("one activation after recovery", confirms == 1 and row(2)["id"] == mid and
           row(2)["role"] == "controller" and identity(2, "install_id") == body["installation"]
           and sql(1, trusted) == "1", confirmed=confirms, stored=key_count(2), trusted=int(sql(1, trusted)))


def narrow():
    r = join(4, narrowed, "--role", "worker")
    record("auto narrowed", r["role"] == r["constraint"] == "worker", constraint=r["constraint"])


def mandatory():
    if not plans:
        raise RuntimeError("no controller reservation")
    join(5, required, "--role", "controller", "--reserve-cpu", "256", reject="250 more millicores")
    r = join(5, required, "--role", "controller")
    expected = (1,) if responders_only else (1, 2, 5)
    votes = wait(lambda: (v := ok("/v3/cluster/status")["voter_ids"]) and len(v) == len(expected) and v)
    record("sufficient resources", r["role"] == r["constraint"] == "controller" and
           key_count(5) == 3 and sorted(votes) == sorted(row(i)["id"] for i in expected),
           role=r["role"], stored=key_count(5), votes=len(votes))


def workers():
    for i in (3, 4):
        r = row(i)
        entries = int(sql(i, "select count(*) from log", "raft"))
        records = int(sql(i, "select (select count(*) from machine)+(select count(*) from token)"
                             "+(select count(*) from secret)+(select count(*) from resource)"))
        record(f"worker {i}", r["role"] == r["constraint"] == "worker" and not r["voter"]
               and r["raft_role"] is None and not entries and not records and key_count(i) == 0,
               privileged_keys=key_count(i), replicated_rows=records, log_entries=entries, vote=r["voter"])


def redaction():
    for name in ("ca.key", "worker_ca.key", "data_key"):
        value = secret(identity(1, name))
        if name != "data_key":
            secret(value.splitlines()[1])
    patterns = sensitive | {"-----BEGIN PRIVATE KEY-----", "ncaj_"}
    # Read operations as text to catch plaintext even inside JSON blobs.
    sources = {"events": sql(1, "select data from event"),
               "operations": sql(1, "select cast(entry as text) from log", "raft"),
               "receipts": sql(1, "select response from idempotency"),
               "plans": "\n".join(plans) + sql(1, "select declared from decl"),
               "callbacks": json.dumps(webhooks) if webhooks else ""}
    for i in ((1, 5) if responders_only else range(1, 6)):
        sources[f"journal {i}"] = mx(i, "journalctl", "--no-pager", "-u", "nca", "-o", "cat").stdout
    for name, source in sources.items():
        matches = sum(1 for p in patterns if p and p in source)
        record(name, bool(source) and not matches, bytes=len(source.encode()), hits=matches)


def main():
    global url, key, owner, cluster
    server = http.server.ThreadingHTTPServer((subnet + ".1", 0), Website)
    sslserver = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sslserver.load_cert_chain("server.crt", "server.key")
    server.socket = sslserver.wrap_socket(server.socket, server_side=True)
    url = "https://%s:%d" % server.server_address
    threading.Thread(target=server.serve_forever, daemon=True).start()
    owner = secret(cli(1, "setup", "--name", "vctl002", "--advertise", ip[1] + ":7400")["api_key"])
    secret(owner.split(".")[-1])
    key = ApiKey.parse(owner)
    cluster = Cluster(ip[1] + ":7400", api_key=owner)
    if responders_only:
        global required
        required = remember(cli(1, "machine", "invite", "--role", "controller"))
        checks = (configure, capacity, mandatory, ordinary_hook, redaction)
    else:
        checks = (defaults, infrastructure, linked, configure, valid_worker, promotion, ordinary_hook,
                  narrow, capacity, mandatory, workers, registration_controls, redaction)
    for check in checks:
        attempt(check)
    server.shutdown()
    cluster.close()


attempt(main)
sys.exit(bool(failed))
