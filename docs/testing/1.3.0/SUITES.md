# 1.3.0 compatibility suites

**All 23 tests passed on the final product commit `18ad54a4c` in
[one GitHub run](https://github.com/nabedra/container-apps/actions/runs/52688529160).**
Cargo reported zero failed, ignored or filtered tests across the eight selected suites.
They had passed with the same counts on [an earlier build](#the-earlier-run). These results cover the selected daemon
integration tests only. They leave the product rubric verdicts unchanged.

| Suite | Passed | What it checked |
| --- | ---: | --- |
| `admin_cert_sans` | 1 | Setup rejects invalid names for the admin certificate |
| `lifecycle_event_scope` | 1 | Local event numbering survives a failed start and log trimming |
| `peer_view_source` | 2 | Members receive their own routes and consistent private data |
| `review_cpu_admission` | 2 | CPU charges survive replay and the planner reserves the last millicore once |
| `v3_certificates` | 6 | Formats, invalid input, selection, renewal, removal, access and expiry |
| `v3_machine_scale` | 3 | Worker limits, responder rules and removal of the earlier autoscaling interface |
| `v3_placement` | 2 | Placement across 20 seeds and the location of volumes |
| `v3_private_image` | 6 | Private pulls, credential rotation, access restrictions and secret handling |

Two more suites passed on the same commit in a
[second run](https://github.com/nabedra/container-apps/actions/runs/52690557099):

| Suite | Passed | What it checked |
| --- | ---: | --- |
| `v3_wake` | 4 | Sleep rules, wake commands, validation and an ingress machine that falls silent |
| `v3_run_failover` | 2 | Scheduled runs across a change of leader, with the clock shim of its 1.2.0 record |

The suites run in process. Private image tests use local substitutes for the registry
authorization and instance metadata services. No Docker cluster or AWS account was needed.
The [quota](daemon/evidence/quota/VQUO-001.md) and [usage records](daemon/evidence/usage_webhook/VUSE-001.md)
tests had already run on 1.3.0 and were excluded. The longer usage delivery suite was
left out to keep the build and tests within the 45-minute check window.

## The run on the final commit

On 30 December 2026 UTC, workflow `record.yml` at `6fe102876` checked out
`18ad54a4c7f9b506beed43abecf568f2f8ca9390` with no patch, on an Ubuntu 26.04 runner with
Rust 1.94.1. The test executables were optimized builds. Their hashes were not kept.
The command is the `cargo test` line below. The second run added
`--test v3_wake`, and `--test v3_run_failover -- --ignored --test-threads=1` with the shim preloaded.

## The earlier run

[Job 162895361431](https://github.com/nabedra/container-apps/actions/runs/52638864160/job/162895361431)
ran on 29–30 December 2026 UTC. Workflow `record.yml` at
`7ab6aec8a601c20e392878900278a414b8cfb5d9` checked out product commit
`ea49634255b5835aa5b65d3fcb19ac99cecf185a` with no patch.
The Ubuntu 24.04.5 runner had 4 CPUs, 15,983 MiB RAM and 80 GiB free before
the test build. Rust 1.94.1 built the release binary in 7 min 43 s and the
optimized test executables in 8 min 35 s. The test executables ran the checks.

```bash
cd daemon
export CARGO_INCREMENTAL=0
cargo build --release --locked
export CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0
cargo test --locked --features integration-faults --no-fail-fast \
  --test admin_cert_sans --test lifecycle_event_scope --test peer_view_source \
  --test review_cpu_admission --test v3_certificates --test v3_machine_scale \
  --test v3_placement --test v3_private_image
```

## SHA-256 of the executables of the earlier run

```text
0b305f435f16c7e5d3b9704b8d30d19917f32d0a0e458a35e69f01209896781f  nca (release)
aa81bca95abd65c16c9f4e0657c85509851f477c3ce9a107baf2770b7f07ee2b  admin_cert_sans
ca52be854414d06d52a197b8393997715068160fc77bb111df7b57fd73d81507  lifecycle_event_scope
5bd85538c0072765da40fa555d4588011e31f1630a594a7e3a9d8c427437a420  peer_view_source
083893104bc498e37ec5098f1cda6a946c9ba356774c735e9b8822c8ce0eddb9  review_cpu_admission
696ac7e9d33536ba5833d305899f9e40ebbcbcd35ef4e634c1a19b1b4e80d716  v3_certificates
43a91174081e7843ac76d923df24551e408e74043311e3c91b28e22ea0a18f6c  v3_machine_scale
769365e9777d8b3592d12edbbe9c4d4f2e30f3fbf40b1eaff520fa928eb2e27a  v3_placement
5194b3de73768b132daa520bcd81bd2ca1713366f35702bc0d5b904755026e4f  v3_private_image
```
