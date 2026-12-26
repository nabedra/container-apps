#!/usr/bin/env python3
"""Offline portion of VRLT-010. No AWS credentials or writes are used."""
import ast
import argparse
import base64
import hashlib
import itertools
import os
from pathlib import Path
import subprocess
import sys


def deny_network(event, _):
    if event in ('socket.connect', 'socket.sendto', 'socket.getaddrinfo'):
        raise RuntimeError('network prohibited in offline check')

sys.addaudithook(deny_network)
import zlib
from unittest.mock import Mock, patch

import yaml

ROOT = Path(__file__).resolve().parents[6]
STACKS = ROOT / 'aws-handler/stacks'


class Loader(yaml.SafeLoader):
    pass


def intrinsic(loader, name, node):
    if isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    elif isinstance(node, yaml.MappingNode):
        value = loader.construct_mapping(node, deep=True)
    else:
        value = loader.construct_scalar(node)
    return {name: value}


Loader.add_multi_constructor('!', intrinsic)


def evaluate(expr, inputs):
    if not isinstance(expr, dict):
        return expr
    name, args = next(iter(expr.items()))
    if name == 'Ref':
        return inputs[args]
    operands = [evaluate(a, inputs) for a in args]
    return {'Equals': lambda: operands[0] == operands[1], 'Not': lambda: not operands[0],
            'And': lambda: all(operands), 'Or': lambda: any(operands)}[name]()


def load_template(layout):
    return yaml.load((STACKS / (layout + '.yaml')).read_text(), Loader=Loader)


def provider_source(template):
    inline = template['Resources']['Provider']['Properties']['Code']['ZipFile']
    tree = ast.parse(inline)
    compressed = next(n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str))
    return zlib.decompress(base64.b64decode(compressed)).decode()


def read_template(layout, fields, optional):
    template = load_template(layout)
    rule = template['Rules']['CompleteNetwork']['Assertions'][0]['Assert']
    count = 0
    for mask in itertools.product((False, True), repeat=len(fields + optional)):
        inputs = {field: 'selected' if bit else '' for field, bit in zip(fields + optional, mask)}
        expected = not any(mask) or all(mask[:len(fields)])
        assert evaluate(rule, inputs) == expected, (layout, mask)
        if expected:
            assert evaluate(template['Conditions']['New'], inputs) == (not any(mask))
        count += 1
    assert {'Endpoint', 'ClusterId', 'Ingress'} <= template['Outputs'].keys()
    resources = template['Resources']
    for resource in resources.values():
        if resource['Type'] in {'AWS::EC2::VPC', 'AWS::EC2::Subnet', 'AWS::EC2::NatGateway',
                                'AWS::EC2::EIP', 'AWS::EC2::Route', 'AWS::EC2::RouteTable',
                                'AWS::EC2::SubnetRouteTableAssociation', 'AWS::EC2::InternetGateway',
                                'AWS::EC2::VPCGatewayAttachment'}:
            assert resource['Condition'] == 'New', resource['Type']
    source = provider_source(template)
    compile(source, 'provider', 'exec')
    bindings = {a.targets[0].id: a.value.value for a in ast.parse(source).body
                if isinstance(a, ast.Assign) and isinstance(a.targets[0], ast.Name)
                and isinstance(a.value, ast.Constant) and a.targets[0].id in ('NODE', 'PREPARE')}
    assert bindings['NODE'] == (STACKS / 'node.py').read_text().rstrip()
    compile(bindings['NODE'], 'node', 'exec')
    subprocess.run(['bash', '-n'], input=bindings['PREPARE'], text=True, check=True)
    assert 'BEGIN PUBLIC KEY' in bindings['PREPARE']
    print(f'{layout}: all {count} network input combinations; conditional owned network; outputs; bundled node and prepare verified')
    return source


def fixture(source):
    # The executed provider gets only fake local clients. Unsupported APIs fail immediately.
    ec2 = Mock(spec=['describe_subnets', 'describe_security_groups'])
    elb = Mock(spec=['describe_target_groups', 'describe_target_group_attributes',
                     'describe_load_balancers', 'get_paginator'])
    db = Mock(spec=['get_item'])
    db.get_item.return_value = {}
    clients = {'ec2': ec2, 'elbv2': elb, 'dynamodb': db,
               'ssm': Mock(spec=[]), 'secretsmanager': Mock(spec=[]), 'lambda': Mock(spec=[])}
    environment = {'AWS_REGION': 'us-east-1', 'TABLE': 'fixture',
                   'STACK': 'arn:aws:cloudformation:us-east-1:000000000000:stack/fixture/fixture-id'}
    module = {}
    def client(name, **kwargs):
        return clients[name]

    with patch.dict(os.environ, environment), patch('boto3.client', side_effect=client):
        exec(source, module)
    subnets = ['subnet-01', 'subnet-02', 'subnet-03']
    zones = ['us-east-1a', 'us-east-1b', 'us-east-1c']
    p = {'Vpc': 'vpc-01', 'Subnets': ','.join(subnets), 'ClusterGroup': 'sg-01',
         'ApiGroup': 'fixture-api', 'Https': 'fixture-https', 'WorkerGroups': 'sg-02'}
    rows = [dict(SubnetId=subnet, AvailabilityZone=zone, VpcId=p['Vpc'], State='available',
                 CidrBlock=f'10.10.{i}.0/24') for i, (subnet, zone) in enumerate(zip(subnets, zones))]
    ec2.describe_subnets.return_value = {'Subnets': rows}
    elb.describe_target_groups.return_value = {'TargetGroups': [dict(VpcId=p['Vpc'], TargetType='instance',
        Protocol='TCP', Port=443, HealthCheckProtocol='HTTP', HealthCheckPort='7401', HealthCheckPath='/ready',
        Matcher={'HttpCode': '200'}, LoadBalancerArns=['fixture-lb'])]}
    elb.describe_target_group_attributes.return_value = {'Attributes': [dict(Key=k, Value=v) for k, v in
        {'preserve_client_ip.enabled': 'true', 'proxy_protocol_v2.enabled': 'false',
         'deregistration_delay.timeout_seconds': '90'}.items()]}
    elb.describe_load_balancers.return_value = {'LoadBalancers': [dict(Type='network', VpcId=p['Vpc'],
        AvailabilityZones=[{'ZoneName': z} for z in zones], SecurityGroups=['sg-03'], LoadBalancerArn='fixture-lb',
        DNSName='fixture.invalid')]}
    elb.get_paginator.return_value.paginate.return_value = [{'Listeners': [dict(Protocol='TCP', Port=443,
        DefaultActions=[{'TargetGroupArn': 'fixture-https'}])]}]
    ec2.describe_security_groups.return_value = {'SecurityGroups': [dict(VpcId=p['Vpc'], IpPermissions=[
        dict(IpProtocol='tcp', FromPort=port, ToPort=port, UserIdGroupPairs=[{'GroupId': 'sg-03'}])
        for port in (443, 7401)])]}
    installer = module['Installer']({'ResourceProperties': p}, None)
    installer.network()
    assert installer.groups == ['sg-01', 'sg-02'] and installer.zones == zones and installer.subnets == subnets
    assert installer.ingress == [('fixture-https', 443)]
    ec2.describe_subnets.assert_called_once_with(SubnetIds=subnets)
    ec2.describe_security_groups.assert_called_once_with(GroupIds=['sg-02'])
    elb.describe_target_groups.assert_called_once_with(TargetGroupArns=['fixture-https'])
    elb.describe_target_group_attributes.assert_called_once_with(TargetGroupArn='fixture-https')
    elb.describe_load_balancers.assert_called_once_with(LoadBalancerArns=['fixture-lb'])
    elb.get_paginator.assert_called_once_with('describe_listeners')
    elb.get_paginator.return_value.paginate.assert_called_once_with(LoadBalancerArn='fixture-lb')
    print('resilient: bundled network preflight accepted selected private subnets, groups and existing target group')
    print(f'accepted subnet IDs {installer.subnets}; zones {installer.zones}; groups {installer.groups}; ingress {installer.ingress}')
    before = {name: list(mock.mock_calls) for name, mock in clients.items()}
    p['Subnets'] = ','.join(subnets[:2])
    try:
        installer.network()
    except module['Refused'] as error:
        assert str(error) == 'expected one subnet per distinct zone'
        print('negative control (missing subnet):', str(error))
    else:
        raise AssertionError('missing subnet accepted')
    assert before == {name: list(mock.mock_calls) for name, mock in clients.items()}
    print('negative control stopped before querying substitute network; local clients expose read APIs only')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--provider-only', action='store_true', help='run only the existing-network preflight fixture')
    if parser.parse_args().provider_only:
        import boto3

        source = provider_source(load_template('resilient'))
        print('embedded provider sha256', hashlib.sha256(source.encode()).hexdigest())
        print('boto3', boto3.__version__)
        fixture(source)
        return
    small = ['VpcId', 'PublicSubnet']
    resilient = ['VpcId', 'PrivateSubnets', 'WorkerGroups', 'IngressTargetGroup']
    before = {p: p.read_bytes() for p in STACKS.glob('*.yaml')}
    subprocess.run([sys.executable, str(STACKS / 'render.py')], check=True)
    assert all(p.read_bytes() == data for p, data in before.items()), 'templates differ from generator'
    print('render: byte-identical checked-in templates')
    read_template('small', small, [])
    fixture(read_template('resilient', resilient, ['HttpTargetGroup']))


if __name__ == '__main__':
    main()
