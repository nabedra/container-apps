#!/usr/bin/env python3
"""VDEP-002 exercise. Run on a dedicated live.sh cluster with no concurrent writers."""
from __future__ import annotations

import copy
import itertools
import json
import os
import threading
import time
from dataclasses import asdict
from uuid import uuid4

from nabedra_container_apps import App, Cluster, Job, Price, PriceSheet, Route, Secret, Webhook
from nabedra_container_apps.errors import ContainerAppsError, NotFoundError


IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
PREFIX = f"batch-{uuid4().hex[:6]}"


def emit(check, **data):
    print(json.dumps({"check": check, **data}, default=str, sort_keys=True), flush=True)


def api(cluster, method, path, body=None, query=None):
    # The SDK normally rejects invalid declarations before transport. Send those
    # probes directly through the same authenticated and pinned TLS connection.
    return cluster._transport.request(method, f"/v3/{path}", body, query=query)


def make_app(name, **kwargs):
    return App(name, image=kwargs.pop("image", IMAGE), scale=0, **kwargs)


def order_matrix(cluster, app, job, webhook, prices):
    baseline = None
    for order in itertools.permutations([app, job, webhook, prices]):
        before = cluster.status().revision
        review = cluster.deploy(*order, dry_run=True)
        assert cluster.status().revision == before
        changed = cluster.deploy(review)
        got = (cluster.apps.get(app.id), cluster.jobs.get(job.id),
               cluster.webhooks.get(webhook.id), cluster.prices.get())
        assert got == (app, job, webhook, prices), got
        assert [(source.kind, source.id, source.protocol) for source in cluster.apps.sources(app.id)] == [
            ("job", job.id, "tcp"),
        ]
        assert changed.revision == before + 1 == cluster.status().revision
        history = cluster.apps.history(app.id)
        assert sum(entry.id == changed.revision for entry in history) == 1, history
        assert {change.kind for change in changed.changes} == {"app", "job", "webhook", "prices"}, changed
        sample = (review.resolved_images, [asdict(change) for change in changed.changes])
        baseline = sample if baseline is None else baseline
        assert sample == baseline, sample
        emit("order", order=[type(item).__name__ for item in order],
             before=before, after=changed.revision, deployment=changed.id)
        cluster.jobs.remove(job.id)
        cluster.apps.remove(app.id)
        cluster.webhooks.remove(webhook.id)
        cluster.prices.remove()
    emit("matrix pins", resolved_images=baseline[0])


def snapshot_batches(cluster):
    addresses = os.environ["NCA_ENDPOINT"].rsplit(".", 1)[0]
    for attempt in range(21):
        names = {f"{PREFIX}-{attempt}-{index}" for index in range(10)}
        specs = [make_app(name, labels={"atomic": f"{PREFIX}-{attempt}"}) for name in sorted(names)]
        stop = threading.Event()
        samples = {f"{addresses}.{host}:7400": [] for host in (11, 12, 14)}
        errors = []

        def watch(endpoint, observations):
            try:
                with Cluster(endpoint, api_key=os.environ["NCA_API_KEY"]) as reader:
                    while not stop.is_set():
                        start = time.monotonic()
                        observed = reader.apps.list(labels={"atomic": f"{PREFIX}-{attempt}"})
                        observations.append((start, len({app.id for app in observed} & names)))
                        stop.wait(max(0, 0.01 - (time.monotonic() - start)))
            except Exception as error:
                errors.append(error)

        readers = [threading.Thread(target=watch, args=(node, observations), daemon=True)
                   for node, observations in samples.items()]
        for reader in readers:
            reader.start()
        try:
            deadline = time.monotonic() + 10
            while not all(samples.values()) and not errors and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not errors and all(observations[0][1] == 0 for observations in samples.values())
            before = cluster.status().revision
            if attempt < 20:
                receipts = [cluster.deploy(*specs)]
            else:
                receipts = [cluster.deploy(*specs[:5])]
                time.sleep(0.2)
                receipts.append(cluster.deploy(*specs[5:]))
            assert [receipt.revision for receipt in receipts] == [
                before + offset for offset in range(1, len(receipts) + 1)
            ]
            deadline = time.monotonic() + 10
            while (not all(any(count == 10 for _, count in obs) for obs in samples.values())
                   and not errors and time.monotonic() < deadline):
                time.sleep(0.01)
        finally:
            stop.set()
            for reader in readers:
                reader.join(timeout=10)
        assert not errors, errors
        counts = {node: [count for _, count in obs] for node, obs in samples.items()}
        assert all({0, 10} <= set(obs) for obs in counts.values()), counts
        if attempt < 20:
            assert all(set(obs) == {0, 10} for obs in counts.values()), counts
        else:
            assert all(5 in obs for obs in counts.values()), counts
        emit("split control" if attempt == 20 else "atomic read", attempt=attempt,
             observations=counts, period_ms=10, started_ms={
                 node: [round((started - obs[0][0]) * 1000, 3) for started, _ in obs]
                 for node, obs in samples.items()
             }, deployments={receipt.id: receipt.revision for receipt in receipts})
        for app in specs:
            cluster.apps.remove(app.id)


def rejects(cluster, unchanged, route, prices):
    prefix = f"{PREFIX}-bad"

    def entry(kind, spec):
        return {"kind": kind, "spec": spec.to_dict()}

    first = entry("app", App(prefix, image=IMAGE, port=None,
                             command=["sleep", "600"], scale=1))
    duplicate = copy.deepcopy(first)
    sheet = entry("prices", prices)
    route_collision = entry("app", make_app(f"{prefix}-route", routes=[route]))
    bad_image = entry("app", make_app(f"{prefix}-image", image=IMAGE.rsplit(":", 1)[0] + ":missing"))
    unknown_field = entry("app", make_app(f"{prefix}-unknown"))
    unknown_field["spec"]["unknown"] = True
    missing_secret = entry("app", make_app(f"{prefix}-secret", env={"NEEDED": Secret(prefix)}))
    probes = [
        ("duplicate ID", [first, duplicate]),
        ("duplicate sheet", [first, sheet, copy.deepcopy(sheet)]),
        ("route collision", [first, route_collision]),
        ("bad image", [first, bad_image]),
        ("unknown field", [first, unknown_field]),
        ("missing secret", [first, missing_secret]),
    ]

    def snapshot():
        try:
            price_sheet = cluster.prices.get().to_dict()
        except NotFoundError:
            price_sheet = None
        return {
            "status": api(cluster, "GET", "cluster/status"),
            "apps": api(cluster, "GET", "apps", query=[("limit", 1000)])["items"],
            "jobs": api(cluster, "GET", "jobs", query=[("limit", 1000)])["items"],
            "webhooks": api(cluster, "GET", "webhooks", query=[("limit", 1000)])["items"],
            "prices": price_sheet,
            "events": tuple(event["id"] for event in cluster._transport.paginate("/v3/events")),
            "unrelated": asdict(cluster.apps.status(unchanged.id)),
            "pods": cluster.apps.pods(unchanged.id),
            "source": cluster.apps.sources(unchanged.id),
            "history": cluster.apps.history(unchanged.id),
        }

    for name, entries in probes:
        before = snapshot()
        try:
            api(cluster, "POST", "deploy", {"resources": entries})
        except ContainerAppsError as error:
            assert error.code in {"invalid", "conflict", "not_found"}, (name, error)
            assert snapshot() == before, f"{name} left a visible effect"
            emit("rejected", case=name, error=error.code, path=error.path, request_id=error.request_id,
                 revision=before["status"]["revision"], event_count=len(before["events"]))
        else:
            raise AssertionError(f"{name} accepted")


def main():
    route = Route(f"{PREFIX}.test", https=False)
    app = make_app(f"{PREFIX}-app")
    job = Job(f"{PREFIX}-job", image=IMAGE, connects_to=[app.id])
    webhook = Webhook(f"{PREFIX}-hook", url="https://webhook.invalid/deploy",
                      events=["run.failed"], secret=Secret(f"{PREFIX}-key"))
    prices = PriceSheet(rules=[Price(cpu_core_hour="0.05")])
    with Cluster.from_env() as cluster:
        assert cluster.status().app_count == 0, "use a dedicated cluster"
        cluster.secrets.set(webhook.secret.name, uuid4().hex)
        order_matrix(cluster, app, job, webhook, prices)
        snapshot_batches(cluster)
        unrelated = make_app(f"{PREFIX}-unrelated", routes=[route])
        cluster.deploy(unrelated)
        rejects(cluster, unrelated, route, prices)
        cluster.apps.remove(unrelated.id)
        cluster.secrets.remove(webhook.secret.name)


if __name__ == "__main__":
    main()
