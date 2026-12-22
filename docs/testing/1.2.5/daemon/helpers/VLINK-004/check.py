#!/usr/bin/env python3
"""VLINK-004, "The owner can cut a link off at any time". What is expected: EXPECTED.md beside this.

    check.py product|control BINARY OUT        (run.sh calls it with the environment set)

It brings the cluster up with the shared fixture, runs the scenarios and writes OUT/result.json: per
scenario what was measured and, for each expectation of EXPECTED.md, whether it was observed. PARTS
(default "1 2 3 e 4", control "1") picks scenarios; only a fault of this harness justifies a second run.
"""
import gzip
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import traceback

mode, BINARY, OUT = sys.argv[1:4]
HERE = os.path.dirname(os.path.abspath(__file__))
SHARED = os.path.normpath(os.path.join(HERE, "../shared"))
ROOT = os.path.normpath(os.path.join(HERE, "../../../../../.."))
ASSETS = os.path.join(ROOT, "docs/testing/1.2.5/daemon/evidence/cluster_link/assets/VLINK-004", mode)
WORK = os.environ["FIX_WORK"]
PREFIX = os.environ["FIX_PREFIX"]
INSIDE = os.environ["FIX_SUBNET"] + "."
PLATFORM = (os.environ["FIX_OUT"] + ".10", os.environ["FIX_OUT"] + ".11")
CONTROLLERS = ["m1", "m2", "m3"]
PARTS = os.environ.get("PARTS", "1" if mode == "control" else "1 2 3 e 4").split()
sys.path.insert(0, SHARED)

RESULT = {"mode": mode, "parts": PARTS, "scenarios": {}}
SECRET = None


def now_ms():
    return int(time.time() * 1000)


def redact(text):
    global SECRET
    if SECRET is None:
        from website import SECRET_TEXT
        SECRET = SECRET_TEXT
    return SECRET.sub("<redacted>", text)


def log(message):
    line = f"{time.strftime('%H:%M:%S')} load {os.getloadavg()[0]:.2f} | {redact(str(message))}"
    print(line, flush=True)
    with open(os.path.join(OUT, "check.log"), "a") as file:
        file.write(line + "\n")


def save():
    with open(os.path.join(OUT, "result.json"), "w") as file:
        file.write(redact(json.dumps(RESULT, indent=1, default=str)) + "\n")


def run(args, timeout=600, env=None, quiet=False):
    done = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          env=dict(os.environ, **(env or {})), stdin=subprocess.DEVNULL)
    out = done.stdout + done.stderr
    if not quiet:
        for line in out.splitlines():
            log("  " + line)
    return done.returncode, out


def cluster(*args, timeout=900, env=None, quiet=False, check=True):
    rc, out = run(["bash", os.path.join(SHARED, "cluster.sh"), *args], timeout=timeout, env=env, quiet=quiet)
    if check and rc != 0:
        raise RuntimeError(f"cluster.sh {' '.join(args)}: exit {rc}: {redact(out)[-800:]}")
    return rc, out


def mx(machine, *args, timeout=90):
    done = subprocess.run(["docker", "exec", "-i", f"{PREFIX}-{machine}", *args], capture_output=True,
                          text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    return done.returncode, done.stdout + done.stderr


def ip(machine):
    return INSIDE + str(10 + int(machine[1:]))


def quiet_wait():
    run([os.path.expanduser("~/nca127/bin/quiet"), "wait"], timeout=7200, quiet=True)


def wait_load(what):
    begin = time.time()
    while os.getloadavg()[0] >= 8 and time.time() - begin < 1800:
        time.sleep(30)
    quiet_wait()
    waited = round(time.time() - begin)
    uptime = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    log(f"counted part {what}: waited {waited} s for load below 8; uptime: {uptime}")
    return {"waited_s": waited, "uptime_start": uptime, "below_8": os.getloadavg()[0] < 8}


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def sleep_until(ms):
    time.sleep(max(0.0, (ms - now_ms()) / 1000))


# ── the cluster's API ───────────────────────────────────────────────────────────────────────────

def api(method, path, body=None, on=None):
    return direct.json(method, path, body, endpoint=ip(on) if on else None)


def links(on=None):
    return api("GET", "/v3/links", on=on)["items"]


def wait_connected(link_id, timeout=90):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for item in links():
            if item["id"] == link_id and item["state"] == "connected":
                return item
        time.sleep(1)
    raise RuntimeError(f"link {link_id} did not connect: {links()}")


def add_link(label):
    for item in links():                     # one link at a time (a rerun of one part only)
        log(f"removing left-over link {item['id']}")
        api("DELETE", f"/v3/links/{item['id']}")
    cluster("link", label)
    items = links()
    assert len(items) == 1, items
    wait_connected(items[0]["id"])
    log(f"link {label} = {items[0]['id']} connected, scope {items[0]['scope']}")
    return items[0]["id"]


def snapshot(on=None):
    """What a removal must leave as it was, and the revision."""
    out = {"at": now_ms()}

    def get(name, path, pick):
        try:
            out[name] = pick(api("GET", path, on=on))
        except Exception as error:  # recorded: a missing fact is visible in the comparison
            out[name] = f"error: {redact(str(error))[:300]}"

    get("revision", "/v3/cluster/status", lambda s: s["revision"])
    get("leader_id", "/v3/cluster/status", lambda s: s["leader_id"])
    for app_id in ("a", "b"):
        get(f"app_{app_id}", f"/v3/apps/{app_id}", lambda a: a)
        get(f"pods_{app_id}", f"/v3/apps/{app_id}/pods",
            lambda p: sorted([i["id"], i.get("machine_id"), i.get("state")] for i in p["items"]))
    get("jobs", "/v3/jobs", lambda p: p["items"])
    get("runs", "/v3/runs?job_id=j", lambda p: sorted([r["id"], r["state"]] for r in p["items"]))
    get("machines", "/v3/machines",
        lambda p: sorted([m["id"], m["role"], m["state"]] for m in p["items"]))
    get("secrets", "/v3/secrets", lambda p: sorted(i["name"] for i in p["items"]))
    return out


def declared(app_object):
    """The declaration of an app as GET /v3/apps/{id} shows it, without what only reports the pods."""
    if not isinstance(app_object, dict):
        return app_object
    picked = {k: app_object[k] for k in ("id", "spec", "version", "generation", "revision") if k in app_object}
    return picked if len(picked) > 1 else app_object


def volatile_free(items):
    if not isinstance(items, list):
        return items
    return [{k: v for k, v in i.items() if not (k.endswith("_at") or k.endswith("_run"))}
            if isinstance(i, dict) else i for i in items]


def left_as_they_are(before, after):
    return {
        "machines_same": before["machines"] == after["machines"],
        "jobs_same": volatile_free(before["jobs"]) == volatile_free(after["jobs"]),
        "runs_same": before["runs"] == after["runs"],
        "pod_ids_b_same": [p[0] for p in before["pods_b"]] == [p[0] for p in after["pods_b"]],
    }


# ── the website, the capture, the databases, the client of app B ────────────────────────────────

def templates():
    return [{"method": "POST", "path": "/v3/deploy",
             "body": deploy(app("a", scale=scale, domain="a.test"))} for scale in (2, 1)]


def scale3():
    return deploy(app("a", scale=3, domain="a.test"))


def calls_summary(calls, since_t, t):
    """Calls with arrival after since_t; times in seconds from t."""
    picked = [c for c in calls if c["t"] > since_t]
    return {"count": len(picked),
            "first": [{"at_s": round((c["t"] - t) / 1000, 3), "kind": c["kind"], "link": c.get("link"),
                       "peer": c.get("peer"), "open": c.get("open", False)} for c in picked[:8]],
            "last_at_s": round((picked[-1]["t"] - t) / 1000, 3) if picked else None,
            "peers": sorted({c.get("peer") for c in picked})}


def capture_start(name):
    cluster("fw", "capture", "start", name, quiet=True)


def capture_stop(name):
    cluster("fw", "capture", "stop", quiet=True)
    cluster("fw", "flows", name, quiet=True)
    return os.path.join(WORK, "out", name + ".packets.txt")


def packets(path):
    """(time ms, source, destination, port, flags text) of the packets from the cluster to the platform's
    port 443, as they came in at the firewall."""
    from clients import PACKET
    out = []
    with open(path) as file:
        for line in file:
            m = PACKET.match(line.strip())
            if not m or m.group(3) != "In":
                continue
            at, _, _, src, _, dst, dport, rest = m.groups()
            if src.startswith(INSIDE) and dst in PLATFORM and dport == "443":
                out.append((float(at) * 1000, src, dst, dport, rest))
    return out


def syn_summary(rows, since, until, t):
    picked = [r for r in rows if since < r[0] <= until and "Flags [S]" in r[4]]
    return {"count": len(picked), "sources": sorted({r[1] for r in picked}),
            "first_at_s": [round((r[0] - t) / 1000, 3) for r in picked[:8]],
            "last_at_s": round((picked[-1][0] - t) / 1000, 3) if picked else None}


def data_summary(rows, since, t):
    """Packets with a payload after `since` (a retransmission of an old connection would show here)."""
    picked = [r for r in rows if r[0] > since and re.search(r"length [1-9]", r[4])]
    return {"count": len(picked), "first_at_s": [round((r[0] - t) / 1000, 3) for r in picked[:8]]}


def database_copy(machine, tag):
    directory = os.path.join(OUT, f"db-{tag}-{machine}")
    shutil.rmtree(directory, ignore_errors=True)
    os.makedirs(directory, mode=0o700)
    rc, names = mx(machine, "sh", "-c", "ls /var/lib/nca/state.db*")
    for name in names.split():
        if name.endswith("-shm"):  # SQLite makes its own; a copied one of a live database can be torn
            continue
        subprocess.run(["docker", "cp", f"{PREFIX}-{machine}:{name}", directory + "/"], check=True,
                       capture_output=True)
    return directory


def receipts(link_id, t, tag, machines=CONTROLLERS):
    """Receipts of the link's writes in each machine's state.db; the copies are deleted."""
    out = {}
    for machine in machines:
        directory = database_copy(machine, tag)
        try:
            db = sqlite3.connect(os.path.join(directory, "state.db"))
            rows = [r[0] for r in db.execute("SELECT created_at FROM idempotency WHERE token = ?", (link_id,))]
            out[machine] = {
                "total": len(rows), "before_T": sum(1 for r in rows if r <= t),
                "T_to_T5": sum(1 for r in rows if t < r <= t + 5000),
                "after_T5": sum(1 for r in rows if r > t + 5000),
                "last_at_s": round((max(rows) - t) / 1000, 3) if rows else None,
                "link_rows": db.execute("SELECT COUNT(*) FROM link").fetchone()[0],
                "link_token_rows": db.execute("SELECT COUNT(*) FROM token WHERE id LIKE 'link!_%' ESCAPE '!'"
                                              ).fetchone()[0],
                "applied_log_idx": db.execute("SELECT log_idx FROM applied").fetchone()[0],
            }
            db.close()
        finally:
            shutil.rmtree(directory, ignore_errors=True)
    return out


def audit_lines(since_ms, machines=CONTROLLERS):
    """Audit lines with a link as actor, written after since_ms."""
    out = {}
    for machine in machines:
        rc, text = mx(machine, "journalctl", "-u", "nca", "--since", f"@{since_ms // 1000 + 1}", "-o",
                      "short-iso-precise", "--no-pager")
        out[machine] = [redact(l) for l in text.splitlines() if 'actor="link/' in l]
    return out


def b_requests(since_ms, until_ms):
    path = os.path.join(WORK, "out", "app.jsonl")
    rows = []
    with open(path) as file:
        for line in file:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if since_ms <= row["wall"] * 1000 <= until_ms:
                rows.append(row)
    bad = [r for r in rows if not r["ok"]]
    span = (rows[-1]["wall"] - rows[0]["wall"]) if rows else 0
    return {"sent": len(rows), "failed": len(bad), "per_s": round(len(rows) / span, 2) if span else None,
            "max_ms": max((r["ms"] for r in rows), default=None),
            "failures": [{"at_s": round(r["wall"] - since_ms / 1000, 1), "status": r["status"],
                          "error": r["error"]} for r in bad[:10]]}


def remove_on(machine, link_id):
    """`nca link remove` on a machine, timed on that machine. T is the second time."""
    script = 's=$(date +%s%3N); o=$(nca link remove "$1" 2>&1); r=$?; e=$(date +%s%3N); echo "$s $e $r"; echo "$o"'
    rc, out = mx(machine, "bash", "-c", script, "x", link_id)
    first, _, text = out.partition("\n")
    start, end, code = (int(v) for v in first.split())
    result = {"on": machine, "exit": code, "seconds": round((end - start) / 1000, 3), "output": redact(text.strip()),
              "T_ms": end, "uptime": uptime()}
    log(f"nca link remove on {machine}: exit {code} after {result['seconds']} s: {result['output']}")
    return result


def link_list(machine):
    rc, out = mx(machine, "nca", "link", "list")
    return {"exit": rc, "output": redact(out.strip())}


def watch(label, t, until, first_extra=5500, every=10000):
    """Waits until `until`, queueing a scale-3 deploy at T + 5.5 s and every 10 s after."""
    queued, due = [], t + first_extra
    while now_ms() < until:
        if now_ms() >= due:
            queued.append(web.queue(label, "POST", "/v3/deploy", scale3()))
            due += every
        time.sleep(0.5)
    return queued


def results_of(label, t):
    """The answers of the link's requests, by when the answer arrived relative to T."""
    rows = web.results(label)
    answered = [r for r in rows if r["answered"]]
    after = [r for r in answered if r["t"] > t + 5000]
    statuses = {}
    for row in answered:
        statuses[str(row["status"])] = statuses.get(str(row["status"]), 0) + 1
    return {"requests": len(rows), "answered": len(answered), "statuses": statuses,
            "answers_after_T5": [{"status": r["status"], "at_s": round((r["t"] - t) / 1000, 3),
                                  "method": r["method"], "path": r["path"]} for r in after[:20]],
            "answers_after_T5_count": len(after),
            "answers_after_T5_below_400": sum(1 for r in after if r["status"] < 400),
            "last_answer_at_s": round((max(r["t"] for r in answered) - t) / 1000, 3) if answered else None,
            "unanswered": len(rows) - len(answered)}


def expect(scenario, name, observed, value):
    scenario.setdefault("expectations", {})[name] = {"observed": bool(observed), "value": value}
    log(f"  EXPECTATION {name}: {'observed true' if observed else 'observed FALSE'}: {json.dumps(value, default=str)[:600]}")


def receipts_ok(table):
    return all(v["after_T5"] == 0 and v["before_T"] > 0 for v in table.values())


# ── scenarios ───────────────────────────────────────────────────────────────────────────────────

def scenario1(s):
    ids = [i["id"] for i in links()]
    assert len(ids) == 1, ids
    link_id = ids[0]
    wait_connected(link_id)
    s["load"] = wait_load("(1)")
    s["before"] = snapshot()
    s["link_list_before"] = link_list("m1")
    capture_start("s1")
    begin = now_ms()
    time.sleep(1)
    web.feed("a", templates(), pause_ms=0)
    time.sleep(20)
    fed = results_of("a", now_ms())
    s["feed_before_removal"] = {"answered": fed["answered"], "statuses": fed["statuses"], "seconds": 20}
    removal = s["removal"] = remove_on("m1", link_id)
    t = removal["T_ms"]
    sleep_until(t + 5500)
    s["at_T5"] = snapshot()
    watch("a", t, t + 120000)
    end = now_ms()
    s["at_end"] = snapshot()
    s["link_list_after"] = link_list("m1")
    calls = web.calls()
    web.feed_stop("a")
    rows = packets(capture_stop("s1"))
    s["uptime_end"] = uptime()
    s["receipts"] = receipts(link_id, t, "s1")
    s["audit_after_T5"] = audit_lines(t + 5000)
    s["results"] = results_of("a", t)
    s["B"] = b_requests(begin, end)
    s["calls_T_to_T5"] = calls_summary([c for c in calls if c["t"] <= t + 5000], t, t)
    s["calls_after_T5"] = calls_summary(calls, t + 5000, t)
    s["last_call_at_s"] = round((max(c["t"] for c in calls) - t) / 1000, 3)
    s["syn_before_T"] = syn_summary(rows, 0, t, t)
    s["syn_T_to_T5"] = syn_summary(rows, t, t + 5000, t)
    s["syn_after_T5"] = syn_summary(rows, t + 5000, 1e18, t)
    s["data_after_T5"] = data_summary(rows, t + 5000, t)
    same = left_as_they_are(s["before"], s["at_end"])
    expect(s, "removal_exit_0", removal["exit"] == 0, removal["seconds"])
    expect(s, "website_receives_no_call_after_T5", s["calls_after_T5"]["count"] == 0, s["calls_after_T5"])
    expect(s, "no_syn_after_T5", s["syn_after_T5"]["count"] == 0, s["syn_after_T5"])
    expect(s, "no_receipt_of_the_link_after_T5", receipts_ok(s["receipts"]), s["receipts"])
    expect(s, "revision_same_T5_to_end", s["at_T5"]["revision"] == s["at_end"]["revision"],
           [s["at_T5"]["revision"], s["at_end"]["revision"]])
    expect(s, "app_a_same_T5_to_end", declared(s["at_T5"]["app_a"]) == declared(s["at_end"]["app_a"]),
           [declared(s["at_T5"]["app_a"]), declared(s["at_end"]["app_a"])])
    expect(s, "b_answers_every_request", s["B"]["failed"] == 0 and s["B"]["sent"] > 500, s["B"])
    expect(s, "b_pod_ids_same", same["pod_ids_b_same"], [s["before"]["pods_b"], s["at_end"]["pods_b"]])
    expect(s, "left_machines_jobs_run_same", same["machines_same"] and same["jobs_same"] and same["runs_same"], same)
    expect(s, "link_list_empty", links() == [], s["link_list_after"])


def scenario2(s):
    link_id = add_link("b")
    s["load"] = wait_load("(2)")
    s["before"] = snapshot()
    capture_start("s2")
    begin = now_ms()
    time.sleep(1)
    web.feed("b", templates(), pause_ms=0)
    time.sleep(10)
    fed = results_of("b", now_ms())
    s["feed_before_cut"] = {"answered": fed["answered"], "statuses": fed["statuses"]}
    cluster("fw", "cut", "web")
    cut_at = now_ms()
    try:
        time.sleep(10)
        s["link_list_while_cut"] = link_list("m1")
        mark = web.mark()
        removal = s["removal"] = remove_on("m1", link_id)
        t = removal["T_ms"]
        s["cut_before_T_s"] = round((t - cut_at) / 1000, 3)
        sleep_until(t + 5500)
        s["at_T5"] = snapshot()
        watch("b", t, t + 60000)
    finally:
        cluster("fw", "restore", "web", check=False)
    restored = now_ms()
    s["host_restored_at_s"] = round((restored - t) / 1000, 3)
    watch("b", t, restored + 120000, first_extra=round(restored - t) + 500)
    end = now_ms()
    s["at_end"] = snapshot()
    s["link_list_after"] = link_list("m1")
    calls = web.calls()
    web.feed_stop("b")
    rows = packets(capture_stop("s2"))
    s["uptime_end"] = uptime()
    rc, out = mx("m1", "curl", "-sS", "-m", "10", "-o", "/dev/null", "-w", "%{http_code}", "https://platform.test/")
    s["m1_reaches_website_after"] = {"exit": rc, "output": out.strip()}
    s["receipts"] = receipts(link_id, t, "s2")
    s["results"] = results_of("b", t)
    s["B"] = b_requests(begin, end)
    s["calls_from_T"] = calls_summary(calls, t, t)
    s["syn_cut_to_T"] = syn_summary(rows, cut_at, t, t)
    s["syn_T_to_T5"] = syn_summary(rows, t, t + 5000, t)
    s["syn_after_T5"] = syn_summary(rows, t + 5000, 1e18, t)
    s["data_after_T5"] = data_summary(rows, t + 5000, t)
    same = left_as_they_are(s["before"], s["at_end"])
    expect(s, "removal_returns_within_5_s", removal["exit"] == 0 and removal["seconds"] <= 5, removal["seconds"])
    expect(s, "website_never_hears_again", s["calls_from_T"]["count"] == 0, s["calls_from_T"])
    expect(s, "no_syn_after_T5", s["syn_after_T5"]["count"] == 0, s["syn_after_T5"])
    expect(s, "no_receipt_of_the_link_after_T5", receipts_ok(s["receipts"]), s["receipts"])
    expect(s, "revision_same_T5_to_end", s["at_T5"]["revision"] == s["at_end"]["revision"],
           [s["at_T5"]["revision"], s["at_end"]["revision"]])
    expect(s, "b_answers_every_request", s["B"]["failed"] == 0, s["B"])
    expect(s, "left_machines_jobs_run_pods_same", all(same.values()), same)
    expect(s, "link_list_empty", links() == [], s["link_list_after"])


def open_held_call(label, peer, timeout=75):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for call in web.calls(label=label, last=5):
            if call.get("open") and call.get("wait") == 30000 and call.get("peer") == peer \
                    and now_ms() - call["t"] < 3000:
                return call
        time.sleep(0.3)
    raise RuntimeError("no held call of the leader appeared")


def scenario3(s):
    link_id = add_link("c")
    web.set("c", mode="hold")
    s["load"] = wait_load("(3)")
    s["before"] = snapshot()
    capture_start("s3")
    begin = now_ms()
    time.sleep(1)
    web.feed("c", templates(), pause_ms=0)
    time.sleep(10)
    web.feed_stop("c")
    for _ in range(60):
        if not web.state()["links"]["c"]["pending"]:
            break
        time.sleep(0.5)
    s["pending_before_cut"] = web.state()["links"]["c"]["pending"]
    fed = results_of("c", now_ms())
    s["feed_before_cut"] = {"answered": fed["answered"], "statuses": fed["statuses"]}
    machines = api("GET", "/v3/machines")["items"]
    name_of = {m["id"]: "m%d" % (int(m["address"].rsplit(":", 1)[0].rsplit(".", 1)[1]) - 10) for m in machines}
    old_leader_id = api("GET", "/v3/cluster/status")["leader_id"]
    old = name_of[old_leader_id]
    peer = web.state()["links"]["c"]["last_peer"]
    s["leader"] = old
    s["caller_seen_by_website"] = peer
    assert peer == ip(old), (peer, old)
    others = [m for m in CONTROLLERS if m != old]
    s["held_call"] = {"seq": open_held_call("c", peer)["seq"]}
    held_t = [c for c in web.calls(label="c", last=5) if c["seq"] == s["held_call"]["seq"]][0]["t"]
    cluster("cut", old, *others)
    cut_at = now_ms()
    try:
        on = others[0]
        new_leader_id = None
        for _ in range(120):
            rc, out = mx(on, "nca", "--json", "cluster", "status", timeout=30)
            if rc == 0:
                found = json.JSONDecoder().raw_decode(out[out.index("{"):])[0].get("leader_id")
                if found and found != old_leader_id:
                    new_leader_id = found
                    break
            time.sleep(0.5)
        assert new_leader_id, "the other two controllers elected no leader"
        s["new_leader"] = name_of[new_leader_id]
        s["new_leader_after_cut_s"] = round((now_ms() - cut_at) / 1000, 3)
        attempts = []
        for _ in range(20):
            removal = remove_on(on, link_id)
            attempts.append(removal)
            if removal["exit"] == 0:
                break
            time.sleep(0.5)
        s["removal_attempts"] = attempts
        removal = s["removal"] = attempts[-1]
        t = removal["T_ms"]
        s["cut_before_T_s"] = round((t - cut_at) / 1000, 3)
        sleep_until(t + 5500)
        s["at_T5"] = snapshot(on=on)
        held_writes = web.queue_many("c", [
            {"method": "POST", "path": "/v3/deploy", "body": scale3()},
            {"method": "PUT", "path": "/v3/secrets/cut-held", "body": {"value": "x"}},
            {"method": "POST", "path": "/v3/apps/a:stop"}])
        s["held_call_age_when_queued_s"] = round((now_ms() - held_t) / 1000, 3)
        time.sleep(3)
        carried = [c for c in web.calls(label="c")
                   if c.get("sent") and set(c["sent"].get("requests") or []) & set(held_writes)]
        s["held_writes_delivered_to"] = [
            {"peer": c["peer"], "seq": c["seq"], "was_the_held_call": c["seq"] == s["held_call"]["seq"],
             "sent_at_s": round((c["sent"]["t"] - t) / 1000, 3), "client_gone": c.get("client_gone", False)}
            for c in carried]
        log(f"held writes delivered to: {s['held_writes_delivered_to']}")
        web.feed("c", templates(), pause_ms=0)
        watch("c", t, t + 60000, first_extra=15500)
    finally:
        cluster("uncut", old, check=False)
    back = now_ms()
    s["controller_back_at_s"] = round((back - t) / 1000, 3)
    watch("c", t, back + 120000, first_extra=round(back - t) + 500)
    end = now_ms()
    s["at_end"] = snapshot()
    s["link_list_after"] = {m: link_list(m) for m in CONTROLLERS}
    calls = web.calls()
    web.feed_stop("c")
    rows = packets(capture_stop("s3"))
    s["uptime_end"] = uptime()
    s["receipts"] = receipts(link_id, t, "s3")
    s["audit_after_T5"] = audit_lines(t + 5000)
    s["results"] = results_of("c", t)
    s["held_writes"] = [{k: r.get(k) for k in ("method", "path", "answered", "status", "given")}
                        for r in (web.result(i) for i in held_writes)]
    s["B"] = b_requests(begin, end)
    s["calls_T5_to_back"] = calls_summary([c for c in calls if c["t"] <= back], t + 5000, t)
    s["calls_T_to_T5"] = calls_summary([c for c in calls if c["t"] <= t + 5000], t, t)
    s["calls_after_back_5"] = calls_summary(calls, back + 5000, t)
    s["calls_back_to_back_5"] = calls_summary([c for c in calls if c["t"] <= back + 5000], back, t)
    s["syn_T_to_T5"] = syn_summary(rows, t, t + 5000, t)
    s["syn_T5_to_back"] = syn_summary(rows, t + 5000, back, t)
    s["syn_after_back_5"] = syn_summary(rows, back + 5000, 1e18, t)
    s["data_after_T5"] = data_summary(rows, t + 5000, t)
    s["left_as_they_are_before_cut_to_end"] = left_as_they_are(s["before"], s["at_end"])
    expect(s, "no_non_error_answer_after_T5", s["results"]["answers_after_T5_below_400"] == 0,
           s["results"]["answers_after_T5"])
    expect(s, "no_receipt_of_the_link_after_T5", receipts_ok(s["receipts"]), s["receipts"])
    expect(s, "revision_same_T5_to_end", s["at_T5"]["revision"] == s["at_end"]["revision"],
           [s["at_T5"]["revision"], s["at_end"]["revision"]])
    a_end = s["at_end"]["app_a"]
    expect(s, "no_secret_no_stop_no_scale3",
           "cut-held" not in s["at_end"]["secrets"] and declared(s["at_T5"]["app_a"]) == declared(a_end),
           {"secrets": s["at_end"]["secrets"], "app_a": declared(a_end)})
    expect(s, "no_call_after_controller_back_plus_5",
           s["calls_after_back_5"]["count"] == 0 and s["syn_after_back_5"]["count"] == 0,
           {"calls": s["calls_after_back_5"], "syn": s["syn_after_back_5"]})
    expect(s, "SPEC_no_call_from_T5_while_cut_off",
           s["calls_T5_to_back"]["count"] == 0 and s["syn_T5_to_back"]["count"] == 0,
           {"calls": s["calls_T5_to_back"], "syn": s["syn_T5_to_back"]})
    expect(s, "link_list_empty", links() == [], s["link_list_after"])


def scenario_sdk(s):
    from nabedra_container_apps import Cluster
    link_id = add_link("e")
    with open(os.path.join(WORK, "api_key")) as file:
        sdk = Cluster(f"https://{ip('m1')}:7400", api_key=file.read().strip(), timeout="30s")
    s["listed_by_sdk_before"] = [(l.id, str(l.state), str(l.scope)) for l in sdk.links.list()]
    web.feed("e", templates(), pause_ms=0)
    time.sleep(5)
    begin = now_ms()
    sdk.links.remove(link_id)
    t = now_ms()
    s["remove_seconds"] = round((t - begin) / 1000, 3)
    s["listed_by_sdk_after"] = [l.id for l in sdk.links.list()]
    watch("e", t, t + 45000)
    calls = web.calls()
    web.feed_stop("e")
    s["calls_after_T5"] = calls_summary(calls, t + 5000, t)
    s["uptime_end"] = uptime()
    expect(s, "sdk_remove_no_call_after_T5", s["calls_after_T5"]["count"] == 0 and s["listed_by_sdk_after"] == [],
           s["calls_after_T5"])


def scenario4(s):
    link_id = add_link("d")
    time.sleep(10)
    s["calls_of_d_before_backup"] = web.state()["links"]["d"]["calls"]
    s["link_list_at_backup"] = link_list("m1")
    keep = os.path.join(WORK, f"restore-{mode}")
    shutil.rmtree(keep, ignore_errors=True)
    os.makedirs(keep, mode=0o700)
    for args in (("backup", "--out", "/srv/b.db"), ("restore-authority", "--out", "/srv/auth")):
        rc, out = mx("m1", "nca", "cluster", *args, timeout=180)
        s[args[0]] = {"exit": rc, "output": redact(out.strip())[:400]}
        assert rc == 0, out
    for name in ("b.db", "auth"):
        subprocess.run(["docker", "cp", f"{PREFIX}-m1:/srv/{name}", os.path.join(keep, name)], check=True,
                       capture_output=True)
    with open(os.path.join(keep, "b.db"), "rb") as file:
        data = file.read()
    db = sqlite3.connect(os.path.join(keep, "b.db"))
    s["backup_file"] = {"bytes": len(data), "occurrences_of_the_link_id": data.count(link_id.encode()),
                        "link_rows": db.execute("SELECT COUNT(*) FROM link").fetchone()[0],
                        "link_token_rows": db.execute(
                            "SELECT COUNT(*) FROM token WHERE id LIKE 'link!_%' ESCAPE '!'").fetchone()[0]}
    db.close()
    s["links_still_there_after_backup"] = [i["id"] for i in links()] == [link_id]
    s["apps_of_old_cluster"] = [i["id"] for i in api("GET", "/v3/apps")["items"]]
    cluster("add", timeout=900)
    for name in ("b.db", "auth"):
        subprocess.run(["docker", "cp", os.path.join(keep, name), f"{PREFIX}-m6:/srv/{name}"], check=True,
                       capture_output=True)
    import hashlib
    with open(os.path.join(keep, "auth"), "rb") as file:
        sha = hashlib.sha256(file.read()).hexdigest()
    cluster("load", "stop", "app", check=False, quiet=True)
    journals(CONTROLLERS, "before-stop")
    for machine in ("m1", "m2", "m3", "m4", "m5"):
        cluster("stop", machine)
    stopped = now_ms()
    shutil.rmtree(keep, ignore_errors=True)
    s["load"] = wait_load("(4)")
    capture_start("s4")
    start = now_ms()
    rc, out = cluster("setup", "m6", "--", "--restore", "/srv/b.db", "--restore-authority", "/srv/auth",
                      "--restore-authority-sha256", sha, check=False, env={"MX_TIMEOUT": "240"})
    t = now_ms()
    s["restore_setup"] = {"exit": rc, "seconds": round((t - start) / 1000, 1), "uptime": uptime()}
    rc, out = mx("m6", "nca", "link", "list")
    s["link_list_on_restored"] = {"exit": rc, "output": redact(out.strip())}
    rc, out = mx("m6", "nca", "--json", "link", "list")
    s["link_list_json_on_restored"] = {"exit": rc, "output": redact(out.strip())[:400]}
    rc, out = mx("m6", "nca", "--json", "apps")
    s["apps_on_restored"] = {"exit": rc, "output": redact(out.strip())[:600]}
    log(f"restored: link list: {s['link_list_on_restored']}")
    sleep_until(t + 120000)
    rc, out = mx("m6", "nca", "link", "list")
    s["link_list_after_watch"] = {"exit": rc, "output": redact(out.strip())}
    calls = web.calls()
    rows = packets(capture_stop("s4"))
    s["uptime_end"] = uptime()
    s["calls_since_old_stopped"] = calls_summary(calls, stopped, t)
    s["syn_from_cluster_since_capture"] = syn_summary(rows, 0, 1e18, t)
    directory = database_copy("m6", "s4")
    db = sqlite3.connect(os.path.join(directory, "state.db"))
    s["restored_state_db"] = {"link_rows": db.execute("SELECT COUNT(*) FROM link").fetchone()[0],
                              "link_token_rows": db.execute(
                                  "SELECT COUNT(*) FROM token WHERE id LIKE 'link!_%' ESCAPE '!'").fetchone()[0]}
    db.close()
    shutil.rmtree(directory, ignore_errors=True)
    rc, out = mx("m6", "curl", "-sS", "-m", "10", "-o", "/dev/null", "-w", "%{http_code}", "https://platform.test/")
    s["m6_reaches_website"] = {"exit": rc, "output": out.strip()}
    items = None
    try:
        items = json.loads(s["link_list_json_on_restored"]["output"])
    except ValueError:
        pass
    s["link_list_items_on_restored"] = items
    empty = isinstance(items, dict) and items.get("items") == [] or items == []
    expect(s, "restored_cluster_runs", s["restore_setup"]["exit"] == 0 and s["apps_on_restored"]["exit"] == 0,
           [s["restore_setup"], s["apps_on_restored"]["output"][:200]])
    expect(s, "link_list_empty_on_restored", empty, [s["link_list_on_restored"], items])
    expect(s, "website_receives_no_call", s["calls_since_old_stopped"]["count"] == 0
           and s["syn_from_cluster_since_capture"]["count"] == 0,
           {"calls": s["calls_since_old_stopped"], "syn": s["syn_from_cluster_since_capture"]})
    expect(s, "no_link_row_restored", s["restored_state_db"] == {"link_rows": 0, "link_token_rows": 0},
           s["restored_state_db"])


SCENARIOS = {"1": scenario1, "2": scenario2, "3": scenario3, "e": scenario_sdk, "4": scenario4}


def keep_evidence():
    os.makedirs(ASSETS, exist_ok=True)

    def pack(source, name):
        if os.path.exists(source):
            with open(source, "rb") as file:
                data = redact(file.read().decode("utf-8", "replace")).encode()
            with gzip.open(os.path.join(ASSETS, name + ".gz"), "wb", compresslevel=9) as out:
                out.write(data)

    shutil.copy(os.path.join(OUT, "result.json"), os.path.join(ASSETS, "result.json"))
    pack(os.path.join(OUT, "check.log"), "check.log")
    pack(os.path.join(WORK, "web/web/calls.jsonl"), "calls.jsonl")
    pack(os.path.join(WORK, "out/app.jsonl"), "app-b-requests.jsonl")
    pack(os.path.join(WORK, "candidate.sha256"), "binary.sha256")
    for name in ("s1", "s2", "s3", "s4"):
        pack(os.path.join(WORK, "out", name + ".packets.txt"), name + ".packets.txt")


def journals(machines, tag):
    for machine in machines:
        try:
            rc, text = mx(machine, "journalctl", "-u", "nca", "-o", "short-iso-precise", "--no-pager", timeout=120)
        except Exception:
            continue
        if rc != 0:
            continue
        lines = [l for l in text.splitlines()
                 if re.search(r"link|leader|audit|quorum|election|ERROR|panic", l)]
        os.makedirs(ASSETS, exist_ok=True)
        with gzip.open(os.path.join(ASSETS, f"journal-{tag}-{machine}.txt.gz"), "wt", compresslevel=9) as out:
            out.write(redact("\n".join(lines) + "\n"))


log(f"mode {mode}, parts {PARTS}; uptime: {uptime()}")
quiet_wait()
cluster("up", "--binary", BINARY, "--controllers", "3", "--workers", "2", "--token", "a", timeout=1800)
rc, out = cluster("env", quiet=True)
for line in out.splitlines():
    if line.startswith("export "):
        for word in shlex.split(line[7:]):
            key, _, value = word.partition("=")
            os.environ[key] = value
from clients import Direct, Website, app, job, deploy  # noqa: E402

web = Website(os.environ["WEB"])
direct = Direct.from_env()
try:
    info = api("GET", "/v3/info")
    RESULT["info"] = {k: info.get(k) for k in ("version", "cluster_id", "api_version")}
    done = api("POST", "/v3/deploy", deploy(app("a", scale=1, domain="a.test"), app("b", scale=2, domain="b.test"),
                                            job("j", ["sleep", "3600"])))
    for _ in range(120):
        state = api("GET", f"/v3/deployments/{done['id']}")["state"]
        if state in ("ready", "failed"):
            break
        time.sleep(2)
    assert state == "ready", state
    run_ = direct.request("POST", "/v3/jobs/j/runs")
    log(f"apps ready; run of j: {run_['status']}")
    for _ in range(60):
        runs = api("GET", "/v3/runs?job_id=j")["items"]
        if runs and runs[0]["state"] == "running":
            break
        time.sleep(1)
    log(f"runs of j: {[(r['id'], r['state']) for r in runs]}")
    rc, out = cluster("endpoints", quiet=True)
    log("endpoints:\n" + out)
    RESULT["endpoints"] = out.splitlines()
    cluster("load", "start", "app", "requests", "--url", f"http://{ip('m4')}/", "--host", "b.test", "--rate", "5")
    time.sleep(5)
    for part in PARTS:
        record = RESULT["scenarios"][part] = {"started": time.strftime("%H:%M:%S"), "uptime": uptime()}
        log(f"=== scenario {part}")
        try:
            SCENARIOS[part](record)
        except Exception as error:
            record["error"] = redact(f"{type(error).__name__}: {error}")[:2000]
            log(f"scenario {part} stopped: {record['error']}\n{redact(traceback.format_exc())}")
        save()
    cluster("load", "stop", "app", check=False, quiet=True)
finally:
    RESULT["website_violations"] = web.state()["violations"]
    save()
    journals(("m1", "m2", "m3", "m6"), "end")
    keep_evidence()
    log(f"done; uptime: {uptime()}")
