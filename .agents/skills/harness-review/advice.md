# Harness advice

What only the owner can do. [The skill](SKILL.md#advice) gives the format. This file is public.

# Open

## A1. Tell the backlog run to send product runs without a timed bound to `record.yml`
Status: open
Opened: 2026-12-21
Kind: habit
Drag: Subagents spent 383 of 587 hours inside shell calls of a minute or more, 84% on 2026-12-21, almost all of it waiting for a check on the laptop. S3 (#514) ran the product half of COR-072 on a GitHub runner in 8 minutes and used no laptop core. The run that is live was briefed before that existed and tells its agents not to dispatch workflows, so until its lead hears of it S3 changes nothing.
Cost: One message to that thread: `gh workflow run record.yml -f record=<ID>`, and `-f ref=<branch>` for a check that is not merged yet. Runners for a public repository are free and 20 jobs run at a time (GitHub documentation on billing and on limits, not checked again on 2026-12-21).
Gives: The laptop keeps what a runner cannot do yet: timed records, mutant controls, fleets of more than four machines. Everything else stops queueing for its cores. Meanwhile nothing changes.

## A2. Decide what happens to the tests that wait for the removed `/v2` interface
Status: open
Opened: 2026-12-21
Kind: decision
Drag: The `test` job of the `standard` suite reached its two-hour limit in all 6 dispatches on a release branch since 2026-12-11: 12 runner hours and no result. 1.2.0, 1.2.1 and 1.2.3 reached `main` without a finished suite, and 1.2.2 without a run of it. So a fix has no signal that it broke something older: 127 PRs read as repair landed while the verdicts of earlier records stayed as they were observed on older commits. The hours are not measured. They show up as second attempts: 59 agent calls and 103 hours against 142 hours for first checks.
Cost: One answer. The removal is an implementer's task of about a day (estimate) and one dispatch to show that the suite finishes.
Gives: Recommended: delete the test files that can only time out, since nothing keeps old interfaces alive here, and repair the `install-smoke` step that calls a removed command. Then `standard` finishes and a release has one green run of everything. Meanwhile each release names a suite of its own new test files, as 1.2.3 did (57 minutes, green once).

## A3. Free the workspaces of finished runs in WSL
Status: open
Opened: 2026-12-21
Kind: decision
Drag: `C:` had 53.7 GB free on 2026-12-21, and the cargo wrapper refuses to build below 40 GB: 14 GB of margin with a run live. On 2026-12-06 a full disk stopped the work until 100 GB were cleaned by hand. `~/wt` (51 GB), `~/nca` (26 GB) and `~/nca110` (4 GB) belong to runs that were merged between 2026-12-06 and 2026-12-11.
Cost: One answer. Checking the three for commits that were never pushed and deleting them takes minutes. Giving the space back to Windows means compacting the WSL disk with WSL shut down, so after the live run ends.
Gives: 81 GB. Meanwhile agents check the free space before they write gigabytes.

## A4. Start threads from a checkout of `main`
Status: open
Opened: 2026-12-21
Kind: habit
Drag: The checkout on the Windows side, where threads start, is on `release/1.2.0`, four releases behind `main`. `AGENTS.md`, `CLAUDE.md` and the skills are read from the working tree, so a thread that starts there sees none of them and S1 cannot work. This review was asked for there and had to find its skill in another repository.
Cost: One answer about five untracked files in that checkout. Four plan files are identical to `main` and can go. `plans/usage-webhook.md` exists only there. Then a branch switch, minutes in all, when no thread is using that checkout.
Gives: Every thread reads the rules without the owner typing them. Meanwhile a prompt can say "read AGENTS.md on origin/main first".

# Closed
