# Campaign runner and result index

Tooling for the final evidence campaign: run every test of the repository once, on a frozen commit, and
keep **one index** that says, for every test, whether it passed, how long it took, where its full
output is, on which commit and with which settings. The evidence writers (one file per rubric record)
start from `by-record.md` and `by-record.tsv` and open the logs the index points to.

It serves three suites, although it lives under `daemon/`: the daemon's integration tests
(`daemon/tests/`, one binary per file), the Python SDK (`sdk/python/tests/`, unittest) and the AWS
handler (`aws-handler/tests/`, pytest against moto). Live script logs (`scripts/live/`) are imported into
the same index.

What it does **not** do: it writes no evidence file, decides no verdict (`pass` means the test process
exited 0 and libtest counted one passed test; whether that satisfies a rubric criterion is the writer's
call), and never edits `STATUS.md` or any file of the repository. It runs no ignored test (see below).
It writes everything into an **out-dir outside the repository** and refuses an out-dir inside it.

All scripts need only bash, git and Python 3.11+ (standard library). Cargo is run **once**, through
`~/nca110/bin/cg`, to build the test binaries; the tests then run the binaries directly, so the cargo
slots stay free.

## Files

| File | What it is |
| --- | --- |
| `run_daemon.sh` | Builds the test binaries once, lists their tests, runs each test in its own process, N at a time. |
| `rerun_failed.sh` | Runs each failed or timed-out test once more, alone, as attempt 2; refuses a third attempt. Daemon, SDK and handler rows. |
| `run_sdk.sh` | One process per SDK test file and interpreter; one row per test id and interpreter. |
| `run_handler.sh` | `aws-handler/tests` with pytest (`-v`, `--junitxml`) in the moto virtualenv. |
| `import_live.sh` | Turns the `PASS`/`FAIL`/`NOTE` lines of live script logs into rows (`live.tsv`, `results.tsv`). |
| `by_record.py` | For every rubric record: the tests that belong to it and their results (`by-record.tsv`, `by-record.md`). |
| `summary.sh` | Totals per suite and result, failed and timed-out tests with log paths, the 20 slowest, ignored tests by reason. |
| `scan_logs.sh` | Lists credential-shaped strings in the logs, by file. |
| `exclusive.txt` | Test patterns that must run alone, at the end. |
| `heavy.txt` | Test patterns that get the long time-out. |
| `campaign_lib.py`, `daemon_campaign.py`, `py_campaign.py`, `sdk_driver.py`, `import_live.py`, `scan_logs.py`, `summary.py`, `common.sh` | The implementation behind the scripts above. |

## Order of a campaign

Pick an out-dir outside the repository (`OUT=/home/dev/nca110/campaign-out`), check out the frozen commit
with a **clean tree** and 40 GB of free host disk (every script refuses otherwise), then:

1. `run_daemon.sh $OUT --lanes 4` builds the binaries (the only cargo call; it may wait for a slot), writes
   `plan-daemon.tsv` and runs every test at default counts. Add `--resume` to every call: it is what makes
   an interrupted run restartable.
2. `run_daemon.sh $OUT --lanes 4 --full --resume` runs every test again with `NCA_FULL=1` (the record's
   seed counts). It reuses the plan: no second build. Rows of the two runs have `full` 0 and 1.
3. `rerun_failed.sh $OUT` runs every failed or timed-out test once more, alone. Do this after both runs
   (or after each; it takes the `full` of the failed row).
4. `run_sdk.sh $OUT --python python3.11 --python python3.14` (one `--python` per interpreter; the SDK
   supports 3.11 and later). `run_handler.sh $OUT --pytest-path <dir>` (see below).
5. `import_live.sh $OUT --commit <sha> <log>...` for the live script logs of the campaign.
6. `python3 by_record.py $OUT docs/testing/daemon/rubrics docs/testing/sdk/python/rubrics`.
7. `summary.sh $OUT`, then `scan_logs.sh $OUT` (exit status 1 if a credential-shaped string was found).

`run_daemon.sh $OUT --list-only` (and `run_sdk.sh`, `run_handler.sh` with `--list-only`) builds and lists
without running anything; `by_record.py` on such an out-dir shows every test as `not-run`.

A test runs **once**: calling a run again without `--resume` over tests that already have a row for this
commit and these settings is refused. `--resume` runs only tests without a row; **a test with a failed or
timed-out row is not run again by `--resume`**, only by `rerun_failed.sh`. `rerun_failed.sh` runs a test
at most once more: a test whose latest row is attempt 2 and still failed is `REFUSED` (exit status 4);
there is no attempt 3. An out-dir belongs to one commit: rows of another commit make every script refuse.

## run_daemon.sh

```
run_daemon.sh <out-dir> [--lanes N] [--full] [--only <regex>] [--resume] [--list-only]
              [--rebuild] [--timeout-secs S] [--heavy-timeout-secs S]
```

* `--lanes N` (default 4): tests running at once. `--only`: regular expression (Python `re.search`) on
  `<file>::<test>`, for example `^gap_deploy::con201`.
* `--full` sets `NCA_FULL=1` for every test; the row records `full=1`. Without it `NCA_FULL` is removed from
  the environment even if the shell has it.
* Time-out: 1800 s per test (`--timeout-secs`), 3600 s (`--heavy-timeout-secs`) for names ending in
  `_part_<letter>` and for names matching a line of `heavy.txt`. On expiry the process group gets SIGTERM, then
  SIGKILL after 5 s, and the row says `timeout`. A log over 2 GiB (`--max-log-mb`) kills the test and fails it.
* Ignored tests (`#[ignore]`, found with `--list --ignored`) are **not run**; they get one row with result
  `ignored` and the reason string of the `#[ignore = "..."]` attribute (for example `PRODUCT: ...`), read from
  the source. `--ignored` is never passed. Note for the writers: some records are only exercised by ignored
  tests (for example the `review_gap_sim`, `webhook_protocol` acceptance and `*_multiset` tests); the campaign
  records them as ignored and does not run them.
* Every test is `<binary> --exact <name> --nocapture` in its own process, in its own process group; nothing a
  test started outlives it. Order: heavy and `_part_` tests first (so the long ones start early), then the
  rest; tests matching `exclusive.txt` last, one at a time, with nothing else running.
* `pass` needs exit status 0 **and** libtest's `1 passed` (a name that matches no test exits 0 with
  "running 0 tests" and is recorded as `fail`). A later part of a seeded test (`_part_b`...) that only prints
  `NOT RUN (the default run covers part 0 only; set NCA_FULL=1 ...)` and passes is recorded as `skipped`
  with that line as reason, not as `pass`: at default counts nothing ran in it. Under `--full` it runs.
* Refuses to start with a dirty tree (also untracked files) or under 40 GB free on the host disk (`/mnt/c`, as
  `cg` checks) or on the out-dir's disk. Two switches exist only for working on the runner:
  `NCA_CAMPAIGN_ALLOW_DIRTY=1` (every row's commit then ends in `+dirty`) and `NCA_CAMPAIGN_MIN_FREE_GB=<n>`.
* `run.json` holds the commit, the date, the machine (CPUs, model, memory, kernel, load at start), `rustc`
  and `cargo` versions, the first command, and per run: the exact command, lanes, full flag, selection, counts,
  start and end, the environment variable names removed, the exclusive and heavy patterns, and whether the
  tree was dirty afterwards (a test that writes into the repository would show there).

### The environment a test binary expects outside cargo

Found by searching `daemon/tests` and `daemon/src` for `env!`, `std::env::var`, `current_dir` and file
reads, then **checked against cargo itself**: a cargo `target.<triple>.runner` (`--config`) that dumps `env`
and `pwd` before running the binary, called once on `--test forward_watch`.

* **Working directory: `daemon/`** (the package root), as cargo sets it. No test reads a relative path (the
  `include_str!` paths are resolved at compile time).
* **`CARGO_BIN_EXE_nca`** (path of `target/debug/nca`): set by cargo at run time as well as compile time;
  `gap_carried.rs` uses the compile-time `env!` form, the bootstrap tests spawn the binary. Taken from cargo's
  build messages.
* **`CARGO_MANIFEST_DIR`, `CARGO_MANIFEST_PATH`, `CARGO_PKG_*`** (name, version and parts, description,
  homepage, repository, license, rust-version, readme, authors), `CARGO` (the toolchain's cargo), and
  `LD_LIBRARY_PATH` (build-script native directories, `target/debug`, `target/debug/deps`, the toolchain's
  libraries). Set exactly as the runner dump shows. Not copied: `CARGO_HOME`, `CARGO_BUILD_JOBS`,
  `CARGO_INCREMENTAL`, `CARGO_PROFILE_*`, `RUSTUP_*`, `RUST_RECURSION_COUNT` (build settings no test reads).
  `CARGO_CRATE_NAME`, `CARGO_PRIMARY_PACKAGE` and `CARGO_TARGET_TMPDIR` are **not** present at run time.
* **`PATH`** must contain `awk`, `sh`, `tar`... : `support/v2_capacity.rs` (`which`) copies host tools into a
  sandbox for the bootstrap tests and panics if one is missing. The caller's `PATH` is inherited.
* **Variables the tests read as knobs** (`NCA_FULL`, `NCA_COR112_NEGATIVE`, `FT036_SECS`, `BBT_OUT`,
  `REVIEW_FIRST_SEED`, `REVIEW_SEED_COUNT`, `REVIEW_OMIT_*`, `SEEDS`, `SEED_FROM`, `PAR`, `NCA_SCA007_*`,
  `NCA_PROBE`, `NCA_FIXTURE_*`, `NCA_SOCKET`, `NCA_LOG`...): the runner removes every `NCA_*`, `REVIEW_*`,
  `BBT_*`, `FT0*` variable and `SEEDS`, `SEED_FROM`, `PAR`, `INVOCATION_ID`, `RUST_TEST_THREADS`,
  `RUST_TEST_NOCAPTURE` from the inherited environment, so a stray value in the launching shell cannot change a
  test. The removed names are in `run.json`. `NCA_FULL=1` is added only by `--full`.
* Unchanged from cargo: `HOME`, `USER` and the rest of the caller's environment. The tests that spawn the
  `nca` binary or the bootstrap script give it a `HOME` of their own (`support/gap_carried.rs:65`,
  `support/v2_capacity.rs:752`). The runner's environment was compared with the runner dump: every `CARGO_*`
  variable and `LD_LIBRARY_PATH` is equal; only login-shell variables of the caller differ.

## The index

`results.tsv`, tab separated, header first, one row per test, attempt and setting:

`suite` (daemon, sdk, handler, live), `file`, `test`, `attempt` (1 or 2), `result` (`pass`, `fail`,
`timeout`, `ignored`, `skipped`, `expected-failure`, `unexpected-success`), `seconds`, `full` (0 or 1),
`reason` (why ignored, skipped or expected to fail; the failure line of a failed test), `log` (path relative to
the out-dir), `commit`, and a last column `variant`: the interpreter version of an SDK row, the log's name of a
live row, empty otherwise. Rows are appended under a lock with one `O_APPEND` write and an fsync, so several
lanes can write at once. A row is written when its test ends; a run that is interrupted leaves no row for the
tests that were running.

Other files in the out-dir: `plan-daemon.tsv`, `plan-sdk.tsv`, `plan-handler.tsv` (every test the suite has,
with ignored flag and reason), `run.json`, `live.tsv` (one line per `PASS`/`FAIL`/`NOTE` of an imported live
log), `live-imports.tsv`, `interpreters.tsv`, `by-record.tsv`, `by-record.md`, `unattributed.tsv`,
`scan-logs.tsv`, `build/` (cargo's JSON messages and log), `logs/`.

Logs: `logs/daemon/<test file>/<test>.full<0|1>.a<attempt>.log` is the test's complete stdout and stderr,
between a `### nca-campaign ...` header (command, working directory, commit, time-out, start) and a footer
(result, exit status, seconds). `logs/sdk/<version>/<test file>.log` holds a whole file (all its tests run in
one process; the `-v` text names each test); `logs/handler/pytest.log` and `junit.xml`.

## SDK, handler, live

* `run_sdk.sh <out-dir> [--python <interpreter>]... [--slow] [--mypy <exe>] [--pythons <a:b>] [--old-python <exe>]
  [--only <regex>] [--resume] [--list-only]`: runs `python sdk_driver.py
  <module>` with the current directory `sdk/python/tests`, as `python -m unittest -v <module>` is documented
  to run (same loader, same verbose text); `tests/live` is not run. The driver also writes one JSON line per test, so each
  row has its own time, and expected failures and skips carry their reason (an expected failure's reason is
  the comment or docstring above the test). The interpreter version is in `variant` (two interpreters of the
  same version are refused). Default interpreter: `python3`. Some SDK tests skip unless a switch is set
  (and the skip reason says which): `--slow` sets `NCA_SLOW=1` (the 30 s and 45 s real waits of PYFT-002 and
  PYFT-009; rows get `full=1`, the SDK's counterpart of `--full`: run the suite a second time with it),
  `--mypy` sets `NCA_MYPY` (PYCMP-007), `--pythons` sets `NCA_PYTHONS` (more interpreters for the wheel
  install check, PYCMP-005) and `--old-python` sets `NCA_OLD_PYTHON`. The runner removes every `NCA_*`
  variable from the environment otherwise, so these skips cannot be lifted by accident. A test marked
  `expectedFailure` that passes is an `unexpected-success` row (unittest counts it as a failed run).
  `--only` selects test files by name (without `.py`). The tests import the package from `sdk/python/src`
  unless an installed copy exists, which wins: use interpreters without `nabedra_container_apps` installed (the
  log's first lines say which copy ran). A file whose process dies or hangs gives every one of its tests a
  `fail` or `timeout` row.
* `run_handler.sh <out-dir> [--venv <dir>] [--pytest-path <dir>]`: runs `python -m pytest tests -v
  --junitxml=...` in `aws-handler/` with the moto virtualenv (default `/home/dev/nca110/tw-scripts/venv`,
  or `$NCA_HANDLER_VENV`). That venv has moto, boto3 and Flask but **no pytest**: make one with `pip install
  --target <dir> pytest` and pass `--pytest-path <dir>` (or `$NCA_PYTEST_PATH`). A handler module that
  cannot import moto skips instead of failing: such rows say `skipped`, never `pass`.
* `import_live.sh <out-dir> [--commit <sha>] <log>...`: a live script prints `PASS <record> <what was
  seen>`, `FAIL <record> <what was seen>` and `NOTE <record> <not checked here>`; `run.sh` prints `STEP <n>
  <name>: PASS|FAIL <detail>`. Each line becomes a `live.tsv` row (record, criterion = the sentence, script, step,
  result, measured = the numbers and limits found in the sentence, log, line, commit, source) and each PASS or
  FAIL a `results.tsv` row (suite `live`, file = the script, test = `<record>@L<line>`, variant = the log's
  name). A log does not say its commit: pass `--commit`. A log is imported once (by content). Import the `.out`
  file or the `.log` file of one run, not both (the same lines would count twice). The copy under `logs/live/`
  has credential-shaped strings replaced by `[REDACTED:<category>]`.

## by_record.py, summary.sh

`by_record.py <out-dir> <rubric-dir>...` reads `results.tsv`, the plans, `live.tsv` and the test sources and
writes `by-record.tsv` (record, suite, file, test, result, seconds, log, then full, attempt, first_result,
variant, via) and `by-record.md` (one line per record: launch blocker yes/no from `docs/testing/BETA-BLOCKERS.md`,
tests passed, failed, timed out or passed unexpectedly, ignored, skipped, expected failures, not run, live lines
passed and failed, the reasons of ignored tests, and "no test names this record"). A test belongs to a record
when its name starts with the record's id as tests write it (`cor217_`, `ft301_`, `edge204_`, `pycor_006`,
`pysec_010`; lower case, hyphen or underscore optional, a leading `test_` skipped) (`via=name`), when the id appears
between underscores inside the name (`inner`), when the id appears in the doc comment, attribute or comment lines
just above the test function or in a Python test's docstring (`doc`), or, for Python only and only if nothing
else matched, in its class's docstring (`class`). Module-level `//!` comments are not searched, so a record that
a file's header names but no test names counts as "no test names this record". Several rows per test are normal
(one per setting and interpreter); a test that no row covers reads `not-run`, and an ignored test with no row
reads `ignored`. The per-record counts use the worst result of each test across settings and interpreters.
`unattributed.tsv` lists the tests that name no record.

`summary.sh <out-dir>`: run facts, totals per suite and result (the last attempt of each test, setting and
interpreter), how many tests needed attempt 2, every failed or timed-out test with its log and reason, the 20
slowest tests, ignored/skipped/expected-failure tests grouped by reason, planned tests with no row, live line
counts.

## Exclusive and heavy tests

`exclusive.txt` lists regular expressions matched against `<file>::<test>`; matching tests run last, one at a
time, alone. To add one: append a line (with a `#` comment saying why) and commit it before the campaign
starts; nothing else needs to change. It starts with the tests the wave-10 handoff names: the loopback-port
clashers `gap_carried` EDGE-005 and COR-101, `gap_faults` `ft306`, `gap_validation` `ft201_seeds_part_a_...`, and
the log-capture test `sec204_no_secret_value_reaches_...` (it is also alone in its process, since every test is a
process of its own). `heavy.txt` has the same form and gives the 60-minute time-out.

## What a log can contain, and the credential scan

A daemon test log is the test's `--nocapture` output: assertion messages, the in-process clusters' tracing
output, node ids, loopback ports, temporary paths, container names of the fake runtime, request and response
bodies the tests print on failure. The tests create **throwaway** keys, tokens, CAs and PEM keys of their own
clusters; the product masks keys in its own logs and errors (`nca_v1.<metadata>.***`), but a failing assertion
can print a whole response, and the tests that guard secrets plant sentinel values on purpose. The runner does
not filter logs (that would alter evidence); it scans them instead. `scan_logs.sh <out-dir>` searches the logs
(and any directory or file given) for the formats the product uses, found in `daemon/src/auth/keys.rs`,
`auth/mod.rs`, `api/client.rs` and `webhooks/mod.rs`, and lists hits by file with line numbers and a sample cut
to 4 characters (the value is never printed):

| Category | Format | Severity |
| --- | --- | --- |
| api-key | `nca_v1.<base64url metadata>.<base64url secret>` | secret |
| join-token | `ncaj_<base64url>` | secret |
| bearer-token | `nca_tok_<12 hex>_<secret>` | secret |
| authorization-bearer | `Authorization: Bearer <value>` (not the masked `...***` form) | secret |
| api-key-in-env, join-token-in-env | `NCA_API_KEY=<value>`, `NCA_JOIN_TOKEN=<value>` | secret |
| pem-private-key | `-----BEGIN ... PRIVATE KEY-----` | secret |
| aws-access-key-id | `AKIA...` / `ASIA...` (the handler tests use the throwaway `AKIATESTONLY000000XX`) | info |
| webhook-signature | `X-NCA-Signature: t=...,v1=<64 hex>` (derived from a secret, cannot authenticate) | info |

The CA fingerprint is not a secret and has no pattern. Exit status 1 means a `secret` hit exists: look at the
file and line, decide whether it is a throwaway of the test's own cluster (then say so in the evidence file),
and never copy the value into an evidence file; the evidence file quotes the line number and the log path.
`import_live.sh` redacts such strings in the copies it makes. Logs of live scripts can hold the real key
`nca init` printed: import those only through `import_live.sh`.

## Expected time (an estimate, not a measurement)

Plainly: **these are estimates** from the times the maps `notes/coverage/u1..u7` and the wave-10 handoff
report, not from a run of the whole campaign. Those times are of tests run alone on a quiet machine (or
a few at a time) at 4 lanes at most; a loaded machine and more lanes make each test slower, and the
tests use real clocks, so they do not shrink with more CPUs.

* Default counts, all 942 daemon tests (49 ignored, not run): most tests take a few seconds to a few minutes;
  `gap_demo_path` alone ran 131 s as a file on a quiet machine, the seeded tests at default counts take 1 to 5
  minutes each, and the sample run (21 tests of five small files on 2 lanes, one of them 35 s) took 87 s. Adding
  the maps' per-file runtimes gives roughly 4 to 6 hours of lane time, so about **1 to 1.5 hours with 4 lanes**
  and **0.8 to 1.2 hours with 6**. One test per process means a file that cargo runs as threads of one process
  now runs as separate processes: the same CPU work, more start-ups, and no in-process limits: `v2_app_state.rs`
  caps its clusters at 3 with a static semaphore (line 39), which does not exist across processes, and two of
  its tests failed on 2 lanes in the sample (passing alone and failing the same way under `cargo test`).
  A test that fails only beside others is what `rerun_failed.sh` (alone) is for; say so in its evidence.
* `--full`: the seeded tests run the records' counts. The maps' single-test measurements and estimates add up
  to about 16 to 17 hours of test time (the big ones: `gap_demo_path` seeded records about 4 hours in all,
  `gap_faults` about 3.5, `gap_validation` about 3.5, `gap_workloads` about 2.5, `gap_deploy` about 1.5,
  `gap_carried` 1; no single test over about 20 minutes), plus the rest of the suite. That is about **5.5 to
  7 hours with 4 lanes** and **4 to 5 hours with 6 lanes**, if the machine does nothing else; the longest test
  (about 20 minutes) bounds the end. Six lanes of in-process clusters on 16 CPUs shared with other work
  can slow every test by half or more, which is why the range is wide.
* SDK: 775 tests in 29 files; 11 minutes on Python 3.11 on the loaded machine (the sample run; the slowest
  files are `test_transport` 150 s, `test_gap_b` 120 s, `test_gap_a` 67 s), so about 11 minutes per
  interpreter, plus the same again with `--slow`. Handler: 29 tests, 2.4 minutes in the sample run
  (the handoff measured 66 s on a quiet machine).
* Rerun of failed tests: one test at a time, so a failed 20-minute test costs 20 minutes.

A whole campaign is therefore roughly **7 to 9 hours at 4 lanes, 5 to 7 at 6**, plus build time (50 minutes
for the first build of a fresh `target` on the loaded machine; the campaign needs it once).
