# EDGE-010 expectations (fixed before the counted run)

Record: "Malformed declaration rejected whole". On 1.2.2, binary `nca-dc345086`, API v3.

## How the record is read on 1.2.2

The README table maps: `apps.deploy`, `crons.deploy`, `webhooks.deploy` to `cluster.deploy(...)`; `Cron` to `Job(schedule=...)`; `Connection(a, b)` to
`connects_to` on the source app; `cluster.crons` to `cluster.jobs`. Written down here because the table lacks them:

- "valid 3-app `cluster.deploy` document": a `POST /v3/deploy` body `{"resources": [item, item, item]}` of items `{"kind", "spec"}`. A defect in a
  job (cron) or a webhook has the kind it needs, so such a document has two apps and the defective job or webhook; the document of an app defect has
  three apps. The defect sits at position `(n - 1) % 3`, so every position is covered.
- `nca app deploy -f` is `nca deploy -f FILE` (`nca --help`: "Apply a v3 JSON batch with a resources array"; the table of IDM-201 says "the command is
  `nca deploy -f`"). The file is the body, byte for byte the text posted directly. The CLI runs on a controller (socket), `--json`.
- The SDK: `ValidationError` is read at the transport of the SDK (`Cluster._transport.request("POST", "/v3/deploy", body)`, the call `Cluster.deploy`
  makes after its own validation), so the SDK's local validation cannot refuse it.
- "cron interval" is a job `schedule` of the interval form (`"10x"`, `"-5s"`, `"0s"`); a cron `timeout` is the `timeout` of a job (the handler's is EDGE-306's).
- A "connection" is `connects_to` of an app (`connects_to` entries); there is no connections collection.
- "Simulated cluster, 3 voters": the live cluster of 3 controllers (`m1`, `m2`, `m4`) and a worker `m3`, as decided for the run. "The fake runtime's
  container starts": `start` events of Docker, read on all 4 machines for the whole run (one `docker events` per machine). "The event count": the events of
  `GET /v3/events` after the cursor taken before the case, without `capacity.needed` and `machine.idle` (made by the leader's capacity task alone).
- Nothing in the record is about `usage.query`, `usage.costs`, prices or price sheets.

## The corpus

`corpus.py`: 57 defective documents, classes U 11 (unknown field at the top, in `scale`, in a scale rule, in a route, in a volume, in the image object, in
a secret reference, in a job, in a webhook, in a webhook secret, beside `kind` and `spec`), T 14 (wrong JSON types), N 4 (`connects_to` entries), D 9
(durations, `0s`, `-5s`, `10x` as a schedule interval, an Autoscale cooldown, a stop timeout, `max_runtime`), C 4 (job timeout), S 4 (sizes `8GB2`,
`-1Mi`), P 5 (cpu negative, not a number, not finite, `max_cpu`), K 4 (schedules, `0 0 30 2 *` among them), Z 1, R 1 (`retries` -1). Each case has a twin:
the same document with the defect repaired (or the unknown field left out). The expected path of case `n` is `resources[p].<f>` of the table in `corpus.py`.

## Per case (every case, in order, nothing skipped)

1. A settled dump before (two dumps 3 s apart that are equal, at most 60 s), then the three refusals in turn, each followed by a dump: (a) raw `POST
   /v3/deploy` of the text, (b) `nca --json deploy -f /dev/stdin` on a controller, (c) the SDK transport. The three go to three different controllers
   (rotating with the case number), the dumps are read through `m1`.
2. Each refusal: raw `400` `invalid`; CLI exit 1, empty stdout, error code `invalid`; SDK `ValidationError` with status 400 and code `invalid`. The
   answer names the path: it is `resources[p].<f>` or a path below it (a longer path that starts with it plus `.` or `[`). A path that is missing or is
   an ancestor of that path is not a pass for the sentence "names the offending path". The CLI's message equals the raw message and its path equals the
   raw path (the suffix ` (request ID)` of the CLI is removed).
3. After each refusal, compared with the dump taken before it: no key of the API state differs (apps and jobs with declaration, version, status, pods,
   sources, runs, webhooks, secrets, volumes, `status/revision`) and no table of the stored state of the three controllers (as in `lib.py`); the cluster
   revision, `apps.list()`, `jobs.list()` (the crons), `webhooks.list()` are equal; no event other than the two background types has an id above the
   cursor taken before the case; no Docker `start` event on any of the 4 machines between the dump before and the last dump after.
4. Then the valid twin is posted once (raw, through a controller): `200`, the revision is the one before plus 1, each of the three resources exists with
   the declared content, and the same twin is not posted twice. The harness then removes the three resources.
5. A case in which the twin is refused is not counted as a valid case ("refused for another reason").

Pass of the record: every case meets 1 to 4 on all three transports, except what the product does differently, which is reported as it is.

## Negative control

A debug build of `dc345086` with `ignore-unknown-fields.patch` (every `deny_unknown_fields` of `daemon/src/v2/wire.rs` removed: the declaration types
ignore unknown fields). Cases run: the 11 of class U, the first case of T, of D and of K (14 cases, `check.py --control`). Expected: the first case (an
unknown field at the top of an app) is accepted (raw `200`) and the check fails there; the cases of other classes are still refused. The control must fail
in the way the record names: the first case accepted.

## Known before the run (from probing the cluster once, a harness shake-down, no counted run)

A non-finite number can be written in JSON only as `1e999`. The daemon answers `invalid JSON: number out of range` with no path, and the CLI refuses the
file before it sends it. That case (`P`, "not finite") is expected to fail the sentence "names the offending path"; it stays in the corpus and is reported
as it is.
