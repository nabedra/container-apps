# RES-203, from the command input
sudo apparmor_parser -R /etc/apparmor.d/wg || true; export LIVE_PREFIX=nca-pp-t16 LIVE_SUBNET_PREFIX=172.31.123 LIVE_CLONE=t16 RES203_STAGES=mem; ln -s "$(cat ~/nca123/rel/CURRENT)" ~/nca123/rel/mut-RES-203; bash docs/testing/1.2.2-backlog/helpers/RES-203/run.sh mutant "$RECORD_OUT"
