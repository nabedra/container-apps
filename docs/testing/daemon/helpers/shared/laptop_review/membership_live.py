#!/usr/bin/env python3
"""Verify ordinary enrollment events and graceful leave through the stock CLI."""

import argparse
import json
import subprocess
import time

from concurrency_live import emit


def command(prefix, node, *args, input=None):
    p = subprocess.run(
        ["docker", "exec", "-i", f"{prefix}-m{node}", "nca", "--json", *args],
        capture_output=True, check=True, text=True, timeout=16, input=input,
    )
    return json.loads(p.stdout)


def members(prefix, node):
    return command(prefix, node, "machines", "list")["items"]


def poll(inspect, valid, cap):
    until = time.monotonic() + cap
    observation = None
    while time.monotonic() < until:
        try:
            observation = inspect()
            if valid(observation):
                return observation
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            pass
        time.sleep(0.25)
    raise RuntimeError(f"membership check exceeded {cap}s: {observation}")


def machine_at(rows, host):
    return next(row for row in rows if row["info"]["advertise"] == f"{host}:7400")


def enrollment_events(prefix, node, machine):
    events = command(prefix, node, "events", "list", "--types", "machine.joined,machine.left")["items"]
    return [event for event in events if event["data"].get("machine") == machine]


def join_leave(prefix, departing_host):
    original = poll(lambda: command(prefix, 1, "cluster", "status"),
                    lambda status: status["leader"] and len(status["voters"]) == 3, 35)
    admitted = machine_at(members(prefix, 1), departing_host)["id"]
    survivors = (1, 2, 3)
    before = {node: enrollment_events(prefix, node, admitted) for node in survivors}
    prior_join_visible = all([event["type"] for event in events] == ["machine.joined"] for events in before.values())
    started = time.monotonic()
    command(prefix, 1, "machine", "leave", admitted)
    after = poll(
        lambda: {node: enrollment_events(prefix, node, admitted) for node in survivors},
        lambda reports: all(any(event["type"] == "machine.left" for event in report) for report in reports.values()),
        19,
    )
    view = {node: [r["id"] for r in members(prefix, node)] for node in survivors}
    assert all(admitted not in rows and len(rows) == 3 for rows in view.values()), view
    elapsed = time.monotonic() - started
    exact_history = prior_join_visible and all([event["type"] for event in report] == ["machine.joined", "machine.left"]
                                              for report in after.values())
    emit(row="COO-001", result="observed" if exact_history else "incomplete", departed=admitted,
         before=before, after=after, views=view,
         elapsed_after_leave_request_s=elapsed)
    current = [command(prefix, node, "cluster", "status")["voters"] for node in survivors]
    emit(row="COR-018", result="observed", departed=admitted, departed_voter=admitted in original["voters"],
         voter_lists_unchanged=all(set(voters) == set(original["voters"]) for voters in current),
         removed_from_all_three_views=True,
         departed_host_still_active=inspect_node(prefix, int(departing_host.rsplit(".", 1)[1]) - 10,
                                                 "uname", "-s") == "Linux",
         elapsed_after_leave_request_s=elapsed)


def shell(*args, timeout=16):
    result = subprocess.run(args, capture_output=True, check=True, text=True, timeout=timeout)
    return result.stdout.strip()


def inspect_node(prefix, node, *args):
    return shell("docker", "exec", f"{prefix}-m{node}", *args)


def ready_node(prefix, node):
    return inspect_node(prefix, node, "systemctl", "is-active", "nca") == "active"


def host(node):
    return f"172.31.226.{10 + node}"


def prepare_node(prefix, node, binary):
    name = f"{prefix}-m{node}"
    if node == 5:
        shell("docker", "start", name, timeout=17)
    else:
        shell("docker", "run", "--detach", "--name", name, "--privileged", "--cgroupns=private",
              "--tmpfs", "/run", "--tmpfs", "/run/lock", "--tmpfs", "/tmp",
              "--volume", f"{name}-docker:/var/lib/docker", "--volume", "/lib/modules:/lib/modules:ro",
              "--network", f"{prefix}-net", "--ip", host(node), "--cpus", "2", "--memory", "2g",
              "nca-review-perf-rollout-machine:1", timeout=17)
        poll(lambda: inspect_node(prefix, node, "docker", "info", "--format", "{{.ServerVersion}}"), bool, 35)
        shell("docker", "cp", binary, f"{name}:/usr/local/bin/nca")
        inspect_node(prefix, node, "nca", "install")
    poll(lambda: ready_node(prefix, node), bool, 30)
    return inspect_node(prefix, node, "sha256sum", "/usr/local/bin/nca").split()[0]


def join(prefix, peer, node):
    prior = command(prefix, peer, "cluster", "status")
    peer_id = machine_at(members(prefix, peer), host(peer))["id"]
    token = command(prefix, peer, "token", "create", "--scope", "join", "--ttl", "5m", "--max-uses", "1")["token"]
    command(prefix, node, "join", "--peer", f"{host(peer)}:7400", "--token-stdin",
            "--advertise", f"{host(node)}:7400", input=token)

    def row():
        return next((row for row in members(prefix, peer) if row["info"]["advertise"] == f"{host(node)}:7400"), None)

    admitted = poll(row, lambda candidate: candidate and candidate["status"] == "ready", 39)
    emit(row="COR-010", result="observed", admitted=admitted["id"],
         peer=peer_id, peer_was_leader=peer_id == prior["leader"], advertise=admitted["info"]["advertise"],
         joined=admitted["joined"], block=admitted["block"])
    return admitted


def position(prefix, node):
    return inspect_node(prefix, node, "sqlite3", "-readonly", "/var/lib/nca/state.db",
                        "SELECT log_idx FROM applied WHERE id=1")


def replace_voter(prefix, through, departures, standby_nodes):
    status = command(prefix, through, "cluster", "status")
    deployed = members(prefix, through)
    voters = set(status["voters"])
    departure = machine_at(deployed, host(departures))
    assert departure["id"] in voters and len(voters) == 3 and not departure["instances"], (status, departure)
    standbys = [machine_at(deployed, host(node)) for node in standby_nodes]
    assert all(row["id"] not in voters and row["status"] == "ready" for row in standbys), standbys
    target_position = position(prefix, through)
    poll(lambda: [position(prefix, node) for node in standby_nodes],
         lambda positions: all(p.isdecimal() and int(p) >= int(target_position) for p in positions), 30)

    begin = time.monotonic()
    command(prefix, through, "machine", "leave", departure["id"])

    def inspect():
        current = command(prefix, through, "cluster", "status")
        current["member_ids"] = [row["id"] for row in members(prefix, through)]
        return current

    promoted = {row["id"] for row in standbys}

    def done(current):
        return (len(current["voters"]) == 3 and departure["id"] not in current["voters"]
                and departure["id"] not in current["member_ids"] and bool(set(current["voters"]) & promoted))

    last = None
    while time.monotonic() - begin <= 30:
        last = inspect()
        if done(last):
            break
        time.sleep(0.25)
    elapsed = time.monotonic() - begin
    emit(phase="voter_leave", result="observed" if last and done(last) and elapsed <= 30 else "incomplete",
         departing=departure["id"], departed_leader=departure["id"] == status["leader"],
         before=status, after=last, caught_up_position=target_position, elapsed_after_request_s=elapsed)
    if not last or not done(last):
        raise RuntimeError("departure and standby promotion failed to settle within thirty seconds")
    return status, last, elapsed


def full(prefix, binary):
    try:
        join_leave(prefix, host(4))
    except Exception as error:
        emit(row="COO-001", result="incomplete", error=repr(error))
    poll(lambda: members(prefix, 2), lambda rows: len(rows) == 3, 10)
    shell("docker", "stop", "-t", "3", f"{prefix}-m4")
    assert prepare_node(prefix, 5, binary) == inspect_node(prefix, 2, "sha256sum", "/usr/local/bin/nca").split()[0]
    fourth = join(prefix, 2, 5)
    assert len(members(prefix, 2)) == 4
    before, after, elapsed = replace_voter(prefix, through=2, departures=1, standby_nodes=(5,))
    shell("docker", "stop", "-t", "3", f"{prefix}-m1")
    revision = command(prefix, 2, "cluster", "status")["revision"]
    blueprint = '{"apps":[{"name":"dec07-after-init-leave","env":{"FIXTURE_MARKER":"after-removal"}}]}'
    command(prefix, 2, "blueprint", "apply", "/dev/stdin", input=blueprint)
    read = command(prefix, 3, "cluster", "status")
    assert read["revision"] > revision, read
    sha = prepare_node(prefix, 6, binary)
    fifth = join(prefix, 3, 6)
    assert command(prefix, 6, "cluster", "status")["id"] == before["id"]
    emit(row="COO-019", result="observed", before=before, after=after, after_write=read,
         init_death_after_graceful_leave=True, replacement=fourth["id"], joined_machine=fifth["id"],
         joined_after_departure_tls_peer=host(3), sha256=sha, elapsed_after_leave_s=elapsed)

    assert prepare_node(prefix, 7, binary) == sha
    seventh = join(prefix, 3, 7)
    assert len(members(prefix, 2)) == 5
    all_five = (2, 3, 5, 6, 7)
    replicated = poll(lambda: {node: position(prefix, node) for node in all_five},
                      lambda positions: all(p.isdecimal() for p in positions.values()), 20)
    view = command(prefix, 3, "cluster", "status")
    assert len(view["voters"]) == 3, view
    emit(row="COO-012", result="observed", member_count=view["machines"],
         voters=view["voters"], replicated_positions=replicated)
    leader = command(prefix, 3, "cluster", "status")["leader"]
    current_members = members(prefix, 3)
    departing = next(node for node in (2, 3, 5) if machine_at(current_members, host(node))["id"] == leader)
    through = 3 if departing == 2 else 2
    first, last, elapsed = replace_voter(prefix, through, departing, (6, 7))
    emit(row="COO-014", result="observed" if elapsed <= 30 else "incomplete",
         initial=first, final=last, joined=seventh["id"], elapsed_after_request_s=elapsed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--departing-host")
    modes.add_argument("--full-binary")
    args = parser.parse_args()
    started = time.monotonic()
    try:
        if args.full_binary:
            full(args.prefix, args.full_binary)
        else:
            join_leave(args.prefix, args.departing_host)
    finally:
        emit(total_elapsed_s=time.monotonic() - started)


if __name__ == "__main__":
    main()
