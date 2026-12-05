# Design specs

TLA+ specs of the Nabedra Container Apps design, one folder per protocol. They are phase 1 of
[the 1.0.0 plan](../plans/1.0.0.md#design-review-phase-1-gates-all-code), which gates all code: the plan's
scenario register and frozen liveness set are the checks, and the plan wins over this file. The protocol is the
`nabedra/database` design review (`.agents/skills/design-review/` there, with `references/tla.md` on writing
specs), used as written: raw TLA+, no PlusCal, TLC from the pinned image. [Guarantees](../docs/guarantees.md)
maps each guarantee to its properties, tests and spec.

## Tools

| Tool | Version | SHA-256 | Use |
| --- | --- | --- | --- |
| TLC (`tla2tools.jar`) | v1.8.0, "The Clarke release" (pre-release, 2026-11-19; jar replaced upstream 2026-12-03) | `05d7411488abe0abaa2a9f6c8cbb2a1cfa5003e25775b3b8e4c80999bb32f63e` | The checker |
| TLA+ Community Modules (`CommunityModules-deps.jar`) | 202611060952 | `a3b27c40f1fb5085f30c6ead37e918457f8cfc62c1e50a1dc668ef592ad2b5fb` | In the image; used by trace validation, which is deferred |
| Apalache | v0.62.4 (2026-10-12) | `b781b53bba32fac14ac2e02b0332e1dc2edc64cb7b850c0608d8142cc7aa2ef4` | In the image; no Apalache run is in the frozen check set |
| Java runtime | `eclipse-temurin:21-jre`, pinned by digest | `d77e090ae1f6970c047b443c6f0a6c1358b0426d44432bb5a7753408cd43de0d` | Runs the checkers |

`specs/tools/` is copied unchanged from `nabedra/database`. [`tools/versions.toml`](tools/versions.toml) is the
single source of these versions, and [`tools/Dockerfile`](tools/Dockerfile) builds the image from them,
checking every download against its SHA-256. The wrapper [`tools/tlc`](tools/tlc) (and `tools/apalache-mc`, a
link to it) builds the image on first use, tags it `nabedra-tla:<hash of both files>`, and reuses it after.
TLC v1.8.0 is a rolling pre-release whose jar upstream replaces in place, so the pin is by SHA-256, and a later
replacement upstream fails the image build until the pin in `versions.toml` is moved. The same image runs locally and in the `specs` CI job,
which caches it. Docker and Python 3.11 or later are the only host requirements. TLC v1.8.0 is pinned rather
than v1.7.4 because v1.7.4 has no `-dumpTrace json`, which keeps every counterexample and witness trace.

## Layout

| Path | Content |
| --- | --- |
| `specs/<module>/<Name>.tla` | The design spec |
| `specs/<module>/MC<Name>.tla` | Model module: model values, and symmetry sets or constraints for safety runs. TLC runs it instead of `<Name>.tla` when it exists |
| `specs/<module>/<Name>.cfg` | The main baseline: exhaustive, at L2 bounds, every safety property |
| `specs/<module>/<Name>.live.cfg` | The liveness baseline: no `SYMMETRY`, no `CONSTRAINT`, a budget of at least one for every modelled fault |
| `specs/<module>/mutants/<mutant>.cfg` | One per mutant. First line `\* expect: <Property>` (or `Deadlock`) |
| `specs/<module>/witnesses/<name>.cfg` | One per W row. First line `\* witness: <Goal>` |
| `specs/tools/` | The pinned tools |
| `specs/selftest/` | The self-test spec |

Every `<Name>.<variant>.cfg` is a baseline. There is no `.large.cfg`, simulation, Apalache run or trace
validation in phase 1 (the plan's "Frozen check set"); the runner refuses a `<Name>.large.cfg`.

## Level and budget

Every spec is level L2: at least three nodes, two concurrent requests and one fault of each modelled kind,
exhaustive within the per-run budget of 15 minutes (900 s) on an Actions runner. The runner uses 900 s for every
TLC run (baseline, control, mutant, witness) unless `--budget-s` says otherwise. A baseline should finish in six
minutes locally with two workers (the plan's stop rules).

## Run

```sh
python3 scripts/testing/tla_check.py specs/<module> <Name>     # baselines, coverage, mutants, witnesses
```

Options: `--workers` (2 locally, `auto` on Actions), `--budget-s` (900), `--final-liveness` (check liveness once,
after the state search), `--out` (default `target/tla/specs/<module>/<Name>/`, emptied first).
`NABEDRA_TLC_HEAP` sets the JVM heap (2 GB locally, 8 GB on Actions). The output folder holds one `.log` per run,
the `-dumpTrace json` counterexamples (`<Name>.cex.json`, `mutant-<name>.cex.json`, `witness-<name>.cex.json`),
the written controls (`control-<mutant>.cfg`) and `summary.json`. The last line printed is
`nabedra-tla-summary: {json}`. Exit status: 0 pass, 1 fail, 2 not-run, 3 error.

A single TLC run by hand, from the spec folder (the wrapper mounts `specs/` read-only, so outputs go under
`--tla-out`):

```sh
cd specs/<module>
../tools/tlc --tla-out /tmp/tlc -workers 2 -coverage 1 \
  -dumpTrace json /out/<Name>.cex.json -config <Name>.cfg MC<Name>.tla
```

## What the runner checks

In order: the search rule for the model and every baseline; every baseline exhaustively with coverage; every
action of `Next` with a nonzero count in a completed baseline; the mutant rule; every mutant with its control;
every witness. See the docstring of [`tla_check.py`](../scripts/testing/tla_check.py) and `references/tla.md` in
`nabedra/database` for the full rules. The ones a spec author meets first:

- **Mutant per property.** Every `INVARIANT` and `PROPERTY` of a baseline needs a mutant whose first line
  `\* expect: <Property>` names it, and the baselines check at least one. Only a type invariant, with `Type`
  in its name and checked as an invariant, may be exempted, with a line in the baseline cfg such as
  `\* no-mutant: TypeOK -- the type invariant; every run checks it.`
- **Mutants.** One spec, one constant: `CONSTANT Mutant`, `"none"` in the baselines, the mutant's name in its
  cfg. A mutant cfg sets `Mutant` to a plain value no baseline that checks its property uses, runs the
  `SPECIFICATION` (or `INIT` and `NEXT`) of a baseline, lists its expected property under the same section as
  that baseline (`INVARIANT` or `PROPERTY`), and may list others. The expected property's definition may not
  read `Mutant`, and some definition that the specification uses must name the mutant's value. A mutant counts
  only when it fails on exactly that property, after at least one step for an invariant, with a lasso that the
  liveness check accepts for a property. Its control, the same cfg with the baseline's `Mutant` value, must pass
  first; it is a run of its own unless a baseline has the same settings. A design-bug fix is kept reverted as a
  mutant named `prefix_<slug>`.
- **Limits on the search.** A `CONSTRAINT` must be a conjunction of upper bounds on counters (`v < N`,
  `Len(v) <= N`, `Cardinality(v) <= N`, under `\A i \in Set` if needed) and needs `\* limit: <Name> -- <reason>`
  in the cfg. Refused: `ACTION_CONSTRAINT`, `VIEW`, `TLCGet`/`TLCSet`/`TLCExt`/`Randomization`/`IOUtils`/
  `RandomElement`/`JavaTime` anywhere in the model or cfg, overriding a checked name, a variable or
  `INIT`/`NEXT`/`SPECIFICATION`, an override with an operator the model's own modules do not define, an
  override of another definition (such as `Nat`) without a `limit` line, and a name set twice. A mutant cfg gets
  the baselines' `limit` lines only.
- **Liveness.** `SYMMETRY` or a `CONSTRAINT` in a run that checks a temporal property fails, so liveness goes in
  `<Name>.live.cfg` without either. Action properties `[][A]_vars` are safety and may stay with symmetry.
- **Deadlock checking stays on.** A protocol that can finish needs an explicit terminal stuttering step.
- **The cfg grammar.** Entries are `Name = value`, `Name <- Name` or `Name <- [Module] Name`, with names,
  numbers, strings and sets of them as values; anything else is refused with the line.

## Witnesses

A W row of the register says the functionality is reachable at all. Its cfg is
`specs/<module>/witnesses/<name>.cfg`:

```text
\* witness: AllCommitted
CONSTANTS
    RM <- MCRM
    MaxCrashes = 1
    MaxDrops = 1
    Mutant = "none"
SPECIFICATION Spec
INVARIANTS TypeOK NotAllCommitted
```

The spec or MC module defines the goal and its negation, exactly as `Not<Goal> == ~<Goal>`:

```tla
AllCommitted == \A r \in RM : rmState[r] = "committed"
NotAllCommitted == ~AllCommitted
```

The runner holds a witness to these rules:

- the first line is `\* witness: <Goal>`, and the cfg checks `INVARIANT Not<Goal>` (other invariants, such as
  `TypeOK`, may stay);
- `Not<Goal>` is defined once, without parameters, as `~<Goal>` (or `~(<Goal>)`, `\lnot`, `\neg`), and `<Goal>`
  is defined in the model's modules;
- it runs the main design: the `SPECIFICATION` (or `INIT` and `NEXT`) of a baseline, and the `Mutant` value of
  `<Name>.cfg`. Other constants may differ;
- it obeys the search rule of a baseline, with its own `limit` lines.

It passes only when TLC reports a violation of exactly `Not<Goal>` after at least one step, and the trace is
saved as `witness-<name>.cex.json`: that trace is the walk-through of the journey. TLC completing with no
violation fails as "goal unreachable". A deadlock, a TLC error, a violation of another invariant, a goal that
holds in an initial state, and a stop at the budget fail too. Witness invariants need no mutant. The summary
lists every witness with its verdict and trace length.

## Results

| Outcome | Result |
| --- | --- |
| Every baseline exhaustive and clean, every action covered, every property mutated, every mutant caught on its property with a passing control, every witness reaching its goal | `pass` |
| A baseline violation, a coverage gap, no property or an unmutated one, an undeclared or refused limit on the search, a mutant that passes, errs or fails on another property, or whose control does not pass, or a witness that does not pass | `fail` |
| A baseline stopped at the time budget or a state cap, with no failure | `not-run` |
| A baseline TLC error, such as a parse or evaluation error, or a success message with a nonzero exit | `error` |

Only `pass` is green. A run that stops at a cap or the budget is not a pass, and no property is weakened, no
fault dropped and no bound shrunk to get one.

## CI

`.github/workflows/ci.yml` runs on a push to any branch that touches `specs/**`, `scripts/testing/**`,
`plans/**` or the workflow, and on `workflow_dispatch`. The `discover` job lists every
`specs/<module>/<Name>.cfg` that has a `<Name>.tla` beside it (not `specs/tools`), so a new spec folder needs no
workflow change, and builds or restores the cached TLC image. One `spec <dir>/<Name>` job per spec runs
`tla_check.py --workers auto --budget-s 900` with an 8 GB heap and uploads `target/tla` as the artifact
`tla-<module>-<Name>`. The `specs` job is green only when every spec job passed.

## Self-test

`specs/selftest/` holds `TwoPhase`, copied from `nabedra/database` without its trace parts: a two-phase commit
with a transaction manager that crashes and restarts and a channel that loses messages. It has `TypeOK`, the
safety invariant `Consistent`, the liveness property `Termination` under fairness named for its timers, its
receive loop and its supervisor, two mutants (`commit_one_prepared` breaks `Consistent` at a bound that needs a
control run, `no_resend` breaks `Termination`), and the witness `all_committed` (`AllCommitted` is reachable).
`python3 scripts/testing/tla_check.py specs/selftest TwoPhase` proves the pipeline end to end.

## Specs

| Spec | Register rows | Models |
| --- | --- | --- |
| `selftest/TwoPhase.tla` | none: the tooling self-test | Two-phase commit |
| `allocation/Allocation.tla` | `A` (A01–A15) | Scheduling, validation in `apply`, view sync, machine reconciler, rolling update, reallocation, drain |
| `membership/Membership.tla` | `M` (M01–M10) | Join, block assignment, voters, drain and leave, SWIM output as a hint |
| `blueprint/Blueprint.tla` | `B` (B01–B07) | Plan, apply with `expected_revision`, prune, rollback, idempotency keys |
| `cron/Cron.tla` | `C` (C01–C09) | Schedules, occurrence records, job attempts, concurrency policies, missed runs |
| `webhook/Webhook.tla` | `W` (W01–W06) | Event log, delivery with a committed cursor, retry, dead-lettering, watch cursors |
| `capacity/Capacity.tla` | `K` (K01–K05) | Capacity requests and in-flight accounting, scale-down ordering. Written only if machine autoscaling is not cut |
