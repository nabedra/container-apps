# VBOX-006 · PARTIAL_PASS

The allowed HTTPS receiver saw the disposable value in the Bearer header
and in the decoded Basic header. No body contained it. The client saw two
masked copies of the echoed Bearer field, one in a response header and one
in the response body. The unrestricted Secret control matched once in nine
environment entries. **The searches after sleep and fork remain open.**

[First run](assets/VBOX-006/initial.txt) · [Remaining checks](assets/VBOX-006/remaining.txt) ·
[Attempt ledger](assets/VBOX-006/attempts.txt) · [Reproduction](../../helpers/VBOX-006/README.md)

The SDK rejected one app and one job at construction for `only_for`.
Two independent guests each received a stand-in. Their proxy roots differed.
Each guest established TLS with its own bundle and rejected its peer's bundle
on a fresh connection. The first run stopped before sending a request because
the fixture used HTTPConnection as a context manager. The diagnostic used
`contextlib.closing` and skipped those completed checks.

| Request to the isolated address 11.55.0.1 | Real header matches | Real body matches |
| --- | ---: | ---: |
| exact.test HTTPS Bearer echo | 1 | 0 |
| exact.test HTTPS Basic | 1 | 0 |
| exact.test HTTP | 0 | 0 |
| second.test HTTPS | 0 | 0 |
| exact.test HTTPS returning a 307 | 1 | 0 |
| Redirect followed to second.test HTTPS | 0 | 0 |

After use there were zero clear or Basic matches in 12,537 regular files
(395,218,031 bytes), nine environment entries, 137 readable regions of the
live HTTP client (31,711,232 bytes), two command logs (63 bytes) or returned
data (830 bytes). The search used digests in the restricted guest.

The SDK then reported `asleep`. On wake the guest scanner reached line 86
after waiting 30 seconds for the original client to report its memory
count. It timed out. The diagnostic lookup of that command's logs returned
HTTP 404. There is no boot ID or restart timestamp to distinguish a disk
restart from other causes. No complete post-wake counts were returned, and
the helper stopped before creating the fork. The control still ran. Both
attempts are spent. The next check needs to establish client continuity and
repeat the missing five searches after wake and in the fork.

On 2026-12-29 the two output files span 20:50:42–20:51:39 and
20:52:40–20:53:55 UTC. Both used commit
`97e7e895476817f3426a0903916f7e663a09f5c9` on WSL Linux 6.18.58.1 x86_64,
systemd 259, Docker 29.1.3. Each run used one controller, a private XFS
volume and isolated web origin, with 1 vCPU, 1 GiB RAM and 2 GiB disk per
KVM guest. App runtime and ingress used integration doubles. The proxy and
Linux firewall were real. The first unlabelled SHA-256 in each log identifies
the driver, `host` its temporary copy with a fresh fixture trust root, and
`-` the guest executable.
