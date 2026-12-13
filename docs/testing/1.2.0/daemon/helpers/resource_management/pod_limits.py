#!/usr/bin/env python3
"""Observe live app and job cgroups without changing the machine's resource limits."""

import base64
import json
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from nabedra_container_apps import App, Cluster, Job

from live_pods import (
    IMAGE, SUBNET, WORK, admin, application, containers, emit, fixture,
    host, inner, inspect, lookup, run, wait,
)

MIB = 2 ** 20
SPIN = 'while :; do :; done'


def describe_host(machine):
    system = host(machine, 'sh', '-ec', '''
        uname -r; findmnt -n -o FSTYPE --target /sys/fs/cgroup
        cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpuset.cpus.effective
        cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/memory.current
    ''').stdout.splitlines()
    emit('machine cgroup', machine=machine, raw=system)
    assert system[1] == 'cgroup2', system


def counters(machine, cid):
    text = inner(machine, 'exec', cid, 'sh', '-ec',
                 'cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat /sys/fs/cgroup/cpu.weight').stdout.splitlines()
    return parse_counters(text)


def parse_counters(text):
    quota, period = map(int, text[0].split())
    return {'cap': quota / period, 'raw': text, **{key: int(value) for key, value in map(str.split, text[1:-1])}}


def counter_windows(machine, cid):
    text = inner(machine, 'exec', cid, 'sh', '-ec', '''
        for sample in 0 1 2 3 4 5 6; do
            test "$sample" = 0 || sleep 10
            cut -d' ' -f1 /proc/uptime
            cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat /sys/fs/cgroup/cpu.weight
            echo ---
        done
    ''', timeout=85).stdout
    blocks = [block.strip().splitlines() for block in text.split('---') if block.strip()]
    assert len(blocks) == 7, text
    return [(float(block[0]), parse_counters(block[1:])) for block in blocks]


def observed_pod(cluster, machine, name):
    pods = cluster.machines.pods(f'{int(machine[1:]):016d}')
    return next((pod for pod in pods if pod.app_id == name or pod.job_id == name), None)


def check_cpu(cluster):
    with fixture('002', cluster, ('m1', 'm4')) as prefix:
        describe_host('m1')
        describe_host('m4')
        specs = [
            ('default', 'app', 'm1', 0.25, 0.25, {}),
            ('omitted', 'app', 'm1', 0.375, 0.375, {'reserved_cpu': 0.375, 'max_memory': 384 * MIB}),
            ('null', 'app', 'm1', 0.375, 0.375, {'reserved_cpu': 0.375, 'max_cpu': None, 'max_memory': 384 * MIB}),
            ('explicit', 'app', 'm1', 0.25, 0.5, {'reserved_cpu': 0.25, 'max_cpu': 0.5, 'max_memory': 384 * MIB}),
            ('manual', 'job', 'm4', 0.25, 0.5, {'reserved_cpu': 0.25, 'max_cpu': 0.5, 'max_memory': 384 * MIB}),
        ]
        burners = []
        for case, kind, machine, reserve, cap, fields in specs:
            name = f'{prefix}-{case}'
            spec = dict(id=name, image=IMAGE, command=['sh', '-ec', SPIN], requires={prefix: machine},
                        stop_timeout=1000, **fields)
            if kind == 'app':
                spec['port'] = None
            admin(cluster, [(kind, spec)])
            run_id = cluster.jobs.run(name).id if kind == 'job' else None
            cid = lookup(machine, name, run_id=run_id)
            runtime = inspect(machine, cid)
            initial = counters(machine, cid)
            assert initial['cap'] == cap, (initial, cap)
            pod = wait(lambda: observed_pod(cluster, machine, name), description=f'runtime pod for {name}')
            assert (pod.reserved_cpu, pod.max_cpu) == (reserve, cap), asdict(pod)
            emit('configured CPU cap', scenario=case, container=cid, pod=asdict(pod), docker_cpu_shares=runtime['HostConfig']['CpuShares'],
                 initial=initial, machine=machine)
            burners.append((case, machine, name, cid, cap))

        failures = []
        with ThreadPoolExecutor(max_workers=len(burners)) as pool:
            samples = [pool.submit(counter_windows, machine, cid) for _, machine, _, cid, _ in burners]
        for (case, machine, name, cid, cap), future in zip(burners, samples):
            readings = future.result()
            state = inspect(machine, cid)
            pod = observed_pod(cluster, machine, name)
            for index, ((previous_time, previous), (now, current)) in enumerate(zip(readings, readings[1:]), 1):
                avg = (current['usage_usec'] - previous['usage_usec']) / ((now - previous_time) * 1_000_000)
                usage = bool(0.8 * cap <= avg <= 1.05 * cap and 9.99 <= now - previous_time <= 10.2)
                throttled = current['nr_throttled'] - previous['nr_throttled']
                if not (usage and throttled > 0 and state['State']['Running'] and state['RestartCount'] == 0):
                    failures.append((case, index))
                emit('10-second CPU window', scenario=case, window=index, seconds=round(now - previous_time, 3),
                     cap=cap, average=round(avg, 6), throttled_delta=throttled, prior=previous, current=current,
                     pod=asdict(pod) if pod else None, running=state['State']['Running'],
                     exit_code=state['State']['ExitCode'], restarts=state['RestartCount'])
        assert not failures, failures


def watched_memory(machine, cid):
    text = inner(machine, 'exec', cid, 'sh', '-ec',
                 'cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/memory.current /sys/fs/cgroup/memory.events').stdout.splitlines()
    return {'cap': int(text[0]) if text[0] != 'max' else None, 'resident': int(text[1]),
            'events': dict((key, int(value)) for key, value in map(str.split, text[2:]))}


def docker_events(machine, name, start):
    end = datetime.now(timezone.utc).isoformat()
    data = inner(machine, 'events', '--since', start, '--until', end, '--filter', 'type=container',
                 '--format', '{{json .}}').stdout.splitlines()
    return [event for event in map(json.loads, data) if name in event['Actor']['Attributes'].get('name', '')]


def copy_allocator(machine, cid, encoded):
    inner(machine, 'exec', '-i', cid, 'sh', '-ec',
          'base64 -d >/tmp/touch-memory.new; chmod 700 /tmp/touch-memory.new; mv /tmp/touch-memory.new /tmp/touch-memory',
          input=encoded)


def check_memory(cluster):
    with fixture('003', cluster, ('m1',)) as prefix, TemporaryDirectory(prefix='nca-vpod-') as tmp:
        describe_host('m1')
        allocator = Path(tmp, 'touch-memory')
        run('cc', '-O2', '-static', '-Wall', '-Wextra', str(Path(__file__).with_name('touch_memory.c')), '-o', str(allocator))
        machine = 'm1'
        encoded = base64.b64encode(allocator.read_bytes()).decode('ascii')
        shell = 'until test -x /tmp/touch-memory; do sleep 0.1; done; exec /tmp/touch-memory 10'
        neighbor = application(prefix, 'neighbor', machine, 'exec sleep 240', port=None, reserved_cpu=0.05)
        cluster.deploy(neighbor)
        idle = lookup(machine, neighbor.id)
        try:
            default = application(prefix, 'default', machine, 'exec sleep 240', port=None, reserved_cpu=0.05)
            cluster.deploy(default)
            default_cid = lookup(machine, default.id)
            default_pod = wait(lambda: observed_pod(cluster, machine, default.id), description='default memory pod')
            default_mem = watched_memory(machine, default_cid)
            assert default_mem['cap'] == default_pod.max_memory == 256 * MIB
            emit('default memory cap', pod=asdict(default_pod), cgroup=default_mem)
            cluster.apps.remove(default.id)

            for case, kind, fields in (
                ('omitted', 'app', {}),
                ('null', 'app', {'max_memory': None}),
                ('independent-cpu', 'app', {'max_cpu': 0.5}),
                ('manual', 'job', {'retries': 0}),
            ):
                name = f'{prefix}-{case}'
                spec = dict(id=name, image=IMAGE, command=['sh', '-ec', shell], requires={prefix: machine},
                            stop_timeout=1000, reserved_cpu=0.05, reserved_memory=64 * MIB, **fields)
                if kind == 'app':
                    spec['port'] = None
                admin(cluster, [(kind, spec)])
                attempt = cluster.jobs.run(name) if kind == 'job' else None
                cid = lookup(machine, name, run_id=attempt.id if attempt else None)
                pod = wait(lambda: observed_pod(cluster, machine, name), description=f'memory pod for {name}')
                before = watched_memory(machine, cid)
                assert before['cap'] == pod.max_memory == pod.reserved_memory == 64 * MIB
                began = datetime.now(timezone.utc).isoformat()
                copy_allocator(machine, cid, encoded)
                clock = time.monotonic()
                process_trace = []
                recovery = None

                def failure_seen():
                    if kind == 'job':
                        done = cluster.jobs.runs.get(attempt.id)
                        return asdict(done) if done.state in ('failed', 'succeeded') else None
                    pods = cluster.apps.pods(name)
                    for current in pods:
                        if current.message:
                            process_trace.append((time.monotonic() - clock, current.message))
                        if current.state == 'failed' and current.message:
                            return asdict(current)
                    return None

                failure = wait(failure_seen, seconds=30, description=f'{case} failure report')
                reported = round(time.monotonic() - clock, 3)
                if kind == 'app':
                    replacement = wait(lambda: containers(machine, name) if
                                       any(p.ready for p in cluster.apps.pods(name)) else None,
                                       seconds=11, description=f'{case} restart on the same host')
                    assert replacement
                    recovery = round(time.monotonic() - clock, 3)
                assert lookup(machine, neighbor.id) == idle
                assert host(machine, 'systemctl', 'is-active', 'nca').stdout.strip() == 'active'
                events = docker_events(machine, name, began)
                emit('cgroup-local OOM', scenario=case, initial=before, pod=asdict(pod), report=failure,
                     seconds_to_report=reported, seconds_to_recovery=recovery,
                     docker_events=events, process_trace=process_trace, unaffected_neighbor=idle)
                assert any(event['Action'] == 'oom' for event in events), events
                assert any(event['Action'] == 'die' and event['Actor']['Attributes'].get('exitCode') == '137'
                           for event in events), events
                assert 'oom' in json.dumps(failure, default=str).lower(), failure
                if attempt:
                    assert failure['state'] == 'failed' and failure['exit_code'] == 137 and len(failure['attempts']) == 1
                else:
                    cluster.apps.remove(name)
        finally:
            cluster.apps.remove(neighbor.id)


def cpu_rollout(cluster):
    with fixture('002roll', cluster, ('m1',)) as prefix:
        body = 'until test -e /tmp/open; do sleep 0.1; done; exec httpd -f -p "$PORT"'
        old = application(prefix, 'rollout', 'm1', body, reserved_cpu=0.25, max_cpu=0.5)
        new = application(prefix, 'rollout', 'm1', body, reserved_cpu=0.375, max_cpu=0.75)
        first = cluster.deploy(old)
        old_cid = lookup('m1', old.id)
        inner('m1', 'exec', old_cid, 'touch', '/tmp/open')
        first.wait_ready(timeout='45s')
        second = cluster.deploy(new)
        both = wait(lambda: (ids if len(ids := containers('m1', old.id)) == 2 else None),
                    description='two rollout containers')
        new_cid = next(cid for cid in both if cid != old_cid)
        for index in range(3):
            pods = sorted(cluster.apps.pods(old.id), key=lambda pod: pod.generation)
            assert second.status().state == 'rolling_out'
            assert [pod.generation for pod in pods] == [1, 2]
            for pod, cid, expected in zip(pods, (old_cid, new_cid), ((0.25, 0.5), (0.375, 0.75))):
                cg = counters('m1', cid)
                state = inspect('m1', cid)
                assert (pod.reserved_cpu, pod.max_cpu) == expected
                assert cg['cap'] == pod.max_cpu
                assert state['HostConfig']['CpuShares'] == round(pod.reserved_cpu * 1024)
                emit('held CPU rollout', sample=index + 1, container=cid, pod=asdict(pod), cgroup=cg,
                     docker_cpu_shares=state['HostConfig']['CpuShares'])
            time.sleep(1)
        inner('m1', 'exec', new_cid, 'touch', '/tmp/open')
        second.wait_ready(timeout='45s')

        control = inner('m1', 'run', '-d', '--network', 'none', IMAGE, 'sh', '-ec', SPIN).stdout.strip()
        try:
            stats = inner('m1', 'exec', control, 'sh', '-ec', '''
                test "$(cut -d' ' -f1 /sys/fs/cgroup/cpu.max)" = max
                for sample in 1 2; do
                    cut -d' ' -f1 /proc/uptime
                    awk '$1 == "usage_usec" {print $2}' /sys/fs/cgroup/cpu.stat
                    test "$sample" = 2 || sleep 10
                done
            ''').stdout.splitlines()
            average = (int(stats[3]) - int(stats[1])) / ((float(stats[2]) - float(stats[0])) * 1_000_000)
            assert average > 0.525, average
            emit('no-quota CPU control', average=round(average, 6), raw=stats, bound=0.525)
        finally:
            inner('m1', 'rm', '-f', control)


def memory_burst(cluster):
    machine = 'm1'
    with fixture('003burst', cluster, (machine,)) as prefix, TemporaryDirectory(prefix='nca-vpod-') as tmp:
        describe_host(machine)
        allocator = Path(tmp, 'touch-memory')
        run('cc', '-O2', '-static', '-Wall', '-Wextra', str(Path(__file__).with_name('touch_memory.c')), '-o', str(allocator))
        encoded = base64.b64encode(allocator.read_bytes()).decode('ascii')
        shell = 'until test -x /tmp/touch-memory; do sleep 0.1; done; exec /tmp/touch-memory 10'
        burst = application(prefix, 'burst', machine, shell, port=None, reserved_memory='64Mi', max_memory='256Mi')
        cluster.deploy(burst)
        cid = lookup(machine, burst.id)
        copy_allocator(machine, cid, encoded)

        def reached(floor, container):
            sample = watched_memory(machine, container)
            return sample if sample['resident'] >= floor else None

        first = wait(lambda: reached(160 * MIB, cid), description='160 MiB resident')
        assert first['cap'] == 256 * MIB and not first['events']['oom']
        pod = observed_pod(cluster, machine, burst.id)
        assert (pod.reserved_memory, pod.max_memory) == (64 * MIB, 256 * MIB)
        started = time.monotonic()
        emit('memory burst start', cgroup=first, pod=asdict(pod))
        while time.monotonic() - started < 30:
            time.sleep(3)
            sample = reached(160 * MIB, cid)
            assert sample and not sample['events']['oom'], sample
            emit('memory burst sample', seconds=round(time.monotonic() - started, 3), cgroup=sample)
        cluster.apps.remove(burst.id)
        wait(lambda: not containers(machine, burst.id), description='burst return to idle')

        control = inner(machine, 'run', '-d', '--network', 'none', IMAGE, 'sh', '-ec', shell).stdout.strip()
        try:
            copy_allocator(machine, control, encoded)
            sample = wait(lambda: reached(128 * MIB + 1, control), description='uncapped usage over 128 MiB')
            assert sample['cap'] is None and not sample['events']['oom']
            emit('no-cap memory control', cgroup=sample, bound=128 * MIB)
        finally:
            inner(machine, 'rm', '-f', control)


if __name__ == '__main__':
    try:
        operation = {'cpu': check_cpu, 'memory': check_memory,
                     'cpu-rollout': cpu_rollout, 'memory-burst': memory_burst}[sys.argv[1]]
        with Cluster(f'https://{SUBNET}.12:7400', api_key=WORK.joinpath('api_key').read_text().strip()) as cluster:
            operation(cluster)
        emit('complete', check=sys.argv[1])
    except Exception as err:
        emit('failed', check=sys.argv[1], exception=type(err).__name__, detail=str(err),
             traceback=traceback.format_exc())
        sys.exit(1)
