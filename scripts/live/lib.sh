# shellcheck shell=bash
# Helpers for scripts/live/run.sh: the three machine containers, step reporting, deadlines.
# Sourced, never run. Every wait has a deadline; every docker exec has a timeout (MX_TIMEOUT
# seconds, default 120).

LIVE_PREFIX=${LIVE_PREFIX:-nca-live}
LIVE_NET=${LIVE_PREFIX}-net
LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.250}
LIVE_IMAGE=${LIVE_PREFIX}-machine:1
LIVE_CPUS=${LIVE_CPUS:-2}
LIVE_MEMORY=${LIVE_MEMORY:-3g}
# Extra `docker run` words for the machine containers, word-split (REC-020's virtual machine passes
# "--restart unless-stopped --stop-timeout 120": the machine starts again with its host).
LIVE_RUN_EXTRA=${LIVE_RUN_EXTRA:-}
# Four machines by default: m1 (`nca setup`), m2 and m4 (controllers), m3 (worker). Three controllers
# give a Raft group of three voters, so the cluster survives the loss of one (LIVE_MACHINES=3
# starts m1-m3 only; steps that need m4 then report FAIL).
case ${LIVE_MACHINES:-4} in
3) MACHINES=(m1 m2 m3) ;;
*) MACHINES=(m1 m2 m3 m4) ;;
esac
GATEWAY=${LIVE_SUBNET_PREFIX}.1
# The client container (Python 3.11 and the SDK source only; no nca) on the same network.
CLIENT_IMAGE=${CLIENT_IMAGE:-python:3.11-slim-bookworm}
CLIENT_IP=${LIVE_SUBNET_PREFIX}.30
# The two images the ingress of 1.2.5 and older runs (Caddy, and the CoreDNS that answers its lookups).
# From 1.2.6 on the ingress is part of `nca` and needs no image, so only a cluster that starts on an older
# version gets them: when $NCA_BIN is one, or when the check says so with LIVE_CADDY=yes because it puts
# the older binary on the machines itself. The names stay set for the fixtures of older versions.
CADDY_IMAGE=${CADDY_IMAGE:-caddy:2.11.3}
RESOLVER_IMAGE=${RESOLVER_IMAGE:-coredns/coredns:1.13.1}
INGRESS_IMAGES=()
starts_with_caddy() {
	[ -z "${LIVE_CADDY:-}" ] || { [ "$LIVE_CADDY" = yes ]; return; }
	local version
	version=$("${NCA_BIN:-false}" --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1) || return 1
	[ "$version" != 1.2.6 ] && [ "$(printf '%s\n' "$version" 1.2.6 | sort -V | head -n 1)" = "$version" ]
}
if starts_with_caddy; then INGRESS_IMAGES=("$CADDY_IMAGE" "$RESOLVER_IMAGE"); fi
# Small public images, pulled once on the host and loaded into each inner engine.
LIVE_IMAGES=(nginx:stable-alpine nginx:mainline-alpine busybox:stable "${INGRESS_IMAGES[@]}")

FAILED=0
declare -A STEP_OK=()

ctr() { printf '%s-%s' "$LIVE_PREFIX" "$1"; }
ip_of() {
	case $1 in
	m1) printf '%s.11' "$LIVE_SUBNET_PREFIX" ;;
	m2) printf '%s.12' "$LIVE_SUBNET_PREFIX" ;;
	m3) printf '%s.13' "$LIVE_SUBNET_PREFIX" ;;
	m4) printf '%s.14' "$LIVE_SUBNET_PREFIX" ;;
	m5) printf '%s.15' "$LIVE_SUBNET_PREFIX" ;;
	m6) printf '%s.16' "$LIVE_SUBNET_PREFIX" ;;
	m7) printf '%s.17' "$LIVE_SUBNET_PREFIX" ;;
	*) return 1 ;;
	esac
}

# Diagnostics go to the log file; stdout carries only the STEP and bench lines.
log() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*" >>"$LOG"; }

# report N NAME PASS|FAIL DETAIL
report() {
	printf 'STEP %s %s: %s %s\n' "$1" "$2" "$3" "$4"
	log "STEP $1 $2: $3 $4"
	if [ "$3" = PASS ]; then STEP_OK[$1]=1; else FAILED=$((FAILED + 1)); fi
}

# run_step N NAME "REQUIRED STEPS" FUNCTION: the function sets DETAIL and returns 0 or 1.
# A step whose prerequisites failed is reported FAIL without running.
run_step() {
	local n=$1 name=$2 needs=$3 fn=$4 r
	# LIVE_ONLY="3 6": run only those steps (their prerequisites are taken as already met).
	if [ -n "${LIVE_ONLY:-}" ]; then
		case " $LIVE_ONLY " in *" $n "*) needs="" ;; *) return ;; esac
	fi
	for r in $needs; do
		if [ -z "${STEP_OK[$r]:-}" ]; then
			report "$n" "$name" FAIL "not run: step $r failed"
			return
		fi
	done
	DETAIL=""
	log "--- step $n $name"
	if "$fn"; then report "$n" "$name" PASS "$DETAIL"; else report "$n" "$name" FAIL "$DETAIL"; fi
}

# mx MACHINE CMD...: run in a machine container, MX_TIMEOUT (120) s at most, stdin passed through.
mx() {
	local m=$1
	shift
	timeout "${MX_TIMEOUT:-120}" docker exec -i "$(ctr "$m")" "$@"
}

# nca_on MACHINE ARGS...: the CLI on a machine, JSON output, stderr to the log.
nca_on() {
	local m=$1
	shift
	mx "$m" nca --json "$@" 2>>"$LOG"
}

# wait_until SECONDS DESCRIPTION CMD...: retry every 3 s until CMD succeeds or the deadline.
wait_until() {
	local secs=$1 desc=$2 deadline
	shift 2
	deadline=$((SECONDS + secs))
	while true; do
		if "$@" >>"$LOG" 2>&1; then
			log "ok after $((secs - deadline + SECONDS))s: $desc"
			return 0
		fi
		if [ "$SECONDS" -ge "$deadline" ]; then
			log "deadline ${secs}s passed: $desc"
			return 1
		fi
		sleep 3
	done
}

machine_running() {
	[ "$(docker inspect -f '{{.State.Running}}' "$(ctr "$1")" 2>/dev/null)" = true ]
}

# pod_containers APP POD: one line per running container of that pod on every running
# machine: "MACHINE CONTAINER_ID INSTANCE IMAGE" (labels nca.alloc = "app/pod/n"). These
# container helpers read the 1.0.0 labels for the review scripts that still use them; run.sh
# checks pods through the admin API (`nca app pods`, `nca app status`) instead.
pod_containers() {
	local app=$1 pod=$2 m
	for m in "${MACHINES[@]}"; do
		machine_running "$m" || continue
		mx "$m" docker ps --filter label=nca.alloc \
			--format '{{.ID}} {{.Label "nca.alloc"}} {{.Image}}' 2>/dev/null |
			awk -v m="$m" -v p="^$app/$pod/[0-9]+\$" '$2 ~ p { print m, $1, $2, $3 }'
	done
}

pod_count() { pod_containers "$1" "$2" | wc -l; }
# pod_count_is APP POD N [IMAGE]: exactly N running containers (all with IMAGE if given).
pod_count_is() {
	local lines
	lines=$(pod_containers "$1" "$2")
	[ "$(printf '%s' "$lines" | grep -c .)" -eq "$3" ] || return 1
	if [ -n "${4:-}" ]; then
		[ "$(printf '%s\n' "$lines" | awk -v i="$4" 'NF && $4 != i' | wc -l)" -eq 0 ] || return 1
	fi
}

# pod_exec APP POD ORDINAL CMD...: docker exec in that instance's container, wherever it runs.
pod_exec() {
	local app=$1 pod=$2 n=$3 line m id
	shift 3
	line=$(pod_containers "$app" "$pod" | awk -v i="$app/$pod/$n" '$3 == i' | head -n 1)
	[ -n "$line" ] || return 1
	read -r m id _ _ <<<"$line"
	timeout 60 docker exec "$(ctr "$m")" docker exec "$id" "$@"
}

# machine_of APP POD ORDINAL
machine_of() {
	pod_containers "$1" "$2" | awk -v i="$1/$2/$3" '$3 == i { print $1; exit }'
}

# ── the machines ────────────────────────────────────────────────────────────────────────

build_machine_image() {
	log "building $LIVE_IMAGE"
	docker build -q -t "$LIVE_IMAGE" --build-arg "DOCKER_ENGINE_PACKAGE=${LIVE_DOCKER_ENGINE_PACKAGE:-docker.io}" \
		-f "$HERE/Dockerfile.machine" "$HERE" >>"$LOG" 2>&1
}

pull_and_save_images() {
	local img
	for img in "${LIVE_IMAGES[@]}"; do
		if ! docker image inspect "$img" >/dev/null 2>&1; then
			log "pulling $img"
			timeout 600 docker pull -q "$img" >>"$LOG" 2>&1 || return 1
		fi
	done
	timeout 300 docker save -o "$WORK/images.tar" "${LIVE_IMAGES[@]}" 2>>"$LOG"
}

start_machines() {
	local m mods=() data=()
	docker network inspect "$LIVE_NET" >/dev/null 2>&1 ||
		docker network create --subnet "$LIVE_SUBNET_PREFIX.0/24" --gateway "$GATEWAY" \
			"$LIVE_NET" >>"$LOG" 2>&1 || return 1
	[ -d /lib/modules ] && mods=(-v /lib/modules:/lib/modules:ro)
	for m in "${MACHINES[@]}"; do
		data=()
		if [ -n "${LIVE_DATA_PATH:-}" ]; then
			data=(-v "$(ctr "$m")-data:$LIVE_DATA_PATH")
		fi
		docker run -d --name "$(ctr "$m")" --hostname "$m" \
			--privileged --cgroupns=private \
			--cpus "$LIVE_CPUS" --memory "$LIVE_MEMORY" \
			--network "$LIVE_NET" --ip "$(ip_of "$m")" \
			--tmpfs /run --tmpfs /run/lock --tmpfs /tmp \
			-v "$(ctr "$m")-docker:/var/lib/docker" "${mods[@]}" "${data[@]}" \
			${LIVE_RUN_EXTRA:-} "$LIVE_IMAGE" >>"$LOG" 2>&1 || return 1
		wait_until 45 "systemd boot on $m" mx "$m" systemctl is-active --quiet multi-user.target || return 1
	done
}

inner_docker_up() { mx "$1" docker version --format '{{.Server.Version}}'; }

# Wait for each inner engine, load the images, copy the binary (if given).
prepare_machines() {
	local m
	for m in "${MACHINES[@]}"; do
		wait_until 180 "inner docker on $m" inner_docker_up "$m" || return 1
		log "loading images into $m"
		timeout 600 docker exec -i "$(ctr "$m")" docker load <"$WORK/images.tar" >>"$LOG" 2>&1 || return 1
		if [ -n "${NCA_BIN:-}" ]; then
			docker cp "$NCA_BIN" "$(ctr "$m"):/usr/local/bin/nca" >>"$LOG" 2>&1 || return 1
		fi
	done
}

stop_events() {
	if [ -f "$WORK/events.pid" ]; then kill "$(cat "$WORK/events.pid")" 2>/dev/null || true; fi
	rm -f "$WORK/events.pid"
	if [ -f "$WORK/events2.pid" ]; then kill "$(cat "$WORK/events2.pid")" 2>/dev/null || true; fi
	rm -f "$WORK/events2.pid"
}

teardown() {
	local m
	stop_events
	docker rm -f "$(ctr client)" >/dev/null 2>&1 || true
	for m in "${MACHINES[@]}"; do
		docker rm -f "$(ctr "$m")" >/dev/null 2>&1 || true
		docker volume rm "$(ctr "$m")-docker" "$(ctr "$m")-data" >/dev/null 2>&1 || true
	done
	docker network rm "$LIVE_NET" >/dev/null 2>&1 || true
	return 0
}

# start_client: a container with only Python 3.11 and the SDK source (read-only at /sdk), on the
# machines' network, for the SDK live tests. It has no nca and no Docker.
start_client() {
	docker rm -f "$(ctr client)" >/dev/null 2>&1 || true
	# /signals: a directory the SDK live tests use to ask this script to restart a daemon.
	mkdir -p "$WORK/signals"
	docker run -d --name "$(ctr client)" --network "$LIVE_NET" --ip "$CLIENT_IP" \
		--cpus 1 --memory 1g -v "$ROOT/sdk/python:/sdk:ro" -v "$WORK/signals:/signals" -e PYTHONDONTWRITEBYTECODE=1 \
		"$CLIENT_IMAGE" sleep infinity >>"$LOG" 2>&1
}

# cx ARGS...: run in the client container.
cx() { timeout "${CX_TIMEOUT:-600}" docker exec -i "$(ctr client)" "$@"; }

# Not `date +%s%3N`: the date of Ubuntu 26.04 drops the leading zeros of the milliseconds.
now_ms() { local t=${EPOCHREALTIME/[.,]/}; echo $((t / 1000)); }
# timing NAME START_MS: appends "NAME seconds" to the timings file.
timing() {
	local ms=$(($(now_ms) - $2))
	printf '%s %d.%03d s\n' "$1" $((ms / 1000)) $((ms % 1000)) >>"$WORK/timings.txt"
	log "timing $1: ${ms} ms"
}
