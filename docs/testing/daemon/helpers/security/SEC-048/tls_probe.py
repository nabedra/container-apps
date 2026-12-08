#!/usr/bin/env python3
"""Machine-local TLS probe; print only authorization outcomes, never credentials."""
import http.client
import json
import os
import socket
import sqlite3
import ssl
import sys
import tempfile

q = json.load(sys.stdin)
db = sqlite3.connect('file:/fixture/local.db?mode=ro', uri=True)
keys = dict(db.execute("SELECT key,value FROM identity WHERE key IN ('ca.pem','cert.pem','key.pem')"))
with tempfile.TemporaryDirectory() as td:
    paths = {}
    for k, v in keys.items():
        paths[k] = os.path.join(td, k)
        with open(paths[k], 'wb') as f:
            f.write(v.encode() if isinstance(v, str) else v)
        os.chmod(paths[k], 0o600)
    trust = paths['ca.pem'] if q['op'] == 'old-root' else '/probe-data/current-ca.pem'
    ctx = ssl.create_default_context(cafile=trust)
    if q['op'] in ('peer', 'overlay'):
        ctx.load_cert_chain(paths['cert.pem'], paths['key.pem'])
    try:
        sock = socket.create_connection((q['host'], 7400), timeout=12)
        tls = ctx.wrap_socket(sock, server_hostname='nca-peer')
        conn = http.client.HTTPConnection('nca-peer', timeout=12)
        conn.sock = tls
        headers = {'Authorization': 'Bearer ' + q['token']} if q['op'] == 'admin' else {}
        if q['op'] == 'overlay':
            headers['Content-Type'] = 'application/json'
            conn.request('POST', '/peer/v1/overlay', body=json.dumps(q['overlay']), headers=headers)
        else:
            conn.request('GET', '/v1/status' if q['op'] == 'admin' else '/peer/v1/view?confirm=1', headers=headers)
        resp = conn.getresponse()
        resp.read()
        print(json.dumps({'status': resp.status, 'tls_rejected': False}))
        conn.close()
    except ssl.SSLError:
        print(json.dumps({'status': None, 'tls_rejected': True}))
