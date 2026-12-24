# SEC-020, the final round: what the check expects

Written and committed before the first run. Product under test: `release/1.2.5` at `982a4fc9` (F), built by
`record.yml` on a GitHub-hosted runner. Everything in [../EXPECTED.md](../EXPECTED.md) holds: the same fixture,
rules, snapshots, probes, counts (50 policy updates), bounds (20 s for the late drop, 95 percent of the
seconds probed) and control. This file says only what differs, and why.

## Two texts that do not agree on F, and the reading checked

**nca's own line in `DOCKER-USER`.**

- The committed check: "in `iptables-save` exactly the line `-A DOCKER-USER -i nca-wg -o nca0 -j ACCEPT`".
- `docs/api/v3.md` on F, "Listening ports": the rule "carries the comment `nca-overlay`; `nca` never moves or
  removes a rule without it, even one that says the same" (`daemon/src/net/mod.rs:1136-1139`, `:1177-1189`).

Reading: nca's line is exactly `-A DOCKER-USER -i nca-wg -o nca0 -m comment --comment nca-overlay -j ACCEPT`.
The same text without the comment is not nca's: added by nca it is unexplained and fails, and an operator's
one is a foreign rule. It is still one exact line.

The reading of `docs/testing/1.2.5/READINGS.md` for SEC-020 holds: the lines Docker writes for the network
nca creates (`nca0`) count as nca's.

## What changes for F and for the runner

| Change | Why |
|---|---|
| `fwsnap.py`: `nca_line` as above | F marks its rule |
| `run.py`, `same_line_probe.sh`: a pod's address is read from the label `nca.ip` (Docker's own address as the fallback) | F gives a pod its network itself; `docker inspect` shows none |
| `run.py`, `run.sh`, `same_line_probe.sh`: relative paths; the output directory is given | this directory is one deeper |
| `flush-ruleset.patch`: remade. `nft::nft("flush ruleset")` before the policy is applied, at the same place in `apply_policy` | F applies the policy through libnftables; the old patch does not apply |
| `runner.sh`: makes `/mnt/c`, stubs `~/nca127/bin/quiet` and `clusters`, installs `bc` and `wireguard-tools`, loads the legacy firewall modules, builds the control | a runner is not the laptop |

## The same-line probe

`same_line_probe.sh` as committed, whose header states what is expected of the record: the operator's rule
`-i nca-wg -o nca0 -j ACCEPT` without a comment "keeps its place and its handle through `nca join`, the
daemon's 15 s repair and `uninstall --purge`". Fixed for this run:

- A: 20 s after `nca join` the operator's accept is at position 1 with the handle it had before, the operator's
  other rule follows it, and nca's marked line stands behind both.
- B: with the operator's drop-all the pods are `blocked`; after the documented accept every one of the 25 tries
  is `open`, there is 1 such accept line, and it stays the first rule with its handle. The earlier run saw
  `blocked` again after 8.2 to 10.5 s.
- C: after `nca uninstall --purge` on m2 both operator accepts are there with their handles, and nca's marked
  line is gone.

## The install smoke on the runner

The record also asks for "install smoke on a GitHub-hosted Ubuntu runner". The first check on 1.2.5 left it
out (no workflow to dispatch). This run has a runner, so it is taken from the committed check of that sentence,
`docs/testing/1.2.2-backlog/helpers/SEC-020/smoke.py`, into `smoke/`:

- `sudo nca setup --name sec020 --advertise <ip>:7400` in place of `nca install` and `nca init`; the snapshot
  between the two is gone with them.
- `smoke/fwsnap.py` is `fwsnap.py` of this directory plus the block of the 1.2.2 module that only the smoke
  used. To that block are added, from the 1.2.5 definitions: the operator table also without `-s` and with rule
  handles, `ip6tables-save`, and the tables `nca_meter` and `netdev nca_ports` among nca's. None is looser.
- `GITHUB_ACTIONS` is emptied for the script, so that it prints no `::add-mask::` line with the key.
- The runner has one machine: `nca machine leave` is tried and its refusal reported, as the 1.2.2 check did.
- The runner is Ubuntu 26.04 (the 1.2.2 smoke ran on 24.04).

The smoke's control uses the same patched build and must fail on the operator's table.

## Not run

`nca machine leave` with an operator's same-text rule in the chain (it and the purge call one function,
`remove_docker_user_rule`, `daemon/src/net/mod.rs:1229`); a machine updated from 1.2.4, on which the daemon
marks the rule the older one left.
