"""Check 100 CAS rounds through the installed CLI on three scripts/live machines."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import random
import re
import subprocess
import time


def blueprint(marker, reversed_order=False):
    apps = [{"name": "con006", "env": {"CON006": marker}}, {"name": "canonical-order"}]
    return {"apps": apps[::-1] if reversed_order else apps}


def marker(bp):
    return next(app["env"]["CON006"] for app in bp["apps"] if app["name"] == "con006")


CAS_CONFLICT = re.compile(
    r"expected revision (\d+), current is (\d+) \(G20_NoLostUpdate\)(?: \(request [^)]+\))?"
)


def revision_conflict(result, expected):
    if expected is None or result.returncode != 1 or result.stdout.strip():
        return False
    try:
        error = json.loads(result.stderr)["error"]
        if error["code"] != "conflict":
            return False
        match = CAS_CONFLICT.fullmatch(error["message"])
    except (ValueError, KeyError, TypeError):
        return False
    return match is not None and int(match[1]) == expected and int(match[2]) > expected


class Live:
    def __init__(self, prefix):
        self.prefix = prefix

    def cli(self, node, *args, body=None, expected_revision=None):
        result = subprocess.run(
            ["docker", "exec", "-i", f"{self.prefix}-m{node}", "nca", "--json", *args],
            input=None if body is None else json.dumps(body),
            text=True,
            capture_output=True,
            timeout=60,
        )
        if result.returncode:
            if revision_conflict(result, expected_revision):
                return None
            raise RuntimeError(f"m{node} {args}: {result.returncode} {result.stderr.strip()}")
        return json.loads(result.stdout)

    def apply(self, node, bp, revision=None):
        expected = () if revision is None else ("--expected-revision", str(revision))
        response = self.cli(
            node, "blueprint", "apply", "/dev/stdin", *expected, body=bp, expected_revision=revision
        )
        return None if response is None else response["revision"]

    def rollback(self, node, target, revision=None):
        expected = () if revision is None else ("--expected-revision", str(revision))
        response = self.cli(
            node, "blueprint", "rollback", str(target), *expected, expected_revision=revision
        )
        return None if response is None else response["revision"]

    def converged(self, revision):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            status = self.cli(1, "cluster", "status")
            if status["revision"] > revision:
                raise RuntimeError(f"unexpected advancing revision: {status}")
            if (
                len(status["voters"]) == 3
                and status["machines"] == 3
                and status["revision"] == revision
            ):
                return status
            time.sleep(0.1)
        raise TimeoutError(f"three voters did not converge to revision {revision}")


def verify_round(cluster, pool, rng, round_number, history):
    revision = len(history) - 1
    variant = round_number % 5
    rollback = round_number >= 50
    guard = None if variant == 4 else revision
    left, right = rng.sample((1, 2, 3), 2)
    a = history[-1] if variant in (1, 2, 3) else f"round-{round_number}-a"
    target = revision if variant in (1, 2, 3) else 1
    b = history[target] if rollback else (
        history[-1] if variant == 1 else f"round-{round_number}-b"
    )

    def send_a():
        return cluster.apply(left, blueprint(a, True), guard)

    def send_b():
        if rollback:
            return cluster.rollback(right, target, guard)
        return cluster.apply(right, blueprint(b), guard)

    if variant == 2:
        left_result, right_result = send_a(), send_b()
    elif variant == 3:
        right_result, left_result = send_b(), send_a()
    else:
        first, second = pool.submit(send_a), pool.submit(send_b)
        left_result, right_result = first.result(), second.result()

    outcomes = left_result, right_result
    if variant == 0:
        assert outcomes in ((revision + 1, None), (None, revision + 1)), outcomes
        history.append(a if left_result is not None else b)
    elif variant == 1 and not rollback:
        assert outcomes == (revision, revision), outcomes
    elif variant == 1:
        assert outcomes in ((revision, revision + 1), (None, revision + 1)), outcomes
        history.append(b)
    elif variant == 2:
        assert outcomes == (revision, revision + 1), outcomes
        history.append(b)
    elif variant == 3:
        assert outcomes == (None, revision + 1), outcomes
        history.append(b)
    else:
        assert set(outcomes) == {revision + 1, revision + 2}, outcomes
        history.extend((a, b) if left_result < right_result else (b, a))

    status = cluster.converged(len(history) - 1)
    live = marker(cluster.cli(1, "blueprint", "get"))
    assert live == history[-1], (live, history[-1])
    rows = cluster.cli(1, "blueprint", "history")["items"]
    expected = list(enumerate(history))[1:]
    actual = [(row["revision"], marker(row["blueprint"])) for row in rows]
    assert actual == expected, (actual, expected)
    print(json.dumps({
        "round": round_number,
        "pair": "apply/rollback" if rollback else "apply/apply",
        "variant": variant,
        "ingress": [left, right],
        "before": revision,
        "results": outcomes,
        "after": status["revision"],
        "voters": status["voters"],
        "marker": live,
    }), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True, help="prefix of the three live machines")
    args = parser.parse_args()
    cluster = Live(args.prefix)
    rng = random.Random(6006)
    cluster.converged(0)
    assert cluster.apply(1, blueprint("start")) == 1
    history = [None, "start"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        for i in range(100):
            try:
                verify_round(cluster, pool, rng, i, history)
            except Exception as exc:
                raise RuntimeError(f"CON-006 live round {i}") from exc
    print(json.dumps({"result": "pass", "seed": 6006, "rounds": 100, "voters": 3}), flush=True)


if __name__ == "__main__":
    main()
