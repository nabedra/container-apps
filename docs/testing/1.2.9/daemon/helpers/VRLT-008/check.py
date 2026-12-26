#!/usr/bin/env python3
"""Offline lifecycle exercise of the exact standalone CF provider. No AWS calls."""
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
from types import SimpleNamespace
from unittest.mock import patch
import zlib

import boto3
from botocore.exceptions import ClientError
from botocore.validate import validate_parameters

ROOT = Path(__file__).resolve().parents[6]
STACKS = ROOT / "aws-handler/stacks"
SOURCE = (STACKS / "resilient.yaml").read_text()
PAYLOAD = re.search(r'exec\(zlib.decompress\(base64.b64decode\("""(.*?)"""\)\)\)', SOURCE, re.S)[1]
PROVIDER = zlib.decompress(base64.b64decode(PAYLOAD)).decode()
assert PROVIDER.startswith('"""CloudFormation custom resource')
assert '@NODE@' not in PROVIDER and '@PREPARE@' not in PROVIDER
print('embedded provider sha256', hashlib.sha256(PROVIDER.encode()).hexdigest())
print('boto3', boto3.__version__)


def resource(name):
    return re.search(r'^  ' + name + r':\n(.*?)(?=^  \w+:|^Outputs:)', SOURCE, re.M | re.S)[1]


assert 'Scheme: internet-facing' in resource('Front')
assert 'Scheme: internal' in resource('Api')
assert '7400' not in resource('PublicClients') + resource('AppGroup')
assert 'FromPort: 7401' in resource('AppGroup')
assert 'HealthCheckPort: \'7401\'' in resource('HttpsTargets')
assert 'HealthCheckPath: /ready' in resource('HttpsTargets')
assert 'deregistration_delay.timeout_seconds, Value: \'90\'' in resource('HttpsTargets')
assert 'Protocol: TCP\n      Port: 443' in resource('HttpsListener')
assert 'Port: 7400' in resource('ApiListener')
print('fresh template: public app ports, private readiness, internal API and 90-second drain configured')

os.environ.update(AWS_REGION='us-east-1', TABLE='test', STACK='arn:aws:cloudformation:us-east-1:000000000000:stack/test/abc')
ZONES = ['us-east-1a', 'us-east-1b', 'us-east-1c']
SUBNETS = ['subnet-01', 'subnet-02', 'subnet-03']
VPC = 'vpc-01'
FRONT = 'arn:aws:elasticloadbalancing:us-east-1:000000000000:loadbalancer/net/front/a'
GROUPS = {p: f'arn:aws:elasticloadbalancing:us-east-1:000000000000:targetgroup/g{p}/a' for p in (80, 443, 7400)}
FOREIGN = 'i-99999999999999999'


def err(code):
    return ClientError({'Error': {'Code': code, 'Message': code}}, 'Simulated')


class Clock:
    def __init__(self):
        self.now = 1000

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Simulation:
    def __init__(self, existing):
        self.clock = Clock()
        self.existing = existing
        self.events = []
        self.instances = {}
        self.members = {}
        self.commands = {}
        self.secrets = {}
        self.item = None
        self.block_ready = False
        self.block_health = False
        self.targets = {g: {} for g in GROUPS.values()}
        if existing:
            for p in (80, 443):
                self.targets[GROUPS[p]][(FOREIGN, p)] = ('healthy', 0)
        self.config = {GROUPS[p]: {
            'VpcId': VPC, 'TargetType': 'instance', 'Protocol': 'TCP', 'Port': p,
            'HealthCheckProtocol': 'HTTP', 'HealthCheckPort': '7401', 'HealthCheckPath': '/ready',
            'Matcher': {'HttpCode': '200-399' if existing else '200'}, 'LoadBalancerArns': [FRONT],
        } for p in (80, 443)}
        self.attrs = {'preserve_client_ip.enabled': 'true', 'proxy_protocol_v2.enabled': 'false',
                      'deregistration_delay.timeout_seconds': '75' if existing else '90',
                      'deregistration_delay.connection_termination.enabled': 'true'}

    def client(self, name, **kwargs):
        # The real SDK provides operation input shapes. All transport stays in the simulation.
        model = boto3.session.Session()._session.get_service_model(name)
        def call(method, args):
            operation = ''.join(word.title() for word in method.split('_'))
            op = next(n for n in model.operation_names if n.lower() == operation.lower())
            validate_parameters(args, model.operation_model(op).input_shape)
            return getattr(self, method)(**args)
        class Client:
            def __getattr__(self, method):
                if method == 'get_paginator':
                    return lambda m: SimpleNamespace(paginate=lambda **kw: iter([call(m, kw)]))
                return lambda **kw: call(method, kw)
        return Client()

    def log(self, action, *args):
        self.events.append((self.clock.now, action, *args))

    def get_item(self, **kw):
        return {'Item': copy.deepcopy(self.item)} if self.item else {}

    def put_item(self, Item, **kw):
        self.item = copy.deepcopy(Item)
        return {}

    def describe_subnets(self, SubnetIds):
        return {'Subnets': [dict(SubnetId=s, AvailabilityZone=z, VpcId=VPC, State='available',
                                 CidrBlock=f'10.0.{i}.0/24') for i, (s, z) in enumerate(zip(SUBNETS, ZONES))]}

    def describe_security_groups(self, GroupIds):
        def rule(port, src):
            return dict(IpProtocol='tcp', FromPort=port, ToPort=port, UserIdGroupPairs=[{'GroupId': src}])
        rules = [rule(p, 'sg-front') for p in (80, 443, 7401)]
        if getattr(self, 'bad_security', False):
            rules.append(dict(IpProtocol='tcp', FromPort=7400, ToPort=7400,
                              UserIdGroupPairs=[], IpRanges=[{'CidrIp': '0.0.0.0/0'}]))
        return {'SecurityGroups': [dict(GroupId=g, VpcId=VPC, IpPermissions=rules) for g in GroupIds]}

    def describe_target_groups(self, TargetGroupArns):
        return {'TargetGroups': [copy.deepcopy(self.config[g]) for g in TargetGroupArns]}

    def describe_target_group_attributes(self, TargetGroupArn):
        return {'Attributes': [{'Key': k, 'Value': v} for k, v in self.attrs.items()]}

    def describe_load_balancers(self, LoadBalancerArns):
        return {'LoadBalancers': [dict(Type='network', VpcId=VPC, AvailabilityZones=[{'ZoneName': z} for z in ZONES],
                                       SecurityGroups=['sg-front'], LoadBalancerArn=FRONT, DNSName='front.example.invalid')]}

    def describe_listeners(self, LoadBalancerArn):
        return {'Listeners': [dict(Protocol='TCP', Port=p, DefaultActions=[{'TargetGroupArn': GROUPS[p]}]) for p in (80, 443)]}

    def describe_images(self, **kw):
        return {'Images': [dict(ImageId='ami-123', CreationDate='2026', RootDeviceName='/dev/sda1',
                                BlockDeviceMappings=[dict(DeviceName='/dev/sda1', Ebs={'VolumeSize': 32})])]}

    def run_instances(self, **kw):
        i = f'i-{len(self.instances)+1:017x}'
        nic = kw['NetworkInterfaces'][0]
        assert not nic['AssociatePublicIpAddress']
        tags = kw['TagSpecifications'][0]['Tags']
        row = dict(InstanceId=i, ClientToken=kw['ClientToken'], Tags=tags, SubnetId=nic['SubnetId'], VpcId=VPC,
                   State={'Name': 'running'}, PrivateIpAddress=f'10.0.0.{len(self.instances)+10}')
        self.instances[i] = row
        self.log('launch', i)
        return {'Instances': [row]}

    def describe_instances(self, Filters):
        def match(row, name, values):
            t = {v['Key']: v['Value'] for v in row['Tags']}
            if name.startswith('tag:'):
                return t.get(name[4:]) in values
            if name == 'tag-key':
                return any(v in t for v in values)
            return {'client-token': row['ClientToken'], 'instance-state-name': row['State']['Name']}[name] in values
        return {'Reservations': [{'Instances': [r for r in self.instances.values()
                                               if all(match(r, f['Name'], f['Values']) for f in Filters)]}]}

    def terminate_instances(self, InstanceIds):
        for i in InstanceIds:
            assert all(not any(k[0] == i for k in g) for g in self.targets.values()), 'stopped before target drain'
            self.instances[i]['State']['Name'] = 'terminated'
            self.log('stop', i)
        return {}

    def create_secret(self, Name, Tags):
        data = dict(ARN='test:' + Name, Tags=Tags)
        self.secrets[Name] = data
        return data

    def describe_secret(self, SecretId):
        if SecretId not in self.secrets:
            raise err('ResourceNotFoundException')
        return self.secrets[SecretId]

    def delete_secret(self, SecretId, **kw):
        del self.secrets[SecretId.removeprefix('test:')]
        return {}

    def send_command(self, InstanceIds, Parameters, **kw):
        i = InstanceIds[0]
        script = Parameters['commands'][0]
        op = 'prepare'
        data = {}
        if script.startswith('umask 077'):
            line = next(line for line in script.splitlines() if line.startswith('python3 - '))
            data = json.loads(shlex.split(line)[2])
            op = data['op']
        if op in ('setup', 'join'):
            self.members[i] = ('member' if data.get('role') == 'worker' else 'voter')
        if op == 'remove':
            self.members.pop(data['machine'])
        self.log(op, i)
        command = f'{len(self.commands)+1:036d}'
        result = {}
        if op in ('setup', 'join', 'status'):
            result = dict(cluster='cluster', machine=i, role=self.members[i], quorum=True,
                          voters=[i for i, role in self.members.items() if role == 'voter'], revision=1)
        state = 'Failed' if self.block_ready and op == 'ready' else 'Success'
        self.commands[command] = dict(Status=state, StandardOutputContent=json.dumps(result))
        return {'Command': {'CommandId': command}}

    def get_command_invocation(self, CommandId, InstanceId):
        return self.commands[CommandId]

    def describe_target_health(self, TargetGroupArn):
        result = []
        for key, (state, until) in list(self.targets[TargetGroupArn].items()):
            if self.clock.now >= until and state == 'draining':
                del self.targets[TargetGroupArn][key]
                self.log('drained', key[0], TargetGroupArn)
                continue
            if self.clock.now >= until and state == 'initial' and not self.block_health:
                state = 'healthy'
                self.targets[TargetGroupArn][key] = (state, until)
                self.log('healthy', key[0], TargetGroupArn)
            result.append(dict(Target=dict(Id=key[0], Port=key[1]), TargetHealth={'State': state}))
        return {'TargetHealthDescriptions': result}

    def register_targets(self, TargetGroupArn, Targets):
        for t in Targets:
            i, p = t['Id'], t['Port']
            if p != 7400:
                assert self.members[i] == 'member'
                assert any(e[1:] == ('ready', i) for e in self.events)
            self.targets[TargetGroupArn][(i, p)] = ('initial', self.clock.now + 10)
            self.log('register', i, TargetGroupArn)
        return {}

    def deregister_targets(self, TargetGroupArn, Targets):
        for t in Targets:
            i, p = t['Id'], t['Port']
            assert i != FOREIGN
            self.targets[TargetGroupArn][(i, p)] = ('draining', self.clock.now + 35)
            self.log('deregister', i, TargetGroupArn)
        return {}

    def run(self, kind, request, replace=''):
        p = dict(Name='test', Vpc=VPC, Subnets=','.join(SUBNETS), ClusterGroup='sg-cluster',
                 WorkerGroups='sg-worker' if self.existing else '', AppGroup='' if self.existing else 'sg-app',
                 ControllerOutbound='sg-out', Api='api.example.invalid', ApiGroup=GROUPS[7400],
                 Https=GROUPS[443], Http=GROUPS[80], Controller='controller', Worker='worker', Max='4',
                 Ami='ami-123', Instance='m7i.large', Probe='', Admin='admin', Replace=replace)
        event = dict(RequestType=kind, RequestId=request, ResourceProperties=p)
        return self.provider['Installer'](event, SimpleNamespace(get_remaining_time_in_millis=lambda: 900000)).execute()

    def load(self):
        self.provider = {'__name__': 'embedded_provider'}
        with patch.object(boto3, 'client', self.client):
            exec(compile(PROVIDER, 'resilient.yaml embedded provider', 'exec'), self.provider)
        self.provider['time'] = self.clock
        assert 'python3-boto3' in self.provider['PREPARE'] and "import boto3" in self.provider['PREPARE']
        assert 'import boto3' in self.provider['NODE']


def success(result):
    assert result['Status'] == 'SUCCESS', result


def observe(existing):
    label = 'existing' if existing else 'fresh'
    s = Simulation(existing)
    s.load()
    before = copy.deepcopy((s.config, s.attrs))
    success(s.run('Create', 'create'))
    success(s.run('Create', 'create'))
    assert len(s.instances) == 6
    old = next(i for i, r in s.instances.items() if {'Key': 'nca-slot', 'Value': 'wA'} in r['Tags'])
    success(s.run('Update', 'replace', 'wA-1'))
    dereg = [e for e in s.events if e[1:3] == ('deregister', old)]
    drained = [e for e in s.events if e[1:3] == ('drained', old)]
    stop = next(e for e in s.events if e[1:3] == ('stop', old))
    assert len(dereg) == len(drained) == 2
    assert stop[0] >= max(e[0] for e in drained) >= max(e[0] for e in dereg) + 35
    print(label, 'old worker groups drained', len(drained), 'virtual seconds until stop', stop[0] - min(e[0] for e in dereg))
    for p in (80, 443):
        rows = s.describe_target_health(GROUPS[p])['TargetHealthDescriptions']
        assert sum(r['TargetHealth']['State'] == 'healthy' and r['Target']['Id'] != FOREIGN for r in rows) == 3
    success(s.run('Delete', 'delete', 'wA-1'))
    for p in (80, 443):
        assert s.targets[GROUPS[p]] == ({(FOREIGN, p): ('healthy', 0)} if existing else {})
    assert (s.config, s.attrs) == before
    print(label, 'after delete', [len(s.targets[GROUPS[p]]) for p in (80, 443)], 'settings unchanged')

    bad = Simulation(existing)
    bad.load()
    success(bad.run('Create', 'create'))
    bad.block_ready = True
    result = bad.run('Update', 'unready', 'wA-1')
    assert result['Status'] == 'FAILED' and 'ready failed' in result['Reason'], result
    assert not any(e[1] == 'deregister' for e in bad.events)
    print(label, 'unready replacement refused, zero detach')
    unhealthy = Simulation(existing)
    unhealthy.load()
    success(unhealthy.run('Create', 'create'))
    unhealthy.block_health = True
    result = unhealthy.run('Update', 'unhealthy', 'wA-1')
    assert result['Status'] == 'FAILED' and 'NLB health' in result['Reason'], result
    assert not any(e[1] == 'deregister' for e in unhealthy.events)
    print(label, 'NLB-unhealthy replacement refused, zero detach')
    if existing:
        insecure = Simulation(True)
        insecure.load()
        insecure.bad_security = True
        result = insecure.run('Create', 'insecure')
        assert result['Status'] == 'FAILED' and 'keep admin private' in result['Reason'] and not insecure.instances, result
        print(label, 'public-admin security rule refused before launch')


observe(False)
observe(True)
print('Simulation complete. No AWS, daemon, HTTPS or real connection drain exercised.')


