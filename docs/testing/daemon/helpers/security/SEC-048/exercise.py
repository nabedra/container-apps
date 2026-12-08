#!/usr/bin/env python3
"""Live restore trust exercise. Raw backups, keys, bearers and responses stay in memory."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

P = os.environ['LIVE_PREFIX']
SUB = os.environ['LIVE_SUBNET_PREFIX']
OUT = Path(os.environ['SEC048_ARTIFACTS']) / 'observations.jsonl'
SECRET = 'SEC048-vault-synthetic-value'
START = time.monotonic()


def emit(phase, **data):
    line = json.dumps({'phase': phase, 'elapsed_s': round(time.monotonic() - START, 2), **data}, sort_keys=True)
    assert SECRET not in line
    print(line, flush=True)
    with OUT.open('a') as f:
        f.write(line + '\n')


def command(args, data=None, check=True, timeout=120):
    p = subprocess.run(args, input=data, capture_output=True, timeout=timeout)
    if check and p.returncode:
        raise RuntimeError(f'command failed: {args[:4]!r}, exit={p.returncode}')
    return p


def mx(machine, *args, data=None, check=True, timeout=120):
    if isinstance(data, str):
        data = data.encode()
    return command(['docker', 'exec', '-i', f'{P}-{machine}', *args], data, check, timeout)


def cli(machine, *args, data=None, check=True):
    p = mx(machine, 'nca', '--json', *args, data=data, check=check)
    if not check:
        return p
    return json.loads(p.stdout)


def wait(fn, label, timeout=180):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            value = fn()
            if value:
                return value
        except (ValueError, KeyError, RuntimeError, json.JSONDecodeError):
            pass
        time.sleep(2)
    raise TimeoutError(label)


def api(machine, method, path, body=None):
    args = ['curl', '-sS', '--unix-socket', '/run/nca/nca.sock', '-X', method,
            '-H', 'content-type: application/json', '-w', '\n%{http_code}']
    if body is not None:
        args += ['--data-binary', '@-']
    p = mx(machine, *args, 'http://localhost' + path,
           data=None if body is None else json.dumps(body))
    value, _, code = p.stdout.decode().rpartition('\n')
    status = int(code)
    if not 200 <= status < 300:
        raise RuntimeError(f'{method} {path}: HTTP {status}')
    return json.loads(value)


def install_bytes(machine, path, content):
    mx(machine, 'sh', '-c', 'umask 077; cat > "$1"', '_', path, data=content)


def machine_id(machine, hostname):
    rows = cli(machine, 'machines', 'list')['items']
    return next(row['id'] for row in rows if row['info']['hostname'] == hostname)


def join(source, target, scope):
    token = cli(source, 'token', 'create', '--scope', scope, '--ttl', '15m', '--max-uses', '1')['token']
    cli(target, 'join', '--peer', f'{SUB}.{10+int(source[1:])}:7400', '--token-stdin',
        '--advertise', f'{SUB}.{10+int(target[1:])}:7400', data=token)


def export(source, filename):
    path = '/var/lib/nca-live/' + filename
    result = cli(source, 'cluster', 'restore-authority', path)
    content = mx(source, 'cat', path).stdout
    digest = hashlib.sha256(content).hexdigest()
    assert digest == result['sha256']
    return content, digest


def init_restore(target, authority=None, pin=None):
    args = ['init', '--name', 'sec048-restored', '--advertise', f'{SUB}.{10+int(target[1:])}:7400',
            '--restore', '/var/lib/nca-live/old.db']
    if authority is not None:
        args += ['--restore-authority', '/var/lib/nca-live/' + authority]
    if pin is not None:
        args += ['--restore-authority-sha256', pin]
    return cli(target, *args, check=False)


def uninitialized(machine):
    p = mx(machine, 'sqlite3', '/var/lib/nca/local.db',
           "select count(*) from identity where key='machine_id'")
    return p.stdout.decode().strip() == '0'


def probe(machine, op, host, token=None, overlay=None, retired=False):
    body = {'op': op, 'host': host}
    if token is not None:
        body['token'] = token
    if overlay is not None:
        body['overlay'] = overlay
    if retired:
        body['retired'] = True
    p = mx(machine, 'docker', 'run', '--rm', '-i', '--network', 'host',
           '-v', '/var/lib/nca:/fixture:ro', '-v', '/var/lib/nca-live:/probe-data:ro',
           'python:3.13.5-slim-bookworm', 'python', '/probe-data/tls_probe.py', data=json.dumps(body), check=False)
    try:
        result = json.loads(p.stdout)
    except ValueError:
        raise RuntimeError(f'{machine} {op} probe produced no structured result') from None
    if p.returncode:
        error = result.get('helper_error_type', 'unknown')
        sqlite_name = result.get('sqlite_error_name', 'not-sqlite')
        raise RuntimeError(f'{machine} {op} probe setup failed: {error} ({sqlite_name})')
    return result


def expected_denial(machine, args, label):
    p = init_restore(machine, *args)
    assert p.returncode != 0 and uninitialized(machine)
    status = cli(machine, 'cluster', 'status', check=False)
    assert status.returncode != 0
    emit('restore-refused', reason=label, exit_nonzero=True, target_uninitialized=True,
         cluster_status_denied=True)


def public_ca(machine):
    return mx(machine, 'cat', '/var/lib/nca/tls/ca.pem').stdout


def work_container(machine):
    p = mx(machine, 'docker', 'ps', '--filter', 'label=nca.alloc=sec048/pod/0', '--format', '{{.ID}}')
    ids = p.stdout.decode().splitlines()
    return ids[0] if len(ids) == 1 else None


def workload_matches(machine):
    cid = work_container(machine)
    if not cid:
        return False
    code = 'import os,sys; print("match" if os.environ.get("VALUE")==sys.stdin.read() else "mismatch")'
    return mx(machine, 'docker', 'exec', '-i', cid, 'python', '-c', code, data=SECRET).stdout.strip() == b'match'


def restored_overlay_delivery():
    backend = work_container('m7')
    raw = mx('m6', 'docker', 'ps', '--filter', 'label=nca.alloc=sec048/client/0', '--format', '{{.ID}}').stdout.decode().splitlines()
    if not backend or len(raw) != 1:
        return False
    ip = mx('m7', 'docker', 'inspect', '--format', '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}', backend).stdout.decode().strip()
    if not ip:
        return False
    code = 'import http.client,sys; c=http.client.HTTPConnection(sys.argv[1],18080,timeout=5); c.request("GET","/"); print(c.getresponse().status)'
    result = mx('m6', 'docker', 'exec', raw[0], 'python', '-c', code, ip, check=False)
    return result.returncode == 0 and result.stdout.strip() == b'200'


def main():
    first = cli('m1', 'init', '--name', 'sec048', '--advertise', f'{SUB}.11:7400')
    old_admin = first['admin_token']
    for m in ('m2', 'm3'):
        join('m1', m, 'join-control-plane')
    join('m1', 'm4', 'join')
    wait(lambda: len(cli('m1', 'cluster', 'status')['voters']) == 3, 'source voters')
    old_worker = machine_id('m1', 'm4')
    cli('m1', 'machine', 'label', old_worker, 'sec048=target')
    cli('m1', 'machine', 'label', machine_id('m1', 'm1'), 'sec048=source')
    api('m1', 'PUT', '/v1/secrets/fixture', {'value': SECRET})
    app = {'apps': [{'name': 'sec048', 'secrets': {'VALUE': 'fixture'},
                     'placement': {'selector': {'labels': {'sec048': 'target'}}},
                     'pods': [{'name': 'pod', 'image': 'python:3.13.5-slim-bookworm',
                               'replicas': 1, 'ports': [18080],
                               'command': ['python', '-m', 'http.server', '18080']},
                              {'name': 'client', 'image': 'python:3.13.5-slim-bookworm', 'replicas': 1,
                               'placement': {'selector': {'labels': {'sec048': 'source'}}},
                               'command': ['python', '-c', 'import time; time.sleep(3600)']}]}]}
    api('m1', 'PUT', '/v1/blueprint', app)
    wait(lambda: workload_matches('m4'), 'source workload startup')
    old_overlay = wait(lambda: mx('m4', 'wg', 'show', 'nca-wg', 'public-key').stdout.decode().strip(), 'old tunnel key')
    old_recipient = mx('m1', 'sqlite3', '/var/lib/nca/state.db',
                       f"select recipient_key from machine_identity where machine='{old_worker}'").stdout.decode().strip()
    assert old_recipient
    old_ca = public_ca('m1')
    install_bytes('m4', '/var/lib/nca-live/old-ca.pem', old_ca)
    install_bytes('m4', '/var/lib/nca-live/current-ca.pem', old_ca)
    mx('m4', 'sh', '-c', "umask 077; sqlite3 /var/lib/nca/local.db '.backup /var/lib/nca-live/old-identity.sqlite'")
    assert mx('m4', 'stat', '-c', '%a', '/var/lib/nca-live/old-identity.sqlite').stdout.strip() == b'600'
    assert probe('m4', 'inspect', f'{SUB}.11', retired=True)['certificate_loaded']
    emit('retired-identity-fixture', certificate_loaded=True, checkpoint_mode='600')
    stale, stale_hash = export('m1', 'stale.json')
    cli('m1', 'cluster', 'backup', '/var/lib/nca-live/old.db')
    backup = mx('m1', 'cat', '/var/lib/nca-live/old.db').stdout
    keys = mx('m1', 'sqlite3', '/var/lib/nca-live/old.db', 'select key from nca_backup_keys order by key').stdout.decode().splitlines()
    assert keys == ['cluster_id', 'data_key']
    cli('m1', 'machine', 'leave', old_worker, '--force')
    wait(lambda: old_worker not in {r['id'] for r in cli('m1', 'machines', 'list')['items']}, 'worker removal')
    current, current_hash = export('m1', 'current-a.json')
    assert current_hash != stale_hash
    stale_claim, current_claim = json.loads(stale)['claim'], json.loads(current)['claim']
    assert current_claim['authorization_epoch'] > stale_claim['authorization_epoch']
    assert old_overlay in current_claim['overlay_keys'] and old_recipient in current_claim['recipient_keys']
    emit('source', voters=3, worker_retired=True, backup_key_names=keys,
         old_overlay_sha256=hashlib.sha256(old_overlay.encode()).hexdigest(),
         old_control_ca_sha256=hashlib.sha256(old_ca).hexdigest(), authority_changed=True,
         authorization_epoch_before=stale_claim['authorization_epoch'],
         authorization_epoch_after=current_claim['authorization_epoch'], retired_keys_in_authority=True)
    for target in ('m5', 'm6'):
        install_bytes(target, '/var/lib/nca-live/old.db', backup)
    install_bytes('m5', '/var/lib/nca-live/current-a.json', current)
    cutover = init_restore('m5', 'current-a.json', current_hash)
    assert cutover.returncode == 0
    cutover_ca = wait(lambda: public_ca('m5'), 'cutover CA')
    assert cutover_ca != old_ca
    wait(lambda: cli('m5', 'cluster', 'status'), 'cutover control plane')
    current_b, current_b_hash = export('m5', 'current-b.json')
    assert current_b_hash != current_hash
    cutover_claim = json.loads(current_b)['claim']
    assert cutover_claim['cluster'] == current_claim['cluster']
    assert cutover_claim['authorization_epoch'] > current_claim['authorization_epoch']
    assert old_overlay in cutover_claim['overlay_keys'] and old_recipient in cutover_claim['recipient_keys']
    emit('cutover', fresh_control_root=True, current_authority_pinned=True,
         authorization_epoch=cutover_claim['authorization_epoch'], retired_keys_in_authority=True)
    install_bytes('m6', '/var/lib/nca-live/stale.json', stale)
    install_bytes('m6', '/var/lib/nca-live/current-a.json', current)
    install_bytes('m6', '/var/lib/nca-live/current-b.json', current_b)
    expected_denial('m6', (None, None), 'missing authority and pin')
    expected_denial('m6', ('current-b.json', '0'*64), 'incorrect pin')
    expected_denial('m6', ('stale.json', current_b_hash), 'stale record against current pin')
    restored = init_restore('m6', 'current-b.json', current_b_hash)
    assert restored.returncode == 0
    fresh_admin = json.loads(restored.stdout)['admin_token']
    fresh_ca = wait(lambda: public_ca('m6'), 'restored CA')
    assert fresh_ca not in (old_ca, cutover_ca)
    wait(lambda: cli('m6', 'cluster', 'status'), 'restored control plane')
    history = cli('m6', 'machines', 'list')['items']
    former = next((r for r in history if r['id'] == old_worker), None)
    assert former is None or (former['state'] == 'leaving' and not former['joined'])
    for machine in ('m4', 'm7'):
        install_bytes(machine, '/var/lib/nca-live/current-ca.pem', fresh_ca)
    cli('m6', 'machine', 'label', machine_id('m6', 'm6'), 'sec048=source')
    join('m6', 'm7', 'join')
    new_worker = machine_id('m6', 'm7')
    cli('m6', 'machine', 'label', new_worker, 'sec048=target')
    wait(lambda: workload_matches('m7'), 'restored workload and vault delivery', 300)
    wait(restored_overlay_delivery, 'current encrypted overlay delivery', 180)
    new_admin_result = probe('m7', 'admin', f'{SUB}.16', fresh_admin)
    current_peer = probe('m7', 'peer', f'{SUB}.16')
    assert new_admin_result['status'] == 200 and current_peer['status'] == 200
    emit('live-endpoint-control', current_admin_status=200, current_worker_status=200)
    old_root = probe('m4', 'old-root', f'{SUB}.16')
    old_peer = probe('m4', 'peer', f'{SUB}.16', retired=True)
    old_admin_result = probe('m7', 'admin', f'{SUB}.16', old_admin)
    assert old_root['tls_rejected']
    assert old_peer['tls_rejected'] or old_peer['status'] in (401, 403, 410)
    assert old_admin_result['status'] in (401, 403)
    assert new_admin_result['status'] == 200
    assert current_peer['status'] == 200
    new_overlay = mx('m7', 'wg', 'show', 'nca-wg', 'public-key').stdout.decode().strip()
    new_port = int(mx('m7', 'wg', 'show', 'nca-wg', 'listen-port').stdout)
    valid_overlay = probe('m7', 'overlay', f'{SUB}.16', overlay={'public_key': new_overlay, 'port': new_port})
    old_overlay_result = probe('m7', 'overlay', f'{SUB}.16', overlay={'public_key': old_overlay, 'port': new_port})
    assert valid_overlay['status'] == 200 and old_overlay_result['status'] == 409
    after_key = mx('m6', 'sqlite3', '/var/lib/nca/state.db',
                   f"select public_key from machine_overlay where machine='{new_worker}'").stdout.decode().strip()
    assert after_key == new_overlay
    overlay_count = int(mx('m6', 'sqlite3', '/var/lib/nca/state.db',
                           f"select count(*) from retired_overlay_key where public_key='{old_overlay}'").stdout)
    recipient_count = int(mx('m6', 'sqlite3', '/var/lib/nca/state.db',
                             f"select count(*) from retired_recipient_key where recipient_key='{old_recipient}'").stdout)
    peers = mx('m6', 'wg', 'show', 'nca-wg', 'peers').stdout.decode().splitlines()
    assert overlay_count == 1 and recipient_count == 1 and old_overlay not in peers
    assert old_worker != new_worker
    emit('restored', old_root_tls_rejected=True, old_worker_rejected=True,
         old_admin_status=old_admin_result['status'], current_worker_status=current_peer['status'],
         current_admin_status=new_admin_result['status'], old_placement_fenced=True,
         current_overlay_update_status=valid_overlay['status'], retired_overlay_update_status=old_overlay_result['status'],
         retired_overlay_recorded=True, retired_recipient_recorded=True, old_overlay_absent_from_peers=True,
         fresh_worker_id=True, restored_app_and_vault_value=True, current_overlay_delivery=True,
         new_control_ca_sha256=hashlib.sha256(fresh_ca).hexdigest())
    emit('complete', result='all scripted assertions passed', note='review rubric and provenance separately')


if __name__ == '__main__':
    main()
