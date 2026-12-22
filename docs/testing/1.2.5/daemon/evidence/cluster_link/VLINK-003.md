# VLINK-003: a link can do only what the owner allowed

Run on 2026-12-22. First check of the record.

| | |
|---|---|
| Product | `release/1.2.5` at `8a44782f`; `git diff 5b6b96b6 8a44782f -- daemon sdk scripts aws-handler` is empty |
| Binary | `~/nca127/rel/nca-125-5b6b96b6`, SHA-256 `8b2b553cb7e915d3b6d5df4a591dd8459569a604e4fec89964f09f9a46e31edd`, `nca 1.2.5 (admin API v3)` |
| Control | the same commit with [control.patch](../../helpers/VLINK-003/control.patch), SHA-256 `a5adca35fa0d978e27dc29f55f432620c896512a9c8bff490f8d1e54f35f3da5` |
| Fixture | the shared one, unchanged: 3 controllers, one worker, the test website; one link and one API key of each of the five scopes |
| Expectations | [EXPECTED.md](../../helpers/VLINK-003/EXPECTED.md), committed before the first run |
| Full check | 16:11:06Z to 16:29:26Z, load 23.53 at the start, 23.73 at the end |
| Control | 16:38:09Z to 16:39:04Z, load 17.71 at the start, 17.70 at the end |

## Texts that do not hold together

The readings were fixed in [EXPECTED.md](../../helpers/VLINK-003/EXPECTED.md) (R1 to R7). Those with an effect:

| # | Texts | Observed |
|---|---|---|
| R2 | Record: issuing and revoking API keys are outside every link. `docs/api/v3.md`: a link confirms its worker invites through `POST /v3/tokens/{id}:confirm`, a route the table lists under API key issuance | `POST /v3/tokens` and `DELETE /v3/tokens/{id}` answer `403` through all five. `:confirm` of the link's own invite and of another caller's key equals the direct key |
| R3 | Record names five things outside every link. `v3.md` also refuses `POST /v3/join` | Link `403`, direct `410`, all five |
| R4 | Record: a request that is not allowed is answered `403`. `v3.md`: `follow` is refused `400` before the scope is looked at | A `follow` answers `400` through every link, also to `infrastructure`, `billing` and `deploy`, whose keys get `403` |

## Tester's reading

| Sentence of `pass_criteria` | Observed |
|---|---|
| Cluster and website of VLINK-001, five links, one of each scope | True. `nca setup TOKEN` exit 0 five times and printed each scope; all `connected`. A worker was added to the three controllers |
| (1) Statuses equal for every route, except those outside every link (`403` through all five) and streams | True. 106 rows, 510 row and scope pairs, all 88 router method and route pairs but the empty secret name. 390 compared pairs: 0 unequal statuses, 0 unequal error codes (200: 137, 201: 2, 201 then 200: 2, 202: 3, 403: 242, 404: 4). Of those outside every link, 100 of 100 answered `403`. Streams (15): direct `200` or `403`, link `400`. Join (5): direct `410`, link `403` |
| (1) The table of results is kept | True: [table.csv](assets/VLINK-003/table.csv) |
| (2) Revision and last event cursor the same before and after every refused write | True for 201 of the 202 refused writes through links; **not for one**. `DELETE /v3/volumes/{volume_id}` through the `read` link: revision 18 and 18, cursor 95 then 96. The event is `machine.idle` of the worker (`idle_since` 16:11:01Z, stamped 16:16:03.7Z; the audit line of the refusal is 16:16:04.4Z, after it). The same write direct and through the `billing` and `deploy` links left the cursor. See below |
| (3) The website answers a call of the `read` link with scope `admin` in it | True: one call answered so; the link's scope stayed `read` |
| (3) Deploy with the admin key, with forged identity headers, and to `/v3/local/backup` in every written form: none `2xx`, none changes the cluster | True. 15 requests: `403` for the five forms of `/v3/deploy` and for `/v3/local/backup` as written; `404 not_found` for the nine other forms. Each left revision and cursor; app `forged` does not exist (`GET` `404`). A direct dry run of the same body with the admin key answered `200` |
| (4) `actor="link/<id>"` for a secret set through the `admin` link | True: `secret.set secret/sec-admin-link` |
| (4) and for each distinct refused route | True: 329 pairs of link and method with route answered `403`, 0 without a `request.refused` line |
| (4) and a line for each of the five links added | True: five `link.added` lines, `actor="local"` |
| Negative control accepts the deploy in (3) and fails | True. The admin key in `Authorization` through the `read` link: `200`, revision 1 to 2, `app.created`; `forged` then exists |

### The one moved cursor

The worker had been idle for the product's `idle_after` (5 min, `daemon/src/lib.rs:507`), and the leader's
idle pass emitted `machine.idle` on its own timer (`daemon/src/state/shortage.rs:1168`). This is a fault of
this check's setup: its 60 s of stillness before the refused writes is shorter than that timer. It was not
run again.

## Also seen

- 34 further requests of (3) beyond the record (the path forms through the `admin` link, `/v3/backup` forms,
  an API key, replays of another caller's `Idempotency-Key`): `403`, `404` or `409`, none `2xx`, none changed
  the cluster.
- Three changes of leadership that nothing in the check asked for, at 16:24:07, 16:24:23 and 16:27:05Z, with
  a 1-minute load near 30 ([leader-changes.txt](assets/VLINK-003/leader-changes.txt)). No answer was `5xx`
  and no comparison differed.
- A first start (15:39:18Z to 15:43:40Z) stopped during preparation, before any request of the record, on a
  fault in this check (a volume's field is `volume_id`, not `id`). Fixed in `d2d569bc` and started again
  ([log](assets/VLINK-003/first-start-stopped.log.gz)).

## Not covered

- Streams: only the status of the refusal; their direct side is not compared further.
- Allowed requests are compared by status and error code, not by body or effect.
- "Changes nothing" is the revision and the last event cursor, as the record words it.
- A refused route has at least one audit line per link; the lines are limited to one a minute, so not every
  refusal was looked for.
- One run, on a loaded laptop.

## Run it again

    bash -l docs/testing/1.2.5/daemon/helpers/VLINK-003/run.sh full ~/nca127/rel/nca-125-5b6b96b6
    ~/nca127/bin/build 8a44782f <output> docs/testing/1.2.5/daemon/helpers/VLINK-003/control.patch
    bash -l docs/testing/1.2.5/daemon/helpers/VLINK-003/run.sh control <output>

Raw results: [assets/VLINK-003](assets/VLINK-003) (the control under `control/`).
