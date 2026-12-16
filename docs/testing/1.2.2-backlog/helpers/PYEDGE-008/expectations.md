# PYEDGE-008: expectations, written before the first run

Record: a list call with 0 items returns `[]` after one request; with N items and page size L, N in 1, L-1, L, L+1, 2L, 2L+1,
it returns exactly N distinct items in server order and stops on an answer without `next_page_token`; an empty page with a
token is followed; a repeated token raises `TransportError`; the `limit` the SDK sends is a positive integer of at most 1,000.
Pass: live `secrets.list()` and the runs list with N in 0, 1, L-1, L, L+1, 2L, 2L+1 (L from the `limit` the SDK sends):
N distinct items in order, ceil(N/L) requests (one more when the server sends a token on a full last page); scripted: an
empty page with a token then a page of 3 returns 3; the same token twice raises `TransportError` after at most 2 requests;
negative control: a build that stops at the first empty page fails the scripted case.

## Reading (README table, nothing else)

`crons.runs.list` is `jobs.runs.list` (`CronRun` is `JobRun`). `secrets.list` is unchanged. Nothing else of the record is
renamed. Two gaps of the table, written down here and not settled by me:

- The SDK sends no `limit` unless the caller passes one. `sdk/python/src/nabedra_container_apps/_transport.py`, `iter_pages`:
  `if limit is not None: base.append(("limit", min(limit, PAGE_MAX)))`, `PAGE_MAX = 1000`. `secrets.list()` and 12 other
  list methods have no `limit` parameter at all; `apps.history`, `webhooks.deliveries` and `jobs.runs.list` take
  `limit=None`. So "L read from the `limit` the SDK sends" has no value for a default call. I read L as the page size
  the server uses then: the daemon's default 100 (`daemon/src/lib.rs` `page_limit_default: 100`, `page_limit_max: 1_000`
  at commit `99c364ed`; `docs/api/v2.md` Pagination row: default 100, max 1000). I do not change the SDK to send a limit.
- `limit=` of the three methods that take it is also a cap: the SDK stops after that many items (`docs/api/v2.md`
  Pagination row: "an SDK `limit=` argument stops early and is also sent as the page size (capped at 1000)"). So for these
  calls with an explicit `limit=k` the list holds min(N, k) items, not N. This is the documented contract, applied as such.

## What is a list call (introspection)

A public method of `Cluster` or of a collection of it whose source contains `paginate(`, `iter_pages(` or `next_page_token`
(`lists.found`). Expected result of the introspection of 1.2.2 (read from the source before the run): 16 calls: `apps.list`,
`apps.pods`, `apps.sources`, `apps.history`, `certificates.list`, `jobs.list`, `jobs.runs.list`, `machines.list`,
`machines.pods`, `secrets.list`, `tokens.list`, `usage.query`, `usage.costs`, `volumes.list`, `webhooks.list`,
`webhooks.deliveries`. The check stops if the found set differs from the table `lists.CALLS`. Three have a `limit` parameter
(`apps.history`, `jobs.runs.list`, `webhooks.deliveries`). `usage.costs` is a `POST` with its own page loop in `_usage.py`.

## Scripted part (endpoint.py, test CA, 127.0.0.1; no daemon)

A scripted server for each call answers `limit` and `page_token` like the daemon: page size = `limit` clamped to 1..1000 when
sent, else P; the token is opaque (`pc1.<offset>.<tag>`); the last page has `next_page_token` null. Flavour `plain`: a full
last page has a null token. Flavour `trailing`: a full page (also the last) carries a token, and the page after it is empty
with a null token ("a token on a full last page"). Items are wire items valid for each call (`lists.py`), unique, in index order.

S1 matrix, every one of the 16 calls, P in 100 (the daemon's default L) and 1000 (its maximum L), flavour plain and trailing,
N in 0, 1, P-1, P, P+1, 2P, 2P+1 (so up to 2,001 items): 16 x 2 x 2 x 7 = 448 cases. Per case:
(a) the result is a `list`, of length N, whose identities equal the N generated identities in generation order, all distinct;
(b) requests = 1 for N = 0, else ceil(N/P), plus 1 for flavour trailing when N is a multiple of P and N > 0; every request is
for the call's method and path and no other request is sent;
(c) the first request carries no `page_token`, and every later one carries exactly one `page_token`, equal to the token of the
previous answer;
(d) no request carries a `limit` (the default call sends none).
S2 explicit `limit=k` for the 3 calls that take it, k in 1, 7, 1000, 1001, flavours plain and trailing, page size = min(k, 1000)
= s, N in 0, 1, s-1, s, s+1, 2s, 2s+1, k-1, k, k+1 (each only when 0 <= N <= 2,001, once): the result holds min(N, k) first items
in order, all distinct; every request carries exactly one `limit` = min(k, 1000) (a decimal integer); requests =
1 for min(N, k) = 0, else ceil(min(N, k)/s), plus 1 for flavour trailing when N < k, N > 0 and N is a multiple of s.
S3 limit values refused: for the 3 calls, `limit` 0, -1, True, False, 1.5, "10": `ValidationError` and 0 requests logged.
`limit=2**64` is accepted and sends `limit=1000`.
S4 per call (16), three scripts, flavour irrelevant:
 (a) an empty page with a token, then a page of 3 with a null token: the result is the 3 items in order after exactly 2 requests;
 (b) a page of 3 with token T, then (for the request carrying T) a page of 3 other items with the same token T: exactly
     `TransportError` (class and no subclass named `UnknownOutcomeError`), no list is returned, exactly 2 requests;
 (c) pages A (3 items, token t1), B (3 items, token t2), C (3 items, token t1 again): `TransportError`, no list returned,
     exactly 3 requests;
 extra to the record: (d) an empty page with token t1, then an empty page with token t1: `TransportError` after 2 requests;
 (e) 5 empty pages with distinct tokens, then 3 items with a null token: the 3 items after 6 requests;
 (f) an empty page with a token, then an empty page with a null token: `[]` after 2 requests.
S5 introspection: found set equals the table; the 3 limit parameters are the 3 flagged `takes_limit`.
S6 the `limit` of every request of S1 to S4 (all cases): count of requests with and without one, set of values; the values
must all be integers 1..1000. The default calls send none: expected 0 of the 13 default calls send a `limit` (count recorded).

Exit 0 only when every case holds.

## Negative control

A copy of the SDK (`cp -rL`, patched copy only) that stops at the first empty page: in `Transport.iter_pages`, after reading
`items`, `if not items: return`; in `UsageCollection.costs`, `if not items: return rows`. The same `check.py` on the copy must
exit non-zero. Expected: the failing cases are exactly the empty-page cases of S4, (a), (d), (e) and (f) for the 16 calls (64
cases): (a) returns `[]` instead of 3 items; (d) returns `[]` after 1 request instead of raising; (e) returns `[]` after 1 request;
(f) returns `[]` after 1 request instead of 2. No case of S1, S2, S3, S5 or of S4 (b) and (c) fails (a full last page with a
token ends in an empty page, and the mutant then returns the items it has). The real package must exit 0.

## Live part (3 controllers m1, m2, m4 and worker m3, binary `nca-99c364ed`; the client is the SDK of this clone on the host)

What N is reachable live. Secrets: any N; each secret is one small write, 201 at most. Runs: a finished run is trimmed to the newest
100 per job (`daemon/src/state/decl_cron.rs` `RUNS_KEPT = 100`, `trim_runs` at the end of a run; a pending or running run is
never trimmed) and 201 containers would overload the shared laptop. So N runs come from a manual job that no machine can take
(an unsatisfiable `requires` label, or a `reserved_cpu` no machine has; whichever admission accepts; the run stays `pending`
and starts no container): `cluster.jobs.run("edge-never")` N times. These are real runs of the daemon in state `pending`, not
finished runs; the finished-run trimming is therefore not exercised. N = 0, 1, 99, 100, 101, 200, 201 for both, reached
in this order on the same cluster (secrets and runs are separate lists; N is the total after each stage).
Per stage and per list (secrets, runs): L = 100 (nothing is sent: the daemon's default).
(a) the SDK list holds N items, all distinct, in the order of the raw pages;
(b) an independent client (stdlib only, no SDK, its own TLS to the daemon, a separate process) reads the raw pages by
following `next_page_token`; the concatenated raw items equal the SDK's items in identity and order (`name`/`version` for a
secret; `id`, `job_id`, `state` for a run), and for N > 0 the first raw page has min(N, 100) items;
(c) the SDK sent requests = pages the daemon sent: ceil(N/100) (N = 0: 1), or one more when the daemon sends a token on a
full last page (the raw read shows which); counted at the SDK's transport call, and the target of each shows no `limit`;
(d) for runs: raw state of every run is `pending`; the order is the daemon's (newest first, `created_at` descending).
After the 7 stages: `secrets.list` with a raw read with `limit=1000`: 1 page of 201 (the daemon's maximum L). Not judged: the
time of each call.
The live part cannot show empty pages with a token, repeated tokens or N above 201 (scripted part only).

Bounds: no timing bound. Load average at the start and the end of each part.
