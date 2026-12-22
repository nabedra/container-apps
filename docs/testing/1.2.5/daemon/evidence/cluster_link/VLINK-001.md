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
