# shellcheck shell=bash
# Load one content-addressed image in the three disposable engines before measurement.

start_perf_registry() {
    local registry_image=registry:2.8.3 gateway machine address pushed digest config
    gateway=${LIVE_SUBNET_PREFIX}.29
    PERF_REGISTRY="$LIVE_PREFIX-registry"
    local fixture=nca-perf-network:1
    docker build -q -t "$fixture" -f "$HERE/Dockerfile.perf-network" "$HERE"
    if ! docker pull -q "$registry_image"; then
        docker pull -q "mirror.gcr.io/library/$registry_image"
        docker tag "mirror.gcr.io/library/$registry_image" "$registry_image"
    fi
    docker run -d --name "$PERF_REGISTRY" --network "$LIVE_NET" --ip "$gateway" \
        -p 127.0.0.1::5000 "$registry_image"
    address=$(docker port "$PERF_REGISTRY" 5000/tcp)
    wait_until 30 "fixture registry ready" curl -fsS "http://$address/v2/"
    docker tag "$fixture" "$address/fixture:1"
    pushed=$(docker push "$address/fixture:1")
    digest=$(awk '/digest: sha256:/ {print $3}' <<<"$pushed")
    [[ $digest =~ ^sha256:[a-f0-9]{64}$ ]]
    export NCA_PERF_NET_IMAGE="$gateway:5000/fixture@$digest"
    export NCA_PERF_TOOL_IMAGE="$fixture"
    printf 'PERF network image=%s\n' "$NCA_PERF_NET_IMAGE"
    for machine in "${MACHINES[@]}"; do
        config=$(mx "$machine" cat /etc/docker/daemon.json)
        config=$(python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' "$gateway:5000" <<<"$config")
        printf '%s\n' "$config" | mx "$machine" sh -ec \
            'cat >/etc/docker/daemon.json.perf; mv /etc/docker/daemon.json.perf /etc/docker/daemon.json'
        mx "$machine" systemctl restart docker
        wait_until 90 "inner Docker on $machine" inner_docker_up "$machine"
        mx "$machine" docker pull "$NCA_PERF_NET_IMAGE"
        mx "$machine" docker image inspect "$NCA_PERF_NET_IMAGE" --format 'pinned_image={{.Id}}'
    done
}
