"""Check ordinary cached workloads and a separate proxy outage on owned voters."""

from concurrent.futures import ThreadPoolExecutor
import os
import time

from fault_followup import HOSTS, MACHINES, SOURCE, TAG, append, changed, local_status, refresh_quorum
from fault_member import engine_instances, outer_http, proxy_identity
from followup import connect, firewall, redacted, stamp, vm, wait_for

import nabedra_container_apps as nca

ATTEMPT = int(os.environ.get("NCA_FT_VOTER_ATTEMPT", "1"))


def emit(ident, started, begin, cap, detail, outstanding, outcome, observation):
    append({"id": ident, "attempt": "Owned voter workload or proxy fault", "retry_family": "owned_voter_workload",
            "retry_ordinal": ATTEMPT, "started_utc": started, "elapsed_s": round(time.monotonic()-begin, 4),
            "enforced_cap_s": None, "enclosing_suite_cap_s": cap,
            "local_outcome": outcome, "source_identity": SOURCE, "detail": detail,
            "outstanding": outstanding, "product_assertion": "yes" if outcome in
            {"partial_pass", "failed_rubric"} else "no", "method": "actual nested Docker runtime and authorized traffic",
            **({"strict_verdict": "FAIL"} if outcome == "failed_rubric" else {})}, observation)


def workload():
    begun, started = time.monotonic(), stamp()
    name = TAG + "-surviving-voter"
    domain = f"{name}.test"
    index = 0
    member, server = MACHINES[index], HOSTS[index]
    original_labels, machine, admin = None, None, None
    observation = {}
    touched = False
    rows = {
        "FT-001": ("Two active workload start identities, addresses and route responses through an external SIGKILL.",
                   "Other kill phases, the other machines, a three-instance inventory and engine-restart control."),
        "FT-016": ("Externally killed one cached client with two peer voters stopped and inspected its start timestamp and allocation generation.",
                   "Stateless and stateful member cases, all exits and altered runtime reconciliation control."),
        "FT-024": ("Compared a declared service name with healthy and lost-quorum cached views.",
                   "Both resolver name forms, host forwarding, longer outage and member daemon restart."),
        "FT-025": ("Compared the normalized ruleset and positive in-app HTTP before and through loss of quorum.",
                   "Other allowed topologies, negative flows, ten-minute windows and altered firewall."),
        "FT-026": ("Compared an authorized HTTP route and ingress-container identity after losing two voters.",
                   "Member-only outage, HTTPS, longer windows and member daemon restart within the outage."),
    }
    results = {ident: "blocked_before_test" for ident in rows}
    try:
        initial = refresh_quorum()
        admin = connect()
        machine = admin.machines.get(initial[index]["voters"][index])
        original_labels = dict(machine.labels)
        machine.update_labels({**original_labels, "fault-voter": TAG, "ingress": "true"})
        placement = nca.Placement(selector=nca.MachineSelector(labels={"fault-voter": TAG}))
        fixture = [
            nca.Pod("web", "nginx:stable-alpine", placement=placement, ports=[80],
                    resources=nca.Resources(cpu=0.15, memory="64Mi"),
                    readiness=nca.HealthCheck.http("/", port=80, interval="1s", timeout="1s")),
            nca.Pod("client", "busybox:stable", placement=placement, command=["sleep", "420"],
                    resources=nca.Resources(cpu=0.1, memory="24Mi")),
        ]
        admin.apply(nca.Blueprint(apps=[nca.App(name, pods=fixture,
                                     routes=[nca.Route("http", domain, "web:80", https=False)])]))
        touched = True
        workload_before = wait_for(lambda: (v if len(v := engine_instances(member, name)) == 2 else None),
                                   seconds=55, pause=0.25, label="two fixture containers on the voter")
        wait_for(lambda: outer_http(server, domain)[0] == 200 and proxy_identity(member),
                 seconds=20, label="route is answering before fault")
        proxy_before = proxy_identity(member)
        vm(member, "systemctl", "kill", "--signal=KILL", "nca")
        vm(member, "systemctl", "stop", "nca")
        try:
            sigkill_request_statuses = [outer_http(server, domain)[0] for _ in range(5)]
            same_workloads = engine_instances(member, name) == workload_before
            same_ingress = bool(proxy_before) and proxy_identity(member) == proxy_before
            observation["daemon_sigkill_then_stopped"] = {
                "route_statuses": sigkill_request_statuses, "workload_start_identities_unchanged": same_workloads,
                "ingress_identity_unchanged": same_ingress,
            }
            results["FT-001"] = "partial_pass" if all((same_workloads, same_ingress,
                                                       sigkill_request_statuses == [200]*5)) else "partial_observed"
        finally:
            vm(member, "systemctl", "start", "nca")
        refresh_quorum()
        workload_before = engine_instances(member, name)
        target = f"web.{name}.internal"
        client = workload_before[f"{name}/client/0"]
        service = workload_before[f"{name}/web/0"]
        before_rules = firewall(member)

        def traffic(container):
            probe = vm(member, "docker", "exec", container, "nslookup", target, check=False)
            addresses = [ip for ip in service["ips"] if ip and ip.encode() in probe.stdout]
            body = vm(member, "docker", "exec", container, "wget", "-q", "-T", "4", "-O", "/dev/null",
                      f"http://{target}:80/", check=False)
            return {"dns_exit": probe.returncode, "matched_expected_addresses": addresses, "http_exit": body.returncode}

        clean = traffic(client["id"])
        peers = [1, 2]
        try:
            changed(peers, "stop")
            assert all(vm(MACHINES[peer], "systemctl", "is-active", "--quiet", "nca",
                          check=False).returncode != 0 for peer in peers)
            observation["controlled_stopped_peer_voters"] = len(peers)
            outage = traffic(client["id"])
            same_rules = firewall(member) == before_rules
            route_codes = [outer_http(server, domain)[0] for _ in range(5)]
            observation["quorum_loss"] = {"dns_and_same_app_baseline": clean, "dns_and_same_app_no_quorum": outage,
                                          "firewall_dump_equal": same_rules, "route_statuses": route_codes,
                                          "proxy_container_identity_preserved": proxy_identity(member) == proxy_before}
            dns_good = clean["dns_exit"] == outage["dns_exit"] == 0 and clean["matched_expected_addresses"] \
                and clean["matched_expected_addresses"] == outage["matched_expected_addresses"]
            results["FT-024"] = "partial_pass" if dns_good else "partial_observed"
            results["FT-025"] = "partial_pass" if same_rules and clean["http_exit"] == outage["http_exit"] == 0 else "partial_observed"
            results["FT-026"] = "partial_pass" if route_codes == [200]*5 else "partial_observed"

            first = time.monotonic()
            vm(member, "docker", "kill", "--signal=KILL", client["id"])
            def same_allocation_restarted():
                candidate = engine_instances(member, name).get(f"{name}/client/0")
                if candidate and candidate["started"] != client["started"]:
                    return candidate

            try:
                replacement = wait_for(same_allocation_restarted, seconds=15,
                                       label="a newer Docker StartedAt for the same client allocation")
            except AssertionError:
                observation["runtime_restart"] = {"observed": False, "watch_seconds": round(time.monotonic()-first, 4)}
                results["FT-016"] = "partial_observed"
            else:
                same_generation = replacement["generation"] == client["generation"]
                observation["runtime_restart"] = {"observed": True, "starting_s": round(time.monotonic()-first, 4),
                    "generation_unchanged": same_generation, "container_id_unchanged": replacement["id"] == client["id"]}
                results["FT-016"] = "partial_pass" if same_generation else "partial_observed"
        finally:
            changed(peers, "start")
            refresh_quorum()
    except Exception as error:
        observation["later_error"] = redacted(str(error))[:500]
    finally:
        try:
            if touched:
                admin.apps.delete(name)
            if original_labels is not None:
                machine.update_labels(original_labels)
        finally:
            if admin is not None:
                admin.disconnect()
    for ident, (detail, outstanding) in rows.items():
        emit(ident, started, begun, 370, detail, outstanding, results[ident], observation)


def ingress_proxy_only():
    begun, started = time.monotonic(), stamp()
    name, domain = TAG + "-proxy-only", f"{TAG}-proxy-only.test"
    observation = {}
    outcome = "blocked_before_test"
    with connect() as admin:
        original = refresh_quorum()
        original_labels = []
        lost = proxy = None
        touched = False
        try:
            for index, key in enumerate(original[0]["voters"]):
                machine = admin.machines.get(key)
                labels = dict(machine.labels)
                original_labels.append((machine, labels))
                purpose = {"fault-ingress": TAG, "ingress": "true"} if index < 2 else {}
                if index > 0:
                    purpose["fault-backend"] = TAG
                machine.update_labels({**labels, **purpose})
            pod = nca.Pod("web", "nginx:stable-alpine", replicas=2, ports=[80],
                          resources=nca.Resources(cpu=0.15, memory="64Mi"),
                          placement=nca.Placement(selector=nca.MachineSelector(labels={"fault-backend": TAG}),
                                                 distinct_machines=True, strategy="spread"),
                          readiness=nca.HealthCheck.http("/", port=80, interval="1s", timeout="1s"))
            admin.apply(nca.Blueprint(apps=[nca.App(name, pods=[pod],
                                           routes=[nca.Route("http", domain, "web:80", https=False)])]))
            touched = True
            wait_for(lambda: len(engine_instances(MACHINES[1], name)) == 1
                     and len(engine_instances(MACHINES[2], name)) == 1
                     and all(outer_http(HOSTS[i], domain)[0] == 200 for i in [0, 1]),
                     seconds=75, label="two backends ready behind both owned ingress points")
            lost, survivor = proxy_identity(MACHINES[0]), proxy_identity(MACHINES[1])
            assert len(lost) == len(survivor) == 1
            proxy = lost[0]
            vm(MACHINES[0], "docker", "stop", "-t", "1", proxy)
            before = time.monotonic()
            def probe(step):
                time.sleep(max(0, before + step/10 - time.monotonic()))
                return outer_http(HOSTS[1], domain)[0]
            with ThreadPoolExecutor(max_workers=35) as pool:
                codes = list(pool.map(probe, range(61)))
            survivor_unchanged = proxy_identity(MACHINES[1]) == survivor
            observation = {"requests": len(codes), "http_success": codes.count(200), "codes": codes,
                           "window_s": round(time.monotonic()-before, 4), "surviving_proxy_unchanged": survivor_unchanged,
                           "the_failing_proxy_was_the_only_container_stopped": True}
            outcome = "partial_pass" if codes.count(200) == len(codes) and survivor_unchanged else "partial_observed"
        except Exception as error:
            observation["reason"] = redacted(str(error))[:500]
        finally:
            if proxy is not None and not proxy_identity(MACHINES[0]):
                vm(MACHINES[0], "docker", "start", proxy, check=False)
            if touched:
                admin.apps.delete(name)
            for machine, labels in original_labels:
                machine.update_labels(labels)
    emit("FT-027", started, begun, 370, "Sampled 10 requests/second through the surviving ingress after stopping only the other proxy.",
         "Longer exact failure hold, TLS, survivor configuration comparison and separate machine-loss-only phase.", outcome, observation)


if __name__ == "__main__":
    workload()
    if ATTEMPT == 1:
        ingress_proxy_only()
