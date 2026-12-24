# VNET-004 on 1.2.6: what is expected, fixed before the first counted run

Record: `docs/testing/1.2.4/daemon/rubrics/network.csv`, VNET-004, now with its sentence (2).
`docs/testing/1.2.4/daemon/helpers/VNET-004/EXPECTED.md` and `final/EXPECTED.md` hold as written for
sentences (1), (3), (4), (5) and the control, with the changes below. The script is a copy of `final/run.sh`.

## Sentence by sentence

| | Observed | True when |
|---|---|---|
| (1) | Part `form`: the profile of `wg` in force in all 3 machines, `nca setup` and `nca join`, one pod on each machine, all 6 ordered pairs | 6 of 6 answer |
| (2) | Part `nowg`: the same on machines whose image has `wireguard-tools` removed (`command -v wg` fails in each, before and after), the profile loaded on the host | 6 of 6 answer |
| (3) | Parts `form` and `nowg`: peers, endpoints and address blocks of `wg show` against the state. On machines without `wg` it is the host's `wg`, run in the machine's network namespace: "beside the daemon" | All comparisons equal, in both parts |
| (4) | Part `update`: 3 machines on the release before update themselves to the product; a TCP connection between pods on m1 and m2; the 6 latest handshakes before, once a second, and after | As in the 1.2.4 check |
| (5) | All three parts. The private keys are every key the kernel was given for a WireGuard link while the tracer ran (`keys.bt`, at `wg_set_device`, so by `wg` or by netlink), each machine's `overlay.key` and the test release key; searched in journals, events, outputs and process arguments | No hit. Not observed unless the capture holds the overlay key of each machine, at least 3 settings of the probe's link and their keys, and lost no event |
| control | `8a44782f` on the same machine, profile reloaded | Fewer than 6 of 6 pairs answer |

The exit code is 0 only when (1) to (5) are PASS and the control failed.

## Readings

| Texts | Reading checked |
|---|---|
| Record: "GitHub-hosted Ubuntu 26.04 runners". 1.2.6 testing: everything runs on AWS | The test machine of `scripts/aws/check`, Ubuntu 26.04 with the same AppArmor profile |
| Sentence (4), "the release before" | 1.2.5 at `5deee38c` (`nca setup`, `nca join`); the fixture's ingress is m2 |
| Sentence (5), "No private key" and the earlier capture from `wg` processes | 1.2.6 runs no `wg`, so keys are taken from the kernel instead. The earlier check's "one captured key for every `wg set nca-wgprobe`" becomes "at least 3 keys set on `nca-wgprobe`" |

## Attempts

The counted run is one run of `aws.sh` on the commit that ships. Runs while 1.2.6 did not exist, and the smoke
run (`helpers/SMOKEVPQ-1`, which judges nothing), count for nothing.
