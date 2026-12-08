#!/usr/bin/env python3
"""Probe-only preflight against synthetic TLS identities; starts no NCA product."""
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import ssl
import subprocess
import tempfile
import threading


def run(args, data=None):
    p = subprocess.run(args, input=data, text=True, capture_output=True, timeout=60)
    if p.returncode:
        raise RuntimeError(f'preflight command failed: {args[:3]!r}')
    return p.stdout


with tempfile.TemporaryDirectory(prefix='nca-sec048-probe-', dir='/home/dev') as tmp:
    base = Path(tmp)
    fixture, data = base / 'fixture', base / 'data'
    fixture.mkdir(); data.mkdir()
    for label in ('old', 'current'):
        run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1',
             '-nodes', '-days', '1', '-subj', '/CN=nca-peer', '-addext', 'subjectAltName=DNS:nca-peer',
             '-keyout', str(base / (label + '.key')), '-out', str(base / (label + '.pem'))])
    shutil.copy(base / 'old.pem', data / 'old-ca.pem')
    shutil.copy(base / 'current.pem', data / 'current-ca.pem')
    shutil.copy(Path(__file__).with_name('tls_probe.py'), data / 'tls_probe.py')
    db = sqlite3.connect(fixture / 'local.db')
    assert db.execute('pragma journal_mode=wal').fetchone()[0] == 'wal'
    db.execute('create table identity (key text primary key, value blob not null)')
    for key, file in (('cert.pem', base / 'old.pem'), ('key.pem', base / 'old.key')):
        db.execute('insert into identity values (?,?)', (key, file.read_bytes()))
    db.commit()
    checkpoint = data / 'old-identity.sqlite'
    snapshot = sqlite3.connect(checkpoint); db.backup(snapshot); snapshot.close(); db.close()
    assert checkpoint.read_bytes()[18:20] == b'\x02\x02'
    os.chmod(fixture / 'local.db', 0o600); os.chmod(checkpoint, 0o600)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(base / 'current.pem', base / 'current.key')
    server.load_verify_locations(cafile=base / 'old.pem')
    server.verify_mode = ssl.CERT_OPTIONAL
    listener = socket.socket(); listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(('127.0.0.1', 7400)); listener.listen(); listener.settimeout(1)
    stop = threading.Event()
    def serve():
        while not stop.is_set():
            try:
                client, _ = listener.accept()
                try:
                    with server.wrap_socket(client, server_side=True) as conn:
                        conn.recv(4096)
                        conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}')
                except (ssl.SSLError, OSError):
                    client.close()
            except socket.timeout:
                continue
            except OSError:
                break
    thread = threading.Thread(target=serve, daemon=True); thread.start()
    def probe(q):
        cmd = ['docker', 'run', '--rm', '-i', '--network', 'host', '-v', f'{fixture}:/fixture:ro',
               '-v', f'{data}:/probe-data:ro', 'python:3.13.5-slim-bookworm', 'python', '/probe-data/tls_probe.py']
        return json.loads(run(cmd, json.dumps(q)))
    try:
        identity = probe({'op': 'inspect', 'host': '127.0.0.1', 'retired': True})
        positive = probe({'op': 'peer', 'host': '127.0.0.1', 'retired': True})
        negative = probe({'op': 'old-root', 'host': '127.0.0.1'})
        assert identity == {'certificate_loaded': True}
        assert positive == {'status': 200, 'tls_rejected': False}
        assert negative == {'status': None, 'tls_rejected': True}
        print(json.dumps({'retired_identity_loaded': True, 'current_trust_status': 200,
                          'old_trust_tls_rejected': True}))
    finally:
        stop.set(); listener.close(); thread.join(timeout=3)
