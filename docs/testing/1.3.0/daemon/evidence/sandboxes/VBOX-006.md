# VBOX-006

On 2026-12-30 every sentence and the control were observed in one run, the
missing searches included. The client program went on after the wake and in the
fork, and the secret was found nowhere in either.

[Passing run and hashes](assets/VBOX-006/complete.txt) ·
[Machine](assets/VBOX-006/complete-machine.txt) ·
[Reproduction](../../helpers/VBOX-006/README.md)

The product is `d3c858e34`, the helpers are `53b5846c6`. One EC2 m8i.2xlarge
with nested KVM (Ubuntu 26.04, Linux 7.0.0-1021-aws, systemd 259, Docker
29.1.3) built the programs and ran one controller with guests of 1 CPU, 1 GiB
RAM and 2 GiB disk. It cost $0.03 and nothing was left.

## The program goes on

| | Before | After the wake | In the fork |
| --- | --- | --- | --- |
| Boot ID | `f6d998f7…` | same | same |
| Client process and its in-memory identity | 663, `4c9a573d25db` | same | same |
| Client command | running | same ID, running | same ID, running |
| `restarted_at` | | empty | empty |

While asleep the sandbox's engine unit was inactive. The wake made the daemon
ask its engine for `vm.restore CopyOnWrite` and `vm.resume`, with no new boot
and no error. This is the restore that `b27530db2` repaired.

## Searches

Each cell gives matches of the secret, clear or in its Basic form, and matches
of a known random value put in the same place. The first has to be 0. The second
shows that the search can find something.

| Search | After use | After the wake | In the fork |
| --- | ---: | ---: | ---: |
| Files, about 12,540 and 395 MB | 0, 1 | 0, 1 | 0, 1 |
| Environment of a new command, 10 entries | 0, 1 | 0, 1 | 0, 1 |
| Environment of all 4 processes, 20 entries | 0, 1 | 0, 1 | 0, 1 |
| Memory of the client, 31.7 to 33.7 MB | 0, 1 | 0, 1 | 0, 1 |
| Memory of all 4 processes, 68 MB | 0, 3 | 0, 3 | 0, 3 |
| Logs of 3, 5 and 6 commands | 0, 1 | 0, 1 | 0, 1 |
| Returned data, about 1 KB | 0, 1 | 0, 1 | 0, 1 |

The host also searched the saved copy of the guest's whole memory during the
sleep, 1,073,741,824 bytes: 0 and 10. The process
searches read every readable region but the kernel's clock and vsyscall pages.

Control: the guest with the unrestricted Secret had one match in its nine
environment entries, four in the memory of its three processes and eleven in
its saved memory.

## Headers, trust and rejection

- The SDK rejected one app and one job with `only_for` at construction.
- Two independent guests each received a stand-in. Their proxy roots differed.
  Each accepted its own bundle in a TLS handshake and rejected its peer's.
- The client saw two masked copies of the echoed Bearer field, one in a header
  and one in the body, and no real value.

| Request to the isolated address 11.55.0.1 | Real header matches | Real body matches |
| --- | ---: | ---: |
| exact.test HTTPS Bearer echo | 1 | 0 |
| exact.test HTTPS Basic | 1 | 0 |
| exact.test HTTP | 0 | 0 |
| second.test HTTPS | 0 | 0 |
| exact.test HTTPS returning a 307 | 1 | 0 |
| Redirect followed to second.test HTTPS | 0 | 0 |

App runtime and ingress are integration doubles. The proxy, the Linux firewall
and the guests are real.

## Earlier attempts

- **2026-12-30, first run**, same product, helpers `5426bd917`.
  [Output](assets/VBOX-006/fork-stopped.txt). The wake and its searches gave the
  same result. It stopped in the fork: the helper's client ended after its last
  memory search, so the check that it still ran was false. The logs and returned
  data of the fork were not searched. Only the client changed for the next run.
- **2026-12-29, two runs** at `97e7e8954` on WSL Ubuntu.
  [First](assets/VBOX-006/initial.txt) · [Second](assets/VBOX-006/remaining.txt) ·
  [Ledger](assets/VBOX-006/attempts.txt). The searches after use found nothing.
  After the wake the client did not answer and its log gave HTTP 404. That build
  could lose the programs on a wake.
