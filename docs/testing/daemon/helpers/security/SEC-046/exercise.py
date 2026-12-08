#!/usr/bin/env python3
"""SEC-046 live exercise. All emitted records are sanitized observations."""
import json
import os
import base64
from pathlib import Path
import subprocess
import time

P = os.environ['LIVE_PREFIX']
SUB = os.environ['LIVE_SUBNET_PREFIX']
REG = {i: os.environ[f'SEC046_REG{i}'] for i in (4, 5)}
MARK = {4: 'SEC046-app4-v1-synthetic', 5: 'SEC046-app5-v1-synthetic'}
PASSWORD = {i: f'SEC046-reg{i}-v1-synthetic' for i in (4, 5)}
ALL = list(MARK.values()) + list(PASSWORD.values())
OUT = Path(os.environ['SEC046_ARTIFACTS']) / 'observations.jsonl'
START = time.monotonic()


def emit(phase, **data):
    row = {'phase': phase, 'elapsed_s': round(time.monotonic() - START, 2), **data}
    line = json.dumps(row, sort_keys=True)
    assert not any(v in line for v in ALL)
    print(line, flush=True)
    with OUT.open('a') as f:
        f.write(line + '\n')


def cmd(args, data=None, check=True, timeout=120):
    p = subprocess.run(args, input=data, text=True, capture_output=True, timeout=timeout)
    if check and p.returncode:
        raise RuntimeError(f'command failed: {args[:4]!r}, exit={p.returncode}')
    return p


def mx(machine, *args, data=None, check=True):
    return cmd(['docker', 'exec', '-i', f'{P}-{machine}', *args], data, check)


def api(method, path, body=None, machine='m1'):
    args = ['curl', '-sS', '--unix-socket', '/run/nca/nca.sock', '-X', method,
            '-H', 'content-type: application/json', '-w', '\n%{http_code}']
    if body is not None:
        args += ['--data-binary', '@-']
    args += ['http://localhost' + path]
    raw = mx(machine, *args, data=None if body is None else json.dumps(body)).stdout
    payload, _, code = raw.rpartition('\n')
    return int(code), json.loads(payload) if payload else None


def must(method, path, body=None):
    status, payload = api(method, path, body)
    if status < 200 or status >= 300:
        raise RuntimeError(f'{method} {path}: HTTP {status}')
    return payload


def wait(fn, label, timeout=180):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        try:
            result = fn()
            if result:
                return result
        except (RuntimeError, ValueError, KeyError, json.JSONDecodeError):
            pass
        time.sleep(2)
    raise TimeoutError(label)


def probe(machine, data):
    p = mx(machine, 'docker', 'run', '--rm', '-i', '--network', 'host',
           '-v', '/var/lib/nca:/fixture:ro', '-v', '/tmp/sec046-probe.py:/probe.py:ro',
           'python:3.13.5-slim-bookworm', 'python', '/probe.py', data=json.dumps(data), check=False)
    try:
        output = json.loads(p.stdout)
    except ValueError:
        raise RuntimeError(f'{machine} probe failed without valid observation') from None
    if p.returncode:
        raise RuntimeError(f'{machine} probe rejected expected outcome: {output}')
    return output


def view(machine):
    return probe(machine, {'op': 'view', 'voter_ip': SUB + '.11', 'forbidden_values': ALL})['assignments']


def assignment(machine, app, job=False):
    matches = [r for r in view(machine) if r['instance'].startswith(app + '/')
               and (('.' in r['instance'].split('/')[1]) == job) and r['state'] == 'active']
    return matches[0] if len(matches) == 1 else None


def tuple_of(row):
    return {key: row[key] for key in ('instance', 'generation', 'allocated_at')}


def grant(machine, row, owner, app_version=1, reg_version=1):
    expected = {'environment': {'VALUE': MARK[owner]},
                'registry': {'server': REG[owner].split('/')[0], 'username': f'fixture{owner}',
                             'password': PASSWORD[owner], 'secret': f'reg{owner}', 'version': reg_version}}
    other = 5 if owner == 4 else 4
    return probe(machine, {'voter_ip': SUB + '.11', 'assignment': tuple_of(row), 'expected': expected,
                           'forbidden_values': [MARK[other], PASSWORD[other]]})


def deny(machine, row):
    return probe(machine, {'voter_ip': SUB + '.11', 'assignment': tuple_of(row),
                           'expect_denied': True, 'forbidden_values': ALL})


def containers(machine, prefix):
    p = mx(machine, 'docker', 'ps', '--filter', 'label=nca.alloc', '--format',
           '{{.ID}} {{.Label "nca.alloc"}}')
    return [line.split()[0] for line in p.stdout.splitlines()
            if len(line.split()) == 2 and line.split()[1].startswith(prefix)]


def verify_container(machine, instance, expected):
    ids = containers(machine, instance)
    if len(ids) != 1:
        return False
    code = 'import os,sys; print("match" if os.environ.get("VALUE")==sys.stdin.read() else "mismatch")'
    return mx(machine, 'docker', 'exec', '-i', ids[0], 'python', '-c', code, data=expected).stdout.strip() == 'match'


def blueprint(where4='m4', replicas4=1):
    apps = []
    for i, where in ((4, where4), (5, 'm5')):
        apps.append({'name': f'a{i}', 'secrets': {'VALUE': f'app{i}'},
                     'placement': {'selector': {'labels': {'sec046': where}}},
                     'pods': [{'name': 'pod', 'image': REG[i], 'replicas': replicas4 if i == 4 else 1,
                               'command': ['python', '-c', 'import time; time.sleep(3600)']}],
                     'jobs': [{'name': 'job', 'image': REG[i], 'retries': 0,
                               'command': ['python', '-c', 'import time; time.sleep(3600)']}]})
    return {'registries': [{'name': f'r{i}', 'url': 'http://' + REG[i].split('/')[0],
                             'auth': {'username': f'fixture{i}', 'password': {'secret': f'reg{i}'}}}
                            for i in (4, 5)], 'apps': apps}


def fingerprints(machine):
    code = '''import hashlib,json,sqlite3
c=sqlite3.connect("file:/fixture/local.db?mode=ro",uri=True)
print(json.dumps({k:hashlib.sha256(v.encode() if isinstance(v,str) else v).hexdigest() for k,v in c.execute("select key,value from identity")}))'''
    p = mx(machine, 'docker', 'run', '--rm', '-i', '--network', 'none',
           '-v', '/var/lib/nca:/fixture:ro', 'python:3.13.5-slim-bookworm', 'python', '-c', code)
    return json.loads(p.stdout)


def authority_sentinels():
    code = '''import base64,json,sqlite3
c=sqlite3.connect("file:/fixture/local.db?mode=ro",uri=True)
keys=("ca.key","worker_ca.key","data_key")
print(json.dumps([base64.b64encode(v.encode() if isinstance(v,str) else v).decode() for k,v in c.execute("select key,value from identity") if k in keys]))'''
    p = mx('m1', 'docker', 'run', '--rm', '-i', '--network', 'none',
           '-v', '/var/lib/nca:/fixture:ro', 'python:3.13.5-slim-bookworm', 'python', '-c', code)
    values = [base64.b64decode(v) for v in json.loads(p.stdout)]
    assert len(values) == 3 and all(values)
    return values


def scan_local(machine, sentinels, forbidden):
    # Read in memory only, never persist raw worker data, key material, or journal lines.
    listing = mx(machine, 'find', '/var/lib/nca', '-maxdepth', '3', '-type', 'f').stdout.splitlines()
    count = 0
    for path in listing:
        p = subprocess.run(['docker', 'exec', f'{P}-{machine}', 'cat', path],
                           capture_output=True, timeout=30)
        if p.returncode:
            raise RuntimeError(f'{machine} could not inspect local state')
        count += sum(p.stdout.count(value) for value in sentinels + [v.encode() for v in forbidden])
    journal = subprocess.run(['docker', 'exec', f'{P}-{machine}', 'journalctl', '-u', 'nca.service',
                              '--no-pager', '-o', 'cat'], capture_output=True, timeout=30, check=True).stdout
    count += sum(journal.count(value) for value in sentinels + [v.encode() for v in forbidden])
    assert count == 0
    return {'state_files': len(listing), 'forbidden_matches': count}


def socket_code(machine, method, path, body=None):
    return api(method, path, body, machine)[0]


def main():
    members = wait(lambda: must('GET', '/v1/machines')['items'], 'machines')
    ids = {x['info']['hostname']: x['id'] for x in members}
    assert set(ids) >= {f'm{i}' for i in range(1, 6)}
    status = wait(lambda: (s if len((s := must('GET', '/v1/status'))['voters']) == 3 else None), 'three voters')
    assert set(status['voters']) == {ids[x] for x in ('m1', 'm2', 'm3')}
    emit('membership', voters=3, workers=2, verified=True)
    for i in (4, 5):
        must('POST', f'/v1/machines/{ids[f"m{i}"]}:label', {'labels': {'sec046': f'm{i}'}})
        must('PUT', f'/v1/secrets/app{i}', {'value': MARK[i]})
        must('PUT', f'/v1/secrets/reg{i}', {'value': PASSWORD[i]})
    root = fingerprints('m1')
    sentinels = authority_sentinels()
    keys = ('ca.key', 'worker_ca.key', 'data_key')
    assert all(k in root for k in keys)
    for i in (4, 5):
        local = fingerprints(f'm{i}')
        matches = sum(root[k] in local.values() for k in keys)
        assert matches == 0 and not any(k in local for k in keys)
        socket = mx(f'm{i}', 'stat', '-c', '%a:%u:%g', '/run/nca/nca.sock').stdout.strip()
        read = socket_code(f'm{i}', 'GET', '/v1/secrets')
        write = socket_code(f'm{i}', 'PUT', '/v1/secrets/unauthorized', {'value': 'synthetic-denied'})
        assert socket == '600:0:0' and read in (401, 403) and write in (401, 403)
        emit('worker-authority', worker=f'm{i}', shared_key_matches=matches, socket=socket,
             cluster_read_status=read, cluster_write_status=write)
    assert socket_code('m1', 'GET', '/v1/secrets') == 200
    assert socket_code('m1', 'GET', '/v1/secrets/unauthorized') == 404
    must('PUT', '/v1/blueprint', blueprint())
    for i in (4, 5):
        must('POST', f'/v1/apps/a{i}/jobs/job:run', {})
    rows = {}
    for i in (4, 5):
        for job in (False, True):
            name = 'job' if job else 'pod'
            row = wait(lambda: assignment(f'm{i}', f'a{i}', job), f'm{i} {name} assignment')
            rows[(i, name)] = row
            wait(lambda: verify_container(f'm{i}', row['instance'], MARK[i]), f'm{i} {name} startup')
            result = grant(f'm{i}', row, i)
            denied = deny(f'm{9-i}', row)
            emit('initial', owner=f'm{i}', kind=name, receipt=tuple_of(row),
                 own_status=result['status'], other_status=denied['status'], workload_value_matches=True)
    for i in (4, 5):
        other = 9 - i
        emit('worker-state-scan', worker=f'm{i}', **scan_local(f'm{i}', sentinels, [MARK[other], PASSWORD[other]]))
    # Retire the old allocation before changing placement. A placement edit alone
    # does not necessarily evict a running pod.
    must('POST', '/v1/apps/a4/pods/pod:scale', {'replicas': 0})
    wait(lambda: not assignment('m4', 'a4') and not containers('m4', 'a4/pod/0'),
         'old a4 allocation retired', 240)
    deny('m4', rows[(4, 'pod')])
    emit('retire', worker='m4', receipt=tuple_of(rows[(4, 'pod')]), former_denied=True)
    must('PUT', '/v1/blueprint', blueprint('m5', 0))
    committed = must('GET', '/v1/blueprint')
    app = next(a for a in committed['apps'] if a['name'] == 'a4')
    pod = next(p for p in app['pods'] if p['name'] == 'pod')
    assert app['placement']['selector']['labels']['sec046'] == 'm5' and pod['replicas'] == 0
    emit('selector-committed', target='m5', replicas=0, verified=True)
    must('POST', '/v1/apps/a4/pods/pod:scale', {'replicas': 1})
    moved = wait(lambda: assignment('m5', 'a4'), 'a4 reassigned to m5', 240)
    wait(lambda: verify_container('m5', moved['instance'], MARK[4]), 'reassigned a4 starts')
    assert tuple_of(moved) != tuple_of(rows[(4, 'pod')])
    grant('m5', moved, 4)
    deny('m4', moved)
    emit('positive-control', assigned='m5', former='m4', receipt=tuple_of(moved), granted=True, former_denied=True)
    # A new credential version must be usable by the real registry as well.
    MARK[4] = 'SEC046-app4-v2-synthetic'
    PASSWORD[4] = 'SEC046-reg4-v2-synthetic'
    ALL.extend([MARK[4], PASSWORD[4]])
    h = cmd(['docker', 'run', '--rm', '-i', 'caddy:2.10.2', 'caddy', 'hash-password', '--bcrypt-cost', '4'], PASSWORD[4] + '\n').stdout.strip()
    Path(os.environ['REGISTRY_WORK'], 'auth4', 'htpasswd').write_text('fixture4:' + h + '\n')
    cmd(['docker', 'restart', P + '-reg4'])
    must('PUT', '/v1/secrets/reg4', {'value': PASSWORD[4]})
    must('PUT', '/v1/secrets/app4', {'value': MARK[4]})
    newer = wait(lambda: (r if (r := assignment('m5', 'a4')) and tuple_of(r) != tuple_of(moved) else None), 'rotated a4 assignment')
    wait(lambda: verify_container('m5', newer['instance'], MARK[4]), 'rotated a4 startup')
    grant('m5', newer, 4, 2, 2)
    deny('m4', newer)
    deny('m4', rows[(4, 'pod')])
    emit('rotation', assigned='m5', former='m4', receipt=tuple_of(newer), app_version=2,
         registry_version=2, newer_granted=True, former_denied=True)
    mx('m4', 'systemctl', 'restart', 'nca.service')
    wait(lambda: mx('m4', 'systemctl', 'is-active', 'nca.service').stdout.strip() == 'active', 'worker restart')
    wait(lambda: deny('m4', newer), 'post-restart denial')
    grant('m5', newer, 4, 2, 2)
    emit('post-restart-scan', worker='m4', **scan_local('m4', sentinels, [MARK[4], PASSWORD[4]]))
    emit('restart', worker='m4', later_version_denied=True, assigned_worker_granted=True)
    emit('complete', result='all scripted assertions passed', note='review source, preconditions and rubric separately')


if __name__ == '__main__':
    main()
