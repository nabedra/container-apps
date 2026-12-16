"""PYCOR-016: the method-to-route table. Written by hand from docs/api/v3.md and docs/api/v2.md (the rows v3.md keeps)
before the SDK's requests were looked at (see expectations.md). Nothing in this file is read from the SDK.

``build(nca, image)`` returns ``{label: [V, ...]}``. A label is ``<where>.<method>`` as a user writes it (``apps.status``,
``jobs.runs.wait``, ``cluster.deploy``). A ``V`` is one way to call the method:

    V(call, *reqs, name="", mode="one", repeat=None, query=None)

    call    ``call(cluster, ids)``; ``ids`` maps id kinds (app, job, secret, hook, machine, run, token, volume, request,
            cert, pod) to the id used by the call.
    reqs    the requests the call makes, in order, each ``(HTTP method, path template)``. A template holds ``{kind}``
            placeholders, filled with the percent-encoded id. ``{issued}`` is the id of the scripted issue answer.
    mode    "one" (exactly these requests), "zero" (none), "two" (the two of a two-step issue), "poll" (the first request,
            then ``repeat`` at least once), "stream" (the first request only, for a stream closed after a line or
            ended cleanly).
    query   items that the first request of the call must carry, ``{key: [values]}`` (decoded). Others are not compared.

The id kinds a variant uses are the placeholders of its templates; ``ids_of`` lists them.
"""

from __future__ import annotations

import datetime as dt
import re

DNS_KINDS = ("app", "job", "secret", "hook")
OPAQUE_KINDS = ("machine", "run", "token", "volume", "request", "deployment", "pod")
LEGAL = dict(app="web", job="report", secret="db-password", hook="audit", machine="0123456789abcdef",
             run="r-70eaaf6b586ffe9b", token="t-1a2b3c4d", volume="v-0123456789abcdef", request="vr-0123456789ab",
             cert="3fa91c02d4e7", pod="web-0-1a2b3c", deployment="d-18")
# One id of each opaque kind that needs encoding: `a:b` -> `a%3Ab`, and a longer one.
COLON = "a:b"
COLON2 = "A.b_c-D:E"
DAY1, DAY2 = dt.date(2026, 12, 1), dt.date(2026, 12, 2)


class V:
    def __init__(self, call, *reqs, name="", mode="one", repeat=None, query=None):
        self.call, self.reqs, self.name, self.mode, self.repeat, self.query = call, list(reqs), name, mode, repeat, query or {}

    def ids_of(self) -> set:
        kinds = set()
        for _m, path in [*self.reqs, *([self.repeat] if self.repeat else [])]:
            kinds |= set(re.findall(r"\{(\w+)\}", path))
        return kinds - {"issued"}


def build(nca, image: str) -> dict:
    App, Job, Webhook, PriceSheet, Price, MachineScale = nca.App, nca.Job, nca.Webhook, nca.PriceSheet, nca.Price, nca.MachineScale
    web = lambda **kw: App("web", image=image, **kw)  # noqa: E731
    T: dict[str, list[V]] = {}

    def add(label, *variants):
        assert label not in T, label
        T[label] = list(variants)

    # ---- Cluster -------------------------------------------------------------------------------------------------
    add("cluster.status", V(lambda c, i: c.status(), ("GET", "/v3/cluster/status")))
    add("cluster.resources", V(lambda c, i: c.resources(), ("GET", "/v3/cluster/resources")))
    add("cluster.metrics", V(lambda c, i: c.metrics(), ("GET", "/v3/cluster/metrics")))
    add("cluster.deploy",
        V(lambda c, i: c.deploy(web()), ("POST", "/v3/deploy"), name="one app"),
        V(lambda c, i: c.deploy(web(), Job("report", image=image, schedule="0 3 * * *"),
                                Webhook("audit", url="https://hook.example.test/x", events=["app.degraded"],
                                        secret=nca.Secret("hook-key")),
                                PriceSheet(rules=[Price(cpu_core_hour="0.04", memory_gib_hour="0.005")]),
                                MachineScale(min=0, max=3)),
          ("POST", "/v3/deploy"), name="a batch of five kinds"),
        V(lambda c, i: c.deploy(web(), dry_run=True), ("POST", "/v3/deploy"), name="preview"),
        V(lambda c, i: c.deploy(web(), refresh_images=True), ("POST", "/v3/deploy"), name="refresh_images"),
        V(lambda c, i: c.deploy(web(), adopt=[i["volume"]]), ("POST", "/v3/deploy"), name="adopt"),
        V(lambda c, i: c.deploy(c.deploy(web(), dry_run=True)), ("POST", "/v3/deploy"), ("POST", "/v3/deploy"),
          name="preview then deploy(preview): two calls, one request each", mode="two_calls"))
    add("cluster.watch", V(lambda c, i: _first_event(c.watch()), ("GET", "/v3/events"), name="open, one event, close",
                           mode="stream"),
        V(lambda c, i: _first_event(c.watch(events=["app.*"], cursor=5)), ("GET", "/v3/events"),
          name="filter and cursor", mode="stream", query={"cursor": ["5"]}))
    add("cluster.close", V(lambda c, i: c.close(), mode="zero"))
    add("cluster.from_env", V(None, mode="zero", name="from_env"))
    add("cluster.resources_from_dict", V(lambda c, i: c.resources_from_dict(
        {"resources": [{"kind": "app", "spec": {"id": "web", "image": image}}]}), mode="zero"))

    # ---- apps ------------------------------------------------------------------------------------------------------
    add("apps.list", V(lambda c, i: c.apps.list(), ("GET", "/v3/apps")),
        V(lambda c, i: c.apps.list(labels={"tier": "gold"}), ("GET", "/v3/apps"), name="labels", query={"label": ["tier=gold"]}))
    add("apps.get", V(lambda c, i: c.apps.get(i["app"]), ("GET", "/v3/apps/{app}")))
    add("apps.remove", V(lambda c, i: c.apps.remove(i["app"]), ("DELETE", "/v3/apps/{app}")),
        V(lambda c, i: c.apps.remove(i["app"], disconnect=True), ("DELETE", "/v3/apps/{app}"), name="disconnect",
          query={"disconnect": ["true"]}),
        V(lambda c, i: c.apps.remove(i["app"], if_version=3), ("DELETE", "/v3/apps/{app}"), name="if_version"))
    add("apps.start", V(lambda c, i: c.apps.start(i["app"]), ("POST", "/v3/apps/{app}:start")))
    add("apps.stop", V(lambda c, i: c.apps.stop(i["app"]), ("POST", "/v3/apps/{app}:stop")))
    add("apps.restart", V(lambda c, i: c.apps.restart(i["app"]), ("POST", "/v3/apps/{app}:restart")))
    add("apps.status", V(lambda c, i: c.apps.status(i["app"]), ("GET", "/v3/apps/{app}/status")))
    add("apps.metrics", V(lambda c, i: c.apps.metrics(i["app"]), ("GET", "/v3/apps/{app}/metrics")))
    add("apps.pods", V(lambda c, i: c.apps.pods(i["app"]), ("GET", "/v3/apps/{app}/pods")))
    add("apps.sources", V(lambda c, i: c.apps.sources(i["app"]), ("GET", "/v3/apps/{app}/sources")))
    add("apps.history", V(lambda c, i: c.apps.history(i["app"]), ("GET", "/v3/apps/{app}/history")),
        V(lambda c, i: c.apps.history(i["app"], limit=5), ("GET", "/v3/apps/{app}/history"), name="limit", query={"limit": ["5"]}))
    add("apps.logs",
        V(lambda c, i: list(c.apps.logs(i["app"])), ("GET", "/v3/apps/{app}/logs"), name="ends cleanly", mode="stream"),
        V(lambda c, i: _first_line(c.apps.logs(i["app"], follow=True, pod_id=i["pod"], tail=10, stream="stderr")),
          ("GET", "/v3/apps/{app}/logs"), name="follow, closed after a line", mode="stream",
          query={"follow": ["true"], "pod_id": ["{pod}"], "tail": ["10"], "stream": ["stderr"]}))
    add("apps.rollback", V(lambda c, i: c.apps.rollback(i["app"], 2), ("POST", "/v3/apps/{app}:rollback")),
        V(lambda c, i: c.apps.rollback(i["app"], 2, if_version=3), ("POST", "/v3/apps/{app}:rollback"), name="if_version"))
    add("apps.metrics_push", V(lambda c, i: c.apps.metrics_push(i["app"], "queue_depth", 3.5), ("POST", "/v3/apps/{app}/metrics")),
        V(lambda c, i: c.apps.metrics_push(i["app"], "queue_depth", 3.5, pod_id=i["pod"],
                                           timestamp=dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)),
          ("POST", "/v3/apps/{app}/metrics"), name="pod and timestamp"))
    add("apps.set_max_runtime", V(lambda c, i: c.apps.set_max_runtime(i["app"], "3h"), ("POST", "/v3/apps/{app}:set-max-runtime")),
        V(lambda c, i: c.apps.set_max_runtime(i["app"], None), ("POST", "/v3/apps/{app}:set-max-runtime"), name="clear"))

    # ---- machines --------------------------------------------------------------------------------------------------
    add("machines.list", V(lambda c, i: c.machines.list(), ("GET", "/v3/machines")),
        V(lambda c, i: c.machines.list(labels={"zone": "a"}, state="active"), ("GET", "/v3/machines"), name="labels and state",
          query={"label": ["zone=a"], "state": ["active"]}))
    add("machines.get", V(lambda c, i: c.machines.get(i["machine"]), ("GET", "/v3/machines/{machine}")))
    add("machines.metrics", V(lambda c, i: c.machines.metrics(i["machine"]), ("GET", "/v3/machines/{machine}/metrics")))
    add("machines.pods", V(lambda c, i: c.machines.pods(i["machine"]), ("GET", "/v3/machines/{machine}/pods")))
    add("machines.drain_status", V(lambda c, i: c.machines.drain_status(i["machine"]), ("GET", "/v3/machines/{machine}/drain")))
    add("machines.label", V(lambda c, i: c.machines.label(i["machine"], {"tier": "gold"}), ("POST", "/v3/machines/{machine}:label")),
        V(lambda c, i: c.machines.label(i["machine"], {"old": None}), ("POST", "/v3/machines/{machine}:label"), name="delete a label"))
    add("machines.remove", V(lambda c, i: c.machines.remove(i["machine"]), ("DELETE", "/v3/machines/{machine}")),
        V(lambda c, i: c.machines.remove(i["machine"], force=True), ("DELETE", "/v3/machines/{machine}"), name="force",
          query={"force": ["true"]}))
    add("machines.invite",
        V(lambda c, i: c.machines.invite(), ("POST", "/v3/machines:invite"), ("POST", "/v3/tokens/{issued}:confirm"),
          name="defaults", mode="two"),
        V(lambda c, i: c.machines.invite(role="controller", expires_in="5m"), ("POST", "/v3/machines:invite"),
          ("POST", "/v3/tokens/{issued}:confirm"), name="controller", mode="two"),
        V(lambda c, i: c.machines.invite(role="worker", labels={"zone": "a"}, expires_in="5m", max_uses=2),
          ("POST", "/v3/machines:invite"), ("POST", "/v3/tokens/{issued}:confirm"), name="worker with labels", mode="two"))
    add("machines.drain", V(lambda c, i: c.machines.drain(i["machine"], timeout="10m"), ("POST", "/v3/machines/{machine}:drain"),
                            mode="poll", repeat=("GET", "/v3/machines/{machine}/drain")))

    # ---- secrets, volumes ------------------------------------------------------------------------------------------
    add("secrets.list", V(lambda c, i: c.secrets.list(), ("GET", "/v3/secrets")))
    add("secrets.get", V(lambda c, i: c.secrets.get(i["secret"]), ("GET", "/v3/secrets/{secret}")))
    add("secrets.set", V(lambda c, i: c.secrets.set(i["secret"], "value-one"), ("PUT", "/v3/secrets/{secret}")))
    add("secrets.remove", V(lambda c, i: c.secrets.remove(i["secret"]), ("DELETE", "/v3/secrets/{secret}")))
    add("volumes.list", V(lambda c, i: c.volumes.list(), ("GET", "/v3/volumes")),
        V(lambda c, i: c.volumes.list(app_id=i["app"], state="retained"), ("GET", "/v3/volumes"), name="app_id and state",
          query={"app_id": ["{app}"], "state": ["retained"]}))
    add("volumes.get", V(lambda c, i: c.volumes.get(i["volume"]), ("GET", "/v3/volumes/{volume}")))
    add("volumes.remove", V(lambda c, i: c.volumes.remove(i["volume"]), ("DELETE", "/v3/volumes/{volume}")))
    add("volumes.done", V(lambda c, i: c.volumes.done(i["request"]), ("POST", "/v3/volumes/{request}:done")),
        V(lambda c, i: c.volumes.done(i["request"], external_id="vol-123"), ("POST", "/v3/volumes/{request}:done"), name="external_id"),
        V(lambda c, i: c.volumes.done(i["request"], external_id="vol-123", nfs="10.0.0.1:/share"), ("POST", "/v3/volumes/{request}:done"), name="nfs"),
        V(lambda c, i: c.volumes.done(i["request"], external_id="vol-123", device="/dev/sdf"), ("POST", "/v3/volumes/{request}:done"), name="device"))
    add("volumes.failed", V(lambda c, i: c.volumes.failed(i["request"], "quota exceeded"), ("POST", "/v3/volumes/{request}:failed")))

    # ---- jobs ------------------------------------------------------------------------------------------------------
    add("jobs.list", V(lambda c, i: c.jobs.list(), ("GET", "/v3/jobs")))
    add("jobs.get", V(lambda c, i: c.jobs.get(i["job"]), ("GET", "/v3/jobs/{job}")))
    add("jobs.run", V(lambda c, i: c.jobs.run(i["job"]), ("POST", "/v3/jobs/{job}/runs")))
    add("jobs.remove", V(lambda c, i: c.jobs.remove(i["job"]), ("DELETE", "/v3/jobs/{job}")),
        V(lambda c, i: c.jobs.remove(i["job"], if_version=3), ("DELETE", "/v3/jobs/{job}"), name="if_version"))
    add("jobs.pause", V(lambda c, i: c.jobs.pause(i["job"]), ("POST", "/v3/jobs/{job}:pause")))
    add("jobs.resume", V(lambda c, i: c.jobs.resume(i["job"]), ("POST", "/v3/jobs/{job}:resume")))
    add("jobs.runs.list", V(lambda c, i: c.jobs.runs.list(), ("GET", "/v3/runs")),
        V(lambda c, i: c.jobs.runs.list(i["job"], state="succeeded", limit=10), ("GET", "/v3/runs"), name="job, state, limit",
          query={"job_id": ["{job}"], "state": ["succeeded"], "limit": ["10"]}))
    add("jobs.runs.get", V(lambda c, i: c.jobs.runs.get(i["run"]), ("GET", "/v3/runs/{run}")))
    add("jobs.runs.cancel", V(lambda c, i: c.jobs.runs.cancel(i["run"]), ("POST", "/v3/runs/{run}:cancel")))
    add("jobs.runs.wait", V(lambda c, i: c.jobs.runs.wait(i["run"], timeout="1m"), mode="poll", repeat=("GET", "/v3/runs/{run}")))
    add("jobs.runs.logs",
        V(lambda c, i: list(c.jobs.runs.logs(i["run"])), ("GET", "/v3/runs/{run}/logs"), name="ends cleanly", mode="stream"),
        V(lambda c, i: _first_line(c.jobs.runs.logs(i["run"], follow=True, tail=5, attempt=1)), ("GET", "/v3/runs/{run}/logs"),
          name="follow, attempt, tail, closed after a line", mode="stream",
          query={"follow": ["true"], "tail": ["5"], "attempt": ["1"]}))

    # ---- tokens, usage, prices, webhooks, certificates, machine_scale -----------------------------------------------
    add("tokens.create",
        V(lambda c, i: c.tokens.create(scope="read", expires_in="1h"), ("POST", "/v3/tokens"), ("POST", "/v3/tokens/{issued}:confirm"),
          name="read", mode="two"),
        V(lambda c, i: c.tokens.create(scope="admin"), ("POST", "/v3/tokens"), ("POST", "/v3/tokens/{issued}:confirm"),
          name="admin", mode="two"),
        V(lambda c, i: c.tokens.create(scope="deploy", workloads=["app/web", "job/report"], expires_in="2h"),
          ("POST", "/v3/tokens"), ("POST", "/v3/tokens/{issued}:confirm"), name="deploy", mode="two"))
    add("tokens.list", V(lambda c, i: c.tokens.list(), ("GET", "/v3/tokens")))
    add("tokens.revoke", V(lambda c, i: c.tokens.revoke(i["token"]), ("DELETE", "/v3/tokens/{token}")))
    add("usage.query", V(lambda c, i: c.usage.query(DAY1, DAY2), ("GET", "/v3/usage"),
                         query={"start": ["2026-12-01"], "end": ["2026-12-02"]}),
        V(lambda c, i: c.usage.query(DAY1, DAY2, group_by=("app_id", "kind"), labels={"team": "a"}, daily=True),
          ("GET", "/v3/usage"), name="group_by, labels, daily",
          query={"start": ["2026-12-01"], "end": ["2026-12-02"], "group_by": ["app_id,kind"], "label": ["team=a"], "daily": ["true"]}))
    add("usage.costs", V(lambda c, i: c.usage.costs(DAY1, DAY2), ("POST", "/v3/usage:costs")),
        V(lambda c, i: c.usage.costs(DAY1, DAY2, group_by=("app_id", "kind"), labels={"team": "a"}, daily=True,
                                     prices=PriceSheet(rules=[Price(cpu_core_hour="0.01", memory_gib_hour="0.001")])),
          ("POST", "/v3/usage:costs"), name="every option"))
    add("prices.get", V(lambda c, i: c.prices.get(), ("GET", "/v3/prices")))
    add("prices.remove", V(lambda c, i: c.prices.remove(), ("DELETE", "/v3/prices")),
        V(lambda c, i: c.prices.remove(if_version=3), ("DELETE", "/v3/prices"), name="if_version"))
    add("webhooks.list", V(lambda c, i: c.webhooks.list(), ("GET", "/v3/webhooks")))
    add("webhooks.get", V(lambda c, i: c.webhooks.get(i["hook"]), ("GET", "/v3/webhooks/{hook}")))
    add("webhooks.remove", V(lambda c, i: c.webhooks.remove(i["hook"]), ("DELETE", "/v3/webhooks/{hook}")),
        V(lambda c, i: c.webhooks.remove(i["hook"], if_version=3), ("DELETE", "/v3/webhooks/{hook}"), name="if_version"))
    add("webhooks.test", V(lambda c, i: c.webhooks.test(i["hook"]), ("POST", "/v3/webhooks/{hook}:test")))
    add("webhooks.deliveries", V(lambda c, i: c.webhooks.deliveries(i["hook"]), ("GET", "/v3/webhooks/{hook}/deliveries")),
        V(lambda c, i: c.webhooks.deliveries(i["hook"], limit=5), ("GET", "/v3/webhooks/{hook}/deliveries"), name="limit",
          query={"limit": ["5"]}))
    add("certificates.add", V(lambda c, i: c.certificates.add(b"cert-bytes"), ("POST", "/v3/certificates"), name="one file"),
        V(lambda c, i: c.certificates.add(b"cert-bytes", b"key-bytes", password="pw"), ("POST", "/v3/certificates"),
          name="two files and a password"))
    add("certificates.list", V(lambda c, i: c.certificates.list(), ("GET", "/v3/certificates")))
    add("certificates.get", V(lambda c, i: c.certificates.get(i["cert"]), ("GET", "/v3/certificates/{cert}")))
    add("certificates.remove", V(lambda c, i: c.certificates.remove(i["cert"]), ("DELETE", "/v3/certificates/{cert}")),
        V(lambda c, i: c.certificates.remove(i["cert"], force=True), ("DELETE", "/v3/certificates/{cert}"), name="force",
          query={"force": ["true"]}))
    add("machine_scale.get", V(lambda c, i: c.machine_scale.get(), ("GET", "/v3/machine-scale")))
    add("machine_scale.remove", V(lambda c, i: c.machine_scale.remove(), ("DELETE", "/v3/machine-scale")))
    return T


def build_deployment(nca, image: str) -> dict:
    """Beyond the record, not gating: the methods of a returned ``Deployment``."""
    d = {}
    d["deployment.status"] = [V(lambda c, i: c.deploy(nca.App("web", image=image)).status(),
                                ("POST", "/v3/deploy"), ("GET", "/v3/deployments/{deployment}"), name="deploy, then status",
                                mode="two")]
    d["deployment.wait_ready"] = [V(lambda c, i: c.deploy(nca.App("web", image=image)).wait_ready(timeout="1m"),
                                    ("POST", "/v3/deploy"), name="deploy, then wait_ready", mode="poll",
                                    repeat=("GET", "/v3/deployments/{deployment}"))]
    return d


def _first_event(watch):
    try:
        return next(iter(watch))
    finally:
        watch.close()


def _first_line(stream):
    try:
        return next(iter(stream))
    finally:
        stream.close()
