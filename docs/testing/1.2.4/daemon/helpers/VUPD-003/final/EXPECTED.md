# VUPD-003 on the commit that ships: expectations, fixed before the first run

Record: `docs/testing/1.2.4/daemon/rubrics/self_update.csv`, VUPD-003. [The expectations of the first
check](../EXPECTED.md) hold word for word, except for what is listed here. Nothing here is changed
after a result was seen. One full run and one control run.

## Product under test

- F is `release/1.2.5` at `982a4fc9`. The fixture's releases are F with the test public key (and, for B, a
  higher version), in `~/nca127/rel/updF`, built on GitHub runners with the shipping profile:
  - A (1.2.5) `3d4b1a357f370c47d35508926375092d27c846eb4c8f73162c91579a0bb894bc`
  - B (1.2.6) `97f18e9952107ced48dfd6d47d3c28d7fc2424f215a043a23916d6b558e7a589`
- "Release A" in the record is A, "release B" is B.
- The control is A plus `control-no-signature.patch` (the same patch as the first check; it applies to F),
  built on the laptop with `FAST=1` (thin LTO, 16 codegen units): the record is untimed.

## What changed in the scripts

| Change | Why |
|---|---|
| Versions one higher: A 1.2.5, B 1.2.6; cases 6a 1.2.4, 6b 1.2.5, 7 1.2.6 with `updates_from` `["1.2.4"]` | F is 1.2.5 |
| The fixture in `helpers/shared/final` (`nca setup` and `nca join` in place of `install` and `init`), releases from `rel/updF`, cases in `~/nca127/rel/f-u3/cases` | 1.2.5 has no `install` or `init`; my own directory |
| Scripts are copies one directory deeper | `FINAL.md` |
| `help_walk.sh` also walks the hidden `nca daemon` | F's other hidden command (`daemon/src/cli/args.rs:77`); it adds to the search |

## Expected reason per case

As the first check, with the new numbers. Everything not listed is unchanged.

| Case | Pattern |
|---|---|
| 6a | `release 1\.2\.4 is not higher than nca 1\.2\.5, which runs here` |
| 6b | `the cluster is up to date: every machine runs nca 1\.2\.5, the version the source offers` |
| 7 | `release 1\.2\.6 can't take over from nca 1\.2\.5: its updates_from lists 1\.2\.4` |

"Observed for every case" `version`: all 3 machines are listed with 1.2.5 and the status' `version` is
1.2.5. After the nine cases all 3 machines end with B's SHA-256 and version 1.2.6.

## "Nothing may add a key or skip a check" on 1.2.5

The same rule for a finding. 1.2.5 added cluster links (`/v3/links`, `nca setup TOKEN`, `nca link`) and
`nca setup`, which take tokens, codes and API keys. They are searched with the rest. A match of the word
"key" or "token" is a finding only when it adds or replaces a key the daemon trusts for releases, supplies
a signature, or turns off or loosens one of the four checks. A link that calls `POST /v3/update:start` or
deploys `Updates(source=...)` is a finding only if what is then accepted differs from what is accepted from
an API key.

## Readings that hold

- Case (6), same version: the reason named is that the cluster is up to date, and nothing is downloaded
  (`docs/testing/1.2.4/README.md`, "Readings").
- No sentence of the record has a bound in time. The bounds of the first check's expectations stay; the load
  is recorded beside every step and the run does not wait for a load below 8.

## Recorded, not judged

The probe app's pods are capped at 0.05 of a core; `observe.sh` records the cap and the throttling.
