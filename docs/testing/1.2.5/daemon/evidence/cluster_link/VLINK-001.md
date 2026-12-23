# VLINK-001: One command sets up the first machine and links the cluster to a website

Run on 2026-12-22. One run of the check (15:37 to 16:13 UTC), one of the cluster without a link (16:14 to 16:19) and
one of the control (16:56 to 17:05). No part ran twice.

| | |
|---|---|
| Product | `release/1.2.5` at `8a44782f`; release build `~/nca127/rel/nca-125-5b6b96b6`, SHA-256 `8b2b553cb7e915d3b6d5df4a591dd8459569a604e4fec89964f09f9a46e31edd`, `nca 1.2.5 (admin API v3)`. `git diff --stat 5b6b96b6 8a44782f -- daemon sdk scripts aws-handler` is empty |
| Control | the same source with [control.patch](../../helpers/VLINK-001/control.patch), SHA-256 `08b7ba40ff5e6ed73e4ace4b8d5c46b724df9630dbb3908a0d25fecba52409d8` |
| Machines | 3 machine containers with systemd and their own Docker (4 CPUs, 4 GiB) behind the fixture's firewall; m4 for (7), m5 for the extras. The machine image also holds `wg`, `nft`, `ip` and a test CA: more than "Docker and the binary" |
| Expectations | [EXPECTED.md](../../helpers/VLINK-001/EXPECTED.md), committed (`6463ee5d`) before the first run; the run used `29d2e159`, which only shortens a wait for a free cluster slot |
| Output | [check.txt](assets/VLINK-001/check.txt), [unlinked.txt](assets/VLINK-001/unlinked.txt), [control.txt](assets/VLINK-001/control.txt), [listening.txt](assets/VLINK-001/listening.txt), [calls-web.jsonl.gz](assets/VLINK-001/calls-web.jsonl.gz), [calls-web2.jsonl.gz](assets/VLINK-001/calls-web2.jsonl.gz) |

The laptop was busy: the 1-minute load was 19 to 55 during the run. The wait for a load below 8 before (2) lasted the
full 30 minutes and never got there.

## Conflicts between texts, and the reading checked

1. **Running the same command again, when it had an option.** Record: "When the command is interrupted later than
   that, running it again finishes the work" and "`--advertise` replaces the address". Plan section 1: on a machine
   already in a cluster, "any option of step 4 \| Refused as `init_refused` does today". The product follows the plan
   (`daemon/src/cli/setup.rs:256`, `:266`). (7) is judged as the record words it, without options; the other case is
   under "Product findings".
2. **"No connection from inside to any address but the platform's".** Every daemon asks the cloud metadata address
   at start, with a link or without one. The text says "accepted" for connections from outside and only "connection"
   for those from inside. Fixed before the run: any TCP SYN counts. Read that way 4d is false; if only accepted
   connections count, it is true.
3. **One platform host, two websites.** The setup allows "port 443 of the platform's host"; (6) needs a second
   website. The second one is a second platform host, allowed on 443 only.
4. **Time of the last answer.** The record says `nca link list` shows it; `docs/api/v3.md` says it is brought up to
   date once a minute. A time is shown; it was 16 s old at one reading.

## Tester's reading, sentence by sentence

| # | Sentence | Observed | What was seen |
|---|---|---|---|
| S | 3 clean Docker machines, images present, behind a firewall that drops every connection from outside and lets connections out only to 443 of the platform | true | before: no `nca*` unit, no `/etc/nca`, `/var/lib/nca`, `/run/nca`, no container; policy drop with one accept rule. The website answers at once, closes each connection and refuses a bound code with another key (fixture) |
| 1a | stopped website: nonzero, names the cause | true | exit 1 after 0.26 s: `unavailable: the website platform.test did not answer: connect to 198.18.181.10:443: Connection refused (os error 111)` |
| 1b | certificate for another host | true | exit 1 after 0.29 s: `... did not answer: tls to 198.18.181.10:443: its certificate is for another host` |
| 1c | refused token | true | exit 1 after 0.29 s: `invalid: token: was refused by platform.test: it is expired, already used or revoked; get a new one there` |
| 1d | missing `wg` | true | exit 1 after 0.23 s: `unavailable: the program wg is missing: install the package wireguard-tools` |
| 1e | afterwards no `nca` unit, no data directory, no container | true | after each of the four: the same as before, also Docker networks, nft tables and links. `docker diff` shows nothing new, but for the fixture's own file that records where it moved `wg` |
| 2a | `nca setup <token>`, nothing else, no question, exit 0 within 60 s | true | stdin `/dev/null`, exit 0 after 18.69 s. Load 28.07 (16:09:30), 27.96 (16:09:49) |
| 2b | prints an admin key that works, the website's name and the scope | true | one key in the output; `GET /v3/apps` with it 200, with one character changed 401; `website platform.test, which calls this cluster "acme-prod"`; `scope admin (everything except backups, API keys, inviting controllers and other links)` |
| 2c | within 10 s more `nca link list` shows the link connected | true | 0.25 s after `setup` ended |
| 2d | `GET /v3/info` given by the website: 200 with the cluster's ID | true | 200 after 717 ms, `4dc8674f-...`, the ID `setup` printed |
| 3a | the other two join as controllers with `nca machine invite` and `nca join` | true | both joined; 3 active, 3 voters |
| 3b | an app deployed by the website runs a pod on each of the 3 | true | `POST /v3/deploy` through the link 200, then `ready`; 3 ready pods on machines 1, 2, 3, one running container on each |
| 4a | from the platform's host, 80, 443, 7400 of each machine fail throughout | true | 9 targets, 1,021 or 1,022 tries each over 34 minutes (15:39:20 to 16:13:30): 0 connected, 0 refused, all timed out. The probe connected 2,042 times to the website's own 443. Note: of these ports only `.11:80` and the three `7400` had a listener (the app's route is HTTP only) |
| 4b | the listening sockets are those of a cluster of the same build without a link | true | m1, m2, m3 equal (14, 9, 9 lines), with one link and with two. The raw lists differ only in containerd's random loopback port |
| 4c | no accepted connection from outside | true | `accepted_from_outside` empty in both captures |
| 4d | no connection from inside to any address but the platform's | **false** as fixed (conflict 2) | each of the 5 machines sent 2 connection attempts to `169.254.169.254:80`, none accepted (the firewall's "blocked from inside" counter: 10 packets). Everything else went to the platform on 443; no UDP or ICMP crossed. The caller is the cloud metadata lookup at daemon start, `daemon/src/machine/facts.rs:104` (`lib.rs:783`, `cluster/mod.rs:477`); `release/1.2.4` has it too |
| 5a | after the first answer to the cluster's own key, no call carries the token | true | link `a`: 44 calls after it, 0 with the code or the token; 11 more after `nca setup <token>` ran again on m1 (exit 0, same link), 0. Links `b`, `c`, `d` (calls log): 76, 40, 7 later calls, 0. The only later calls with `a`'s code were the check's own three (another key, a check call, the bare m5) and all were refused |
| 5b | the same token with another key is refused by the website | true | 401; as a check call 401. This is the fixture website's rule |
| 5c | neither key nor token in daemon logs, event stream, plain bytes of `state.db` | true | 0 hits for 14 secrets (4 keys as text, raw, hex and base64; codes and tokens) in 99 files, 19,964,050 bytes: journals of 5 machines, events, every database file. The search found all 14 in the website's own files. The link data is in `state.db-wal` (`platform.test` 11 times on m1), not yet in `state.db` itself; both were searched |
| 5d | nor the key in the command's output | true | 0 hits in the raw output of every `nca setup` and `nca link list` |
| 6a | `nca setup` with a token of a second website adds a second link | true | exit 0 after 0.69 s; 2 links, both `connected`, the first unchanged, the second `https://platform2.test/link`; `GET /v3/info` 200 through each |
| 6b | cluster ID, machines and pods are the same | true | cluster ID, machine IDs, addresses and roles, pod IDs and machines, container IDs and start times all equal |
| 7a | on another clean machine `nca setup` is killed right after the cluster was created | true | `kill -9` on m4 while the website held the check call of `POST /v3/links`: exit 137; cluster `904e4ade-...` exists, no link |
| 7b | the same command again ends with one cluster and one working link | true | exit 0 after 0.75 s; same cluster ID, 1 machine, 1 link `connected`, `GET /v3/info` 200 with that ID; all link calls of that token carry that cluster ID and one key |
| C | a build that opens a listening port for the link fails (4) | true | with the link, m1 (the leader) has one more socket, `tcp 0.0.0.0:7401 nca`; before the link it was not there. From the platform's host it still could not be reached (firewall) |

## From the specification, not part of the pass criteria

| Sentence | Observed |
|---|---|
| The cluster takes its name from the website and the address from the default route | name `acme-prod`, m1 at `172.31.181.11:7400` |
| `--advertise` replaces the address | on m5 with a second address: the machine is at `172.31.181.75:7400` |
| `nca link list` shows URL, scope, state, time of the last answer | columns `ID URL SCOPE STATE LAST ANSWER` |
| The token is of no use once the cluster is linked | `nca setup` with the used token on the bare m5: exit 1, refused by the website, nothing left on the machine |

## Product findings

1. **Ctrl-C does nothing once the cluster is created.** On m5, SIGINT while `nca setup <token>` waited for the
   link: still running 3 s later (it was then killed with `kill -9`). The process catches the signal
   (`SigCgt: 0000000100000442` includes signal 2). `enrol` registers `tokio::signal::ctrl_c()`
   (`daemon/src/cli/setup.rs:185-188`), which stays registered for the life of the process, and nothing listens
   after it. By the code, this covers the wait of up to 60 s for the daemon and of up to 30 s for the link, and
   `nca join`'s wait too (not run).
2. **With `--advertise` (or any other option) the same command cannot finish the work.** After the interruption
   above, the same command again: exit 1, `conflict: this machine already belongs to cluster "acme-prod" (...);
   nca setup does not start another cluster here`, and no link. `nca setup <token>` without the option then
   succeeded. The message of the 30 s timeout says "the cluster was created, and the same command run again adds
   the link" (`setup.rs:524-527`), which by the code is not true when an option was given (that path was not run).

## Harness notes

- The first launch of the control did not start: the launching shell ended before the background process had
  detached. No log and no cluster came of it; it was launched again.
- `EXPECTED.md` wanted `.11:443` shown open from inside. It was refused, because the check's app has an HTTP route
  only. The probe results for 443 rest on the timeouts (a packet that arrived would have been refused) and the
  firewall's drop counters.
- The comparison writes ports from 32768 up as `eph`, which includes WireGuard's 51820. The raw lists show 51820 in
  both.

## Not covered

- Real virtual machines, arm64, and a cluster that can be reached from the internet.
- A website that times out (only one that refuses), a website that does not take the key within 30 s, a redirect.
- `nca setup <token>` on a worker; an interruption before the cluster exists.
- A change of leader between the first answer and the commit that drops the code; by reading `link/mod.rs` the new
  leader would send the code again (not observed).
- IPv6 (the capture is IPv4), and daemon logs above the default level.

## To run it again

From a script file with `bash -l`, in a clone with this folder (needs 35 GB free on `C:`):

```bash
C=docs/testing/1.2.5/daemon/helpers/VLINK-001/check.py
B=~/nca127/rel/nca-125-5b6b96b6
python3 $C check $B        # prefix nca-l1,  subnet 172.31.181
python3 $C unlinked $B     # prefix nca-l1b, subnet 172.31.191
~/nca127/bin/build 8a44782f ~/nca127/rel/t-l1/nca-control $PWD/docs/testing/1.2.5/daemon/helpers/VLINK-001/control.patch
python3 $C control ~/nca127/rel/t-l1/nca-control
python3 $C compare ~/nca127/live-nca-l1b/vl1/listening-unlinked ~/nca127/live-nca-l1/vl1/listening-linked-1
```

## Second check

The check of the fix round of PR #651, on 2026-12-23, on GitHub-hosted runners through `record.yml`. The whole check
once and the control once. No part ran twice; 2 dispatches. The text above is the first check's and is unchanged.

| | |
|---|---|
| R1, the check | https://github.com/nabedra/container-apps/actions/runs/51209438568 : (1) to (7), the cluster without a link, the machine with firmware |
| R2, the control | https://github.com/nabedra/container-apps/actions/runs/51209507963 |
| Product | `release/1.2.5` at `e1efb1ee`; R1 built `0ef21dab`, which differs only by four files under `docs/`. SHA-256 `d7959744a12e1e9b1a96d2bd09b2d3558ab603686febdb1e05b4a845ad75e946`, `nca 1.2.5 (admin API v3)` |
| Control | the same source with [control.patch](../../helpers/VLINK-001/second/control.patch), SHA-256 `b914933600284df830c05c1a103b87b3a94f14c17fc13dd9447e1b7235b90fa9` |
| Runner | Ubuntu 26.04.1, kernel 7.0.0-1024-azure, 4 CPUs, 15983 MiB, Docker 29.4.2, AppArmor profile `wg` enforcing |
| Runner's firmware | `sys_vendor` and `bios_vendor` `Microsoft Corporation`, `product_name` `Virtual Machine`, `bios_version` `Hyper-V UEFI Release v4.1`, `chassis_asset_tag` the fixed tag of Azure; `board_asset_tag` no instance ID, serial and UUID neither GCP's nor EC2's form; no `/sys/hypervisor/uuid` |
| Load | R1: check 00:39:20 at 3.50 to 00:41:34 at 0.91; without a link to 00:42:33 at 0.61; firmware machine to 00:43:02 at 0.87. R2: 00:41:21 at 5.23 to 00:42:42 at 2.62. (2) began at 2.29 |
| Expectations | [second/EXPECTED.md](../../helpers/VLINK-001/second/EXPECTED.md), committed (`0ef21dab`) before the first dispatch |
| Output | `assets/VLINK-001/second/`: [check.txt](assets/VLINK-001/second/check.txt), [unlinked.txt](assets/VLINK-001/second/unlinked.txt), [control.txt](assets/VLINK-001/second/control.txt), [visible.txt](assets/VLINK-001/second/visible.txt), [runner facts](assets/VLINK-001/second/check-runner.txt), website logs, captures as text, redacted journals |

### Changed for the runner

Scripts copied to `helpers/VLINK-001/second/`: paths one level deeper; the laptop's `clusters` and `quiet` steps
removed; `runner.sh` added (makes `/mnt/c` for the fixture's free-space check, builds the control). In every machine
of the check, the cluster without a link and the control, an empty read-only tmpfs hides `/sys/class/dmi/id` before
`nca` runs. Added: each daemon's firmware log lines, a self-test of the capture for (4d), and the journals, website
logs and captures kept in the results. No expectation was loosened. `helpers/shared/`, `.github/` and `scripts/` are
unchanged.

### Conflicts between texts, and the reading checked

The four of the first check stand, with the same readings. For (4d) an attempt counts, also one the firewall drops.
New, fixed before the run: a runner is a cloud's virtual machine and machine containers see its firmware, while the
record's machines are on no cloud. So the firmware was hidden from them; `metadata_url` was not set.

### Tester's reading, sentence by sentence (R1 unless said)

| # | Sentence | Observed | What was seen |
|---|---|---|---|
| S | 3 clean machines, images present, behind a firewall that drops every connection from outside and lets out only to 443 of the platform | true | no `nca*` unit, `/etc/nca`, `/var/lib/nca`, `/run/nca`, container on m1 to m3; policy drop, one accept rule. The website's behaviour is the shared fixture's |
| 1a | stopped website: nonzero, names the cause | true | exit 1 after 0.13 s: `the website platform.test did not answer: connect to 198.18.181.10:443: Connection refused (os error 111)` |
| 1b | certificate for another host | true | exit 1 after 0.13 s: `... tls to 198.18.181.10:443: its certificate is for another host` |
| 1c | refused token | true | exit 1 after 0.14 s: `invalid: token: was refused by platform.test: it is expired, already used or revoked; get a new one there` |
| 1d | missing `wg` | true | exit 1 after 0.12 s: `unavailable: the program wg is missing: install the package wireguard-tools` |
| 1e | afterwards no `nca` unit, data directory, container | true | nothing differs after each of the four; `docker diff` shows only the fixture's `where-wg` file |
| 2a | `nca setup <token>` alone, no question, exit 0 within 60 s | true | stdin `/dev/null`, exit 0 after 1.60 s |
| 2b | prints an admin key that works, the website's name, the scope | true | `GET /v3/apps` 200 with it, 401 with one character changed; `acme-prod`; `scope admin (...)` |
| 2c | within 10 s more `nca link list` shows it connected | true | 0.05 s after `setup` ended |
| 2d | `GET /v3/info` by the website: 200 with the cluster's ID | true | 200 after 1471 ms, `50708f60-...`, as `setup` printed |
| 3a | the other two join as controllers | true | 3 active, 3 voters |
| 3b | an app deployed by the website runs a pod on each of the 3 | true | deploy 200, `ready`; 3 ready pods on machines 1, 2, 3, one running container on each |
| 4a | 80, 443, 7400 of each machine fail from the platform's host throughout | true | 9 targets, 47 tries each, 00:39:49 to 00:41:23: 0 connected, 47 timeouts each. The probe connected 94 times to the website's own 443. Listening inside: `.11:80`, the three `7400`; `.11:443` refused (HTTP-only route) |
| 4b | listening sockets as in a cluster of the same build without a link | true | m1, m2, m3: 14, 9, 9 lines, no line only on one side, with one link and with two |
| 4c | no accepted connection from outside | true | `accepted_from_outside` empty in both captures |
| 4d | no connection from inside to any address but the platform's | true | `inside_to_other_than_platform` empty in both captures, no UDP or ICMP. The firewall's "blocked from inside" counter: 0 packets over the fixture's whole life. Capture `d1`, afterwards, listed the check's own `curl` to `169.254.169.254:80` |
| 5a | after the first answer to the cluster's own key, no call carries the token | true | later calls of links a, b, c, d: 59, 28, 16, 4. Three carry a's code, all the check's own (another key, a check call, the bare m5), all 401 |
| 5b | the same token with another key is refused | true | 401, and 401 as a check call (the fixture website's rule) |
| 5c | neither key nor token in daemon logs, event stream, plain bytes of `state.db` | true | 0 hits for 14 secrets in 99 files, 16,074,846 bytes; the search found 14 of 14 in the website's own files |
| 5d | nor the key in the command's output | true | the same search, which holds every `setup` output and `link list` |
| 6a | a token of a second website adds a second link beside the first | true | exit 0 after 0.32 s; 2 links `connected`, the first unchanged; `GET /v3/info` 200 through each |
| 6b | cluster ID, machines and pods are the same | true | cluster ID, machines, pods, container IDs and start times equal |
| 7a | `nca setup` is killed right after the cluster was created | true | `kill -9` on m4 while the website held the second check call: exit 137, cluster there, no link |
| 7b | the same command again ends with one cluster and one working link | true | exit 0 after 0.32 s; same cluster ID, 1 machine, 1 link `connected`, `GET /v3/info` 200 |
| C | a build that opens a listening port for the link fails (4) | true | R2: with the link m1 has `tcp 0.0.0.0:7401 nca`, which it had not before; 4b false. From the platform's host it could not be reached (firewall) |

Firmware, in every machine of R1 and R2: the daemon's process saw 0 entries in `/sys/class/dmi/id`, logged twice
`the firmware names no supported cloud: no instance metadata is read firmware_cloud="none"`, and no line of its
journal names `169.254`.

### Beside the pass criteria

One more machine in R1 with the firmware left visible (25 entries), on an ordinary Docker network from which the
metadata address can be reached. `nca setup` without a token, exit 0 after 1.28 s. Its daemon logged twice
`the firmware names a supported cloud: reading its instance metadata firmware_cloud="azure"`. It asked the metadata
address: 6 SYN and 32 packets sent, 18 received, in 20 s after setup. `nca machine get`: `cloud`, `instance_id`,
`instance_type` filled, `zone` empty. No value, journal or database of this machine was printed or kept.

From the specification, once each, on m5:

- "`--advertise` replaces the address": the machine is at `172.31.181.75:7400`.
- Ctrl-C while `setup` waited for the link (the first check's finding 1): the process ended within 100 ms with exit 1,
  `interrupted: this machine is in its cluster, and the link may not be there yet; nca setup with the token and no
  other option finishes it`.
- "When the command is interrupted later than that, running it again finishes the work" is still false for a command
  that had an option: with `--advertise` again, exit 1, `conflict: this machine already belongs to cluster ...; to link
  it, run nca setup with the token and no other option`. Without the option it then finished.
- The used token on a bare machine: exit 1, refused, nothing left.

### Not covered

- The cluster of the check existed for about 100 s after `setup` (the first check's for 34 minutes, on a busy laptop).
  A connection or a listener that appears only later was not watched for.
- A real private machine: the "no cloud" case is a runner with the firmware directory empty, not firmware that names
  another maker. A cloud other than Azure with the firmware visible.
- arm64, IPv6 (the capture is IPv4), a cluster reachable from the internet, a website that times out or redirects,
  `nca setup <token>` on a worker, an interruption before the cluster exists, daemon logs above the default level.

### To run it again

```bash
gh workflow run record.yml --ref check/VLINK-001-second -f record=VLINK-001 -f ref=check/VLINK-001-second \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VLINK-001/second/runner.sh check "$RECORD_OUT"'   # or: control
```

## On the commit that ships

The final round, 2026-12-23, on GitHub-hosted runners through `record.yml`. The whole check once and the control
once, in two dispatches. No part ran twice. It is a check of a new commit and uses no attempt. The text above is the
earlier checks' and is unchanged.

| | |
|---|---|
| R1, the check | https://github.com/nabedra/container-apps/actions/runs/51274604094 : (1) to (7), the 16-minute watch, the cluster without a link, the machine with firmware |
| R2, the control | https://github.com/nabedra/container-apps/actions/runs/51274665788 |
| Product | `release/1.2.5` at `982a4fc9`; both runs built `59b8ef3e`, which differs only by four files under `docs/`. 38,835,608 bytes, SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`, the shipping binary's; `nca 1.2.5 (admin API v3)` |
| Control | the same source with [control.patch](../../helpers/VLINK-001/final/control.patch), the second check's byte for byte (applies with an offset of 17 lines), SHA-256 `92c92739ed615701bae298df4fc5c649038db8269bf2718808b6ee8de7bc2b96` |
| Runner | Ubuntu 26.04.1, kernel 7.0.0-1024-azure, 4 CPUs, 15982 MiB, Docker 29.4.2, AppArmor profile `wg` enforcing; firmware as in the second check (Azure) |
| Load | R1: check 07:29:56 at 1.06 to 07:46:47 at 0.37; without a link to 07:47:44 at 0.76; firmware machine to 07:48:14 at 0.62. (2) began at 1.73. R2: 07:39:31 at 1.28 to 07:40:53 at 0.98 |
| Expectations | [final/EXPECTED.md](../../helpers/VLINK-001/final/EXPECTED.md), committed (`59b8ef3e`) before the first dispatch |
| Output | `assets/VLINK-001/final/`: [check.txt](assets/VLINK-001/final/check.txt), [unlinked.txt](assets/VLINK-001/final/unlinked.txt), [control.txt](assets/VLINK-001/final/control.txt), [visible.txt](assets/VLINK-001/final/visible.txt), [runner facts](assets/VLINK-001/final/check-runner.txt), website logs, captures as text, redacted journals |

### Changed from the second check

Scripts copied to `helpers/VLINK-001/final/`: the product commit and the expected SHA-256 in `runner.sh`. Added, all
on top of the second check's readings: the cluster, the probe and the capture stay up until 16 minutes after the
`nca setup` of (2) (the second check's lived about 100 s); during that time m1 to m3's listening sockets and m1's
link states are read every 30 s; at the end a third socket snapshot, `GET /v3/info` through both links and (5a) for
all four links; around each failing setup of (1), a hash of `/etc/docker/daemon.json`. No expectation, bound or
count was loosened. `helpers/shared/`, `.github/` and `scripts/` are unchanged.

### Conflicts between texts, and the reading checked

Those of the first and second checks, with the same readings; [READINGS.md](../../../READINGS.md) holds the two for
(4) and (4d). `daemon/src/link`, `cli/setup.rs` and `cli/join.rs` do not differ between the second check's commit and
this one, and no new conflict came up.

### Tester's reading, sentence by sentence (R1 unless said)

| # | Sentence | Observed | What was seen |
|---|---|---|---|
| S | 3 clean machines, images present, behind a firewall that drops every connection from outside and lets out only to 443 of the platform | true | no `nca*` unit, `/etc/nca`, `/var/lib/nca`, `/run/nca`, container on m1 to m3; policy drop, one accept rule. The website's behaviour is the shared fixture's. The machines also hold `wg`, `nft`, `ip` |
| 1a | stopped website: nonzero, names the cause | true | exit 1 after 0.12 s: `the website platform.test did not answer: connect to 198.18.181.10:443: Connection refused (os error 111)` |
| 1b | certificate for another host | true | exit 1 after 0.11 s: `... tls to 198.18.181.10:443: its certificate is for another host` |
| 1c | refused token | true | exit 1 after 0.11 s: `invalid: token: was refused by platform.test: it is expired, already used or revoked; get a new one there` |
| 1d | missing `wg` | true | exit 1 after 0.10 s: `unavailable: the program wg is missing: install the package wireguard-tools` |
| 1e | afterwards no `nca` unit, data directory, container | true | nothing differs after each of the four; `docker diff` shows only the fixture's `where-wg` file; `daemon.json` unchanged |
| 2a | `nca setup <token>` alone, no question, exit 0 within 60 s | true | stdin `/dev/null`, exit 0 after 1.51 s |
| 2b | prints an admin key that works, the website's name, the scope | true | `GET /v3/apps` 200 with it, 401 with one character changed; `acme-prod`; `scope admin (...)` |
| 2c | within 10 s more `nca link list` shows it connected | true | 0.05 s after `setup` ended |
| 2d | `GET /v3/info` by the website: 200 with the cluster's ID | true | 200 after 1624 ms, `454e6ec5-...`, as `setup` printed |
| 3a | the other two join as controllers | true | 3 active, 3 voters |
| 3b | an app deployed by the website runs a pod on each of the 3 | true | deploy 200, `ready`; 3 ready pods on machines 1, 2, 3, one running container on each |
| 4a | 80, 443, 7400 of each machine fail from the platform's host throughout | true | 9 targets, 485 tries each over 970 s, 965 s of them after the setup of (2): 0 connected, 485 timeouts each. The probe connected 970 times to the website's own 443. Listening inside, at the start and at the end: `.11:80`, the three `7400`; `.11:443` refused (HTTP-only route) |
| 4b | listening sockets as in a cluster of the same build without a link | true | m1, m2, m3: 14, 9, 9 lines, no line only on one side, with one link, with two, and 16 minutes after setup. 29 samples 30 s apart, from 117 s to 960 s after setup: none differs from the first |
| 4c | no accepted connection from outside | true | `accepted_from_outside` empty in both captures (180 and 4095 SYN from outside, 0 accepted) |
| 4d | no connection from inside to any address but the platform's | true | every SYN from inside went to the platform's two addresses on 443 (m1, m4, m5); no UDP or ICMP. Second capture stopped 966 s after setup. The firewall's "blocked from inside" counter: 0 packets over the fixture's whole life, which also covers the 3 s between the two captures. Capture `d1`, afterwards, listed the check's own `curl` to `169.254.169.254:80` |
| 5a | after the first answer to the cluster's own key, no call carries the token | true | later calls of links a, b, c, d at the end: 494, 465, 450, 438. Three carry a's code, all the check's own (another key and a check call from the runner, the bare m5), all 401. b, c, d: none |
| 5b | the same token with another key is refused | true | 401, and 401 as a check call (the fixture website's rule) |
| 5c | neither key nor token in daemon logs, event stream, plain bytes of `state.db` | true | 0 hits for 14 secrets in 100 files, 23,145,946 bytes; the search found 14 of 14 in the website's own files. After 16 minutes the link rows are still in `state.db-wal` (`platform.test` 31 to 36 times per machine) and not in `state.db` itself; both were searched |
| 5d | nor the key in the command's output | true | the same search, which holds every `setup` output and `link list` |
| 6a | a token of a second website adds a second link beside the first | true | exit 0 after 0.32 s; 2 links `connected`, the first unchanged; `GET /v3/info` 200 through each |
| 6b | cluster ID, machines and pods are the same | true | cluster ID, machines, pods, container IDs and start times equal |
| 7a | `nca setup` is killed right after the cluster was created | true | `kill -9` on m4 while the website held the second check call: exit 137, cluster there, no link |
| 7b | the same command again ends with one cluster and one working link | true | exit 0 after 0.45 s; same cluster ID, 1 machine, 1 link `connected`, `GET /v3/info` 200 |
| C | a build that opens a listening port for the link fails (4) | true | R2: with the link m1 has `tcp 0.0.0.0:7401 nca`, which it had not before; 4b false. From the platform's host it could not be reached (12 timeouts, firewall) |

Firmware, in every machine of R1 and R2 except the one below: the daemon's process saw 0 entries in
`/sys/class/dmi/id`, logged `the firmware names no supported cloud` twice, and no line of its journal names `169.254`.

Over the 16 minutes: both links of m1 `connected` in all 29 samples; at the end `GET /v3/info` 200 through each.
Link a's 498 calls all came from m1, at most 2.0 s apart. The daemons' journals have no `WARN` or `ERROR` line.

### Beside the pass criteria

- Machine with the firmware left visible (25 entries): as in the second check. `firmware_cloud="azure"`, 6 SYN and 32
  packets to the metadata address, 18 received; `cloud`, `instance_id`, `instance_type` filled, `zone` empty.
- "`--advertise` replaces the address": the machine is at `172.31.181.75:7400`.
- Ctrl-C while `setup` waited for the link: ended within 100 ms, exit 1, `interrupted: this machine is in its
  cluster, and the link may not be there yet; nca setup with the token and no other option finishes it`.
- "When the command is interrupted later than that, running it again finishes the work" is still false for a command
  that had an option, as in both earlier checks: with `--advertise` again, exit 1, `conflict: this machine already
  belongs to cluster ...` (`daemon/src/cli/setup.rs:351`). Without the option it then finished.
- The used token on a bare machine: exit 1, refused, nothing left.

### Not covered

- The watch ended 16 minutes after setup. Sockets were sampled every 30 s, so a listener open for less could be
  missed; the probe tried ports 80, 443 and 7400 only. The cluster without a link was snapshot young, not after 16
  minutes.
- A real private machine (the "no cloud" case is a runner with the firmware directory empty), a cloud other than
  Azure, arm64, IPv6 (the capture is IPv4), a cluster reachable from the internet, a website that times out or
  redirects, `nca setup <token>` on a worker, an interruption before the cluster exists, daemon logs above the
  default level.

### To run it again

```bash
gh workflow run record.yml --ref final/VLINK-001 -f record=VLINK-001 -f ref=final/VLINK-001 \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VLINK-001/final/runner.sh check "$RECORD_OUT"'   # or: control
```
