# daemon 1.3.0 sandboxes

| ID | Name | Kind | Status | Note |
| --- | --- | --- | --- | --- |
| VBOX-001 | First command in a new machine | use-case | PASS | [All 120 first commands answered: p95 443 ms one after another and 855 ms for 20 at once. The delayed image took 2.790 s.](evidence/sandboxes/VBOX-001.md) |
| VBOX-002 | A command outlives its caller | invariant | PASS | [3,240 bytes and exit 17 came back without gap or repeat after a killed client, a new leader and a signed update.](evidence/sandboxes/VBOX-002.md) |
| VBOX-003 | The next use wakes the same programs | liveness | PASS | [Default sleep after 603.0 s. Every group of 50 uses caused one wake. Wake p95 was 453 ms at 1 GiB and 461 ms at 4 GiB.](evidence/sandboxes/VBOX-003.md) |
| VBOX-004 | Five agents start at the same point | use-case | BLOCKED | [The controller missed the 180 s readiness deadline. No source, copies or control ran.](evidence/sandboxes/VBOX-004.md) |
| VBOX-005 | Only granted destinations are reachable | invariant | PASS | [Manual review confirmed 24 expected replies, 57 denials and the app control. The helper misclassified 12 clean proxy closes.](evidence/sandboxes/VBOX-005.md) |
| VBOX-006 | A restricted secret stays outside the guest | invariant | PASS | [The client program went on after the wake and in the fork, and no search found the secret in either.](evidence/sandboxes/VBOX-006.md) |
| VBOX-007 | A team sees only its own work and stays within quota | invariant | PASS | [36 matching denial pairs and both admin reads. Each quota admitted one of three creates. Waiters ran within 4.317 s.](evidence/sandboxes/VBOX-007.md) |
| VBOX-008 | One replacement recovers the disk | liveness | PASS | [EC2 recovery in 7.115 s, live return and no-store control](evidence/sandboxes/VBOX-008.md) with a custom responder and controlled store. |
| VBOX-009 | A person can take over the agent’s screen | use-case | PARTIAL_PASS | [Program, page, screen and isolation held after the handback, which a program did. A person still has to click.](evidence/sandboxes/VBOX-009.md) |
| VBOX-010 | My own tools use the private connection | use-case | PASS | [All 39 steps passed on Linux, macOS and Windows. The slowest connection closed 1.047 s after its key ended.](evidence/sandboxes/VBOX-010.md) |
| VBOX-011 | An agent fixes an app through MCP alone | use-case | PASS | [MCP repaired both tests and served the private page. The bound session passed all five denials.](evidence/sandboxes/VBOX-011.md) |
| VBOX-012 | Files survive transfer and editing | use-case | PASS | [The CLI copied a directory with its tracked files and without the ignored ones. The other sentences stand from 2026-12-29.](evidence/sandboxes/VBOX-012.md) |
| VBOX-013 | An authorized setup runs once | use-case | PASS | [Two creates shared one setup. Script and digest changes reran it, failed setup retried and both restricted grants were denied.](evidence/sandboxes/VBOX-013.md) |
| VBOX-014 | A saved disk starts independent machines | use-case | PASS | [Three guests restored the file without the service and kept independent writes. Deleting the save blocked a fourth create.](evidence/sandboxes/VBOX-014.md) |
| VBOX-015 | A machine grows while it runs | use-case | PASS | [Growth and write confirmed in 2.053 s. All 60 replies arrived and disk shrink was refused.](evidence/sandboxes/VBOX-015.md) |
| VBOX-016 | A name keeps the machine until removal | liveness | PASS | [A sandbox with sleep_after=1h slept 2.9 s after a real hour. Both removals, disk pressure, the return from the store and day 31 held.](evidence/sandboxes/VBOX-016.md) |
| VBOX-017 | Only capable machines take work | invariant | PASS | [Only the ready worker ran the guest. The CLI now shows the full KVM remedy.](evidence/sandboxes/VBOX-017.md) |
| VBOX-018 | A team can account for its sandbox usage | invariant | PASS | [All three transfers finished with matching counters. All 14 signed windows matched the events to the millisecond.](evidence/sandboxes/VBOX-018.md) |
| VBOX-019 | A link shares only the requested service | use-case | PASS | [A private link worked on the owner's wildcard while the DNS challenge could not be looked up, with no certificate order.](evidence/sandboxes/VBOX-019.md) |
| VBOX-020 | A cluster link manages sandboxes without streams | use-case | PASS | [The public API showed exactly the 49 transitions the check caused, also through the cluster link and after a leader change.](evidence/sandboxes/VBOX-020.md) |
| VBOX-021 | Each guest is confined to its own resources | invariant | PASS | [Each engine had its own user, device nodes and limits. 60 of 60 probes answered beside 60 s of pressure.](evidence/sandboxes/VBOX-021.md) |
| VBOX-022 | The latest 1.2 cluster upgrades without interruption | invariant | PASS | [The published 1.2.12 updated itself to 1.3.0 in 41.5 s and then again. All 5,120 requests and 27 deploys succeeded and both guests kept their programs.](evidence/sandboxes/VBOX-022.md) |
| VBOX-023 | Commands, shells and Python return their results | use-case | PASS | [Ordered output, background control, shell and Python state passed. Timeout prevented the final write.](evidence/sandboxes/VBOX-023.md) |
| VBOX-024 | Only verified runtime files start a sandbox | invariant | PASS | [Signed boots and both rejection controls passed. The owner accepted the measured 41.18 MB build.](evidence/sandboxes/VBOX-024.md) |
| VBOX-025 | The provider adds a capable machine and stores changed blocks | use-case | PASS | [All eight capacity cases passed. A fresh worker restored the exact checksum. Denied storage kept both disks local.](evidence/sandboxes/VBOX-025.md) |
