# shellcheck shell=bash
# Source from a disposable hosted fleet script using lib.sh.

K3S_VERSION=v1.33.6+k3s1
K3S_BUNDLE=k3s-airgap-images-amd64.tar.zst

get_k3s() {
    local url="https://github.com/k3s-io/k3s/releases/download/${K3S_VERSION/+/%2B}"
    pushd "$WORK" >/dev/null
    for asset in k3s "$K3S_BUNDLE" sha256sum-amd64.txt; do
        if [[ -n ${PERF_K3S_ASSETS:-} ]]; then
            cp -- "$PERF_K3S_ASSETS/$asset" "$asset"
        else
            curl --fail --silent --show-error --location --retry 3 --max-time 180 \
                "$url/$asset" -o "$asset"
        fi
    done
    awk -v bundle="$K3S_BUNDLE" '$2 == "k3s" || $2 == bundle {print}' sha256sum-amd64.txt |
        sha256sum --strict -c -
    chmod 0755 k3s
    popd >/dev/null
}

k3s_ready() {
    local shape=$1
    mx m1 k3s kubectl --request-timeout=5s get nodes -o json | python3 -c '
import json, sys
nodes = json.load(sys.stdin)["items"]
assert len(nodes) == int(sys.argv[2])
assert all(any(c["type"] == "Ready" and c["status"] == "True" for c in node["status"]["conditions"]) for node in nodes)
key = "node-role.kubernetes.io/" + ("etcd" if sys.argv[1] == "etcd" else "control-plane")
assert sum(key in node["metadata"]["labels"] for node in nodes) == (int(sys.argv[2]) if sys.argv[1] == "etcd" else 1)
' "$shape" "${#MACHINES[@]}"
}

k3s_diagnostics() {
    local machine=$1 artifact="${PERF_ARTIFACTS:-$WORK}/k3s-$1-diagnostics.log"
    mkdir -p "$(dirname "$artifact")"
    {
        printf 'k3s=%s machine=%s\n' "$K3S_VERSION" "$machine"
        mx "$machine" systemctl show k3s-perf.service \
            --property=ActiveState,SubState,Result,ExecMainCode,ExecMainStatus || true
        mx "$machine" findmnt -rn -o TARGET,FSTYPE /var/lib/rancher/k3s || true
        mx "$machine" sh -c 'printf "%s\n" "cgroup controllers:"; cat /sys/fs/cgroup/cgroup.controllers' || true
        mx "$machine" k3s kubectl --request-timeout=3s get --raw='/readyz?verbose' || true
        mx "$machine" journalctl -u k3s-perf.service --no-pager -o cat -n 180 || true
    } 2>&1 | python3 -c '
import re, sys
secret = re.compile(r"token|passwd|password|credential|secret|certificat|private.key|authorization|BEGIN |END ", re.I)
encoded = re.compile(r"[A-Za-z0-9+/_=-]{40,}|://[^/\s:]+:[^/\s@]+@", re.I)
for line in sys.stdin:
    if not secret.search(line) and not encoded.search(line):
        sys.stdout.write(line[:1200])
' >"$artifact"
    printf 'k3s readiness diagnostics: %s\n' "$artifact"
}

start_k3s() {
    local shape=${1:-etcd} mode=server first_flags=() peer_flags=()
    case "$shape" in
        etcd) first_flags=(--cluster-init --etcd-expose-metrics); peer_flags=(--etcd-expose-metrics) ;;
        agents) mode=agent ;;
        *) return 2 ;;
    esac
    get_k3s
    # Give the nested containerd/etcd a volume backed by the host filesystem, like Docker.
    # The machine container's overlay root is itself an overlayfs mount.
    LIVE_DATA_PATH=/var/lib/rancher/k3s start_machines
    local machine container
    for machine in "${MACHINES[@]}"; do
        container=$(ctr "$machine")
        wait_until 90 "systemd bus inside $machine" mx "$machine" systemctl show -p SystemState --value
        mx "$machine" systemctl stop docker.service docker.socket containerd.service
        mx "$machine" install -d -m 0755 /var/lib/rancher/k3s/agent/images
        if [[ -n ${K3S_PERF_REGISTRY_ENDPOINT:-} ]]; then
            mx "$machine" install -d -m 0755 /etc/rancher/k3s
            printf 'mirrors:\n  "%s":\n    endpoint:\n      - "http://%s"\n' \
                "$K3S_PERF_REGISTRY_ENDPOINT" "$K3S_PERF_REGISTRY_ENDPOINT" |
                mx "$machine" tee /etc/rancher/k3s/registries.yaml >/dev/null
        fi
        docker cp "$WORK/k3s" "$container:/usr/local/bin/k3s"
        docker cp "$WORK/$K3S_BUNDLE" "$container:/var/lib/rancher/k3s/agent/images/$K3S_BUNDLE"
    done
    mx m1 k3s --version
    mx m1 systemd-run --unit=k3s-perf /usr/local/bin/k3s server \
        "${first_flags[@]}" --tls-san "$(ip_of m1)"
    if ! wait_until 150 "first k3s server is ready" \
        mx m1 k3s kubectl --request-timeout=5s get --raw=/readyz; then
        k3s_diagnostics m1
        return 1
    fi
    for machine in "${MACHINES[@]:1}"; do
        mx "$machine" install -m 0600 /dev/null /run/k3s-perf-token
        mx m1 cat /var/lib/rancher/k3s/server/token |
            mx "$machine" tee /run/k3s-perf-token >/dev/null
        if [[ $mode == server ]]; then
            peer_flags=(--etcd-expose-metrics --tls-san "$(ip_of "$machine")")
        fi
        mx "$machine" systemd-run --unit=k3s-perf /usr/local/bin/k3s "$mode" \
            --server "https://$(ip_of m1):6443" --token-file /run/k3s-perf-token \
            "${peer_flags[@]}"
    done
    if ! wait_until 240 "${#MACHINES[@]} ready k3s nodes ($shape)" k3s_ready "$shape"; then
        for machine in "${MACHINES[@]}"; do k3s_diagnostics "$machine"; done
        return 1
    fi
    for name in coredns traefik local-path-provisioner metrics-server; do
        if ! wait_until 90 "k3s created deployment $name" \
            mx m1 k3s kubectl -n kube-system --request-timeout=5s get "deployment/$name" -o name ||
            ! mx m1 k3s kubectl -n kube-system rollout status "deployment/$name" --timeout=120s; then
            k3s_diagnostics m1
            return 1
        fi
    done
    export K3S_CLIENT="$WORK/k3s-client"
    install -d -m 0700 "$K3S_CLIENT"
    local mode
    mode=$(umask)
    umask 077
    for field in certificate-authority client-certificate client-key; do
        mx m1 cat /etc/rancher/k3s/k3s.yaml |
            awk -v key="$field-data:" '$1 == key {print $2}' |
            base64 -d >"$K3S_CLIENT/$field.pem"
        test -s "$K3S_CLIENT/$field.pem"
    done
    umask "$mode"
}

etcd_leader() {
    local machine total=0 leader=
    for machine in "${MACHINES[@]}"; do
        if mx "$machine" curl --fail --silent --show-error --max-time 2 'http://127.0.0.1:2381/metrics' |
            awk '$1 == "etcd_server_is_leader" && $2 == 1 {leader=1} END {exit leader != 1}'; then
            leader="$machine"
            total=$((total + 1))
        fi
    done
    [[ $total == 1 ]] || return 1
    printf '%s\n' "$leader"
}
