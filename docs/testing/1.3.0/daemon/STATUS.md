# daemon 1.3.0 sandboxes

| ID | Name | Kind | Status | Note |
| --- | --- | --- | --- | --- |
| VBOX-001 | First command in a new machine | use-case | PARTIAL_PASS | [120 replies, p95 471 and 938 ms. HTTP 409 left the delayed fetch unverified.](evidence/sandboxes/VBOX-001.md) |
| VBOX-002 | A command outlives its caller | invariant | BLOCKED | [Worker ready, then sandbox creation returned HTTP 409 before either command or the control ran.](evidence/sandboxes/VBOX-002.md) |
| VBOX-003 | The next use wakes the same programs | liveness | FAIL | [Command, SSH and TCP preserved the server. Default and 30 s timers missed sleep deadlines. Wake p95 was 945 ms at 1 GiB and 1,091 ms at 4 GiB. HTTPS setup timed out.](evidence/sandboxes/VBOX-003.md) |
| VBOX-004 | Five agents start at the same point | use-case | BLOCKED | [The controller missed the 180 s readiness deadline. No source, copies or control ran.](evidence/sandboxes/VBOX-004.md) |
| VBOX-005 | Only granted destinations are reachable | invariant | PASS | [Manual review confirmed 24 expected replies, 57 denials and the app control. The helper misclassified 12 clean proxy closes.](evidence/sandboxes/VBOX-005.md) |
| VBOX-006 | A restricted secret stays outside the guest | invariant | PARTIAL_PASS | [Headers, trust, post-use search and control observed. Client log returned 404 after wake. Wake and fork searches remain open.](evidence/sandboxes/VBOX-006.md) |
| VBOX-007 | A team sees only its own work and stays within quota | invariant | PASS | [36 matching denial pairs and both admin reads. Each quota admitted one of three creates. Waiters ran within 4.317 s.](evidence/sandboxes/VBOX-007.md) |
| VBOX-008 | One replacement recovers the disk | liveness | PASS | [EC2 recovery in 7.115 s, live return and no-store control](evidence/sandboxes/VBOX-008.md) with a custom responder and controlled store. |
| VBOX-009 | A person can take over the agent’s screen | use-case | PARTIAL_PASS | [Screen events and isolation passed. The person reported success, then Chromium closed before Playwright could verify handback or the second PNG.](evidence/sandboxes/VBOX-009.md) |
| VBOX-010 | My own tools use the private connection | use-case | PARTIAL_PASS | [Linux disconnected in at most 0.834 s and denied reconnects. BusyBox marker, Windows, macOS and VS Code remain open.](evidence/sandboxes/VBOX-010.md) |
| VBOX-011 | An agent fixes an app through MCP alone | use-case | PASS | [MCP repaired both tests and served the private page. The bound session passed all five denials.](evidence/sandboxes/VBOX-011.md) |
| VBOX-012 | Files survive transfer and editing | use-case | FAIL | [Edits and 32 MiB transfers passed. CLI directory copy exited 1. Its fix compiled and awaits runtime verification.](evidence/sandboxes/VBOX-012.md) |
| VBOX-013 | An authorized setup runs once | use-case | PASS | [Two creates shared one setup. Script and digest changes reran it, failed setup retried and both restricted grants were denied.](evidence/sandboxes/VBOX-013.md) |
| VBOX-014 | A saved disk starts independent machines | use-case | PASS | [Three guests restored the file without the service and kept independent writes. Deleting the save blocked a fourth create.](evidence/sandboxes/VBOX-014.md) |
| VBOX-015 | A machine grows while it runs | use-case | PASS | [Growth and write confirmed in 2.053 s. All 60 replies arrived and disk shrink was refused.](evidence/sandboxes/VBOX-015.md) |
| VBOX-016 | A name keeps the machine until removal | liveness | PARTIAL_PASS | [Both expiries, explicit removals, oldest-disk recovery and day-31 controls passed. Automatic sleep was excluded.](evidence/sandboxes/VBOX-016.md) |
| VBOX-017 | Only capable machines take work | invariant | PASS | [Only the ready worker ran the guest. The CLI now shows the full KVM remedy.](evidence/sandboxes/VBOX-017.md) |
| VBOX-018 | A team can account for its sandbox usage | invariant | FAIL | [All 17 reservation intervals matched. A 10 MiB download counted 12,050,062 ingress bytes and the app upload did not finish.](evidence/sandboxes/VBOX-018.md) |
| VBOX-019 | A link shares only the requested service | use-case | PARTIAL_PASS | [Automatic HTTPS, renewal, privacy and forwarding passed. The owner upload lacked the full chain. Both attempts used.](evidence/sandboxes/VBOX-019.md) |
| VBOX-020 | A cluster link manages sandboxes without streams | use-case | FAIL | [The public API omitted all 49 sandbox events. Linked operations, leader change and both stream refusals passed. The catalog fix compiled.](evidence/sandboxes/VBOX-020.md) |
| VBOX-021 | Each guest is confined to its own resources | invariant | FAIL | [Both live engines used the same user ID.](evidence/sandboxes/VBOX-021.md) |
| VBOX-022 | The latest 1.2 cluster upgrades without interruption | invariant | FAIL | [Both updates preserved all 7,424 requests and 38 deploys. A ready worker failed the first guest start, leaving wake unverified.](evidence/sandboxes/VBOX-022.md) |
| VBOX-023 | Commands, shells and Python return their results | use-case | PASS | [Ordered output, background control, shell and Python state passed. Timeout prevented the final write.](evidence/sandboxes/VBOX-023.md) |
| VBOX-024 | Only verified runtime files start a sandbox | invariant | PASS | [Signed boots and both rejection controls passed. The owner accepted the measured 41.18 MB build.](evidence/sandboxes/VBOX-024.md) |
| VBOX-025 | The provider adds a capable machine and stores changed blocks | use-case | PASS | [All eight capacity cases passed. A fresh worker restored the exact checksum. Denied storage kept both disks local.](evidence/sandboxes/VBOX-025.md) |
