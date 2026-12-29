# VBOX-020 · FAIL

**The public API omitted every sandbox event.** On 2026-12-29 a complete
`GET /v3/events` listing returned HTTP 200 and seven events, zero for
sandboxes. The same controller's committed log held 49 sandbox events.
Their IDs, states, labels, machines and sizes matched the observed
transitions. The tested event catalog omitted the `sandbox.*` types.
We read “Compare lifecycle events to actual transitions” as requiring
events visible to an API client because the record covers the Sandbox API.
The next check is to compare the public event page to the transitions
after a catalog correction. This run used no retry.

Commit `584a1c5ca` adds all 22 sandbox event types to the public catalog,
aligns Python filters and requires 1.3.0 support before subscribing to
sandbox events. The daemon and Python module compiled. Live delivery
remains unverified under the owner's instruction to skip repeat tests.

[Output and hashes](assets/VBOX-020/run.txt) ·
[Fixture and commands](../../helpers/VBOX-020/README.md)

- All 19 method and path combinations in the build plan ran directly.
  The admin link handled the 18 non-streaming operations. The two
  fixtures agreed on creation, reads, disk growth from 2 to 3 GiB, save,
  snapshot listing and deletion, fork, sleep and removal. Both returned
  the private address for the requested host and port. Binary files and
  tar folders round-tripped. Both listed the running command, accepted
  input, returned `got-sample` from byte 6 and stopped the command.
- The 1- and 40-character names worked. Both paths rejected `Bad_Name`
  and 41 characters with 400 and a duplicate with 409. All six responses
  left the resource listing unchanged. Matching and absent label filters
  returned two and zero resources respectively on both paths.
- A 1 TiB request returned 202 pending for lack of room. Setup exiting
  19 returned 409 and a failed resource with a setup reason. Both main
  guests went from starting to running on machine 1 and then asleep.
  Leadership moved from 1 to 2. Both complete records, including
  `suite=twins`, persisted. After removal both reads gave 404. Recreating
  `a` through the link changed `sb_000000000003` to `sb_000000000009`.
- Both linked stream requests returned 400. Direct TCP returned 101 and
  echoed the test message. Direct follow returned 200 and `ready` while
  the command was alive.

Commit `3f8b8ff85787523ce76bb2a4649291ba9be63197`, three voting
controllers on WSL x86_64 Linux 6.18.58.1, systemd 259, Docker 29.1.3
and one guest host with 16 GiB XFS. The starting load was 2.34.
Each running guest had one CPU and 1 GiB RAM. The app runtime and ingress
used integration doubles. In the output, the first unlabeled SHA-256 is
the driver, `host` is its running copy with the fixture trust root and
`-` is the guest from the staged tools disk.
