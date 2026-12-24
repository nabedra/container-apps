# Signed update under load

This is the forward leg of [VUPD-001](../../../../1.2.4/daemon/rubrics/self_update.csv).
A manual request started the update. The elected controller and the machines did the rest.
The test did not wait for daily discovery, force a bad download or crash the new binary.

## Setup

On 2026-12-24 the check ran on five disposable Docker machines in Ubuntu WSL.
Three controllers and two workers ran `6cf60e53558dfb696d79b3867cedaa0dafb395d3`
as 1.2.6. A local HTTPS source offered the same code as 1.2.7, signed for this test,
with 1.2.6 as the only accepted source. The optimized local binaries used 16 codegen
units with link-time optimization disabled. They have no release authority.

## Observations

All 15 assertions on the normal build passed. All five machines updated within
121.7 seconds. Controller restarts never overlapped. The original leader went last
among controllers, followed by the workers. The four application containers kept
their IDs and start times.

Over 152.8 seconds the route and direct pod clients each sent 3,056 requests.
All 6,112 returned HTTP 200. All 30 deploys succeeded and became ready. The slowest
deploy call took 29.6 ms and the slowest time to ready was 12.676 seconds.
Seven update events arrived in order. The CLI and SDK agreed on the idle cluster.
A repeated start changed nothing. A machine running the previous build could no
longer join.

## Negative control

The existing control patch lets two controllers update at once. The check recorded
a 175 ms overlap between their restarts and 22 status samples with both updating.
The single-controller and sequential rollout assertions both failed as expected.
In the normal build neither assertion failed and there were zero overlapping samples.

See the [measured values and binary hashes](assets/VFRESH-001/forward.txt) and
[local rerun instructions](../../helpers/VUPD-001/README.md). This is evidence for
the forward leg only. The retired upgrade from an earlier NCA release was excluded.
