#!/usr/bin/env python3
"""Exercise workload files, process readiness and cgroup limits on the live.sh fixture."""

import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from nabedra_container_apps import App, Autoscale, Cluster, Metric
from nabedra_container_apps.errors import ContainerAppsError

MACHINES = ('m1', 'm2', 'm3', 'm4')
PREFIX = os.environ.get('LIVE_PREFIX', 'nca-v3check')
SUBNET = os.environ.get('LIVE_SUBNET_PREFIX', '172.31.238')
WORK = Path(os.environ.get('LIVE_WORK', f'/tmp/{PREFIX}'))
IMAGE = f'{SUBNET}.29:5000/live/busybox:stable'
REDACT = []


def emit(event, **details):
    line = json.dumps({'event': event, **details}, default=str, sort_keys=True)
    for value in REDACT:
        line = line.replace(value, '<redacted>')
    print(line, flush=True)


def run(*words, input=None, check=True, timeout=40):
    result = subprocess.run(words, input=input, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise AssertionError(f'command failed ({result.returncode}): {words[:4]} {result.stderr[:1000]}')
    return result


def host(machine, *words, **kwargs):
    return run('docker', 'exec', '-i', f'{PREFIX}-{machine}', *words, **kwargs)


def inner(machine, *words, **kwargs):
    return host(machine, 'docker', *words, **kwargs)


def wait(predicate, seconds=30, interval=0.25, *, description):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(interval)
    raise AssertionError(f'no {description} within {seconds}s')


def containers(machine, prefix, *, run_id=None, all=False):
    options = ['-a'] if all else []
    values = inner(machine, 'ps', *options, '--filter', 'label=nca.alloc',
                   '--format', '{{.ID}} {{.Label "nca.alloc"}}').stdout.splitlines()
    return [cid for cid, allocation in map(str.split, values)
            if prefix in allocation and (run_id is None or run_id in allocation)]


def inspect(machine, cid):
    return json.loads(inner(machine, 'inspect', cid).stdout)[0]


def lookup(machine, name, **kwargs):
    return wait(lambda: containers(machine, name, **kwargs), description=f'container for {name}')[0]


@contextmanager
def fixture(case, cluster, machines):
    prefix = f'pod{case}-{uuid4().hex[:6]}'
    try:
        for machine in machines:
            host('m2', 'nca', '--json', 'machine', 'label', f'{int(machine[1:]):016d}', f'{prefix}={machine}')
        emit('fixture', fixture=PREFIX, prefix=prefix, base_commit=run('git', 'rev-parse', 'HEAD').stdout.strip(),
             binary_sha=WORK.joinpath('candidate.sha256').read_text().split()[0],
             kernel=run('uname', '-r').stdout.strip(), topology=asdict(cluster.status()))
        yield prefix
    finally:
        clear_fixture(cluster, prefix, machines)


def clear_fixture(cluster, prefix, machines):
    for app in cluster.apps.list():
        if app.id.startswith(f'{prefix}-'):
            cluster.apps.remove(app.id)
    for job in cluster.jobs.list():
        if job.id.startswith(f'{prefix}-'):
            for attempt in cluster.jobs.runs.list(job.id):
                if attempt.state in ('pending', 'running'):
                    cluster.jobs.runs.cancel(attempt.id)
                    cluster.jobs.runs.wait(attempt.id, timeout='30s')
            cluster.jobs.remove(job.id)
    for machine in machines:
        host('m2', 'nca', '--json', 'machine', 'label', f'{int(machine[1:]):016d}', f'{prefix}-')


def admin(cluster, declarations, *, preview=False):
    body = {'resources': [{'kind': kind, 'spec': spec} for kind, spec in declarations], 'dry_run': preview}
    return cluster._transport.request('POST', '/v3/deploy', body, write='repeatable')


def denied(cluster, name, declarations, field):
    try:
        admin(cluster, declarations)
    except ContainerAppsError as err:
        assert err.status in (400, 409, 422), (name, err.status, err.message)
        assert field in f'{err.path} {err.message}', (name, field, err.path, err.message)
        emit('admin rejected', scenario=name, status=err.status, code=err.code, path=err.path,
             message=err.message, request=err.request_id)
    else:
        raise AssertionError(f'accepted invalid declaration: {name}')


def application(prefix, suffix, machine, shell, **kwargs):
    return App(f'{prefix}-{suffix}', image=IMAGE, command=['sh', '-ec', shell],
               requires={prefix: machine}, stop_timeout='1s', **kwargs)


def verify_worker_guards(cluster, worker, service):
    prior = cluster._transport.request('GET', f'/v3/apps/{worker.id}')
    generation = cluster.apps.status(worker.id).generation
    for field, value in (('routes', ['vpod.invalid']), ('health', '/ready')):
        denied(cluster, field, [('app', {**worker.to_dict(), field: value})], field)
        assert cluster._transport.request('GET', f'/v3/apps/{worker.id}') == prior
        assert cluster.apps.status(worker.id).generation == generation
    old_source = cluster._transport.request('GET', f'/v3/apps/{service.id}')
    source_generation = cluster.apps.status(service.id).generation
    denied(cluster, 'incoming grant', [('app', {**service.to_dict(), 'connects_to': [worker.id]})], 'connects_to')
    assert cluster._transport.request('GET', f'/v3/apps/{service.id}') == old_source
    assert cluster.apps.status(service.id).generation == source_generation
    assert cluster._transport.request('GET', f'/v3/apps/{worker.id}') == prior
    assert cluster.apps.status(worker.id).generation == generation
    emit('admin rejections preserved desired state', generation=generation, worker=worker.id,
         source=service.id, source_generation=source_generation)


def verify_no_listener(cid, seconds):
    blocked = inner('m3', 'exec', cid, 'sh', '-ec',
                    'test -p /tmp/work; readlink /proc/1/exe; cat /proc/1/wchan; ls -l /proc/1/fd; netstat -lntup').stdout
    assert 'socket:[' not in blocked
    listeners = [line.split()[3] for line in blocked.splitlines() if line.startswith(('tcp', 'udp'))]
    assert all(address.startswith('127.0.0.11:') for address in listeners), blocked
    emit('blocked worker still ready', seconds=round(seconds, 3), process_and_listeners=blocked)


def health_controls(cluster):
    with fixture('005guard', cluster, ('m2', 'm3')) as prefix:
        body = 'mkfifo /tmp/work; echo blocked-on-fifo; exec cat /tmp/work'
        worker = application(prefix, 'worker', 'm3', 'test -z "$PORT"; ' + body, port=None)
        control = application(prefix, 'probe-control', 'm2', body, port=8080)
        placement = cluster.deploy(worker)
        probe = cluster.deploy(control)
        cid = lookup('m3', worker.id)
        placement.wait_ready(timeout='40s')
        started = time.monotonic()
        verify_worker_guards(cluster, worker, control)
        while time.monotonic() - started < 60:
            assert placement.status().state == 'ready'
            assert probe.status().state != 'ready'
            assert any(pod.ready for pod in cluster.apps.pods(worker.id))
            time.sleep(2)
        assert lookup('m3', worker.id) == cid
        verify_no_listener(cid, time.monotonic() - started)
        control_status = cluster.apps.pods(control.id)[0]
        assert not control_status.ready and 'readiness check' in control_status.message
        emit('default probe control', pod=asdict(control_status))


def health(cluster):
    with fixture('005', cluster, ('m2', 'm3', 'm4')) as prefix:
        service = application(prefix, 'service', 'm2', '''
            test "$PORT" = 8080
            mkdir -p /tmp/web/cgi-bin
            printf '#!/bin/sh\nprintf "%%s %%s\\n" "$(date -u +%%FT%%TZ)" "$HTTP_USER_AGENT" >>/tmp/probe-trace\nprintf "Content-Type: text/plain\\r\\n\\r\\nOK\\n"\n' >/tmp/web/cgi-bin/health
            chmod +x /tmp/web/cgi-bin/health
            echo service-start; sleep 8; echo listener-open
            exec httpd -f -p "$PORT" -h /tmp/web
        ''', port=8080, health='/cgi-bin/health')
        worker = application(prefix, 'worker', 'm3', '''
            test -z "${PORT+x}"; test -z "${METRICS_PORT+x}"
            mkfifo /tmp/work; echo blocked-on-fifo; exec cat /tmp/work
        ''', port=None)
        metric = application(prefix, 'metric', 'm4', '''
            test -z "${PORT+x}"; test "$METRICS_PORT" = 9090
            mkdir /tmp/web; printf 'vpod_value 42\n' >/tmp/web/metrics
            echo metrics-listener; exec httpd -f -p "$METRICS_PORT" -h /tmp/web
        ''', port=None, metrics_port=9090, scale=Autoscale(max=1, rules=[Metric.custom('vpod_value', target=42)]))
        crash = application(prefix, 'crash', 'm3', 'test -z "${PORT+x}"; echo crash-start; sleep 1; exit 42', port=None)
        control = application(prefix, 'probe-control', 'm4', 'mkfifo /tmp/work; exec cat /tmp/work', port=8080)
        started = time.monotonic()
        deployments = {app.id: cluster.deploy(app) for app in (service, worker, metric, crash, control)}
        ids = {app.id: lookup(machine, app.id, all=True)
               for app, machine in ((service, 'm2'), (worker, 'm3'), (metric, 'm4'), (crash, 'm3'), (control, 'm4'))}
        for app, machine in ((service, 'm2'), (worker, 'm3'), (metric, 'm4'), (crash, 'm3'), (control, 'm4')):
            data = inspect(machine, ids[app.id])
            ports = [value for value in data['Config']['Env'] if value.startswith(('PORT=', 'METRICS_PORT='))]
            assert ports == ({service.id: ['PORT=8080'], control.id: ['PORT=8080'], metric.id: ['METRICS_PORT=9090']}.get(app.id, []))
            emit('configured listeners', app=app.id, machine=machine, image=data['Config']['Image'], ports=ports)
        metric_start = datetime.fromisoformat(inspect('m4', ids[metric.id])['State']['StartedAt'])

        stable_since = metric_seen = None
        pre_listener = False
        seen = {}
        crash_ready = []
        crash_reports = set()
        deadline = started + int(os.environ.get('VPOD_HEALTH_SECONDS', '630'))
        while time.monotonic() < deadline:
            sample_time = time.monotonic()
            age = round(sample_time - started, 3)
            for app in (service, worker, metric, crash, control):
                pods = cluster.apps.pods(app.id)
                dep = deployments[app.id].status()
                ready = any(pod.ready for pod in pods)
                state = (ready, dep.state, dep.message, tuple(pod.message for pod in pods))
                if seen.get(app.id) != state:
                    emit('health transition', app=app.id, seconds=age, state=state, pods=[asdict(pod) for pod in pods])
                    seen[app.id] = state
                if app is service:
                    trace = inner('m2', 'logs', ids[service.id]).stdout
                    pre_listener |= 'service-start' in trace and 'listener-open' not in trace and not ready
                    assert not ready or 'listener-open' in trace, 'service ready before listener opened'
                    if ready and 'probe_trace' not in seen:
                        seen['probe_trace'] = inner('m2', 'exec', ids[service.id], 'head', '-1', '/tmp/probe-trace').stdout
                        assert 'nca-health' in seen['probe_trace']
                        emit('first passing HTTP probe', seconds=age, trace=seen['probe_trace'])
                if app is control:
                    assert dep.state != 'ready', f'{app.id} completed readiness'
                if app is crash:
                    if dep.state == 'ready':
                        crash_ready.append(age)
                    for pod in pods:
                        if pod.message and ('exited' in pod.message or 'crash' in pod.message):
                            crash_reports.add(pod.message)
                if app in (worker, metric) and age > 40:
                    assert ready and dep.state == 'ready', f'{app.id} missed or lost stability'
            if metric_seen is None:
                point = cluster.apps.metrics(metric.id)
                if point.custom.get('vpod_value') == 42:
                    metric_seen = (point.timestamp - metric_start).total_seconds()
                    emit('metrics sample', seconds=age, seconds_since_container_start=metric_seen, point=asdict(point))
            if stable_since is None and seen[worker.id][1] == 'ready':
                stable_since = sample_time
            time.sleep(0.35 if age <= 20 else 2)

        assert pre_listener and seen[service.id][:2] == (True, 'ready')
        assert metric_seen is not None and metric_seen <= 30, metric_seen
        assert stable_since is not None and time.monotonic() - stable_since >= 60
        emit('crash observation', false_ready_samples=crash_ready, failure_reports=sorted(crash_reports),
             final=seen[crash.id], seconds=round(time.monotonic() - started, 3))
        verify_no_listener(ids[worker.id], time.monotonic() - stable_since)
        emit('service probe trace', stdout=inner('m2', 'logs', '-t', ids[service.id]).stdout,
             stderr=inner('m2', 'logs', '-t', ids[service.id]).stderr)

        verify_worker_guards(cluster, worker, service)
        assert not crash_ready and crash_reports and seen[crash.id][1] == 'failed'


def main():
    try:
        with Cluster(f'https://{SUBNET}.12:7400', api_key=WORK.joinpath('api_key').read_text().strip()) as cluster:
            if sys.argv[1] == 'cleanup':
                prefix, *machines = sys.argv[2:]
                if not prefix.startswith('pod00') or not all(machine in MACHINES for machine in machines):
                    raise ValueError('cleanup requires the exact test prefix and fixture machine names')
                clear_fixture(cluster, prefix, machines)
            else:
                {'health': health, 'health-controls': health_controls}[sys.argv[1]](cluster)
        emit('complete', check=sys.argv[1])
        return 0
    except Exception as err:
        import traceback
        emit('failed', check=sys.argv[1], exception=type(err).__name__, detail=str(err), traceback=traceback.format_exc())
        return 1


if __name__ == '__main__':
    sys.exit(main())
