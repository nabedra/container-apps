# Working in this repository

Nabedra Container Apps is the `nca` daemon and CLI (`daemon/`, Rust), the Python SDK (`sdk/python/`) and
the AWS handler (`aws-handler/`). What the owner wants is in `docs/product/`. Plans are in `plans/`.
Rubrics, verdicts and evidence are in `docs/testing/`.

The first five sections are the owner's standing rules, so no task prompt has to repeat them. A task
prompt can change one for that task. Nothing else does.

## Who does what

| Work | Model |
| --- | --- |
| Decides and orchestrates. Writes no product code | Fable 5.2 |
| Product code and bug fixes | Opus 5.5 at high effort |
| Writes and runs the checks | Sonnet 5.5 at high effort |
| Waits on CI or a command, reads, researches | Haiku 5.5 |

- A fresh agent for each work package or record. Put the rules of this file in its brief.
- A tester never edits product code and never works in an implementer's tree. Whoever fixed a defect
  does not write the check for it.
- Records that do not need or disturb each other run at the same time.

## When to stop

- **Two attempts for each rubric record.** A fix round that touches any sentence of a record uses one
  of them, whatever the defect and whichever agent. A tester's rerun of its own check counts too.
  Before a fix round, write down the records it touches and the attempts each has left. At two,
  record what was observed and go to the next record.
- Run a check once. Rerun only what failed, once, to diagnose. No repeat runs, stress loops, parallel
  copies of a suite or benchmarks beyond what the record asks for. Never raise a count in a brief.
- Do not change product code to hide a flake that appears only under load.
- Commit at every green checkpoint. What turns up after the gates pass goes in the PR, not into
  another fix round.
- More than about an hour without a commit: stop and say why.

## Rubrics and verdicts

- Settle the rubric before the work starts and do not reword it during implementation or testing.
  When a record contradicts itself or the product, write the reading down with both texts and choose
  the option that best balances reliability, performance, security and scalability.
- A verdict is PASS, FAIL, PARTIAL_PASS, BLOCKED or PENDING. PASS means every sentence of the pass
  criteria was observed, the negative control included.
- The repository suites are a fixed set of integration tests. Add no unit tests and no tests beyond
  that set. A record's check is a script under `docs/testing/`.

## Product

- Production grade. No small caps on machines or workloads.
- Docker, SQLite and rustls are fine. Build in-house only where a dependency costs performance.
- No backwards compatibility: no migrations, shims or fallbacks for old names or formats.
- The core meters usage and reports it to a webhook. Prices and billing live outside it.
- The SDK and the CLI keep what a user has to learn to the minimum: a small interface over a deep
  implementation.

## Git

- One PR for each piece of work into the working branch, merged as it lands, so progress shows on
  GitHub. Do not push that branch directly.
- Merging a release into `main`, tagging and publishing wait for the owner's word. When the owner says
  merge, merge, without a round of checks nobody asked for.
- The repository is public. No secret, key, name or email in a file, commit or log.

## This machine

These come from the runs so far. Change them when they stop being true.

- Build and run in WSL Ubuntu on the Linux filesystem, never under `/mnt/c`. From the Windows side,
  put commands in a script file and run it with `bash -l`: an inline `bash -lc` expands variables too
  early.
- One shared cargo cache. Never copy a `target` directory. Check the free space on `C:` before
  writing gigabytes.
- A live check gets its own clone and its own cluster of Docker machines. About ten clusters at once
  is what the laptop carries. A timed check waits for a load below 8.
- Merges, fixes to one component and timed measurements run one at a time.
- A run left unattended keeps the laptop quiet.

## Product docs

`docs/product/` is the only documentation the owner has to read. Everything else is for agents.

- `USE_CASES.md` belongs to the owner. Show any change to it as before, after and why.
- A use case is one sentence about what a person wants, without code or internals. A journey is one
  table that fits on a screen. `ARCHITECTURE.md` is one page.
- 🟢 needs a PASS in the newest evidence of every record it links. A verdict that changes also changes the
  mark, in the same PR.
- Before writing rubrics for a new feature, name the use case it serves, or propose one.

## Skills

| When asked for | Read |
| --- | --- |
| Rubrics, evidence, a code review or a performance review | [testing](.agents/skills/testing/SKILL.md) |
| A harness review, what slows the work down, or the open advice | [harness-review](.agents/skills/harness-review/SKILL.md) |
