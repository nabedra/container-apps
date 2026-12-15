#!/bin/bash
# REC-013: runs inside the machine, one cycle per second on the wall-clock grid. One block per cycle:
#   S <start epoch> <end epoch> <rc of docker ps -a> <main pid of nca.service>
#   C <id> <nca.alloc> <state> <nca.generation>      one per container (every state), only when rc is 0
#   H <nca.alloc> <http code>                        one per running container that has a line in /root/targets
#                                                    ("alloc address port path"), a curl with a 1 s limit
#   E
# A cycle whose docker ps -a exits non-zero is not a sample (the engine is down, or answers too late).
FMT='{{.ID}} {{.Label "nca.alloc"}} {{.State}} {{.Label "nca.generation"}}'
while :; do
    t0=$EPOCHREALTIME
    out=$(timeout 4 docker ps -a --filter label=nca.alloc --format "$FMT" 2>&1); rc=$?
    pid=$(systemctl show nca -p MainPID --value)
    echo "S $t0 $EPOCHREALTIME $rc $pid"
    if [ $rc = 0 ]; then
        if [ -n "$out" ]; then
            printf '%s\n' "$out" | sed 's/^/C /'
            printf '%s\n' "$out" | awk '$3=="running"{print $2}' | while read -r alloc; do
                line=$(awk -v a="$alloc" '$1==a{print; exit}' /root/targets 2>/dev/null)
                [ -n "$line" ] || continue
                set -- $line
                code=$(curl -s -m 1 -o /dev/null -w '%{http_code}' "http://$2:$3$4")
                echo "H $alloc $code"
            done
        fi
    fi
    echo E
    now=${EPOCHREALTIME/./}
    next=$(( (now / 1000000 + 1) * 1000000 ))
    d=$(( next - now ))
    sleep "$(printf '%d.%06d' $((d / 1000000)) $((d % 1000000)))"
done
