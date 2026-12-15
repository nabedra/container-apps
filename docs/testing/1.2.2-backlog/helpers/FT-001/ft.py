#!/usr/bin/env python3
"""FT-001 shared pieces: the scripts that run inside a machine, the parsers of what they write, and the
test of whether a kill landed in the activity it was aimed at. Standard library only."""

import gzip
import json
import os

DIR = "/var/tmp/ft001"
HOLD = 120.0
WATCHED_APPS = ("web-", "db-")
PROXY_OPS = ("proxy", "proxy-dns")
EVENT_ACTIONS = ["create", "start", "die", "stop", "kill", "destroy", "restart", "oom", "pause", "unpause", "rename", "update"]
START_SCALE = 6
ROLL_SCALE = 4
PULL_THRESHOLD = 16 * 1024 * 1024      # bytes received from the registry before the pull kill fires

# once per second, every container of the machine's Docker (any state): id, state, StartedAt, RestartCount,
# the nca labels, the address on the pod network and the name. A footer row E gives the number of rows.
SAMPLER = r'''#!/bin/bash
mkdir -p /var/tmp/ft001
exec >> /var/tmp/ft001/samples.log
FMT='{{.Id}} {{.State.Status}} {{.State.StartedAt}} {{.RestartCount}} {{with index .Config.Labels "nca.alloc"}}{{.}}{{else}}-{{end}} {{with index .Config.Labels "nca.op"}}{{.}}{{else}}-{{end}} {{with index .Config.Labels "nca.generation"}}{{.}}{{else}}-{{end}} {{with index .Config.Labels "nca.allocated_at"}}{{.}}{{else}}-{{end}} ip={{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}| {{.Name}}'
while :; do
  ts=$(date +%s.%N)
  ids=$(docker ps -aq --no-trunc 2>/dev/null)
  n=0
  if [ -n "$ids" ]; then
    out=$(docker inspect -f "$FMT" $ids 2>/dev/null)
    n=$(printf '%s\n' "$out" | grep -c .)
    printf '%s\n' "$out" | sed "s/^/R $ts /"
  fi
  echo "E $ts $(date +%s.%N) $n"
  ns=$(date +%N)
  sleep "0.$(printf '%09d' $(( (1000000000 - 10#$ns) % 1000000000 )))"
done
'''

EVENTS = ("#!/bin/bash\nmkdir -p /var/tmp/ft001\nexec docker events --format '{{json .}}' --filter type=container "
          + " ".join(f"--filter event={a}" for a in EVENT_ACTIONS) + " >> /var/tmp/ft001/events.jsonl 2>&1\n")
IMAGE_EVENTS = "#!/bin/bash\nmkdir -p /var/tmp/ft001\nexec docker events --format '{{json .}}' --filter type=image >> /var/tmp/ft001/images.jsonl 2>&1\n"

# probe.sh TARGETS OUT PROXY DEADLINE HOST: once per second an HTTP GET to every pod address in TARGETS (one URL
# per line) and, when PROXY is 1, one request through the ingress proxy of this machine.
PROBE = r'''#!/bin/bash
T=$1; O=$2; PROXY=$3; DL=$4; HOST=$5
mapfile -t URLS < "$T"
while :; do
  ts=$(date +%s.%N)
  [ "${ts%.*}" -ge "$DL" ] && break
  ARGS=(); for u in "${URLS[@]}"; do ARGS+=(-o /dev/null "$u"); done
  ( curl -s --parallel --parallel-immediate -m 2 -w "T $ts %{url} %{http_code} %{time_total}\n" "${ARGS[@]}" >> "$O" 2>/dev/null ) &
  if [ "$PROXY" = 1 ]; then
    ( curl -s -m 2 -o /dev/null -H "Host: $HOST" -w "P $ts proxy %{http_code} %{time_total}\n" http://127.0.0.1/ >> "$O" 2>/dev/null ) &
  fi
  ns=$(date +%N)
  sleep "0.$(printf '%09d' $(( (1000000000 - 10#$ns) % 1000000000 )))"
done
wait
'''

# watch.sh OUT: once per second whether any daemon process, listener or socket exists, and what systemd says.
WATCH = r'''#!/bin/bash
O=$1
while :; do
  ts=$(date +%s.%N)
  p1=$(pgrep -x nca | wc -l)
  p2=$(pgrep -f '^/usr/local/bin/nca daemon' | wc -l)
  u=$(systemctl show nca -p MainPID -p ActiveState -p SubState -p NRestarts -p Result 2>/dev/null | tr '\n' ' ')
  l=$(ss -Hltn 'sport = :7400' | wc -l)
  if [ -S /run/nca/nca.sock ]; then s=1; else s=0; fi
  echo "D $ts nca_procs=$p1 daemon_cmd=$p2 listen7400=$l sock=$s $u" >> "$O"
  ns=$(date +%N)
  sleep "0.$(printf '%09d' $(( (1000000000 - 10#$ns) % 1000000000 )))"
done
'''

# trigger.sh MODE METHOD ...: waits for its trigger, sends the kill, then prints a snapshot of every container
# and image. MODE now | ss THRESH REGISTRY_IP | ev ACTION NAME_REGEX N. METHOD kill9 | systemctl. DRY=1 sends nothing.
TRIGGER = r'''#!/bin/bash
MODE=$1; METHOD=$2; shift 2
PID=$(systemctl show nca -p MainPID --value)
fire() {
  t0=$(date +%s.%N)
  if [ "$DRY" = 1 ]; then :
  elif [ "$METHOD" = systemctl ]; then systemctl kill -s KILL nca
  else kill -9 "$PID"; fi
  t1=$(date +%s.%N)
  echo "KILL $t0 $t1 $PID $METHOD dry=${DRY:-0}"
  echo "SNAP $(date +%s.%N)"
  docker ps -a --no-trunc --format 'C {{.ID}} {{.Names}} {{.State}} {{.Label "nca.generation"}} {{.Label "nca.alloc"}}'
  docker images --format 'I {{.Repository}}:{{.Tag}} {{.ID}}'
  echo "SNAP_END $(date +%s.%N)"
}
case $MODE in
  now)
    echo "READY $(date +%s.%N)"
    fire ;;
  ss)
    THRESH=$1; REG=$2
    sumb() { ss -Htin dst "$REG" dport = :5000 2>/dev/null | grep -o 'bytes_received:[0-9]*' | awk -F: '{s+=$2; n++} END{print s+0, n+0}'; }
    read base _ < <(sumb)
    echo "READY $(date +%s.%N) base=$base"
    end=$((SECONDS+150))
    while [ $SECONDS -lt $end ]; do
      read cur n < <(sumb)
      d=$((cur-base))
      [ "$d" -gt 0 ] && echo "SS $(date +%s.%N) delta=$d conns=$n"
      if [ "$d" -ge "$THRESH" ]; then echo "TRIGGER $(date +%s.%N) delta=$d"; fire; exit 0; fi
      sleep 0.02
    done
    echo "TIMEOUT $(date +%s.%N)"; exit 3 ;;
  cursor)
    TH=$1
    cur() { nca --json status 2>/dev/null | grep -o '"view_cursor": *[0-9]*' | grep -o '[0-9]*$'; }
    base=$(cur)
    echo "READY $(date +%s.%N) base=$base"
    end=$((SECONDS+120))
    while [ $SECONDS -lt $end ]; do
      c=$(cur)
      echo "CUR $(date +%s.%N) $c"
      if [ -n "$c" ] && [ $((c-base)) -ge "$TH" ]; then echo "TRIGGER $(date +%s.%N) delta=$((c-base))"; fire; exit 0; fi
    done
    echo "TIMEOUT $(date +%s.%N)"; exit 3 ;;
  ev)
    ACTION=$1; RE=$2; N=$3
    exec 3< <(timeout 150 docker events --filter type=container --filter event="$ACTION" --format '{{.TimeNano}} {{.Action}} {{.Actor.Attributes.name}} {{.ID}}')
    sleep 0.4
    echo "READY $(date +%s.%N)"
    k=0
    while read -r -u 3 line; do
      name=$(echo "$line" | awk '{print $3}')
      if [[ "$name" =~ $RE ]]; then
        k=$((k+1)); echo "EV $(date +%s.%N) $line"
        if [ "$k" -ge "$N" ]; then echo "TRIGGER $(date +%s.%N)"; fire; pkill -f "docker events --filter type=container --filter event=$ACTION" ; exit 0; fi
      fi
    done
    echo "TIMEOUT $(date +%s.%N)"; exit 3 ;;
esac
'''


def parse_trigger(text):
    """The lines of trigger.sh as a dict: ready, triggers, ss samples, event matches, kill times, snapshot."""
    out = {"ss": [], "cur": [], "ev": [], "snap": [], "images": [], "ready": None, "trigger": None, "kill": None, "snap_at": None, "timeout": False}
    for line in text.splitlines():
        p = line.split()
        if not p:
            continue
        if p[0] == "READY":
            out["ready"] = float(p[1])
        elif p[0] == "SS":
            out["ss"].append((float(p[1]), int(p[2].split("=")[1]), int(p[3].split("=")[1])))
        elif p[0] == "CUR" and len(p) == 3:
            out["cur"].append((float(p[1]), int(p[2])))
        elif p[0] == "EV":
            out["ev"].append({"seen": float(p[1]), "event_ns": int(p[2]), "action": p[3], "name": p[4], "id": p[5]})
        elif p[0] == "TRIGGER":
            out["trigger"] = float(p[1])
        elif p[0] == "KILL":
            out["kill"] = {"t_before": float(p[1]), "t_after": float(p[2]), "pid": p[3], "method": p[4], "dry": p[5] == "dry=1"}
        elif p[0] == "SNAP":
            out["snap_at"] = float(p[1])
        elif p[0] == "C" and len(p) >= 5:
            out["snap"].append({"id": p[1], "name": p[2], "state": p[3], "generation": p[4], "alloc": p[5] if len(p) > 5 else "-"})
        elif p[0] == "I":
            out["images"].append(p[1])
        elif p[0] == "TIMEOUT":
            out["timeout"] = True
    return out


def opened(path):
    for suffix, fn in (("", open), (".gz", gzip.open)):
        if os.path.exists(path + suffix):
            return fn(path + suffix, "rt")
    raise FileNotFoundError(path)


def load_samples(path):
    """samples.log of a machine as {timestamp string: [row dicts]} and {timestamp string: (end, count)}."""
    samples, footers = {}, {}
    with opened(path) as f:
        for line in f:
            p = line.split()
            if not p:
                continue
            if p[0] == "R" and len(p) == 12:
                samples.setdefault(p[1], []).append({
                    "id": p[2], "state": p[3], "started_at": p[4], "restart_count": p[5], "alloc": p[6], "op": p[7],
                    "generation": p[8], "allocated_at": p[9], "ip": p[10][3:].rstrip("|"), "name": p[11]})
            elif p[0] == "E" and len(p) == 4:
                footers[p[1]] = (float(p[2]), int(p[3]))
                samples.setdefault(p[1], [])
    return samples, footers


def is_watched(r):
    return r["alloc"].startswith(WATCHED_APPS) or r["op"] in PROXY_OPS


def landed(kind, rec, trig, burst=None, events_before=None):
    """Did the kill land inside its activity? Returns (bool, facts) from the raw trigger output of the round.
    rec carries the app names and the timing the host recorded; trig is parse_trigger(trigger.out)."""
    facts = {}
    k = trig.get("kill")
    if not k or k["dry"] and not rec.get("dry"):
        return False, {"reason": "no kill"}
    tk = k["t_before"]
    snap = trig["snap"]
    m = rec["machine"]
    if kind == "idle":
        quiet = tk - rec.get("last_write_at", 0)
        facts = {"seconds_since_last_api_write": round(quiet, 1), "container_events_in_previous_10s": events_before}
        return quiet >= 10 and events_before == 0, facts
    if kind == "pull":
        deltas = [d for _, d, _ in trig["ss"]]
        last = trig["ss"][-1] if trig["ss"] else None
        facts = {"bytes_received_at_kill": deltas[-1] if deltas else None, "ss_samples": len(deltas),
                 "last_ss_to_kill_s": round(tk - last[0], 3) if last else None,
                 "image_present_at_kill": any(i.startswith(rec["pull_ref_local_name"]) for i in trig["images"]),
                 "app_containers_at_kill": sum(1 for c in snap if c["name"].startswith(f"nca-act-pull-{m}-"))}
        ok = bool(deltas) and deltas[-1] >= PULL_THRESHOLD and not facts["image_present_at_kill"] and facts["app_containers_at_kill"] == 0
        return ok, facts
    if kind == "start":
        mine = [c for c in snap if c["name"].startswith(f"nca-act-start-{m}-")]
        states = {}
        for c in mine:
            states[c["state"]] = states.get(c["state"], 0) + 1
        facts = {"activity_containers_at_kill": len(mine), "scale": START_SCALE, "states": states,
                 "trigger_event": trig["ev"][-1] if trig["ev"] else None}
        ok = len(mine) >= 1 and (states.get("created", 0) >= 1 or len(mine) < START_SCALE)
        return ok, facts
    if kind == "roll":
        mine = [c for c in snap if c["name"].startswith(f"nca-act-roll-{m}-")]
        g = {}
        for c in mine:
            g.setdefault(c["generation"], {}).setdefault(c["state"], 0)
            g[c["generation"]][c["state"]] += 1
        facts = {"containers_by_generation_and_state": g, "scale": ROLL_SCALE, "trigger_event": trig["ev"][-1] if trig["ev"] else None}
        g2 = sum(g.get("2", {}).values())
        # mid update: a container of the new generation exists and the old generation is not all gone
        ok = g2 >= 1 and sum(g.get("1", {}).values()) >= 1
        return ok, facts
    if kind == "burst":
        b = burst or {}
        cur = trig.get("cur", [])
        advancing = len(cur) >= 2 and cur[-1][1] > cur[-2][1]
        facts = {k_: b.get(k_) for k_ in ("ok_before_kill", "inflight_at_kill", "last_ok_before_kill_s", "errors_after_kill", "writes_total", "target")}
        facts.update({"view_cursor_samples": len(cur), "view_cursor_first": cur[0][1] if cur else None, "view_cursor_last": cur[-1][1] if cur else None,
                      "view_cursor_still_advancing_in_last_sample": advancing, "last_sample_to_kill_s": round(tk - cur[-1][0], 3) if cur else None})
        ok = b.get("ok_before_kill", 0) >= 20 and b.get("last_ok_before_kill_s") is not None and b["last_ok_before_kill_s"] <= 1.0
        if b.get("own_endpoint"):
            # a voter takes the writes itself: writes in flight at the kill are the proof
            ok = ok and b.get("inflight_at_kill", 0) >= 1
        else:
            # a worker takes no client writes: its applied view must have been advancing in its last sample
            ok = ok and bool(cur) and cur[-1][1] - cur[0][1] >= 20 and advancing
        return ok, facts
    return False, {"reason": f"unknown kind {kind}"}


def dump(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True, default=str)
