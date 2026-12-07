# shellcheck shell=bash
# Source from a disposable hosted fleet script using lib.sh.

K3S_VERSION=v1.33.6+k3s1
K3S_BUNDLE=k3s-airgap-images-amd64.tar.zst

get_k3s() {
    local url="https://github.com/k3s-io/k3s/releases/download/${K3S_VERSION/+/%2B}"
    pushd "$WORK" >/dev/null
    for asset in k3s "$K3S_BUNDLE" sha256sum-amd64.txt; do
        curl --fail --silent --show-error --location --retry 3 --max-time 180 \
            "$url/$asset" -o "$asset"
    done
    awk -v bundle="$K3S_BUNDLE" '$2 == "k3s" || $2 == bundle {print}' sha256sum-amd64.txt |
        sha256sum --strict -c -
    chmod 0755 k3s
    popd >/dev/null
}

k3s_ready() {
    mx m1 k3s kubectl get nodes -o json | python3 -c '
import json, sys
nodes = json.load(sys.stdin)["items"]
assert len(nodes) == 3
assert all(any(c["type"] == "Ready" and c["status"] == "True" for c in node["status"]["conditions"]) for node in nodes)
assert all("node-role.kubernetes.io/etcd" in node["metadata"]["labels"] for node in nodes)'
}

start_k3s() {
    get_k3s
    start_machines
    local machine container
    for machine in "${MACHINES[@]}"; do
        container=$(ctr "$machine")
        wait_until 90 "systemd inside $machine" mx "$machine" test -d /run/systemd/system
        mx "$machine" systemctl stop docker containerd
        mx "$machine" install -d -m 0755 /var/lib/rancher/k3s/agent/images
        docker cp "$WORK/k3s" "$container:/usr/local/bin/k3s"
        docker cp "$WORK/$K3S_BUNDLE" "$container:/var/lib/rancher/k3s/agent/images/$K3S_BUNDLE"
    done
    mx m1 k3s --version
    mx m1 systemd-run --unit=k3s-perf --collect /usr/local/bin/k3s server \
        --cluster-init --etcd-expose-metrics --tls-san "$(ip_of m1)"
    wait_until 150 "first embedded etcd server is ready" mx m1 k3s kubectl get --raw=/readyz
    for machine in m2 m3; do
        mx "$machine" install -m 0600 /dev/null /run/k3s-perf-token
        mx m1 cat /var/lib/rancher/k3s/server/token |
            mx "$machine" tee /run/k3s-perf-token >/dev/null
        mx "$machine" systemd-run --unit=k3s-perf --collect /usr/local/bin/k3s server \
            --server "https://$(ip_of m1):6443" --token-file /run/k3s-perf-token \
            --etcd-expose-metrics --tls-san "$(ip_of "$machine")"
    done
    wait_until 240 "three ready etcd servers" k3s_ready
    for name in coredns traefik local-path-provisioner metrics-server; do
        mx m1 k3s kubectl -n kube-system rollout status "deployment/$name" --timeout=120s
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
