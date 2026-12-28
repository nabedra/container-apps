#!/bin/sh
# Runs inside a machine and prints, for each container of a pod, from the time $1 (seconds since 1970) on:
#   E <ns> <action> <container> <app/pod/slot> <generation> <image> <exit code>     what Docker did with it
#   L <container> <line>                                                          what the app wrote
fields='{{.TimeNano}} {{.Action}} {{.Actor.ID}} {{index .Actor.Attributes "nca.alloc"}}'
fields="$fields"' {{index .Actor.Attributes "nca.generation"}} {{.Actor.Attributes.image}} {{with .Actor.Attributes.exitCode}}{{.}}{{else}}-{{end}}'
docker events --since "$1" --filter type=container --filter label=nca.alloc --format "$fields" |
    while read -r t action id rest; do
        case $action in
        start | die | kill | stop | oom) ;;
        *) continue ;;
        esac
        printf 'E %s %s %s %s\n' "$t" "$action" "$id" "$rest"
        [ "$action" = start ] || continue
        # From this start on: an earlier run's lines were printed when it ran.
        docker logs -f --since "${t%?????????}.${t#??????????}" "$id" 2>&1 |
            while IFS= read -r line; do printf 'L %s %s\n' "$id" "$line"; done &
    done
