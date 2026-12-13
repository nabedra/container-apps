#!/usr/bin/env python3
"""Read pod_limits.py memory output (oom.jsonl) and print the Docker event times of each cgroup-local OOM.

  cgroup_oom_timing.py oom.jsonl burst.jsonl > cgroup-oom-timing.json

The helper starts its clock right after it copies the allocator into the container (a docker exec), so the
first exec event of each scenario is the origin here. Times are seconds after that origin: the Docker 'oom'
event (runtime OOM marker), the 'die' event with its exit code, the replacement 'start', and the helper's own
report and recovery times from the same origin.
"""

import json
import sys

MIB = 2 ** 20


def main(oom_path, burst_path):
    out = {'cgroup_local_oom': [], 'burst': {}}
    for line in open(oom_path):
        d = json.loads(line)
        if d['event'] != 'cgroup-local OOM':
            continue
        events = d['docker_events']
        origin = min(e['timeNano'] for e in events if e['Action'].startswith('exec_')) / 1e9

        def at(action):
            return [round(e['timeNano'] / 1e9 - origin, 3) for e in events if e['Action'] == action]

        die = [e for e in events if e['Action'] == 'die']
        oom = at('oom')
        report = d['seconds_to_report']
        out['cgroup_local_oom'].append({
            'scenario': d['scenario'], 'cgroup_cap_mib': d['initial']['cap'] / MIB,
            'pod_reserved_mib': d['pod']['reserved_memory'] / MIB, 'pod_max_mib': d['pod']['max_memory'] / MIB,
            'pod_max_cpu': d['pod']['max_cpu'], 'docker_oom_s': oom, 'docker_die_s': at('die'),
            'docker_die_exit_codes': [e['Actor']['Attributes'].get('exitCode') for e in die],
            'docker_start_s': at('start'), 'failure_report_s': report, 'recovery_s': d['seconds_to_recovery'],
            'oom_to_report_s': round(report - oom[0], 3),
            'oom_to_recovery_s': None if d['seconds_to_recovery'] is None else round(d['seconds_to_recovery'] - oom[0], 3),
            'report_message': d['report'].get('message') or d['report'].get('reason'),
            'job_attempts': len(d['report']['attempts']) if 'attempts' in d['report'] else None,
            'job_exit_code': d['report'].get('exit_code')})
    for line in open(burst_path):
        d = json.loads(line)
        if d['event'] == 'memory burst start':
            out['burst'] = {'first_resident_mib': round(d['cgroup']['resident'] / MIB, 1), 'samples': []}
        elif d['event'] == 'memory burst sample':
            out['burst']['samples'].append((d['seconds'], round(d['cgroup']['resident'] / MIB, 1), d['cgroup']['events']['oom']))
        elif d['event'] == 'no-cap memory control':
            out['control'] = {'resident_mib': round(d['cgroup']['resident'] / MIB, 1), 'cap': d['cgroup']['cap'],
                              'events': d['cgroup']['events']}
    json.dump(out, sys.stdout, indent=1)


if __name__ == '__main__':
    main(*sys.argv[1:3])
