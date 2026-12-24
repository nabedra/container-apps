# Older records on 1.2.6: what each check counts, and the readings still to fix

No row is reworded. Each entry gives the row's text, what 1.2.6 has in its place (`plans/1.2.6`,
`reports/design-a.md`, `design-c.md`) and a candidate observation. The orchestrator fixes each reading
before the counted run. Run a check with `scripts/aws/check run <ID>`: its exit code is the result, one
line per sentence.

## REC-019

Row: "the ingress proxy container ... is restarted, killed, removed, or comes back empty after a host
reboot, or a post of its configuration fails, the machine posts the full route configuration again".
1.2.6: no container. `nca-ingress@N.service` (`Restart=on-failure`) behind `nca-ingress-80.socket` and
`-443.socket`; the daemon sends the table over the control socket; `table.json` in the state directory.

| Row | Candidate on 1.2.6 | Where to fill in |
|---|---|---|
| (a) restart | `systemctl restart` of the serving `nca-ingress@N` | `run_fault` in `check.py` (1.2.6 copy) |
| (b) kill | `kill -9` of its main process | same |
| (c) force-remove | `systemctl stop` of the instance, its `table.json` and `certificates/` removed | same |
| (d) reboot | unchanged | |
| comes back empty | `table.json` deleted, then restart | same |
| a post fails | the control socket refuses for 8 s | same; needs the built product |
| admin endpoint lists the full configuration | `table.json` holds both route hosts, and both routes answer | sampler in `check.py` |
| control: posts only when routes change fails (a) | a daemon that sends the table only on a change. It cannot fail (a): the ingress reads `table.json` at start. It can fail "comes back empty" | a new patch beside `post-only-on-change-125.patch` |

Already on 1.2.5 the control does not fail (a) (0 of 6 route checks; it fails b1 and e1): Caddy starts with
`--resume`. The row's control sentence cannot be observed on either version.

The cut "(a) while cut off from the other voters" is the cut of the voters' traffic (port 7400), as in the
1.2.2 rerun. The old full cut also cuts the pods of the other machines.

## SEC-001

Row: "Ingress machines can also expose 80/tcp, 443/tcp and 443/udp according to configured routes" and
"The ingress proxy's admin endpoint listens on 127.0.0.1:2019".
1.2.6: 80 and 443/tcp are held by `systemd` (socket units) and the `nca ingress` process; no 443/udp; nothing
on 2019, 2053 or 2054; control sockets are Unix sockets under `/run/nca-ingress`.
Candidate: 443/udp "can" be exposed, so its absence holds. The admin endpoint sentence cannot hold as
written; candidate: nothing listens on 2019, and the control socket is reachable by root and the ingress
user only. Fill in: the `caddy`, `coredns`, 2054 rows of `inv.py` `expected` (owners `systemd` and `nca`),
`stage_caddy` (journal of `nca-ingress@*`), and "Listening ports" of `docs/api/v3.md`.

## SEC-014

Row: "including the ingress proxy's admin endpoint at 127.0.0.1:2019"; control "enabling `route_localnet`
... with a NAT rule to port 2019 must fail the check". On 1.2.6 nothing listens there, so the control cannot
fail as written. Candidate, built into `SEC-014/wrap.py` and on only when the product has `nca-ingress`
units: the check puts its own listener on 127.0.0.1:2019, and compares the hash of `table.json`.

## PERF-001

1. Row: "the disk ... adds (binary, state, ingress proxy image)". 1.2.6 has no image. Candidate: binary,
   `/etc/nca`, `/var/lib/nca`, the ingress's state directory and any image-store growth (`aws.sh` does this).
2. Row: "the host tools the daemon calls (systemd, iproute2, nftables, kmod)". 1.2.5 also needs
   `wireguard-tools` (`wg`); the plan of 1.2.6 drops it. No reading needed: the check removes the package and
   `nca setup` must succeed. Expected FAIL on 1.2.5.
3. Row: "GitHub-hosted ubuntu-24.04 runner". The test machine is AWS with Ubuntu 26.04. Printed as INFO.

## PERF-018

Row: "Against the same ingress proxy image run alone on that machine". 1.2.6 has no image. Cannot hold as
written. Candidate, built into `run.py`: `caddy:2.11.3` alone with the same two addresses (the proxy that
1.2.5 ran, and VING-004's comparator). The other choice is `nca ingress` run alone with a hand-written table.

## PERF-019

Row, absolute bound: the first response of the new digest within 16 s median, "plus the 10 s healthy hold
that precedes traffic to each new pod". Row, comparison: "both medians are at most 1.5 times those of k3s".
k3s sends traffic to a new pod as soon as it is ready (`minReadySeconds` 10 delays only the rollout), so the
two cannot both hold while NCA holds a new pod for 10 s: 10.34 s against 2.95 s on 1.2.5 (3.51 times). The
absolute bounds and the ratio of the last old response hold. Candidate: compare the first response after
taking the 10 s hold from NCA's time (0.34 s against 2.95 s). The check judges the row as written.

## VFAST-005

No wording changes. On the 8-CPU timed machine the control (1.2.4) answered within the bound (p95 282 ms), so
`aws.sh` uses the usual 4-CPU machine, where it does not (p95 1172 ms).

## VZERO-001

Row: "the wake listener gets no call, and the route is served while the ingress daemon is stopped";
"the ingress daemon logs no wake call for them". 1.2.6 has no wake listener (the ingress asks over the
control socket). Candidate: "ingress daemon" is the `nca` daemon of the ingress machine, `nca-ingress`
keeps running; a wake call is the daemon's `wake call` log line. The check does exactly this already; it
needs the built 1.2.6 to keep that log line.

## VZERO-002

No wording changes. The last sentence is the product's test `silent_ingress_machine`, which reads a fake
Caddy admin API today; 1.2.6 must keep a test of that name that prints "zero pods ... later".

## VSET-001

Row (3): "`nca setup` with the `wg` program missing ... exit nonzero with a message that names the cause".
1.2.6 has no use for `wg`, so this cannot hold. Candidate: `nca setup` with `nft` missing (a program the
daemon still calls) exits nonzero, names it, and leaves nothing. `aws.sh` records this as an EXTRA step.
`control.patch` and `fx hide m3 wg` of the 1.2.5 `run.sh` may need a 1.2.6 copy.

## VUPD-001 to 005, when the releases under test are 1.2.5 and 1.2.6

The names 1.2.5 (A) and 1.2.6 (B) in the checks stay right. What changes, in 1.2.6 copies of the `aws.sh`
files (nothing under 1.2.4 is edited):

1. `shared/final/aws.sh` pins the daemon tree of `982a4fc9` and writes `REF=982a4fc9`: both must go.
   `VUPD-001/final/run.sh` greps that REF; `VUPD-002/final/releases.sh` and `VUPD-005/final/build.sh`
   export `FIX_REF=982a4fc9`.
2. Build `a`: the real 1.2.5, `# build: a 361a196e`, with no `A.patch`: `own_key` already puts the test
   machine's key into the binary. Build `b`: the product itself. `B.patch` (a version bump) no longer applies.
3. Variants of A (`control.patch`, `interval60`, `noperiodic60`, `noguard`, `inplace`, `A-faults`): a
   `build:` line takes a commit or patches, not both. Each needs a pushed branch, 361a196e plus the patch.
4. Variants of B (`b60`) and `C.patch` (to become 1.2.6 -> 1.2.7) apply to the 1.2.6 commit and must be made
   again if they no longer apply.
5. The update from 1.2.5 replaces Caddy and CoreDNS by `nca ingress`. The route loads already go to port 80,
   so they observe it. `analyze.py` of VUPD-001 lists ingress containers without judging them; after the
   update there are none, and the port should then be held by `nca-ingress`.
