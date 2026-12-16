# PYCOR-038 expectations (written before the first run)

Record: "A rejected batch commits nothing". Product: daemon binary `nca-99c364ed` (daemon sources of this clone are identical to
`99c364ed`), Python SDK of branch `bl/PYCOR-038`. Check: `check.py`; control: `mutate.py`; both started by `run.sh`.

## Reading of the record (names the README table does not cover)

- `cluster.deploy(a, b, c)`: 1.2.2 has `cluster.deploy(*resources, refresh_images=False, dry_run=False, adopt=None)` and
  `cluster.deploy(preview)`; the batch is one `POST /v3/deploy` (`plans/1.2.0/cluster.md`, "Apply one change", item 1 and 5).
- `PodSpec.env` is the flat `env` of an `App` or `Job`.
- `expected_revision`: the table maps it to `if_version`, but `if_version` exists only on single-resource removal and
  rollback. Item 4 of "Apply one change" says "Direct deploy uses the same validation with no user-supplied precondition ...
  Use the preview path for reviewed writes ... Drop global `expected_revision`", and "A touched resource, relevant dependency
  or ownership change invalidates the preview with `ConflictError`". So in this record `expected_revision=r` is read as a
  reviewed preview taken at revision `r`: `p = cluster.deploy(*batch, dry_run=True)`, then `cluster.deploy(p)`. A "stale
  `expected_revision`" is a preview whose resource was changed by another write after the preview. "Two clients with the same
  `expected_revision`" are two clients that hold a preview of their own batch taken at the same revision `r`. This mapping
  is mine; the table has no row for it.
- "the mapped error naming the offending app": `ValidationError` for `invalid`, `ConflictError` for `conflict`. Naming is
  judged two ways, both reported: N_path, `exc.path` starts with `resources[1]` (the second resource as passed); N_id, the id
  of the second resource is in `str(exc)`. A kind meets the naming sentence if either holds.
- "a handler that does not fit on a controller" and "a feature it lacks": not used (handlers are jobs in 1.2; no feature
  of this cluster is missing). `requires` is a placement label set; a label no machine has leaves a pod pending and
  is not a rejection, so kind 5 is `connects_to` naming an app that does not exist.
- Controller of the call: kinds D1..D6 use m1, m2, m4, m1, m2, m4 for the write; the snapshots after the call are read
  from the writer's controller (S1) and, 15 s later, from the next controller in that list (S2).

## Local part (scripted HTTPS endpoint, no cluster)

L: each of these 17 calls raises exactly `ValidationError` (`type(e) is ValidationError`) with 0 logged requests and 0
connections at the endpoint: `deploy(a, b, a)` (same object, path `resources[2]`); `deploy(a, a2, c)` (two Apps, one id,
different specs, `resources[1]`); two Jobs with one id; two PriceSheets; two Webhooks with one id; a dict as second
resource; `None` as second resource; `deploy()`; `deploy(a, b, adopt=["x", "x"])`; `adopt=["Bad Id"]`;
`refresh_images="yes"`; `dry_run="no"`; a Preview passed with another resource (`deploy(p, a)`; the preview itself is
a request, so 0 requests after it was taken);
and 4 invalid specs as second of 3, built in the call (`App("b", image="")`, `App("Bad_ID", ...)`, `App("b", port=70000)`,
`App("b", scale=-1)`). That is 17 lines. Where a path exists the first 12 should name the right resource (`resources[i]` of
the repeated or wrong one): printed, not judged.

S1 (scripted): a valid batch of 3 (App, Job, App) is exactly 1 request, `POST /v3/deploy`, with 3 resources in the order
passed, each `{"kind", "spec": to_dict()}`.
S2 (scripted): the endpoint answers that request `400 invalid` (path `resources[1].env.TOKEN`), then `409 conflict`
(path `resources[1].routes[0]`): `ValidationError` / `ConflictError` exactly, `exc.path` equal to the answer's, and the
log holds exactly 1 write request in each case (the SDK sends nothing before or after).

## Live part (cluster `nca-bl-pycor038`: 3 controllers m1, m2, m4, 1 worker m3)

Setup: one deploy of the baseline (wait ready): apps `e1`..`e4` (busybox `sleep`, `port=None`, `reserved_cpu` 0.05, 16Mi,
scale 1), app `own` (busybox httpd on 8080 with one route `own-<tag>.nca-test.example`, `https=False`), job `j1` (manual,
`["true"]`). Ids carry a random tag. Image: the fixture registry's busybox.

D-kinds. Each is one batch of 3 passed in this order, with the defect in the second. Contract sentence, class:

| Kind | Batch (1st, 2nd = defect, 3rd) | Contract | Class |
|---|---|---|---|
| D1 missing secret in env | new app, `e1` changed with `env={"TOKEN": Secret(<missing>)}`, new job | SPEC "a missing secret in `PodSpec.env`"; v3.md Declarations "Secret references use `{"secret":"name"}`"; plan item 2 "validate ... secret references ... Reject the entire request on any error" | `ValidationError` (daemon: `invalid`, `state/deploy.rs:1018`) |
| D2 `(domain, path)` in use | `e2` changed, new app with the route of `own`, new app | SPEC "a `(domain, path)` already in use"; plan item 2 "route ownership" | `ConflictError` (`state/deploy.rs:1108`, `route_taken`) |
| D3 stale `expected_revision` | new app, `e3` changed, `j1` changed; preview taken first, then `e3` changed by a direct deploy, then the preview committed | plan item 4 "A touched resource, relevant dependency or ownership change invalidates the preview with `ConflictError`" | `ConflictError` (`state/batch.rs:368`). That error carries no path and no id, so N_path and N_id are expected false for this kind; it is reported as observed |
| D4 image that does not exist | new app, new app with image `<registry>/live/nca-no-such-image-<tag>:1`, `e4` changed | v3.md Private images "A preview already contacts the registry ... and a direct deploy, before anything is committed"; v2.md 8 "`invalid` for 'not found'" at the image | `ValidationError` (`api/v2/deploy.rs:193`) |
| D5 `connects_to` names a missing app | new app, new app with `connects_to=[<no such app>]`, `e1` changed | v3.md Declarations "`connects_to` entries use `app` ..." (target needs an app with a primary port) | `ValidationError` (`state/batch.rs:561`, at `connects_to`) |
| D6 job answering `capacity.needed` without a machine scale | new app, new `Job(on=["capacity.needed"], infrastructure=True)`, `e2` changed | v3.md Machine scale "a deploy that leaves an infrastructure job or webhook answering `capacity.needed` without a machine scale (`400 invalid`)" | `ValidationError` (`state/decl_machine_scale.rs:113`, at the job's `on`) |

Snapshot (S): `apps.list()` as the sorted list of (id, version, canonical JSON of `to_dict()`); `jobs.list()` the same;
`status().revision`; for every id of the baseline and every id of the batch: `len(apps.history(id))` or "absent" on
`NotFoundError`, the sorted pod ids of `apps.pods(id)` or "absent"; for `j1` and every job id of the batch, the number of
`jobs.runs.list(job_id)`. "Identical" is `==` of the whole snapshot (canonical JSON text equal).

For each kind: S0 before the call; the call raises exactly the class of the table; N_path or N_id holds (D3 expected not);
S1 right after equals S0; 15 s later S2 (other controller) equals S0. The new ids (first and third resource, and the
second when new) are absent from `apps.list()` and `jobs.list()` and from `apps.history`; the changed apps' histories
keep their length. Per kind 6 judged lines (class, naming, S1, S2, new ids absent, changed ones as before); 36 in all.
Between kinds nothing is committed (D3's touch is the one deliberate write, made before D3's S0).

Rounds (R): 10 rounds. Per round two clients, on two different controllers (pairs m1/m2, m2/m4, m4/m1, repeated), a
third client reads `r = status().revision`. Each client builds a different batch of 3 on the same 3 new ids (App `a`, App
`b`, Job `c`; env `BATCH` is `X` or `Y`; different commands), takes a preview of its batch, waits at a barrier shared by
both, and commits the preview. `r` read again after both previews equals `r` (a preview writes nothing). Expected per
round: exactly 1 of the 2 calls returns a `Deployment` (revision `r + 1`) and the other raises exactly `ConflictError`;
afterwards `a`, `b` and `c` all exist, all carry the winner's `BATCH` value and winner's command, `status().revision` is
`r + 1`, and `apps.history` of `a` and `b` has length 1. The wins by each side are reported, not judged. The apps and the
job of a round are removed after the round is judged.

## Negative control

An SDK copy (`cp -rL`) in which `Cluster.deploy` sends each resource as its own request (a preview as 3 previews, a commit
as 3 commits, every request sent, the first error raised after all three; `mutate.py`). The same `check.py` must exit
non-zero and fail in the way the record names: S1 (3 requests instead of 1), the local repeated-id cases (a request is
sent), D1..D6 (the first resource of the batch is created or changed: S1 differs from S0), and the rounds (a result of
mixed origin, or two successes, in some round). Rounds may pass on the control by chance; that is reported, not judged.

## Reruns and limits

One full run on the SDK and one on the control. A part is rerun once, and only for a fault of the harness. Nothing is
loosened afterwards. Not tested: a direct deploy of two incompatible batches (1.2 gives it no precondition: both succeed);
adoption; a deploy key; a controller change during a call.
