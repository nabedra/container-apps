# COR-030 expectations (written before any run, not edited after one)

Record text, binding (`python3 ~/nca123/bin/show.py COR-030`):

> SPEC: `cluster.apps.rollback(app_id, revision)` (`nca app rollback APP REV`) commits the earlier declaration as a new
> revision (the revision, history and `expected_revision` rules are COR-204's) and rolls the app's pods out as an update
> of that app; no other app changes. A persistent or shared volume that REV no longer declares is retained (volume
> `retain` true) or removed (`retain` false) as when the declaration is redeployed.
> PASS: Simulated cluster of 3 nodes, 20 seeds, and the live cluster. Deploy r1 (app A with image 1 and volume v,
> persistent with retain true, holding a known file) and app B, then r2 (A with image 2 and an added volume w with
> retain false; `scale` unchanged). Roll A back to r1. Pass if within 180 s every pod of A runs image 1's digest (live:
> docker inspect); volume w is gone and volume v exists with its file at the same sha256; B's container ids are
> unchanged. Evidence: commit hash, seeds, the exact commands, and the local run log.

The earlier reading of the task ("3 machines live; persistent volume without a handler (retain true and false); sim 3
nodes x 20 seeds") was checked against this text. The record names a simulated cluster of 3 nodes and the live cluster,
and 20 seeds; it names no number of machines for the live part and no handler.

## Reading (what the README table covers and what it does not)

1. Table row "persistent volume that is local to a machine" is `Volume` of type `local`. In 1.2 `type="persistent"` is an
   externally backed volume that needs a volume handler (a job on `volume.*`) and `shared` needs an export; the record
   names neither a handler nor an export. So v and w are `Volume(name, type="local", size="32Mi", retain=...)`. The
   externally backed `persistent` and the `shared` types are not run (named in the note as not covered).
2. "Simulated cluster of 3 nodes, 20 seeds" is run on the live cluster, as decided for this run: the 3 controllers m1, m2
   and m4 (and the worker m3). 20 seeds, 30001 to 30020, each seed its own apps A and B; "every seed and every count" is
   kept. A seed drives (`random.Random(seed)`): the scale of A (1, 2 or 3) and of B (1 or 2), whether A or B is deployed
   first, the controller of every write except the rollback, the size of the known files, and a 0 to 1.5 s delay after the
   common start of the rollbacks of the wave. The controller of the rollback is the one of `CTRL[(seed index + 7) mod 3]`
   so that each of the three receives 6 or 7 of the 20 rollbacks. Seeds run in 4 waves of 5, in parallel on separate app
   ids; the rollbacks of the 5 seeds of a wave start behind one gate so that they overlap.
3. r1 and r2 are entries of `apps.history(A)`; the id of an entry is the cluster revision of the commit (COR-204's
   reading), taken from `Deployment.revision` and confirmed in the history.
4. "image 1's digest" is the registry digest of the tag of image 1 (`docker push` digest equal to the registry's),
   read as `repo@sha256:...`: `Pod.image` of every pod, and for each running container of A the `RepoDigests` of its
   image (`docker inspect` on the machine) contain it.
5. "Known file": a file `known` of random printable content (4 KiB to 256 KiB, from the seed) written into each slot's
   volume v through `docker exec` in the pod's container, its sha256 computed on the host from the same bytes, read back
   in the container, and again in the machine's own directory
   `/var/lib/nca/volumes/<A>/v/main/<slot>.<volume id>/known`. A file `wfile` is written into each slot of w likewise.
6. "volume w is gone": `GET /v3/volumes?app_id=A` (SDK `volumes.list`) has no entry named `w`; `volumes.list(state="retained",
   app_id=A)` has no entry named `w`; `/var/lib/nca/volumes/A/` on each of the 4 machines has no entry `w`.
7. "volume v exists": `volumes.list(app_id=A)` has n entries named `v` (n = scale), with the same ids, slots and machines
   as before r2 and as before the rollback, state `available`, size 32 MiB.
8. "B's container ids are unchanged": B is a second app with a `local` volume `b` (retain true, 32 Mi) holding a known file.
   The ids of all containers (any state) named `nca-<B>-*` on the 4 machines are equal before r2 and at the end of the
   seed and again in a final sweep after the 20 seeds; Docker's event streams of the 4 machines hold 0 container events of
   B between the start of r2 and the end of the seed; `GET /v3/apps/B` bytes, B's pods (id, generation, image, machine)
   and the sha256 of B's file in the container and on the machine disk are equal.

## Judged lines (tag: sentence)

Per seed (20 seeds), each line judged on its own:

- `r1`: A deployed (action `created`), n pods ready on image 1's pin, exactly n running containers; B likewise; volumes
  v (n slots) and b (nb slots) `available`.
- `file`: the known file of each slot of v written and read back in the container with the host's sha256.
- `r2`: A redeployed with image 2 and w (retain false): n pods ready on image 2's pin at a generation above r1's, exactly
  n running containers, v and w each n slots `available`, ids of v unchanged, `scale`/desired unchanged, `wfile` written,
  the directory `w` present on the machines of the slots.
- `call`: the rollback to r1 answered with a new revision above r2 and above the cluster revision read before the call
  (the cluster revision cannot be judged as exactly +1: the other seeds of the wave commit in between), A's history +1
  with the new entry under that id; the new entry's `spec` and
  `resolved_images` equal r1's; entries r1 and r2 byte-identical to before; `GET /v3/apps/A` volumes equal r1's (only v).
- `pods`: within 180 s of the call (counted from before the request): `apps.pods(A)` lists n pods, all ready, all with
  image 1's pin, generation above r2's; exactly n running containers named `nca-A-main-<slot>-g<gen>` and no other running
  container of A; each inspected container's image has image 1's digest among its `RepoDigests`; no container mounts
  `/scratch`.
- `w`: within the same 180 s, w is gone (reading 6).
- `v`: after that, v exists (reading 7) and its file in the new container of each slot and on the machine disk has the
  sha256 written before r2.
- `B`: reading 8, at the end of the seed.

Once: `G`: the rollbacks of a wave overlapped (the request and answer times of each are logged; a rollback counts as in flight
from its request until its pods have settled, the call itself taking about 0.05 s; the largest number in flight at
once is reported and must be at least 2 in each wave of 5 that completed); each controller received at least 6
rollbacks; the final sweep of the 20 apps B holds; 0 failed lines.

The 180 s is a bound in time as the record states it; the load average is recorded beside each timing (`check.log`).

## Control

The record names no negative control. A cheap one is made anyway: `retain-ignored-on-removal.patch` (one line of
`daemon/src/state/deploy.rs`, the removal of a volume that left the declaration: `if v.retain && keeps_data(&v)` becomes
`if keeps_data(&v)`), so a `local` volume with `retain` false is retained when it leaves the declaration. Built with
`~/nca123/bin/mutant` on `97d315fb`. The same check runs on it with `--seeds 1` and must fail the `w` line (and nothing
else of the product's lines). It runs on the laptop, one seed, and is not a count of the record.

## Run commands

Product (counted run, GitHub runner through `record.yml`, 20 seeds in 4 waves):

    bash docs/testing/1.2.2-backlog/helpers/COR-030/run.sh OUT_DIR

Laptop shake-out (not counted): the same with `--seeds 1`.
