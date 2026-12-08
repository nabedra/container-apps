# Attempt 3 limitation and non-product diagnosis

The campaign stopped before worker removal when its retired-identity helper
reported `sqlite3.OperationalError` while opening the closed, mode-0600
checkpoint through a read-only bind mount. The helper did not record the
exception message; no authorization decision was observed.

A separate synthetic local-file reproduction copied a WAL-mode SQLite
database using SQLite backup. The checkpoint retained WAL header bytes `[2,
2]`; `mode=ro` on a read-only directory produced `OperationalError: attempt to
write a readonly database`, while `mode=ro&immutable=1` successfully read that
closed checkpoint. This reproduces the error class and a plausible mechanism,
but it does not prove the unrecorded attempt-3 error message. The helper now
uses `immutable=1` only for the closed checkpoint, never for a live database.
No additional SEC-048 product campaign was run.
The [exact helper used in attempt 3](tls-probe-used.py) is preserved here;
the helper in the reusable fixture contains the later diagnostic fix.
The subsequent [synthetic WAL/TLS preflight](tls-wal-fix-preflight.json)
loaded a retired identity from a WAL-mode checkpoint, received HTTP 200 with
current trust, and rejected the old root at TLS. It exercised the helper only,
not an NCA restore or retired production credential.
