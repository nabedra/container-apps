#!/bin/bash
# REC-013: one fault on the engine of this machine, run inside it. Usage: fault.sh restart|crash|stop|start
# Prints lines "KEY value". T_BEGIN is before anything is touched; T_ANSWER is the first moment `docker ps` exits 0
# after the fault (the engine answers again). `restart`, `crash` and `stop` also print what the engine listed just before.
kind=$1
show() { systemctl show docker -p MainPID -p NRestarts -p ActiveState -p SubState -p Result -p ExecMainStatus -p ExecMainCode -p ActiveEnterTimestamp | tr '\n' ' '; echo; }
answer() { until timeout 3 docker ps -q >/dev/null 2>&1; do sleep 0.05; done; echo "T_ANSWER $EPOCHREALTIME"; }
before() {
    echo "T_BEGIN $EPOCHREALTIME"
    echo "DOCKER_BEFORE $(show)"
    echo "PS_BEFORE_BEGIN"
    docker ps --format '{{.ID}} {{.Names}} {{.Label "nca.alloc"}} {{.Status}}'
    echo "PS_BEFORE_END"
    echo "POLICY $(docker inspect $(docker ps -q --filter label=nca.alloc) --format '{{.Name}}={{.HostConfig.RestartPolicy.Name}}' | tr '\n' ' ')"
}
case $kind in
restart)
    before
    t=$EPOCHREALTIME; systemctl restart docker; rc=$?
    echo "T_CMD $t $EPOCHREALTIME rc=$rc"
    answer
    echo "DOCKER_AFTER $(show)"
    ;;
crash)
    before
    pid=$(systemctl show docker -p MainPID --value)
    echo "KILL_PID $pid"
    t=$EPOCHREALTIME; kill -9 "$pid"; rc=$?
    echo "T_CMD $t $EPOCHREALTIME rc=$rc"
    sleep 0.3
    echo "DOCKER_AFTER_0.3S $(show)"
    answer
    echo "DOCKER_AFTER $(show)"
    ;;
stop)
    before
    t=$EPOCHREALTIME; systemctl stop docker.socket docker.service; rc=$?
    echo "T_CMD $t $EPOCHREALTIME rc=$rc"
    echo "IS_ACTIVE $(systemctl is-active docker.socket docker.service | tr '\n' ' ')"
    echo "ANSWERS $(timeout 3 docker ps -q >/dev/null 2>&1; echo $?)"
    ;;
start)
    t=$EPOCHREALTIME; systemctl start docker.socket docker.service; rc=$?
    echo "T_CMD $t $EPOCHREALTIME rc=$rc"
    answer
    echo "DOCKER_AFTER $(show)"
    ;;
esac
