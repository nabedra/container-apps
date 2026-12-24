# VLINK-006, the check after its fix round: what is expected, fixed before the first dispatch

Record: `rubrics/cluster_link.csv`, VLINK-006, "A change is made at most once, and never late". The fix
round is PR #634. Product: `release/1.2.5` at `3b5e15ad`.

[../EXPECTED.md](../EXPECTED.md) holds, with the texts that do not hold together and their readings, except
what this file changes. No bound is looser than there, and no count is lower.

## Reading added

- "A request whose time has passed ... is answered `503 unavailable` with that reason". The product now has
  two texts: the request's `before` time "had passed", or it "may have passed" on the website. **Reading:**
  "answered `503 unavailable` with that reason" holds for either one. The text each of the 20 expired
  deploys got, in both parts, is recorded and quoted.
- "In-process cluster" and no host is named. **Reading:** a GitHub-hosted `ubuntu-latest` runner is the
  host. All 10 seeds run in parallel there, as the record says. If they cannot, that is reported with what
  was seen; fewer are not run instead.

## What is true when

The table of `../EXPECTED.md`, with these rows changed:

| Sentence | True when |
|---|---|
| 20 deploys whose time has passed | `before` 1 s before it is queued: all 20 answered `503`, code `unavailable`, the message names `before`, says it had passed or may have passed and that it was not carried out; no history entry carries their values; revision unchanged |
| the same with the cluster 10 minutes behind | the same, with the website's clock 10 minutes ahead |
| the same with the answer held up (seed 1) | replaced by (a) to (c) below |

## Beside the pass criteria, reported apart, seed 1 only, once each

The away case of the first check stays: a deploy with 5 s left queued while the website is stopped for 10 s,
a newer one made directly: the old one is refused as above and the app keeps the newer value.

The website holds an answer back for 20 s **after** it wrote `now` (`site06.py`; the shared `stall_ms` waits
before it reads its clock and cannot show this).

| Try | True when |
|---|---|
| (a) 5 s left, answer held 20 s, a newer deploy of the app made directly meanwhile | the old one is answered `503` with the reason; no history entry has its value; the revision moved by the newer one only; the app's env is the newer value |
| (b) 30 s left, answer held 20 s | `200`, one history entry, revision +1, the app has its value |
| (c) as (a), in the answer to the first call of a new leader | as (a) |

Lines starting `harness` say that the try happened; if one is false, what it guards was not observed:

- (a) to (c): the website gave the request once, in the held answer; it held it at least 20 s after `now`;
  the cluster did not close that call early.
- (c): the leader is stopped and another controller leads; the website kept the new leader's first call at a
  gate until the request was queued; no call reached the website between the stop and that one; the stop
  took under 1 s (an election takes at least 1 s, so no call of a new leader can fall into it); the call
  has `wait` 0 and an empty `running`, as the first call of a term has.

## Negative control

`control.patch`, unchanged from the first check (it applies with line offsets): a build that ignores the ID.
The same harness, seeds 1 to 10, without the tries beside the pass criteria. Expected: at least one request
makes more than one change in at least one seed.

## Runs

One dispatch of `record` for the check, one for the control. A part is run again only for a fault of the
harness, and the report says so.

## What the harness changed against the first check's

- `is_late` takes either of the two texts; every refusal text of the 40 expired deploys is recorded.
- The "held up" try is now (a), and (b) and (c) are new; `site06.py` gained the gate that (c) needs.
- `run.sh` runs on the runner: plain `cargo` instead of the laptop's `cg` and `quiet`, its own target
  directory, the product commit fetched into the shallow checkout, results compressed. The linked-library
  proof and the two settings behind it are as before.
