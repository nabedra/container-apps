#!/usr/bin/env python3
"""Build standalone CloudFormation files. No packaging bucket or macros required."""
import base64
import pathlib
import textwrap
import zlib

HERE = pathlib.Path(__file__).resolve().parent
OWNER = "!Select [2, !Split ['/', !Ref 'AWS::StackId']]"
JOIN_SECRET = """!Sub
                  - 'arn:${AWS::Partition}:secretsmanager:${AWS::Region}:${AWS::AccountId}:secret:nca/${Owner}/join/*'
                  - Owner: @OWNER@"""


def read(file):
    return (HERE / file).read_text(encoding="utf-8").rstrip()


def fragment(name, **values):
    body = read(name + ".yml.in")
    for key, value in values.items():
        body = body.replace("@" + key + "@", value)
    return body


def bundle():
    public = read("../../daemon/release-keys/release-2026-12.pub.pem")
    prepare = read("prepare.sh").replace("@RELEASE_PUBLIC_KEY@", public)
    node = read("node.py")
    source = read("lifecycle.py").replace('"@NODE@"', repr(node)).replace('"@PREPARE@"', repr(prepare))
    data = base64.b64encode(zlib.compress(source.encode(), 9)).decode()
    return textwrap.indent("\n".join(textwrap.wrap(data, 160)), " " * 10)


def profile(controller, resilient):
    access = []
    if controller:
        access.append("""              - Effect: Allow
                Action: 'secretsmanager:PutSecretValue'
                Resource: !Ref Admin""")
    if resilient:
        access.append("""              - Effect: Allow
                Action: 'secretsmanager:GetSecretValue'
                Resource: @JOIN_SECRET@
                Condition:
                  StringEquals:
                    'aws:ResourceTag/For': '${ec2:SourceInstanceARN}'""")
        if controller:
            access.append("""              - Effect: Allow
                Action: 'secretsmanager:PutSecretValue'
                Resource: @JOIN_SECRET@""")
            access.append(fragment("scaler"))
    return fragment("roles", ROLE="Controller" if controller else "Worker", MACHINE_ACCESS="\n".join(access))


def network(resilient):
    zones = []
    for i, zone in enumerate("ABC" if resilient else "A"):
        zones.append(f"""  Public{zone}:
    Type: AWS::EC2::Subnet
    Condition: New
    Properties: {{VpcId: !Ref Network, CidrBlock: 10.74.{i}.0/24, AvailabilityZone: !Select [{i}, !GetAZs '']}}
  PublicLink{zone}:
    Type: AWS::EC2::SubnetRouteTableAssociation
    Condition: New
    Properties: {{RouteTableId: !Ref PublicTable, SubnetId: !Ref Public{zone}}}""")
        if resilient:
            zones.append(fragment("private", Z=zone, BLOCK=str((i + 1) * 64)))
    return "\n".join(zones)


def subnet_arns(resilient):
    rows = []
    for i, zone in enumerate("ABC" if resilient else "A"):
        subnet = (f"!If [New, !Ref Private{zone}, !Select [{i}, !Split [',', !Ref PrivateSubnets]]]"
                  if resilient else "!If [New, !Ref PublicA, !Ref PublicSubnet]")
        rows.append("""                  - !Sub
                    - 'arn:${AWS::Partition}:ec2:${AWS::Region}:*:subnet/${Subnet}'
                    - Subnet: """ + subnet)
    return "\n".join(rows)


def firewall(resilient):
    if not resilient:
        return """      SecurityGroupIngress:
        - {IpProtocol: tcp, FromPort: 80, ToPort: 80, CidrIp: 0.0.0.0/0}
        - {IpProtocol: tcp, FromPort: 443, ToPort: 443, CidrIp: 0.0.0.0/0}
        - {IpProtocol: tcp, FromPort: 7400, ToPort: 7400, SourceSecurityGroupId: !Ref AdminClients}"""
    rules = [fragment("balancers"), fragment("ingress", KIND="Https", PORT="443"),
             fragment("ingress", KIND="Http", PORT="80")]
    for name, proto, port, src in [
        ("AllowApi", "tcp", 7400, "ApiSource"),
        ("ClusterTcp", "tcp", 7400, "ClusterGroup"),
        ("ClusterUdp", "udp", 7400, "ClusterGroup"),
        ("WireGuard", "udp", 51820, "ClusterGroup"),
    ]:
        rules.append(f"""  {name}:
    Type: AWS::EC2::SecurityGroupIngress
    Properties: {{GroupId: !Ref ClusterGroup, IpProtocol: {proto}, FromPort: {port}, ToPort: {port}, SourceSecurityGroupId: !Ref {src}}}""")
        if src == "ClusterGroup":
            rules.append(f"""  {name}Out:
    Type: AWS::EC2::SecurityGroupEgress
    Properties: {{GroupId: !Ref ClusterGroup, IpProtocol: {proto}, FromPort: {port}, ToPort: {port}, DestinationSecurityGroupId: !Ref ClusterGroup}}""")
    return "\n".join(rules)


PARAMETERS = """  PrivateSubnets: {Type: String, Default: '', AllowedPattern: '(|subnet-[0-9a-f]+(,subnet-[0-9a-f]+){2})'}
  WorkerGroups: {Type: String, Default: '', AllowedPattern: '(|sg-[0-9a-f]+(,sg-[0-9a-f]+)*)'}
  IngressTargetGroup: {Type: String, Default: '', AllowedPattern: '(|arn:aws[a-z-]*:elasticloadbalancing:[a-z0-9-]+:[0-9]{12}:targetgroup/[a-zA-Z0-9-]+/[0-9a-f]+)'}
  HttpTargetGroup: {Type: String, Default: '', AllowedPattern: '(|arn:aws[a-z-]*:elasticloadbalancing:[a-z0-9-]+:[0-9]{12}:targetgroup/[a-zA-Z0-9-]+/[0-9a-f]+)'}
  WorkerMax: {Type: Number, MinValue: 3, Default: 30}
  Replace:
    Type: String
    Default: ''
    AllowedPattern: '(|[cw][ABC]-[a-zA-Z0-9]{1,48})'
    Description: Change to a fresh operation ID for one controller (cA) or ingress worker (wA), e.g. wB-2"""

CLUSTER = """      Subnets: !If [New, !Join [',', [!Ref PrivateA, !Ref PrivateB, !Ref PrivateC]], !Ref PrivateSubnets]
      WorkerGroups: !Ref WorkerGroups
      ControllerOutbound: !Ref ControllerOutbound
      AppGroup: !If [New, !Ref AppGroup, '']
      Api: !GetAtt Api.DNSName
      ApiGroup: !Ref ApiTargets
      Https: !If [New, !Ref HttpsTargets, !Ref IngressTargetGroup]
      Http: !If [New, !Ref HttpTargets, !Ref HttpTargetGroup]
      FrontReady: !If [New, !Join [',', [!Ref HttpsListener, !Ref HttpListener]], '']
      NetworkReady: !If [New, !Join [',', [!Ref PrivateLinkA, !Ref PrivateLinkB, !Ref PrivateLinkC]], '']
      Worker: !Ref WorkerProfile
      Max: !Ref WorkerMax
      Replace: !Ref Replace"""

OUTPUTS = """  PrivateSubnets: {Value: !If [New, !Join [',', [!Ref PrivateA, !Ref PrivateB, !Ref PrivateC]], !Ref PrivateSubnets]}
  IngressTargetGroup: {Value: !If [New, !Ref HttpsTargets, !Ref IngressTargetGroup]}
  EgressAddresses:
    Condition: New
    Value: !Join [',', [!Ref AddressA, !Ref AddressB, !Ref AddressC]]"""


def render(resilient):
    layout = "Resilient" if resilient else "Small"
    required = ["VpcId", "PrivateSubnets", "WorkerGroups", "IngressTargetGroup"] if resilient else [
        "VpcId", "PublicSubnet"]
    inputs = required + (["HttpTargetGroup"] if resilient else [])
    roles = [profile(True, resilient)]
    if resilient:
        roles.append(profile(False, True))
    text = fragment(
        "base", LAYOUT=layout,
        PARAMETERS=PARAMETERS if resilient else
        "  PublicSubnet: {Type: String, Default: '', AllowedPattern: '(|subnet-[0-9a-f]+)'}",
        EMPTY="\n".join(f"              - !Equals [!Ref {p}, '']" for p in inputs),
        PRESENT="\n".join(f"              - !Not [!Equals [!Ref {p}, '']]" for p in required),
        CONDITIONS="  WithHttp: !Not [!Equals [!Ref HttpTargetGroup, '']]" if resilient else "",
        SUBNETS=network(resilient), SECURITY=firewall(resilient), ROLES="\n".join(roles),
        PASS="[!GetAtt ControllerRole.Arn, !GetAtt WorkerRole.Arn]" if resilient else "!GetAtt ControllerRole.Arn",
        PERMISSIONS=fragment("delegate") if resilient else "",
        SUBNET_ARNS=subnet_arns(resilient),
        PRIVATE_ONLY="                  BoolIfExists: {'ec2:AssociatePublicIpAddress': 'false'}" if resilient else "",
        CODE=bundle(), DEPENDS=("    DependsOn: [ApiListener, AllowApi, ClusterTcp, ClusterUdp, WireGuard, "
                                "ClusterTcpOut, ClusterUdpOut, WireGuardOut]") if resilient else "",
        CLUSTER=CLUSTER if resilient else """      Subnets: !If [New, !Ref PublicA, !Ref PublicSubnet]
      NetworkReady: !If [New, !Join [',', [!Ref PublicRoute, !Ref PublicLinkA]], '']""",
        OUTPUTS=OUTPUTS if resilient else "", JOIN_SECRET=JOIN_SECRET, OWNER=OWNER,
    ).rstrip() + "\n"
    data = text.encode("utf-8")
    print(layout, len(data), "bytes")
    if len(data) > 51200:
        raise SystemExit("template exceeds CloudFormation direct deployment size")
    (HERE / (layout.lower() + ".yaml")).write_bytes(data)


if __name__ == "__main__":
    render(False)
    render(True)
