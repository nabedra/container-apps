# shellcheck shell=bash
# Load one content-addressed image in the three disposable engines before measurement.

push_perf_fixture() {
    local image=$1 target=$2 pushed digest
    docker tag "$image" "$target" || return 1
    pushed=$(docker push "$target") || return 1
    digest=$(awk '/digest: sha256:/ {print $3}' <<<"$pushed")
    [[ $digest =~ ^sha256:[a-f0-9]{64}$ ]] || return 1
    printf '%s\n' "$digest"
}

start_perf_registry_host() {
    local registry_image=registry:2.8.3
    PERF_REGISTRY_HOST=${LIVE_SUBNET_PREFIX}.29
    PERF_REGISTRY="$LIVE_PREFIX-registry"
    if ! docker image inspect "$registry_image" >/dev/null 2>&1 && ! docker pull -q "$registry_image"; then
        docker pull -q "mirror.gcr.io/library/$registry_image"
        docker tag "mirror.gcr.io/library/$registry_image" "$registry_image"
    fi
    docker run -d --name "$PERF_REGISTRY" --network "$LIVE_NET" --ip "$PERF_REGISTRY_HOST" \
        -p 127.0.0.1::5000 "$registry_image"
    PERF_REGISTRY_BIND=$(docker port "$PERF_REGISTRY" 5000/tcp)
    wait_until 30 "fixture registry ready" curl -fsS "http://$PERF_REGISTRY_BIND/v2/"
}

start_perf_registry() {
    local digest fixture=nca-perf-network:1
    docker build -q -t "$fixture" -f "$HERE/Dockerfile.perf-network" "$HERE"
    start_perf_registry_host
    local address=$PERF_REGISTRY_BIND gateway=$PERF_REGISTRY_HOST
    digest=$(push_perf_fixture "$fixture" "$address/fixture:1")
    export NCA_PERF_NET_IMAGE="$gateway:5000/fixture@$digest"
    export NCA_PERF_TOOL_IMAGE="$fixture"
    printf 'PERF network image=%s\n' "$NCA_PERF_NET_IMAGE"
    local references=("$NCA_PERF_NET_IMAGE")
    if [[ $MODE == route-roll ]]; then
        docker build -q --build-arg FIXTURE_FLAVOR=2 -t nca-perf-network:2 \
            -f "$HERE/Dockerfile.perf-network" "$HERE"
        digest=$(push_perf_fixture nca-perf-network:2 "$address/fixture:2")
        export NCA_PERF_NET_ALT_IMAGE="$gateway:5000/fixture@$digest"
        references+=("$NCA_PERF_NET_ALT_IMAGE")
        printf 'PERF route alternate image=%s\n' "$NCA_PERF_NET_ALT_IMAGE"
    fi
    prime_perf_registry "${references[@]}"
}

prime_perf_registry() {
    local machine reference config gateway="${LIVE_SUBNET_PREFIX}.29:5000"
    for machine in "${MACHINES[@]}"; do
        config=$(mx "$machine" cat /etc/docker/daemon.json)
        config=$(python3 -c 'import json,sys; c=json.load(sys.stdin); c["insecure-registries"]=[sys.argv[1]]; print(json.dumps(c))' "$gateway" <<<"$config")
        printf '%s\n' "$config" | mx "$machine" sh -ec \
            'cat >/etc/docker/daemon.json.perf; mv /etc/docker/daemon.json.perf /etc/docker/daemon.json'
        mx "$machine" systemctl restart docker
        wait_until 90 "inner Docker on $machine" inner_docker_up "$machine"
        for reference in "$@"; do
            mx "$machine" docker pull "$reference"
            mx "$machine" docker image inspect "$reference" --format 'pinned_image={{.Id}}'
        done
    done
}
