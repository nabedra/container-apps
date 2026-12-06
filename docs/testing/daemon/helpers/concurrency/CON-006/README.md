# CON-006 acceptance checks

## Simulated cluster

From the repository root, run the integration test in the Linux test environment.

    cargo test --manifest-path daemon/Cargo.toml --locked --test con006_blueprint_cas -- --nocapture

Seeds 0 through 49 each run 1,000 rounds on three real Raft voters over loopback with the repository's Docker, network and proxy fakes. Four independent clusters run in parallel. Each seed runs 500 apply/apply rounds and 500 apply/rollback rounds. For each pair, the schedule exercises 100 rounds in each of five cases.

| Variant | Operation order |
| --- | --- |
| 0 | Concurrent revision-advancing requests with the same expected revision |
| 1 | Concurrent requests starting with a canonical-equal apply |
| 2 | Canonical-equal apply followed by a revision-advancing request at the original revision |
| 3 | Revision-advancing request followed by a now-stale apply of the original blueprint |
| 4 | Concurrent unconditional requests |

The seed chooses two distinct ingress nodes, the order in which the concurrent futures are polled and the serialized order of independent app entries. The checker reads the leader's committed Raft entries through its applied index, replays the revision and idempotency contract, and checks every reply, live blueprint and new history entry. Changing races require a single winner. Both valid orders of the no-op race are reachable through explicit schedules. Each seed also discards a committed response, replaces the leader, replays the original request through the remaining follower, rejects the same key with a different request hash and waits for all voters to catch up.

The focused test covers a canonical-equal apply that resets scale and prunes an omitted resource while preserving a retained volume. It then verifies that same-key replay leaves later scaling intact. An explicitly timestamped invocation of the ordinary replicated expiry command ages out the key without editing the database or changing host time. The old expected revision is then rejected and a still-valid request reconciles again.

## Live CLI

From the repository root, start with the dedicated preflight and then run the isolated live check.

    scripts/live/run.sh --con006-preflight

    NCA_BIN=/absolute/path/to/nca scripts/live/run.sh --con006

The harness provisions privileged containers nca-con006-m1, nca-con006-m2 and nca-con006-m3 on nca-con006-net at 172.31.251.0/24. Each machine has its own systemd, Docker engine and daemon. When NCA_BIN is unset, it builds the release binary. The check uses seed 6006 and 100 CLI rounds. Each round submits through two different machines, checks three voters, reads the committed blueprint and compares every revision and content marker with the expected history. It records the scenario, ingress machines, revisions and outcomes in target/live/con006/rounds.ndjson. The setup and CLI diagnostics are in target/live/con006/live.log.
