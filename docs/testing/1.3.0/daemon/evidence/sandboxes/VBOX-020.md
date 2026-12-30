# VBOX-020 · every sentence observed

On 2026-12-30 the whole check ran on the final product commit `18ad54a4c`
with the engine and tools disk built for it, and found no mismatch. A
sandbox whose first start fails is still `failed`, with its reason. The
public API shows 49 sandbox events, and they are exactly the 49 transitions
the check caused. This was attempt 2 of 3 in this round. The helper is the
one of attempt 1, without a change. The status table holds the verdict.

[Output, events and hashes](assets/VBOX-020/third.txt) ·
[Fixture and commands](../../helpers/VBOX-020/README.md)

**Why again.** `0268faaec` and `eb8cefe67` (merged as #1093) changed what a
sandbox becomes when its engine ends or a start fails. The setup that exits
19 went through that code: its engine ran for 0.3 s, the answer was 409, and
the record said `failed` with a reason that names the setup, on machine 1.
Its events were `created`, `starting`, `failed`, `removing` and `removed`,
each inside its own request, and no `asleep` or `waking`. An engine that
ends under a running sandbox and a wake that fails are not part of this
record and did not happen here.

## Events against actual transitions

`584a1c5ca` made the events public. The comparison uses what each request
had to cause, what systemd said about the engine, and the committed log.

| Compared with the 49 public events | Observed |
| --- | --- |
| The transitions the check caused | 0 differences in type, order, sandbox ID, name, labels, state, machine, CPU, memory and disk. Every time lies inside its own request. |
| The committed log of the first controller | Equal, with IDs and times |
| The lists of the other two controllers, after the leader change | Equal |
| The list through the cluster link | Equal, for all types and for two narrower filters |
| A Python watch opened before the first sandbox | The same 49 in the same order, the slowest 26 ms after its event, across the leader change |

- The transitions cover pending for lack of room (`waiting`), `starting`,
  `running`, `asleep`, `failed` and `removed`, and also resize, save, fork
  and URLs. These are 15 of the 22 types. A wake, a copy to a store, an
  eviction, a lost disk and a failed operation did not happen here.
- The engine's unit was active each time the API said running, and inactive
  each time it said asleep or answered 404 after a removal.
- **The comparison can fail.** The check spoils its own transcript in one
  place at a time. It noticed each of the 49 removed events, 49 doubled
  events, 40 swapped pairs, 49 other types, 45 other states, 45 other
  machines, 49 other labels, 49 late times and 49 added private fields. The
  saved transcript without the public `failed` event of `sb_000000000002`
  also fails, with exit code 1.
- **No private data.** Random values in an environment variable, a setup
  script, its output, a command, a file and a file path appear 0 times in
  the 56 public events. So do both guest addresses, both URL tokens, the
  link token and the API key. The same search finds the label 41 times, and
  the first two values in the private records. Each event has exactly the
  documented fields.
- **Python filters.** `watch(events=...)` gave 5 of 5 `sandbox.running`, 3
  of 3 `sandbox.asleep` and `sandbox.failed`, 49 of 49 `sandbox.*`, none of
  a type that did not happen, and all 56 without a filter. An unknown type
  gives 400. A key with scope `sandbox` gets 403. Jobs and webhooks accept
  all 22 types and refuse an unknown one.

## The other sentences

- **Routes.** All 19 method and path combinations of the build plan ran
  directly, and the 18 non-streaming ones through an admin link. Both
  fixtures agreed on creation, growth from 2 to 3 GiB, save, fork and sleep.
  Binary files and tar folders came back equal. Both listed the running
  command, gave it input and read `got-sample` from byte 6.
- **Names and labels.** Names of 1 and 40 characters worked. `Bad_Name` and
  41 characters gave 400 and a duplicate 409 on both paths, and the listing
  stayed unchanged six times. The label filter gave 2 and 0 on both.
- **States.** A 1 TiB request stayed pending with a reason. A setup that
  exits 19 failed with a reason. Both main guests went from starting to
  running on machine 1 and then asleep.
- **Leader change.** Leadership moved from machine 1 to machine 2. Both
  records stayed equal, labels included. After its removal `a` gave 404 on
  both paths. Its next sandbox has `sb_000000000009` instead of
  `sb_000000000003`.
- **Negative control.** Through the link, `connect` and followed output
  gave 400. Directly, the tunnel echoed the test message and the followed
  output gave `ready` while the command ran.

## Machine

One m8i.2xlarge with nested KVM (Intel Xeon 6975P-C, 8 vCPUs, 32 GB), Linux
7.0.0-1021-aws, systemd 259, Docker 29.1.3. Three voting controllers and
one guest host with 16 GiB XFS, each guest with 1 CPU and 1 GiB. The app
runtime and ingress used integration doubles. `nca` was built there with
SHA-256 `3f421fd4…`, the engine is `03463470…` and the tools disk
`40f65d51…`. The machine lived 3.8 minutes for $0.03 and ended, with no disk
or object left.

## Earlier runs

- **2026-12-30, attempt 1 of 3**, product code of `d3c858e34`, helper
  `d61758877`: the same result, 49 events equal to 49 transitions, on the
  runtime before the fork and tools disk changes.
  [Output](assets/VBOX-020/second.txt)
- **2026-12-29**, `3f8b8ff85`: the public list held 7 events and none of the
  49 committed sandbox events, because the catalog omitted their types.
  `584a1c5ca` made them public. All other sentences passed.
  [Output](assets/VBOX-020/run.txt)
