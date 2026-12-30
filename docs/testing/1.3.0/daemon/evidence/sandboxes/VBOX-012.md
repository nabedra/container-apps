# VBOX-012 · every sentence observed, on two builds

On 2026-12-30 `nca box cp` of a directory worked. The tracked files arrived
and the ignored ones did not. This was the one sentence still open. It ran
on one EC2 machine at `b782f676d`, whose product code is that of
`d3c858e34`. The status table holds the verdict.

## The CLI copy

`nca --context local box cp project files-test:/copy` ended with exit code 0
and printed nothing. [Output and hashes](assets/VBOX-012/cli.txt)

The project ignores `*.dat` and `build/`. Git 2.53.0 confirmed both lists
before the copy.

| Files | Git | In the guest |
| --- | --- | --- |
| `keep.dat`, `docs/keep.dat`, `build/pinned.txt` | tracked, though a rule matches them | all three |
| `skip.dat`, `docs/skip.dat`, `build/out.bin`, `k*.dat` | ignored | none |
| `plain.txt`, `.gitignore` | neither tracked nor ignored | both |

Every path, size and SHA-256 digest in the guest equals the expected tree.
**The comparison can fail:** a tar of the same folder, sent through the v3
route without ignore rules, brought all four ignored files, and the same
comparison noticed them.

It took two attempts of the three in this round. In the first, at
`d61758877`, the CLI had copied the same correct tree. The check then
stopped at its own control, which wrongly expected the SDK to send ignored
files. The SDK also applies `.gitignore`, but without asking Git. So its
folder upload leaves out the three tracked files that the CLI sends. The
record asks nothing about that.

## The other sentences

They were observed on 2026-12-29 at `569dd7058` and stand.
[Output](assets/VBOX-012/run.txt)

| Check | Observation |
| --- | --- |
| Create, list, read | Both seed files appeared as files of 6 and 8 bytes. Both reads matched every byte. |
| Write and edit | The 30-byte UTF-8 input and 28-byte result matched the expected bytes, including CRLF and LF. Only one match changed. |
| Negative control | Missing old text returned 409. All 28 bytes and the SHA-256 digest stayed identical. |
| Transfers | The SDK and independent v3 client each uploaded and downloaded raw files and a folder. All four round trips matched both directory paths and both files' paths, lengths and SHA-256 hashes in the guest and on return. The files contained 0 and 33,554,432 bytes. |
| Throttled upload | With the sender paused after 1,048,576 bytes, the guest held that many bytes and the first 65,536 matched. |
| Throttled download | After flushing the first 65,536 matching bytes locally, the guest's source file position was 1,884,160 of 33,554,432. |

No later commit touches the code these use: the API (`daemon/src/api`), the
guest connection (`daemon/src/sandbox/guest.rs`), the guest program
(`guest/src`) and the SDK's sandbox, file and transport modules. Later
commits did change how the engine starts (`daemon/src/sandbox/engine.rs`: its
own user, a larger memory limit, the restore of memory) and the sandbox
state. Transfers pass through that engine. On the same product code
[VBOX-020](VBOX-020.md) sent and read back a file and a tar folder directly
and through a link. The 32 MiB and the throttled transfers did not run again.

## Machines

- **CLI copy:** one m8i.2xlarge with nested KVM (Intel Xeon 6975P-C), Linux
  7.0.0-1021-aws, systemd 259, Docker 29.1.3. `nca` was built there with
  SHA-256 `267590d3…`. The check took 19 s, the machine 3.3 minutes and
  $0.03. It ended, with no disk or object left.
- **The rest:** one x86_64 WSL host, Linux 6.18.58.1, systemd 259, Docker
  29.1.3, load 4.22.

Both used the same [fixture](../../helpers/VBOX-012/README.md): two daemons
with separate network namespaces and 16 GiB XFS volumes. The controller
relayed to one worker, whose KVM guest had 1 vCPU, 1 GiB memory and a 2 GiB
disk. The fixture used a virtual cable, integration doubles for the app
runtime and ingress, and a temporary release trust root.

## First run of the CLI copy

At `569dd7058` the command exited 1, because the CLI set a Git option that
`check-ignore` refuses. `f9062afdc` removed it. No later commit touches
`daemon/src/cli`.
