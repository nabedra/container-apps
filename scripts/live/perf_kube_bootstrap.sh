# shellcheck shell=bash
# Bootstrap comparator for PERF-004. Load the signed release's air-gap images into the
# same embedded runtime store before timing and assert no server or kubelet state exists.

prepare_kube_machine() {
    local machine=$1 archive=/var/lib/rancher/k3s/perf-airgap.tar.zst
    wait_until 90 "systemd bus inside $machine" mx "$machine" systemctl show -p SystemState --value
    mx "$machine" systemctl stop docker.socket docker.service containerd.service
    docker cp "$WORK/k3s" "$(ctr "$machine"):/usr/local/bin/k3s"
    docker cp "$WORK/$K3S_BUNDLE" "$(ctr "$machine"):$archive"
    mx "$machine" sh -ec '
        base=/var/lib/rancher/k3s
        sock=/run/perf-containerd.sock
        k3s ctr --help >/dev/null
        bundled=$base/data/current/bin
        test -x "$bundled/containerd"
        PATH="$bundled:$PATH" "$bundled/containerd" --root "$base/agent/containerd" \
            --state /run/perf-containerd --address "$sock" >/run/perf-containerd.log 2>&1 &
        pid=$!
        trap "kill $pid 2>/dev/null || true; wait $pid || true" EXIT
        for i in $(seq 1 50); do
            if k3s ctr --address "$sock" version >/dev/null 2>&1; then break; fi
            sleep .1
        done
        k3s ctr --address "$sock" --namespace k8s.io images import "$1" >/dev/null
        listing=$(k3s ctr --address "$sock" --namespace k8s.io images ls -q)
        printf "%s\n" "$listing" | grep -q "rancher/mirrored-coredns-coredns"
        printf "%s\n" "$listing" | grep -q "rancher/mirrored-pause"
        printf "preloaded_images=%s\n" "$(printf "%s\n" "$listing" | wc -l)"
        rm -f -- "$1"
        test ! -e "$base/server/db" && test ! -d "$base/agent/kubelet"
    ' sh "$archive" >>"$LOG" 2>&1 || {
        mx "$machine" cat /run/perf-containerd.log >"${PERF_ARTIFACTS:-$WORK}/k3s-$machine-preload.log" 2>/dev/null || true
        printf 'PERF-004 image store preload failed on %s\n' "$machine" >&2
        return 1
    }
}

kube_node_ready() {
    local machine=$1
    mx m1 k3s kubectl --request-timeout=3s get node "$machine" -o json | python3 -c '
import json,sys
node=json.load(sys.stdin)
assert any(c["type"]=="Ready" and c["status"]=="True" for c in node["status"]["conditions"])
'
}

collect_kube_bootstrap() {
    local PERF_BOOTSTRAP_WAIT=90
    source "$HERE/perf_k3s.sh"
    get_k3s
    for ((run=0; run<=7; run++)); do
        LIVE_DATA_PATH=/var/lib/rancher/k3s start_machines
        local workers=() machine pid start
        for machine in "${MACHINES[@]}"; do
            prepare_kube_machine "$machine" &
            workers+=("$!")
        done
        for pid in "${workers[@]}"; do wait "$pid"; done
        if [[ $run == 0 ]]; then mx m1 k3s --version; fi
        start=$(now_us)
        mx m1 systemd-run --unit=k3s-perf /usr/local/bin/k3s server --cluster-init \
            --tls-san "$(ip_of m1)" >>"$LOG"
        if ! until_ready kube_node_ready m1; then k3s_diagnostics m1; return 1; fi
        if ! until_ready mx m1 k3s kubectl --request-timeout=3s create configmap perf-bootstrap \
            --from-literal=ready=yes >>"$LOG"; then k3s_diagnostics m1; return 1; fi
        record k3s "$run" init "$start"
        for machine in m2 m3; do
            mx "$machine" install -m 0600 /dev/null /run/k3s-perf-token
            mx m1 cat /var/lib/rancher/k3s/server/token | mx "$machine" tee /run/k3s-perf-token >/dev/null
            start=$(now_us)
            mx "$machine" systemd-run --unit=k3s-perf /usr/local/bin/k3s agent \
                --server "https://$(ip_of m1):6443" --token-file /run/k3s-perf-token >>"$LOG"
            if ! until_ready kube_node_ready "$machine"; then k3s_diagnostics "$machine"; return 1; fi
            record k3s "$run" "join-$machine" "$start"
        done
        teardown
    done
}