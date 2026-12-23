# Harness review log

One entry per run, newest first. [The skill](SKILL.md#log) gives the format.

## 2026-12-23
Head: f57ae3c0e4503e101bf48e5027e4e8a77d8b07b1
Until: 2026-12-23T14:15:47Z
Constraint: The checks that only the laptop may run. In one round on the same commit, 14 testers on the laptop took a median of 2.5 h and 23 on GitHub runners 0.8 h (other records, so a comparison of places and not of checks). The round had run for 6.5 h and was not over, while its longest record on a runner took 2.1 h. The laptop's load was 15 to 21 on 16 cores.
Numbers: Asked for by the owner, on where checks run. 175 PRs merged in 1.9 days, 23 read as repair, 13 of 87 records named by more than one. 279 of 326 subagent hours inside waits (86%), overlapping waits counted once. `record.yml`: 167 finished runs since 12-22, median 17.5 min, of which the build 4.4 min and the check 10.3 min; builds took 16 of 51 runner hours, mostly of a commit that was built before. Queue for a runner: median 0.1 min, p90 5.6 min.
Not read: PR bodies, subagent reports, CI logs, and the owner's messages in other threads, so S1 was not judged. A run was live.

| ID | Change | Driver | Predicts | Must not hurt | Verdict |
| --- | --- | --- | --- | --- | --- |
| S4 | `record.yml` keeps the binary for the next run with the same `daemon/`, toolchain and patch, and `patch` builds a negative control | 4 Throughput | By the next run builds are under 15% of the runner hours of `record.yml` (32%) | Reliability: a check gets an old binary. Notice: the hash in the evidence differs from another run of the same commit | open |
| S5 | `scripts/aws/check` gives each record that needs the laptop a machine of its own on AWS, and the testing skill sends it there. Adds 90 lines of text that a tester reads for such a record. Needs A6 | 9 Limits, 4 Throughput | By the next run a round of 30 records or more ends within 3 h (over 6.5 h), and subagent hours inside waits fall under 60% | Reliability: a verdict that differs between the laptop and AWS. Notice: a record with both results. Cost: the month passes its limit | open |
| S6 | `sessions.py` counts two waits at once as one, and leaves out logs that ended before the range | 7 Learning | The next run gets a share of at most 100% in under a minute | none | open |

Verdicts on 2026-12-21:

- S2 `adjusted`: `collect.py` answered in a minute. `sessions.py` reported more wait than work (114%) and took over four minutes through `/mnt/c`. S6 repairs the first; copying the logs to the Linux filesystem brings the second to five seconds.
- S3 `adjusted`: 93 records had a run on a runner (30 predicted), and the share of hours inside waits rose from 65% to 86% (under 45% predicted). The records that stayed on the laptop set the pace. S5 moves them.

## 2026-12-21
Head: 77b238db6bcf75a947e9f5a8ad32f84dbd3923f6
Until: 2026-12-21T16:31:26Z
Constraint: Every live check runs on one laptop, and an agent holds its session open while the check runs. Subagents spent 383 of 587 hours (65%) inside shell calls of a minute or more, and 84% on 2026-12-21. The laptop carries about ten clusters: twelve drove the load to about 100 on 16 cores, and timed bounds were missed. Since 2026-12-08 the repository dispatched 20 workflow runs, while 20 jobs at a time are free for a public repository.
Numbers: First run, so the range is the whole history, 2026-12-05 to 2026-12-21. 512 PRs merged (30.7 a day, 386 of them in the four working days since 12-15); opened to merged median 3 s, so a PR is a record and not a wait. 127 PRs read as repair by branch or title. 31 of 306 records are named by more than one PR. Sonnet check agents: 131 first checks at a median of 52 min (142 h), and 59 second attempts, reruns or completions (103 h), by description. CI: 316 runs, 285 of them in the first three days; the `test` job of the `standard` suite reached its two-hour limit in all 6 dispatches on a release branch since 12-11. Harness text on `main`: 15,675 bytes in one skill. The rules and tools that agents used were outside the repository and written again for each of six run workspaces (21 KB of rules and 138 briefs in the last one); 245 of 274 evidence notes and 499 of 1,621 helper files of the backlog run name that laptop path. The owner spelled out the model routing in 7 task prompts and corrected the attempt cap 3 times. Backlog ledger at the time: 247 PASS, 25 PARTIAL_PASS, 1 FAIL.
Not read: PR bodies and diffs; subagent reports; CI logs; the logs of the other agent tool used in the first days. Agent hours come from one tool's session logs on this machine. The causes of the second attempts (product defect, too few seeds, load) were not split. A run was live during the review, so nothing in its workspace or on its branch was changed.

| ID | Change | Driver | Predicts | Must not hurt | Verdict |
| --- | --- | --- | --- | --- | --- |
| S1 | `AGENTS.md` holds the owner's standing rules and `CLAUDE.md` imports it (#515) | 1 One rule | By the next run no task prompt spells out the model routing (7 did) and the owner corrects the attempt cap 0 times (3). Needs A4 | Reliability: a rule written down wrong is followed by every agent. Notice: the owner corrects a line of the file | open |
| S2 | This skill with `collect.py` and `sessions.py` (#515). It adds 24 KB of text and 16 KB of scripts that an agent reads only for a review. No harness text was in the repository to remove in exchange | 7 Learning | The next run gets every number above from the two scripts in under 15 minutes. This run spent about two hours building them | none | adjusted |
| S3 | `record.yml` runs the product half of one record's committed check on a GitHub runner (#514). COR-072 passed there twice in 8 min: 4 min build, 3 min check | 9 Limits, 4 Throughput | By the next run at least 30 records had their product run on a runner, and the share of subagent hours inside waits falls from 65% to under 45%. Needs A1 | Reliability: a verdict that holds on a runner and not on the laptop, or the reverse. Notice: a record with both results, and they differ | adjusted |

Seen and left for a later run, by rough cost: the `standard` suite that cannot finish (A2); `record.yml` runs no mutant control, and rebuilds the daemon for 4 minutes on every dispatch of the same commit; 98 evidence notes give their rerun command inline, so the workflow needs it passed in; most `run.sh` scripts exit 0 on a failed check and write the status to a file; a server restart cancelled the running agents twice (11 on 12-11, 13 on 12-16); evidence is 132 MB and 11,995 files of the 180 MB on the backlog branch; `ci.yml` has about 70 jobs of which one runs per dispatch; 623 remote branches, none deleted after its merge; draft PR #60 is 10 days old.
