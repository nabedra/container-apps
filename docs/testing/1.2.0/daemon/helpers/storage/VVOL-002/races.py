#!/usr/bin/env python3
"""Race a reviewed local adoption against disposal through separate voters."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import random
from threading import Barrier
import time
from uuid import uuid4

from nabedra_container_apps import App, Volume

from callbacks import containers, poll
from retained import find_volumes, get_file
from v3_fixture import Http, IMAGE, VOTERS, code, emit, spec, start_fixture


def schedule(seed, prefix):
    rng = random.Random(seed)
    voters = rng.sample(VOTERS, 2)
    adopt_host, dispose_host = map(Http, voters)
    name = f"{prefix}-{seed}"
    sentinel = f"synthetic-race-{seed}"
    expected_hash = sha256(sentinel.encode()).hexdigest()
    app = App(
        name, image=IMAGE, port=None, reserved_cpu=0.1, reserved_memory="16Mi", stop_timeout="1s",
        command=["sh", "-ec", '[ -s /data/sentinel ] || printf %s "$1" >/data/sentinel; sync; exec sleep 900',
                 "sentinel", sentinel],
        volumes={"/data": Volume("disk", type="local", size="16Mi")},
    )
    body = {"resources": [spec("app", app)]}
    deploy = adopt_host.ok("POST", "deploy", body)
    active, = poll(lambda: find_volumes(adopt_host, name))
    volume = active["volume_id"]
    home = f"m{int(active['machine_id'])}"
    file = f"/var/lib/nca/volumes/{name}/disk/main/0.{volume}/sentinel"
    poll(lambda: get_file(home, file) == expected_hash)
    adopt_host.ok("DELETE", f"apps/{name}")
    poll(lambda: not containers(name))
    adopt = {**body, "adopt": [volume]}
    preview = poll(lambda: adopt_host.ok("POST", "deploy", {**adopt, "dry_run": True}))
    adoption = {**adopt, "review_token": preview["review_token"]}
    gate = Barrier(2)
    delays = [rng.random() / 25, rng.random() / 25]

    def call(http, delay, method, path, body=None):
        gate.wait(5)
        time.sleep(delay)
        return http.call(method, path, body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        proposed = pool.submit(call, adopt_host, delays[0], "POST", "deploy", adoption)
        deleting = pool.submit(call, dispose_host, delays[1], "DELETE", f"volumes/{volume}")
        a = proposed.result()
        d = deleting.result()
    assert (a[0], d[0]) in ((200, 409), (409, 202)), (a, d)

    if a[0] == 200:
        result, = find_volumes(adopt_host, name)
        assert result["volume_id"] == volume
        assert result["machine_id"] == active["machine_id"]
        assert result["app_incarnation"] == active["app_incarnation"]
        assert get_file(home, file) == expected_hash
        winner = "adoption"
        independent_cleanup = adopt_host.ok("DELETE", f"apps/{name}")
        assert independent_cleanup["removed"]
        poll(lambda: not containers(name))
        poll(lambda: dispose_host.ok("DELETE", f"volumes/{volume}"))
    else:
        assert adopt_host.call("GET", f"apps/{name}")[0] == 404
        winner = "disposal"
    poll(lambda: adopt_host.call("GET", f"volumes/{volume}")[0] == 404)
    assert get_file(home, file) is None
    emit("adoption versus disposal", seed=seed, volume=volume, voters=voters, delays_s=delays,
         initial_revision=deploy["revision"], winner=winner, sha256=expected_hash,
         adoption={"status": a[0], "error": code(a[1]), "request_id": a[2]},
         disposal={"status": d[0], "error": code(d[1]), "request_id": d[2]})
    return winner


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=50)
    args = parser.parse_args()
    assert 1 <= args.count <= 50
    start_fixture()
    prefix = f"vvol-race-{uuid4().hex[:8]}"
    with ThreadPoolExecutor(max_workers=5) as pool:
        outcomes = list(pool.map(lambda seed: schedule(seed, prefix), range(34001, 34001 + args.count)))
    emit("race totals", adoption=outcomes.count("adoption"), disposal=outcomes.count("disposal"))


if __name__ == "__main__":
    main()
