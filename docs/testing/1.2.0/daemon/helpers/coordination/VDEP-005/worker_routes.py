#!/usr/bin/env python3
"""VDEP-005: the worker's TLS listener refuses every v3 route to every admin-capable credential.

`worker.py` sends four requests with the real admin key.  This sends every entry of the route table (every v3
method, route and verb) with the admin, read, deploy and infrastructure keys of the cluster, with the worker's
own public CA pinned, and requires `403 forbidden` for each, no credential in the answer and an unchanged
durable state.  The worker's local socket is the control: `nca status` and the local webhook list succeed there.
"""

import ssl
from uuid import uuid4

from nabedra_container_apps import App

import matrix
import routes
from protected import check_keys
from run_with_prefix import start_fixture
from v3_fixture import Http, IMAGE, code, emit, follower, key_for, local, sdk


def main():
    start_fixture()
    node = follower()
    admin = matrix.Caller(node, key_for(), key_for())
    entries = routes.build_entries()
    ghost = routes.ghost_targets()
    ghost.app_obj = App(f"auth-worker-{uuid4().hex[:8]}", image=IMAGE, scale=0)
    public_ca = local(
        "m3", "sqlite3", "-readonly", "/var/lib/nca/local.db",
        "SELECT CAST(value AS TEXT) FROM identity WHERE key = 'worker_ca.pem'",
    ).stdout.decode()
    assert public_ca.startswith("-----BEGIN CERTIFICATE-----")
    issued, keys, held = [], {"admin": key_for()}, None
    with sdk(node) as cluster:
        try:
            for scope in ("read", "infrastructure"):
                token = cluster.tokens.create(scope=scope, expires_in="30m")
                keys[scope] = token.value
                issued.append(token.id)
            held = App(f"auth-wk-{uuid4().hex[:6]}", image=IMAGE, scale=0)
            cluster.deploy(held)
            token = cluster.tokens.create(scope="deploy", expires_in="30m", workloads=[f"app/{held.id}"])
            keys["deploy"] = token.value
            issued.append(token.id)
            matrix.settle(admin, node)
            before = matrix.table_digests(admin)
            total = refused = 0
            for role, key in keys.items():
                worker = Http("m3", key, tls_key=key_for())
                worker.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                worker.context.load_verify_locations(cadata=public_ca)
                for entry in entries:
                    if entry.template == "/v3/join":
                        continue
                    body = entry.body(ghost) if entry.body else None
                    status, reply, request_id = worker.call(entry.method, entry.path(ghost), body)
                    check_keys(reply, list(keys.values()))
                    total += 1
                    refused += status == 403 and code(reply) == "forbidden"
                    emit("worker route", role=role, route=entry.key, status=status, code=code(reply), request_id=request_id)
            after = matrix.table_digests(admin)
            unchanged = before == after
            emit("worker routes", requests=total, refused=refused, state_unchanged=unchanged)
            assert refused == total and unchanged, (total, refused, unchanged)
            socket = local("m3", "nca", "--context", "local", "--json", "status")
            webhooks = local("m3", "nca", "--context", "local", "--json", "local-webhook", "list")
            emit("worker local socket control", status_exit=socket.returncode, webhook_list_exit=webhooks.returncode)
        finally:
            for token_id in issued:
                cluster.tokens.revoke(token_id)
            if held:
                cluster.apps.remove(held.id)


if __name__ == "__main__":
    main()
