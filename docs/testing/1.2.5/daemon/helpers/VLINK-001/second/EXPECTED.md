# VLINK-001, second check: what it expects, fixed before the first dispatch

A copy of the first check's [EXPECTED.md](../EXPECTED.md). The sentences and their bounds are unchanged; what
differs is below. It is the check of the fix round PR #651, the second of the record's two attempts.

Product under test: `release/1.2.5` at `e1efb1ee`, the release build that `.github/workflows/record.yml` makes
of this branch (which adds only files under `docs/`) on a GitHub-hosted `ubuntu-latest` runner.
Control: the same source with [control.patch](control.patch) (unchanged: the loop of a link also holds a TCP
listener on `0.0.0.0:7401`), built on the runner in its own dispatch.

## What differs from the first check

1. **Host.** A GitHub-hosted runner in place of the laptop. The laptop's `bin/clusters` and `bin/quiet` steps
   are gone; `/mnt/c` is made so that the fixture's free-space check has something to read; the clone's root
   is one level further up. `helpers/shared/`, `.github/` and `scripts/` are unchanged.
2. **Firmware hidden.** A runner is a virtual machine of a cloud and a machine container sees its firmware.
   The record's machines are those of a private cluster on no cloud. In every machine of `check`, `unlinked`
   and `control` (m1 to m5), an empty read-only tmpfs is mounted over `/sys/class/dmi/id` before `nca` runs
   there (and over `/sys/hypervisor` if `/sys/hypervisor/uuid` exists). `metadata_url` is not set.
   Recorded: the runner's own firmware (identifying values only tested, not printed); in each machine, the
   entries the directory has for the daemon's process (expected 0), and every log line of its daemon with the
   field `firmware_cloud` (expected: each says "the firmware names no supported cloud").
3. **(4d), reading kept.** Every TCP SYN from the cluster's network to anything but port 443 of the platform
   counts, also one the firewall drops; so does a UDP datagram. To show that the watch would see the address
   of the first check's finding, after every counted capture m1 sends one request to `169.254.169.254` by
   hand during a separate capture `d1`, which has to list it. The firewall's "blocked from inside" counter is
   read before that request.
4. **Kept in the results.** Redacted journals of the daemons, the websites' call logs and the captures as text,
   taken before the teardown.
5. **Beside the pass criteria, once, reported apart** (`check.py visible`): one more machine container with the
   firmware left visible, on an ordinary Docker network with masquerade, so that the metadata address can be
   reached from it as from a machine of the cloud (behind the fixture's firewall every lookup is dropped and
   the fields could not fill). `nca setup` without a token. Recorded: the log lines with `firmware_cloud`;
   nftables counters on the machine of the packets sent to and received from `169.254.169.254`; and which of
   `cloud`, `zone`, `instance_id`, `instance_type` `nca machine get` shows filled, never their values. No
   journal, database or command output of that machine is kept. Nothing is expected of it.

## Where texts cannot hold together, and what is checked

| # | One text | The other | What is checked |
|---|---|---|---|
| 1 | Record: "When the command is interrupted later than that, running it again finishes the work." and "`--advertise` replaces the address." | Plan section 1, table "On a machine already in a cluster": "any option of step 4 \| Refused as `init_refused` does today" (`daemon/src/cli/setup.rs:274-286` does that) | (7) as the record words it, without options. Apart from it, the same interruption of a `setup` that had `--advertise`, run again with the same words. A refusal there is reported as the record's sentence observed false for that case |
| 2 | Record (setup): the firewall "lets connections out only to port 443 of the platform's host"; (6) needs "a token of a second website" | One host cannot be both of the fixture's websites | The second website is a second platform host (`web2`), let out to on port 443 only. (4) is judged on the capture up to (5) with `web` alone as the platform; the capture of (6) and (7) with both |
| 3 | Record: "`nca link list` shows each link's ... time of the last answer" | `docs/api/v3.md`: `last_answer_at` "is brought up to date once a minute" | A time is shown; its age is reported |

"The token" on the wire and in files: the `ncal_` text, its base64url body, and its code. A call that carries the code
counts as carrying the token.

## Fixture

`helpers/shared/cluster.sh`: m1, m2, m3 (Debian with systemd and their own Docker, 4 CPUs, 4 GiB, images loaded, the
platform's test CA, default route through the firewall, `/usr/local/bin/nca`; the image also holds `wg`, `nft`, `ip`
and more than "Docker and the binary"). Website at once, `Connection: close`. Prefix `nca-l1`, subnet `172.31.181`,
platform `198.18.181`. m4 (added for (7)) and m5 (added for the extras) are bare machines of the same kind.
The cluster "without a link" of (4) is a second one, prefix `nca-l1b`, subnet `172.31.191`: same binary, `nca setup`
without a token, m2 and m3 joined as controllers the same way, the same app deployed (directly).

Times are wall clock on the WSL host. Before the counted part of (2) the 1-minute load is below 8 (every 30 s, up to
30 minutes, then run and said). Load is recorded beside every timing.

## The sentences

"Exit" is the exit status of `nca` in the machine.

| # | Sentence | Observed true when |
|---|---|---|
| S1 | 3 clean machines, images present, behind a firewall that drops every connection from outside and lets out only to 443 of the platform | Before: no `nca*` unit, no `/etc/nca`, `/var/lib/nca`, `/run/nca`, no container on m1-m3; images listed; the `nft` rules of the firewall have policy drop and the one accept rule |
| 1a | stopped website: exits nonzero and names the cause | `web.stop()`: exit not 0, the message holds `platform.test` and `refused` |
| 1b | certificate for another host | `web.cert("wrong_host")`: exit not 0, the message holds `platform.test`, `certificate` and `host` |
| 1c | a refused token | a token the website has revoked: exit not 0, the message holds `platform.test`, `token` and `refused` |
| 1d | a missing `wg` | `wg` moved away: exit not 0, the message holds `wg` |
| 1e | after each, no `nca` unit, no data directory, no container | after each: no `nca*` unit, `/etc/nca`, `/var/lib/nca`, `/run/nca` absent, no container. Also reported: Docker networks, nft tables, links and `docker diff` of the machine, before and after |
| 2a | `nca setup <token>`, no other command, no question, exit 0 within 60 s | one command with the token as its only argument, stdin `/dev/null`: exit 0, at most 60.0 s |
| 2b | prints an admin key that works, the website's name and the scope | one `nca_v1.` key in the output; a direct `GET /v3/apps` with it is `200` and with one character changed `401`; the output holds the website's host `platform.test`, the name the website gave (`acme-prod`) and `admin` |
| 2c | within 10 s more `nca link list` shows the link connected | `nca link list` on m1 has one row with `connected` at most 10.0 s after `setup` ended |
| 2d | a `GET /v3/info` given by the website is answered `200` with the cluster's ID | through the link: status 200, `cluster_id` equal to the id `setup` printed |
| 3a | the other two join as controllers with `nca machine invite` and `nca join` | both joins exit 0; 3 machines active, 3 voters |
| 3b | an app deployed by the website runs a pod on each of the 3 | `POST /v3/deploy` through the link (`scale=3`) is 200 and becomes ready; 3 ready pods on 3 machine IDs, and on each of m1-m3 one running container of the app |
| 4a | from the platform's host, connections to 80, 443, 7400 of each machine fail throughout | a probe from the website's container, every second from before (1) to after (6): 0 connected on all 9 targets (timeouts and refusals count as failures). The probe tool is shown able to connect (`127.0.0.1:443` of the website itself: connected > 0), and the ports are shown open from inside (`.11:80`, `.11:443`, `.11:7400`, `.12:7400`, `.13:7400`) |
| 4b | the listening sockets of every machine are those of a cluster of the same build without a link | `ss -lntup` of m1, m2, m3 equal, as a multiset, to the same of `nca-l1b` after: the subnet's first three octets replaced, ports 32768 and above written `eph`, the port of `127.0.0.11` written `*`. Taken 20 s or more after the app is ready, with one link (counted) and again with two |
| 4c | the capture shows no accepted connection from outside | `accepted_from_outside` empty in both captures |
| 4d | and no connection from inside to any address but the platform's | every TCP SYN from the cluster's network leaving it goes to `198.18.181.10:443` (first capture; also `.11:443` in the second), and no UDP datagram from the cluster's network goes elsewhere. ICMP is listed. The capture is IPv4 (`ip`) |
| 5a | after the first answer to the cluster's own key, no call carries the token | in the website's log, every call of each link that arrived after its first readable answer has no `code`, no token and no code elsewhere; also after `nca setup` with the same token is run again on m1 (exit 0) |
| 5b | the same token with another key is refused by the website | a call with the code of link `a` and another key: 401 |
| 5c | a search finds neither the key nor the token in the daemon logs, the event stream and the plain bytes of `state.db` | 0 hits for every link's key (text, raw bytes, hex, base64), token and code in: the journal of `nca` and the whole journal of every machine, the cluster's events and each daemon's events, every `/var/lib/nca/*.db*` copy (those of `state.db` judged, others reported). The search is shown able to find (the website's own secret files; `platform.test` in `state.db`) |
| 5d | nor the key in the command's output | 0 hits of any link's key in the raw output of every `nca setup` and `nca link list` |
| 6a | `nca setup` with a token of a second website on the running cluster adds a second link beside the first | exit 0; `nca link list` has 2 links, the first with its ID, URL and scope unchanged, the second with `https://platform2.test/link`; both `connected`; `GET /v3/info` through each is 200 |
| 6b | cluster ID, machines and pods are the same as before | equal before and after: cluster ID; machines' IDs, addresses and roles; pods' IDs and machines; the app's containers' IDs and start times |
| 7a | on another clean machine `nca setup` is killed right after the cluster was created | `kill -9` of the `nca setup` process as soon as the website has the second check call of its token (the one `POST /v3/links` makes, so the cluster exists; the website holds it 7 s). Then the cluster exists and the command did not exit 0 |
| 7b | running the same command again ends with one cluster and one working link | the same command at once after the kill: exit 0; the cluster ID as after the kill, 1 machine, 1 link, `connected`; `GET /v3/info` through it is 200 with that ID; all link calls of that token carry that one cluster ID |
| C | a build that opens a listening port for the link fails (4) | on the control build, one cluster: sockets before the link and after `nca setup <token>` adds it differ (4b observed false) |

## Extra, from the specification, not part of the pass criteria

Reported apart. They replace no sentence above.

- "the cluster takes its name from the website and the machine's address from its default route": after (2)
  the cluster's name is `acme-prod` and m1's address `172.31.181.11:7400`.
- "`nca link list` shows each link's URL, scope, state and time of the last answer": the table is quoted.
- "The token is of no use once the cluster is linked": `nca setup` with the used token of `a` on the bare m5
  exits nonzero and leaves nothing.
- Conflict 1 and "`--advertise` replaces the address": on m5 with a second address `172.31.181.75`,
  `nca setup <token d> --advertise 172.31.181.75:7400`, interrupted at the same point first with SIGINT
  (Ctrl-C); whether the process ends within 3 s is recorded, with its ignored and caught signals; if it does
  not, `kill -9`. Then the same command again, and, if that is refused, the command without the option.
