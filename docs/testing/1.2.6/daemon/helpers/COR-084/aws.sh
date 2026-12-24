#!/usr/bin/env bash
# COR-084 on a test machine: the 1.2.2 check on a cluster enrolled with `nca setup`, then its control.
# minutes: 60
# timed: yes
# build: control docs/testing/1.2.2-backlog/helpers/COR-084/control.patch
. docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
cluster nca-bl-cor084 172.31.252
docker pull -q python:3.13.5-slim-bookworm >/dev/null || exit 1
product=$NCA_BIN p=$RECORD_OUT/product c=$RECORD_OUT/control
untag() { docker images --format '{{.Repository}}:{{.Tag}}' | grep ':cor084$' | xargs -r docker image rm >/dev/null; }
untag
round "$p" "$product" live bash "$OLD/COR-084/run.sh" "$p"
lines "$p/analyze.log"
verdict "product: websocket and stream checks on 4 combinations" "$(has '^analyze exit 0$' "$p/uptime.txt")" "$(tail -n 1 "$p/analyze.log")"
untag
round "$c" "$NCA_BIN_control" live bash "$OLD/COR-084/run.sh" "$c" sse,chunked
as_control "$c"
python3 "$OLD/COR-084/analyze.py" "$c" --control >"$c/analyze-control.log" 2>&1
lines "$c/analyze-control.log"
late=$(grep -acE '^ok +.*sse first event after more than 50 s' "$c/analyze-control.log")
slow=$(grep -acE '^FAIL +.*sse 60 events each within 1 s' "$c/analyze-control.log")
[ "$late" = 4 ] && [ "$slow" = 4 ]
verdict "control: a buffering proxy fails the stream rule" "$?" "$late of 4 first events after 50 s, $slow of 4 stream checks failed"
finish
