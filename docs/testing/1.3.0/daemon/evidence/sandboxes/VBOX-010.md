# VBOX-010 · PARTIAL_PASS

The Linux client closed every measured connection within 0.834 s.
The BusyBox marker was inconclusive. Native Windows, macOS and the
VS Code Remote SSH edit remain unverified.

[Commands and fixture](../../helpers/VBOX-010/README.md) ·
[Sanitized output and SHA-256 hashes](assets/VBOX-010/run.txt)

One run on 2026-12-29 used `b6af36880db2375371767b3c1af66721488f37b6`,
the unmodified Linux CLI in a debug build (SHA-256
`2cc8e8e19f7e1462db563f174646586fe2f30682e41d3b823f1add6bdfc279a8`)
and the staged runtime from `b27530db2`. One isolated WSL2 x86_64
controller used Linux 6.18.58.1, systemd 259, Docker 29.1.3 and 16 GiB
of XFS storage. Each KVM guest had one CPU, 2 GiB RAM and 6 GiB disk.

- Context selection worked for the owner and two sandbox keys. The
  quota read back as 3 CPUs, 5 GiB and 3 pods. MCP listed 10 tools.
  `nca sandbox new` created the Ubuntu guest and `nca box list` returned
  its ID. A run requesting exit 37 returned 37.
- Two `ssh-config` calls left identical files with one `*.box` entry
  and the unrelated host still on port 2222. Both SSH clients returned
  the expected marker. OpenSSH and scp signed with distinct session
  identities and verified the same host under strict checking. The
  1,048,576 bytes uploaded by scp and downloaded by rsync had identical
  SHA-256 hashes at the source, in the guest and on return.
- Neither side listened on port 22. Only loopback accepted the local
  forward and guest service on their respective ports. Each control
  echoed 14 bytes with SSH and command output still open at load 4.90.

| Key event | SSH exit | Output exit | Forward closed |
| --- | ---: | ---: | ---: |
| Revoke request started | 0.0867 s | 0.4457 s | 0.5183 s |
| 30 s key expired | 0.4439 s | 0.7143 s | 0.8340 s |

Both SSH reconnects exited 255, both new forward connections failed to
exchange bytes and both attempts to follow the same command returned
HTTP 401. The independent echo server stayed up.

Both BusyBox SSH commands exited 1. The helper required
`! command -v sshd`. The cached amd64 BusyBox layer matching the logged
tag digest had 448 entries and no sshd. The separate tools disk had an
executable `/bin/sshd`, and the [SSH build](../../../../../../scripts/sandbox/openssh#L10)
includes `/.nca/bin` on the guest search path. The marker can therefore
fail after successful login. It did not isolate the failing predicate.
No check was repeated.

The Windows host lacked a matching client and rsync on PATH. No macOS
host or Remote SSH extension was available. A future check needs the
shipped clients on all three platforms, the editor round trip and a
simple SSH marker with image contents verified separately.
