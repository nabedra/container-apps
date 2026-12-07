"""FT-010, FT-012 and FT-013 acceptance on the hosted three-machine fleet."""

import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from runtime_pull import (
    M2_PLACEMENT, app, assert_within, cached, cli, container, emit, events, label_m2,
    mode, mode_file, on, registry_trace, rows, spec, stalled, state,
)


MACHINES = ("m1", "m2", "m3")
SPREAD = {"strategy": "spread", "distinct_machines": True}
BACKEND = sys.argv[8]


def deploy(pods, placement, volumes=None):
    blueprint = {"apps": [{"name": app, "pods": pods, "placement": placement,
                          "volumes": volumes or []}]}
    on("m1", "sh", "-ec", "cat >/tmp/runtime-contracts.json", data=json.dumps(blueprint))
    cli("m1", "blueprint", "apply", "/tmp/runtime-contracts.json")


def row(pod, ordinal):
    return next((r for r in rows(pod) if r["instance"] == f"{app}/{pod}/{ordinal}"), None)


def running_on(pod, ordinal):
    holders = [(machine, cid) for machine in MACHINES
               if (cid := container(pod, ordinal, machine=machine))]
    assert len(holders) == 1, (pod, ordinal, holders)
    return holders[0]


def inspect(machine, cid, field):
    return on(machine, "docker", "inspect", "--format", field, cid).strip()


def command_fails(machine, *args):
    try:
        on(machine, *args)
    except subprocess.CalledProcessError:
        return True
    return False


def failed_retry():
    digest = stalled.split("@")[1]
    request = urllib.request.Request(
        f"http://{BACKEND}/v2/stall/manifests/{digest}", method="DELETE",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        assert response.status == 202
    with urllib.request.urlopen(f"http://{BACKEND}/v2/", timeout=10) as response:
        assert response.status == 200
    request = urllib.request.Request(f"http://{BACKEND}/v2/stall/manifests/1", method="HEAD")
    try:
        urllib.request.urlopen(request, timeout=10).close()
    except urllib.error.HTTPError as error:
        assert error.code == 404, error
    else:
        raise AssertionError("the fixture tag still exists after manifest deletion")

    pod = "retry"
    instance = f"{app}/{pod}/0"
    machine_id = label_m2()
    missing = stalled.replace("@", ":1@")
    assert command_fails("m2", "docker", "image", "inspect", missing)
    start = time.monotonic()
    deploy([spec(pod, missing, 1)], M2_PLACEMENT)
    assert_within(45, lambda: (allocation := row(pod, 0)) and allocation["status"] == "Failed",
                  "missing image did not put the allocated instance in Failed")
    original = row(pod, 0)
    identity = {field: original[field] for field in ("machine_id", "generation", "ip", "image_digest")}
    assert identity["image_digest"] == digest and identity["machine_id"] == machine_id
    emit("missing-tag-failed", identity=identity, absent_since=start, row=original)

    def failed_attempts():
        return [r["ts"] for r in registry_trace() if r["ts"] >= start
                and r["source"].endswith(".12") and r["status"] == 404
                and urllib.parse.urlsplit(r["path"]).path == f"/v2/stall/manifests/{digest}"]

    first = assert_within(15, failed_attempts, "the registry never saw the missing manifest")[0]
    while time.monotonic() < first + 300:
        current = row(pod, 0)
        assert current and current["status"] == "Failed"
        assert all(current[key] == value for key, value in identity.items())
        assert len(events("pod.failed", instance)) == 1
        time.sleep(5)

    attempts = []
    for stamp in failed_attempts():
        # A pull may issue HEAD and GET within one attempt. Network requests separated by
        # less than half the minimum backoff are one attempt.
        if not attempts or stamp - attempts[-1] >= 0.5:
            attempts.append(stamp)
    gaps = [b - a for a, b in zip(attempts, attempts[1:])]
    rounded = [round(gap) for gap in gaps]
    emit("retry-attempts", attempts=attempts, seconds=gaps, rounded_seconds=rounded)
    assert len(gaps) >= 16 and max(gaps) <= 22
    assert rounded[:5] == [1, 2, 4, 8, 16] and rounded == sorted(rounded), gaps

    pushed = subprocess.check_output(["docker", "push", f"{BACKEND}/stall:1"], text=True, timeout=120)
    assert f"digest: {digest}" in pushed, pushed
    restored_at = time.monotonic()
    assert_within(50, lambda: state(pod, 1, identity["machine_id"]), "retry did not return to Ready")
    ready = row(pod, 0)
    assert all(ready[key] == value for key, value in identity.items())
    failure = events("pod.failed", instance)
    assert len(failure) == 1
    assert container(pod, 0)
    emit("retry-ready", elapsed=time.monotonic() - restored_at, row=ready, failure=failure[0])


def cached_outage():
    pods = [("cache-a", cached), ("cache-b", stalled)]
    deploy([spec(pod, image, 2) for pod, image in pods], SPREAD)
    assert_within(90, lambda: all(state(pod, 2) for pod, _ in pods), "four cached pods not Ready")
    baseline = {(pod, ordinal): running_on(pod, ordinal)
                for pod, _ in pods for ordinal in range(2)}
    mode_file.write_text("outage\n")
    outage = time.monotonic()
    time.sleep(10)
    assert all(running_on(pod, ordinal) == holder for (pod, ordinal), holder in baseline.items())
    emit("registry-outage-running", running={f"{k[0]}/{k[1]}": v for k, v in baseline.items()})

    for pod, _ in pods:
        old = row(pod, 0)["generation"]
        started = time.monotonic()
        cli("m1", "pod", "restart", f"{app}/{pod}")
        assert_within(60, lambda: state(pod, 2) and all(r["generation"] > old for r in rows(pod)),
                      f"{pod} restart failed during registry outage")
        emit("cached-pod-restart-ready", pod=pod, elapsed=time.monotonic() - started)

        machine, cid = running_on(pod, 0)
        first_start = inspect(machine, cid, "{{.State.StartedAt}}")
        started = time.monotonic()
        on(machine, "docker", "kill", cid)
        assert_within(60, lambda: (current := container(pod, 0, machine=machine)) and
                      inspect(machine, current, "{{.State.StartedAt}}") != first_start and state(pod, 2),
                      f"{pod} did not recover from Docker kill during registry outage")
        emit("cached-kill-ready", pod=pod, elapsed=time.monotonic() - started)

    pod, image = pods[0]
    target, cid = running_on(pod, 0)
    machine_id = row(pod, 0)["machine_id"]
    # Clear the daemon's process memory, delete its container and retain only the Engine's
    # pinned cache entry. The current allocation must be re-created offline after startup.
    on(target, "systemctl", "stop", "nca", timeout=45)
    on(target, "docker", "rm", "-f", cid)
    on(target, "docker", "image", "inspect", image, "--format", "{{.Id}}")
    started = time.monotonic()
    on(target, "systemctl", "start", "nca", timeout=45)
    assert_within(60, lambda: (cid_after := container(pod, 0, machine=target)) and
                  cid_after != cid and state(pod, 2),
                  "restarted daemon did not recover from its preloaded digest while offline")
    emit("preloaded-cache-ready-after-daemon-restart", elapsed=time.monotonic() - started, target=target)

    while time.monotonic() < outage + 600:
        assert all(state(name, 2) for name, _ in pods)
        time.sleep(5)
    contacted = [r for r in registry_trace() if r["ts"] >= outage and r["action"] == "unavailable"]
    assert not contacted, contacted
    assert not any(events("pod.failed", f"{app}/{name}/{ordinal}")
                   for name, _ in pods for ordinal in range(2))
    emit("cache-positive", elapsed=time.monotonic() - outage, registry_requests=len(contacted))

    target, cid = running_on(pod, 0)
    on(target, "systemctl", "stop", "nca", timeout=45)
    on(target, "docker", "rm", "-f", cid)
    on(target, "docker", "image", "rm", "--force", image)
    assert command_fails(target, "docker", "image", "inspect", image)
    # Keep every data request unavailable and let the discovery ping succeed. This
    # lets the negative-control trace show the requested digest as well as the ping.
    mode_file.write_text("manifest-outage\n")
    negative = time.monotonic()
    on(target, "systemctl", "start", "nca", timeout=45)
    assert_within(60, lambda: (missing := row(pod, 0)) and missing["status"] == "Failed",
                  "evicted image never put its allocation in Failed")
    assert row(pod, 0)["machine_id"] == machine_id
    assert row(pod, 1)["status"] == "Ready" and state(pods[1][0], 2)
    digest = image.split("@")[1]
    requests = [r for r in registry_trace() if r["ts"] >= negative
                and r["action"] == "unavailable" and digest in r["path"]]
    assert requests and len({r["source"] for r in requests}) == 1, requests
    assert events("pod.failed", f"{app}/{pod}/0")
    emit("cache-eviction-control", requests=requests, target=target, failed=row(pod, 0))


def runtime_outage():
    persistent = spec("stateful", cached, 3)
    persistent["mounts"] = [{"volume": "data", "path": "/data"}]
    volumes = [{"name": "data", "type": "persistent", "scope": "pod", "size": "32Mi"}]
    deploy([persistent], SPREAD, volumes)
    assert_within(120, lambda: state("stateful", 3), "three stateful ordinals not Ready")
    target, victim = running_on("stateful", 2)
    previous = row("stateful", 2)
    machine_id = previous["machine_id"]
    cli("m1", "machine", "label", machine_id, "runtime-target=ft013")

    stateless = spec("stateless", cached, 2)
    stateless["placement"] = {"selector": {"labels": {"runtime-target": "ft013"}}}
    deploy([persistent, stateless], SPREAD, volumes)
    assert_within(90, lambda: state("stateless", 2, machine_id), "two stateless pods not on target")
    running = on(target, "docker", "ps", "--filter", "label=nca.alloc",
                 "--format", '{{.ID}} {{.Label "nca.alloc"}}')
    assert all(name in running for name in
               (f"{app}/stateful/2", f"{app}/stateless/0", f"{app}/stateless/1")), running
    victim_pid = inspect(target, victim, "{{.State.Pid}}")
    assert int(victim_pid) > 0
    emit("runtime-before-outage", target=target, machine_id=machine_id, running=running, victim=victim)

    # Stop socket activation as well as the service so a new Docker call cannot bring it back.
    on(target, "sh", "-ec", "systemctl stop docker.socket 2>/dev/null || true; systemctl stop docker.service",
       timeout=60)
    unavailable_at = time.monotonic()
    assert command_fails(target, "docker", "ps")
    on(target, "test", "!", "-e", f"/proc/{victim_pid}")
    cli("m1", "pod", "scale", f"{app}/stateful", "--replicas", "2")
    instance = f"{app}/stateful/2"
    assert_within(30, lambda: (held := row("stateful", 2)) and held["status"] == "Stopping",
                  "stateful stop intent was not visible")

    while time.monotonic() < unavailable_at + 120:
        held = row("stateful", 2)
        assert held and held["status"] == "Stopping"
        assert all(held[key] == previous[key] for key in ("machine_id", "generation", "ip"))
        assert not events("pod.stopped", instance)
        assert cli(target, "machines", "get", machine_id)["reachable"]
        assert all(not container("stateful", 2, machine=other) for other in MACHINES if other != target)
        time.sleep(4)
    assert command_fails(target, "docker", "ps")
    assert not events("pod.stopped", instance)
    emit("runtime-outage-held", elapsed=time.monotonic() - unavailable_at, row=held, releases=0)

    on(target, "sh", "-ec", "systemctl start docker.socket 2>/dev/null || true; systemctl start docker.service",
       timeout=60)
    released = assert_within(60, lambda: events("pod.stopped", instance),
                             "confirmed stop did not arrive after the runtime recovered")
    assert len(released) == 1 and released[0]["data"]["machine"] == machine_id
    assert_within(60, lambda: row("stateful", 2) is None and state("stateful", 2),
                  "stateful row was not released after real removal")
    assert not container("stateful", 2, all_states=True, machine=target)
    emit("runtime-release-after-recovery", release=released[0])


if __name__ == "__main__":
    {"failed-retry": failed_retry, "cached-outage": cached_outage,
     "runtime-outage": runtime_outage}[mode]()
