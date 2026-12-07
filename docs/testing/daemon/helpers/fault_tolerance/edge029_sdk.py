"""Verify the installed SDK against the same committed manual scaling API."""

import json
import time
import uuid

from fault_followup import refresh_quorum
from followup import HOSTS, ROOT, SDK, SOURCE, connect, redacted, stamp, wait_for

import nabedra_container_apps as nca


def main():
    begun, started = time.monotonic(), stamp()
    name = "edge029-sdk-" + uuid.uuid4().hex[:8]
    evidence = {"reads": []}
    complete = False
    try:
        cluster = refresh_quorum()
        assert all(row["id"] == "7eccdf87-86bf-4243-a780-f19c7c59b7bc" for row in cluster)
        # Metrics are held by the leader. A follower can relay a push but its
        # local metrics read does not return the leader's custom samples.
        index = int(cluster[0]["leader"], 16) - 1
        with connect(hosts=[HOSTS[index]]) as sdk:
            policy = nca.Autoscaling(min_replicas=2, max_replicas=5,
                                     metrics=[nca.Metric.custom("q", 10)], cooldown="60s")
            pod = nca.Pod("web", "busybox:stable", replicas=2, autoscaling=policy,
                          command=["sleep", "180"], resources=nca.Resources(cpu=0.02, memory="16Mi"))
            sdk.apply(nca.Blueprint(apps=[nca.App(name, pods=[pod])]))
            try:
                handle = sdk.apps.get(name).pods.get("web")
                baseline = handle.status().spec["autoscaling"]
                handle.metrics_push("q", 12.0)

                def seen_metric():
                    return next((row for row in handle.metrics().get("custom", [])
                                 if row.get("app") == name and row.get("pod") == "web"
                                 and row.get("name") == "q" and row.get("value") == 12), None)

                for desired, expected in ((10, 5), (0, 2), (3, 3)):
                    handle.scale(desired)
                    observed = handle.status().spec
                    evidence["reads"].append({"requested": desired, "expected": expected,
                        "sdk_status_replicas": observed["replicas"], "unchanged_policy": observed["autoscaling"] == baseline})
                evidence["policy_cooldown"] = baseline["cooldown"]
                evidence["policy_bounds"] = [baseline["min_replicas"], baseline["max_replicas"]]
                metric = wait_for(seen_metric, seconds=6, label="the leader SDK metric read confirms value 12")
                evidence["submitted_metric"] = {"name": metric["name"], "value": metric["value"]}
                complete = all(row["sdk_status_replicas"] == row["expected"] and row["unchanged_policy"]
                               for row in evidence["reads"])
            finally:
                sdk.apps.delete(name)
    except Exception as error:
        evidence["fixture_problem"] = redacted(str(error))[:550]
    evidence.update({"id": "EDGE-029", "started_utc": started, "elapsed_s": round(time.monotonic()-begun, 5),
                     "enclosing_suite_cap_s": 70, "success": complete,
                     "daemon_source_identity": SOURCE, "installed_sdk_identity": SDK})
    result = ROOT / "followup/fault/model-edge029-sdk.json"
    result.write_text(json.dumps(evidence, sort_keys=True) + "\n", encoding="utf-8")
    print("EDGE-029 installed SDK", complete, evidence["elapsed_s"], flush=True)


if __name__ == "__main__":
    main()
