#!/bin/sh
# COR-040 fixture process. GET /health answers 200 from READY_AFTER seconds after the start (404 before).
# On SIGTERM it exits TERM_DELAY seconds later; TERM_DELAY=ignore never exits on SIGTERM (only SIGKILL ends it).
# A job run sets RUN_FOR: the process just sleeps that many seconds and exits 0.
if [ -n "$RUN_FOR" ]; then sleep "$RUN_FOR"; exit 0; fi
READY_AFTER=${READY_AFTER:-0}
TERM_DELAY=${TERM_DELAY:-0}
mkdir -p /www
httpd -p 8080 -h /www
( sleep "$READY_AFTER"; echo ok > /www/health ) &
if [ "$TERM_DELAY" = ignore ]; then
    trap '' TERM
else
    # /bin/sleep forks: busybox's built-in sleep runs inside the shell and ends early when a background job exits (SIGCHLD)
    trap '/bin/sleep "$TERM_DELAY"; exit 0' TERM
fi
# a plain foreground loop: the trap runs within 0.2 s of the signal
while :; do sleep 0.2; done
