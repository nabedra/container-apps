# VRLT-009 — Each single zone can fail and return

**BLOCKED** — read-only preflight, 2026-12-26. Product source `c4f73158385ee12067bfe86e0937749c72eb4a55`.
No product binary was built or executed and no binary hash exists for this run. One isolated WSL
Ubuntu checkout performed the source inspection. No AWS account or live machines were accessed.

The record requires real loss and restoration once per zone, including the 300-second HTTPS window,
deploy and disk negative control. The current authorized runner and its infrastructure template
cannot supply the required disposable fixture:

- `scripts/aws/check` starts peer and main instances using the very same selected subnet. Its
  helper role explicitly rejects multiple runner machines. This is a prerequisite issue and no
  placement check was repeated.
- `scripts/aws/setup.yaml` defines three public subnets sharing one internet-gateway route table.
  The stack supplies neither private zone-local NAT gateways nor an NLB. Its listed tester,
  controller and worker permissions do not authorize creating them or isolating and restoring a
  zone through network ACL, route or equivalent network controls. A host shutdown alone would
  leave the zone's network paths untested.
- Runner accounting reserves the runner and bounded workers; cleanup inventories machines, disks
  and EFS access points. It does not account for or remove the extra billable network resources.
  The [frozen scope](../../../README.md) and runner policy therefore preclude provisioning or
  fault injection outside this fixture.

The exact source hashes, resource types, IAM strings (including condition keys), line excerpts and
cost/cleanup paths are in [preflight.txt](assets/VRLT-009/preflight.txt). Reproduce the offline
preflight with the following command:

```sh
python3 docs/testing/1.2.9/daemon/helpers/VRLT-009/preflight.py
```

| Isolation | Requests sampled / required | Deploy, outbound, quorum, spread and recovery | Disk negative control |
| --- | --- | --- | --- |
| A | 0 / 3,000 | unobserved | unobserved |
| B | 0 / 3,000 | unobserved | unobserved |
| C | 0 / 3,000 | unobserved | unobserved |

Zero out of three live drills completed. No product behavior was observed. The next check requires
an approved, independently isolated three-zone fixture with bounded lifetime, network budget and
cleanup plus actual cut/restore permissions. Use the [per-zone collection checklist and sampler](../../helpers/VRLT-009/README.md)
to record the frozen counts and each negative control. The source inspection is not an outage test.
