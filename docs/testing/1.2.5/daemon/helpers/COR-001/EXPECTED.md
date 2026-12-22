# COR-001 on 1.2.5: what is expected, fixed before the first run

Row: `docs/testing/daemon/rubrics/correctness.csv`, `COR-001`. Product: `release/1.2.5` at `5b6b96b6`,
release build `~/nca127/rel/nca-125-5b6b96b6`. Source quotes come from that commit.

The implementer's report `125-wp1.md`, read before this was written, says that `nca setup` refuses a
machine without `wg`, `nft` or `ip`. The fixture's machine image holds all three. The hosts below are
chosen with that in mind, and the record's reading comes first.

## Where this differs from the row

- The row asks for "a GitHub-hosted Ubuntu runner with real systemd and Docker Engine, manually
  triggered" and "the Actions run URL". No workflow is run (`.github/` is left alone, testers dispatch
  nothing). The hosts are machine containers of the shared fixture: Debian trixie, systemd as PID 1,
  its own Docker Engine at `/var/run/docker.sock`, on the WSL kernel. Neither the runner nor the URL
  will be observed.
- `sudo` is not in the machine image. The command is run as uid 0 (`docker exec`), and the exact
  command line is `nca setup`.

## The three hosts

- **A, "only Docker"** (the record's host, and the one its sentences are read on): the fixture's machine
  with the packages the image adds beyond the base system, systemd, Docker and the network tools
  removed before anything of `nca` runs: `wireguard-tools`, `tcpdump`, `sqlite3`, `curl`
  (`dpkg --purge`). Kept: `nftables`, `iproute2`, `iptables`, `kmod`, `procps` (the base system of a
  Debian or Ubuntu server, and on the runner the row names: the 1.2.2 evidence of this record lists
  `nft` and `ip` as present there and `wg` as absent), and `openssl` with `ca-certificates` (the
  fixture's CA needs them).
- **B, the image as it is** (holds `wireguard-tools`): the same steps, reported apart. It is not a host
  with only Docker. It shows what the other sentences do on a host where the host check passes.
- **C, control**: as B, with the control build in place of the binary (on A no build of this commit
  gets past the host check, so a control there would show nothing about `enable`).

## Definitions

- "Within 30 s": T0 is read from `/proc/uptime` just before `nca setup` starts. Each item is read once
  right after the command ends; a false item is read again every second until T0+30. An item is true if
  a read that started by T0+30 is true. Reported: the time of the read that was true, the command's
  exit status and duration, and the time of the last read.
- Precondition: `systemctl list-unit-files nca.service --no-legend` prints nothing and `/var/lib/nca`
  does not exist. Also read: `/etc/nca`, `/run/nca`, the unit file, an `nca` process.
- "`nca machines` exits 1": exit status exactly 1 before `nca setup`.
- "Every cluster command": every subcommand of `nca` that asks a cluster or its daemon for something
  (from `daemon/src/cli/args.rs`; the list is in `inhost.sh`), each once with arguments that parse.
  Exit status 1 and a message are expected from each. Exit 2 is a fault of my command line. `status`,
  `start`, `stop`, `restart`, `logs`, `version`, `context` act on this machine's unit or files and are
  listed apart.
- is-active prints `active`; is-enabled prints `enabled`.
- "The unit file contains Restart=always": the file named by `systemctl show -p FragmentPath nca` is
  `/etc/systemd/system/nca.service` and has the line `Restart=always`.
- "The three paths and the socket": `/etc/nca/config.json` is a file, `/var/lib/nca` and `/run/nca` are
  directories, `/run/nca/nca.sock` is a socket.
- "`nca status --json` reports the daemon running and its cluster": exit 0, `daemon` is `running`,
  `local.initialised` true, `cluster` is an object whose name is the host name, `error` null.
- "`nca machines` lists this machine": exit 0 and one machine whose address is this host's.
- "`docker ps --filter label=nca.alloc` lists 0 containers": 0 lines of `-q`. All containers are listed
  too, so that infrastructure containers are not mistaken for none.
- "No other package, interpreter or service has to be installed first": true only if `nca setup` on A
  exits 0 and the items above hold there.
- Control: on C, `is-enabled` does not print `enabled` in any read up to T0+30, and `nca setup` itself
  exits 0 (otherwise the control shows nothing). The control patch `control.patch` removes the one line
  `systemctl(&["enable", UNIT_NAME])?;` of `install_async`.

## Extra observations (not sentences of the pass criteria)

- "Enables the unit at boot" (specification): B and C are stopped and started again as machines
  (systemd boots anew), then `is-active`, `is-enabled` and `nca cluster status`. A container restart,
  not a VM boot.
- "Restart=always" by behaviour: `kill -9` of the daemon on B, then a new PID within 30 s.
- 60 s after `nca setup`: the containers again.

## Load

Before each of the three counted parts (A, B, C) the 1-minute load is below 8 (checked every 30 s up to
30 minutes, then run anyway and said). `uptime` at the start and the end of each.
