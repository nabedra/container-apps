"""Ten deliberately invalid calls that both hosted checkers must report."""

from nabedra_container_apps import Blueprint, Cluster, Credentials


def bad_client() -> None:
    cluster = Cluster.connect("machine.invalid:7400", Credentials.from_token("static-check"))
    app = cluster.apps.get("batch")
    pod = app.pods.get("worker")
    cluster.status(1)
    cluster.apply("blueprint")
    cluster.plan(3)
    cluster.watch(cursor="bad")
    cluster.cells.get(1)
    cluster.machines.get(1)
    pod.scale("four")
    app.jobs.create(Blueprint())
    app.crons.history(False)
    cluster.secrets.set("token-ref", 1)
