# daemon 1.2.12, volumes

| ID | Name | Kind | Status | Note |
| --- | --- | --- | --- | --- |
| VVOL-005 | An app never runs without its volumes | invariant | PENDING | Not run yet |
| VVOL-006 | Each version runs with its own volumes | invariant | PENDING | Not run yet |
| VVOL-007 | An app waits for a volume that cannot be mounted, and says why | liveness | PENDING | Not run yet |
| VVOL-008 | A file server that does not answer holds up only its own apps | liveness | PENDING | Not run yet |
| VVOL-009 | A disk that a deploy drops is unmounted before it is detached | invariant | PENDING | Not run yet |
| VVOL-010 | On AWS a disk and a shared folder survive a restart, and a dropped disk goes | use-case | PASS | [All six on real AWS, ready 31 s after each restart](evidence/volumes/VVOL-010.md) |
