# Local v3 fixture

Run these commands from the repository root in Linux or WSL with Docker. The helper uses the cached machine image built by [the live fixture Dockerfile](../../../../../../scripts/live/Dockerfile.machine) and cached BusyBox, CoreDNS, Caddy, Python and Registry images. Provide a Linux candidate binary with `NCA_BIN` if it is outside `$HOME/.cache/nca120-cargo/debug/nca`.

```bash
helper=docs/testing/1.2.0/daemon/helpers/shared/live.sh
bash "$helper" prepare && bash "$helper" enroll
bash "$helper" cli m1 cluster status
bash "$helper" client m2 python3 - < docs/testing/1.2.0/daemon/helpers/shared/v3_smoke.py
```

By default the cluster prefix is `nca-v3check` and the bridge is `172.31.238.0/24`. The three controllers are `m1`, `m2`, and `m4`, at subnet suffixes `.11`, `.12`, and `.14`. The worker `m3` is at `.13`. The client helper loads the SDK from the repository and supplies the cluster endpoint, local fixture image and the fixture admin key. The key stays in `$LIVE_WORK/api_key`, where `LIVE_WORK` defaults to `/tmp/$LIVE_PREFIX`. The same directory holds the binary SHA-256 and fixture log.

Use distinct values of `LIVE_PREFIX` and `LIVE_SUBNET_PREFIX` for concurrent tests that write shared state. Run `bash "$helper" clean` with that prefix to remove its machines, volumes, network and key. For candidate changes with a compatible database schema, `NCA_BIN=/path/to/nca bash "$helper" replace-binary` installs the binary and restarts the fixture machines one at a time. Clean, prepare and enroll with the new candidate for tests that require fresh state.
