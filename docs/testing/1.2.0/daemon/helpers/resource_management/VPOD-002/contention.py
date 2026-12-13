#!/usr/bin/env python3
"""Measure four full CPU-share windows on the disposable one-vCPU worker."""

import argparse
import json
import re
import sys
import time
from dataclasses import asdict
from pathlib import PurePosixPath
from uuid import uuid4

from nabedra_container_apps import Cluster

from live_pods import (
    PREFIX, REDACT, SUBNET, WORK, application, emit, host, inner, inspect, lookup, run, wait,
)

WORKER = 'm2'
CPU = '15'
WINDOW = 60.05
WARMUP = 8
RESERVATIONS = (0.25, 0.75)
TOLERANCE = 0.10


def describe_worker(cluster):
    machines = cluster.machines.list()
    worker, = [machine for machine in machines if machine.address == f'{SUBNET}.12:7400']
    assert len(machines) == 2 and worker.role == 'worker' and worker.state == 'active'
    assert not worker.raft_role and not worker.ingress
    before = worker.resources
    assert before.capacity.cpu == before.allocatable.cpu == before.available.cpu == 1
    assert before.allocated.cpu == 0

    outer = host(WORKER, 'sh', '-ec', '''
        uname -r
        findmnt -no FSTYPE --target /sys/fs/cgroup
        cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpuset.cpus.effective
        nproc
        grep '^Cpus_allowed_list:' /proc/1/status
        docker version --format '{{.Server.Version}}'
        docker info --format '{{.CgroupDriver}} {{.CgroupVersion}}'
        runc --version
    ''').stdout.splitlines()
    assert outer[1:5] == ['cgroup2', '100000 100000', CPU, '1'], outer
    assert outer[5].split()[-1] == CPU, outer
    emit('fixture', fixture=PREFIX, base_commit=run('git', 'rev-parse', 'HEAD').stdout.strip(),
         binary_sha=WORK.joinpath('candidate.sha256').read_text().split()[0],
         worker_cgroup_and_runtime=outer, host_topology=run('lscpu', '-e=CPU,CORE,SOCKET,ONLINE').stdout.splitlines(),
         machines=[asdict(machine) for machine in machines], cluster=asdict(cluster.status()),
         warmup_seconds=WARMUP, minimum_window_seconds=60)
    return worker.id


def container_state(cid):
    info = inspect(WORKER, cid)
    state = info['State']
    assert state['Running'] and state['ExitCode'] == info['RestartCount'] == 0, info['State']
    pid = state['Pid']
    relative = host(WORKER, 'cat', f'/proc/{pid}/cgroup').stdout.strip().removeprefix('0::')
    assert re.fullmatch(r'/[\w/.-]+', relative) and info['Id'] in relative, relative
    return {
        'id': info['Id'],
        'image': info['Config']['Image'],
        'cgroup': f'/sys/fs/cgroup{relative}',
        'pid': pid,
        'started_at': state['StartedAt'],
        'running': state['Running'],
        'paused': state['Paused'],
        'exit_code': state['ExitCode'],
        'restarts': info['RestartCount'],
        'shares': info['HostConfig']['CpuShares'],
        'nano_cpus': info['HostConfig']['NanoCpus'],
    }


def snapshot(states):
    raw = host(WORKER, 'sh', '-ec', '''
        for dir do
            cut -d' ' -f1 /proc/uptime
            cat "$dir/cpu.max" "$dir/cpu.weight" "$dir/cpuset.cpus.effective"
            cat "$dir/cgroup.events" "$dir/cpu.stat"
            echo ---
        done
    ''', 'snapshot', *(state['cgroup'] for state in states), '/sys/fs/cgroup').stdout.strip()
    readings = []
    for block in raw.removesuffix('---').strip().split('\n---\n'):
        timestamp, quota, weight, cpuset, *metrics = block.splitlines()
        readings.append({
            'uptime': float(timestamp), 'cpu_max': quota, 'cpu_weight': int(weight), 'cpuset': cpuset,
            'counters': {key: int(value) for key, value in map(str.split, metrics)},
        })
    assert len(readings) == len(states) + 1, raw
    return readings


def pod_reads(cluster, worker_id, app_ids):
    pods = [pod for pod in cluster.machines.pods(worker_id) if pod.app_id in app_ids]
    assert len(pods) == len(app_ids), pods
    by_id = {pod.app_id: pod for pod in pods}
    for app_id, reservation in zip(app_ids, RESERVATIONS):
        pod = by_id[app_id]
        assert (pod.machine_id, pod.reserved_cpu, pod.max_cpu) == (worker_id, reservation, 1)
    return [asdict(by_id[app_id]) for app_id in app_ids]


def check_pause_states(pods, paused):
    assert all(pod['state'] != 'failed' for pod in pods), pods
    return [pod['ready'] for pod in pods] == [not frozen for frozen in paused]


def dns_answers(gateway, app_id):
    query = f'{app_id}.internal'
    result = inner(WORKER, 'run', '--rm', '--pull=never', '--network=host', 'busybox:stable',
                   'nslookup', '-type=A', query, gateway, check=False, timeout=6)
    text = result.stdout + result.stderr
    assert result.returncode == 0 or re.search(r'No answer|NXDOMAIN', text, re.IGNORECASE), text
    answers = sorted(re.findall(r'^Address:\s*([0-9.]+)$', text, re.MULTILINE))
    return {'query': query, 'answers': answers, 'gateway': gateway, 'raw': text}


def readiness_checkpoint(cluster, worker_id, app_ids, cids, paused, scenario, gateway):
    start = time.monotonic()

    def observe():
        pods = pod_reads(cluster, worker_id, app_ids)
        states_match = check_pause_states(pods, paused)
        dns = [dns_answers(gateway, app_id) for app_id in app_ids] if states_match else []
        expected = [sorted(pod['addresses']) if pod['ready'] else [] for pod in pods]
        matched = states_match and [record['answers'] for record in dns] == expected
        emit('pause readiness observation', scenario=scenario, seconds=round(time.monotonic() - start, 3),
             pods=pods, expected_paused=paused, dns=dns, passed=matched)
        return matched

    wait(observe, seconds=20, interval=0.25, description=f'{scenario} readiness and authoritative DNS')
    docker = [container_state(cid) for cid in cids]
    assert [state['paused'] for state in docker] == paused, docker
    emit('pause checkpoint passed', scenario=scenario, docker=docker)


def measure(cluster, worker_id, app_ids, cids, scenario, paused, shares, *, check_readiness):
    time.sleep(WARMUP)
    before_state = [container_state(cid) for cid in cids]
    before_pods = pod_reads(cluster, worker_id, app_ids)
    assert [state['paused'] for state in before_state] == paused, before_state
    assert [state['shares'] for state in before_state] == shares, before_state
    assert all(state['nano_cpus'] == 1_000_000_000 for state in before_state), before_state
    assert len({PurePosixPath(state['cgroup']).parent for state in before_state}) == 1, before_state
    before = snapshot(before_state)
    time.sleep(WINDOW)
    after = snapshot(before_state)
    after_state = [container_state(cid) for cid in cids]
    after_pods = pod_reads(cluster, worker_id, app_ids)

    periods = [round(end['uptime'] - start['uptime'], 2) for start, end in zip(before, after)]
    averages = [(end['counters']['usage_usec'] - start['counters']['usage_usec']) / (seconds * 1_000_000)
                for start, end, seconds in zip(before, after, periods)]
    emit('CPU window', scenario=scenario, app_ids=app_ids, seconds=periods, averages=averages,
         cgroups=['low reservation', 'high reservation', 'worker (including descendants)'],
         before=before, after=after, before_docker=before_state, after_docker=after_state,
         before_pods=before_pods, after_pods=after_pods,
         resources=asdict(cluster.machines.get(worker_id).resources))
    if check_readiness:
        assert check_pause_states(before_pods, paused) and check_pause_states(after_pods, paused)
    assert before_state == after_state, (before_state, after_state)
    assert all(60 <= seconds <= 62 for seconds in periods), periods
    for start, end, expected_frozen in zip(before, after, [*paused, False]):
        assert start['cpu_weight'] == end['cpu_weight'], (start, end)
        assert start['cpu_max'] == end['cpu_max'] == '100000 100000', (start, end)
        assert start['cpuset'] == end['cpuset'] == CPU, (start, end)
        assert start['counters']['frozen'] == end['counters']['frozen'] == int(expected_frozen), (start, end)
    return averages, [reading['cpu_weight'] for reading in before[:2]]


def exercise(cluster, *, check_readiness):
    worker_id = describe_worker(cluster)
    prefix = f'cpu002-{uuid4().hex[:6]}'
    label = f'{prefix}={WORKER}'
    host('m1', 'nca', '--json', 'machine', 'label', worker_id, label)
    apps = [application(prefix, suffix, WORKER, 'while :; do :; done', port=None,
                        reserved_cpu=reserve, max_cpu=1)
            for suffix, reserve in zip(('low', 'high'), RESERVATIONS)]
    app_ids = [app.id for app in apps]
    emit('deployment', worker_id=worker_id, label=label, declarations=[app.to_dict() for app in apps])
    cluster.deploy(*apps).wait_ready(timeout='60s')
    cids = [lookup(WORKER, app_id) for app_id in app_ids]
    assert len(set(cids)) == 2
    assert not inner('m1', 'ps', '-q', '--filter', 'label=nca.alloc').stdout.strip()
    assert set(inner(WORKER, 'ps', '-q').stdout.split()) == set(cids)
    full = cluster.machines.get(worker_id).resources
    assert full.allocatable.cpu == full.allocated.cpu == 1 and full.available.cpu == 0, full
    wait(lambda: all(pod['cpu_usage'] is not None for pod in pod_reads(cluster, worker_id, app_ids)),
         seconds=60, description='usage in both runtime pod reads')

    initial = [container_state(cid) for cid in cids]
    gateway = None
    if check_readiness:
        nca_bridge = json.loads(host(WORKER, 'ip', '-j', '-4', 'addr', 'show', 'dev', 'nca0').stdout)
        gateway = nca_bridge[0]['addr_info'][0]['local']
        readiness_checkpoint(cluster, worker_id, app_ids, cids, [False, False], 'before pause', gateway)

    configured = [256, 768]
    weighted, weights = measure(cluster, worker_id, app_ids, cids, 'weighted contention', [False, False],
                                configured, check_readiness=check_readiness)
    solo = []
    for active, contender in enumerate(reversed(cids)):
        paused = [active != i for i in range(len(cids))]
        paused_app = app_ids[1 - active]
        inner(WORKER, 'pause', contender)
        try:
            if check_readiness:
                readiness_checkpoint(cluster, worker_id, app_ids, cids, paused, f'{paused_app} paused', gateway)
            readings, solo_weights = measure(cluster, worker_id, app_ids, cids, f'{app_ids[active]} solo',
                                             paused, configured, check_readiness=check_readiness)
        finally:
            inner(WORKER, 'unpause', contender)
        if check_readiness:
            readiness_checkpoint(cluster, worker_id, app_ids, cids, [False, False],
                                 f'{paused_app} resumed', gateway)
        assert weights == solo_weights and readings[1 - active] < 0.01, (solo_weights, readings)
        solo.append(readings[active])

    equal_shares = [512, 512]
    inner(WORKER, 'update', '--cpu-shares', '512', *cids)
    control, control_weights = measure(cluster, worker_id, app_ids, cids, 'equal-weight control',
                                       [False, False], equal_shares, check_readiness=check_readiness)
    if check_readiness:
        readiness_checkpoint(cluster, worker_id, app_ids, cids, [False, False],
                             'both resumed after control', gateway)
    final = [container_state(cid) for cid in cids]
    for start, end in zip(initial, final):
        assert all(start[key] == end[key] for key in ('id', 'pid', 'started_at')), (start, end)
    assert 0 < weights[0] < weights[1], weights
    assert control_weights[0] == control_weights[1], control_weights
    checks = {
        'weighted reservation bound': all(abs(measured - reserve) <= TOLERANCE
                                          for measured, reserve in zip(weighted, RESERVATIONS)),
        'solo floor': all(measured >= 0.9 for measured in solo),
        'equal weight breaks reservation bound': all(abs(measured - reserve) > TOLERANCE
                                                     for measured, reserve in zip(control, RESERVATIONS)),
        'equal weight splits usage': all(abs(measured - 0.5) <= TOLERANCE for measured in control[:2]),
    }
    emit('assertions', checks=checks, weights=weights, control_weights=control_weights,
         pause_readiness_and_dns_verified=check_readiness, same_container_processes=True)
    for app_id in app_ids:
        cluster.apps.remove(app_id)
    assert all(checks.values()), checks


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verify-pause-readiness', action='store_true')
    args = parser.parse_args()
    assert (PREFIX, SUBNET) == ('nca-v3cpu', '172.31.231') and WORK.joinpath('fixture-owned').exists()
    api_key = WORK.joinpath('api_key').read_text().strip()
    assert api_key
    REDACT.append(api_key)
    try:
        with Cluster(f'https://{SUBNET}.11:7400', api_key=api_key) as cluster:
            exercise(cluster, check_readiness=args.verify_pause_readiness)
        emit('complete')
    except Exception as error:
        emit('failed', exception=type(error).__name__, detail=str(error))
        sys.exit(1)
