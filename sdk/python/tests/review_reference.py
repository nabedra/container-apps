"""Method and parameter manifest extracted from plans/1.0.0.md, SDK reference."""

import inspect

import nabedra_container_apps as nca


CRUD = {"create": "spec", "list": "", "get": "name", "update": "name spec", "delete": "name"}


def reference_owners():
    # Construct handles from their documented classes without making requests.
    cluster = nca.Cluster(["127.0.0.1:7400"], nca.Credentials.from_token("review-placeholder"))
    cell = nca.CellHandle(cluster, "/v1/cells/review", "review")
    machine = nca.MachineHandle(cluster, "/v1/machines/m1", "m1")
    machine._load({"id": "m1"})
    app = nca.AppHandle(cluster, "/v1/apps/app", "app")
    pod = nca.PodHandle(cluster, "/v1/apps/app/pods/web", "web")
    instance = nca.PodInstance(cluster, "app", "web", {"ordinal": 0})
    volume = nca.VolumeHandle(cluster, "/v1/apps/app/volumes/data", "data")
    run = nca.JobRun(cluster, "app", {"id": "run"})
    return cluster, {
        "Cluster": (cluster, {
            "connect": "endpoints credentials", "wait_for": "endpoints credentials timeout", "load_profile": "name",
            "status": "", "resources": "", "metrics": "", "plan": "blueprint", "apply": "blueprint expected_revision prune",
            "watch": "events cursor", "wait_ready": "timeout", "save_profile": "name", "disconnect": "",
        }),
        "cluster.blueprint": (cluster.blueprint, {
            "get": "", "history": "", "diff": "revision", "rollback": "revision expected_revision",
        }),
        "cluster.cells": (cluster.cells, CRUD),
        "cluster.machines": (cluster.machines, {
            "list": "cell labels status", "get": "id", "invite": "cell expires_in max_uses", "wait_for": "count status timeout",
        }),
        "cluster.apps": (cluster.apps, CRUD),
        "cluster.pods": (cluster.pods, {"list": ""}),
        "cluster.registries": (cluster.registries, {**CRUD, "test": "name"}),
        "cluster.images": (cluster.images, {"resolve": "image"}),
        "cluster.connections": (cluster.connections, {"create": "spec", "list": "", "delete": "id"}),
        "cluster.routes": (cluster.routes, {"list": ""}),
        "cluster.volumes": (cluster.volumes, {"list": ""}),
        "cluster.jobs": (cluster.jobs, {"list": ""}),
        "cluster.crons": (cluster.crons, {"list": ""}),
        "cluster.events": (cluster.events, {"list": "types cursor"}),
        "cluster.webhooks": (cluster.webhooks, {**CRUD, "test": "name", "deliveries": "name"}),
        "cluster.autoscaling": (cluster.autoscaling, {**CRUD, "pause": "name", "resume": "name"}),
        "cluster.autoscaling.requests": (cluster.autoscaling.requests, {
            "list": "", "get": "id", "acknowledge": "id", "fail": "id reason",
        }),
        "cluster.secrets": (cluster.secrets, {"set": "name value", "list": "", "rotate": "name value", "delete": "name"}),
        "cluster.tokens": (cluster.tokens, {"create": "scope expires_in max_uses", "list": "", "revoke": "id"}),
        "cluster.roles": (cluster.roles, CRUD),
        "cell": (cell, {"status": "", "resources": "", "metrics": "", "drain": ""}),
        "cell.machines": (cell.machines, {"list": ""}),
        "cell.apps": (cell.apps, {"list": ""}),
        "cell.pods": (cell.pods, {"list": ""}),
        "machine": (machine, {"status": "", "resources": "", "metrics": "", "update_labels": "labels", "cordon": "",
                              "uncordon": "", "drain": "timeout", "leave": "force"}),
        "machine.pods": (machine.pods, {"list": ""}),
        "app": (app, {name: "" for name in ("status", "resources", "metrics", "start", "stop", "restart")}),
        "app.machines": (app.machines, {"list": ""}),
        "app.pods": (app.pods, CRUD),
        "app.volumes": (app.volumes, CRUD),
        "app.connections": (app.connections, {"create": "connection", "list": "", "delete": "id"}),
        "app.routes": (app.routes, CRUD),
        "app.jobs": (app.jobs, {"create": "job", "list": "", "get": "id", "cancel": "id"}),
        "app.crons": (app.crons, {**CRUD, "run": "name", "pause": "name", "resume": "name", "history": "name"}),
        "pod": (pod, {"scale": "replicas", "autoscale": "policy", "update": "image", "start": "", "stop": "",
                      "restart": "", "rollback": "revision", "status": "", "metrics": "", "instances": "",
                      "metrics_push": "name value"}),
        "instance": (instance, {"status": "", "metrics": "", "machine": "", "logs": "follow", "exec": "command",
                                "restart": "", "drain": ""}),
        "volume": (volume, {"status": "", "resize": "size"}),
        "run": (run, {"status": "", "logs": "", "wait": "timeout"}),
        "Blueprint": (nca.Blueprint, {"load": "path", "from_dict": "data", "save": "path", "to_dict": "", "validate": ""}),
        "Credentials": (nca.Credentials, {"load": "profile", "from_token": "token ca"}),
        "HealthCheck": (nca.HealthCheck, {"http": "path port interval timeout retries", "tcp": "port interval timeout retries",
                                        "exec": "command interval timeout retries"}),
        "Image": (nca.Image, {"with_tag": "tag", "with_digest": "digest"}),
        "Metric": (nca.Metric, {"cpu": "target", "memory": "target", "custom": "name target"}),
    }


def check_reference(owners):
    for location, (owner, methods) in owners.items():
        for name, reference in methods.items():
            method = getattr(owner, name, None)
            observed = None
            extras = []
            if callable(method):
                signature = inspect.signature(method)
                parameters = [p for p in signature.parameters.values() if p.name not in ("self", "cls")]
                required = reference.split()
                observed = [p.name for p in parameters if p.name in required or
                            (p.default is p.empty and p.kind not in (p.VAR_KEYWORD, p.VAR_POSITIONAL))]
                extras = [p.name for p in parameters if p.name not in observed]
            yield f"{location}.{name}", reference.split(), observed, extras
