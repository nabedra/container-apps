# Can an agent get a machine in a second?

This checks the engine before building the sandbox service. It serves three of the
[agent builder use cases](../../product/USE_CASES.md#agent-builder). The agent starts a machine,
wakes it and copies it with work still in memory. The [build plan](../../../plans/1.3.0/sandboxes-build.md#work-packages)
requires this proof on WSL and on an m8i.large. Both must pass before product work.

The plan says “start, wake, fork and sleep with 1 and 4 GiB in use” and sets the pause
limit “with 1 GiB in use”. First command starts from a local disk image, before filling
memory. Time wake at both sizes. Measure the 4 GiB pause too, with no limit on it.
Sleep and disk speeds have no time limit. A child may start after the parent resumes.
The pause ends when the original can do work again. Use the 19th fastest of 20
observations for the 95th percentile. Retain all observations, including failures.
The 100 sequential and 20 concurrent starts belong to the separate product check VBOX-001.

## What these measurements cover

The guest can answer a command over its serial console early in boot. The start
timer ends at that answer. Only the twentieth boot then starts systemd and runs
a Docker container, outside the timer. The memory trials use the early console
too. These results leave the time to a working Docker service, desktop, network
and end-to-end NCA request for the product checks.

The first copy at each size captures a newly booted guest. Later copies follow a
wake and reuse unchanged memory. Read the first pause and the 95th percentile
together when estimating how long a user might wait.

The owner asked for 1.3.0 work in parallel with 1.2.12 and authorized AWS for checks
that need it. Start from the common commit 9717a5c2d and bring in subsequent 1.2 changes
through a PR before the compatibility check. Keep the two timed runs separate.

See the [records](daemon/rubrics/engine.csv) and [verdicts](daemon/STATUS.md).
