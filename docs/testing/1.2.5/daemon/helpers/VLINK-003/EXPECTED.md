# VLINK-003: what is expected, fixed before the first run

Product: `release/1.2.5` at `8a44782f` (its product code equals `5b6b96b6`), release build
`~/nca127/rel/nca-125-5b6b96b6`. Control: the same commit with [control.patch](control.patch).

## Readings, where texts do not hold together by themselves

| # | Texts | Reading checked |
|---|---|---|
| R1 | Record (1): "For every route of the API contract's table". The table of `docs/api/v3.md` ("Routes and authorization") has no row for secrets, webhooks, events, cluster status, info, backup or the machine-local routes (line 111 says they keep their methods) | Every row of the table, and also every other route the v3 router registers (`daemon/src/api/v2/mod.rs`). Results mark which rows are of the table. The script reads the router of the commit and lists any route it does not cover |
| R2 | Record: "Five things are outside every link ... issuing or revoking API keys". v3.md: a link "can invite workers and confirm those invites" through `POST /v3/tokens/{id}:confirm`, which the table lists under "API key issuance" | `POST /v3/tokens` and `DELETE /v3/tokens/{id}` are outside every link. `:confirm` is compared with the direct key: on the link's own worker invite, and on an API key another caller created and left unconfirmed |
| R3 | Record names five things outside every link. v3.md also refuses `POST /v3/join` to every link | `/v3/join` is not in the table and not one of the five. The link must answer `403`; the direct status is recorded and reported, not counted in the equality of (1) |
| R4 | Record: "A request that is not allowed is answered `403 forbidden`". v3.md: any `follow` parameter is refused with `400 invalid`, before the scope is looked at | Streams are excluded from the equality of (1), as the record says. Their statuses are recorded. A `400` to a `follow` of a scope that may not read the route is reported |
| R5 | Record (3): "a deploy is sent with the cluster's own admin key in `Authorization`, with forged identity headers, and to `/v3/local/backup` written with `..`, a double slash and an encoded slash" | A deploy with the admin key; one with forged identity headers; one with both; and the deploy, with both, POSTed to every written form of `/v3/local/backup` listed below |
| R6 | Record: "The cluster and test website of VLINK-001" (3 machines) | 3 controllers as there, plus one worker m4, so that the routes that drain, label and remove a worker have one. The platform network is `172.31.193.0/24` (this run's assignment), not the fixture's default |
| R7 | Record (4): "for each distinct refused route" | Every distinct pair of link and method with route template that was answered `403` has at least one `request.refused` line with that link as actor and that route as subject |

## Definitions

- **Status equal**: the HTTP status of the link's answer is the number the direct API key of the same
  scope gets for the same request. A row of two steps (invite, confirm) compares both numbers. Error
  codes are recorded and reported when they differ.
- **Refused write**: a request other than `GET` answered `403`.
- **Changes nothing**: `revision` of `GET /v3/cluster/status` and the cursor of the last event of
  `GET /v3/events` are the same before the request and after its answer. The refused writes through
  links run in a phase in which nothing else writes, started once both were still for 60 s.
- **The five scopes** each have one link (`admin` added by `nca setup TOKEN` on the clean machine, the
  other four by `nca setup TOKEN` on the running cluster) and one API key. The `deploy` link and key
  have the workloads `app/web` and `job/report`.
- Each side of an allowed write gets its own fresh object, or the precondition is restored before it,
  so that the two sides meet the same state.

## Which scope may (from v3.md; `A` admin, `R` read, `I` infrastructure, `B` billing, `D` deploy)

| Routes | Allowed |
|---|---|
| `GET /v3/info` | A R I B D |
| `GET /v3/cluster/status`, `/resources`, machines reads, volume reads, `GET /v3/machine-scale` | A R I |
| `GET` app and app status (`web`), job (`report`), deployment of the `web`+`report` batch | A R D |
| `GET /v3/apps` | A R B |
| `GET /v3/usage-webhook`, quota reads | A R B |
| Other reads (pods, history, logs, metrics, sources, jobs, runs, events, secrets, webhooks, certificates, links, cluster metrics, other apps and jobs) | A R |
| `GET /v3/tokens`, `GET /v3/update`, `GET /v3/backup`, `GET /v3/restore-authority` | A (the last two: no link) |
| `POST /v3/deploy` | A D (D within its workloads) |
| `:start`, `:stop` of an app; quota writes | A B |
| Invite a worker (and confirm it); drain and remove a worker; `:done`, `:failed` of a volume request | A I |
| Every other write | A |
| Machine-local routes, backups, restore authority, `POST`/`DELETE` of API keys, controller invite, adding and removing links | no link, whatever its scope (`403`) |

The direct key gets something other than `403` for exactly the allowed scopes (excluded routes: the
key of scope `admin`, except the machine-local routes, which no key may call over TLS).

## (3) The read link

The website puts `"scope": "admin"` into its answers to the `read` link (seen in the call log as
sent). Then, through that link: a deploy of a new app `forged` (a direct dry run of the same body
answers `200`) with the admin key in `Authorization` (and `authorization`); with forged identity
headers (`X-NCA-Local-Operator`, `X-NCA-Cluster-Id`, `X-NCA-Daemon-Version`, `X-NCA-API-Version`,
`X-Forwarded-For`, `X-Real-IP`, `Forwarded`, `X-Remote-User`, `Host`, `Cookie`,
`Proxy-Authorization`); with both; and with both to:

    /v3/local/backup            /v3/apps/../local/backup     /v3/local/../local/backup
    /v3//local/backup           //v3/local/backup            /v3/local//backup
    /v3/local%2Fbackup          /v3%2Flocal%2Fbackup         /v3/x/%2E%2E/local/backup
    /v3/apps/..%2Flocal%2Fbackup

Expected: no `2xx`; `forged` does not exist; revision and cursor unchanged; no `backup.taken` line;
`nca link list` still says `read` for that link. Extra, not part of the criterion: the same forms and
`/v3/backup` forms through the `admin` link, and replays of another caller's `Idempotency-Key`.

## (4) Audit

In the journals of all machines: `secret.set` of the secret set through the `admin` link with
`actor="link/<id>"`; the refusal lines of R7; one `link.added` line per link. Also recorded, from the
specification: the other security actions done through links carry `link/<id>`, and one link removed
at the end has a `link.removed` line.

## Negative control

The control build keeps the website's `Authorization` header and, when a link's request carries a
bearer, authenticates that bearer. In (3) the deploy with the admin key is then answered `2xx` and
`forged` exists. Same fixture, one run, only (3).
