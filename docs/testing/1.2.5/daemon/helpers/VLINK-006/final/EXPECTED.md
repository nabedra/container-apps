# VLINK-006 on the commit that ships: what is expected, fixed before the dispatches

Product under test: `release/1.2.5` at `982a4fc9`. A new check of a new commit.

[../second/EXPECTED.md](../second/EXPECTED.md), with [../EXPECTED.md](../EXPECTED.md) under it, holds in full: every
reading, expectation, bound and count, the four tries beside the pass criteria (away, (a), (b), (c)) and the
negative control. Nothing is added or loosened.

## What runs

The committed scripts of `../second/` (`run.sh`, `vlink006.rs`, `site06.py`, `control.patch`), none changed or
copied. The only difference is in the dispatch command: `REF=982a4fc9...` (the full ID) in front of `run.sh`, whose
default is the older `3b5e15ad`. One dispatch of `record` for the check, one for the control.

## What differs in the product and shared files, read before the run

- `git diff 3b5e15ad 982a4fc9 -- daemon/src/link` is empty. `control.patch` applies to `982a4fc9` with line offsets
  (dry run); it is the same change.
- The shared `website.py` gained a switch `transit_ms`; this check does not set it.
- `daemon/tests/support` differs by one field of the fake runtime.
- The release profile is now `lto = "fat"`, `codegen-units = 1`. The harness is built in the test profile.

## Readings that hold ([READINGS.md](../../../../READINGS.md))

- `503 unavailable` "with that reason": either "had passed" or "may have passed".
- The time is read against the platform's clock, as the record says, not from the arrival of the answer, as the
  plan's section 3 still says.
- "In-process cluster": the library of `982a4fc9` is compiled into the harness. The shipping binary is built by the
  workflow and its SHA-256 recorded (expected `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`); the
  harness does not run it.
