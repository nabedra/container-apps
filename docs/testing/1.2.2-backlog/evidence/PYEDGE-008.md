# PYEDGE-008: empty lists and page boundaries

Python SDK 1.2.2 (admin API v3), `sdk/python/src` of branch `bl/PYEDGE-008` at commit `46c12dc8f3681f7f8ad05e3f77d33351ee160b26` (helpers and this note are committed on top; no product file changed, `git status` shows only the new files). sha256 over the relative names and bytes of all `*.py` of `sdk/python/src/nabedra_container_apps` (names and bytes in `LC_ALL=C` order, as `run.sh` computes it): `847463a5a459ba2a4f68b32543efda3f6618dc56ca7f26c7a5428f77f2f5c550`. Daemon binary `~/nca123/rel/nca-99c364ed`, sha256 `92e7d313cb29297ff31ef4b423386cbb0046036c029cef405fe4ca75c5f4f6e9`; daemon source quoted from commit `99c364ed`. Python 3.14.4, OpenSSL 3.5.5, WSL Ubuntu.

Rerun: `bash docs/testing/1.2.2-backlog/helpers/PYEDGE-008/run.sh` (scripted part and control, about 40 s) and `bash docs/testing/1.2.2-backlog/helpers/PYEDGE-008/run_live.sh` (4 Docker machines, about 2.5 minutes, cleans up). Expectations, written before the first run: `helpers/PYEDGE-008/expectations.md`. Logs: `assets/PYEDGE-008/scripted/` (`run.log`, `cases.tsv` of 722 cases, `summary.json`), `control/`, `live/` (`run.log`, `stages.tsv`, `stages.json`, `uptime.txt`).

`uptime` (load average 1, 5, 15 minutes): start of the work 19:42:41, 12.83 11.14 11.93; scripted run 19:51:01, 8.88 8.25 10.13, end 19:51:17, 7.72 8.03 10.02; control start 19:51:17, load 7.72 8.03 10.02; live cluster check started 18:55:59 UTC (host clock 19:55:59), 8.72 7.43 9.09 and ended 19:56:22, 9.18 7.63 9.12. No bound of this record is a time.

## Reading, and what the reading table does not cover

Reading table: `crons.runs.list` is `jobs.runs.list` (`CronRun` is `JobRun`). `secrets.list` is unchanged. Nothing else is renamed. Two things the table does not cover, written down before the run (`expectations.md`) and not settled by me:

1. "L read from the `limit` the SDK sends": the SDK sends no `limit` unless the caller passes one (`_transport.py:1014-1015`, `if limit is not None: base.append(("limit", min(limit, PAGE_MAX)))`, `PAGE_MAX = 1000` at line 112). 13 of the 16 list methods have no `limit` parameter, and the 3 that have one (`apps.history`, `webhooks.deliveries`, `jobs.runs.list`) send none when it is `None`. So no L can be read from a default request. I read L as the page size the daemon then uses: 100 (`daemon/src/lib.rs:477-478` `page_limit_default: 100`, `page_limit_max: 1_000`; `daemon/src/api/http.rs:319-334` `page_request` clamps to 1..1000; `docs/api/v2.md` Pagination row). I did not change the SDK to send a limit.
2. `limit=` of the 3 methods is also a cap on the whole list (`docs/api/v2.md`: "an SDK `limit=` argument stops early and is also sent as the page size (capped at 1000)"). With `limit=k` the list holds min(N, k) items. Applied as documented.

## What N is reachable live, and how (said before the run)

Secrets: any N, 201 at most (one small write each). Runs: a finished run is trimmed to the newest 100 per job (`daemon/src/state/decl_cron.rs:20` `RUNS_KEPT = 100`, `trim_runs` at line 543, called when a run ends; a pending or running run is never trimmed), and 201 containers would overload the shared laptop. So the runs are runs of a manual job `edge-never` that no machine can take: it needs the label `edge008=nobody`, which no machine has. Each `cluster.jobs.run("edge-never")` made a real run of the daemon in state `pending`, started no container, and stayed `pending` through all 7 stages (read back from the daemon's own pages). They count as runs for the list; the trimming of finished runs was not exercised. N = 0, 1, 99, 100, 101, 200, 201 for both lists, on one cluster, in that order. Beyond 201 (L = 1,000 means up to 2,001 items), and everything that needs the daemon to send an empty page with a token or a repeated token, is covered on the scripted endpoint only.

## Setup

Live: `live prepare` and `live enroll` (prefix `nca-bl-pyedge008`, subnet 172.31.247, free before): controllers m1, m2, m4 and worker m3, each a systemd container with its own Docker, binary `nca-99c364ed`. The SDK client runs on the WSL host, attached to m1 (`https://172.31.247.11:7400`, the cluster CA from the key). Before any change the cluster held 0 secrets and 0 runs. The requests that leave the SDK are counted below it, by wrapping `ssl.SSLSocket.send` (every request line written to the socket; `page_token` values are replaced by `<t>` in the log). The independent client is `helpers/PYEDGE-008/raw_pages.py`: standard library only, a separate process (`python3 -I`), its own TLS verified against the CA of the key, the key read from stdin; it follows `next_page_token` itself and reports per page the status, the number of items, whether a token came and the requested fields. Scripted: `helpers/shared/endpoint.py` (test CA, request log), a server per list call that pages like the daemon.

The 16 list calls were found by introspection (`lists.found`: public methods of `Cluster` and its collections whose source contains `paginate(`, `iter_pages(` or `next_page_token`): `apps.history`, `apps.list`, `apps.pods`, `apps.sources`, `certificates.list`, `jobs.list`, `jobs.runs.list`, `machines.list`, `machines.pods`, `secrets.list`, `tokens.list`, `usage.costs`, `usage.query`, `volumes.list`, `webhooks.deliveries`, `webhooks.list`. The check stops if this set differs from its table (it did not: S5 passes). `usage.costs` (a `POST`) has its own page loop (`_usage.py:117-130`); the other 15 use `Transport.iter_pages`.

## Observations

Scripted, real package: `PASS: 0 of 722 cases failed in 16.1 s`, exit 0 (S1 448, S2 159, S3 18, S4a-f 96, S5 1).

1. A list call with 0 items returns `[]` after exactly one request: observed true. Scripted: the 16 calls with N = 0, at P = 100 and 1,000, plain and trailing server: 64 cases, each a `list` equal to `[]` after exactly 1 request. Live: `secrets.list()` and `jobs.runs.list()` on the empty cluster: 0 items, 1 request each (the independent client read 1 page of 0 items).
2. With N items and page size L, for N in 1, L-1, L, L+1, 2L, 2L+1, exactly N distinct items in server order: observed true. Scripted S1: 16 calls x P in 100, 1000 x plain and trailing x N in 0, 1, P-1, P, P+1, 2P, 2P+1 (up to 2,001 items): 448 of 448 cases return a `list` of N items, all distinct, equal to the generated items in order; the first request carries no `page_token`, each later one exactly one, equal to the token of the previous answer. Live (L = 100, nothing sent by the SDK; the daemon's pages as the independent client read them):

   | N | secrets: items, SDK requests, raw page sizes | runs: items, SDK requests, raw page sizes |
   |---|---|---|
   | 0 | 0, 1, [0] | 0, 1, [0] |
   | 1 | 1, 1, [1] | 1, 1, [1] |
   | 99 | 99, 1, [99] | 99, 1, [99] |
   | 100 | 100, 1, [100] | 100, 1, [100] |
   | 101 | 101, 2, [100, 1] | 101, 2, [100, 1] |
   | 200 | 200, 2, [100, 100] | 200, 2, [100, 100] |
   | 201 | 201, 3, [100, 100, 1] | 201, 3, [100, 100, 1] |

   In all 14 stages the SDK's items (identity and fields: `name`, `version` for a secret; `id`, `job_id`, `state` for a run) equal the independent client's items in order; the secrets are `edge-0000` upward in name order; the runs are the runs this check made, all `pending`, newest first by (`created_at`, `id`) as the daemon's own pages show.
3. It stops when an answer carries no `next_page_token`, with ceil(N/L) requests, or one more when the server sends a token on a full last page: observed true. Scripted: the request count equals ceil(N/P) for the plain server and one more for N a multiple of P (N > 0) for the trailing server, in all 448 cases (for example at P = 1000, N = 2001: 3 plain, 3 trailing; N = 2000: 2 plain, 3 trailing). Live: requests = ceil(N/100) at every N (1, 1, 1, 1, 2, 2, 3 for N = 1 to 201; 1 for N = 0), equal to the number of pages the daemon sent. The daemon sent no token on a full last page (N = 100: one page; N = 200: two pages), so the "one more" branch was observed on the scripted server only.
4. An empty page that carries a token is followed, not taken as the end: observed true. Scripted S4a: an empty page with a token, then a page of 3: 16 of 16 calls return the 3 items, in order, after exactly 2 requests. Extra: 5 empty pages with distinct tokens then 3 items (S4e): 16 of 16 return the 3 items after 6 requests; an empty page with a token then an empty page with a null token (S4f): 16 of 16 return `[]` after 2 requests.
5. A token repeated by the server raises `TransportError` instead of looping or silently returning a partial list: observed true. Scripted: the same token twice (S4b): 16 of 16 raise exactly `TransportError` (`type(error) is TransportError`) after exactly 2 requests, and no list is returned; a token that repeats after two other pages (t1, t2, t1; S4c): 16 of 16 raise exactly `TransportError` after exactly 3 requests, no list; extra, an empty page with t1 then an empty page with t1 (S4d): 16 of 16 raise `TransportError` after 2 requests. The daemon never repeats a token, so this was not seen live.
6. The `limit` the SDK sends is a positive integer of at most 1,000: observed true for every `limit` that was sent, and observed that none is sent on a default call. All requests of all scripted cases: 1,226 requests, 186 with a `limit` and 1,040 without; the values sent are 1, 7 and 1000, each a plain decimal in 1..1000 (S2: `limit` 1, 7, 1000, 1001 and 2**64 give 1, 7, 1000, 1000, 1000, and the page size asked is min(k, 1000) in all 159 S2 cases); `limit` 0, -1, `True`, `False`, 1.5 and `"10"` raise `ValidationError` with 0 requests logged, for each of the 3 calls (18 of 18). Default calls: S1 (all 16 calls, 448 cases) found 0 cases with a request that carries a `limit`; live, 0 of the SDK's requests of the 14 stages carry one. So the task's "an integer from 1 to 1,000 on every list call" does not hold in the form "on every list call there is one": on 16 of 16 calls a default call sends no limit and the daemon's default of 100 applies, and a limit is sent only when the caller passes `limit=` to one of 3 methods. Whether that fails the sentence is for the verdict; the numbers are above. Live with an explicit limit (`jobs.runs.list(limit=k)` at N = 201): k = 1, 100, 150, 201, 1000 return 1, 100, 150, 201, 201 items, the first items of the daemon's order, each in 1 request, and the request carries `limit=min(k, 1000)`. The daemon, read raw: `limit=1000` and `limit=1001` give 1 page of 201 items without a token (1001 is clamped); `limit=1` gives 1 item with a token; `limit=0` gives `400 invalid`.

Live (secrets and runs), real package: `PASS: 0 of 19 rows failed` (14 stages and 5 explicit-limit rows), exit 0.

## Negative control

A copy of the package (`cp -rL` into a temporary directory, patched there, removed afterwards; `git status` of `sdk` and `daemon` is empty after) that stops at the first empty page: `Transport.iter_pages` returns when `items` is empty, `UsageCollection.costs` returns `rows` when `items` is empty (the diff is in `assets/PYEDGE-008/control/run.log`). The same `check.py` on the copy: `FAIL: 64 of 722 cases failed`, exit 1. Failing cases: S4a 16 of 16 (`FAIL S4a secrets.list empty page with a token, then 3 items: returned 0 items; 1 requests`), S4d 16 of 16 (returns `[]` instead of raising), S4e 16 of 16 (`returned 0 items; 1 requests`), S4f 16 of 16 (1 request instead of 2). No case of S1 (448), S2 (159), S3 (18), S4b, S4c or S5 fails. This is what `expectations.md` predicted, and it is the failure the record names: the scripted case "an empty page with a token, then a page of 3 returns 3" fails on all 16 calls. The control was run on the scripted part only, as the record names it.

## Not observed, and limits

- Live: an empty page with a token, a repeated token and N above 201 (the daemon never sends them, and L = 1,000 cannot be asked of a default call). The full-last-page token branch of the live sentence was seen on the scripted server only.
- Live N = 101 to 201 are pending runs of one job, not finished runs; the daemon keeps at most 100 finished runs per job, so a list of 101 finished runs of one job cannot exist. Finished runs of several jobs were not tried.
- L = 1,000: scripted only (P = 1000 server), never live; the SDK cannot ask a default list for it.
- The 14 other list calls were exercised on the scripted server only; live only `secrets.list` and `jobs.runs.list`.
- Source reading only, not run: a token that is the empty string or not a string raises `TransportError` (`_transport.py:1035`); a server that sends an endless chain of distinct tokens (empty pages) is followed without a page limit.
- Filters (`labels`, `state`, `app_id`, `job_id`) on follow-up pages were not checked.
- Counting below the SDK is the `ssl.SSLSocket.send` wrapper; retries by the SDK would show as extra request lines (none did).
- Timing: the machine was shared (load 6 to 13 over the run); no case depends on time.

## Product defects

None against a sentence of the record. For the verdict: the SDK sends no `limit` on any default list call (16 of 16, `_transport.py:1014-1015`), so the task's reading "an integer from 1 to 1,000 on every list call" is false as written while the record's "the `limit` the SDK sends is a positive integer of at most 1,000" is true of every limit sent.

## Verdict

PASS. `secrets.list()` and `jobs.runs.list()` return exactly N distinct items in the order of the raw pages for N of 0, 1, 99, 100, 101, 200 and 201, with 1, 1, 1, 1, 2, 2 and 3 requests. All 16 list calls do the same on the scripted endpoint at every boundary, with pages of 100 and 1,000. An empty page that carries a token is followed, and a repeated token raises `TransportError` instead of a partial list. The control that stops at the first empty page fails in exactly those cases.

The SDK sends a `limit` only when the caller gives one, and then it is from 1 to 1,000. Without it the daemon's page of 100 applies, so L is 100 in the live part (reading table).
