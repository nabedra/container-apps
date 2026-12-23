# COR-001 on the commit that ships: what is expected, fixed before the first dispatch

Row: `docs/testing/daemon/rubrics/correctness.csv`, `COR-001`. Product: `release/1.2.5` at `982a4fc9` (F). The run
builds this branch, which differs from F in `docs/` only (printed by the run). The expectations of the first check
([`../EXPECTED.md`](../EXPECTED.md)), its definitions (30 s, "every cluster command", each item) and its control hold
unchanged. Only the hosts and what follows from them differ.

## Two texts that cannot both hold, and the reading checked

- COR-001: "a Linux host with systemd whose only prerequisite is Docker Engine ... No other package, interpreter or
  service has to be installed first."
- VSET-001 (3) and VLINK-001 (1): `nca setup` with the `wg` program missing exits nonzero.

Reading ([READINGS](../../../../READINGS.md), fixed before): COR-001 is checked as worded. Its sentences are read on the
runner as it is (host A, which has no `wg`). Because the record's steps cannot go on there if setup refuses, they are
measured again with `wireguard-tools` installed (host B) and reported apart; B is not a host with only Docker.

Expected from the source of F (`daemon/src/net/mod.rs`, `PROGRAMS`: `wg`, `nft`, `ip`): on A, `nca setup` exits 1
naming `wg` and leaves nothing, so the items after it are false there; on B every item is true; on C only is-enabled
is false. An expectation, not a result.

## What differs from the committed check

1. The host is the GitHub runner itself (`ubuntu-latest`, Ubuntu 26.04, real systemd, its own Docker Engine), as the row
   asks, not a machine container of the shared fixture. No fixture, no other cluster.
2. A is the runner as it is; nothing is purged (only if the image held `wg` would `wireguard-tools` be purged). B is the
   same runner afterwards with `apt-get install --no-install-recommends wireguard-tools`. C is a runner of its own (its
   own dispatch) with `wireguard-tools`, and the control build.
3. The command is literally `sudo nca setup`, typed by the runner's user (`inhost.sh` runs as root and calls
   `sudo -u <runner user> -- sudo nca setup`). `nca machines` before setup is also run as that user without sudo.
4. The control is built on the runner from `../control.patch`, unchanged (it applies to F with an offset of 13 lines),
   with the shipping profile.
5. The workflow's own steps preload images for other checks; all images are removed from the runner's Docker before A
   (`docker image prune -af`). What the workflow's `host.sh` leaves stays: kernel modules loaded, inotify limits, a
   registry mirror in `daemon.json`.
6. A runner cannot be booted again: "enables the unit at boot" is read as state (`is-enabled`, `UnitFileState`,
   `WantedBy`, the link in `multi-user.target.wants`), not as a boot. The other parts of the committed `reboot_check`
   (containers 60 s later, `kill -9` of the daemon on B) are run.
7. The load rule is the committed one against the runner's own load, without the laptop's `quiet` and cluster count.
8. `inhost.sh` also replaces link and join tokens in what it prints.

## Runs

One dispatch for the product (A, then B) and one for the control (C). No rerun.
