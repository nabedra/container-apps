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


def main():
    q = json.load(sys.stdin)
    with tempfile.TemporaryDirectory() as td:
        trust = '/probe-data/old-ca.pem' if q['op'] == 'old-root' else '/probe-data/current-ca.pem'
        ctx = ssl.create_default_context(cafile=trust)
        if q['op'] in ('peer', 'overlay', 'inspect'):
            dbpath = '/probe-data/old-identity.sqlite' if q.get('retired') else '/fixture/local.db'
            # Only the closed, immutable checkpoint may bypass WAL/SHM creation.
            options = '?mode=ro&immutable=1' if q.get('retired') else '?mode=ro'
            db = sqlite3.connect('file:' + dbpath + options, uri=True)
            keys = dict(db.execute("SELECT key,value FROM identity WHERE key IN ('cert.pem','key.pem')"))
            paths = {}
            for name in ('cert.pem', 'key.pem'):
                value = keys[name]
                paths[name] = os.path.join(td, name)
                with open(paths[name], 'wb') as f:
                    f.write(value.encode() if isinstance(value, str) else value)
                os.chmod(paths[name], 0o600)
            ctx.load_cert_chain(paths['cert.pem'], paths['key.pem'])
        if q['op'] == 'inspect':
            print(json.dumps({'certificate_loaded': True}))
            return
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


try:
    main()
except Exception as error:
    result = {'helper_error_type': type(error).__name__}
    if isinstance(error, sqlite3.Error):
        result['sqlite_error_name'] = getattr(error, 'sqlite_errorname', 'unknown')
    print(json.dumps(result))
    raise SystemExit(1)
