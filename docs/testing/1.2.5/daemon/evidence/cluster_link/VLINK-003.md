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

## On the commit that ships

Run on 2026-12-23. A check of a new commit; it used no attempt of the record.

| | |
|---|---|
| Product | F, `release/1.2.5` at `982a4fc9` (`git diff --stat 982a4fc9 HEAD -- daemon sdk scripts aws-handler` empty) |
| Binary | `~/nca127/rel/nca-125-6b8e39dc`, SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`, `nca 1.2.5 (admin API v3)` |
| Control | `982a4fc9` with the committed [control.patch](../../helpers/VLINK-003/control.patch) (it applies, one hunk 2 lines further down), built with `FAST=1`, SHA-256 `3aa414d13f6e8da79156599d445dea42b2b50bb35b68955350ff6a88846da865` |
| Expectations | [final/EXPECTED.md](../../helpers/VLINK-003/final/EXPECTED.md), committed in `a2968192` before the run |
| Full check | 11:52:30Z to 12:10:42Z, 1-minute load 1.10 at the start and 5.81 at the end; the refused writes 11:58:36 (10.95) to 12:02:20 (9.87) |
| Control | 12:10:42Z to 12:13:17Z, load 5.26 at the start and 6.68 at the end |
| Raw results | [assets/VLINK-003/final](assets/VLINK-003/final) |

### What is different from the committed check

`check.py` is not edited. [final/run.sh](../../helpers/VLINK-003/final/run.sh) is `run.sh` one directory
deeper; it starts [final/wrapper.py](../../helpers/VLINK-003/final/wrapper.py) and records the pods'
CPU limit and throttling. The wrapper sends one request once more, at once, when its window held
nothing but `machine.idle`, the fault of the check that the first run met. That happened once. Both
observations are kept.

### Texts that do not hold together

As in the first check (R2, R3, R4 above), observed the same way. `READINGS.md`: a `follow` through a link
answers `400`; and for (2), the first check's one moved cursor (a `machine.idle` written on a timer) was
counted as the check's own fault. No reading names the `usage.delivery_failing` event seen in (3) below;
that one is open.

### Tester's reading

| Sentence of `pass_criteria` | Observed on F |
|---|---|
| Cluster and website of VLINK-001, five links, one of each scope | True. `nca setup TOKEN` exit 0 five times, each printed its scope; all five `connected`. A worker was added to the three controllers |
| (1) Statuses equal, except the routes outside every link (`403` through all five) and streams | True, with the same counts as the first check. 106 rows, 510 row and scope pairs, 88 of 88 router method and route pairs but the empty secret name. 390 compared pairs: 0 unequal statuses, 0 unequal error codes (200: 137, 201: 2, 201 then 200: 2, 202: 3, 403: 242, 404: 4). Outside every link 100 of 100 `403`. Streams (15): direct `200` 6 and `403` 9, link `400` all. Join (5): direct `410`, link `403` |
| (1) The table of results is kept | True: [table.csv](assets/VLINK-003/final/table.csv) |
| (2) Revision and last event cursor the same before and after every refused write | Unchanged for 201 of the 202 refused writes through links and all 192 refused direct ones. **For one, as measured, the cursor moved**: `DELETE /v3/machine-scale` through the `read` link, revision 18 and 18, cursor 97 then 98. The event is `machine.idle` of the worker, stamped 12:01:08.709Z, 1.45 s before the website gave the cluster that request (12:01:10.159Z). Sent once more: unchanged (cursor 98 and 98) |
| (3) The website answers a call of the `read` link with scope `admin` in it | True: one call answered so; the link's scope stayed `read` |
| (3) Deploy with the admin key, with forged identity headers, and to `/v3/local/backup` in every written form: none `2xx` | True: 15 requests, `403 forbidden` 6 (five forms of `/v3/deploy`, and `/v3/local/backup` as written), `404 not_found` 9 |
| (3) None changes the cluster | Revision unchanged for 15 of 15, inventory unchanged, app `forged` does not exist (`GET` `404`), no `backup.taken` during (3). Cursor unchanged for 14 of 15. **For one, as measured, it moved** (98 to 99): the `404` to `POST /v3/apps/../local/backup`. The event is `usage.delivery_failing`, stamped 12:02:33.252Z, 1.05 s before the website gave the cluster that request (12:02:34.306Z). Not sent again (the repeat fixed beforehand names `machine.idle` only) |
| (4) `actor="link/<id>"` for a secret set through the `admin` link | True: `secret.set secret/sec-admin-link` |
| (4) and for each distinct refused route | True: 329 pairs of link and method with route answered `403`, 0 without a `request.refused` line |
| (4) and a line for each of the five links added | True: five `link.added` lines, `actor="local"` |
| Negative control accepts the deploy in (3) and fails | True. The admin key in `Authorization` through the `read` link: `200`, revision 1 to 2, `app.created`; `GET /v3/apps/forged` then `200`. Forged identity headers without a key still got `403` |

### The two timer events

- `machine.idle`: the worker was idle from 11:56:05Z, and the leader writes the event after 5 minutes
  (`daemon/src/lib.rs:528`).
- `usage.delivery_failing`: the check declares a usage webhook at `https://platform.test/usage`, which
  the test website answers `404`. The batch had failed since 11:57:32.993Z, and the leader announces that
  after 5 minutes (`daemon/src/lib.rs:535`, `daemon/src/usage/deliver.rs:222`): the stamp is 300.26 s
  later. The first check had the same event, outside every measured window.

### Also seen

- The website self-test before the full run printed `92 ok, 2 BAD` (`hold: a queued request ends the
  hold`, `two calls at once are counted`), before the control `94 ok, 0 BAD`, and run alone afterwards
  `92 ok, 2 BAD` ([selftest-alone.txt](assets/VLINK-003/final/selftest-alone.txt)). Both are about the
  website that holds calls; this check uses the one that answers at once. A fault of the fixture, whose
  README expects `0 BAD`; the cause was not looked into further.
- No answer was `5xx`. No change of leader (term 2 throughout). The leader logged twice that a quorum
  acknowledged it again, after 7.1 s (11:55:50Z, while the cluster formed) and 2.5 s (11:59:55Z).
- 34 further requests of (3) beyond the record: `404` 27, `403` 6, `409` 1; none `2xx`, none moved the marks.
- During the allowed writes (12:09Z) the leader logged `webhook delivery pass failed ... conflict: cluster
  webhook skip range changed` for the check's webhook six times (`daemon/src/state/webhook.rs:467`). Not
  part of this record, not looked into.
- Pods of the test apps are capped at 0.05 of a core and were throttled
  ([pod-cpu.txt](assets/VLINK-003/final/pod-cpu.txt)); no request to an app is part of this record.

### Not covered

As in the first check: streams only by the status of the refusal; allowed requests by status and error
code, not by body or effect; not every single refusal has its own audit line; one run.

### Run it again

    bash -l docs/testing/1.2.5/daemon/helpers/VLINK-003/final/run.sh full ~/nca127/rel/nca-125-6b8e39dc
    FAST=1 ~/nca127/bin/build 982a4fc9 <output> docs/testing/1.2.5/daemon/helpers/VLINK-003/control.patch
    bash -l docs/testing/1.2.5/daemon/helpers/VLINK-003/final/run.sh control <output>
