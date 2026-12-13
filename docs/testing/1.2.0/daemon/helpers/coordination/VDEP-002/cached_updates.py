#!/usr/bin/env python3
"""Time cached app updates through a follower and check the scoped batch contract."""

import math
import statistics
import time
from uuid import uuid4

from nabedra_container_apps import App
from nabedra_container_apps.errors import ContainerAppsError

from v3_fixture import FIXTURE, SUBNET, MutableTag, emit, equal, follower, sdk, snapshot


def main():
    assert (FIXTURE, SUBNET) == ("nca-v3check", "172.31.238")
    prefix = f"cached-{uuid4().hex[:8]}"
    tag = MutableTag(prefix)
    pinned = tag.set(0)
    names = [f"{prefix}-{i}" for i in range(10)]
    node = follower()
    with sdk(node) as cluster:
        start = cluster.status()
        assert len(start.voter_ids) == 3 and start.machine_count == 4 and start.quorum_available
        assert start.app_count == 0
        token = None

        def deployable(names, value):
            return [App(name, image=tag.image, scale=0, command=["true", value]) for name in names]

        def verify_pins(names):
            for name in names:
                assert cluster.apps.history(name)[0].resolved_images[tag.image].endswith("@" + pinned)

        try:
            initial_reads = tag.reads()
            receipt = cluster.deploy(*deployable(names, "initial"))
            assert tag.reads() - initial_reads == 1
            moved = tag.set(1)
            assert moved != pinned
            cached_reads = tag.reads()

            for size in (1, 10):
                samples = []
                selected = names[:size]
                for index in range(35):
                    change = deployable(selected, f"cached-{size}-{index}")
                    revision = receipt.revision
                    started = time.perf_counter_ns()
                    receipt = cluster.deploy(*change)
                    elapsed = (time.perf_counter_ns() - started) / 1e6
                    assert receipt.revision == revision + 1 and len(receipt.changes) == size
                    if index >= 5:
                        samples.append(round(elapsed, 3))
                verify_pins(selected)
                assert tag.reads() == cached_reads
                assert follower() == node, "follower endpoint changed during measurement"
                emit("cached follower updates", apps=size, endpoint=node, warmups=5, samples_ms=samples,
                     median_ms=statistics.median(samples), p95_ms=sorted(samples)[math.ceil(.95 * len(samples)) - 1],
                     max_ms=max(samples), pin=pinned, moved=moved, tag_reads=0,
                     last_receipt=receipt.id, last_revision=receipt.revision)

            allowed = names[:2]
            token = cluster.tokens.create(scope="deploy", expires_in="10m",
                                          workloads=[f"app/{name}" for name in allowed])
            with sdk(node, token.value) as scoped:
                expected = deployable(allowed, "scoped-positive")
                previous = cluster.status().revision
                receipt = scoped.deploy(*expected)
                assert receipt.revision == previous + 1 and len(receipt.changes) == len(expected)
                assert [cluster.apps.get(name) for name in allowed] == expected
                verify_pins(allowed)
                emit("scoped matching update committed", endpoint=node, apps=len(expected),
                     receipt=receipt.id, revision=receipt.revision)

                mixed = names[:3]
                before = snapshot(cluster, mixed)
                try:
                    scoped.deploy(*deployable(mixed, "scoped-mixed"))
                except ContainerAppsError as error:
                    assert error.status == 403 and error.code == "forbidden", error
                    equal(before, snapshot(cluster, mixed), "partially scoped deployment")
                    assert tag.reads() == cached_reads
                    emit("partially scoped batch refused", endpoint=node, allowed_apps=2, outside_scope=1,
                         status=error.status, code=error.code, request_id=error.request_id,
                         revision=before["status"]["revision"],
                         event_count=len(before["events"]), state_unchanged=True, tag_reads=0)
                else:
                    raise AssertionError("partially scoped deployment was accepted")
        finally:
            if token:
                cluster.tokens.revoke(token.id)
            for name in names:
                cluster.apps.remove(name)


if __name__ == "__main__":
    main()
