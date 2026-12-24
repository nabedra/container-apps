# COR-104, from the command input
sudo apparmor_parser -R /etc/apparmor.d/wg; export LIVE_PREFIX=nca-pp-t13 LIVE_SUBNET_PREFIX=172.31.119 LIVE_CLONE=t13; ~/nca123/bin/live prepare && ~/nca123/bin/live enroll; bash docs/testing/1.2.2-backlog/helpers/COR-104/run.sh "$RECORD_OUT"
