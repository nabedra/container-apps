# Controlled app activation acceptance

Run on Linux with Cargo and a C compiler from the repository root.

```bash
export CARGO_TARGET_DIR="${HOME}/.cache/nca120-cargo"
bash docs/testing/1.2.0/daemon/helpers/lifecycle/run-clock.sh
bash docs/testing/1.2.0/daemon/helpers/lifecycle/run-clock-controls.sh
```

The runner starts three enrolled voting controllers over loopback, with separate SQLite state and Raft logs in temporary directories. The test binary runs the candidate's v3 routes, scheduler, autoscaler, machine reconciler, receipt processing, Raft elections and app expiry task. The host runtime is the repository's fake container engine. The TLS scope test goes through a controller's remote v3 route. Other requests use each controller's Unix socket.

The clock shim loads into the integration test process and controls UTC milliseconds through `clock_gettime(CLOCK_REALTIME)`. Monotonic time continues to drive the real leader and worker loops. The expiry task runs every second. The observations measure response latency against two real ticks after each exact UTC deadline step. The fixture has no dependency on Docker, the host UTC settings, or an external service.

VLIFE-001 holds placement with a required machine label, then holds two container create responses to stagger first execution. Image rollout advances UTC in eleven-second steps for the reconciler's healthy hold. A synthetic external demand metric drives the two scale-to-zero transitions.

VLIFE-002 runs 20 seeds, 0 through 19. Each seed varies the controller used for writes and the delivery delay, and executes both commit orders. The extension-first test delivers a serialized command for the original deadline through the leader's proposal method, the same Raft apply boundary as the expiry task. The timer-first test uses the live expiry task. The ordered commit trace includes applied commands and log positions. The API replies, pod histories and physical process starts are captured as JSON lines. The runner omits API keys and join tokens.

The control runner builds a temporary copy with two deliberate regressions. For `single-clock`, it sets `started_at` on deployment. For expiry, it removes the deadline equality guard. It requires the pending timestamp assertion and the stale deadline assertion to fail. The checkout and its product files stay intact.

Keep the raw Cargo output from each run and use `python3 docs/testing/1.2.0/daemon/helpers/lifecycle/extract-clock.py PATH_TO_LOG` to retain the baseline traces. Pass `--controls` to extract the two expected control failures.

- [Integration test](../../../../../../daemon/tests/v3_activation.rs)
- [VLIFE-001 observations](../../evidence/lifecycle/VLIFE-001.md)
- [VLIFE-002 observations](../../evidence/lifecycle/VLIFE-002.md)
