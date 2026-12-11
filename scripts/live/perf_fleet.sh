#!/usr/bin/env bash
# Shared three-voter fleet and fourth client/receiver for hosted daemon measurements.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK=${PERF_WORK:-"$(cd "$HERE/../.." && pwd)/target/live/perf"}
MODE=${1:?supply api or webhook}
case "$MODE" in
    api|webhook|api-compare|startup|scale|rollout|resources-leader|resources-member|wire|suspicion|reschedule|overlay|dns|ingress|backup|failover|mutations|autoscale|route-roll|jobs|cron|sdk-apply|swarm-suspicion) ;;
    *) exit 2 ;;
esac
LOG="$WORK/setup.log"
mkdir -p "$WORK"
: >"$LOG"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-review-perf-"$MODE"}
export LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.243} LIVE_CPUS=4 LIVE_MEMORY=4g
source "$HERE/lib.sh"
if [[ -n ${PERF_NODES:-} ]]; then
    [[ $PERF_NODES =~ ^[3-7]$ ]] || exit 2
    MACHINES=()
    for ((i=1; i<=PERF_NODES; i++)); do MACHINES+=("m$i"); done
fi
TOOL_IMAGE=python:3.13.5-slim-bookworm
TOOL_CONTAINER="$LIVE_PREFIX-tool"
TOOL_IP="$LIVE_SUBNET_PREFIX.21"
LIVE_IMAGES=(busybox:stable "$CADDY_IMAGE" "$RESOLVER_IMAGE")
case "$MODE" in startup|scale|rollout|mutations) LIVE_IMAGES+=(nginx:stable-alpine nginx:mainline-alpine) ;; esac

finish() {
    if [[ -n ${K3S_CLIENT:-} ]]; then rm -f -- "$K3S_CLIENT"/*.pem; fi
    if [[ -n ${PERF_REGISTRY:-} ]]; then docker rm -f "$PERF_REGISTRY" >/dev/null 2>&1 || true; fi
    docker rm -f "$TOOL_CONTAINER" >/dev/null 2>&1 || true
    teardown
}
trap finish EXIT

verify_machine_limits() {
    local product=$1 machine actual
    for machine in "${MACHINES[@]}"; do
        actual=$(docker inspect --format '{{.HostConfig.NanoCpus}} {{.HostConfig.Memory}}' "$(ctr "$machine")")
        printf 'PERF machine_limits product=%s machine=%s nano_cpus_bytes=%s\n' "$product" "$machine" "$actual"
        [[ $actual == '4000000000 4294967296' ]] || return 1
    done
}

if [[ $MODE == swarm-suspicion || ${PERF_COMPARE_NETWORK:-0} == 1 || ${PERF_COMPARE_SWARM_SUSPICION:-0} == 1 ]]; then
    LIVE_DOCKER_ENGINE_PACKAGE=docker.io=26.1.5+dfsg1-9+deb13u1+b1
fi
build_machine_image
if [[ $MODE != swarm-suspicion ]]; then pull_and_save_images; fi
start_machines
if [[ $MODE == startup || $MODE == dns ]]; then verify_machine_limits nca; fi
compare_swarm_suspicion() {
    local machine hosts=()
    export PERF_ARTIFACTS="${PERF_ARTIFACTS:-$WORK}"
    for machine in "${MACHINES[@]}"; do
        wait_until 90 "inner Docker on $machine" inner_docker_up "$machine"
        hosts+=("$(ip_of "$machine")")
    done
    mx m1 dpkg-query -W docker.io docker-cli
    python3 "$HERE/perf_swarm_membership.py" "${hosts[@]}"
}
if [[ $MODE == swarm-suspicion ]]; then
    compare_swarm_suspicion
    exit
fi
prepare_machines
if [[ $MODE == overlay || $MODE == dns || $MODE == ingress || $MODE == autoscale || $MODE == route-roll ]]; then
    source "$HERE/perf_net_registry.sh"
    start_perf_registry
fi
if ! docker image inspect "$TOOL_IMAGE" >/dev/null 2>&1 &&
   ! timeout 90 docker pull "docker.io/library/$TOOL_IMAGE"; then
    timeout 90 docker pull "mirror.gcr.io/library/$TOOL_IMAGE"
    docker tag "mirror.gcr.io/library/$TOOL_IMAGE" "$TOOL_IMAGE"
fi
docker image inspect "$TOOL_IMAGE" --format 'fixture_runner={{json .RepoDigests}}'
printf 'PERF environment Docker=%s containers=%s cpus_per_machine=%s memory_per_machine=%s\n' \
    "$(docker version --format '{{.Server.Version}}')" "${#MACHINES[@]}" "$LIVE_CPUS" "$LIVE_MEMORY"
for machine in "${MACHINES[@]}"; do
    mx "$machine" nca install >>"$LOG" 2>&1
    wait_until 60 "socket on $machine" mx "$machine" test -S /run/nca/nca.sock
done
admin=$(nca_on m1 init --name perf --advertise "$(ip_of m1):7400" |
    python3 "$HERE/lj.py" get admin_token)
join=$(nca_on m1 token create --scope join-control-plane --ttl 15m --max-uses 2 |
    python3 "$HERE/lj.py" get token)
join_machine() {
    local machine=$1
    printf '%s' "$join" | nca_on "$machine" join --peer "$(ip_of m1):7400" \
        --token-stdin --advertise "$(ip_of "$machine"):7400" >>"$LOG"
}
for machine in m2 m3; do join_machine "$machine"; done
voters_ready() {
    nca_on m1 cluster status | python3 -c 'import json,sys; v=json.load(sys.stdin); assert v["leader"] and len(v["voters"]) == 3'
}
wait_until 180 "three voters and leader" voters_ready
workers=$((${#MACHINES[@]} - 3))
if (( workers > 0 )); then
    join=$(nca_on m1 token create --scope join --ttl 15m --max-uses "$workers" |
        python3 "$HERE/lj.py" get token)
    for machine in "${MACHINES[@]:3}"; do join_machine "$machine"; done
fi
unset join
mx m1 sqlite3 -readonly /var/lib/nca/local.db \
    "SELECT CAST(value AS TEXT) FROM identity WHERE key = 'ca.pem'" >"$WORK/ca.pem"
grep -q 'BEGIN CERTIFICATE' "$WORK/ca.pem"
export NCA_PERF_ADMIN="$admin"
unset admin

run_nomad_comparison() (
    local nca_result=$1 nomad_result=0 machine
    unset NCA_PERF_ADMIN
    teardown
    source "$HERE/perf_nomad.sh"
    trap 'failed=$?; if (( failed != 0 )); then record_nomad_setup; fi' EXIT
    start_nomad "$MODE"
    if [[ $MODE == jobs ]]; then
        for machine in "${MACHINES[@]}"; do mx "$machine" docker pull "$NCA_PERF_BATCH_IMAGE"; done
    fi
    NOMAD_PERF_IMAGE_ID=$(docker image inspect "${NCA_PERF_BATCH_IMAGE:-busybox:stable}" --format '{{.Id}}')
    export NOMAD_PERF_IMAGE_ID
    if [[ $MODE == jobs && ${PERF_COMPARE_KUBE_BATCH:-0} == 1 ]]; then
        python3 "$HERE/perf_nomad.py" "$MODE" "${hosts[@]}" |
            tee "$PERF_ARTIFACTS/jobs-nomad.log" || nomad_result=$?
        if (( nomad_result == 0 )); then
            python3 "$HERE/perf_kube_batch.py" compare-jobs \
                "$PERF_ARTIFACTS/jobs-nca.log" "$PERF_ARTIFACTS/jobs-nomad.log" nomad || nomad_result=$?
        fi
    else
        python3 "$HERE/perf_nomad.py" "$MODE" "${hosts[@]}" || nomad_result=$?
    fi
    if (( nomad_result == 0 )); then trap - EXIT; fi
    printf 'Nomad paired driver source_exit=%d comparator_exit=%d\n' "$nca_result" "$nomad_result"
    (( nca_result == 0 && nomad_result == 0 ))
)

if [[ $MODE == backup || $MODE == failover || $MODE == mutations || $MODE == jobs || $MODE == cron ]]; then
    export PERF_ARTIFACTS="${PERF_ARTIFACTS:-$WORK}"
    hosts=()
    for machine in "${MACHINES[@]}"; do hosts+=("$(ip_of "$machine")"); done
    if [[ $MODE == backup ]]; then
        python3 "$HERE/perf_backup.py" "$WORK/ca.pem" "$WORK/images.tar" "${hosts[@]}" |
            tee "$WORK/nca-backup.log"
        if [[ ${PERF_COMPARE_KUBE_BACKUP:-0} == 1 ]]; then
            unset NCA_PERF_ADMIN
            teardown
            source "$HERE/perf_k3s.sh"
            MACHINES=(m1)
            start_k3s etcd
            python3 "$HERE/perf_kube_backup.py" "$WORK" "$WORK/nca-backup.log"
        fi
    elif [[ $MODE == failover ]]; then
        result=0
        python3 "$HERE/perf_failover.py" "$WORK/ca.pem" "${hosts[@]}" || result=$?
        if [[ ${PERF_COMPARE_NOMAD:-0} == 1 ]]; then run_nomad_comparison "$result"; else exit "$result"; fi
    elif [[ $MODE == mutations ]]; then
        result=0
        python3 "$HERE/perf_mutations.py" "$WORK/ca.pem" "${hosts[@]}" || result=$?
        if [[ ${PERF_COMPARE_KUBE_MUTATIONS:-0} == 1 ]]; then
            unset NCA_PERF_ADMIN
            teardown
            source "$HERE/perf_k3s.sh"
            start_k3s agents
            for machine in "${MACHINES[@]}"; do
                for image in nginx:stable-alpine nginx:mainline-alpine; do
                    mx "$machine" k3s crictl pull "$image"
                    mx "$machine" k3s crictl inspecti "$image" | python3 -c \
                        'import json,sys; print("k3s cached_image=" + json.load(sys.stdin)["status"]["id"])'
                done
            done
            python3 "$HERE/perf_kube_mutations.py" "$K3S_CLIENT" "$(ip_of m1)" || result=$?
        fi
        exit "$result"
    else
        NCA_PERF_BATCH_IMAGE=$(docker image inspect busybox:stable --format '{{index .RepoDigests 0}}')
        [[ $NCA_PERF_BATCH_IMAGE =~ @sha256:[a-f0-9]{64}$ ]]
        export NCA_PERF_BATCH_IMAGE
        for machine in "${MACHINES[@]}"; do
            mx "$machine" docker pull "$NCA_PERF_BATCH_IMAGE"
            mx "$machine" docker image inspect "$NCA_PERF_BATCH_IMAGE" --format '{{.Id}}'
        done
        result=0
        python3 "$HERE/perf_batch.py" "$MODE" "$WORK/ca.pem" "${hosts[@]}" |
            tee "$PERF_ARTIFACTS/jobs-nca.log" || result=$?
        if [[ $MODE == jobs && ${PERF_COMPARE_KUBE_BATCH:-0} == 1 ]]; then
            unset NCA_PERF_ADMIN
            teardown
            source "$HERE/perf_k3s.sh"
            start_k3s agents
            for machine in m1 m2 m3; do
                mx "$machine" k3s crictl pull "$NCA_PERF_BATCH_IMAGE"
                mx "$machine" k3s crictl inspecti "$NCA_PERF_BATCH_IMAGE" | python3 -c \
                    'import json,sys; print("k3s cached_image=" + json.load(sys.stdin)["status"]["id"])'
            done
            python3 "$HERE/perf_kube_batch.py" jobs "$(ip_of m1)" "$K3S_CLIENT" "$NCA_PERF_BATCH_IMAGE" |
                tee "$PERF_ARTIFACTS/jobs-k3s.log" || result=$?
            python3 "$HERE/perf_kube_batch.py" compare-jobs \
                "$PERF_ARTIFACTS/jobs-nca.log" "$PERF_ARTIFACTS/jobs-k3s.log" || result=$?
        fi
        if [[ $MODE == jobs && ${PERF_COMPARE_NOMAD:-0} == 1 ]]; then
            run_nomad_comparison "$result"
        else
            exit "$result"
        fi
    fi
elif [[ $MODE == overlay || $MODE == dns || $MODE == ingress || $MODE == autoscale || $MODE == route-roll ]]; then
    export PERF_ARTIFACTS="${PERF_ARTIFACTS:-$WORK}" CADDY_IMAGE
    export PERF_CLIENT_CONTAINER="$TOOL_CONTAINER"
    docker run -d --name "$TOOL_CONTAINER" --network "$LIVE_NET" --ip "$TOOL_IP" \
        --cpus 4 --memory 4g "$NCA_PERF_TOOL_IMAGE" sleep infinity
    if [[ $MODE == ingress ]]; then
        docker exec "$TOOL_CONTAINER" oha --version
        docker image inspect "$CADDY_IMAGE" --format 'caddy_image={{json .RepoDigests}}'
    fi
    if [[ $MODE == dns ]]; then
        docker image inspect "$NCA_PERF_TOOL_IMAGE" --format 'dns_fixture={{.Id}}'
        docker exec "$TOOL_CONTAINER" dpkg-query -W dnsperf
        mx m1 docker version --format 'engine={{.Server.Version}}'
    fi
    if [[ $MODE == route-roll ]]; then
        docker cp "$WORK/ca.pem" "$TOOL_CONTAINER:/fixture/perf-ca.pem"
        result=0
        docker exec -e NCA_PERF_ADMIN "$TOOL_CONTAINER" python3 /fixture/route-roll.py \
            "$(ip_of m1)" "$(ip_of m1)" /fixture/perf-ca.pem \
            "$NCA_PERF_NET_IMAGE" "$NCA_PERF_NET_ALT_IMAGE" |
            tee "$PERF_ARTIFACTS/route-roll-nca.log" || result=$?
        docker exec "$TOOL_CONTAINER" cat /tmp/perf019.csv >"$PERF_ARTIFACTS/perf019.csv" || result=$?
        if [[ $result != 0 || ${PERF_COMPARE_KUBE_EDGE:-0} != 1 ]]; then exit "$result"; fi
    else
        if [[ $MODE == autoscale && ${PERF_COMPARE_KUBE_EDGE:-0} == 1 ]]; then
            python3 "$HERE/perf_network.py" "$MODE" "$WORK/ca.pem" "$(ip_of m1)" "$(ip_of m2)" "$(ip_of m3)" |
                tee "$PERF_ARTIFACTS/autoscale-nca.log"
        else
            python3 "$HERE/perf_network.py" "$MODE" "$WORK/ca.pem" "$(ip_of m1)" "$(ip_of m2)" "$(ip_of m3)"
        fi
        if [[ ${PERF_COMPARE_NETWORK:-0} == 1 ]]; then
            # Retain external tool and fixture registry but recreate each machine and engine.
            unset NCA_PERF_ADMIN
            teardown
            start_machines
            if [[ $MODE == dns ]]; then verify_machine_limits swarm; fi
            prepare_machines
            prime_perf_registry "$NCA_PERF_NET_IMAGE"
            mx m1 docker swarm init --advertise-addr "$(ip_of m1)" >/dev/null
            swarm_join=$(mx m1 docker swarm join-token -q worker)
            for machine in m2 m3; do
                printf '%s\n' "$swarm_join" | mx "$machine" sh -ec \
                    'IFS= read -r credential; docker swarm join --token "$credential" "$1" >/dev/null' \
                    sh "$(ip_of m1):2377"
            done
            unset swarm_join
            wait_until 60 "three Swarm nodes Ready" mx m1 sh -ec \
                'test "$(docker node ls --format "{{.Status}}" | grep -c "^Ready$")" = 3'
            mx m1 docker version --format 'swarm_engine={{.Server.Version}}'
            mx m1 dpkg-query -W docker.io docker-cli
            mx m1 docker network create --driver overlay --attachable perf-swarm
            python3 "$HERE/perf_swarm.py" "$MODE"
            if [[ $MODE == dns ]]; then
                teardown
                source "$HERE/perf_k3s.sh"
                export K3S_PERF_REGISTRY_ENDPOINT="${NCA_PERF_NET_IMAGE%%/*}"
                start_k3s agents
                verify_machine_limits coredns
                for machine in "${MACHINES[@]}"; do
                    mx "$machine" k3s crictl pull "$NCA_PERF_NET_IMAGE"
                done
                python3 "$HERE/perf_kube_dns.py"
            fi
        fi
    fi
    if [[ ${PERF_COMPARE_KUBE_EDGE:-0} == 1 ]]; then
        unset NCA_PERF_ADMIN
        teardown
        source "$HERE/perf_k3s.sh"
        export K3S_PERF_REGISTRY_ENDPOINT="${NCA_PERF_NET_IMAGE%%/*}"
        start_k3s agents
        references=("$NCA_PERF_NET_IMAGE")
        if [[ $MODE == route-roll ]]; then references+=("$NCA_PERF_NET_ALT_IMAGE"); fi
        for machine in "${MACHINES[@]}"; do
            for image in "${references[@]}"; do
                mx "$machine" k3s crictl pull "$image"
                mx "$machine" k3s crictl inspecti "$image" | python3 -c \
                    'import json,sys; print("k3s cached_image=" + json.load(sys.stdin)["status"]["id"])'
            done
        done
        if [[ $MODE == route-roll ]]; then
            docker cp "$WORK/k3s" "$TOOL_CONTAINER:/fixture/k3s"
            for script in perf_route_roll.py perf_kube_route_roll.py; do
                docker cp "$HERE/$script" "$TOOL_CONTAINER:/fixture/$script"
            done
            mx m1 cat /etc/rancher/k3s/k3s.yaml |
                sed "s@server: https://127.0.0.1:6443@server: https://$(ip_of m1):6443@" |
                docker exec -i "$TOOL_CONTAINER" sh -ec 'umask 077; cat >/fixture/kubeconfig.yaml'
            result=0
            docker exec "$TOOL_CONTAINER" python3 /fixture/perf_kube_route_roll.py \
                "$(ip_of m1)" "${references[@]}" |
                tee "$PERF_ARTIFACTS/route-roll-k3s.log" || result=$?
            docker exec "$TOOL_CONTAINER" cat /tmp/perf019-k3s.csv >"$PERF_ARTIFACTS/perf019-k3s.csv" || result=$?
            if [[ $result != 0 ]]; then exit "$result"; fi
        else
            python3 "$HERE/perf_kube_hpa.py" "$(ip_of m1)" "$K3S_CLIENT" "$NCA_PERF_NET_IMAGE" |
                tee "$PERF_ARTIFACTS/autoscale-k3s.log"
        fi
        python3 "$HERE/perf_kube_workloads.py" compare-edge "$MODE" \
            "$PERF_ARTIFACTS/$MODE-nca.log" "$PERF_ARTIFACTS/$MODE-k3s.log"
    fi
elif [[ $MODE == resources-* || $MODE == wire || $MODE == suspicion || $MODE == reschedule ]]; then
    export PERF_ARTIFACTS="${PERF_ARTIFACTS:-$WORK}"
    hosts=()
    for machine in "${MACHINES[@]}"; do hosts+=("$(ip_of "$machine")"); done
    result=0
    if [[ ${PERF_COMPARE_KUBE_RESOURCES:-0} == 1 ]]; then
        NCA_PERF_RESOURCE_IMAGE=$(docker image inspect busybox:stable --format '{{index .RepoDigests 0}}')
        [[ $NCA_PERF_RESOURCE_IMAGE =~ @sha256:[a-f0-9]{64}$ ]]
        export NCA_PERF_RESOURCE_IMAGE
        for machine in "${MACHINES[@]}"; do
            mx "$machine" docker pull "$NCA_PERF_RESOURCE_IMAGE"
            mx "$machine" docker image inspect "$NCA_PERF_RESOURCE_IMAGE" --format 'pinned_image={{.Id}}'
        done
    fi
    python3 "$HERE/perf_cluster.py" "$MODE" "$WORK/ca.pem" "${hosts[@]}" |
        tee "$WORK/nca-resources.log" || result=$?
    if [[ ${PERF_COMPARE_KUBE_RESOURCES:-0} == 1 ]]; then
        unset NCA_PERF_ADMIN
        teardown
        source "$HERE/perf_k3s.sh"
        shape=etcd
        if [[ $MODE == resources-member ]]; then
            MACHINES=(m1 m2 m3 m4)
            shape=agents
        fi
        start_k3s "$shape"
        hosts=()
        for machine in "${MACHINES[@]}"; do
            hosts+=("$(ip_of "$machine")")
            mx "$machine" k3s crictl pull "$NCA_PERF_RESOURCE_IMAGE"
            mx "$machine" k3s crictl inspecti "$NCA_PERF_RESOURCE_IMAGE" | python3 -c \
                'import json,sys; print("k3s cached_image=" + json.load(sys.stdin)["status"]["id"])'
        done
        python3 "$HERE/perf_kube_resources.py" "$MODE" "$K3S_CLIENT" "$WORK/nca-resources.log" "${hosts[@]}" || result=$?
    fi
    if [[ ${PERF_COMPARE_NOMAD:-0} == 1 ]]; then
        run_nomad_comparison "$result"
        exit $?
    fi
    if [[ $MODE == suspicion && ${PERF_COMPARE_SWARM_SUSPICION:-0} == 1 ]]; then
        unset NCA_PERF_ADMIN
        teardown
        MACHINES=(m1 m2 m3 m4 m5)
        start_machines
        compare_swarm_suspicion
        python3 - "$PERF_ARTIFACTS" <<'PY'
import csv, statistics, sys
from pathlib import Path
artifacts = Path(sys.argv[1])
with (artifacts / "perf005.csv").open() as f:
    nca = [float(r["suspected_delivery_s"]) for r in csv.DictReader(f) if r["suspected_delivery_s"]]
with (artifacts / "perf005-swarm.csv").open() as f:
    swarm = [float(r["first_down_s"]) for r in csv.DictReader(f) if int(r["run"]) > 0]
if len(nca) == len(swarm) == 7:
    value = statistics.median(nca) / statistics.median(swarm)
    print(f"PERF-005 nca_over_swarm={value:.6f} diagnostic_topology=True")
PY
    fi
    if [[ $MODE == wire ]]; then
        # Replace the first workload while keeping the platform/configuration fixed.
        nca_on m1 app delete perf >>"$LOG"
        python3 "$HERE/perf_cluster.py" wire-fast "$WORK/ca.pem" "${hosts[@]}" || result=$?
    fi
    exit "$result"
elif [[ $MODE == startup || $MODE == scale || $MODE == rollout ]]; then
    if [[ ( $MODE == scale || $MODE == startup ) && ${PERF_LOCAL_WORKLOAD_REGISTRY:-0} == 1 ]]; then
        source "$HERE/perf_net_registry.sh"
        start_perf_registry_host
        export K3S_PERF_REGISTRY_ENDPOINT="$PERF_REGISTRY_HOST:5000"
        digest=$(push_perf_fixture nginx:stable-alpine "$PERF_REGISTRY_BIND/nginx:$MODE")
        image_refs=("$K3S_PERF_REGISTRY_ENDPOINT/nginx@$digest")
        prime_perf_registry "${image_refs[@]}"
        docker stop "$PERF_REGISTRY" >/dev/null
    elif [[ ${PERF_COMPARE_WORKLOADS:-0} == 1 ]]; then
        image_refs=()
        for tag in nginx:stable-alpine nginx:mainline-alpine; do
            reference=$(docker image inspect "$tag" --format '{{range .RepoDigests}}{{println .}}{{end}}' |
                awk '/^(docker\.io\/library\/)?nginx@sha256:/ {print; exit}')
            [[ $reference =~ @sha256:[a-f0-9]{64}$ ]]
            selected=$reference
            if [[ $MODE == rollout ]]; then selected=$tag; fi
            image_refs+=("$selected")
            for machine in "${MACHINES[@]}"; do
                if ! mx "$machine" docker image inspect "$selected" >/dev/null; then
                    mx "$machine" docker pull "$selected"
                fi
            done
        done
    fi
    if [[ ${PERF_COMPARE_WORKLOADS:-0} == 1 ]]; then
        export NCA_PERF_WORKLOAD_IMAGES="${image_refs[*]}"
        printf 'PERF workload=%s refs=%s\n' "$MODE" "$NCA_PERF_WORKLOAD_IMAGES"
        python3 "$HERE/perf_workloads.py" prepare "$(ip_of m1)" "$WORK/ca.pem"
    fi
    for machine in "${MACHINES[@]}"; do
        mx "$machine" docker image inspect "${image_refs[@]:-nginx:stable-alpine}" \
            --format 'cached_image={{.Id}} repo_digests={{json .RepoDigests}}'
    done
    start_epoch=$(date --utc +%FT%T.%NZ)
    journal_start=$(date +%s)
    counters=()
    for machine in "${MACHINES[@]}"; do
        docker exec "$(ctr "$machine")" docker events --since "$start_epoch" \
            --filter type=image --filter event=pull --format '{{.Action}}' \
            >"$WORK/$machine-pulls.log" 2>>"$LOG" &
        counters+=("$!")
    done
    if [[ ( $MODE == scale || $MODE == rollout ) && -n ${PERF_ARTIFACTS:-} ]]; then
        for machine in "${MACHINES[@]}"; do
            docker exec "$(ctr "$machine")" docker events --since "$start_epoch" \
                --filter type=container --filter event=create --filter event=start --filter event=die \
                --filter event=destroy \
                --format '{{.TimeNano}} {{.Action}} {{index .Actor.Attributes "nca.alloc"}}' \
                >"$PERF_ARTIFACTS/$machine-$MODE-runtime.log" 2>>"$LOG" &
            counters+=("$!")
        done
    fi
    workload_result=0
    python3 --version
    python3 "$HERE/perf_workloads.py" "$MODE" "$(ip_of m1)" "$WORK/ca.pem" |
        tee "$WORK/nca-workload.log" || workload_result=$?
    for pid in "${counters[@]}"; do
        if ! kill -0 "$pid"; then
            workload_result=1
        else
            kill "$pid" || true
        fi
        wait "$pid" || true
    done
    for machine in "${MACHINES[@]}"; do
        pulls=$(wc -l <"$WORK/$machine-pulls.log")
        printf 'PERF workload=%s machine=%s image_pulls=%s\n' "$MODE" "$machine" "$pulls"
        if [[ $pulls != 0 && ( $MODE == startup || $MODE == scale ) ]]; then workload_result=1; fi
    done
    if [[ $MODE == scale && -n ${PERF_ARTIFACTS:-} ]]; then
        for machine in "${MACHINES[@]}"; do
            mx "$machine" journalctl --since "@$journal_start" -u nca.service --no-pager -o short-iso-precise \
                -g 'leader term ended|became leader|backoff|status report failed|start failed' |
                awk '/token|secret|certificat|Authorization/{next} {print}' \
                >"$PERF_ARTIFACTS/$machine-scale-daemon.log" || true
        done
    fi
    if [[ ${PERF_COMPARE_WORKLOADS:-0} == 1 && ${PERF_SKIP_WORKLOAD_COMPARATOR:-0} != 1 ]]; then
        unset NCA_PERF_ADMIN
        if [[ ( $MODE == scale || $MODE == startup ) && ${PERF_LOCAL_WORKLOAD_REGISTRY:-0} == 1 ]]; then
            docker start "$PERF_REGISTRY" >/dev/null
            PERF_REGISTRY_BIND=$(docker port "$PERF_REGISTRY" 5000/tcp)
            wait_until 30 "fixture registry ready" curl -fsS "http://$PERF_REGISTRY_BIND/v2/"
        fi
        teardown
        source "$HERE/perf_k3s.sh"
        start_k3s agents
        if [[ $MODE == startup ]]; then verify_machine_limits k3s; fi
        for machine in "${MACHINES[@]}"; do
            for reference in "${image_refs[@]}"; do
                mx "$machine" k3s crictl pull "$reference"
                mx "$machine" k3s crictl inspecti "$reference" | python3 -c \
                    'import json,sys; v=json.load(sys.stdin)["status"]; print("k3s cached_image=" + v["id"])'
            done
        done
        if [[ ( $MODE == scale || $MODE == startup ) && ${PERF_LOCAL_WORKLOAD_REGISTRY:-0} == 1 ]]; then
            docker stop "$PERF_REGISTRY" >/dev/null
            if [[ $MODE == startup ]]; then
                export NCA_PERF_STARTUP_K3S_PREFIX="$LIVE_PREFIX"
            fi
        fi
        python3 "$HERE/perf_kube_workloads.py" "$MODE" "$(ip_of m1)" "$K3S_CLIENT" "${image_refs[@]}" |
            tee "$WORK/k3s-workload.log" || workload_result=$?
        python3 "$HERE/perf_kube_workloads.py" compare "$MODE" "$WORK/nca-workload.log" \
            "$WORK/k3s-workload.log" || workload_result=$?
    fi
    exit "$workload_result"
elif [[ $MODE == sdk-apply ]]; then
    export PERF_ARTIFACTS="${PERF_ARTIFACTS:-$WORK}"
    hosts=()
    for machine in "${MACHINES[@]}"; do hosts+=("$(ip_of "$machine")"); done
    target=$(python3 "$HERE/perf_sdk_apply.py" select "$WORK/ca.pem" "${hosts[@]}")
    printf 'PERF-010 topology=%s\n' "$target"
    result=0
    docker run --rm --name "$TOOL_CONTAINER" --network "$LIVE_NET" --ip "$TOOL_IP" \
        --cpus 1 --memory 256m -e NCA_PERF_ADMIN -e PYTHONPATH=/sdk:/suite \
        -v "$HERE:/suite:ro" -v "$HERE/../../sdk/python/src:/sdk:ro" \
        -v "$WORK/ca.pem:/fixture-ca.pem:ro" -v "$PERF_ARTIFACTS:/output" "$TOOL_IMAGE" \
        python /suite/perf_sdk_apply.py measure "$(python3 "$HERE/lj.py" get host <<<"$target")" \
        /fixture-ca.pem /output/perf010.csv || result=$?
    after=$(python3 "$HERE/perf_sdk_apply.py" select "$WORK/ca.pem" "${hosts[@]}")
    printf 'PERF-010 final_topology=%s\n' "$after"
    test "$target" = "$after"
    exit "$result"
elif [[ $MODE == webhook ]]; then
    docker run -d --name "$TOOL_CONTAINER" --network "$LIVE_NET" --ip "$TOOL_IP" \
        --cpus 1 --memory 256m -v "$HERE:/suite:ro" "$TOOL_IMAGE" \
        python /suite/perf_webhook.py receiver 8444
    wait_until 30 "receiver accepts requests" curl --fail --silent "http://$TOOL_IP:8444/clock"
    docker exec "$TOOL_CONTAINER" python --version
    python3 "$HERE/perf_webhook.py" client "$(ip_of m1)" "$WORK/ca.pem" "$TOOL_IP:8444"
else
    nca_result=0
    docker run --rm --name "$TOOL_CONTAINER" --network "$LIVE_NET" --ip "$TOOL_IP" \
        --cpus 1 --memory 256m -e NCA_PERF_ADMIN -v "$HERE:/suite:ro" \
        -v "$WORK/ca.pem:/fixture-ca.pem:ro" "$TOOL_IMAGE" \
        python /suite/perf_http.py /fixture-ca.pem "$(ip_of m1)" "$(ip_of m2)" "$(ip_of m3)" |
        tee "$WORK/nca-perf.log" || nca_result=$?
    if [[ $MODE == api ]]; then exit "$nca_result"; fi
    unset NCA_PERF_ADMIN
    # A fresh three-server fleet on the same runner, using the same limits and client.
    teardown
    source "$HERE/perf_k3s.sh"
    start_k3s
    first=$(etcd_leader)
    if [[ $first == m1 ]]; then second=m2; else second=m1; fi
    printf 'PERF-008 etcd_leader=%s follower=%s\n' "$first" "$second"
    docker run --rm --name "$TOOL_CONTAINER" --network "$LIVE_NET" --ip "$TOOL_IP" \
        --cpus 1 --memory 256m -v "$HERE:/suite:ro" -v "$K3S_CLIENT:/fixture:ro" "$TOOL_IMAGE" \
        python /suite/perf_http.py k3s /fixture/certificate-authority.pem \
        /fixture/client-certificate.pem /fixture/client-key.pem "$(ip_of "$first")" "$(ip_of "$second")" |
        tee "$WORK/k3s-perf.log"
    test "$(etcd_leader)" = "$first"
    python3 "$HERE/perf_http.py" compare "$WORK/nca-perf.log" "$WORK/k3s-perf.log"
    exit "$nca_result"
fi
