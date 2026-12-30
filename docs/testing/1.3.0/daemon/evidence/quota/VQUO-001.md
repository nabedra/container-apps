# VQUO-001 of 1.2.3 on 1.3.0

**PARTIAL_PASS** on 2026-12-29 in [one GitHub run](https://github.com/nabedra/container-apps/actions/runs/52622056244).
The three Docker machines met the [record's](../../../../1.2.3/daemon/rubrics/quota.csv)
first two steps and refused a wake at a zero-pod quota. All three in-process
tests and the negative control stopped during cluster setup. No check was repeated.

The [runner](assets/VQUO-001/environment.txt) built commit
`6874b8db85051bc8dfa53e30c527b93401ffa08b` with `cargo build --release --locked`
on Ubuntu 24.04.5. All [three machines](assets/VQUO-001/machines.json) ran
`nca 1.3.0` with SHA-256 `e644d3a5a2843a56895f81e8cd07e8131aeaf546efcad6982de49207f01a40c6`.
Each had 2 CPUs and 3 GiB. One controller served ingress and two workers joined.
The host instance ID was removed from the machine list.

## What ran on Docker

The [original SDK driver](../../../../1.2.3/daemon/helpers/live-repeats/vquo001.py)
used Python 3.11 from the local fixture registry. All [six comparisons](assets/VQUO-001/results.json) passed.

- [At 4 cores](assets/VQUO-001/step1.json), `account=a` had limits of 8 GiB
  and 10 pods. The app requested six pods, each reserving 0.5 core with a
  maximum of 1. After 40 seconds at four running, all four were ready and there
  were exactly four placements. Both pending pods said `account=a holds 4 of its quota of 4 cores and this pod needs 1`.
  The quota reported four pods, 4.0 maximum cores and 2.0 reserved cores held.
- [At 6 cores](assets/VQUO-001/step2.json), both placement events occurred
  during the 2 ms quota call, 1 ms before its reply. Within 2 ms of the reply,
  six pods were running, four ready and zero pending. This met the 30 s bound.
  The quota reported six pods and 6.0 maximum cores held.
- The [live transcript](assets/VQUO-001/transcript.txt) also records a request
  through ingress because the in-process proxy reports only a wake result.
  The `account=z` app with `Autoscale(min=0)` became ready, then slept. With
  `pods=0`, HTTP returned 503 and `app is at its quota`. Eight seconds later
  there was still only the initial placement, with zero running or desired pods.

## First unmet step and negative control

The [in-process fixture](../../../../../../daemon/tests/v3_quota.rs#L69)
waits for three voters and injects sizes for three controllers and three
workers (16, 16 and 8 cores). The [three tests](assets/VQUO-001/integration.txt)
each timed out after 60 s waiting for `node 0 shows its size`. This is the first
size check. It requires the controller's capacity and allocatable CPU, memory
and disk to be zero. The logs contain neither a machine response nor a request
error, so they cannot explain why the check timed out. The fixture never
confirmed the 40-core cluster or reached a quota assertion.

The [control](assets/VQUO-001/control.txt) built from a disposable copy with
the [original patch](../../../../1.2.3/daemon/helpers/VQUO-001/count-reserved-cpu.patch)
counting reserved CPU also timed out at node 0. Its [exit 101](assets/VQUO-001/result.txt)
does not establish the required six running pods at a four-core limit.
The [binary hashes](assets/VQUO-001/environment.txt) distinguish both builds.

The in-process steps remain open, including the rollout, 60 s hold after
lowering the quota, scale-up, job, wake, wildcard and unlabelled apps, leader
change and billing permissions. The next diagnostic is to capture node 0's
machine response or request error during the size check before judging those
steps or the control.

## Dispatch

The [saved command](../../helpers/VQUO-001/run.sh) ran on workflow commit
`7ab6aec8a601c20e392878900278a414b8cfb5d9`. See [timings](assets/VQUO-001/timings.txt).

```powershell
$command = (Get-Content -Raw docs/testing/1.3.0/daemon/helpers/VQUO-001/run.sh).Replace("`r","")
gh workflow run record.yml --repo nabedra/container-apps --ref check/130-perf001-ubuntu24 -f record=VQUO-001 -f ref=6874b8db85051bc8dfa53e30c527b93401ffa08b -f "command=$command"
```
