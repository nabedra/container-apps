#!/usr/bin/env bash
# A snapshot of every machine of the cluster. Needs FIX_PREFIX and FIX_SUBNET.
#
#   observe.sh OUTDIR [--since UNIX_SECONDS] [--app ID ...]
#
# OUTDIR/observe.json: per machine the SHA-256 of /usr/local/bin/nca, `nca version`, the daemon's
# process id and process start time, the files of the update, and every container with its ID,
# labels, state and start time; for each --app (default: web) its pods as the API lists them, each
# with its container (label nca.alloc=<app>/main/<slot>). OUTDIR/<machine>.nca.log and .guard.log: the journals of
# Since 1.2.5 a pod's address is the label nca.ip (`ip` of a pod and of a container); `cpu_limit` is
# the container's CPU cap in cores and `cpu_stat` its cgroup's usage and throttling counters.
# nca and nca-update-guard since --since (default: everything). The source's access log is copied
# beside them. Run it before and after, into two directories, to compare. `daemon_gaps` lists, from
# the journal, each time the daemon stopped and how long until it logged "daemon started" again.
set -euo pipefail
# shellcheck source=docs/testing/1.2.4/daemon/helpers/shared/final/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

out=${1:?usage: observe.sh OUTDIR [--since UNIX_SECONDS] [--app ID ...]}
shift
since=0
apps=()
while [ $# -gt 0 ]; do
    case $1 in
    --since) since=${2%.*}; shift 2 ;;
    --app) apps+=("$2"); shift 2 ;;
    *) die "unknown option $1" ;;
    esac
done
[ ${#apps[@]} -gt 0 ] || apps=(web)
mkdir -p "$out"
raw=$(mktemp -d)
trap 'rm -rf "$raw"' EXIT

machines=$(docker ps -a --format '{{.Names}}' | sed -n "s/^$FIX_PREFIX-\(m[0-9]*\)$/\1/p" | sort -V)
[ -n "$machines" ] || die "no machines named $FIX_PREFIX-m*"
for m in $machines; do
    c=$FIX_PREFIX-$m
    if [ "$(docker inspect -f '{{.State.Running}}' "$c")" != true ]; then
        echo 'running=false' >"$raw/$m.facts"
        continue
    fi
    timeout 60 docker exec -i "$c" bash -s >"$raw/$m.facts" <<'MACHINE'
echo "running=true"
echo "sha256=$(sha256sum /usr/local/bin/nca | cut -d' ' -f1)"
echo "version=$(timeout 10 /usr/local/bin/nca version 2>&1 | tr '\n' ' ')"
echo "active_state=$(systemctl show nca -P ActiveState)"
echo "restarts=$(systemctl show nca -P NRestarts)"
pid=$(systemctl show nca -P MainPID)
echo "pid=$pid"
if [ "$pid" != 0 ] && [ -r "/proc/$pid/stat" ]; then
    ticks=$(sed 's/.*) //' "/proc/$pid/stat" | awk '{print $20}')
    boot=$(awk '/^btime/ {print $2}' /proc/stat)
    echo "process_start=$(awk -v b="$boot" -v t="$ticks" -v hz="$(getconf CLK_TCK)" 'BEGIN { printf "%.2f", b + t / hz }')"
fi
for f in /usr/local/bin/.nca.new /usr/local/bin/.nca.previous /var/lib/nca/update/*; do
    [ -e "$f" ] || continue
    case $f in
    *.json) echo "file=$f $(stat -c %s "$f") $(tr -d '\n' <"$f" | head -c 2000)" ;;
    *) echo "file=$f $(stat -c %s "$f")" ;;
    esac
done
MACHINE
    timeout 60 docker exec "$c" sh -c 'ids=$(docker ps -aq --no-trunc); [ -z "$ids" ] || docker inspect $ids' \
        >"$raw/$m.containers" 2>/dev/null || echo '[]' >"$raw/$m.containers"
    timeout 120 docker exec "$c" sh -c 'for id in $(docker ps -q --no-trunc --filter label=nca.alloc); do
        echo "$id $(timeout 20 docker exec "$id" cat /sys/fs/cgroup/cpu.stat 2>/dev/null | tr "\n" " ")"; done' \
        >"$raw/$m.cpu" 2>/dev/null || true
    timeout 120 docker exec "$c" journalctl -u nca --since "@$since" -o short-iso-precise --no-pager >"$out/$m.nca.log" 2>&1 || true
    timeout 60 docker exec "$c" journalctl -u nca-update-guard --since "@$since" -o short-iso-precise --no-pager >"$out/$m.guard.log" 2>&1 || true
done
for app in "${apps[@]}"; do
    bash "$SHARED/cluster.sh" py pods --app "$app" >"$raw/pods-$app" 2>"$raw/pods-$app.err" || cp "$raw/pods-$app.err" "$out/pods-$app.error"
done
[ ! -f "$WORK/src/source/access.log" ] || cp "$WORK/src/source/access.log" "$out/source-access.log"

python3 -I - "$raw" "$out" "$since" "${apps[@]}" <<'PY'
import datetime, json, pathlib, sys, time
raw, out, since, apps = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4:]
result = {"taken_wall": round(time.time(), 3), "uptime": open("/proc/uptime").read().split()[0],
          "loadavg": open("/proc/loadavg").read().split()[:3], "journals_since": since,
          "machines": {}, "pods": {}}
for facts in sorted(raw.glob("*.facts")):
    name, machine = facts.stem, {"files": []}
    for line in facts.read_text().splitlines():
        key, _, value = line.partition("=")
        if key == "file":
            machine["files"].append(value)
        else:
            machine[key] = value.strip()
    containers = raw / f"{name}.containers"
    cpu = {}
    path = raw / f"{name}.cpu"
    for line in path.read_text().splitlines() if path.exists() else []:
        words = line.split()
        cpu[words[0]] = {k: int(v) for k, v in zip(words[1::2], words[2::2])}
    machine["containers"] = [
        {"id": c["Id"], "name": c["Name"].lstrip("/"), "image": c["Config"]["Image"],
         "labels": {k: v for k, v in (c["Config"]["Labels"] or {}).items() if k.startswith("nca.")},
         "state": c["State"]["Status"], "started_at": c["State"]["StartedAt"], "restarts": c["RestartCount"],
         "ip": (c["Config"]["Labels"] or {}).get("nca.ip"),
         "cpu_limit": c["HostConfig"]["NanoCpus"] / 1e9 if c["HostConfig"].get("NanoCpus")
         else (c["HostConfig"]["CpuQuota"] / (c["HostConfig"]["CpuPeriod"] or 100000)
               if c["HostConfig"].get("CpuQuota", 0) > 0 else None),
         "cpu_stat": cpu.get(c["Id"])}
        for c in (json.loads(containers.read_text() or "[]") if containers.exists() else [])]
    log = out / f"{name}.nca.log"
    gaps, stopped = [], None
    for line in log.read_text(errors="replace").splitlines() if log.exists() else []:
        stamp = line.split(" ", 1)[0]
        if "nca daemon stopping" in line:
            stopped = stamp
        elif "nabedra_container_apps: daemon started" in line and stopped:
            away = (datetime.datetime.fromisoformat(stamp) - datetime.datetime.fromisoformat(stopped)).total_seconds()
            gaps.append({"stopping": stopped, "started": stamp, "away_s": round(away, 3)})
            stopped = None
    machine["daemon_gaps"] = gaps
    result["machines"][name] = machine
for app in apps:
    path = raw / f"pods-{app}"
    pods = [json.loads(line) for line in path.read_text().splitlines() if line.startswith("{")] if path.exists() else []
    for pod in pods:
        for name, machine in result["machines"].items():
            for c in machine["containers"]:
                # A pod `app:slot:revision` runs as containers labelled nca.alloc=app/main/slot.
                if c["labels"].get("nca.alloc") == f"{app}/main/{pod['slot']}" and c["state"] == "running":
                    pod.update(on=name, container=c["id"], container_started_at=c["started_at"],
                               ip=c["ip"], cpu_limit=c["cpu_limit"], cpu_stat=c["cpu_stat"])
    result["pods"][app] = pods
(out / "observe.json").write_text(json.dumps(result, indent=1) + "\n")
for name, m in sorted(result["machines"].items()):
    print(name, m.get("version"), str(m.get("sha256"))[:12], "pid", m.get("pid"), "started", m.get("process_start"),
          "containers", len(m["containers"]), "away_s", [g["away_s"] for g in m["daemon_gaps"]])
for app, pods in result["pods"].items():
    for pod in pods:
        stat = pod.get("cpu_stat") or {}
        print("pod", app, pod["pod"], pod.get("on"), str(pod.get("container"))[:12], pod.get("container_started_at"),
              "ip", pod.get("ip"), "cpu_limit", pod.get("cpu_limit"), "throttled", stat.get("nr_throttled"),
              "of", stat.get("nr_periods"), "periods", stat.get("throttled_usec"), "us")
PY
