# FT-011, from docs/testing/1.2.2-backlog/evidence/FT-011.md
export LIVE_PREFIX=nca-bl-ft011 LIVE_SUBNET_PREFIX=172.31.248 LIVE_CLONE=t11
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
bash docs/testing/1.2.2-backlog/helpers/FT-011/run.sh live "$RECORD_OUT"
