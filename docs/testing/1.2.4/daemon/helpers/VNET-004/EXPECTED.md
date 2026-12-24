# VNET-004: what is expected, fixed before the first run

Record: `docs/testing/1.2.4/daemon/rubrics/network.csv`, VNET-004. Checked on 1.2.5. Nothing below changes
after a run has been seen.

## Readings (the orchestrator's, as given)

- Sentence (2) (machines without the `wg` program) is left out: the record says it applies from the release
  that no longer uses `wg`, which is the one after 1.2.5.
- "With the AppArmor profile of `wg` loaded": show it is in force where the daemon runs, in every machine,
  at the moment of the check: `aa-status` or the kernel's list names the profile, and a `wg` call that
  reads a key from a file outside `/etc/wireguard` is denied there. `host.sh` leaves the profile alone for a
  product with the fix; the check does not rely on that and looks itself.
- `nca setup` and `nca join` are the commands of 1.2.5. "A pod reaches pods on the other two": one pod on
  each of the three machines, and from each pod a request to each of the other two pods' own addresses
  answers, 6 ordered pairs.
- Sentence (3): the peers, endpoints and allowed address blocks that `wg show` prints on each machine equal
  what the cluster's own state says of the other two machines (their overlay keys, addresses and pod
  blocks).
- Sentence (4): the release before is the build of `release/1.2.4` at `07e780e8`. Both builds carry a test
  release key made on the runner for this run. A cluster of three machines on that build, profile loaded,
  updates itself to the build of `3f963154` from a local source while a TCP connection between pods on two
  machines stays open and carries data throughout; before and after, each peer's latest handshake time is
  read with `wg show`: none goes backwards and none becomes zero.
- Sentence (5): no private key (the overlay key of any machine, the probe's throwaway key, the test release
  key) appears in any journal, in the events, in the output of any command of the check, or in the process
  arguments sampled during setup and join. Search for the keys' own values, read from the machines.
- Negative control: the build of `release/1.2.5` at `8a44782f` on the same runner with the profile loaded
  (`apparmor_parser -r`) fails sentence (1).

## Builds

| Name | Source | Where built |
|---|---|---|
| product | the ref the workflow checks out (`check/VNET-004`); it must differ from `3f963154` in `docs/` only | the workflow's build step |
| control | `8a44782f`, unpatched | on the runner, by the check |
| A | `07e780e8` (1.2.4) + test release key | on the runner, by the check |
| B | `3f963154` (1.2.5) + test release key | on the runner, by the check |

`cargo build --release --locked` for all.

## Runs

Two dispatches of `record.yml`: part `form` (sentences 1, 3, 5 and the control) and part `update`
(sentences 4 and 5). Each part runs once. A part is run again only for a fault of the check itself, and that
is said.

A machine is a privileged container of `scripts/live/Dockerfile.machine` (systemd, its own Docker Engine,
`wireguard-tools`) on one Docker network. All three machines are controllers.

## The profile, in every machine, before anything is judged and again after it

1. The kernel's list (`/sys/kernel/security/apparmor/profiles`, read inside the machine) has `wg (enforce)`.
2. In that machine, `wg set <spare wireguard link> private-key /root/vnet004-probe.key` (a throwaway key of
   the check) exits non-zero and says `Permission denied`.
3. The same key given to the same command through a pipe on `/dev/stdin` exits 0.

If 1 or 2 is not so in a machine, the sentences of that part are "not observed".

## Sentence (1)

- `nca setup` on m1 exits 0 and `nca join` on m2 and on m3 exit 0.
- `nca machines` lists 3 machines `active`, and `nca cluster status` 3 voters.
- Apps `p1`, `p2`, `p3`: `pK` can run only on machine mK (label `vnet004=mK`, `requires`), `connects_to` the
  other two, one pod, serves the text `mK` over HTTP on port 8080. All three are `ready` within 180 s of the
  deploy; then 15 s pass.
- The pod's container of `pK` runs on mK and its address lies in mK's pod block.
- From the container of `pK`, `wget http://<address of pJ>:8080/` prints `mJ`, for all 6 ordered pairs. A
  pair gets up to 3 attempts, 2 s apart, 5 s each; it answers when one attempt prints `mJ`.
- Observed true: all of the above, 6 of 6.

## Sentence (3)

- The cluster's side: `machine` (rows with `joined = 1`: `id`, `block`, `info.advertise`) joined with
  `machine_overlay` (`public_key`, `port`) of `/var/lib/nca/state.db`, read with `sqlite3 -readonly` on each
  of the three controllers. These are the rows the daemon makes its WireGuard peers from
  (`daemon/src/state/read.rs`, `overlay_routes`; `daemon/src/net/overlay.rs`, `desired_peers`). `GET
  /v3/machines` (`docs/api/v3.md`) gives each machine's address but no overlay key and no pod block, so it is
  only a cross-check of the address. The three controllers must give the same rows.
- The machine's side, on each machine, after the pair requests: `wg show nca-wg endpoints` and
  `wg show nca-wg allowed-ips`, with plain `wg show` printed beside them.
- Equal, on machine mK: the set of peer public keys is exactly the `public_key`s of the two other machines;
  each peer's endpoint is exactly `<IP of its info.advertise>:<its port>`; each peer's allowed IPs are exactly
  its one `block`.
- Also required: `wg show nca-wg public-key` of each machine is the state's `public_key` of that machine; the
  IP of `info.advertise` is the machine container's IP and the address `nca machines` gives.

## Sentence (5)

Keys (values, never printed):

- the overlay key of each machine, from `/var/lib/nca/overlay.key`;
- every private key a `wg` process wrote (`genkey`) or read from its stdin (`pubkey`, `set`), taken from the
  kernel with `bpftrace` from before the first setup until after the last step. These include the throwaway
  keys of the host check;
- part `update`: the test release key (PEM, outside the machines).

Forms searched: base64 (44 characters and without the `=`), hex in both cases, the 32 raw bytes; for the
release key also the base64 line of its PEM file.

Searched: each machine's whole journal (all units, `journalctl -o export`), the runner's kernel log and
journal, the events (`nca events` and `nca events --daemon` on each machine), the output of every command of
the check, the arguments of every program started on the runner while the tracer ran (`execve`, so of every
program during setup and join, not a sample of them), and `/proc/*/cmdline` of each machine at the end.

Observed true: no hit in any of these for any form of any key.

The search and the capture have to show they work: every captured key is found in the capture file itself;
the capture holds the overlay key of each machine; it holds one key for every `wg set nca-wgprobe` that ran,
and at least 3 such runs happened (one setup, two joins). Without that, (5) is "not observed".

## Sentence (4)

Cluster: three machines on A (`nca install`, `nca init`, `nca join`: the commands of 1.2.4), a release source
on the cluster's network serving signed releases of A and then B, `updates` declared with
`automatic: false`. Apps `p1`, `p2`, `p3` as in (1), but each serves a TCP echo on port 8080
(`nc -lk -p 8080 -e cat`).

- The connection: in the pod of `p1` (m1) one `nc` to the address of `p2` (m2) port 8080. A numbered line
  every 0.2 s; each line that comes back is written with the pod's uptime.
- Before `nca update` (at least 10 s after the connection opened): the 6 latest handshakes (`wg show nca-wg
  latest-handshakes`, per machine and peer) are all non-zero (waited for up to 90 s).
- The update: B is published, `nca update` on m1; it is over when `nca update status` says `state` `idle`,
  `version` 1.2.5 and three machines `updated` (up to 600 s). Then 30 s pass.
- The update happened: each machine's `/usr/local/bin/nca` has B's SHA-256 and the three machines report
  1.2.5.
- The connection held, observed true: the same `nc` process (PID) and the same TCP connection (local port,
  `ESTABLISHED` in `netstat`) before and after; the numbers that came back are consecutive from 1 with none
  missing; no two lines came back more than 5 s apart, from 10 s before `nca update` to the end; lines came
  back after the update was over. The record has no bound in time; 5 s is what is taken for "throughout", and
  the largest gap seen is reported.
- The handshakes held, observed true: for each of the 6 (machine, peer), the value after is non-zero and not
  lower than the value before. In between the values are read once a second: none of those readings is zero or
  lower than the one before it, and no reading of a machine lacks one of its two peers.

## Control

Three machines on the control build, the profile loaded with `apparmor_parser -r /etc/apparmor.d/wg`, and the
same profile check, `nca setup`, `nca join`, apps and pair requests as sentence (1). The control is as
expected when fewer than 6 of the 6 pairs answer with the profile in force. The kernel log's `DENIED` lines
of the profile `wg` are printed for both builds: for the product they may name only the check's own
`/root/vnet004-probe.key`.
