# RES-203, from the command input
sudo apparmor_parser -R /etc/apparmor.d/wg || true; export LIVE_PREFIX=nca-pp-t16 LIVE_SUBNET_PREFIX=172.31.123 LIVE_CLONE=t16 RES203_STAGES=cpu; bash docs/testing/1.2.2-backlog/helpers/RES-203/run.sh product "$RECORD_OUT"
