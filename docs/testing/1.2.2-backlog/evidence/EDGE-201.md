# EDGE-201: join tokens default to 15 minutes and one use and are never unlimited

Release 1.2.2 (`nca 1.2.2`), daemon source commit `acee3f27`, binary `~/nca123/rel/nca-acee3f27` (sha256 `70f0b1ce86666f2c908922fa9edb1ac8ba989d585619eb87d11ae3907a0092bc`, the same file installed as `/usr/local/bin/nca` on every machine). Host: WSL Ubuntu, Docker 29.1.3 (machines: Docker 26.1.5), Python 3.14.4, kernel 6.18.58.1-microsoft-standard-WSL2, tcpdump 4.99.6. Cluster `nca-bl-edge201`, subnet `172.31.241`: controllers m1, m2, m3 (3 voters) and idle joiners m4, m5, m6 (systemd containers with their own Docker), a registry and a client container for the SDK. The leader was m1 at the start and m3 at the end of the counted run (a leader change during the live part, not caused by the check as far as the data shows). The check, `expectations.md` and the mutant patch are commit `03ede65e`, made before the counted run. The check was changed afterwards (see "Harness faults and reruns"), and the changes are in the commit of this note.

Rerun: `bash docs/testing/1.2.2-backlog/helpers/EDGE-201/run.sh` (about 16 minutes of check, the live part needs 15 minutes of real time). `MATRIX_ONLY=1` runs only the matrix part on a 3-controller cluster, `IDLE_ONLY=1` the 5-minute quiet sample, `CONTROL=1` the negative control (needs the mutant built by `~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-201/omitted-max-uses-is-unlimited.patch ~/nca123/rel/mut-EDGE-201 acee3f27`).

Assets in `assets/EDGE-201/`, one directory per run, each with `check.log` (one line per expectation, with its numbers), `requests.jsonl` (every request sent: moment, scope, body fields, status, error code and path; no token value and no key), `results.json`, `env.json`, `env.txt`, `summary.txt` (tables made by `helpers/EDGE-201/summarize.py`), `stdout.log`, `up.log`; large files are gzipped. `product/` is the counted run (also `machine-rows-after.txt`, the machine rows read afterwards), `product-R/` the part R run on the same cluster, `product-matrix-rerun/` the rerun of the matrix, `idle-characterisation/` the quiet sample, `control/` the mutant. Secrets scan of the assets found nothing; no token value, key or private key is stored. The packet captures are not kept; they are reduced to times in `results.json`.

Load average of the host (`uptime`, load 1 min / 5 min / 15 min) and free space on C: counted run 8.21 7.10 7.42 at 17:10:35 UTC, 46 GB; its timing gates passed without waiting (part T at 6.43, live part at 6.39); end of the check about 17:26 UTC at 6.48 7.35 7.11. Matrix rerun 4.21 6.05 6.67 at 17:31:28, 43 GB. Idle sample 0.93 3.69 5.56 at 17:36:44, 44 GB. Control 1.35 1.67 3.90 at 17:43:43, 48 GB. The load beside every timed request is given below.

## What was read, and how the record maps onto 1.2.2

Reading table (README.md "How a 1.1 record is read on 1.2.2") and the rows SEC-004 and PYCOR-032: join tokens come only from `machines.invite` (`POST /v3/machines:invite`, then `POST /v3/tokens/{id}:confirm`); `POST /v3/tokens` (`tokens.create`) issues the admin, read and infrastructure keys and refuses a join scope. The SDK takes numeric seconds, duration strings and `timedelta` (PYEDGE-004). Not covered by a table row, and read as follows (all in `expectations.md`):

- "5 scopes": join-as-worker, join-as-controller, admin, read, infrastructure (`deploy` is not run; see "Not observed").
- "7 `expires_in` x 7 `max_uses`": the 7 values of each are drawn in `check.py` (valid, omitted, 0, negative, fractional, boolean, string); for a scope that does not take `max_uses` the documented answer is `invalid` for any `max_uses`. 245 combinations, predicted 27 documented and 218 refused before the run.
- "created_at": the 1.2.2 `Token` wire type has no `created_at`. It is read as `pending_until - 300000` of the stored, unconfirmed row (`PENDING_MS` 300000), and the check is "`expires_at - 900000` equals it within 50 ms".
- "a join succeeds": the peer request `POST /v3/join` sent by a test joiner of the harness (as in IDM-002 and SEC-002: the body of `JoinRequest`, written at socket level; the machine row stays `joined` 0). The live part uses the real `nca join` on real machines.
- "the state dump": per-table sha256 of `select * from <table>` of the stored state (`/var/lib/nca/state.db`, 88 tables) of each of the 3 controllers, plus `GET /v3/tokens`, `/v3/events`, `/v3/machines`, `/v3/cluster/status`.
- Release 1.2.3 usage and price items: no sentence of this record concerns them. Nothing was left out for that reason.

## Observations, sentence by sentence

Counted run on the real binary (`product/`): 2104 checks, 2087 hold, 17 fail. The 17 are all explained below and none is a defect of the product against a sentence of the record: 15 are a fault of the harness in the matrix (fixed in the rerun), 1 is the J2 timing miss of the live part and 1 is the harness's own idle probe.

### The matrix

Sentence "5 scopes x 7 `expires_in` x 7 `max_uses`, at least 100 combinations". Observed: 245 combinations sent (5 x 7 x 7), every one on the wire (`requests.jsonl`, line count equals), in the counted run and again in the rerun. Per scope: join-as-worker 9 documented and 40 refused; join-as-controller 9 and 40; admin 3 and 46; read 3 and 46; infrastructure 3 and 46. Total 27 documented and 218 refused, equal to the prediction.

Sentence "Every combination returns the documented token or `invalid`". Observed: the 27 documented calls answered HTTP 201 and, after the confirm, 200 with the token `active`, the scope asked for, `expires_at` equal to the issue moment plus `expires_in` (24 with an expiry, inside the host-clock bracket of the call; 3 with no expiry), `uses_left` as asked (the default 1 for a join scope with `max_uses` omitted), the value present, and the token listed by `GET /v3/tokens` with the same scope, `expires_at`, `uses_left`: 27 of 27. The 218 refused calls were all HTTP 400 with code `invalid`, the path naming the field (`expires_in` in 36, `max_uses` in 78, both in 104): 218 of 218. In the SDK (part S) 83 refused calls raised `ValidationError` with code `invalid` (83 of 83) and 36 documented calls returned the documented token (36 of 36; the SDK's numeric `expires_in` is seconds). Explicit `null` for both fields (part M+, 5 scopes) gave the defaults: 25 of 25 rows hold. Labels (part L): `{"k":"v"}` accepted on join-as-worker, `{}` accepted on all 5 scopes, a non-empty `labels` refused `invalid` at `labels` on the other 4, and a join scope on `POST /v3/tokens` refused `invalid` at `scope` ("use machines.invite") for both: 54 of 54 rows hold. `tokens.create` in the SDK has no `max_uses` and no `labels` parameter (`TypeError`) and refuses a join scope.

Sentence "each rejected call leaves `tokens.list()` and the state dump unchanged". Observed: for all 218 refused calls `tokens.list` (API), the event list (count and last id), the machine list and the cluster status (machine count, revision) were unchanged (218 of 218 each), and so were the 86 tables other than the `machine` and `applied` tables named next. In the counted run the stored `machine` table changed during 5 of the refused calls and the stored `applied` table (the Raft applied index) changed during 2 calls; in the rerun the `applied` table changed during 2 calls. See "Harness faults and reruns": both are changes that no request made, so the sentence's "state dump unchanged" is observed for 213 of 218 refused calls in the counted run (all rows), and for 216 of 218 in the rerun (all rows hold except `applied` at 2 calls, 6 rows, 2 calls x 3 controllers). In both runs every row about the other 86 tables holds for 218 of 218.

### The default token

Sentence "A default worker token: a join succeeds once". Observed (D2): the default worker invite (no `expires_in`, no `max_uses`) answered 201, confirm 200, `uses_left` 1. The first join with it answered 200 with a machine id and a block and added exactly 1 machine record; `uses_left` was then 0 in the stored row and in the API list, `expires_at` unchanged. Real `nca join` (part R, separate invocation, load 6.35 6.64 6.88): default worker token, `nca join` on m5 through m3 ran from 0.841 s to 2.579 s after issue, exit 0, machine `000000000000000a`, m5 initialised.

Sentence "a second join is refused with `uses_left == 0`". Observed (D2): the second join with the same token answered 401 `unauthenticated`, message "join token has no uses left", no machine, block or certificate in it; `uses_left` stayed 0 (API and stored row); it added no machine record, and cluster status, events, machines, `tokens.list` and the stored state of 3 controllers (all rows) were unchanged by it. Part R with the real CLI: `nca join` on m6 through m2 ran from 2.579 s to 3.229 s after issue, exit 1, `unauthenticated` "join token has no uses left", m6 not initialised, machines 9 to 10 (only the first join added one), stored and API `uses_left` 0.

Sentence "`expires_at` is `created_at` + 900000 ms". Observed (D1): `expires_at` is 900000 ms after the issue moment (issue 1797873060894 ms, host-clock bracket 1797873060893 to 1797873060909, `expires_at - expires_in` inside it), and `expires_at - 900000` differs from `created_at` (`pending_until - 300000` of the stored, unconfirmed row) by -1 ms (limit 50 ms). The default controller invite gives the same. The SDK `machines.invite()` with no other argument gives `uses_left` 1 and 15 minutes for both roles (D4; the SDK sends `expires_in="15m"` and `max_uses=1` itself, so D4 does not test the daemon default).

### The short times

Sentence "a worker token with `expires_in` 2000 is accepted 1 s after issue and refused 2.5 s after issue". Observed (part T; ms after the issue moment `expires_at - 2000`, one connection opened beforehand for each send; load 1 min / 5 min / 15 min at the send: 6.43 6.77 7.30 for the sends at +1.0 s and 6.39 6.76 7.29 for the sends at +2.5 s):

| Token | +1.0 s sent / answered | Answer | +2.5 s sent / answered | Answer |
|---|---|---|---|---|
| worker (`max_uses` 2) | 1001.4 / 1027.9 | join 200 | 2500.5 / 2502.4 | 401 `unauthenticated`, "join token expired" |
| admin key | 1000.5 / 1002.5 | 200 | 2500.4 / 2501.2 | 401 `unauthenticated` |
| read key | 1000.7 / 1002.3 | 200 | 2500.6 / 2501.4 | 401 `unauthenticated` |

The worker token had `max_uses` 2 so that the +2.5 s refusal is not a use-count refusal; its stored `uses_left` was 1 after the join and 1 after the refusal, and one machine record was added by the join and none by the refusal. The scripted joins here use the test joiner (machine row `joined` 0), not a real machine.

Sentence "an admin key with `expires_in` 2000 works at 1 s and is refused at 2.5 s". Observed: the admin key answered 200 at 1000.5 ms (answer 1002.5 ms) and 401 `unauthenticated` at 2500.4 ms (answer 2501.2 ms), table above; the read key behaved the same way.

Sentence "a `max_uses=3` token enrols 3 machines and refuses the 4th". Observed (D3): `max_uses` 3 answered 201/200 with `uses_left` 3; 3 joins answered 200 with 3 distinct machine ids and 3 distinct blocks; `uses_left` 2, 1, 0 after them; the 4th join answered 401 `unauthenticated` "join token has no uses left", carried no machine, and changed nothing (events, machines, status, `tokens.list`, 3 controllers' stored state: all rows hold).

### Live, on real Docker machines, real clock

Tokens issued at the same moment T0 (A and B default worker tokens, C admin key with `expires_in` 600000); seconds after issue are from `expires_at - expires_in` of each token. Every request below is a real HTTP request or a real `nca join` process in a machine container; the capture is a `tcpdump -s 200` of the bridge and shows the moment the request reached the controller.

Sentences "a join at 14:59 with a default token succeeds once" and "a fresh default token used at 15:01 is refused".

- A and B: `expires_at` is issue + 900000 ms and `uses_left` is 1 for both; C: `expires_at` is issue + 600000 ms, `uses_left` null.
- J1 (real `nca join` on m4 via m1, token A): command started 898.377 s after issue (the calibration of the part before shows the request reaches the controller 0.624, 0.623 and 0.625 s after the command starts, measured on m4, m5, m6 with refused joins), the SYN at 899.032 s, the request at the controller 899.049 s, the last packet of the answer 900.331 s, command end 901.721 s. Exit 0, machine `0000000000000009`, m4 initialised, the audit line `machine.joined` at the answer time, stored `uses_left` of A 0. Load at start 6.58 7.40 7.12. The request reached the controller 0.951 s before 15:00; its answer finished 1.28 s after it and 0.331 s after the 15:00 mark.
- J3 (real `nca join` on m6 via m1, token B, never used before): the request reached the controller at 901.084 s after issue. Refused, `unauthenticated` "join token expired", m6 not initialised, B's stored `uses_left` still 1. J3 was aimed at 901.0 s.
- Exactly one machine record was added by the live part (8 to 9).

Sentence "an admin key with `expires_in` 600000 works at 9:59 and is refused at 10:01". Observed (K1, K2; raw HTTP requests on connections opened beforehand): K1 sent at 599.001 s and answered at 599.002 s, HTTP 200 (load 6.38 5.95 6.62); K2 sent at 601.000 s and answered at 601.001 s, HTTP 401 `unauthenticated` (load 6.27 5.94 6.61).

Rows of the live part: 29 hold, 1 fails. The failing row is J2 (below).

### Negative control

Sentence "a build that treats an omitted `max_uses` as unlimited fails the default check". Mutant (`omitted-max-uses-is-unlimited.patch`, commit `acee3f27`; debug build sha256 `aa7fd6275798240c34c13cb4be36b30e16838565cb565ba29b9ccde1342848d9`): in `daemon/src/api/v2/tokens.rs` the default `max_uses` of 1 for join scopes is removed (the option goes through to `issue`), a `max_uses` of `Some(0)` is still refused; in `daemon/src/state/tokens.rs` the apply step no longer demands `uses_left` for join tokens. Same check, a fresh 3-controller cluster, order M, S, D (no T and no live part; they need the real clock for minutes, and the default check is the record's sentence): `control/`, 2049 checks, 29 fail. Failing rows:

- Default check (D): 15 rows. D1: `uses_left` is null (want 1) for the default worker and the default controller invite, and the stored row before the confirm agrees; D2: the first join with the default token leaves `uses_left` null (API and stored row), the second join is accepted with 200, a machine id, a block and a certificate, the machine count goes from 4 to 5, and the "no uses left" refusal rows and the three "second join changed nothing" rows fail.
- M and M+ matrix rows: in M 6 rows with `uses_left` null (want 1) for omitted `max_uses` on the 2 join scopes, and in M+ 2 rows with `uses_left` null for explicit `null` on the 2 join scopes; also 6 stored-state rows in M that are the `applied` background commit (the same as in the product's rerun). 
- Held in the mutant: `max_uses` 0, -1, true and 1.5 still refused `invalid`; D3 (explicit `max_uses` 3) enforced, the 4th refused; D4 (SDK default) `uses_left` 1 because the SDK sends `max_uses=1` itself. The mutant therefore fails the default check as the record names it and nothing else in the matrix.

`git diff` was read after the control run: the tree was clean after the mutant build (the patch is applied only in the build), and no product file differs from `acee3f27`.

## Harness faults and reruns

1. Counted run, matrix (fault of the harness, 15 rows). D and T had created 5 test-joiner machine records (`joined` 0). About 45 to 60 s after its creation each such record changes `reachable` from 1 to 0, one Raft commit and one `machine` table change per machine (`machine.changed_at` 78 to 82). The matrix ran right after them, and 5 refused calls overlapped the 5 changes: 5 calls x 3 controllers = 15 failing "stored state unchanged" rows for the `machine` table. The refused calls themselves changed nothing (their events, tokens, machines and status rows hold). `--matrix-only` was added and the matrix run once again, on a clean 3-controller cluster without test-joiner machines (the one rerun allowed for a fault of the harness): `product-matrix-rerun/`, 2003 checks, 6 fail.
2. The `applied` table. The Raft applied index moves by itself on a quiet cluster: one commit every 60.0 s, +2 to +5 entries, touching only the `applied` table. The harness's quiet probe in the set-up (30 s, 4 reads) did not flag it, so it was not excluded. In the rerun 2 refused calls (62.5 s and 122.3 s into the block, 59.8 s apart) overlapped these commits: 6 failing rows (2 calls x 3 controllers), applied index 37 to 44 over the 88.8 s block of 218 calls. Not rerun again: the cause was measured separately by the idle sample (`idle-characterisation/`, 300 s, no request at all, load 0.93 3.69 5.56 at the start): the applied index went 37 to 51 in steps at 60.0 s intervals (+5, +2, +2, +2, +3) and the `applied` table was the only table that changed. These 6 rows are reported as they are. The first run's setup row "stored state of the idle cluster does not change in 30 s" failed for the same reason (1 row); it is the harness's own probe and not a sentence of the record.
3. Counted run, live part, J2 (timing miss, not rerun). The `nca join` of J2 (m5 via m2, token A, already used by J1, aimed at 899.5 s) reached the controller at 900.696 s, about 1.2 s late, and was refused with "join token expired", not "no uses left", so the use-count refusal was not separated from the expiry in the live part. The row fails as written (it demands the request before 900.0 s). It is not rerun for the timing. I added part R instead (the real `nca join` twice with a default token, at 0.8 s and 2.6 s after issue; see above), run once, 12 rows, 12 hold; it adds the use-count refusal of a real `nca join`, it does not replace J2.
4. `run.sh` was edited while the counted run was executing, so the shell reported "unexpected EOF" at its line 43 after the check had finished; the end lines of `product/env.txt` and the cleanup were skipped (a note in `env.txt` states it, and the end load is from `env.json`: 6.48 7.35 7.11). `summary.txt` was made by hand with `summarize.py`. The cluster was removed afterwards with `FLEET_SIZE=6`.
5. `fleet.sh clean` with `FLEET_SIZE=3` during the matrix rerun left the m4 to m6 containers, volumes and network of the first run; they were removed later with `FLEET_SIZE=6` and every prefix `nca-bl-edge201` container, network and volume is gone (0, 0, 0).
6. Before the counted run: smoke runs of the harness (with `--smoke-scale`, waits and expiries multiplied by a small factor, and `--reuse`) found and fixed: a hand-written patch that did not apply (regenerated with `git diff`), the packet reader taking the captured length instead of the IP length, and a missing calibration value when `cal` was not run. They are not counted runs and no number of this note comes from them.

## Not observed, limits

- The 1.2.2 `Token` has no `created_at`; the sentence about `created_at` + 900000 ms is observed through `pending_until - 300000` (-1 ms, limit 50 ms), not through a field of that name.
- In the live part the second use of the used default token was refused at 900.696 s after expiry ("expired"), so only the scripted D2/D3 (before expiry) and part R (real `nca join`, 3.2 s after issue) show the use-count refusal; J1 and J3 do not repeat it at the 15:00 mark with a used token.
- The 14:59 success J1 reached the controller before 15:00 and was answered after it; the record's "at 14:59" is observed as the request reaching the controller at 14:59.049 (899.049 s). J2 reached it about 1.2 s later than aimed.
- The scripted 1 s and 2.5 s joins and every refusal of the matrix use the test joiner, not a real machine.
- `deploy` scope and the `nca machine invite --max-uses 0` CLI path were not run. Joins through each of the 3 controllers at the 15:00 mark were not run (J1 through m1, J2 through m2, J3 through m1). No fake runtime counters or pods.
- The control did not run parts T and live.
- The load was 6 to 8 during the counted run (other clusters on the host); the timing gates did not wait. The record has no load bound.

## Product observations

- A leader change m1 to m3 happened during the live part of the counted run; the live joins went through m1 and m2 and the results do not depend on it.
- `GET /v3/tokens` does not list an expired token.
- The J1 answer took 1.28 s from the request at the controller to the last packet (request 14:59.049, answer complete 15:00.331); the scripted join answers of part T took 0.026 s. The cause was not investigated. Not related to any sentence of this record.
