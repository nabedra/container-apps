#!/usr/bin/env python3
"""SEC-042 on a live cluster: security actions leave an audit trail. Host side (WSL), standard library only.

    check.py run        performs every security action once, remote (HTTPS, a token) or local (the socket), one refused
                        secret write with a read token and one refused token creation with an infrastructure token,
                        then reads every journal and every event list and judges each action
    check.py scan       sentinel scan of the journals and events of the last run, with a planted positive per form
                        (also run at the end of `run`)

What is judged, per action: within 5 s of the success of the call, is there an event or a journal line of the
`nca` unit that names (1) the action, (2) the subject (token id, secret name or machine id), (3) the actor (the
acting token id, or `local`) and (4) has a time? The search window of an action is [call start - 0.5 s, success + 5 s]
and every event (cluster and daemon-local) and every `nca` journal line of all four machines inside it is read.
The patterns below were fixed before the first run and are never changed after seeing a result.

Secrets, keys and join tokens only live in this process's memory and in `$LIVE_WORK/sec042-values.json` (mode 600);
no output of this script holds one. Counts only. Needs `live prepare && live enroll` (LIVE_PREFIX, LIVE_SUBNET_PREFIX,
LIVE_CLONE set).
"""
import base64
import binascii
import http.client
import json
import os
import re
import secrets as pysecrets
import ssl
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

P = live.PREFIX
WORK = live.WORK
LIVE = os.path.expanduser("~/nca123/bin/live")
TAG = os.environ.get("SEC042_TAG", "")  # "control" for the run on the mutant: its own files, the product's stay
ASSETS = os.path.abspath(os.path.join(HERE, "..", "..", "evidence", "assets", "SEC-042", TAG))
STATE = os.path.join(WORK, f"sec042{TAG}-run.json")  # raw run (holds no secret: ids, times, names)
JOURNAL = os.path.join(WORK, f"sec042{TAG}-journal-{{m}}.jsonl")
SECRETS_FILE = os.path.join(WORK, f"sec042{TAG}-values.json")  # secret values, keys, join tokens; mode 600
MACH = ["m1", "m2", "m3", "m4"]
CTRL = ["m1", "m2", "m4"]
IP = live.ip_of
WINDOW_BEFORE = 0.5
WINDOW_AFTER = 5.0

# ---- the patterns, fixed before the first run -------------------------------------------------------------------
ACTION_RX = {
    "token_created": r"token.*(creat|issu|mint|confirm|invit)|(creat|issu|mint|confirm|invit)\w*.*token|api.?key|invite",
    "token_revoked": r"revok|token.*(delet|remov)|(delet|remov)\w*.*token",
    "secret_set": r"secret.*(set|put|writ|stor|updat|creat|version|rotat)|(set|put|writ|stor|rotat)\w*.*secret",
    "secret_removed": r"secret.*(remov|delet)|(remov|delet)\w*.*secret",
    "backup": r"backup",
    "machine_joined": r"machine\.joined|joined the cluster|machine.*join|join.*machine",
    "machine_gone": r"machine\.left|left the cluster|machine.*(remov|left|leav)|(remov|leav)\w*.*machine",
    "refused": r"forbidden|denied|refus|not allowed|permission|insufficient|\b403\b|unauthori",
}
LOCAL_RX = r"(?<![\w./-])local(?![\w./-])"


def now():
    return time.time()


def ts(e):
    return (e.get("timestamp") or e.get("ts") or 0) / 1000


def emit(tag, **data):
    print(tag + " " + json.dumps(data, sort_keys=True, default=str), flush=True)


# ---- the two ways to act ----------------------------------------------------------------------------------------
_ctx = None


def ctx():
    global _ctx
    if _ctx is None:
        _ctx = ssl.create_default_context(cadata=live.ca_pem())
    return _ctx


def rest(method, path, key, body=None, machine="m2", raw=False):
    """One HTTPS call with a bearer. Returns (status, parsed body or {"bytes": n, "sha256": ...}, t_start, t_end)."""
    t0 = now()
    c = http.client.HTTPSConnection(IP(machine), live.ADMIN_PORT, context=ctx(), timeout=120)
    h = {"Authorization": "Bearer " + key}
    if method != "GET":
        h["Idempotency-Key"] = uuid.uuid4().hex
    data = None
    if body is not None:
        h["Content-Type"] = "application/json"
        data = json.dumps(body)
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    payload = r.read()
    t1 = now()
    c.close()
    if raw:
        import hashlib
        return r.status, {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}, t0, t1
    try:
        return r.status, json.loads(payload), t0, t1
    except ValueError:
        return r.status, {"text": payload[:200].decode("utf8", "replace")}, t0, t1


def local(machine, *args, stdin=None, timeout=300):
    """`nca --json ARGS` through the socket of the machine. Returns (rc, parsed stdout or text, t_start, t_end)."""
    t0 = now()
    r = subprocess.run(["docker", "exec", "-i", f"{P}-{machine}", "nca", "--json", *args],
                       input=stdin, capture_output=True, text=True, timeout=timeout)
    t1 = now()
    text = r.stdout if r.returncode == 0 else (r.stderr or r.stdout)
    try:
        return r.returncode, json.loads(text), t0, t1
    except ValueError:
        return r.returncode, text.strip()[:300], t0, t1


def key_id(key):
    meta = key.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))["token_id"]


def join_bearer(token):
    """The bearer inside an `ncaj_` join token (base64url of a JSON with `bearer`)."""
    body = token[len("ncaj_"):]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["bearer"]


# ---- the run ----------------------------------------------------------------------------------------------------
ACTIONS = []
SECRET_STORE = {"values": {}, "keys": {}, "joins": {}}


def record(name, action, via, machine, subject, actors, t0, t1, ok, detail, route=None, expect_ok=True):
    row = {"n": len(ACTIONS) + 1, "name": name, "action": action, "via": via, "sent_to": machine, "subject": subject,
           "actors": actors, "t_start": t0, "t_ok": t1, "ok": ok, "detail": detail, "route": route, "expect_ok": expect_ok}
    ACTIONS.append(row)
    emit("ACTION", **{k: row[k] for k in ("n", "name", "via", "sent_to", "subject", "actors", "ok", "detail")},
         seconds=round(t1 - t0, 3))
    time.sleep(0.4)
    return row


def remote_token(name, scope, A, body_extra=None, via_invite=None, machine="m2"):
    """POST /v3/tokens (or machines:invite) then :confirm, as caller A. Returns (token id, value)."""
    body = {"scope": scope}
    if via_invite:
        path, body = "/v3/machines:invite", {"role": via_invite, "expires_in": 3600000}
    else:
        path = "/v3/tokens"
        body.update(body_extra or {})
    st, j, t0, _ = rest("POST", path, A["value"], body, machine)
    if st != 201:
        record(name, "token_created", "remote", machine, None, [A["id"]], t0, now(), False, f"create {st} {str(j)[:120]}")
        return None, None
    tid, value = j["id"], j["value"]
    st2, j2, _, t1 = rest("POST", f"/v3/tokens/{tid}:confirm", A["value"], {}, machine)
    ok = st2 == 200 and j2.get("active") is True
    record(name, "token_created", "remote", machine, tid, [A["id"]], t0, t1, ok, f"create {st}, confirm {st2}")
    return tid, value


def run():
    os.makedirs(WORK, exist_ok=True)
    A = {"value": live.api_key()}
    A["id"] = key_id(A["value"])
    uptime0 = open("/proc/loadavg").read().split()[:3]
    emit("START", load=uptime0, admin_token_id=A["id"], time=now())

    # values: random, kept in memory and in a mode-600 file
    V = {k: base64.b64encode(os.urandom(36)).decode() for k in ("r1", "r2", "l1", "l2", "ref")}
    SECRET_STORE["values"] = V

    # --- setup, not judged: a job the deploy token can name
    job = open(os.path.join(HERE, "job.py")).read()
    r = subprocess.run([LIVE, "client", "m2", "python3", "-"], input=job, capture_output=True, text=True, timeout=300)
    emit("SETUP_JOB", rc=r.returncode, out=r.stdout.strip()[-200:], err=r.stderr.strip()[-200:])
    if r.returncode:
        sys.exit(1)

    # --- token creation, remote (admin token A)
    created = {}
    for name, scope, extra, invite in [
        ("create read key", "read", None, None),
        ("create infrastructure key", "infrastructure", None, None),
        ("create deploy key", "deploy", {"workloads": ["job/sec042job"]}, None),
        ("create second admin key", "admin", None, None),
        ("create join-as-worker token (invite)", "join-as-worker", None, "worker"),
        ("create join-as-controller token (invite)", "join-as-controller", None, "controller"),
        ("create join-as-worker token for the first rejoin (invite)", "join-as-worker", None, "worker"),
    ]:
        tid, val = remote_token(name, scope, A, extra, invite)
        created[name] = {"id": tid, "value": val, "scope": scope}
    RD, IN, DP, A2 = (created["create read key"], created["create infrastructure key"], created["create deploy key"],
                      created["create second admin key"])
    JW_UNUSED = created["create join-as-worker token (invite)"]
    JC = created["create join-as-controller token (invite)"]
    JW1 = created["create join-as-worker token for the first rejoin (invite)"]
    for c in (RD, IN, DP, A2, JW_UNUSED, JC, JW1):
        if c["value"] is None:
            emit("ABORT", reason="a token was not created")
            sys.exit(1)
        (SECRET_STORE["joins"] if c["scope"].startswith("join") else SECRET_STORE["keys"])[c["id"]] = c["value"]
    SECRET_STORE["keys"][A["id"]] = A["value"]

    # --- token creation, local (socket of m1): a read key
    rc, j, t0, t1 = local("m1", "token", "create", "--scope", "read")
    LR = {"id": j.get("id") if isinstance(j, dict) else None, "value": j.get("value") if isinstance(j, dict) else None}
    record("create read key (local)", "token_created", "local", "m1", LR["id"], ["local"], t0, t1, rc == 0 and bool(LR["id"]), f"rc {rc}")
    if LR["value"]:
        SECRET_STORE["keys"][LR["id"]] = LR["value"]

    # --- secrets, remote (A)
    for step, val in (("set", V["r1"]), ("set again with a new value (rotation, version 2)", V["r2"])):
        st, j, t0, t1 = rest("PUT", "/v3/secrets/s042-remote", A["value"], {"value": val})
        record(f"secret {step} (remote)", "secret_set", "remote", "m2", "s042-remote", [A["id"]], t0, t1, st == 200,
               f"{st} version {j.get('version') if isinstance(j, dict) else None}", route="/v3/secrets/s042-remote")
    st, j, t0, t1 = rest("POST", "/v3/secrets/s042-remote:rotate", A["value"], {"value": V["r2"]})
    record("secret rotate action POST :rotate (remote)", "secret_set", "remote", "m2", "s042-remote", [A["id"]], t0, t1,
           st // 100 == 2, f"{st} {str(j)[:80]}", route="/v3/secrets/s042-remote:rotate", expect_ok=False)
    st, j, t0, t1 = rest("DELETE", "/v3/secrets/s042-remote", A["value"])
    record("secret removed (remote)", "secret_removed", "remote", "m2", "s042-remote", [A["id"]], t0, t1, st == 200 and j.get("removed") is True, f"{st} {j}",
           route="/v3/secrets/s042-remote")

    # --- the two refusals
    st, j, t0, t1 = rest("PUT", "/v3/secrets/s042-refused", RD["value"], {"value": V["ref"]}, "m2")
    record("refused: secret write with the read key", "refused", "remote", "m2", RD["id"], [RD["id"]], t0, t1, st == 403, f"{st} {str(j)[:100]}",
           route="/v3/secrets/s042-refused")
    st, j, t0, t1 = rest("POST", "/v3/tokens", IN["value"], {"scope": "read"}, "m2")
    record("refused: token creation with the infrastructure key", "refused", "remote", "m2", IN["id"], [IN["id"]], t0, t1, st == 403, f"{st} {str(j)[:100]}",
           route="/v3/tokens")

    # --- secrets, local (socket of m1)
    for step, val in (("set", V["l1"]), ("set again with a new value (rotation, version 2)", V["l2"])):
        rc, j, t0, t1 = local("m1", "secret", "set", "s042-local", "--value-stdin", stdin=val)
        record(f"secret {step} (local)", "secret_set", "local", "m1", "s042-local", ["local"], t0, t1, rc == 0, f"rc {rc} {str(j)[:60] if rc else ''}")
    rc, j, t0, t1 = local("m1", "secret", "remove", "s042-local")
    record("secret removed (local)", "secret_removed", "local", "m1", "s042-local", ["local"], t0, t1, rc == 0, f"rc {rc}")

    # --- backup, remote and local
    st, j, t0, t1 = rest("GET", "/v3/backup", A["value"], None, "m2", raw=True)
    record("backup taken (remote)", "backup", "remote", "m2", "cluster", [A["id"]], t0, t1, st == 200 and j["bytes"] > 0, f"{st} {j.get('bytes')} bytes",
           route="/v3/backup")
    rc, j, t0, t1 = local("m1", "cluster", "backup", "--out", "/root/sec042-local-backup.db")
    record("backup taken (local)", "backup", "local", "m1", "cluster", ["local"], t0, t1, rc == 0, f"rc {rc}")
    subprocess.run(["docker", "exec", f"{P}-m1", "rm", "-f", "/root/sec042-local-backup.db"], capture_output=True)

    # --- machines: m3 (worker, id ...3) removed with the infrastructure key, joins with JW1, is removed locally,
    #     joins with a locally created token, leaves locally
    def machines():
        rc, j, *_ = local("m1", "machines")
        return {m["address"]: m for m in j["items"]} if rc == 0 else {}

    def m3_id():
        m = machines().get(f"{IP('m3')}:{live.ADMIN_PORT}")
        return m["id"] if m else None

    def wait_left():
        end = now() + 150
        while now() < end:
            r = subprocess.run(["docker", "exec", f"{P}-m3", "nca", "status"], capture_output=True, text=True)
            if "left cluster" in (r.stdout + r.stderr) or "left its cluster" in (r.stdout + r.stderr):
                return True
            time.sleep(3)
        return False

    def join_m3(token, name, actors):
        for attempt in range(3):
            rc, j, t0, t1 = local("m3", "join", "--peer", f"{IP('m2')}:{live.ADMIN_PORT}", "--token-stdin",
                                  "--advertise", f"{IP('m3')}:{live.ADMIN_PORT}", stdin=token + "\n")
            if rc == 0:
                break
            emit("JOIN_RETRY", attempt=attempt, rc=rc, err=str(j)[:200])
            time.sleep(10)
        time.sleep(1)
        mid = None
        end = now() + 60
        while now() < end and not mid:
            mid = m3_id()
            time.sleep(1)
        record(name, "machine_joined", "local (join token)", "m2", mid, actors, t0, t1, rc == 0 and bool(mid), f"rc {rc}")
        return mid

    old = m3_id()
    st, j, t0, t1 = rest("DELETE", f"/v3/machines/{old}", IN["value"], None, "m2")
    record("machine removed (remote, infrastructure key)", "machine_gone", "remote", "m2", old, [IN["id"]], t0, t1, st == 200 and j.get("removed") is True, f"{st} {j}",
           route=f"/v3/machines/{old}")
    emit("WAIT_LEFT", left=wait_left())
    new1 = join_m3(JW1["value"], "machine joined (join token created remotely)", [JW1["id"], "local"])
    time.sleep(8)
    rc, j, t0, t1 = local("m1", "machine", "remove", new1 or "x")
    record("machine removed (local)", "machine_gone", "local", "m1", new1, ["local"], t0, t1, rc == 0, f"rc {rc} {str(j)[:100]}")
    emit("WAIT_LEFT", left=wait_left())
    rc, j, t0, t1 = local("m1", "machine", "invite", "--role", "worker", "--expires-in", "60m")
    LJ = {"id": j.get("id") if isinstance(j, dict) else None, "value": j.get("value") if isinstance(j, dict) else None}
    record("create join-as-worker token (invite, local)", "token_created", "local", "m1", LJ["id"], ["local"], t0, t1, rc == 0 and bool(LJ["id"]), f"rc {rc}")
    if LJ["value"]:
        SECRET_STORE["joins"][LJ["id"]] = LJ["value"]
    new2 = join_m3(LJ["value"], "machine joined (join token created locally)", [LJ["id"], "local"])
    time.sleep(8)
    rc, j, t0, t1 = local("m3", "machine", "leave", timeout=400)
    record("machine left (local, machine leave on the machine)", "machine_gone", "local", "m3", new2, ["local"], t0, t1, rc == 0, f"rc {rc} {str(j)[:100]}")

    # --- token revocation: every kind, remote with A; one locally
    for name, tok in (("revoke read key", RD), ("revoke infrastructure key", IN), ("revoke deploy key", DP), ("revoke admin key", A2),
                      ("revoke join-as-worker token", JW_UNUSED), ("revoke join-as-controller token", JC)):
        st, j, t0, t1 = rest("DELETE", f"/v3/tokens/{tok['id']}", A["value"])
        record(f"{name} (remote)", "token_revoked", "remote", "m2", tok["id"], [A["id"]], t0, t1, st == 200 and j.get("revoked") is True, f"{st} {j}",
               route=f"/v3/tokens/{tok['id']}")
    rc, j, t0, t1 = local("m1", "token", "revoke", LR["id"] or "x")
    record("revoke read key (local)", "token_revoked", "local", "m1", LR["id"], ["local"], t0, t1, rc == 0 and isinstance(j, dict) and j.get("revoked") is True, f"rc {rc} {str(j)[:60]}")

    time.sleep(WINDOW_AFTER + 2)
    ACTIONS_END = now()

    # values file (mode 600) for the scan and a re-run of `scan`
    fd = os.open(SECRETS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(SECRET_STORE, f)
    collect(A, ACTIONS_END)
    json.dump({"actions": ACTIONS, "start_load": uptime0, "end_load": open("/proc/loadavg").read().split()[:3], "admin_token_id": A["id"]},
              open(STATE, "w"), indent=1)
    analyse()


# ---- collection -------------------------------------------------------------------------------------------------
def collect(A, until):
    """Complete journals of the four machines and every event list, written under $LIVE_WORK."""
    for m in MACH:
        r = subprocess.run(["docker", "exec", f"{P}-{m}", "journalctl", "--no-pager", "-o", "json"], capture_output=True, timeout=300)
        with open(JOURNAL.format(m=m), "wb") as f:
            f.write(r.stdout)
        emit("JOURNAL", machine=m, bytes=len(r.stdout), lines=r.stdout.count(b"\n"))
    events = []
    token = None
    seen_tokens = set()
    while len(seen_tokens) < 60:
        path = "/v3/events?limit=500" + (f"&page_token={token}" if token else "")
        st, j, *_ = rest("GET", path, A["value"])
        if st != 200:
            emit("EVENTS_FAILED", status=st, body=str(j)[:200])
            break
        events += j["items"]
        token = j.get("next_page_token")
        if not token or token in seen_tokens:
            break
        seen_tokens.add(token)
    json.dump(events, open(os.path.join(WORK, f"sec042{TAG}-events.json"), "w"))
    local_events = {}
    for m in MACH:
        rc, j, *_ = local(m, "events", "--daemon", "--limit", "1000")
        local_events[m] = j["items"] if rc == 0 and isinstance(j, dict) else []
        emit("LOCAL_EVENTS", machine=m, rc=rc, n=len(local_events[m]))
    json.dump(local_events, open(os.path.join(WORK, f"sec042{TAG}-local-events.json"), "w"))
    emit("EVENTS", n=len(events), types=sorted({e["type"] for e in events}))


def journal_lines(unit_only=True):
    out = []
    for m in MACH:
        for raw in open(JOURNAL.format(m=m), "rb"):
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if unit_only and e.get("_SYSTEMD_UNIT") != "nca.service":
                continue
            msg = e.get("MESSAGE", "")
            if isinstance(msg, list):
                msg = bytes(msg).decode("utf8", "replace")
            out.append({"m": m, "t": int(e["__REALTIME_TIMESTAMP"]) / 1e6, "msg": msg, "unit": e.get("_SYSTEMD_UNIT")})
    return out


# ---- judgement --------------------------------------------------------------------------------------------------
def analyse():
    st = json.load(open(STATE))
    actions = st["actions"]
    events = json.load(open(os.path.join(WORK, f"sec042{TAG}-events.json")))
    local_events = json.load(open(os.path.join(WORK, f"sec042{TAG}-local-events.json")))
    lines = journal_lines()
    rows, excerpts = [], []
    for a in actions:
        lo, hi = a["t_start"] - WINDOW_BEFORE, a["t_ok"] + WINDOW_AFTER
        evs = [("event", e, ts(e)) for e in events if lo <= ts(e) <= hi]
        evs += [("daemon event (" + m + ")", e, ts(e)) for m, es in local_events.items() for e in es if lo <= ts(e) <= hi]
        jl = [("journal " + x["m"], x, x["t"]) for x in lines if lo <= x["t"] <= hi]
        rx = re.compile(ACTION_RX[a["action"]], re.I)
        subj = a["subject"]
        refused = a["action"] == "refused"
        matched = []  # records that name the action
        for src, rec, t in evs + jl:
            text = (rec["type"] + " " + json.dumps(rec, sort_keys=True)) if src.startswith(("event", "daemon")) else rec["msg"]
            if rx.search(text) or (refused and a["subject"] in text and a["route"] in text):
                matched.append((src, t, text, rec))
        fields = {"action": [], "subject": [], "actor": [], "time": []}
        for src, t, text, rec in matched:
            tag = f"{src}" + (f"#{rec['id']}:{rec['type']}" if src.startswith(("event", "daemon")) else "")
            fields["action"].append(tag)
            if refused:
                if a["subject"] in text and a["route"] in text:
                    fields["subject"].append(tag)
                    fields["actor"].append(tag)
                continue
            if subj and subj in text:
                fields["subject"].append(tag)
            if any((x in text if x != "local" else re.search(LOCAL_RX, text)) for x in a["actors"]):
                fields["actor"].append(tag)
            if lo <= t <= hi:
                fields["time"].append(tag)
        if refused:
            fields["time"] = list(fields["subject"])
        if a["action"] == "backup":
            fields["subject"] = ["n/a: the record lists no subject for a backup"] + [f for f in fields["subject"]]
        rows.append({k: a[k] for k in ("n", "name", "action", "via", "sent_to", "subject", "actors", "ok", "detail")} |
                    {"seconds": round(a["t_ok"] - a["t_start"], 3), "fields": {k: sorted(set(v)) for k, v in fields.items()},
                     "window_events": len(evs), "window_lines": len(jl), "matching_records": len(matched)})
        excerpts.append((a, evs, jl, matched))
    print_table(rows)
    write_assets(st, rows, excerpts)
    scan()


def print_table(rows):
    print("\n| # | action | via | subject | actor | action named | subject | actor | time |")
    for r in rows:
        f = r["fields"]

        def cell(k):
            v = [x for x in f[k] if not x.startswith("n/a")]
            return (str(len(v)) + " " + ", ".join(v[:2])) if v else ("n/a" if f[k] and k == "subject" else "NO")
        print(f"| {r['n']} | {r['name']} | {r['via']} | {r['subject']} | {','.join(r['actors'])} | {cell('action')} | {cell('subject')} | {cell('actor')} | {cell('time')} |")


def write_assets(st, rows, excerpts):
    os.makedirs(ASSETS, exist_ok=True)
    sen = sentinels()
    redacted = [0]

    def red(s):
        for _cat, _lbl, val in sen:
            for form in forms(val):
                f = form.decode("latin1") if isinstance(form, bytes) else form
                if f and f in s:
                    s = s.replace(f, "[REDACTED]")
                    redacted[0] += 1
        return s

    json.dump(rows, open(os.path.join(ASSETS, "actions.json"), "w"), indent=1)
    noisy = re.compile(r"openraft|::swim|reconciler|raft::|scheduler|usage|net::|proxy|wake")
    with open(os.path.join(ASSETS, "windows.txt"), "w") as f:
        for a, evs, jl, matched in excerpts:
            f.write(f"## {a['n']} {a['name']} via {a['via']} sent to {a['sent_to']}  call {time.strftime('%H:%M:%S', time.gmtime(a['t_start']))}.{int(a['t_start'] % 1 * 1000):03d} -> "
                    f"success {time.strftime('%H:%M:%S', time.gmtime(a['t_ok']))}.{int(a['t_ok'] % 1 * 1000):03d} ({a['t_ok'] - a['t_start']:.3f} s) detail: {red(a['detail'])}\n")
            f.write(f"   window {a['t_start'] - WINDOW_BEFORE:.3f} .. {a['t_ok'] + WINDOW_AFTER:.3f}: {len(evs)} events, {len(jl)} nca journal lines, {len(matched)} naming the action\n")
            for src, rec, t in evs:
                f.write(f"   {src} {time.strftime('%H:%M:%S', time.gmtime(t))}.{int(t % 1 * 1000):03d} {red(json.dumps(rec, sort_keys=True))[:400]}\n")
            omitted = 0
            for src, rec, t in jl:
                if noisy.search(rec["msg"]):
                    omitted += 1
                    continue
                f.write(f"   {src} {time.strftime('%H:%M:%S', time.gmtime(t))}.{int(t % 1 * 1000):03d} {red(rec['msg'])[:300]}\n")
            f.write(f"   ({omitted} journal lines of raft, swim, reconciler, scheduler, usage, net, proxy and wake omitted here; all were read by the check)\n")
    emit("ASSETS", redactions=redacted[0], dir=ASSETS)


# ---- sentinel scan ----------------------------------------------------------------------------------------------
def sentinels():
    s = json.load(open(SECRETS_FILE))
    out = []
    for k, v in s["values"].items():
        out.append(("secret value", k, v.encode()))
    for k, v in s["keys"].items():
        out.append(("api key", k, v.encode()))
        parts = v.split(".")
        if len(parts) == 3 and len(parts[2]) >= 16:
            out.append(("api key", k + " secret part", parts[2].encode()))
    for k, v in s["joins"].items():
        out.append(("join token", k, v.encode()))
        try:
            b = join_bearer(v)
            out.append(("join token", k + " bearer", b.encode()))
            out.append(("join token", k + " bearer secret", b.split("_", 2)[-1].encode()))
        except Exception:
            pass
    return [x for x in out if len(x[2]) >= 16]


def _b64(data, urlsafe):
    return (base64.urlsafe_b64encode(data) if urlsafe else base64.b64encode(data)).rstrip(b"=")


def forms(val):
    """The value as it is, in base64 (3 alignments), base64url (3 alignments) and hex (both cases)."""
    out = [val, binascii.hexlify(val), binascii.hexlify(val).upper()]
    for urlsafe in (False, True):
        for k in (0, 1, 2):
            enc = _b64(b"\0" * k + val, urlsafe)
            lead = {0: 0, 1: 2, 2: 3}[k]
            rem = (k + len(val)) % 3
            trail = {0: 0, 1: 3, 2: 2}[rem]
            f = enc[lead:len(enc) - trail] if trail else enc[lead:]
            out.append(f)
    return list(dict.fromkeys(x for x in out if len(x) >= 12))


def form_names(val):
    names = ["raw", "hex", "HEX"] + [f"{'b64url' if u else 'b64'}+{k}" for u in (False, True) for k in (0, 1, 2)]
    fs = [val, binascii.hexlify(val), binascii.hexlify(val).upper()]
    for u in (False, True):
        for k in (0, 1, 2):
            enc = _b64(b"\0" * k + val, u)
            lead = {0: 0, 1: 2, 2: 3}[k]
            rem = (k + len(val)) % 3
            trail = {0: 0, 1: 3, 2: 2}[rem]
            fs.append(enc[lead:len(enc) - trail] if trail else enc[lead:])
    return list(zip(names, fs))


def count_all(corpus, sen):
    """{(category, form): number of occurrences of any value of the category in that form}; counts only."""
    res = {}
    for cat, _lbl, val in sen:
        for name, f in form_names(val):
            if len(f) >= 12:
                res[(cat, name)] = res.get((cat, name), 0) + corpus.count(f)
    return res


def scan():
    sen = sentinels()
    corpora = {}
    for m in MACH:
        corpora[f"journal {m} (all units)"] = open(JOURNAL.format(m=m), "rb").read()
    corpora["cluster events"] = open(os.path.join(WORK, f"sec042{TAG}-events.json"), "rb").read()
    corpora["daemon events"] = open(os.path.join(WORK, f"sec042{TAG}-local-events.json"), "rb").read()
    st = json.load(open(STATE))
    audit = "\n".join(x["msg"] for x in journal_lines() if re.search("|".join(ACTION_RX.values()), x["msg"], re.I)).encode()
    corpora["audit lines (nca lines naming any action)"] = audit
    result = {}
    total = 0
    for name, data in corpora.items():
        c = count_all(data, sen)
        n = sum(c.values())
        total += n
        pem = len(re.findall(rb"PRIVATE KEY", data))
        total += pem
        result[name] = {"bytes": len(data), "hits": n, "private key headers": pem}
        emit("SCAN", corpus=name, bytes=len(data), hits=n, private_key_headers=pem)
    # planted positive: one value of each category in each form, appended to the first journal in memory
    base = corpora["journal m1 (all units)"]
    planted = {}
    for cat in ("secret value", "api key", "join token"):
        val = next(v for c, _l, v in sen if c == cat)
        for name, f in form_names(val):
            if len(f) < 12:
                continue
            before = count_all(base, sen)[(cat, name)]
            after = count_all(base + b"\nplanted " + f + b"\n", sen)[(cat, name)]
            planted[f"{cat} / {name}"] = after - before
    clean = count_all(base + b"\nplanted nothing of any value\n", sen)
    ok = all(v >= 1 for v in planted.values())
    emit("PLANTED", forms=len(planted), found_in_all=ok, minimum=min(planted.values()), maximum=max(planted.values()))
    emit("SCAN_TOTAL", sentinel_values=len(sen), hits=total, categories=sorted({c for c, *_ in sen}),
         private_keys_supplied=0, note="no private key was supplied; the generic PEM header search is the private key sentinel")
    os.makedirs(ASSETS, exist_ok=True)
    json.dump({"sentinel_values": len(sen), "by_category": {c: sum(1 for x in sen if x[0] == c) for c in {x[0] for x in sen}},
               "corpora": result, "planted": planted, "total_hits": total}, open(os.path.join(ASSETS, "scan.json"), "w"), indent=1)


def subjects():
    """Extra, not part of the judgement: how often each token id and secret name of the run occurs anywhere in the complete
    journals (all units, all four machines) and in the event lists. Counts only."""
    st = json.load(open(STATE))
    names = sorted({a["subject"] for a in st["actions"] if a["subject"] and a["subject"] != "cluster" and not a["subject"].startswith("0000")}
                   | {st["admin_token_id"]})
    journals = b"".join(open(JOURNAL.format(m=m), "rb").read() for m in MACH)
    events = open(os.path.join(WORK, f"sec042{TAG}-events.json"), "rb").read() + open(os.path.join(WORK, f"sec042{TAG}-local-events.json"), "rb").read()
    res = {n: {"journals": journals.count(n.encode()), "events": events.count(n.encode())} for n in names}
    emit("SUBJECTS", ids_and_names=len(names), with_any_hit=sum(1 for v in res.values() if v["journals"] or v["events"]), counts=res)
    os.makedirs(ASSETS, exist_ok=True)
    json.dump(res, open(os.path.join(ASSETS, "subjects.json"), "w"), indent=1)


def export():
    """Raw assets: the event lists and the `nca` unit journal of the four machines (gzip), redacted of every sentinel first."""
    import gzip
    sen = sentinels()
    redacted = [0]

    def red(text):
        for _c, _l, val in sen:
            for form in forms(val):
                f = form.decode("latin1")
                if f in text:
                    text = text.replace(f, "[REDACTED]")
                    redacted[0] += 1
        return text

    os.makedirs(ASSETS, exist_ok=True)
    for src, dst in ((f"sec042{TAG}-events.json", "events.json"), (f"sec042{TAG}-local-events.json", "daemon-events.json")):
        open(os.path.join(ASSETS, dst), "w").write(red(json.dumps(json.load(open(os.path.join(WORK, src))), indent=1, sort_keys=True)))
    with gzip.open(os.path.join(ASSETS, "journal-nca-unit.txt.gz"), "wt") as f:
        for x in sorted(journal_lines(), key=lambda x: (x["m"], x["t"])):
            f.write(f"{x['m']} {time.strftime('%H:%M:%S', time.gmtime(x['t']))}.{int(x['t'] % 1 * 1000):03d} {red(x['msg'])}\n")
    emit("EXPORT", redactions=redacted[0], dir=ASSETS)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "run":
        run()
    elif cmd == "scan":
        analyse()
    elif cmd == "export":
        export()
    elif cmd == "subjects":
        subjects()
    else:
        sys.exit("usage: check.py run|scan")
