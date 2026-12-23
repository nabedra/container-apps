# COR-069, from the command input
sudo apparmor_parser -R /etc/apparmor.d/wg; export LIVE_PREFIX=nca-pp-t6 LIVE_SUBNET_PREFIX=172.31.115 LIVE_CLONE=t6; bash docs/testing/1.2.2-backlog/helpers/COR-069/run.sh product "$RECORD_OUT"
