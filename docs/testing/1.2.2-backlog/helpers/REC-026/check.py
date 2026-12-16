#!/usr/bin/env python3
"""REC-026 on a live cluster (the host side). Run on the WSL host after up.sh: check.py OUT_DIR

Source: m1..m3 (three controllers). Fresh machine: m4, never enrolled. The check
  1. fills the source (2 apps with 3 revisions each, 4 secrets, 5 tokens of 4 kinds with 1 revoked, 2 webhooks,
     2 scheduled jobs, a price sheet, a machine scale, a retained volume, one finished run),
  2. shows that revision and newest event do not move for 10 s around the backup, reads every collection through
     the API, takes the backup and the restore authority, reads again,
  3. makes 5 later writes of different kinds and reads the source once more (kept only for the control),
  4. restores on m4 with the restore authority, reads every collection of the restored cluster,
  5. compares, probes the old keys and the old machine certificates, hashes the secrets inside new containers,
  6. runs the negative controls (the same comparison against wrong inputs).
No key and no secret value is printed or written to OUT_DIR; values and keys live in $LIVE_WORK (0600).
"""
import base64
import hashlib
import http.client
import json
import os
import secrets as pysecrets
import ssl
import subprocess
import sys
import threading
import time

P = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
WORK = os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{P}"))
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
LOG = open(os.path.join(OUT, "check.log"), "a", buffering=1)
RESULTS = []
CLIENT = f"{P}-client"
FIXTURE = f"{SUBNET}.29:5000/live/busybox:stable"
NEW_NAME = f"{P}-restored"
SRC = ["m1", "m2", "m3"]
FRESH = "m4"


def ip(m):
    return f"{SUBNET}.1{m[1:]}"


def ctr(m):
    return f"{P}-{m}"


def say(*a):
    line = " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")


def load():
    return open("/proc/loadavg").read().split()[0]


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    say(("PASS " if ok else "FAIL ") + name + (": " + str(detail) if detail != "" else ""))
    return ok


def sha(b):
    return hashlib.sha256(b).hexdigest()


def run(cmd, input=None, timeout=300, env=None):
    r = subprocess.run(cmd, input=input, capture_output=True, timeout=timeout, env=env)
    return r.returncode, r.stdout, r.stderr


def mx(m, *cmd, input=None, timeout=300):
    return run(["docker", "exec", "-i", ctr(m), *cmd], input=input, timeout=timeout)


def nca(m, *args, input=None, timeout=300):
    """`nca --json ARGS` on a machine: (rc, parsed body or text)."""
    rc, out, err = mx(m, "nca", "--json", *args, input=input, timeout=timeout)
    try:
        return rc, json.loads(out)
    except ValueError:
        return rc, out.decode(errors="replace").strip() + err.decode(errors="replace").strip()


def ops(endpoint_ip, key, step, *extra, input=None, timeout=600):
    env = dict(os.environ, NCA_ENDPOINT=f"https://{endpoint_ip}:7400", NCA_API_KEY=key,
               NCA_FIXTURE_IMAGE=FIXTURE, PYTHONPATH="/sdk/src")
    rc, out, err = run(["docker", "exec", "-i", "-e", "NCA_ENDPOINT", "-e", "NCA_API_KEY", "-e", "NCA_FIXTURE_IMAGE", "-e", "PYTHONPATH",
                        CLIENT, "python3", "/tmp/ops.py", step, *extra], input=input, timeout=timeout, env=env)
    return rc, out.decode(errors="replace"), err.decode(errors="replace")


# ---- raw API client -------------------------------------------------------------------------------------

def key_meta(key):
    meta = key.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))


def ca_pem(key):
    ca = key_meta(key)["ca_certificate"].strip()
    if ca.startswith("-----BEGIN"):
        return ca + "\n"
    return "-----BEGIN CERTIFICATE-----\n" + base64.encodebytes(base64.b64decode(ca)).decode() + "-----END CERTIFICATE-----\n"


class Api:
    def __init__(self, host, key, ca_from=None):
        self.host, self.key = host, key
        self.ctx = ssl.create_default_context(cadata=ca_pem(ca_from or key))

    def call(self, method, path, params=None, timeout=60):
        if params:
            path += "?" + "&".join(f"{k}={v}" for k, v in params.items())
        c = http.client.HTTPSConnection(self.host, 7400, context=self.ctx, timeout=timeout)
        try:
            c.request(method, path, headers={"Authorization": f"Bearer {self.key}", "X-NCA-API-Version": "3"})
            r = c.getresponse()
            body = r.read()
            try:
                return r.status, json.loads(body)
            except ValueError:
                return r.status, body.decode(errors="replace")[:300]
        finally:
            c.close()

    def get(self, path, params=None):
        st, body = self.call("GET", path, params)
        if st != 200:
            raise RuntimeError(f"GET {path} -> {st} {str(body)[:200]}")
        return body

    def items(self, path, params=None):
        params = dict(params or {}, limit=1000)
        out = []
        while True:
            body = self.get(path, params)
            out += body["items"]
            if not body.get("next_page_token"):
                return out
            params["page_token"] = body["next_page_token"]


def newest_event(api, after=None, known=None):
    """(newest event id, all events after `after`); with `known` events already read, only the tail is fetched."""
    params = {} if after is None else {"cursor": after}
    ev = api.items("/v3/events", params)
    return (ev[-1]["id"] if ev else after), ev


def state_now(api, last):
    """(revision, newest event id) of the cluster."""
    rev = api.get("/v3/cluster/status")["revision"]
    tail = api.items("/v3/events", {"cursor": last})
    return rev, (tail[-1]["id"] if tail else last)


# ---- reading every collection ---------------------------------------------------------------------------

def read_all(api, machine, deployment_ids, label):
    t0 = time.time()
    R = {}
    R["cluster"] = api.get("/v3/cluster/status")
    R["apps"] = api.items("/v3/apps")
    ids = [a["id"] for a in R["apps"]]
    for i in ids:
        R[f"history:{i}"] = api.items(f"/v3/apps/{i}/history")
        rc, h = nca(machine, "app", "history", i)
        R[f"history_cli:{i}"] = h if rc == 0 else f"exit {rc}: {h}"
    R["jobs"] = api.items("/v3/jobs")
    R["runs"] = api.items("/v3/runs")
    R["webhooks"] = api.items("/v3/webhooks")
    R["secrets"] = api.items("/v3/secrets")
    R["volumes"] = api.items("/v3/volumes")
    R["volumes_retained"] = api.items("/v3/volumes", {"state": "retained"})
    R["certificates"] = api.items("/v3/certificates")
    for name, path in (("prices", "/v3/prices"), ("machine_scale", "/v3/machine-scale")):
        st, body = api.call("GET", path)
        R[name] = body if st == 200 else {"status": st}
    R["deployments"] = {}
    for d in deployment_ids:
        st, body = api.call("GET", f"/v3/deployments/{d}")
        R["deployments"][d] = body if st == 200 else {"status": st, "body": body}
    R["tokens"] = api.items("/v3/tokens")
    R["machines"] = api.items("/v3/machines")
    R["events"] = api.items("/v3/events")
    rc, sdk, err = ops(api.host, api.key, "sdk-dump")
    line = [l for l in sdk.splitlines() if l.startswith("SDKDUMP ")]
    R["sdk"] = json.loads(line[0][8:]) if line else {"error": err[-300:]}
    say(f"READ {label}: {len(R['apps'])} apps, {len(R['jobs'])} jobs, {len(R['webhooks'])} webhooks, {len(R['secrets'])} secrets, "
        f"{len(R['tokens'])} tokens, {len(R['runs'])} runs, {len(R['volumes'])} volumes, {len(R['events'])} events, revision {R['cluster']['revision']}, "
        f"{time.time() - t0:.1f} s, load {load()}")
    return R


# Declared before the first comparison. Differences that are allowed, and why:
#  - `cluster`: only `id` and `revision` are compared (counts and the leader are runtime facts of the machines).
#  - `deployments`: only `deployment_id` and `revision` are compared; `state`, `message` and `apps` describe the pods
#    that run now, and the restored cluster has none until the scheduler starts them.
#  - `machines` and `tokens`: they must differ (the restore creates a fresh CA, a new admin key and no other machine);
#    they are checked on their own, not compared.
#  - `sdk` holds the same answers through the SDK; its `machines.list` and `tokens.list` follow the same rule.
#  - the request id and the time of an answer are headers, which are not part of any body compared here.
# Nothing else is ignored: every other difference is printed.
def normalize(R):
    N = {}
    for k, v in R.items():
        if k == "cluster":
            N[k] = {"id": v["id"], "revision": v["revision"]}
        elif k == "deployments":
            N[k] = {d: ({"deployment_id": b.get("deployment_id"), "revision": b.get("revision")} if "deployment_id" in b else b)
                    for d, b in v.items()}
        elif k in ("machines", "tokens"):
            continue
        elif k == "sdk":
            N[k] = {a: b for a, b in v.items() if a not in ("machines.list", "tokens.list")}
        else:
            N[k] = v
    return N


def jdiff(a, b, path=""):
    if type(a) is not type(b):
        return [(path or ".", a, b)]
    if isinstance(a, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            if k not in a:
                out.append((f"{path}.{k}", "<absent>", b[k]))
            elif k not in b:
                out.append((f"{path}.{k}", a[k], "<absent>"))
            else:
                out += jdiff(a[k], b[k], f"{path}.{k}")
        return out
    if isinstance(a, list):
        out = [(f"{path}[len]", len(a), len(b))] if len(a) != len(b) else []
        for i, (x, y) in enumerate(zip(a, b)):
            out += jdiff(x, y, f"{path}[{i}]")
        return out
    return [] if a == b else [(path, a, b)]


def split_events(N, newest):
    """The events up to the reference cursor, and the ones after it (the restore's own additions)."""
    ev = N["events"]
    return dict(N, events=[e for e in ev if e["id"] <= newest]), [e for e in ev if e["id"] > newest]


def short(x):
    s = json.dumps(x, sort_keys=True, default=str)
    return s if len(s) < 160 else s[:157] + "..."


def compare(ref, got, label):
    """The JSON difference of two readings, events cut at the reference's newest cursor: (diff, tail events of `got`)."""
    n_ref = normalize(ref)
    newest = ref["events"][-1]["id"] if ref["events"] else 0
    n_got, tail = split_events(normalize(got), newest)
    diff = jdiff(n_ref, n_got)
    say(f"DIFF {label}: {len(diff)} differences")
    for p, a, b in diff[:40]:
        say(f"   {p}: {short(a)}  |  {short(b)}")
    return diff, tail


# ---- the cluster ------------------------------------------------------------------------------------------

def wait_until(what, fn, timeout, every=2):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            last = fn()
            if last:
                return last
        except Exception as e:  # noqa: BLE001
            last = repr(e)[:120]
        time.sleep(every)
    say(f"TIMEOUT {what}: {last}")
    return None


def pods_of(api, app):
    return api.items(f"/v3/apps/{app}/pods")


def wait_pods(api, wants, timeout=240):
    def ok():
        for app, n in wants.items():
            pods = pods_of(api, app)
            if len([p for p in pods if p.get("ready")]) < n:
                return False
        return True
    return wait_until(f"pods ready {wants}", ok, timeout, 3)


def containers(m, prefix):
    rc, out, _ = mx(m, "docker", "ps", "--format", "{{.Names}}")
    return [n for n in out.decode().split() if n.startswith(prefix)]


def env_hashes(machines, app, names):
    """{(machine, container, NAME): sha256 of the value inside the container} (never the value)."""
    res = {}
    for m in machines:
        for c in containers(m, f"nca-{app}-"):
            for n in names:
                rc, out, _ = mx(m, "docker", "exec", c, "printenv", n)
                res[(m, c, n)] = sha(out[:-1] if out.endswith(b"\n") else out) if rc == 0 else None
    return res


# The route each kind of key may read, so that a refusal is told apart from a missing scope.
PROBE = {"admin": "/v3/apps", "admin2": "/v3/apps", "read": "/v3/apps", "read-revoked": "/v3/apps",
         "infrastructure": "/v3/cluster/status", "deploy": "/v3/apps/web/status"}


def main():
    say(f"# REC-026 run {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}, load {load()}")
    rc, out, _ = run(["docker", "cp", os.path.join(HERE, "ops.py"), f"{CLIENT}:/tmp/ops.py"])
    admin = open(os.path.join(WORK, "api_key")).read().strip()
    src = Api(ip("m1"), admin)
    old_version = nca("m1", "version")[1]
    say("VERSION", old_version)

    # ---- 1. fill the source
    vals = {n: pysecrets.token_urlsafe(24) for n in ("sec-a", "sec-b", "sec-c", "sec-d")}
    vals["late"] = pysecrets.token_urlsafe(24)
    with open(os.path.join(WORK, "values.json"), "w") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump(vals, f)
    for n in ("sec-a", "sec-b", "sec-c", "sec-d"):
        rc, o = nca("m1", "secret", "set", n, "--value-stdin", input=vals[n].encode())
        check(f"secret {n} set", rc == 0, f"version {o.get('version') if isinstance(o, dict) else o}")
    dep_ids = []

    def step(label, *args, expect_deployment=True):
        rc, out, err = ops(ip("m1"), admin, *args)
        say(f"OPS {label}: rc {rc} {out.strip()[-300:]} {err.strip()[-300:] if rc else ''}")
        for line in out.splitlines():
            try:
                d = json.loads(line[line.index("{"):]) if "{" in line else {}
            except ValueError:
                d = {}
            for k in ("deployment",):
                if isinstance(d, dict) and d.get(k):
                    dep_ids.append(d[k])
        return rc == 0

    ok = step("apps 1", "apps", "1") and step("apps 2", "apps", "2") and step("apps 3", "apps", "3")
    ok = ok and step("scratch", "scratch") and step("jobs", "jobs") and step("misc", "misc")
    check("setup deployments", ok, f"{len(dep_ids)} deployments")
    if not ok:
        return finish()

    # tokens: 5 of four kinds, one revoked
    tokens = {}
    for name, args in (("admin2", ["--scope", "admin"]), ("read", ["--scope", "read"]), ("infrastructure", ["--scope", "infrastructure"]),
                       ("deploy", ["--scope", "deploy", "--workload", "app/web"]), ("read-revoked", ["--scope", "read"])):
        rc, out, err = mx("m1", "nca", "token", "create", *args)
        tokens[name] = out.decode().strip()
        check(f"token {name} created", rc == 0 and tokens[name].startswith("nca_v1."), f"rc {rc}")
    tokens["admin"] = admin
    with open(os.path.join(WORK, "tokens.json"), "w") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump(tokens, f)
    rid = key_meta(tokens["read-revoked"])["token_id"]
    rc, o = nca("m1", "token", "revoke", rid)
    check("fifth token revoked", rc == 0, o)
    tl = src.items("/v3/tokens")
    say("TOKENS source:", len(tl), "active:", sorted((t.get("scope"), t.get("id")) for t in tl))
    src_token_ids = {t["id"] for t in tl} | {key_meta(k)["token_id"] for k in tokens.values()}

    ok = wait_pods(src, {"web": 2, "api": 1})
    check("source pods ready", ok, "web 2, api 1")
    h0 = {}
    for app, names in (("web", ["S1", "S2"]), ("api", ["S3", "S4"])):
        h0.update(env_hashes(SRC, app, names))
    expect = {"S1": "sec-a", "S2": "sec-b", "S3": "sec-c", "S4": "sec-d"}
    check("source containers hold the original secret values", h0 and all(v == sha(vals[expect[k[2]]].encode()) for k, v in h0.items()),
          f"{len(h0)} (container, secret) pairs")

    # ---- 2. quiet, read, backup
    last = [0]
    last[0], _ev = newest_event(src)
    base, t_quiet, t_start = state_now(src, last[0]), time.time(), time.time()
    while time.time() - t_start < 180 and time.time() - t_quiet < 20:
        s = state_now(src, last[0])
        if s != base:
            base, t_quiet = s, time.time()
            last[0] = s[1]
        time.sleep(1)
    say("QUIET", "revision", base[0], "newest event", base[1], f"unchanged for {time.time() - t_quiet:.0f} s")
    R1 = read_all(src, "m1", dep_ids, "source before the backup")
    last[0] = R1["events"][-1]["id"]
    samples, stop = [], threading.Event()

    sample_api = Api(ip("m1"), admin)

    def sampler():
        while not stop.is_set():
            try:
                samples.append((round(time.time(), 2),) + state_now(sample_api, last[0]))
            except Exception as e:  # noqa: BLE001
                samples.append((round(time.time(), 2), repr(e)[:60], None))
            stop.wait(0.5)
    th = threading.Thread(target=sampler)
    th.start()
    time.sleep(5)
    t_b0 = time.time()
    rc_b, out_b = nca("m1", "cluster", "backup", "--out", "/root/b1.db")
    rc_a, out_a = nca("m1", "cluster", "restore-authority", "--out", "/root/b1-authority.json")
    t_b1 = time.time()
    time.sleep(5.5)
    stop.set()
    th.join()
    span = samples[-1][0] - samples[0][0]
    distinct = {(s[1], s[2]) for s in samples}
    say(f"BACKUP rc {rc_b}, authority rc {rc_a}, took {t_b1 - t_b0:.1f} s, load {load()}")
    say("BACKUP output", short(out_b), "| authority output keys", sorted(out_a) if isinstance(out_a, dict) else str(out_a)[:100])
    check("no write in flight: revision and newest event did not move", len(distinct) == 1 and span >= 10,
          f"{len(samples)} samples over {span:.1f} s (backup at +{t_b0 - samples[0][0]:.1f} s to +{t_b1 - samples[0][0]:.1f} s), values {sorted(distinct)}")
    R2 = read_all(src, "m1", dep_ids, "source right after the backup")
    ref_rev, ref_newest = R2["cluster"]["revision"], R2["events"][-1]["id"]
    d12, _t = compare(R1, R2, "source before vs after the backup (the source was quiet)")
    check("source reading before and after the backup equal", not d12 and not _t, f"{len(d12)} differences, {len(_t)} new events")
    for fn in ("b1.db", "b1-authority.json"):
        rc, _, _ = run(["docker", "cp", f"{ctr('m1')}:/root/{fn}", os.path.join(WORK, fn)])
        check(f"{fn} copied out", rc == 0)
    b_bytes = open(os.path.join(WORK, "b1.db"), "rb").read()
    a_bytes = open(os.path.join(WORK, "b1-authority.json"), "rb").read()
    say(f"BACKUP file {len(b_bytes)} bytes sha256 {sha(b_bytes)[:16]}; authority {len(a_bytes)} bytes sha256 {sha(a_bytes)}")
    check("printed authority sha256 equals the file's", sha(a_bytes) in json.dumps(out_a), "")
    # the old machines' certificates, kept for the probe below
    os.makedirs(os.path.join(WORK, "old"), exist_ok=True)
    for m in SRC:
        for fn in ("local.db", "local.db-wal", "local.db-shm"):
            run(["docker", "cp", f"{ctr(m)}:/var/lib/nca/{fn}", os.path.join(WORK, "old", f"{m}-{fn}")])

    # ---- 3. five writes after the backup
    rc, out, err = ops(ip("m1"), admin, "late", input=vals["late"].encode())
    say("OPS late:", rc, out.strip()[-400:], err.strip()[-200:] if rc else "")
    check("five later writes made", rc == 0 and out.count(" ") > 0, out.strip()[-300:])
    time.sleep(5)
    R3 = read_all(src, "m1", dep_ids, "source after the five later writes")
    say(f"AFTER WRITES revision {R3['cluster']['revision']} (backup {ref_rev}), newest event {R3['events'][-1]['id']} (backup {ref_newest})")
    late_secret_version = [s for s in R3["secrets"] if s.get("name", s.get("id")) == "sec-a"]
    # the old keys still work on the source (so a refusal later comes from the restore)
    for name, key in tokens.items():
        st, _ = Api(ip("m1"), key, ca_from=admin).call("GET", PROBE[name])
        check(f"source answers key {name} on {PROBE[name]} with {401 if name == 'read-revoked' else 200}", st == (401 if name == "read-revoked" else 200), st)

    # ---- 4. restore on the fresh machine
    for fn in ("b1.db", "b1-authority.json"):
        run(["docker", "cp", os.path.join(WORK, fn), f"{ctr(FRESH)}:/root/{fn}"])
    asha = sha(a_bytes)
    t_r0 = time.time()
    rc, out, err = mx(FRESH, "nca", "--json", "init", "--name", NEW_NAME, "--advertise", f"{ip(FRESH)}:7400",
                      "--restore", "/root/b1.db", "--restore-authority", "/root/b1-authority.json", "--restore-authority-sha256", asha)
    t_r1 = time.time()
    new_key = None
    try:
        body = json.loads(out)
        new_key = body.pop("api_key")
        say("RESTORE init rc", rc, f"{t_r1 - t_r0:.1f} s; result keys", sorted(body) + ["api_key"], "cluster_id", body.get("cluster_id"), "machine", body.get("machine"))
    except ValueError:
        say("RESTORE init rc", rc, "unparsable output", err.decode()[-300:])
    check("restore exits 0 and prints an admin key", rc == 0 and bool(new_key), f"{t_r1 - t_r0:.1f} s")
    if not new_key:
        return finish()
    with open(os.path.join(WORK, "new_key"), "w") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(new_key)
    new = Api(ip(FRESH), new_key)
    up = wait_until("restored API", lambda: new.get("/v3/cluster/status"), 120, 1)
    check("restored cluster answers with the new admin key", bool(up), f"{time.time() - t_r1:.1f} s after init returned")
    Rr0 = read_all(new, FRESH, dep_ids, "restored, first reading")
    # the apps whose pods were on the old machines
    timeline = []
    t_s = time.time()
    while time.time() - t_s < 240:
        row = {"t": round(time.time() - t_r1, 1)}
        for app in ("web", "api"):
            try:
                pods = pods_of(new, app)
                row[app] = [(p.get("slot"), p.get("machine_id"), p.get("state"), p.get("ready")) for p in pods]
                row[app + "_status"] = new.get(f"/v3/apps/{app}/status").get("state")
            except Exception as e:  # noqa: BLE001
                row[app] = repr(e)[:80]
        timeline.append(row)
        if len(timeline) in (1, 2) or len(timeline) % 4 == 0:
            say("PODS", json.dumps(row, default=str))
        if all(isinstance(row.get(a), list) and sum(1 for p in row[a] if p[3]) >= n for a, n in (("web", 2), ("api", 1))):
            break
        time.sleep(5)
    say("PODS final", json.dumps(timeline[-1], default=str))
    json.dump(timeline, open(os.path.join(OUT, "pods-timeline.json"), "w"), indent=1, default=str)
    started = all(isinstance(timeline[-1].get(a), list) and sum(1 for p in timeline[-1][a] if p[3]) >= n for a, n in (("web", 2), ("api", 1)))
    check("apps start on the new machine", started, f"after {timeline[-1]['t']} s; web {timeline[-1].get('web')}; api {timeline[-1].get('api')}")
    # settle, then the second reading
    base2 = state_now(new, Rr0["events"][-1]["id"])
    time.sleep(12)
    Rr1 = read_all(new, FRESH, dep_ids, "restored, after the pods started")
    for tag, rr in (("first reading", Rr0), ("settled", Rr1)):
        d, tail = compare(R2, rr, f"restored {tag} vs source at the backup")
        say(f"  {tag}: revision {rr['cluster']['revision']} (backup {ref_rev}); newest event {rr['events'][-1]['id']} (backup {ref_newest}); "
            f"{len(tail)} events after the backup's newest: {[(e['id'], e['type']) for e in tail][:30]}")
    d0, tail0 = compare(R2, Rr0, "MAIN restored (first reading) vs the backup")
    d0b, _ = compare(R1, Rr0, "restored (first reading) vs the reading before the backup")
    d1, tail1 = compare(R2, Rr1, "restored (settled) vs the backup")
    check("collections, history, events up to the backup: JSON difference empty (first reading)", not d0, f"{len(d0)} differences")
    check("same revision as at the backup (first reading)", Rr0["cluster"]["revision"] == ref_rev, f"{Rr0['cluster']['revision']} vs {ref_rev}")
    check("same newest event as at the backup (first reading)", Rr0["events"][-1]["id"] == ref_newest, f"{Rr0['events'][-1]['id']} vs {ref_newest}; added: {[(e['id'], e['type']) for e in tail0]}")
    check("settled reading: JSON difference empty", not d1, f"{len(d1)} differences")
    check("settled reading: same revision", Rr1["cluster"]["revision"] == ref_rev, f"{Rr1['cluster']['revision']} vs {ref_rev}")
    check("settled reading: same newest event", Rr1["events"][-1]["id"] == ref_newest, f"{Rr1['events'][-1]['id']} vs {ref_newest}; added: {[(e['id'], e['type']) for e in tail1]}")
    json.dump({"source_at_backup": R2, "source_before_backup": R1, "source_after_late_writes": R3, "restored_first": Rr0, "restored_settled": Rr1},
              open(os.path.join(OUT, "readings.json"), "w"), default=str)

    # secrets inside new containers
    h1 = {}
    for app, names in (("web", ["S1", "S2"]), ("api", ["S3", "S4"])):
        h1.update(env_hashes([FRESH], app, names))
    per = {n: [v == sha(vals[s].encode()) for k, v in h1.items() if k[2] == n] for n, s in expect.items()}
    say("RESTORED container secret hashes equal the original:", per)
    check("each of the 4 secrets equals the original inside a new container", len(h1) >= 6 and all(all(x) and x for x in per.values()), f"{len(h1)} pairs: {per}")
    check("the later value of sec-a is not in the new container", all(v != sha(vals["late"].encode()) for k, v in h1.items() if k[2] == "S1"), "")

    # none of the five later writes
    apps_r = [a["id"] for a in Rr1["apps"]]
    check("later write 1 absent: sec-a at the backup's version", [s for s in Rr1["secrets"] if s.get("name", s.get("id")) == "sec-a"] ==
          [s for s in R2["secrets"] if s.get("name", s.get("id")) == "sec-a"], "")
    check("later write 3 absent: no late-app", "late-app" not in apps_r, apps_r)
    check("later write 4 absent: weekly still paused", [j.get("paused") for j in Rr1["jobs"] if j["id"] == "weekly"] == [True],
          [(j["id"], j.get("paused")) for j in Rr1["jobs"]])
    check("later write 5 absent: no late-hook", "late-hook" not in [w.get("id", w.get("name")) for w in Rr1["webhooks"]], "")
    check("later writes are in the source", "late-app" in [a["id"] for a in R3["apps"]] and R3["cluster"]["revision"] > ref_rev, f"{R3['cluster']['revision']} > {ref_rev}")

    # tokens, machines
    tr = new.items("/v3/tokens")
    new_id = key_meta(new_key)["token_id"]
    ids_r = {t["id"] for t in tr}
    check("tokens.list of the restored cluster holds none of the source's tokens", not (ids_r & src_token_ids), f"restored lists {len(tr)}: {[(t.get('scope'), t['id'] == new_id) for t in tr]}")
    check("tokens.list holds the new admin key's token", new_id in ids_r, "")
    mr = new.items("/v3/machines")
    rc, cm = nca(FRESH, "machines")
    src_m = [m.get("id") for m in R2["machines"]]
    say("MACHINES restored:", [(m.get("id"), m.get("state"), m.get("role")) for m in mr], "| source:", src_m)
    check("API and `nca machines` of the restored cluster list none of the 3 source machines",
          not (set(src_m) & {m.get("id") for m in mr}) and isinstance(cm, dict) and not (set(src_m) & {m.get("id") for m in cm.get("items", [])}),
          f"restored lists {len(mr)}: {[m.get('id') for m in mr]}; CLI {len(cm.get('items', [])) if isinstance(cm, dict) else cm}")
    rc, cs = nca(FRESH, "cluster", "status")
    say("CLUSTER STATUS restored: id", cs.get("id") if isinstance(cs, dict) else cs, "name", cs.get("name") if isinstance(cs, dict) else "", "voters", cs.get("voter_ids") if isinstance(cs, dict) else "", "| source id", R2["cluster"]["id"])

    # old keys on the restored cluster
    for name, key in tokens.items():
        st, body = Api(ip(FRESH), key, ca_from=new_key).call("GET", PROBE[name])
        check(f"old {name} key refused by the restored cluster with 401", st == 401, f"{st} {str(body)[:100]}")
    st, _ = Api(ip(FRESH), new_key).call("GET", "/v3/apps")
    check("new admin key works (GET /v3/apps)", st == 200, st)
    st, _ = Api(ip(FRESH), new_key).call("GET", "/v3/tokens")
    check("new admin key works on an admin-only route (GET /v3/tokens)", st == 200, st)
    try:
        Api(ip(FRESH), admin).call("GET", "/v3/apps")
        say("old admin key with the old CA: connected (unexpected)")
    except Exception as e:  # noqa: BLE001
        say("OLD admin key trusting the old CA:", type(e).__name__, str(e)[:100])

    # old machine certificates
    rc, vout, _ = mx("m1", "nca", "--version")
    version = vout.decode().split()[-1]

    def peer(host, ca_key, cert_file=None, key_file=None):
        ctx = ssl.create_default_context(cadata=ca_pem(ca_key))
        ctx.check_hostname = False
        if cert_file:
            ctx.load_cert_chain(cert_file, key_file)
        try:
            c = http.client.HTTPSConnection(host, 7400, context=ctx, timeout=10)
            c.sock = ctx.wrap_socket(__import__("socket").create_connection((host, 7400), timeout=10), server_hostname="nca-peer")
            c.request("GET", "/peer/v1/ping", headers={"x-nca-daemon-version": version})
            r = c.getresponse()
            body = r.read().decode(errors="replace")[:120]
            return f"HTTP {r.status} {body}"
        except Exception as e:  # noqa: BLE001
            return f"{type(e).__name__}: {str(e)[:120]}"
    import sqlite3
    certs = {}
    for m in SRC + [FRESH]:
        dst = os.path.join(WORK, "old", f"{m}-local.db")
        if m == FRESH:
            for fn in ("local.db", "local.db-wal", "local.db-shm"):
                run(["docker", "cp", f"{ctr(m)}:/var/lib/nca/{fn}", os.path.join(WORK, "old", f"{m}-{fn}")])
        con = sqlite3.connect(dst)
        row = {k: v for k, v in con.execute("select key, value from identity where key in ('cert.pem','key.pem')")}
        con.close()
        cf, kf = os.path.join(WORK, "old", f"{m}.crt"), os.path.join(WORK, "old", f"{m}.key")
        open(cf, "wb").write(row["cert.pem"])
        fd = os.open(kf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, row["key.pem"])
        os.close(fd)
        certs[m] = (cf, kf)
    anon = peer(ip(FRESH), new_key)
    own = peer(ip(FRESH), new_key, *certs[FRESH])
    say("PEER restored, no certificate:", anon)
    say("PEER restored, its own machine certificate:", own)
    ctrl = peer(ip("m1"), admin, *certs["m2"])
    say("PEER source m1, source m2's certificate:", ctrl)
    check("probe works: the restored machine's own certificate is accepted by the peer API", own.startswith("HTTP 200"), own)
    check("probe works: the source accepts its own machine certificate", ctrl.startswith("HTTP 200"), ctrl)
    check("probe works: no certificate gets a 401 from the restored peer API", anon.startswith("HTTP 401"), anon)
    for m in SRC:
        res = peer(ip(FRESH), new_key, *certs[m])
        say(f"PEER restored, old certificate of {m}:", res)
        check(f"old machine certificate of {m} refused by the restored cluster", not res.startswith("HTTP 200") and not res.startswith("HTTP 2"), res)

    # ---- 6. negative controls: the same comparison on wrong inputs
    say("# CONTROLS (the same compare() on wrong inputs; they must fail)")
    dc1, _ = compare(R3, Rr0, "CONTROL 1: the source read after the five later writes (what a later backup would hold) vs restored")
    check("control 1 fails the comparison (later writes seen)", len(dc1) > 0, f"{len(dc1)} differences")
    cut = json.loads(json.dumps(R2))
    cut["history:web"] = cut["history:web"][1:]
    dc2, _ = compare(cut, Rr0, "CONTROL 2: the saved answers with one revision of `web` removed vs restored")
    check("control 2 fails the comparison (one revision missing)", len(dc2) > 0, f"{len(dc2)} differences")
    cut = json.loads(json.dumps(R2))
    cut["events"] = cut["events"][:-1]
    dc3, tail3 = compare(cut, Rr0, "CONTROL 3: the saved answers with the newest event removed vs restored")
    check("control 3 notices the newest event", len(dc3) > 0 or len(tail3) > 0, f"{len(dc3)} differences, {len(tail3)} extra events")
    return finish()


def finish():
    bad = [r for r in RESULTS if not r[1]]
    say(f"# {len(RESULTS) - len(bad)} of {len(RESULTS)} assertions hold, {len(bad)} fail")
    for n, _, d in bad:
        say("FAILED:", n, d)
    json.dump([{"name": n, "ok": o, "detail": str(d)} for n, o, d in RESULTS], open(os.path.join(OUT, "results.json"), "w"), indent=1)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
