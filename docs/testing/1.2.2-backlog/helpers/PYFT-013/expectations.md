# PYFT-013: expectations, written before the first run

The record: when the answer of a committed write is lost, the SDK's internal retry (same `Idempotency-Key`) gets the original
result and exactly one effect exists; when every attempt loses its answer the class raised is PYFT-011's and still exactly one
effect exists, never 0 and never 2.

## Reading (README.md table plus what 1.2 removed)

| Record | Today |
|---|---|
| `apps.deploy` of a new app | `cluster.deploy(App(...))`, returns `Deployment`; effect = the app's entries in `apps.history(app)` (revisions) and the cluster revision |
| `apps.rollback` | `apps.rollback(app, revision)`, returns `Deployment`; same effect |
| `crons.runs.trigger` | `jobs.run(job)`, returns `JobRun`; effect = `jobs.runs.list(job_id=job)` |
| `secrets.rotate` | removed (SEC-022): a rotation is a second `secrets.set(name, new value)`, returns `SecretInfo`; effect = `secrets.get(name).version` and the `secret.set` audit lines of the name |
| `tokens.create` | `tokens.create(scope="read")` (issue + confirm), returns `Token`; effect = `tokens.list()` and the `token.created` / `token.confirmed` audit lines of the id |
| `machines.invite` | `machines.invite()` (issue + confirm), returns `Token` of scope `join-as-worker`; same effect |
| "the class raised is PYFT-011's rule" | repeatable writes (`cluster.deploy`, `secrets.set`, `tokens.create`, `machines.invite`) raise exactly `TransportError`; non-repeatable ones (`apps.rollback`, `jobs.run`) raise exactly `UnknownOutcomeError`, when every attempt reached the daemon and none was answered |

The record's "calling a repeatable write again changes nothing further" is read in two ways, both measured. R1 (judged for all
six): the same request with the same `Idempotency-Key`, sent again straight to the daemon, returns the original answer and adds
nothing. R2 (judged for `cluster.deploy` and `secrets.set`, where the API says a repeat is a no-op: "A no-op keeps its
revision", "Setting the same value again is a no-op"; recorded only for `tokens.create` and `machines.invite`, which make a new
credential on every call by design): a new call with a new key, same arguments, adds nothing.

## Setup

3 controllers (m1, m2, m4) and a worker (m3) on `nca-99c364ed`. Six proxies on the host, one per kind of write, each a TLS
endpoint (`helpers/shared/endpoint.py`, its own test CA; the SDK's key for it carries that CA) that forwards every request to the
first reachable controller with the admin key, reads the daemon's complete answer, and then, for a request that carries an
`Idempotency-Key` (a write), drops the client connection without sending one byte of the answer. Reads (`GET`, the handshake) are
relayed whole. The drop is a TCP FIN without TLS close_notify (`fin`), a TCP reset (`reset`) or a clean TLS close with no data
(`tls`), by case number n: n mod 3 = 0, 1, 2. Mode `once`: the first answer of each distinct key is dropped. Mode `every`: every
answer is dropped. Each case has its own resource (own app, job, secret), so each effect is counted per resource, from the
daemon (a client attached directly to m1, not through the proxy; the audit lines are read from the journal of the 3 controllers).

Each kind runs 10 cases `once` and 10 cases `every`, in this order. Phase A runs `cluster.deploy` and then `apps.rollback`,
alone on the cluster, so the cluster revision (`status().revision`) is counted too. Phase B runs `jobs.run`, `secrets.set`,
`tokens.create` and `machines.invite` at the same time, each on its own resources (counted per resource, never by the
cluster-wide revision). Phase C (beyond the record, reported apart) is the leader change.

## Expectations per case

Mode `once` (first answer of each key dropped):

- O1 the call returns normally (no exception).
- O2 the returned object equals the object parsed from the first answer the daemon gave (`Deployment`, `JobRun`, `SecretInfo`,
  `Token` including value, compared in memory only).
- O3 the proxy saw exactly 2 requests with the key of the write (first answer dropped, second relayed), both answered with the
  same status and the same body bytes (hash). For `tokens.create` and `machines.invite` the same holds for the issue request and
  for the confirm request (each: 2 requests, one key).
- O4 exactly one effect. `cluster.deploy` of a new app: the app has 1 history entry, its id is the returned `revision`, the
  returned action is `created`, and the cluster revision rose by exactly 1 (phase A). `apps.rollback`: the app's history went
  from 2 to 3 entries, the newest id is the returned `revision`, the cluster revision rose by exactly 1 (phase A). `jobs.run`:
  the job has exactly 1 run and it is the returned one. `secrets.set`: version 1 to 2, `secrets.get` says 2, 2 `secret.set` audit
  lines with outcome `ok` for the name (the setup and the case) and, after R2, 1 with outcome `unchanged`. `tokens.create`/`machines.invite`: `tokens.list()` gained exactly 1 token of the
  scope and it is the returned id, with 1 `token.created` and 1 `token.confirmed` audit line for that id.
- O5 R1: the same request with the same key sent straight to the daemon returns status and body equal to the first answer, and the
  effect count of O4 is unchanged (for tokens also 1 `token.created` line).
- O6 R2 (deploy, secrets): a new call with the same arguments adds nothing (history entries, cluster revision, secret version
  unchanged; deploy returns action `unchanged`). Recorded only: tokens.create, machines.invite add 1 token.

Mode `every` (every answer dropped):

- E1 the call raises exactly the class above (`type(exc) is cls`), no result is returned, and the text of the exception holds no
  part of a token value.
- E2 the proxy saw 5 or 6 requests with the one key of the write (5 attempts; the SDK resends once at no cost over a kept-alive
  connection that died before any answer byte), all dropped, all forwarded, and every answer the daemon gave has the same status
  and the same body hash (the original result, replayed). For tokens: no confirm request at all.
- E3 exactly one effect, the same counts as O4 except: `cluster.deploy` and `apps.rollback` cluster revision rise by exactly 1;
  for `tokens.create` and `machines.invite` the issuance is not confirmed: `tokens.list()` gains 0 tokens (PYCOR-032: an
  unconfirmed token is not listed), the proxy saw no confirm request, and the audit (read after the case) has exactly 1
  `token.created` line for the id the proxy captured.
- E4 R1 as O5. For tokens: after the replay of the issue request (same id, same value) and a confirmation of that id sent straight
  to the daemon, `tokens.list()` holds exactly 1 new token of the scope and it is that id; the audit then holds 1
  `token.created` and 1 `token.confirmed` line for the id (read at the end of the phase, for once and every alike).
- E5 R2 as O6.

Global: the `token.created` audit lines of the phase are exactly the ids the proxies captured (plus those made by R2), no
other; every key of a write has exactly one distinct answer body; no secret value, token value, key or bootstrap is printed or written.

Phase C, one case each for `jobs.run` (non-repeatable), `secrets.set` and `cluster.deploy` (repeatable), mode `once`: the first
request goes to the leader; after the leader's complete answer the proxy stops the leader's daemon (`systemctl stop nca`), and
only then drops the connection; the retry goes to another controller, which is relayed to a leader of a later moment. Expected,
reported apart from the record: the effect count is exactly 1 (as O4) after the old leader is back; a same-key replay on a
surviving controller returns the original answer; if the call returns, the result equals the original; if the SDK's 5 attempts
end before a leader is elected, the class raised is the one of E1 and the effect count is still 1. The leader seen after the call
differs from the leader before.

## Negative control

A copy of the SDK (`cp -rL`) where `Transport._call` makes a new `Idempotency-Key` for each attempt (a line added at the top of the
attempt loop). The same check (phases A and B, same counts) runs on it. Expected: it fails; `jobs.run` creates 2 runs in mode
`once` (and more in mode `every`).
