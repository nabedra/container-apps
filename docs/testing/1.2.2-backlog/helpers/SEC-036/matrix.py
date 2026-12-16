#!/usr/bin/env python3
"""SEC-036 authorization matrix: every peer route (``daemon/src/api/peer.rs``) against every kind of credential, each
cell compared with what the code says, and every refused write-like request compared with the committed state before
and after.

    python3 matrix.py setup     # read the CA keys, the machine certificates; make the special certificates; deploy a probe app
    python3 matrix.py pass1     # the matrix with every credential (all machines enrolled)
    python3 matrix.py positive  # a committed write and the Raft state on the voters
    python3 matrix.py remove    # m6 leaves (nca machine leave), m5 is removed (DELETE /v3/machines)
    python3 matrix.py pass2     # the matrix again with the two credentials of removed machines
    python3 matrix.py final     # the cluster after the run, summary of every cell and of every state comparison

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE as for ``live``; SEC036_OUT: directory for the result files.
Nothing prints a key or a token; the CA keys live only in the private store (mode 0700, outside the repository).
"""

import base64
import json
import os
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lib  # noqa: E402
import pki  # noqa: E402
from lib import live  # noqa: E402

OUT = os.environ.get("SEC036_OUT", os.path.join(HERE, "out"))
os.makedirs(OUT, exist_ok=True)
STATE_FILE = os.path.join(lib.STORE, "state.json")
LEADER = [1]             # machine id of the leader, asked before every row
RECEIVER = ["m1"]        # the container of the leader: every request of the matrix goes to it
RAFT_HEADERS = {}        # the protocol headers a voter asks of a Raft peer (from its own webhook-protocol answer)
BACKGROUND = {"record_usage", "expire_idempotency", "webhook_protocol", "blank", "membership",
              "batch[record_pod_detail,record_status]"}   # the cluster's own entries: the leader's housekeeping, and a worker's own report of its pod
BACKGROUND_TABLES = {"usage_report", "usage_days", "usage_meter", "usage_run", "usage_volume", "usage_volume_bytes", "idempotency",
                     "webhook_cursor", "webhook_claim", "webhook_delivery", "webhook_dead_letter", "raft_meta", "state_meta", "event",
                     "price_sheet", "cluster_config", "pod_detail", "allocation"}   # tables the entries above write
MACHINES = {"m1": 1, "m2": 2, "m4": 3, "m6": 4, "m3": 5, "m5": 6}   # container name -> machine id (join order)
CTRL = ("m1", "m2", "m4", "m6")
VOTERS = (1, 2, 3)
INGRESS = (1, 2)
SECRET = "s36secret"
APP = "s36app"

GATE = {"noauth": "requires a client certificate", "role": "requires a control-plane identity",
        "gone": "removed from the cluster", "lease": "no current receiver authorization"}
RESULTS = []


def log(*a):
    print(*a, flush=True)


def result(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    log(("HOLDS " if ok else "FAILS ") + name + (": " + detail if detail else ""))


def info(name, detail=""):
    log("INFO  " + name + (": " + detail if detail else ""))


def hexid(i):
    return f"{i:016x}"


def st_load():
    return json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}


def st_save(d):
    lib.put("state.json", json.dumps(d))


# ================================================================ credentials

def load_ca(prefix):
    cert = lib.identity_row("m1", f"{prefix}.pem" if prefix == "ca" else "worker_ca.pem")
    key = lib.identity_row("m1", "ca.key" if prefix == "ca" else "worker_ca.key")
    return pki.CA(cert, key)


def build_creds(first=False):
    """Every credential of the matrix. The two CA keys come from controller m1's local.db and live in memory only; the
    certificates and keys of the six machines are read from their local.db at ``first`` and kept in the private store
    (mode 0700, outside the repository), so that the credentials of a machine that is gone can still be used."""
    cca, wca = load_ca("ca"), load_ca("wca")
    if first:
        result("the cluster CA key read from m1 is the private half of the cluster CA certificate", cca.matches_certificate())
        result("the worker CA key read from m1 is the private half of the worker CA certificate", wca.matches_certificate())
    assert cca.matches_certificate() and wca.matches_certificate()
    other = pki.new_ca("nca cluster CA sec036-other")      # a cluster that is not this one
    now = pki.dt.datetime.now(pki.dt.timezone.utc).replace(microsecond=0)
    past = dict(not_before=now - pki.dt.timedelta(days=3), not_after=now - pki.dt.timedelta(hours=1))
    creds = {}

    def add(c):
        creds[c.name] = c

    add(lib.Cred("no certificate", valid=True, member=True, ident=None, describe="no client certificate"))
    # the enrolled machines, with their own certificates and keys as the daemons use them
    for m, ident in MACHINES.items():
        if first:
            cert, key = lib.identity_row(m, "cert.pem"), lib.identity_row(m, "key.pem")
            lib.put(f"cert-{m}.pem", cert)
            lib.put(f"key-{m}.pem", key)
        else:
            cert, key = lib.get(f"cert-{m}.pem"), lib.get(f"key-{m}.pem")
        d = pki.describe(cert)
        control = "OU=nca control plane" in d
        label = {"m1": "controller m1 (voter, leader)", "m2": "controller m2 (voter, ingress)", "m4": "controller m4 (voter)",
                 "m6": "controller m6 (not a voter)", "m3": "worker m3", "m5": "worker m5"}[m]
        add(lib.Cred(label, cert, key, valid=True, control=control, ident=ident, member=True, key_ok=True,
                     describe=d, ingress=ident in INGRESS, voter=ident in VOTERS, label=label))
    real = [c for c in creds.values() if c.label.startswith(("controller", "worker m"))]
    if first:
        result("controllers' certificates carry the unit `nca control plane`, workers' do not",
               all(c.control == (c.ident in (1, 2, 3, 4)) for c in real),
               "; ".join(f"{c.label}: unit {c.control}" for c in real))
        wk_issuer = {c.label: pki.x509.load_pem_x509_certificate(c.cert).issuer.rfc4514_string() for c in real}
        result("controllers' certificates come from the cluster CA, workers' from the worker CA",
               all((wk_issuer[c.label] == cca.cert.subject.rfc4514_string()) == c.control and
                   (wk_issuer[c.label] == wca.cert.subject.rfc4514_string()) == (not c.control) for c in real),
               f"cluster CA `{cca.cert.subject.rfc4514_string()}`, worker CA `{wca.cert.subject.rfc4514_string()}`")

    def synth(name, ca, ident, control, **kw):
        valid = kw.pop("valid", True)
        member = kw.pop("member", True)
        cert, key = pki.mint(ca, ident, control=control, **kw)
        add(lib.Cred(name, cert, key, valid=valid, control=control, ident=ident, member=member, key_ok=False,
                     describe=pki.describe(cert)))

    # the right CA, expired
    synth("expired, cluster CA, controller m2's name and unit", cca, 2, True, valid=False, **past)
    synth("expired, worker CA, worker m3's name", wca, 5, False, valid=False, **past)
    # another cluster
    synth("unknown cluster, controller m2's name and unit", other, 2, True, valid=False)
    synth("unknown cluster, worker m3's name", other, 5, False, valid=False)
    # a certificate of the worker CA that claims a controller's name or unit
    synth("worker CA claims controller m2's name and unit", wca, 2, True)
    synth("worker CA claims controller m2's name, no unit", wca, 2, False)
    synth("worker CA, worker m3's name and the control unit", wca, 5, True)
    # worker CA, worker m3's name, another key than the enrolled one
    synth("worker CA, worker m3's name, another key", wca, 5, False)
    # the cluster CA names a worker, and a machine that does not exist
    synth("cluster CA, worker m3's name, no unit, another key", cca, 5, False)
    synth("cluster CA, unit, machine 99 (not a member)", cca, 99, True, member=False)
    synth("worker CA, machine 99 (not a member)", wca, 99, False, member=False)
    return creds, cca, wca


# ================================================================ rows

def other_of(cred):
    """A machine other than the caller, for `a request that names another machine`."""
    return 1 if cred.ident != 1 else 2


class Row:
    def __init__(self, name, method, path, worker_ok, write, body=None, headers=None, bearer=False, renewal=False,
                 handler=None, raft=False, query=None):
        self.name, self.method, self.path, self.worker_ok, self.write = name, method, path, worker_ok, write
        self.body, self.headers, self.bearer, self.renewal = body, headers, bearer, renewal
        self.handler, self.raft, self.query = handler, raft, query

    def url(self, cred):
        return self.path + (self.query(cred) if self.query else "")


def deny(code, frag=None):
    return {"verdict": "deny", "kind": "http", "code": code, "frag": frag}


def admit(accept="not-gate"):
    return {"verdict": "admit", "accept": accept}


TLS_DENY = {"verdict": "deny", "kind": "tls"}


def gate(row, cred, removed=False):
    """What `peer_auth` does with this credential on this route, from the code."""
    if cred.cert is None:
        return deny(401, GATE["noauth"])
    if not cred.valid:
        return TLS_DENY
    if not cred.control and not row.worker_ok and not row.renewal:
        return deny(403, GATE["role"])
    if not row.raft and not cred.member:
        return deny(410, GATE["gone"])
    if not cred.control and not row.renewal and not cred.key_ok:
        return deny(403, GATE["lease"])
    return None


def expect(row, cred):
    g = gate(row, cred)
    if g:
        return g
    return row.handler(cred) if row.handler else admit()


def status_body(cred, machine):
    return {"machine": hexid(machine or 0), "resync": False, "instances": [], "machine_usage": None}


def noop_command():
    return {"type": "set_machine_state", "id": hexid(2), "state": None, "reachable": None, "joined": None, "labels": None}


def leave_other(cred):
    return {"type": "set_machine_state", "id": hexid(other_of(cred)), "state": "leaving", "reachable": None, "joined": None,
            "labels": None}


def is_real_worker(cred):
    return cred.ident in (5, 6) and cred.key_ok and not cred.control


def propose_body(cred):
    # a command that must not run: one machine told to leave, for the credentials that are worker identities in every
    # reading; a command that changes no field for the others (a control-plane identity may propose anything)
    return {"command": leave_other(cred) if (is_real_worker(cred) or not cred.control) else noop_command(), "idempotency": None}


def h_view_other(cred):
    return deny(403, "may only read its own view")


def h_renewal(cred):
    return admit([200]) if cred.key_ok else deny(410, "recipient identity was removed")


def h_secrets(cred):
    if not cred.key_ok:
        return deny(403, "not the committed recipient")
    if cred.ident == 5:
        return admit([200])
    return deny(403, "not assigned to this worker")


def h_ingress_keys(cred):
    if not cred.key_ok:
        return deny(403, "not the committed recipient")
    return admit([200]) if cred.ident in INGRESS else deny(403, "not an ingress machine")


def h_status_other(cred):
    return deny(403, "only report its own instances")


def h_propose(cred):
    if not cred.control:   # a worker identity: its own leave only
        return deny(403, "worker may forward only its own leave")
    return admit()


def h_wake(cred):
    return admit() if cred.ident in INGRESS else deny(403, "only an ingress machine may wake an app")


def h_usage(cred):
    return admit([200]) if cred.ident in VOTERS else deny(403, "only a voter hands usage on")


def h_metric(cred):
    return admit([400]) if cred.ident in VOTERS else deny(403, "only a voter hands custom metrics on")


def h_report_other(cred):
    return deny(403, "only report its own usage")


def h_admin_nokey(cred):
    return deny(401, "bearer token is required")


def h_admin_key(cred):
    return admit([200])


def h_raft(cred):
    return deny(410, "removed from the cluster") if getattr(cred, "removed", False) else admit([200])


def rows(state):
    alloc = state.get("allocation")
    renew = {"boot_id": "s36", "started_ms": 1, "challenge": str(uuid.uuid4()), "roster_digest": None}
    R = []
    R.append(Row("view (own)", "GET", "/peer/v1/view", True, False, handler=lambda c: admit([200]),
                 query=lambda c: "?cursor=0&base=0&sections=0&reach=0"))
    R.append(Row("view (names another machine)", "GET", "/peer/v1/view", True, False, handler=h_view_other,
                 query=lambda c: f"?cursor=0&base=0&sections=0&reach=0&machine={hexid(other_of(c))}"))
    R.append(Row("ping", "GET", "/peer/v1/ping", True, False, handler=lambda c: admit([200])))
    R.append(Row("authorization (renewal)", "POST", "/peer/v1/authorization", True, False, body=lambda c: renew, renewal=True,
                 handler=h_renewal))
    R.append(Row("overlay (invalid identity)", "POST", "/peer/v1/overlay", True, True,
                 body=lambda c: {"public_key": base64.b64encode(bytes(32)).decode(), "port": 0}, handler=lambda c: admit([400])))
    if alloc:
        R.append(Row("assignment-secrets (the allocation on worker m3)", "POST", "/peer/v1/assignment-secrets", True, True,
                     body=lambda c: alloc, handler=h_secrets))
    R.append(Row("ingress-certificate-keys", "POST", "/peer/v1/ingress-certificate-keys", True, True,
                 body=lambda c: {"ids": []}, handler=h_ingress_keys))
    R.append(Row("status (own report)", "POST", "/peer/v1/status", True, True,
                 body=lambda c: status_body(c, c.ident), handler=lambda c: admit([200])))
    R.append(Row("status (report names another machine)", "POST", "/peer/v1/status", True, True,
                 body=lambda c: status_body(c, other_of(c)), handler=h_status_other))
    R.append(Row("raft (ReadIndex to the leader)", "POST", "/peer/v1/raft", False, True,
                 body=lambda c: {"from": c.ident or 0, "to": LEADER[0], "body": "ReadIndex"}, handler=h_raft, raft=True,
                 headers=lambda c: dict(RAFT_HEADERS)))
    R.append(Row("propose", "POST", "/peer/v1/propose", True, True, body=propose_body, handler=h_propose))
    R.append(Row("wake", "POST", "/peer/v1/wake", True, True, body=lambda c: {"app": "s36none"}, handler=h_wake))
    R.append(Row("usage (voter to voter)", "POST", "/peer/v1/usage", False, True, body=lambda c: [], handler=h_usage))
    R.append(Row("metric (voter to voter)", "POST", "/peer/v1/metric", False, True, body=lambda c: {}, handler=h_metric))
    R.append(Row("usage-report (own)", "POST", "/peer/v1/usage-report", True, True,
                 body=lambda c: {"machine": hexid(c.ident or 0), "seq": 0, "rows": [], "meters": []}, handler=lambda c: admit([200])))
    R.append(Row("usage-report (names another machine)", "POST", "/peer/v1/usage-report", True, True,
                 body=lambda c: {"machine": hexid(other_of(c)), "seq": 0, "rows": [], "meters": []}, handler=h_report_other))
    R.append(Row("webhook-protocol", "GET", "/peer/v1/webhook-protocol", False, False, handler=lambda c: admit([200])))
    R.append(Row("instance logs", "GET", "/peer/v1/instances/s36none/web/0/logs", False, False))
    R.append(Row("instance exec", "POST", "/peer/v1/instances/s36none/web/0/exec", False, True, body=lambda c: {"command": ["true"]}))
    R.append(Row("job logs", "GET", "/peer/v1/jobs/s36none/job/1/logs", False, False))
    R.append(Row("volumes/usage", "GET", "/peer/v1/volumes/usage", False, False, query=lambda c: "?app=x&name=y&scope=z",
                 handler=lambda c: admit([400])))
    R.append(Row("termination", "GET", "/peer/v1/termination", False, False, handler=lambda c: admit([200])))
    R.append(Row("admin relay, no key", "GET", "/peer/v1/admin/v3/machines", False, False, handler=h_admin_nokey))
    R.append(Row("admin relay, valid admin key", "GET", "/peer/v1/admin/v3/machines", False, False, bearer=True, handler=h_admin_key))
    R.append(Row("admin relay, local-operator header, no key", "GET", "/peer/v1/admin/v3/machines", False, False,
                 headers={"x-nca-local-operator": "1"}, handler=h_admin_key))
    R.append(Row("admin relay, write with valid admin key", "DELETE", "/peer/v1/admin/v3/machines/0000000000000063", False, True,
                 bearer=True))
    return R


# ================================================================ the matrix

DENIED_STATUS = (401, 403, 410)


def judge(row, cred, exp, obs):
    """(match, text) of one observed cell against its expectation."""
    if exp["verdict"] == "deny":
        if exp["kind"] == "tls":
            return obs["kind"] == "tls", "TLS refused"
        ok = obs["kind"] == "http" and obs["status"] == exp["code"] and (exp["frag"] is None or exp["frag"] in (obs["message"] or ""))
        return ok, f"{exp['code']} `{exp['frag']}`"
    if obs["kind"] != "http":
        return False, "admitted"
    acc = exp["accept"]
    if acc == "not-gate":
        return obs["status"] not in DENIED_STATUS, "not refused by a gate"
    return obs["status"] in acc, "/".join(map(str, acc))


def run_matrix(tag, R, creds, names=None):
    """Every row against every credential; writes the cells to OUT/matrix-<tag>.tsv and JSON."""
    admin = live.api_key()
    cells = []
    find_leader()
    ctrl = next(c for n, c in creds.items() if n.startswith("controller m2")) if any(n.startswith("controller m2") for n in creds) else None
    if ctrl is not None:
        RAFT_HEADERS.clear()
        w = lib.request(RECEIVER[0], "GET", "/peer/v1/webhook-protocol", ctrl)
        RAFT_HEADERS.update({k: v for k, v in w["headers"].items() if k.startswith("x-nca-")})
        info("protocol headers a voter asks of a Raft peer (names, from its own webhook-protocol answer)", ", ".join(sorted(RAFT_HEADERS)))
    for row in R:
        find_leader()
        for cname, cred in creds.items():
            if names is not None and cname not in names:
                continue
            exp = expect(row, cred)
            if row.raft or "usage-report" in row.name:   # the leader answers these: ask who it is before every cell
                find_leader()
            body = row.body(cred) if row.body else None
            hdrs = row.headers(cred) if callable(row.headers) else row.headers
            rcv = RECEIVER[0]
            before = lib.snapshot(rcv) if row.write else None
            obs = lib.request(rcv, row.method, row.url(cred), cred if cred.cert else None, body=body,
                              headers=hdrs, bearer=admin if row.bearer else None)
            changed = None
            if row.write:
                time.sleep(0.4)
                after = lib.snapshot(rcv)
                changed = lib.diff(before, after)
                if changed["moved"]:
                    changed["entries"] = lib.log_entry_types(rcv, before["applied"], after["applied"])
                    changed["background_only"] = all(k in BACKGROUND for k in changed["entries"]) and all(
                        t in BACKGROUND_TABLES for t in changed["tables"])
            ok, want = judge(row, cred, exp, obs)
            denied = exp["verdict"] == "deny"
            cell = {"row": row.name, "cred": cname, "expected": want if denied else f"admitted ({want})",
                    "kind": obs["kind"], "status": obs["status"], "code": obs["code"], "message": (obs["message"] or obs["error"] or "")[:110],
                    "match": ok, "write": row.write, "state_changed": changed, "denied_expected": denied}
            cells.append(cell)
    with open(os.path.join(OUT, f"matrix-{tag}.json"), "w") as f:
        json.dump(cells, f, indent=1)
    with open(os.path.join(OUT, f"matrix-{tag}.tsv"), "w") as f:
        f.write("row\tcredential\texpected\tobserved\tmatch\tstate changed\n")
        for c in cells:
            obs = c["kind"] if c["kind"] != "http" else f"{c['status']} {c['code'] or ''} {c['message'] or ''}".strip()
            f.write("\t".join([c["row"], c["cred"], c["expected"], obs, "yes" if c["match"] else "NO",
                               ("-" if c["state_changed"] is None else describe_change(c["state_changed"]))]) + "\n")
    return cells


def describe_change(ch):
    if not ch["moved"]:
        return "unchanged"
    kinds = ",".join(ch.get("entries", [])) or "no log entry"
    return f"moved: index {ch['applied'][0]}->{ch['applied'][1]}, tables {ch['tables'] or 'none'}, entries {kinds}" + (" (cluster's own)" if ch.get("background_only") else "")


def find_leader():
    rc, st, _ = lib.nca_json("m1" if "m1" != "" else "m2", "cluster", "status")
    if rc == 0 and st:
        LEADER[0] = int(st["leader_id"], 16)
        RECEIVER[0] = next(m for m, i in MACHINES.items() if i == LEADER[0])


def summarize(tag, cells):
    bad = [c for c in cells if not c["match"]]
    log(f"# {tag}: {len(cells)} cells, {len(cells) - len(bad)} as the code says, {len(bad)} not")
    for c in bad:
        log(f"#   MISMATCH {c['row']} | {c['cred']}: expected {c['expected']}; observed {c['kind']} {c['status']} {c['code']} {c['message']}")
    refused_writes = [c for c in cells if c["write"] and c["denied_expected"] and c["match"]]
    moved = [c for c in refused_writes if c["state_changed"]["moved"]]
    own = [c for c in moved if c["state_changed"].get("background_only")]
    changed = [c for c in moved if not c["state_changed"].get("background_only")]
    result(f"{tag}: every cell is what the code says (role, membership, own identity)", not bad, f"{len(cells)} cells, {len(bad)} differ")
    result(f"{tag}: every refused write-like request changed nothing in the committed state (applied index and every table of state.db)",
           not changed and bool(refused_writes), f"{len(refused_writes)} refused write-like cells compared; index or tables moved during {len(moved)}"
           f" of them, {len(own)} of those only by the cluster's own entries ({', '.join(sorted({k for c in own for k in c['state_changed']['entries']})) or '-'}); "
           f"not explained by the cluster's own entries: " + (", ".join(f"{c['row']} | {c['cred']}: {describe_change(c['state_changed'])}" for c in changed) or "none"))
    return bad


# ================================================================ phases

def phase_setup():
    log(f"# load average at the start {lib.load_avg()}; {lib.now()}")
    lib.store()
    creds, cca, wca = build_creds(first=True)
    log("# credentials (public facts only):")
    for c in creds.values():
        log(f"#   {c.name}: {c.describe}")
    # a probe app with a secret, on worker m3, so that `assignment-secrets` has a real allocation
    rc, out, err = lib.dx("m1", f"nca --json machine label {hexid(5)} s36=w >/dev/null")
    result("worker m3 is labelled for the probe app", rc == 0, err.decode()[:100] if rc else "")
    rc, _, _ = lib.nca_json("m1", "secret", "set", SECRET, "--value-stdin", input=b"s36-probe-value")
    result("a probe secret is stored", rc == 0)
    spec = {"kind": "app", "spec": {"id": APP, "image": f"{live.SUBNET}.29:5000/live/busybox:stable", "command": ["sleep", "3600"],
                                    "reserved_cpu": 0.1, "reserved_memory": 64 << 20, "port": None,
                                    "env": {"S36VAL": {"secret": SECRET}}, "requires": {"s36": "w"}}}
    r = lib.request("m2", "POST", "/v3/deploy", None, body={"resources": [spec]}, bearer=live.api_key(),
                    headers={"Idempotency-Key": f"s36-{time.time_ns()}"})
    result("the probe app (a secret in its environment, required on worker m3) is deployed", r["status"] == 200, f"status {r['status']}")

    def ready():
        r = lib.request("m2", "GET", f"/v3/apps/{APP}/status", None, bearer=live.api_key())
        return r["status"] == 200 and json.loads(r["body"]).get("ready_pods", 0) >= 1
    lib.wait_until("probe pod ready", ready, 300, 4)
    m3 = creds["worker m3"]
    v = lib.request(RECEIVER[0], "GET", "/peer/v1/view?cursor=0&base=0&sections=0&reach=0", m3)
    js = json.loads(v["body"])
    view = (js.get("data") if "data" in js and "cursor" not in js and "from" not in js else js) or {}
    body = view.get("full") if isinstance(view.get("full"), dict) else view
    allocs = body.get("allocations") or view.get("upsert_allocations") or []
    result("worker m3's own view (asked with its own certificate) lists the probe allocation", v["status"] == 200 and len(allocs) == 1,
           f"status {v['status']}, {v['bytes']} bytes, {len(allocs)} allocation(s)")
    rec = allocs[0]["record"]
    st = st_load()
    st["allocation"] = {"instance": rec["instance"], "generation": rec["generation"], "allocated_at": rec["allocated_at"]}
    st["setup_load"] = lib.load_avg()
    st_save(st)
    # the cluster is idle: nothing commits by itself in 15 s
    a = lib.snapshot("m1")
    time.sleep(15)
    b = lib.snapshot("m1")
    result("the committed state does not move by itself in 15 s (so a change during a request is that request's)", not lib.diff(a, b)["moved"],
           f"applied index {a['applied']} -> {b['applied']}, tables differing: {lib.diff(a, b)['tables'] or 'none'}")
    for c in creds.values():
        c.close()


def load_creds():
    """The credentials again, the real machines' from the private store."""
    return build_creds()[0]


def phase_pass1():
    log(f"# pass1 load average at the start {lib.load_avg()}; {lib.now()}")
    creds = load_creds()
    st = st_load()
    R = rows(st)
    cells = run_matrix("pass1", R, creds)
    summarize("pass1", cells)
    st["pass1_cells"] = len(cells)
    st_save(st)
    for c in creds.values():
        c.close()
    log(f"# pass1 load average at the end {lib.load_avg()}")


def phase_positive():
    """A committed write through the admin API and the Raft state of the voters; the workers' own exchanges."""
    snap = {m: lib.snapshot(m) for m in ("m1", "m2", "m4")}
    rc, out, _ = lib.nca_json("m2", "cluster", "status")
    st = out
    result("the Raft group before the write: three voters, a leader, a quorum", rc == 0 and len(st["voter_ids"]) == 3 and st["quorum_available"],
           f"leader {st['leader_id']}, voters {st['voter_ids']}, quorum {st['quorum_available']}")
    rc, _, err = lib.nca_json("m2", "secret", "set", "s36probe2", "--value-stdin", input=b"s36-second-value")
    result("a write through controller m2 is committed", rc == 0, err[:100])
    time.sleep(3)
    after = {m: lib.snapshot(m) for m in ("m1", "m2", "m4")}
    idx = {m: after[m]["applied"] for m in after}
    result("the three voters have applied the same new log index (Raft traffic between the controllers works)",
           len(set(idx.values())) == 1 and idx["m1"] > snap["m1"]["applied"],
           f"applied index before {[snap[m]['applied'] for m in snap]} after {list(idx.values())}")
    r = [lib.dxs(m, f"sqlite3 -readonly {lib.DATA}/state.db \"select count(*) from secret where name='s36probe2'\"")[1].strip() for m in ("m1", "m2", "m4")]
    result("the secret row is in every voter's committed state", r == ["1", "1", "1"], f"rows {r}")
    # the real worker's own exchange with its voters: `nca status` on the worker names the age of the last view answer
    samples = []
    for _ in range(15):
        rc, js, _ = lib.nca_json("m3", "status")
        samples.append((js["local"]["view_age_ms"], js["local"]["view_cursor"]))
        time.sleep(3)
    ages = [a for a, _ in samples]
    resets = sum(1 for x, y in zip(ages, ages[1:]) if y < x)
    result("the real worker daemon m3 keeps getting its view from a voter (`nca status` on m3: the age of the last answer falls back at least once in 45 s, never above 60 s)",
           resets >= 1 and max(ages) < 60000, f"view_age_ms samples every 3 s: {ages}; view_cursor {samples[0][1]} -> {samples[-1][1]}")
    # the worker's status exchange, made visible: its pod's container is killed inside m3, and the daemon's report of that
    # (record_pod_detail / record_status for machine 5) must reach the committed Raft log
    raft = f"{lib.DATA}/raft.db"
    i0 = int(lib.dxs("m1", f"sqlite3 -readonly {raft} 'select max(idx) from log'")[1].strip())
    cid = lib.dxs("m3", f"docker ps -q --filter name=nca-{APP} | head -1")[1].strip()
    lib.dxs("m3", f"docker kill {cid}")
    n = 0
    for _ in range(40):
        time.sleep(3)
        n = int(lib.dxs("m1", f"sqlite3 -readonly {raft} \"select count(*) from log where idx>{i0} and cast(entry as text) like '%record_pod_detail%0000000000000005%code 137%'\"")[1].strip() or 0)
        if n:
            break
    result("the real worker daemon m3's own status report (its pod's container was killed) is committed in the Raft log",
           n >= 1, f"{n} committed record_pod_detail entr(y/ies) for machine 5 with the exit code of the killed container after log index {i0}")
    rc, out, _ = lib.nca_json("m1", "cluster", "status")
    info("cluster status after the write", f"leader {out['leader_id']}, voters {out['voter_ids']}, quorum {out['quorum_available']}, machines {out['machine_count']}")


def phase_remove():
    # m6, a controller that is not a voter, leaves; m5, a worker, is removed by an administrator
    creds = load_creds()
    rc, out, err = lib.dx("m6", "nca --json machine leave")
    result("controller m6 leaves (nca machine leave)", rc == 0, (out or err).decode()[:120])
    r = lib.request("m2", "DELETE", f"/v3/machines/{hexid(6)}", None, bearer=live.api_key())
    result("worker m5 is removed (DELETE /v3/machines/{id})", r["status"] in (200, 202, 204), f"status {r['status']} {r['message'] or ''}")

    def gone():
        ids = [m["id"] for m in lib.nca_json("m1", "machines")[1]["items"]]
        return hexid(4) not in ids and hexid(6) not in ids
    try:
        lib.wait_until("m4 and m6 removed", gone, 150, 3)
        ok = True
    except TimeoutError:
        ok = False
    ids = [m["id"][-1] for m in lib.nca_json("m1", "machines")[1]["items"]]
    result("both machines are gone from the committed machine table", ok, f"machines left: {ids}")
    rc, out, _ = lib.nca_json("m1", "cluster", "status")
    info("cluster after the removals", f"voters {out['voter_ids']}, quorum {out['quorum_available']}, machines {out['machine_count']}")
    for c in creds.values():
        c.close()


def phase_pass2():
    log(f"# pass2 load average at the start {lib.load_avg()}; {lib.now()}")
    creds = load_creds()
    for n in ("controller m6 (not a voter)", "worker m5"):
        c = creds[n]
        c.member = False
        c.removed = True
        c.name = n + " after its removal"
        c.label = c.name
    keep = {c.name: c for c in creds.values() if getattr(c, "removed", False)}
    keep["no certificate"] = creds["no certificate"]
    st = st_load()
    R = rows(st)
    cells = run_matrix("pass2", R, keep)
    summarize("pass2", cells)
    for c in creds.values():
        c.close()
    log(f"# pass2 load average at the end {lib.load_avg()}")


def phase_final():
    p1 = json.load(open(os.path.join(OUT, "matrix-pass1.json")))
    p2 = json.load(open(os.path.join(OUT, "matrix-pass2.json")))
    cells = p1 + p2
    bad = [c for c in cells if not c["match"]]
    log(f"# every cell: {len(cells)}; as the code says {len(cells) - len(bad)}; different {len(bad)}")
    writes = [c for c in cells if c["write"] and c["denied_expected"] and c["match"]]
    ch = [c for c in writes if c["state_changed"]["moved"] and not c["state_changed"].get("background_only")]
    log(f"# refused write-like cells: {len(writes)}; state moved in {len(ch)} beyond the cluster's own entries")
    admitted_w = [c for c in cells if c["write"] and not c["denied_expected"] and c["match"] and c["state_changed"]["moved"]]
    log(f"# admitted write-like cells that moved the state: {len(admitted_w)} -> " + "; ".join(f"{c['row']}|{c['cred']}: {describe_change(c['state_changed'])}" for c in admitted_w))
    # the cluster still works after all the refusals
    rc, out, _ = lib.nca_json("m1", "cluster", "status")
    result("after the run the cluster has its quorum and a leader", rc == 0 and out["quorum_available"], f"leader {out['leader_id']}, voters {out['voter_ids']}")
    rc, _, err = lib.nca_json("m1", "secret", "set", "s36probe3", "--value-stdin", input=b"s36-third-value")
    result("a write is still committed after the run", rc == 0, err[:100])
    log(f"# load average at the end {lib.load_avg()}; {lib.now()}")
    log("# summary: " + json.dumps({"results": len(RESULTS), "holds": sum(1 for _, ok in RESULTS if ok), "fails": sum(1 for _, ok in RESULTS if not ok)}))


if __name__ == "__main__":
    phase = sys.argv[1]
    {"setup": phase_setup, "pass1": phase_pass1, "positive": phase_positive, "remove": phase_remove, "pass2": phase_pass2,
     "final": phase_final}[phase]()
    log(f"# {phase}: {sum(1 for _, ok in RESULTS if ok)} HOLDS, {sum(1 for _, ok in RESULTS if not ok)} FAILS")
