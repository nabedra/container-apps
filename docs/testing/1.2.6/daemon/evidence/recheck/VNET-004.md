# VNET-004: PASS, 2026-12-24

Machines reach each other on a host that confines the `wg` program.

Sentence (2) is observed for the first time: 1.2.6 is the first release that sets WireGuard up without the `wg`
program, and a cluster formed on machines that don't have it.

- Commit: `1245e1c4f` (`check/VPQ-001`). Its product files are those of `71880554a` (empty `git diff` over `daemon/src`,
  `daemon/Cargo.*` and `sdk/python/src`). Release before: 1.2.5 at `5deee38c`. Control: `8a44782f`.
- Machine: one AWS m7i.xlarge (Ubuntu 26.04.1, kernel 7.0.0-1021-aws, AppArmor profile `wg` enforced), 9 minutes. The
  machines of each cluster are containers with systemd and their own Docker.
- Scripts and expectations: `../../helpers/VNET-004/` (`EXPECTED.md` committed before the run).

| Sentence | Result | Observed |
|---|---|---|
| (1) Three machines form with the profile loaded, pods reach each other | PASS | `nca setup` and both `nca join` exit 0, profile in force in 3 of 3, 6 of 6 ordered pod pairs answered |
| (2) The same without the `wg` program | PASS | `wg` absent in 3 of 3 machines before and after (package purged from the image); setup and joins exit 0; 6 of 6 pairs answered |
| (3) `wg show` lists what the cluster holds | PASS | 26 of 26 comparisons equal with `wg`, 26 of 26 without it (there the host's `wg`, run in the machine's network namespace) |
| (4) An update keeps connections and handshakes | PASS | 1.2.5 to 1.2.6 by `nca update` in 16.7 s: the same process and socket, lines 1 to 350 with none missing, largest gap 0.29 s; all 6 latest handshakes unchanged; 141 readings in between with no peer missing, none zero or lower |
| (5) No private key in a log, error or event | PASS | Every private key the kernel was given, caught in the kernel: 15, 9 and 16 keys searched in 67, 61 and 61 files (the three parts); no lost tracer event, no hit |

## Negative control

`8a44782f`, the build before the key went through stdin, on the same machine with the profile reloaded: setup and joins
exit 0, 0 of 6 pod pairs answered; each daemon logged that `wg` could not configure the identity.

## Readings of this check

| Texts | Reading checked |
|---|---|
| Row: "GitHub-hosted Ubuntu 26.04 runners". 1.2.6 testing runs on AWS | The AWS test machine, Ubuntu 26.04 with the same AppArmor profile |
| Sentence (5) earlier took keys from `wg` processes; 1.2.6 runs none | Keys are taken where the kernel receives them, so from `wg` and from the daemon alike |

In the log of the part without `wg`, the kernel denials it lists are those of the control cluster that ran before it
(the same lines and times): the check reads from the first mark of that name. No sentence counts them.

## Attempts

1 of 2.

## Run again

`scripts/aws/check run VNET-004 --ref <branch with these scripts>`

Raw files: `assets/VNET-004/` (part results, pod pairs, `wg show` comparisons, the check's own lines).
