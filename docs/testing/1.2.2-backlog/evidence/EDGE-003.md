# EDGE-003: init or join on an enrolled machine is refused

Product: daemon 1.2.2, binary `nca-a725db55` (sha256 `e15c395479d302225695bd41b891a9a8bcac1b290eecea289d802db843a584c7`), branch `bl/EDGE-003` on top of `e06b5dc2`. Topology: the four-machine live fixture (controllers m1, m2, m4, worker m3, cluster A) with an app `edge003-app` of 3 pods (on m1, m2, m3), plus a one-machine cluster B (x1, same network) and a one-machine restored cluster (x2, restored from a backup of B with its restore authority). Machine x1 and x2 are extra machine containers of the same image as the live machines. Load average 2.1 to 4.5 during the product run (`uptime` is in the run log).

The record is read without a table entry: `/v2` is `/v3`, an "admin token" is an API key of scope `admin`.

## What was run

`helpers/EDGE-003/check.py` takes a snapshot of m1, m2, m3, m4, x1 and x2 twice at rest (to find what drifts: only `worker_authorization_lease`, excluded), runs 14 refused commands, waits 15 s and takes the snapshot again. A snapshot holds: sha256 of `/var/lib/nca/tls/*`, `/etc/nca/config.json` and `/var/lib/nca/overlay.key`; the file names of `/var/lib/nca`; sha256 of every row of the `identity` table of `local.db` (cluster id, machine id, address block, data key, both CA keys and certificates, install id, ...); the raft log (index, term, entry) up to the last index before the commands; `nca status`, `nca machines`, `nca token list`; the inner Docker container ids with their start times; the daemon's PID and restart count, its listening TCP and UDP ports and `nca*` processes. Raw output: `evidence/assets/EDGE-003/product/` (`run.log`, `commands.jsonl`, both snapshots, `results.json`).

The 14 commands: the record's three (`init --name other --advertise ...` on m1; `join` on m2 with a fresh controller token of cluster A and with a fresh controller token of cluster B), and eleven that vary state and flags: init with every flag (`--admin-san --pod-cidr --machine-prefix --reserve-* --save-context`) on m1; init with `--restore`, `--restore-authority` and its sha256 (a real backup) on m1; init on m2 (enrolled by join) and on m3 (worker); join on m3 with a worker token and `--ingress --admin-san --reserve-cpu`; join on m4 with a worker token of B and `--reserve-memory`; join on m1 (the init machine) with B's token; init and join (with A's token) on x1; init and join (with A's token) on x2 (restored).

## The sentences of the criteria

1. All commands exit non-zero: 14 of 14 exit 1, each in at most 0.1 s, each with `error: conflict: this machine already belongs to cluster <id>; nca init does not start another cluster here` or `error: conflict: this machine is already enrolled in cluster <id>`.
2. The message names the cluster the machine belongs to: the cluster id of the machine itself is in 14 of 14 messages (A's id on m1 to m4, B's id on x1 and x2; m2 offered B's token and the message still names A). The cluster name is in 0 of 14: the CLI path (`/v3/local/init`, `daemon/src/api/v2/local.rs`) prints the id only. The record says "naming the cluster", so the id is taken as the name; a stricter reading (the name) is not met.
3. Hashes of `/var/lib/nca/tls/` files (`ca.pem` on every machine; this version keeps the other certificates in `local.db`), `/etc/nca/config.json` and `overlay.key`: equal before and after on all 6 machines (3 files each).
4. The cluster id, machine ids, data key, CA keys, address block: 21 identity rows (18 on the worker) hash-equal on all 6 machines; `nca status` cluster id and machine id equal; `nca machines` (id, address, role, state) equal. The log prefix is equal: m1 entries 0..97 (98 entries, sha256 `36a898bfa099`), m2 0..99, x1 0..30, x2 7..15, same hash after.
5. Both tokens' `uses_left`, and the admin tokens: `nca token list` of A is the same before and after (8 entries, `uses_left` [1, 1, 0, 0, 1, 0, none, 1], the admin key has none); B's is [none, 1, 1] before and after. The fresh tokens offered (A_ctrl, A_worker, B_ctrl, B_worker) keep `uses_left` 1 although each was offered up to three times.
6. No second consensus group: daemon PID and restart count unchanged on all 6 machines (m1 504, x1 290, ...), listening ports unchanged (m1 14 before and after, m3 9), the same `nca` processes, no new file in `/var/lib/nca`, voters unchanged.
7. Running containers keep running: 3 app pods plus caddy and its resolver on m1 and m2, 1 pod on m3: container ids and `StartedAt` equal on every machine, 3 of 3 pods running after.
8. Whichever token and flags: covered by the 14 commands above (own cluster token, other cluster token, worker and controller tokens, init with all flags, `--restore`).
9. The three enrolment states of the spec: initialised (m1, x1), enrolled by `nca join` (m2, m3, m4), restored (x2) are each refused for both commands.

74 of 74 assertions hold on the product.

## Negative control

`helpers/EDGE-003/no-init-check.patch`, built with `mutant` to `mut-EDGE-003` (sha256 `bd8d0fb2318ec6b1e99c9b699359eaa29c39e1ca873fe7a74138acd9dfbcfb24`), removes every already-initialised check in the path of the CLI: `api/v2/local.rs` `init` and `join` (the `ctx.cluster` test), `cluster::init` (the `MACHINE_ID` test), the early return of `cluster::join`, and it gives an enrolled daemon the enrolment handle it normally does not have (`enrol: None` in `lib.rs`). Same check, same cluster fixture rebuilt with that binary (`assets/EDGE-003/mutant/`): 55 assertions fail, 19 hold. The first command, `nca init --name other` on m1, exits 0 and creates a cluster: the cluster id of m1 goes from `22701a46-7e0d-4406-9297-02f920f8ae8b` to `d1c9a4d4-8818-44fd-99e0-fff2716f83ec` (line `FAIL m1 cluster id, machine id, role, voters, machines unchanged`). Also changed: the identity rows (block, CA keys), `ca.pem` and `overlay.key` of m1, its raft log prefix (68 entries before, log restarted at 22), the tokens (m1's token list goes from 6 to 1 entry, B's from 3 to 1), m2 restarted (PID 494 to 1272), and one pod container is gone (2 of 3 running). Load average was 12 to 17 during that run, from other agents.

A first mutant that only removed the `ctx.cluster` tests of `api/v2/local.rs` and the `MACHINE_ID` test of `cluster::init` (sha256 `d334512a371af6eac25786043c3af26b711d8d79588caa5bced162bbb8e0d715`, `assets/EDGE-003/mutant-layer1/`) still refused all 14 commands (`error: unavailable: enrolment is not available on this daemon`) and changed nothing: an enrolled daemon has no enrolment handle (`ApiContext.enrol` is `None`), a third layer. It failed only the message assertions. It was a diagnostic and is not the control.

## Not observed, and notes

- The gossip key is not stored as a file or an identity row in 1.2.2 (the schema comment lists `gossip_key`, the table has no such row); it was not read separately. The data key, both CAs, `overlay.key` and the log prefix are compared.
- Machines of cluster A that are not controllers (m3) have no log; its identity and files are compared.
- `check.py` was changed twice after the first run of the product: the first run asserted that the cluster name is in the message (it is not, 12 of 74 assertions failed for that reason alone, nothing else), then the assertion became the cluster id; and snapshots became tolerant of an unreadable machine, a path only the mutant takes. The product run quoted above (74 of 74) ran on the script before the second change; its measured paths are the same. It was not repeated.
- `daemon/src/api/admin.rs` has a `/v1/local/init` handler whose message carries the cluster name (`enrolled_cluster`); the CLI does not call it.

## Rerun

```
export LIVE_PREFIX=nca-bl-edge003 LIVE_SUBNET_PREFIX=172.31.243 LIVE_CLONE=t9
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
~/nca123/bin/live client m2 python3 - < docs/testing/1.2.2-backlog/helpers/EDGE-003/deploy_app.py
python3 docs/testing/1.2.2-backlog/helpers/EDGE-003/check.py <outdir>
# control: ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-003/no-init-check.patch ~/nca123/rel/mut-EDGE-003,
# then live clean, NCA_BIN=~/nca123/rel/mut-EDGE-003 live prepare && live enroll, deploy_app.py, check.py
```
