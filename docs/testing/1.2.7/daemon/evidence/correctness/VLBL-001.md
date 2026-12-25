# VLBL-001 — Find apps by all their requested labels

**PASS — 2026-12-25, attempt 1 of 2.**

Candidate `07d784e209f3cc64f3cbe2e59a2235d2e5e4b44f`, nca 1.2.7
(dev build, `CARGO_PROFILE_DEV_DEBUG=0 cargo build --locked --offline --bin nca -j 6`).

- Daemon binary SHA-256 `7c2837e970da758822b37f78d11a0bf1bd6fbe8fb07da297eaac0adb82fab65d`.
- SDK wheel SHA-256 `90cddf7df51619fcfd0f40254d28a6289f8163117864f59de4270ddbad43dcbe`.
  Installed the packaged 1.2.7 wheel in a separate Python virtual environment with pip `--no-index`.
- One isolated Docker machine on WSL Ubuntu, `nca127-vlbl-m1` (172.31.218.11),
  with its own Docker engine and local registry (172.31.218.29:5000).

## Observed

The SDK created eight apps in one deployment at scale 0. IDs `a` through `h` represent A through H.
All eight individual SDK gets returned their supplied full label maps, including the absent
environment on G and the empty map on H, and all eight declared scales were 0. A's long value
was 255 Unicode characters (765 UTF-8 bytes); B differed in the last character. A's other values
were `a"b\c=d e` and the empty string. B's punctuation value had an additional exclamation mark
and B lacked the empty-value key.

The 12 cases each ran through the SDK list, direct daemon HTTPS with repeated query parameters
and the CLI JSON list with repeated label arguments. The expected IDs were derived from the
supplied maps. All three interfaces returned these results on every case.

| Filter | Observed IDs (all three) |
| --- | --- |
| Omitted | a b c d e f g h |
| Empty map | a b c d e f g h |
| account=acme | a b d e f g |
| All four grouping pairs | a b |
| environment=prod2 | f |
| account=acme, project=store, environment=missing | none |
| account=ACME | none |
| Exact long Unicode value | a |
| Proper Unicode prefix | none |
| Exact quoted/backslashed value | a |
| Altered punctuation value | none |
| Empty value | a |

All 36 result sets had zero duplicates and exact full label maps for every returned declaration,
including labels outside the requested filters. The negative control applied the deliberately
wrong any-pair expectation (a through g) to the all-four result (a, b). The same comparison
rejected it on the SDK, HTTP and CLI results (three controls, three rejections).

Every pass criterion was observed and the check returned exit code 0.

## Repeat

Run from the repository clone on WSL after building the candidate binary and SDK wheel.

```bash
bash docs/testing/1.2.7/daemon/helpers/VLBL-001/run.sh \
  /path/to/nca /path/to/nabedra_container_apps-1.2.7-py3-none-any.whl
```

[Check](../../helpers/VLBL-001/check.py) · [Raw output, attempt 1](assets/VLBL-001/attempt-1.log).
