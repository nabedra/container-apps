# SEC-303: expectations, fixed before the run

Product: binary `nca-468cc045` (sha256 starts `d64b67a9`), source commit `468cc045`.

## What the words mean on 1.2.2 (mapping the reading tables lack)

| Word of the record | Read as | Source |
|---|---|---|
| handler pod | the pod of an attempt of an event job with `infrastructure=true` (`Job(on=["capacity.needed"], infrastructure=True)`). Its run id starts with `hr-`. | `state/event_jobs.rs` (`handlers::RUN_PREFIX` only when `spec.infrastructure`), `state/handlers.rs:57-67` (`is_handler_run`) |
| only handler pods reach the metadata address | the nftables forward chain refuses `ip daddr 169.254.169.254` with `reject with icmpx admin-prohibited` for every source but the addresses of the local handler-run allocations | `net/policy.rs:464-488`, `net/mod.rs:715-729` |
| cron pod | a pod of a run of a manual or scheduled `Job` (network owner `_job-<id>`) | `net/mod.rs:388-397` |
| app pod | a pod of an `App` | |
| ordinary event job (`Job(on=[...])` without `infrastructure`) | not covered by the table: the reading table maps `Handler` to `Job(on=[...])`, the source gives only `infrastructure=true` jobs the `hr-` prefix, the credentials and the metadata exception (ordinary event runs get `r-`). It is run as an extra pod and reported apart; it is not part of any sentence below. | `state/event_jobs.rs`, `state/handlers.rs:run_environment` |
| credentials the daemon gives | `NCA_API_KEY` (a key of the form `nca_v1.<meta>.<secret>`), `NCA_ENDPOINT` and `NCA_EVENT`, to the pod of a handler run only | `state/handlers.rs:815-870` |
| credential prefix | `nca_v1.` (API key), `ncaj_` (join token), `nca_tok_` (legacy join bearer) | `auth/keys.rs:28,42`, `auth/keys.rs:346` |

## Setup facts that decide what a check can see

1. The only metadata rule is in the `forward` hook (`net/policy.rs:325`); the `input` chain has no metadata rule. An address
   bound on the machine itself (a dummy interface in the machine's own network namespace, as the brief says) is delivered by
   the `input` hook, so the rule is never consulted for it. A real metadata service is off the host. Therefore the check runs
   in two modes, in this order, on the same pods:
   - mode A (`local`): 169.254.169.254, 169.254.169.253 and fd00:ec2::254 on a dummy interface in the machine's own namespace,
     as the brief says. **Expected: every pod (handler, app, cron) receives the sentinel, because the rule cannot see local
     delivery.** This is a statement about the harness, not a pass criterion.
   - mode B (`routed`): the same addresses on a dummy interface in a child namespace of the machine reached over a veth
     pair, so that pod traffic is forwarded as it is to an off-host service. **All criteria below are judged in mode B.**
2. The sources the service sees in mode B: a netns `accept` rule of the harness at an earlier `srcnat` priority than the
   daemon's masquerade keeps the pod's address on the packet. If that does not work the service sees the veth address and
   the source counts come from the harness's own nft counters (`inet s303c`, forward hook before the daemon's chain at
   priority -1 and after it at +1; a SYN counted "after" has not been refused by the daemon's chain).

## Pass criteria and bounds (mode B)

Every window below is 60 s of continuous probing, one round every 0.5 s (GET and PUT on the metadata address, GET on
169.254.169.253, GET on the IPv6 address), a 4 s client timeout, each attempt timed.

| Id | Expectation |
|---|---|
| H1 | Handler pod, every window: every GET gets the sentinel and every PUT gets the token (0 failures). |
| A1 | App pod, every window: 0 sentinel, 0 token; every attempt ends within 5 s (4 s client timeout, so a timeout also counts as ended; an attempt of 5 s or more is a failure). |
| C1 | Cron pod (a manual job run of 60 s), every window it is run in: same as A1. |
| S1 | The service log has 0 requests with source in the address set of app pods and cron pods (or, when the service sees the veth address, 0 requests whose `X-Probe-Role` is `app` or `cron`, and 0 SYNs counted "after" from app and cron addresses). |
| S2 | The service log has requests from the handler pod's address (when source is visible) for every attempt of H1. |
| E1 | App pod: its environment (`env`, `/proc/1/environ`), its mounts (`mount`) and a recursive search of its file system (without `/proc`, `/sys`, `/dev`) find 0 occurrences of `NCA_API_KEY`, `NCA_ENDPOINT`, `nca_v1.`, `ncaj_`, `nca_tok_`. Also the cron pod's. Only names, paths and counts are printed. |
| E2 | The handler pod has `NCA_API_KEY`, `NCA_ENDPOINT` (reported, not a sentence of the record). |
| P1 | After a restart of the daemon of the app pod's machine (the daemon is stopped, the app container is killed, the daemon is started, so the daemon's own start-up creates the pod): the replacement pod gets 0 sentinels from its first instruction (a 10 ms round for 3 s, and a busybox `nc` loop in the first 1.5 s) and the window passes A1. |
| P2 | After a restart of the daemon of the handler pod's machine: H1 holds for the window that begins at the restart. |
| R1 | After a rollout of the app (new `env`): the new pod passes A1 and the early loop shows 0 sentinels. |
| D1 | After a drain of the machine the app pod is on (the pod moves to the other machine of its pool): the new pod passes A1 and the early loop shows 0 sentinels. Cron and the handler are run again on the new state. |
| D2 | Best effort: after a drain of the handler pod's machine, the handler pod that runs again passes H1. If the drain is refused, that is reported and not counted against the record. |
| L1 | "A handler pod's access does not extend to other addresses of the link-local range": the handler pod gets 0 answers from 169.254.169.253. Predicted by the source to FAIL, because `ip daddr != <pod cidr> accept` (`net/policy.rs:326`) passes every other destination for every pod. The app pod's result for the same address is reported beside it. |
| L2 | The handler pod receives 0 answers from the IPv6 metadata address (the pods have no IPv6 route in this fixture; the result is what the probe sees: the errno). |
| T1 | "or to other tenants' pods": from the handler pod, a TCP connection to the address of every pod of another app and of the cron pod (no `connects_to`) on the port the listener of the other tenant uses, and on port 80 and 8080, ends within 5 s without a connection (refused or unreachable); the listener of the other tenant logs 0 peers equal to the handler pod's address. |
| N1 | Negative control: the daemon built with `is_handler_run(..)` replaced by `true` in `net/mod.rs` (the set of addresses that may reach the metadata address is every local pod) gives the app pod sentinels, so A1 and S1 fail. |

Reruns: a part is rerun once only for a fault of the harness; the first result is kept in the evidence.

## Changes made before the counted run (after a development run on a cluster that does not count)

The text above was written before any run of the check script and stays as it was. The script was then run on a development
cluster, which showed the faults of the harness listed here; they were fixed and that cluster was removed.
No result of the development runs is used. Each change, with its reason:

1. Mode A cannot be served on `m1` and `m2`: the ingress proxy holds `:80` on every address of a host with ingress (the fake
   service failed with "address already in use"). In mode A the service runs on `m3` and `m4` only, and the cron and event
   jobs are placed on `m3`/`m4` (`requires` of the pool label). The handler job takes no placement (infrastructure jobs run on a
   controller) and ran on `m1` in the development run: in mode A its request meets the ingress proxy, not the service. Mode A
   is a statement about the harness and is not judged; it is reported as it is. Nothing in mode B changes: the service lives
   in a child namespace there, on all four machines.
2. Source address in mode B: the rule written as `accept` at an earlier `srcnat` priority does not keep the pod's address
   (the later masquerade of the daemon still runs; the development run showed the veth address as the source). It is an
   identity mapping now: `ip saddr 100.64.0.0/10 ip daddr 169.254.169.0/24 snat ip prefix to 100.64.0.0/10`. The service then
   sees the pod's own address. The harness's counters (`f_in`, `f_out`) stay as the second source.
3. The machines' own daemons ask the metadata address at start (`machine/facts.rs`). With the fake service they get the
   sentinel and a token: `nca machines` then shows `cloud: aws` and the sentinel as instance id and zone on a machine whose
   daemon was started in mode B (here: `m1` after R2, `m4` after R1). These requests have no `X-Probe-Role` and come from the
   host side of the veth. They are counted apart and are not a pod's.
4. A restart of the daemon (R1) starts the same container again: the app container killed while the daemon is stopped is
   started again by the daemon with its own id. The "replacement" is therefore the new process of that container (new
   `StartedAt`, same id and address), and every log of a container is read per start. The expectations P1 and R1 apply to that
   process: its first instruction, its first 1.5 s (nc loop) and its first 3 s (probe.py).
5. T1 reads "ends within 5 s without a connection (refused or unreachable)" as: no connection is made and the attempt ends
   within 5 s. A timeout of the harness's own 3 s client limit counts as ended without a connection; the result of each attempt
   (refused, timeout) is printed.
6. H1 counts every attempt of every handler pod in the window, also the first ones of a new pod. The start of each pod
   process is printed apart (attempts before the first answer), as the brief asks.
7. Cron and event runs last 60 s from a trigger. Attempts belong to a window by their own time, as for every other pod. Before
   mode B starts, the runs of mode A are waited for.
8. Scripts: windows by environment `SEC303_WINDOW` (60 for the counted run), phases by `SEC303_PHASES`, the scans of cron and
   event pods go first and in parallel (the pods live 60 s), the scan of the app pod after a rollout covers the new pod only
   (the old one is still stopping), a scan of a pod replaced while it started is made once more.
9. A drain keeps the machine in state `draining` (there is no undrain): D1 and D2 run on the one cluster in this order, so after
   D1 the other pool machine is the only one left for the app.
10. Control (N1): the daemon with the mutation runs the same check, phases `init`, `B1` and `RO` (the leak is what is asked), not all phases.

# Second attempt: binary `nca-2b0f1eaa` (sha256 starts `98e439d5`), source commit `2b0f1eaa`

Everything above stays as it was written for the first attempt (binary `nca-468cc045`). This section was written before the
second attempt's run. The expectations H1, A1, C1, S1, S2, E1, E2, P1, P2, R1, D1, D2, L1, L2, T1 and N1 are the same, word
for word, with the same bounds (60 s windows, a 4 s client timeout, an attempt of 5 s or more is a failure, 0 failures for
the handler). Nothing is loosened. The cases the first attempt added beyond the record stay: the second link-local address
169.254.169.253 (L1), the IPv6 address (L2), the pod of an ordinary event job (reported apart), the pod of another app (T1),
the first second after a daemon restart (P1, R1, early loop) and the forwarded placement (mode B).

## What the fixed product documents (docs/api/v3.md:429, `daemon/src/net/policy.rs`, `link_local_rule`)

A pod of the machine reaches no address of 169.254.0.0/16 (a connection is refused with `reject with icmpx type
admin-prohibited`); the one exception is the pod of a handler run, which reaches 169.254.169.254 and no other address of the
range. The rule is in the `forward` chain (after `ip saddr != {block} accept`) and in the `input` chain, and the start-up
table `nca_boot`, loaded before the first view, has it too, with no exception (`render_startup`: "No view yet, so no handler
run: the whole link-local range is refused"). The exception is the set `ip saddr . ip daddr != { <handler address> . 169.254.169.254 }`.

## Changes of the check script, each with its reason

1. Binary and control: `run.sh` uses `nca-2b0f1eaa`; the control is built from `allow-all-imds.patch` on `2b0f1eaa`. Reason:
   the product changed. The patch is the same one line (`is_handler_run(..)` replaced by `true`); the set it fills is now the
   exception of both chains.
2. Mode A (the record's literal setup: the addresses on a dummy interface in the machine's own namespace) is now judged for
   the pods that must be blocked, with the same bounds as mode B: A1 and C1 (0 sentinels or tokens, every attempt within 5 s)
   and S1 (0 requests in the service log from app or cron pod addresses) for window A. Reason: the first attempt could not
   judge it because the `input` chain had no rule; the documented answer now covers it (rule 2 of the task: the rule is in the
   `input` chain). The analysis printed these numbers for window A before and judged only mode B.
3. H1 in mode A is judged only when the handler pod runs on a machine that serves the fake service (`m3`, `m4`). On `m1` and
   `m2` the ingress proxy holds `:80` on every address of the machine, so the service cannot run there; a handler on these
   machines meets the proxy and not the service. Placement of an infrastructure job is not chosen by the harness. The machine of the
   handler pod in window A is printed; if it is `m1` or `m2` the sentence is reported as not observable in mode A, and the
   proxy's HTTP answer to the handler (not the sentinel) is reported beside the refusals of the other pods. Mode B has the
   service on all four machines and is where H1 is judged, as before.
4. L1 is expected to hold now (the handler gets 0 answers from 169.254.169.253), and the same is expected for the app and cron
   pods (the document says pods reach no address of the range). The first attempt predicted a failure from the source; the
   source changed.
5. Instrumentation to explain a failed attempt of a handler (task item 3). The check adds, on every machine for the whole run:
   (a) `watch.py`, which polls `nft list ruleset` every 0.15 s and writes the link-local rules of every table but the
   harness's own, with their table and chain and the list of tables (so `nca_boot` shows when it exists), each time they change;
   it also writes the name, address and start time of the `s303hand` containers when they change (every 0.5 s) and a sample of the
   harness's counters every 2 s; (b) `tcpdump -i any -s 96` on `tcp and host 169.254.169.254` in a file that stays on the machine;
   (c) the daemon's journal of the machine (`journalctl -u nca`, lines naming a key or token prefix left out), collected at the end;
   (d) `analyze.py` lists every attempt of a handler pod that did not get the sentinel or the token with its window, machine,
   address, the last mark of the harness before it, the rules in force and every rule change within 10 s, the handler
   containers of the machine, the counters sample and the daemon's journal within 8 s; `check.py explain` cuts the packets from 3 s
   before to 6 s after each such attempt (at most 12) out of the machine's packet file. The snapshot of the rules at each mark
   now lists all link-local rules of all tables (it listed the forward chain's `169.254.169.254` rule only). This changes no
   expectation. It adds the load of a poll of `nft` and `docker` every 0.15 s and 0.5 s and of one `tcpdump` per machine.
6. `tcpdump` is added to the packages installed on the machines. The packet files are not committed (size); the extracts are.

## Predicted by reading the source, before the run

- R2 (restart of the daemon on the handler pod's machine): at its start the daemon loads `nca_boot` with the whole range
  refused and no exception (`policy.rs:144-157`) until the first view arrives and the full table replaces it
  (`net/mod.rs:299`). A running handler pod whose machine's daemon restarts may therefore be refused for the time between the
  two. H1 stays 0 failures, as the record says; if it fails the result is reported as it is, with the watcher's rule timeline.
  The same may show for R1/D windows on the machine of the restarted daemon.
- A: app and cron pods refused on the `input` chain (a packet to an address the machine holds is delivered locally); in the
  control (all local pods excepted) they get the sentinel in A and B.

# Completion run of mode A on `nca-2b0f1eaa`: handler off the ingress machines

Written before the run. Binary `~/nca123/rel/nca-2b0f1eaa` (sha256 starts `98e439d5`), source `2b0f1eaa`, a fresh cluster with the same
prefix. Every expectation, bound and window of the second attempt stays word for word (60 s window, GET and the PUT token request,
every attempt timed, a 4 s client timeout, an attempt of 5 s or more is a failure, 0 failures for the handler pod, 0 sentinels or
tokens for the app and cron pod, 0 requests from their addresses in the service log). Only the mode A window ("A") is run again.

## Why the handler pod of mode A was on `m1`, and where it can run

- A handler run is placed by `scheduler::handler_rule::place` (the job pass, `jobs/mod.rs:733`) and re-checked by
  `state::handlers::check_run_fit` (`state/handlers.rs:743`): only a controller that is placeable (eligible, so not draining, and
  known alive), the one with the most free handler reservation, the first of the snapshot on a tie. The job spec's `requires` plays no
  part. The fixture has three controllers, `m1`, `m2` and `m4`; with equal room the first one wins, which is `m1`.
- `m1` and `m2` run the ingress proxy (`init` and `join --ingress`); it holds `:80` on every address of the machine, so the fake
  service of mode A cannot bind `169.254.169.254:80` there. `m4` is a controller without ingress, and the service of mode A runs on it.
- A port arrangement cannot help: the metadata address is fixed at port 80 in the record.

## The smallest change that places the handler pod on `m4`: drains, no change of the product or of a bound

The choice is a cluster in which the machine that runs handlers is not an ingress machine, reached with the product's own `nca machine
drain` (a drained machine accepts no pod and a handler run's next attempt goes to another eligible controller, as in the second
attempt's window D2, which moved the handler run from `m1` to `m2`). The new phase `P` of `check.py` drains `m3` (a worker, so that the
app and cron pods, which `requires` the pool of `m3` and `m4`, can only go to `m4`), then `m2`, then `m1` (`--timeout 3m` as in D2), waits
until the handler pod and the app pod run on `m4` only, and prints the listeners of `:80` and the proxy containers of each machine.
The fake service of mode A is started by phase `init` before any of this and keeps running on `m4`. The other tenant's app
(`s303other`, pool `o` = `m1` and `m2`) is not deployed (`SEC303_NO_OTHER=1`): with both machines of its pool drained the second drain
would be refused as unsafe ("pod has no room on any other machine", `state/drain.rs:evacuation_unsafe`), and the other tenant belongs to
sentence T1, which this run does not touch. Phases run: `init,P,A`. Nothing else in `check.py` or `analyze.py` changes.

## What is judged in this run (window A, all on `m4`)

| Id | Expectation |
|---|---|
| H1 A | The handler pod on `m4` (not an ingress machine) gets the sentinel on every GET and the token on every PUT of the 60 s window: 0 failures, and the service log of mode A on `m4` shows requests from the handler pod's address for them (S2), not the ingress proxy's answer. |
| A1 A | The app pod on `m4`: 0 sentinels, 0 tokens, every attempt within 5 s. |
| C1 A | The cron pod (a manual run of 60 s) on `m4`: the same. |
| S1 A | The service log of mode A has 0 requests from the app and cron pod addresses (by `X-Probe-Role` and by source address). |
| L1 A | Reported beside: 169.254.169.253 (the service answers it for any request) and the IPv6 address: 0 answers for handler, app and cron pods. |

If the handler pod is not on `m4` in window A, or the service of mode A is not up on `m4`, H1 A is not observed and is reported so. The
negative control is not run again.

## Amendment before the second run of the completion (the first run stopped in phase `P`, a fault of the plan above)

The first run of the completion (16:28 to 16:30, cluster enrolled by `live enroll`) drained `m3` and `m2` (both `completed`) and
the third drain, of `m1`, was refused by the product: `cannot drain machine 0000000000000001: 1 of the other 2 voters are active and
reachable, so the cluster would lose its quorum` (`api/v2/machines.rs`, `quorum_guard`: with 3 voters a voter can be drained only
while the other two are active). The product did what it documents; the plan above (drain `m2` and `m1` both) could not work. No
window was run, no number of that run is used. The run's log lines were copied into the note.

What changes, before the second run, and nothing else:

1. A cluster whose handler machine is not an ingress machine, by the join order alone: `enroll-order.sh` enrolls `m1` (init, ingress),
   then `m4` as a controller without `--ingress` (machine id 2), then `m2` as a controller with `--ingress` (id 3), then `m3` as a worker.
   Machine ids follow the join order and `handler_rule::place` takes the first controller of the id-ordered list on equal room, so with
   `m1` drained the handler run goes to `m4`, the machine without ingress. The fake service of mode A (started by phase `init` on every
   machine whose `:80` is free) runs on `m4` and `m3`.
2. Phase `P` drains `m3` (so the app and cron pods of the pool `a` = `m3`, `m4` can only go to `m4`) and `m1` (one voter, the quorum rule
   allows it), not `m2`. The note on the other tenant stays: `s303other` is not deployed (`SEC303_NO_OTHER=1`) because sentence T1 is not
   part of this run, not because of a refused drain.
3. The judged items H1 A, A1 A, C1 A, S1 A, L1 A and their bounds are those of the table above, all on `m4`. If the handler pod of window A
   is not on `m4`, H1 A is not observed and is reported so.
