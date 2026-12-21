#!/usr/bin/env python3
"""COR-027: contexts select the target cluster. Run on the WSL host after enroll.sh and client.sh.

Cluster 1 is m1, m2, m3 (key1); cluster 2 is m4 alone (key2). The CLI runs in the container
`<prefix>-cli` as the users alice and bob. Every expectation is taken from the record: the
cluster ids come from each cluster's own API (GET /v3/info with its own key), not from the CLI.
Keys reach the CLI on stdin only and are redacted from everything logged.

    python3 check.py [outdir]

Exit 0 when every assertion holds and every negative-control assertion fails as it must."""

import json
import re
import sys
import time

import ctxlib as c

OUT = sys.argv[1] if len(sys.argv) > 1 else "out"
K = {1: c.read_key("key1"), 2: c.read_key("key2")}
MACH = {1: "m1", 2: "m4"}
EP = {1: f"https://{c.SUBNET}.11:7400", 2: f"https://{c.SUBNET}.14:7400"}
IMAGE = f"{c.SUBNET}.29:5000/live/busybox:stable"
LOG = []
RESULTS = []


def redact(s):
    s = str(s)
    for k in K.values():
        s = s.replace(k, "<KEY>")
    return re.sub(r"nca_v1\.[A-Za-z0-9_\-.]+", "<KEY>", s)


def log(msg=""):
    msg = redact(msg)
    print(msg, flush=True)
    LOG.append(msg)


def ok(name, cond, detail="", control=False):
    """Record an assertion. For a control, `cond` is whether the check FAILED as it must."""
    RESULTS.append({"name": name, "ok": bool(cond), "control": control})
    log(f"{'PASS' if cond else 'FAIL'}{' (control)' if control else ''} {name}: {detail}")


def direct(cluster, path, method="GET", body=None):
    return c.api(MACH[cluster], K[cluster], method, path, body)


def revs():
    return {n: direct(n, "/v3/cluster/status")[1]["revision"] for n in (1, 2)}


def shas():
    return {m: c.sha256_config(m) for m in ("m1", "m2", "m3", "m4")}


def ctx_files():
    return {u: c.contexts_summary(c.CLIENT, f"/home/{u}") for u in ("alice", "bob")}


def step_end(label):
    """After a step: contexts.json of each user parses with mode 600, config.json hashes unchanged."""
    cf = ctx_files()
    for u, s in cf.items():
        if s["exists"]:
            ok(f"[{label}] {u} contexts.json parses, mode 600",
               s["parses"] and s["mode"] == "600",
               f"mode {s['mode']} owner {s['owner']} names {s['names']} current {s['current']}")
        else:
            log(f"     [{label}] {u}: no contexts.json")
    now = shas()
    ok(f"[{label}] /etc/nca/config.json unchanged on m1..m4", now == BASE,
       " ".join(f"{m}={h[:12]}" for m, h in now.items()))
    return cf


def nca_json(user, *args, input=None):
    rc, out, err = c.nca(user, "--json", *args, input=input)
    try:
        return rc, json.loads(out) if out.strip() else None, err
    except ValueError:
        return rc, out, err


def list_ctx(user):
    rc, body, err = nca_json(user, "context", "list")
    return rc, body, err


def assert_select(user, name, cid, label, expect_clusters=None):
    """Context `name` is marked current, belongs to cluster id `cid`, and a status call answers with it.
    Returns a list of failed sub-assertions (empty when all hold)."""
    bad = []
    rc, body, err = list_ctx(user)
    items = [i for i in body["items"] if i["name"] != "local"] if rc == 0 else []
    cur = [i["name"] for i in body["items"] if i["current"]] if rc == 0 else []
    if cur != [name]:
        bad.append(f"list marks {cur}, expected [{name}]")
    mine = {i["name"]: i for i in items}
    if mine.get(name, {}).get("cluster_id") != cid:
        bad.append(f"list gives {name} cluster {mine.get(name, {}).get('cluster_id')}, expected {cid}")
    rc, st, err = nca_json(user, "cluster", "status")
    got = st.get("id") if rc == 0 and isinstance(st, dict) else None
    if got != cid:
        bad.append(f"cluster status returned {got}, expected {cid}")
    log(f"     [{label}] {user}: current {cur}, status id {got}")
    return bad


def deploy_app(user, app):
    body = {"resources": [{"kind": "app", "spec": {"id": app, "image": IMAGE, "command": ["sleep", "3600"], "port": None}}]}
    path = f"/tmp/{app}.json"
    c.cx(user, "sh", "-c", f"cat > {path}", input=json.dumps(body))
    return nca_json(user, "deploy", "-f", path)


def assert_deploy_isolation(user, app, target, label):
    """A deploy under the current context advances only the target cluster's revision."""
    other = 2 if target == 1 else 1
    before = revs()
    rc, res, err = deploy_app(user, app)
    after = revs()
    log(f"     [{label}] deploy {app} rc {rc}; revision cluster1 {before[1]} -> {after[1]}, cluster2 {before[2]} -> {after[2]}")
    bad = []
    if rc != 0:
        bad.append(f"deploy exited {rc}: {redact(err.strip()[:120])}")
    if after[target] <= before[target]:
        bad.append(f"cluster {target} revision did not advance ({before[target]} -> {after[target]})")
    if after[other] != before[other]:
        bad.append(f"cluster {other} revision moved ({before[other]} -> {after[other]})")
    where = {n: [a["id"] for a in direct(n, "/v3/apps")[1]["items"]] for n in (1, 2)}
    if app not in where[target] or app in where[other]:
        bad.append(f"app {app} on cluster 1: {app in where[1]}, on cluster 2: {app in where[2]}")
    return bad, before, after


def wait_pods(cluster, app, secs=150):
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        st, b = direct(cluster, f"/v3/apps/{app}/pods")
        if st == 200 and b["items"] and all(p.get("state") == "running" for p in b["items"]):
            return True, [p.get("state") for p in b["items"]]
        time.sleep(3)
    return False, (b if st != 200 else [p.get("state") for p in b["items"]])


# ---------------------------------------------------------------------------------------------
log("# COR-027 check, started " + time.strftime("%Y-%m-%d %H:%M:%S"))
log("uptime: " + c.sh(["uptime"])[1].strip())
log("nca in the client: " + c.cx("root", c.NCA_IN_CLIENT, "--version")[1].strip())

info = {n: direct(n, "/v3/info")[1] for n in (1, 2)}
ID = {n: info[n]["cluster_id"] for n in (1, 2)}
log(f"cluster 1 id {ID[1]} name {info[1]['cluster_name']} (machines m1 m2 m3); "
    f"cluster 2 id {ID[2]} name {info[2]['cluster_name']} (machine m4)")
n1 = len(direct(1, "/v3/machines")[1]["items"])
n2 = len(direct(2, "/v3/machines")[1]["items"])
ok("fixture: cluster 1 has 3 machines, cluster 2 has 1, ids differ", n1 == 3 and n2 == 1 and ID[1] != ID[2], f"{n1} and {n2}")

BASE = shas()
REV0 = revs()
log("baseline sha256 of /etc/nca/config.json: " + " ".join(f"{m}={h}" for m, h in BASE.items()))
log(f"baseline revisions: cluster 1 {REV0[1]}, cluster 2 {REV0[2]}")

# the key on 1.2.2
for sub in (["context", "add", "--help"], ["context", "use", "--help"], ["context", "list", "--help"]):
    rc, out, err = c.nca("root", *sub)
    log("$ nca " + " ".join(sub) + "\n" + out.rstrip())

# reset both users to no contexts file
c.cx("root", "rm", "-rf", "/home/alice/.config", "/home/bob/.config")

# ---- S0: no contexts file, no socket
rc, out, err = c.nca("bob", "--json", "cluster", "status")
ok("[S0] bob, no contexts file, client has no socket: a command uses the local socket and fails to reach it",
   rc != 0 and "/run/nca/nca.sock" in err, redact(err.strip()[:160]))
rc, body, err = list_ctx("bob")
ok("[S0] bob's list shows only the local socket, marked current",
   rc == 0 and [(i["name"], i["current"]) for i in body["items"]] == [("local", True)], json.dumps([(i["name"], i["current"]) for i in body["items"]]))
rc, out, err = c.nca("bob", "context", "add", "x", "--endpoint", EP[1], input=K[1] + "\n")
ok("[S0] context add without --api-key-stdin is refused and stores nothing",
   rc != 0 and not ctx_files()["bob"]["exists"], redact(err.strip()[:130]))

# ---- S1: add a and b with the admin keys on stdin
rc1, add_a, e1 = nca_json("alice", "context", "add", "a", "--endpoint", EP[1], "--api-key-stdin", input=K[1] + "\n")
rc2, add_b, e2 = nca_json("alice", "context", "add", "b", "--endpoint", EP[2], "--api-key-stdin", input=K[2])
ok("[S1] add a and add b succeed; each reports the id of its own cluster",
   rc1 == 0 and rc2 == 0 and add_a["cluster_id"] == ID[1] and add_b["cluster_id"] == ID[2],
   f"a -> {add_a.get('cluster_id') if isinstance(add_a, dict) else add_a}, b -> {add_b.get('cluster_id') if isinstance(add_b, dict) else add_b}")
cf = step_end("S1")
ok("[S1] contexts.json holds exactly a and b, with the endpoints given",
   cf["alice"]["names"] == ["a", "b"] and cf["alice"]["endpoints"] == {"a": EP[1], "b": EP[2]},
   f"names {cf['alice']['names']} endpoints {cf['alice']['endpoints']} shape {json.dumps(cf['alice']['shape'])}")
rc, body, err = list_ctx("alice")
names = {i["name"]: i for i in body["items"]}
marked = [i["name"] for i in body["items"] if i["current"]]
ok("[S1] context list --json lists a and b and marks exactly one current (the file's)",
   rc == 0 and "a" in names and "b" in names and marked == [cf["alice"]["current"]],
   f"items {[i['name'] for i in body['items']]}, marked {marked}, file current {cf['alice']['current']}")

# ---- S2 / S3: use a, use b
rc, out, err = nca_json("alice", "context", "use", "a")
bad = assert_select("alice", "a", ID[1], "S2")
ok("[S2] after use a: list marks a, a is cluster 1, cluster status returns cluster 1's id", rc == 0 and not bad, f"{bad or 'status id = ' + ID[1]}")
rc, txt, err = c.nca("alice", "context", "list")
ok("[S2] the text list marks a with * and b with -",
   re.search(r"^\*\s+a\s", txt, re.M) is not None and re.search(r"^-\s+b\s", txt, re.M) is not None, "")
step_end("S2")

rc, out, err = nca_json("alice", "context", "use", "b")
bad = assert_select("alice", "b", ID[2], "S3")
ok("[S3] after use b: list marks b, b is cluster 2, cluster status returns cluster 2's id", rc == 0 and not bad, f"{bad or 'status id = ' + ID[2]}")
before_file = c.contexts_summary(c.CLIENT, "/home/alice")["sha256"]
rc, st, err = nca_json("alice", "--context", "a", "cluster", "status")
rc2, lst, err2 = list_ctx("alice")
ok("[S3] --context a overrides for one call (cluster 1's id) without moving the current mark or the file",
   rc == 0 and st["id"] == ID[1] and [i["name"] for i in lst["items"] if i["current"]] == ["b"]
   and c.contexts_summary(c.CLIENT, "/home/alice")["sha256"] == before_file, f"id {st.get('id')}, marked b, file hash same")
step_end("S3")

# ---- S4: deploys
c.nca("alice", "context", "use", "a")
bad, b4a, a4a = assert_deploy_isolation("alice", "web-a", 1, "S4a")
ok("[S4] deploy after use a advances only cluster 1's revision", not bad,
   f"cluster 1 {b4a[1]} -> {a4a[1]}, cluster 2 {b4a[2]} -> {a4a[2]}" + (f"; {bad}" if bad else ""))
step_end("S4a")
c.nca("alice", "context", "use", "b")
bad, b4b, a4b = assert_deploy_isolation("alice", "web-b", 2, "S4b")
ok("[S4] deploy after use b advances only cluster 2's revision", not bad,
   f"cluster 1 {b4b[1]} -> {a4b[1]}, cluster 2 {b4b[2]} -> {a4b[2]}" + (f"; {bad}" if bad else ""))
step_end("S4b")
for n, app in ((1, "web-a"), (2, "web-b")):
    r, states = wait_pods(n, app)
    log(f"     {app} on cluster {n}: pods running {r} {states}")

# ---- S5: every API-backed command against the current context's own API
def commands(app, other):
    return [
        (["cluster", "status"], "/v3/cluster/status"),
        (["cluster", "resources"], "/v3/cluster/resources"),
        (["machines"], "/v3/machines"),
        (["machine", "get", "0000000000000001"], "/v3/machines/0000000000000001"),
        (["apps"], "/v3/apps"),
        (["app", "get", app], f"/v3/apps/{app}"),
        (["app", "status", app], f"/v3/apps/{app}/status"),
        (["app", "pods", app], f"/v3/apps/{app}/pods"),
        (["app", "history", app], f"/v3/apps/{app}/history"),
        (["app", "get", other], f"/v3/apps/{other}"),
        (["jobs"], "/v3/jobs"),
        (["volumes"], "/v3/volumes"),
        (["token", "list"], "/v3/tokens"),
        (["secret", "list"], "/v3/secrets"),
        (["cert", "list"], "/v3/certificates"),
        (["webhook", "list"], "/v3/webhooks"),
        (["machine-scale", "get"], "/v3/machine-scale"),
        (["prices", "get"], "/v3/prices"),
        (["events", "--limit", "5"], "/v3/events?limit=5"),
    ]


def err_of(text):
    """(code, message) of an error body, without the request id the CLI appends to the message."""
    try:
        e = json.loads(text)["error"]
        return e["code"], re.sub(r" \(request req_[0-9a-f]+\)$", "", e["message"])
    except Exception:
        return None


def strip_volatile(v):
    """`last_seen` is the machine heartbeat and moves between any two reads."""
    if isinstance(v, dict):
        return {k: strip_volatile(x) for k, x in v.items() if k != "last_seen"}
    if isinstance(v, list):
        return [strip_volatile(x) for x in v]
    return v


# `webhook list` prints only the items array and `events` (one page) drops the paging token: for these
# two the `items` are compared.
ITEMS_ONLY = {("webhook", "list"), ("events", "--limit", "5")}


def compare(user, cluster, args, path):
    d0 = direct(cluster, path)
    rc, out, err = c.nca(user, "--json", *args)
    d1 = direct(cluster, path)
    if d0[0] == 200:
        try:
            parsed = strip_volatile(json.loads(out))
        except ValueError:
            return False, "not JSON"
        cands = [strip_volatile(d0[1]), strip_volatile(d1[1])]
        items = tuple(args) in ITEMS_ONLY
        if items:
            cands = [x["items"] for x in cands]
            parsed = parsed["items"] if isinstance(parsed, dict) else parsed
        same = rc == 0 and parsed in cands
        return same, ("equal to the direct 200 body" + (" (items only)" if items else "")) if same else f"differs (rc {rc})"
    want = (d0[1]["error"]["code"], d0[1]["error"]["message"])
    got = err_of(err)
    return (rc != 0 and got == want), f"direct {d0[0]} {want[0]}; cli rc {rc} {got[0] if got else None}"


def foreign(user, cluster, args, path):
    """The same request answered by the OTHER cluster, to show the comparison can tell them apart."""
    d = direct(2 if cluster == 1 else 1, path)
    rc, out, err = c.nca(user, "--json", *args)
    try:
        parsed = strip_volatile(json.loads(out))
    except ValueError:
        return None
    if d[0] != 200:
        return None
    other = strip_volatile(d[1])
    if tuple(args) in ITEMS_ONLY:
        other = other["items"]
        parsed = parsed["items"] if isinstance(parsed, dict) else parsed
    return parsed != other


apps = {1: ("web-a", "web-b"), 2: ("web-b", "web-a")}
S5 = {}
for name, cluster in (("a", 1), ("b", 2)):
    c.nca("alice", "context", "use", name)
    app, other = apps[cluster]
    cmds = commands(app, other)
    passed, distinct, lines = 0, 0, []
    for args, path in cmds:
        same, why = compare("alice", cluster, args, path)
        passed += same
        lines.append(f"       {'ok  ' if same else 'FAIL'} nca {' '.join(args)}  ~  GET {path}: {why}")
        distinct += bool(foreign("alice", cluster, args, path))
    S5[name] = (passed, len(cmds), distinct)
    log(f"     [S5] context {name} (cluster {cluster}):\n" + "\n".join(lines))
    ok(f"[S5] under context {name}: every one of {len(cmds)} commands equals the same request sent to cluster {cluster}'s API",
       passed == len(cmds) and len(cmds) >= 10, f"{passed} of {len(cmds)}; {distinct} of them differ from cluster {3 - cluster}'s answer")
step_end("S5")

# ---- S6: per user
c.nca("alice", "context", "use", "a")
alice_hash = c.contexts_summary(c.CLIENT, "/home/alice")["sha256"]
rc, body, err = nca_json("bob", "context", "add", "a", "--endpoint", EP[2], "--api-key-stdin", input=K[2] + "\n")
rc2, out, err2 = nca_json("bob", "context", "use", "a")
bob_bad = assert_select("bob", "a", ID[2], "S6 bob")
alice_bad = assert_select("alice", "a", ID[1], "S6 alice")
ok("[S6] same name a: bob's reaches cluster 2, alice's reaches cluster 1, and bob's changes left alice's file byte for byte",
   not bob_bad and not alice_bad and c.contexts_summary(c.CLIENT, "/home/alice")["sha256"] == alice_hash,
   f"{bob_bad + alice_bad or 'bob a -> ' + ID[2] + ', alice a -> ' + ID[1]}; alice's file hash unchanged")
rc, out, err = c.cx("bob", "cat", "/home/alice/.config/nca/contexts.json")
ok("[S6] bob cannot read alice's contexts.json", rc != 0, redact(err.strip()[:80]))
ok("[S6] the files are in each user's own home, 2 files, bob's lists only a",
   c.contexts_summary(c.CLIENT, "/home/bob")["names"] == ["a"] and c.contexts_summary(c.CLIENT, "/home/alice")["names"] == ["a", "b"], "")
step_end("S6")

# ---- S7: negative control, the current mark edited to the other cluster
c.nca("alice", "context", "use", "a")
path = "/home/alice/.config/nca/contexts.json"
good_text = c.read_file(c.CLIENT, path)
good = json.loads(good_text)
bad_doc = json.loads(good_text)
bad_doc["current"] = "b"


def write_ctx(text):
    c.cx("alice", "sh", "-c", f"cat > {path}", input=text)


log("     [S7] control: contexts.json edited so that current is b while a is expected")
write_ctx(json.dumps(bad_doc))
cf = c.contexts_summary(c.CLIENT, "/home/alice")
ok("[S7] the edited file still parses, mode 600, current b", cf["parses"] and cf["mode"] == "600" and cf["current"] == "b", f"mode {cf['mode']} current {cf['current']}")
sel_bad = assert_select("alice", "a", ID[1], "S7 mutated")
ok("[S7 control] the select assertion for 'a' fails on the edited file", bool(sel_bad), "; ".join(sel_bad), control=True)
dep_bad, b7, a7 = assert_deploy_isolation("alice", "web-ctl", 1, "S7 mutated")
ok("[S7 control] the deploy-isolation assertion for cluster 1 fails on the edited file", bool(dep_bad),
   f"cluster 1 {b7[1]} -> {a7[1]}, cluster 2 {b7[2]} -> {a7[2]}; " + "; ".join(dep_bad), control=True)
write_ctx(good_text)
ok("[S7] file restored byte for byte", c.read_file(c.CLIENT, path) == good_text, "")
sel_ok = assert_select("alice", "a", ID[1], "S7 restored")
ok("[S7] the same select assertion passes again on the restored file", not sel_ok, f"{sel_ok or 'ok'}")
step_end("S7")

# ---- S8: machine 1 with no contexts file uses the local socket
for m, n in (("m1", 1), ("m4", 2)):
    ctr = c.live.container(m)
    s = c.contexts_summary(ctr, "/root")
    log(f"     [S8] {m}: /root/.config/nca/contexts.json before: " + json.dumps({k: s.get(k) for k in ("exists", "parses", "mode", "names", "current")}))
    rc, out, err = c.sh(["docker", "exec", ctr, "mv", "/root/.config/nca/contexts.json", "/root/contexts.aside"])
    rc, out, err = c.sh(["docker", "exec", ctr, "nca", "--json", "cluster", "status"])
    got = json.loads(out)["id"] if rc == 0 else None
    rc_ns, out_ns, err_ns = c.sh(["docker", "exec", ctr, "unshare", "-n", "nca", "--json", "cluster", "status"])
    got_ns = json.loads(out_ns)["id"] if rc_ns == 0 else None
    gone = c.contexts_summary(ctr, "/root")["exists"] is False
    ok(f"[S8] {m} with no contexts file: cluster status returns cluster {n}'s id, also in a network namespace with no interface (the socket is the only way)",
       gone and got == ID[n] and got_ns == ID[n], f"id {got}; in empty netns {got_ns}")
    c.sh(["docker", "exec", ctr, "mv", "/root/contexts.aside", "/root/.config/nca/contexts.json"])
    rc_w, out_w, err_w = c.sh(["docker", "exec", ctr, "unshare", "-n", "nca", "--json", "cluster", "status"])
    ok(f"[S8 control] {m} with the init-made contexts file back: the same call in the empty namespace fails, so the file sends the CLI to the network",
       rc_w != 0, redact(err_w.strip()[:120]), control=True)
    rc, out, err = c.sh(["docker", "exec", ctr, "nca", "--json", "cluster", "status", "--context", "local"])
    log(f"     [S8] {m} --context local: id {json.loads(out)['id'] if rc == 0 else None}")

# ---- end
fin = step_end("end")
R = revs()
log(f"final revisions: cluster 1 {R[1]}, cluster 2 {R[2]} (baseline {REV0[1]}, {REV0[2]})")
log("final sha256 of /etc/nca/config.json: " + " ".join(f"{m}={h}" for m, h in shas().items()))
log("uptime: " + c.sh(["uptime"])[1].strip())
failed = [r["name"] for r in RESULTS if not r["ok"]]
log(f"\nassertions: {len(RESULTS)}; not holding: {len(failed)}")
for f in failed:
    log("  NOT OK: " + f)
import os
os.makedirs(OUT, exist_ok=True)
with open(os.path.join(OUT, "run.log"), "w") as f:
    f.write("\n".join(LOG) + "\n")
with open(os.path.join(OUT, "results.json"), "w") as f:
    json.dump(RESULTS, f, indent=1)
sys.exit(1 if failed else 0)
