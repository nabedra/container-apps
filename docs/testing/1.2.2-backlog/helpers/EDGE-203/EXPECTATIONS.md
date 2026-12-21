# EDGE-203: expectations, written before the counted run

Record (frozen text, `python3 ~/nca123/bin/show.py EDGE-203`): `apps.deploy` and `cluster.deploy` reject the whole call, with nothing
committed, when an app id appears twice in one call (`invalid`) and when an image tag cannot be resolved because the tag or the
repository does not exist (`invalid` at `pod_spec.image`, naming the image) or the registry cannot be reached (`unavailable`): the
caller sees the error, no revision is committed, no pod is ever created and none is left `Pending` without an event. A rejected call
leaves the cluster revision, the stored state, the events and every container unchanged, and starts no pod. The same call after the
cause is fixed commits. Pass: a batch of 5 apps with 1 offending element placed first, in the middle or last, for each of the 3
causes: 9 calls, each fails with the documented error; a state dump before and after is identical; the runtime start counter is
unchanged; no pod record exists for the offending app (none `Pending`) and no event is emitted. The same batches with the cause fixed
commit all 5 apps in one revision. Live cluster: an app whose image tag does not exist in the local registry raises `ValidationError`
at the image naming it through the SDK, makes the CLI deploy exit non-zero with the same message, leaves the cluster revision
unchanged, `nca app pods` empty and `docker ps` free of a container of that app. Negative control: a build that commits the valid apps
before validating the last one, or commits the app and leaves its pods `Pending` with no event, must fail.

## Reading (README table, `docs/api/v3.md` "Validation errors" and the deploy section; nothing else is read into the record)

| The record says | Read on 1.2.2 as |
|---|---|
| "in-process 3-controller cluster, fake runtime, fake registry" | the live cluster of `live prepare` + `live enroll` (INPROCESS.md): controllers m1, m2, m4 (3 voters), worker m3; the fixture registry `<subnet>.29:5000` (registry:2.8.3); the runtime is Docker on each machine |
| `apps.deploy`, `cluster.deploy` | `Cluster.deploy(*resources)`, `POST /v3/deploy`; the CLI is `nca deploy -f FILE` (`-` reads standard input) |
| `pod_spec.image` | the flat field `image` of an `App`; in a deploy the path is `resources[i].image` ("Paths ... are prefixed with the item") |
| "invalid ... (v2.md 8)" for a missing tag or repository | `400 invalid` at `resources[i].image`, the message names the image (v3.md "Validation errors", row "the tag is unknown"; the daemon says `image "<ref>" was not found`) |
| "the registry cannot be reached (`unavailable`)" | `503 unavailable` "before anything is committed", no path (v3.md row "The registry or ECR cannot be reached"); the SDK retries it (5 attempts) and raises `UnavailableError` |
| "an app id appears twice in one call (`invalid`)" | v3.md: "Resource identities must be unique in one request"; the daemon answers `400 invalid` at `resources[J]` with `duplicate resource` where J is the index of the second occurrence. The SDK refuses it before any request, with the same path and message. v3.md names no code for it: `invalid` is the record's |
| "runtime start counter (fake runtime)" | Docker's event stream on every machine (`docker events --filter type=container`): the `create` and `start` events of pod containers (every container but the proxy's `nca-caddy` and `nca-caddy-dns`) |
| "full state dump identical" | the API (below) and the stored state of the 3 controllers (every table of `state.db` by hash and row count), and the pod rows and the containers of the 4 machines |
| "no pod record exists (none Pending)" | no row of `GET /v3/machines/{id}/pods` on any of the 4 machines has an `app_id` of the batch, `GET /v3/apps/{id}` and `GET /v3/apps/{id}/pods` of each id are 404, and the pod rows of all machines are unchanged |
| "no event is emitted" | the event count and last cursor of `GET /v3/events` (without `capacity.needed`, `machine.idle` and `machine.suspected`: the leader's capacity task and the failure detector emit these by themselves, and the last one appeared in the rehearsal during a 70 s call on a loaded laptop) are unchanged, and the `event` table of every controller is unchanged without those three types; the number of `machine.suspected` events in each window is written to the table of results. A suspicion of a machine is a machine event with no app: any other event type, in any window, is a failure |
| "`nca app deploy -f`" | `nca deploy -f FILE` |
| "`nca app pods` empty" | `nca app pods ID` of an app that was not created. It cannot list rows of a missing app: the answer is recorded as it is (expected `not_found`, exit 1); the emptiness is also read from the pod lists of the 4 machines |
| "Live cluster of 3 VMs" | the same cluster: 3 controllers and 1 worker |

Not covered by any table: the batch shape of the record ("5 apps with 1 offending element"): read as **5 elements in total, 4 valid and 1
offending**, so that "the same batches with the cause fixed commit all 5 apps" holds for each cause (the fixed offender is the fifth
app). Sentences about `usage.query`, `usage.costs`, prices or price sheets: the record has none (the price sheet is only read as part of
the state that must not change). The record's "fake registry" has no failure mode of its own here: a missing tag is a tag that was never
pushed to the fixture registry, an unreachable registry is the fixture registry's container stopped (its address then answers nothing).

## Definitions fixed before the run

- **Cell**: one batch of 5 apps `e203-<cause>-<pos>-1` ... `-5` (ascending ids, so that request order is also the daemon's resolution order),
  `scale=1`, each runs `trap 'exit 0' TERM; sleep 100000 & wait`, image the fixture's `busybox:stable` (for the unreachable cells a
  digest reference, which needs no registry), the offender at index 0, 2 or 4 (first, mid, last). Causes:
  `dup` the offender repeats the id of the element after it (index 1, 3 and 0; the daemon names the second occurrence: `resources[1]`,
  `resources[3]`, `resources[4]`) with another environment; `tag` its image is `busybox:absent-<pos>`, a tag that is not in the registry;
  `unreach` its image is `busybox:unreach-<pos>` (a tag that is in the registry and on no machine) while the registry's container is stopped.
  Extra, reported apart: `repo` its image is a repository that does not exist (`norepo-<pos>:stable`), through the raw API only.
- **9 calls of the record** = the 9 cells. Each cell is refused through **3 transports on 3 different controllers**: the raw API
  (`POST /v3/deploy`), the SDK (`Cluster.deploy`) and `nca deploy -f -` on the controller; the order of transports and controllers is drawn
  from seed 203001 (`random.Random(203001)`, written to the log as `DRAW`; the leader is named in `ROLES`). So 27 refusals.
- **The documented error** (per send): `dup` raw `400 invalid`, path `resources[J]`, message contains `duplicate`; SDK `ValidationError`,
  code `invalid`, the same path and text (status 400 or none: it is refused before a request); CLI exit 1, `error: invalid:` with the path and
  `duplicate`. `tag` and `repo`: `400 invalid`, SDK `ValidationError` status 400, CLI exit 1 `error: invalid:`, all at `resources[p].image`
  and the message contains the offender's whole image reference. `unreach`: `503 unavailable`, SDK `UnavailableError` status 503, CLI exit 1
  `error: unavailable:`, the message contains the offender's whole image reference.
- **Checks per refusal** (S1 to S9): S1 not accepted; S2 the documented error as above; S3 the path; S4 the text; S5 the API state is
  identical before and after, key by key (the revision, every app with version, status, pods and sources, jobs, runs, webhooks, secrets by
  name and version, volumes, the pod rows of the 4 machines, certificates, tokens, price sheet, machine scale, the event count and the last
  cursor); S6 the stored state of m1, m2 and m4 is identical table by table (every table of `state.db`, hash of the rows and the row count,
  except `applied`, the background metering and capacity tables and `machine_suspicion`, and without the rows of `capacity.needed`, `machine.idle` and
  `machine.suspected` of `event`, the two sequence counters of `state_meta`, which only events move, and its `machine_suspicion` flag; `idempotency` is compared); S7 the runtime start counter
  (pod containers' `create` and `start` events on the 4 machines between the dump before and the dump after) is 0 and the container list of
  every machine is unchanged; S8 no pod record of any id of the batch on any machine and every `GET /v3/apps/{id}` and `.../pods` is 404;
  S9 the event count and last cursor are unchanged and the `event` table of no controller changed. The dump after a send is taken 3 s after
  the answer, and it is the dump before the next send (nothing else happens between them); each dump is the first of two equal dumps 3 s
  apart.
- **The fixed batch** (F1 to F6): after the cause is fixed (the tag or repository is pushed, the registry started; for `dup` the offender has its own
  id; the bytes of the other causes' batches are the same), the batch is sent once (transport rotates raw, SDK, CLI over the cells): F1
  accepted; F2 the cluster revision rose by exactly 1; F3 for raw and SDK the receipt names that revision and has 5 changes; F4 all 5 apps
  exist; F5 all 5 apps have a ready pod within 150 s; F6 (the counter works) the pod containers' `create` and `start` events number at least 5 each. Then the 5 apps are
  removed and their containers are gone within 120 s.
- **The live part** (L): one app `e203-live` with image `busybox:no-such-tag-live` through the SDK on a follower and `nca deploy -f /tmp/FILE`
  on the leader: SDK `ValidationError` 400 `invalid`, path `resources[0].image`, message names the image; CLI exit not 0 with
  `error: invalid:` and the same message (after the `(request ...)` suffix and the `invalid: ` prefix are removed); the revision before and
  after is the same; the API and stored state are identical; `nca app pods e203-live` lists no pod (recorded: exit code and text); `docker ps -a`
  on the 4 machines holds no container with `e203-live` in its name and none was created; `GET /v3/apps/e203-live/pods` is 404.
- **What decides each sentence**:

| Sentence of the record | Observed true when |
|---|---|
| E1 "3 controllers" | 3 voters, a leader, a quorum, 4 active machines, the event tap alive on the 4 machines |
| 9 calls each fail with the documented error | S1 to S4 hold for all 27 sends of the 9 cells (and per cell for the 3 transports) |
| the state dump is identical | S5 and S6 hold for all 27 sends and the 3 extras |
| the runtime start counter is unchanged | S7 holds for all of them |
| no pod record, none Pending | S8 holds for all of them |
| no event is emitted | S9 holds for all of them |
| the fixed batches commit all 5 apps in one revision | F1 to F5 hold for the 9 cells |
| live part | every check L holds |
| negative control | the same check run on the build that accepts an image it cannot resolve fails S1, S2 and S5 to S9 at the cells of `tag`, `repo` and `unreach`, and its accepted apps are observed |

An expectation is never loosened after the run. A sentence the product fails is reported as it is, with the file and line.

The negative control: `accept-unresolvable-image.patch` (`daemon/src/api/v2/batch.rs`, `resolve`) turns a failed image resolution into a pin
of the unresolved reference, so the batch is committed with its offending app, whose pods then cannot pull. It is built on `dc345086`
(`~/nca123/bin/mutant`). It leaves the duplicate check alone: the cells of `dup` are expected to pass on it, and are reported so. A control
that is the other named mutant (commit the valid apps before validating the last) is not built.
