#!/usr/bin/env python3
"""Verify workload-file snapshots and secret rotation on the disposable fixture."""

import hashlib
import json
import sys
import time
import traceback
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from nabedra_container_apps import Cluster, Job, Secret
from nabedra_container_apps.errors import NotFoundError

from live_pods import (
    IMAGE, MACHINES, REDACT, SUBNET, WORK, admin, application, containers,
    denied, emit, fixture, host, inner, inspect, lookup, wait,
)

ROOT = '/dev/shm/nca-workload-files'
LITERAL = '/vpod/config'
SECRET = '/vpod/credential'


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def scan(surface, data):
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, default=str)
    if any(secret in text for secret in REDACT):
        raise AssertionError(f'canary appeared in {surface}')
    emit('canary scan', surface=surface, bytes=len(text.encode()), hits=0)


def observe(cid, expected, machine='m3'):
    data = inspect(machine, cid)
    mounts = sorted((item for item in data['Mounts'] if item['Destination'] in expected),
                    key=lambda item: item['Destination'])
    assert [item['Destination'] for item in mounts] == sorted(expected), mounts
    for mount in mounts:
        path, source = mount['Destination'], mount['Source']
        assert mount['Type'] == 'bind' and mount['RW'] is False
        assert source.startswith(f'{ROOT}/')
        metadata = host(machine, 'stat', '-c', '%a %u %g', str(Path(source).parent)).stdout.strip()
        assert metadata == '700 0 0', metadata
        result = inner(machine, 'exec', '-u', '65534:65534', cid, 'sh', '-ec', '''
            id -u
            stat -c '%a' "$1"
            sha256sum "$1"
            awk -v p="$1" '$5 == p {print}' /proc/self/mountinfo
            if (echo unwanted >>"$1") 2>/dev/null; then exit 23; fi
        ''', 'vpod', path).stdout.splitlines()
        assert result[:2] == ['65534', '444'], result
        assert result[2].split()[0] == expected[path], result[2]
        assert len(result) == 4 and result[3].split()[5].startswith('ro,') and ' - tmpfs ' in result[3], result
        emit('workload file mount', machine=machine, container=cid, path=path, uid=65534,
             mode='0444', stage_parent=metadata, hash=expected[path], mountinfo=result[3],
             read_only_bind=True, write_rejected=True, source=source, image=data['Config']['Image'])
    scan(f'Docker config for {cid}', data)
    return {str(Path(item['Source']).parent) for item in mounts}


def gone(machine, stages):
    return all(host(machine, 'test', '!', '-e', stage, check=False).returncode == 0 for stage in stages)


def orphan_paths(machine):
    mounts = inner(machine, 'ps', '-aq', '--filter', 'label=nca.files').stdout.split()
    referenced = {str(Path(item['Source']).parent) for cid in mounts for item in inspect(machine, cid)['Mounts']
                  if item['Source'].startswith(f'{ROOT}/')}
    staged = set(host(machine, 'find', ROOT, '-mindepth', '1', '-maxdepth', '1', '-type', 'd',
                      check=False).stdout.splitlines())
    return staged - referenced


def generation(cluster, app, expected, seconds=45):
    def ready():
        pods = cluster.apps.pods(app)
        return pods if len(pods) == 1 and pods[0].ready and pods[0].generation == expected else None
    return wait(ready, seconds, description=f'{app} ready generation {expected}')[0]


def mounted(cluster):
    with fixture('007', cluster, ('m3',)) as prefix:
        name = f'{prefix}-canary'
        original, rotated = (f'vpod-{uuid4().hex}' for _ in range(2))
        REDACT.extend((original, rotated))
        initial = 'configuration-sentinel café 日本語\n'
        changed = 'configuration-update λ español\n'
        app_shell = '''
            exec su -s /bin/sh nobody -c '
                test -r /vpod/config; test -r /vpod/credential
                echo nonroot-$(id -u)
                until test -e /tmp/open; do sleep 0.2; done
                exec httpd -f -p "$PORT"
            '
        '''
        job_shell = '''
            exec su -s /bin/sh nobody -c '
                test -r /vpod/config; test -r /vpod/credential
                echo nonroot-$(id -u)
                until test -e /tmp/open; do sleep 0.2; done
                sha256sum /vpod/config /vpod/credential
            '
        '''

        def app(literal):
            return application(prefix, 'app', 'm3', app_shell, port=8080,
                               files={LITERAL: literal, SECRET: Secret(name)})

        job = Job(f'{prefix}-job', image=IMAGE, command=['sh', '-ec', job_shell],
                  requires={prefix: 'm3'}, stop_timeout='1s', timeout='5m',
                  files={LITERAL: initial, SECRET: Secret(name)})
        bystander = application(prefix, 'bystander', 'm3', 'exec sleep 600', port=None)
        initial_app = app(initial)
        app_id = initial_app.id
        try:
            secret_v1 = cluster.secrets.set(name, original)
            preview = admin(cluster, [('app', initial_app.to_dict()), ('job', job.to_dict())], preview=True)
            scan('initial deployment preview', preview)
            receipt = cluster.deploy(initial_app)
            cluster.deploy(job)
            cluster.deploy(bystander)
            app_v1 = lookup('m3', app_id)
            inner('m3', 'exec', app_v1, 'touch', '/tmp/open')
            first = generation(cluster, app_id, 1)
            other = generation(cluster, bystander.id, 1)
            other_cid = lookup('m3', bystander.id)
            attempt_one = cluster.jobs.run(job.id)
            job_v1 = lookup('m3', job.id, run_id=attempt_one.id)
            first_stages = observe(app_v1, {LITERAL: digest(initial), SECRET: digest(original)})
            first_stages |= observe(job_v1, {LITERAL: digest(initial), SECRET: digest(original)})
            assert not gone('m3', first_stages)
            try:
                scan('synthetic preview control', {'message': original})
            except AssertionError:
                emit('controls detected', fake_preview_leak=True, retained_mount=True)
            else:
                raise AssertionError('preview control missed generated canary')
            for cid in (app_v1, job_v1):
                assert 'nonroot-65534' in inner('m3', 'logs', cid).stdout
            emit('initial generation and attempt', app=asdict(first), attempt=asdict(attempt_one), secret_version=secret_v1.version)

            started = time.monotonic()
            updated = cluster.deploy(app(changed))

            def generations(old):
                values = containers('m3', app_id)
                return values if old in values and len(values) == 2 else None

            both = wait(lambda: generations(app_v1), description='both literal generations')
            app_v2 = next(cid for cid in both if cid != app_v1)
            assert updated.status().state == 'rolling_out'
            observe(app_v1, {LITERAL: digest(initial), SECRET: digest(original)})
            second_stages = observe(app_v2, {LITERAL: digest(changed), SECRET: digest(original)})
            emit('held literal rollout', deployment=updated.id, pods=[asdict(pod) for pod in cluster.apps.pods(app_id)])
            inner('m3', 'exec', app_v2, 'touch', '/tmp/open')
            second = generation(cluster, app_id, 2)
            elapsed = round(time.monotonic() - started, 3)
            assert second.generation == first.generation + 1 and elapsed <= 180
            emit('literal rollout complete', pod=asdict(second), elapsed=elapsed)
            for _ in range(3):
                assert cluster.secrets.set(name, original).version == secret_v1.version
                assert cluster.apps.status(app_id).generation == 2
                assert cluster.apps.pods(app_id)[0].id == second.id
            emit('equal writes', count=3, generation=2, secret_version=secret_v1.version)

            started = time.monotonic()
            secret_v2 = cluster.secrets.set(name, rotated)
            assert secret_v2.version == secret_v1.version + 1
            attempt_two = cluster.jobs.run(job.id)
            job_v2 = lookup('m3', job.id, run_id=attempt_two.id)
            both = wait(lambda: generations(app_v2), description='both secret generations')
            app_v3 = next(cid for cid in both if cid != app_v2)
            observe(app_v2, {LITERAL: digest(changed), SECRET: digest(original)})
            third_stages = observe(app_v3, {LITERAL: digest(changed), SECRET: digest(rotated)})
            observe(job_v1, {LITERAL: digest(initial), SECRET: digest(original)})
            third_stages |= observe(job_v2, {LITERAL: digest(initial), SECRET: digest(rotated)})
            emit('held secret rollout and overlapping attempts', pods=[asdict(pod) for pod in cluster.apps.pods(app_id)],
                 runs=[asdict(cluster.jobs.runs.get(attempt.id)) for attempt in (attempt_one, attempt_two)])
            inner('m3', 'exec', app_v3, 'touch', '/tmp/open')
            third = generation(cluster, app_id, 3, seconds=180)
            assert third.generation == second.generation + 1
            assert lookup('m3', bystander.id) == other_cid
            assert generation(cluster, bystander.id, 1).id == other.id
            emit('secret rollout complete', pod=asdict(third), elapsed=round(time.monotonic() - started, 3),
                 version=secret_v2.version, untouched=other.id)

            for cid, attempt in ((job_v1, attempt_one), (job_v2, attempt_two)):
                inner('m3', 'exec', cid, 'touch', '/tmp/open')
                done = cluster.jobs.runs.wait(attempt.id, timeout='40s')
                assert done.state == 'succeeded' and done.attempt == len(done.attempts) == 1, done
                with cluster.jobs.runs.logs(attempt.id, attempt=1) as stream:
                    logs = [entry.message for entry in stream]
                expected_hash = digest(original if cid == job_v1 else rotated)
                assert f'{expected_hash}  {SECRET}' in logs
                scan(f'job logs {attempt.id}', logs)
                emit('job finished', attempt=asdict(done))

            history = cluster._transport.request('GET', f'/v3/apps/{app_id}/history')
            assert initial in json.dumps(history, ensure_ascii=False).replace('\\n', '\n')
            for route in (f'/v3/apps/{app_id}', f'/v3/apps/{app_id}/status', f'/v3/apps/{app_id}/pods',
                          f'/v3/deployments/{receipt.id}', f'/v3/deployments/{updated.id}', f'/v3/jobs/{job.id}',
                          f'/v3/runs/{attempt_one.id}', f'/v3/runs/{attempt_two.id}', f'/v3/secrets/{name}'):
                data = cluster._transport.request('GET', route)
                scan(route, data)
            scan('declaration history with original literal present', history)
            with cluster.apps.logs(app_id) as stream:
                scan('app API logs', [entry.message for entry in stream])
            for machine in MACHINES:
                scan(f'NCA journal {machine}', host(machine, 'journalctl', '-u', 'nca', '-n', '1000',
                                                    '--no-pager', '-o', 'cat').stdout)
                assert not orphan_paths(machine), (machine, orphan_paths(machine))
                emit('staging scan', machine=machine, orphan_paths=[])

            wait(lambda: gone('m3', first_stages | second_stages), 15,
                 description='normal cleanup of replaced app and completed older job snapshots')
            emit('normal teardown clean', stages=sorted(first_stages | second_stages))

            host('m3', 'systemctl', 'kill', '--signal=SIGKILL', '--kill-whom=main', 'nca')
            host('m3', 'systemctl', 'restart', 'nca')
            wait(lambda: host('m3', 'test', '-S', '/run/nca/nca.sock', check=False).returncode == 0,
                 description='restarted worker daemon')
            assert app_v3 in containers('m3', app_id)
            observe(app_v3, {LITERAL: digest(changed), SECRET: digest(rotated)})
            cluster.apps.remove(app_id)
            start_cleanup = time.monotonic()
            wait(lambda: not containers('m3', app_id, all=True), seconds=20, description='app teardown')
            wait(lambda: gone('m3', third_stages), seconds=15, description='snapshot cleanup following daemon restart')
            emit('teardown clean after SIGKILL and restart', elapsed=round(time.monotonic() - start_cleanup, 3),
                 stages=sorted(third_stages), orphans=sorted(orphan_paths('m3')))
        finally:
            for item in cluster.jobs.runs.list(job.id):
                if item.state in ('pending', 'running'):
                    cluster.jobs.runs.cancel(item.id)
            for collection, declaration in ((cluster.jobs, job.id), (cluster.apps, app_id)):
                try:
                    collection.remove(declaration)
                except NotFoundError:
                    pass
            try:
                cluster.secrets.remove(name)
            except NotFoundError:
                pass


def validation(cluster):
    with fixture('007edge', cluster, ('m3',)) as prefix:
        machine = 'm3'
        base = application(prefix, 'edge', machine, 'exec sleep 240', port=None)
        first = 'é' * 10 + 'a' * (2**19 - 20)
        second = '漢' + 'b' * (2**19 - 3)
        payload = {'/vpod/one': first, '/vpod/two': second}
        assert sum(len(value.encode()) for value in payload.values()) == 2**20
        boundary = {**base.to_dict(), 'files': payload}
        accepted = admin(cluster, [('app', boundary)])
        cid = lookup(machine, base.id)
        boundary_stages = observe(cid, {path: digest(value) for path, value in payload.items()}, machine)
        before = cluster.apps.status(base.id).generation
        emit('1 MiB UTF-8 accepted', total=2**20, characters=sum(map(len, payload.values())),
             unchanged_generation=before, deployment=accepted['id'])
        scenarios = [
            ('1 MiB plus one byte', {**boundary, 'files': {**payload, '/vpod/two': second + 'x'}}, 'files'),
            ('relative', {**boundary, 'files': {'vpod/one': 'relative'}}, 'files'),
            ('traversal', {**boundary, 'files': {'/vpod/../one': 'traversal'}}, 'files'),
            ('file ancestor', {**boundary, 'files': {'/vpod/one': 'parent', '/vpod/one/child': 'child'}}, 'files'),
            ('volume ancestor', {**boundary, 'files': {'/vpod/one': 'overlap'},
                                 'volumes': {'/vpod': {'name': 'mount', 'type': 'ephemeral', 'size': 16 * 2**20}}}, 'files'),
            ('reserved system destination', {**boundary, 'files': {'/proc/one': 'reserved'}}, 'files'),
        ]
        for scenario, spec, field in scenarios:
            denied(cluster, scenario, [('app', spec)], field)
            assert cluster.apps.status(base.id).generation == before
            assert lookup(machine, base.id) == cid
        cluster.apps.remove(base.id)
        wait(lambda: gone(machine, boundary_stages), 15, description='cleanup of boundary snapshots')

        link = inner(machine, 'run', '--rm', '--network', 'none', IMAGE, 'readlink', '/lib64').stdout.strip()
        assert link
        link_trial = application(prefix, 'symlink', machine, 'exec sleep 240', port=None,
                                 files={'/lib64/vpod-must-not-exist': 'symlink control'})
        receipt = cluster.deploy(link_trial)
        def error():
            return next((pod.message for pod in cluster.apps.pods(link_trial.id)
                         if pod.message and 'unsafe workload file destination' in pod.message), None)

        diagnosis = wait(error, seconds=30, description='unsafe destination error')
        assert '/lib64/vpod-must-not-exist' in diagnosis
        assert not containers(machine, link_trial.id, all=True)
        assert not orphan_paths(machine)
        untouched = inner(machine, 'run', '--rm', '--network', 'none', IMAGE, 'sh', '-ec',
                          'test ! -e /lib64/vpod-must-not-exist').returncode == 0
        assert untouched
        emit('symlink ancestor rejected by worker', symlink='/lib64', target=link,
             diagnosis=diagnosis, deployment=asdict(receipt.status()), untouched=True,
             invalid_containers=0, orphan_paths=[])


if __name__ == '__main__':
    try:
        operation = {'mounted': mounted, 'validation': validation}[sys.argv[1] if len(sys.argv) > 1 else 'mounted']
        with Cluster(f'https://{SUBNET}.12:7400', api_key=WORK.joinpath('api_key').read_text().strip()) as cluster:
            operation(cluster)
        emit('complete', check=operation.__name__)
    except Exception as err:
        emit('failed', check='workload files', exception=type(err).__name__, detail=str(err),
             traceback=traceback.format_exc())
        sys.exit(1)
