# TSBOX-001 · every sentence observed, both SDKs agree

On 2026-12-30 the whole record ran at `80b112e71` on one EC2 machine, with the
default image that ships Matplotlib's font list. The check compared 507 values
between the TypeScript and the Python SDK. None differed. The status table
holds the verdict.

[Package and exports](assets/TSBOX-001/package.txt) ·
[Live run and hashes](assets/TSBOX-001/run.txt) ·
[Slow guest](assets/TSBOX-001/image.txt) ·
[Fixture and commands](../../helpers/TSBOX-001/README.md)

## What was observed

- **Package.** The packed SDK (SHA-256 `8b06d829…`) installed from the npm
  registry into an empty project. The plan's snippet passed strict TypeScript
  5.9.3 and ran on Node 22.22.1. Both SDKs got exit 0 and the same output.
- **Names and exports.** The box, its screen, the command and both collections
  have the same operations and properties in both SDKs. The TypeScript cluster has only `sandboxes`,
  `endpoint`, `clusterId`, `closed` and `close`. The filter for app, job,
  machine and deploy names found none there, and did find them in the Python
  cluster, which offers them.
- **Defaults.** Without options both got 2 CPUs, 4 GiB RAM, 20 GiB disk, open
  internet, no connected app and a 10 minute sleep timer. Generated names are
  removed after 1 day, given names never.
- **Create.** Labels, setup, environment, files, `internet`, `connects_to` and both timers
  were stored alike by the controller. Setup ran once for both. IDs and times
  equal v3. Lists follow the label.
- **Commands.** Exit 9 kept stdout and stderr apart and the order first, second,
  third. A 2 second timeout gave exit 124 with the output so far. Stream offsets
  ran 0, 6, 11. New clients went on from byte 6, wrote input and stopped the
  command with exit 137.
- **Shell and Python.** The shell kept its folder, variable and function. The
  first Python cell was silent in both. The next one reused its import and data,
  returned 42 and one PNG of 19,293 bytes, identical in both. `1/0` gave the
  same traceback, and the state was still there after it. For the exit 9 command
  and the four Python cells each SDK also read the other's command by its ID, with the same result.
- **Files, browser, screen.** All 256 byte values, an edit, a folder upload,
  its listing and download matched. Both browsers showed the page. The
  screenshots were identical (15,926 bytes), and each page saw one click, one
  Enter, three wheel steps and the typed text.
- **Links and forwarding.** Forwards, private and public links served the page.
  A private link answered 303 first and set a cookie.
- **Copies and states.** Forks kept the running server and left the parent
  unchanged. Snapshots, their lists and restore matched. So did resize to 3 CPUs,
  5 GiB and 21 GiB, sleep and removal. With the saved memory of another
  CPU model both started from disk, and `restarted_at` was set and equal to v3.
- **Errors.** No eligible machine, a quota that is too small and a URL without a
  domain gave the same reason in both. The last one is HTTP 400.
- **Another team's key.** Get, run and use of a saved snapshot gave
  `NotFoundError`, HTTP 404 and `not_found` in both SDKs, with the same message.
  The forbidden file and the requested sandboxes did not appear.

**The comparison can fail.** Two different Python cells made it name exactly
stdout, stderr and value. Then one field at a time was changed in a real
result, and one was left out. It named each of them and nothing else.

## The failure of 2026-12-29

At `17e90bdf9` the first Python cell differed. The log had lost the name of the
field, so the cause of that run is not proven.
[Its output](assets/TSBOX-001/run-2026-12-29.txt) shows the rest matched, except
what the failure left out: state reuse, the sum, the chart and the traceback.

The likely cause is Matplotlib. It lists all fonts on its first import and
prints a notice if that takes more than 5 seconds. The image now ships the list.
The changed image booted here for the first time. Two fresh guests, each held to 10% of
a CPU, made the same first import:

| Guest | Import | stderr | next |
| --- | --- | --- | --- |
| as shipped | 17.2 s | empty | 0 |
| list removed | 24.7 s | `Matplotlib is building the font cache; this may take a moment.` | 63 |

## Not covered

- **Whole numbers above 2^53** in a Python `value` are exact in Python and lose
  precision in TypeScript, whose numbers can't hold them. This was read in the
  code. It is a difference of the two languages. The record asks for equivalent
  fixtures, so the check has no such value.
- The apps run on a double and the test network has no internet. So for
  `internet` and `connects_to` the stored options were compared, not the traffic.
- `copied_at` stayed empty in both, because this cluster has no copy store.
- The image is a local build (`d961e270645a`), not a published one.

## Runs

Two attempts of the three in this round, both passed. The
[first](assets/TSBOX-001/run-attempt-1.txt) compared 441 values with helpers
`feabf3352`. It never saw a filled `restarted_at` or compared the stored
options, so the second, with helpers `4ef03e576`, added both and ran everything
again. Two dry runs before them reached no assertion of the record.

Machine: m8i.2xlarge with nested KVM (Intel Xeon 6975P-C), Linux 7.0.0-1021-aws,
systemd 259, Docker 29.1.3. The test driver has SHA-256 `c0ca166f…` and `nca`
`7ae4ace3…`. Release trust, the certificate authority and the DNS zone are
temporary and local. The fixture adds a tiny project in `/app` for the snippet.
