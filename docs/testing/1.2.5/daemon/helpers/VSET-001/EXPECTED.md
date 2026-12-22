# VSET-001: what the check expects, fixed before the first run

Product under test: `release/1.2.5` at `5b6b96b6`, release build `~/nca127/rel/nca-125-5b6b96b6`.
Control: the same commit with [control.patch](control.patch): `nca join` sends its request to the
local socket without installing the daemon.

## Fixture

- `helpers/shared/cluster.sh machines 3`: m1, m2, m3 (the record's 3), each a Debian container with
  systemd, its own Docker, 4 CPUs, 4 GiB, the images loaded, a test CA, the default route through
  `172.31.161.2` on `eth0`, and `/usr/local/bin/nca`. The machine image also holds the programs `nca`
  needs (`wg`, `nft`, `ip`) and `curl`, `sqlite3`, `openssl`, `tcpdump`: more than "Docker and the
  binary", which is said in the evidence.
- m1's host name is set to `vset-first` before anything, so that a cluster name taken from the host
  name cannot be mistaken for the container's name `m1`. m1 has a second address anyway (`docker0`),
  so "the address of the default route" is a choice.
- m4 (added after (1)): the "other machine" of the admin key, so that no `nca` command runs on m2 or
  m3 before their join. m5 (added before (5)): the clean machine of the restore and of (6).

## Sentences of the pass criteria

"Equal" is byte equality of the strings. "Exit" is the exit status of `nca` inside the machine.
Times are wall clock on the WSL host around `docker exec`. Before (1) and (4), the 1-minute load is
below 8 (checked every 30 s, up to 30 minutes, then run and said).

| # | Sentence | Observed true when |
|---|---|---|
| 1a | `nca setup` with no option exits 0 within 60 s | No argument, stdin `/dev/null`: exit 0 and at most 60.0 s |
| 1b | `nca cluster status` shows the host name as the cluster's | its `name` equals the output of `hostname` on m1 (`vset-first`) |
| 1c | ... and the address of the default route with port 7400 as the machine's | the address is `<src of ip route get 192.0.2.1>:7400`. Looked for in `nca cluster status`, as the record says; also read from `nca machines` and reported apart if `cluster status` has no address |
| 1d | the printed admin key works from another machine | on m4, `nca context add` with the key on stdin, then `nca --context remote cluster status` exits 0 with the same name. A key with one character changed is refused |
| 2a | `nca machine invite` on the first and `nca join`, with no command before it, on the other two: both exit 0 | before the join m2 and m3 have no unit, no `/etc/nca`, `/var/lib/nca`, `/run/nca` and no `nca` command was run on them; `nca join --peer 172.31.161.11:7400 --token-stdin` with no other option exits 0 on each |
| 2b | a deploy with `scale=3` has a ready pod on each machine | `nca deploy -f FILE --wait 120s` of one app with `scale: 3`, then `nca app pods` shows 3 pods with `ready` true on 3 different machine IDs, those of m1, m2, m3 |
| 3a | `nca join` with a used token exits nonzero and names the cause | on m3 after `nca uninstall --purge`, with the token m2 joined with: exit not 0 and the error names the join token as what was refused. The text is reported literally |
| 3b | `nca setup` with `wg` missing exits nonzero and names the cause | on m3 with `wg` moved away: exit not 0 and the error holds `wg` |
| 3c | each leaves no unit, no data directory and no container | after each: no file `nca*` under any systemd directory, no `/etc/nca`, `/var/lib/nca`, `/run/nca`, `docker ps -a` equal to before. Also compared before and after: every file named `*nca*`, Docker networks and volumes, nft tables, links |
| 4a | `nca uninstall` on the second and then `nca setup` there: active again within 60 s | first m1's `nca machines` shows m2 not `active` (waited up to 180 s); from the start of `nca setup` to m1 showing m2 `active` is at most 60.0 s, and `nca setup` exits 0 |
| 4b | with the same machine ID | m2's address has the same ID before and after, and the list still has 3 machines |
| 4c | its container kept its ID and start time | `docker inspect` of the app's container on m2: `.Id` and `.State.StartedAt` equal before uninstall, between the two commands and after |
| 5 | `nca setup --restore` of a backup, on a clean machine, lists the app | on m5: `nca setup --restore B --restore-authority A --restore-authority-sha256 H` exits 0 and `nca apps` on m5 lists the app's ID |
| 6a | `nca install` and `nca init` exit nonzero as unknown commands | on m5 (no daemon) and m1: exit not 0 and `unrecognized subcommand` naming the word |
| 6b | neither name appears in `nca --help` | the Commands list of `nca --help` has no `install` and no `init`, and the text has no `nca install` / `nca init`. Every line holding the letters `install` or `init` is quoted |
| 6c | ... or in a message of the binary (`strings`) | `strings` of the binary has no match of `nca (install\|init)` followed by a character that is not a letter or `-` (or the end). Every match of the bare `nca (install\|init)` is quoted and looked at |
| C | a build whose `nca join` does not install the daemon fails (2) | the control: `nca join` exits not 0 on m2 and m3, and the deploy has no ready pod on them |

## Extra, from the specification, not part of the pass criteria

Reported apart. They do not replace any sentence above.

- "It prints the admin key once": `nca_v1.` occurs once in the whole output of `nca setup`.
- "Each command installs and starts the daemon itself": after (1) and (2), `systemctl is-active nca`
  is `active` and `is-enabled` is `enabled` on each machine.
- "`--name` and `--advertise` replace them": on m3 after (3), with a second address
  `172.31.161.113` on `eth0`, `nca setup --name vset-override --advertise 172.31.161.113:7400`; the
  cluster's name and the machine's address are those.
- "Either command that fails before the machine is in a cluster leaves no unit ...": the path where
  the daemon was installed first and then the cluster refused. On m5, `nca setup --restore` with a
  SHA-256 of 64 zeros: exit not 0 and the same comparison as 3c. (3a is the same path for `nca join`.)
