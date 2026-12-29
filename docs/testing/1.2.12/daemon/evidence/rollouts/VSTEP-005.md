# VSTEP-005 · PASS

One official run, seed `1212005`, on `f9d1aef2d56925fc9983e39145c7fbb8334606e5`: `daemon/` as in
`917a0924d58fb4c97ba7c281bb17d64206e81b1a` of `release/1.2.12`, with the check beside it. The git hash of
`daemon/src/ingress/rule.rs` is `65bbd41a3ab9dc49ae2d6ff493230049ae47154e`. While
`git rev-parse <commit>:daemon/src/ingress/rule.rs` gives that hash, this verdict is about the same rule.

The [program](../../helpers/VSTEP-005/src/main.rs) links the daemon as a library and calls its
`ingress::rule::Rule`, which is the type that the ingress uses in a step. Nothing in `daemon/` was changed. Laptop,
WSL, 6 threads. SHA-256 of the program, compiler and times are in [environment.txt](assets/VSTEP-005/environment.txt).

| | What | Limit | Observed |
| --- | --- | --- | --- |
| 1 | Good versions stopped in 24 hours at 200 requests a second | at most 1 of 600 | **0 of 600**, in 10,368,074,846 counted requests |
| 2 | Stopped when both versions break everything for 20 s | none of 100 | **0 of 100** |
| 3 | Everything breaks | 100 of 100 within 5 s | **100**, median 1.2 s, longest 2.7 s |
| 3 | 30% break | 100 of 100 within 30 s | **100**, median 4.8 s, longest 10.9 s |
| 3 | 5% break, 0.1% at the other | 100 of 100 within 6 min | **100**, median 94 s, longest 177 s |
| 3 | Everything breaks after a good hour | 100 of 100 within 6 s | **100**, median 1.9 s, longest 4.0 s, none before it broke |
| 4 | Everything breaks at 1 request a second | 100 of 100 within 10 min | **100**, median 122 s, longest 262 s |
| 5 | 10,000 broken requests a second at each version for 60 s | less than 1% of a core | **0.157%** |

[summary.txt](assets/VSTEP-005/summary.txt) has the six pairs of (1) one by one, and
[rollouts.tsv](assets/VSTEP-005/rollouts.tsv) every rollout with its own seed, the counts that the rule itself held,
and the second at which it was stopped.

## Negative control

The same program gave the same 600 sequences of requests to the rule of 1.2.6. It stopped **300 of 600** (at least 60).

| Normal part of broken requests | 0.1% | 1% | 10% |
| --- | --- | --- | --- |
| Stopped at a share of 5% | 0 | 47 | 74 |
| Stopped at a share of 50% | 0 | 82 | 97 |

That rule is private in `trial.rs`, so its text is compiled into the program: the [build](../../helpers/VSTEP-005/build.rs)
cuts the 11 items out of the daemon's files, and `run.sh` then finds each one in them letter by letter
([the text](assets/VSTEP-005/rule-of-1.2.6.rs), [the comparison](assets/VSTEP-005/environment.txt)). What stands around
it, [control.rs](../../helpers/VSTEP-005/src/control.rs), is a clock that can be set, the fields it names, and nobody
to tell. As in the daemon it also knows the minute before the rollout.

## How it was read

- Requests come at random moments with the given mean rate, and version and outcome are drawn for each one.
- One rollout is one step of the whole time, with one `Rule`.
- The record gives the other version's broken part in (3) only for 5%. The others in (3) and (4) have 0.1% too, and so
  does the good hour.
- In (2) the 20 s begin at a random moment of the two hours, from second 42 to second 6,703. Around them 0.1%, 1%
  and 10% break in turn.
- (5) ran alone under both locks for timed checks, at a load of 3.1 before and 3.8 after. It counts the processor time of
  the calls of the rule, 20 each millisecond for 60 s of real time. With a simulated clock and nothing in between they
  cost 0.013%. The whole thread took 1.5% of a core, 90% of that outside of the rule: between the batches it sleeps for
  1 ms and reads the clocks ([cost.txt](assets/VSTEP-005/cost.txt)).

## Not observed

- What the ingress does around the rule: which answers count as broken, the lock, the reasons it keeps, and the
  handover to the next process. VSTEP-004 and VSTEP-008 run the whole ingress on a cluster. What that lock and those
  reasons cost is in no record.
- Two ingress machines. Each one judges alone, so a rollout there asks two rules.
- The program has the release profile of the daemon, except that the daemon's own code was compiled in 16 parts
  instead of one.

## Again

```bash
docs/testing/1.2.12/daemon/helpers/VSTEP-005/run.sh "$(mktemp -d)"
```

(1) to (4) and the control took 99 s. The build took 27 minutes beside others, at a load of up to 67. The same seed gives the same
`rollouts.tsv`: tried with a short run, on 6 threads and on 3.
