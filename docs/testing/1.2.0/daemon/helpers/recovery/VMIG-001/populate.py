"""Populate the isolated 1.1 cluster using the SDK from the 1.1 archive."""
import json
import os
import sys
import time

from nabedra_container_apps import App, Cluster, Connection, Cron, Handler, PodSpec, Secret, Volume


IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
READY = 'mkdir -p /www; printf "ok\\n" >/www/index.html; exec httpd -f -p "$PORT" -h /www'


def pod(command, **settings):
    return PodSpec(IMAGE, cpu=0.02, memory="16Mi", command=["sh", "-ec", command], **settings)


def poll(read, condition, *, seconds=120):
    deadline = time.monotonic() + seconds
    while True:
        value = read()
        if condition(value):
            return value
        if time.monotonic() >= deadline:
            raise RuntimeError(f"condition timed out, last observation {value!r}")
        time.sleep(1)


def external_rows(cluster):
    return [
        row
        for app in ("external", "retained")
        for row in cluster.volumes.status(app, "disk")
    ]


def create_apps(cluster):
    for label in ("one", "two"):
        cluster.secrets.set("legacy", f"fixture-secret-{label}")
    token = cluster.tokens.create(scope="read")
    assert token.value
    disk = Volume("disk", type="persistent", size="64Mi")
    cluster.deploy(
        App("local", pod_spec=pod(
            'test -s /data/sentinel || printf "vmig-local-bytes\\n" >/data/sentinel; ' + READY,
            health="/index.html", max_cpu=0.04, max_memory="24Mi",
            env={"FIXTURE_SECRET": Secret("legacy"), "MODE": "migration"},
        ), volumes={"/data": disk}, labels={"fixture": "migration"}),
        App("stopped", pod_spec=pod(READY)),
    ).wait_ready(timeout="120s")
    cluster.connections.deploy(Connection("local", "stopped", bidirectional=True, name="legacy-mesh"))
    cluster.apps.stop("stopped")


def create_history(cluster):
    cluster.crons.deploy(Cron(
        "nightly", pod_spec=pod("echo legacy-cron"), schedule="0 3 * * *",
        timezone="Europe/Madrid", app_id="stopped", retries=1, labels={"fixture": "migration"},
    ))
    cluster.crons.pause("nightly")
    run = cluster.crons.runs.trigger("nightly")
    outcome = cluster.crons.runs.wait(run.id, timeout="120s")
    assert outcome.state == "succeeded", outcome
    print(json.dumps({"step": "legacy cron", "run": run.id, "state": outcome.state}), flush=True)
    cluster.deploy(App(
        "provider",
        handlers=[
            Handler("volume.create", pod_spec=pod("echo legacy-create"), timeout="30s"),
            Handler("volume.*", pod_spec=pod("echo legacy-wildcard"), timeout="30s"),
        ],
    ))
    disk = Volume("disk", type="persistent", size="64Mi")
    cluster.deploy(*(App(app, pod_spec=pod(READY), volumes={"/data": disk})
                     for app in ("external", "retained")))
    rows = poll(lambda: external_rows(cluster),
                lambda rows: len(rows) == 2 and all(r.backing == "external" for r in rows))
    print(json.dumps({"step": "pending provider requests", "volumes": [r.volume_id for r in rows]}))


def settle_fixture(cluster):
    rows = external_rows(cluster)
    assert len(rows) == 2
    for row in rows:
        cluster.volumes.ready(row.volume_id, external_id=f"fixture-{row.app_id}")
    poll(lambda: external_rows(cluster), lambda rows: all(r.state == "available" for r in rows))
    cluster.apps.stop("external")
    cluster.apps.remove("retained")
    print(json.dumps({"step": "settled provider create requests", "volumes": [r.volume_id for r in rows]}))


with Cluster.from_env() as connection:
    if sys.argv[1:] == ["create"]:
        create_apps(connection)
        create_history(connection)
    elif sys.argv[1:] == ["history"]:
        create_history(connection)
    elif sys.argv[1:] == ["settle"]:
        settle_fixture(connection)
    else:
        raise SystemExit("use create, history or settle")
