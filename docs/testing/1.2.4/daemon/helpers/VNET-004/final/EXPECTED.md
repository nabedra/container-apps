# VNET-004 on the commit that ships: what is expected, fixed before the run

`release/1.2.5` at `982a4fc9` (F). `../EXPECTED.md` holds as written: every expectation, bound, count and
reading of it, with `982a4fc9` where it says `3f963154` as the product. This file lists what changes. It was
committed before the first dispatch and does not change after a run has been seen.

## Readings

| Texts | Reading checked |
|---|---|
| `../EXPECTED.md`: the product is `3f963154`. Final-round brief: the commit that ships | Product and release B are built from F |
| `../EXPECTED.md`: a pod's "address lies in mK's pod block". F gives a pod its network itself and `docker inspect` shows no address for it. Task: read it "from the label `nca.ip` or from `nca`" | The label `nca.ip` where the container has it; where it has not (pods made by 1.2.4, pods of the control build), Docker's own answer as before. Each pod's line says which, with its runtime and network mode |
| Record: "a pod reaches pods on the other two". It does not say on which network the pod is | As the record words it. Which network F's pods are on is recorded, not judged |
| Sentence (4): pods "on two machines" | The pods are made on 1.2.4, as on a user's machine that updates; a container keeps the network it was made with (`docs/api/v3.md`) |
| `../EXPECTED.md` says nothing of the firewall's `FORWARD` policy. `FINAL-NOTES.md`: machines start with `ACCEPT`, which hides a gap; "a check about connections between machines sets it to `DROP`" | `DROP` on every machine of all three clusters: before `nca setup` in the product and control clusters; in the update cluster after the fixture has formed it on 1.2.4 and before the apps are deployed. Stricter than before |
| `FINAL-NOTES.md`: an app that answers traffic needs `max_cpu` 1. The committed check gives `reserved_cpu=0.05` and no `max_cpu`, which the SDK makes 0.05 | The app is unchanged. Each pod's `cpu.max` and throttling counts are recorded |
| Record: the control is "the build before the key was passed through stdin" | `8a44782f`, unpatched, as before. It is a commit, not a patch, so nothing has to be remade for F |

## Other changes of the script (`run.sh` here is a copy of `../run.sh`)

- Paths: one directory deeper; `search.py`, `compare.py`, `exec.bt`, `keys.bt` and `Dockerfile.tracer` are used
  from the directory above, unchanged.
- The control's daemon-log count now searches `overlay update failed`, the message the old build writes, beside
  `overlay repair failed` and `overlay session check failed`. The earlier run searched only the last two and
  printed `0 lines` although the journals held the failures. The same count is printed for the product. It
  is information, not part of a sentence.
- Added records, no judgement: whether the binary the workflow built equals the shipping binary
  (`93c5ef2e...`); a time beside every pair attempt; the iptables and nftables rules of each machine; the
  pods' containers before the update.

## Runs

As before: part `form` (sentences 1, 3, 5 and the control) and part `update` (sentences 4 and 5), each once.
Sentence (2) is left out.
