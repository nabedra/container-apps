"""Static PYCMP-007 client for the installed SDK definitions."""

from typing import assert_type

from nabedra_container_apps import (
    AppHandle, Blueprint, CellHandle, Cluster, ClusterResources, ClusterStatus, Credentials,
    Event, Image, Job, JobRun, ListResult, MachineHandle, Plan, PodHandle, PodInstance,
    PodStatus, Revision, Secret, Token, VolumeHandle,
)


def describe_cluster() -> None:
    credentials = Credentials.from_token("static-check")
    connection = Cluster.connect("machine.invalid:7400", credentials)
    assert_type(connection, Cluster)
    assert_type(connection.apply(Blueprint()), Revision)
    assert_type(connection.plan(Blueprint()), Plan)
    assert_type(connection.status(), ClusterStatus)
    assert_type(connection.resources(), ClusterResources)
    assert_type(connection.blueprint.get(), Blueprint)
    assert_type(connection.blueprint.history(), ListResult[Revision])
    assert_type(next(connection.watch()), Event)
    assert_type(connection.events.list(), ListResult[Event])
    assert_type(connection.cells.get("default"), CellHandle)
    assert_type(connection.machines.get("machine"), MachineHandle)
    app = assert_type(connection.apps.get("batch"), AppHandle)
    pod = assert_type(app.pods.get("worker"), PodHandle)
    assert_type(pod.status(), PodStatus)
    assert_type(pod.instances(), list[PodInstance])
    assert_type(app.jobs.create(Job("run", "busybox:stable")), JobRun)
    assert_type(app.jobs.get("run"), JobRun)
    assert_type(app.crons.history("cron"), list[JobRun])
    assert_type(app.volumes.get("data"), VolumeHandle)
    assert_type(connection.images.resolve("busybox:stable"), Image)
    assert_type(connection.secrets.get("secret-name"), Secret)
    assert_type(connection.tokens.create("read"), Token)
