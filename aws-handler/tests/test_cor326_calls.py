"""COR-326, the call log: every EC2 call and every cluster API call the handler makes is recorded
(``Wire`` and the fake cluster) and compared with the table of allowed calls per event, with zero
calls outside it. And the guarantee that no test of this suite can reach a real AWS endpoint.

The table is the record's calls plus the look-ups the IAM policy files allow (``Expect`` rows in
the other ``test_cor326_*.py`` files, ``ALLOWED_AWS`` and ``ALLOWED_CLUSTER`` in ``cor326_support``).
Every handler run of the COR-326 files goes through ``Cor326Case.handle()``, which compares the run's
merged log with its row; this file holds the controls of that comparison. ``COR326_CALL_LOG=<file>``
makes every run append its call log to ``<file>`` (one JSON line per run), for the evidence.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import unittest

import boto3
from botocore.exceptions import ClientError

from .harness import AWS_KEY_ID, AWS_SECRET, REGION, FakeApi, moto_url

from support import call  # noqa: E402
from nabedra_container_apps import Cluster, errors  # noqa: E402

from .cor326_support import (  # noqa: E402
    ALLOWED_AWS, ALLOWED_CLUSTER, Cor326Case, Expect, Wire, capacity_event_data, check_calls, cluster_calls,
)

INVITE, CONFIRM = "POST /v3/machines:invite", "POST /v3/tokens/{id}:confirm"
LAUNCH = Expect(writes=["RunInstances"], cluster=[INVITE, CONFIRM],
                reads={"DescribeInstances", "DescribeInstanceTypes", "DescribeSubnets", "DescribeImages",
                       "DescribeLaunchTemplateVersions"})

PROBE = r"""
import json, socket
import boto3

out = {}
tries = {
    "connect to a public address": lambda: socket.create_connection(("192.0.2.1", 443), timeout=1),
    "connect to the instance metadata service": lambda: socket.create_connection(("169.254.169.254", 80), timeout=1),
    "look up the real EC2 endpoint": lambda: socket.getaddrinfo("ec2.us-east-1.amazonaws.com", 443),
}
for name, attempt in tries.items():
    try:
        attempt()
        out[name] = "REACHED"
    except OSError as error:
        out[name] = "blocked" if "test network guard" in str(error) else "other: " + str(error)
out["ec2 endpoint"] = boto3.client("ec2").meta.endpoint_url
out["efs endpoint"] = boto3.client("efs").meta.endpoint_url
print(json.dumps(out))
"""


class CallTable(Cor326Case):
    def setUp(self) -> None:
        super().setUp()
        zones = self.network()
        self.config = {"NCA_AWS_TYPES": "t3.large,m6i.xlarge", "NCA_AWS_SUBNETS": ",".join(zones.values()),
                       "NCA_AWS_LAUNCH_TEMPLATE": self.launch_template(), "NCA_AWS_SECURITY_GROUPS": self.security_group()}

    def launch(self) -> list:
        data = capacity_event_data(requested={"cpu": 3.0, "memory": "4Gi", "disk": "1Gi"})
        result = self.handle(self.event("capacity.needed", data, event_id=900), LAUNCH, label="a launch", **self.config)
        self.assertExit(result)
        return self.merged()

    def injected_aws(self, call_it) -> list:  # type: ignore[no-untyped-def]
        """One extra AWS call, made through another wire (so this test's own log stays clean)."""
        extra = Wire(moto_url())
        self.addCleanup(extra.stop)
        client = boto3.client("ec2", region_name=REGION, endpoint_url=extra.url,
                              aws_access_key_id=AWS_KEY_ID, aws_secret_access_key=AWS_SECRET)
        try:
            call_it(client)
        except ClientError:
            pass
        return extra.entries

    def test_the_comparison_fails_when_one_call_outside_the_table_is_added(self) -> None:
        base = self.launch()
        check_calls(self, base, LAUNCH)  # control: the real log equals its row
        by_time = lambda calls: sorted(calls, key=lambda c: c.at)  # noqa: E731

        # an EC2 call that is in no row and not in the policy files
        extra = self.injected_aws(lambda ec2: ec2.describe_regions())
        self.assertEqual([c.name for c in extra], ["DescribeRegions"])
        self.assertNotIn("DescribeRegions", ALLOWED_AWS)
        with self.assertRaisesRegex(AssertionError, "outside the table"):
            check_calls(self, by_time(base + extra), LAUNCH)

        # an EC2 call that is in the policy but not in this event's row
        extra = self.injected_aws(lambda ec2: ec2.terminate_instances(InstanceIds=["i-0123456789abcdef0"]))
        self.assertEqual([c.name for c in extra], ["TerminateInstances"])
        with self.assertRaises(AssertionError):
            check_calls(self, by_time(base + extra), LAUNCH)

        # one cluster API call more
        other = FakeApi()
        self.addCleanup(other.stop)
        with Cluster(other.fake.endpoint, api_key=other.fake.api_key.text) as cluster:
            try:
                call(cluster, "GET", "/v3/apps")
            except errors.ContainerAppsError:
                pass  # the fake knows no such route; the request is recorded all the same
        extra = [c for c in cluster_calls(other.fake) if c.name != "GET /v3/info"]
        self.assertEqual([c.name for c in extra], ["GET /v3/apps"])
        self.assertNotIn("GET /v3/apps", ALLOWED_CLUSTER)
        with self.assertRaises(AssertionError):
            check_calls(self, by_time(base + extra), LAUNCH)

    def test_the_comparison_fails_when_a_call_of_the_row_is_missing_or_repeated_or_out_of_order(self) -> None:
        base = self.launch()
        # missing: no RunInstances; no invite
        with self.assertRaises(AssertionError):
            check_calls(self, [c for c in base if c.name != "RunInstances"], LAUNCH)
        with self.assertRaises(AssertionError):
            check_calls(self, [c for c in base if c.name != INVITE], LAUNCH)
        # repeated: RunInstances twice
        again = next(c for c in base if c.name == "RunInstances")
        with self.assertRaises(AssertionError):
            check_calls(self, sorted([*base, again], key=lambda c: c.at), LAUNCH)
        # out of order: confirm before invite
        invite, confirm = (next(c for c in base if c.name == n) for n in (INVITE, CONFIRM))
        swapped = [type(c)(**{**c.__dict__, "at": confirm.at if c is invite else invite.at if c is confirm else c.at})
                   for c in base]
        with self.assertRaises(AssertionError):
            check_calls(self, sorted(swapped, key=lambda c: c.at), LAUNCH)

    def test_a_request_not_signed_by_the_suites_fake_key_is_refused_and_recorded(self) -> None:
        stranger = boto3.client("ec2", region_name=REGION, endpoint_url=self.aws.url,
                                aws_access_key_id="AKIAOTHERKEY0000000X", aws_secret_access_key="x" * 40)
        with self.assertRaises(ClientError) as raised:
            stranger.describe_regions()
        self.assertEqual(raised.exception.response["Error"]["Code"], "AuthFailure")
        self.assertEqual(len(self.aws.violations), 1)
        # the control is done: the refused request is not the handler's, so the clean-up check must not see it
        self.aws.violations.clear()
        self.aws.entries.clear()


class NoRealEndpoint(Cor326Case):
    """How the suite guarantees that no test reaches a real AWS endpoint."""

    def test_the_harness_refuses_to_start_the_handler_against_anything_but_the_local_fake(self) -> None:
        for env in ({"AWS_ENDPOINT_URL": "https://ec2.us-east-1.amazonaws.com"},
                    {"AWS_ENDPOINT_URL": "http://169.254.169.254"},
                    {"AWS_ACCESS_KEY_ID": "AKIAREALLOOKINGKEY00"},
                    {"AWS_SECRET_ACCESS_KEY": "something-else"}):
            with self.subTest(env), self.assertRaises(AssertionError):
                self.handler_env("{}", **env)
        # control: the suite's own environment is accepted
        self.assertTrue(self.handler_env("{}")["AWS_ENDPOINT_URL"].startswith("http://127.0.0.1:"))

    def test_the_test_process_and_the_handler_process_refuse_every_connection_that_is_not_loopback(self) -> None:
        for name, attempt in {
            "a public address": lambda: socket.create_connection(("192.0.2.1", 443), timeout=1),
            "the instance metadata service": lambda: socket.create_connection(("169.254.169.254", 80), timeout=1),
            "the real EC2 endpoint's name": lambda: socket.getaddrinfo("ec2.us-east-1.amazonaws.com", 443),
        }.items():
            with self.subTest(f"test process: {name}"), self.assertRaisesRegex(OSError, "test network guard"):
                attempt()
        # control: loopback still works (the fake endpoint)
        port = int(self.aws.url.rsplit(":", 1)[1])
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
        # the handler's own process: same guard through its PYTHONPATH, and its AWS clients are bound to the wire
        done = subprocess.run([sys.executable, "-c", PROBE], env=self.handler_env(""), capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        seen = json.loads(done.stdout)
        self.assertEqual({k: v for k, v in seen.items() if k not in ("ec2 endpoint", "efs endpoint")}, {
            "connect to a public address": "blocked", "connect to the instance metadata service": "blocked",
            "look up the real EC2 endpoint": "blocked"})
        self.assertEqual((seen["ec2 endpoint"], seen["efs endpoint"]), (self.aws.url, self.aws.url))



if __name__ == "__main__":
    unittest.main()
