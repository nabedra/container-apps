# COR-124 expectations (written before the counted run)

Record: `nca cluster backup -o FILE` on any controller of a healthy cluster writes one copy of the committed state at a
single log index. Pass: simulated cluster of 3 nodes, 20 seeds, and the live cluster; 3 revisions, then the backup through
a standby (other seeds: a follower voter) while one client sends `cluster.deploy(a, b)` every 100 ms, each call changing
the `scale` of both apps and a route of one; restore FILE on a fresh machine; the backup exits 0; the restored histories
hold every revision acknowledged before the command started; for the restored revision R the app list and each app's
declaration equal history entry R exactly; every concurrent deploy succeeds; no pod changed container during the backup.

## Readings (the README table has no row for these; the names of 1.2.2 are used)

- "Simulated cluster of 3 nodes, 20 seeds" is run on the live cluster (decided for the run, `INPROCESS.md`). The cluster
  has 4 controllers: 3 voters and 1 standby (`role` of `nca status`: `voter` x3, `standby` x1), so that both sources named
  by the record exist. The record's "3 nodes" is read as the 3 voters; the standby is a fourth controller. No worker: the
  record's worker sentence is a remark, not a criterion. A fifth machine, never part of the cluster, is the fresh machine
  every seed restores on (reset with `nca uninstall --purge` and `nca install` between seeds).
- 20 seeds = seeds 1..20 of `random.Random(seed)`. Odd seeds back up through the standby (10 seeds), even seeds through a
  follower voter (10 seeds; which follower is drawn). The drawn values per seed: the follower, the controller the client
  talks to, the number of 100 ms ticks before the command (3..12) plus a phase (0..100 ms), and the tail (0.2..0.6 s)
  the client keeps sending after the command exits. They are in `seed-NN.json`.
- "Run on any controller" is `nca cluster backup -o FILE` as typed on that controller (current context `local`, the
  controller's own socket, `POST /v3/local/backup`). The remote form (`--context`, `GET /v3/backup`) is not part of the run.
- The restore authority is a separate file that `nca init --restore` needs; it is fetched from a voter (the standby refuses
  `restore-authority` with `unavailable`). It is not the backup under test.
- "Revision" is the cluster revision (`Deployment.revision`, `Revision.id` of `GET /v3/apps/{id}/history`). "The restored
  revision R" is `revision` of `GET /v3/cluster/status` of the restored cluster. "History entry R" of an app is the entry
  of `GET /v3/apps/{id}/history` whose `id` is R. "The app declaration" is `GET /v3/apps/{id}` without its `version`
  field (the row version, not a declaration field; its value is recorded); the history entry's `spec` has no `version`.
- Apps of a seed: `c124sNNa` (port 8080, `httpd`, one route `sNN.cor124.test` with path `/k<k>`, `https=False`) and
  `c124sNNb` (no port, idle loop). For deploy number k: `a.scale = 2 + k % 3`, `b.scale = 2 + (k + 1) % 3`, route path of a
  `/k<k>`. Deploys k = 0, 1, 2 are the 3 revisions; the client then sends k = 3, 4, ... Both apps change on every deploy, so
  every revision of a seed is an entry of both histories. A witness app `c124w` (scale 2, idle, never redeployed) runs
  during all seeds. Routes are `https=False`: no certificate is requested for a made-up domain.
- The client is one SDK `Cluster` object in one thread: the next call starts at the later of the previous start + 100 ms
  and the previous call's end. Calls do not overlap each other; they overlap the backup. A call that raises is a failure
  (no retry in the check; the SDK's own retries are not disabled). A call takes about 40 ms on an idle host and longer
  under load (225 ms median in a one-seed shakedown at load 14, seed 99, not counted), so the period is 100 ms only when the
  host allows it. The achieved gaps (median, maximum) are reported per seed and are not judged.
- "Acknowledged before the command started": a deploy whose call returned before the instant just before `docker exec ... nca
  cluster backup` was spawned (host clock, one host).
- "No pod changed container during the backup": the persistent pods are slots 0 and 1 of a and b (their scale is always at
  least 2) and every pod of the witness. For them: same container ID, `StartedAt`, `RestartCount` and state `running` in a
  `docker inspect` on each of the 4 machines before the first concurrent deploy and after the client stopped (so over the
  whole of the backup and the deploys), and no Docker event `create`, `start`, `die`, `kill`, `stop`, `restart`, `destroy`
  or `oom` for their container names over that interval. Slots 2 and 3 of a and b come and go with the scale cycle 2..4 on
  purpose; their events are counted and not judged.

## Expectations per seed (all must hold; a seed passes when every line holds)

1. The three initial deploys and the client's deploys: every call returns, `action` is `updated` (the first: `created`), no
   exception; the returned revisions are strictly increasing by 1 across the seed's calls.
2. `nca cluster backup -o FILE` exits 0 and the file exists, mode 0600.
3. `nca init --restore` on the fresh machine exits 0 with the backup and the authority of a voter.
4. Restored `GET /v3/apps`: exactly the three apps `c124sNNa`, `c124sNNb`, `c124w` (apps of earlier seeds were removed
   before; none is in the file). Every list item equals `GET /v3/apps/{id}` of the same app (without `version`).
5. Every revision acknowledged before the command started (the three initial and every client deploy that returned before
   it) is an entry of the restored history of a and of b, with `spec` equal to the source's entry of the same ID (read from
   the source at the end, whole JSON object, including `resolved_images` and `created_at`) and with the `scale` and the route
   the deploy sent (a: scale and `/k<k>`; b: scale).
6. `R >= ` the largest revision acknowledged before the command, and `R <= ` the largest revision returned to a call that
   was sent before the command exited (no revision from the future).
7. For R: the restored declaration of a (get and list) equals the entry R of a's restored history exactly, and the same for b
   (both apps have the entry R). The route path of a gives k; the deploy with that k returned revision R; `a.scale == 2 + k % 3`
   and `b.scale == 2 + (k + 1) % 3` (the two apps agree on one deploy). The witness equals its one history entry.
8. The restored history of each of a and b is exactly the source's history cut at R: the same IDs (those <= R, nothing
   later), each entry equal to the source's (no entry missing, none partial: a prefix of the committed writes).
9. Persistent pods: unchanged and no event, as defined above.
10. At least 1 client call overlapped the interval of the command (its call began before the command exited and ended after
   the command started), counted per seed; the counts are reported, a seed with 0 overlaps is reported as such and not
   failed (the backup takes about 0.13 s and a call about 40 ms; the overlap is a measurement, not an expectation of this
   record's text).

## The control

Added after the product run and the first control run, before the second control run started: the first control
(`backup-not-one-index-v1-resource-table.patch`, written for the text below) copied the app rows of the `resource` table.
`GET /v3/apps` does not read them: it reads `app_decl` (`daemon/src/state/deploy.rs`, `DECL_COLS`). That run changed no
byte of what the check reads: 360 of 360 checks held. That is a fault of the control (the wrong table), not a result about the
product. The second control, `backup-not-one-index.patch`, copies `app_decl` instead and is run once with the same script and
seeds. Both runs are kept in the evidence.

`backup-not-one-index.patch` (daemon, `cluster::backup`): after the `VACUUM INTO`, 400 ms later, the app rows of the `resource`
table (the current declarations) are copied again from the live state into the copy; the history (`revision_v2`) stays at
the first instant. This is the failure the record names: a copy that mixes two points of the log. The same script, the same
seeds and the same fleet size on a fresh cluster of mutant binaries. Expected: lines 4 or 7 or 8 fail in the seeds in which
a client call commits during the 400 ms (the declarations then run ahead of entry R); the other lines still hold.
