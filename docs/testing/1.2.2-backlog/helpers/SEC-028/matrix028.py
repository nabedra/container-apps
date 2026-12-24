#!/usr/bin/env python3
"""SEC-028 (copied from SEC-202, same route table): the route table. One row per route, method and (for the actions) verb; a row says what each key must get.

    python3 matrix202.py        prints the table as markdown (expectations-matrix.md is this output)

Keys (columns): read, infrastructure, deploy, admin, and the two join tokens, each as the value an operator holds
(``ncaj_...``, "value") and as the bearer inside it (what a joining daemon sends, "inner"), and no key.

Letters of the four scope columns ``exp`` (read, infrastructure, deploy, admin):
    o   the call succeeds (2xx) with valid arguments and an existing target
    F   403, code ``forbidden``, a request id, a body that is exactly the error envelope (no resource data)
    -   not run (the admin key would drain or remove a voter)
The join tokens and no key do not depend on the row: value -> F; inner -> 401 ``unauthenticated`` or 403 (refused, see
expectations.md); no key -> 401 ``unauthenticated``.

The letters are written from docs/api/v3.md "Routes and authorization" (lines 52-73, 176) and, where that table is silent,
docs/api/v2.md section 4 and 11, exactly as for PYSEC-010 (helpers/PYSEC-010/expectations-matrix.md, which this file
extends from the SDK's calls to the routes, drops the price and usage rows, and adds the events stream, the backup download
and the restore authority). Nothing is read from the daemon's gate for the letters; the gate is quoted only as the "source".

Left out on purpose (release 1.2.3 replaces them): GET /v3/usage, POST /v3/usage:costs, GET and DELETE /v3/prices and the
``prices`` kind of POST /v3/deploy.
"""

from __future__ import annotations

from dataclasses import dataclass

SCOPES = ("read", "infrastructure", "deploy", "admin")


@dataclass
class Row:
    id: str
    method: str
    path: str            # template; {a} etc. name fixtures (see check.py, Fixtures.path)
    exp: str             # four letters: read, infrastructure, deploy, admin
    body: str | None     # key into Fixtures.bodies, or None
    write: bool          # a write route of the admin API
    order: int = 0       # admin order: 0 free, 1 removal, 2 machine victim, 3 volume answer, 9 lifecycle sequence step
    seq: int = 0         # position inside the lifecycle sequence
    doc: str = ""
    gate: str = ""
    stream: bool = False

    def letter(self, scope: str) -> str:
        return self.exp[SCOPES.index(scope)]


ROWS: list[Row] = []
V3 = "v3.md"
V2 = "v2.md"


def row(id, method, path, exp, body=None, write=False, order=0, seq=0, doc="", gate="", stream=False):
    assert len(exp) == 4 and set(exp) <= set("oF-"), exp
    ROWS.append(Row(id, method, path, exp, body, write, order, seq, doc, gate, stream))


# ---- reads ------------------------------------------------------------------------------------------------------------
row("info", "GET", "/v3/info", "oooo", doc=f"{V3}:52 (D: PYSEC-010 E6), {V3}:95", gate="mod.rs RI; v3.rs D")
row("cluster.status", "GET", "/v3/cluster/status", "ooFo", doc=f"{V2}:162, :756 (R I)", gate="RI")
row("cluster.resources", "GET", "/v3/cluster/resources", "ooFo", doc=f"{V2}:162, :757 (R I)", gate="RI")
row("cluster.metrics", "GET", "/v3/cluster/metrics", "oFFo", doc=f"{V3}:46 (read keys: ordinary reads), {V2}:758 (R)", gate="R")
row("events", "GET", "/v3/events?limit=5", "oFFo", doc=f"{V2}:162 (infrastructure: no events), :761 (R)", gate="R")
row("events.follow", "GET", "/v3/events?follow=true", "oFFo", doc=f"{V2}:761 (R)", gate="R", stream=True)
row("backup", "GET", "/v3/backup", "FFFo", doc=f"{V3}:46 (backup requires admin)", gate="A")
row("restore-authority", "GET", "/v3/restore-authority", "FFFo", doc=f"{V3}:46 (restore authority requires admin)", gate="A")
row("deployments.get", "GET", "/v3/deployments/{dep}", "oFoo", doc=f"{V3}:51 (deploy keys limited to the authorized batch)", gate="R; v3.rs D")
row("apps.list", "GET", "/v3/apps", "oFFo", doc=f"{V3}:52", gate="R")
row("apps.get", "GET", "/v3/apps/{a}", "oFoo", doc=f"{V3}:52 (deploy keys can get their app)", gate="R; v3.rs D")
row("apps.status", "GET", "/v3/apps/{a}/status", "oFoo", doc=f"{V3}:52 (and status)", gate="R; v3.rs D")
row("apps.pods", "GET", "/v3/apps/{a}/pods", "oFFo", doc=f"{V3}:52", gate="R")
row("apps.logs", "GET", "/v3/apps/{a}/logs?tail=5", "oFFo", doc=f"{V3}:52 (pod logs)", gate="R")
row("apps.metrics", "GET", "/v3/apps/{a}/metrics", "oFFo", doc=f"{V3}:52", gate="R")
row("apps.history", "GET", "/v3/apps/{a}/history", "oFFo", doc=f"{V3}:52", gate="R")
row("apps.sources", "GET", "/v3/apps/{a}/sources", "oFFo", doc=f"{V3}:52", gate="R")
row("machines.list", "GET", "/v3/machines", "ooFo", doc=f"{V3}:64 (read or infrastructure)", gate="RI")
row("machines.get", "GET", "/v3/machines/{m_ctl}", "ooFo", doc=f"{V3}:64", gate="RI")
row("machines.metrics", "GET", "/v3/machines/{m_ctl}/metrics", "ooFo", doc=f"{V3}:64", gate="RI")
row("machines.pods", "GET", "/v3/machines/{m_ctl}/pods", "ooFo", doc=f"{V3}:64", gate="RI")
row("machines.drain-status", "GET", "/v3/machines/{m_ctl}/drain", "ooFo", doc=f"{V3}:64", gate="RI")
row("volumes.list", "GET", "/v3/volumes", "ooFo", doc=f"{V3}:59 (read or infrastructure)", gate="RI")
row("volumes.get", "GET", "/v3/volumes/{vol_get}", "ooFo", doc=f"{V3}:59", gate="RI")
row("secrets.list", "GET", "/v3/secrets", "oFFo", doc=f"{V2}:162 (no secrets), :930 (R)", gate="R")
row("secrets.get", "GET", "/v3/secrets/{s1}", "oFFo", doc=f"{V2}:162, :931 (R)", gate="R")
row("tokens.list", "GET", "/v3/tokens", "FFFo", doc=f"{V3}:46 (token inventory requires admin)", gate="A")
row("certificates.list", "GET", "/v3/certificates", "oFFo", doc=f"{V3}:69, :176", gate="R")
row("certificates.get", "GET", "/v3/certificates/{cert}", "oFFo", doc=f"{V3}:70, :176", gate="R")
row("jobs.list", "GET", "/v3/jobs", "oFFo", doc=f"{V3}:55", gate="R")
row("jobs.get", "GET", "/v3/jobs/{j}", "oFoo", doc=f"{V3}:55 (deploy keys can get their job)", gate="R; v3.rs D")
row("runs.list", "GET", "/v3/runs", "oFFo", doc=f"{V3}:57 (read)", gate="R")
row("runs.get", "GET", "/v3/runs/{run_done}", "oFFo", doc=f"{V3}:57", gate="R")
row("runs.logs", "GET", "/v3/runs/{run_done}/logs", "oFFo", doc=f"{V3}:57", gate="R")
row("webhooks.list", "GET", "/v3/webhooks", "oFFo", doc=f"{V2}:975 (R)", gate="R")
row("webhooks.get", "GET", "/v3/webhooks/{h}", "oFFo", doc=f"{V2}:976 (R)", gate="R")
row("webhooks.deliveries", "GET", "/v3/webhooks/{h}/deliveries", "oFFo", doc=f"{V2}:980 (R)", gate="R")
row("machine-scale.get", "GET", "/v3/machine-scale", "ooFo", doc=f"{V3}:66 (read or infrastructure)", gate="RI")

# ---- writes -----------------------------------------------------------------------------------------------------------
W = dict(write=True)
row("deploy[app env]", "POST", "/v3/deploy", "FFoo", "deploy_env", doc=f"{V3}:50, :73 (code and literal environment)", gate="A; v3.rs D", **W)
row("deploy[app dry_run]", "POST", "/v3/deploy", "FFoo", "deploy_dry", doc=f"{V3}:50 (deploy and preview)", gate="A; v3.rs D", **W)
row("deploy[job env]", "POST", "/v3/deploy", "FFoo", "deploy_job", doc=f"{V3}:73 (workloads such as job/report)", gate="A; v3.rs D", **W)
row("deploy[webhook]", "POST", "/v3/deploy", "FFFo", "deploy_webhook", doc=f"{V3}:73 (workloads only)", gate="A; v3.rs D", **W)
row("deploy[machine_scale]", "POST", "/v3/deploy", "FFFo", "deploy_scale", doc=f"{V3}:73 (existing allowed ordinary workloads only)", gate="A; v3.rs D", **W)
row("deploy[app outside the grant]", "POST", "/v3/deploy", "FFFo", "deploy_outside", doc=f"{V3}:50, :73", gate="A; v3.rs D", **W)
row("deploy[new app]", "POST", "/v3/deploy", "FFFo", "deploy_new", doc=f"{V3}:50 (existing allowed workloads only)", gate="A; v3.rs D", **W)
row("apps.stop", "POST", "/v3/apps/{a}:stop", "FFFo", doc=f"{V3}:53 (admin)", gate="A", order=9, seq=1, **W)
row("apps.start", "POST", "/v3/apps/{a}:start", "FFFo", doc=f"{V3}:53 (admin)", gate="A", order=9, seq=2, **W)
row("apps.restart", "POST", "/v3/apps/{a}:restart", "FFFo", doc=f"{V3}:53 (admin)", gate="A", order=9, seq=3, **W)
row("apps.rollback", "POST", "/v3/apps/{a}:rollback", "FFFo", "rollback", doc=f"{V3}:53 (admin)", gate="A", order=9, seq=4, **W)
row("apps.set-max-runtime", "POST", "/v3/apps/{a}:set-max-runtime", "FFFo", "max_runtime", doc=f"{V3}:53 (admin)", gate="A", order=9, seq=5, **W)
row("apps.metrics-push", "POST", "/v3/apps/{a}/metrics", "FFFo", "metric", doc=f"{V2}:779 (A)", gate="A", **W)
row("apps.remove", "DELETE", "/v3/apps/{rm}", "FFFo", doc=f"{V3}:54 (admin)", gate="A", order=1, **W)
row("machines.invite[worker]", "POST", "/v3/machines:invite", "FoFo", "invite_worker", doc=f"{V3}:63 (infrastructure may invite workers)", gate="I A; worker only", **W)
row("machines.invite[controller]", "POST", "/v3/machines:invite", "FFFo", "invite_controller", doc=f"{V3}:63; {V2}:162", gate="I A; worker only", **W)
row("machines.label", "POST", "/v3/machines/{m_ctl}:label", "FFFo", "label", doc=f"{V2}:162 (nothing else), :803 (A)", gate="A", **W)
row("machines.drain[controller]", "POST", "/v3/machines/{m_ctl}:drain", "FFF-", "drain", doc=f"{V3}:65; {V2}:162 (no voter removal)", gate="I A; worker only", order=2, **W)
row("machines.remove[controller]", "DELETE", "/v3/machines/{m_ctl}", "FFF-", doc=f"{V3}:65; {V2}:162", gate="I A; worker only", order=2, **W)
row("machines.drain[worker]", "POST", "/v3/machines/{victim}:drain", "FoFo", "drain", doc=f"{V3}:65 (infrastructure for workers)", gate="I A", order=2, seq=1, **W)
row("machines.remove[worker]", "DELETE", "/v3/machines/{victim}", "FoFo", doc=f"{V3}:65", gate="I A", order=2, seq=2, **W)
row("volumes.done", "POST", "/v3/volumes/{req1}:done", "FoFo", "vol_done", doc=f"{V3}:61 (infrastructure)", gate="I A", order=3, **W)
row("volumes.failed", "POST", "/v3/volumes/{req2}:failed", "FoFo", "vol_failed", doc=f"{V3}:61 (infrastructure)", gate="I A", order=3, **W)
row("volumes.remove", "DELETE", "/v3/volumes/{retained}", "FFFo", doc=f"{V3}:60 (admin)", gate="A", order=1, **W)
row("tokens.create", "POST", "/v3/tokens", "FFFo", "token_create", doc=f"{V3}:62 (admin)", gate="A", **W)
row("tokens.confirm", "POST", "/v3/tokens/{tok_pending}:confirm", "FFFo", doc=f"{V3}:62 (admin)", gate="TokenCreator", **W)
row("tokens.revoke", "DELETE", "/v3/tokens/{tok_victim}", "FFFo", doc=f"{V2}:909 (A)", gate="A", order=1, **W)
row("secrets.put", "PUT", "/v3/secrets/{s1}", "FFFo", "secret_put", doc=f"{V2}:932 (A)", gate="A", **W)
row("secrets.remove", "DELETE", "/v3/secrets/{s2}", "FFFo", doc=f"{V2}:934 (A)", gate="A", order=1, **W)
row("certificates.add", "POST", "/v3/certificates", "FFFo", "cert_add", doc=f"{V3}:68 (admin)", gate="A", **W)
row("certificates.remove", "DELETE", "/v3/certificates/{cert}", "FFFo", doc=f"{V3}:71 (admin)", gate="A", order=1, **W)
row("jobs.run", "POST", "/v3/jobs/{j}/runs", "FFFo", doc=f"{V3}:56 (admin)", gate="A", **W)
row("jobs.pause", "POST", "/v3/jobs/{j}:pause", "FFFo", doc=f"{V3}:56 (admin)", gate="A", order=8, seq=1, **W)
row("jobs.resume", "POST", "/v3/jobs/{j}:resume", "FFFo", doc=f"{V3}:56 (admin)", gate="A", order=8, seq=2, **W)
row("jobs.remove", "DELETE", "/v3/jobs/{jr}", "FFFo", doc=f"{V3}:56 (admin)", gate="A", order=1, **W)
row("runs.cancel", "POST", "/v3/runs/{run_long}:cancel", "FFFo", doc=f"{V3}:58 (admin)", gate="A", **W)
row("webhooks.test", "POST", "/v3/webhooks/{h}:test", "FFFo", doc=f"{V2}:979 (A)", gate="A", **W)
row("webhooks.remove", "DELETE", "/v3/webhooks/{h}", "FFFo", doc=f"{V2}:978 (A)", gate="A", order=1, **W)
row("machine-scale.remove", "DELETE", "/v3/machine-scale", "FFFo", doc=f"{V3}:67 (admin)", gate="A", order=1, **W)


def _shape(r: Row) -> str:
    import re
    return f"{r.method} " + re.sub(r"\{[^}]+\}", "{}", r.path.split("?")[0])


def write_pairs() -> list[str]:
    return sorted({_shape(r) for r in ROWS if r.write})


def read_routes() -> list[str]:
    return sorted({_shape(r) for r in ROWS if not r.write and r.exp[0] == "o"})


def markdown() -> str:
    lines = ["| # | Row | Request | R | I | D | A | Admin order | Documents | Gate |", "|---|---|---|---|---|---|---|---|---|---|"]
    for n, r in enumerate(ROWS, 1):
        order = {0: "", 1: "last (removal)", 2: "victim machine", 3: "volume answer", 8: "jobs sequence", 9: "app lifecycle sequence"}[r.order]
        lines.append(f"| {n} | `{r.id}` | `{r.method} {r.path}` | {r.exp[0]} | {r.exp[1]} | {r.exp[2]} | {r.exp[3]} | {order} | {r.doc} | {r.gate} |")
    lines.append("")
    w = [r for r in ROWS if r.write]
    lines.append(f"{len(ROWS)} rows: {len(w)} write rows over {len(write_pairs())} distinct write route-and-method pairs "
                 f"(a verb counts as its own pair), {len(ROWS) - len(w)} read rows over {len(read_routes())} distinct read routes "
                 f"that the read key may call.")
    for s in SCOPES:
        lines.append(f"- {s}: permitted {sum(1 for r in ROWS if r.letter(s) == 'o')}, refused {sum(1 for r in ROWS if r.letter(s) == 'F')}"
                     f", not run {sum(1 for r in ROWS if r.letter(s) == '-')}")
    lines.append("")
    lines.append("o = 2xx; F = 403 `forbidden`, error envelope only; - = not run. Join tokens (value form): F on every row; inner bearer: "
                 "401 or 403; no key: 401.")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    print(markdown(), end="")
