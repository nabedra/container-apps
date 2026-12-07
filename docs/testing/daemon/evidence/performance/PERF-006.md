# PERF-006 — Idle membership traffic per machine

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: SWIM has per-probe message bounds and authenticated UDP. TLS view/status and consensus share the 7400 TCP port. [swim/mod.rs](../../../../../daemon/src/swim/mod.rs)
- Verification: T2 records logical SWIM counts rather than real per-direction packet or TCP bytes. [Fault baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621397)
- Performance: ≤14 sent UDP/s, ≤8 KiB/s UDP, ≤32 KiB/s combined average; ≤2x all limits in each 10 s window.
- Outstanding: Five live machines 300 one-second firewall-counter samples (voters and former standbys classified), 250 ms period control.
