"""FT-014 live acceptance and a blocking, unbounded-pull negative control."""

import json
from pathlib import Path
import subprocess
import sys
import time


mode, prefix, cached, stalled, mode_path, trace_path, reconcile = sys.argv[1:8]
mode_file = Path(mode_path)
trace_file = Path(trace_path)
reconcile = float(reconcile)
app = "runtime-fault"
M2_PLACEMENT = {"selector": {"labels": {"runtime-review-target": "m2"}}}


def emit(event, **details):
    print(json.dumps({"ts": time.monotonic(), "event": event, **details}), flush=True)


def on(machine, *args, data=None, timeout=8):
    return subprocess.run(
        ["docker", "exec", "-i", f"{prefix}-{machine}", *args],
        input=data, text=True, timeout=timeout, check=True, stdout=subprocess.PIPE,
    ).stdout


def cli(machine, *args, data=None):
    response = on(machine, "nca", "--json", *args, data=data)
    return json.loads(response) if response else None


def items(result):
    return result if isinstance(result, list) else result["items"]


def rows(pod):
    return items(cli("m1", "pod", "get", f"{app}/{pod}")["instances"])


def state(pod, expected, machine_id=None):
    allocations = rows(pod)
    return (len(allocations) == expected
            and all(a["status"] == "Ready" and
                    (machine_id is None or a["machine_id"] == machine_id) for a in allocations))


def events(kind, instance):
    return [e for e in items(cli("m1", "events", "list", "--types", kind))
            if e.get("data", {}).get("instance") == instance]


def label_m2():
    machine = next(m for m in items(cli("m1", "machines", "list")) if m["info"]["hostname"] == "m2")
    cli("m1", "machine", "label", machine["id"], "runtime-review-target=m2")
    return machine["id"]


def container(pod, ordinal, all_states=False, machine="m2"):
    args = ["docker", "ps"]
    if all_states:
        args.append("--all")
    return on(machine, *args, "--filter", f"label=nca.alloc={app}/{pod}/{ordinal}",
              "--format", "{{.ID}}").strip()


def within(deadline, condition):
    while time.monotonic() <= deadline:
        try:
            result = condition()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            # A deliberately restarted daemon or Engine can be briefly unavailable.
            result = None
        if result:
            return result
        time.sleep(0.25)
    return None


def assert_within(seconds, condition, message):
    result = within(time.monotonic() + seconds, condition)
    assert result, message
    return result


def registry_trace():
    if not trace_file.exists():
        return []
    return [json.loads(line) for line in trace_file.read_text().splitlines() if line.endswith("}")]


def stalled_requests():
    action = "silent" if mode.startswith("silent") else "stall"
    return [r for r in registry_trace() if r["action"] == action and r["source"].endswith(".12")]


def spec(name, image, replicas):
    return {"name": name, "image": image, "replicas": replicas,
            "command": ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"],
            "lifecycle": {"grace_period": "2s"}}


def stalled_pull():
    if mode not in ("candidate", "blocked", "silent", "silent-blocked"):
        raise SystemExit(f"unknown runtime pull case {mode}")

    machine_id = label_m2()
    blueprint = {"apps": [{"name": app, "placement": M2_PLACEMENT,
                          "pods": [spec("a-stall", stalled, 0), spec("b-cache", cached, 1),
                                   spec("c-stop", cached, 1)]}]}
    on("m1", "sh", "-ec", "cat >/tmp/runtime-pull.json", data=json.dumps(blueprint))
    cli("m1", "blueprint", "apply", "/tmp/runtime-pull.json")
    assert_within(90, lambda: state("b-cache", 1, machine_id) and state("c-stop", 1, machine_id),
                  "both cached fixture pods must be Ready before injection")
    assert container("b-cache", 0) and container("c-stop", 0)
    assert rows("c-stop")[0]["machine_id"] == machine_id
    emit("fixture-ready", machine_id=machine_id, reconcile_seconds=reconcile)

    mode_file.write_text("silent\n" if mode.startswith("silent") else "stall\n")
    issued_pull = time.monotonic()
    cli("m1", "pod", "scale", f"{app}/a-stall", "--replicas", "1")
    first = assert_within(60, stalled_requests, "m2 never requested a stalled blob")[0]
    assert rows("a-stall")[0]["machine_id"] == machine_id
    previous = container("c-stop", 0)
    assert previous, "docker ps must list the victim immediately before scale-down"
    emit("stall-confirmed", issued_at=issued_pull, accepted_at=first["ts"], victim=previous,
         image=stalled, cached_image=cached)

    started_at = time.monotonic()
    cli("m1", "pod", "scale", f"{app}/b-cache", "--replicas", "2")
    stopped_at = time.monotonic()
    cli("m1", "pod", "scale", f"{app}/c-stop", "--replicas", "0")
    assert stopped_at - first["ts"] <= 10
    emit("scale-accepted", start_at=started_at, stop_at=stopped_at)

    deadline_start = started_at + reconcile + 10
    deadline_stop = stopped_at + reconcile + 10
    ready_at = removed_at = None
    while time.monotonic() <= max(deadline_start, deadline_stop):
        if ready_at is None and container("b-cache", 1) and state("b-cache", 2, machine_id):
            ready_at = time.monotonic()
            emit("cached-ready", elapsed=ready_at - started_at)
        if removed_at is None and not container("c-stop", 0, all_states=True) and events(
                "pod.stopped", f"{app}/c-stop/0"):
            removed_at = time.monotonic()
            emit("stop-confirmed", elapsed=removed_at - stopped_at)
        if ready_at is not None and removed_at is not None:
            break
        time.sleep(0.25)

    assert len(items(cli("m2", "machines", "list"))) == 3, "m2 must serve a voter API during the stall"
    assert state("a-stall", 1, machine_id) is False
    assert not events("pod.failed", f"{app}/a-stall/0")
    if mode.endswith("blocked"):
        assert ready_at is None and removed_at is None, (ready_at, removed_at)
        assert container("c-stop", 0) == previous
        emit("blocking-control-detected", ready_at=ready_at, removed_at=removed_at)
        raise SystemExit(0)

    assert ready_at is not None and ready_at <= deadline_start, "cached start exceeded its deadline"
    assert removed_at is not None and removed_at <= deadline_stop, "stop exceeded its deadline"

    failed = within(first["ts"] + 360, lambda: events("pod.failed", f"{app}/a-stall/0"))
    assert failed and len(failed) == 1, "expected exactly one stalled-pull failure"
    abandoned = time.monotonic() - first["ts"]
    assert 300 <= abandoned <= 360, f"abandonment observed at {abandoned}s"
    emit("stalled-pull-abandoned", elapsed=abandoned, committed=failed[0])


    def retry():
        # Docker can fetch several blobs in parallel during one attempt. A later group
        # only counts as a retry after the first connection has timed out.
        return next((r for r in stalled_requests() if r["ts"] >= first["ts"] + 300), None)


    second = assert_within(30, retry, "abandoned pull never retried on m2")
    assert second["ts"] <= first["ts"] + 360
    emit("stalled-pull-retried", accepted_at=second["ts"], elapsed=second["ts"] - first["ts"])

    mode_file.write_text("healthy\n")
    assert state("b-cache", 2, machine_id)
    assert not container("c-stop", 0, all_states=True)
    emit("passed")


if __name__ == '__main__':
    stalled_pull()
