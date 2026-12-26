#!/usr/bin/env python3
"""One fixed-fleet AWS drill, including genuine gp3 storage and NCA ingress."""
import concurrent.futures
import gzip
import hashlib
import http.server
import json
import os
from pathlib import Path
import queue
import re
import secrets
import shlex
import ssl
import subprocess
import tempfile
import threading
import time
import traceback
import urllib.request
from urllib.parse import urlsplit

from nabedra_container_apps import App, Cluster, Job, MachineScale, Route, Secret, Volume, Webhook, aws
from nabedra_container_apps.webhook import verify
import traffic

OUT = Path(os.environ['RECORD_OUT'])
HERE = Path(__file__).parent.resolve()
IMAGE = 'docker.io/library/busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662'
DOMAIN = 'vrlt009.test'
URL = f'https://{DOMAIN}/'
IPS = dict(zip(range(1, 8), os.environ['NCA_MACHINES'].split(), strict=True))
VOTERS = (2, 3, 4)
INGRESS = (5, 6, 7)
NODES = VOTERS + INGRESS
TAG = 'vrlt009-' + secrets.token_hex(8)
OBS = []
LOCK = threading.Lock()
ID = {}
HOST = {}
AZ = {}
ZONES = {}
DISKS = {}
ATTACHMENTS = []
CLIENTS = {}
RUN_TAG = None


def note(name, value, passed=None):
    row = {'at': time.time(), 'check': name, 'observed': value}
    if passed is not None:
        row['pass'] = bool(passed)
    with LOCK:
        OBS.append(row)
        (OUT / 'observations.json').write_text(json.dumps(OBS, indent=2) + '\n')
    print(('PASS ' if passed else 'FAIL ') if passed is not None else 'STEP ', name, json.dumps(value), flush=True)
    return passed


def run(*args, data=None, timeout=60, check=True):
    answer = subprocess.run([str(x) for x in args], input=data, text=True, capture_output=True, timeout=timeout)
    if check and answer.returncode:
        raise RuntimeError(f'{Path(str(args[0])).name} exited {answer.returncode}')
    return answer


def remote(n, *args, data=None, timeout=60, check=True):
    return run('ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', f'm{n}', shlex.join(str(a) for a in args),
               data=data, timeout=timeout, check=check)


def cli(n, *args, data=None, timeout=120):
    answer = remote(n, 'sudo', 'nca', '--context', 'local', '--json', *args, data=data, timeout=timeout).stdout
    return json.loads(answer[answer.index('{'):])


def cloud(*args):
    return json.loads(run('aws', '--region', 'us-east-1', '--output', 'json', 'ec2', *args, timeout=40).stdout or '{}')


def wait_for(test, seconds=120, every=2):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if answer := test():
                return answer
        except Exception:
            pass
        time.sleep(every)
    raise TimeoutError('observation deadline')


def client(excluded=None):
    for node in VOTERS:
        if AZ[node] != excluded:
            try:
                c = CLIENTS[node]
                if c.status().quorum_available:
                    return c
            except Exception:
                pass
    raise RuntimeError('no surviving API quorum')


def inventory():
    global RUN_TAG
    for n in range(1, 8):
        command = ('set -e; token=$(curl -fsS -X PUT -H "X-aws-ec2-metadata-token-ttl-seconds: 60" '
                   'http://169.254.169.254/latest/api/token); curl -fsS -H "X-aws-ec2-metadata-token: $token" '
                   'http://169.254.169.254/latest/dynamic/instance-identity/document')
        doc = json.loads((run('bash', '-c', command) if n == 1 else remote(n, 'bash', '-c', command)).stdout)
        HOST[n] = doc['instanceId']
    rows = cloud('describe-instances', '--instance-ids', *HOST.values())
    found = {i['InstanceId']: i for r in rows['Reservations'] for i in r['Instances']}
    marks = {t['Value'] for i in found.values() for t in i['Tags'] if t['Key'] == 'run'}
    if len(marks) != 1:
        raise RuntimeError('runner fleet membership not confirmed')
    RUN_TAG = marks.pop()
    subnets = set()
    public = []
    for n, ident in HOST.items():
        i = found[ident]
        if i['PrivateIpAddress'] != IPS[n] or not any(t['Key'] == 'nca-test' and t['Value'] == '1' for t in i['Tags']):
            raise RuntimeError('runner identity not established')
        AZ[n] = i['Placement']['AvailabilityZone']
        subnets.add(i['SubnetId'])
        public.append({'host': f'm{n}', 'zone': AZ[n], 'type': i['InstanceType'], 'state': i['State']['Name']})
    subnet_data = cloud('describe-subnets', '--subnet-ids', *sorted(subnets))['Subnets']
    for n, letter in enumerate('ABC', 1):
        ZONES[letter] = AZ[n]
    az_ids = {row['AvailabilityZone']: row['AvailabilityZoneId'] for row in subnet_data}
    note('actual AWS inventory', {'hosts': public, 'zones': ZONES, 'az_ids': az_ids},
         len(found) == 7 and len(set(ZONES.values())) == 3 and len(subnets) == 3 and
         {AZ[n] for n in VOTERS} == {AZ[n] for n in INGRESS} == set(ZONES.values()))
    if not OBS[-1]['pass']:
        raise RuntimeError('wrong zone layout')
    return sorted(subnets)


def make_certs(work):
    def openssl(*args):
        run('openssl', *args, timeout=40)
    ca, cakey = work / 'ca.pem', work / 'ca.key'
    openssl('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2', '-subj', '/CN=VRLT009 Test CA',
            '-addext', 'basicConstraints=critical,CA:TRUE', '-addext', 'keyUsage=critical,keyCertSign',
            '-out', ca, '-keyout', cakey)
    for name, san in (('app', f'DNS:{DOMAIN}'), ('hook', f'IP:{IPS[1]}')):
        key, crt, csr, ext = (work / f'{name}.{suffix}' for suffix in ('key', 'crt', 'csr', 'ext'))
        ext.write_text(f'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName={san}\n')
        openssl('req', '-newkey', 'rsa:2048', '-nodes', '-subj', f'/CN={name}', '-keyout', key, '-out', csr)
        openssl('x509', '-req', '-in', csr, '-CA', ca, '-CAkey', cakey, '-CAcreateserial', '-days', '2', '-extfile', ext, '-out', crt)
    # Install only the ephemeral CA on these disposable hosts, before nca starts.
    run('sudo', 'install', '-m', '644', ca, '/usr/local/share/ca-certificates/vrlt009.crt')
    run('sudo', 'update-ca-certificates')
    for n in VOTERS:
        remote(n, 'sudo', 'tee', '/usr/local/share/ca-certificates/vrlt009.crt', data=ca.read_text())
        remote(n, 'sudo', 'update-ca-certificates')


def ensure_device_tools(node):
    packages = {'python3': 'python3', 'lsblk': 'util-linux', 'blockdev': 'util-linux',
                'findmnt': 'util-linux', 'wipefs': 'util-linux', 'blkid': 'util-linux',
                'mkfs.ext4': 'e2fsprogs', 'readlink': 'coreutils', 'xargs': 'findutils'}

    def missing():
        rows = remote(node, 'sudo', 'bash', '-c',
                      'for tool in "$@"; do command -v "$tool" >/dev/null || echo "$tool"; done; exit 0',
                      'tools', *packages).stdout.splitlines()
        if any(tool not in packages for tool in rows):
            raise RuntimeError('unexpected device tool diagnostic')
        return rows

    absent = missing()
    if absent:
        remote(node, 'sudo', 'apt-get', '-qq', 'update', timeout=150)
        remote(node, 'sudo', 'env', 'DEBIAN_FRONTEND=noninteractive', 'apt-get', '-y', '-qq',
               'install', *sorted({packages[tool] for tool in absent}), timeout=150)
    unresolved = missing()
    note('worker volume preparation tools verified', {'node': f'm{node}', 'installed_for': absent,
         'missing': unresolved}, not unresolved)
    if unresolved:
        raise RuntimeError('worker volume preparation tools missing')


def bootstrap(subnets, work):
    with concurrent.futures.ThreadPoolExecutor() as pool:
        def install(n):
            run('scp', '-q', os.environ['NCA_BIN_zoneproduct'], f'm{n}:/tmp/vrlt009-nca', timeout=180)
            remote(n, 'sudo', 'install', '-m', '755', '/tmp/vrlt009-nca', '/usr/local/bin/nca')
            if remote(n, 'sudo', 'nft', '--version', check=False).returncode:
                remote(n, 'sudo', 'apt-get', 'install', '-y', '-qq', 'nftables', timeout=150)
            remote(n, 'sudo', 'docker', 'pull', IMAGE, timeout=150)
            if n in INGRESS:
                ensure_device_tools(n)
            run('scp', '-q', HERE / 'isolate.sh', f'm{n}:/tmp/vrlt009-isolate.sh')
            return remote(n, 'sha256sum', '/usr/local/bin/nca').stdout.split()[0]
        hashes = list(pool.map(install, NODES))
    expected = (OUT / 'binary.sha256').read_text().strip()
    note('product binary installed', {'count': len(hashes), 'all_match': hashes == [expected] * 6}, hashes == [expected] * 6)
    registry()
    make_certs(work)
    setup = cli(2, 'setup', '--name', 'vrlt009', '--advertise', f'{IPS[2]}:7400')
    key = setup['api_key']
    ID[2] = cli(2, 'status')['local']['machine']
    for n in (3, 4, 5, 6, 7):
        role = 'controller' if n in VOTERS else 'worker'
        invite = cli(2, 'machine', 'invite', '--role', role, '--max-uses', '1', '--expires-in', '5m')['value']
        ingress = ['--ingress', '--ingress-ready', f'{IPS[n]}:7401'] if n in INGRESS else []
        cli(n, 'join', '--peer', f'{IPS[2]}:7400', '--advertise', f'{IPS[n]}:7400', '--token-stdin', *ingress, data=invite + '\n')
        ID[n] = cli(n, 'status')['local']['machine']
    for n in VOTERS:
        CLIENTS[n] = Cluster(f'https://{IPS[n]}:7400', api_key=key, timeout=5)
    c = client()
    wait_for(lambda: len(c.machines.list()) == 6 and all(m.state == "active" for m in c.machines.list()) and len(c.status().voter_ids) == 3, 150)
    rows = c.machines.list()
    note('three real voters and ingress workers', {'voters': sum(i.role == 'controller' for i in rows),
         'ingress_workers': sum(i.role == 'worker' and i.ingress for i in rows), 'zones_match': all(i.zone == AZ[n] for n in NODES for i in rows if i.id == ID[n])},
         len(rows) == 6 and sum(i.role == 'controller' for i in rows) == 3 and sum(i.role == 'worker' and i.ingress for i in rows) == 3 and all(i.zone == AZ[n] for n in NODES for i in rows if i.id == ID[n]))
    # The built-in image pin is deliberately inert. No fleet launching role or helper capacity is available.
    helper = aws.Machines('m7i.large', subnets=subnets, private=True).to_dict()
    helper['on'] = ['capacity.needed']
    c.deploy(MachineScale(min=3, max=3, zones=list(ZONES.values())), Job.from_dict(helper))
    for n in INGRESS:
        c.machines.label(ID[n], {'initial-disk-zone': AZ[n], **{
            'survive-' + letter.lower(): 'yes' for letter, zone in ZONES.items() if AZ[n] != zone
        }})
    c.certificates.add(work / 'app.crt', work / 'app.key', work / 'ca.pem')
    return c


def scale_status(c):
    return c._transport.request('GET', '/v3/machine-scale')


def app(scale=9, survivor_letter=None):
    return App('web', image=IMAGE, command=['sh', '-ec', 'mkdir -p /www; hostname > /www/index.html; exec httpd -f -p 8080 -h /www'],
               port=8080, health='/', routes=[Route(DOMAIN)], scale=scale,
               requires={'survive-' + survivor_letter.lower(): 'yes'} if survivor_letter else {},
               reserved_cpu=.1, reserved_memory='64Mi', stop_timeout='1s')


def ready_spread(c):
    s = scale_status(c)
    counts = s.get('apps', {}).get('web', {}).get('main', {})
    if not counts:
        reports = list(s.get('apps', {}).get('web', {}).values())
        counts = reports[0] if len(reports) == 1 else {}
    return counts


def spread(c, scale):
    counts = ready_spread(c)
    return counts if list(counts.get('ready', {}).values()) == [scale // 3] * 3 and counts.get('spread') == 'covered' else None


def configure_lb(work):
    run('sudo', 'apt-get', '-qq', 'update', timeout=180)
    run('sudo', 'env', 'DEBIAN_FRONTEND=noninteractive', 'apt-get', 'install', '-y', '-qq', 'haproxy', timeout=180)
    run('sudo', 'tee', '-a', '/etc/hosts', data=f'127.0.0.1 {DOMAIN}\n')
    cfg = work / 'haproxy.cfg'
    lines = ['global', '  maxconn 1024', 'defaults', '  mode tcp', '  timeout connect 1s', '  timeout client 6s',
             '  timeout server 6s', 'frontend test', '  bind 127.0.0.1:443', '  default_backend ingress',
             'backend ingress', '  balance roundrobin', '  option httpchk GET /ready', '  http-check expect status 200']
    lines += [f'  server m{n} {IPS[n]}:443 check port 7401 inter 250ms fall 1 rise 1' for n in INGRESS]
    cfg.write_text('\n'.join(lines) + '\n')
    run('sudo', 'haproxy', '-c', '-f', cfg)
    run('sudo', 'haproxy', '-D', '-f', cfg, '-p', '/run/vrlt009-haproxy.pid')


def probe_worker(node):
    # TLS handshake is real and the certificate is verified with the expected host.
    import socket
    try:
        with socket.create_connection((IPS[node], 443), timeout=3) as sock:
            with ssl.create_default_context().wrap_socket(sock, server_hostname=DOMAIN) as tls:
                tls.settimeout(4)
                tls.sendall(f'GET / HTTP/1.1\r\nHost: {DOMAIN}\r\nConnection: close\r\n\r\n'.encode())
                ingress = tls.recv(4096).startswith(b'HTTP/1.1 200')
    except (OSError, ssl.SSLError):
        ingress = False
    egress = remote(node, 'curl', '-sS', '--max-time', '4', '-o', '/dev/null', '-w', '%{http_code}',
                    'https://ssm.us-east-1.amazonaws.com/', timeout=10, check=False).stdout or '000'
    return {'ingress': ingress, 'egress_status': egress, 'zone': AZ[node]}


def diagnostics(c, stage):
    status = scale_status(c)
    hosts = []
    for node in INGRESS:
        entry = {'host': f'm{node}', 'zone': AZ[node]}
        for key, url, local in (
            ('private_ready', f'http://{IPS[node]}:7401/ready', True),
            ('ssm_tls', 'https://ssm.us-east-1.amazonaws.com/', False),
        ):
            args = ('curl', '-sS', '--max-time', '4', '-o', '/dev/null', '-w', '%{http_code}', url)
            try:
                result = run(*args, check=False) if local else remote(node, *args, check=False, timeout=10)
                entry[key] = {'status': result.stdout, 'exit': result.returncode}
            except Exception as error:
                entry[key] = {'error': type(error).__name__}
        hosts.append(entry)
    note(stage, {'zones': status.get('zones'), 'impaired': status.get('impaired_zones'),
         'votes': status.get('votes'), 'spread': status.get('spread'), 'apps': status.get('apps'),
         'workers': status.get('workers'), 'joining': status.get('joining'), 'health': hosts})


def capacity_sample(letter):
    c = client()
    c.deploy(app(6, survivor_letter=letter)).wait_ready(timeout='220s')
    expected = {zone: 0 if zone == ZONES[letter] else 3 for zone in ZONES.values()}
    initial = wait_for(lambda: (counts := ready_spread(c)).get('ready') == expected and counts, 180)

    def six_containers():
        counts = {AZ[node]: container_count(node, 'web') for node in INGRESS}
        return counts if counts == expected else None

    actual = wait_for(six_containers, 180)
    note(f'{letter} exactly six running stateless containers before load', actual, True)
    start = time.monotonic() + 1
    target = urlsplit(URL)
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
        pending = []
        for number in range(traffic.COUNT):
            time.sleep(max(0, start + number / 10 - time.monotonic()))
            pending.append(pool.submit(traffic.request, target, start, number))
        rows = [f.result() for f in pending]
    good = sum(r['success'] for r in rows)
    first_failures = sum(not r['attempts'] or not r['attempts'][0]['success'] for r in rows)
    note(f'{letter} six ready on both eventual survivors handle 10 GET/s for 300s',
         {'spread': initial, 'success': good, 'scheduled': traffic.COUNT, 'first_failures': first_failures}, good >= traffic.REQUIRED)
    with gzip.open(OUT / f'{letter}-capacity.jsonl.gz', 'wt') as compressed:
        for row in rows:
            compressed.write(json.dumps(row, separators=(',', ':')) + '\n')
    c.deploy(app()).wait_ready(timeout='220s')
    ready = wait_for(lambda: spread(c, 9), 240)
    note(f'{letter} nine ready before cut', ready, True)
    health = {f'm{n}': probe_worker(n) for n in INGRESS}
    note(f'{letter} all ingress and egress healthy before cut', health,
         all(r['ingress'] and r['egress_status'][0] in '234' for r in health.values()))


def sample_disk(c, letter):
    workload = c.apps.status('disk-' + letter.lower())
    disk, = c.volumes.list(app_id=workload.id)
    return {'ready': workload.ready_pods, 'state': workload.state, 'pending': workload.pending_pods,
            'volume_state': disk.state, 'zone': disk.zone, 'identity_same': disk.external_id == DISKS[letter]}


def attach_snapshot():
    ids = list(DISKS.values())
    if not ids:
        return {}
    rows = cloud('describe-volumes', '--volume-ids', *ids)['Volumes']
    lookup = {identity: f'm{n}' for n, identity in HOST.items()}
    return {letter: {'az': row['AvailabilityZone'], 'multi_attach': row.get('MultiAttachEnabled', False),
                     'attachments': [{'host': lookup.get(i['InstanceId'], 'unknown'), 'state': i['State']}
                                     for i in row.get('Attachments', [])]}
            for row in rows for letter, identity in DISKS.items() if row['VolumeId'] == identity}



def container_count(node, app_id):
    result = remote(node, 'sudo', 'docker', 'ps', '--filter', 'label=nca.alloc',
                    '--format', '{{.Label "nca.alloc"}}', timeout=15)
    return sum(row.startswith(app_id + '/') for row in result.stdout.splitlines())


def registry():
    # The fixture pin matches VRLT-002. It is never executed in this check.
    name = 'vrlt002-registry:5000'
    digest = 'sha256:26542596c7ac75578db4308185f1e5c58703f6550465fef873d8b8428bb45d1e'
    run('docker', 'run', '-d', '--name', 'vrlt002-registry', '-p', f'{IPS[1]}:5000:5000', 'registry:2.8.3', timeout=180)
    url = f'http://{IPS[1]}:5000/v2/'
    wait_for(lambda: urllib.request.urlopen(url, timeout=4).status == 200)
    run('python3', 'docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/image/images.py', 'push', f'{IPS[1]}:5000', timeout=480)
    req = urllib.request.Request(url + 'nca-aws/manifests/' + digest, headers={'Accept': 'application/vnd.oci.image.manifest.v1+json'})
    with urllib.request.urlopen(req, timeout=10) as response:
        got = 'sha256:' + hashlib.sha256(response.read()).hexdigest()
    if got != digest:
        raise RuntimeError('registry digest mismatch')
    code = """
import json, sys
from pathlib import Path
hosts = Path('/etc/hosts')
hosts.write_text(hosts.read_text()+'\\n'+sys.argv[1]+' vrlt002-registry\\n')
config = Path('/etc/docker/daemon.json')
data = json.loads(config.read_text()) if config.exists() else {}
entries = data.setdefault('insecure-registries', [])
if sys.argv[2] not in entries: entries.append(sys.argv[2])
config.write_text(json.dumps(data))
"""
    for n in VOTERS:
        remote(n, 'sudo', 'python3', '-', IPS[1], name, data=code)
        remote(n, 'sudo', 'systemctl', 'restart', 'docker')
    note('dormant helper digest verified', digest, True)


class ProviderGuard(RuntimeError):
    """The message must be a fixed diagnostic label, never command or response data."""


class Provider:
    def __init__(self, work):
        self.signing = secrets.token_hex(32)
        self.events = queue.Queue()
        self.completed = set()
        self.formatted = set()
        self.stop = threading.Event()
        provider = self

        class Receiver(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                try:
                    body = self.rfile.read(int(self.headers['Content-Length']))
                    event = verify(body, self.headers, secret=provider.signing)
                    provider.events.put(event)
                    self.send_response(204)
                except Exception:
                    self.send_response(400)
                self.end_headers()

        self.server = http.server.ThreadingHTTPServer((IPS[1], 8443), Receiver)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(work / 'hook.crt', work / 'hook.key')
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        c = client()
        c.secrets.set('disk-hook', self.signing)
        c.deploy(Webhook('disk-hook', url=f'https://{IPS[1]}:8443/', events=['volume.*'],
                         secret=Secret('disk-hook'), infrastructure=True))

    def serve(self):
        while not self.stop.is_set():
            try:
                event = self.events.get(timeout=1)
            except queue.Empty:
                continue
            if event.data['request_id'] in self.completed:
                continue
            try:
                self.answer(event)
                self.completed.add(event.data['request_id'])
            except Exception as error:
                at = traceback.extract_tb(error.__traceback__)[-1]
                observed = {'event': event.type, 'error': type(error).__name__,
                            'function': at.name, 'line': at.lineno}
                if isinstance(error, ProviderGuard):
                    observed['guard'] = str(error)
                note('provider operation could not complete', observed)

    def answer(self, event):
        d = event.data
        letter = d['app_id'][-1].upper()
        if letter not in ZONES:
            raise RuntimeError('foreign workload')
        verb = event.type.split('.')[-1]
        node = next((n for n in INGRESS if HOST[n] == d.get('instance_id')), None)
        note('signed volume event', {'disk': letter, 'op': verb, 'target': f'm{node}' if node else None,
             'zone': d.get('zone'), 'force': d.get('force', False)})
        if verb == 'create':
            if node is None or d['zone'] != AZ[node] or AZ[node] != ZONES[letter] or not d.get('can_initialize_ebs'):
                raise RuntimeError('unexpected create target')
            disk = cloud('create-volume', '--availability-zone', d['zone'], '--volume-type', 'gp3', '--size', '1',
                         '--encrypted', '--client-token', d['request_id'], '--tag-specifications',
                         f'ResourceType=volume,Tags=[{{Key=nca-test,Value=1}},{{Key=vrlt009,Value={TAG}}}]')['VolumeId']
            DISKS[letter] = disk
            self.attach(disk, node)
            self.confirm_unclaimed_create(d, node)
            device = self.format_fresh(disk, node)
            # The external volume contract accepts a device and identity. The
            # special initialize_ebs grant belongs to an infrastructure job.
            client().volumes.done(d['request_id'], external_id=disk, device=device)
            note('external create callback accepted', {'disk': letter, 'node': f'm{node}'}, True)
        elif verb == 'attach':
            if node is None or AZ[node] != ZONES[letter] or d['external_id'] != DISKS[letter]:
                note('invalid cross-zone attach requested', {'disk': letter, 'target': f'm{node}'}, False)
                raise RuntimeError('invalid attachment request')
            self.attach(DISKS[letter], node)
            device = self.verified_device(DISKS[letter], node)
            client().volumes.done(d['request_id'], external_id=DISKS[letter], device=device)
        elif verb == 'detach':
            # Never fence an unfenced live host just because its network is down.
            if node is None or d.get('external_id') != DISKS[letter]:
                raise ProviderGuard('detach target identity unconfirmed')
            query = remote(node, 'sudo', 'findmnt', '--mountpoint', f'/var/lib/nca/volumes/_mounts/{d["volume_id"]}', check=False, timeout=10)
            if query.returncode != 1:
                raise ProviderGuard('mount ownership not proved released')
            self.detach(DISKS[letter], node)
            client().volumes.done(d['request_id'])
        elif verb == 'delete':
            note('unexpected deletion of persistent drill volume requested', {'disk': letter}, False)
            raise ProviderGuard('refusing deletion of retained drill data')
        else:
            raise RuntimeError('unexpected volume operation')

    def confirm_unclaimed_create(self, event, node):
        def pending():
            c = client()
            row = c.volumes.get(event['volume_id'])
            guards = {'pending_create': row.state == 'creating' and row.request_id == event['request_id'],
                      'no_committed_external_id': row.external_id is None,
                      'correct_target': row.machine_id == ID[node] and row.zone == AZ[node],
                      'no_workload_writer': c.apps.status(event['app_id']).ready_pods == 0 and
                                           container_count(node, event['app_id']) == 0}
            if all(guards.values()):
                return guards
            observed.update(guards)
            return None

        observed = {}
        try:
            guards = wait_for(pending, 15)
        except TimeoutError:
            note('NCA pending volume and absent writer verified', observed, False)
            raise ProviderGuard('NCA may already claim the create disk') from None
        note('NCA pending volume and absent writer verified', guards, True)

    def attach(self, disk, node):
        def current():
            return cloud('describe-volumes', '--volume-ids', disk)['Volumes'][0]
        existing = wait_for(lambda: (v := current())['State'] in ('available', 'in-use') and v, 90)
        tags = {t['Key']: t['Value'] for t in existing.get('Tags', [])}
        if (existing.get('VolumeId') != disk or disk not in DISKS.values() or tags.get('nca-test') != '1' or
                tags.get('vrlt009') != TAG or existing.get('AvailabilityZone') != AZ[node] or
                existing.get('MultiAttachEnabled', False)):
            raise ProviderGuard('unexpected attach identity or zone')
        if any(a.get('InstanceId') != HOST[node] for a in existing['Attachments']):
            raise ProviderGuard('volume already attached elsewhere')
        if not existing['Attachments']:
            cloud('attach-volume', '--volume-id', disk, '--instance-id', HOST[node], '--device', '/dev/sdf')
            note('real EC2 attach API', {'host': f'm{node}', 'az': AZ[node]})
        result = wait_for(lambda: (v := current())['State'] == 'in-use' and len(v['Attachments']) == 1 and
                          v['Attachments'][0]['State'] == 'attached' and v['Attachments'][0]['InstanceId'] == HOST[node] and v, 120)
        if result['AvailabilityZone'] != AZ[node] or result.get('MultiAttachEnabled', False):
            raise RuntimeError('unsafe attachment')

    @staticmethod
    def by_id(disk):
        if not re.fullmatch(r'vol-[0-9a-f]{17}', disk):
            raise ProviderGuard('invalid EBS volume identity')
        return '/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_' + disk.replace('-', '')

    def verified_device(self, disk, node, *, fresh=False):
        volume = cloud('describe-volumes', '--volume-ids', disk)['Volumes'][0]
        tags = {t['Key']: t['Value'] for t in volume.get('Tags', [])}
        attachments = volume.get('Attachments', [])
        guards = {
            'owned AWS identity': volume.get('VolumeId') == disk and disk in DISKS.values() and
                                  tags.get('nca-test') == '1' and tags.get('vrlt009') == TAG,
            'AWS state': volume.get('State') == 'in-use',
            'AWS type and size': volume.get('VolumeType') == 'gp3' and volume.get('Size') == 1,
            'AWS encryption and blank origin': volume.get('Encrypted') is True and not volume.get('SnapshotId'),
            'AWS single attachment': not volume.get('MultiAttachEnabled') and len(attachments) == 1,
            'AWS attached target and zone': volume.get('AvailabilityZone') == AZ[node] and len(attachments) == 1 and
                                           attachments[0].get('InstanceId') == HOST[node] and
                                           attachments[0].get('State') == 'attached',
        }
        if not all(guards.values()):
            note('EBS metadata guards', guards, False)
            raise ProviderGuard('AWS metadata guard failed')
        note('EBS metadata guards', guards, True)
        base = self.by_id(disk)

        def locate():
            # Recent udev also exposes the namespace-qualified _1 alias. Both must
            # identify the same whole disk; a partition alias is never accepted.
            result = remote(node, 'sudo', 'bash', '-c',
                            'for path in "$1" "$1"_1; do if test -b "$path"; then printf "%s\\n" "$path"; fi; done',
                            'locate', base, check=False, timeout=10)
            paths = result.stdout.splitlines()
            if result.returncode or not paths:
                return None
            if any(path not in (base, base + '_1') for path in paths):
                raise ProviderGuard('invalid NVMe by-id path')
            return paths[0]

        try:
            device = wait_for(locate, 60)
        except TimeoutError:
            raise ProviderGuard('exact NVMe by-id path did not appear') from None
        mode = 'new' if fresh else 'done'
        check = HERE / 'device.sh'
        result = remote(node, 'sudo', 'bash', '-s', '--', device, disk.replace('-', ''), mode,
                        data=check.read_text(), timeout=120 if fresh else 30, check=False)
        # The remote script emits only a fixed guard identifier and a terminal success
        # token. Ignore all command stderr and any other stdout.
        guard = next((line.removeprefix('guard:') for line in result.stdout.splitlines()
                      if re.fullmatch(r'guard:[a-z0-9_-]+', line)), None)
        if result.returncode or result.stdout.splitlines()[-1:] != ['verified']:
            note('EBS device guard failed', {'node': f'm{node}', 'guard': guard or 'unknown',
                 'exit': result.returncode}, False)
            raise ProviderGuard('remote EBS device verification failed')
        return device

    def format_fresh(self, disk, node):
        fresh = disk not in self.formatted
        device = self.verified_device(disk, node, fresh=fresh)
        if fresh:
            self.formatted.add(disk)
            note('new tagged gp3 exact device blank and initialized once', {'node': f'm{node}', 'zone': AZ[node],
                 'size_bytes': 1073741824, 'full_zero_bytes_read': 1073741824,
                 'entire_device_zero_before_format': True, 'zero_writes_or_discards_before_format': True,
                 'device_identity_stable': True, 'format': 'ext4'}, True)
        return device

    def detach(self, disk, node):
        row = cloud('describe-volumes', '--volume-ids', disk)['Volumes'][0]
        tags = {t['Key']: t['Value'] for t in row.get('Tags', [])}
        if (row.get('VolumeId') != disk or tags.get('nca-test') != '1' or tags.get('vrlt009') != TAG or
                row.get('AvailabilityZone') != AZ[node] or row.get('MultiAttachEnabled', False) or
                any(a.get('InstanceId') != HOST[node] for a in row['Attachments'])):
            raise ProviderGuard('unexpected detach identity or target')
        if row['Attachments']:
            self.verified_device(disk, node)
            cloud('detach-volume', '--volume-id', disk)
            note('real EC2 detach API', {'success': True})
        wait_for(lambda: cloud('describe-volumes', '--volume-ids', disk)['Volumes'][0]['State'] == 'available', 120)

    def close(self):
        self.server.shutdown()
        self.stop.set()
        self.thread.join(timeout=20)


def disk_app(letter, pinned=True):
    # The exact writer identity is captured via a hash, avoiding container IDs in evidence.
    script = ('set -e; test -s /disk/original || printf "vrlt009-' + letter + '\\n" > /disk/original; '
              'sync; writer=$(hostname | sha256sum | cut -c1-16); '
              'while true; do printf "%s %s\\n" "$(date +%s)" "$writer" >> /disk/writers; sync; sleep 2; done')
    return App('disk-' + letter.lower(), image=IMAGE, command=['sh', '-ec', script], port=None,
               volumes={'/disk': Volume('data', type='persistent', size='1Gi')},
               requires={'initial-disk-zone': ZONES[letter]} if pinned else {}, reserved_cpu=.1,
               reserved_memory='64Mi', stop_timeout='1s')


def disk_data(letter):
    c = client()
    ready = [p for p in c.apps.pods('disk-' + letter.lower()) if p.ready and p.machine_id]
    if len(ready) != 1:
        return None
    node = next(n for n, ident in ID.items() if ident == ready[0].machine_id)
    if AZ[node] != ZONES[letter]:
        return None
    # NCA names the mounted path by its committed volume identity.
    volume, = c.volumes.list(app_id='disk-' + letter.lower())
    path = f'/var/lib/nca/volumes/_mounts/{volume.id}'
    result = remote(node, 'sudo', 'sh', '-ec', 'sha256sum "$1/original"; cat "$1/writers"', 'inspect', path)
    lines = result.stdout.splitlines()
    sha = lines[0].split()[0]
    records = [(int(line.split()[0]), line.split()[1]) for line in lines[1:] if len(line.split()) == 2]
    if not records:
        return None
    return {'sha256': sha, 'writers': records, 'node': f'm{node}', 'same_identity': volume.external_id == DISKS[letter]}


def prepare_disks():
    c = client()
    for letter in 'ABC':
        c.deploy(disk_app(letter))
        try:
            wait_for(lambda: letter in DISKS and disk_data(letter), 240)
        except TimeoutError:
            if letter in DISKS:
                note(f'{letter} disk readiness deadline', {'workload': sample_disk(c, letter),
                     'attachments': attach_snapshot()})
            raise
        c.deploy(disk_app(letter, pinned=False)).wait_ready(timeout='220s')
        data = wait_for(lambda: disk_data(letter), 240)
        note(f'{letter} real disk prepared without placement pin', {'sha256': data['sha256'], 'host': data['node'],
             'same_identity': data['same_identity']}, data['same_identity'])
    return {letter: wait_for(lambda: disk_data(letter), 90)['sha256'] for letter in 'ABC'}


def start_cut(letter, start, end):
    peers = [n for n in NODES if AZ[n] == ZONES[letter]]
    if len(peers) != 2 or 1 in peers:
        raise RuntimeError('fault selection does not match the two intended cluster hosts')
    for node in peers:
        # Restore independently if the controller dies or the fault shell fails.
        remote(node, 'sudo', 'systemd-run', f'--unit=vrlt009-restore-{start}', '--on-active=' + str(end + 30 - int(time.time())) + 's',
               'sh', '-c', 'nft delete table inet vrlt009_cut 2>/dev/null || true')
        remote(node, 'sudo', 'systemd-run', f'--unit=vrlt009-cut-{start}', '/bin/bash', '/tmp/vrlt009-isolate.sh', start, end)
    return peers


def cut_evidence(letter, peers, start, scheduled):
    good = True
    for node in peers:
        data = wait_for(lambda: remote(node, 'sudo', 'cat', f'/run/vrlt009-isolation-{start}.log', timeout=10).stdout.splitlines(), 40)
        first, last = float(data[0]), float(data[-1])
        rules = json.loads(next(line for line in data if line.startswith('{')))
        dropped = sum((expression['counter']['packets'] for obj in rules['nftables'] if 'rule' in obj
                       for expression in obj['rule']['expr'] if 'counter' in expression), 0)
        blocked = sum(line.endswith('outbound-blocked') for line in data)
        ok = first <= scheduled and last >= scheduled + 300 and blocked >= 25 and dropped > 0 and 'unexpected-outbound-success' not in data
        note(f'{letter} m{node} effective local cut', {'start': first, 'restore': last, 'tested_window_start': scheduled,
             'outbound_probes_blocked': blocked, 'packet_drop_count': dropped}, ok)
        good &= ok
    return good


def audit_sample(c, letter):
    status = scale_status(c)
    instances = cloud('describe-instances', '--filters', f'Name=tag:run,Values={RUN_TAG}',
                      'Name=tag:record,Values=VRLT-009', 'Name=instance-state-name,Values=pending,running')
    actual = {i['InstanceId'] for r in instances['Reservations'] for i in r['Instances']}
    row = {'utc': time.time(), 'impaired': status.get('impaired_zones'), 'votes': status.get('votes'),
           'spread': status.get('spread'), 'apps': status.get('apps', {}).get('web'),
           'workers': status.get('workers'), 'joining': status.get('joining'), 'disk': sample_disk(c, letter),
           'attachments': attach_snapshot(), 'ec2_count': len(actual), 'same_fleet': actual == set(HOST.values()),
           'other_zone_disk_writers': sum(container_count(node, 'disk-' + letter.lower()) for node in INGRESS
                                          if AZ[node] != ZONES[letter])}
    row['sample_done_utc'] = time.time()
    ATTACHMENTS.append({'loss': letter, **row})
    return row


def survivors_outbound(letter):
    rows = {}
    for n in INGRESS:
        if AZ[n] == ZONES[letter]:
            continue
        try:
            rows[f'm{n}'] = probe_worker(n)
        except Exception as error:
            rows[f'm{n}'] = {'error': type(error).__name__}
    return rows, len(rows) == 2 and all(r.get('ingress') and r.get('egress_status', '0')[0] in '234' for r in rows.values())


def deploy_probe(letter, c):
    began = time.monotonic()
    name = 'deploy-' + letter.lower()
    try:
        d = c.deploy(App(name, image=IMAGE, command=['sleep', '2400'], port=None, reserved_cpu=.1,
                         reserved_memory='64Mi', stop_timeout='1s'))
        d.wait_ready(timeout='105s')
        elapsed = time.monotonic() - began
        ready = [p for p in c.apps.pods(name) if p.ready and p.machine_id]
        machines = {ID[n]: AZ[n] for n in NODES}
        return {'seconds': round(elapsed, 3), 'survivor_ready': len(ready) == 1 and machines[ready[0].machine_id] != ZONES[letter]}, elapsed <= 120 and len(ready) == 1 and machines[ready[0].machine_id] != ZONES[letter]
    except Exception as error:
        return {'seconds': round(time.monotonic() - began, 3), 'error': type(error).__name__}, False


def test_drill(letter, baseline):
    capacity_sample(letter)
    cut = int(time.time()) + 25
    start = cut + 3
    finish = cut + 325
    peers = start_cut(letter, cut, finish)
    path = OUT / f'{letter}-requests.jsonl'
    traffic_process = subprocess.Popen(['python3', str(HERE / 'traffic.py'), letter, URL, str(start), str(path)],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    while time.time() < start:
        time.sleep(.25)
    import socket
    network = {}
    for n in peers:
        network[f'm{n}'] = {}
        for port in (22, 7400, 443 if n in INGRESS else 7400):
            try:
                with socket.create_connection((IPS[n], port), timeout=.5):
                    reached = True
            except OSError:
                reached = False
            network[f'm{n}'][port] = reached
    note(f'{letter} both cut hosts unreachable', network, all(not r for p in network.values() for r in p.values()))
    c = wait_for(lambda: client(ZONES[letter]), 45)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        deploy = pool.submit(deploy_probe, letter, c)
        def outbound_after_health():
            time.sleep(20)
            measured_at = time.time()
            rows, passed = survivors_outbound(letter)
            return rows, passed and time.time() < finish and measured_at >= start
        outbound_check = pool.submit(outbound_after_health)
        while time.time() < start + 300:
            try:
                audit_sample(c, letter)
            except Exception as error:
                ATTACHMENTS.append({'loss': letter, 'utc': time.time(), 'error': type(error).__name__})
            time.sleep(8)
        result, passed = deploy.result(timeout=10)
        outbound, outbound_ok = outbound_check.result(timeout=10)
    note(f'{letter} deploy within 120s during loss', result, passed)
    note(f'{letter} live survivor ingress and outbound', outbound, outbound_ok)
    stdout, _ = traffic_process.communicate(timeout=10)
    if path.exists():
        rows = path.read_text().splitlines()
        summary = json.loads(rows[-1])
        note(f'{letter} HTTPS during cut', summary, len(rows) == 3001 and traffic_process.returncode == 0)
        # Compact complete observations: all 3,000 individual attempts and first failures.
        with gzip.open(OUT / f'{letter}-requests.jsonl.gz', 'wt') as compressed:
            compressed.write('\n'.join(rows) + '\n')
        path.unlink()
    else:
        note(f'{letter} HTTPS sampler', {'exit': traffic_process.returncode}, False)
    lost = [r for r in ATTACHMENTS if r.get('loss') == letter and 'votes' in r and r['sample_done_utc'] < finish]
    excluded = [r for r in lost if r['impaired'] == [ZONES[letter]] and r['votes'] == {'available': 2, 'total': 3} and r['spread'] == 'degraded']
    note(f'{letter} impaired zone excluded and 2/3 surviving votes', {'samples': len(lost), 'matching': len(excluded),
         'first': excluded[0]['utc'] if excluded else None}, bool(excluded))
    waiting = [r for r in excluded if r['disk']['ready'] == 0 and r['disk']['state'] in ('degraded', 'pending', 'rolling_out')]
    note(f'{letter} zonal workload waiting', {'samples': len(waiting), 'states': sorted({r['disk']['state'] for r in waiting}),
         'original_zone': all(r['disk']['zone'] == ZONES[letter] and r['disk']['identity_same'] for r in waiting)},
         bool(waiting) and all(r['disk']['zone'] == ZONES[letter] and r['disk']['identity_same'] for r in waiting))
    while time.time() < finish + 12:
        time.sleep(1)
    cut_evidence(letter, peers, cut, start)

    def restored():
        try:
            result = probe_worker(next(n for n in peers if n in INGRESS))
            if result['ingress'] and result['egress_status'][0] in '234':
                return result
        except Exception:
            return None
    recovered_paths = wait_for(restored, 120)
    health_time = time.time()
    note(f'{letter} restored ingress and egress', {**recovered_paths, 'observed_utc': health_time}, True)
    c = client()
    deadline = health_time + 600
    covered = False
    containers = {}
    while time.time() < deadline:
        try:
            row = audit_sample(c, letter)
            if spread(c, 9) and row['votes'] == {'available': 3, 'total': 3} and not row['impaired']:
                ready = [p for p in c.apps.pods('web') if p.ready]
                containers = {AZ[node]: container_count(node, 'web') for node in INGRESS}
                if len(ready) == 9 and containers == {zone: 3 for zone in ZONES.values()} and row['workers'] == 3 and row['joining'] == 0:
                    covered = True
                    break
        except Exception:
            pass
        time.sleep(5)
    elapsed = time.time() - health_time
    note(f'{letter} automatic spread restored and excess drained', {'seconds': round(elapsed, 3), 'ready': len(ready) if covered else None,
         'running_containers_by_zone': containers, 'fixed_worker_limit': 3}, covered and elapsed <= 600)
    timeline = [r for r in ATTACHMENTS if r.get('loss') == letter and 'workers' in r]
    note(f'{letter} cluster and real EC2 fleet remained within worker limit', {'samples': len(timeline),
         'peak_workers_and_joining': max((r['workers'] + r['joining'] for r in timeline), default=0),
         'ec2_host_counts': sorted({r['ec2_count'] for r in timeline})}, bool(timeline) and
         all(r['workers'] + r['joining'] <= 3 and r['same_fleet'] for r in timeline))
    data = wait_for(lambda: (result := disk_data(letter)) and
                    any(sec > finish for sec, _ in result['writers']) and result, 120)
    with gzip.open(OUT / f'{letter}-writer-history.json.gz', 'wt') as stream:
        json.dump({'cut_utc': cut, 'restore_utc': finish, 'history': data['writers'], 'content_sha256': data['sha256']},
                  stream, separators=(',', ':'))
    # Compare one-second heartbeat intervals. The file is persistent on the same gp3 disk.
    by_second = {}
    for sec, writer in data['writers']:
        if cut <= sec <= finish:
            by_second.setdefault(sec, set()).add(writer)
    during = set().union(*by_second.values()) if by_second else set()
    attachment_ok = all(len(r['attachments']) == 3 and all(v['az'] == ZONES[k] and not v['multi_attach'] and len(v['attachments']) <= 1 and
                           all(AZ[int(a['host'][1:])] == ZONES[k] for a in v['attachments'])
                           for k, v in r['attachments'].items()) for r in lost)
    other_writers = max((r['other_zone_disk_writers'] for r in lost), default=-1)
    writers_after = sum(container_count(node, 'disk-' + letter.lower()) for node in INGRESS)
    note(f'{letter} no double or cross-zone attachment and original bytes restored', {'sample_count': len(lost),
         'writer_hashes_during_cut': sorted(during), 'heartbeat_count': sum(len(v) for v in by_second.values()),
         'heartbeats_before': sum(sec < cut for sec, _ in data['writers']),
         'heartbeats_after': sum(sec > finish for sec, _ in data['writers']),
         'other_zone_writer_count_peak': other_writers, 'writers_after': writers_after,
         'same_identity': data['same_identity'], 'sha256': data['sha256'], 'expected_sha256': baseline[letter]},
         bool(lost) and attachment_ok and other_writers == 0 and writers_after == 1 and len(during) <= 1 and
         any(sec < cut for sec, _ in data['writers']) and data['same_identity'] and data['sha256'] == baseline[letter])
    c.apps.remove('deploy-' + letter.lower())
    return covered


def cleanup(provider):
    if provider:
        provider.close()
    for n in NODES:
        try:
            remote(n, 'sudo', 'sh', '-c', 'nft delete table inet vrlt009_cut 2>/dev/null || true', timeout=10)
        except Exception:
            pass
    # Stop only the three known test workers before releasing any test disk.
    for n in INGRESS:
        try:
            remote(n, 'sudo', 'systemctl', 'stop', 'nca', timeout=35)
            remote(n, 'sudo', 'systemctl', 'stop', 'docker', timeout=50)
        except Exception:
            pass
    rows = cloud('describe-volumes', '--filters', f'Name=tag:vrlt009,Values={TAG}', 'Name=tag:nca-test,Values=1')['Volumes']
    cleaned = 0
    for row in rows:
        disk = row['VolumeId']
        if row.get('Attachments'):
            for attachment in row['Attachments']:
                if attachment['InstanceId'] not in [HOST[n] for n in INGRESS]:
                    raise RuntimeError('refusing cleanup of foreign attachment')
            cloud('detach-volume', '--volume-id', disk)
        wait_for(lambda: cloud('describe-volumes', '--volume-ids', disk)['Volumes'][0]['State'] == 'available', 150)
        cloud('delete-volume', '--volume-id', disk)
        cleaned += 1
    wait_for(lambda: not cloud('describe-volumes', '--filters', f'Name=tag:vrlt009,Values={TAG}',
                               'Name=tag:nca-test,Values=1')['Volumes'], 120)
    note('test EBS cleanup confirmed absent after deletion', {'created': len(rows), 'deleted': cleaned}, cleaned == len(rows))


def main():
    provider = None
    with tempfile.TemporaryDirectory(prefix='vrlt009-') as name:
        work = Path(name)
        os.chmod(work, 0o700)
        try:
            subnets = inventory()
            c = bootstrap(subnets, work)
            configure_lb(work)
            diagnostics(c, 'zone policy and private paths before initial app')
            c.deploy(app())
            try:
                ready = wait_for(lambda: spread(c, 9), 240)
                note('initial nine-replica zone placement', ready, True)
            except TimeoutError:
                diagnostics(c, 'initial app readiness deadline')
                raise
            diagnostics(c, 'initial nine-replica scale and private paths')
            try:
                status = traffic.get(urlsplit(URL), 5)
                note('initial normal TLS verification through m1', status, 200 <= status < 300)
            except Exception as error:
                note('initial normal TLS verification through m1', {'error': type(error).__name__}, False)
                raise
            provider = Provider(work)
            baseline = prepare_disks()
            for letter in 'ABC':
                test_drill(letter, baseline)
            c = client()
            total = c.jobs.runs.list('aws-machines')
            note('fixed fleet had no capacity helper runs', {'runs': len(total)}, not total)
        except Exception as error:
            at = traceback.extract_tb(error.__traceback__)[-1]
            note('check interrupted', {'error': type(error).__name__, 'function': at.name, 'line': at.lineno}, False)
            try:
                diagnostics(client(), 'last live scale and private paths')
            except Exception:
                pass
        finally:
            with gzip.open(OUT / 'state-and-attachments.json.gz', 'wt') as stream:
                json.dump(ATTACHMENTS, stream, separators=(',', ':'))
            try:
                cleanup(provider)
            except Exception as error:
                note('cleanup interrupted', {'error': type(error).__name__}, False)
    return 0 if all(row.get('pass', True) for row in OBS) and all(any(r['check'] == f'{letter} automatic spread restored and excess drained' for r in OBS) for letter in 'ABC') else 1


if __name__ == '__main__':
    raise SystemExit(main())
