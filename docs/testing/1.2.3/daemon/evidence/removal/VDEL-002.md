# VDEL-002 Removed surfaces: what was observed

No verdict is written here: the orchestrator sets it. Every sentence of the pass criteria was observed to hold at the tree below, with the exceptions and limits listed under "Not observed" and "Observations that need a decision". Date: 2026-12-20.

| | |
|---|---|
| Tree | branch `t/vdel-002`, test commit `134c7285e1ee997801fd87aee5daf738e6ad6f58`, on `origin/release/1.2.3` at `dbdc20dc` (`daemon/src`, `sdk/python/src` and `aws-handler` are those of `dbdc20dc`; this branch adds only the test file, the mutant patch and the logs) |
| Test file | `daemon/tests/v3_usage_removed.rs` (8 tests) |
| Mutant | `docs/testing/1.2.3/daemon/helpers/VDEL-002/mutant.patch` (3 one-line changes, never committed to `daemon/src`) |
| Logs | `assets/VDEL-002/` (this folder) |
| Host | WSL Ubuntu, Python 3.14.4, fake container runtime, loopback networking, no Docker machine started, no AWS call |

## Commands

All from `~/nca124/a4/daemon`, each through `nice -n 19 ~/nca123/bin/cg`:

| Command | Result | Log |
|---|---|---|
| `cg check --locked --all-targets` | `Finished` `dev` profile in 2m 37s, exit 0, no `error` | [cargo-check-all-targets-no-features.log](assets/VDEL-002/cargo-check-all-targets-no-features.log) |
| `cg check --locked --all-targets --features integration-faults,legacy-v1` | `Finished` in 2m 58s, exit 0, no `error` | [cargo-check-all-targets-features.log](assets/VDEL-002/cargo-check-all-targets-features.log) |
| `cg fmt --all -- --check` | exit 0, no output (the first run, before `rustfmt` was applied to the new file, showed diffs in that file only: [log](assets/VDEL-002/cargo-fmt-check-before-rustfmt.log)) | [cargo-fmt-check.log](assets/VDEL-002/cargo-fmt-check.log) |
| `cg test --locked --features integration-faults,legacy-v1 --test v3_usage_removed -- --nocapture` (run 1, all 8) | `5 passed; 3 failed`, 131.60 s | [test-run-1-all-eight.log](assets/VDEL-002/test-run-1-all-eight.log) |
| same, filtered to the 3 that failed (run 2) | `2 passed; 1 failed`, 10.89 s | [test-run-2-rerun-of-three.log](assets/VDEL-002/test-run-2-rerun-of-three.log) |
| same, filtered to the 1 that failed (run 3) | `1 passed`, 9.06 s | [test-run-3-rerun-of-one.log](assets/VDEL-002/test-run-3-rerun-of-one.log) |
| `git apply` of the mutant, same command filtered to 3 tests, then `git checkout -- daemon/src` | `0 passed; 3 failed`, 94.68 s; tree clean afterwards | [negative-control-mutant-run.log](assets/VDEL-002/negative-control-mutant-run.log) |

Test results by name (the number is the run that decided it; the file was edited between run 1 and the reruns only in the parts named under "The reruns"):

| Test | Sentences | Result |
|---|---|---|
| `source_tree_has_no_removed_name_or_file` | S2 | ok (run 1) |
| `removed_routes_answer_404` | S3 | ok (run 1) |
| `prices_resource_is_invalid_and_changes_nothing` | S4 | FAILED in run 1 (test error), ok in run 2 |
| `removed_cli_commands_are_unknown` | S5 | FAILED in run 1 (test error), ok in run 2 |
| `python_package_exposes_the_new_names_and_none_of_the_old` | S6 | ok (run 1) |
| `new_cluster_state_has_the_usage_and_quota_tables` | S7 | ok (run 1) |
| `finished_job_run_usage_and_app_metrics_still_answer` | S8 | FAILED in run 1 (test error), FAILED in run 2 (test error), ok in run 3 |
| `earlier_state_is_not_read` | S9 (specification) | ok (run 1) |

The tests that passed in run 1 were not rerun against the final text of the file; the edits after run 1 do not touch them (the CLI test's `nca usage` check, the peer-proposal match of the S4 test, and the settle interval and wait loop of the S8 test).

## The reruns (three tests failed in run 1, all three from errors in the test)

1. `removed_cli_commands_are_unknown`: my assertion that a bare `nca usage` "did not go to the cluster" looked for the word `socket` in stderr; clap's help text for the `--context` option contains "local socket". The assertion was replaced by exit code 2 and the line `Usage: nca usage [OPTIONS] <COMMAND>` in stderr. Run 2: ok.
2. `prices_resource_is_invalid_and_changes_nothing`: I read an `Ok` answer of `POST /peer/v1/propose` as "accepted". For `set_cluster_config` with key `usage_retention_days` the command is parsed, committed to the Raft log (log index 44 in run 1) and its application answers `{"Err":{"code":"invalid","message":"unknown cluster setting \"usage_retention_days\""}}`. The test now reads that answer. Run 2: ok.
3. `finished_job_run_usage_and_app_metrics_still_answer`: in run 1 the finished run had no `usage` within 120 s. `usage/mod.rs` documents that the leader collects the machines' reports every `usage_settle` (5 minutes by default), and `v3_scale_meter.rs` shortens it to 1 s; the test now stops node 0, sets `usage_settle` to 1 s and starts it again. I did not wait out the 5 minutes with the default, so that cause is read from the source and from the effect of the change, not observed by waiting. In run 2 the test took the first non-null `usage` of the finished run, which had `complete: false`; the loop now waits for `complete: true`. This test ran three times, which is more than "once": each earlier failure was a wrong expectation of mine, not a product result.

## Sentence by sentence

Sentences are numbered in the order of the record (specification, then pass criteria).

### S1. `cargo check --locked --all-targets` passes with no features and with `integration-faults,legacy-v1`

Observed: both commands finished with `Finished`, exit code 0, no line starting `error` (logs above). Warnings only (no-features log: 14 `warning` lines, features log: 11; the first of each is the `license`/`license-file` manifest notice). With no features the new test file is an empty target (its crate attribute is `#![cfg(feature = "integration-faults")]`, as for the other v3 test files).

### S2. A search of `daemon/src` and `sdk/python/src` for `PriceSheet`, `PriceRule`, `PriceBasis`, `CostRow`, `usage_retention_days`, `decl_prices` and `decimal::` finds no definition and no use

Observed by `source_tree_has_no_removed_name_or_file`, over 194 files (`*.rs`, `*.py`, `*.pyi`), plain substring match, case sensitive:

| Name | Hits |
|---|---|
| `PriceSheet` | 0 |
| `PriceRule` | 0 |
| `PriceBasis` | 0 |
| `CostRow` | 0 |
| `usage_retention_days` | 0 |
| `decl_prices` | 0 |
| `decimal::` | 0 |

Controls: the same search over a temporary directory seeded with all seven names finds each of them once; over the real tree it finds `UsageWebhook` (so the walk reaches the files).

Also asserted, from the "Deleted" table of the plan (the decimal money code and the declaration of prices): none of `daemon/src/api/v2/prices.rs`, `daemon/src/state/decl_prices.rs`, `daemon/src/v2/validate/prices.rs`, `daemon/src/v2/decimal.rs`, `sdk/python/src/nabedra_container_apps/_prices.py` exists; no source file under the two trees has `price`, `cost` or `decimal` in its name; `daemon/Cargo.toml` names no decimal crate.

Printed, not asserted (the case-insensitive search for `price` finds 7 lines, all comments or docstrings, no code):

- `daemon/src/state/deploy.rs:60`, `:265`, `:317` (comments naming `prices` among the declaration packages and the deployment `kind`)
- `daemon/src/state/secrets.rs:125` ("connections and price sheets hold none")
- `daemon/src/v2/normalize.rs:16`, `:18` (module comment: price `rules`, "prices without leading or trailing zeros")
- `sdk/python/src/nabedra_container_apps/_machines.py:137` ("filtering and price matching")

`usage_retention`, `usage.query` and `usage.costs`: 0 hits. Python's standard `decimal` is still imported for cores to millicores (`sdk/python/src/nabedra_container_apps/specs.py:15`, `:183`, `_quotas.py:9`); it is not money code and is not in the record's list.

### S3. `GET`, `PUT` and `DELETE` on `/v3/prices`, `GET /v3/usage` and `POST /v3/usage:costs` answer `404`

Observed by `removed_routes_answer_404` with the admin key on a one-controller cluster: each of the five answers `404` with the envelope `{"error":{"code":"not_found","message":"no such route",...}}`. `GET /v3/usage?start=2026-12-01&end=2026-12-01&group_by=app_id` also answers 404 `no such route`. Printed, not asserted: the same five calls with a read key and with no key all answer 404.

Controls: `GET /v3/quotas` 200 with an `items` array, `GET /v3/secrets` 200, and `GET /v3/usage-webhook` answers 404 with a different message (`no usage webhook is deployed`), so the router tells a missing route from a missing resource.

### S4. A deploy batch that holds a resource of kind `prices` is refused as `invalid` and changes nothing

Observed by `prices_resource_is_invalid_and_changes_nothing` on a three-controller cluster. Three batches, each with a `prices` resource shaped as the 1.2.2 price sheet (`currency`, `basis`, `rules`): the resource alone, an app then the resource, the resource then an app. All answer `400 invalid`, message `resources[i].kind: unknown deployment resource` with `path` `resources[0].kind` (alone, and resource first) or `resources[1].kind` (app first). After the three: `GET /v3/apps` is equal to what it was, `GET /v3/apps/prices-ctl` answers 404, the cluster `revision` is equal, and the rows of `resource`, `revision`, `decl`, `revision_v2`, `token`, `app_decl` and `deployment` in the leader's `state.db` are equal. Control: the same app alone is accepted and is then readable.

The declaration kind and the cluster setting on the peer path (`POST /peer/v1/propose` with a follower's machine certificate):

- `deploy_decl` of kind `prices`: refused at parsing, `invalid`: ``json: command: unknown variant `prices`, expected one of `app`, `connection`, `cron`, `webhook`, `machine_scale`, `usage_webhook` ``.
- `set_cluster_config` of key `usage_retention_days` with value 30, and with value `null`: committed, applied as `{"Err":{"code":"invalid","message":"unknown cluster setting \"usage_retention_days\""}}`. The rows of the seven tables above are unchanged after them, and `cluster_config` holds no key with `retention` in it.
- Control: `set_cluster_config` of `capacity_grace` is accepted and its answer holds no `Err`.

### S5. `nca prices get` and `nca costs` exit nonzero as unknown commands; no row listing of `nca usage`

Observed by `removed_cli_commands_are_unknown` with the `nca` binary of the test build (debug profile), `HOME` an empty directory, `NCA_SOCKET` a path that does not exist:

| Command | Exit | stderr |
|---|---|---|
| `nca no-such-command` (baseline) | 2 | `error: unrecognized subcommand 'no-such-command'` |
| `nca prices get` | 2 | `error: unrecognized subcommand 'prices'` |
| `nca prices` | 2 | `error: unrecognized subcommand 'prices'` |
| `nca costs` | 2 | `error: unrecognized subcommand 'costs'` |
| `nca costs --start 2026-12-01 --end 2026-12-01` | 2 | `error: unrecognized subcommand 'costs'` |
| `nca usage` | 2 | the help of `nca usage` (`Usage: nca usage [OPTIONS] <COMMAND>`): a subcommand is required |
| `nca usage --start 2026-12-01 --end 2026-12-01 --group-by app_id` | 2 | `error: unexpected argument '--start' found` |

`nca usage --help` lists the commands `help`, `status`, `test` and the options `--json`, `--context`, `--help`; none of `--start`, `--end`, `--group-by`, `--daily`, `--label`. `nca --help` lists: install, uninstall, status, start, stop, restart, logs, version, init, join, context, cluster, events, local-webhook, webhook, machines, machine, apps, app, quota, quotas, deploy, jobs, job, token, secret, cert, volumes, volume, machine-scale, usage, help; no `prices`, no `costs`.

Controls, against the node's Unix socket: `nca quotas` exit 0; `nca usage status` exit 1 with `error: not_found: no usage webhook is deployed` (no webhook is deployed), not as a command error.

### S6. `import nabedra_container_apps` exposes none of `PriceSheet`, `Price`, `CostRow`; `Cluster` has no `prices`; `cluster.usage` has neither `query` nor `costs`; the six new names are exported

Observed by `python_package_exposes_the_new_names_and_none_of_the_old` with `python3 -I` (3.14.4), `sdk/python/src` put on `sys.path` (the source tree, not an installed wheel), a `Cluster` built with the admin key of the in-process cluster over `https://127.<id>.0.1:<port>`:

- `hasattr(nca, n)` and `n in nca.__all__` are true for `UsageWebhook`, `UsageBatch`, `UsageRecord`, `UsageStatus`, `Quota`, `Held`; false for `PriceSheet`, `Price`, `CostRow`, `PriceRule`, `PriceBasis`, `Prices`.
- `from nabedra_container_apps import PriceSheet` (and `Price`, `CostRow`) raises `ImportError`; `import nabedra_container_apps._prices` raises `ModuleNotFoundError`.
- Across the 25 modules of the package (`pkgutil.walk_packages`), no attribute name contains `price` or is `CostRow`, `costs` or `cost_rows`: the list of leaks is empty.
- `Cluster` public attributes: apps, certificates, close, deploy, endpoint, from_env, jobs, machine_scale, machines, metrics, quotas, resources, resources_from_dict, secrets, status, tokens, usage, volumes, watch, webhooks. `hasattr(cluster, 'prices')` false; `usage` and `quotas` true.
- `cluster.usage` public attributes: `get`, `remove`, `test` (no `query`, no `costs`); `cluster.quotas`: `get`, `list`, `remove`, `set`; `webhook.verify_usage` exists.
- Against the running daemon: `cluster.usage.get()` raises `NotFoundError`, `cluster.quotas.list()` returns `[]`.

### S7. A new cluster's `state.db` has the tables `usage_webhook`, `usage_key`, `usage_outbox` and `quota`

Observed by `new_cluster_state_has_the_usage_and_quota_tables` on each of the three controllers of a new cluster (`sqlite_master`): all four tables are in every node's `state.db`. No table name on any node contains `price` or `cost`. The full list of 92 tables is in the log (it also holds `usage_days`, `usage_meter`, `usage_report`, `usage_run`, `usage_series`, `usage_volume`, `usage_volume_bytes`, which the plan keeps).

### S8. Control: `JobRun.usage` of a finished run still reports its totals, and `apps.metrics` still answers

Observed by `finished_job_run_usage_and_app_metrics_still_answer` on a one-controller cluster with `usage_settle` set to 1 s (see "The reruns"):

- `GET /v3/apps/usage-app/metrics` answers 200: `{"cpu_usage":0.3,"custom":{},"memory_usage":67108864,"timestamp":...}` (the fake pod reports 300 millicores and 64 MiB).
- A job of 0.5 core and 256 MiB, which the fake runtime exits with code 0 after 3 s, was run once. The run finished `succeeded`, `exit_code` 0. Its `usage` was first non-null as `{"complete":false,"pod_ms":2849,"cpu_reserved_core_ms":1424,"memory_reserved_mib_ms":729344,"memory_used_mib_ms":45536,...}` and then, once the pod was removed, `{"complete":true,"pod_ms":4015,"cpu_reserved_core_ms":2007,"cpu_used_core_ms":0,"cpu_burst_core_ms":0,"memory_reserved_mib_ms":1027840,"memory_used_mib_ms":45536,"memory_burst_mib_ms":0,"disk_mib_ms":0,"group":{"job_id":"usage-job"},"day":null}` (run 3). The reserved totals match the reservation times `pod_ms` (4015 / 2 = 2007.5; 4015 x 256 = 1027840).

The fields of the run's `usage` object are those of `UsageRow` at `c405ce67` (checked by reading `daemon/src/v2/wire.rs` there): no network byte fields.

### Negative control

`mutant.patch` makes three one-line changes to the product: (1) `daemon/src/api/v2/mod.rs` adds `.route("/v3/prices", get(info::info))`; (2) `daemon/src/state/deploy.rs` adds `pub struct PriceSheet;`; (3) `daemon/src/api/v2/runs.rs` inverts `if !terminal(run.state)` to `if terminal(run.state)` in `run_usage`, so a finished run has no `usage`. Applied with `git apply`, the three tests that check those surfaces were run once and all failed:

- `source_tree_has_no_removed_name_or_file`: `"PriceSheet" is defined or used in the source tree: .../daemon/src/state/deploy.rs:302: pub struct PriceSheet;`
- `removed_routes_answer_404`: `GET /v3/prices -> 200 {"api_version":3,"cluster_id":...,"scope":"admin"}`, left 200, right 404.
- `finished_job_run_usage_and_app_metrics_still_answer`: after 90 s, `the finished run has no complete usage` (the run is `succeeded`, `usage` is `null`).

`git checkout -- daemon/src` reverted it; `git status` showed only the new files afterwards. The tests for S4 (kind `prices`), S5, S6 and S7 were not run against a mutant: the control for S2 is also the seeded-directory search described above.

### S9 (specification only). A 1.2.3 cluster reads no state of an earlier version

Not in the pass criteria; observed because the specification says it. By `earlier_state_is_not_read`: the `state.db` of a stopped node was copied twice (`VACUUM INTO`). In one copy the usage tables were rewritten as `c405ce67` (1.2.2) wrote them (`usage_days` without `ingress_bytes`, `egress_bytes`, `private_bytes`, `sealed`, `dirty`; `usage_report` without `settled_ms`; no `usage_webhook`, `usage_key`, `usage_outbox`, `usage_series`, `quota`), a `price_sheet` table with one row and one `usage_days` row were added; `state_meta.state_format` stays 3 as 1.2.2 wrote it. `StateStore::open` of the unmodified copy succeeded (control). `StateStore::open` of the rewritten copy returned an error: `sqlite: no such column: dirty in CREATE INDEX IF NOT EXISTS usage_days_dirty ON usage_days (dirty) WHERE dirty = 1; ...` (the rest of the schema script follows in the message, code `unavailable`).

## Not observed

- A real 1.2.2 `state.db`. The copy of S9 is a 1.2.3 database rewritten by me to 1.2.2's layout of the tables that changed; a database written by a 1.2.2 daemon was not used (no 1.2.2 binary was run; the rules forbid touching other directories).
- `JobRun.usage` with the default `usage_settle` (5 minutes): not waited for (see "The reruns").
- `nca` as a release build, an installed wheel, or Python other than 3.14.4: not run.
- The `nca costs`/`nca prices` removal on a worker's socket, or through `--context`: not run.
- Negative controls for the S4, S5, S6, S7 and S9 tests: only the three of the mutant were run.
- `cargo check --all-targets` was run once per feature set at the tree above, with the new test file in it; the 1.2.3 tree of other branches was not checked.

## Observations that need a decision

1. The refusal of S9 is not a version check. `STATE_FORMAT` is 3 at `c405ce67` (1.2.2) and in this tree, and `StateStore::open` runs `CREATE TABLE IF NOT EXISTS` over the schema, so an old `usage_days` is kept and the daemon refuses to open only because the following `CREATE INDEX usage_days_dirty ... (dirty)` fails on it. The message is a SQLite error followed by the whole schema script, with code `unavailable`, and does not name the format or the version. A 1.2.2 database always has the old `usage_days`, so it is always refused this way; one without that table would not be (none exists). `docs/api/v3.md` and the plan say "Start a new cluster"; nothing in the daemon says so to the person who tries.
2. Leftovers of the removed surface outside `daemon/src` and `sdk/python/src` (not covered by the record's search):
   - `docs/api/v3.md:15` (the kinds of `/v3/deploy` still list `prices` and "Only one price sheet and one machine scale exist"), `:43` (a table row "Prices | Keep the currency, pricing basis and rules from v2"), `:103` ("prices ... usage ... retain the previous methods under `/v3`"), `:553` to `:556` (`nca usage --start ...`, `nca costs`, `nca prices get`, `nca prices remove`, with `GET /v3/usage`, `POST /v3/usage:costs`, `GET`/`DELETE /v3/prices`). The file has no mention of `usage-webhook` or `/v3/quotas`.
   - `daemon/tests/v3_scale_meter.rs:620` (`GET /v3/usage`) and `:926` (`POST /v3/usage:costs`), in a test marked `#[ignore]` that needs the clock shim.
   - Daemon test files built on the removed `/v2/usage`, `/v2/usage:costs`, `/v2/prices`: `v2_usage.rs`, `support/v2_usage.rs`, `gap_volumes.rs` (`:1234` to `:1307`), `gap_validation.rs` (`:3800` to `:3824`, `:4016`), `v2_auth.rs` (`:569`, `:878` to `:882`), `v2_foundation.rs` (`:579` to `:584`), `v2_local_webhooks.rs` (`:1263` to `:1267`), `v2_restore.rs` and `support/v2_restore.rs` (`:136`, `:366`, `:634`, `:884`), `v2_deploy_validation.rs` (`:798` to `:894`), `v2_run_pinning.rs:1287`. They compile (S1); the `/v2` paths are retired, so they cannot pass.
   - Python SDK tests that import or assert the removed names: `PriceSheet` or `CostRow` in `sdk/python/tests/` `test_gap_a.py` (24 lines), `test_spec_order.py` (23), `test_specs.py` (17), `live/test_gap_e_live.py` (10), `test_gap_b.py` (9), `test_results.py` (7), and `test_misc_collections.py`, `live/test_stateful.py`, `support/wire_table.py` (4 each), `test_spec_rules_v2.py` (4), `live/test_gap_a_live.py` (2), `test_package.py:161`, `test_surface.py:196`; `test_readme.py:182` names `POST /v2/usage:costs`.
   - Scripts: `scripts/live/run.sh:813` and `:1016` onward (a "stepPR" with a price sheet), `scripts/live/blockers3.sh` (`nca usage`, `nca costs`, `/v2/usage`, `/v2/costs`, `/v2/prices`).
   - Comments in `daemon/src` and `sdk/python/src` listed under S2.
