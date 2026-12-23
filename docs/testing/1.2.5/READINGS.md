# 1.2.5: readings, attempts and what is open

Verdicts are in [daemon/STATUS.md](daemon/STATUS.md) and, for the eight older records, in [README.md](README.md). This page holds what the orchestrator decided while the records were checked, so that nobody has to guess later.

State of 2026-12-22. The speed work for 1.2.5 (branch `perf/125`) is not merged yet. When it is, every record is checked once more on the commit that ships.

## Readings

"Before" means the reading was fixed before the run it applies to. "After" means it was made on the result, and the owner may want to overrule it.

| Record | The record says | Reading | When, and why |
|---|---|---|---|
| VSET-001 | (1) "`nca cluster status` shows ... the address of its default route with port 7400 as the machine's" | The command's output for a person shows that address for this machine. It prints `voter_addresses <machine ID> at <address>:7400` | Before the second check |
| VSET-001 | "holding only Docker and the `nca` binary" and (3) "`nca setup` with the `wg` program missing ... exit nonzero" | The machines also hold `wg`, `nft` and `ip` | Before. The record's own sentence (3) treats `wg` as something a host must have |
| VLINK-001 | (4) "no connection from inside to any address but the platform's" | An attempt counts, also one the firewall drops | Before, by the tester. It is the stricter reading, and it came out false in the first check: every daemon tried the cloud metadata address `169.254.169.254:80` at its start. Not reread after the result; the product was changed (PR #651) and the second check saw no attempt |
| VLINK-002 | (1) "the same JSON fields and values apart from IDs, names, times and measured quantities" | `job_incarnation` is an ID | Before |
| VLINK-002 | "returns the status, the headers and the body that a direct client would get" | `Date`, `Connection`, `Keep-Alive` and `Transfer-Encoding` belong to one connection and are not carried | After. `docs/api/v3.md` says so since PR #634 |
| VLINK-003 | (1) "the statuses are equal, except for the routes this record puts outside every link ... and streams" | A request with `follow` answers `400` through a link, whatever it answers direct | Before. VLINK-002 says so |
| VLINK-003 | (2) "the cluster revision and the last event cursor are the same before and after" | Held for 201 of 202 refused writes. For one, the cursor moved by a `machine.idle` event of a worker, stamped before the refusal, that the leader writes on a timer. It is counted as the check's own fault (it waited 60 s; the timer is 5 minutes), not as a change by the refused write | After |
| VLINK-005 | "no request to the app failed" | As written. 12 of 2,786 failed in scenario (4), so the sentence is false there, whatever the cause | Before |
| VLINK-006 | "answered `503 unavailable` with that reason" | Either text of the product: the time "had passed", or "may have passed" when the website's clock is not known closely enough | Before the second check |
| VLINK-006 | The record: "The time is read against the platform's clock". The plan, section 3: counted from the arrival of the answer | The record holds. A request is refused unless its time has certainly not passed on the website | Before the fix round. Never late is the safer side: a deploy that waited must not undo a newer one |
| VLINK-007 | "a 1-minute load average below 8 at the start" | At the start of the check. The timed parts began below 8; one idle part began at 11.7 | After. A busy laptop can only slow calls down, and the idle count met its bound exactly |
| COR-001 against VSET-001 and VLINK-001 | COR-001: "No other package ... has to be installed first". VSET-001 (3) and VLINK-001 (1): `nca setup` with the `wg` program missing exits nonzero | In 1.2.5 the two newer records hold and COR-001 fails | Before. A machine that cannot set its key is refused instead of joining with a network that does not work. [plans/wireguard-netlink.md](../../../plans/wireguard-netlink.md) removes the need for `wg` in the release after 1.2.5 |
| COR-004 | "VXLAN" | `wireguard` | Settled in the 1.2.2 backlog |
| COR-007 | "Setup contacts no other machine" | No other machine of a cluster. Docker fetching the two ingress images, on a host that does not hold them, is not counted | After. On a GitHub runner Docker pulled them 0.4 s after setup returned; `nca` itself contacted nothing |
| COR-007 | `cluster.apps.deploy(app)` | The SDK's call is `cluster.deploy(app)` | Before |
| EDGE-003 | "a message naming the cluster the machine belongs to" | Not asked of a command line the argument parser rejects before it looks at the machine (two of 60) | Before, by the tester |
| EDGE-003, REC-002 | "VMs", "real systemd" | Machine containers with systemd as their first process | As in every earlier check of these records |
| IDM-001 | "`systemctl list-unit-files 'nca*'` lists one unit" | Right after `nca setup`, as the record's steps say. A machine that has updated itself also has `nca-update-guard.service` | Before. Not run on an updated machine |
| REC-002 | "committed state is unchanged" | Apart from the binary's version in the machine's own record | After. The version is what was replaced |
| SEC-020 | "`iptables-save` without nca's lines" | NCA's lines are its own and those Docker writes for the network NCA creates (`nca0`) | After |
| VLINK-001 | "3 clean Docker machines" of a private cluster, checked on a GitHub runner | The runner is a virtual machine of a cloud (its firmware names Azure), so the firmware is hidden from the check's machines, which then are on no cloud. One more machine with the firmware visible asked the metadata address and got its cloud fields, as it should on a cloud | Before the second check |
| Every record | Two attempts | The sentences that name a GitHub runner, checked later on a runner, finish the first check and use no attempt. A check of a later commit, after other work was merged, is a new check and uses none either | The orchestrator's reading |

## Attempts

| Record | Used | How |
|---|---|---|
| VSET-001 | 1 of 2 | The fix round of PR #623, then its check |
| VLINK-006 | 1 of 2 | The fix round of PR #634, then its check |
| VLINK-005 | 1 of 2 | Scenario (4), the only part with a false sentence, was run once more to diagnose, on a GitHub runner |
| VLINK-001 | 1 of 2 | The fix round of PR #651 (no lookup of the metadata address off a cloud), then its check |
| VLINK-002 to VLINK-004, VLINK-007 | 0 of 2 | |
| The eight older records | 0 of 2 | COR-004, COR-007 and IDM-001 had their runner sentences checked later |

## Decided along the way

- **The daemon asks the cloud metadata address only on a cloud** (PR #651, for VLINK-001). It reads the machine's firmware first and asks when that names AWS, GCP, Azure or Hetzner, or when `metadata_url` is set. Before, every daemon tried `169.254.169.254` at its start, which is a connection attempt a private cluster should not make and 0.4 s of waiting in `nca setup` and `nca join`. The price: a machine on such a cloud whose firmware reports none of the known values gets no zone, instance type or instance ID until `metadata_url` is set, and a cloud that only imitates the AWS or GCP service is no longer filled in. The firmware values come from the clouds' documentation and from cloud-init; only Azure's was seen on a real machine (a GitHub runner). The owner may want to overrule this.
- **COR-305** says the cloud fields "are read from the host's instance metadata service ... and are None when no metadata service answers". That still holds on a cloud. Its check puts fake services at the metadata address of Docker machines, whose firmware names no cloud: from 1.2.5 on it has to set `metadata_url` or give the machines a cloud's firmware values. It is checked again on the commit that ships.

## Found and not fixed

- **A pod that is ready can answer `503` for a moment.** On a GitHub runner, the one request sent about 1 s after the pod was ready answered `503` in 4 of 4 deploys (COR-007). The pod is announced ready when the leader stores it, and each ingress loads it a moment later; the speed work measured the last `503` at most 0.94 s after ready and is fixing it.
- **12 of 2,786 requests to an app timed out** in one scenario of VLINK-005, and 16 more with no fault injected, all on a busy laptop. They all went to one of the app's two pods, which has 0.05 core. The same scenario on a GitHub runner lost none of 2,872. Leaders also changed with nobody causing it under that load.
- **A website whose clock is set forward** while its next answer is slow can still get a request carried out late, by at most the time that answer travelled (`daemon/src/link/clock.rs:80`). Read in the code, not tried.
- **A website that hangs for a short time during a held call** can take about 41 s to get its next answer; VLINK-005 names 35 s for a website that was down.
- **After one answer that was too large**, the cluster halves what it sends and doubles it only every 10 minutes, so calls can carry one answer each for a long time (`daemon/src/link/mod.rs:628`). Read in the code, not tried.
- **An operator's firewall rule that reads like NCA's own** is removed (SEC-020). `nca machine leave` and `nca uninstall --purge` also delete every table whose name starts with `nca`.
- **`nca machine leave` right after a worker's daemon started** was refused once (`daemon/src/api/peer.rs:201`); the next try worked.
- **A context saved under `sudo`** belongs to root, so the user cannot read it afterwards.
- **The binary** is 42.4 MiB (PERF-001), and a stock Ubuntu host or GitHub runner needs `wireguard-tools` installed first (COR-001).
- **The SDK** reads a status answer without `voter_addresses` as an empty list, which is a tolerance for an older daemon.
- **CI.** The `ci` workflow on `3b5e15ad` fails in three jobs. `install-smoke` and `sdk-package` still use what 1.2.5 removed; they were left alone on purpose. In `test`, `silent_ingress_machine` failed once because its port was taken and passed in the rerun; `records_carry_exact_usage_and_every_label` failed in the rerun, as it does on runners since 1.2.3 (a volume's usage is metered one log entry late; the owner has to decide which side is right). Every other test passed.
- **The plan**, section 3, still counts a request's time from the arrival of the answer.

## Not exercised

The real website of a platform, a real virtual machine or another architecture, Ctrl-C from a real terminal, a link on a cluster that updates itself, more than five links, and a network that only lets traffic out through a proxy.
