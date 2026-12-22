# VUPD-001 check

`EXPECTED.md` holds the expectations, fixed before the first run. `run.sh` drives the shared
fixture (`../shared`) and records; `analyze.py` computes the results; `join_old.sh` is the old
daemon that tries to join; `control.patch` is the control (no one-at-a-time wait).

From a WSL script run with `bash -l`, in a clone with `../shared` and with the releases of
`../shared/README.md` under `~/nca127/rel/upd`:

```bash
H=docs/testing/1.2.4/daemon/helpers/VUPD-001
FIX_REF=12af2d56 bash docs/testing/1.2.4/daemon/helpers/shared/releases.sh \
    build $HOME/nca127/rel/t-u1/A-control A $H/control.patch
bash $H/run.sh main && python3 -I $H/analyze.py .run/out-main
bash $H/run.sh control && python3 -I $H/analyze.py .run/out-control
```

`run.sh` uses Docker prefix `nca-u1` and subnet `172.31.201`; set `FIX_PREFIX` and `FIX_SUBNET` for
others. It removes the cluster at the end; raw files stay in `.run/out-<mode>`.
