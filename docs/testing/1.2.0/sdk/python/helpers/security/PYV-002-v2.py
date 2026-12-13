#!/usr/bin/env python3
"""PYV-002 against a live 1.1.0 daemon (admin API 2) with a valid TLS endpoint and a valid key.

    venv/bin/python -s -P PYV-002-v2.py CONTAINER ENDPOINT KEY_FILE

CONTAINER is the docker container of the 1.1 machine, ENDPOINT its https://IP:7400, KEY_FILE the file
holding the key `nca init` printed. Deploy is the first operation the SDK attempts, twice. The 1.1
CLI of the machine (clean process) reads the cluster status, the app list and the event list before
and after. The SDK request trace is the transport's own attempt record; the client is also watched for
any socket call by an audit hook, and, if PYV_NFT_TABLE names a table of counters made for the daemon's
address, the packets the host sent to the daemon are counted around each call.
"""

import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys

from nabedra_container_apps import App, Cluster, errors

CLEAN_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def emit(check, **fields):
    print(json.dumps({"check": check, **fields}, sort_keys=True, default=str), flush=True)


def cli(container, *args):
    out = subprocess.run(["docker", "exec", "-i", container, "env", "-i", f"PATH={CLEAN_PATH}", "nca", "--json", *args],
                         check=True, capture_output=True, text=True, timeout=60).stdout
    return json.loads(out)


def snapshot(container):
    status = cli(container, "cluster", "status")
    return {"cluster_id": status["id"], "revision": status.get("revision"), "app_count": status.get("app_count"),
            "apps": cli(container, "apps"), "events": cli(container, "events"), "status": status}


def packets(table):
    """(all packets, SYN packets) the host sent to the daemon since the counters were made."""
    if not table:
        return None
    text = subprocess.run(["sudo", "-n", "nft", "list", "table", "ip", table], check=True, capture_output=True,
                          text=True).stdout
    counts = [int(m) for m in re.findall(r"counter packets (\d+)", text)]
    return {"all": counts[0], "syn": counts[1]}


def certificate_identity(endpoint, key):
    """Subject, issuer, serial, validity, SANs and SHA-256 of the key's CA and of the leaf the endpoint serves.
    The handshake is verified against the key's own CA; nothing secret is read from the key."""
    metadata = key.split(".")[1]
    meta = json.loads(base64.urlsafe_b64decode(metadata + "=" * (-len(metadata) % 4)))
    ca = meta["ca_certificate"]
    ca_der = ssl.PEM_cert_to_DER_cert(ca) if "-----BEGIN" in ca else base64.b64decode(ca)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cadata=ca_der)
    host, port = endpoint.removeprefix("https://").rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=10) as raw, ctx.wrap_socket(raw, server_hostname=host) as tls:
        leaf_der, tls_version = tls.getpeercert(binary_form=True), tls.version()

    def describe(der):
        text = subprocess.run(["openssl", "x509", "-inform", "DER", "-noout", "-subject", "-issuer", "-serial", "-dates",
                               "-ext", "subjectAltName"], input=der, check=True, capture_output=True).stdout.decode()
        fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        san = [line.strip() for line in text.splitlines() if "Address" in line or "DNS" in line]
        return {"subject": fields["subject"].strip(), "issuer": fields["issuer"].strip(), "serial": fields["serial"],
                "not_before": fields["notBefore"], "not_after": fields["notAfter"], "san": san,
                "sha256": hashlib.sha256(der).hexdigest()}

    return {"endpoint": endpoint, "tls": tls_version, "ca": describe(ca_der), "leaf": describe(leaf_der),
            "ca_matches_cluster_key": meta["cluster_id"]}


def raw_get(endpoint, key, path):
    """One verified TLS request with the key's own CA: proof that endpoint and key are valid for the daemon."""
    metadata = key.split(".")[1]
    meta = json.loads(base64.urlsafe_b64decode(metadata + "=" * (-len(metadata) % 4)))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cadata=meta["ca_certificate"])
    host, port = endpoint.removeprefix("https://").split(":")
    conn = http.client.HTTPSConnection(host, int(port), context=ctx, timeout=10)
    try:
        conn.request("GET", path, headers={"Authorization": f"Bearer {key}"})
        answer = conn.getresponse()
        return answer.status, answer.read()[:400], conn.sock.version() if conn.sock else None, meta["cluster_id"]
    finally:
        conn.close()


def main():
    container, endpoint, key_file = sys.argv[1:4]
    key = Path(key_file).read_text().strip()
    table = os.environ.get("PYV_NFT_TABLE")
    emit("python", python=sys.version.split()[0], ssl=ssl.OPENSSL_VERSION,
         daemon_version=subprocess.run(["docker", "exec", container, "nca", "version"], capture_output=True,
                                       text=True).stdout.strip())

    emit("fixture certificate identities, 1.1 daemon", **certificate_identity(endpoint, key))
    before = snapshot(container)
    emit("1.1 cluster before", cluster_id=before["cluster_id"], revision=before["revision"], app_count=before["app_count"],
         apps=before["apps"], event_count=len(json.dumps(before["events"])))
    # The endpoint and the key are valid for this daemon: the key's own CA verifies the endpoint's name and
    # the bearer is accepted on the 1.1 admin API; /v3/info does not exist there.
    for path in ("/v2/cluster/status", "/v3/info"):
        status, body, tls, key_cluster = raw_get(endpoint, key, path)
        emit("valid TLS endpoint and key, raw verified request", path=path, http_status=status, tls=tls,
             key_cluster_id=key_cluster, key_cluster_matches_cli=key_cluster == before["cluster_id"],
             body_prefix=body.decode("utf-8", "replace")[:160])

    trace = []
    sockets = {"count": 0, "live": False}

    def audit(event, _):
        if sockets["live"] and event.startswith("socket."):
            sockets["count"] += 1

    sys.addaudithook(audit)
    client = Cluster(endpoint, api_key=key, timeout=5)
    original = client._transport._attempt

    def traced(method, target, payload, idem, if_match, deadline, stream, *rest):
        try:
            answer = original(method, target, payload, idem, if_match, deadline, stream, *rest)
        except BaseException as error:
            trace.append({"method": method, "path": target, "outcome": type(error).__name__})
            raise
        trace.append({"method": method, "path": target, "status": answer.status, "body_bytes": len(answer.body or b"")})
        return answer

    client._transport._attempt = traced
    app = App("p302-never-created", image="busybox:stable")
    results = []
    marks = [packets(table)]
    for attempt in (1, 2):
        before_trace, before_sockets = len(trace), sockets["count"]
        sockets["live"] = True
        try:
            client.deploy(app)
            error = None
        except errors.ContainerAppsError as caught:
            error = caught
        sockets["live"] = False
        marks.append(packets(table))
        delta = None if marks[-2] is None else {k: marks[-1][k] - marks[-2][k] for k in marks[-1]}
        results.append(error)
        emit(f"deploy attempt {attempt} on the 1.1 daemon", error_type=type(error).__name__ if error else None,
             code=getattr(error, "code", None), status=getattr(error, "status", None),
             message=str(error)[:200] if error else None, requests=trace[before_trace:],
             write_requests=[r for r in trace[before_trace:] if r["method"] != "GET"],
             socket_events=sockets["count"] - before_sockets, host_packets_to_daemon=delta)
    client.close()
    after = snapshot(container)
    unchanged = {k: before[k] == after[k] for k in ("cluster_id", "revision", "app_count", "apps", "events")}
    first, second = results
    ok = (type(first) is errors.UnavailableError and first.code == "incompatible_api"
          and type(second) is errors.UnavailableError and second.code == "incompatible_api"
          and [r["path"] for r in trace] == ["/v3/info"] and not any(r["method"] != "GET" for r in trace)
          and all(unchanged.values()))
    emit("1.1 cluster after", unchanged=unchanged, revision=after["revision"], app_count=after["app_count"],
         total_requests=trace, total_socket_events_during_calls=sockets["count"], ok=ok)
    assert ok


if __name__ == "__main__":
    main()
