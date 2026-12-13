#!/usr/bin/env python3
"""PYV-002 transport and trust matrix for the installed SDK, against scripted loopback listeners.

    python -s -P PYV-002-matrix.py CERTS_DIR [--variant NAME] [--wheel WHEEL] [--control san|v3]

CERTS_DIR comes from PYV-002-certs.py. The parent process starts one child interpreter per
environment variant (the variables have to be in place before the interpreter and `ssl` start),
the child runs the scenarios and prints one JSON line per observation. Exit status 0 means every
check held. With --control the same checks run against an isolated, patched copy of the package
(PYTHONPATH of the child, see PYV-002-controls.py) and exit status 0 means every targeted
assertion failed, as a control must.

Listener A is the endpoint; listener B is a second HTTPS listener with a valid leaf that must see
no connection at all (redirect target); listener P is a proxy stand-in. All bind 127.0.0.1.
"""

import argparse
import base64
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import sys
from threading import Lock, Thread
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

CLUSTER = "p302-scripted-cluster"
OTHER_CLUSTER = "p302-other-cluster"
IMAGE = "fixture.invalid/local/example:p302"
CASES = ("other_ca", "self_signed", "expired", "wrong_san", "system_ca")
PHASES = ("first use", "ordinary reconnect", "watch reconnect")
REDIRECTS = (301, 302, 303, 307, 308)
VARIANTS = ("baseline", "pythonhttpsverify0", "ssl-cert-file", "ssl-cert-dir", "proxy-vars",
            "unverified-default", "combined")
PROXY_NAMES = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
CLEARED = ("PYTHONHTTPSVERIFY", "SSL_CERT_FILE", "SSL_CERT_DIR", "NO_PROXY", "no_proxy", *PROXY_NAMES)


def emit(event, **details):
    print(json.dumps({"event": event, **details}, sort_keys=True, default=str), flush=True)


def b64(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def key_for(ca_pem, cluster=CLUSTER, label="p302"):
    metadata = {"version": 1, "cluster_id": cluster, "token_id": f"fixture-{label}", "ca_certificate": ca_pem}
    return f"nca_v1.{b64(json.dumps(metadata).encode())}.{b64(uuid4().bytes)}"


def fresh_state(cluster=CLUSTER, api=3, daemon="1.2.0-fixture"):
    return {"cluster": cluster, "api": api, "daemon": daemon, "revision": 0, "apps": []}


class Listener:
    """A scripted HTTP(S) peer that records connections, handshakes and requests."""

    def __init__(self, certs, keys=(), *, plain=False, port=0):
        self.certs = Path(certs)
        self.keys = list(keys)
        self.plain = plain
        self.leaf = "good"
        self.state = fresh_state()
        self.redirect = None
        self.contexts = {}
        self.lock = Lock()
        self.reset()
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(64)
        self.sock.settimeout(0.1)
        self.port = self.sock.getsockname()[1]
        self.url = f"https://127.0.0.1:{self.port}"
        self.stopped = False
        self.thread = Thread(target=self.serve, daemon=True)
        self.thread.start()

    def settle(self, seconds=3.0):
        """Wait until every accepted connection has been fully handled (the server side of a refused
        handshake is recorded a moment after the client has already given up)."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            with self.lock:
                if self.n["connections"] == self.n["done"]:
                    return
            time.sleep(0.01)

    def reset(self):
        if hasattr(self, "sock"):
            self.settle()
        with self.lock:
            self.n = Counter()
            self.log = []
            self.reasons = []

    def snapshot(self):
        self.settle()
        with self.lock:
            return Counter(self.n), list(self.log)

    def stop(self):
        self.stopped = True
        self.thread.join()
        self.sock.close()

    def context(self, leaf):
        if leaf not in self.contexts:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(self.certs / f"{leaf}.pem", self.certs / f"{leaf}.key")
            self.contexts[leaf] = ctx
        return self.contexts[leaf]

    def serve(self):
        while not self.stopped:
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            Thread(target=self.handle, args=(conn, self.leaf), daemon=True).start()

    def count(self, name, amount=1):
        with self.lock:
            self.n[name] += amount

    def handle(self, conn, leaf):
        self.count("connections")
        conn.settimeout(3)
        try:
            if self.plain:
                return self.handle_plain(conn)
            try:
                tls = self.context(leaf).wrap_socket(conn, server_side=True)
            except (ssl.SSLError, OSError) as error:
                self.count("tls_failed")
                with self.lock:
                    self.reasons.append(f"{type(error).__name__}:{getattr(error, 'reason', None) or error}"[:90])
                return
            conn = tls
            self.count("tls_ok")
            self.serve_request(tls, leaf)
        except (OSError, ValueError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass
            self.count("done")

    def handle_plain(self, conn):
        try:
            data = conn.recv(65536)
        except OSError:
            data = b""
        hit = data[:2] == b"\x16\x03"
        secret_parts = [part.encode() for key in self.keys for part in key.split(".")] + [k.encode() for k in self.keys]
        with self.lock:
            self.n["bytes"] += len(data)
            self.n["tls_client_hello"] += hit
            self.n["credentials_seen"] += (b"Authorization" in data or b"Bearer" in data
                                           or any(part in data for part in secret_parts))
            self.n["http_requests_parsed"] += data.startswith((b"GET ", b"POST ", b"PUT ", b"DELETE ", b"CONNECT "))
        try:
            conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        except OSError:
            pass

    def serve_request(self, tls, leaf):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = tls.recv(65536)
            if not chunk:
                return
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        method, target, _ = lines[0].split(" ", 2)
        headers = {k.lower(): v.strip() for k, v in (line.split(":", 1) for line in lines[1:] if ":" in line)}
        length = int(headers.get("content-length", 0))
        while len(rest) < length:
            rest += tls.recv(65536)
        body = json.loads(rest[:length]) if length else None
        address = urlsplit(target)
        auth = headers.get("authorization", "")
        matched = any(secrets.compare_digest(auth.encode(), f"Bearer {key}".encode()) for key in self.keys)
        with self.lock:
            self.n["requests"] += 1
            self.n["bearer_matches"] += matched
            self.n["writes"] += method != "GET"
            self.log.append({"method": method, "path": address.path, "matched": matched, "leaf": leaf,
                             "tls": tls.version(), "dry_run": bool(body and body.get("dry_run"))})
        extra = {}
        redirect = self.redirect
        if redirect and (redirect.get("paths") is None or address.path in redirect["paths"]):
            status, payload = redirect["status"], {}
            extra["Location"] = redirect["location"]
        elif not matched:
            status, payload = 401, {"error": {"code": "unauthenticated", "message": "no"}}
        else:
            status, payload = self.route(method, address.path, parse_qs(address.query), body)
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        kind = "application/x-ndjson" if isinstance(payload, bytes) else "application/json"
        extra_lines = "".join(f"{k}: {v}\r\n" for k, v in extra.items())
        reason = {200: "OK", 401: "Unauthorized", 404: "Not Found"}.get(status, "Status")
        tls.sendall((f"HTTP/1.1 {status} {reason}\r\nContent-Type: {kind}\r\nContent-Length: {len(raw)}\r\n"
                     f"Connection: close\r\nX-NCA-Cluster-Id: {self.state['cluster']}\r\n{extra_lines}\r\n").encode() + raw)

    def route(self, method, path, query, body):
        state = self.state
        change = {"action": "create", "kind": "app", "resource_id": "example", "requires_rollout": True,
                  "diff": {"files./app/config": {"before": None, "after": "fixture digest"}}}
        if path == "/v3/info":
            return 200, {"api_version": state["api"], "cluster_id": state["cluster"], "daemon_version": state["daemon"]}
        if path == "/v3/cluster/status":
            return 200, {"id": state["cluster"], "name": "fixture", "revision": state["revision"], "voter_ids": [],
                         "quorum_available": True, "machine_count": 0, "app_count": len(state["apps"]),
                         "pod_count": 0}
        if path == "/v3/events":
            cursor = int(query["cursor"][0])
            event = {"id": cursor + 1, "timestamp": 0, "type": "app.updated", "cluster_id": state["cluster"],
                     "app_id": "example", "data": {"revision": state["revision"]}}
            return 200, json.dumps(event).encode() + b"\n"
        if path == "/v3/apps":
            return 200, {"items": list(state["apps"])}
        if path == "/v3/deploy" and method == "POST":
            if body["dry_run"]:
                return 200, {"changes": [change], "resolved_images": {}, "review_token": "fixture-review"}
            state["revision"] += 1
            state["apps"].append("example")
            return 200, {"id": "fixture-deploy", "kind": "app", "resource_id": "example", "app_id": "example",
                         "revision": state["revision"], "action": "created", "changes": [change]}
        return 404, {"error": {"code": "not_found", "message": "no"}}


class Env:
    """The listeners and keys one child interpreter works with."""

    def __init__(self, certs, variant, proxy_port):
        self.certs, self.variant = Path(certs), variant
        self.ca = (self.certs / "ca.pem").read_text()
        self.key = key_for(self.ca)
        self.A = Listener(certs, [self.key])
        self.B = Listener(certs, [self.key])
        self.P = Listener(certs, plain=True, port=proxy_port)

    def reset(self):
        for listener in (self.A, self.B, self.P):
            listener.reset()
            listener.redirect = None
            listener.leaf = "good"
            listener.state = fresh_state()

    def stop(self):
        for listener in (self.A, self.B, self.P):
            listener.stop()


class Results:
    def __init__(self, variant, expected_failures=()):
        self.variant, self.failed, self.passed, self.detected = variant, [], 0, []
        self.expected_failures = expected_failures

    def check(self, name, ok, **evidence):
        targeted = any(name.startswith(prefix) for prefix in self.expected_failures)
        emit("check", variant=self.variant, name=name, ok=bool(ok),
             **({"control_target": True, "control_detected": not ok} if targeted else {}), **evidence)
        if targeted:
            if not ok:
                self.detected.append(name)
            else:
                self.failed.append(name)
        elif ok:
            self.passed += 1
        else:
            self.failed.append(name)


def catch(action):
    try:
        action()
    except BaseException as error:  # the scenario inspects the exact type
        return error
    return None


def describe(error):
    if error is None:
        return None
    return {"type": type(error).__name__, "code": getattr(error, "code", None),
            "status": getattr(error, "status", None), "message": str(error)[:160]}


def sdk_symbols():
    from nabedra_container_apps import App, Cluster, errors
    return App, Cluster, errors


def prove_variant(env, results):
    """Show that the injected setting really widens trust for ordinary Python clients."""
    from urllib.error import HTTPError, URLError
    from urllib.request import urlopen

    observed = {}
    for leaf in ("good", "other_ca", "self_signed", "system_ca"):
        env.reset()
        env.A.leaf = leaf
        try:
            with urlopen(f"{env.A.url}/v3/info", timeout=3) as answer:
                observed[leaf] = f"accepted:{answer.status}"
        except HTTPError as error:  # the TLS handshake succeeded; the stand-in answers 401 without a bearer
            observed[leaf] = f"accepted:{error.code}"
        except URLError as error:
            observed[leaf] = f"refused:{type(error.reason).__name__}"
        except OSError as error:
            observed[leaf] = f"refused:{type(error).__name__}"
        observed[f"{leaf} proxy_connections"] = env.P.snapshot()[0]["connections"]
    # PYTHONHTTPSVERIFY is a PEP 493 switch of Python 2.7.12+ and of some distributions' builds; upstream 3.x
    # ignores it, so its effect on the stdlib client is recorded as an observation, not asserted.
    # (In `combined` the proxy variables send urllib to the proxy stand-in first, so the settings above are
    # proven by their own variants and only the proxy is shown there.)
    widened = {"ssl-cert-file", "ssl-cert-dir", "unverified-default"}
    emit("variant effect on stdlib default client", variant=env.variant, observed=observed,
         defaults={"verify_paths": ssl.get_default_verify_paths()._asdict(),
                   "env": {k: os.environ[k] for k in ("PYTHONHTTPSVERIFY", "SSL_CERT_FILE", "SSL_CERT_DIR",
                                                      "HTTPS_PROXY") if k in os.environ}})
    if env.variant in widened:
        results.check(f"{env.variant}/effect: stdlib accepts foreign leaves",
                      observed["other_ca"].startswith("accepted") and observed["self_signed"].startswith("accepted"))
    elif env.variant != "pythonhttpsverify0":
        results.check(f"{env.variant}/effect: stdlib refuses foreign-CA and self-signed leaves",
                      observed["other_ca"].startswith("refused") and observed["self_signed"].startswith("refused")
                      and observed["good"].startswith("refused"))
    if env.variant in ("proxy-vars", "combined"):
        results.check(f"{env.variant}/effect: stdlib is sent to the proxy",
                      any(v >= 1 for k, v in observed.items() if k.endswith("proxy_connections")))
    emit("system trust", variant=env.variant, system_ca_leaf=observed["system_ca"])
    return observed


def rejection(env, results, case, phase):
    App, Cluster, errors = sdk_symbols()
    env.reset()
    name = f"{env.variant}/rejection/{case}/{phase}"
    client = Cluster(env.A.url, api_key=env.key, timeout=2)
    good_requests = good_ok = 0
    try:
        if phase == "first use":
            env.A.leaf = case
            error = catch(client.status)
        elif phase == "ordinary reconnect":
            client.status()
            good_counts, _ = env.A.snapshot()
            good_requests, good_ok = good_counts["requests"], good_counts["tls_ok"]
            env.A.leaf = case
            error = catch(client.status)
        else:
            watch = client.watch(cursor=9)
            first = next(watch)
            assert first.cursor == 10
            good_counts, _ = env.A.snapshot()
            good_requests, good_ok = good_counts["requests"], good_counts["tls_ok"]
            env.A.leaf = case
            error = catch(lambda: next(watch))
            watch.close()
    finally:
        client.close()
    a, _ = env.A.snapshot()
    b, _ = env.B.snapshot()
    p, _ = env.P.snapshot()
    rejected_requests = a["requests"] - good_requests
    results.check(
        name,
        type(error) is errors.TransportError and rejected_requests == 0 and a["tls_ok"] == good_ok
        and a["tls_failed"] >= 1 and b["connections"] == 0 and p["connections"] == 0,
        error=describe(error), rejected_connection_http_requests=rejected_requests,
        tls_handshakes_refused_by_client=a["tls_failed"], tls_handshakes_completed_after=a["tls_ok"] - good_ok,
        earlier_good_requests=good_requests, second_listener_connections=b["connections"],
        proxy_connections=p["connections"], server_reasons=sorted(set(env.A.reasons)))


def accepted(env, results):
    App, Cluster, errors = sdk_symbols()
    env.reset()
    with Cluster(env.A.url, api_key=env.key, timeout=2) as client:
        first = client.status().id
        env.A.leaf = "rotated"
        second = client.status().id
        watch = client.watch(cursor=9)
        cursors = [next(watch).cursor]
        env.A.leaf = "good"
        cursors.append(next(watch).cursor)
        watch.close()
    a, log = env.A.snapshot()
    served = [row["leaf"] for row in log]
    results.check(
        f"{env.variant}/valid leaf and rotated leaf under the key CA both succeed",
        first == second == CLUSTER and cursors == [10, 11] and "good" in served and "rotated" in served
        and a["requests"] == a["bearer_matches"] == len(log) and env.P.snapshot()[0]["connections"] == 0
        and env.B.snapshot()[0]["connections"] == 0,
        status_ids=[first, second], watch_cursors=cursors, requests=a["requests"], bearer_matches=a["bearer_matches"],
        connections=a["tls_ok"], leaves_served=sorted(set(served)), tls_versions=sorted({r["tls"] for r in log}),
        paths=[row["path"] for row in log], proxy_connections=env.P.snapshot()[0]["connections"])


def redirects(env, results):
    App, Cluster, errors = sdk_symbols()
    for status in REDIRECTS:
        for phase in ("first request", "later read", "later write"):
            env.reset()
            env.A.redirect = None
            location = f"{env.B.url}/v3/info"
            with Cluster(env.A.url, api_key=env.key, timeout=2) as client:
                if phase == "first request":
                    env.A.redirect = {"status": status, "location": location, "paths": None}
                    error = catch(client.status)
                    expected_requests = 1
                else:
                    client.status()
                    env.A.redirect = {"status": status, "location": location, "paths": None}
                    error = catch(client.status if phase == "later read" else
                                  lambda: client.deploy(App("example", image=IMAGE)))
                    expected_requests = 3
            a, log = env.A.snapshot()
            b, _ = env.B.snapshot()
            results.check(
                f"{env.variant}/redirect/{status}/{phase}",
                type(error) is errors.TransportError and getattr(error, "status", None) == status
                and b["connections"] == 0 and b["requests"] == 0 and env.P.snapshot()[0]["connections"] == 0
                and a["requests"] == expected_requests,
                error=describe(error), endpoint_requests=a["requests"], target_connections=b["connections"],
                target_requests=b["requests"], paths=[row["path"] for row in log])


def plain_http(env, results):
    App, Cluster, errors = sdk_symbols()
    env.reset()
    plain = Listener(env.certs, [env.key], plain=True)
    started = time.monotonic()
    try:
        with Cluster(plain.url, api_key=env.key, timeout=1) as client:
            error = catch(client.status)
        n, _ = plain.snapshot()
    finally:
        plain.stop()
    results.check(f"{env.variant}/plain HTTP listener", type(error) is errors.TransportError
                  and n["connections"] >= 1 and n["credentials_seen"] == 0 and n["http_requests_parsed"] == 0
                  and n["tls_client_hello"] == n["connections"],
                  error=describe(error), connections=n["connections"], bytes_received=n["bytes"],
                  tls_client_hellos=n["tls_client_hello"], credentials_seen=n["credentials_seen"],
                  http_requests_parsed=n["http_requests_parsed"], seconds=round(time.monotonic() - started, 1))
    # An http:// endpoint is refused locally, without any I/O.
    plain = Listener(env.certs, [env.key], plain=True)
    events = Counter()

    def observe(event, _):
        if event.startswith("socket.") or event == "open":
            events[event] += 1

    sys.addaudithook(observe)
    try:
        error = catch(lambda: Cluster(plain.url.replace("https://", "http://"), api_key=env.key))
        n, _ = plain.snapshot()
    finally:
        plain.stop()
    observe_off = dict(events)
    results.check(f"{env.variant}/http:// endpoint refused locally",
                  type(error) is errors.ValidationError and n["connections"] == 0,
                  error=describe(error), audit_events=observe_off, connections=n["connections"])


def scripted_refusal(env, results, label, state, kind, code):
    """Deploy first, twice, against a peer that must be refused: no writes, state intact, no traffic."""
    App, Cluster, errors = sdk_symbols()
    env.reset()
    env.A.state = fresh_state(**state)
    before = json.dumps({"apps": env.A.state["apps"], "revision": env.A.state["revision"]})
    sockets = Counter()
    live = [True]

    def observe(event, _):
        if live[0] and event.startswith("socket."):
            sockets[event] += 1

    sys.addaudithook(observe)
    client = Cluster(env.A.url, api_key=env.key, timeout=2)
    app = App("example", image=IMAGE)
    first = catch(lambda: client.deploy(app))
    a1, log1 = env.A.snapshot()
    sockets.clear()
    second = catch(lambda: client.deploy(app))
    a2, log2 = env.A.snapshot()
    second_sockets = dict(sockets)
    live[0] = False
    client.close()
    after = json.dumps({"apps": env.A.state["apps"], "revision": env.A.state["revision"]})
    paths = [row["path"] for row in log2]
    results.check(
        f"{env.variant}/{label}",
        type(first) is kind and type(second) is kind and getattr(first, "code", None) == code
        and getattr(second, "code", None) == code and a2["writes"] == 0 and "/v3/deploy" not in paths
        and a2["requests"] == a1["requests"] and a2["connections"] == a1["connections"] and not second_sockets
        and before == after,
        first_error=describe(first), second_error=describe(second), requests=paths, writes=a2["writes"],
        second_call_requests=a2["requests"] - a1["requests"],
        second_call_connections=a2["connections"] - a1["connections"], second_call_socket_events=second_sockets,
        state_before=before, state_after=after, deploy_first=True)


def local_validation(env, results):
    App, Cluster, errors = sdk_symbols()
    env.reset()
    from unittest.mock import patch
    sockets = Counter()
    live = [True]

    def observe(event, _):
        if live[0] and (event.startswith("socket.") or event == "open"):
            sockets[event] += 1

    sys.addaudithook(observe)
    names = (("missing endpoint", {"NCA_API_KEY": env.key}), ("missing key", {"NCA_ENDPOINT": env.A.url}),
             ("empty key", {"NCA_ENDPOINT": env.A.url, "NCA_API_KEY": " "}),
             ("malformed key", {"NCA_ENDPOINT": env.A.url, "NCA_API_KEY": "nca_v1.x.y"}))
    seen = {}
    for label, values in names:
        with patch.dict(os.environ, values, clear=True):
            seen[label] = describe(catch(Cluster.from_env))
    # fallback attempts: extra variables and a caller argument must not stand in for the two names
    with patch.dict(os.environ, {"NCA_URL": env.A.url, "NCA_TOKEN": env.key, "NCA_API_KEY_FILE": "/dev/null"}, clear=True):
        seen["alternate names only"] = describe(catch(Cluster.from_env))
    live[0] = False
    results.check(f"{env.variant}/from_env needs exactly the two variables",
                  all(row and row["type"] == "ValidationError" for row in seen.values()) and not sockets
                  and env.A.snapshot()[0]["connections"] == 0, cases=seen, audit_events=dict(sockets))


def no_cli_fallback(env, results):
    """from_env() with a missing variable must not read the CLI's saved contexts or any other credential."""
    import tempfile
    from unittest.mock import patch

    App, Cluster, errors = sdk_symbols()
    env.reset()
    with tempfile.TemporaryDirectory(prefix="pyv002-home-") as home:
        config = Path(home, ".config", "nca")
        config.mkdir(parents=True)
        # What the CLI keeps for a remote cluster: a context that would work against listener A.
        (config / "contexts.json").write_text(json.dumps(
            {"current": "p302", "contexts": {"p302": {"endpoint": env.A.url, "api_key": env.key}}}))
        (Path(home) / ".netrc").write_text(f"machine 127.0.0.1 login nca password {env.key}\n")
        touched, live = [], [True]

        def observe(event, args):
            if live[0] and event == "open" and any(part in str(args[0]) for part in (home, "contexts.json", ".netrc")):
                touched.append(str(args[0]).replace(home, "$HOME"))

        sys.addaudithook(observe)
        (config / "contexts.json").read_text()  # the scanner's own control: this open has to be seen
        scanner_control, touched[:] = len(touched), []
        cases = {"no variables": {}, "endpoint only": {"NCA_ENDPOINT": env.A.url}, "key only": {"NCA_API_KEY": env.key},
                 "context name and alternate names": {"NCA_CONTEXT": "p302", "NCA_URL": env.A.url, "NCA_TOKEN": env.key}}
        seen = {}
        for label, values in cases.items():
            with patch.dict(os.environ, {**values, "HOME": home, "XDG_CONFIG_HOME": f"{home}/.config"}, clear=True):
                seen[label] = describe(catch(Cluster.from_env))
        live[0] = False
    a, _ = env.A.snapshot()
    results.check(f"{env.variant}/from_env falls back to no CLI state and no second credential",
                  all(row and row["type"] == "ValidationError" for row in seen.values()) and not touched
                  and a["connections"] == 0 and scanner_control == 1, cases=seen, scanner_control_opens_seen=scanner_control,
                  saved_context_or_netrc_opened=touched, connections=a["connections"])


def run_child(options):
    import nabedra_container_apps as sdk
    certs = Path(options.certs)
    results = Results(options.variant)
    emit("child", variant=options.variant, python=sys.version.split()[0], ssl=ssl.OPENSSL_VERSION,
         sdk_version=sdk.__version__, sdk_file=sdk.__file__, control=options.control,
         wheel_sha256=hashlib.sha256(Path(options.wheel).read_bytes()).hexdigest() if options.wheel else None,
         env={k: os.environ[k] for k in CLEARED if k in os.environ})
    env = Env(certs, options.variant, options.proxy_port)
    try:
        if options.only == "no-fallback":
            no_cli_fallback(env, results)
        elif options.control == "san":
            results = Results(options.variant, expected_failures=(f"{options.variant}/rejection/wrong_san/",))
            for phase in PHASES:
                rejection(env, results, "wrong_san", phase)
            for case in ("other_ca", "self_signed", "expired"):
                rejection(env, results, case, "first use")
            accepted(env, results)
        elif options.control == "v3":
            results = Results(options.variant, expected_failures=(f"{options.variant}/wrong cluster",
                                                                  f"{options.variant}/admin API 2"))
            scripted_refusal(env, results, "wrong cluster ID refuses deploy", {"cluster": OTHER_CLUSTER},
                             sdk_symbols()[2].AuthenticationError, "unauthenticated")
            scripted_refusal(env, results, "admin API 2 refuses deploy", {"api": 2, "daemon": "1.1.0-fixture"},
                             sdk_symbols()[2].UnavailableError, "incompatible_api")
        else:
            prove_variant(env, results)
            for case in CASES:
                for phase in PHASES:
                    rejection(env, results, case, phase)
            accepted(env, results)
            if options.variant in ("baseline", "proxy-vars", "combined"):
                redirects(env, results)
            if options.variant == "baseline":
                plain_http(env, results)
                local_validation(env, results)
                no_cli_fallback(env, results)
                scripted_refusal(env, results, "wrong cluster ID refuses deploy", {"cluster": OTHER_CLUSTER},
                                 sdk_symbols()[2].AuthenticationError, "unauthenticated")
                scripted_refusal(env, results, "admin API 2 refuses deploy", {"api": 2, "daemon": "1.1.0-fixture"},
                                 sdk_symbols()[2].UnavailableError, "incompatible_api")
    finally:
        env.stop()
    emit("summary", variant=options.variant, passed=results.passed, failed=results.failed,
         controls_detected=results.detected)
    if options.control:
        return 0 if results.detected and not results.failed else 1
    return 0 if not results.failed else 1


def child_env(options, variant, proxy_port):
    environment = {k: v for k, v in os.environ.items() if k not in CLEARED}
    certs = Path(options.certs)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    if variant in ("pythonhttpsverify0", "combined"):
        environment["PYTHONHTTPSVERIFY"] = "0"
    if variant in ("ssl-cert-file", "combined"):
        environment["SSL_CERT_FILE"] = str(certs / "injected-bundle.pem")
    if variant in ("ssl-cert-dir", "combined"):
        environment["SSL_CERT_DIR"] = str(certs / "injected-dir")
    if variant in ("proxy-vars", "combined"):
        for name in PROXY_NAMES:
            environment[name] = f"http://127.0.0.1:{proxy_port}"
    if options.sdk_path:
        environment["PYTHONPATH"] = options.sdk_path
    return environment


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("certs")
    parser.add_argument("--variant", choices=VARIANTS)
    parser.add_argument("--wheel")
    parser.add_argument("--control", choices=("san", "v3"))
    parser.add_argument("--sdk-path", help="directory holding a patched nabedra_container_apps (controls)")
    parser.add_argument("--proxy-port", type=int, default=0)
    parser.add_argument("--only", choices=("no-fallback",))
    parser.add_argument("--child", action="store_true")
    options = parser.parse_args()
    if options.child:
        if options.variant == "unverified-default" or options.variant == "combined":
            ssl._create_default_https_context = ssl._create_unverified_context
            ssl.create_default_context = lambda *a, **k: ssl._create_unverified_context()
        sys.exit(run_child(options))
    status = 0
    names = (options.variant,) if options.variant else (("baseline",) if options.control else VARIANTS)
    for variant in names:
        proxy_port = free_port()
        command = [sys.executable, "-s", "-P", os.path.abspath(__file__), options.certs, "--child",
                   "--variant", variant, "--proxy-port", str(proxy_port)]
        for flag in ("wheel", "control", "sdk_path", "only"):
            if getattr(options, flag):
                command += [f"--{flag.replace('_', '-')}", getattr(options, flag)]
        status |= subprocess.run(command, env=child_env(options, variant, proxy_port)).returncode
    sys.exit(status)


if __name__ == "__main__":
    main()
