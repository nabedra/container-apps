#!/usr/bin/env bash
# minutes: 60
# SEC-001: the steps of the 1.2.2 check in one go, enrolled by enroll.sh, and then its comparison of the
# listeners with docs/api/v3.md. run.sh, check.py and inv.py (the expected listeners of 1.2.6, and the
# control socket) are beside this file; the other parts are those of 1.2.2.
. docs/testing/1.2.6/daemon/helpers/shared-older/env.sh
export LIVE_PREFIX=nca-bl-sec001 LIVE_SUBNET_PREFIX=172.31.242 LIVE_CLONE=t10 PY=python3
export LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX
chmod +x "$HELPERS/shared-older/live"
ln -sfn "$HELPERS/shared-older/live" "$HOME/nca123/bin/live"
OLD=docs/testing/1.2.2-backlog/helpers/SEC-001
RUN=$OUT/states
step() { timeout 1200 bash "$HELPERS/SEC-001/run.sh" "$RUN" "$@" </dev/null; }
step up
bash "$HELPERS/SEC-001/enroll.sh" "$RUN" </dev/null 2>&1 | tail -n 5
for s in "chk enrolled" workload daemons machine remove control; do
    # shellcheck disable=SC2086
    step $s
done
python3 -B "$OLD/table.py" "$RUN" fixture enrolled workload daemons machine removed >"$OUT/listeners.txt"
python3 -B "$OLD/against_docs.py" docs/api/v3.md "$OUT/listeners.txt" >"$OUT/against-docs.txt" 2>&1
docs=$?
tail -n 25 "$OUT/against-docs.txt"
step down
python3 -B "$HELPERS/SEC-001/judge.py" "$OUT" "$docs"
