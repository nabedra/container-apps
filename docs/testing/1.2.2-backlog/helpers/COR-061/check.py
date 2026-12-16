#!/usr/bin/env python3
"""COR-061 on a live cluster: private registry logins authenticate pulls (1.2.2 reading).

Runs on the WSL host after ``up.py up OUT`` (two registries on the cluster's network: ``basic`` with a user
name and password, ``token`` with a user name and an access token as the password, through a bearer-token
flow). Usage: check.py OUT_DIR  (PYTHONPATH=<clone>/sdk/python/src; LIVE_PREFIX, LIVE_SUBNET_PREFIX set).

How 1.1 reads on 1.2.2 (docs/testing/1.2.2-backlog/README.md): ``registries.set(host, username, password)``
is ``PrivateImage(ref, credentials=Login(username=, password=Secret(name)))`` on the image of the app, with the
password in a cluster secret; there is no ``registries.test`` and no ``/v3/registries``. The closest
equivalent of ``registries.test`` is a preview (``deploy(..., dry_run=True)``), which contacts the registry
and commits nothing; it is observed here and named as the equivalent.

Every user name, password and token is random (``mkfix.py``) and is read from the work directory outside the
repository; everything this script prints or writes passes through ``scrub()``.
"""
import http.client
import inspect
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import App, Cluster, Login, PrivateImage, Secret  # noqa: E402
from nabedra_container_apps._key import ApiKey  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
FX = json.load(open(os.path.join(OUT, "fixture.json")))
CREDS = json.load(open(os.path.join(live.WORK, "cor061", "creds.json")))
REGS = ("basic", "token")
MACHINES = ("m1", "m2", "m3", "m4")
CLIENT_OF = {live.ip_of(m): m for m in MACHINES}
SECRET_NAMES = {"basic": "reg-basic-pw", "token": "reg-token-pw"}
WRONG_NAMES = {"basic": "reg-basic-wrong", "token": "reg-token-wrong"}
# What each value is called in the scan (the values themselves never leave this process). The leak check is about
# the two passwords (one of them an access token) and the two wrong ones; user names are part of a declaration
# (API v3, "Private images": reads return `username`) and are only counted, never required to be absent.
NEEDLES = {
    "basic-user": CREDS["basic"]["user"], "basic-password": CREDS["basic"]["password"],
    "token-user": CREDS["token"]["user"], "token-access-token": CREDS["token"]["password"],
    "wrong-basic-password": CREDS["wrong"]["basic"], "wrong-access-token": CREDS["wrong"]["token"],
}
SECRET_KEYS = ("basic-password", "token-access-token", "wrong-basic-password", "wrong-access-token")
REFUSAL = re.compile(r"unauthorized|authentication required|incorrect username or password|denied|refus|forbidden|401",
                     re.I)
# The documented answer of a registry that refuses (docs/api/v3.md, Validation errors; changed by the fix of the
# refusal texts): `400 invalid` at path `image`, and a message that says to check the image's name or declare a login
# when none was given, or to check the login declared. In the SDK that is `ValidationError`.
ADVICE = {"no login": ("check the image's name", "declare the registry login"),
          "wrong password": ("check the username and password",)}


def documented_refusal(exc, what):
    return (isinstance(exc, nca.ValidationError) and getattr(exc, "code", None) == "invalid" and getattr(exc, "status", None) == 400
            and str(getattr(exc, "path", "")).endswith("image")
            and all(a in getattr(exc, "message", "") for a in ADVICE[what]))


PREVIEW_BLOBS = {}  # kind -> blob requests answered 2xx during the preview with the right login
RAW = {"steps": [], "checks": []}
CHECKS = []
T0 = time.monotonic()


def scrub(text):
    text = str(text)
    for value in NEEDLES.values():
        text = text.replace(value, "***")
    return text


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {scrub(text)}", flush=True)


def check(name, ok, **data):
    CHECKS.append({"check": name, "ok": bool(ok), **data})
    print("CHECK " + scrub(json.dumps(CHECKS[-1], sort_keys=True, default=str)), flush=True)


def note(name, **data):
    RAW["steps"].append({"note": name, **json.loads(scrub(json.dumps(data, default=str)))})
    print("NOTE " + scrub(json.dumps({"note": name, **data}, sort_keys=True, default=str)), flush=True)


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


# ── the cluster ─────────────────────────────────────────────────────────────────────────────────────
ENDPOINT = f"https://{live.ip_of('m2')}:{live.ADMIN_PORT}"
KEY = ApiKey.parse(live.api_key())
cluster = Cluster(ENDPOINT, api_key=live.api_key())


def api_get(path):
    conn = http.client.HTTPSConnection(urlsplit(ENDPOINT).hostname, live.ADMIN_PORT, context=KEY.tls_context(), timeout=30)
    conn.request("GET", path, headers={"Authorization": f"Bearer {KEY.bearer()}", "X-NCA-API-Version": "3"})
    resp = conn.getresponse()
    body = resp.read().decode()
    conn.close()
    return resp.status, body


def events():
    items, cursor = [], 0
    while True:
        status, body = api_get("/v3/events?limit=1000" + (f"&cursor={cursor}" if cursor else ""))
        page = json.loads(body)["items"]
        items += page
        if len(page) < 1000:
            return items
        cursor = page[-1]["id"]


def state():
    return {"revision": cluster.status().revision, "events": [(e["id"], e["type"]) for e in events()],
            "apps": sorted(a.id for a in cluster.apps.list())}


def describe(exc):
    return {"class": type(exc).__name__, "code": getattr(exc, "code", None), "status": getattr(exc, "status", None),
            "path": getattr(exc, "path", None), "message": scrub(getattr(exc, "message", str(exc)))}


def attempt(*resources, dry_run=False):
    try:
        return cluster.deploy(*resources, dry_run=dry_run), None
    except nca.ContainerAppsError as exc:
        return None, exc


# ── registry and token server logs ──────────────────────────────────────────────────────────────────
ACCESS = re.compile(r'^(\S+) \S+ \S+ \[([^\]]+)\] "(\S+) (\S+) [^"]*" (\d+) ')


def reg_rows(kind):
    """Every request the registry answered, from its access log (the combined-format lines, which include the
    401 answers that the JSON ``response completed`` lines leave out): time, method, uri, status, client address.
    No user name is in these lines. Order is the order of the log."""
    r = subprocess.run(["docker", "logs", FX["containers"][kind]], capture_output=True, text=True)
    rows = []
    for line in (r.stdout + "\n" + r.stderr).splitlines():
        m = ACCESS.match(line)
        if m:
            when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.strptime(m[2].split()[0], "%d/%b/%Y:%H:%M:%S"))
            rows.append({"time": when, "method": m[3], "uri": m[4], "status": int(m[5]), "client": m[1]})
    return rows


def tok_rows():
    r = subprocess.run(["docker", "logs", FX["containers"]["tokensrv"]], capture_output=True, text=True)
    rows = []
    for line in (r.stdout + "\n" + r.stderr).splitlines():
        if line.startswith("{"):
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    return rows


def marks():
    time.sleep(1.0)
    return {"basic": len(reg_rows("basic")), "token": len(reg_rows("token")), "tokensrv": len(tok_rows())}


def window(before):
    time.sleep(1.5)
    return {"basic": reg_rows("basic")[before["basic"]:], "token": reg_rows("token")[before["token"]:],
            "tokensrv": tok_rows()[before["tokensrv"]:]}


def is_blob_get(row):
    return row["method"] == "GET" and "/blobs/" in row["uri"]


def summary(rows):
    by_status = {}
    for row in rows:
        by_status[str(row["status"])] = by_status.get(str(row["status"]), 0) + 1
    blobs_ok = [row for row in rows if is_blob_get(row) and row["status"] < 400]
    return {"requests": len(rows), "by_status": by_status, "blob_gets": sum(is_blob_get(r) for r in rows),
            "blob_downloads": len(blobs_ok), "clients": sorted({CLIENT_OF.get(r["client"], r["client"]) for r in rows}),
            "blob_clients": sorted({CLIENT_OF.get(r["client"], r["client"]) for r in blobs_ok})}


def label_rows(rows, step):
    return [{**row, "step": step, "client_name": CLIENT_OF.get(row["client"], row["client"])} for row in rows]


# ── machines ────────────────────────────────────────────────────────────────────────────────────────
def listing(m):
    return live.mx(m, "docker", "images", "--digests", "--no-trunc", "--format", "{{.Repository}}:{{.Tag}} {{.Digest}}")


def holding(digest):
    """Machines whose Docker holds an image with this manifest digest."""
    return [m for m in MACHINES if digest in listing(m)]


def holding_repo(kind):
    return {m: [l for l in listing(m).splitlines() if f"/live/{kind}" in l] for m in MACHINES}


# ── declarations ────────────────────────────────────────────────────────────────────────────────────
COMMAND = ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"]


def app(app_id, image, machine):
    return App(app_id, image=image, command=COMMAND, port=None, reserved_cpu=0.1, reserved_memory="64Mi",
               requires={"cor061": machine})


def good(kind, name):
    return PrivateImage(FX["registries"][kind]["images"][name]["tag_ref"],
                        credentials=Login(username=CREDS[kind]["user"], password=Secret(SECRET_NAMES[kind])))


def wrong(kind, ref):
    return PrivateImage(ref, credentials=Login(username=CREDS[kind]["user"], password=Secret(WRONG_NAMES[kind])))


def same(a, b):
    return a == b


def run(name, fn):
    """A stage that must not stop the others: an unexpected exception is a failed check."""
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        check(f"{name}: stage ran to its end", False, error=scrub(f"{type(exc).__name__}: {exc}"))


def stage_static():
    check("cluster has no `registries` collection and /v3/registries answers 404 (removed in 1.2.2)",
          not hasattr(cluster, "registries") and api_get("/v3/registries")[0] == 404,
          has_attribute=hasattr(cluster, "registries"), http_status=api_get("/v3/registries")[0])
    params = {cls.__name__: [p for p in inspect.signature(cls.__init__).parameters if p != "self"] for cls in (App, nca.Job)}
    carriers = {cls: [p for p in ps if re.search(r"regist|login|credential|auth", p, re.I)] for cls, ps in params.items()}
    check("no field of App or Job other than `image` carries or selects a login, and there is no PodSpec",
          not any(carriers.values()) and not hasattr(nca, "PodSpec"),
          app_parameters=params["App"], job_parameters=params["Job"], matching_names=carriers,
          has_PodSpec=hasattr(nca, "PodSpec"), private_image_fields=["ref", "credentials"])
    for kind in REGS:
        host, port = FX["hosts"][kind].split(":")
        r = subprocess.run(["curl", "-s", "-i", "--cacert", os.path.join(live.WORK, "cor061", "ca.crt"),
                            f"https://{FX['hosts'][kind]}/v2/"], capture_output=True, text=True)
        head = r.stdout.split("\r\n\r\n")[0] if "\r\n\r\n" in r.stdout else r.stdout[:400]
        note(f"{kind} registry challenge (anonymous GET /v2/ from the host)",
             answer="\n".join(l for l in head.splitlines() if l.lower().startswith(("http/", "www-authenticate"))))


def stage_setup():
    ids = {m.address.split(":")[0]: m.id for m in cluster.machines.list()}
    for m in ("m1", "m2", "m3"):
        cluster.machines.label(ids[live.ip_of(m)], {"cor061": m})
    for kind in REGS:
        cluster.secrets.set(SECRET_NAMES[kind], CREDS[kind]["password"])
        cluster.secrets.set(WRONG_NAMES[kind], CREDS["wrong"][kind])
    note("secrets set", names=[s.id for s in cluster.secrets.list()], machine_ids=ids,
         leader=cluster.status().leader_id)
    for kind in REGS:
        held = holding_repo(kind)
        check(f"{kind}: no machine holds an image of the registry before the test", not any(held.values()), held=held)


def stage_preview(kind):
    img = FX["registries"][kind]["images"]["ok"]
    for what, image in (("right login", good(kind, "ok")), ("wrong password", wrong(kind, img["tag_ref"]))):
        before_state, before_marks, t = state(), marks(), time.monotonic()
        result, exc = attempt(app("probe", image, "m1"), dry_run=True)
        took = time.monotonic() - t
        after_state, win = state(), window(before_marks)
        rows = win[kind]
        s = summary(rows)
        label = f"{kind}: preview with {what}"
        unchanged = same(before_state, after_state)
        RAW["steps"].append({"step": label, "seconds": round(took, 2), "result": scrub(repr(result)) if result else None,
                             "error": describe(exc) if exc else None, "window": s})
        step_name = f"preview-{what.replace(' ', '-')}"
        RAW.setdefault("log_rows", []).extend(label_rows(rows, f"{kind}:{step_name}"))
        RAW.setdefault("token_rows", []).extend([{**r, "step": f"{kind}:{step_name}"} for r in win["tokensrv"]] if kind == "token" else [])
        if what == "right login":
            digest_seen = result is not None and img["digest"] in json.dumps(result.resolved_images)
            check(f"{kind}: preview with the right login succeeds and resolves the tag to the pushed digest",
                  result is not None and digest_seen, error=describe(exc) if exc else None,
                  resolved=result.resolved_images if result else None, pushed=img["digest"])
            # Settled by the orchestrator: a preview reads the image's manifest and its config blob, no layer. The blob
            # requests are kept and compared with the image's config digest in stage_login_apps.
            PREVIEW_BLOBS[kind] = [r["uri"] for r in rows if is_blob_get(r) and r["status"] < 400]
            check(f"{kind}: that preview changes no revision, no event and no app", unchanged,
                  revision=(before_state["revision"], after_state["revision"]),
                  events=(len(before_state["events"]), len(after_state["events"])), apps_equal=before_state["apps"] == after_state["apps"])
        else:
            check(f"{kind}: preview with a wrong password is refused with the registry's refusal in the message",
                  exc is not None and bool(REFUSAL.search(getattr(exc, "message", ""))), error=describe(exc) if exc else None,
                  returned=scrub(repr(result)) if result else None)
            check(f"{kind}: that refused preview is the documented answer: ValidationError, 400 invalid at image, advice to check the login",
                  documented_refusal(exc, "wrong password"), error=describe(exc) if exc else None)
            check(f"{kind}: that refused preview downloads no blob", s["blob_downloads"] == 0, window=s)
            check(f"{kind}: the registry was contacted from a machine and answered 401 to that refused preview",
                  s["requests"] > 0 and s["by_status"].get("401", 0) > 0, window=s,
                  token_server_requests=[{k: r[k] for k in ("method", "path", "status", "client")} for r in win["tokensrv"]]
                  if kind == "token" else None)
            check(f"{kind}: that refused preview changes no revision, no event and no app", unchanged,
                  revision=(before_state["revision"], after_state["revision"]),
                  events=(len(before_state["events"]), len(after_state["events"])), apps_equal=before_state["apps"] == after_state["apps"])


def stage_login_apps(kind):
    apps = [app(f"ok-{kind}-{m}", good(kind, "ok"), m) for m in ("m1", "m2", "m3")]
    before_marks = marks()
    t = time.monotonic()
    dep, exc = attempt(*apps)
    if exc is not None:
        check(f"{kind}: 3 apps with the login reach ready, one on each of m1, m2, m3", False, error=describe(exc))
        RAW["steps"].append({"step": f"{kind}: login apps", "error": describe(exc)})
        RAW.setdefault("log_rows", []).extend(label_rows(window(before_marks)[kind], f"{kind}:login-apps"))
        return
    status = dep.wait_ready(timeout="5m")
    ready_after = time.monotonic() - t
    win = window(before_marks)
    where, pods = {}, {}
    for a in apps:
        for pod in cluster.apps.pods(a.id):
            where[a.id] = {"machine": f"m{int(pod.machine_id)}" if pod.machine_id else None, "state": pod.state,
                           "ready": pod.ready, "image": pod.image, "message": pod.message}
            pods[a.id] = pod
    placed = sorted(v["machine"] for v in where.values())
    check(f"{kind}: 3 apps with the login reach ready, one on each of m1, m2, m3",
          status.state == "ready" and placed == ["m1", "m2", "m3"] and all(v["state"] == "ready" and v["ready"] for v in where.values()),
          deployment_state=status.state, seconds_to_ready=round(ready_after, 1), pods=where, uptime=uptime())
    digest = FX["registries"][kind]["images"]["ok"]["digest"]
    local = {m: digest in listing(m) for m in ("m1", "m2", "m3")}
    s = summary(win[kind])
    RAW.setdefault("log_rows", []).extend(label_rows(win[kind], f"{kind}:login-apps"))
    if kind == "token":
        RAW.setdefault("token_rows", []).extend([{**r, "step": f"{kind}:login-apps"} for r in win["tokensrv"]])
    check(f"{kind}: each of m1, m2, m3 pulled the image itself (it is in its Docker and its address downloaded a blob)",
          all(local.values()) and {"m1", "m2", "m3"} <= set(s["blob_clients"]), image_present=local, window=s)
    config_id = live.mx("m1", "docker", "image", "inspect", "--format", "{{.Id}}",
                        FX["registries"][kind]["images"]["ok"]["digest_ref"]).strip()
    blobs = PREVIEW_BLOBS.get(kind)
    check(f"{kind}: the preview with the right login downloaded no layer: every blob it read is the image's config",
          blobs is not None and all(u.endswith("/blobs/" + config_id) for u in blobs),
          config_digest=config_id, preview_blob_requests=blobs)
    RAW.setdefault("image_holders", {})[kind] = {m: [l for l in listing(m).splitlines() if f"/live/{kind}" in l] for m in MACHINES}


def stage_refused_tag(kind, what):
    name = "nologin-tag" if what == "no login" else "wrong-tag"
    img = FX["registries"][kind]["images"][name]
    image = img["tag_ref"] if what == "no login" else wrong(kind, img["tag_ref"])
    app_id = f"{'nl' if what == 'no login' else 'wp'}-tag-{kind}"
    held_before = holding(img["digest"])
    before_state, before_marks = state(), marks()
    result, exc = attempt(app(app_id, image, "m3"))
    after_state, win = state(), window(before_marks)
    s = summary(win[kind])
    RAW["steps"].append({"step": f"{kind}: {what}, tag", "result": scrub(repr(result)) if result else None,
                         "error": describe(exc) if exc else None, "window": s})
    RAW.setdefault("log_rows", []).extend(label_rows(win[kind], f"{kind}:{what.replace(' ', '-')}-tag"))
    if kind == "token":
        RAW.setdefault("token_rows", []).extend([{**r, "step": f"{kind}:{what.replace(' ', '-')}-tag"} for r in win["tokensrv"]])
    check(f"{kind}: deploying a new app by tag with {what} raises an error naming the registry's refusal",
          exc is not None and bool(REFUSAL.search(getattr(exc, "message", ""))), error=describe(exc) if exc else None,
          returned=scrub(repr(result)) if result else None)
    check(f"{kind}: that refused deploy is the documented answer: ValidationError, 400 invalid at image, advice for {what}",
          documented_refusal(exc, what), error=describe(exc) if exc else None)
    note(f"{kind}: {what}, tag: the error class", exception=describe(exc) if exc else None,
         is_AuthenticationError=isinstance(exc, nca.AuthenticationError) if exc else None)
    check(f"{kind}: that refused deploy commits nothing: revision, events and app list unchanged, no pod, no blob download, "
          "the image is on no machine",
          same(before_state, after_state) and s["blob_downloads"] == 0 and not held_before and not holding(img["digest"]),
          revision=(before_state["revision"], after_state["revision"]),
          events=(len(before_state["events"]), len(after_state["events"])), window=s, held_before=held_before)


def stage_refused_digest(plans):
    """All digest-pinned apps at once; each pod's states are polled once a second."""
    apps, info = [], {}
    for kind, what, machine in plans:
        name = "nologin-dig" if what == "no login" else "wrong-dig"
        img = FX["registries"][kind]["images"][name]
        image = img["digest_ref"] if what == "no login" else wrong(kind, img["digest_ref"])
        app_id = f"{'nl' if what == 'no login' else 'wp'}-dig-{kind}"
        apps.append(app(app_id, image, machine))
        info[app_id] = {"kind": kind, "what": what, "machine": machine, "digest": img["digest"],
                        "held_before": holding(img["digest"]), "transitions": [], "first_failed": None}
    before_state, before_marks = state(), marks()
    dep, exc = attempt(*apps)
    t0 = time.monotonic()
    if exc is not None:
        check("digest-pinned apps without a usable login are committed", False, error=describe(exc))
        return
    last = {}
    while time.monotonic() - t0 < 80:
        for app_id, rec in info.items():
            pods = cluster.apps.pods(app_id)
            cur = [(p.state, scrub(p.message or "")) for p in pods]
            if cur != last.get(app_id):
                last[app_id] = cur
                rec["transitions"].append({"t": round(time.monotonic() - t0, 1), "pods": cur})
            if rec["first_failed"] is None and any(st == "failed" for st, _ in cur):
                rec["first_failed"] = round(time.monotonic() - t0, 1)
        if all(r["first_failed"] is not None and time.monotonic() - t0 > r["first_failed"] + 20 for r in info.values()):
            break
        time.sleep(1.0)
    win = window(before_marks)
    after_state = state()
    for app_id, rec in info.items():
        kind = rec["kind"]
        final = [(p.state, scrub(p.message or "")) for p in cluster.apps.pods(app_id)]
        s = summary([r for r in win[kind] if r["uri"].find(rec["digest"]) >= 0 or "/blobs/" in r["uri"]])
        RAW.setdefault("log_rows", [])
        message = next((m for st, m in final if st == "failed"), "")
        check(f"{kind}: a pod whose digest-pinned image is refused ({rec['what']}) is `failed` within 60 s with the refusal in Pod.message",
              rec["first_failed"] is not None and rec["first_failed"] <= 60 and bool(REFUSAL.search(message)),
              first_failed_seconds=rec["first_failed"], final=final, still_failed_at_end=all(st == "failed" for st, _ in final),
              held_before=rec["held_before"], held_after=holding(rec["digest"]), transitions=rec["transitions"][:12])
    for kind in REGS:
        rows = win[kind]
        RAW["log_rows"] = RAW.get("log_rows", []) + label_rows(rows, f"{kind}:digest-pinned-refused")
        if kind == "token":
            RAW.setdefault("token_rows", []).extend([{**r, "step": f"{kind}:digest-pinned-refused"} for r in win["tokensrv"]])
        s = summary(rows)
        check(f"{kind}: the refused digest pulls downloaded no blob and left the image on no machine",
              s["blob_downloads"] == 0 and not any(holding(i["digest"]) for i in info.values() if i["kind"] == kind),
              window=s, requests_by_client=s["clients"])
    note("state around the digest deploys", revision=(before_state["revision"], after_state["revision"]),
         events=(len(before_state["events"]), len(after_state["events"])), uptime=uptime())


def stage_leaks():
    surfaces = {
        "secrets.list": repr(cluster.secrets.list()),
        "GET /v3/secrets": api_get("/v3/secrets")[1],
        "GET /v3/apps": api_get("/v3/apps")[1],
        "GET /v3/events": api_get("/v3/events?limit=1000")[1] + json.dumps(events(), default=str),
        "apps.get": "".join(json.dumps(cluster.apps.get(a.id).to_dict(), default=str) for a in cluster.apps.list()),
        "apps.pods": "".join(repr(cluster.apps.pods(a.id)) for a in cluster.apps.list()),
        "cluster.status": repr(cluster.status()),
        "login reprs": "".join(repr(good(k, "ok")) + repr(wrong(k, FX['registries'][k]['images']['ok']['tag_ref'])) for k in REGS),
    }
    for a in cluster.apps.list():
        try:
            surfaces[f"apps.history {a.id}"] = repr(cluster.apps.history(a.id))
        except nca.ContainerAppsError as exc:
            surfaces[f"apps.history {a.id}"] = str(exc)
    hits = {name: [k for k, v in NEEDLES.items() if v in text] for name, text in surfaces.items()}
    secret_hits = {n: [k for k in h if k in SECRET_KEYS] for n, h in hits.items()}
    user_hits = {n: [k for k in h if k not in SECRET_KEYS] for n, h in hits.items()}
    check("no password or access token (right or wrong) appears in an API answer (secrets, apps, pods, events, history, status)",
          not any(secret_hits.values()), surfaces_scanned=sorted(surfaces), hits={k: v for k, v in secret_hits.items() if v},
          sizes={k: len(v) for k, v in surfaces.items()})
    note("user names in API answers (part of the declaration, expected)", hits={k: v for k, v in user_hits.items() if v})
    machine_hits = {}
    for m in MACHINES:
        journal = live.mx(m, "sh", "-c", "journalctl --no-pager 2>/dev/null", timeout=300)
        ids = live.mx(m, "sh", "-c", "docker ps -aq").split()
        inspect_out = live.mx(m, "docker", "inspect", *ids, timeout=300) if ids else ""
        files = {}
        for label, value in NEEDLES.items():
            found = live.mx(m, "grep", "-rlaF", "-f", "-", "/var/lib/nca", "/var/lib/docker/containers", "/etc", "/root", "/var/log",
                            input=value + "\n", check=False, timeout=300).split()
            if found:
                files[label] = found
        machine_hits[m] = {
            "journal_bytes": len(journal), "journal_hits": [k for k, v in NEEDLES.items() if v in journal],
            "inspect_containers": len(ids), "inspect_bytes": len(inspect_out),
            "inspect_hits": [k for k, v in NEEDLES.items() if v in inspect_out], "files_by_value": files}
    check("no password or access token (right or wrong) appears in any machine's journal, in `docker inspect` of its containers, or in "
          "files under /var/lib/nca, /var/lib/docker/containers, /etc, /root, /var/log",
          not any([k for k in h["journal_hits"] if k in SECRET_KEYS] or [k for k in h["inspect_hits"] if k in SECRET_KEYS]
                  or [k for k in h["files_by_value"] if k in SECRET_KEYS] for h in machine_hits.values()),
          machines=machine_hits)
    check("no user name appears in any machine's journal or in `docker inspect` of its containers",
          not any([k for k in h["journal_hits"] if k not in SECRET_KEYS] or [k for k in h["inspect_hits"] if k not in SECRET_KEYS]
                  for h in machine_hits.values()), machines={m: {"journal": [k for k in h["journal_hits"] if k not in SECRET_KEYS],
                                                                  "inspect": [k for k in h["inspect_hits"] if k not in SECRET_KEYS]}
                                                              for m, h in machine_hits.items()})


def main():
    print(f"COR-061 check; endpoint {ENDPOINT}; sdk {nca.__file__}; {uptime()}", flush=True)
    say(f"daemon version {json.loads(api_get('/v3/info')[1]).get('daemon_version')}")
    run("static", stage_static)
    run("setup", stage_setup)
    for kind in REGS:
        run(f"{kind} previews", lambda k=kind: stage_preview(k))
    for kind in REGS:
        run(f"{kind} login apps", lambda k=kind: stage_login_apps(k))
    for kind in REGS:
        for what in ("no login", "wrong password"):
            run(f"{kind} {what} tag", lambda k=kind, w=what: stage_refused_tag(k, w))
    run("digest", lambda: stage_refused_digest([("basic", "no login", "m3"), ("token", "no login", "m3"),
                                                ("basic", "wrong password", "m1"), ("token", "wrong password", "m1")]))
    run("leaks", stage_leaks)
    # raw material: the registries' request lines (method, path, status, client) and the token server's
    RAW["uptime_end"] = uptime()
    for kind in REGS:
        rows = reg_rows(kind)
        with open(os.path.join(OUT, f"registry-{kind}.tsv"), "w") as f:
            f.write("time\tmethod\turi\tstatus\tclient\tclient_name\n")
            for r in rows:
                f.write(f"{r['time']}\t{r['method']}\t{r['uri']}\t{r['status']}\t{r['client']}\t{CLIENT_OF.get(r['client'], '-')}\n")
    with open(os.path.join(OUT, "token-server.jsonl"), "w") as f:
        for row in tok_rows():
            f.write(json.dumps(row, sort_keys=True) + "\n")
    with open(os.path.join(OUT, "windows.tsv"), "w") as f:
        f.write("step\ttime\tmethod\turi\tstatus\tclient_name\n")
        for r in RAW.get("log_rows", []):
            f.write(f"{r['step']}\t{r['time']}\t{r['method']}\t{r['uri']}\t{r['status']}\t{r['client_name']}\n")
    RAW["checks"] = CHECKS
    RAW.pop("log_rows", None)
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        f.write(scrub(json.dumps(RAW, indent=1, sort_keys=True, default=str)))
    failed = [c["check"] for c in CHECKS if not c["ok"]]
    print(f"FAILED {len(failed)} of {len(CHECKS)}", flush=True)
    for name in failed:
        print("  FAILED: " + scrub(name), flush=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
