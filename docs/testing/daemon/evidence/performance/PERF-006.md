# PERF-006 — Idle membership traffic per machine

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: SWIM has per-probe message bounds and authenticated UDP. TLS view/status and consensus share the 7400 TCP port. [swim/mod.rs](../../../../../daemon/src/swim/mod.rs)
- Verification: T2 records logical SWIM counts rather than real per-direction packet or TCP bytes. [Fault baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621397) Laptop follow-up: UDP/7400 packet counters rose in both directions on every voter during a 12 s window. The default/fast control, exact five-role fleet and official sampling window remain open. [Measured trace](../laptop-followup/assets/PERF-006-direct-2026-12-07T105343.861-0000.json)
- Performance: ≤14 sent UDP/s, ≤8 KiB/s UDP, ≤32 KiB/s combined average; ≤2x all limits in each 10 s window.
- Hosted diagnostics take one baseline plus 300 one-second nftables counter samples per machine and repeat with the documented daemon configuration set to 250 ms. Five stock machines have two standbys. Seven stock machines have two standbys and two plain members. Both shapes depart from part of the stated combined precondition. [Hosted measurements](https://github.com/nabedra/container-apps/actions/runs/47729180297)
- Outstanding: Five-machine plain-member roles, a 250 ms control that actually exceeds 14 packets/s, and a complete seven-node control fixture.
- Observed: Both stock topologies met every baseline bound for 300 one-second samples. At five nodes the maximum machine average was 1.957 sent packets/s, 419.9 sent UDP B/s and 15,719 combined B/s. The seven-node maxima were 1.960 packets/s, 420.6 UDP B/s and 15,856 combined B/s. The five-node 250 ms control reached only 7.580 packets/s average and 7.908 packets/s in its worst 10 s window, missing the required negative control. The seven-node fast control did not reach ten Ready fixture instances after reset. [Five nodes](https://github.com/nabedra/container-apps/actions/runs/47729180297/job/146334349862) · [Seven nodes](https://github.com/nabedra/container-apps/actions/runs/47729180297/job/146334349879)
