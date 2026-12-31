#!/bin/bash
# The way out of docs/api/v3.md, "With a leader before 1.3.2", in a cluster that is stuck on its way to 1.3.2. The two steps before it
# (a new controller, the removal of the lost one) were done. lost.py starts this. ANCHOR: the machine where `nca` is signed in.
# NEW: the program of the target. The last line says when the last command was.
set -euo pipefail
on() { docker exec "$FIX_PREFIX-m$1" "${@:2}"; }

leads() { # the number of the machine that `nca cluster status` names as leader_id
    local id address
    for _ in {1..60}; do
        id=$(on "$ANCHOR" nca --json cluster status 2>/dev/null | jq -r 'select(.quorum_available) | .leader_id // empty') || id=
        address=$([[ -z $id ]] || on "$ANCHOR" nca --json machines 2>/dev/null | jq -r --arg id "$id" '.items[] | select(.id == $id) | .address') || address=
        address=${address%%:*}
        [[ -z $address ]] || { echo $((${address##*.} - 10)); return; }
        sleep 2
    done
    return 1
}

target=$("$NEW" version | awk '{print $2}')
last=
for _ in 1 2 3; do
    n=$(leads)
    has=$(on "$n" nca version | awk '{print $2}')
    echo "machine $n leads, with $has"
    [[ $has != "$target" ]] || break
    docker cp -q "$NEW" "$FIX_PREFIX-m$n:/root/nca-linux-amd64"
    last=$(date +%s.%N)
    on "$n" sh -exc 'cd /root
install -m 755 nca-linux-amd64 /usr/local/bin/nca
systemctl restart nca' 2>&1
    sleep 10 # "if another controller with an older version leads after that, do the same there"
done
echo "last command at $last"
