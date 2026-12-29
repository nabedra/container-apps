# VBOX-014 · PASS

One run on 2026-12-29 against `74ba457fd9b16cbeb2c2bf6e91429a6a680421d7`
used a fresh WSL2 x86_64 controller with Linux 6.18.58.1, systemd 259,
Docker 29.1.3, a 16 GiB XFS volume and KVM guests with 1 CPU, 1 GiB RAM
and 2 GiB disks. The starting one-minute load was 4.84.

[Repeat the check](../../helpers/VBOX-014/README.md) ·
[Output and SHA-256 hashes](assets/VBOX-014/run.txt)

- With the service listening, the source wrote and synced 16,777,216
  bytes and saved once. The list showed `saved-disk`, both scope labels
  (`team=fixture` and `work=snapshots`) and 2,147,483,648 bytes. The
  service returned the same in-memory marker after the source replaced
  the file with seven bytes.
- The team held 0.25 reserved and 1 maximum CPU, with 1,073,741,824
  reserved and maximum memory bytes. Removing the source left the
  sandbox list empty and all four quota fields at zero.
- Two SDK creates and `nca box new third --from saved-disk` restored
  the original size and SHA-256 in three different guests. All refused
  connections to the service port. Each replaced the same path with
  its own name. Each read its name before and after snapshot deletion.
- The deleted name disappeared from the list. The fourth create using
  that name returned HTTP 404.

The output labels the running controller and CLI as `host` and `nca`.
The first standalone digest identifies the original driver and the
digest marked `-` identifies the guest. The app runtime and ingress
use integration doubles. Storage was local. All criteria were observed
without a rerun.
