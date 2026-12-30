# VBOX-010 · every sentence observed on Linux, macOS and Windows

On 2026-12-30 the client did the whole list on three real hosts that GitHub
lends, against a cluster on another machine. All 39 steps passed on each
system, the controls included. The slowest connection closed 1.047 s after
its key ended, and the limit is 5 s. The status table holds the verdict.

[Check](../../helpers/VBOX-010/README.md) · Output:
[Linux](assets/VBOX-010/linux.txt), [macOS](assets/VBOX-010/macos.txt),
[Windows](assets/VBOX-010/windows.txt), [cluster](assets/VBOX-010/cluster.txt)

| | Linux | macOS | Windows |
| --- | --- | --- | --- |
| Host | Ubuntu 24.04, x86_64 | 15.8.3, arm64 | Server 2025, x86_64 |
| Client, SHA-256 | `223291dc…` | `449e6d07…` | `d2830ad5…` |
| OpenSSH | 9.6p1 | 9.9p2 | 9.5p2 |
| rsync | 3.2.8 | openrsync, protocol 29 | 3.5.3 from MSYS2 |

The clients were built from `0aee66fcc` with the commands of a release,
because 1.3.0 is not published yet. The cluster ran the same product code as
a debug build in the [VBOX-013 driver](../../helpers/VBOX-013/README.md), on
one EC2 m8i.2xlarge with KVM. The clients reached its API over the internet
and verified its certificate. The files above hold the full hashes.

## What was observed on each system

- **Context, quota, key, tools.** Each key was selected as a context. The
  quota read back as 3 CPUs, 5 GiB and 3 pods. A sandbox key was issued, and
  `nca mcp` listed 10 tools.
- **Create, list, exit code.** `nca sandbox new` made the sandbox and
  `nca box list` returned it. A run that ends with 37 returned 37.
- **`ssh-config` twice.** Both calls left the same file with one `*.box`
  entry. OpenSSH still read the unrelated host with its own name and port
  and without the client's command.
- **SSH and files.** `nca box ssh` and `ssh` both worked. 1,048,576 bytes
  went in through scp and came back through rsync, with the same SHA-256 at
  the source, in the guest and on return.
- **VS Code.** Version 1.151.1 with Remote SSH 0.128.0 opened the sandbox's
  folder through the `*.box` entry, changed a file, saved it and read it
  back. `nca box run` then read the same line in the guest. The guest had no
  internet. A small extension did the editing, not a person.
- **Forward.** A server on the guest's loopback echoed 14 bytes.
- **Image without sshd.** BusyBox logged in through both commands. Its image
  has 457 files and none is named sshd. The guest's own disk had none
  either. The one that answers is on the separate tools disk.
- **Keys and host.** ssh and scp signed with different session keys and
  verified the same known host key. No session key stayed on the disk.
- **No public listener.** With SSH and the forward open, the laptop listened
  only on 127.0.0.1 and the guest's server only on its loopback. Nothing in
  the guest or in the controller's namespace listened on port 22, and the
  controller did not offer the forwarded port. Its list did show the API.

## The control

One key was revoked and another expired after 60 s, each with SSH, a
followed command and a forward open. Seconds until each one ended:

| | Linux | macOS | Windows |
| --- | ---: | ---: | ---: |
| Revoked: SSH | 0.263 | 0.423 | 0.611 |
| Revoked: output | 0.654 | 0.205 | 0.777 |
| Revoked: forward | 0.854 | 0.695 | 0.871 |
| Expired: SSH | 0.396 | 1.015 | 0.774 |
| Expired: output | 0.719 | 0.704 | 0.839 |
| Expired: forward | 1.047 | 0.222 | 1.005 |

Revocation counts from before the request left. Expiry counts from the
earliest moment the key can have ended: comparing the two clocks was off by
at most 0.065 s. Afterwards both SSH commands exited 255, the forward passed
no bytes and following the same command got HTTP 401. The guest's server
kept running each time, so it was the key that ended the connections.

## Good to know

- **rsync on Windows** needs MSYS2, and `db_home: windows` in its
  `/etc/nsswitch.conf`. Without it, MSYS2's ssh looks for the keys in another
  home directory and is denied.
- **Not run:** the clients for Intel Macs and Arm Linux, which a release also
  ships.
- **Later commits.** `release/1.3.0` has since changed the idle clock, the
  engine's device nodes, one ICMP rule and when the leader wakes. The client,
  SSH and the forward are untouched, so this was not run again.
- **The administrator's key** of the throwaway cluster reached each host
  encrypted to a key pair made there. It was revoked after its last use and
  then refused. The logs and artifacts of these runs hold no key.

## Attempts

Three in this round, one for each part, and no step failed in any:

1. Linux alone, slowest close 0.968 s. It looked for public listeners only
   from outside, where a firewall would hide them.
   [Output](assets/VBOX-010/linux-first.txt)
2. Linux and Windows, with the controller's own list of listeners.
3. macOS.

Runs without a cluster came before and reached no sentence. They found three
faults in the check itself: folder permissions and MSYS2's home on Windows,
and on macOS a search for `proxycommand` that also matched Apple's option
`nohostauthenticationforproxycommand`.

To repeat it, follow the [helper's commands](../../helpers/VBOX-010/README.md).

## Earlier, one Linux host

On 2026-12-29 at `b6af36880` client and cluster shared one WSL2 host. The
slowest close was 0.834 s. The BusyBox login was unclear, because the check
asked for `! command -v sshd` and the tools disk has one on the search path.
Windows, macOS and VS Code were not observed.
[Output](assets/VBOX-010/run.txt)
