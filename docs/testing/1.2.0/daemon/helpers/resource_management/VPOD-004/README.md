# VPOD-004 reproduction

Run from the checkout root in Linux or WSL with the locked Rust dependencies available offline. The runner also needs a C compiler and GNU `nm`.

```bash
export CARGO_TARGET_DIR=/home/dev/.cache/nca120-cargo
helper=docs/testing/1.2.0/daemon/helpers/resource_management/VPOD-004
assets=docs/testing/1.2.0/daemon/evidence/resource_management/assets/VPOD-004
mkdir -p "$assets"
set -o pipefail
bash "$helper/run.sh" autoscaling 2>&1 | tee "$assets/autoscaling.log"
bash "$helper/run.sh" metering 2>&1 | tee "$assets/metering.log"
bash "$helper/control.sh" 2>&1 | tee "$assets/cap-control.log"
```

Three voting controllers run production Raft, SQLite, v3 HTTP, scheduler, autoscaler, worker reconciliation and usage collection. The shared support fixture supplies container behavior and per-pod statistics on loopback. A test-process clock provides controlled UTC, and the metering test also steps the elapsed-time reads in the worker recorder. The runner scopes those reads by symbol ranges from the test binary, and the metering test aborts if one of the listed functions is not in it. Raft elections, Tokio timers and fixture I/O use real monotonic time. The integration uses a 2 s autoscale evaluation interval and a 1 s metering settle interval.

Seeds 0 through 19 initialize the existing deterministic generator with seed plus 821. The test records the generated minimum, maximum, target and sample for each app. Its integer oracle divides the total sample by the target with ceiling and clamps the result. A zero sample exercises the lower bound. The decision at the cooldown boundary has a deadline of two evaluation intervals.

The metering test opens one app allocation and one manual job allocation while actual counters are zero, holds readiness and job startup for the first 15 s, and supplies 400 millicores and 384 MiB for six 15 s intervals. It sets actual usage to zero before requesting stop and cancel. A held stop preserves both placements at 115 s. At 120 s the first closed worker checkpoints and the reserved cost are taken from the production commit and API paths.

The cap control changes the booked usage rate in a temporary source copy, using the fixture's declared 2-core and 1-GiB caps, and runs the metering test. The test process and the build target both belong to the temporary copy. Its failed behavioral assertion is the expected control outcome. It changed the autoscale denominator too until 1.2.11, where [scaling became relative to the cap](../../../../../1.2.11/README.md).

- [Integration fixture](../../../../../../../daemon/tests/v3_scale_meter.rs)
