#!/usr/bin/env python3
"""Verify the worker listener rejects even a real cluster admin credential."""

import ssl
from uuid import uuid4

from protected import check_keys, state_digest
from v3_fixture import Http, IMAGE, code, emit, follower, local, start_fixture


def main():
    start_fixture()
    machine = follower()
    admin = Http(machine)
    worker = Http("m3")
    public_ca = local(
        "m3", "sqlite3", "-readonly", "/var/lib/nca/local.db",
        "SELECT CAST(value AS TEXT) FROM identity WHERE key = 'worker_ca.pem'",
    ).stdout.decode()
    assert public_ca.startswith("-----BEGIN CERTIFICATE-----")
    worker.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    worker.context.load_verify_locations(cadata=public_ca)
    before = state_digest(admin, machine)
    name = f"auth-worker-{uuid4().hex[:8]}"
    for method, path, body in (
        ("GET", "cluster/status", None),
        ("GET", "tokens", None),
        ("POST", "deploy", {"dry_run": True, "resources": [
            {"kind": "app", "spec": {"id": name, "image": IMAGE, "scale": 0}},
        ]}),
        ("POST", "tokens", {"scope": "read"}),
    ):
        status, reply, request = worker.call(method, path, body)
        assert status == 403 and code(reply) == "forbidden", (method, path, status, code(reply), request)
        check_keys(reply, (admin.key,))
        assert state_digest(admin, machine) == before
        emit("worker remote refusal", method=method, path=path, status=status, state_unchanged=True,
             request_id=request)
    socket = local("m3", "nca", "--context", "local", "--json", "status")
    check_keys(socket.stdout, (admin.key,))
    emit("worker local status control", exit=socket.returncode)


if __name__ == "__main__":
    main()
