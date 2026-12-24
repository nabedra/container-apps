# EDGE-003 on the commit that ships: fixed before the run

Commit under test: `release/1.2.5` at `982a4fc9` (F). Product binary:
`~/nca127/rel/nca-125-6b8e39dc`, `nca 1.2.5`, SHA-256
`93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`.

`../EXPECTED.md` holds as written: the same fixture, phases, options, definitions and counts. The record's
row in `docs/testing/daemon/rubrics/edge_cases.csv` has not changed since that file was written. The same
`../run.sh`, `../check.py`, `../deploy_app.py` and `../../shared/` are run, unchanged in this round. (The
shared fixture's `website.py` and `clients.py` changed after the first check, for PR #634.)

One change, to the control only: `control.patch` here is the earlier `../control.patch` remade for F. The
earlier one no longer applies to `daemon/src/cli/setup.rs`, where the refusal of `nca setup` with options
now also says how to link the cluster. The change is the same: the whole `found.refuse(init_refused)`
statement and `found.refuse(join_refused)?` are put behind `if false`; the other three files get the same
edits as before.

Args at F: `daemon/src/cli/args.rs` is unchanged since the first check, so the list of options is the same
and complete. The two parser errors (`--restore-authority` and its SHA-256 without `--restore`) are recorded
and not counted, as before (`docs/testing/1.2.5/READINGS.md`, EDGE-003).

One full run with the product and one with the control. No rerun except for a fault in the harness itself.
