# Harness advice

What only the owner can do. [The skill](SKILL.md#advice) gives the format. This file is public.

# Open

## A5. Compact the WSL disk once no run is live
Status: open
Opened: 2026-12-21
Kind: habit
Drag: A3 freed 31 GB inside WSL, and `C:` gained nothing: it stood at 51 GB free afterwards, 11 GB above the 40 GB at which the cargo wrapper refuses to build. Space freed inside WSL is reused by later writes there, but it returns to Windows only when the virtual disk is compacted, and that needs WSL shut down.
Cost: A few minutes with every thread stopped. An agent can do it when asked.
Gives: Up to 31 GB on `C:`. Meanwhile agents check the free space before they write gigabytes. The other 49 GB under `~/wt` are worktrees and evidence of another project, to be decided there.

# Closed

## A6. Create the AWS stack and one access key for test machines
Status: done
Opened: 2026-12-23
Kind: access
Drag: 14 of the 37 records of the last round could only run on the laptop, at a median of 2.5 h against 0.8 h on a runner, and the round waited for them.
Cost: The setup in [AWS checks](../testing/aws.md#setup-once-for-an-account), about ten minutes. A record costs about ten cents an hour on a spot machine and about forty on the reference machine (AWS price lists, 2026-12-23). The stack holds the month's limit.
Gives: S5. Until then those records stay on the laptop.
Answer (2026-12-23): the owner set the limit and agreed that bounds in time hold for the reference machine. The stack and a key that can only run test machines were made the same day.

## A1. Tell the backlog run to send product runs without a timed bound to `record.yml`
Status: done
Opened: 2026-12-21
Kind: habit
Drag: Subagents spent 383 of 587 hours inside shell calls of a minute or more, 84% on 2026-12-21, almost all of it waiting for a check on the laptop. S3 (#514) ran the product half of COR-072 on a GitHub runner in 8 minutes and used no laptop core. The run that is live was briefed before that existed and tells its agents not to dispatch workflows, so until its lead hears of it S3 changes nothing.
Cost: One message to that thread: `gh workflow run record.yml -f record=<ID>`, and `-f ref=<branch>` for a check that is not merged yet. Runners for a public repository are free and 20 jobs run at a time (GitHub documentation on billing and on limits, not checked again on 2026-12-21).
Gives: The laptop keeps what a runner cannot do yet: timed records, mutant controls, fleets of more than four machines. Everything else stops queueing for its cores.
Answer (2026-12-21): the owner told the thread that runs the records. Whether it dispatches is for the next run to count.

## A2. Decide what happens to the tests that wait for the removed `/v2` interface
Status: accepted
Opened: 2026-12-21
Kind: decision
Drag: The `test` job of the `standard` suite reached its two-hour limit in all 6 dispatches on a release branch since 2026-12-11: 12 runner hours and no result. 1.2.0, 1.2.1 and 1.2.3 reached `main` without a finished suite, and 1.2.2 without a run of it. So a fix has no signal that it broke something older: 127 PRs read as repair landed while the verdicts of earlier records stayed as they were observed on older commits. The hours are not measured. They show up as second attempts: 59 agent calls and 103 hours against 142 hours for first checks.
Cost: One answer. The removal is an implementer's task of about a day (estimate) and one dispatch to show that the suite finishes.
Gives: Recommended: delete the test files that can only time out, since nothing keeps old interfaces alive here, and repair the `install-smoke` step that calls a removed command. Then `standard` finishes and a release has one green run of everything.
Answer (2026-12-21): the owner passed the recommendation to the thread that runs the records. The next run checks whether `standard` finishes.

## A3. Free the workspaces of finished runs in WSL
Status: done
Opened: 2026-12-21
Kind: decision
Drag: `C:` had 53.7 GB free on 2026-12-21, and the cargo wrapper refuses to build below 40 GB. On 2026-12-06 a full disk stopped the work until 100 GB were cleaned by hand.
Cost: One answer, and minutes of work.
Gives: Space for the next runs.
Answer (2026-12-21): the owner said to apply it. Deleted: `~/nca` except its `bin`, `~/nca110`, and the 15 clones of this repository under `~/wt`. That freed 31 GB inside WSL. Every branch head in the deleted clones, 76 commits, was on GitHub first. The first text of this item promised 81 GB and was wrong: it counted all of `~/wt` (51 GB), of which only 1.9 GB belonged to this repository. The rest is another project's and was left. A5 holds what remains.

## A4. Start threads from a checkout of `main`
Status: done
Opened: 2026-12-21
Kind: habit
Drag: The checkout on the Windows side, where threads start, was on `release/1.2.0`, four releases behind `main`. `AGENTS.md`, `CLAUDE.md` and the skills are read from the working tree, so a thread that started there saw none of them and S1 could not work.
Cost: One answer about five untracked files, and a branch switch.
Gives: Every thread reads the rules without the owner typing them.
Answer (2026-12-21): the owner said to apply it. The checkout is on `main`. Four untracked plan files that were identical to `main` were removed, and `plans/usage-webhook.md` stays there untracked.
