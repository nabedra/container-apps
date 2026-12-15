# EDGE-003: init or join on an enrolled machine is refused

Three runs, in order: the first run (attempt 1, binary `nca-a725db55`), the fix (PR #170, message names the cluster by name and id), and the rerun (attempt 2, binary `nca-7b0a9d6d`, sha256 `5ee5a38aa90a82be09c54eb9844fa70567b29054f3e1c89c0d758673baa08b87`, daemon 1.2.2, branch `bl/EDGE-003-clean` at `ec300041`, whose `daemon/src` equals that of `7b0a9d6d`). The record is read without a table entry: `/v2` is `/v3`, an "admin token" is an API key of scope `admin`.

Topology of each run: the four-machine live fixture (controllers m1, m2, m4, worker m3, cluster A) with an app `edge003-app` of 3 pods (on m1, m2, m3), plus a one-machine cluster B (x1, same network) and a one-machine restored cluster (x2, restored from a backup of B with its restore authority; the restore keeps B's id and name). x1 and x2 are extra machine containers of the same image as the live machines. Load average was 14 to 16 during the product rerun, 12 to 19 during the control (`uptime` is in the run logs).

## What was run

`helpers/EDGE-003/check.py` takes a snapshot of m1, m2, m3, m4, x1 and x2 twice at rest (to find what drifts: only `worker_authorization_lease`, excluded), runs 14 refused commands, waits 15 s and takes the snapshot again. A snapshot holds: sha256 of `/var/lib/nca/tls/*`, `/etc/nca/config.json` and `/var/lib/nca/overlay.key`; the file names of `/var/lib/nca`; sha256 of every row of the `identity` table of `local.db` (cluster id, machine id, address block, data key, both CA keys and certificates, install id, ...); the raft log (index, term, entry) up to the last index before the commands; `nca status`, `nca machines`, `nca token list`; the inner Docker container ids with their start times; the daemon's PID and restart count, its listening TCP and UDP ports and `nca*` processes. Raw output: `assets/EDGE-003/product/` and `assets/EDGE-003/mutant/` (`run.log`, `commands.jsonl`, both snapshots, `results.json`). Command output is filtered at the source: anything shaped like an API key, join token or private key is replaced before it is written, and the script fails if one is left in its output files (assertion `no key or token in the output files`).

The 14 commands: the record's three (`init --name other --advertise ...` on m1; `join` on m2 with a fresh controller token of cluster A and with a fresh controller token of cluster B), and eleven that vary state and flags: init with every flag (`--admin-san --pod-cidr --machine-prefix --reserve-* --save-context`) on m1; init with `--restore`, `--restore-authority` and its sha256 (a real backup) on m1; init on m2 (enrolled by join) and on m3 (worker); join on m3 with a worker token and `--ingress --admin-san --reserve-cpu`; join on m4 with a worker token of B and `--reserve-memory`; join on m1 (the init machine) with B's token; init and join (with A's token) on x1; init and join (with A's token) on x2 (restored). The worker cases run after its pod runs (assertion `worker m3 runs a pod before the commands`).

## First run (attempt 1, `nca-a725db55`)

74 of 74 assertions held on the then-current assertions, which required the cluster id in the message and only reported the name. All 14 commands exited 1 and changed nothing. The messages carried the cluster id and no name (`... belongs to cluster <id>; ...`, 0 of 14 with the name). That met the record's wording "naming the cluster" only through the id. The first control mutant (without the already-initialised tests of `api/v2/local.rs` and `cluster::init`) still refused every command with `enrolment is not available on this daemon`, because an enrolled daemon has no enrolment handle: a third layer, so the final control also gives the handle (see below). Those first-run logs were replaced by the rerun's; the first-control logs remain in `assets/EDGE-003/mutant-layer1/`.

## Fix

PR #170: the refusals of `/v3/local/init` and `/v3/local/join` read `this machine already belongs to cluster "NAME" (id ID); nca init does not start another cluster here` and `this machine is already enrolled in cluster "NAME" (id ID)`; a worker without its first view yet gives the id only.

## Rerun (attempt 2, `nca-7b0a9d6d`), sentence by sentence

76 of 76 assertions hold. The assertions were not loosened: the message assertion is now stricter (exact `cluster "NAME" (id ID)` for the machine's own cluster, name and id each checked as well).

1. Every command exits non-zero: 14 of 14 exit 1, in at most 2.0 s (the join on m2 with A's token; the rest 0.0 to 0.1 s).
2. The message names the cluster the machine belongs to: 14 of 14 messages contain exactly `cluster "NAME" (id ID)` of the machine's own cluster: `"nca-bl-edge003"` `581adfa7-dd09-45ef-afef-89bc7c72a82c` on m1 to m4 (m2 offered B's token and still names A; worker m3, with a pod running, gives name and id for both init and join), `"nca-bl-edge003-other"` `ae984866-96fb-4895-a8db-d514d6b5100b` on x1 and on the restored x2.
3. Nothing changes, files: sha256 of `tls/ca.pem` (the other certificates are in `local.db` in this version), `/etc/nca/config.json` and `overlay.key` equal before and after on all 6 machines (3 files each).
4. The cluster id, machine ids, data key, CA keys, address block: 21 identity rows (18 on the worker) hash-equal on all 6 machines; `nca status` cluster id and machine id equal; `nca machines` (id, address, role, state) equal. The replicated log prefix is equal: m1 entries 0..66 (67 entries, sha256 `6ef000c94376`), x1 0..30, x2 7..15, same hash after (the log of m3 is empty).
5. Admin tokens, join token use: `nca token list` of cluster A (6 entries, `uses_left` [0, 0, none, 1, 1, 0], the admin key has none) and of B ([none, 1, 1]) is identical before and after. The four fresh tokens offered up to three times each keep `uses_left` 1.
6. No second consensus group: daemon PID and restart count unchanged on all 6 machines (m1 506, x1 285, x2 280), listening ports unchanged (m1 14 before and after), the same `nca` processes, no new file in `/var/lib/nca`, voters unchanged.
7. Running containers keep running: 3 app pods plus caddy and its resolver on m1, the same on m2, 1 pod on m3: container ids and `StartedAt` equal on every machine, 3 of 3 pods running after.
8. Whichever token and flags: covered by the 14 commands (own cluster token, other cluster token, controller and worker tokens, init with all flags, `--restore`).
9. The enrolment states of the spec: initialised (m1, x1), enrolled by `nca join` (m2, m3, m4), restored (x2) are each refused for both commands.

## Negative control

`helpers/EDGE-003/no-init-check.patch` (15 changed lines), built with `mutant` from `7b0a9d6d` to `mut-EDGE-003` (sha256 `f5d09af54de4e3aa06a69608a6b6a887b01f664ef679ed443b01554e092e8e35`): removes the `ctx.cluster` tests of `api/v2/local.rs` `init` and `join`, the `MACHINE_ID` test of `cluster::init`, the early return of `cluster::join`, and gives an enrolled daemon the enrolment handle (`enrol: None` in `lib.rs`). Same check on a freshly built cluster with that binary (`assets/EDGE-003/mutant/`): 57 assertions fail, 19 hold. `nca init --name other` on m1 exits 0 (`initialised cluster c5cee78b-...`), and the cluster id of m1 goes from `b9a7b70c-4541-4da1-8a5e-a4a4e7de8315` to `32f341f8-54fd-4ab1-8a26-1b36c8aa806e` after the three inits (line `FAIL m1 cluster id, machine id, role, voters, machines unchanged`). Also changed: identity rows and `overlay.key` of m1, its log prefix (67 entries before, 15 after), both token lists (m1's from 6 to 1 entry, B's from 3 to 1), m2 joined cluster B and then initialised its own, one pod container is gone (2 of 3 running).

## Not observed

- The gossip key is not stored as a file or an identity row in 1.2.2 (the schema comment lists `gossip_key`, the table has no such row); it was not read separately. The data key, both CAs, `overlay.key` and the log prefix are compared.
- The case "a worker that has not received its first view yet gives the id only" was not exercised, by design: the worker cases ran after its pod ran.

## Rerun

```
export LIVE_PREFIX=nca-bl-edge003 LIVE_SUBNET_PREFIX=172.31.243 LIVE_CLONE=t9
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
~/nca123/bin/live client m2 python3 - < docs/testing/1.2.2-backlog/helpers/EDGE-003/deploy_app.py
python3 docs/testing/1.2.2-backlog/helpers/EDGE-003/check.py <outdir>
# control: ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-003/no-init-check.patch ~/nca123/rel/mut-EDGE-003 7b0a9d6d,
# then live clean, NCA_BIN=~/nca123/rel/mut-EDGE-003 live prepare && live enroll, deploy_app.py, check.py
```
