# PYNAT-001 — PASS

The frozen record ran once on 2026-12-25 and exited 0 with 14/14 scenarios passing.

| Candidate | Value |
| --- | --- |
| SDK commit | `3f1526a63a911c21817ca8ef84285ede0b89d8a4` |
| Pre-change SDK commit | `7dacff7b9` |
| Packaged SDK | `nabedra_container_apps-1.2.8-py3-none-any.whl` |
| Wheel SHA-256 | `444016b8554dc95d9780ba8281ddbb030462a49b181dc961621d07218689376f` |
| Environment | Separate Ubuntu WSL checkout, Python 3.14.4, isolated virtual environment with offline-installed wheel. No cluster or AWS calls were needed. |

## Observations

| Frozen criterion | Observation |
| --- | --- |
| Minimal and customized pool round trip | Both returned a `Job`; encoding the declaration as JSON and reading it with `Job.from_dict` preserved the full object and its wire form. The minimal pool had built-in AWS image, one private subnet, default public subnet (omitted setting), `t3a.micro`, bounds 1..1, autoscaling true and target 100 Mbps. The customized pool preserved the explicit image, three private subnets in order, distinct public subnet, `t3a.small`, bounds 2..3, autoscaling false, target 240 Mbps, custom ID and tag. Both used `nca-aws nat`, `nat.reconcile` as sole event, and infrastructure and AWS-role privileges. |
| Explicit teardown | `remove=True` round-tripped as `NCA_AWS_REMOVE=true`. The full wire declaration otherwise matched the customized pool. |
| Private worker selection | `Machines("m7i.large", nat=True)` round-tripped with exactly one additional setting, `NCA_AWS_NAT=true`, and no explicit subnet setting, letting the handler select a private subnet. |
| Unchanged ordinary Machines and Volumes pair | Full wire declarations for ordinary Machines (two instance types, explicit subnet, spot) and Volumes (gp3, 6000 IOPS, 250 MiB/s throughput) matched declarations from the predecessor commit exactly. Explicit `nat=False` matched the ordinary Machines declaration too. |
| Invalid settings | All eight cases raised local `ValidationError` with no HTTP status or request ID: min=0 (`min`), min=2/max=1 (`max`), duplicate private subnet (`private_subnets[1]`), public/private overlap (`public_subnet`), invalid type (`instance`), string autoscale (`autoscale`), max beyond subnet count (`max`), zero target traffic (`target_mbps`). |
| Negative control | Deleting `infrastructure` from the customized serialized pool with its explicit image caused `Job.from_dict` to reject it with `ValidationError` at `on`, because `nat.reconcile` requires an infrastructure job. |

All pass criteria were observed locally. EC2 operations and network traffic are outside this SDK record and are covered by the daemon records in the same version.

Raw output: [check.txt](assets/PYNAT-001/check.txt).

The existing SDK integration suite also ran once against the candidate source (`NCA_MYPY` set to mypy 2.4.1): `python3 -m unittest discover -s sdk/python/tests -q` exited 0 after 132.299 seconds, with 363 tests and 5 skips. This includes the suite's strict mypy checks for Python 3.11 and 3.14 and the typed-caller controls. One background thread in the existing watch-close negative control emitted `TransportError: the client is closed` during teardown; unittest reported no failures or errors. The suite was not rerun. Raw output is in [sdk-suite.txt](assets/PYNAT-001/sdk-suite.txt).

## Repeat

From the Linux candidate checkout with the candidate wheel available, use an empty private work directory and the SDK predecessor revision:

```bash
mkdir -p "$PRIVATE_WORK/baseline"
git archive 7dacff7b9 sdk/python/src | tar -x -C "$PRIVATE_WORK/baseline"
python3 -m venv "$PRIVATE_WORK/venv"
"$PRIVATE_WORK/venv/bin/python" -m pip install --no-deps --no-index "$SDK_WHEEL"
"$PRIVATE_WORK/venv/bin/python" -I docs/testing/1.2.8/sdk/python/helpers/PYNAT-001/check.py \
    --baseline-source "$PRIVATE_WORK/baseline/sdk/python/src"
```
