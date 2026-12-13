#!/usr/bin/env python3
"""Per-trial timeline of the VPOD-003 host-pressure raw results (read only; no judgement beyond the numbers).

  analyse_host_pressure.py RESULTS_DIR > summary.json     (also prints a table to stderr)

For each trial: the kernel OOM kills (constraint, global or cgroup, victim container and app, the victim's
last memory.current against its memory.max), the Docker events of the victim, the daemon's failure report
(first time the pod listing showed 'failed' for the victim's pod), when that pod or its replacement was
ready again, and the time from the release of pressure to every app having a ready current allocation.
"""

import gzip
import json
import sys
from pathlib import Path

ALLOWED = 11.0  # configured start backoff (1 s) plus 10 s


def lines(path):
    path = Path(path)
    if path.with_suffix(path.suffix + '.gz').exists():
        path = path.with_suffix(path.suffix + '.gz')
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rt') as handle:
        return [json.loads(line) for line in handle if line.strip()]


def main(root):
    root = Path(root)
    trials = [e for e in lines(root / 'trials.jsonl')]
    kills = json.loads((root / 'kernel-oom-kills.json').read_text())
    pods = json.loads((root / 'pods.json').read_text())
    docker_events = json.loads((root / 'docker-events.json').read_text())
    samples = lines(root / 'samples.jsonl')
    by_id = {}
    for event in docker_events:
        by_id.setdefault(event['id'], []).append(event)
    summary = []
    for end in (e for e in trials if e['event'] == 'trial result'):
        n = end['trial']
        prefix = f'p003t{n}-'
        start = next(e for e in trials if e['event'] == 'pressure started' and e['trial'] == n)
        t0, t_clear = end['t_go'] - 1, end['t_clear']
        row = {'trial': n, 't_go': end['t_go'], 't_clear': t_clear, 'kills': []}
        for kill in (k for k in kills if t0 <= k['t_killed'] <= t_clear):
            cid = kill['container']
            events = by_id.get(cid, [])
            alloc = next((e['alloc'] for e in events if e.get('alloc')), None)
            app = alloc.split('/')[0] if alloc else None
            at = next((e['allocated_at'] for e in events if e.get('allocated_at')), None)
            pod_id = f'{app}:{alloc.split("/")[-1]}:{at}' if alloc else None
            changes = pods.get(pod_id, {}).get('changes', [])
            failed = next((c for c in changes if c[1] == 'failed'), None)
            siblings = [(pid, e) for pid, e in pods.items() if e['app'] == app]
            ready_after = sorted(c[0] for pid, e in siblings for c in e['changes']
                                 if c[2] and c[0] > (failed[0] if failed else kill['t_killed']))
            last = None
            for sample in samples:
                got = sample['cgroups'].get(cid)
                if got and sample['t'] <= kill['t_killed']:
                    last = (sample['t'], got)
            ev = {e['action']: round(e['t'] - kill['t_killed'], 3) for e in events if e['action'] in ('oom', 'die', 'start')}
            restarts = [round(e['t'] - kill['t_killed'], 3) for e in docker_events
                        if e['action'] == 'start' and e.get('alloc') == alloc and e['t'] > kill['t_killed']]
            row['kills'].append({
                'constraint': kill['constraint'], 'global_oom': kill['global_oom'], 'task': kill['task'],
                'task_memcg': kill['task_memcg'], 'oom_memcg': kill.get('oom_memcg'), 'container': cid, 'app': app,
                'pod_id': pod_id, 'kernel_kill_time': kill['t_killed'], 'kernel_line': kill['killed_line'],
                'last_sample': None if not last else {'seconds_before_kill': round(kill['t_killed'] - last[0], 3),
                                                      'memory.current': last[1]['current'], 'events': last[1]['events']},
                'docker_oom_s_after_kill': ev.get('oom'), 'docker_die_s_after_kill': ev.get('die'),
                'docker_start_s_after_kill': restarts,
                'failure_report': None if not failed else {'message': failed[3], 's_after_kill': round(failed[0] - kill['t_killed'], 3)},
                'ready_again_s_after_kill': round(ready_after[0] - kill['t_killed'], 3) if ready_after else None,
                'ready_again_s_after_release': round(max(0.0, ready_after[0] - t_clear), 3) if ready_after else None,
                'ready_again_before_release': bool(ready_after and ready_after[0] < t_clear),
            })
        before = next(e for e in trials if e['event'] == 'reclaim protection before pressure' and e['trial'] == n)
        row['pods'] = {}
        for role, setting in before['settings'].items():
            cid = setting['container']
            seen = [sample['cgroups'][cid] for sample in samples if cid in sample['cgroups']]
            files = setting['cgroup']['files']
            row['pods'][role] = {
                'container': cid, 'docker_OomScoreAdj': setting['docker']['OomScoreAdj'],
                'memory.low': int(files['memory.low']), 'memory.min': int(files['memory.min']),
                'memory.max': int(files['memory.max']), 'memory.oom.group': files['memory.oom.group'],
                'max_memory.current_seen': max(x['current'] for x in seen),
                'max_below_memory.max': max(x['current'] for x in seen) < int(files['memory.max']),
                'last_events': seen[-1]['events'], 'victim_of_kernel_oom': any(k['container'] == cid for k in row['kills'])}
        row['seconds_from_release_to_every_current_allocation_ready'] = end['seconds_from_release_to_current_allocation_ready']
        row['api_down'] = end['api_down']
        row['services'] = end['services']
        summary.append(row)
    json.dump(summary, sys.stdout, indent=1)
    for row in summary:
        print(f"trial {row['trial']}: {len(row['kills'])} kernel kill(s); release to ready {row['seconds_from_release_to_every_current_allocation_ready']}",
              file=sys.stderr)
        for k in row['kills']:
            print(f"  {k['constraint']} global={k['global_oom']} {k['app']} report +{k['failure_report'] and k['failure_report']['s_after_kill']}s "
                  f"ready +{k['ready_again_s_after_kill']}s (after release {k['ready_again_s_after_release']}s)", file=sys.stderr)


if __name__ == '__main__':
    main(sys.argv[1])
