#!/bin/sh
# RES-012, runs inside a machine: for every `die` event of any container of the machine's Docker, print one
# line "INSPECT <epoch> <json>" with what `docker inspect` says right then (the container is exited until the
# daemon starts it again, so State.OOMKilled and State.ExitCode of that death are still there).
# Only chosen fields are printed: no environment, no secrets.
FORMAT='{"id":"{{.Id}}","name":"{{.Name}}","created":"{{.Created}}","restart_count":{{.RestartCount}},"state":{{json .State}},"memory":{{.HostConfig.Memory}},"memory_swap":{{.HostConfig.MemorySwap}},"memory_reservation":{{.HostConfig.MemoryReservation}},"oom_score_adj":{{.HostConfig.OomScoreAdj}},"oom_kill_disable":{{json .HostConfig.OomKillDisable}},"restart_policy":{{json .HostConfig.RestartPolicy}},"labels":{{json .Config.Labels}}}'
docker events --filter type=container --filter event=die --format '{{.ID}}' | while read -r id; do
    echo "INSPECT $(date +%s.%N) $(docker inspect "$id" --format "$FORMAT" 2>&1 | tr -d '\n')"
done
