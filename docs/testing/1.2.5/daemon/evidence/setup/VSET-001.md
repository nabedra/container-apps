# VSET-001: Two commands build a cluster

Run on 2026-12-22, 12:36 to 12:47 UTC (check) and 13:11 to 13:14 UTC (control). One run of each, no
part run twice.

| | |
|---|---|
| Product | `release/1.2.5` at `5b6b96b6`, release build, SHA-256 `8b2b553cb7e915d3b6d5df4a591dd8459569a604e4fec89964f09f9a46e31edd`, `nca 1.2.5 (admin API v3)` |
| Control | the same commit with [control.patch](../../helpers/VSET-001/control.patch), SHA-256 `c6cf4a0c0fce1f82f60d6d197b1932e0b1e905c1ae3def74eb8bb6f26b6356af` |
| Machines | 3 machine containers with systemd and their own Docker (4 CPUs, 4 GiB), plus m4 (the "other machine" of the key) and m5 (the clean machine of the restore) |
| Expectations | [EXPECTED.md](../../helpers/VSET-001/EXPECTED.md), committed (`5e75a10b`) before the first run |
| Output | [check.txt](../assets/VSET-001/check.txt), [control.txt](../assets/VSET-001/control.txt), credentials replaced |

The machines are not bare "Docker and the binary": the image also holds `wg`, `nft`, `ip`, `curl`,
`sqlite3`, `openssl` and `tcpdump`, and the fixture adds a test CA and a unit that sets the default
route. No real virtual machine and only amd64.

## Tester's reading, sentence by sentence

| # | Sentence | Observed | What was seen |
|---|---|---|---|
| 1a | `nca setup` with no option exits 0 within 60 s | true | exit 0 after 2.57 s. Load 7.19 before (12:46:29), 6.78 after (12:46:32) |
| 1b | `nca cluster status` shows the host name as the cluster's | true | `name vset-first`, the host name set on m1 (container name `m1`) |
| 1c | ... and the address of the default route with port 7400 as the machine's | the address is right, **but `nca cluster status` does not show it** | `nca cluster status` has no address at all (`GET /v3/cluster/status`: `id`, `name`, counts, leader, voters; `daemon/src/api/v2/info.rs:48-59`). `nca machines` and the output of `nca setup` show `172.31.161.11:7400`, the source of `ip route get` |
| 1d | the printed admin key works from another machine | true | on m4, `context add` and `cluster status` exit 0 with `vset-first`; the key with one character changed: exit 1, `invalid or expired credential` |
| 2a | `nca machine invite` and `nca join`, with no command before it, both exit 0 | true | m2 exit 0 after 2.42 s, m3 exit 0 after 3.15 s; before, no unit and none of `/etc/nca`, `/var/lib/nca`, `/run/nca`. `join` had only `--peer` and `--token-stdin` |
| 2b | a deploy with `scale=3` has a ready pod on each machine | true | 3 pods, 3 ready, on machines `...0001`, `...0002`, `...0003`; `deployment d-1: ready` |
| 3a | `nca join` with a used token exits nonzero and names the cause | true | exit 1: `error: unauthenticated: join token has no uses left (request req_...) (request req_...)` |
| 3b | `nca setup` with `wg` missing exits nonzero and names the cause | true | exit 1: `error: unavailable: the program wg is missing: install the package wireguard-tools` |
| 3c | each leaves no unit, no data directory and no container | true | after each: no `nca*` unit, no `/etc/nca`, `/var/lib/nca`, `/run/nca`, no container. Files named `*nca*`, Docker networks and volumes, nft tables and links also equal to before |
| 4a | `nca uninstall` then `nca setup`: active again within 60 s | true | m1 showed m2 `suspect` 4.32 s after the uninstall; `nca setup` exit 0 after 0.79 s; `active` 0.92 s after its start. Load 7.73 (12:47:05) and 7.73 after |
| 4b | with the same machine ID | true | `0000000000000002` before and after, 3 machines before and after |
| 4c | its container kept its ID and start time | true | `8461247fb694...`, started `2026-12-22T12:46:57.40441627Z`, running: equal before, between the two commands and after |
| 5 | `nca setup --restore` of a backup, on a clean machine, lists the app | true | on m5 exit 0 after 4.26 s; `nca apps` lists `web` with scale 3 |
| 6a | `nca install` and `nca init` exit nonzero as unknown commands | true | on m5 (no daemon) and m1: exit 2, `error: unrecognized subcommand 'install'` / `'init'`, also with `--name x`, `--help` and after `help` |
| 6b | neither name appears in `nca --help` | true | no command `install` or `init` and no `nca install` / `nca init`. The letters `install` occur once, inside `uninstall` |
| 6c | ... or in a message of the binary (`strings`) | true | 0 matches of `nca (install\|init)`, `nca-install`, `nca-init`, `nca_init` in 468,058 lines. The same search of the same file finds `nca setup` 12, `nca join` 6, `nca uninstall` 3 times |
| C | a build whose `nca join` does not install the daemon fails (2) | true | `join` exit 1 on m2 and m3 (`cannot reach the local daemon at /run/nca/nca.sock`); the deploy put all 3 ready pods on m1; 1 machine |

## Extra, from the specification

| Sentence | Observed |
|---|---|
| It prints the admin key once | one `nca_v1.` key in the whole output |
| Each command installs and starts the daemon | unit `active` and `enabled` on m1 after `setup`, on m2 and m3 after `join` |
| `--name` and `--advertise` replace the defaults | on the purged m3 with a second address: exit 0, name `vset-override`, machine at `172.31.161.113:7400` |
| A failure before the machine is in a cluster leaves nothing, also after the daemon was installed | `nca setup --restore` with a wrong SHA-256 on m5: exit 1, `restore authority does not match ...` (answered by the daemon, so it ran), nothing differs from before; the same for the used token of 3a |

## Product findings

- A refused `nca join` prints two request IDs. The daemon takes the peer's error with `(request ID)`
  already appended (`daemon/src/api/client.rs:515`) and the CLI appends its own the same way. The
  same line is in `release/1.2.4`.
- Sentence 1c names `nca cluster status`, which carries no machine address. Either the record's
  command or the product's output would have to change; the two texts are in the row above.

## Not covered

- `nca setup TOKEN` (the link records).
- A setup or join that is interrupted (Ctrl-C, kill, power), and a machine without a default route.
- `nca uninstall` then `nca setup` on a controller, or after the cluster had declared the machine
  down: m2 was away for seconds and was only `suspect`.
- The restore ran while the old cluster was still up, and only the app list of the restored cluster
  was looked at.
- A real virtual machine, another distribution, arm64.

## Run it again

```bash
# from a clone at check/VSET-001, on a free 172.31.161.0/24 (FIX_PREFIX and FIX_SUBNET override)
H=docs/testing/1.2.5/daemon/helpers/VSET-001
~/nca127/bin/build <commit> ~/nca127/rel/<yours>/nca
bash $H/run.sh check ~/nca127/rel/<yours>/nca
~/nca127/bin/build <commit> ~/nca127/rel/<yours>/nca-control $H/control.patch
bash $H/run.sh control ~/nca127/rel/<yours>/nca-control
```
