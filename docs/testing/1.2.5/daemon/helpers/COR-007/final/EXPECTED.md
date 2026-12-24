# COR-007 on the commit that ships: what is observed, fixed before the first dispatch

The final round's run of the committed check, on a GitHub-hosted runner. Row:
`docs/testing/daemon/rubrics/correctness.csv`, COR-007, as it reads at `982a4fc9` (F). Product: the release
build the `record` workflow makes of this branch, whose `daemon/` and `sdk/` are those of F (the run prints
the difference). The shipping binary's SHA-256 is
`93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`; the run says whether it built the same bytes.

The sentences S0 to S14, their definitions and bounds are those of [../EXPECTED.md](../EXPECTED.md) and
[../runner/EXPECTED.md](../runner/EXPECTED.md), word for word. Nothing is loosened. Two halves in one job, as
before: the runner half (the runner is the host) and the live half (`../check.py`, **unchanged**, machine 1 of
the live cluster as a machine container). The control is the runner half with `control.patch`, in its own job:
S2, S7, S6, S13 and S13n must be observed false.

## Where two texts cannot both hold

| Sentence | The record | The reading (`docs/testing/1.2.5/READINGS.md`) | What the check does |
|---|---|---|---|
| "Setup contacts no other machine" | those words | "No other machine of a cluster. Docker fetching the two ingress images, on a host that does not hold them, is not counted" (made after the earlier runner result) | S13 is computed as fixed before (the engine counted) and printed. **S13r**, beside it, applies the reading; COR-007 is read by S13r, as READINGS.md holds. |
| "`cluster.apps.deploy(app)`" | those words | "The SDK's call is `cluster.deploy(app)`" | S12 says whether the words exist; S10 and S11 use `cluster.deploy`. |

**S13r** is observed true when the tracer is shown alive as for S13 and, in the same window: no process of nca
sends to another machine; no ARP request out of the default interface asks for another than the router; every
send or connect of the Docker engine to another machine is a TCP connect to port 443; and every image Docker
reports pulled after the marker (the check's own client image left out; a pull begun in the window may end
after it) is one of `caddy:2.11.3` and `coredns/coredns:1.13.1`, at least one if the engine connected anywhere.
No other machine of a cluster exists. A connect cannot be tied to one pull by itself: S13r ties them by time.

## What changes against the committed check, and why

1. `run.sh`: the product commit it compares with is F; it says whether the binary is the shipping one.
2. `send.bt`: processes named `nca-runc` are tagged as nca's, like `nca`. F runs pods through that script of
   its own; untagged, its sends would fall under "others", which S13 does not count. A tightening.
3. `check.py`: a copy of `../runner/check.py` with S13r added, and two time stamps so that the delay between
   "ready" and the check's one `GET /` is known. No sentence's rule is changed.
4. Added beside the record, after the checks, in no sentence: the two observations below.

## Observations beside the pass criteria (no true or false)

- **503 after ready.** The earlier check's one `GET /` shortly after the pod was ready answered `503` in 4 of
  4 deploys. That `GET` is made again and its status and delay reported. Also `probe.py`, after each half's
  check: 3 apps (`probe1` to `probe3`, 1 core at most), one after the other; the pods are read every 20 ms,
  and from the moment one is ready a `GET /` goes out every 50 ms for 2 s. Every status and its time after
  "ready seen" is kept; reported: how many were not `200`, and how long after ready the last of them was sent.
- **The context saved by `sudo nca setup`.** On the runner, after the check: `HOME`, `XDG_CONFIG_HOME` and
  `SUDO_USER` under `sudo`, the owner and mode of `contexts.json` and its directory, and what `nca context
  list` and `nca apps` answer the user without `sudo`.
