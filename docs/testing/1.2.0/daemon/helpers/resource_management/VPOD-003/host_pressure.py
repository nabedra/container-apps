#!/usr/bin/env python3
"""VPOD-003 host-pressure trials. Runs as root INSIDE the disposable KVM guest, never on the WSL host.

Per trial (isolated: its own app names, torn down before the next one): two bursting apps (64 MiB
reserved, 1 GiB cap, 900 MiB target) and an in-reservation app (256 MiB reserved, 512 MiB cap, 192 MiB
held) run on the one machine. The guest has less memory than the three together would use while each
stays below its own cap, so the kernel's global OOM killer acts. The driver records the reclaim
protection the daemon set, the kernel log of every kill, which pod each killed process belonged to, the
daemon's failure report for that pod and when it appeared, and how long each current app allocation took
to be running again after the pressure was released.

  host_pressure.py TRIALS      (environment: VPOD_OUT output directory, VPOD_COMMIT, NCA_SHA256,
                                NCA_ENDPOINT, NCA_API_KEY_FILE; PYTHONPATH must hold the SDK source)
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from nabedra_container_apps import App, Cluster

OUT = Path(os.environ.get('VPOD_OUT', '/home/nca/out'))
IMAGE = os.environ.get('VPOD_IMAGE', '127.0.0.1:5000/vpod/pressure:1')
ENDPOINT = os.environ['NCA_ENDPOINT']
API_KEY = Path(os.environ['NCA_API_KEY_FILE']).read_text().strip()
BACKOFF = 1.0                    # the daemon's start_backoff_min (daemon/src/lib.rs, default 1 s)
ALLOWED = BACKOFF + 10.0         # criterion: configured backoff plus 10 s
CG = Path('/sys/fs/cgroup')
MIB = 2 ** 20
CG_FILES = ('memory.min', 'memory.low', 'memory.high', 'memory.max', 'memory.swap.max',
            'memory.oom.group', 'memory.events', 'memory.events.local', 'memory.current', 'memory.peak',
            'cpu.max', 'cpu.weight', 'pids.max')
ROLES = {  # role: (reserved, cap, MiB the workload will hold)
    'burst-a': ('64Mi', '1024Mi', 900),
    'burst-b': ('64Mi', '1024Mi', 900),
    'steady': ('256Mi', '512Mi', 192),
}

LOCK = threading.Lock()
STOP = threading.Event()
EVENTS = OUT / 'trials.jsonl'
INFO = {}        # container id (64 hex) -> {app, alloc, allocated_at, pod_id, name}
INSPECT = {}     # container id -> docker inspect taken on its oom/die event
DOCKER_EVENTS = []
PODS = {}        # pod id -> {'app', 'first': t, 'changes': [(t, state, ready, message)]}
API_DOWN = []    # (t, up?) transitions of the admin API
LIVE = {}        # container id -> cgroup dir, for the sampler
SAMPLES = []


def now():
    return time.time()


def iso(t):
    return datetime.fromtimestamp(t).astimezone().isoformat(timespec='microseconds')


def emit(event, **details):
    line = json.dumps({'event': event, 't': round(now(), 6), 'time': iso(now()), **details},
                      default=str, sort_keys=True)
    with LOCK:
        with EVENTS.open('a') as handle:
            handle.write(line + '\n')
    print(line[:400], flush=True)


def sh(*words, check=True, timeout=60):
    result = subprocess.run(words, text=True, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f'{words[:4]} -> {result.returncode}: {result.stderr[:500]}')
    return result.stdout


def docker(*words, **kwargs):
    return sh('docker', *words, **kwargs)


def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError as err:
        return f'<{err.__class__.__name__}>'


def meminfo():
    values = {}
    for line in read('/proc/meminfo').splitlines():
        key, _, rest = line.partition(':')
        values[key] = int(rest.split()[0]) * 1024
    return values


def events_of(text):
    return {key: int(value) for key, value in (line.split() for line in text.splitlines() if line.strip())}


# ── observation of containers, cgroups and the kernel log ──────────────────────────────────────

def register(cid, attrs):
    alloc, at = attrs.get('nca.alloc'), attrs.get('nca.allocated_at')
    if not alloc or not at:
        return
    app, slot = alloc.split('/')[0], alloc.split('/')[-1]
    INFO[cid] = {'app': app, 'alloc': alloc, 'allocated_at': at, 'pod_id': f'{app}:{slot}:{at}',
                 'name': attrs.get('name')}


def cgroup_dir(cid):
    pid = docker('inspect', '-f', '{{.State.Pid}}', cid).strip()
    path = read(f'/proc/{pid}/cgroup').split('::', 1)[1]
    return CG / path.lstrip('/')


def cg_snapshot(directory):
    files = {name: read(directory / name) for name in CG_FILES if (directory / name).exists()}
    ancestors = {}
    for parent in directory.parents:
        if parent == CG.parent:
            break
        ancestors[str(parent.relative_to(CG)) or '/'] = {
            name: read(parent / name) for name in ('memory.min', 'memory.low', 'memory.max', 'memory.high',
                                                   'memory.oom.group') if (parent / name).exists()}
    procs = []
    for pid in read(directory / 'cgroup.procs').split():
        procs.append({'pid': int(pid), 'comm': read(f'/proc/{pid}/comm'),
                      'oom_score_adj': read(f'/proc/{pid}/oom_score_adj'),
                      'oom_score': read(f'/proc/{pid}/oom_score')})
    return {'cgroup': str(directory.relative_to(CG)), 'files': files, 'ancestors': ancestors, 'processes': procs}


def docker_event_thread():
    proc = subprocess.Popen(['docker', 'events', '--format', '{{json .}}', '--filter', 'type=container'],
                            stdout=subprocess.PIPE, text=True)
    for line in proc.stdout:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        action = event.get('Action', '')
        if action.startswith('exec_'):
            continue
        cid = event.get('id') or event.get('Actor', {}).get('ID')
        attrs = event.get('Actor', {}).get('Attributes', {})
        t = event.get('timeNano', 0) / 1e9
        record = {'t': t, 'action': action, 'id': cid, 'name': attrs.get('name'), 'exitCode': attrs.get('exitCode'),
                  'alloc': attrs.get('nca.alloc'), 'allocated_at': attrs.get('nca.allocated_at')}
        with LOCK:
            DOCKER_EVENTS.append(record)
        if cid and attrs.get('nca.alloc'):
            register(cid, attrs)
        if action in ('oom', 'die') and cid and cid not in INSPECT:
            try:
                data = json.loads(docker('inspect', cid))[0]
                INSPECT[cid] = {'State': data['State'], 'HostConfig': {
                    key: data['HostConfig'].get(key) for key in
                    ('Memory', 'MemorySwap', 'MemoryReservation', 'OomScoreAdj', 'OomKillDisable', 'CpuShares', 'NanoCpus')},
                    'Name': data['Name']}
            except Exception as err:  # the container may already be gone
                INSPECT[cid] = {'error': str(err)}
        if STOP.is_set():
            break


def pod_thread():
    up = True
    cluster = None
    while not STOP.is_set():
        try:
            if cluster is None:
                cluster = Cluster(ENDPOINT, api_key=API_KEY)
            apps = [app.id for app in cluster.apps.list()]
            if not up:
                up = True
                API_DOWN.append((now(), True))
            for app in apps:
                listed = cluster.apps.pods(app)
                with LOCK:  # a pod that is no longer listed has ended
                    for pid, entry in PODS.items():
                        if entry['app'] == app and entry['changes'][-1][1] != 'gone' and pid not in {p.id for p in listed}:
                            entry['changes'].append((now(), 'gone', False, None))
                for pod in listed:
                    key = (pod.state, pod.ready, pod.message)
                    with LOCK:
                        entry = PODS.setdefault(pod.id, {'app': app, 'first': now(), 'changes': [], 'detail': None})
                        if not entry['changes'] or entry['changes'][-1][1:] != key:
                            entry['changes'].append((now(), *key))
                        entry['detail'] = asdict(pod)
        except Exception as err:
            if up:
                up = False
                API_DOWN.append((now(), False, str(err)[:200]))
            cluster = None
        time.sleep(0.25)


def sampler_thread():
    with (OUT / 'samples.jsonl').open('a') as handle:
        while not STOP.is_set():
            record = {'t': round(now(), 3), 'avail': meminfo().get('MemAvailable'), 'cgroups': {}}
            for cid, directory in list(LIVE.items()):
                try:
                    record['cgroups'][cid] = {
                        'app': INFO.get(cid, {}).get('app'),
                        'current': int(read(directory / 'memory.current')),
                        'peak': read(directory / 'memory.peak'),
                        'events': events_of(read(directory / 'memory.events'))}
                except (ValueError, OSError):
                    continue
            handle.write(json.dumps(record) + '\n')
            handle.flush()
            SAMPLES.append(record)
            time.sleep(0.5)


OOM_LINE = re.compile(r'oom-kill:constraint=(?P<constraint>\w+).*?(?:oom_memcg=(?P<oom_memcg>\S+?),)?task_memcg=(?P<task_memcg>\S+?),'
                      r'task=(?P<task>[^,]+),pid=(?P<pid>\d+),uid=(?P<uid>\d+)')
KILL_LINE = re.compile(r'(?P<kind>Out of memory|Memory cgroup out of memory): Killed process (?P<pid>\d+) \((?P<comm>[^)]*)\)'
                       r'(?P<rest>.*)')


def kernel_kills():
    """Every OOM kill in the kernel ring so far: the oom-kill line (constraint, cgroups) and the Killed line."""
    text = sh('dmesg', '--time-format', 'iso')
    kills, pending = [], None
    for line in text.splitlines():
        stamp, _, message = line.partition(' ')
        try:
            t = datetime.fromisoformat(stamp.replace(',', '.')).timestamp()
        except ValueError:
            continue
        match = OOM_LINE.search(message)
        if match:
            pending = {**match.groupdict(), 'global_oom': 'global_oom' in message, 't_oom_kill': t, 'line': line}
            continue
        match = KILL_LINE.search(message)
        if match and pending and pending['pid'] == match['pid']:
            cid = re.search(r'docker-([0-9a-f]{64})\.scope', pending['task_memcg'])
            kills.append({**pending, 'kind': match['kind'], 'comm': match['comm'], 't_killed': t,
                          'killed_line': line, 'container': cid.group(1) if cid else None})
            pending = None
    return kills


# ── one trial ──────────────────────────────────────────────────────────────────────────────────

def containers_of(prefix):
    found = {}
    for line in docker('ps', '--no-trunc', '--filter', 'label=nca.alloc',
                       '--format', '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.allocated_at"}} {{.Names}}').splitlines():
        cid, alloc, at, name = line.split()
        if alloc.startswith(prefix):
            register(cid, {'nca.alloc': alloc, 'nca.allocated_at': at, 'name': name})
            found[cid] = INFO[cid]
    return found


def wait_for(predicate, seconds, interval=0.25):
    deadline = now() + seconds
    while now() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return None


def ready_pods(app):
    with LOCK:
        return [(pid, entry['changes'][-1]) for pid, entry in PODS.items()
                if entry['app'] == app and entry['changes'] and entry['changes'][-1][2]
                and entry['changes'][-1][1] not in ('failed', 'stopped', 'gone')]


def first_ready(pod_id, after=0.0):
    with LOCK:
        for change in PODS.get(pod_id, {}).get('changes', []):
            if change[2] and change[0] >= after:
                return change[0]
    return None


def trial(number, cluster):
    prefix = f'p003t{number}'
    apps = {role: f'{prefix}-{role}' for role in ROLES}
    t_trial = now()
    avail0 = meminfo()
    emit('trial start', trial=number, apps=apps, mem_available=avail0['MemAvailable'], mem_total=avail0['MemTotal'])
    for role, app_id in apps.items():
        reserved, cap, hold = ROLES[role]
        cluster.deploy(App(app_id, image=IMAGE, command=['/usr/local/bin/touch-pressure', str(hold)], port=None,
                           reserved_cpu=0.05, reserved_memory=reserved, max_memory=cap, stop_timeout='1s'))
    if not wait_for(lambda: all(ready_pods(app) for app in apps.values()), 120):
        emit('trial failed', trial=number, reason='apps not ready within 120 s')
        return False
    time.sleep(3)
    running = {info['app']: cid for cid, info in containers_of(prefix).items()}
    LIVE.clear()
    for app, cid in running.items():
        LIVE[cid] = cgroup_dir(cid)
    settings = {}
    for role, app_id in apps.items():
        cid = running[app_id]
        data = json.loads(docker('inspect', cid))[0]
        settings[role] = {'container': cid, 'app': app_id,
                          'docker': {key: data['HostConfig'].get(key) for key in
                                     ('Memory', 'MemorySwap', 'MemoryReservation', 'OomScoreAdj', 'OomKillDisable',
                                      'CpuShares', 'NanoCpus', 'PidsLimit')},
                          'cgroup': cg_snapshot(LIVE[cid]),
                          'pod': next(asdict(p) for p in cluster.apps.pods(app_id) if not p.state == 'failed')}
    meminfo0 = meminfo()
    emit('reclaim protection before pressure', trial=number, settings=settings,
         meminfo={k: meminfo0[k] for k in ('MemTotal', 'MemFree', 'MemAvailable', 'Cached', 'AnonPages', 'SwapTotal')},
         pressure=read('/proc/pressure/memory'), machine=json.loads(sh('nca', '--json', 'machines')))
    seen_kills = len(kernel_kills())

    def go(app):
        docker('exec', running[app], 'touch', '/tmp/go')

    go(apps['steady'])
    time.sleep(15)
    t_go = now()
    go(apps['burst-a'])
    go(apps['burst-b'])
    emit('pressure started', trial=number, t_go=t_go, steady_held=int(read(LIVE[running[apps['steady']]] / 'memory.current')))

    def host_oom():
        return [k for k in kernel_kills()[seen_kills:] if k['t_killed'] >= t_go - 1]

    first = wait_for(host_oom, 180, interval=1)
    if not first:
        emit('no kernel OOM', trial=number, waited=180)
    # let every kill and report settle: no new kill for 12 s, at most 60 s more
    last_count, quiet_since, limit = len(host_oom()), now(), now() + 60
    while now() < limit and now() - quiet_since < 12:
        time.sleep(1)
        count = len(host_oom())
        if count != last_count:
            last_count, quiet_since = count, now()
    kills = host_oom()
    pre_clear = {role: [asdict(p) for p in (safe(lambda app=app: cluster.apps.pods(app)) or [])] for role, app in apps.items()}
    survivors = {}
    for role, app in apps.items():
        cid = running[app]
        survivors[role] = {'container': cid, 'cgroup_exists': (LIVE[cid] / 'memory.current').exists(),
                           'current': read(LIVE[cid] / 'memory.current'), 'events': read(LIVE[cid] / 'memory.events')}
    emit('before release', trial=number, kills=len(kills), survivors=survivors, pods=pre_clear,
         mem=dict(list(meminfo().items())[:6]), pressure=read('/proc/pressure/memory'))
    t_clear = now()
    for cid, info in containers_of(prefix).items():
        try:
            docker('exec', cid, 'touch', '/tmp/release', timeout=20)
        except Exception as err:
            emit('release failed', trial=number, container=cid, error=str(err)[:200])
    emit('pressure released', trial=number, t_clear=t_clear)

    # every current allocation of each app must be ready again, and in time
    recovery = {}
    for role, app in apps.items():
        def current():
            pods = ready_pods(app)
            return pods[0] if pods else None
        got = wait_for(current, ALLOWED + 20)
        recovery[role] = got

    # the verdict inputs: for each kernel kill, the pod, the daemon's failure report and the replacement
    killed = []
    for kill in kills:
        cid = kill['container']
        info = INFO.get(cid)
        record = {'kill': kill, 'container': cid, 'pod': info,
                  'inspect': INSPECT.get(cid)}
        if info:
            with LOCK:
                entry = PODS.get(info['pod_id'])
                changes = list(entry['changes']) if entry else []
            failed = next((c for c in changes if c[1] == 'failed'), None)
            record['failure_report'] = None if not failed else {'seen_at': failed[0], 'message': failed[3],
                                                                'seconds_after_kernel_kill': round(failed[0] - kill['t_killed'], 3)}
            record['pod_changes'] = changes
            app = info['app']
            later = [(pid, e) for pid, e in PODS.items() if e['app'] == app and pid != info['pod_id']
                     and e['first'] >= kill['t_killed'] - 1]
            replacement = next((c for c in later if first_ready(c[0]) is not None), later[0] if later else None)
            if replacement:
                ready_at = first_ready(replacement[0])
                record['replacement'] = {'pod_id': replacement[0], 'ready_at': ready_at,
                                         'seconds_after_kernel_kill': None if ready_at is None else round(ready_at - kill['t_killed'], 3),
                                         'seconds_after_pressure_released': None if ready_at is None else round(max(0.0, ready_at - t_clear), 3),
                                         'ready_before_release': None if ready_at is None else ready_at < t_clear}
        killed.append(record)
    recovered = {role: (None if got is None else {'pod_id': got[0], 'ready_since': got[1][0]}) for role, got in recovery.items()}
    time_to_ready = {role: (None if got is None else round(max(0.0, first_ready(got[0]) - t_clear), 3))
                     for role, got in recovery.items()}
    emit('trial result', trial=number, t_go=t_go, t_clear=t_clear, allowed_seconds=ALLOWED,
         host_oom_kills=[k['kill']['t_killed'] for k in killed], killed=killed, current_allocations=recovered,
         seconds_from_release_to_current_allocation_ready=time_to_ready,
         api_down=[(iso(x[0]), *x[1:]) for x in API_DOWN],
         services={name: sh('systemctl', 'is-active', name, check=False).strip() for name in ('docker', 'nca')},
         survivors_after=({role: {'current': read(LIVE[c] / 'memory.current')} for role, c in running.items()
                           if (LIVE[c] / 'memory.current').exists()}))

    for app in apps.values():
        safe(lambda app=app: cluster.apps.remove(app))
    wait_for(lambda: not containers_of(prefix), 60)
    LIVE.clear()
    time.sleep(5)
    emit('trial end', trial=number, seconds=round(now() - t_trial, 1), mem_available=meminfo()['MemAvailable'])
    return True


def safe(function):
    try:
        return function()
    except Exception as err:
        emit('call failed', error=str(err)[:300])
        return None


def top_processes(count=12):
    rows = []
    for line in sh('ps', '-eo', 'pid,rss,comm', '--sort=-rss').splitlines()[1:count + 1]:
        pid, rss, comm = line.split(None, 2)
        rows.append({'pid': int(pid), 'rss_kib': int(rss), 'comm': comm, 'oom_score_adj': read(f'/proc/{pid}/oom_score_adj'),
                     'oom_score': read(f'/proc/{pid}/oom_score')})
    return rows


def environment():
    nca_version = sh('nca', 'version', check=False).strip()
    emit('environment', commit=os.environ.get('VPOD_COMMIT'), nca_sha256=os.environ.get('NCA_SHA256'),
         nca_version=nca_version, kernel=sh('uname', '-a').strip(), cmdline=read('/proc/cmdline'),
         cgroup_fs=sh('stat', '-fc', '%T', '/sys/fs/cgroup').strip(), controllers=read(CG / 'cgroup.controllers'),
         subtree_control=read(CG / 'cgroup.subtree_control'),
         swap=sh('swapon', '--show').strip() or 'none', nproc=os.cpu_count(),
         meminfo={k: v for k, v in meminfo().items() if k in ('MemTotal', 'MemFree', 'MemAvailable', 'SwapTotal')},
         overcommit=read('/proc/sys/vm/overcommit_memory'), docker=docker('version', '--format', '{{.Server.Version}}').strip(),
         docker_cgroup=docker('info', '--format', '{{.CgroupDriver}} {{.CgroupVersion}}').strip(),
         runc=sh('runc', '--version', check=False), containerd=sh('containerd', '--version', check=False).strip(),
         ordinary_processes=top_processes(),
         status=json.loads(sh('nca', '--json', 'status')))


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    trials = int(sys.argv[1])
    for target in (docker_event_thread, pod_thread, sampler_thread):
        threading.Thread(target=target, daemon=True).start()
    environment()
    done = 0
    try:
        with Cluster(ENDPOINT, api_key=API_KEY) as cluster:
            for number in range(1, trials + 1):
                try:
                    done += bool(trial(number, cluster))
                except Exception as err:
                    emit('trial error', trial=number, error=str(err), traceback=traceback.format_exc())
                    for app in cluster.apps.list():
                        if app.id.startswith(f'p003t{number}-'):
                            safe(lambda app=app: cluster.apps.remove(app.id))
                    time.sleep(10)
        emit('complete', trials=trials, completed=done)
    finally:
        STOP.set()
        (OUT / 'docker-events.json').write_text(json.dumps(DOCKER_EVENTS, indent=1, default=str))
        (OUT / 'pods.json').write_text(json.dumps(PODS, indent=1, default=str))
        (OUT / 'inspect-on-die.json').write_text(json.dumps(INSPECT, indent=1, default=str))
        (OUT / 'kernel-oom-kills.json').write_text(json.dumps(kernel_kills(), indent=1))
    return 0 if done == trials else 1


if __name__ == '__main__':
    sys.exit(main())
