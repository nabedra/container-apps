#!/usr/bin/env python3
"""PYCOR-020, scripted part (see expectations.md): what `cluster.watch(events=..., cursor=...)` puts
on the wire, and that a stream which repeats and goes back is cut down to strictly increasing ids
after the cursor, for `for` and for `async for`. Scripted HTTPS endpoint of shared/endpoint.py, no daemon.

    python3 scripted.py            (SDK under test: $NCA_SDK_SRC, default sdk/python/src of this clone)
"""

import asyncio
import sys
import threading
from pathlib import Path
from urllib.parse import parse_qs

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, stream, use_sdk  # noqa: E402

nca = use_sdk()
T0 = 1_765_275_243_000
TYPES = ["app.updated", "pod.*", "*"]
SEQUENCE = [6, 7, 8, 8, 7, 9]  # a server that repeats and goes back; the watch starts after 7
fails: list[str] = []


def ok(label: str, cond: bool, text: str) -> None:
    print(f"{'OK  ' if cond else 'FAIL'} {label}: {text}")
    if not cond:
        fails.append(label)


def line(ep: Endpoint, i: int) -> bytes:
    import json
    return json.dumps({"id": i, "cursor": i, "type": "app.updated", "timestamp": T0 + i, "cluster_id": ep.cluster_id,
                       "app_id": "a", "machine_id": None, "data": {}}).encode()


def script(ep: Endpoint) -> None:
    ep.clear()
    ep.on("GET", "/v3/events", stream([line(ep, i) for i in SEQUENCE], end=True), stream([b""], end=False, hold=2.0))


def asked(ep: Endpoint) -> list[dict[str, list[str]]]:
    return [parse_qs(r.query) for r in ep.log if r.path == "/v3/events"]


def check(flavour: str, ep: Endpoint, got: list[int], tail: str) -> None:
    q = asked(ep)
    ok(f"{flavour}: ids yielded", got == [8, 9], f"{got}")
    ok(f"{flavour}: request 1 is follow=true, types as given, cursor 7",
       len(q) >= 1 and q[0].get("follow") == ["true"] and q[0].get("types") == [",".join(TYPES)] and q[0].get("cursor") == ["7"],
       f"{q[0] if q else None}")
    ok(f"{flavour}: after the stream ends the watch asks for the cursor of the last event", len(q) >= 2 and q[1].get("cursor") == ["9"],
       f"requests {len(q)}, second {q[1] if len(q) > 1 else None}")
    ok(f"{flavour}: it then keeps waiting until closed", tail == "stop", tail)


def run_sync(ep: Endpoint, cluster) -> None:
    script(ep)
    w = cluster.watch(events=TYPES, cursor=7)
    got = []
    for event in w:
        got.append(event.id)
        if len(got) == 2:
            break
    threading.Timer(1.0, w.close).start()
    try:
        next(w)
        tail = "event"
    except StopIteration:
        tail = "stop"
    check("sync", ep, got, tail)


def run_async(ep: Endpoint, cluster) -> None:
    async def go() -> tuple[list[int], str]:
        script(ep)
        w = cluster.watch(events=TYPES, cursor=7)
        got = []
        async for event in w:
            got.append(event.id)
            if len(got) == 2:
                break
        threading.Timer(1.0, w.close).start()
        try:
            await w.__anext__()
            return got, "event"
        except StopAsyncIteration:
            return got, "stop"
    got, tail = asyncio.run(go())
    check("async", ep, got, tail)


def main() -> int:
    print(f"sdk {nca.__version__} from {Path(nca.__file__).parent}")
    with Endpoint() as ep:
        with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
            run_sync(ep, cluster)
            run_async(ep, cluster)
    print(f"{'PASS' if not fails else 'FAIL'}: {len(fails)} failures")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
