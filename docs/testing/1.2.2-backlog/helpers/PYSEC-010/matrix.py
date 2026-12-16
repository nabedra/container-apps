#!/usr/bin/env python3
"""PYSEC-010: the outcome matrix. One row per SDK call; the four letters say what each key must get.

    python3 matrix.py            print the matrix as a markdown table (expectations-matrix.md is this output)

Columns of ``exp``: read, infrastructure, deploy, admin.
    o   the call succeeds (no exception) with valid arguments and an existing target
    F   the call raises exactly ForbiddenError (code "forbidden", status 403, a request id) after exactly 1 request
    -   not run (the admin key would remove or drain a voter)

The matrix is written from the record's list, the authorization table of docs/api/v3.md (lines 44-73) and, for the
routes that table does not list, from docs/api/v2.md section 4 and 11 (which v3.md line 95 keeps: "retain the previous
methods under /v3"). The source column names the lines of the daemon's gate that make the same decision
(daemon/src/api/v2/mod.rs, commit 99c364ed). ``last`` orders the permitted calls that destroy something: 1 removals,
2 drain and removal of a spare worker, 3 answers of volume requests.

The calls take ``(c, F, S)``: the Cluster of the key under test, the fixtures, and the scope name.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Callable

from nabedra_container_apps import App, Job, MachineScale, Price, PriceSheet, Secret, Webhook

SCOPES = ("read", "infrastructure", "deploy", "admin")
SHORT = {"read": "R", "infrastructure": "I", "deploy": "D", "admin": "A"}

# gate lines of daemon/src/api/v2/mod.rs, scope.rs of v2, v3.rs, state/batch.rs
G_ADMIN_GET = "mod.rs:282"        # GET /v3/tokens, /v3/backup, /v3/restore-authority: Admin
G_RI = "mod.rs:283-289"           # GET info, cluster/status, cluster/resources, volumes, machine-scale, machines...: R or I
G_R = "mod.rs:290"                # every other GET: Read
G_COSTS = "mod.rs:295"            # POST /v3/usage:costs: Read
G_INVITE = "mod.rs:296 + scope.rs:102-115"   # POST /v3/machines:invite: I or A, I only for a worker
G_DRAIN = "mod.rs:297 + scope.rs:117-130"    # POST /v3/machines/{id}:drain: I or A, I only for a worker
G_MDEL = "mod.rs:298 + scope.rs:117-130"     # DELETE /v3/machines/{id}
G_VOL = "mod.rs:299"              # POST /v3/volumes/{id}:done|failed: I or A
G_ADMIN = "mod.rs:301"            # every other write: Admin
G_DEPLOYKEY = "mod.rs:554-562 + v3.rs:77-112"  # a deploy key: only the 6 routes of authorize_route
G_DEPLOYBODY = "v3.rs:114-137 + batch.rs:46-59"  # POST /v3/deploy by a deploy key: workload in the grant, only code and env change


@dataclass
class Row:
    id: str
    group: str
    method: str
    path: str           # path template of the first request line the call sends; {x} stands for one segment
    exp: str            # four letters: read, infrastructure, deploy, admin
    doc: str            # the line of docs/api/v3.md (or v2.md) that says so
    source: str         # the gate of the daemon that decides it
    call: Callable
    last: int = 0
    after: Callable | None = None

    def expect(self, scope: str) -> str:
        return self.exp[SCOPES.index(scope)]

    def path_re(self) -> re.Pattern:
        return re.compile("^" + re.sub(r"\\\{\w+\\\}", "[^/:]+", re.escape(self.path)) + "$")


# ---- declarations the rows use ----------------------------------------------------------------------------------

def web_decl(F, **kw) -> App:
    base = dict(image=F.IMAGE, port=None, command=["sh", "-c", "while true; do echo hello-$$; sleep 1; done"],
                labels=F.LABELS, requires=F.REQ, reserved_cpu=0.05, reserved_memory="32Mi")
    base.update(kw)
    return App(F.web, **base)


def other_decl(F, app_id, **kw) -> App:
    base = dict(image=F.IMAGE, port=None, command=["sh", "-c", "while true; do echo hi-$$; sleep 2; done"],
                labels=F.LABELS, requires=F.REQ, reserved_cpu=0.05, reserved_memory="32Mi")
    base.update(kw)
    return App(app_id, **base)


def web2_decl(F, **kw) -> App:
    """The app outside the deploy key's grant; it has a primary port, so that `web` can connect to it."""
    base = dict(port=8080, command=["httpd", "-f", "-p", "8080", "-h", "/tmp"])
    base.update(kw)
    return other_decl(F, F.web2, **base)


def job_decl(F, **kw) -> Job:
    base = dict(image=F.IMAGE, command=["sh", "-c", "echo finished-ok"], labels=F.LABELS, requires=F.REQ,
                reserved_cpu=0.05, reserved_memory="32Mi")
    base.update(kw)
    return Job(F.job, **base)


def price_sheet() -> PriceSheet:
    return PriceSheet(rules=[Price(cpu_core_hour="0.04", memory_gib_hour="0.005")])


def hook_decl(F) -> Webhook:
    return Webhook(F.hook, url="https://hook.example.com/nca", events=["app.degraded"], secret=Secret(F.hooksecret))


def machine_scale() -> MachineScale:
    return MachineScale(min=0, max=4)


# ---- the calls --------------------------------------------------------------------------------------------------

def _logs(factory):
    with factory() as stream:
        return list(stream)


def call_watch(c, F, S):
    w = c.watch()
    box: list = []

    def take():
        try:
            box.append(next(iter(w)))
        except BaseException as error:  # noqa: BLE001
            box.append(error)

    t = threading.Thread(target=take, daemon=True)
    t.start()
    t.join(8)
    w.close()
    if box and isinstance(box[0], BaseException):
        raise box[0]
    return box[0] if box else "stream open, no event within 8 s"


def wait_ready(value, c, F, S):
    """After a permitted deploy or restart: wait for the rollout (a deploy key may read its deployment)."""
    if hasattr(value, "wait_ready"):
        value.wait_ready(timeout="5m")


def after_start(value, c, F, S):
    import time
    end = time.monotonic() + 180
    while time.monotonic() < end:
        st = c.apps.status(F.web)
        if st.state == "ready":
            return
        time.sleep(2)


def call_volumes_remove(c, F, S):
    """A retained volume is refused with 409 while the removed app's allocation still exists; repeat up to 180 s."""
    import time
    from nabedra_container_apps import ConflictError
    end = time.monotonic() + 180
    while True:
        try:
            return c.volumes.remove(F.retained)
        except ConflictError:
            F.conflicts += 1
            if time.monotonic() > end:
                raise
            time.sleep(3)


def _req(F, S, n):
    return F.req["abcd"[n + (2 if S == "admin" else 0)]][0]


ROWS: list[Row] = []


def row(id, group, method, path, exp, doc, source, call, last=0, after=None):
    assert len(exp) == 4 and set(exp) <= set("oF-"), exp
    ROWS.append(Row(id, group, method, path, exp, doc, source, call, last, after))


V3 = "docs/api/v3.md"
V2 = "docs/api/v2.md"

# cluster
row("cluster.status", "cluster", "GET", "/v3/cluster/status", "ooFo", f"{V2}:162, {V2}:756 (R I); {V3}:95", G_RI,
    lambda c, F, S: c.status())
row("cluster.resources", "cluster", "GET", "/v3/cluster/resources", "ooFo", f"{V2}:162, {V2}:757 (R I); {V3}:95", G_RI,
    lambda c, F, S: c.resources())
row("cluster.metrics", "cluster", "GET", "/v3/cluster/metrics", "oFFo", f"{V2}:758 (R); {V3}:46 (read keys: ordinary reads)", G_R,
    lambda c, F, S: c.metrics())
row("cluster.watch", "cluster", "GET", "/v3/events", "oFFo", f"{V2}:162 (infrastructure: no events), {V2}:761 (R)", G_R, call_watch)
# deploy (one route, nine bodies)
row("deploy[app, env]", "deploy", "POST", "/v3/deploy", "FFoo", f"{V3}:50, :73 (deploy keys change code and literal environment)",
    f"{G_ADMIN} for R I; {G_DEPLOYKEY}, {G_DEPLOYBODY} for D", lambda c, F, S: c.deploy(web_decl(F, env={"V": f"env-{S}"})), after=wait_ready)
row("deploy[app, dry_run]", "deploy", "POST", "/v3/deploy", "FFoo", f"{V3}:50 (deploy and preview)",
    f"{G_ADMIN} for R I; {G_DEPLOYKEY} for D", lambda c, F, S: c.deploy(web_decl(F, env={"V": f"dry-{S}"}), dry_run=True))
row("deploy[job, env]", "deploy", "POST", "/v3/deploy", "FFoo", f"{V3}:73 (workloads such as job/report)",
    f"{G_ADMIN} for R I; {G_DEPLOYKEY}, {G_DEPLOYBODY} for D", lambda c, F, S: c.deploy(job_decl(F, env={"V": f"job-{S}"})), after=wait_ready)
row("deploy[webhook]", "deploy", "POST", "/v3/deploy", "FFFo", f"{V3}:73 (workloads only; plans/1.2.0/cluster.md:129 denies webhooks)",
    f"{G_ADMIN} for R I; {G_DEPLOYBODY} for D (webhook/ is not a grant)", lambda c, F, S: c.deploy(hook_decl(F)), after=wait_ready)
row("deploy[prices]", "deploy", "POST", "/v3/deploy", "FFFo", f"{V3}:73; plans/1.2.0/cluster.md:129 denies prices",
    f"{G_ADMIN} for R I; {G_DEPLOYBODY} for D", lambda c, F, S: c.deploy(price_sheet()), after=wait_ready)
row("deploy[machine_scale]", "deploy", "POST", "/v3/deploy", "FFFo", f"{V3}:73 (existing allowed ordinary workloads only)",
    f"{G_ADMIN} for R I; {G_DEPLOYBODY} for D", lambda c, F, S: c.deploy(machine_scale()), after=wait_ready)
row("deploy[app outside the grant]", "deploy", "POST", "/v3/deploy", "FFFo", f"{V3}:50, :73 (existing allowed workloads only)",
    f"{G_ADMIN} for R I; {G_DEPLOYBODY} for D (workload outside token scope)",
    lambda c, F, S: c.deploy(web2_decl(F, env={"V": f"x-{S}"})), after=wait_ready)
row("deploy[app connects_to]", "deploy", "POST", "/v3/deploy", "FFFo", f"{V3}:73 (they cannot change grant topology)",
    f"{G_ADMIN} for R I; {G_DEPLOYBODY} for D (deployment exceeds workload scope)",
    lambda c, F, S: c.deploy(web_decl(F, env={"V": f"topo-{S}"}, connects_to=[F.web2])), after=wait_ready)
row("deploy[new app]", "deploy", "POST", "/v3/deploy", "FFFo", f"{V3}:50 (existing allowed workloads only)",
    f"{G_ADMIN} for R I; {G_DEPLOYBODY} for D", lambda c, F, S: c.deploy(other_decl(F, F.newapp)), after=wait_ready)
# apps
row("apps.list", "apps", "GET", "/v3/apps", "oFFo", f"{V3}:52, :46; {V2}:769", G_R, lambda c, F, S: c.apps.list())
row("apps.get[web]", "apps", "GET", "/v3/apps/{id}", "oFoo", f"{V3}:52 (deploy keys can get their app)", f"{G_R}; {G_DEPLOYKEY}",
    lambda c, F, S: c.apps.get(F.web))
row("apps.get[outside the grant]", "apps", "GET", "/v3/apps/{id}", "oFFo", f"{V3}:52 (only their app)", f"{G_R}; {G_DEPLOYKEY} (workload outside token scope)",
    lambda c, F, S: c.apps.get(F.web2))
row("apps.status", "apps", "GET", "/v3/apps/{id}/status", "oFoo", f"{V3}:52 (deploy keys can get their app and status)", f"{G_R}; {G_DEPLOYKEY}",
    lambda c, F, S: c.apps.status(F.web))
row("apps.pods", "apps", "GET", "/v3/apps/{id}/pods", "oFFo", f"{V3}:52", G_R, lambda c, F, S: c.apps.pods(F.web))
row("apps.metrics", "apps", "GET", "/v3/apps/{id}/metrics", "oFFo", f"{V3}:52", G_R, lambda c, F, S: c.apps.metrics(F.web))
row("apps.history", "apps", "GET", "/v3/apps/{id}/history", "oFFo", f"{V3}:52", G_R, lambda c, F, S: c.apps.history(F.web))
row("apps.sources", "apps", "GET", "/v3/apps/{id}/sources", "oFFo", f"{V3}:52", G_R, lambda c, F, S: c.apps.sources(F.web))
row("apps.logs", "apps", "GET", "/v3/apps/{id}/logs", "oFFo", f"{V3}:52", G_R, lambda c, F, S: _logs(lambda: c.apps.logs(F.web, tail=5)))
row("apps.stop", "apps", "POST", "/v3/apps/{id}:stop", "FFFo", f"{V3}:53 (admin)", G_ADMIN, lambda c, F, S: c.apps.stop(F.web))
row("apps.start", "apps", "POST", "/v3/apps/{id}:start", "FFFo", f"{V3}:53 (admin)", G_ADMIN, lambda c, F, S: c.apps.start(F.web), after=after_start)
row("apps.restart", "apps", "POST", "/v3/apps/{id}:restart", "FFFo", f"{V3}:53 (admin)", G_ADMIN, lambda c, F, S: c.apps.restart(F.web), after=wait_ready)
row("apps.rollback", "apps", "POST", "/v3/apps/{id}:rollback", "FFFo", f"{V3}:53 (admin)", G_ADMIN, lambda c, F, S: c.apps.rollback(F.web, F.rev1), after=wait_ready)
row("apps.metrics_push", "apps", "POST", "/v3/apps/{id}/metrics", "FFFo", f"{V2}:779 (A)", G_ADMIN,
    lambda c, F, S: c.apps.metrics_push(F.scaler, "queue_depth", 1.5))
row("apps.set_max_runtime", "apps", "POST", "/v3/apps/{id}:set-max-runtime", "FFFo", f"{V3}:53 (admin)", G_ADMIN, lambda c, F, S: c.apps.set_max_runtime(F.web, "3h"))
row("apps.remove", "apps", "DELETE", "/v3/apps/{id}", "FFFo", f"{V3}:54 (admin)", G_ADMIN, lambda c, F, S: c.apps.remove(F.rmapp), last=1)
# jobs and runs
row("jobs.list", "jobs", "GET", "/v3/jobs", "oFFo", f"{V3}:55", G_R, lambda c, F, S: c.jobs.list())
row("jobs.get[job]", "jobs", "GET", "/v3/jobs/{id}", "oFoo", f"{V3}:55 (deploy keys can get their job)", f"{G_R}; {G_DEPLOYKEY}", lambda c, F, S: c.jobs.get(F.job))
row("jobs.run", "jobs", "POST", "/v3/jobs/{id}/runs", "FFFo", f"{V3}:56 (admin)", G_ADMIN, lambda c, F, S: c.jobs.run(F.job))
row("jobs.pause", "jobs", "POST", "/v3/jobs/{id}:pause", "FFFo", f"{V3}:56 (admin)", G_ADMIN, lambda c, F, S: c.jobs.pause(F.job))
row("jobs.resume", "jobs", "POST", "/v3/jobs/{id}:resume", "FFFo", f"{V3}:56 (admin)", G_ADMIN, lambda c, F, S: c.jobs.resume(F.job))
row("jobs.remove", "jobs", "DELETE", "/v3/jobs/{id}", "FFFo", f"{V3}:56 (admin)", G_ADMIN, lambda c, F, S: c.jobs.remove(F.jobrm), last=1)
row("jobs.runs.list", "runs", "GET", "/v3/runs", "oFFo", f"{V3}:57 (read)", G_R, lambda c, F, S: c.jobs.runs.list(F.job))
row("jobs.runs.get", "runs", "GET", "/v3/runs/{id}", "oFFo", f"{V3}:57", G_R, lambda c, F, S: c.jobs.runs.get(F.run_done))
row("jobs.runs.logs", "runs", "GET", "/v3/runs/{id}/logs", "oFFo", f"{V3}:57", G_R, lambda c, F, S: _logs(lambda: c.jobs.runs.logs(F.run_done, tail=5)))
row("jobs.runs.wait", "runs", "GET", "/v3/runs/{id}", "oFFo", f"{V3}:57 (polls GET /v3/runs/{{id}})", G_R, lambda c, F, S: c.jobs.runs.wait(F.run_done, timeout="30s"))
row("jobs.runs.cancel", "runs", "POST", "/v3/runs/{id}:cancel", "FFFo", f"{V3}:58 (admin)", G_ADMIN, lambda c, F, S: c.jobs.runs.cancel(F.run_long))
# machines
row("machines.list", "machines", "GET", "/v3/machines", "ooFo", f"{V3}:64 (read or infrastructure)", G_RI, lambda c, F, S: c.machines.list())
row("machines.get", "machines", "GET", "/v3/machines/{id}", "ooFo", f"{V3}:64", G_RI, lambda c, F, S: c.machines.get(F.m_ctl))
row("machines.metrics", "machines", "GET", "/v3/machines/{id}/metrics", "ooFo", f"{V3}:64", G_RI, lambda c, F, S: c.machines.metrics(F.m_ctl))
row("machines.pods", "machines", "GET", "/v3/machines/{id}/pods", "ooFo", f"{V3}:64", G_RI, lambda c, F, S: c.machines.pods(F.m_ctl))
row("machines.drain_status", "machines", "GET", "/v3/machines/{id}/drain", "ooFo", f"{V3}:64", G_RI, lambda c, F, S: c.machines.drain_status(F.m_ctl))
row("machines.invite[worker]", "machines", "POST", "/v3/machines:invite", "FoFo", f"{V3}:63 (infrastructure may invite workers)", G_INVITE,
    lambda c, F, S: c.machines.invite(role="worker", expires_in="10m"))
row("machines.invite[controller]", "machines", "POST", "/v3/machines:invite", "FFFo", f"{V3}:63; {V2}:162 (no controller invites)", G_INVITE,
    lambda c, F, S: c.machines.invite(role="controller", expires_in="10m"))
row("machines.label", "machines", "POST", "/v3/machines/{id}:label", "FFFo", f"{V2}:162 (nothing else); {V2}:803 (A)", G_ADMIN,
    lambda c, F, S: c.machines.label(F.m_ctl, {"pysec010-label": S}))
row("machines.drain[controller]", "machines", "POST", "/v3/machines/{id}:drain", "FFF-", f"{V3}:65 (infrastructure for workers); {V2}:162 (no voter removal)", G_DRAIN,
    lambda c, F, S: c.machines.drain(F.m_voter, timeout="60s"), last=2)
row("machines.remove[controller]", "machines", "DELETE", "/v3/machines/{id}", "FFF-", f"{V3}:65; {V2}:162 (no voter removal)", G_MDEL,
    lambda c, F, S: c.machines.remove(F.m_voter), last=2)
row("machines.drain[worker]", "machines", "POST", "/v3/machines/{id}:drain", "FoFo", f"{V3}:65 (infrastructure for workers)", G_DRAIN,
    lambda c, F, S: c.machines.drain(F.worker[S], timeout="5m"), last=2)
row("machines.remove[worker]", "machines", "DELETE", "/v3/machines/{id}", "FoFo", f"{V3}:65", G_MDEL,
    lambda c, F, S: c.machines.remove(F.worker[S]), last=2)
# volumes
row("volumes.list", "volumes", "GET", "/v3/volumes", "ooFo", f"{V3}:59 (read or infrastructure)", G_RI, lambda c, F, S: c.volumes.list())
row("volumes.get", "volumes", "GET", "/v3/volumes/{id}", "ooFo", f"{V3}:59 (the record's volumes.status; README: RES-018 reading)", G_RI,
    lambda c, F, S: c.volumes.get(F.req["a"][1]))
row("volumes.remove", "volumes", "DELETE", "/v3/volumes/{id}", "FFFo", f"{V3}:60 (admin)", G_ADMIN, call_volumes_remove, last=1)
row("volumes.done", "volumes", "POST", "/v3/volumes/{id}:done", "FoFo", f"{V3}:61 (infrastructure)", G_VOL,
    lambda c, F, S: c.volumes.done(_req(F, S, 0), external_id=f"pysec010-{S}", nfs=f"{F.SUBNET}.40:/pysec010-{S}"), last=3)
row("volumes.failed", "volumes", "POST", "/v3/volumes/{id}:failed", "FoFo", f"{V3}:61 (infrastructure)", G_VOL,
    lambda c, F, S: c.volumes.failed(_req(F, S, 1), "pysec010: provider answer, no capacity"), last=3)
# secrets
row("secrets.list", "secrets", "GET", "/v3/secrets", "oFFo", f"{V2}:162 (no secrets), {V2}:930 (R); {V3}:95", G_R, lambda c, F, S: c.secrets.list())
row("secrets.get", "secrets", "GET", "/v3/secrets/{id}", "oFFo", f"{V2}:162, {V2}:931 (R)", G_R, lambda c, F, S: c.secrets.get(F.s1))
row("secrets.set", "secrets", "PUT", "/v3/secrets/{id}", "FFFo", f"{V2}:932 (A); {V3}:95", G_ADMIN, lambda c, F, S: c.secrets.set(F.s1, f"value-{S}"))
row("secrets.remove", "secrets", "DELETE", "/v3/secrets/{id}", "FFFo", f"{V2}:934 (A)", G_ADMIN, lambda c, F, S: c.secrets.remove(F.s2), last=1)
# tokens
row("tokens.list", "tokens", "GET", "/v3/tokens", "FFFo", f"{V3}:46 (token inventory requires admin); {V2}:161", G_ADMIN_GET, lambda c, F, S: c.tokens.list())
row("tokens.create", "tokens", "POST", "/v3/tokens", "FFFo", f"{V3}:62 (admin)", G_ADMIN, lambda c, F, S: c.tokens.create(scope="read", expires_in="1h"))
row("tokens.revoke", "tokens", "DELETE", "/v3/tokens/{id}", "FFFo", f"{V2}:909 (A)", G_ADMIN, lambda c, F, S: c.tokens.revoke(F.victim), last=1)
# usage, prices
row("usage.query", "usage", "GET", "/v3/usage", "oFFo", f"{V3}:46 (usage queries), {V2}:986", G_R,
    lambda c, F, S: c.usage.query(F.today - F.day, F.today + F.day))
row("usage.costs", "usage", "POST", "/v3/usage:costs", "oFFo", f"{V2}:161 (plus POST usage:costs, a read), {V2}:987", G_COSTS,
    lambda c, F, S: c.usage.costs(F.today - F.day, F.today + F.day))
row("prices.get", "prices", "GET", "/v3/prices", "oFFo", f"{V2}:988 (R)", G_R, lambda c, F, S: c.prices.get())
row("prices.remove", "prices", "DELETE", "/v3/prices", "FFFo", f"{V2}:990 (A)", G_ADMIN, lambda c, F, S: c.prices.remove(), last=1)
# webhooks
row("webhooks.list", "webhooks", "GET", "/v3/webhooks", "oFFo", f"{V2}:975 (R)", G_R, lambda c, F, S: c.webhooks.list())
row("webhooks.get", "webhooks", "GET", "/v3/webhooks/{id}", "oFFo", f"{V2}:976 (R)", G_R, lambda c, F, S: c.webhooks.get(F.hook))
row("webhooks.deliveries", "webhooks", "GET", "/v3/webhooks/{id}/deliveries", "oFFo", f"{V2}:980 (R)", G_R, lambda c, F, S: c.webhooks.deliveries(F.hook, limit=10))
row("webhooks.test", "webhooks", "POST", "/v3/webhooks/{id}:test", "FFFo", f"{V2}:979 (A)", G_ADMIN, lambda c, F, S: c.webhooks.test(F.hook))
row("webhooks.remove", "webhooks", "DELETE", "/v3/webhooks/{id}", "FFFo", f"{V2}:978 (A)", G_ADMIN, lambda c, F, S: c.webhooks.remove(F.hook), last=1)
# certificates
row("certificates.list", "certificates", "GET", "/v3/certificates", "oFFo", f"{V3}:69, :176 (deploy keys, infrastructure keys and join tokens get 403 on all four)", G_R,
    lambda c, F, S: c.certificates.list())
row("certificates.get", "certificates", "GET", "/v3/certificates/{id}", "oFFo", f"{V3}:70", G_R, lambda c, F, S: c.certificates.get(F.cert_id))
row("certificates.add", "certificates", "POST", "/v3/certificates", "FFFo", f"{V3}:68 (admin)", G_ADMIN, lambda c, F, S: c.certificates.add(*F.certB))
row("certificates.remove", "certificates", "DELETE", "/v3/certificates/{id}", "FFFo", f"{V3}:71 (admin)", G_ADMIN, lambda c, F, S: c.certificates.remove(F.cert_id), last=1)
# machine scale
row("machine_scale.get", "machine scale", "GET", "/v3/machine-scale", "ooFo", f"{V3}:66 (read or infrastructure)", G_RI, lambda c, F, S: c.machine_scale.get())
row("machine_scale.remove", "machine scale", "DELETE", "/v3/machine-scale", "FFFo", f"{V3}:67 (admin)", G_ADMIN, lambda c, F, S: c.machine_scale.remove(), last=1)

# the first call of each key: a call that the key may make, so that the SDK's one handshake request (GET /v3/info)
# is not counted against the first refused call
WARM = {
    "read": ("cluster.status", lambda c, F: c.status()),
    "infrastructure": ("cluster.status", lambda c, F: c.status()),
    "deploy": ("apps.get[web]", lambda c, F: c.apps.get(F.web)),
    "admin": ("cluster.status", lambda c, F: c.status()),
}


def methods() -> set[str]:
    """The SDK methods the rows call (the part before the bracket)."""
    out = set()
    for r in ROWS:
        out.add(r.id.split("[")[0])
    return out


def counts() -> dict:
    out = {}
    for s in SCOPES:
        out[s] = {"o": sum(1 for r in ROWS if r.expect(s) == "o"), "F": sum(1 for r in ROWS if r.expect(s) == "F"),
                  "-": sum(1 for r in ROWS if r.expect(s) == "-")}
    return out


def markdown() -> str:
    lines = ["| # | Call | Request | R | I | D | A | Order | Documents | Gate in the daemon |", "|---|---|---|---|---|---|---|---|---|---|"]
    for n, r in enumerate(ROWS, 1):
        order = {0: "", 1: "last (removal)", 2: "last (spare worker)", 3: "last (volume answer)"}[r.last]
        lines.append(f"| {n} | `{r.id}` | `{r.method} {r.path}` | {r.exp[0]} | {r.exp[1]} | {r.exp[2]} | {r.exp[3]} | {order} | {r.doc} | {r.source} |")
    c = counts()
    lines.append("")
    lines.append(f"{len(ROWS)} rows, {len(methods())} SDK methods. Per key: " + "; ".join(
        f"{s}: {c[s]['o']} permitted, {c[s]['F']} refused" + (f", {c[s]['-']} not run" if c[s]['-'] else "") for s in SCOPES) + ".")
    lines.append("")
    lines.append("o = succeeds; F = exactly ForbiddenError, code forbidden, status 403, a request id, 1 request; - = not run.")
    lines.append("Gate names are lines of `daemon/src/api/v2/mod.rs` (and `scope.rs`, `v3.rs`, `state/batch.rs`) at commit `99c364ed`.")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    print(markdown(), end="")
