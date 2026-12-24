#!/bin/sh
# Runs inside one machine of the cluster and prints, for every container that has VERSION in its
# environment (a pod of the check's app):
#   E <ns> <action> <id> <version> <mode>     Docker's own events (start, die, kill, stop, restart)
#   L <id> <line>                             what the pod writes, followed from each of its starts
# The clock is the test machine's: machines that are containers share it with the load.
dir=/run/nca-check
mkdir -p "$dir"
docker events --filter type=container --format '{{.TimeNano}} {{.ID}} {{.Action}}' |
    while read -r t id action; do
        case $action in
        start | die | kill | stop | restart) ;;
        *) continue ;;
        esac
        if [ ! -f "$dir/$id" ]; then
            docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$id" 2>/dev/null |
                sed -n -e 's/^VERSION=/V /p' -e 's/^MODE=/M /p' | sort -r >"$dir/$id"
        fi
        version=$(sed -n 's/^V //p' "$dir/$id")
        [ -n "$version" ] || continue
        printf 'E %s %s %s %s %s\n' "$t" "$action" "$id" "$version" "$(sed -n 's/^M //p' "$dir/$id")"
        if [ "$action" = start ]; then
            # From this start on: an earlier run's lines were printed when it ran.
            docker logs -f --since "${t%?????????}.${t#??????????}" "$id" 2>&1 |
                while IFS= read -r line; do printf 'L %s %s\n' "$id" "$line"; done &
        fi
    done
