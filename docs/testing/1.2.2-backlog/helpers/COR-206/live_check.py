#!/usr/bin/env python3
"""COR-206, sentences (1) to (4) on a live cluster of 3 controllers. Usage: live_check.py OUT_DIR [--until P1]

The expectations (P1.1 to P4.5) and the reading of the record are in ``expectations.md``, fixed before the first run."""

from __future__ import annotations

import concurrent.futures
import gzip
import json
import sys
import threading
import time
import urllib.error
import urllib.request

from lib import (FIXTURE, INGRESS, MACHINES, PRIVATE, check, cluster, containers, events_after, finish, get, live, nca, password,
                 say, sleeper, split_list, uptime, web)

OUT = sys.argv[1]
UNTIL = sys.argv[3] if len(sys.argv) > 3 and sys.argv[2] == "--until" else None
HOST = {"c206a": "c206a.example.test", "c206c": "c206c.example.test"}
APPS = ("c206a", "c206b", "c206c", "c206d", "c206e")
SNAPS: dict = {}
KW = dict(reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s")
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def app_a(gen):
    return nca.App("c206a", image=f"{FIXTURE}/busybox:stable", port=8080, health="/", env={"GEN": gen}, command=web("c206a"),
                   routes=[nca.Route(HOST["c206a"], https=False)], **KW)


def app_b(gen):
    return nca.App("c206b", image=f"{FIXTURE}/busybox:stable", port=None, command=sleeper(),
                   env={"GEN": gen, "TOKEN": nca.Secret("c206-env")}, **KW)


def app_c():
    data = "test -f /data/f || echo c206-volume-data > /data/f; cat /data/f >> /www/index.html; "
    return nca.App("c206c", image=f"{FIXTURE}/busybox:stable", port=8080, health="/", command=web("c206c", data),
                   routes=[nca.Route(HOST["c206c"], https=False)],
                   volumes={"/data": nca.Volume("cvol", type="local", size="64Mi", retain=True)}, **KW)


def app_d():
    return nca.App("c206d", image=f"{FIXTURE}/busybox:stable", port=None, command=sleeper(), connects_to=["c206a"], **KW)


def app_e():
    login = nca.Login(username="c206user", password=nca.Secret("c206-reg"))
    return nca.App("c206e", image=nca.PrivateImage(f"{PRIVATE}:v0", credentials=login), port=None, command=sleeper(), **KW)


def declarations():
    job = nca.Job("c206job", schedule="0 3 29 2 *", image=f"{FIXTURE}/busybox:stable", command=["true"], **KW)
    hook = nca.Webhook("c206hook", url="https://hooks.example.test/c206", events=["machine.lost"], secret=nca.Secret("c206-env"))
    return [app_a("1"), app_b("1"), app_c(), app_d(), app_e(), job, hook]


def probe(machine, host):
    try:
        req = urllib.request.Request(f"http://{live.ip_of(machine)}/", headers={"Host": host})
        with _NO_PROXY.open(req, timeout=4) as r:
            return r.status, r.read(400).decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:  # noqa: BLE001
        return 0, type(e).__name__


def cli(*args):
    return live.mx("m1", "nca", "--json", *args)


# ---------------------------------------------------------------------------------------------------------- the snapshot
# Keys are "<source>/<kind>/<what>/<id>". Who a key belongs to is decided by its id (and, for volumes, by the volume's app).
KINDS = {  # kind: (API list path, CLI list command, CLI get command)
    "apps": ("/v3/apps", ("apps",), ("app", "get")),
    "jobs": ("/v3/jobs", ("jobs",), ("job", "get")),
    "secrets": ("/v3/secrets", ("secret", "list"), ("secret", "get")),
    "webhooks": ("/v3/webhooks", ("webhook", "list"), ("webhook", "get")),
    "volumes": ("/v3/volumes", ("volumes",), ("volume", "get")),
    "tokens": ("/v3/tokens", ("token", "list"), None),
}


def snapshot():
    S: dict[str, str] = {}
    S["revision"] = str(cluster().status().revision)
    for kind, (path, cli_list, cli_get) in KINDS.items():
        status, body = get(path)
        assert status == 200, (path, status, body[:200])
        for source, raw in (("api", body), ("cli", cli(*cli_list).encode())):
            items, rest = split_list(raw)
            for key, text in items.items():
                S[f"{source}/{kind}/entry/{key}"] = text
            S[f"{source}/{kind}/envelope/-"] = rest
            if kind not in ("apps",):
                S[f"{source}/{kind}/whole/-"] = raw.decode()
        for key in split_list(body)[0]:
            if cli_get is None:
                continue
            status, one = get(f"{path}/{key}")
            S[f"api/{kind}/get/{key}"] = f"{status} {one.decode()}"
            S[f"cli/{kind}/get/{key}"] = cli(*cli_get, key)
    S["api/certificates/whole/-"] = get("/v3/certificates")[1].decode()
    c = cluster()
    for a in c.apps.list():
        for sub in ("history", "sources"):
            S[f"api/apps/{sub}/{a.id}"] = get(f"/v3/apps/{a.id}/{sub}")[1].decode()
        st = c.apps.status(a.id)
        S[f"run/apps/status/{a.id}"] = json.dumps([st.generation, str(st.state), st.desired_pods, st.ready_pods, st.running_pods,
                                                   st.pending_pods, st.stopped])
        S[f"run/apps/pods/{a.id}"] = json.dumps(sorted((p.id, p.slot, p.generation, p.machine_id, str(p.state))
                                                       for p in c.apps.pods(a.id)))
    for app, byid in containers().items():
        S[f"run/apps/containers/{app}"] = json.dumps(sorted((cid, v[0], v[1], v[2]) for cid, v in byid.items()))
    for m in MACHINES:
        text = live.mx(m, "sh", "-c", "cd /var/lib/nca/volumes 2>/dev/null && find . -type f -not -path './_*' -exec sha256sum {} + ; true")
        for line in text.splitlines():
            digest, _, path = line.partition("  ")
            S[f"disk/{m}/file/{path.removeprefix('./')}"] = digest
    for app, host in HOST.items():
        for m in INGRESS:
            code, page = probe(m, host)
            S[f"route/{m}/page/{app}"] = f"{code} {page}"
    return S


def differing(a, b):
    return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))


def settled(tag, limit=120):
    t0 = time.monotonic()
    prev = snapshot()
    while True:
        time.sleep(6)
        cur = snapshot()
        if cur == prev:
            return cur
        if time.monotonic() - t0 > limit:
            check(f"{tag}: the cluster settles within {limit} s", False, f"still differing: {differing(prev, cur)[:8]}")
            return cur
        prev = cur


VOLUME_APP: dict[str, str] = {}


def owner(key):
    """The resource a snapshot key belongs to. ``sources/c206a`` is the connection, a resource of its own."""
    parts = key.split("/")
    if parts[0] == "disk":
        return parts[3]
    if parts[0] == "route":
        return parts[3]
    if parts[0] == "revision":
        return "revision"
    kind, what, ident = parts[1], parts[2], parts[3]
    if kind == "apps" and what == "sources" and ident == "c206a":
        return "connection"
    if kind == "volumes" and ident != "-":
        return VOLUME_APP.get(ident, ident)
    if kind == "certificates":
        return "certificates"
    return ident


def others_identical(tag, before, after, own, bytes_only=None):
    """Every snapshot key that belongs to none of ``own`` is identical. A list's envelope and whole body count as another
    resource's unless the list holds an entry of ``own``."""
    bad_bytes, bad_run = [], []
    mine_lists = {(k.split("/")[0], k.split("/")[1]) for k in set(before) | set(after)
                  if k.split("/")[0] in ("api", "cli") and k.split("/")[2] == "entry" and owner(k) in own}
    for k in differing(before, after):
        parts = k.split("/")
        if parts[0] == "revision":
            continue
        if parts[0] in ("api", "cli") and parts[2] in ("whole",) and (parts[0], parts[1]) in mine_lists:
            continue
        if owner(k) in own:
            continue
        (bad_bytes if parts[0] in ("api", "cli") else bad_run).append(k)
    n = sum(1 for k in before if k.split("/")[0] in ("api", "cli") and owner(k) not in own)
    check(f"{tag}: every list entry and get answer of every other resource is byte-identical (API and CLI)", not bad_bytes,
          f"{len(bad_bytes)} differ of {n} compared: {bad_bytes[:12]}")
    check(f"{tag}: every other app keeps its status, pods and containers, its files and its route answer", not bad_run, bad_run[:12])
    return n


def last_event():
    ev = events_after("m1", 0)
    return ev[-1]["id"] if ev else 0


def pods_of(app):
    return {p.id: p for p in cluster().apps.pods(app)}


def probe_many(host, n):
    return {m: [probe(m, host) for _ in range(n)] for m in INGRESS}


def marker(page):
    return page.split("\n")[0]


def removal_calls(concurrent_first):
    """3 sequential and 5 concurrent ``apps.remove("c206c")``, each a call of its own through one of the 3 controllers."""
    results = []

    def one(i, group, barrier=None):
        client = cluster(MACHINES[i % 3])
        if barrier:
            barrier.wait()
        t0 = time.time()
        try:
            value, error = client.apps.remove("c206c"), None
        except Exception as e:  # noqa: BLE001
            value, error = None, f"{type(e).__name__}: {str(e)[:200]}"
        results.append(dict(group=group, i=i, via=MACHINES[i % 3], start=t0, end=time.time(), error=error,
                            returned=None if value is None else len(value)))

    def sequential():
        for i in range(3):
            one(i, "sequential")

    def concurrent_():
        barrier = threading.Barrier(5)
        with concurrent.futures.ThreadPoolExecutor(5) as pool:
            list(pool.map(lambda i: one(i, "concurrent", barrier), range(5)))

    for fn in ((concurrent_, sequential) if concurrent_first else (sequential, concurrent_)):
        fn()
    for r in results:
        say("REMOVE-CALL", **r)
    conc = [r for r in results if r["group"] == "concurrent"]
    overlap = min(r["end"] for r in conc) - max(r["start"] for r in conc)
    return results, overlap


def removed_events(cursor):
    return [e for e in events_after("m1", cursor) if e["type"] == "app.deleted" and "c206c" in json.dumps(e)]


def done():
    with gzip.open(f"{OUT}/snapshots.json.gz", "wt", encoding="utf-8") as f:
        json.dump(SNAPS, f, sort_keys=True)
    finish()


def main():
    say("START", uptime=uptime(), prefix=live.PREFIX, sdk=nca.__version__, binary=live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0],
        version=live.mx("m1", "nca", "--version").strip())
    c = cluster()
    st = c.status()
    machines = c.machines.list()
    check("setup: 3 active machines, 3 voters, a leader", len(machines) == 3 and all(m.state == "active" for m in machines)
          and len(st.voter_ids) == 3 and st.leader_id, [(m.id, m.role, m.state) for m in machines])
    say("CLUSTER", leader=st.leader_id, voters=st.voter_ids, machines=[(m.id, str(m.role), str(m.state)) for m in machines])
    c.secrets.set("c206-env", "placeholder-env-value")
    c.secrets.set("c206-reg", password())
    token = c.tokens.create(scope="read")
    say("TOKEN", id=token.id, scope="read")
    del token
    c.deploy(*declarations()).wait_ready(timeout="5m")
    for v in c.volumes.list():
        VOLUME_APP[v.id] = v.app_id
    vid = next(i for i, a in VOLUME_APP.items() if a == "c206c")
    before = settled("setup")
    SNAPS["setup"] = before
    files = {k: v for k, v in before.items() if k.startswith("disk/") and "/c206c/" in k}
    check("setup: 5 apps, 1 job, 1 webhook, 2 secrets, 1 retained volume of c206c with a file",
          sorted(a.id for a in c.apps.list()) == list(APPS) and [j.id for j in c.jobs.list()] == ["c206job"]
          and [w.id for w in c.webhooks.list()] == ["c206hook"] and sorted(s.id for s in c.secrets.list()) == ["c206-env", "c206-reg"]
          and len(VOLUME_APP) == 1 and len(files) == 1, (VOLUME_APP, files))
    check("setup: the connection c206d -> c206a is listed", '"c206d"' in before["api/apps/sources/c206a"], before["api/apps/sources/c206a"])
    check("setup: c206e runs from the registry that refuses anonymous pulls, with its login",
          any(v[2] == "running" for v in containers().get("c206e", {}).values()) and "c206-reg" in before["api/apps/get/c206e"])
    check("setup: both routes answer 200 with their page on both ingress machines",
          all(before[f"route/{m}/page/{a}"].startswith(f"200 {a} ") for m in INGRESS for a in HOST),
          {k: v for k, v in before.items() if k.startswith("route/")})
    old_pods = sorted(pods_of("c206c"))
    old_containers = sorted(containers()["c206c"])
    old_marker = marker(probe("m1", HOST["c206c"])[1])
    say("OLD", pods=old_pods, containers=[x[:12] for x in old_containers], volume=vid)

    # ------------------------------------------------------------------------------------------------- part 1
    cursor = last_event()
    conts = {a: sorted(containers()[a]) for a in APPS}
    t0 = time.monotonic()
    dep = c.deploy(app_a("2"), app_b("2"))
    dep.wait_ready(timeout="3m")
    say("DEPLOY", call="cluster.deploy(c206a, c206b)", seconds=round(time.monotonic() - t0, 2), uptime=uptime())
    after = settled("P1")
    SNAPS["p1"] = after
    check("P1.1: returned, ready, c206a and c206b have new containers",
          all(not set(conts[a]) & set(containers()[a]) for a in ("c206a", "c206b")))
    n = others_identical("P1.2/P1.3", before, after, {"c206a", "c206b"})
    say("COMPARED", step="P1", keys_of_other_resources=n, changed_keys=differing(before, after))
    time.sleep(15)
    events = events_after("m1", cursor)
    other_names = ["c206c", "c206d", "c206e", "c206job", "c206hook", "c206-env", "c206-reg", "cvol", vid,
                   *[k.rsplit("/", 1)[1] for k in before if k.startswith("api/tokens/entry/")]]
    naming = [(e["type"], x) for e in events for x in other_names if x in json.dumps(e)]
    check("P1.4: no event after the deploy names another resource", events and not naming, f"{len(events)} events; naming: {naming[:10]}")
    say("EVENTS", step="P1", count=len(events), types=sorted({e["type"] for e in events}), names_searched=other_names)
    with open(f"{OUT}/events-p1.json", "w") as f:
        json.dump(events, f, indent=1)
    if UNTIL == "P1":
        done()

    # ------------------------------------------------------------------------------------------------- part 2
    claim = nca.App("c206z", image=f"{FIXTURE}/busybox:stable", port=8080, routes=[nca.Route(HOST["c206c"], https=False)], **KW)
    try:
        c.deploy(claim, dry_run=True)
        refused = None
    except nca.errors.ContainerAppsError as e:
        refused = f"{type(e).__name__}: {str(e)[:200]}"
    check("P2 extra: before the removal a preview claiming the host of c206c is refused", refused, refused)
    before = after
    cursor = last_event()
    seen: list = []
    stop = threading.Event()

    def watch_route():
        while not stop.is_set():
            for m in INGRESS:
                code, page = probe(m, HOST["c206c"])
                seen.append((time.time(), m, code, marker(page)))
            time.sleep(0.2)

    watcher = threading.Thread(target=watch_route, daemon=True)
    watcher.start()
    time.sleep(1)
    t_call = time.time()
    result = c.apps.remove("c206c")
    t_ret = time.time()
    say("REMOVE", call='apps.remove("c206c")', seconds=round(t_ret - t_call, 3), changes=len(result), uptime=uptime())
    time.sleep(31)
    stop.set()
    watcher.join()
    marked = [s for s in seen if s[3] == old_marker]
    last = max((s[0] for s in marked), default=t_call)
    many = probe_many(HOST["c206c"], 20)
    codes = {m: sorted({code for code, _ in v}) for m, v in many.items()}
    check("P2.4: after 30 s, 20 requests per ingress for c206c get neither its page nor a 200",
          all(code != 200 and marker(page) != old_marker for v in many.values() for code, page in v), codes)
    say("ROUTE", last_answer_with_the_page_after_return_s=round(last - t_ret, 3), answers_watched=len(seen),
        answers_with_the_page_before_the_call=sum(1 for s in marked if s[0] < t_call),
        answers_with_the_page_after_return=sum(1 for s in marked if s[0] > t_ret), status_after_30s=codes)
    after = settled("P2")
    SNAPS["p2"] = after
    check("P2.1: revision rises by 1 and c206c leaves apps.list()",
          int(after["revision"]) == int(before["revision"]) + 1 and "c206c" not in [a.id for a in c.apps.list()],
          (before["revision"], after["revision"]))
    n = others_identical("P2.2", before, after, {"c206c"})
    say("COMPARED", step="P2", keys_of_other_resources=n, changed_keys=differing(before, after))
    vols = c.volumes.list()
    check("P2.3: the volume of c206c is still listed, state retained",
          [(v.id, v.app_id, str(v.state)) for v in vols] == [(vid, "c206c", "retained")], [(v.id, v.app_id, str(v.state)) for v in vols])
    files_now = {k: v for k, v in after.items() if k.startswith("disk/") and "/c206c/" in k}
    check("P2.3: the files of the volume have the same sha256", files_now == files and files, (files, files_now))
    check("P2.4: the route of c206a answers its page before and after",
          all(s[f"route/{m}/page/c206a"].startswith("200 c206a ") for s in (before, after) for m in INGRESS))
    try:
        c.deploy(claim, dry_run=True)
        refused = None
    except nca.errors.ContainerAppsError as e:
        refused = f"{type(e).__name__}: {str(e)[:200]}"
    check("P2 extra: after the removal the same preview is accepted", refused is None, refused)
    say("CONTAINERS", step="P2", c206c=len(containers().get("c206c", {})))

    # ------------------------------------------------------------------------------------------------- part 3a
    p2 = after
    results, overlap = removal_calls(concurrent_first=False)
    check("P3.1: 3 sequential and 5 concurrent remove(c206c) on the missing app all return without error, the 5 overlap",
          len(results) == 8 and not [r for r in results if r["error"]] and overlap > 0,
          dict(errors=[r["error"] for r in results if r["error"]], overlap_s=round(overlap, 4)))
    after = settled("P3a")
    SNAPS["p3a"] = after
    deleted = removed_events(cursor)
    check("P3.2: the revision advanced once in total since before the removal; one app.deleted event names c206c",
          after["revision"] == p2["revision"] and len(deleted) == 1, (p2["revision"], after["revision"], len(deleted)))
    check("P3.2: every list entry and get answer is byte-identical to the state after part 2",
          not [k for k in differing(p2, after) if k.split("/")[0] in ("api", "cli")], differing(p2, after)[:10])

    # ------------------------------------------------------------------------------------------------- part 4
    before = after
    try:
        c.deploy(app_c())
        refusal = None
    except nca.errors.ContainerAppsError as e:
        refusal = e
    check("P4.1: the same declaration without adopt is refused with ConflictError naming the volume id",
          type(refusal) is nca.errors.ConflictError and vid in str(refusal), f"{type(refusal).__name__}: {str(refusal)[:300]}")
    after = settled("P4a")
    check("P4.1: nothing changed", not differing(before, after), differing(before, after)[:10])
    cursor = last_event()
    if refusal is not None:
        dep = c.deploy(app_c(), adopt=[vid])
    else:
        dep = None
    if dep is not None:
        dep.wait_ready(timeout="3m")
    check("P4.2: with adopt it commits and becomes ready", "c206c" in [a.id for a in c.apps.list()])
    after = settled("P4")
    SNAPS["p4"] = after
    new_pods = sorted(pods_of("c206c"))
    now = containers()
    new_containers = sorted(now.get("c206c", {}))
    say("NEW", pods=new_pods, containers=[x[:12] for x in new_containers])
    check("P4.3: every pod id and container id is new", new_pods and new_containers and not set(new_pods) & set(old_pods)
          and not set(new_containers) & set(old_containers), dict(old=old_pods, new=new_pods))
    every = {cid for byid in now.values() for cid in byid}
    check("P4.3: no machine has a container of the old incarnation", not every & set(old_containers))
    many = probe_many(HOST["c206c"], 30)
    pages = [marker(page) for v in many.values() for code, page in v]
    check("P4.4: 30 requests per ingress answer 200 with the new page, none with the old pod's",
          all(code == 200 for v in many.values() for code, _ in v) and old_marker not in pages
          and all(p.startswith("c206c ") for p in pages), dict(distinct_pages=len(set(pages)), old=old_marker in pages))
    check("P4.5 extra: the new pod reads the retained data", "c206-volume-data" in many["m1"][0][1], many["m1"][0][1])
    others_identical("P4.5 extra", before, after, {"c206c"})

    # ------------------------------------------------------------------------------------------------- part 3b
    before = after
    cursor = last_event()
    results, overlap = removal_calls(concurrent_first=True)
    check("P3.3: 5 concurrent then 3 sequential remove(c206c) on the existing app all return without error, the 5 overlap",
          len(results) == 8 and not [r for r in results if r["error"]] and overlap > 0,
          dict(errors=[r["error"] for r in results if r["error"]], overlap_s=round(overlap, 4)))
    after = settled("P3b")
    SNAPS["p3b"] = after
    deleted = removed_events(cursor)
    check("P3.3: the revision rose by exactly 1 over the 8 calls, one app.deleted event",
          int(after["revision"]) == int(before["revision"]) + 1 and len(deleted) == 1, (before["revision"], after["revision"], len(deleted)))
    others_identical("P3.3", before, after, {"c206c"})
    done()


if __name__ == "__main__":
    main()
