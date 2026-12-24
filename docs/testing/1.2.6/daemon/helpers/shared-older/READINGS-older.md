# Older records on 1.2.6: how the checks fill in the readings

The readings are in `docs/testing/1.2.6/READINGS.md`, "Older records". No row is reworded. Run a check with
`scripts/aws/check run <ID>`: its exit code is the result, one line per sentence.

| Record | What the check does on 1.2.6 |
|---|---|
| REC-019 | Restarts, kills, or stops with its state removed the serving `nca-ingress@N`; reboots; cuts port 7400; deletes `table.json`; moves the control socket aside for 8 s. The control sends the table only on a change and has to fail "comes back empty". The row's "fails (a)" can't be observed, so the best verdict is PARTIAL_PASS and the script exits 1 |
| SEC-001 | Inventories as before, with 80 and 443/tcp held by `systemd` and `nca`; the control socket is asked as root, as nobody and as one more user |
| SEC-014 | Puts its own listener on 127.0.0.1:2019, so that the control still can fail |
| PERF-001 | Counts the binary and the copy the ingress runs (`/usr/local/libexec/nca`), configuration, state, the ingress's state directory and growth of Docker's images |
| PERF-018 | Runs `caddy:2.11.3` alone as the comparison |
| PERF-019 | Judged as written; also prints the first answer without the 10 s hold, which changes no verdict |
| VZERO-001 | The `nca` daemon of the ingress machine is stopped, the ingress process goes on |
| VZERO-002 | Unchanged |
| VFAST-005 | Unchanged. It runs on the 4-CPU machine: on 8 CPUs the 1.2.4 control answered within the bound (p95 282 ms) |
| VSET-001 | (3) hides `nft` in place of `wg` |
| VUPD-001 to 005 | Each runs twice, from 1.2.5 (`5deee38c`) to the product and from the product to a build that calls itself 1.2.7. `vupd.py` makes a copy of the 1.2.4 scripts with only the releases changed |

`check/older-b-a-*` branches hold 1.2.5 with one patch each, the variants of the old release the VUPD records
need.

The fixtures install the binary with mode 755, as nca's own installer does.
