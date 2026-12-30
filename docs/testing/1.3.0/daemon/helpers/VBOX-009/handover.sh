#!/bin/bash
# bash handover.sh BUILD_DIR WP0_FIXTURE STAGE DESKTOP_IMAGE PYTHON [--stand-in tab|close|reload]
# The whole check in one command. A person at this terminal clicks one number in `nca box screen`.
# With --stand-in a program clicks instead. That is a rehearsal and never a PASS.
set -euo pipefail
here=$(realpath "$(dirname "$0")")
mode=
by=person
if [[ ${6:-} == --stand-in ]]; then
    mode=$7
    by="stand-in $mode"
fi
out=$(realpath -m "${OUT:-/var/tmp/vbox009-$(date +%m%d-%H%M%S)}")
mkdir -p "$out"
python=$(realpath -s "$5")
log=$out/output.txt
active=$here/.active
rm -f "$active"

# In its own session: closing this window can't cut the cleanup short.
setsid bash "$here/run.sh" "${@:1:5}" "$by" </dev/null >"$log" 2>&1 &
check=$!
stopped=
viewer=
trap 'stopped=1; exec >/dev/null 2>&1' HUP
trap 'stopped=1; echo "Stopping. The cleanup takes up to two minutes."' INT TERM
trap 'if [[ -n $viewer ]]; then sudo -n kill "$viewer" 2>/dev/null || true; fi' EXIT
until_said() { # Wait for a line of the check, or for its end.
    until grep -q "^$1" "$log"; do
        if ! kill -0 "$check" 2>/dev/null; then return 1; fi
        if [[ -n $stopped && -s $active ]]; then sudo -n touch "$(cat "$active")/skip" || true; fi
        sleep .3 || true
    done
}

echo "Starting a virtual machine with a desktop. This takes about a minute."
if until_said 'Handover ready' && [[ -z $stopped ]]; then
    work=$(cat "$active")
    # Outside the check's private network. Without a PATH the command can't start a browser of Linux.
    exec 3< <(exec sudo -n timeout 700 env -i PATH=/nonexistent NCA_SOCKET="$work/ready/nca.sock" \
        "$work/nca" --context local box screen desktop 2>"$out/viewer.txt" </dev/null)
    viewer=$!
    read -r -t 60 url <&3 || url=
    if [[ ! $url =~ ^http://127\.0\.0\.1:[0-9]+/[0-9a-f]{32}/vnc\.html ]]; then
        echo "nca box screen gave no address"
        sudo -n touch "$work/skip"
    elif [[ -n $mode ]]; then
        "$python" -I -B -u "$here/standin.py" "$4" "$mode" <<<"$url" || sudo -n touch "$work/skip"
    else
        echo
        echo "READY. You have 10 minutes. In the browser tab that opens now, click the number it asks for."
        echo "No tab? Open this address: $url"
        echo
        # WSL can lose its rule for starting Windows programs. /init starts them without it.
        /init /mnt/c/Windows/System32/rundll32.exe rundll32.exe url.dll,FileProtocolHandler "$url" >/dev/null 2>&1 || true
    fi
fi
until_said 'VBOX-009 ' || true
grep '^VBOX-009 ' "$log" || echo "VBOX-009 NOT YET: the check stopped early, see $log"
echo "Cleaning up, at most a minute."
code=0
while kill -0 "$check" 2>/dev/null; do wait "$check" || code=$?; done
wait "$check" || code=$?
if ((code == 0)); then echo "Finished, nothing is left running. Output: $out"; else echo "Exit code $code. Output: $out"; fi
exit "$code"
