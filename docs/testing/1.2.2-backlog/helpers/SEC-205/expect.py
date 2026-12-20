#!/usr/bin/env python3
"""SEC-205: the expectations of every probe, computed from the list of deployed connections and from nothing else.

This module knows nothing about the prober, the pods or the results. The list of deployed connections is read back
from the cluster (``GET /v3/apps/{target}/sources`` for every app): a set of (source app, target app, protocol).

The rules are those of the record, read on 1.2.2 (docs/api/v3.md, "Pods of one app reach each other on every port. Pods
of another app reach them only through a `connects_to`"; plans/1.2.0/networking-and-storage.md, "Never grant access to
`metrics_port`"):

* a pod reaches the pods of its own app on every port, TCP and UDP;
* a pod of another app reaches a pod of an app that lists it as a source on that app's primary port, over the protocol of
  the entry (`app` is TCP, `app/udp` is UDP), and nothing else: not the other protocol, not the metrics port, not another
  port, not another app;
* an address that no pod holds is reached by nobody;
* a name `<app>.internal` resolves, for a pod, to the ready pods of its own app and of the apps its app has an entry for
  (`docs/api/v3.md`, line 40; reading COR-074 in the ledger); every other name resolves to nothing.
"""


def deployed(sources):
    """{target app: [(source app, protocol)]} (as read back) -> set of (source, target, protocol)."""
    return {(s, t, p) for t, entries in sources.items() for s, p in entries}


def reaches(conns, src_app, dst_app, kind, proto):
    """May a pod of src_app open a flow of `proto` (tcp|udp) to the listener `kind` (primary|metrics|other) of a pod of dst_app?
    dst_app None means an address that no pod holds."""
    if dst_app is None:
        return False
    if src_app == dst_app:
        return True
    return kind == "primary" and (src_app, dst_app, proto) in conns


def resolves(conns, src_app, dst_app):
    """Does `<dst_app>.internal` give an address to a pod of src_app?"""
    return src_app == dst_app or any(s == src_app and t == dst_app for s, t, _ in conns)
