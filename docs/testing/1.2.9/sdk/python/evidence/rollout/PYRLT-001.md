# PYRLT-001 · PASS

2026-12-26. Two attempts, with the second limited to the failed unknown-zone control. No attempts remain.

## Product and machines

- Baseline 1.2.8 `b06e6d84a65c0142bea8dced1c2fa93c5f411f69` and candidate 1.2.9 `0448eedb2d728d3d9732e551eada8a4e1c5ec9e4`. The second attempt at `721a9390fa8be9cce2f6806b9a21cd3600547fce` changes only the check driver.
- GitHub-hosted Ubuntu runners, one live Docker controller for the unknown-zone control. The wheel declarations were captured at the SDK transport boundary and matching handler settings were parsed using each version's handler. The live daemon used the existing `integration-faults` feature to point at a simulated IMDS and EC2 service. No AWS resources were created.
- Wheel SHA-256, 1.2.8 `c54bd918cbee4d1ccfdf00d66adeacdaf31a92984835146ab62161a190d8cfd7`, 1.2.9 `aabc1de2f8e7124a7caee6fc17e3eca24b6213c7018065c7d9a69dc42a0389cb`. Both live attempts used the same fixture daemon SHA-256 `8cfefbc9e6aca5a05a6c1ab10de509440f4fe39d89f1a1413b4d1c85eb2e9129`.

## Observations

| Frozen pass criterion | Observed |
| --- | --- |
| Build both packaged SDK versions | Two wheels built and installed in separate fresh environments, both SDK version identifiers asserted. |
| Compare old MachineScale declarations and ordinary aws.Machines settings and fingerprints with new defaults, empty zones and private=False | The captured deploy bodies and parsed settings are equal across both versions for defaults and for a worker with two instance types, three subnets, a security group, an 80 GiB disk and spot mode. Matching fingerprints `6fd1ec7d6e3e17d7` (default), `ae0b2d9018087b9e` (configured). Explicit `private=False` and `zones=[]` produce the same configured body and fingerprint. |
| Verify three zones, private=True and 1.2.8 NAT pool declaration | The new POST body supplies `eu-west-1a`, `eu-west-1b`, `eu-west-1c`, and `NCA_AWS_PRIVATE=true` with no NAT setting. Its corresponding handler reads private mode as true. The full NAT worker plus pool deploy body and parsed settings match 1.2.8, NAT worker fingerprint `7e567110f0628141`. |
| Deploy or serialize the same pinned App with replace changing only scale and routes | Both versions serialize the same pinned `orders` image and unchanged declaration fields, with scale 1 and `dev.example.test` for small, scale 3 and `prod.example.test` for resilient. The original App remains equal to its initial serialized snapshot. |
| Negative control: reject private=True with nat=True and emit no deploy | SDK validation reports the conflicting private choices, zero additional POST requests. |
| Negative control: duplicate or unknown zones cannot produce verified zone coverage | Duplicate `eu-west-1a` rejected before transport, zero additional POST requests. For unknown `eu-west-1z` the real daemon receives a fixture EC2 DescribeSubnets response containing precisely the three available subnets in a single VPC, in zones a/b/c. Deploy fails with `AWS subnets must be available in one VPC and match the requested zones`; the previous worker bounds, declaration version, zones, spread and capacity status are equal before and after the rejection. No covered spread or verified capacity is produced. |

Attempt 1 passed all packaged SDK comparisons and both SDK-side negative controls. The unknown-zone daemon request failed because its persisted `metadata_url` was null, overriding the integration-fixture environment default. The fixture was corrected for attempt 2 by setting `metadata_url` in the disposable daemon's config. Attempt 2 ran only the unknown-zone control, which passed with one observed DescribeSubnets request. No product changed between the two attempts. All frozen pass criteria have now been observed.

## Evidence and rerun

- Attempt 1 [GitHub run](https://github.com/nabedra/container-apps/actions/runs/51954670204), [result lines](assets/PYRLT-001/attempt1.txt), [baseline declarations and settings](assets/PYRLT-001/old.json), [candidate declarations and settings](assets/PYRLT-001/new.json).
- Attempt 2 [GitHub run](https://github.com/nabedra/container-apps/actions/runs/51956998049), [result lines](assets/PYRLT-001/attempt2.txt), [EC2 fixture observation](assets/PYRLT-001/provider.txt).

The complete check on a prepared GitHub runner is:

```bash
bash docs/testing/1.2.9/sdk/python/helpers/PYRLT-001/run.sh "$RECORD_OUT"
```

The second attempt used the same command with `unknown` as the second argument, skipping the earlier successful comparisons. The check is [here](../../helpers/PYRLT-001/run.sh).
