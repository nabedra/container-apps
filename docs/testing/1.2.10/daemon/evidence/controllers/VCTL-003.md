# VCTL-003 · PASS

Tested `dcf44d8144db851e86f6ca31a6e0ef7ddb52d90f` with the offline development build.
SHA-256 `64e46a5e98614c1abd07932af29719c44853ec0edc000c6f8637fb38833432d8`.
WSL Ubuntu, Docker 29.1.3, five isolated systemd machines (two CPUs and 3 GiB apiece),
local BusyBox registry, no cloud services. Load was 1.31 at the timed start.
The [fixture correction](assets/VCTL-003/fixture.txt) preceded the single product run.

| Step | Current / target | Observation |
| --- | --- | --- |
| Set up A, join B | 1/1, 1/1 | 1.602 s and 1.462 s. A refused removal with “only voter” before any standby existed. B joined as an automatic worker. |
| Leave one invitation unused, fail E's boot | 1/1 each | A directory at the CA file path prevented E completing its boot. Its registered row stayed at `joining`. |
| Join C, block A → C TCP 7400 | 1/3 | Both learners appeared after 6.526 s. Over 15.006 s, 20 samples saw A alone voting and C's log empty. The firewall dropped 32 packets. |
| Restore replication | 3/3 | B had copied through 81 before the unblock. C reached 81 about 525 ms before A proposed growth with recorded point 76. All three votes were ready 1.654 s after unblock. |
| Join D and burst three deploys | 3/3 | D joined in 1.627 s as a worker. Three concurrent deploys reached Ready in 0.368–0.377 s. All three samples during the burst still showed A, B and C. |
| Leave D, then leader A | 3/3, 1/1 | 3.669 s and 16.884 s. B led, C remained a nonvoting controller. A label written through B read back as committed. |

B kept its machine and installation IDs, advertised and assigned addresses, address block,
pod `resident:0:44`, pod IP `100.64.1.2`, container, mount and file inode. The file written
before promotion still contained `retained`. All joins used the default invitation without a role.

At all 12 recorded stages, CLI `status` and `machines` matched the authenticated API on
counts, action, blocker, zones, constraints, roles and votes. With zero advertised zones
the three-voter group reported reduced zone protection. The stalled stage reported
`grow` and `standbys catching up`. Settled single-voter stages had no blocker.

During changes all 53 one-second GETs returned 200 and the expected body. The route
switched from A's probe (36) to B's resident app (17) before A left. Six separate
deploys at ten-second intervals reached Ready in 0.340–2.176 s, within 90 s.

[Events and timings](assets/VCTL-003/events.jsonl) · [Environment](assets/VCTL-003/environment.txt)

From the Linux clone with the three fixture images cached, run

```sh
export CARGO_TARGET_DIR="$HOME/.cache/nabedra-pr1-target" CARGO_PROFILE_DEV_DEBUG=0
cargo build --offline --locked --manifest-path daemon/Cargo.toml --bin nca
bash docs/testing/1.2.10/daemon/helpers/VCTL-003/run.sh "$CARGO_TARGET_DIR/debug/nca" /tmp/vctl003
```
