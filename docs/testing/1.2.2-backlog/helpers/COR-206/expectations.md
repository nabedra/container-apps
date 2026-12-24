# COR-206: reading and expectations, fixed before the first run

Record: deploy never deletes and remove deletes only the named app. The text of the record is unchanged. This file says how it is
read on 1.2 and what each check demands.

## Reading

| The record says | Read on 1.2 as | Source |
|---|---|---|
| `apps.deploy`, `cluster.deploy` | `cluster.deploy` | reading table |
| 1 connection | one `connects_to` entry on a source app, read through `apps.sources(target)` and the source's declaration | reading table |
| 1 cron, `crons.remove` | a `Job` with a schedule, `jobs.remove` | reading table |
| 1 registry login | `PrivateImage(ref, credentials=Login(username, Secret(name)))` on one app, on a registry that refuses anonymous pulls | reading table |
| a retained volume | `Volume(type="local", retain=True)` | reading table |
| In-process cluster; simulated cluster of 3 nodes | the live cluster: 3 Docker machines, all 3 controllers and voters | how this backlog runs such parts |
| the lists and `get` output | the bytes of every list entry and every read by id of the admin API, and of the same commands of `nca ... --json` | COR-025 (`--json` is the API body) |

Not covered by any row, both texts written here:

1. The record: "Deploy C again: its pods have new IDs and no pod of the old incarnation serves." C owns a retained volume. The 1.2
   plan (`plans/1.2.0/networking-and-storage.md`): "A deployment reusing an app ID after deletion gets a new identity. If it collides
   with retained data for that name and slot, report the matching IDs and require an explicit choice. To start fresh use another
   name. To recover, pass the reviewed IDs on the deployment." Run: first the same declaration as it was (expected: refused with
   `conflict` naming the volume ID, nothing changed), then the same declaration with `adopt=[that ID]`, on which the sentence is
   observed.
2. The record's specification names `connections.remove` and `registries.remove`. 1.2 has neither: a grant goes with a change of its
   source's declaration or with the removal of an app, and a login is part of an image. Neither call is in the pass criteria.
3. "`remove(C)` 3 times sequentially and 5 times concurrently: ... the revision advanced once in total." It follows sentence (2),
   which already removed C. Read both ways and both run: (3a) the 8 calls right after (2), counted from before (2)'s removal, on an
   app that is missing; (3b) after (4), the same 8 calls on C as it exists again, the 5 concurrent ones first so that they race on an
   existing app.

## Fixture of parts 1 to 4

Apps `c206a` (route), `c206b` (env from the secret `c206-env`), `c206c` (route, retained local volume `cvol`, the app removed),
`c206d` (`connects_to=["c206a"]`, the one connection, so that a deployed app is its target), `c206e` (private image with a login
whose password is the secret `c206-reg`). Job `c206job` (`0 3 29 2 *`, which does not fire during a run). Added, beyond the record,
because the specification names them: one webhook `c206hook` and one `read` token. All in one `cluster.deploy`.

## Equal

"Byte-identical": the raw bytes of an answer body (or of one entry of a list's `items`, cut from the body without re-encoding) before
and after. Runtime reads (`/status`, `/pods`) carry usage samples and times, so they are compared by fields (generation, state,
desired, ready, running, pending, stopped; pod id, slot, generation, machine, state) and by the container ids Docker reports on every
machine. Before each comparison the cluster is settled: two snapshots 6 s apart are equal (at most 120 s). A difference between two
idle snapshots fails the run.

## Expectations

Part 1, `cluster.deploy(c206a, c206b)`, both with a changed env:
- P1.1 the call returns and the deployment becomes ready; `c206a` and `c206b` have new containers.
- P1.2 every list entry and get answer (API and CLI) of every other resource is byte-identical; the connection
  (`sources` of `c206a`) too.
- P1.3 every other app has the same status fields, pods and containers; every file of the volume has the same sha256; the route of
  `c206c` answers the same page.
- P1.4 no event committed after the cursor read before the call, up to the settled state plus 15 s, holds the id or name of another
  resource (`c206c`, `c206d`, `c206e`, `c206job`, `c206hook`, `c206-env`, `c206-reg`, `cvol`, the volume id, the token id).

Part 2, `apps.remove("c206c")`:
- P2.1 the call returns; the revision rises by 1; `c206c` leaves `apps.list()`.
- P2.2 every list entry and get answer of every other resource is byte-identical (API and CLI), and their status, pods and
  containers are the same.
- P2.3 the volume of `c206c` is still listed, state `retained`, and the files under the volume directory have the same sha256 as
  before.
- P2.4 from 30 s after the call returned, 20 requests to each of the 2 ingress machines with the host of `c206c` get no answer that
  holds its page and none with status 200. The time of the last answer with its page is recorded (the record sets no bound). The
  route of `c206a` answers its page before and after. Extra, for "routes are released": a preview of an app that claims the host of
  `c206c` is refused before the removal and accepted after it.

Part 3a:
- P3.1 3 sequential calls (one through each controller) and 5 concurrent calls of `apps.remove("c206c")` all return without an
  error; the 5 overlap in time.
- P3.2 the revision is the same as after part 2 (so it advanced once in total since before the removal), exactly one `app.deleted`
  event names `c206c`, and every list entry and get answer is byte-identical to the state after part 2.

Part 4, deploy `c206c` again:
- P4.1 the same declaration without `adopt` is refused with `ConflictError` naming the volume id, and nothing changes (reading 1).
- P4.2 with `adopt=[id]` it commits and becomes ready.
- P4.3 its pod ids are all different from every pod id of the old incarnation; so are its container ids; no machine has a container
  with an old id.
- P4.4 30 requests to each ingress get 200 with the new page, none with the page of the old pod.
- P4.5 extra: the new pod reads the retained data; every other resource's list entries and get answers are byte-identical.

Part 3b:
- P3.3 5 concurrent then 3 sequential `apps.remove("c206c")` on the existing app all return without an error; the 5 overlap; the
  revision rises by exactly 1 over all 8; exactly one more `app.deleted` event names it; every other resource is byte-identical.

Control, a daemon whose `cluster.deploy` prunes the apps that a batch with apps does not name (`prune-on-deploy.patch`): the setup
and part 1 with the same checks. P1.2 and P1.4 must fail.

## Part 5

Seeds 1 to 50, on one cluster of 3 machines (3 controllers), 8 seeds at a time, each on its own ids. A seed starts from 6 apps
(`s<NN>a0` with a port; `s<NN>a1` with `connects_to` `a0`, the connection; `a2`, `a3`, `a4`; `a5` with a private image and a login), a
scheduled job, a webhook, a secret `s<NN>-sec` (used by the webhook and as an env value of `a2`) and the login's password secret
`s<NN>-reg` (a login names a secret, so there are two). Then 20 deploys; each picks 1 to 3 of the 6 apps and, for each, keeps its
declaration or changes its image (between two images with different digests), by `random.Random(seed)`; the deploy goes through a
controller picked by the same generator. After a deploy that changes something the check waits for the deployment to be ready.

- P5.1 every deploy returns and every changed one becomes ready within 180 s.
- P5.2 after each deploy, for every resource of the seed that was not passed: it is listed, its list entry and its read by id are
  byte-identical to before the deploy (apps, job, webhook, the two secrets, the connection; the login is part of `a5`'s).
- P5.3 after each deploy, every pod of every app of the seed that was not passed has the same pod id and the same running container.
- P5.4 over the seed, from Docker's event stream on the 3 machines: the containers created for an app are exactly 1 plus the number
  of deploys that changed its image, and the containers that exited are exactly that number of changes. So no app that was not
  passed with a change ever got a new container or lost one.
