"""PYCMP-007: ten deliberate type mistakes in 1.2.2 forms. Every marked line must be reported by both
checkers; the file is only type-checked, never run. The record's 1.1 examples are translated with the
reading table: `PodSpec(image=None)` is `App(..., image=None)` (the flat field), `apps.deploy("x")` is
`cluster.deploy("x")`.
"""

from __future__ import annotations

import datetime as dt

from nabedra_container_apps import App, Autoscale, Cluster


def mistakes(cluster: Cluster, key: str) -> None:
    App(1)  # M01
    App("x", image="nginx", scale="3")  # M02
    App("x", image=None)  # M03
    Autoscale(1, 10)  # M04
    cluster.deploy("x")  # M05
    cluster.apps.remove("x", True)  # M06
    Cluster("https://h:7400", key)  # M07
    _wrong: list[App] = cluster.jobs.list()  # M08
    cluster.apps.get(1)  # M09
    _total = cluster.usage.costs(dt.date(2026, 1, 1), dt.date(2026, 1, 31))[0].total + 1.5  # M10
