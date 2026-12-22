#!/usr/bin/env bash
# Runs inside one machine of the test cluster. Prints `key=value` lines.
#
#   in_machine.sh snap PREFIX        the installed binary, the running daemon, the update's files
#   in_machine.sh sampler            forever: one line per change of the installed path (inode, size)
#   in_machine.sh wait-download      wait until the download has 8 MB, print which file holds it
#   in_machine.sh kill-download      the same, then kill -9 the daemon (scenario a and the control)
#   in_machine.sh kill-paused POINT  wait for the pause point, record, kill -9, remove the pause
#   in_machine.sh kill-first-start   wait for the new daemon's process, kill -9 it once
#   in_machine.sh kill-now           kill -9 the daemon now (scenario f, on the leader)
#   in_machine.sh back PID           wait for a daemon process other than PID, then record
set -u
BIN=/usr/local/bin/nca
NEW=/usr/local/bin/.nca.new
DIR=/var/lib/nca/update
THRESHOLD=8000000

now() { date +%s.%3N; }
main_pid() { systemctl show nca -P MainPID; }
sha() { sha256sum "$1" 2>/dev/null | cut -d' ' -f1; }
size() { stat -c %s "$1" 2>/dev/null || echo none; }
emit() { printf '%s=%s\n' "$1" "$2"; }

snap() {
    local p=$1 pid out rc
    emit "${p}_t" "$(now)"
    emit "${p}_installed_sha" "$(sha $BIN)"
    emit "${p}_installed_size" "$(size $BIN)"
    emit "${p}_installed_mode" "$(stat -c %a $BIN 2>/dev/null)"
    emit "${p}_new_size" "$(size $NEW)"
    [ ! -f $NEW ] || emit "${p}_new_sha" "$(sha $NEW)"
    pid=$(main_pid)
    emit "${p}_pid" "$pid"
    emit "${p}_active_state" "$(systemctl show nca -P ActiveState)"
    [ "$pid" = 0 ] || emit "${p}_exe_sha" "$(sha /proc/$pid/exe)"
    out=$(timeout 10 $BIN version 2>&1)
    rc=$?
    emit "${p}_version_rc" "$rc"
    emit "${p}_version" "$(printf '%s' "$out" | tr '\n' ' ' | head -c 200)"
    emit "${p}_update_files" "$(ls -1 $DIR 2>/dev/null | tr '\n' ' ')"
    [ ! -f $DIR/pending.json ] || emit "${p}_pending" "$(tr -d '\n' <$DIR/pending.json)"
}

# Sets FILE to the file the download is being written to, once it has THRESHOLD bytes.
wait_download() {
    local orig n ino sz end=$((SECONDS + ${1:-300}))
    orig=$(stat -c %i $BIN)
    while [ $SECONDS -lt $end ]; do
        n=$(stat -c %s $NEW 2>/dev/null || echo 0)
        if [ "$n" -ge $THRESHOLD ]; then
            FILE=$NEW
            return 0
        fi
        # A build that writes in place: a new file at the installed path, growing.
        if read -r ino sz < <(stat -c '%i %s' $BIN 2>/dev/null); then
            if [ "$ino" != "$orig" ] && [ "$sz" -ge $THRESHOLD ]; then
                FILE=$BIN
                return 0
            fi
        fi
        sleep 0.05
    done
    emit error "the download did not reach $THRESHOLD bytes"
    return 1
}

kill_daemon() {
    local pid=$1
    emit kill_pid "$pid"
    kill -9 "$pid"
    emit kill_t "$(now)"
}

# Waits for a main process of the unit other than $1; records whether it stays.
back() {
    local killed=$1 pid=0 end=$((SECONDS + ${2:-60}))
    while [ $SECONDS -lt $end ]; do
        pid=$(main_pid 2>/dev/null)
        [ -n "$pid" ] && [ "$pid" != 0 ] && [ "$pid" != "$killed" ] && break
        sleep 0.1
    done
    if [ -z "$pid" ] || [ "$pid" = 0 ] || [ "$pid" = "$killed" ]; then
        emit back_error "no new daemon process"
    else
        emit back_seen_t "$(now)"
    fi
    sleep 1
    snap back
    sleep 3
    emit back_pid_after_3s "$(main_pid)"
    emit back_restarts "$(systemctl show nca -P NRestarts)"
}

case ${1:-} in
snap) snap "$2" ;;
sampler)
    last=
    while :; do
        key=$(stat -c '%i %s' $BIN 2>/dev/null || echo "absent 0")
        if [ "$key" != "$last" ]; then
            echo "$(now) $key $(sha $BIN)"
            last=$key
        fi
        sleep 0.2
    done
    ;;
wait-download)
    wait_download || exit 1
    emit download_file "$FILE"
    emit download_size_seen "$(size "$FILE")"
    emit daemon_pid "$(main_pid)"
    ;;
kill-download)
    wait_download || exit 1
    emit download_file "$FILE"
    emit download_size_seen "$(size "$FILE")"
    pid=$(main_pid)
    kill_daemon "$pid"
    sleep 0.3
    emit download_size_after_kill "$(size "$FILE")"
    snap after_kill
    back "$pid" 30
    ;;
kill-paused)
    point=$2
    end=$((SECONDS + 300))
    until [ -e $DIR/paused-$point ]; do
        [ $SECONDS -lt $end ] || { emit error "never paused at $point"; exit 1; }
        sleep 0.05
    done
    emit paused_t "$(now)"
    snap before_kill
    pid=$(main_pid)
    emit kill_pid "$pid"
    # The pause files go in the same command, or the next daemon pauses again.
    kill -9 "$pid"; rm -f $DIR/pause-* $DIR/paused-*
    emit kill_t "$(now)"
    snap after_kill
    back "$pid" 60
    ;;
kill-first-start)
    old=$(main_pid)
    emit old_pid "$old"
    end=$((SECONDS + 300))
    while :; do
        pid=$(main_pid)
        [ "$pid" != 0 ] && [ "$pid" != "$old" ] && break
        [ $SECONDS -lt $end ] || { emit error "no new daemon process"; exit 1; }
        sleep 0.02
    done
    emit new_pid_seen_t "$(now)"
    # Until systemd's child has executed the installed binary.
    for _ in $(seq 400); do
        [ "$(stat -L -c %i /proc/$pid/exe 2>/dev/null)" = "$(stat -c %i $BIN)" ] && break
        sleep 0.005
    done
    sleep 0.2
    exe_inode=$(stat -L -c %i /proc/$pid/exe 2>/dev/null)
    bin_inode=$(stat -c %i $BIN)
    pending=no
    [ ! -f $DIR/pending.json ] || pending=yes
    read -r line </proc/$pid/stat
    rest=${line##*) }
    # shellcheck disable=SC2086
    set -- $rest
    ticks=${20}
    read -r up _ </proc/uptime
    kill -9 "$pid"
    emit kill_t "$(now)"
    emit kill_pid "$pid"
    emit kill_age_s "$(awk -v u="$up" -v t="$ticks" -v hz="$(getconf CLK_TCK)" 'BEGIN { printf "%.3f", u - t / hz }')"
    emit kill_exe_is_installed "$([ "$exe_inode" = "$bin_inode" ] && echo yes || echo no)"
    emit pending_at_kill "$pending"
    snap after_kill
    back "$pid" 60
    ;;
kill-now)
    snap before_kill
    pid=$(main_pid)
    kill_daemon "$pid"
    snap after_kill
    back "$pid" 60
    ;;
back) back "$2" "${3:-60}" ;;
*) echo "usage: see the head of $0" >&2; exit 2 ;;
esac
