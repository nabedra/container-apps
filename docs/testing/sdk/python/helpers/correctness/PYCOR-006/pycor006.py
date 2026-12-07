#!/usr/bin/env python3
"""PYCOR-006: SDK `Blueprint.validate()` against the daemon plan route (beta blocker run).

Usage: PYTHONPATH=sdk/python/src NCA_ENDPOINTS=https://HOST:7400 NCA_TOKEN=... NCA_CA=ca.pem pycor006.py OUT.jsonl

Part A is the 60-document corpus of the 2026-12-07 laptop review (20 valid twins, 40 with one
defect). Part B adds offline-checkable kinds that corpus lacks (duplicate names, references,
a five-defect document). A sys.addaudithook counts socket.connect / socket.getaddrinfo while
validate() runs. Prints one JSON row per document and a final summary.
"""

from copy import deepcopy
import json
import os
import sys

import nabedra_container_apps as nca


def corpus_a():
    cases = []
    for seed in range(20):
        workload = nca.Pod("work", "busybox:stable", replicas=0, ports=[8080],
                           resources=nca.Resources(cpu=0.1, memory="24Mi"),
                           readiness=nca.HealthCheck.tcp(8080))
        bp = nca.Blueprint(apps=[nca.App(f"validate-{seed}", pods=[workload])])
        cases.append((f"valid-{seed}", bp.to_dict()))
    for path, values in (
        (("name",), ("", "Bad", "bad_", "9bad", "x" * 64, "-leading", "trailing-")),
        (("replicas",), (-1, 100001, 5_000_000, {"shape": "bad"})),
        (("image",), ("", " ", "name with spaces")),
        (("resources", "cpu"), (-1.0, -0.5, "invalid")),
        (("resources", "memory"), ("8GB2", "-1Mi", "zero", "1.5 MiB", "MB")),
        (("readiness", "interval"), ("0s", "-5s", "10x", "5", "1 sec", "years")),
        (("readiness", "timeout"), ("0s", "-5s", "10x", "5")),
        (("readiness", "retries"), (0, -1, "invalid")),
        (("readiness", "port"), (-1, 0, 65536, "bad", [])),
    ):
        for value in values:
            doc = deepcopy(cases[0][1])
            row = doc["apps"][0]["pods"][0]
            for name in path[:-1]:
                row = row[name]
            row[path[-1]] = value
            cases.append((f"A apps[0].pods[0].{'.'.join(path)}={value!r}", doc))
    assert len(cases) == 60
    return cases


def base_b():
    return {
        "apps": [
            {"name": "web",
             "pods": [{"name": "fe", "image": "i/fe:1", "replicas": 0, "ports": [8080], "depends_on": ["be"]},
                      {"name": "be", "image": "i/be:1", "replicas": 0, "ports": [9090],
                       "mounts": [{"volume": "data", "path": "/data"}]}],
             "volumes": [{"name": "data", "type": "persistent", "scope": "pod", "size": "10Mi"}],
             "routes": [{"name": "r1", "domain": "web.test", "target": "fe:8080", "path": "/"}],
             "jobs": [{"name": "j1", "image": "i/j:1"}],
             "crons": [{"name": "c1", "schedule": "*/5 * * * *", "job": "j1"}]},
            {"name": "api", "pods": [{"name": "srv", "image": "i/api:1", "replicas": 0, "ports": [7000]}]},
        ],
        "connections": [{"source": "web", "target": "api/srv", "ports": [7000]}],
    }


def corpus_b():
    b = base_b()

    def edit(fn):
        d = deepcopy(b)
        fn(d)
        return d

    cases = [("B valid-base", b)]
    cases += [
        ("B duplicate pod name", edit(lambda d: d["apps"][0]["pods"].append(deepcopy(d["apps"][0]["pods"][0])))),
        ("B duplicate app name", edit(lambda d: d["apps"].append(deepcopy(d["apps"][1])))),
        ("B duplicate volume name", edit(lambda d: d["apps"][0]["volumes"].append(deepcopy(d["apps"][0]["volumes"][0])))),
        ("B duplicate route name", edit(lambda d: d["apps"][0]["routes"].append(deepcopy(d["apps"][0]["routes"][0])))),
        ("B duplicate job name", edit(lambda d: d["apps"][0]["jobs"].append(deepcopy(d["apps"][0]["jobs"][0])))),
        ("B mount of missing volume", edit(lambda d: d["apps"][0]["pods"][1]["mounts"][0].update(volume="ghost"))),
        ("B depends_on missing pod", edit(lambda d: d["apps"][0]["pods"][0].update(depends_on=["ghost"]))),
        ("B depends_on self", edit(lambda d: d["apps"][0]["pods"][0].update(depends_on=["fe"]))),
        ("B depends_on cycle", edit(lambda d: d["apps"][0]["pods"][1].update(depends_on=["fe"]))),
        ("B route target missing pod", edit(lambda d: d["apps"][0]["routes"][0].update(target="ghost:8080"))),
        ("B route target undeclared port", edit(lambda d: d["apps"][0]["routes"][0].update(target="fe:8081"))),
        ("B route duplicate claim", edit(lambda d: d["apps"][0]["routes"].append(
            {"name": "r2", "domain": "web.test", "target": "fe:8080", "path": "/"}))),
        ("B cron missing job", edit(lambda d: d["apps"][0]["crons"][0].update(job="ghost"))),
        ("B cron never occurs", edit(lambda d: d["apps"][0]["crons"][0].update(schedule="0 0 30 2 *"))),
        ("B cron bad zone", edit(lambda d: d["apps"][0]["crons"][0].update(timezone="Mars/Phobos"))),
        ("B connection missing source app", edit(lambda d: d["connections"][0].update(source="ghost"))),
        ("B connection missing target pod", edit(lambda d: d["connections"][0].update(target="api/ghost"))),
        ("B duplicate port", edit(lambda d: d["apps"][0]["pods"][0].update(ports=[8080, 8080]))),
        ("B cpu requests above limits", edit(lambda d: d["apps"][1]["pods"][0].update(
            resources={"requests": {"cpu": 2.0}, "limits": {"cpu": 1.0}}))),
        ("B min_replicas above max", edit(lambda d: d["apps"][1]["pods"][0].update(
            autoscaling={"min_replicas": 5, "max_replicas": 2, "metrics": [], "cooldown": "60s"}))),
        ("B unknown field", edit(lambda d: d["apps"][1]["pods"][0].update(bogus=1))),
        ("B volume size", edit(lambda d: d["apps"][0]["volumes"][0].update(size="8GB2"))),
        ("B job timeout zero", edit(lambda d: d["apps"][0]["jobs"][0].update(timeout="0s"))),
    ]

    def five(d):
        d["apps"][0]["pods"][0]["readiness"] = {"type": "http", "path": "/", "interval": "10x", "timeout": "2s", "retries": 2}
        d["apps"][0]["volumes"][0]["size"] = "8GB2"
        d["apps"][0]["jobs"][0]["timeout"] = "0s"
        d["apps"][0]["crons"][0]["job"] = "ghost"
        d["apps"][1]["pods"][0]["resources"] = {"cpu": -1}

    cases.append(("B FIVE defects", edit(five)))
    return cases


def main():
    out = open(sys.argv[1], "w")
    events = []
    auditing = False

    def hook(event, _):
        if auditing and event in ("socket.connect", "socket.getaddrinfo"):
            events.append(event)

    sys.addaudithook(hook)
    creds = nca.Credentials.from_token(os.environ["NCA_TOKEN"], ca=os.environ["NCA_CA"])
    rows = []
    with nca.Cluster.connect(os.environ["NCA_ENDPOINTS"].split(","), creds) as cluster:
        for index, (field, payload) in enumerate(corpus_a() + corpus_b()):
            auditing = True
            try:
                nca.Blueprint.from_dict(payload).validate()
                client = None
            except nca.ValidationError as e:
                client = e.message
            except Exception as e:  # a crash is a finding of its own
                client = f"CRASH {type(e).__name__}: {e}"
            finally:
                auditing = False
            try:
                cluster._transport.request("POST", "/v1/blueprint/plan", payload)
                server = None
            except nca.ValidationError as e:
                server = e.message
            row = {"index": index, "field": field, "client_error": client, "server_error": server,
                   "agreement": bool(client) == bool(server)}
            rows.append(row)
            out.write(json.dumps(row) + "\n")
    five = rows[-1]
    paths5 = ["pods[0].readiness.interval", "volumes[0].size", "jobs[0].timeout", "crons[0].job", "pods[0].resources"]
    summary = {
        "summary": True,
        "documents_a": 60,
        "documents_b": len(rows) - 60,
        "disagreements_a": [r["index"] for r in rows[:60] if not r["agreement"]],
        "disagreements_b": [r["field"] for r in rows[60:] if not r["agreement"]],
        "socket_events_during_validate": len(events),
        "five_defects_client_message": five["client_error"],
        "five_defects_server_message": five["server_error"],
        "five_paths_named_by_client": [p for p in paths5 if five["client_error"] and p in five["client_error"]],
    }
    out.write(json.dumps(summary) + "\n")
    print(json.dumps(summary, indent=1))


main()
