# One EC2 machine for each check

`run.py` starts one machine with nested KVM, prepares it like the laptop, runs one command as `dev` in a
clone of a pushed commit, brings the output back and removes everything. Several calls run at the same time.
Push first. `$OWNER_ENV_DIR` is the folder with the shared AWS settings, whose files the runner reads itself. Then,
from the root of your clone in WSL:

```bash
h=docs/testing/1.3.0/daemon/helpers
python3 -I -B -u $h/shared-ec2/run.py "$OWNER_ENV_DIR" --record VBOX-012 \
    --commit HEAD --minutes 40 --out ~/nca130r/out/VBOX-012-1 --image vbox023-python:da3428a54 \
    --build $h/VBOX-005/build.sh -- \
    bash $h/VBOX-012/run.sh ../build ../proof ../stage vbox023-python:da3428a54
```

- **Paths there:** the clone is `~/repo`, the command starts in it, and `../build`, `../proof`, `../stage` lie next
  to it. Text files written to `$RECORD_OUT` come back too. One argument with shell syntax works: `-- 'a && b'`.
- **Programs:** `--build SCRIPT` builds on the machine and is the usual way: 1.5 minutes, against 4 to 5 on the busy
  laptop plus its queue. `--prebuilt DIR` sends `DIR/target/{debug,release}/*` instead, 12 seconds for two programs.
  `--file LOCAL=REMOTE` adds or replaces one file; `machine.txt` then lists it as changed.
- **More:** `--package nodejs`, `--type m8i.xlarge`, `--quiet` for timed checks (no upload while they run),
  `--public` (the internet reaches ports 80 and 443 of this machine, closed otherwise),
  `--spot` (AWS accepts it with nested virtualization; half the price, a quota of its own, but AWS may take it back).
- **Results in `--out`:** `output.txt`, `steps.txt` (times), `machine.txt` (versions and hashes), `setup.txt`,
  `journal.txt` (sandbox units), `dmesg.txt`, `files/`, `ec2.json` (cost and what was left). All of it is cleaned of
  keys, tokens and signed URLs on the machine. Read it before you commit it all the same.
- **Exit code:** 0 passed, 1 the command failed, 2 the machine or the build failed, so no attempt was made.
- **Also:** `run.py SETTINGS_ROOT share --image X` uploads ahead, `status` lists machines and money, `clean` removes
  shared uploads and forgotten results. Shared uploads go by themselves 48 hours after their last renewal.

**Time and cost.** The smoke test (`smoke.sh`, one guest, one command) took 3.0 minutes and $0.024 on an
m8i.2xlarge: 46 s of packages, 90 s of build, 19 s of check, the rest is start and end. Forty minutes cost $0.32.
An image is uploaded once at about 5 MB/s.

**Protections.** The caller, account and region are verified. The whole lifetime is reserved in the month's ledger
before the start, one start at a time. The machine ends itself by its own timer, also after a crash, and gets no
credential from the laptop. Every input is checked against the hash given at the start. A run touches only what
carries its own name.

**Limits.** One machine a call: VBOX-008 keeps its own script. On demand, 32 CPUs at once are proven, so a fifth
m8i.2xlarge may wait (`--wait`). `mkfs.xfs` is removed because the checks expect that; `--package xfsprogs` keeps it.
If the program here is killed with `kill -9`, the machine still ends, but its results stay in the bucket until `clean`
and the ledger counts the whole lifetime.
