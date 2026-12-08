#!/usr/bin/env python3
"""Run inside a Python container in the worker's network namespace.

Mount /var/lib/nca read-only at /fixture. JSON on stdin contains voter_ip,
assignment and expected (environment/registry values), or expect_denied=true.
Only a status and equality booleans are printed; keys and values stay in the fixture.
"""
import http.client
import json
import os
import socket
import sqlite3
import ssl
import tempfile

request = json.load(__import__('sys').stdin)
db = sqlite3.connect('file:/fixture/local.db?mode=ro', uri=True)
keys = dict(db.execute("SELECT key,value FROM identity WHERE key IN ('ca.pem','cert.pem','key.pem')"))
assert set(keys) == {'ca.pem', 'cert.pem', 'key.pem'}
with tempfile.TemporaryDirectory() as tmp:
    paths = {}
    for name, value in keys.items():
        path = os.path.join(tmp, name)
        with open(path, 'wb') as output:
            output.write(value.encode() if isinstance(value, str) else value)
        os.chmod(path, 0o600)
        paths[name] = path
    ctx = ssl.create_default_context(cafile=paths['ca.pem'])
    ctx.load_cert_chain(paths['cert.pem'], paths['key.pem'])
    sock = socket.create_connection((request['voter_ip'], 7400), timeout=15)
    tls = ctx.wrap_socket(sock, server_hostname='nca-peer')
    conn = http.client.HTTPConnection('nca-peer', timeout=15)
    conn.sock = tls
    view = request.get('op') == 'view'
    if view:
        conn.request('GET', '/peer/v1/view?confirm=1')
    else:
        conn.request('POST', '/peer/v1/assignment-secrets',
                     body=json.dumps(request['assignment']), headers={'Content-Type': 'application/json'})
    response = conn.getresponse()
    body = response.read()
    status = response.status
    conn.close()
    forbidden_absent = all(value.encode() not in body for value in request.get('forbidden_values', []))
    if view:
        payload = json.loads(body)
        if status != 200 or not forbidden_absent or payload.get('full') is None:
            print(json.dumps({'status': status, 'valid_full_view': False,
                              'forbidden_values_absent': forbidden_absent}))
            raise SystemExit(1)
        allocations = payload['full']['allocations']
        print(json.dumps({'status': status, 'valid_full_view': True,
                          'forbidden_values_absent': forbidden_absent,
                          'assignments': [a['record'] for a in allocations]}))
        raise SystemExit(0)
    if request.get('expect_denied'):
        ok = status in (401, 403, 404, 410) and forbidden_absent
        result = {'status': status, 'denied': ok, 'forbidden_values_absent': forbidden_absent}
    else:
        payload = json.loads(body)
        expected = request['expected']
        ok = status == 200 and payload == expected and forbidden_absent
        result = {'status': status, 'expected_payload_matches': ok,
                  'forbidden_values_absent': forbidden_absent}
    print(json.dumps(result))
    if not ok:
        raise SystemExit(1)
