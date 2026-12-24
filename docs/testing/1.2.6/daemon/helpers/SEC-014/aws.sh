#!/usr/bin/env bash
# minutes: 45
# SEC-014: the 1.2.2 check and its control on the four-machine fixture, enrolled with `nca setup`.
# Python goes through wrap.py, which changes one thing and only where the product has no proxy (1.2.6).
. docs/testing/1.2.6/daemon/helpers/shared-older/env.sh
export LIVE_PREFIX=nca-bl-sec014 LIVE_SUBNET_PREFIX=172.31.240 LIVE_CLONE=t13 PY=$HELPERS/SEC-014/py
chmod +x "$HELPERS/SEC-014/py" "$HELPERS/shared-older/live"
ln -sfn "$HELPERS/shared-older/live" "$HOME/nca123/bin/live"
docker pull -q python:3.11-alpine >/dev/null
OLD=docs/testing/1.2.2-backlog/helpers/SEC-014
KEEP=1 timeout 1500 bash "$OLD/run.sh" product "$OUT/product" </dev/null
echo "the check on the product exited $?"
REUSE=1 timeout 700 bash "$OLD/run.sh" control "$OUT/control" </dev/null
control=$?
echo "the check with the control rule exited $control"
python3 -B "$HELPERS/SEC-014/judge.py" "$OUT" "$control"
