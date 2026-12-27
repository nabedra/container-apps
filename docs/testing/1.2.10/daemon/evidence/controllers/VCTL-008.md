# VCTL-008 · PASS

All 24 deploys committed with the original three voters. Five replacements on a
separate cluster followed the expected order, including the two-zone warning.

Tested `5605827d7c9607baeb2795aa096f4023aebab52b` with the 1.2.10 development
binary built at `4c64ad672`, SHA-256
`037b43fba29886fd032efb5bf7fd10e621919975d67ced71240a69ce9fdd99fc`.
WSL Ubuntu, Docker 29.1.3, two CPUs and 3 GiB per systemd machine.
[Environment and local image](assets/VCTL-008/environment.txt).

## [Scale](assets/VCTL-008/scale.jsonl)

Three real voters ran the daemon. Each emulated idle worker enrolled with its own
invitation and certificate and posted a status report every second. Each report
acknowledged a sampled committed view through the real peer API. The leader
recorded receipts from every worker. At each size 12 changes to the same app
started five seconds apart, within 54 ms of schedule. Latency ends when the
deploy API returns the committed deployment ID. The 95th percentile uses nearest
rank, the slowest of 12. The initial one-minute host load was 1.84.

| Measurement | 3 workers | 30 workers |
| --- | ---: | ---: |
| Committed | 12/12 | 12/12 |
| Median / p95 (ms) | 37.683 / 53.467 | 46.121 / 59.405 |
| Reports acknowledged | 180/180 | 1,800/1,800 |
| Peak reports still pending at next tick | 0 | 0 |
| Maximum sampled follower lag (log entries) | 0 | 0 |
| Leader daemon mean CPU (cores) | 0.1098 | 0.1836 |
| WSL disk mean write latency (ms) | 4.2541 | 9.5042 |
| Leader Ethernet bytes in / out | 1,408,828 / 2,299,804 | 2,391,800 / 4,824,705 |
| Observed role changes | 0 | 0 |

No saturation observed at this rate. Disk latency rose most in relative terms.
It covers all writes on the WSL root device, so these measurements cannot isolate
the daemon's share. Once per second the check compared voter IDs, machine roles
and applied log positions on both followers against the leader. Shorter spikes
between samples can go unseen. Worker emulation excludes worker containers and gossip.

## [Placement](assets/VCTL-008/placement.jsonl)

Eight new Docker machines read simulated zone metadata. Machine numbers below
are fixture aliases. Voters m1 and m2 stayed in zones A and B. Draining the
third voter gave these results, each with three votes ready.

| Drained | Chosen | Observation |
| --- | --- | --- |
| m3 | m4 | The standby had copied through the leader's applied index 103. It beat m7 and m8 with the same zone C and spare resources despite its later ID. |
| m4 | m7 | Zone C beat m5's 1.75 free cores in A. In C, 1.5 free cores beat m6's 1.0, then ID 6 beat m8's ID 7 at equal CPU, memory and disk. |
| m7 | m8 | The remaining 1.5-core candidate in C won. |
| m8 | m6 | C still won over the larger m5 in A. |
| m6 | m5 | Only A and B remained eligible. Status reported two zones and `reduced zone protection`. |

Five additional emulated automatic candidates in C each offered 31.75 free
cores. All stayed workers before and after each choice. The CLI drained m40.
With all four state replicas stopped, the fixture set m41 to updating, m42 to
unreachable and m43's version to 1.2.11 in each copy. Worker m44 reserved its
entire disk at registration. All except m42 kept reporting to the leader.
These controls exercise selection given those states. They do not measure how
the cluster detects faults or performs an upgrade.

The outer WSL login shell returned 1 after the placement output was copied.
Its logout hook reproduced the same error on an explicit `exit 0` without a
cluster. The recorded choices and checks were complete, the copied output
matched the original and the Docker containers, volumes and network were gone.
Neither check was repeated.

## Repeat

From a private Linux clone with OpenSSL 3.5+, Docker and the cached images
`nca-live-machine:1`, `registry:2.8.3` and `busybox:stable`, run

```sh
export CARGO_TARGET_DIR="$HOME/.cache/nabedra-pr1-target" CARGO_PROFILE_DEV_DEBUG=0
cargo build --offline --locked --manifest-path daemon/Cargo.toml --bin nca
bash docs/testing/1.2.10/daemon/helpers/VCTL-008/run.sh "$CARGO_TARGET_DIR/debug/nca" /tmp/vctl008
```

The two parts also run separately with a final argument of `scale` or `placement`.
