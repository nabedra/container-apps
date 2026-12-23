# SEC-301: expectations, written before any run

Record: "Event payloads and deliveries never carry join tokens or keys" (invariant). Binary `~/nca123/rel/nca-f9505e7c` (sha256 starts `bc55bdb1`), source quoted from commit `f9505e7c`.

## Readings (the table of the README plus what no table covers)

| The record says | Read as | Source |
|---|---|---|
| "in-process and live runs on 3 Docker machines" | one live cluster of 4 Docker machines: 3 controllers (m1, m2, m4) and 1 worker (m3). The in-process half is run on the live cluster (INPROCESS.md); the record's "3 machines" are the 3 controllers, the worker is the fourth | INPROCESS.md |
| `machines.invite()` / `tokens.create()` as the places a join token appears | join tokens come only from `machines.invite()`; `tokens.create()` issues API keys (admin, read, infrastructure, deploy) | README row SEC-004, PYCOR-032 |
| `tokens.list()` shows value None | `cluster.tokens.list()`, and the raw `GET /v3/tokens` | v3.md |
| `cluster.watch()` | `cluster.watch()` unchanged | v3.md |
| "event log" | `GET /v3/events` read to its end through each of the 3 controllers | v3.md |
| "`apps.deliveries()` output" | **no table covers it**. v3 has no handler deliveries ("handler deliveries ... have been removed"); a handler is a job with `on`, and what it delivered is its runs. Read as `jobs.runs.list(job_id)` and `jobs.runs.get(run_id)` (raw `GET /v3/runs`), plus `webhooks.deliveries(id)` (raw `GET /v3/webhooks/{id}/deliveries`) | v3.md "Routes", the row of EDGE-019 |
| "NCA_EVENT dumps from handler pods" | the handler job's pod prints its `NCA_EVENT` to stdout; read with `jobs.runs.logs(run_id, attempt=n)` | v3.md, PYCOR-029 |
| "handler runs with sentinel API keys" | an infrastructure job (`on` capacity.needed, machine.idle, volume.*) gets a per-run `NCA_API_KEY`. The key is unknown to the harness unless the pod reports it, so the pod posts it to a capture endpoint in the client container of this cluster (plain HTTP inside the cluster's own Docker network); the captured value joins the sentinels. An ordinary event job has no key (README row PYCOR-029) | README row PYCOR-029, v3.md |
| "capacity.needed with joining above 0" | needs a `machine_scale` declaration when a responder exists; `joining` is the uses left on active worker invites (v3.md "Machine scale") | v3.md |
| "volume.create/attach/detach events" | `volume.*` events of a `persistent` volume with a responder (EDGE-012 row); answered by a host-side handler with an infrastructure key (REC-009 helper) | v3.md |
| Sentences about usage rows, prices, costs | none in this record | |

## Definitions fixed before the run

- **Sentinel**: a secret value this run knows. Classes: join tokens (`ncaj_`) issued by `machines.invite` (all enrolment invites, I1, the handler's own invites), API keys (the admin key of `nca init`, the keys of `tokens.create` for admin, read, infrastructure, deploy, every per-run `NCA_API_KEY` reported by a pod), and secret values (4 values set with `secrets.set`, one used as webhook signing secret, others as env of the handler jobs, as env of the volume app and as a file of the volume app). Tokens and keys are held in memory and in a file mode 0600 outside the repository; never printed.
- **Derived strings** of a sentinel, each scanned too: for a join token the strings inside its base64url JSON envelope (the bearer `nca_tok_<id>_<secret>` and its secret part, any string value of 12 characters or more); for an `nca_v1.<meta>.<secret>` key the meta and the secret segment; for a secret value its hex and its base64 and base64url forms.
- **Prefixes** scanned in every artifact: `nca_v1.`, `ncaj_`, `nca_tok_`.
- **Hit**: any occurrence of a sentinel, derived string or prefix in the raw bytes of an artifact item, or in any string of its parsed JSON (scanned after unescaping).
- **Artifact kinds** (each item scanned on its own):
  1. K1 event store through the API: `GET /v3/events` read from the beginning to its end through each of the 3 controllers (raw page bodies);
  2. K2 `cluster.watch()` stream from before the first scenario to after the last (every event as JSON);
  3. K3 the receiver's webhook bodies and headers (an HTTPS receiver in the client container, own test CA);
  4. K4 the NCA_EVENT dumps and all other output of the handler pods (run logs of every attempt of every run of the 3 infrastructure jobs);
  5. K5 daemon logs: `journalctl -u nca` of all 4 machines;
  6. K6 delivery and run records: `GET /v3/webhooks/{id}/deliveries` and `GET /v3/runs` with `GET /v3/runs/{id}` of every run, raw;
  7. K7 a backup file of each of the 3 controllers (`nca cluster backup`): raw bytes and, when it opens as SQLite, every text and blob cell.
- **Events scanned**: distinct event ids in K1 through the leader, equal to the other two controllers' and to the ones K2 saw.
- Time bounds are for waiting only: a wait that passes its bound ends the check with that condition reported not observed.

## Scenarios (one cluster, in this order; every state is read before the next step)

S0 setup. 5 machine containers are not needed: m1 init, m2 and m4 join as controllers, m3 is made at S2. Every join is made with an invite whose value this script holds. Webhook receiver and capture endpoint run in the client container; the test CA is in the system store of the 4 machines. Handler image (python slim + the SDK of this clone + `handler.py`) pushed to the fixture registry. Secrets set. Tokens issued for admin, read, infrastructure and deploy.
S1 floor event with joining above 0. I1 = `machines.invite(role="worker", max_uses=2, expires_in="1h")`. Then one deploy of: the 3 responder jobs, the webhook W (events `capacity.needed`, `machine.*`, `volume.*`, `app.*`, `route.*`) and `MachineScale(min=4, max=6)`. Expected: a `capacity.needed` with `reason` `"min"`, `joining` 2, `needed` 2, `room` 4, `machines` 0, within 60 s; a W delivery of it; a run of the capacity job on it that ends `succeeded`, whose log holds that event's NCA_EVENT, and which called `machines.invite` itself (one new worker invite whose value the pod reported).
S2 invite used. m3 joins as a worker with I1. Expected: machine active, `GET /v3/machine-scale` `joining` falls by 1.
S3 pending event with joining above 0. An app `sec301-big` that fits no machine (`reserved_cpu` 8, 2 pods). Expected: a `capacity.needed` with `reason` `"pending"` after the 30 s grace (bound 150 s), `joining` equal to `machine_scale.joining` read before it and above 0, `room` equal to `max - (workers + joining)`, `pending_pods` 2; W delivery; a handler run.
S4 `machine.idle`. `sec301-big` removed, scale redeployed as `MachineScale(min=0, max=6)`. Expected: one `machine.idle` for m3, no earlier than 5 minutes after the episode opens (bound 9 minutes after the redeploy); W delivery; a handler run. During the wait: tokens and events. Tokens: `tokens.list()` and raw `GET /v3/tokens`: every row's `value` and `bootstrap` None (or absent in raw), 0 of N rows carry one; `GET /v3/tokens/{id}` of an issued token carries no value. Event volume: apps are deployed (30 apps with `scale` 0), changed (env) and removed, repeated until the event log holds at least 250 events.
S5 volumes. m3 gets e2fsprogs and loop device nodes; app `sec301-vol` (one persistent volume of 64Mi, `requires` m3's label) deployed. Expected: `volume.create` and `volume.attach` events, each answered by the host-side handler with the infrastructure key; the pod runs. Then `machines.drain(m3)`: a `volume.detach` event, answered. Then the app is removed and the retained volume deleted (`volumes.remove`): a `volume.delete` event (reported when it appears, not required by the record). Expected for each volume event: W delivery and a handler run with its NCA_EVENT.
S6 collection and scan. Stop the watch, read K1 to K7, scan. Also: the key-set of every `capacity.needed`, `machine.idle` and `volume.*` payload compared with the documented list (reported, not a pass condition: a documented-fields difference is not a leak unless it matches the scan).

## Pass conditions of the product run (all of them)

P1 each of the following was observed: capacity.needed with `joining` > 0 (at least 2, one `min` and one `pending`); machine.idle (at least 1); volume.create, volume.attach, volume.detach (at least 1 each); each delivered to W and answered by a run of the matching job whose log holds its NCA_EVENT; at least 3 join tokens issued by `machines.invite` and at least 1 of them used for a join after S1; at least 1 per-run key captured for each of the 3 infrastructure jobs.
P2 events scanned >= 200 (distinct ids), artifact kinds with at least one scanned item >= 5, all of K1 to K7 read.
P3 hits: 0 in every item of every kind, for sentinels, derived strings and prefixes.
P4 `tokens.list()` and the raw list: `value` None / absent on every row, 0 rows with a value; no `GET /v3/tokens/{id}` carries one.
P5 the scanner works in this run: for each of K1 to K7, one item with a sentinel join token inserted in memory is flagged, and one with an API key; 14 of 14.

## Negative control

The mutant `mut-SEC-301` (`join-token-in-capacity-needed.patch`, built with `~/nca123/bin/mutant` at `f9505e7c`) adds one field `join_token` to the data of every `capacity.needed` the daemon commits (`daemon/src/state/shortage.rs`, in the block that sets `shortage_id` and `pending_since`); its value is the content of `/etc/nca/sec301-plant`, or `ncaj_MUTANT_NO_PLANT` when the file is missing. The control run writes I1's value into that file on the 3 controllers before S1 (so the mutated payload carries a real issued token) and runs the same `check.py` with stages S0 to S3 and S6 (the idle wait and the volume stage do not touch `capacity.needed` and are left out of the control; named here before the run). Expected: the scan reports hits of I1 in K1 (3 controllers), K2, K3, K4 (the NCA_EVENT dump of the capacity run) and the prefix `ncaj_` in the same places, and the check exits non-zero. The key-set comparison reports `join_token` as an unexpected field of `capacity.needed`. The control passes (as a control) when K1, K2, K3 and K4 are each flagged by the I1 value.

## Left out for another release

Nothing in the record concerns `usage.query`, `usage.costs`, prices or price sheets.

## Addendum written after the first part, before the second part (the first part's results are in `assets/SEC-301/product/`)

What the first part showed, and what is changed for the rest. The expectations above stay as they were; these are corrections of the harness, each named.

1. Attempt 0 (the first start of the check) stopped in its first minute: a deploy key needs an existing workload, so `tokens.create(scope="deploy", workloads=["app/sec301-x"])` was refused. Harness fault, one rerun with the app deployed first (`assets/SEC-301/product/run-attempt1-harness-fault.log`).
2. Volumes (S5). The product emits `volume.create` when the slot is first placed, and `volume.attach` only when the slot's disk is attached again, on a move; a drain of the only machine that matches the app's `requires` is refused (`409 conflict: evacuation is unsafe: pod main-0 has no room on any other machine`). S5 of the first part therefore saw `volume.create` and a late `volume.detach` and no `volume.attach`, and the job's run for the `create` event ended `skipped` because the host-side handler answered before the job's pod started. This is a wrong scenario of the harness, not a product fault. S5 is run again once, on the same cluster, as: m1 is made a second holder (`e2fsprogs`, loop nodes); app `sec301-vol2` (`requires` `sec301=vol`, a persistent 64Mi volume) starts on m3 (`volume.create`); m1 gets the label; a drain of m3 moves the pod to m1 (`volume.detach` on m3, `volume.attach` on m1); the app is removed and the retained disk deleted (`volume.delete`). The host-side handler answers a request only after the job's run for its event ended (at most 90 s), so each event gets a run of its job. The retained disk the first part left (`sec301-vol`) is deleted first.
3. Scanner. The first part's rule for the derived strings of a join token was "every string of 12 characters or more inside the envelope, key names included". Its results (`assets/SEC-301/product/result.json`): 175 hits, all of labels `join:*/part3`, `part4`, `part5`, in K1 (3 of 3 controllers' pages), K5 (1 of 4 logs) and K7 (9 of 270 items); those parts are the peer addresses (`<ip>:7400`) of the envelope, which events, logs and backups hold on their own (machine addresses), and are not secret. The whole tokens, the bearers, their secrets, the CA fingerprint, the API keys, the run keys, the secret values and the prefixes `nca_v1.`, `ncaj_`, `nca_tok_` had 0 hits in all 7 kinds. The rule is corrected for the second part: derived strings of a join token are its bearer, the secret part of the bearer and the CA fingerprint; peer addresses are not scanned. The first part's number is reported as it was. The second part scans the whole cluster again with the corrected rule, from event 1 (the watch starts at cursor 0), with the same sentinels (read back from the work folder, with the ones the pods reported).
4. The first part's S1 line "the webhook receiver got the event, signed" failed because the lookup used the header name `X-NCA-Signature` and the receiver sees `x-nca-signature` on the wire (283 of 283 bodies carry it). The second part counts signed bodies in all deliveries, case-insensitively.
5. P1 stays as written, over the whole event log: its line "every target event has a webhook delivery, a succeeded run and its NCA_EVENT in the log" will fail for event 293 (`volume.create` of the first part, run `skipped`); that is reported as it is. Three lines are added: one per type (capacity.needed, machine.idle, volume.create, volume.attach, volume.detach: at least one event with a webhook delivery, a succeeded run and its NCA_EVENT in its log), one for every target event after the start of the second part, and one for the signature headers.
6. The negative control keeps its plan (stages S0 to S3 and S6, same scanner as the second part).

## Addendum 2, after the second part, before the third

The second part's S6 took its backups with `nca cluster backup --out /root/sec301-<m>.db`, a name the first part had used: the command refused (exit 1) and the file copied out was the first part's backup (identical size, 307 event rows). Harness fault: K7 of the second part is the first part's three backups scanned with the corrected rule, not new snapshots. S6 is run once more on the same cluster (no scenario step) with one file name per start and a line that checks each backup command exits 0 (`assets/SEC-301/product-part3/`); its K7 is the reading of the fresh snapshots. Everything else of S6 is read again, with the log as it stands. In this third reading the lines about "after the start of the second part" count from event 0 and so repeat the strict line; they are not read separately.
