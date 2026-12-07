#!/usr/bin/env bash
# provision N machines (default 5) with nca installed; no enrolment. usage: prov.sh "m1 m2 m3 m4 m5"
source "$HOME/wt/bbt-gap-live/.agent/env.sh"
HERE=$REPO/scripts/live; ROOT=$REPO; WORK=$REPO/.agent/live-work; mkdir -p $WORK; LOG=$WORK/live.log; : > $LOG
source $HERE/lib.sh
set +e +u
MACHINES=(${1:-m1 m2 m3 m4 m5})
build_machine_image || { echo build failed; tail $LOG; exit 1; }
pull_and_save_images || { echo pull failed; tail $LOG; exit 1; }
start_machines || { echo start failed; tail $LOG; exit 1; }
prepare_machines || { echo prepare failed; tail $LOG; exit 1; }
for m in "${MACHINES[@]}"; do
  mx $m nca install >>$LOG 2>&1 || echo "install fail $m"
  wait_until 60 "socket $m" mx $m test -S /run/nca/nca.sock || echo "no socket $m"
done
echo provisioned "${MACHINES[@]}"
