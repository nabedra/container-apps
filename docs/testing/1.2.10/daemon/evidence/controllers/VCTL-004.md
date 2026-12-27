# VCTL-004 — Only a majority can replace a voter

**PASS** · 2026-12-27 UTC, attempt 1. Product `4c64ad672dce39abd0e96927d9e016423feb1530`,
binary SHA-256 `037b43fba29886fd032efb5bf7fd10e621919975d67ced71240a69ce9fdd99fc`.
WSL Ubuntu, Docker 29.1.3, four systemd machines with two CPUs and 3 GiB each. Load was 0.96
before enrollment. A local metadata server supplied four zone names. Docker served the workload
image from a private local registry. Real timers, network filters and unmodified daemons ran locally.

- Voters 1–3 occupied distinct zones. Machine 4 joined with a single-use automatic invitation as
  a worker. In 15.507 s, 78 UDP probes to leader 1 were dropped while its replication log
  advanced from 51 to 58. Isolating its zone for 30 s elected 3. No membership entry changed
  before recovery.
- During the second isolation, voters 2 and 3 committed a label. A direct write to 1 returned
  HTTP 503. All three still targeted three votes. Voter 1's log stayed at 74. The majority
  committed its loss at revision 144, then authorized 4 after 301.994 s.
- Inbound replication to 4 was blocked. It held no vote with log index 0 against 442 on
  the majority side. Pausing the leader and blocking its heartbeats handed leadership from
  3 to 2. Once unblocked, machine 4 copied through 457, including a new write, before it voted.
- After replication resumed, 282 samples tracked the loss through replacement at 301.245 s.
  Revision 441 named the prior group and the decision cited sustained loss of reachability
  and replication. Machine 1 was still isolated. Machines 2, 3 and 4 all recorded joint
  entry 748 for groups {1,2,3} and {2,3,4}, then a single final entry 749 for {2,3,4}.
  The matching copies cover two old votes and three new ones. Each machine also stored
  749 as the exclusion point for 1.
- After 30.471 s of healing all four machines agreed on membership and retained the majority
  write, with the refused write absent. Machine 1 remained an active controller without a vote.
  All three voters were then isolated from each other for 15 s. By 2.028 s each reported
  `wait` and `lost majority`. The cluster ID, voter IDs and target stayed unchanged, with
  zero membership edits. The single local replica on 2 served all 14 sampled requests.
- Through majority operations, 755 GETs at one per second returned HTTP 200 and the expected
  body. All 76 deployments of separate workloads at 10 s intervals reached Ready within
  28.719 s (limit 90 s).

[Environment](assets/VCTL-004/environment.txt) · [Observations](assets/VCTL-004/observations.jsonl)
· [Filtered reachability and decision journal](assets/VCTL-004/reachability.log).
The journal was read separately during the same run with `journalctl -u nca.service -o cat`.
The external WSL staging wrapper was reused for that read and reported an unmatched quote
after the check and cleanup. All 28 recorded observations passed. No VCTL-004 machine,
volume or network remained. No rerun.

Reproduce from a dedicated Linux clone with the local candidate and cached Docker images.

```sh
bash docs/testing/1.2.10/daemon/helpers/VCTL-004/run.sh /path/to/nca /tmp/vctl004-results
```
