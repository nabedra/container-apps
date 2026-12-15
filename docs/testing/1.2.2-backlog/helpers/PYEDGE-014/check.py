#!/usr/bin/env python3
"""PYEDGE-014: construction is lazy and the context manager closes (Python SDK, 1.2.2).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

Expectations come from the record, not from the SDK source.
  A  audit hook on, no server involved: 100 constructions (34 unreachable host, 33 wrong key, 33
     valid key) must raise nothing and record 0 ``socket.*`` events and 0 ``open`` events. The hook
     is shown to be alive (it counts a real ``open`` and the sockets of a first call).
  B  scripted endpoint (shared/endpoint.py): after construction the endpoint has seen nothing (no
     request, no connection, no name lookup); the first request of a first call is GET /v3/info
     and nothing precedes it. A key the server rejects (401 on /v3/info) and an unreachable
     endpoint construct without error and fail at the first call (AuthenticationError,
     TransportError).
  C  ``with``: binds the object ``__enter__`` returns; a block that raises KeyError propagates
     exactly that exception object, and afterwards every call of a list of 26 raises
     TransportError without reaching the endpoint; the same after a normal exit; ``__exit__``
     returns a false value.
  D  a call blocked on a silent listener (accepts TCP, never answers; the call is in the TLS
     handshake) and a call blocked on a scripted endpoint that never answers a request end with
     TransportError within 2 s of ``close()`` called from a second thread.
Exit 0 when all hold.
"""

import argparse
import hashlib
import socket
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, error, ok, stall, use_sdk  # noqa: E402

EVENTS, ACTIVE = [], [False]


def _hook(name, args):
    if ACTIVE[0] and (name.startswith("socket.") or name == "open"):
        EVENTS.append((name, repr(args)[:160]))


sys.addaudithook(_hook)
nca = use_sdk()
E = nca.errors


def tree_hash(src: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


STATUS = {"id": None, "name": "t", "revision": 1, "leader_id": None, "voter_ids": [], "quorum_available": True,
          "machine_count": 0, "app_count": 0, "pod_count": 0}


def calls(c):
    """26 calls over the cluster and its collections (ids are placeholders; nothing is scripted for them)."""
    return [
        ("status", lambda: c.status()), ("resources", lambda: c.resources()), ("metrics", lambda: c.metrics()),
        ("watch", lambda: list(c.watch())),
        ("apps.list", lambda: c.apps.list()), ("apps.get", lambda: c.apps.get("a")),
        ("apps.status", lambda: c.apps.status("a")), ("apps.start", lambda: c.apps.start("a")),
        ("apps.stop", lambda: c.apps.stop("a")), ("apps.history", lambda: c.apps.history("a")),
        ("machines.list", lambda: c.machines.list()), ("machines.get", lambda: c.machines.get("m")),
        ("machine_scale.get", lambda: c.machine_scale.get()),
        ("secrets.list", lambda: c.secrets.list()), ("secrets.set", lambda: c.secrets.set("k", "v")),
        ("certificates.list", lambda: c.certificates.list()),
        ("volumes.list", lambda: c.volumes.list()), ("volumes.get", lambda: c.volumes.get("v")),
        ("jobs.list", lambda: c.jobs.list()), ("jobs.get", lambda: c.jobs.get("j")),
        ("jobs.run", lambda: c.jobs.run("j")), ("jobs.runs.get", lambda: c.jobs.runs.get("r")),
        ("tokens.list", lambda: c.tokens.list()), ("prices.get", lambda: c.prices.get()),
        ("webhooks.list", lambda: c.webhooks.list()), ("webhooks.get", lambda: c.webhooks.get("w")),
    ]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYEDGE-014"))
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    src = Path(nca.__file__).parent
    print(f"sdk {nca.__version__} from {src} tree sha256 {tree_hash(src)}")
    failures = []
    audit = []

    def fail(row, why):
        failures.append(f"{row}: {why}")
        print(f"FAIL {row}: {why}")

    ep = Endpoint(names=["cluster.example.com"])      # created, not started
    other = Endpoint()                                # only its (well-formed, foreign) key is used
    STATUS["id"] = ep.cluster_id
    try:
        # ---- A: 100 constructions under the audit hook ------------------------------------------
        kinds = [("unreachable host", lambda i: (["unreachable.invalid:7400", "192.0.2.1:7400", "127.0.0.1:1"][i % 3], ep.api_key)),
                 ("wrong key", lambda i: (f"127.0.0.1:{7400 + i}", other.api_key)),
                 ("valid key", lambda i: (f"https://cluster.example.com:{7400 + i}", ep.api_key))]
        built, errors, total = [], 0, 0
        ACTIVE[0] = True
        for i in range(100):
            kind, make = kinds[i % 3]
            endpoint, key = make(i)
            before = len(EVENTS)
            caught = None
            try:
                built.append(nca.Cluster(endpoint, api_key=key))
            except Exception as exc:  # noqa: BLE001
                caught = f"{type(exc).__name__}: {exc}"
                errors += 1
            events = EVENTS[before:]
            total += len(events)
            audit.append(f"{i + 1:3d} {kind:16s} {endpoint:42s} raised={caught} events={[e[0] for e in events]}")
            if caught:
                fail(f"A{i + 1} {kind} {endpoint}", f"construction raised {caught}")
            if events:
                fail(f"A{i + 1} {kind} {endpoint}", f"{len(events)} audit events: {events[:3]}")
        # the hook is alive: it counts a real open() and, below, the sockets of a first call
        before = len(EVENTS)
        with open(__file__, "rb"):
            pass
        if not any(name == "open" for name, _ in EVENTS[before:]):
            fail("hook", "an open() was not counted: the hook does not see open events")
        ACTIVE[0] = False
        for c in built:
            c.close()
        print(f"A: 100 constructions (34 unreachable host, 33 wrong key, 33 valid key): raised {errors}, "
              f"socket.* and open events {total}")
        audit.append(f"A total: constructions 100, raised {errors}, socket.* and open events {total}")

        # ---- B: the first request is the identity and version read ------------------------------
        ep.start()
        ep.on("GET", "/v3/cluster/status", ok(STATUS))
        ep.lookups.clear()
        with ep.redirect("cluster.example.com", 443):
            ACTIVE[0] = True
            before = len(EVENTS)
            cluster = nca.Cluster("https://cluster.example.com", api_key=ep.api_key)
            construct_events = len(EVENTS) - before
            time.sleep(0.4)                              # a lazy build would show a connection by now
            idle = (len(ep.log), ep._conns, len(ep.failed), len(ep.lookups))
            cluster.status()
            call_events = len(EVENTS) - before - construct_events
            ACTIVE[0] = False
            first = [(r.method, r.path) for r in ep.log]
            cluster.status()
            handshakes = sum(1 for r in ep.log if r.path == "/v3/info")
            cluster.close()
        print(f"B1: after construction: events {construct_events}, requests/connections/failed/lookups {idle}; "
              f"requests of the first call {first}; socket events during the first call {call_events}; "
              f"/v3/info requests after 2 calls {handshakes}")
        if construct_events or idle != (0, 0, 0, 0):
            fail("B1", f"construction was not silent: events {construct_events}, (requests, connections, failed, lookups) {idle}")
        if first != [("GET", "/v3/info"), ("GET", "/v3/cluster/status")]:
            fail("B1", f"requests of the first call: {first}")
        if call_events == 0:
            fail("B1", "the hook saw no socket event during the first call")
        if {(h, p) for h, p, _ in ep.lookups} != {("cluster.example.com", 443)}:
            fail("B1", f"lookups {ep.lookups}")
        if len(ep.log) < 2 or ep.log[0].at > ep.log[1].at or ep.log[0].conn != ep.log[1].conn:
            fail("B1", "the first two requests are out of order or on different connections")
        if handshakes != 1:
            fail("B1", f"{handshakes} /v3/info requests after two calls")

        ep.clear()
        ep.lookups.clear()
        ep.on("GET", "/v3/info", error(401, "unauthenticated", "the key is not accepted"))
        ep.on("GET", "/v3/cluster/status", ok(STATUS))
        conns = ep._conns                                # the connection counter is not reset by clear()
        rejected = nca.Cluster(ep.url, api_key=ep.api_key)
        time.sleep(0.3)
        quiet = len(ep.log) == 0 and ep._conns == conns
        try:
            rejected.status()
            got = "no error"
        except E.AuthenticationError as exc:
            got = f"AuthenticationError(code={exc.code})"
        except Exception as exc:  # noqa: BLE001
            got = f"{type(exc).__name__}: {exc}"
        order = [(r.method, r.path) for r in ep.log]
        rejected.close()
        print(f"B2: rejected key: constructed quietly {quiet}; first call -> {got}; requests {order}")
        if not quiet:
            fail("B2", "the endpoint saw a request or connection before the first call")
        if not got.startswith("AuthenticationError"):
            fail("B2", f"first call raised {got}")
        if not order or order[0] != ("GET", "/v3/info"):
            fail("B2", f"first request {order[:1]}")

        port = closed_port()
        unreachable = nca.Cluster(f"127.0.0.1:{port}", api_key=ep.api_key, timeout="2s")
        t0 = time.monotonic()
        try:
            unreachable.status()
            got = "no error"
        except E.TransportError as exc:
            got = f"TransportError({exc})"
        except Exception as exc:  # noqa: BLE001
            got = f"{type(exc).__name__}: {exc}"
        spent = time.monotonic() - t0
        unreachable.close()
        print(f"B3: unreachable 127.0.0.1:{port} (nothing listens): constructed without error; first call -> {got[:100]} after {spent:.2f}s")
        if not got.startswith("TransportError"):
            fail("B3", f"first call raised {got}")

        # ---- C: the context manager ---------------------------------------------------------------
        ep.clear()
        ep.on("GET", "/v3/cluster/status", ok(STATUS))
        marker = KeyError("boom")
        outer = nca.Cluster(ep.url, api_key=ep.api_key)
        caught, inside = None, None
        try:
            with outer as bound:
                inside = (bound is outer, bound.status().revision)
                raise marker
        except BaseException as exc:  # noqa: BLE001
            caught = exc
        sent = len(ep.log)
        detail = "nothing propagated out of the block" if caught is None else (
            f"raised {type(caught).__name__} is the raised object: {caught is marker}, args {caught.args}, "
            f"context {caught.__context__}, cause {caught.__cause__}")
        print(f"C1: with-block binds the same object {inside and inside[0]}; call inside worked (revision {inside and inside[1]}); {detail}")
        if not inside or not inside[0]:
            fail("C1", "the name bound by `with` is not the Cluster")
        if caught is not marker or type(caught) is not KeyError or caught.__context__ is not None or caught.__cause__ is not None:
            fail("C1", f"the block's exception did not propagate unchanged: {caught!r}")

        def after_close(label, cluster):
            bad = []
            listed = calls(cluster)
            for name, call in listed:
                try:
                    call()
                    bad.append(f"{name}: no error")
                except E.TransportError:
                    pass
                except BaseException as exc:  # noqa: BLE001
                    bad.append(f"{name}: {type(exc).__name__}: {exc}")
            reached = len(ep.log) - sent
            print(f"{label}: {len(listed) - len(bad)} of {len(listed)} calls raised TransportError; "
                  f"requests that reached the endpoint after close: {reached}; other outcomes: {bad}")
            if bad:
                fail(label, f"calls that did not raise TransportError: {bad}")
            if reached:
                fail(label, f"{reached} requests reached the endpoint after close")
            try:
                cluster.close()
            except Exception as exc:  # noqa: BLE001
                fail(label, f"a second close() raised {exc!r}")

        after_close("C2 after the raising block", outer)

        normal = nca.Cluster(ep.url, api_key=ep.api_key)
        with normal as bound:
            bound.status()
        sent = len(ep.log)
        after_close("C3 after the normal exit", normal)

        for label, args in (("exception", (KeyError, KeyError("x"), None)), ("normal", (None, None, None))):
            probe = nca.Cluster(ep.url, api_key=ep.api_key)
            result = probe.__exit__(*args)
            try:
                probe.status()
                state = "open"
            except E.TransportError:
                state = "closed"
            print(f"C4: __exit__ ({label}) returned {result!r}; cluster afterwards {state}")
            if result or state != "closed":
                fail("C4", f"__exit__({label}) returned {result!r}, cluster {state}")

        # ---- D: close() from a second thread ends a blocked call --------------------------------------
        def blocked(label, cluster, wait_blocked):
            outcome = {}

            def worker():
                try:
                    cluster.status()
                    outcome["error"] = "no error"
                except BaseException as exc:  # noqa: BLE001
                    outcome["error"] = f"{type(exc).__name__}: {exc}"
                    outcome["type"] = type(exc)
                outcome["end"] = time.monotonic()

            t = threading.Thread(target=worker, daemon=True)
            t_start = time.monotonic()
            t.start()
            wait_blocked()
            time.sleep(0.5)
            still = t.is_alive()
            t_close = time.monotonic()
            threading.Thread(target=cluster.close).start()
            t.join(10)
            took = outcome.get("end", float("inf")) - t_close
            print(f"{label}: call blocked for {t_close - t_start:.2f}s before close (still running: {still}); "
                  f"after close() from a second thread: {outcome.get('error')} in {took:.3f}s")
            if not still:
                fail(label, "the call was not blocked when close() was called")
            if outcome.get("type") is not E.TransportError:
                fail(label, f"ended with {outcome.get('error')}")
            if not took < 2.0:
                fail(label, f"ended {took:.3f}s after close(), limit 2 s")

        with socket.socket() as silent:
            silent.bind(("127.0.0.1", 0))
            silent.listen(8)
            accepted = []
            threading.Thread(target=lambda: accepted.append(silent.accept()[0]), daemon=True).start()
            c = nca.Cluster(f"127.0.0.1:{silent.getsockname()[1]}", api_key=ep.api_key)
            blocked("D1 silent listener", c, lambda: [time.sleep(0.05) for _ in range(100) if not accepted])
            print(f"D1: the listener accepted {len(accepted)} connection(s) and sent nothing")
            if len(accepted) != 1:
                fail("D1", f"{len(accepted)} connections accepted by the silent listener")
            for s in accepted:
                s.close()

        ep.clear()
        ep.on("GET", "/v3/cluster/status", stall(30))
        c = nca.Cluster(ep.url, api_key=ep.api_key)
        blocked("D2 endpoint that never answers a request", c,
                lambda: [time.sleep(0.05) for _ in range(100) if not any(r.path == "/v3/cluster/status" for r in ep.log)])
    finally:
        ep.stop()
        other.stop()
    (out / "audit.log").write_text("\n".join(audit) + "\n", encoding="utf-8")
    print(f"{'PASS' if not failures else 'FAIL'}: {len(failures)} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
