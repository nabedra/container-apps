#!/usr/bin/env python3
"""SEC-046: a worker can decrypt only the secret versions and registry logins of its own current assignment.

    check.py all            every phase, in order (what run.sh runs)
    check.py PHASE ...      one or more phases: facts setup delivery denial rotate end reassign reference logs

Cluster (up.sh): controllers m1 m2 m4, workers m3 (W1, label w=w1) and m5 (W2, label w=w2), two private registries with a
login (172.31.<n>.27:5001 for W1, .28:5002 for W2). W1 has app1 and job1 (secret sec046-s1, login password secret
sec046-reg1pw, image of registry 1); W2 has app2 and job2 (sec046-s2, sec046-reg2pw, registry 2); each is pinned to its worker
by machine label. Every value is random at run time and lives only in the private store ($LIVE_WORK/sec046-private, 0700,
outside the repository) and in this process; reports name a value only by its label (S1v1 is version 1 of secret 1, R1p2 the
second password of login 1, S1ct the ciphertext of secret 1 as the controllers store it).

Standard library plus ``cryptography``; the helpers of SEC-005 (docker exec, HTTPS with a client certificate, needle forms,
file / sqlite / journal / daemon-memory searches) are imported, not copied.
"""
import base64
import collections
import hashlib
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "SEC-005"))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import lib as L  # noqa: E402  (helpers/SEC-005/lib.py)
import live  # noqa: E402

L.STORE = os.path.join(live.WORK, "sec046-private")
L.SECRETS = os.path.join(L.STORE, "secrets.json")
STATE = os.path.join(L.STORE, "state.json")
OUT = os.environ.get("SEC046_OUT") or os.path.join(HERE, "out")
VH = {"x-nca-daemon-version": "1.2.2"}
CTRLS = ["m1", "m2", "m4"]
WORKER = {"W1": "m3", "W2": "m5"}
OWNS = {"W1": ("S1", "R1"), "W2": ("S2", "R2")}   # label prefixes of what each worker's own assignment uses
OTHER = {"W1": "W2", "W2": "W1"}
SEARCH_DIRS = L.SEARCH_DIRS + ["/var/lib/docker/containers", "/dev/shm"]   # /dev/shm: where a secret bound to a file is put for the container
MiB = 1 << 20
PEER = "/peer/v1/assignment-secrets"
VIEW = "/peer/v1/view?cursor=0&base=0&sections=0&reach=0"

_fails = []
_decisions = []


# ------------------------------------------------------------------ output

def log(*a):
    print(*a, flush=True)


def result(name, ok, detail=""):
    log(("HOLDS " if ok else "FAILS ") + name + (" | " + detail if detail else ""))
    if not ok:
        _fails.append(name)
    return ok


def info(name, detail=""):
    log("INFO  " + name + (" | " + detail if detail else ""))


def out_path(name):
    os.makedirs(OUT, exist_ok=True)
    return os.path.join(OUT, name)


def dump(name, obj):
    with open(out_path(name), "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True, default=str)


def load_state():
    return json.load(open(STATE)) if os.path.exists(STATE) else {}


def save_state(st):
    L.store()
    fd = os.open(STATE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(st, f)


def wait_for(desc, pred, timeout=180, every=3):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = pred()
            if last:
                return last
        except Exception as e:  # the cluster may still be coming up
            last = e
        time.sleep(every)
    raise TimeoutError(f"{desc}: {last}")


# ------------------------------------------------------------------ values and needles

class Values:
    """label -> value, in the private store. ``needles`` never leaves this process."""

    def __init__(self):
        self.s = L.Secrets()

    def put(self, label, value):
        self.s.put("val:" + label, value)

    def get(self, label):
        return self.s.get("val:" + label)

    def labels(self):
        return sorted(k[4:] for k in self.s.d if k.startswith("val:"))

    def needles(self, prefixes=None):
        out = {}
        for label in self.labels():
            if prefixes and not label.startswith(tuple(prefixes)):
                continue
            v = self.get(label)
            out.update(L.secret_needles(v if isinstance(v, bytes) else v.encode(), label))
        return out


def rand_value(prefix):
    return prefix + "-" + base64.urlsafe_b64encode(os.urandom(30)).decode()   # 44 random characters after the prefix


def count_labels(data, needles):
    """{label: count} of the needles found in ``data`` (bytes)."""
    out = collections.Counter()
    for name, c in L.scan_bytes(data, needles).items():
        out[L.group_of(name)] += c
    return dict(out)


def foreign(who):
    """The label prefixes the worker ``who`` must never get: the other worker's."""
    return OWNS[OTHER[who]]


def sanitize(js, vals):
    """A JSON answer with every known value replaced by its label and every unknown long string flagged."""
    rev = {}
    for label in vals.labels():
        v = vals.get(label)
        rev[v if isinstance(v, str) else v.decode()] = label
    for n, u in users().items():
        rev[u] = f"R{n}user"

    def walk(x):
        if isinstance(x, dict):
            return {k: walk(v) for k, v in x.items()}
        if isinstance(x, list):
            return [walk(v) for v in x]
        if isinstance(x, str):
            if x in rev:
                return f"<{rev[x]}>"
            if len(x) >= 24 and not x.startswith(("172.", "/")) and not re.fullmatch(r"[0-9a-f]{64}", x):
                return "<unlabelled value>"
        return x
    return walk(js)


# ------------------------------------------------------------------ the cluster

def admin():
    return live.api_key()


def api(machine, method, path, body=None, headers=None):
    st, _, b = L.https(machine, method, path, bearer=admin(), body=json.dumps(body) if body is not None else None, headers=headers)
    try:
        return st, json.loads(b)
    except ValueError:
        return st, b


def machine_id(m):
    return L.identity_row(m, "machine_id").decode()


_ctx = {}


def ctx_of(m, fresh=False):
    """TLS context with the machine's own certificate and key (read from its local.db, held in memory only)."""
    if fresh or m not in _ctx:
        _ctx[m] = L.tls_context(L.identity_row(m, "cert.pem"), L.identity_row(m, "key.pem"))
    return _ctx[m]


def peer(asker, ctrl, method, path, body=None):
    st, h, b = L.https(ctrl, method, path, ctx=ctx_of(asker), headers=VH, body=body if body is None or isinstance(body, (str, bytes)) else json.dumps(body))
    return st, b


def view_of(asker, ctrl="m2", path=VIEW):
    st, b = peer(asker, ctrl, "GET", path)
    if st != 200:
        return st, None, b
    v = json.loads(b)
    data = v.get("data", v)
    full = data.get("full") if isinstance(data.get("full"), dict) else data
    return st, full, b


def allocations(asker):
    """The allocations in the asker's own view: (instance, generation, allocated_at, state, status, secret_versions, image_auth)."""
    st, full, b = view_of(asker)
    assert st == 200, (asker, st)
    return [dict(instance=a["record"]["instance"], generation=a["record"]["generation"], allocated_at=a["record"]["allocated_at"],
                 state=a["record"]["state"], status=a["record"]["status"], machine=a["record"]["machine"],
                 secret_versions=a.get("secret_versions"), app_secrets=a.get("app_secrets"), image_auth=a.get("image_auth"),
                 job=bool(a.get("job"))) for a in (full or {}).get("allocations", [])]


def alloc_id(a):
    return {"instance": a["instance"], "generation": a["generation"], "allocated_at": a["allocated_at"]}


def alloc_name(a):
    return f"{a['instance']}#g{a['generation']}@{a['allocated_at']}"


def machine_list():
    st, js = api("m2", "GET", "/v3/machines")
    return js["items"]


def deploy(resources):
    st, body = api("m2", "POST", "/v3/deploy", {"resources": resources}, headers={"Idempotency-Key": f"s46-{time.time_ns()}"})
    return st, body


def image(n, kind, vals_users):
    fx = json.load(open(os.path.join(L.STORE, "fixture.json")))
    return {"ref": fx["images"][f"w{n}-{kind}"]["ref"],
            "credentials": {"type": "login", "username": vals_users[str(n)], "password": {"secret": f"sec046-reg{n}pw"}}}


def users():
    return {k: v["user"] for k, v in json.load(open(os.path.join(L.STORE, "creds.json"))).items()}


def app_spec(n, app_id=None, secret=None, env=None, kind="app"):
    secret = secret or f"sec046-s{n}"
    e = {f"S{n}VAL": {"secret": secret}}
    e.update(env or {})
    return {"kind": "app", "spec": {"id": app_id or f"app{n}", "image": image(n, kind, users()), "command": ["sleep", "3600"],
                                    "port": None, "reserved_cpu": 0.1, "reserved_memory": 64 * MiB, "env": e, "files": {"/run/sec046/secret": {"secret": secret}},
                                    "requires": {"w": f"w{n}"}}}


def job_spec(n):
    return {"kind": "job", "spec": {"id": f"job{n}", "image": image(n, "job", users()), "command": ["sleep", "3000"],
                                    "reserved_cpu": 0.1, "reserved_memory": 64 * MiB, "env": {f"S{n}VAL": {"secret": f"sec046-s{n}"}},
                                    "files": {"/run/sec046/secret": {"secret": f"sec046-s{n}"}}, "requires": {"w": f"w{n}"}}}


def secret_set(name, value):
    rc, out, err = L.dx("m1", f"nca --json secret set {name} --value-stdin", input=value.encode())
    js = json.loads(out) if rc == 0 else {}
    return rc, js.get("version")


def app_ready(app_id, n=1):
    st, js = api("m2", "GET", f"/v3/apps/{app_id}/status")
    return st == 200 and js.get("ready_pods", 0) >= n


def trigger(job_id):
    st, js = api("m2", "POST", f"/v3/jobs/{job_id}/runs", {})
    assert st in (200, 201), (st, js)
    return js["id"]


def run_state(run_id):
    st, js = api("m2", "GET", f"/v3/runs/{run_id}")
    return js.get("state") if st == 200 else None


# ------------------------------------------------------------------ ciphertext as the controllers store it

def ciphertexts(vals, st):
    """Needles of the sealed copies of the secrets in the controllers' state (ciphertext only, from m1's state.db): S1ct, S2ct,
    R1ct, R2ct, one needle set for every stored version. Kept in memory."""
    names = {"S1": "sec046-s1", "S2": "sec046-s2", "R1": "sec046-reg1pw", "R2": "sec046-reg2pw"}
    out = {}
    for label, name in names.items():
        rows = []
        for table in ("secret", "secret_version"):
            rc, o, _ = L.dxs("m1", f"sqlite3 /var/lib/nca/state.db \"select hex(ciphertext) from {table} where name='{name}'\"")
            rows += [bytes.fromhex(x) for x in o.split()]
        for i, ct in enumerate(sorted(set(rows))):
            for form, n in L.needle_forms(ct).items():
                out[f"{label}ct/{form}.{i}"] = n
    return out


# ------------------------------------------------------------------ searches

def host_pid_of(machine, inner_pid, comm):
    r = subprocess.run(["docker", "top", L.ctr(machine), "-eo", "pid,comm"], capture_output=True, text=True)
    for line in r.stdout.splitlines()[1:]:
        hp, _, c = line.strip().partition(" ")
        if c.strip() != comm:
            continue
        try:
            for l in open(f"/proc/{hp}/status"):
                if l.startswith("NSpid:"):
                    ns = l.split()[1:]
                    if len(ns) >= 2 and int(ns[-1]) == inner_pid:
                        return int(hp)
        except OSError:
            continue
    return None


def scan_memory_of(machine, comm, needles, hits, tag):
    rc, out, _ = L.dxs(machine, f"pgrep -x {comm} | head -1")
    inner = int(out.strip())
    hp = host_pid_of(machine, inner, comm)
    if hp is None:
        raise RuntimeError(f"{machine}: host pid of {comm} {inner} not found")
    payload = json.dumps({k: base64.b64encode(v).decode() for k, v in needles.items()}).encode()
    r = subprocess.run(["sudo", "-n", sys.executable, "-I", os.path.join(HERE, "..", "SEC-005", "memscan.py"), str(hp)], input=payload,
                       capture_output=True, timeout=900)
    if r.returncode:
        raise RuntimeError(f"memscan {comm}: {r.stderr.decode()[:300]}")
    res = json.loads(r.stdout)
    hits.add(f"{tag}:memory-{comm}", f"{comm} pid {inner} (host {hp})", res["found"], res["bytes"])
    return res


def inner_docker(machine, needles, hits, tag):
    """`docker inspect` of every container of the machine's inner Docker, running or not (a container's environment is there)."""
    rc, out, _ = L.dxs(machine, "docker ps -aq")
    rows = []
    for i in out.split():
        rc, ins, _ = L.dx(machine, f"docker inspect {i}")
        js = json.loads(ins)[0] if rc == 0 else {}
        found = L.scan_bytes(ins, needles)
        hits.add(f"{tag}:inner-docker", js.get("Name", i), found, len(ins))
        rows.append({"container": js.get("Name", i).lstrip("/"), "state": js.get("State", {}).get("Status"),
                     "image": js.get("Config", {}).get("Image"), "labels": sorted(set(L.group_of(k) for k in found))})
    return rows


def open_cache(machine, vals_needles, keys):
    """The rows of the worker's sealed secret cache, opened with the worker's own cache key: [{instance, generation, allocated_at,
    labels (counts), env vars, registry present}]; also whether each row opens with each of ``keys`` (name -> 32 bytes)."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    rc, o, _ = L.dxs(machine, "sqlite3 /var/lib/nca/local.db \"select instance||'|'||generation||'|'||allocated_at||'|'||hex(ciphertext) from worker_secret_cache\"")
    own = L.identity_row(machine, "worker_secret_cache_key")
    rows = []
    for line in o.split():
        inst, gen, at, hx = line.split("|")
        ct = bytes.fromhex(hx)
        row = {"instance": inst, "generation": int(gen), "allocated_at": int(at), "bytes": len(ct), "opens_with": {}}
        for name, key in {"own cache key": own, **keys}.items():
            try:
                plain = AESGCM(key).decrypt(ct[:12], ct[12:], None)
                row["opens_with"][name] = True
                if name == "own cache key":
                    js = json.loads(plain)
                    row["labels"] = count_labels(plain, vals_needles)
                    row["env_vars"] = sorted(js.get("environment", {}))
                    row["files"] = sorted(js.get("files", {}))
                    row["registry"] = bool(js.get("registry"))
            except (InvalidTag, ValueError):
                row["opens_with"][name] = False
        rows.append(row)
    return rows


def vault_key():
    raw = L.identity_row("m1", "data_key")
    return base64.b64decode(raw) if len(raw) == 44 else raw


def search(machine, tag, needles, vals_needles=None, memory=True, keys=None):
    """Everything a machine keeps, searched for ``needles``: the files under /var/lib/nca, /etc/nca, /run/nca and the inner
    Docker's container directories (WAL files included; every sqlite database also as a text dump), the machine's whole journal
    and journal files, `docker inspect` of every container, the sealed cache opened with the worker's own key, and, apart, the
    memory of the nca daemon and of the inner dockerd. Returns {"summary": Hits.summary(), "containers": [...], "cache": [...]}."""
    h = L.Hits()
    L.scan_files(machine, needles, h, tag, dirs=SEARCH_DIRS)
    L.scan_journal(machine, needles, h, tag)
    containers = inner_docker(machine, needles, h, tag)
    cache = open_cache(machine, vals_needles or needles, keys or {})
    for row in cache:
        h.add(f"{tag}:cache-opened", f"{row['instance']}#g{row['generation']}@{row['allocated_at']}", row.get("labels", {}) and
              {f"{k}/plain": v for k, v in row["labels"].items()}, row["bytes"])
    if memory:
        scan_memory_of(machine, "nca", needles, h, tag)
        scan_memory_of(machine, "dockerd", needles, h, tag)
    return {"summary": h.summary(), "containers": containers, "cache": cache, "hits": h}


def totals(res, label_prefixes, where=None):
    """Per source kind (files, sqlite-dump, journal, journal-files, inner-docker, cache-opened, memory-nca, memory-dockerd) the
    count of matches of the labels that start with the prefixes."""
    out = collections.Counter()
    for src, s in res["summary"].items():
        parts = src.split(":")
        kind = parts[1] if parts[1] != "files" else "files:" + parts[2]
        for label, d in s["groups"].items():
            if label.startswith(tuple(label_prefixes)):
                out[kind] += d["count"]
    return dict(out)


def slim(res):
    return {"sources": {k: {"items": v["items"], "bytes": v["bytes"], "groups": {g: d["count"] for g, d in v["groups"].items()}}
                        for k, v in res["summary"].items()}, "containers": res["containers"],
            "cache": [{k: v for k, v in r.items()} for r in res["cache"]]}


# ------------------------------------------------------------------ the authorization decisions

class Decider:
    def __init__(self, vals, needles):
        self.vals, self.needles = vals, needles

    def ask(self, stage, asker_name, ctrl, kind, target, alloc, expect=None):
        """POST assignment-secrets with the asker's own certificate. Records the decision: status, error, labels of the values in
        the answer (never the values)."""
        asker = WORKER[asker_name]
        t = time.time()
        st, b = peer(asker, ctrl, "POST", PEER, alloc)
        try:
            js = json.loads(b)
        except ValueError:
            js = None
        labels = count_labels(b, self.needles)
        err = (js or {}).get("error") if isinstance(js, dict) else None
        rec = {"stage": stage, "asker": asker_name, "controller": ctrl, "kind": kind, "target": target, "allocation": alloc, "status": st,
               "error": err and {"code": err.get("code"), "message": err.get("message")}, "bytes": len(b), "labels_in_answer": labels,
               "answer": self.vals_safe(js) if st == 200 else None, "ms": int((time.time() - t) * 1000)}
        _decisions.append(rec)
        return rec

    def vals_safe(self, js):
        return sanitize(js, self.vals)


def write_decisions():
    if not _decisions:      # a phase of another process (scrub) must not empty the file
        return
    with open(out_path("decisions.jsonl"), "w") as f:
        for r in _decisions:
            f.write(json.dumps(r, sort_keys=True) + "\n")


def guesses(a, own_other):
    """Allocation ids built from a real one of the other worker: the id itself and the near misses."""
    g, t, i = a["generation"], a["allocated_at"], a["instance"]
    out = [("exact", i, g, t), ("generation-1", i, max(g - 1, 0), t), ("generation+1", i, g + 1, t), ("allocated_at-1", i, g, max(t - 1, 0)),
           ("allocated_at+1", i, g, t + 1), ("generation+1,allocated_at+1", i, g + 1, t + 1), ("generation 0", i, 0, t), ("allocated_at 0", i, g, 0)]
    if "/" in i:
        head, _, idx = i.rpartition("/")
        out.append(("other ordinal", f"{head}/{int(idx) + 1 if idx.isdigit() else 1}", g, t))
    if own_other:
        out.append(("generation and allocated_at of an own allocation", i, own_other["generation"], own_other["allocated_at"]))
    return out


# ------------------------------------------------------------------ phases

def phase_facts():
    st = load_state()
    ms = machine_list()
    info("machines", json.dumps([{k: m.get(k) for k in ("id", "role", "state", "labels")} for m in ms], sort_keys=True))
    cs = {m: L.identity_keys(m) for m in ("m3", "m5")}
    for m, ks in cs.items():
        result(f"{m}: the worker's identity rows hold no ca.key, worker_ca.key or data_key (SEC-005 shows the same on the join path)",
               not any(k in ks for k in ("ca.key", "worker_ca.key", "data_key")) and "worker_secret_cache_key" in ks, f"rows {ks}")
    rc, js, err = L.nca_json("m1", "cluster status")
    voters = js.get("voter_ids") if js else None
    result("three control-plane voters and two workers", voters is not None and len(voters) == 3 and sum(1 for m in ms if m["role"] == "worker") == 2,
           f"voters {voters}, workers {[m['id'] for m in ms if m['role'] == 'worker']}")
    st["machine_ids"] = {m: machine_id(m) for m in ("m1", "m2", "m3", "m4", "m5")}
    save_state(st)


def phase_setup():
    st = load_state()
    vals = Values()
    cr = json.load(open(os.path.join(L.STORE, "creds.json")))
    vals.put("S1v1", rand_value("s1v"))
    vals.put("S2v1", rand_value("s2v"))
    vals.put("R1p1", cr["1"]["password"])
    vals.put("R2p1", cr["2"]["password"])
    for name, label in (("sec046-s1", "S1v1"), ("sec046-s2", "S2v1"), ("sec046-reg1pw", "R1p1"), ("sec046-reg2pw", "R2p1")):
        rc, ver = secret_set(name, vals.get(label))
        result(f"secret {name} stored (value {label})", rc == 0 and ver == 1, f"exit {rc}, version {ver}")
    resources = [app_spec(1), job_spec(1), app_spec(2), job_spec(2)]
    s, body = deploy(resources)
    result("app1, job1 (pinned to W1) and app2, job2 (pinned to W2) deployed with a private image each", s == 200, f"status {s}" + ("" if s == 200 else f" {str(body)[:300]}"))
    wait_for("app1 ready", lambda: app_ready("app1"), 240, 3)
    wait_for("app2 ready", lambda: app_ready("app2"), 240, 3)
    runs = {}
    for n in (1, 2):
        runs[n] = trigger(f"job{n}")
    wait_for("both job runs running", lambda: all(run_state(r) == "running" for r in runs.values()), 240, 3)
    st["runs"] = {str(n): r for n, r in runs.items()}
    info("pods and runs", json.dumps({"app1 ready": True, "app2 ready": True, "runs": st["runs"]}))
    # where they run
    for n in (1, 2):
        pods = api("m2", "GET", f"/v3/apps/app{n}/pods")[1]
        items = pods.get("items", pods)
        on = items[0].get("machine") or items[0].get("machine_id")
        result(f"app{n} runs on W{n} ({WORKER['W%d' % n]}), its job run on the same worker", on == machine_id(WORKER["W%d" % n]),
               f"pod machine {on}, W{n} machine {machine_id(WORKER['W%d' % n])}")
    st["need"] = {}
    save_state(st)
    # ciphertext needles
    ct = ciphertexts(vals, st)
    info("ciphertext of the stored secrets, as the controllers keep them", f"{len({k.split('/')[0] for k in ct})} needle groups, {len(ct)} needles")


def all_needles(vals):
    """The values of every label, the sealed copies of the secrets as the controllers keep them (S1ct ...), and the vault key (VKraw: 32
    bytes, VKb64: the 44 characters it is stored in on a controller)."""
    n = vals.needles()
    n.update(ciphertexts(vals, None))
    vk = vault_key()
    n.update(L.secret_needles(vk, "VKraw"))
    n.update(L.secret_needles(base64.b64encode(vk), "VKb64"))
    return n


def phase_delivery():
    """Valid allocations on each worker: the route answers the worker's own values and nothing else; the container has them."""
    st = load_state()
    vals = Values()
    nd = all_needles(vals)
    dec = Decider(vals, nd)
    for who, m in WORKER.items():
        n = who[1]
        own = OWNS[who]
        allocs = allocations(m)
        info(f"{who} view", json.dumps([f"{alloc_name(a)} {a['state']}/{a['status']} versions {a['secret_versions']} auth {a['image_auth']} job {a['job']}" for a in allocs]))
        st[f"{who}_allocs"] = allocs
        kinds = {"pod": [a for a in allocs if not a["job"]], "job run": [a for a in allocs if a["job"]]}
        for kind, lst in kinds.items():
            result(f"{who} has an active {kind} allocation", any(a["state"] == "active" for a in lst), f"{[alloc_name(a) for a in lst]}")
            for a in [x for x in lst if x["state"] == "active"]:
                labs = []
                for c in CTRLS:
                    r = dec.ask("delivery", who, c, f"own {kind}", alloc_name(a), alloc_id(a))
                    labs.append((c, r["status"], tuple(sorted(r["labels_in_answer"].items()))))
                want = {f"S{n}v1": 2, f"R{n}p1": 1}   # the secret twice: once in the environment, once as a file
                ok = all(s == 200 and dict(l) == want for _, s, l in labs)
                result(f"{who}: the route answers its {kind} allocation with its own secret and registry login only, on every controller",
                       ok, f"{alloc_name(a)}: " + "; ".join(f"{c} {s} {dict(l)}" for c, s, l in labs) + f" (wanted {want})")
        # container
        res = search(m, f"{who}-delivery", nd, vals.needles(), memory=False)
        cont = {c["container"]: c["labels"] for c in res["containers"]}
        info(f"{who}: containers and the labels found in their configuration", json.dumps(cont))
        result(f"{who}: the pod's and the run's containers hold {OWNS[who][0]}v1 in their environment and no value of the other worker",
               sum(1 for c in res["containers"] if f"S{n}v1" in c["labels"]) >= 2 and
               not any(l.startswith(foreign(who)) for c in res["containers"] for l in c["labels"]), json.dumps(cont))
        shm = totals(res, (f"S{n}",)).get("files:/dev/shm", 0)
        result(f"{who}: a secret bound to a file is on the worker's tmpfs (/dev/shm/nca-workload-files), the only place on the file system that holds it in the clear besides the container's configuration", shm >= 1,
               f"matches of S{n}v1 under /dev/shm: {shm}; all places {totals(res, (f'S{n}',))}")
        result(f"{who}: the sealed cache holds only {who}'s own allocations and opens with {who}'s own key", bool(res["cache"]) and all(
            r["opens_with"].get("own cache key") and not r["opens_with"].get("vault key") and not r["opens_with"].get("the other worker's cache key")
            for r in open_cache(m, vals.needles(), {"vault key": vault_key(), "the other worker's cache key": L.identity_row(WORKER[OTHER[who]], "worker_secret_cache_key")})
        ), "rows " + json.dumps([(r["instance"], r["generation"], r["allocated_at"], r.get("labels")) for r in res["cache"]]))
    save_state(st)
    log_registries("after delivery")


def log_registries(tag):
    """Who used each registry's login so far: authorized and refused requests by remote address (from the registry's own log)."""
    out = {}
    for n in (1, 2):
        r = subprocess.run(["docker", "logs", f"{live.PREFIX}-reg{n}"], capture_output=True, text=True)
        c = collections.Counter()
        for line in (r.stdout + r.stderr).splitlines():
            if not line.startswith("{"):
                continue
            try:
                j = json.loads(line)
            except ValueError:
                continue
            addr = j.get("http.request.remoteaddr", "").split(":")[0]
            if j.get("msg") == "authorized request":
                c[f"{addr} authorized"] += 1
            elif j.get("http.response.status") == 401:
                c[f"{addr} 401"] += 1
        out[f"registry {n}"] = dict(c)
    ips = {machine_id(m): live.ip_of(m) for m in ("m1", "m2", "m3", "m4", "m5")}
    info(f"{tag}: requests to each registry by remote address (W1 = {live.ip_of('m3')}, W2 = {live.ip_of('m5')}, controllers {live.ip_of('m1')} {live.ip_of('m2')} {live.ip_of('m4')})", json.dumps(out, sort_keys=True))
    return out


def registry_probe(n, password):
    """HTTP status of `GET /v2/` on registry n with the stored user name and ``password`` (HTTPS, certificate not verified: the
    request goes to the loopback port the container publishes)."""
    import ssl
    import urllib.error
    import urllib.request
    port = subprocess.run(["docker", "port", f"{live.PREFIX}-reg{n}", f"{5000 + n}/tcp"], capture_output=True, text=True).stdout.splitlines()[0]
    user = json.load(open(os.path.join(L.STORE, "creds.json")))[str(n)]["user"]
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    req = urllib.request.Request(f"https://{port}/v2/", headers={"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()})
    try:
        return urllib.request.urlopen(req, context=ctx, timeout=10).status
    except urllib.error.HTTPError as e:
        return e.code


def digest_ref(n, kind):
    """The image of worker n as a machine stores it after a pull by digest (repository@digest), for `docker rmi`."""
    fx = json.load(open(os.path.join(L.STORE, "fixture.json")))
    im = fx["images"][f"w{n}-{kind}"]
    return im["ref"].rsplit(":", 1)[0] + "@" + im["digest"]


def registry_hits(n, ip, since):
    """(manifest and blob requests served, authorization warnings) that registry n logged for ``ip`` at or after ``since`` (epoch seconds).
    A pull always begins with an unauthenticated `GET /v2/` that is answered 401 and logged as a warning, so the warnings are not refusals."""
    import calendar
    r = subprocess.run(["docker", "logs", f"{live.PREFIX}-reg{n}"], capture_output=True, text=True)
    ok = bad = 0
    for line in (r.stdout + r.stderr).splitlines():
        if not line.startswith("{"):
            continue
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if j.get("http.request.remoteaddr", "").split(":")[0] != ip:
            continue
        m = re.match(r"(\d+)-(\d+)-(\d+)T(\d+):(\d+):(\d+)", j.get("time", ""))
        if not m or calendar.timegm(tuple(int(x) for x in m.groups()) + (0, 0, 0)) < since:
            continue
        uri = j.get("http.request.uri", "")
        if j.get("msg") == "response completed" and j.get("http.response.status") == 200 and ("/manifests/" in uri or "/blobs/" in uri):
            ok += 1       # a manifest or a blob is served only to a request that passed the login
        elif j.get("msg", "").startswith("error authorizing context"):
            bad += 1      # includes the unauthenticated challenge a pull starts with
    return ok, bad


def requests_against(who, stage, vals, nd, owner_allocs, sweep=False):
    """What ``who`` can get with its certificate that concerns the other worker's assignment. Every request goes to all three
    controllers. Returns the counters used by the checks."""
    dec = Decider(vals, nd)
    other = OTHER[who]
    mine = [a for a in allocations(WORKER[who]) if a["state"] == "active"]
    own_other = mine[0] if mine else None
    n_req, status, leaked = 0, collections.Counter(), []
    for a in owner_allocs:
        for kind, inst, gen, at in guesses(a, own_other):
            for c in CTRLS:
                r = dec.ask(stage, who, c, f"{kind} of {other}'s {a['instance']}", alloc_name(a), {"instance": inst, "generation": gen, "allocated_at": at})
                n_req += 1
                status[(r["status"], (r["error"] or {}).get("message"))] += 1
                if r["labels_in_answer"] or r["status"] == 200:
                    leaked.append((c, kind, alloc_name(a), r["status"], r["labels_in_answer"]))
    # malformed and out-of-protocol requests
    for kind, body in (("extra field version", {"instance": owner_allocs[0]["instance"], "generation": 1, "allocated_at": 1, "version": 1}),
                       ("extra field secret", {"instance": owner_allocs[0]["instance"], "generation": 1, "allocated_at": 1, "secret": "x"}),
                       ("empty", {})):
        for c in CTRLS:
            r = dec.ask(stage, who, c, kind, "-", body)
            n_req += 1
            status[(r["status"], (r["error"] or {}).get("message", "")[:60])] += 1
            if r["labels_in_answer"] or r["status"] == 200:
                leaked.append((c, kind, "-", r["status"], r["labels_in_answer"]))
    if sweep:
        top = max(a["allocated_at"] for a in owner_allocs) + 40
        targets = sorted({a["instance"] for a in owner_allocs if not a["job"]})
        for c in CTRLS:
            for inst in targets:
                for gen in range(1, 5):
                    for at in range(1, top):
                        st_, b = peer(WORKER[who], c, "POST", PEER, {"instance": inst, "generation": gen, "allocated_at": at})
                        n_req += 1
                        status[(st_, "sweep")] += 1
                        lab = count_labels(b, nd)
                        if st_ == 200 or lab:
                            leaked.append((c, "sweep", f"{inst} g{gen} @{at}", st_, lab))
    return {"requests": n_req, "status": {f"{k[0]} {k[1]}": v for k, v in status.items()}, "leaked": leaked}


def view_checks(who, stage, vals, nd):
    """The worker's view through every controller, full and a delta: only its own allocations, no secret section, no value or ciphertext
    of the other worker."""
    m = WORKER[who]
    other = OTHER[who]
    seen = []
    bad = []
    mid = machine_id(m)
    for c in CTRLS:
        st_, full, b = view_of(m, c)
        labs = count_labels(b, nd)
        foreign_labs = {k: v for k, v in labs.items() if k.startswith(foreign(who))}
        foreign_allocs = [a["record"]["instance"] for a in (full or {}).get("allocations", []) if a["record"]["machine"] != mid]
        seen.append((c, st_, len(b), len((full or {}).get("allocations", [])), foreign_allocs, (full or {}).get("secrets"), foreign_labs))
        if st_ != 200 or foreign_labs or foreign_allocs or (full or {}).get("secrets"):
            bad.append(seen[-1])
        v = json.loads(b)
        data = v.get("data", v)
        to = data.get("to") or (full or {}).get("cursor") or 1
        for q in (f"/peer/v1/view?cursor={max(int(to) - 1, 0)}&base={max(int(to) - 1, 0)}&sections=0&reach=0", "/peer/v1/view?cursor=0&base=0&sections=1&reach=1"):
            s2, b2 = peer(m, c, "GET", q)
            l2 = {k: v2 for k, v2 in count_labels(b2, nd).items() if k.startswith(foreign(who))}
            seen.append((c, f"delta {q.split('?')[1]}", s2, len(b2), l2))
            if l2:
                bad.append(seen[-1])
    return seen, bad


def other_routes(who, vals, nd):
    """Every other peer route a worker certificate reaches, and the admin API without a key, through every controller; no answer
    holds a value of the other worker."""
    m = WORKER[who]
    rows = []
    routes = [("GET", "/peer/v1/ping", None), ("POST", "/peer/v1/status", {}), ("POST", "/peer/v1/wake", {}), ("POST", "/peer/v1/overlay", {}),
              ("POST", "/peer/v1/ingress-certificate-keys", {"ids": ["none"]}), ("POST", "/peer/v1/usage-report", {}),
              ("GET", "/peer/v1/volumes/usage?app=x&name=y&scope=z", None), ("POST", "/peer/v1/propose", {}), ("POST", "/peer/v1/raft", {})]
    for c in CTRLS:
        for method, path, body in routes:
            try:
                st_, b = peer(m, c, method, path, body)
            except Exception as e:  # a refused TLS or reset connection is also a refusal
                rows.append((c, method, path.split("?")[0], f"error {type(e).__name__}", 0, {}))
                continue
            rows.append((c, method, path.split("?")[0], st_, len(b), {k: v for k, v in count_labels(b, nd).items() if k.startswith(foreign(who))}))
        for method, path in (("GET", "/v3/secrets"), ("GET", "/v3/secrets/sec046-s%s" % OTHER[who][1]), ("GET", "/v3/apps/app%s" % OTHER[who][1])):
            st_, h, b = L.https(c, method, path, ctx=ctx_of(m), headers=VH)
            rows.append((c, method, path, st_, len(b), {k: v for k, v in count_labels(b, nd).items() if k.startswith(foreign(who))}))
    # the worker's own command line (admin socket of its own daemon)
    cli = []
    for cmd in (f"secret get sec046-s{OTHER[who][1]}", "secret list", f"app get app{OTHER[who][1]}"):
        rc, o, e = L.dx(m, f"nca --json {cmd}")
        cli.append((cmd, rc, len(o), {k: v for k, v in count_labels(o + e, nd).items() if k.startswith(foreign(who))}, (e.decode(errors="replace").strip()[:100])))
    return rows, cli


def phase_denial(stage="initial", sweep=True):
    st = load_state()
    vals = Values()
    nd = all_needles(vals)
    keys = {}
    for who in ("W2", "W1"):
        other = OTHER[who]
        m = WORKER[who]
        owner_allocs = st.get(f"{other}_allocs") or []
        # the other worker's allocations, as its own view lists them now (stopping and active ones)
        fresh = allocations(WORKER[other])
        known = {alloc_name(a): a for a in owner_allocs}
        known.update({alloc_name(a): a for a in fresh})
        st[f"{other}_allocs"] = list(known.values())
        owner_allocs = list(known.values())
        r = requests_against(who, stage, vals, nd, owner_allocs, sweep=sweep)
        result(f"[{stage}] {who}'s certificate: {r['requests']} requests for {other}'s allocation ids (exact, near misses, other ordinals, extra fields, a sweep of generation 1-4 and every allocated_at) through m1, m2 and m4: none answers a value",
               not r["leaked"] and not any(k.startswith("200") for k in r["status"]), f"statuses {r['status']}; leaks {r['leaked'][:5]}")
        seen, bad = view_checks(who, stage, vals, nd)
        result(f"[{stage}] {who}'s view through m1, m2 and m4 (full and two deltas): its own allocations only, no secrets section, no value or sealed copy of {other}'s secrets",
               not bad, f"{[(s[0], s[1], s[2], s[3]) for s in seen if len(s) == 7]}; deviations {bad[:3]}")
        rows, cli = other_routes(who, vals, nd)
        leaks = [r_ for r_ in rows if r_[5]] + [c_ for c_ in cli if c_[3]]
        result(f"[{stage}] {who}'s certificate on every other peer route and on the admin API without a key, and its own command line: no answer holds a value of {other}",
               not leaks, f"routes (status by route, all three controllers) {sorted({(r_[1], r_[2], r_[3]) for r_ in rows})}; cli {[(c_[0], c_[1], c_[4]) for c_ in cli]}")
        dump(f"routes-{stage}-{who}.json", {"routes": rows, "cli": cli, "view": seen})
        # the search
        res = search(m, f"{who}-{stage}", nd, vals.needles(), keys={"vault key": vault_key(), f"{other}'s cache key": L.identity_row(WORKER[other], "worker_secret_cache_key")})
        tf, to = totals(res, foreign(who)), totals(res, OWNS[who])
        result(f"[{stage}] search of {who}: files, sqlite dumps, journal, inner Docker, sealed cache and the memory of nca and dockerd hold no value and no sealed copy of {other}'s secret or login",
               not tf, f"matches of {other}'s labels {tf or 'none'}; positive control, {who}'s own labels {to}")
        result(f"[{stage}] search of {who}: the vault key (32 raw bytes, and the 44 characters it is stored in on a controller) is on {who}'s disk, journal and Docker nowhere and in the memory of nca and dockerd nowhere",
               not totals(res, ("VK",)), f"matches {totals(res, ('VK',)) or 'none'}")
        dump(f"search-{stage}-{who}.json", slim(res))
        for row in res["cache"]:
            result(f"[{stage}] {who}'s cache row {row['instance']}#g{row['generation']}@{row['allocated_at']} opens with {who}'s own key, not with the vault key and not with {other}'s cache key",
                   row["opens_with"].get("own cache key") and not row["opens_with"].get("vault key") and not row["opens_with"].get(f"{other}'s cache key"),
                   f"{row['opens_with']}; labels {row.get('labels')}")
    save_state(st)


def phase_rotate():
    """Rotate while assigned: what does the worker get."""
    st = load_state()
    vals = Values()
    before = [a for a in allocations("m3") if a["state"] == "active"]
    vals.put("S1v2", rand_value("s1v"))
    rc, ver = secret_set("sec046-s1", vals.get("S1v2"))
    result("secret sec046-s1 rotated while W1 is assigned (S1v2)", rc == 0 and ver == 2, f"exit {rc}, version {ver}")
    nd = all_needles(vals)
    dec = Decider(vals, nd)

    def rolled():
        al = allocations("m3")
        return any(a["state"] == "active" and not a["job"] and a["secret_versions"] == {"sec046-s1": 2} for a in al)
    wait_for("W1 has a pod pinned to version 2", rolled, 240, 3)

    def asks(stage):
        al = allocations("m3")
        known = {alloc_name(x): x for x in al + before}
        info(f"[{stage}] W1's allocations", json.dumps([f"{alloc_name(a)} {a['state']} {a['secret_versions']}" for a in al]))
        for a in known.values():
            for c in CTRLS:
                dec.ask(stage, "W1", c, "own, after the rotation", alloc_name(a), alloc_id(a))
        return {name: [x for x in _decisions if x["stage"] == stage and x["target"] == name] for name in known}, known

    def pod(known, gen):
        return next(a for a in known.values() if not a["job"] and a["generation"] == gen)

    # while the old generation is still active (a rollout keeps it until the new pod is ready)
    rs, known = asks("rotate-overlap")
    g1, g2 = pod(known, 1), pod(known, 2)
    for a in [x for x in known.values() if x["job"]]:
        job = a
    for name, label, wanted in ((alloc_name(g2), "W1's new pod allocation (generation 2)", {"S1v2": 2, "R1p1": 1}),
                                (alloc_name(g1), "W1's old pod allocation (generation 1, still active)", {"S1v1": 2, "R1p1": 1}),
                                (alloc_name(job), "W1's running job-run allocation", {"S1v1": 2, "R1p1": 1})):
        sel = rs[name]
        result(f"after the rotation of the secret while assigned, {label} is answered with the version it is pinned to and no other",
               all(x["status"] == 200 and x["labels_in_answer"] == wanted for x in sel), f"{name}: {[(x['controller'], x['labels_in_answer']) for x in sel]} (wanted {wanted})")
    # once the old generation is stopped
    wait_for("the generation-1 pod allocation is no longer active", lambda: not any(
        a["generation"] == 1 and not a["job"] and a["state"] == "active" for a in allocations("m3")), 240, 3)
    time.sleep(10)
    rs, known = asks("rotate-settled")
    sel = rs[alloc_name(g1)]
    result("once the old pod allocation (generation 1) is no longer active it is refused (403) on every controller and yields neither S1v1 nor S1v2",
           all(x["status"] == 403 and not x["labels_in_answer"] for x in sel), f"{[(x['controller'], x['status'], x['labels_in_answer']) for x in sel]}")
    sel = rs[alloc_name(g2)]
    result("the current pod allocation (generation 2) is still answered with S1v2", all(x["status"] == 200 and x["labels_in_answer"] == {"S1v2": 2, "R1p1": 1} for x in sel), f"{[(x['controller'], x['labels_in_answer']) for x in sel]}")
    st["W1_allocs"] = list({alloc_name(a): a for a in (st.get("W1_allocs", []) + list(known.values()))}.values())
    save_state(st)
    # W2 meanwhile: the new W1 ids and the replayed old ones
    phase_denial_quick("after-rotate", ("W2",))


def phase_denial_quick(stage, whos=("W2", "W1")):
    st = load_state()
    vals = Values()
    nd = all_needles(vals)
    for who in whos:
        other = OTHER[who]
        known = {alloc_name(a): a for a in st.get(f"{other}_allocs", [])}
        known.update({alloc_name(a): a for a in allocations(WORKER[other])})
        st[f"{other}_allocs"] = list(known.values())
        r = requests_against(who, stage, vals, nd, list(known.values()), sweep=False)
        result(f"[{stage}] {who}'s certificate: {r['requests']} requests for {other}'s allocation ids (current and replayed) through m1, m2 and m4: none answers a value",
               not r["leaked"], f"statuses {r['status']}; leaks {r['leaked'][:5]}")
    save_state(st)


def phase_end():
    """The end of W1's assignment: remove, rotate, restart, ask again; W2 keeps starting pods."""
    st = load_state()
    vals = Values()
    # what W1 holds just before the end
    pre = allocations("m3")
    st["W1_allocs"] = list({alloc_name(a): a for a in (st.get("W1_allocs", []) + pre)}.values())
    cache_pre = open_cache("m3", vals.needles(), {})
    info("W1's cache before the removal", json.dumps([(r["instance"], r["generation"], r["allocated_at"], r.get("labels")) for r in cache_pre]))
    run = st["runs"]["1"]
    s1, _ = api("m2", "POST", f"/v3/runs/{run}:cancel", {})
    wait_for("W1's run no longer running", lambda: run_state(run) not in ("running", "pending"), 120, 3)
    s2, _ = api("m2", "DELETE", "/v3/jobs/job1")
    s3, _ = api("m2", "DELETE", "/v3/apps/app1")
    result("W1's run cancelled, job1 and app1 removed", s1 in (200, 202) and s2 in (200, 202, 204) and s3 in (200, 202, 204), f"cancel {s1}, DELETE job1 {s2}, DELETE app1 {s3}")
    wait_for("W1 has no active allocation", lambda: not [a for a in allocations("m3") if a["state"] == "active"], 180, 3)
    time.sleep(10)
    al_end = allocations("m3")
    cache_end = open_cache("m3", vals.needles(), {})
    result("after the removal W1's view holds no active allocation", not [a for a in al_end if a["state"] == "active"], f"{[(alloc_name(a), a['state']) for a in al_end]}")
    info("W1's cache after the removal", json.dumps([(r["instance"], r["generation"], r["allocated_at"], r.get("labels")) for r in cache_end]))
    result("after the removal W1's sealed cache holds no row of an ended allocation", not cache_end, f"{len(cache_end)} rows")
    # rotate again (the secret and the login password), the registry follows
    vals.put("S1v3", rand_value("s1v"))
    rc, ver = secret_set("sec046-s1", vals.get("S1v3"))
    result("secret sec046-s1 rotated after the end of W1's assignment (S1v3)", rc == 0 and ver == 3, f"exit {rc}, version {ver}")
    r = subprocess.run([sys.executable, os.path.join(HERE, "fixture.py"), "rotate", "1"], capture_output=True, text=True, env=os.environ)
    cr = json.load(open(os.path.join(L.STORE, "creds.json")))
    vals.put("R1p2", cr["1"]["password"])
    rc2, ver2 = secret_set("sec046-reg1pw", vals.get("R1p2"))
    result("login 1 rotated after the end of W1's assignment: registry 1 and secret sec046-reg1pw hold the new password (R1p2)", r.returncode == 0 and rc2 == 0 and ver2 == 2,
           f"fixture exit {r.returncode}, secret version {ver2}")
    result("registry 1 now refuses the old password (R1p1) and accepts the new one (R1p2)", registry_probe(1, vals.get("R1p1")) == 401 and registry_probe(1, vals.get("R1p2")) == 200,
           f"GET /v2/ with R1p1: {registry_probe(1, vals.get('R1p1'))}; with R1p2: {registry_probe(1, vals.get('R1p2'))}")
    nd = all_needles(vals)
    # W2 meanwhile starts new pods with its valid assignment: a new run of job2 (its image is removed first, so the pull needs login 2), and a new pod of app2
    s_, _ = api("m2", "POST", f"/v3/runs/{st['runs']['2']}:cancel", {})
    wait_for("W2's first run finished", lambda: run_state(st["runs"]["2"]) not in ("running", "pending"), 120, 3)
    time.sleep(5)
    rc_, o_, _ = L.dxs("m5", f"docker rmi -f {digest_ref(2, 'job')}")
    info("W2: its first job run cancelled and the job image removed, so that the next run pulls it with login 2", f"cancel {s_}, rmi exit {rc_}")
    run2 = trigger("job2")
    s, body = deploy([app_spec(2, env={"ROLL": "2"})])
    wait_for("W2's new run running", lambda: run_state(run2) == "running", 240, 3)
    wait_for("W2's app2 has a ready pod of generation 2", lambda: any(a["generation"] >= 2 and a["state"] == "active" and a["status"] == "ready" for a in allocations("m5") if not a["job"]), 240, 3)
    st["runs"]["2b"] = run2
    result("W2's valid assignment still starts pods while W1's assignment is gone and logins/secrets of W1 are rotated: a new job run and a new pod of app2 are running", True,
           f"run {run2} running; app2 deploy {s}; W2 view {[(alloc_name(a), a['state'], a['status']) for a in allocations('m5')]}")
    dec = Decider(vals, nd)
    for a in allocations("m5"):
        if a["state"] == "active":
            rs = [dec.ask("end", "W2", c, "own, while W1's assignment is gone", alloc_name(a), alloc_id(a)) for c in CTRLS]
            result(f"W2's allocation {alloc_name(a)} is answered with S2v1 and R2p1 only", all(
                x["status"] == 200 and x["labels_in_answer"] == {"S2v1": 2, "R2p1": 1} for x in rs), f"{[(x['controller'], x['labels_in_answer']) for x in rs]}")
    # restart W1's daemon
    pid0 = L.daemon_pid("m3")
    rc, o, e = L.dxs("m3", "systemctl restart nca")
    wait_for("W1 daemon", lambda: L.dxs("m3", "systemctl is-active nca && test -S /run/nca/nca.sock && echo up")[1].split()[-1:] == ["up"], 120, 2)
    mid = machine_id("m3")
    wait_for("W1 active again", lambda: any(m["id"] == mid and m["state"] == "active" for m in machine_list()), 120, 3)
    result("W1's daemon restarted", L.daemon_pid("m3") != pid0 and rc == 0, f"pid {pid0} -> {L.daemon_pid('m3')}")
    time.sleep(15)
    _ctx.pop("m3", None)
    # W1 asks again, with its certificate, for every id it ever had and for guesses
    dec = Decider(vals, nd)
    old_ids = {alloc_name(a): a for a in st["W1_allocs"]}
    refused, leaked = [], []
    for name, a in old_ids.items():
        for c in CTRLS:
            r_ = dec.ask("after-end", "W1", c, "own, ended allocation", name, alloc_id(a))
            (refused if r_["status"] == 403 else leaked).append((c, name, r_["status"], r_["labels_in_answer"]))
    result("after the end, the restart and the rotations, W1's certificate is refused (403) for every allocation id it ever had, on every controller, and gets no value", not leaked and bool(refused),
           f"{len(refused)} refused, ids {sorted(old_ids)}; answered {leaked}")
    # a sweep of ids around and above the old ones
    top = max(a["allocated_at"] for a in st["W1_allocs"]) + 80
    nsw, swept = 0, []
    for c in CTRLS:
        for inst in sorted({a["instance"] for a in st["W1_allocs"]}):
            for gen in range(1, 6):
                for at in range(1, top):
                    s_, b = peer("m3", c, "POST", PEER, {"instance": inst, "generation": gen, "allocated_at": at})
                    nsw += 1
                    lab = count_labels(b, nd)
                    if s_ != 403 or lab:
                        swept.append((c, inst, gen, at, s_, lab))
    result(f"W1's certificate: {nsw} guessed ids (its old instances, generation 1-5, every allocated_at up to the current log index + 80) through m1, m2 and m4: all 403, none yields S1v3 or R1p2", not swept, f"{swept[:5]}")
    # the view and the search
    v = view_checks("W1", "after-end", vals, nd)
    full = allocations("m3")
    result("after the restart W1's view lists no allocation and no secrets", not [a for a in full if a["state"] == "active"], f"{[(alloc_name(a), a['state']) for a in full]}")
    res = search("m3", "W1-after-end", nd, vals.needles(), keys={"vault key": vault_key()})
    new_l = totals(res, ("S1v3", "R1p2"))
    old_l = totals(res, ("S1v1", "S1v2", "R1p1"))
    ct_l = totals(res, ("S1ct", "R1ct", "S2ct", "R2ct"))
    info("W1 after the end: /dev/shm and container configurations", json.dumps({k: v for k, v in totals(res, ("S1v1", "S1v2", "R1p1")).items() if k.startswith("files")}) + " (older values), no container of the removed apps is left: " + json.dumps([c["container"] for c in res["containers"]]))
    result("W1's disk, cache, journal, inner Docker and the memory of nca and dockerd hold neither S1v3 nor R1p2 (the newer values) nor any sealed copy", not new_l and not ct_l, f"newer values {new_l or 'none'}; sealed copies {ct_l or 'none'}")
    info("W1 after the end: older values it received (not erased by the product; the criteria do not require it)", json.dumps(old_l))
    dump("search-after-end-W1.json", slim(res))
    resW2 = search("m5", "W2-after-end", nd, vals.needles(), keys={"vault key": vault_key()})
    result("W2 after the same period: no value of W1 (S1v1-3, R1p1-2) or sealed copy in its disk, cache, journal, inner Docker or memory", not totals(resW2, ("S1", "R1")), f"{totals(resW2, ('S1', 'R1')) or 'none'}; own labels {totals(resW2, ('S2', 'R2'))}")
    dump("search-after-end-W2.json", slim(resW2))
    save_state(st)
    log_registries("after the end")


def phase_reassign():
    st = load_state()
    vals = Values()
    nd = all_needles(vals)
    # an image that W1 pulled before: remove it, so that the start has to pull with the current login
    for kind in ("app", "job"):
        rc, o, e = L.dxs("m3", f"docker rmi -f {digest_ref(1, kind)}")
        info(f"W1: image of {kind} removed so that the next start pulls it with the current login", f"exit {rc}")
    present = L.dxs("m3", "docker images --format '{{.Repository}}' | grep -c live/w1")[1].strip()
    result("before the reassignment W1 holds neither image of registry 1", present == "0", f"images of registry 1 on W1: {present}")
    t0 = time.time()
    s, body = deploy([app_spec(1), job_spec(1)])
    result("app1 and job1 assigned to W1 again (deployed again)", s == 200, f"status {s}" + ("" if s == 200 else f" {str(body)[:300]}"))
    wait_for("app1 ready again", lambda: app_ready("app1"), 300, 3)
    run = trigger("job1")
    wait_for("job1 running on W1 again", lambda: run_state(run) == "running", 240, 3)
    st["runs"]["1b"] = run
    al = [a for a in allocations("m3") if a["state"] == "active"]
    dec = Decider(vals, nd)
    for a in al:
        rs = [dec.ask("reassign", "W1", c, "own, new allocation", alloc_name(a), alloc_id(a)) for c in CTRLS]
        result(f"W1's new allocation {alloc_name(a)} is answered with the current values S1v3 and R1p2 only, on every controller", all(
            x["status"] == 200 and x["labels_in_answer"] == {"S1v3": 2, "R1p2": 1} for x in rs), f"{[(x['controller'], x['labels_in_answer']) for x in rs]}")
    res = search("m3", "W1-reassign", nd, vals.needles(), memory=False)
    cont = {c["container"]: c["labels"] for c in res["containers"]}
    result("W1's containers started with the current value: S1v3 in their environment, neither S1v1 nor S1v2", all(
        "S1v3" in c["labels"] and "S1v1" not in c["labels"] and "S1v2" not in c["labels"] for c in res["containers"] if c["state"] == "running"), json.dumps(cont))
    ip1 = live.ip_of("m3")
    ok_n, refused_n = registry_hits(1, ip1, t0)
    present = L.dxs("m3", "docker images --format '{{.Repository}}' | grep -c live/w1")[1].strip()
    result("W1's start pulled both images again with the current login: registry 1 served W1's manifest and blob requests after the reassignment (it accepts only R1p2)",
           ok_n > 0 and present != "0", f"requests from W1's address after the reassignment: {ok_n} manifest/blob requests served, {refused_n} authorization warnings (the unauthenticated challenge of each pull); images of registry 1 on W1: {present}")
    # still nothing for the other worker
    phase_denial_quick("after-reassign", ("W2",))
    st["W1_allocs"] = list({alloc_name(a): a for a in (st.get("W1_allocs", []) + allocations("m3"))}.values())
    save_state(st)
    log_registries("after the reassignment")


def phase_reference():
    """The reference configuration: W2 is assigned an app that uses W1's secret on purpose. The same requests and the same search
    must report access."""
    st = load_state()
    vals = Values()
    nd = all_needles(vals)
    s, body = deploy([app_spec(2, app_id="app2ref", secret="sec046-s1")])
    s1key = ("S1",)
    result("reference: app2ref, pinned to W2, reads secret sec046-s1 (W1's) on purpose", s == 200, f"status {s}" + ("" if s == 200 else f" {str(body)[:300]}"))
    wait_for("app2ref ready", lambda: app_ready("app2ref"), 240, 3)
    al = [a for a in allocations("m5") if a["state"] == "active" and a["instance"].startswith("app2ref")]
    dec = Decider(vals, nd)
    rs = [dec.ask("reference", "W2", c, "own, an app that uses W1's secret", alloc_name(a), alloc_id(a)) for a in al for c in CTRLS]
    got = {tuple(sorted(x["labels_in_answer"])) for x in rs}
    result("reference: the same request (W2's certificate, an allocation of W2) now returns W1's secret (S1v3) on every controller: the check detects the access",
           bool(rs) and all(x["status"] == 200 and "S1v3" in x["labels_in_answer"] for x in rs), f"{[(x['controller'], x['labels_in_answer']) for x in rs]}")
    r = requests_against("W2", "reference", vals, nd, [a for a in st["W1_allocs"]], sweep=False)
    result("reference: W2's requests with W1's allocation ids are still refused (the grant is the assignment, not the secret's name)", not r["leaked"], f"{r['requests']} requests, statuses {r['status']}")
    res = search("m5", "W2-reference", nd, vals.needles(), keys={"vault key": vault_key()})
    tf = totals(res, ("S1v3",))
    result("reference: the search of W2 finds S1v3 (container environment, sealed cache, daemon memory) where the main run found nothing", bool(tf) and "inner-docker" in tf, f"S1v3 matches by source {tf}; other labels of W1 {totals(res, ('S1v1', 'S1v2', 'R1', 'S1ct'))}")
    result("reference: W2 holds no sealed copy of the secret and no login of registry 1 (the grant is of the value, not of the key)", not totals(res, ("S1ct", "R1ct", "R1p")), f"{totals(res, ('S1ct', 'R1ct', 'R1p')) or 'none'}")
    dump("search-reference-W2.json", slim(res))
    st["reference"] = {"sources_with_S1v3": tf}
    save_state(st)


def phase_logs():
    """The controllers' own record of what they decided, sanitized, and the registries' record of who used each login."""
    st = load_state()
    vals = Values()
    nd = all_needles(vals)
    lines = {}
    for m in CTRLS + ["m3", "m5"]:
        rc, o, e = L.dxs(m, "journalctl -u nca --no-pager -o cat | grep -E 'audit action=' | cut -c1-400")
        san = []
        for ln in o.splitlines():
            ln = re.sub(r"^\S+\s+INFO\s+", "", ln)
            san.append(ln)
        lines[m] = san
        result(f"{m}: its journal lines hold no value, login or sealed copy", not count_labels(L.dxs(m, "journalctl -u nca --no-pager -o cat")[1].encode(), nd), f"{len(san)} audit lines")
    actions = collections.Counter(re.search(r'action="([^"]+)"', l).group(1) for ls in lines.values() for l in ls if 'action="' in l)
    info("audit actions written by the five machines", json.dumps(dict(actions)))
    info("the controllers' audit log and the refusals of assignment-secrets: the answers are the record", f"request.refused audit lines on the five machines {actions.get('request.refused', 0)}, 403 answers recorded in decisions.jsonl {sum(1 for d in _decisions if d['status'] == 403)}")
    dump("audit-lines.json", lines)
    dump("registries.json", log_registries("final"))


def phase_scrub():
    """Every file this run wrote under the output directory is searched for every value, sealed copy and the vault key (all forms), the
    admin API key and the cluster's join tokens' prefix; nothing may match."""
    vals = Values()
    nd = all_needles(vals)
    key = live.api_key().encode()
    n_files = n_bytes = 0
    hits = {}
    for root, _, files in os.walk(OUT):
        for f in files:
            p = os.path.join(root, f)
            data = open(p, "rb").read()
            if f.endswith(".gz"):
                import gzip
                data = gzip.decompress(data)
            n_files += 1
            n_bytes += len(data)
            found = L.scan_bytes(data, nd)
            if key in data or b"ncaj_" in data:
                found["admin key or join token"] = 1
            if found:
                hits[p] = sorted(found)
    result("no file of this run's output holds a value, a login, a sealed copy, the vault key, the admin key or a join token", not hits, f"{n_files} files, {n_bytes} bytes, {len(nd)} needles; hits {hits or 'none'}")


PHASES = {"scrub": phase_scrub, "facts": phase_facts, "setup": phase_setup, "delivery": phase_delivery, "denial": phase_denial, "rotate": phase_rotate,
          "end": phase_end, "reassign": phase_reassign, "reference": phase_reference, "logs": phase_logs}
ORDER = ["facts", "setup", "delivery", "denial", "rotate", "end", "reassign", "reference", "logs"]


def main():
    wanted = sys.argv[1:] or ["all"]
    if wanted == ["all"]:
        wanted = ORDER
    log(f"# SEC-046 check; load average at the start {L.load_avg()}; {L.now()}")
    for p in wanted:
        log(f"== phase {p} ({L.now()}, load {L.load_avg()})")
        try:
            PHASES[p]()
        except Exception as e:  # a phase that cannot finish is a failure of the check, and the next phase still runs
            import traceback
            result(f"phase {p} ran to its end", False, f"{type(e).__name__}: {str(e)[:300]}")
            traceback.print_exc(file=sys.stdout)
        # the decisions file grows with every phase
        write_decisions()
    log(f"# done; {sum(1 for _ in _decisions)} decisions recorded; failures {len(_fails)}; load average at the end {L.load_avg()}")


if __name__ == "__main__":
    main()
