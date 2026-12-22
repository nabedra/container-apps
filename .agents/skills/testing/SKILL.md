---
name: testing
description: Use for rubrics, evidence, a code review, a performance review, or a bug to find or fix.
---

# Testing

A rubric is a CSV of what the product guarantees. Each row, a record, is one guarantee. A check is the
script that shows whether it holds, and the evidence is what the check observed.

[AGENTS.md](../../../AGENTS.md) says who does what, how many attempts a record gets and what a PASS is.

## Files

```text
docs/testing/<version>/
  README.md              # what this version does to earlier records
  check.py               # validates the records, the freeze and STATUS.md
  RUBRIC-FREEZE.sha256
  <component>/           # daemon or sdk/python
    STATUS.md            # one row for each record: | ID | Name | Kind | Status | Note |
    rubrics/<category>.csv
    evidence/<category>/<ID>.md
    evidence/<category>/assets/<ID>/
    helpers/<ID>/        # the check
```

Start a new version from the files of the newest one. Records from before 1.2 are in
`docs/testing/daemon/` and `docs/testing/sdk/python/`, and their newest verdicts are in
`docs/testing/1.2.2-backlog/README.md`.

## Records

A CSV has exactly these six columns:

| Column | Holds |
| --- | --- |
| `id` | A unique ID, as `VSET-001` |
| `type` | `use-case`: what must work. `invariant`: what must never happen. `liveness`: what must happen in the end |
| `functionality` | The part of the system, whatever its implementation |
| `name` | The guarantee in a few words |
| `specification` | The expected behaviour with its conditions, edge cases and exceptions |
| `pass_criteria` | A finite list of what must be observed: scenarios, counts, limits and a negative control |

- One record holds one guarantee that a power user would want before running this in production.
- Describe behaviour, not implementation. Put a number where you would write "quickly" or "correctly".

## The work

1. Find the records the change touches. Check only those. Run every record only when the owner asks.
2. Write the records that are missing, freeze them, show them to the owner and carry on without waiting.
3. Implement, then have another agent write and run the checks. A simple bug can be fixed where it is,
   without a plan or a team.
4. Write the evidence, then update `STATUS.md` and the marks in `docs/product/USE_CASES.md`.

| Status | When |
| --- | --- |
| `PASS` | Every sentence of the pass criteria was observed |
| `FAIL` | A sentence was observed to be false |
| `PARTIAL_PASS` | Some sentences were observed, none was false, and the rest is still to be checked |
| `BLOCKED` | Something outside the product prevents a verdict, such as a broken fixture |
| `PENDING` | No check has run |

For anything but a PASS, say what is missing and what the next check is.

## Where a check runs

- **On a GitHub runner** when it has no time limit to meet and needs at most four machines and 45
  minutes: `gh workflow run record.yml -f record=<ID>`. The header of
  [record.yml](../../../.github/workflows/record.yml) explains `ref` and `command`.
- **On the laptop**, with Docker containers as machines, for timed checks, negative controls and larger
  clusters.
- Workflows start by hand, never on a commit or a PR. S3 is the only cloud service a check may call.

## Evidence

One short note for each record, so that somebody else can repeat the check: the commit and the binary's
hash, the machines, how each sentence was observed with the measured values, how the negative control
failed, what was not observed, and the command to run it again. Raw output goes in `assets/`, up to about
200 KB, and the note links it. Use a seed, a simulator or a sandbox where a real run cannot be repeated.

## Performance

A performance record times something a user waits for, such as a deploy or a cold start, and sets a limit.
Where a comparison helps, run k3s or Nomad on the same machine. Keep it small enough for the laptop.
