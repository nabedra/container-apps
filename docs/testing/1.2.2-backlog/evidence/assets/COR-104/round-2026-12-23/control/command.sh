# COR-104, from the command input
sudo apparmor_parser -R /etc/apparmor.d/wg; export LIVE_PREFIX=nca-pp-t13 LIVE_SUBNET_PREFIX=172.31.119 LIVE_CLONE=t13; bash docs/testing/1.2.2-backlog/helpers/COR-104/control.sh "$RECORD_OUT"
