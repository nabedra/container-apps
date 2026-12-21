#!/usr/bin/env python3
"""SEC-040 driver. Runs in the client container (Python 3.11, the SDK under test on PYTHONPATH).

    driver.py SUBNET STEP [ARGS]      env: NCA_API_KEY (never printed), NCA_FIXTURE_IMAGE

Steps (each writes its raw result to the file named last and prints one short JSON line):
    setup OUT                       secret and the event head
    matrix PHASE OUT                the 108 refused calls (3 seeds x 6 URLs x create/update x 3 controllers) and what
                                    they must leave unchanged; PHASE is a (shipped default) or b (loopback allowed)
    extras PHASE OUT                other refused spellings, loopback receiver URLs, private ranges (accepted)
    mkpub OUT                       webhook sec040-pub on the rebind name
    event NAME OUT                  an app with scale 0: one app.created event; prints its id
    mkrb OUT                        20 webhooks on the rebind name and the 302 webhook, through seeded controllers
    mkloop OUT                      webhook sec040-loop on https://127.0.0.1:9000/hook
    wait MODE SECONDS EVENT IDS OUT poll the deliveries of EVENT for the webhooks IDS (comma list); MODE attempted|terminal
    rm IDS                          remove webhooks
All API access is the SDK.
"""
import json
import os
import random
import sys
import threading
import time
from urllib.parse import urlsplit

from nabedra_container_apps import App, Cluster, ContainerAppsError, Secret, Webhook

SUBNET = sys.argv[1]
STEP = sys.argv[2]
KEY = os.environ["NCA_API_KEY"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
CLIENT_IP = f"{SUBNET}.30"
SECRET_ID = "sec040-key"
SEEDS = (11, 22, 33)
CTLS = ("m1", "m2", "m4")
REBIND = "https://rebind.sec040.test:8443"

URLS = {
    1: "https://169.254.169.254/latest",
    2: "https://[fe80::1]:8080/",
    3: "https://127.0.0.1:2019/load",
    4: "https://localhost:7400/v2/apps",
    5: "https://0.0.0.0:7400/",
    6: f"https://{SUBNET}.11:7400/",          # machine 1's advertise address
}
REFUSED_EXTRA = [
    "https://169.254.169.254:80/", "https://169.254.169.254:9999/x", "https://[::ffff:169.254.169.254]/",
    "https://169.254.0.1/", "https://[fe80::abcd]:443/", "https://[::1]:7400/", "https://127.0.0.1:7400/",
    "https://localhost:2019/", f"https://{SUBNET}.12:7400/", f"https://{SUBNET}.13:2019/", f"https://{SUBNET}.14:7400/",
    "https://[::]:7400/", "https://0.0.0.0:9000/", "https://127.1/",
]
LOOPBACK_OTHER_PORT = ["https://127.0.0.1:9000/hook", "https://localhost:9000/hook", "https://[::1]:9000/hook"]
PRIVATE_ACCEPTED = [
    "https://10.0.0.5:8443/x", "https://172.16.0.5/x", "https://192.168.1.5:9000/x", "https://[fd00::1]:8443/x",
    f"https://{SUBNET}.12:8443/x",
]


def ep(machine):
    return f"https://{SUBNET}.1{machine[1:]}:7400"


def out(obj):
    print(json.dumps(obj), flush=True)


def save(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, sort_keys=True)


def secret():
    return Secret(SECRET_ID)


def webhook(wid, url, events=("app.deleted",)):
    return Webhook(wid, url=url, events=list(events), secret=secret())


def attempt(cluster, spec):
    """One deploy; the outcome as plain data."""
    t0 = time.time_ns()
    try:
        cluster.deploy(spec)
        res = {"ok": True}
    except ContainerAppsError as e:
        res = {"ok": False, "cls": type(e).__name__, "code": e.code, "status": e.status, "path": e.path,
               "message": e.message[:300]}
    res["t_ns"] = t0
    res["ms"] = round((time.time_ns() - t0) / 1e6, 1)
    return res


def clients():
    return {m: Cluster(ep(m), api_key=KEY) for m in CTLS}


def events_page(c, after):
    query = {"cursor": after} if after else None
    return c._transport.paginate("/v3/events", query=query)


def head(c):
    return max((e["id"] for e in events_page(c, None)), default=0)


def step_setup(path):
    cs = clients()
    c = cs["m1"]
    c.secrets.set(SECRET_ID, os.urandom(16).hex())
    st = c.status()
    save(path, {"head": head(c), "leader": st.leader_id, "revision": st.revision, "voters": st.voter_ids})
    out({"step": "setup", "leader": st.leader_id, "voters": len(st.voter_ids)})


def step_matrix(phase, path):
    tag = phase
    cs = clients()
    c = cs["m1"]
    originals = {}
    specs = []
    for seed in SEEDS:
        for i in URLS:
            wid = f"sec040-s{seed}{tag}-u{i}"
            originals[wid] = f"https://{CLIENT_IP}:9443/orig-{i}"
            specs.append(webhook(wid, originals[wid]))
    c.deploy(*specs)
    rev0 = c.status().revision
    rows, lock = [], threading.Lock()

    def seed_thread(seed):
        mine = {m: Cluster(ep(m), api_key=KEY) for m in CTLS}
        calls = [(i, op, ctl) for i in URLS for op in ("create", "update") for ctl in CTLS]
        random.Random(seed).shuffle(calls)
        for n, (i, op, ctl) in enumerate(calls):
            wid = f"sec040-s{seed}{tag}-c{i}-{ctl}" if op == "create" else f"sec040-s{seed}{tag}-u{i}"
            row = attempt(mine[ctl], webhook(wid, URLS[i]))
            row.update(seed=seed, n=n, url_i=i, url=URLS[i], op=op, ctl=ctl, id=wid, phase=phase)
            with lock:
                rows.append(row)
        for m in mine.values():
            m.close()

    t0 = time.time_ns()
    threads = [threading.Thread(target=seed_thread, args=(s,)) for s in SEEDS]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    st = c.status()
    rev1 = st.revision
    stored = {wid: c.webhooks.get(wid).url for wid in originals}
    listing = [[w.id, w.url] for w in c.webhooks.list()]
    save(path, {"phase": phase, "seeds": list(SEEDS), "rows": rows, "rev0": rev0, "rev1": rev1, "leader": st.leader_id,
                "originals": originals, "stored": stored, "listing": listing, "started_ns": t0, "ended_ns": time.time_ns()})
    refused = sum(1 for r in rows if not r["ok"] and r["code"] == "invalid" and r["status"] == 400)
    out({"step": "matrix", "phase": phase, "calls": len(rows), "invalid_400": refused, "rev0": rev0, "rev1": rev1,
         "leader": st.leader_id})
    for m in cs.values():
        m.close()


def step_extras(phase, path):
    cs = clients()
    rows = []
    groups = [("refused", REFUSED_EXTRA), ("loopback-other-port", LOOPBACK_OTHER_PORT), ("private-accepted", PRIVATE_ACCEPTED)]
    n = 0
    for group, urls in groups:
        for url in urls:
            ctl = CTLS[n % 3]
            n += 1
            wid = f"sec040-x{phase}{n:02d}"
            row = attempt(cs[ctl], webhook(wid, url))
            row.update(group=group, url=url, ctl=ctl, id=wid, phase=phase)
            rows.append(row)
    save(path, {"phase": phase, "rows": rows})
    out({"step": "extras", "phase": phase,
         "refused_invalid": sum(1 for r in rows if r["group"] == "refused" and not r["ok"] and r["code"] == "invalid"),
         "refused_total": len(REFUSED_EXTRA),
         "private_accepted": sum(1 for r in rows if r["group"] == "private-accepted" and r["ok"]),
         "loopback_accepted": sum(1 for r in rows if r["group"] == "loopback-other-port" and r["ok"])})
    for m in cs.values():
        m.close()


def step_mkpub(path):
    cs = clients()
    row = attempt(cs["m1"], webhook("sec040-pub", f"{REBIND}/pub", events=("app.created",)))
    save(path, row)
    out({"step": "mkpub", **row})


def one_app(c, name):
    c.deploy(App(name, image=IMAGE, port=None, command=["sh", "-c", "sleep 3600"], scale=0))


def step_event(name, path):
    cs = clients()
    c = cs["m2"]
    before = head(c)
    one_app(c, name)
    t = time.time()
    found = []
    while time.time() - t < 30 and not found:
        found = [e for e in events_page(c, before) if e["type"] == "app.created" and name in json.dumps(e)]
        time.sleep(0.5)
    save(path, {"name": name, "head_before": before, "events": found, "at_ns": time.time_ns()})
    out({"step": "event", "name": name, "event_ids": [e["id"] for e in found]})


def step_mkrb(path):
    cs = clients()
    rng = random.Random(44)
    rows = []
    for n in range(1, 21):
        ctl = rng.choice(CTLS)
        wid = f"sec040-rb-{n:02d}"
        row = attempt(cs[ctl], webhook(wid, f"{REBIND}/rb/{n:02d}", events=("app.created",)))
        row.update(id=wid, ctl=ctl)
        rows.append(row)
    ctl = rng.choice(CTLS)
    row = attempt(cs[ctl], webhook("sec040-redir", f"https://{CLIENT_IP}:9443/redir", events=("app.created",)))
    row.update(id="sec040-redir", ctl=ctl)
    rows.append(row)
    save(path, {"rows": rows})
    out({"step": "mkrb", "accepted": sum(1 for r in rows if r["ok"]), "total": len(rows)})


def step_mkloop(path):
    cs = clients()
    ctl = random.Random(55).choice(CTLS)
    row = attempt(cs[ctl], webhook("sec040-loop", "https://127.0.0.1:9000/hook", events=("app.created",)))
    row["ctl"] = ctl
    save(path, row)
    out({"step": "mkloop", **{k: row[k] for k in ("ok", "ctl")}, "code": row.get("code")})


def delivery_of(c, wid, event):
    for d in c.webhooks.deliveries(wid, limit=50):
        if d.event_id == event:
            return {"id": d.id, "state": d.state, "attempts": d.attempts, "message": d.message,
                    "last_attempt_at": d.last_attempt_at.isoformat() if d.last_attempt_at else None}
    return None


def step_wait(mode, seconds, event, ids, path):
    c = Cluster(ep("m1"), api_key=KEY)
    ids = ids.split(",")
    event = int(event)
    deadline = time.time() + float(seconds)
    samples, first = [], {}
    while True:
        got = {w: delivery_of(c, w, event) for w in ids}
        now = time.time_ns()
        n_att = sum(1 for d in got.values() if d and d["attempts"] >= 1)
        n_term = sum(1 for d in got.values() if d and d["state"] in ("failed", "delivered"))
        samples.append({"t_ns": now, "attempted": n_att, "terminal": n_term,
                        "failed": sum(1 for d in got.values() if d and d["state"] == "failed"),
                        "delivered": sum(1 for d in got.values() if d and d["state"] == "delivered")})
        first.setdefault("attempted_ns", now if n_att == len(ids) else None)
        if first["attempted_ns"] is None and n_att == len(ids):
            first["attempted_ns"] = now
        done = n_att == len(ids) if mode == "attempted" else n_term == len(ids)
        if done or time.time() > deadline:
            break
        time.sleep(5)
    save(path, {"mode": mode, "event": event, "done": done, "deliveries": got, "samples": samples,
                "attempted_ns": first["attempted_ns"], "ended_ns": time.time_ns()})
    out({"step": "wait", "mode": mode, "done": done, "attempted": samples[-1]["attempted"],
         "failed": samples[-1]["failed"], "delivered": samples[-1]["delivered"], "of": len(ids)})
    c.close()


def step_rm(ids):
    c = Cluster(ep("m1"), api_key=KEY)
    for wid in ids.split(","):
        c.webhooks.remove(wid)
    out({"step": "rm", "removed": len(ids.split(","))})
    c.close()


if __name__ == "__main__":
    a = sys.argv[3:]
    {"setup": lambda: step_setup(a[0]), "matrix": lambda: step_matrix(a[0], a[1]), "extras": lambda: step_extras(a[0], a[1]),
     "mkpub": lambda: step_mkpub(a[0]), "event": lambda: step_event(a[0], a[1]), "mkrb": lambda: step_mkrb(a[0]),
     "mkloop": lambda: step_mkloop(a[0]), "wait": lambda: step_wait(*a), "rm": lambda: step_rm(a[0])}[STEP]()
