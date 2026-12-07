"""Ordinary controlled member, proxy and quorum faults on the owned laptop fleet."""

from contextlib import contextmanager
import http.client
import json
import os
import subprocess
import sys
import time

from fault_followup import MACHINES, HOSTS, ROOT, CLI, SOURCE, TAG, append, changed, local_status, refresh_quorum
from followup import PREFIX, connect, create_token, credential, firewall, items, run, stamp, vm, wait_for

import nabedra_container_apps as nca


ATTEMPT = int(os.environ.get("NCA_FT_MEMBER_ATTEMPT", "1"))
MEMBER = PREFIX + "-ft-member-" + str(ATTEMPT)
ADDRESS = f"172.31.227.{14+ATTEMPT}"


@contextmanager
def enrolled_member():
    previous = {row["id"] for row in items("/v1/machines")}
    member_id = None
    run("docker", "run", "-d", "--name", MEMBER, "--hostname", "ft-member",
        "--privileged", "--cgroupns=private", "--cpus", "2", "--memory", "2g",
        "--network", PREFIX + "-net", "--ip", ADDRESS, "--tmpfs", "/run", "--tmpfs", "/run/lock",
        "--tmpfs", "/tmp", "-v", "/lib/modules:/lib/modules:ro",
        "-v", f"{ROOT / 'images.tar'}:/opt/stock-fixture-images.tar:ro",
        "-v", f"{MEMBER}-docker:/var/lib/docker", "nca-review-perf-rollout-machine:1")
    try:
        wait_for(lambda: not vm(MEMBER, "systemctl", "is-active", "--quiet", "multi-user.target",
                                check=False).returncode, seconds=38, pause=0.4, label="member systemd startup")
        wait_for(lambda: not vm(MEMBER, "docker", "info", "--format", "{{.ServerVersion}}",
                                check=False).returncode, seconds=30, pause=0.4, label="member container engine")
        imported = vm(MEMBER, "docker", "load", "-i", "/opt/stock-fixture-images.tar", timeout=55, check=False)
        assert imported.returncode == 0, "inner image import: " + imported.stderr.decode(errors="replace")[:400]
        run("docker", "cp", str(CLI), f"{MEMBER}:/usr/local/bin/nca")
        vm(MEMBER, "nca", "install", timeout=40)
        with connect() as admin:
            with credential(admin, "join", expires_in="10m", max_uses=1) as token:
                vm(MEMBER, "nca", "join", "--peer", f"{HOSTS[0]}:7400", "--token-stdin",
                   "--advertise", f"{ADDRESS}:7400", "--ingress", data=(token.token+"\n").encode(), timeout=40)
                state = wait_for(lambda: next((row for row in items("/v1/machines") if row["id"] not in previous), None),
                                 seconds=20, label="committed member identity")
                member_id = state["id"]
                assert member_id not in admin.status().voters
                machine = admin.machines.get(member_id)
                machine.update_labels({**machine.labels, "fault-followup": TAG, "ingress": "true"})
            yield admin, member_id
    finally:
        if member_id:
            try:
                with connect() as owner:
                    owner.machines.get(member_id).leave()
            except nca.ContainerAppsError:
                pass
        run("docker", "stop", "-t", "4", MEMBER, check=False)


def outer_http(host, domain):
    connection = http.client.HTTPConnection(host, 80, timeout=3)
    try:
        connection.request("GET", "/", headers={"Host": domain})
        response = connection.getresponse()
        return response.status, response.read()
    except OSError:
        return None, b""
    finally:
        connection.close()


def engine_instances(machine, application):
    listing = vm(machine, "docker", "ps", "-q", "--filter", f"label=nca.app={application}").stdout.split()
    if not listing:
        # Older daemon builds label only the allocated identity, not the app.
        listing = vm(machine, "docker", "ps", "-q").stdout.split()
    if not listing:
        return {}
    rows = json.loads(vm(machine, "docker", "inspect", *(part.decode() for part in listing)).stdout)
    active = {}
    for row in rows:
        labels = row.get("Config", {}).get("Labels") or {}
        allocation = labels.get("nca.alloc", "")
        if allocation.startswith(application+"/"):
            active[allocation] = {"id": row["Id"], "started": row["State"]["StartedAt"],
                                  "generation": labels.get("nca.generation"),
                                  "ips": sorted(n["IPAddress"] for n in row["NetworkSettings"]["Networks"].values())}
    return active


def proxy_identity(machine):
    output = vm(machine, "docker", "ps", "-q", "--filter", "ancestor=caddy:2.10.2").stdout.split()
    return [part.decode() for part in output]


def member_cache(admin):
    name = TAG + "-cache"
    domain = f"{name}.test"
    member = nca.Placement(selector=nca.MachineSelector(labels={"fault-followup": TAG}))
    specs = [nca.Pod("web", "nginx:stable-alpine", placement=member, ports=[80],
                     resources=nca.Resources(cpu=0.15, memory="64Mi"),
                     readiness=nca.HealthCheck.http("/", port=80, interval="1s", timeout="1s")),
             nca.Pod("client", "busybox:stable", placement=member, command=["sleep", "420"],
                     resources=nca.Resources(cpu=0.1, memory="24Mi"))]
    blueprint = nca.Blueprint(apps=[nca.App(name, pods=specs, routes=[nca.Route("http", domain, "web:80", https=False)])])
    admin.apply(blueprint)
    try:
        rows = wait_for(lambda: (rows if len(rows := engine_instances(MEMBER, name)) == 2 else None),
                        seconds=80, label="both member workload containers running")
        client = rows[f"{name}/client/0"]
        service = rows[f"{name}/web/0"]
        route = wait_for(lambda: (answer if (answer := outer_http(ADDRESS, domain))[0] == 200 else None),
                         seconds=27, label="approved HTTP route through the member")
        old_proxy = proxy_identity(MEMBER)
        assert old_proxy
        before_kill = time.monotonic()
        vm(MEMBER, "systemctl", "kill", "--signal=KILL", "nca")
        vm(MEMBER, "systemctl", "stop", "nca")
        try:
            samples = [outer_http(ADDRESS, domain)[0] for _ in range(5)]
            same_containers = engine_instances(MEMBER, name) == rows
            same_proxy = proxy_identity(MEMBER) == old_proxy
        finally:
            vm(MEMBER, "systemctl", "start", "nca")
        healthy = refresh_quorum()
        before_rules = firewall(MEMBER)
        def dns(container):
            probe = vm(MEMBER, "docker", "exec", container, "nslookup", f"web.{name}.internal", check=False)
            facts = service["ips"]
            return {"exit": probe.returncode, "expected_addresses_observed": all(
                address.encode() in probe.stdout for address in facts)}

        before_lookup = dns(client["id"])
        def within_app():
            return vm(MEMBER, "docker", "exec", client["id"], "wget", "-q", "-T", "4", "-O", "/dev/null",
                      f"http://web.{name}.internal:80/", check=False).returncode

        before_allowed = within_app()
        try:
            changed(range(3), "stop")
            lost = time.monotonic()
            local = local_status(MEMBER)
            cached_lookup = dns(client["id"])
            allowed = within_app()
            same_policy = firewall(MEMBER) == before_rules
            route_without_voters = outer_http(ADDRESS, domain)[0]
            started = time.monotonic()
            vm(MEMBER, "docker", "stop", "-t", "1", client["id"])
            def replacement():
                row = engine_instances(MEMBER, name).get(f"{name}/client/0")
                return row if row and row["id"] != client["id"] else None
            restarted = wait_for(replacement, seconds=20, label="cached client restart without voters")
            restart_s = time.monotonic()-started
            resumed_lookup = dns(restarted["id"])
            return {"kill_interval_s": lost-before_kill, "container_ids_start_times_and_addresses_preserved": same_containers,
                    "ingress_proxy_identity_preserved": same_proxy, "route_http_during_daemon_stop": samples,
                    "route_baseline_body_nonempty": bool(route[1]), "initial_dns": before_lookup,
                    "cached_dns": cached_lookup, "dns_after_cached_restart": resumed_lookup,
                    "approved_same_app_http_before_loss_exit": before_allowed,
                    "approved_same_app_http_without_voters_exit": allowed, "unchanged_policy_dump": same_policy,
                    "http_route_without_voters": route_without_voters, "view_age_reported": local["view_age_reported"],
                    "local_status_during_loss": local, "same_cached_allocation_generation":
                        restarted["generation"] == client["generation"],
                    "replacement_s_after_container_stop_invocation": restart_s,
                    "quorum_before_loss": len(healthy[0]["voters"])}
        finally:
            changed(range(3), "start")
            refresh_quorum()
    finally:
        admin.apps.delete(name)


def surviving_routes(admin, member_id):
    name, domain = TAG + "-duplex", f"{TAG}-duplex.test"
    healthy_id = admin.status().voters[0]
    healthy_index = int(healthy_id, 16)-1
    healthy_node = admin.machines.get(healthy_id)
    member = admin.machines.get(member_id)
    old_healthy, old_member = dict(healthy_node.labels), dict(member.labels)
    healthy_node.update_labels({**old_healthy, "fault-pair": TAG, "ingress": "true"})
    member.update_labels({**old_member, "fault-pair": TAG, "ingress": "true"})
    pod = nca.Pod("web", "nginx:stable-alpine", replicas=2, ports=[80],
                  resources=nca.Resources(cpu=0.15, memory="64Mi"),
                  placement=nca.Placement(selector=nca.MachineSelector(labels={"fault-pair": TAG}),
                                          distinct_machines=True, strategy="spread"),
                  command=["sh", "-ec", "hostname > /usr/share/nginx/html/index.html; exec nginx -g 'daemon off;'"],
                  readiness=nca.HealthCheck.http("/", port=80, interval="1s", timeout="1s"))
    admin.apply(nca.Blueprint(apps=[nca.App(name, pods=[pod],
                                           routes=[nca.Route("http", domain, "web:80", https=False)])]))
    try:
        wait_for(lambda: len(engine_instances(MEMBER, name)) == 1
                 and len(engine_instances(MACHINES[healthy_index], name)) == 1,
                 seconds=100, label="route backend running on each distinct machine")
        survivor = HOSTS[healthy_index]
        wait_for(lambda: outer_http(ADDRESS, domain)[0] == 200 and outer_http(survivor, domain)[0] == 200,
                 seconds=35, label="both ingress endpoints serving authorized traffic")
        expected = engine_instances(MACHINES[healthy_index], name)
        (only_backend,) = expected.values()
        label = vm(MACHINES[healthy_index], "docker", "inspect", "--format", "{{.Config.Hostname}}",
                   only_backend["id"]).stdout.strip()
        run("docker", "stop", "-t", "4", MEMBER, timeout=12)
        stopped = time.monotonic()
        samples = []
        for sample in range(21):
            time.sleep(max(0, stopped + sample - time.monotonic()))
            code, payload = outer_http(survivor, domain)
            samples.append({"elapsed_s": time.monotonic()-stopped, "status": code,
                            "served_by_surviving_runtime_hostname": label == payload.strip()})
        return {"stopped_ingress_and_backend_together": True, "surviving_ingress_voter": healthy_index + 1,
                "declared_route_http_samples": samples, "old_labels_observed_before_fault": True}
    finally:
        run("docker", "start", MEMBER, check=False)
        admin.apps.delete(name)
        healthy_node.update_labels(old_healthy)
        member.update_labels(old_member)


CACHE_IDS = {
    "FT-001": ("Held the fixture member daemon stopped after SIGKILL and observed the two workload identities and authorized ingress response.", "All other phases, two minutes on each machine, and runtime restart countercheck."),
    "FT-016": ("Stopped all three fixture voters, exited one cached member workload, and compared its allocation generation and restart time.", "Stateful case and the full injected source/runtime matrix."),
    "FT-024": ("Compared the member's normal service DNS replies before and with all three voter daemons stopped.", "The complete DNS name/resolver/fault matrix and outage restart."),
    "FT-025": ("Compared the installed policy and an approved same-app request before and during voter outage.", "The full policy topology, rejected-flow claims and altered policy check."),
    "FT-026": ("Used an ordinary local HTTP route on an isolated ingress member before and during voter outage.", "HTTPS, whole route inventory and ingress restart during the outage."),
}
ROUTE_IDS = {
    "FT-027": ("Stopped the dedicated member's ingress and sampled a second owned ingress.", "Separate proxy-only failure classes, HTTPS and every configured route."),
    "FT-028": ("Stopped one backend machine and compared surviving-runtime responses within and after the 10-second early window.", "All other ingress machines and post-reallocation repetition."),
}


def emit_group(operation, group, cap, admin, *args):
    from fault_followup import cutoff, RowTimeout
    import signal
    import subprocess

    start, begun = stamp(), time.monotonic()
    signal.signal(signal.SIGALRM, cutoff)
    signal.setitimer(signal.ITIMER_REAL, cap)
    try:
        observation = operation(admin, *args)
        outcome = "partial_pass"
    except RowTimeout:
        observation, outcome = {"expired_watchdog": cap}, "timed_out"
    except (AssertionError, KeyError, ValueError, OSError, subprocess.SubprocessError, nca.ContainerAppsError) as error:
        from fault_followup import redacted
        observation, outcome = {"reason": redacted(str(error))[:600], "type": type(error).__name__}, "blocked_before_test"
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    elapsed = time.monotonic()-begun
    for ident, (detail, remaining) in group.items():
        append({"id": ident, "attempt": "Ordinary live member cache or route failure",
                "retry_family": "owned_member_runtime", "retry_ordinal": ATTEMPT, "started_utc": start,
                "elapsed_s": elapsed, "enforced_cap_s": cap, "local_outcome": outcome,
                "source_identity": SOURCE, "product_assertion": "yes" if outcome == "partial_pass" else "no",
                "detail": detail, "outstanding": remaining, "method": "owned member with actual nested Docker and HTTP"},
               observation)


def main():
    begun, start = time.monotonic(), stamp()
    try:
        with enrolled_member() as (owner, identity):
            emit_group(member_cache, CACHE_IDS, 225, owner)
            emit_group(surviving_routes, ROUTE_IDS, 195, owner, identity)
    except (AssertionError, KeyError, ValueError, OSError, subprocess.SubprocessError, nca.ContainerAppsError) as error:
        from fault_followup import redacted
        for ident, (_, remaining) in {**CACHE_IDS, **ROUTE_IDS}.items():
            append({"id": ident, "attempt": "Owned isolated member setup stopped",
                    "retry_family": "owned_member_runtime", "retry_ordinal": ATTEMPT, "started_utc": start,
                    "elapsed_s": time.monotonic()-begun, "enforced_cap_s": 600,
                    "local_outcome": "blocked_before_test", "source_identity": SOURCE, "product_assertion": "no",
                    "detail": "The intended owned member fixture stopped before the full measurement.",
                    "outstanding": remaining, "method": "owned member setup"},
                   {"error": type(error).__name__, "reason": redacted(str(error))[:600]})


if __name__ == "__main__":
    main()
