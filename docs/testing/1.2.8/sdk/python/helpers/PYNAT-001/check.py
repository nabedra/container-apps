#!/usr/bin/env python3
"""Check PYNAT-001 against the installed SDK wheel, with a pre-change comparison."""

import argparse
import copy
import json
from pathlib import Path
import subprocess
import sys

import nabedra_container_apps as nca
from nabedra_container_apps import Job, ValidationError, aws


PRIVATE = ["subnet-01abcde", "subnet-02abcde", "subnet-03abcde"]
PUBLIC = "subnet-04abcde"
CUSTOM = {
    "public_subnet": PUBLIC,
    "instance": "t3a.small",
    "min": 2,
    "max": 3,
    "autoscale": False,
    "target_mbps": 240,
    "image": "registry.example/nca/aws:nat-test",
    "id": "private-egress",
    "tags": {"team": "test"},
}


def require_equal(actual, expected, description):
    if actual != expected:
        raise AssertionError(f"{description}: {actual!r} != {expected!r}")


def round_trip(job):
    if not isinstance(job, Job):
        raise AssertionError(f"expected Job, got {type(job).__name__}")
    data = job.to_dict()
    rebuilt = Job.from_dict(json.loads(json.dumps(data)))
    require_equal(rebuilt, job, "round trip Job")
    require_equal(rebuilt.to_dict(), data, "round trip wire form")
    return data


def pool(job, *, image, id, settings):
    data = round_trip(job)
    require_equal(data["id"], id, "pool ID")
    require_equal(data["image"], image, "pool image")
    require_equal(data["command"], ["nca-aws", "nat"], "pool command")
    require_equal(data["on"], ["nat.reconcile"], "pool trigger")
    require_equal(data["infrastructure"], True, "infrastructure privilege")
    require_equal(data["aws_role"], True, "controller role")
    require_equal(data["env"], {f"NCA_AWS_{k}": v for k, v in settings.items()}, "pool settings")
    print(json.dumps(data, sort_keys=True))
    return data


def minimal():
    pool(
        aws.Nat(PRIVATE[:1]), image={"builtin": "aws"}, id="aws-nat",
        settings={"PRIVATE_SUBNETS": PRIVATE[0], "INSTANCE": "t3a.micro", "MIN": "1", "MAX": "1",
                  "AUTOSCALE": "true", "TARGET_MBPS": "100", "REMOVE": "false"},
    )


def customized():
    pool(
        aws.Nat(PRIVATE, **CUSTOM), image=CUSTOM["image"], id=CUSTOM["id"],
        settings={"PRIVATE_SUBNETS": ",".join(PRIVATE), "PUBLIC_SUBNET": PUBLIC, "INSTANCE": "t3a.small",
                  "MIN": "2", "MAX": "3", "AUTOSCALE": "false", "TARGET_MBPS": "240", "REMOVE": "false",
                  "TAGS": '{"team":"test"}'},
    )


def teardown():
    before = aws.Nat(PRIVATE, **CUSTOM).to_dict()
    expected = copy.deepcopy(before)
    expected["env"]["NCA_AWS_REMOVE"] = "true"
    after = round_trip(aws.Nat(PRIVATE, remove=True, **CUSTOM))
    require_equal(after, expected, "explicit teardown changes only REMOVE")
    print(json.dumps(after, sort_keys=True))


def workers():
    ordinary = round_trip(aws.Machines("m7i.large"))
    opt_in = round_trip(aws.Machines("m7i.large", nat=True))
    expected = copy.deepcopy(ordinary)
    expected["env"]["NCA_AWS_NAT"] = "true"
    require_equal(opt_in, expected, "private worker declaration opts in with NAT only")
    if "NCA_AWS_SUBNETS" in opt_in["env"]:
        raise AssertionError("private worker must select its subnet from the NAT pool")
    print("ordinary", json.dumps(ordinary, sort_keys=True))
    print("private", json.dumps(opt_in, sort_keys=True))


def ordinary_pair(baseline_source):
    pairs = [
        aws.Machines(["m7i.large", "m7i.2xlarge"], subnets=PRIVATE[:1], spot=True),
        aws.Volumes(type="gp3", iops=6000, throughput=250),
    ]
    observed = [round_trip(job) for job in pairs]
    result = subprocess.run(
        [sys.executable, "-I", "-c", """
import json
import sys
sys.path.insert(0, sys.argv[1])
from nabedra_container_apps import aws
print(json.dumps([
    aws.Machines(["m7i.large", "m7i.2xlarge"], subnets=[sys.argv[2]], spot=True).to_dict(),
    aws.Volumes(type="gp3", iops=6000, throughput=250).to_dict(),
]))
""", str(baseline_source.resolve()), PRIVATE[0]], check=True, capture_output=True, text=True,
    )
    baseline = json.loads(result.stdout)
    require_equal(observed, baseline, "ordinary Machines and Volumes wire forms equal predecessor")
    explicit = aws.Machines(["m7i.large", "m7i.2xlarge"], subnets=PRIVATE[:1], spot=True, nat=False).to_dict()
    require_equal(observed[0], explicit, "omitting nat equals explicit nat=False")
    print("predecessor", json.dumps(baseline, sort_keys=True))
    print("candidate", json.dumps(observed, sort_keys=True))


def rejected(call, field):
    try:
        call()
    except ValidationError as error:
        require_equal(error.status, None, "no HTTP status, local validation")
        require_equal(error.request_id, None, "no HTTP request, local validation")
        if not (error.path or "").startswith(field):
            raise AssertionError(f"expected error under {field!r}, got {error.path!r}") from error
        print(f"ValidationError path={error.path!r}: {error.message}")
    else:
        raise AssertionError(f"accepted invalid {field}")


def removed_privilege():
    data = aws.Nat(PRIVATE, **CUSTOM).to_dict()
    del data["infrastructure"]
    rejected(lambda: Job.from_dict(data), "on")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline-source", type=Path, required=True)
    args = parser.parse_args()
    if not (args.baseline_source / "nabedra_container_apps" / "aws.py").is_file():
        parser.error("--baseline-source must point to the predecessor SDK src directory")
    print(f"SDK {nca.__version__}; Python {sys.version.split()[0]}; installed wheel {Path(nca.__file__).is_relative_to(sys.prefix)}")
    if not Path(nca.__file__).is_relative_to(sys.prefix):
        raise AssertionError("SDK was not imported from the active virtual environment")
    scenarios = [
        ("minimal round trip / built-in image", minimal),
        ("customized round trip / explicit image", customized),
        ("explicit teardown", teardown),
        ("private worker selection", workers),
        ("ordinary helper pair / predecessor", lambda: ordinary_pair(args.baseline_source)),
        ("invalid zero minimum", lambda: rejected(lambda: aws.Nat(PRIVATE, min=0), "min")),
        ("invalid reversed bounds", lambda: rejected(lambda: aws.Nat(PRIVATE, min=2, max=1), "max")),
        ("invalid duplicate private subnet", lambda: rejected(lambda: aws.Nat([PRIVATE[0], PRIVATE[0]]), "private_subnets")),
        ("invalid subnet overlap", lambda: rejected(lambda: aws.Nat(PRIVATE, public_subnet=PRIVATE[0]), "public_subnet")),
        ("invalid instance type", lambda: rejected(lambda: aws.Nat(PRIVATE, instance="invalid"), "instance")),
        ("invalid non-boolean autoscale", lambda: rejected(lambda: aws.Nat(PRIVATE, autoscale="false"), "autoscale")),
        ("invalid maximum beyond subnet count", lambda: rejected(lambda: aws.Nat(PRIVATE, max=4), "max")),
        ("invalid zero traffic target", lambda: rejected(lambda: aws.Nat(PRIVATE, target_mbps=0), "target_mbps")),
        ("negative control / removed privilege", removed_privilege),
    ]
    passed = 0
    for name, run in scenarios:
        print(f"CASE {name}")
        try:
            run()
        except Exception as error:
            print(f"FAIL {name}: {type(error).__name__}: {error}")
        else:
            print(f"PASS {name}")
            passed += 1
    print(f"PYNAT-001: {passed}/{len(scenarios)} scenarios passed")
    return 0 if passed == len(scenarios) else 1


if __name__ == "__main__":
    sys.exit(main())
