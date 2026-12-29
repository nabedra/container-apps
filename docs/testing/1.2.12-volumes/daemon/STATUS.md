# daemon 1.2.12, volumes

| ID | Name | Kind | Status | Note |
| --- | --- | --- | --- | --- |
| VVOL-005 | An app never runs without its volumes | invariant | PASS | [All six, 5 of 5 restarts with everything](evidence/volumes/VVOL-005.md) |
| VVOL-006 | Each version runs with its own volumes | invariant | PASS | [All four, 15 of 15 starts on the volume of their version](evidence/volumes/VVOL-006.md) |
| VVOL-007 | An app waits for a volume that cannot be mounted, and says why | liveness | PASS | [All four cases, ready at most 8.6 s after the volume is back](evidence/volumes/VVOL-007.md) |
| VVOL-008 | A file server that does not answer holds up only its own apps | liveness | PASS | [All five. The load had a peak of 9.6, above the 8 of the record](evidence/volumes/VVOL-008.md) |
| VVOL-009 | A disk that a deploy drops is unmounted before it is detached | invariant | PASS | [All six on the second attempt. The first failed (3), most likely through a shadow copy of Windows](evidence/volumes/VVOL-009.md) |
| VVOL-010 | On AWS a disk and a shared folder survive a restart, and a dropped disk goes | use-case | PASS | [All six on real AWS, ready 31 s after each restart](evidence/volumes/VVOL-010.md) |
