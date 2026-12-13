"""The v3 route table of VDEP-005, its scope oracle, and its coverage check against the daemon's router.

`ENTRIES` holds one entry for every (method, route template, action verb) of the daemon's v3 router
(`daemon/src/api/v2/mod.rs`), the allowed roles written down from the frozen "Authorization oracle"
table of `docs/testing/1.2.0/LAUNCH.md` (not read from the daemon's gate), and for each entry the
equivalent HTTP request, SDK call and CLI command.  `router_surface()` reads the router source (read
only) and `coverage()` fails when the router has a method, route or verb that the table lacks, or the
table has one the router lacks.
"""

from dataclasses import dataclass
from datetime import date
from pathlib import Path
import re
from uuid import uuid4

ROLES = ("admin", "read", "deploy", "infrastructure", "join-worker", "join-controller")
A, R, D, I = "admin", "read", "deploy", "infrastructure"
NOBODY = frozenset()
ADMIN = frozenset({A})
AR = frozenset({A, R})
ARI = frozenset({A, R, I})
AI = frozenset({A, I})
ARD = frozenset({A, R, D})
AD = frozenset({A, D})
ALLOWED_INFO = frozenset({A, R, D, I})

ROOT = Path(__file__).resolve().parents[7]
ROUTER = ROOT / "daemon" / "src" / "api" / "v2" / "mod.rs"
START, END = date(2026, 12, 1), date(2026, 12, 12)


@dataclass
class Targets:
    """The ids a request names. `real` ones exist in the fixture; `ghost` ones do not."""

    app: str
    job: str
    run: str
    webhook: str
    secret: str
    registry: str
    machine: str
    volume: str
    token: str
    deployment: str
    # objects for the SDK and for deploy bodies
    app_obj: object = None
    job_obj: object = None
    batch: dict = None


def ghost_targets(prefix="ghost"):
    return Targets(app=f"{prefix}-app", job=f"{prefix}-job", run=f"{prefix}-run", webhook=f"{prefix}-hook",
                   secret=f"{prefix}-secret", registry=f"{prefix}.test", machine="0000000000000099",
                   volume=f"{prefix}-vol", token=f"{prefix}-token", deployment="d-999999")


@dataclass
class Entry:
    method: str
    template: str            # as in the router, with {} for every path parameter
    verb: str | None         # action verb of POST {item}:{verb}
    allowed: frozenset
    path: object             # t -> path under /v3/
    body: object = None      # t -> JSON body
    ok: tuple = (200,)       # statuses of an allowed caller (real target for reads, ghost target for writes)
    mutating: bool = False   # allowed callers use the ghost target so that no state changes
    loop_allowed: bool = True  # False: an allowed caller cannot be exercised without changing state
    noop_body: object = None   # t -> body an allowed caller sends so that the request changes nothing
    ui_allowed: bool = None    # False: no SDK or CLI call of an allowed caller leaves state unchanged
    sdk: object = None       # (cluster, t) -> result
    cli: object = None       # t -> (argv, stdin or None)
    local: bool = False      # served on the Unix socket only
    note: str = ""

    def __post_init__(self):
        if self.ui_allowed is None:
            self.ui_allowed = self.loop_allowed

    @property
    def key(self):
        return f"{self.method} {self.template}" + (f":{self.verb}" if self.verb else "")


def _entry(method, template, allowed, path, body=None, *, verb=None, **fields):
    return Entry(method, template, verb, frozenset(allowed), path, body, **fields)


def _usage_path(t):
    return f"usage?start={START}&end={END}"


def _costs_body(t):
    return {"start": str(START), "end": str(END)}


def _deploy_body(t, dry_run=True):
    return {"resources": [{"kind": "app", "spec": t.app_obj.to_dict()}], "dry_run": dry_run}


def _label_body(t):
    return {"labels": {"coordination": "isolated"}}


def _cli_stdin_batch(t):
    import json
    return json.dumps({"resources": [{"kind": "app", "spec": t.app_obj.to_dict()}]}).encode()


def build_entries():
    e = []
    add = e.append

    def C(fn, stdin=None):
        return lambda t: (fn(t), stdin(t) if callable(stdin) else stdin)

    # ---- cluster ----
    add(_entry("GET", "/v3/info", ALLOWED_INFO, lambda t: "info", note="handshake; no SDK or CLI command"))
    add(_entry("GET", "/v3/cluster/status", ARI, lambda t: "cluster/status", sdk=lambda c, t: c.status(),
               cli=C(lambda t: ["cluster", "status"])))
    add(_entry("GET", "/v3/cluster/resources", ARI, lambda t: "cluster/resources", sdk=lambda c, t: c.resources(),
               cli=C(lambda t: ["cluster", "resources"])))
    add(_entry("GET", "/v3/cluster/metrics", AR, lambda t: "cluster/metrics", sdk=lambda c, t: c.metrics()))
    add(_entry("POST", "/v3/deploy", AD, lambda t: "deploy", _deploy_body,
               sdk=lambda c, t: c.deploy(t.app_obj, dry_run=True),
               cli=C(lambda t: ["deploy", "-f", "/dev/stdin", "--dry-run"], _cli_stdin_batch),
               note="preview of an allowed existing workload; commits are in the deploy-key refusal list"))
    add(_entry("GET", "/v3/deployments/{}", ARD, lambda t: f"deployments/{t.deployment}",
               note="SDK reads it through Deployment.wait_ready (deploy-key flows); no CLI command"))
    add(_entry("GET", "/v3/events", AR, lambda t: "events?limit=1", cli=C(lambda t: ["events", "--limit", "1"]),
               note="SDK reads it through Cluster.watch (a stream that does not end)"))
    add(_entry("GET", "/v3/backup", ADMIN, lambda t: "backup", cli=C(lambda t: ["cluster", "backup", "-o", f"backup-{uuid4().hex}.db"]),
               note="body is a database backup and is neither parsed nor kept"))
    add(_entry("GET", "/v3/restore-authority", ADMIN, lambda t: "restore-authority",
               cli=C(lambda t: ["cluster", "restore-authority", "-o", f"authority-{uuid4().hex}"]),
               note="body is restore authority and is neither parsed nor kept"))
    # ---- apps ----
    add(_entry("GET", "/v3/apps", AR, lambda t: "apps", sdk=lambda c, t: c.apps.list(), cli=C(lambda t: ["apps"])))
    add(_entry("GET", "/v3/apps/{}", ARD, lambda t: f"apps/{t.app}", sdk=lambda c, t: c.apps.get(t.app),
               cli=C(lambda t: ["app", "get", t.app])))
    add(_entry("GET", "/v3/apps/{}/status", ARD, lambda t: f"apps/{t.app}/status", sdk=lambda c, t: c.apps.status(t.app),
               cli=C(lambda t: ["app", "status", t.app])))
    add(_entry("GET", "/v3/apps/{}/metrics", AR, lambda t: f"apps/{t.app}/metrics", sdk=lambda c, t: c.apps.metrics(t.app)))
    add(_entry("GET", "/v3/apps/{}/pods", AR, lambda t: f"apps/{t.app}/pods", sdk=lambda c, t: c.apps.pods(t.app),
               cli=C(lambda t: ["app", "pods", t.app])))
    add(_entry("GET", "/v3/apps/{}/logs", AR, lambda t: f"apps/{t.app}/logs", sdk=lambda c, t: list(c.apps.logs(t.app)),
               cli=C(lambda t: ["app", "logs", t.app])))
    add(_entry("GET", "/v3/apps/{}/history", AR, lambda t: f"apps/{t.app}/history", sdk=lambda c, t: c.apps.history(t.app),
               cli=C(lambda t: ["app", "history", t.app])))
    add(_entry("GET", "/v3/apps/{}/sources", AR, lambda t: f"apps/{t.app}/sources", sdk=lambda c, t: c.apps.sources(t.app),
               cli=C(lambda t: ["app", "sources", t.app])))
    for verb, call, argv in (
        ("start", lambda c, t: c.apps.start(t.app), lambda t: ["app", "start", t.app]),
        ("stop", lambda c, t: c.apps.stop(t.app), lambda t: ["app", "stop", t.app]),
        ("restart", lambda c, t: c.apps.restart(t.app), lambda t: ["app", "restart", t.app]),
        ("rollback", lambda c, t: c.apps.rollback(t.app, 1), lambda t: ["app", "rollback", t.app, "1"]),
        ("set-max-runtime", lambda c, t: c.apps.set_max_runtime(t.app, "1m"),
         lambda t: ["app", "set-max-runtime", t.app, "1m"]),
    ):
        body = {"set-max-runtime": lambda t: {"max_runtime": 60000}, "rollback": lambda t: {"revision": 1}}.get(
            verb, lambda t: {})
        add(_entry("POST", "/v3/apps/{}", ADMIN, (lambda v: lambda t: f"apps/{t.app}:{v}")(verb), body, verb=verb,
                   ok=(404,), mutating=True, sdk=call, cli=C(argv)))
    add(_entry("DELETE", "/v3/apps/{}", ADMIN, lambda t: f"apps/{t.app}", ok=(200,), mutating=True,
               sdk=lambda c, t: c.apps.remove(t.app), cli=C(lambda t: ["app", "remove", t.app])))
    add(_entry("POST", "/v3/apps/{}/metrics", ADMIN, lambda t: f"apps/{t.app}/metrics",
               lambda t: {"name": "p005_probe", "value": 1.0}, ok=(404,), mutating=True,
               sdk=lambda c, t: c.apps.metrics_push(t.app, "p005_probe", 1.0)))
    # ---- machines ----
    add(_entry("GET", "/v3/machines", ARI, lambda t: "machines", sdk=lambda c, t: c.machines.list(),
               cli=C(lambda t: ["machines"])))
    add(_entry("GET", "/v3/machines/{}", ARI, lambda t: f"machines/{t.machine}", sdk=lambda c, t: c.machines.get(t.machine),
               cli=C(lambda t: ["machine", "get", t.machine])))
    add(_entry("GET", "/v3/machines/{}/metrics", ARI, lambda t: f"machines/{t.machine}/metrics",
               sdk=lambda c, t: c.machines.metrics(t.machine)))
    add(_entry("GET", "/v3/machines/{}/pods", ARI, lambda t: f"machines/{t.machine}/pods",
               sdk=lambda c, t: c.machines.pods(t.machine)))
    add(_entry("GET", "/v3/machines/{}/drain", ARI, lambda t: f"machines/{t.machine}/drain",
               sdk=lambda c, t: c.machines.drain_status(t.machine)))
    add(_entry("POST", "/v3/machines:invite", AI, lambda t: "machines:invite",
               lambda t: {"role": "worker", "expires_in": 600000}, ok=(400,), mutating=True, ui_allowed=False,
               noop_body=lambda t: {"role": "worker", "labels": {"bad key!": "x"}},
               sdk=lambda c, t: c.machines.invite(role="worker"), cli=C(lambda t: ["machine", "invite", "--role", "worker"]),
               note="allowed HTTP callers send an invalid label so that no token is issued; real invites are in the controls"))
    add(_entry("POST", "/v3/machines/{}", AI, lambda t: f"machines/{t.machine}:drain", lambda t: {}, verb="drain",
               ok=(404,), mutating=True, sdk=lambda c, t: c.machines.drain(t.machine, timeout="5s"),
               cli=C(lambda t: ["machine", "drain", t.machine])))
    add(_entry("POST", "/v3/machines/{}", ADMIN, lambda t: f"machines/{t.machine}:label", _label_body, verb="label",
               ok=(404,), mutating=True, sdk=lambda c, t: c.machines.label(t.machine, {"coordination": "isolated"}),
               cli=C(lambda t: ["machine", "label", t.machine, "coordination=isolated"])))
    add(_entry("DELETE", "/v3/machines/{}", AI, lambda t: f"machines/{t.machine}", ok=(200,), mutating=True,
               sdk=lambda c, t: c.machines.remove(t.machine), cli=C(lambda t: ["machine", "remove", t.machine])))
    # ---- volumes ----
    add(_entry("GET", "/v3/volumes", ARI, lambda t: "volumes", sdk=lambda c, t: c.volumes.list(), cli=C(lambda t: ["volumes"])))
    add(_entry("GET", "/v3/volumes/{}", ARI, lambda t: f"volumes/{t.volume}", sdk=lambda c, t: c.volumes.get(t.volume),
               cli=C(lambda t: ["volume", "get", t.volume])))
    add(_entry("POST", "/v3/volumes/{}", AI, lambda t: f"volumes/{t.volume}:done", lambda t: {}, verb="done", ok=(404,),
               mutating=True, sdk=lambda c, t: c.volumes.done(t.volume)))
    add(_entry("POST", "/v3/volumes/{}", AI, lambda t: f"volumes/{t.volume}:failed", lambda t: {"message": "probe"},
               verb="failed", ok=(404,), mutating=True, sdk=lambda c, t: c.volumes.failed(t.volume, "probe")))
    add(_entry("DELETE", "/v3/volumes/{}", ADMIN, lambda t: f"volumes/{t.volume}", ok=(404,), mutating=True,
               sdk=lambda c, t: c.volumes.remove(t.volume), cli=C(lambda t: ["volume", "remove", t.volume])))
    # ---- tokens ----
    add(_entry("GET", "/v3/tokens", ADMIN, lambda t: "tokens", sdk=lambda c, t: c.tokens.list(), cli=C(lambda t: ["token", "list"])))
    add(_entry("POST", "/v3/tokens", ADMIN, lambda t: "tokens", lambda t: {"scope": "read", "expires_in": 600000},
               ok=(400,), mutating=True, ui_allowed=False, noop_body=lambda t: {"scope": "deploy"},
               sdk=lambda c, t: c.tokens.create(scope="read", expires_in="10m"),
               cli=C(lambda t: ["token", "create", "--scope", "read"]),
               note="an allowed HTTP caller omits the deploy allowlist so that no key is minted; real keys are in the controls"))
    add(_entry("POST", "/v3/tokens/{}", AI, lambda t: f"tokens/{t.token}:confirm", lambda t: {}, verb="confirm", ok=(404,),
               mutating=True, note="SDK confirms inside tokens.create and machines.invite"))
    add(_entry("DELETE", "/v3/tokens/{}", ADMIN, lambda t: f"tokens/{t.token}", ok=(200,), mutating=True,
               sdk=lambda c, t: c.tokens.revoke(t.token), cli=C(lambda t: ["token", "revoke", t.token])))
    # ---- secrets, registries ----
    add(_entry("GET", "/v3/secrets", AR, lambda t: "secrets", sdk=lambda c, t: c.secrets.list(), cli=C(lambda t: ["secret", "list"])))
    add(_entry("GET", "/v3/secrets/{}", AR, lambda t: f"secrets/{t.secret}", sdk=lambda c, t: c.secrets.get(t.secret),
               cli=C(lambda t: ["secret", "get", t.secret])))
    add(_entry("PUT", "/v3/secrets/{}", ADMIN, lambda t: f"secrets/{t.secret}", lambda t: {"value": "probe-value"},
               mutating=True, loop_allowed=False, sdk=lambda c, t: c.secrets.set(t.secret, "probe-value"),
               cli=C(lambda t: ["secret", "set", t.secret, "--value-stdin"], lambda t: b"probe-value"),
               note="an allowed put writes a secret version, so admin is exercised in the controls"))
    add(_entry("DELETE", "/v3/secrets/{}", ADMIN, lambda t: f"secrets/{t.secret}", ok=(200,), mutating=True,
               sdk=lambda c, t: c.secrets.remove(t.secret), cli=C(lambda t: ["secret", "remove", t.secret])))
    add(_entry("GET", "/v3/registries", AR, lambda t: "registries", sdk=lambda c, t: c.registries.list(),
               cli=C(lambda t: ["registry", "list"])))
    add(_entry("GET", "/v3/registries/{}", AR, lambda t: f"registries/{t.registry}", sdk=lambda c, t: c.registries.get(t.registry),
               cli=C(lambda t: ["registry", "get", t.registry])))
    add(_entry("PUT", "/v3/registries/{}", ADMIN, lambda t: f"registries/{t.registry}",
               lambda t: {"username": "fixture", "password": "probe-password"}, mutating=True, loop_allowed=False,
               sdk=lambda c, t: c.registries.set(t.registry, username="fixture", password="probe-password"),
               cli=C(lambda t: ["registry", "set", t.registry, "--username", "fixture", "--password-stdin"], lambda t: b"probe-password"),
               note="an allowed put stores a login, so admin is exercised in the controls"))
    add(_entry("DELETE", "/v3/registries/{}", ADMIN, lambda t: f"registries/{t.registry}", ok=(200,), mutating=True,
               sdk=lambda c, t: c.registries.remove(t.registry), cli=C(lambda t: ["registry", "remove", t.registry])))
    add(_entry("POST", "/v3/registries/{}", ADMIN, lambda t: f"registries/{t.registry}:test", lambda t: {}, verb="test",
               ok=(404,), mutating=True, sdk=lambda c, t: c.registries.test(t.registry),
               cli=C(lambda t: ["registry", "test", t.registry])))
    # ---- jobs, runs ----
    add(_entry("GET", "/v3/jobs", AR, lambda t: "jobs", sdk=lambda c, t: c.jobs.list(), cli=C(lambda t: ["jobs"])))
    add(_entry("GET", "/v3/jobs/{}", ARD, lambda t: f"jobs/{t.job}", sdk=lambda c, t: c.jobs.get(t.job),
               cli=C(lambda t: ["job", "get", t.job])))
    add(_entry("POST", "/v3/jobs/{}", ADMIN, lambda t: f"jobs/{t.job}:pause", lambda t: {}, verb="pause", ok=(404,),
               mutating=True, sdk=lambda c, t: c.jobs.pause(t.job), cli=C(lambda t: ["job", "pause", t.job])))
    add(_entry("POST", "/v3/jobs/{}", ADMIN, lambda t: f"jobs/{t.job}:resume", lambda t: {}, verb="resume", ok=(404,),
               mutating=True, sdk=lambda c, t: c.jobs.resume(t.job), cli=C(lambda t: ["job", "resume", t.job])))
    add(_entry("POST", "/v3/jobs/{}/runs", ADMIN, lambda t: f"jobs/{t.job}/runs", lambda t: {}, ok=(404,), mutating=True,
               sdk=lambda c, t: c.jobs.run(t.job), cli=C(lambda t: ["job", "trigger", t.job])))
    add(_entry("DELETE", "/v3/jobs/{}", ADMIN, lambda t: f"jobs/{t.job}", ok=(200,), mutating=True,
               sdk=lambda c, t: c.jobs.remove(t.job), cli=C(lambda t: ["job", "remove", t.job])))
    add(_entry("GET", "/v3/runs", AR, lambda t: "runs", sdk=lambda c, t: c.jobs.runs.list(), cli=C(lambda t: ["job", "runs"])))
    add(_entry("GET", "/v3/runs/{}", AR, lambda t: f"runs/{t.run}", sdk=lambda c, t: c.jobs.runs.get(t.run),
               cli=C(lambda t: ["job", "run", "get", t.run])))
    add(_entry("GET", "/v3/runs/{}/logs", AR, lambda t: f"runs/{t.run}/logs?attempt=1", sdk=lambda c, t: list(c.jobs.runs.logs(t.run)),
               cli=C(lambda t: ["job", "run", "logs", t.run])))
    add(_entry("POST", "/v3/runs/{}", ADMIN, lambda t: f"runs/{t.run}:cancel", lambda t: {}, verb="cancel", ok=(404,),
               mutating=True, sdk=lambda c, t: c.jobs.runs.cancel(t.run), cli=C(lambda t: ["job", "run", "cancel", t.run])))
    # ---- webhooks, usage, prices ----
    add(_entry("GET", "/v3/webhooks", AR, lambda t: "webhooks", sdk=lambda c, t: c.webhooks.list(), cli=C(lambda t: ["webhook", "list"])))
    add(_entry("GET", "/v3/webhooks/{}", AR, lambda t: f"webhooks/{t.webhook}", sdk=lambda c, t: c.webhooks.get(t.webhook),
               cli=C(lambda t: ["webhook", "get", t.webhook])))
    add(_entry("GET", "/v3/webhooks/{}/deliveries", AR, lambda t: f"webhooks/{t.webhook}/deliveries",
               sdk=lambda c, t: c.webhooks.deliveries(t.webhook), cli=C(lambda t: ["webhook", "deliveries", t.webhook])))
    add(_entry("POST", "/v3/webhooks/{}", ADMIN, lambda t: f"webhooks/{t.webhook}:test", lambda t: {}, verb="test", ok=(404,),
               mutating=True, sdk=lambda c, t: c.webhooks.test(t.webhook), cli=C(lambda t: ["webhook", "test", t.webhook])))
    add(_entry("DELETE", "/v3/webhooks/{}", ADMIN, lambda t: f"webhooks/{t.webhook}", ok=(200,), mutating=True,
               sdk=lambda c, t: c.webhooks.remove(t.webhook), cli=C(lambda t: ["webhook", "remove", t.webhook])))
    add(_entry("GET", "/v3/usage", AR, _usage_path, sdk=lambda c, t: c.usage.query(START, END),
               cli=C(lambda t: ["usage", "--start", str(START), "--end", str(END)])))
    add(_entry("POST", "/v3/usage:costs", AR, lambda t: "usage:costs", _costs_body, sdk=lambda c, t: c.usage.costs(START, END),
               cli=C(lambda t: ["costs", "--start", str(START), "--end", str(END)])))
    add(_entry("GET", "/v3/prices", AR, lambda t: "prices", sdk=lambda c, t: c.prices.get(), cli=C(lambda t: ["prices", "get"])))
    add(_entry("DELETE", "/v3/prices", ADMIN, lambda t: "prices", mutating=True, loop_allowed=False,
               sdk=lambda c, t: c.prices.remove(), cli=C(lambda t: ["prices", "remove"]),
               note="an allowed delete removes the fixture price sheet, so admin is exercised in the controls"))
    # ---- local socket only (a 403 over TLS for every caller, the admin key included) ----
    for template, method, path, body, verb in (
        ("/v3/local/status", "GET", "local/status", None, None),
        ("/v3/local/init", "POST", "local/init", {}, None),
        ("/v3/local/join", "POST", "local/join", {}, None),
        ("/v3/local/leave", "POST", "local/leave", {}, None),
        ("/v3/local/backup", "POST", "local/backup", {}, None),
        ("/v3/local/webhooks", "GET", "local/webhooks", None, None),
        ("/v3/local/webhooks", "POST", "local/webhooks", {"id": "p005-local", "url": "http://127.0.0.1:9/h", "events": ["run.failed"]}, None),
        ("/v3/local/webhooks/{}", "GET", "local/webhooks/p005-local", None, None),
        ("/v3/local/webhooks/{}", "PUT", "local/webhooks/p005-local", {"url": "http://127.0.0.1:9/h", "events": ["run.failed"]}, None),
        ("/v3/local/webhooks/{}", "DELETE", "local/webhooks/p005-local", None, None),
        ("/v3/local/webhooks/{}", "POST", "local/webhooks/p005-local:test", {}, "test"),
        ("/v3/local/webhooks/{}/deliveries", "GET", "local/webhooks/p005-local/deliveries", None, None),
    ):
        add(_entry(method, template, NOBODY, (lambda p: lambda t: p)(path), (lambda b: (lambda t: b) if b is not None else None)(body),
                   verb=verb, local=True, note="Unix socket only; the worker and controller sockets are exercised in worker.py"))
    add(_entry("GET", "/v3/events?scope=daemon", NOBODY, lambda t: "events?scope=daemon", local=True,
               note="the daemon event stream is on the Unix socket only"))
    # ---- enrollment ----
    add(_entry("POST", "/v3/join", NOBODY, lambda t: "join", lambda t: {}, note="a join token; exercised by joins.py"))
    return e


# --------------------------------------------------------------------------------------------
# the daemon router
# --------------------------------------------------------------------------------------------

def _norm(path):
    return re.sub(r"\{[^}]*\}", "{}", path)


def router_surface(source=None):
    """(method, template) pairs and the verbs of each item route, from the router source."""
    text = (source or ROUTER).read_text()
    start = text.index("pub fn router")
    body = text[start:text.index("r.route_layer", start)]
    pairs, i = set(), 0
    while True:
        i = body.find(".route(", i)
        if i < 0:
            break
        depth, j = 0, i + len(".route")
        while True:
            depth += body[j] == "("
            depth -= body[j] == ")"
            j += 1
            if depth == 0:
                break
        chunk = body[i:j]
        path = re.search(r'"([^"]+)"', chunk).group(1)
        for method in re.findall(r"\b(get|post|put|delete)\(", chunk):
            pairs.add((method.upper(), _norm(path)))
        i = j
    verbs = {}
    block = re.search(r"const VERBS:[^=]*=\s*&\[(.*?)\n\];", text, re.S).group(1)
    for template, names in re.findall(r'\(\s*"(/v3/[^"]+)",\s*&\[([^\]]*)\]', block):
        verbs[_norm(template)] = re.findall(r'"([^"]+)"', names)
    return pairs, verbs


def coverage(entries):
    """Differences between the table and the router. Empty on a complete table."""
    pairs, verbs = router_surface()
    table = {(e.method, e.template.split("?")[0]) for e in entries}
    problems = []
    for pair in sorted(pairs - table):
        problems.append(("router has, table lacks", pair))
    for pair in sorted(table - pairs):
        problems.append(("table has, router lacks", pair))
    # VERBS also names `rotate` for secrets, which has no POST route; it is probed as an unrouted operation
    wanted = {(template, v) for template, vs in verbs.items() for v in vs if ("POST", template) in pairs}
    have = {(e.template, e.verb) for e in entries if e.verb}
    for item in sorted(wanted - have):
        # routes with a verb the router does not mount for POST are listed as unrouted operations instead
        problems.append(("verb in VERBS, table lacks", item))
    for item in sorted(have - wanted):
        problems.append(("table verb, VERBS lacks", item))
    return problems


def counts(entries):
    pairs, verbs = router_surface()
    routes = {t for _, t in pairs}
    methods = len(pairs)
    return {
        "router_templates": len(routes),
        "router_method_template_pairs": methods,
        "router_post_verbs": sum(len(v) for v in verbs.values()),
        "table_entries": len(entries),
    }


# operations the router does not mount: every caller, the admin key included, must get a refusal
UNROUTED = (
    ("POST", lambda t: f"secrets/{t.secret}:rotate", {}),          # in VERBS, no POST route
    ("POST", lambda t: f"apps/{t.app}:frobnicate", {}),            # unknown verb
    ("POST", lambda t: f"apps/{t.app}", {}),                       # item action without a verb
    ("PUT", lambda t: f"apps/{t.app}", {}),                        # not routed in v3
    ("PATCH", lambda t: f"apps/{t.app}", {}),
    ("DELETE", lambda t: "deploy", None),
    ("GET", lambda t: "nothing-here", None),
)


if __name__ == "__main__":
    import json
    table = build_entries()
    pairs, verbs = router_surface()
    print(json.dumps({
        "problems": coverage(table),
        **counts(table),
        "router_pairs": sorted(f"{m} {t}" for m, t in pairs),
        "router_verbs": {t: v for t, v in sorted(verbs.items())},
        "without_sdk_method": sorted(e.key for e in table if e.sdk is None and not e.local and e.template != "/v3/join"),
        "without_cli_command": sorted(e.key for e in table if e.cli is None and not e.local and e.template != "/v3/join"),
        "local_socket_only": sorted(e.key for e in table if e.local),
        "unrouted_operations": [m for m, _, _ in UNROUTED],
    }, indent=1))
