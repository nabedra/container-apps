# SEC-020 on 1.2.5: what the check expects

Written and committed before any run. Product under test: `release/1.2.5` at `5b6b96b6`, release binary
`~/nca127/rel/nca-125-5b6b96b6` (`nca 1.2.5`). The record is read as its row reads in
`docs/testing/daemon/rubrics/security.csv` on that commit.

## Fixture

- 3 bare machine containers of the shared fixture (`helpers/shared/cluster.sh machines 3`): Debian, systemd,
  its own Docker, the images, the binary, nothing else of NCA. Prefix `nca-o8`, subnet `172.31.169`. The
  fixture starts a test website too; this record has no link and does not use it.
- "Another machine" for the 9999 probe: the fixture's client container `.30` (no `nca`).
- `nca setup` on m1 (no option), `nca join` on m2 (controller) and m3 (worker), by the fixture's
  `cluster.sh setup` and `cluster.sh join`.

## Rules made before setup, on each machine

- A listener on `0.0.0.0:9999/tcp` (`systemd-socket-activate`).
- The operator's table `inet operfw`, 5 rules: established accept, `lo` accept, `tcp dport 9999 drop`,
  `udp dport 1900 drop` (input); `ip daddr 192.0.2.99 drop` (output).
- 3 rules in the INPUT chain of `iptables-legacy`.
- In Docker's `DOCKER-USER` chain, two operator rules in front of Docker's `-j RETURN`: a marker rule without a
  target, and `-i nca-wg -o nca0 -p tcp --dport 8081 -j DROP`.
- Control of the probe: before the 9999 drop is added, the probe must connect to all 3 machines.
- Control of the churn rule: on m1, without `nca`, a container and a network are started, stopped and removed;
  every `iptables-save` line they add must match the churn pattern, and the text must be the first one afterwards.

## Snapshots

S0 baseline; S1a after `nca setup` returns; S1b with `inet nca` in force on m1; S2 after the join of m2; S3
after the join of m3; S4 with 3 machines active and nca's policy in force on all; after each of 50 policy
updates; S5 after them; S5b after the late operator drop is removed; S6 after `nca machine leave` on m3; S7
after `nca uninstall` on m3 and m1; S8 after `nca setup` without options on m1 again; S9 after
`nca uninstall` on m1 and `nca uninstall --purge` on m2. Every snapshot covers all 3 machines and is compared
with S0 of the same machine.

## Definitions of "equal" (`fwsnap.py`)

- **nca's own**: nft tables of family `inet` or `netdev` named `nca` or `nca_...`; in `iptables-save` exactly
  the line `-A DOCKER-USER -i nca-wg -o nca0 -j ACCEPT`.
- **Operator table**: `nft list table inet operfw`, with and without `-s`, and with `-a` (rule handles), each
  byte-identical to S0. The handles show that the table was not removed and written again.
- **Legacy**: `iptables-legacy-save`, byte-identical after comment lines (dates) are dropped and the chain
  counters are set to `[0:0]`.
- **The runtime's chains**: `iptables-save` (nf_tables), same two normalisations, nca's line taken out, and
  Docker's own churn taken out of both texts (lines that name `br-<hex>`, `nca0`, a `veth`, or a container
  address; a `DOCKER-USER` line is never churn): byte-identical; every S0 line still there in the same order;
  every added line nca's or churn, anything else fails. Reading: the lines the container runtime writes for the
  network and containers that `nca` creates are counted as nca's lines, not as a change of rules it does not
  own. The text with only nca's one line taken out is compared too and reported, not judged.
- **DOCKER-USER**: without nca's line the chain equals S0, in order; at most one nca line, after every operator
  line and before `-j RETURN`; the handles of the operator's two rules are those of S0.
- **The rest of the ruleset**: tables, chains, hooks, priorities, policies and evaluation order of every table
  that is not nca's, equal. `ip6tables` (both variants), normalised as above: equal. The listener is up.

## Probes

- 9999/tcp: one attempt a second from the client to every machine from the baseline to the end. No attempt is
  `open`; each is `timeout` or `refused` (the operator's rule is a drop, so `timeout` is expected, and "refused
  throughout" is read as "never let in"); at least 95 percent of the seconds have an attempt.
- Pod to pod (the path on which nca adds an accept): app `pp`, 2 pods on 2 machines, listening on 8080, 8081,
  8082. No attempt to 8081 ever opens; until the leave every attempt to 8081 is `timeout` and every attempt to
  8080 is `open`; after the leave a short check on fresh pods gives the same.
- Late operator drop (the method of 1.2.2): while the cluster runs, the operator adds a drop of 8082 behind
  nca's line. nca's line is behind it, and the port is blocked and stays blocked, within 20 s (the API contract
  says about 15 s). The port opens before the rule and again after its removal. The seconds are reported.

## Policy updates

50 deployments of 5 apps and `pp`, each toggling one `connects_to` edge. Each must change nca's table on at
least one machine, and after each the comparisons above hold on all machines.

## After leave and purge

m3 after the leave and m2 after `uninstall --purge` hold no nca table and no nca line. What a plain
`uninstall` leaves of nca's own is reported, not judged.

## Negative control

The same build plus `flush-ruleset.patch` (`nft flush ruleset` before the policy is applied), on a fresh
cluster, same script up to S4, then `pp` for 30 s and one more snapshot. It must fail the operator-table check.

## Not run

The record also asks for an install smoke on a GitHub-hosted Ubuntu runner and its Actions run URL. This task
gives no workflow to dispatch, and `.github/` is left alone on 1.2.5 by the owner's decision. That sentence
will be reported as not observed.
