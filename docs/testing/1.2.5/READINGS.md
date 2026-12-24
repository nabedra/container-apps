# 1.2.5: readings, attempts and what is open

Verdicts are in [daemon/STATUS.md](daemon/STATUS.md) and, for the older records, in [README.md](README.md). This page holds what the orchestrator decided while the records were checked, so that nobody has to guess later.

State of 2026-12-23. The speed work is merged (PR #668), and every record was checked once on the commit that ships: `release/1.2.5` at `982a4fc9`. Its release binary has the SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`; every GitHub runner that built that commit got the same bytes. Nothing after that commit changed a product file.

## Readings

"Before" means the reading was fixed before the run it applies to. "After" means it was made on the result, and the owner may want to overrule it.

| Record | The record says | Reading | When, and why |
|---|---|---|---|
| VSET-001 | (1) "`nca cluster status` shows ... the address of its default route with port 7400 as the machine's" | The command's output for a person shows that address for this machine. It prints `voter_addresses <machine ID> at <address>:7400` | Before the second check |
| VSET-001 | "holding only Docker and the `nca` binary" and (3) "`nca setup` with the `wg` program missing ... exit nonzero" | The machines also hold `wg`, `nft` and `ip` | Before. The record's own sentence (3) treats `wg` as something a host must have |
| VLINK-001 | (4) "no connection from inside to any address but the platform's" | An attempt counts, also one the firewall drops | Before, by the tester. It is the stricter reading, and it came out false in the first check: every daemon tried the cloud metadata address `169.254.169.254:80` at its start. Not reread after the result; the product was changed (PR #651) and the later checks saw no attempt |
| VLINK-002 | (1) "the same JSON fields and values apart from IDs, names, times and measured quantities" | `job_incarnation` is an ID | Before |
| VLINK-002 | The same sentence | Which machine leads the cluster is state that can change between two reads. In the final check the leader changed by itself between the direct read of the machines and the read through the link, and `raft_role` differed for two machines. The pair was read again back to back and was equal; the sentence is judged on that pair | After. The link changed nothing in the answer; the cluster did, between the reads. The second read used one attempt |
| VLINK-002 | "returns the status, the headers and the body that a direct client would get" | `Date`, `Connection`, `Keep-Alive` and `Transfer-Encoding` belong to one connection and are not carried | After. `docs/api/v3.md` says so since PR #634 |
| VLINK-003 | (1) "the statuses are equal, except for the routes this record puts outside every link ... and streams" | A request with `follow` answers `400` through a link, whatever it answers direct | Before. VLINK-002 says so |
| VLINK-003 | (2) "the cluster revision and the last event cursor are the same before and after", (3) "none changes the cluster" | An event that the leader writes on a timer, stamped before the request reached the cluster, is not a change by that request. In the final check this happened twice: `machine.idle` (the check waits 60 s for quiet, the timer is 5 minutes) and `usage.delivery_failing` (the check's own usage webhook points at the test website, which answers `404`; the leader announces it after 5 minutes). The revision never moved | `machine.idle`: after the first check, and fixed before the final one. `usage.delivery_failing`: after |
| VLINK-005 | "no request to the app failed" | As written. In the first check 12 of 2,786 failed in scenario (4), so the sentence was false there, whatever the cause. In the final check, on GitHub runners, none of 11,822 failed | Before |
| VLINK-005 | The specification: "another one takes over" | After `kill -9` systemd starts the daemon again after 2 s, and in scenario (1) the same machine led again. The pass criteria ask for the next answer within 15 s, which was observed | Before the final check |
| VLINK-006 | "answered `503 unavailable` with that reason" | Either text of the product: the time "had passed", or "may have passed" when the website's clock is not known closely enough | Before the second check |
| VLINK-006 | The record: "The time is read against the platform's clock". The plan, section 3: counted from the arrival of the answer | The record holds. A request is refused unless its time has certainly not passed on the website | Before the fix round. Never late is the safer side: a deploy that waited must not undo a newer one |
| VLINK-007 | "a 1-minute load average below 8 at the start" | In the final check every part, the idle ones included, began below 8 | Before the final check |
| VLINK-007 | "asks again 2 s after an empty answer". `docs/api/v3.md`: 2 s after the call started | The product does the second. Both were measured and both are within the check's tolerance | Before the final check |
| VFAST-001 | "no container or network sandbox exists that belongs to no deployed app" | A machine's own network namespace, the ones of the two ingress containers and the laptop's own are no sandbox of an app | Before the second run, except the laptop's own, which the second run still counted in 2 of 75 repetitions |
| VFAST-001, VSTART-001 | "nothing else running on the laptop and a 1-minute load average below 8 at the start of each counted part" | Before each part the laptop was waited quiet: load below 4 and no compiler for two minutes. The load the check's own pods cause during a part does not count against it | Before the second run. The first run, with other projects' compilers and a load of 7 to 22, judges nothing |
| VSTART-001 | "The whole check takes under 45 minutes" | The record's own parts: its two builds took about 1 and 4 minutes. The run that held them took 48 minutes 40 s, with 24 minutes of waiting for a quiet laptop and VFAST-001's second part | After |
| VFAST-002 | "never more than 14 pods"; "room for 2 extra pods" | Pods of the app on a machine; room by reserved memory, with one filler app on each machine | Before |
| VFAST-003 | "40 MB"; "memory" | 40,000,000 bytes; read at the end of the 60 idle seconds. Right after the 1,000 deploys it was 46.8 MB above the empty reading, about 5 s later 18.8 MB, at the end 36.2 MB | Before, by the speed work's own note |
| VFAST-005 | "its not-ready event" | `app.degraded`: the API has no event for one pod that stops being ready | Before |
| COR-001 against VSET-001 and VLINK-001 | COR-001: "No other package ... has to be installed first". VSET-001 (3) and VLINK-001 (1): `nca setup` with the `wg` program missing exits nonzero | In 1.2.5 the two newer records hold and COR-001 fails | Before. A machine that cannot set its key is refused instead of joining with a network that does not work. [plans/wireguard-netlink.md](../../../plans/wireguard-netlink.md) removes the need for `wg` in the release after 1.2.5 |
| COR-004 | "VXLAN" | `wireguard` | Settled in the 1.2.2 backlog |
| COR-004 | The specification asks `setup` and `join` to refuse for all five items; the pass criteria run `join` only for the two Docker items | Both commands were run for all five | Before the final check |
| COR-007 | "Setup contacts no other machine" | No other machine of a cluster. Docker fetching the two ingress images, on a host that does not hold them, is not counted | After. On a GitHub runner Docker pulled them just after setup returned; `nca` itself contacted nothing |
| COR-007 | `cluster.apps.deploy(app)` | The SDK's call is `cluster.deploy(app)` | Before |
| COR-210 | (6) "`volumes={"/data": Volume("data", type="persistent", size="1Gi")}` and no volume handler" | The volume is declared `type="local"`. The product refuses a `persistent` volume when no handler answers `volume.create`, so the row's text cannot run; a local volume is the one that stays on its machine, which is what the record's rules are about | Before, by the tester |
| COR-210 | "a slot has never two containers"; "The same rollout with room for only 1 extra pod ... with the same bounds" | The first is for slots with a persistent volume: an app without one surges, which needs two. The second keeps the bounds on pods; the 60 s cannot hold, since four waves of 10 s each plus starts took 64.5 s | Before, by the tester |
| COR-211 | "In-process cluster, fake runtime" for (a) to (e) | Run on a live cluster of 3 machines. The fake runtime has no container events, so it cannot show what 1.2.5 changed: that an exit is seen at once. The in-process form was not run | Before, by the tester. The verdict counts it as not observed |
| COR-211 | (e) "all pods of that generation were ready at that instant (zero violations)" | To the letter. One of 3,226 `ready` answers was sent 4 ms after a container died | Before |
| COR-211, FT-202 | "`wait_ready` raises `DeploymentFailedError`" | The SDK raises `DeploymentError` with the state `failed`; it has no class of that name | Before |
| FT-202 | "at most 1 new pod exists" | To the letter, and it is false: a rollout now starts every new pod that fits at once (COR-210, changed by the owner on 2026-12-22), so a failing rollout of 3 pods has 3 new pods until it is reported failed. The row was not changed with COR-210; whether it follows is the owner's decision | Before |
| EDGE-002 | "leaves the second pod of the first app pending and fails" | The control fails by putting every pod on the first machine; nothing in the product forces an app's pods apart, so none stays pending | As in the earlier check |
| EDGE-003 | "a message naming the cluster the machine belongs to" | Not asked of a command line the argument parser rejects before it looks at the machine (two of 60) | Before, by the tester |
| EDGE-003, REC-002 | "VMs", "real systemd" | Machine containers with systemd as their first process | As in every earlier check of these records |
| EDGE-018 | "DNS returns no address record" | As the record says: the lookup is answered, with no address. The earlier check's script also wanted the lookup to fail, which 1.2.2 did and 1.2.5 does not | Before |
| IDM-001 | "`systemctl list-unit-files 'nca*'` lists one unit" | Right after `nca setup`, as the record's steps say. A machine that has updated itself also has `nca-update-guard.service` | Before. Not run on an updated machine |
| REC-002 | "committed state is unchanged" | Apart from the binary's version in the machine's own record | After. The version is what was replaced |
| SEC-020 | "`iptables-save` without nca's lines" | NCA's lines are its own, marked `nca-overlay` since 1.2.5, and those Docker writes for the network NCA creates (`nca0`) | After |
| VLINK-001, and every runner check of a private cluster | "3 clean Docker machines" of a private cluster, checked on a GitHub runner | The runner is a virtual machine of a cloud (its firmware names Azure on most, AWS on some), so the firmware is hidden from the check's machines, which then are on no cloud | Before the second check |
| CON-013 | Pass criteria: "every container created has the current generation and its pinned digest". Specification: "before each start attempt the machine reads its view again" | The pass criteria held in every counted run. Three added rounds, which hold a failed first start until a newer version is stored, showed the specification false. The verdict is PARTIAL_PASS: an invariant with a counter-example | After |
| Every record | Two attempts | The sentences that name a GitHub runner, checked later on a runner, finish the first check and use no attempt. A check of a later commit, after other work was merged, is a new check and uses none either. One part run again to diagnose a failure uses one | The orchestrator's reading |

## Attempts

| Record | Used | How |
|---|---|---|
| VSET-001 | 1 of 2 | The fix round of PR #623, then its check |
| VLINK-001 | 1 of 2 | The fix round of PR #651 (no lookup of the metadata address off a cloud), then its check |
| VLINK-002 | 1 of 2 | In the final check, the one unequal pair was read again |
| VLINK-005 | 1 of 2 | Scenario (4), the only part with a false sentence in the first check, was run once more to diagnose, on a GitHub runner |
| VLINK-006 | 1 of 2 | The fix round of PR #634, then its check |
| VFAST-001 | 1 of 2 | The first run of the final check was on a busy laptop; the check was run again on a quiet one |
| VLINK-003, VLINK-004, VLINK-007, VFAST-002, VFAST-003, VFAST-005 | 0 of 2 | |
| The older records | 0 of 2 | COR-004, COR-007 and IDM-001 had their runner sentences checked later. VZERO-001 had one step run again for a fault of its check, which the testers' rules allow without an attempt |

The attempts of the 1.2.4 records are in [../1.2.4/README.md](../1.2.4/README.md).

## Decided along the way

- **The daemon asks the cloud metadata address only on a cloud** (PR #651, for VLINK-001). It reads the machine's firmware first and asks when that names AWS, GCP, Azure or Hetzner, or when `metadata_url` is set. Before, every daemon tried `169.254.169.254` at its start, which is a connection attempt a private cluster should not make and 0.4 s of waiting in `nca setup` and `nca join`. The price: a machine on such a cloud whose firmware reports none of the known values gets no zone, instance type or instance ID until `metadata_url` is set, and a cloud that only imitates the AWS or GCP service is no longer filled in. The firmware values come from the clouds' documentation and from cloud-init; Azure's and AWS's were seen on real machines (GitHub runners). The owner may want to overrule this.
- **COR-305** says the cloud fields "are read from the host's instance metadata service ... and are None when no metadata service answers". That still holds on a cloud. Its check puts fake services at the metadata address of Docker machines, whose firmware names no cloud, so it reaches them through `metadata_url`. A machine on a real cloud asking by itself was not observed.
- **The bound on the binary** in PERF-001 went from 32 MiB to 40 MB (PR #674). The owner said yes to it in the session that did the speed work; this session only merged the change.
- **VSTART-001 on the commit that ships.** The record had used both attempts on 1.2.4 and failed (1.055 s against 1.000 s). Its 210 samples are also the first part of VFAST-001's check, taken by VSTART-001's own unchanged script with its own control, so the second run of VFAST-001 observed every sentence of VSTART-001 without a check of its own. The verdict on the commit that ships is written from that run. The owner may want to overrule this.
- **VUPD-004.** 24 requests failed on the laptop before the update of scenario (1) was started, at a load of 9 to 24 with ten other clusters running. The scenario was run once more on a GitHub runner, where nothing failed. The verdict counts the sentence as observed there: the failures came before anything the record is about had begun, and 18 of the 24 went to a pod with 0.05 of a core that was throttled in 1,057 of 5,959 periods (13 of 5,845 on the runner). Why 6 requests through the route timed out in one second is not known.

## Found and not fixed

None of these was fixed after the final check: a change to the product now would mean checking every record again.

- **A container of a version that was just replaced can start for a moment** (CON-013). When the first start of a pod through NCA's own runtime fails, the daemon creates the pod again on Docker's network without reading its view again (`daemon/src/docker/pod_runtime.rs:244`, called from `daemon/src/machine/reconciler.rs:1116`). In 3 of 3 rounds that forced this timing, the old version's program ran for about 50 ms. How often it happens by itself was not measured. After three such fallbacks a daemon stops using its own runtime.
- **Half of the pods take 0.21 to 0.26 s to be ready, not 0.20 s** (VFAST-001), on a quiet laptop. The daemon's journals have no line inside any measured start; from Docker's events, about 0.05 to 0.08 s pass from the call to the last container being created, and 0.16 to 0.18 s from there to the last pod being ready.
- **A request that wakes an app waits for the old pod to stop.** A request 0.3 s after an app went to sleep got `503 app is starting` after 30 s, because no new pod is placed while the stopping one still has its row (`daemon/src/scheduler/model.rs:321`). It needs an app that does not exit on `SIGTERM`; the default stop time of 30 s equals the wake limit. Not new in 1.2.5.
- **A failing rollout holds as many extra pods as the app has**, for up to 10 minutes (FT-202), since rollouts start all new pods at once.
- **The status can say `ready` for up to about 0.1 s after a container died** (COR-211).
- **`app.degraded` is sent once** until the app is ready again: a second pod that stops being ready makes no event (read in `daemon/src/state/lifecycle.rs`, not tried).
- **After `nca uninstall --purge` Docker still lists the runtime `nca-runc`** until Docker restarts (`daemon/src/docker/pod_runtime.rs:392`). Read in the code, not tried: removing the runtime deletes `/etc/docker/daemon.json` when nothing else is left in it, so a host that had an empty file loses it.
- **`nca machine leave` and `nca uninstall --purge` delete every firewall table whose name starts with `nca`**, an operator's own included (read in the code).
- **A context saved under `sudo`** belongs to root: after `sudo nca setup`, `nca apps` as the user fails with "Permission denied" (`daemon/src/cli/setup.rs:724`).
- **`nca setup <token> --advertise ...` run again after it was interrupted** is refused as a conflict (`daemon/src/cli/setup.rs:351`); without the option it finishes.
- **A new leader can repeat an update check** the old one had not stored: one extra request to the release source (VUPD-002, `daemon/src/update/cluster.rs:125`).
- **A killed leader leads again.** systemd restarts the daemon after 2 s and elections take 1 to 2 s, so in VUPD-005 (f) and VLINK-005 (1) no other controller took over. Nothing was lost; a takeover of an update by another controller has not been observed.
- **Leaders changed with nobody causing it on the busy laptop**: ten times in VLINK-002's run (two at a load of only 8 to 11), once in VLINK-004's at a load of 6 to 7. The laptop ran about ten clusters and other projects' builds. The cause is not established.
- **Warnings for containers that are already gone**: `pod interface guard incomplete ... is not running` (`daemon/src/net/ports.rs:439`) and `could not set the CPU limit: ... scope not found` (`daemon/src/machine/reconciler.rs:1859`) appear when a pod is removed just after it started. Nothing failed with them.
- **`nca machines` shows `-` under RAFT** for a controller in the first second after it joined.
- **A website whose clock is set forward** while its next answer is slow can still get a request carried out late, by at most the time that answer travelled (`daemon/src/link/clock.rs:80`). Read in the code, not tried.
- **A website that hangs for a short time during a held call** can take about 41 s to get its next answer; VLINK-005 names 35 s for a website that was down.
- **After one answer that was too large**, the cluster halves what it sends and doubles it only every 10 minutes (`daemon/src/link/mod.rs:628`). Read in the code, not tried.
- **Two restore options given alone** get the argument parser's message, not the name of the cluster (`daemon/src/cli/args.rs:190`).
- **The binary** is 38.8 MB; stripped it would be 34.2 MB. A stock Ubuntu host or GitHub runner needs `wireguard-tools` installed first (COR-001, PERF-001).
- **The SDK** reads a status answer without `voter_addresses` as an empty list, which is a tolerance for an older daemon.
- **CI.** The `ci` workflow on the speed work's last commit (`6b8e39dc`, the same product files) passes `test` and `fmt`. `install-smoke` and `sdk-package` fail: they still use the commands 1.2.5 removed and expect version 1.2.4; `.github` and `scripts/ci` were left alone on purpose. The test `records_carry_exact_usage_and_every_label`, which failed once on an earlier commit, passed there and in VUSE-001's run.
- **The plan**, section 3, still counts a request's time from the arrival of the answer.
- **Two lines of a kernel log with a kernel author's public address** are in the history of this branch (commit `4be5a58c`); the files no longer hold them.

Fixed by the speed work and seen fixed in the final check: a ready pod answering `503` for a moment (COR-007: 240 of 240 answered), and an operator's firewall rule that reads like NCA's own being removed (SEC-020).

## Not exercised

The real website of a platform, a real virtual machine or another architecture, a real cloud's metadata service, Ctrl-C from a real terminal, a link on a cluster that updates itself, more than five links, a network that only lets traffic out through a proxy, an update that replaces the ingress proxy, and a power cut.
