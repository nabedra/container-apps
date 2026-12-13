#!/usr/bin/env python3
"""Check routine diagnostics for synthetic config on the disposable v3 fixture."""

import base64
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
import sys
import time
from unittest.mock import patch
from uuid import uuid4

from nabedra_container_apps import App, Secret
from nabedra_container_apps.errors import NotFoundError

from v3_fixture import FIXTURE, IMAGE, SUBNET, VOTERS, Http, emit, local, sdk


MACHINES = ('m1', 'm2', 'm3', 'm4')
PROJECTION = '/etc/vdep006-placeholder'
READY = 'synthetic config file is readable'


class Scan:
    def __init__(self, markers):
        self.patterns = {
            'plaintext': [marker.encode() for marker in markers],
            'json_escaped': [json.dumps(marker, ensure_ascii=ascii_only)[1:-1].encode()
                             for marker in markers for ascii_only in (True, False)],
            'base64': [base64.b64encode(marker.encode()) for marker in markers],
        }
        self.rows = defaultdict(Counter)

    def counts(self, payload):
        return {name: sum(payload.count(pattern) for pattern in patterns)
                for name, patterns in self.patterns.items()}

    def observe(self, surface, payload):
        row = self.rows[surface]
        row.update(captures=1, bytes=len(payload))
        row.update(self.counts(payload))

    def verify_controls(self):
        counts = {}
        for encoding, patterns in self.patterns.items():
            # Each positive control is its own in-memory capture, outside the live observations.
            counts[encoding] = sum(self.counts(pattern)[encoding] == 1 for pattern in patterns)
            assert counts[encoding] == len(patterns), 'synthetic control missed'
        emit('positive controls', detections=counts)

    def summarize(self):
        for surface, counts in sorted(self.rows.items()):
            emit('scan counts', surface=surface, **counts)
        return sum(row[encoding] for row in self.rows.values() for encoding in self.patterns)


def wait_for(predicate, seconds=40):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        result = predicate()
        if result:
            return result
        time.sleep(0.5)
    raise AssertionError('condition did not hold within the wait budget')


def fixture(sha):
    assert (FIXTURE, SUBNET) == ('nca-v3check', '172.31.238')
    for machine in MACHINES:
        assert local(machine, 'sha256sum', '/usr/local/bin/nca').stdout.split()[0].decode() == sha
    states = [Http(machine).ok('GET', 'cluster/status') for machine in VOTERS]
    assert len({state['id'] for state in states}) == 1
    for state in states:
        assert state['name'] == FIXTURE and state['quorum_available'] and state['machine_count'] == 4
        assert sorted(map(int, state['voter_ids'])) == [1, 2, 4]
    emit('fixture', fixture=FIXTURE, sha256=sha, controllers=3, workers=1)


def scan_sdk_responses(transport, scan):
    fetch = transport._attempt

    def attempt(method, target, *args, **kwargs):
        answer = fetch(method, target, *args, **kwargs)
        route = target.split('?', 1)[0].split('/')[2:]
        if answer.body and route[0] in ('apps', 'secrets', 'deployments', 'deploy'):
            # Keep routes and status counts, without resource IDs or response bodies.
            surface = '/'.join([route[0], *route[2:]])
            scan.observe(f'API {method} {surface} {answer.status}', answer.body)
        return answer

    return patch.object(transport, '_attempt', attempt)


def scan_cli(scan, args, expected_status):
    result = local('m1', 'nca', '--context', 'local', '--json', *args, check=False)
    assert (result.returncode == 0) == expected_status
    surface = 'CLI ' + ' '.join(args[:2])
    scan.observe(surface + ' stdout', result.stdout)
    scan.observe(surface + ' stderr', result.stderr)
    assert result.stdout if expected_status else result.stderr


def deploy_and_watch(cluster, app, scan):
    http = Http('m2')
    with closing(http.connection()) as connection:
        http.send(connection, 'GET', 'events?follow=true&types=app.created')
        response = connection.getresponse()
        assert response.status == 200 and 'ndjson' in response.getheader('Content-Type', '')
        preview = cluster.deploy(app, dry_run=True)
        assert [change.resource_id for change in preview.changes] == [app.id]
        receipt = cluster.deploy(preview)
        assert receipt.action == 'created'
        scan.observe('SDK preview and receipt repr', repr((preview, receipt)).encode())
        line = response.readline()
        assert line
        scan.observe('watch raw app.created event', line)
        event = json.loads(line)
        assert event['type'] == 'app.created' and event['app_id'] == app.id
    assert receipt.wait_ready(timeout='60s').state == 'ready'


def ready_pod(cluster, name, generation):
    pods = cluster.apps.pods(name)
    if len(pods) == 1 and pods[0].generation == generation and pods[0].ready:
        return pods[0]
    return None


def projected(cluster, name, pod):
    # This fixture workload only reports whether it could read a nonempty file.
    with cluster.apps.logs(name, pod_id=pod.id, tail=5) as stream:
        return any(entry.message == READY for entry in stream)


def absent(get, name):
    try:
        get(name)
    except NotFoundError:
        return True
    return False


def no_containers(name):
    for machine in MACHINES:
        result = local(machine, 'docker', 'ps', '-a', '--filter', 'label=nca.alloc',
                       '--format', '{{.Label "nca.alloc"}}')
        if name.encode() in result.stdout:
            return False
    return True


def exercise(cluster, scan, original, changed):
    tag = f'vdep006-{uuid4().hex[:8]}'
    name = f'{tag}-config'
    app = App(tag, image=IMAGE, port=None, reserved_cpu=0.1, reserved_memory='32Mi',
              stop_timeout='1s', max_runtime='5m', files={PROJECTION: Secret(name)},
              command=['sh', '-ec', f'test -r {PROJECTION}; test -s {PROJECTION}; '
                                    f'echo "{READY}"; exec sleep 600'])
    assert absent(cluster.apps.get, app.id) and absent(cluster.secrets.get, name)
    try:
        first = cluster.secrets.set(name, original)
        assert first.version == 1
        deploy_and_watch(cluster, app, scan)
        before = wait_for(lambda: ready_pod(cluster, app.id, 1))
        wait_for(lambda: projected(cluster, app.id, before), seconds=10)

        second = cluster.secrets.set(name, original)
        readback = cluster.secrets.get(name)
        after = ready_pod(cluster, app.id, 1)
        assert first.version == second.version == readback.version == 1
        assert after is not None and after.id == before.id
        scan.observe('SDK equal-write metadata repr', repr((first, second, readback)).encode())
        emit('equal configuration sets', returned_versions=[first.version, second.version],
             readback_version=readback.version, generation=after.generation, same_pod=True)

        updated = cluster.secrets.set(name, changed)
        assert updated.version == cluster.secrets.get(name).version == 2
        replacement = wait_for(lambda: ready_pod(cluster, app.id, 2))
        assert replacement.id != before.id
        wait_for(lambda: projected(cluster, app.id, replacement), seconds=10)
        emit('changed configuration control', version=updated.version,
             ready_generations=[before.generation, replacement.generation], readable_files=2)

        declared = cluster.apps.get(app.id)
        status = cluster.apps.status(app.id)
        history = cluster.apps.history(app.id)
        assert declared.files[PROJECTION] == Secret(name)
        assert status.ready_pods == 1 and history
        scan.observe('SDK app declaration, status and history repr', repr((declared, status, history)).encode())
        scan_cli(scan, ('secret', 'get', name), True)
        for command in ('get', 'status', 'pods', 'history'):
            scan_cli(scan, ('app', command, app.id), True)
    finally:
        try:
            cluster.apps.remove(app.id)
        except NotFoundError:
            pass
        cluster.secrets.remove(name)
        assert absent(cluster.apps.get, app.id) and absent(cluster.secrets.get, name)
        wait_for(lambda: no_containers(app.id), seconds=30)
        emit('cleanup', app_absent=True, secret_absent=True, workload_containers=0)
    scan_cli(scan, ('secret', 'get', name), False)


def main(sha):
    fixture(sha)
    markers = tuple(f'Synthetic config {uuid4().hex}: "café" \\ example\nplaceholder'
                    for _ in range(2))
    scan = Scan(markers)
    scan.verify_controls()
    start = int(time.time())
    emit('run start', time_utc=datetime.fromtimestamp(start, timezone.utc).isoformat())
    with sdk() as cluster, scan_sdk_responses(cluster._transport, scan):
        try:
            exercise(cluster, scan, *markers)
        finally:
            for machine in MACHINES:
                result = local(machine, 'journalctl', '-u', 'nca', '--since', f'@{start}',
                               '--no-pager', '-o', 'json')
                scan.observe(f'NCA journal {machine}', result.stdout)
            hits = scan.summarize()
    emit('result', matches=hits)
    return int(bool(hits))


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv[1]))
    except Exception as error:
        # Preserve the type and helper line only. Server diagnostics stay in memory.
        frame = error.__traceback__
        line = None
        while frame is not None:
            if frame.tb_frame.f_code.co_filename == __file__:
                line = frame.tb_lineno
            frame = frame.tb_next
        emit('incomplete', error_type=type(error).__name__, helper_line=line)
        sys.exit(1)
