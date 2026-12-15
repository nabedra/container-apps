#!/usr/bin/env python3
"""PYEDGE-013: endpoint strings are parsed and refused by fixed rules (Python SDK, 1.2.2).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

A table of 40 inputs, 18 accepted and 22 refused. Expectations come from the record, not from the
SDK source. Phase 1 (no server running, audit hook on): every refusal must raise ValidationError
with 0 ``socket.*`` audit events, a message that names the rule, and no userinfo in the message;
every accepted input must give the expected origin. Phase 2: every accepted input first request
goes to a scripted HTTPS endpoint (shared/endpoint.py): the resolver is patched in this process
only so that exactly the stated (host, port) reaches the endpoint, and the endpoint's log must
show GET /v3/info with that Host header and TLS server name as the first request. Two extra rows
outside the table connect to 127.0.0.1 and localhost without any patching. Exit 0 when all hold.
"""

import argparse
import hashlib
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, ok, use_sdk  # noqa: E402

# -- audit hook: counts socket.* events while ACTIVE ---------------------------------------------
EVENTS, ACTIVE = [], [False]


def _hook(name, args):
    if ACTIVE[0] and name.startswith("socket."):
        EVENTS.append(name)


sys.addaudithook(_hook)
nca = use_sdk()

H = "cluster.example.com"
# (input, expected origin, expected host, expected port): from the record's list of accepted forms.
ACCEPT = [
    ("https://cluster.example.com", "https://cluster.example.com:443", H, 443),
    ("https://cluster.example.com:7400", "https://cluster.example.com:7400", H, 7400),
    ("192.168.1.10:7400", "https://192.168.1.10:7400", "192.168.1.10", 7400),
    ("cluster.example.com", "https://cluster.example.com:7400", H, 7400),
    ("192.168.1.10", "https://192.168.1.10:7400", "192.168.1.10", 7400),
    ("[::1]", "https://[::1]:7400", "::1", 7400),
    ("[::1]:7400", "https://[::1]:7400", "::1", 7400),
    ("https://[::1]", "https://[::1]:443", "::1", 443),
    ("https://[::1]:7400", "https://[::1]:7400", "::1", 7400),
    ("https://cluster.example.com/", "https://cluster.example.com:443", H, 443),
    ("https://cluster.example.com:7400/", "https://cluster.example.com:7400", H, 7400),
    ("cluster.example.com:7400/", "https://cluster.example.com:7400", H, 7400),
    ("CLUSTER.EXAMPLE.COM", "https://cluster.example.com:7400", H, 7400),
    ("https://Cluster.Example.COM:7400", "https://cluster.example.com:7400", H, 7400),
    ("https://[FD00::A]:7400", "https://[fd00::a]:7400", "fd00::a", 7400),
    ("cluster.example.com:1", "https://cluster.example.com:1", H, 1),
    ("cluster.example.com:65535", "https://cluster.example.com:65535", H, 65535),
    ("https://CLUSTER.EXAMPLE.COM/", "https://cluster.example.com:443", H, 443),
]
# (input, words of which the message must contain at least one, userinfo parts that must not appear)
SCHEME = ("https", "scheme")
USERINFO = ("userinfo", "user information", "user info", "credential")
REFUSE = [
    ("http://cluster.example.com", SCHEME, ()),
    ("http://192.168.1.10:7400", SCHEME, ()),
    ("ftp://cluster.example.com", SCHEME, ()),
    ("ws://cluster.example.com", SCHEME, ()),
    ("tcp://cluster.example.com:7400", SCHEME, ()),
    ("https://svc-acct:hunter2xyz@cluster.example.com", USERINFO, ("hunter2xyz", "svc-acct")),
    ("svc-acct:hunter2xyz@cluster.example.com:7400", USERINFO, ("hunter2xyz", "svc-acct")),
    ("https://admin:s3cr3t-pw@[::1]:7400", USERINFO, ("s3cr3t-pw", "admin")),
    ("https://cluster.example.com?x=1", ("query",), ()),
    ("https://cluster.example.com#frag", ("fragment",), ()),
    ("https://cluster.example.com/api", ("path",), ()),
    ("", ("empty",), ()),
    (" ", ("whitespace",), ()),
    ("https://cluster example.com", ("whitespace",), ()),
    ("https://:7400", ("host",), ()),
    ("cluster.example.com:0", ("port",), ()),
    ("cluster.example.com:65536", ("port",), ()),
    ("cluster.example.com:abc", ("port",), ()),
    ("cluster.example.com:-1", ("port",), ()),
    (None, ("string",), ()),
    (7400, ("string",), ()),
    (b"https://cluster.example.com", ("string",), ()),
]
assert len(ACCEPT) == 18 and len(REFUSE) == 22


def authority(host, port):
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def tree_hash(src: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYEDGE-013"))
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    src = Path(nca.__file__).parent
    print(f"sdk {nca.__version__} from {src} tree sha256 {tree_hash(src)}")
    failures, rows = [], []

    def fail(row, why):
        failures.append(f"{row}: {why}")
        print(f"FAIL {row}: {why}")

    ep = Endpoint(names=[H, "192.168.1.10", "fd00::a"])  # created, not yet started: no server thread in phase 1
    try:
        # -- phase 1: parsing, refusals under the audit hook --------------------------------------
        actual = {}
        ACTIVE[0] = True
        for n, (text, origin, host, port) in enumerate(ACCEPT, 1):
            before = len(EVENTS)
            try:
                cluster = nca.Cluster(text, api_key=ep.api_key)
                got = cluster.endpoint
                cluster.close()
            except Exception as exc:  # noqa: BLE001
                got = f"{type(exc).__name__}: {exc}"
            events = len(EVENTS) - before
            actual[text] = got
            if got != origin:
                fail(f"A{n} {text!r}", f"endpoint {got!r}, expected {origin!r}")
            rows.append((f"A{n}", repr(text), origin, got, events, ""))
        refusal_events = 0
        for n, (text, words, secrets) in enumerate(REFUSE, 1):
            before = len(EVENTS)
            message, name, caught = None, None, None
            try:
                nca.Cluster(text, api_key=ep.api_key)
            except Exception as exc:  # noqa: BLE001
                caught = exc
                name = type(exc).__name__
                message = str(exc)
                shown = message + repr(exc) + "".join(traceback.format_exception(exc))
            events = len(EVENTS) - before
            refusal_events += events
            row = f"R{n} {text!r}"
            if name is None:
                fail(row, "accepted, expected ValidationError")
            elif not isinstance(caught, nca.errors.ValidationError):
                fail(row, f"raised {name}, expected ValidationError")
            else:
                if not any(w in message.lower() for w in words):
                    fail(row, f"message {message!r} names none of {words}")
                for secret in secrets:
                    if secret in shown:
                        fail(row, f"userinfo part {secret!r} appears in the error")
            if events:
                fail(row, f"{events} socket events: {EVENTS[before:]}")
            rows.append((f"R{n}", repr(text), "ValidationError", f"{name}: {message}", events, ""))
        ACTIVE[0] = False
        print(f"phase 1: {len(ACCEPT)} accepted, {len(REFUSE)} refused, socket events in the refusals: {refusal_events}")

        # every spelling of one endpoint gives an equal cluster.endpoint
        groups = {}
        for text, origin, *_ in ACCEPT:
            groups.setdefault(origin, []).append(actual[text])
        for origin, got in groups.items():
            if len(set(got)) != 1:
                fail(f"group {origin}", f"spellings differ: {got}")
        print("groups of spellings: " + "; ".join(f"{o} x{len(g)}" for o, g in groups.items()))

        # -- phase 2: the first request of every accepted input -----------------------------------
        ep.start()
        ACTIVE[0] = True
        status = {"id": ep.cluster_id, "name": "t", "revision": 1, "leader_id": None, "voter_ids": [],
                  "quorum_available": True, "machine_count": 0, "app_count": 0, "pod_count": 0}
        net_rows = []
        for n, (text, origin, host, port) in enumerate(ACCEPT, 1):
            ep.clear()
            ep.lookups.clear()
            ep.on("GET", "/v3/cluster/status", ok(status))
            error = None
            try:
                with nca.Cluster(text, api_key=ep.api_key) as cluster, ep.redirect(host, port):
                    cluster.status()
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
            first = ep.log[0] if ep.log else None
            pairs = {(h, p) for h, p, _ in ep.lookups}
            row = f"A{n} {text!r}"
            if error:
                fail(row, f"first call failed: {error}")
            if first is None:
                fail(row, "the endpoint received no request")
            else:
                if (first.method, first.target) != ("GET", "/v3/info"):
                    fail(row, f"first request was {first.method} {first.target}")
                if first.header("Host") != authority(host, port):
                    fail(row, f"Host header {first.header('Host')!r}, expected {authority(host, port)!r}")
                want_sni = None if host.replace(".", "").isdigit() or ":" in host else host
                if first.sni != want_sni:
                    fail(row, f"TLS server name {first.sni!r}, expected {want_sni!r}")
            if pairs != {(host, port)}:
                fail(row, f"resolver asked for {sorted(pairs)}, expected only {(host, port)}")
            net_rows.append((f"A{n}", repr(text), f"{host}:{port}", sorted(pairs), first and first.header("Host"),
                             first and first.sni, first and f"{first.method} {first.target}", len(ep.log)))
        phase2_events = len(EVENTS)
        if phase2_events == 0:
            fail("audit hook", "saw no socket event while connecting: the hook does not work")

        # two extra rows, no patching: the real loopback address and name
        extra = []
        for text, host in ((f"127.0.0.1:{ep.port}", "127.0.0.1"), (f"localhost:{ep.port}", "localhost")):
            ep.clear()
            ep.on("GET", "/v3/cluster/status", ok(status))
            error = None
            try:
                with nca.Cluster(text, api_key=ep.api_key) as cluster:
                    cluster.status()
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
            first = ep.log[0] if ep.log else None
            if error or first is None or first.header("Host") != f"{host}:{ep.port}":
                fail(f"unpatched {text}", f"error {error!r}, first request {first and first.header('Host')!r}")
            extra.append((text, first and first.header("Host"), first and first.sni))
        if ep.failed_connections:
            fail("connections", f"{ep.failed_connections} failed before a request: {ep.failed}")
        ACTIVE[0] = False
        print(f"phase 2: first requests {len(net_rows)} checked, socket events {phase2_events}, unpatched {extra}")

        with open(out / "table.tsv", "w", encoding="utf-8") as handle:
            handle.write("id\tinput\texpected\tactual\tsocket_events\n")
            for r in rows:
                handle.write("\t".join(str(c) for c in r[:5]) + "\n")
        with open(out / "first-requests.tsv", "w", encoding="utf-8") as handle:
            handle.write("id\tinput\tstated_host_port\tresolver_asked\thost_header\ttls_server_name\tfirst_request\trequests\n")
            for r in net_rows:
                handle.write("\t".join(str(c) for c in r) + "\n")
    finally:
        ep.stop()
    print(f"{'PASS' if not failures else 'FAIL'}: {len(failures)} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
