# VRLT-011 — PASS

2026-12-26. Product/check commit `6b36135c43d5fa6605352c75dc7ca46412ec4ac3` (product tree from `c4f731583`). Binary SHA-256 `f1f48ab06ec97b6d1875b0c966ada6ae8ceac64b0c750485e4279fe7ef0523eb`.

[GitHub runner 51957214702](https://github.com/nabedra/container-apps/actions/runs/51957214702) completed successfully. Four isolated Debian systemd/Docker machines on an Ubuntu runner; three initial controllers and a fourth machine for the invitation reuse control and separate legacy setup. Check elapsed 32 s. The first run [51955714536](https://github.com/nabedra/container-apps/actions/runs/51955714536) stopped at concurrent reading and replacing of the Docker registry configuration before any product command. Attempt two buffered that fixture operation, used a pinned workload digest and completed every observation. Both attempts are spent.

| Pass criterion | Observation |
| --- | --- |
| Visible CLI option and repeatable names | `nca setup --help` contained `--api-name`, omitted `--admin-san`. Two DNS names on the fresh setup, verified using the cluster CA in live TLS handshakes. |
| Three controllers and controller-local name | Three voters. Both `api-one.test` and `api-two.test` appeared on all three certificates. `api-local.test` appeared only on controller 2 and a TLS connection using it succeeded there. Both joins used single-use invitations on stdin; controller 3 used the legacy spelling. |
| Repeat setup and hidden legacy alias | Plain `nca setup` returned 0 and kept the cluster ID. The installer dispatch with a recorded ID returned that ID, with zero new setup calls and one write through the stub Secrets Manager boundary. Intentional setup of the separate fourth machine using two legacy options produced certificates verifying both names. The original three-voter cluster kept its ID. |
| Compatible `admin_sans` field | The local init and join CLI serialization at `daemon/src/cli/setup.rs` still uses `admin_sans`. Both initial and legacy setup produced the same `cluster_config.admin_sans` list in the actual persisted state. |
| DNS, listeners and application TLS | The hashes of `/etc/resolv.conf` and `/etc/hosts` stayed identical on all three controllers. Controller 1's `*:80`, `*:443` and `0.0.0.0:7400` listeners stayed identical. The presented, separately trusted application-domain certificate had the same SHA-256 before and after the other controllers joined with API names. |
| Private setup output and invitations | Secret-bearing CLI replies captured in memory or private temporary files. Exported observations contained only names, counts, return codes and comparisons. The four NCA journals contained 84, 20, 20 and 73 lines, respectively, and the scan found none of the generated credentials, invitations or their secret components; no raw setup reply was retained. The runner artifact scan succeeded. |
| Mismatched TLS name refused | Verified TLS connection to controller 1 with controller 2's local-only name failed with hostname mismatch (OpenSSL verification code 62). |
| Reused invitation refused | A second enrolment with the first single-use invitation returned exit 1 and the fourth machine remained uninitialised. |
| Different recorded ID refused | Actual installer dispatch against the live first controller rejected the different ID, kept the original ID, and made zero new setup calls. The installer test used redirected local files and a stub Secrets Manager boundary, with actual CLI requests against the live cluster. |

Raw allowlisted results: [observations.json](assets/VRLT-011/observations.json), [binary.sha256](assets/VRLT-011/binary.sha256), [timings.txt](assets/VRLT-011/timings.txt).

## Rerun

```sh
gh workflow run record.yml -f ref=6b36135c43d5fa6605352c75dc7ca46412ec4ac3 -f record=VRLT-011 -f 'command=bash docs/testing/1.2.9/daemon/helpers/VRLT-011/run.sh "$(cat "$HOME/nca123/rel/CURRENT")" "$RECORD_OUT"'
```

This records the reproducible command. Both attempts for the frozen record have already been spent.
