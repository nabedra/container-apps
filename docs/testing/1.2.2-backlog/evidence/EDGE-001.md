# EDGE-001 One-machine cluster needs no second machine

Tree: branch `bl/EDGE-001` on `d6e9195e` (`backlog/1.2.2`; the helpers and this note are the only additions). `daemon/src` at this commit differs from `4d75c7d5`, the commit the binary was built from, only in two strings (the worker refusal text in `api/v2/mod.rs` and a comment in `cli/mod.rs` now say `local-webhook`). Product binary `~/nca123/rel/nca-4d75c7d5`, `nca 1.2.2`, release build, sha256 `8ae177fbc02ef9ec3519714831399afa673635ca9193b4375d665182d5997b56`. Control binary `mut-EDGE-001`, sha256 `c294d99f4231d2cd5aee493cf976b17d5737405a52112a9e2039755c3d62001b`, a debug build of `4d75c7d5` plus `helpers/EDGE-001/two-acks-to-commit.patch` (deleted after the run).

Topology: one Docker machine (`nca-bl-edge001-m1`, systemd, 2 CPUs, 3 GB, its own inner Docker 26.1.5, address 172.31.245.11, host Docker 29.1.3), a client container at .30 (the webhook receiver), a registry at .29. The fixture makes four machines; `helpers/EDGE-001/up.sh` narrows its machine list to `m1` before `prepare`, so the other three machines never exist. The only cluster command is `nca init --name nca-bl-edge001 --advertise 172.31.245.11:7400` (no `--ingress` exists on `init`: the first machine is labelled `ingress=true` by `init`, and `nca machines` shows `INGRESS true`). The check runs on the WSL host with Python 3.13.18 and the SDK of this clone; reads use the SDK, the writes are raw HTTPS requests (see below). Host load average (`uptime`): product run 9.45 at the start (20:42:45) and 18.52 at the end of the check (about 133 s later); control run 24.76 at the start (20:46:25) and 14.15 at the end. The load of the laptop was high; the timings may include it.

## What the record means on 1.2.2

The reading table of the README was applied: `apps.deploy` is `cluster.deploy(App(...))`, `Cron(...)` is `Job(schedule=...)`, `crons.runs.trigger()` is `cluster.jobs.run(id)` (`POST /v3/jobs/{id}/runs`), the cluster webhook is deployed with `cluster.deploy(Webhook(...))`, and a persistent volume that is local to a machine is `Volume(type="local")`. The table does not spell out `trigger()` as `jobs.run`, nor "a surge of one": 1.2.2 has no surge setting, so the rule is read as the built-in single surge pod of a rollout. Both readings are mine and change no number.

## What was run

`helpers/EDGE-001/run.sh product OUT` makes a fresh cluster (`up.sh`), runs `check.py` once and removes the cluster. Every write below is one raw HTTPS request with a fresh connection (the TLS handshake is inside the time), `Authorization` from the fixture key file, trust only the cluster CA of the key, an `Idempotency-Key`, and the status of the answer kept. The time is `perf_counter` from before the connect to the end of the body. Raw HTTP was chosen because it is the write itself. The SDK calls `cluster.deploy`, `secrets.set` and `jobs.run` do not wait: `cluster.py` lines 231 to 233, `_secrets.py` line 57 and `_jobs.py` line 149 return the answer of the POST or PUT. That was read from the code; I did not time the SDK call of the write. The waiting forms were measured beside the writes: `Deployment.wait_ready` (built from the deploy answer) and `jobs.runs.wait`.

Steps, each with its status and time:

1. S1 deploy of `web` (busybox `httpd` on 8080, `health="/health"`, `Route("edge001.test", https=False)`, `scale=1`), then `GET /health` with `Host: edge001.test` at the machine's port 80.
2. S2 redeploy of `web` with `scale=2`.
3. S3 `secrets.set` of `edge-secret` and `hook-secret` (the webhook's signing key), then a `GET` of the first.
4. S4 rolling update of `web` (env `V` 1 to 2, a pod template change), with a sampler every 0.15 s plus the time of its own reads: the API's pods of `web` (`apps.pods`) and `docker ps -a` of the machine's Docker.
5. S5 deploy of `vol` with `Volume("data", type="local", size="64Mi")` at `/data`; the pod writes a random token, the check reads it with `docker exec cat` and finds the pod's own `read:` line in its log.
6. S6 deploy of job `manual`, of job `sched` (`* * * * *`) and of the webhook `hook` (`https://172.31.245.30:8443/hook`, events `run.*` and `app.*`, secret `hook-secret`).
7. S7 `jobs.run("manual")`, waited with `jobs.runs.wait`.
8. S8 the first scheduled run of `sched`, found by a thread that lists the job's runs every second.
9. S9 the receiver (`receiver.py`, HTTPS, in the client container, outside the machine) and its record of each delivery with the signature check.
10. S10 `nca cluster backup --out /root/edge001-backup.bin` (CLI, on the machine, local socket), and `GET /v3/backup`.

`nca --json machines` and `nca --json cluster status` run at the start, after every step and at the end (11 snapshots). The journal of `nca.service` is read at the end.

Setup outside the cluster commands, before S1: a throwaway CA and a receiver certificate (IP SAN .30) are made on the host, the receiver starts in the client container, and the CA is copied to `/usr/local/share/ca-certificates/` of the machine and `update-ca-certificates` is run there. Cluster webhooks are HTTPS only (`webhooks/mod.rs` line 275) and trust the system roots, so without this no delivery can reach any receiver. The daemon was not restarted; the first delivery used the new root. This is an operator action on the machine, not an `nca` command.

## Sentences of the criteria

- "after `nca init` only: the cluster is one machine": observed true. `nca machines` lists 1 row (`0000000000000001`, controller, leader, active, INGRESS true), `nca cluster status` lists `voter_ids` with 1 entry and `quorum_available` true, and so it does at all 11 snapshots (start, after S1 to S7, after S8 and S9, after S10, end). The leader was the same machine at every one. Cluster revision 0 at the start and 7 at the end (the 7 deploys). Raw tables: `machines-start.txt`, `machines-end.txt`, `cluster-status-start.txt`, `cluster-status-end.txt`.
- "each command listed answers within 2 s with success": observed true for every command. Seconds from the call to the answer, load average 8.8 to 18.1 during the run:

  | Command | Status | Seconds |
  |---|---:|---:|
  | S1 deploy `web`, health and Route | 200 | 0.031 |
  | S2 redeploy, `scale=2` | 200 | 0.017 |
  | S3 `secrets.set` `edge-secret` | 200 | 0.014 |
  | S3 `secrets.set` `hook-secret` | 200 | 0.011 |
  | S4 rolling update | 200 | 0.021 |
  | S5 deploy `vol` (local volume) | 200 | 0.024 |
  | S6 deploy job `manual` | 200 | 0.034 |
  | S6 deploy job `sched` | 200 | 0.029 |
  | S6 deploy webhook `hook` | 200 | 0.014 |
  | S7 `jobs.run` | 201 | 0.057 |
  | S10 `nca cluster backup` | exit 0 | 0.878 |
  | S10 `GET /v3/backup` | 200 | 0.147 |

  The 36 answers the check recorded (the 12 above, the secret read, the volume list, and the 22 CLI calls of the snapshots) took 0.878 s at most, the 22 snapshot calls 0.31 s at most. Nothing waited. The waiting forms, from the answer of the write: `wait_ready` of S1 2.03 s, of S2 2.01 s, of S4 87.57 s, of S5 12.03 s (the portless pod needs 10 s of health); `jobs.runs.wait` of the manual run 6.07 s. These include the poll interval of the SDK (about 1 s).
- "none answers `unavailable`": observed true. 0 of 36 recorded answers contain `unavailable` or are a 503, the 361 reads of the sampler during S4 raised no error, and the journal of `nca.service` (57 lines) has 0 lines with `unavailable`. One thing that is not an `nca` answer: the first request through the ingress, right after `web` was ready, got HTTP 503 and the next one, 0.52 s later, got 200 `ok`. The body of that 503 was not kept, so I cannot say what it said.
- "every write commits on the one voter, and the work it starts completes on that machine": observed true for what was run. Every write was answered 2xx; the pods of `web` (2, then 2 of the new generation), `vol` (1) and the job attempt of the manual run all name machine `0000000000000001`.
- "an `apps.deploy` with a `health` path and a `Route`": observed true. S1 is above; `web:0:27` ready after 2.03 s; `GET /health` with `Host: edge001.test` through the machine's ingress returned 200 `ok` on the second try, 0.52 s after the deployment was ready.
- "a redeploy with a larger `scale`": observed true. S2; 2 pods ready on the machine, `web:0:27` and `web:1:34`.
- "a rolling update with a surge of one ... the rolling update ends with at most one surge pod": observed true. 368 samples (361 after the update call), median gap 0.239 s, longest gap 0.951 s, so at least once a second. Two generations were seen. The most pods of the app that were neither stopped nor failed was 3 (the 2 wanted plus one), counting draining pods, in every sample; the most containers running at once on the machine's Docker was 3. The roll, in seconds after the update call: surge pod `web:0:42` pending at +0.1, ready at +1.1; old `web:0:27` draining from +11.7 and gone at +42.7 (31 s of draining); surge `web:1:49` pending at +42.7, ready at +44.5; old `web:1:34` draining from +54.8 and gone at +87.6 (32.8 s). The deployment was ready 87.57 s after the answer. The draining took about 30 s per pod; that matches the default `stop_timeout` of 30 s for a process (`httpd` run by `exec`) that may ignore SIGTERM, but I did not check the container's events, so the cause is not established. Afterwards 2 pods, both generation 2, both ready, on the machine.
- "`secrets.set`": observed true. Two sets, 200 in 0.014 s and 0.011 s; `GET /v3/secrets/edge-secret` returns `{"name","version":1,"updated_at"}` and not the value (the check also tests that the value is absent).
- "an app with a persistent volume (local, no volume handler)": observed true. `vol` deployed in 0.024 s and ready after 12.03 s; the volume list shows type `local`, backing `local`, `external_id` null, 67,108,864 bytes, state `available`, machine 1; the container's mount is a bind from `/var/lib/nca/volumes/vol/data/main/0.v-1f442ed3962ff36b`. The token the pod wrote was read back with `docker exec cat /data/note.txt` and appears in the pod's log as `read:<token>`.
- "a cron run started with `crons.runs.trigger()`": observed true as `jobs.run`. 201 in 0.057 s, the run ended `succeeded` 6.07 s after the answer on machine `0000000000000001` (attempt 1, `pending_ms` 824, exit 0), and the run's log holds `manual-run-ok`.
- "a scheduled cron occurrence ... records a run within 60 s of its time": observed true. `sched` (`* * * * *`, UTC) was committed at 19:44:53.866; its first occurrence was `scheduled_at` 19:45:00.000, the run was created 0.697 s after it, the check's thread first saw it 1.269 s after it, and it ended `succeeded` (trigger `schedule`).
- "a cluster webhook delivery ... the webhook receiver gets a delivery": observed true. The receiver in the client container got 2 deliveries from source 172.31.245.11 on path `/hook`: `run.started` (delivery id `hook:30`) 0.13 s after the check began to look, `run.succeeded` (`hook:31`) about 5 s later; both signatures verified with the secret (HMAC-SHA256 of `<t>.<body>`).
- "`nca cluster backup` writes a file": observed true. Exit 0, `backup written to /root/edge001-backup.bin (868416 bytes)`, 868,416 bytes, and the last 64 bytes start with the magic `nca-backup-file\n`. `GET /v3/backup` returned 200 with the same 868,416 bytes in 0.147 s. The file is not committed.
- "afterwards every pod is ready within 120 s": observed true. Ready after the answer of the write: S1 2.03 s, S2 2.01 s, S4 87.57 s, S5 12.03 s (limit 120 s). At the end `web` has 2 pods and `vol` 1, all `ready`, all on machine 1 (`cluster status`: 2 apps, 3 pods). The slowest, S4, is 73 percent of the limit; see the draining above.
- "no command waits for a second machine or for a quorum larger than one": observed true by the times above; no command took more than 0.878 s and none ended in a time-out.

## Negative control

`helpers/EDGE-001/two-acks-to-commit.patch` adds to `RaftHandle::write_entry_at` (`daemon/src/raft/mod.rs`), after `confirm_quorum`: if the file `/var/lib/nca/edge001-two-acks` exists and the membership has fewer than 2 voters, the write is refused with `unavailable: no quorum: a write needs 2 acknowledgements to commit, the cluster has 1 voter`. It is not a counter of acknowledgements: it refuses when the voter count is below 2, which is what a rule "2 acknowledgements to commit" means on one voter. It is conditional on the marker file so that `nca init` can finish: I did not try the unconditional variant. The control run is `run.sh control`: the cluster is made and initialised with this build, `check.py` creates the marker file on the machine after init and before S1 (the only difference from the product run, `EDGE001_MODE=control`), and the same checks are judged.

Result (`assets/EDGE-001/control/`): 16 of 21 checks fail, the first deploy among them. S1 answers HTTP 503 in 0.027 s with `{"error":{"code":"unavailable","message":"no quorum: a write needs 2 acknowledgements to commit, the cluster has 1 voter"}}`; so do S2 to S6 (9 writes in all, 0.009 to 0.028 s). Nothing is committed (the secret read is 404, the end check finds no app, `web` is not found), no receiver delivery, no scheduled run in 209 s of waiting. It fails fast and does not wait. The journal has 3 lines `leader task pass failed: unavailable: no quorum: a write needs 2 acknowledgements ...` (the leader's housekeeping, one a minute). What still passes: the start check and all 11 snapshots (one row, one voter), `nca cluster backup` (0.242 s, 852,032 bytes) and `GET /v3/backup` (a backup is not a Raft write), and the time check (the 503s are fast). Product run: 35 of 35 checks pass.

## Not observed or not as asked

- A first attempt of the product run stopped at S8: my parser of the run time did not accept integer milliseconds (a bug of `check.py`, fixed to read both). Its log is in `assets/EDGE-001/first-attempt/check.log`; S1 to S7 and S9 had passed there with the same values (S4 ready after 86.2 s, S1 0.032 s). I discarded that run and took the full run reported here, from a fresh cluster, as the one run; nothing else was changed in the check between them.
- The SDK write calls were not timed; the raw requests were (see above). The SDK's own retry on `unavailable` is therefore not part of the numbers.
- The cluster webhook needed a trusted throwaway CA on the machine (see above). A receiver whose certificate the machine's roots already trust was not run.
- Only the CLI backup was written to a file on the machine; a backup through a remote context was not run beyond `GET /v3/backup`.
- One rolling update, at `scale=2`, one machine and one pod shape. The cause of the 31 s drain was not examined.
- The body of the one 503 from the ingress was not kept.
- The control is a variant that applies after init (marker file) and refuses on the voter count; a build that really counts acknowledgements was not made. It is a debug build, the product a release build.
- Timings are under a laptop load of 9 to 25 (other agents run clusters at the same time).

## Rerun

    export LIVE_PREFIX=nca-bl-edge001 LIVE_SUBNET_PREFIX=172.31.245 LIVE_CLONE=t4 NCA_BIN=/home/dev/nca123/rel/nca-4d75c7d5
    bash docs/testing/1.2.2-backlog/helpers/EDGE-001/run.sh product OUT_DIR     # fresh cluster of 1 machine, check.py, clean up; exit 1 when a check fails
    # control: ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-001/two-acks-to-commit.patch ~/nca123/rel/mut-EDGE-001 4d75c7d5
    bash docs/testing/1.2.2-backlog/helpers/EDGE-001/run.sh control OUT_DIR

Raw data: `assets/EDGE-001/product/` and `assets/EDGE-001/control/`: `check.log`, `results.json` (every answer with status, seconds, load average; every snapshot; the notes of S4, S5, S8, S9 and the journal), `raw/S4-samples.json.gz` (every sample of the roll), `raw/journal.log.gz`, `binary.sha256`, `env.txt`, `up.log`; `first-attempt/check.log` for the stopped first attempt.

## Verdict

PASS. Every item of the record ran on a cluster of one machine, each write answered within 0.1 s and the backup within 0.9 s (limit 2 s), none with `unavailable`, with one voter in all 11 snapshots, at most one surge pod and everything ready within 88 s. The control that needs two acknowledgements answers the first deploy with `unavailable`. The one 503 in the run is the ingress half a second after the first pod became ready, inside the 5 s the rubric gives the ingress to follow (COR-081).
