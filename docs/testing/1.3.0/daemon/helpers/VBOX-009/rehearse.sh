#!/bin/bash
# bash rehearse.sh BUILD_DIR WP0_FIXTURE STAGE DESKTOP_IMAGE PYTHON
# Three rehearsals without a person, each with a fresh controller and guest. The stand-in
#   tab     types, clicks a wrong number, then the right one and closes its viewer tab,
#   close   clicks the right number and closes the browser inside, as happened on 2026-12-29,
#   reload  reloads the page inside. The check has to refuse this one.
set -uo pipefail
here=$(realpath "$(dirname "$0")")
out=${OUT:-/var/tmp/vbox009-rehearsal}
bad=0
for mode in tab close reload; do
    echo "== $mode"
    said=$(OUT="$out/$mode" bash "$here/handover.sh" "${@:1:5}" --stand-in "$mode" 2>&1)
    code=$?
    echo "$said"
    cat "$out/$mode/output.txt"
    if [[ $mode == reload ]]; then
        [[ $code != 0 && $said == *"no person: NOT YET: the page inside was loaded again"* ]] || bad=1
    else
        [[ $code == 0 && $said == *"no person: it would have said PASS"* ]] || bad=1
    fi
done
echo "rehearsals $([[ $bad == 0 ]] && echo 'went as expected' || echo 'DID NOT go as expected')"
exit "$bad"
