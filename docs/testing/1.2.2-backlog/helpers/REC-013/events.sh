#!/bin/bash
# REC-013: container events of the engine, re-attached after every outage; each attach replays the last 120 s,
# so a line can come twice (the analysis drops duplicates by time, id and action).
# Line: <timeNano>|<action>|<container id>|<nca.alloc label>|<exit code or empty>|<container name>
while :; do
    docker events --since $(( $(date +%s) - 120 )) --filter type=container \
        --format '{{.TimeNano}}|{{.Action}}|{{.ID}}|{{index .Actor.Attributes "nca.alloc"}}|{{index .Actor.Attributes "exitCode"}}|{{index .Actor.Attributes "name"}}' 2>/dev/null
    sleep 0.2
done
