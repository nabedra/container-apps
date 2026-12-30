# VBOX-013 · PASS

On 2026-12-29 the Python SDK ran the record once against
`71d0b4cc24208d1292d38b93964a8b19fd7a5cdc` over HTTPS v3. This used
the remaining attempt after the shared image conversion fix. One fresh
controller and its KVM guests ran on WSL x86_64, Linux 6.18.58.1,
systemd 259, Docker 29.1.3 and a private 16 GiB XFS volume. Each guest
had one CPU, 1 GiB RAM and a 2 GiB disk. One-minute load was 6.55.

[Run commands and fixture](../../helpers/VBOX-013/README.md) ·
[Output and hashes](assets/VBOX-013/run.txt)

- BusyBox ran a command with exit 0 and neither systemd path existed.
  The process was Cloud Hypervisor and the bridge had the VM source
  policy installed. Anonymous access to the private manifest returned
  HTTP 401. Authorized commands read the private Python image's markers.
- A host counter recorded one call across two successive creates. Both
  disks held `a 1 13`. Writing and reading back `later` on the first
  left the file absent on the second. Changing just the script gave
  `b 2 13`. Moving the same private tag from Python 3.13 to 3.11 gave
  `b 3 11` with that script unchanged. Both digests are in the output.
- Call 4 wrote a marker and exited 19 by design. Create reported
  HTTP 409 with a setup failure. The next create with the same inputs
  ran the script again and returned marker `retry 5 11`.
- The record says “deny the private image and then a required secret
  to a second key.” The API fixes the grants at issuance and supports
  creation and revocation. We rotated the second key with the same
  labels to withhold only the registry password and then only the setup
  input. Both identical setup requests and both attempts to read the
  populated guest's marker returned HTTP 403. Neither request allocated
  a box. The counter stayed at 1 through both denials.

The first standalone SHA-256 is the unmodified driver, `host` is its
running copy with the fixture trust root and the hash marked `-` is
the rebuilt guest. The app runtime and ingress use integration doubles.
All record criteria were observed. No rerun was used.
