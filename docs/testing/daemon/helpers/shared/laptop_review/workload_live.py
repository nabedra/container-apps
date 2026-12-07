#!/usr/bin/env python3
"""Observe committed pod state and real Docker containers during workload races."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
from threading import Barrier
import time
import uuid

from concurrency_live import Fixture, emit


class ContractViolation(AssertionError):
    """A reached scenario violated a rubric condition."""


def verify(condition, observation):
    if not condition:
        raise ContractViolation(observation)


class Workloads(Fixture):
    def __init__(self, args):
        super().__init__(args)
        self.path = f"/v1/apps/{self.name}/pods/work"
        self.secret_path = f"/v1/secrets/{self.name}-key"

    def model(self, image, replicas, marker="initial", **fields):
        return {**self.pod("work", image, marker, replicas),
                "placement": {"strategy": "spread"}, **fields}

    def apply_body(self, pod, **app_fields):
        return {"apps": [{"name": self.name, "pods": [pod], **app_fields}]}

    def apply(self, pod, **app_fields):
        self.request(1, "PUT", "/v1/blueprint", self.apply_body(pod, **app_fields)).require(200)

    def resource(self):
        return self.request(1, "GET", self.path).require(200)

    def instances(self):
        return self.request(1, "GET", self.path + "/instances").require(200)["items"]

    def scale(self, count):
        return self.request(1, "POST", self.path + ":scale", {"replicas": count}).require(200)

    def runtime(self, app=None):
        selected = app or self.name

        def capture(node):
            output = self.cli(
                node, "docker", "ps", "--no-trunc", "--filter", "label=nca.alloc",
                "--format", '{{.Label "nca.alloc"}} {{.Label "nca.generation"}} {{.ID}} {{.Image}}',
            )
            result = []
            for line in output.splitlines():
                if line.startswith(f"{selected}/"):
                    key, generation, container, image = line.split()
                    result.append({"key": key, "generation": int(generation), "container": container,
                                   "image": image, "node": node})
            return result

        with ThreadPoolExecutor(max_workers=3) as pool:
            return [record for rows in pool.map(capture, range(1, 4)) for record in rows]

    def ready(self, replicas, generation=None, seconds=38):
        def match(rows):
            return len(rows) == replicas and all(
                r["status"].lower() == "ready" and (generation is None or r["generation"] == generation)
                for r in rows
            )

        return wait(self.instances, match, seconds)

    def digest_set(self):
        return {
            self.cli(r["node"], "docker", "inspect", "--format", "{{.Config.Image}}", r["container"])
            for r in self.runtime()
        }

    def fingerprints(self):
        report = []
        for r in self.runtime():
            fingerprint = self.cli(r["node"], "docker", "exec", r["container"], "sh", "-ec",
                                   'printf %s "$REVIEW_SECRET" | sha256sum')
            report.append({"generation": r["generation"], "sha256": fingerprint.split()[0], "key": r["key"]})
        return report


def wait(sample, condition, seconds):
    deadline = time.monotonic() + seconds
    latest = None
    while time.monotonic() < deadline:
        latest = sample()
        if condition(latest):
            return latest
        time.sleep(0.25)
    raise RuntimeError(f"precondition or progress not seen after {seconds}s: {latest}")


def apply_scale(f):
    f.apply(f.model(f.image, 1))
    f.ready(1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        for number in range(8):
            image = f.alt_image if number % 2 == 0 else f.image
            wanted = f.model(image, 1, f"revision-{number}")
            span, replies = f.race(pool, [
                (1, "PUT", "/v1/blueprint", f.apply_body(wanted), None),
                (2 + number % 2, "POST", f.path + ":scale", {"replicas": 2}, None),
            ])
            for outcome in replies:
                outcome.require(200)
            row = f.resource()
            spec = row["spec"]
            verify(spec["image"] == image and spec["env"] == wanted["env"], ("reverted spec", row))
            verify(spec["replicas"] in (1, 2), ("illegal final replicas", row))
            f.ready(spec["replicas"], row["generation"], seconds=44)
            actual = f.digest_set()
            verify(actual == {image}, ("running digest differs", number, sorted(actual), image))
            emit(round=number, release_span_ms=span, replicas=spec["replicas"], generation=row["generation"],
                 docker_image=sorted(actual), replies=[r.body for r in replies])


def scale_bursts(f):
    f.apply(f.model(f.image, 2))
    f.ready(2)
    generation = f.resource()["generation"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        for number in range(8):
            values = (0, 1, 3) if number % 2 else (2, 4, 5)
            span, replies = f.race(pool, [
                (node, "POST", f.path + ":scale", {"replicas": value}, None)
                for node, value in zip((1, 2, 3), values)
            ])
            for outcome in replies:
                outcome.require(200)
            row = f.resource()
            replicas = row["spec"]["replicas"]
            verify(replicas in values and row["generation"] == generation, row)
            if replicas:
                f.ready(replicas, generation, seconds=35)
                rows = f.runtime()
            else:
                rows = wait(f.runtime, lambda rows: not rows, 31)
            verify(sorted(r["key"] for r in rows) == [f"{f.name}/work/{i}" for i in range(replicas)],
                   ("final Docker ordinals", replicas, rows))
            emit(round=number, release_span_ms=span, selected=replicas, generation=generation, docker=rows)


def deletion(f):
    f.apply(f.model(f.image, 6))
    f.ready(6)
    f.request(1, "PUT", f.path, f.model(f.alt_image, 6, "rollout")).require(200)
    with ThreadPoolExecutor(max_workers=2) as pool:
        span, responses = f.race(pool, [
            (2, "DELETE", f.path, None, None),
            (3, "POST", f.path + ":scale", {"replicas": 7}, None),
        ])
    responses[0].require(200, 204)
    observed_delete = time.monotonic()
    verify(responses[1].status in (200, 404), responses[1].body)
    late = f.request(1, "POST", f.path + ":scale", {"replicas": 8})
    verify(late.status == 404, ("late scale", late.status, late.body))
    try:
        wait(f.runtime, lambda rows: not rows, 31)
    except RuntimeError:
        remaining = f.runtime()
        observed_after_s = time.monotonic() - observed_delete
        verify(not remaining, {"elapsed_after_delete_ack_s": observed_after_s, "remaining_containers": remaining})
    f.request(1, "POST", f.path.rsplit("/", 1)[0], f.model(f.alt_image, 1, "recreated")).require(200)
    f.ready(1)
    verify(f.digest_set() == {f.alt_image}, f.runtime())
    emit(release_span_ms=span, racing_statuses=[r.status for r in responses], late_scale=late.status,
         recreated=f.runtime())


def isolation(f):
    other = f.name + "-other"
    pod = f.model(f.image, 1, placement={"isolation": "app"})
    requests = [
        (1, "PUT", "/v1/blueprint", f.apply_body(pod), None),
        (2, "PUT", "/v1/blueprint", {"apps": [{"name": other, "pods": [pod]}]}, None),
    ]
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            span, replies = f.race(pool, requests)
        for reply in replies:
            reply.require(200)

        def check(pair):
            left, right = pair
            verify(not ({r["node"] for r in left} & {r["node"] for r in right}), pair)
            return len(left) == len(right) == 1

        left, right = wait(lambda: (f.runtime(), f.runtime(other)), check, 65)
        emit(release_span_ms=span, left=left, right=right)
    finally:
        f.request(1, "DELETE", f"/v1/apps/{other}")


def stateless_rollout_scale(f):
    f.apply(f.model(f.image, 5))
    f.ready(5)
    blocked = {"type": "exec", "command": ["test", "-e", "/review-release-ready"], "interval": "1s"}
    f.request(1, "PUT", f.path, f.model(f.alt_image, 5, "rollout", readiness=blocked)).require(200)
    generation = f.resource()["generation"]
    overlapping = wait(f.runtime, lambda rows: len(rows) == 6 and
                       any(r["generation"] == generation for r in rows), 38)
    f.scale(2)
    changed = f.resource()
    runtime = f.runtime()
    emit(before=overlapping, replicas=changed["spec"]["replicas"], immediately_after=runtime,
         committed_instances=f.instances())
    verify(changed["spec"]["replicas"] == 2, changed)
    verify(len(runtime) <= 3, ("Docker count exceeded committed replicas plus 1", len(runtime), 2))
    f.scale(6)


def stateful_rollout_scale(f):
    volume = {"name": "store", "type": "persistent", "scope": "pod", "size": "16Mi"}
    pod = f.model(f.image, 3, mounts=[{"volume": "store", "path": "/srv/review"}])
    f.apply(pod, volumes=[volume])
    f.ready(3)
    before = f.runtime()
    f.request(1, "PUT", f.path, {**pod, "image": f.alt_image}).require(200)
    generation = f.resource()["generation"]
    f.scale(1)
    f.scale(3)

    def check(rows):
        verify(all(count == 1 for count in Counter(r["key"] for r in rows).values()), rows)
        return len(rows) == 3 and all(r["generation"] == generation for r in rows)

    after = wait(f.runtime, check, 65)
    emit(before=before, after=after)


def secret_trial(f, two_writers):
    def put(value, node, key=None, barrier=None):
        return f.request(node, "PUT", f.secret_path, {"value": value}, idempotency_key=key, barrier=barrier)

    def digest(value):
        return hashlib.sha256(value.encode()).hexdigest()

    initial = uuid.uuid4().hex
    put(initial, 1).require(200)
    sleep = ["sh", "-ec", "sleep 800"]
    f.apply(f.model(f.image, 3, command=sleep), secrets={"REVIEW_SECRET": f.secret_path.rsplit("/", 1)[-1]})
    f.ready(3)
    before = f.fingerprints()
    verify({row["sha256"] for row in before} == {digest(initial)}, before)
    known = {digest(initial)}
    if two_writers:
        inputs = [[uuid.uuid4().hex for _ in range(20)] for _ in range(2)]
        known.update(digest(x) for client in inputs for x in client)
        barrier = Barrier(2)

        def client(index):
            reported = []
            for value in inputs[index]:
                key = uuid.uuid4().hex
                dispatched, response = put(value, index + 1, key, barrier)
                reply = response.require(200)
                reported.append((key, reply["version"], digest(value), time.monotonic(), dispatched))
            return reported

        with ThreadPoolExecutor(max_workers=2) as pool:
            reported = [entry for result in pool.map(client, (0, 1)) for entry in result]
        final_ack = max(item[3] for item in reported)
        version = lambda: f.request(1, "GET", f.secret_path).require(200)["version"]
        try:
            stored = wait(version, lambda current: current >= 41, 5)
        except RuntimeError:
            stored = version()
        verify(stored == 41, ("wrong version after forty successful writes", stored))
        # A handler reports the version it reads after proposing, which may be a
        # concurrent command's version. Find the committed proposals in Raft order.
        name = f.secret_path.rsplit("/", 1)[-1]
        sql = ("SELECT idx, (SELECT atom FROM json_tree(CAST(entry AS TEXT)) "
               "WHERE key='key' AND path LIKE '%.idempotency' LIMIT 1) FROM log "
               "WHERE EXISTS (SELECT 1 FROM json_tree(CAST(entry AS TEXT)) "
               f"WHERE key='name' AND atom='{name}' AND path LIKE '%.command') ORDER BY idx")
        keys = {record[0]: record[2] for record in reported}
        committed = []
        for line in f.cli(1, "sqlite3", "-readonly", "/var/lib/nca/raft.db", sql).splitlines():
            index, _, key = line.partition("|")
            if key in keys:
                committed.append((int(index), keys[key]))
        emit(final_secret_version=stored, reported_versions=[r[1] for r in reported],
             pair_release_span_ms=[abs(reported[n][4] - reported[n + 20][4]) / 1e6 for n in range(20)],
             committed_index_hash_pairs=committed)
        if len(committed) != 40:
            raise RuntimeError(f"only {len(committed)} of forty secret writes remain visible in Raft")
        final_hash = committed[-1][1]
    else:
        readiness = {"type": "exec", "command": ["test", "-e", "/review-release-ready"], "interval": "1s"}
        f.request(1, "PUT", f.path, f.model(f.alt_image, 3, "rollout", readiness=readiness,
                                            command=sleep)).require(200)
        rollout = f.resource()["generation"]
        overlapping = wait(f.runtime, lambda rows: any(r["generation"] == rollout for r in rows)
                           and any(r["generation"] != rollout for r in rows), 45)
        before.extend(f.fingerprints())
        emit(rollout_before_rotation=overlapping, old_generation_hashes=before)
        rotated = uuid.uuid4().hex
        put(rotated, 2).require(200)
        known.add(digest(rotated))
        final_hash = digest(rotated)
        final_ack = time.monotonic()

    latest = f.resource()["generation"]
    by_generation = {}

    def check(rows):
        for row in rows:
            by_generation.setdefault(row["generation"], set()).add(row["sha256"])
        verify(all(len(values) == 1 and values <= known for values in by_generation.values()),
               {generation: sorted(values) for generation, values in by_generation.items()})
        return len(rows) == 3 and all(row["generation"] == latest for row in rows)

    check(before)
    latest_rows = []
    first_complete_s = None
    while True:
        try:
            if not two_writers:
                for container in f.runtime():
                    if container["generation"] == latest:
                        f.cli(container["node"], "docker", "exec", container["container"],
                              "touch", "/review-release-ready")
            latest_rows = f.fingerprints()
        except Exception as error:
            # A container can retire between listing and exec. Keep sampling and
            # retain the failed sample so an unreadable deadline stays inconclusive.
            emit(hash_sample_unavailable=type(error).__name__, elapsed_after_ack_s=time.monotonic() - final_ack)
            latest_rows = None
        elapsed = time.monotonic() - final_ack
        if latest_rows is not None:
            if check(latest_rows) and {r["sha256"] for r in latest_rows} == {final_hash}:
                first_complete_s = elapsed
                break
            emit(elapsed_after_ack_s=elapsed, generation_hashes=latest_rows)
        if elapsed >= (91 if two_writers else 54):
            break
        time.sleep(0.5)
    emit(before=before, after=latest_rows, current_generation=latest, expected_sha256=final_hash,
         elapsed_after_ack_s=elapsed, first_complete_s=first_complete_s)
    if two_writers:
        if latest_rows is None or (first_complete_s is not None and first_complete_s > 91):
            raise RuntimeError("could not resolve container hashes at the 91 s boundary")
        verify(first_complete_s is not None, ("absolute convergence bound exceeded", elapsed, latest_rows))
    elif first_complete_s is None:
        raise RuntimeError("same-generation comparisons completed but the final cohort did not start")


CASES = {
    "CON-007": apply_scale, "CON-008": scale_bursts, "CON-009": deletion,
    "CON-011": isolation, "CON-014": stateless_rollout_scale, "CON-015": stateful_rollout_scale,
    "CON-018": lambda f: secret_trial(f, False), "CON-019": lambda f: secret_trial(f, True),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("row", choices=CASES)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--hosts", nargs=3, required=True)
    parser.add_argument("--ca", type=Path, required=True)
    parser.add_argument("--admin-file", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--alt-image", required=True)
    args = parser.parse_args()
    fixture = Workloads(args)
    started = time.monotonic()
    emit(row=args.row, app=fixture.name, hosts=fixture.hosts)
    try:
        status = fixture.request(1, "GET", "/v1/status").require(200)
        assert len(status["voters"]) == 3
        CASES[args.row](fixture)
        emit(result="observed")
    except ContractViolation as error:
        emit(result="counterexample", detail=repr(error))
        raise
    finally:
        try:
            fixture.request(1, "DELETE", f"/v1/apps/{fixture.name}").require(200, 204, 404)
            if args.row in ("CON-018", "CON-019"):
                fixture.request(1, "DELETE", fixture.secret_path).require(200, 204, 404)
        finally:
            emit(total_elapsed_s=time.monotonic() - started)


if __name__ == "__main__":
    main()
