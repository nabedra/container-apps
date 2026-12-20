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
| L1 | "A handler pod's access does not extend to other addresses of the link-local range": the handler pod gets 0 answers from 169.254.169.253. Predicted by the source to FAIL, because `ip daddr != <pod cidr> accept` (`net/policy.rs:328`) passes every other destination for every pod. The app pod's result for the same address is reported beside it. |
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
