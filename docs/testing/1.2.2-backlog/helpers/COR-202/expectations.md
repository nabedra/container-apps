# COR-202: expectations, fixed before the first counted run

Record: "Any trusted controller accepts reads and writes" (use-case). Product binary `nca-77423c0a`. Cluster: the fixture's 4 machines,
controllers m1, m2, m4 (all voters; the leader is read from `cluster.status().leader_id`, not assumed) and worker m3. No sentence of the
record is about `usage.query`, `usage.costs`, prices or price sheets, so none is left out for release 1.2.3.

## Reading of the record

- "In-process 3-controller cluster, 10 seeds": run on the live cluster (run-wide decision in `INPROCESS.md`): seeds 1 to 10, each one a
  full scenario on its own app, job and secret ids (`c202-sNN-...`) with its own rotated order of entry controllers (the 6 orders of
  m1, m2, m4 are drawn from the seed: `random.Random(seed)`), its own order of the three writes at each entry and its own pauses of 0
  to 300 ms between calls. A seed is NOT a fresh cluster here (one cluster serves all seeds; each seed measures revisions as a
  difference from its own start). The seeds run one after the other, because the cluster revision is cluster-wide. Seeds use `scale=0`
  apps (no pod matters). `NCA_FULL=1` does not exist in this harness: all 10 seeds always run.
- "a live run on three Docker machines": seed 0, the live seed, is the same scenario with `scale=1` apps whose pods really run
  (busybox `sleep`), and the job runs really execute (busybox `true`) on the machines. The cluster has 3 controllers plus 1 worker (4
  machines), not 3. The three entry controllers are the three controllers.
- Names of 1.1 read on 1.2.2 (README table of the backlog): `apps.deploy` is `Cluster.deploy(App(...))`; `crons.runs.trigger` is
  `jobs.run(job_id)` of a manual `Job` (deployed once per seed through the leader before the measured part, as setup; it is not one of the
  counted writes); `secrets.set`, `apps.list`, `apps.get`, `cluster.status` are unchanged; the stale `expected_revision` is a stale
  `if_version` (`If-Match` with a resource version) on `apps.remove`.
- Not covered by a table: "the cluster revision advances by exactly the number of distinct writes". The specification kept by
  `docs/api/v3.md` (`v2.md` 10.3) says the cluster revision counts declarative commits only (a deploy that is not a no-op, a removal, a
  rollback) and "not secrets ... trigger". So the sentence is read as: the revision advances by exactly the number of distinct deploys
  (3 per seed), and "no write committed twice or lost" is judged for the secret and the run by their own counters (E5). The literal
  reading (9 per seed) is reported as it comes out; it is expected to be false for secrets and runs by design.
- Not covered by a table: "the leader's history". Read as what is read at the leader's endpoint: `apps.history`, the event log
  (`app.created`, `run.started`, `run.succeeded`) and the run list, and for the secret the secret's version and the audit line.

## Expectations (each is counted over every seed; no bound is changed after a failure)

E1 `leader_id`. Every `cluster.status()` read in the campaign (3 at the start of each seed, one at each controller in each read-back
   set, 3 at the end) reports the same leader id, and it is the id of one of the three controllers. Also every `voter_ids` has the
   three controllers and `quorum_available` is true.
E2 Writes. In each seed, each entry controller E (the only endpoint of a `Cluster` built with E's URL) does: one `deploy` of one
   distinct app, one `secrets.set` of one distinct secret, one `jobs.run`. All 9 return success. For every write the SDK wrote exactly
   1 request line of the write (method and path of the call), to the address of E and to no other address, the answer was one HTTP
   status in 200..299, never a 3xx and never a 503 or an `unavailable`/not-leader error text. The 3 entries cover the leader and both
   followers (which one is the leader is logged).
E3 Read-after-write. After each write (answered at time t), reading through E and through the other two controllers: the first read
   that shows the written content is at most 5 s after t, for each of the 3 controllers, for each of the 9 writes of the seed.
   Content: deploy: `apps.get(id)` has the declared `id`, `image`, `command`, `labels`, `scale`; `apps.list()` holds the id exactly once;
   `cluster.status().revision` is at least the revision the deploy answered. Secret: `secrets.get(name)` has the version and
   `updated_at` the write answered; `secrets.list()` holds the name once. Run: `jobs.runs.get(run_id)` has that `id`, the `job_id`,
   `trigger` `manual`; `jobs.runs.list(job_id=...)` holds the run once. The first-hit delay of every read set is recorded.
E4 Revision. In each seed the revision read at the leader after setup, B, becomes B+3 after the 9 writes (3 deploys, each answering
   revision = previous + 1), and all three controllers read B+3 (within the 5 s). The 3 invalid writes, the 9 refused writes of the
   read key and the foreign-key attempts leave the revision unchanged.
E5 Once, none lost. For each seed and each entry: `apps.history(app)` read at the leader has exactly 1 entry whose id equals the
   revision the deploy answered; the event log read at the leader holds exactly 1 `app.created` for the app; `jobs.runs.list(job_id)`
   at the leader holds exactly 1 run, the one returned, and its events are exactly 1 `run.started` and 1 `run.succeeded` for that run id
   (the run ends within 120 s); `secrets.get(name).version` is 1 at the leader and the journal of the entry machine holds exactly 1
   line `audit action="secret.set" subject="secret/NAME" outcome="ok"` and the journals of the other two controllers none.
E6 Invalid writes. Per seed, three invalid writes are sent to each controller as raw HTTP and as SDK calls: (a) a deploy whose app
   id is not a DNS label, (b) a deploy whose env refers to a secret that does not exist, (c) a removal with a stale `If-Match` (the
   first version of an app that was redeployed once). The leader's answer is the reference; the answers of the other two have the
   same HTTP status, `code`, `path` and message (request ids removed), and the SDK raises the same class. Expected from the leader
   (seen once in a throwaway look before the run): (a) 400 invalid, (b) 400 invalid, (c) 409 conflict. No 3xx and no 503. The SDK
   refuses (a) itself before sending (a local `ValidationError`, 0 request lines): that case is judged on the raw answer only.
E7 Read key. One `read` key, issued at the start. Per seed, at each of the 3 controllers it is refused a deploy, a `secrets.set` and a
   `jobs.run`: 9 calls, every one raises exactly `ForbiddenError` (status 403, code `forbidden`) after 1 request line, and nothing is
   created (no app, no secret, no extra run, same revision). The same key makes the reads `cluster.status`, `apps.list`, `apps.get` at
   each controller (so the key is valid and the refusal is about the scope).
E8 Negative control (the record's): a key from another cluster (a single-machine cluster `m5` of its own, own CA) at each of the 3
   controllers. (i) Raw HTTPS trusting this cluster's CA with the foreign key as bearer: `GET /v3/cluster/status`, `GET /v3/apps`,
   `POST /v3/deploy`, `PUT /v3/secrets/NAME`, `POST /v3/jobs/JOB/runs` are each answered 401 `unauthenticated` (not 2xx), and nothing
   changed (revision, apps, secrets, runs). (ii) The SDK with the foreign key (its own CA is its trust anchor) raises an error at each
   controller on its first call (TLS verification or `AuthenticationError`) and writes no request line to the cluster beyond the
   handshake.
E9 Negative control by mutant (`mut-COR-202`, `follower-accepts-read-key.patch`: a follower lets a `read` key past the scope gate).
   The same check on the mutant must fail E7 at the two followers (writes accepted; refused count 3 of 9 per seed) and pass E1 to
   E6. It is judged on the same expectation text as the product.

Equal means: the same value for a field, or canonical JSON equal after removing request ids. Times are wall clock of the host; the
load average is recorded at the start and the end of every seed.
