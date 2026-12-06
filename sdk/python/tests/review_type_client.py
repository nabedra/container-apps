"""Static PYCMP-007 client for the installed SDK definitions."""

from typing import assert_type

from nabedra_container_apps import Blueprint, Cluster, Credentials, Event, Job, JobRun, Plan, Revision


def describe_cluster() -> None:
    credentials = Credentials.from_token("static-check")
    connection = Cluster.connect("machine.invalid:7400", credentials)
    assert_type(connection, Cluster)
    assert_type(connection.apply(Blueprint()), Revision)
    assert_type(connection.plan(Blueprint()), Plan)
    assert_type(next(connection.watch()), Event)
    assert_type(connection.apps.get("batch").jobs.create(Job("run", "busybox:stable")), JobRun)
